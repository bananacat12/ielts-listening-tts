import io
import logging
import re
import shutil
import subprocess
import tempfile
import urllib.request
import wave
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from threading import Lock
from zipfile import ZipFile

import edge_tts
from aiohttp import ClientError
from docx import Document

LOGGER = logging.getLogger(__name__)
MAX_SCRIPT_LENGTH = 20_000
MAX_DOCX_EXPANDED_BYTES = 16 * 1024 * 1024
MAX_SPOKEN_SEGMENTS = 250
MAX_PAUSE = 120
MAX_TOTAL_PAUSE = 900
SAMPLE_RATE = 24_000
NARRATOR_SPEED = 1.0
CHECK_TIME = 15
QUESTION_PAUSE = 1.8
INTRO_PAUSE = 2.0
REPLAY_PAUSE = 1.8
END_PAUSE = 1.0
EDGE_VOICES = {
    "narrator": "en-GB-RyanNeural",
    "female": "en-AU-NatashaNeural",
    "male": "en-US-GuyNeural",
}
SPEAKERS = {
    "boy": "male", "girl": "female", "narrator": "narrator",
    "mary": "female", "lucy": "female", "lisa": "female",
    "tom": "male", "ben": "male", "anna": "female",
    "woman": "female", "man": "male",
}

MODEL_DIR = Path(__file__).resolve().parent / "piper_models"
MODEL_BASE = "https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_GB"
VOICE_NAMES = {"female": "jenny_dioco", "male": "northern_english_male", "narrator": "alba"}
PIPER_LOCK = Lock()


@dataclass(frozen=True)
class AudioSettings:
    speed: float = 1.0
    turn_pause: float = 0.42
    reading_time: int = 25
    listen_count: int = 1
    engine: str = "edge"
    voices: dict[str, str] | None = None


def read_script(name, data):
    extension = Path(name).suffix.lower()
    if extension == ".docx":
        source = io.BytesIO(data)
        with ZipFile(source) as archive:
            if sum(member.file_size for member in archive.infolist()) > MAX_DOCX_EXPANDED_BYTES:
                raise ValueError("File Word chứa quá nhiều dữ liệu sau khi giải nén.")
        source.seek(0)
        return "\n".join(p.text for p in Document(source).paragraphs)
    if extension == ".txt":
        return data.decode("utf-8-sig")
    raise ValueError("Chỉ hỗ trợ file .docx hoặc .txt.")


NUMBERED_HEADING = re.compile(r"^(part|phần|section)\s+([0-9]+)(?:\s*[:.]|\s+[–—-]\s+|$)", re.I)
NUMBERED_MARKER = re.compile(r"(?:(part|phần|section)\s+)?([0-9]+)", re.I)


def normalize_marker(text):
    return " ".join(text.strip().rstrip(":.").rstrip().casefold().split())


def find_marker(lines, marker, offset, field):
    target = normalize_marker(marker)
    numbered = NUMBERED_MARKER.fullmatch(target)
    for index in range(offset, len(lines)):
        line = normalize_marker(lines[index])
        if line == target:
            return index
        if numbered:
            heading = NUMBERED_HEADING.match(line)
            if (
                heading and heading[2].lstrip("0") == numbered[2].lstrip("0")
                and (numbered[1] is None or heading[1] == numbered[1])
            ):
                return index
    raise ValueError(f"Không tìm thấy mốc {field} «{marker.strip()}» trong lời thoại.")


def select_script(script, start="", stop=""):
    if not start.strip() and not stop.strip():
        return script, None

    lines = script.splitlines()
    first = find_marker(lines, start, 0, "bắt đầu") if start.strip() else 0
    heading = NUMBERED_HEADING.match(lines[first].strip()) if start.strip() else None
    last = len(lines)
    if stop.strip():
        offset = first + 1 if start.strip() else 0
        last = find_marker(lines, stop, offset, "dừng")
    elif heading:
        for index in range(first + 1, last):
            next_heading = NUMBERED_HEADING.match(lines[index].strip())
            if next_heading and next_heading[2].lstrip("0") != heading[2].lstrip("0"):
                last = index
                break

    return "\n".join(lines[first:last]), heading[2] if heading and not stop.strip() else None


QUESTION = re.compile(r"^(?:number\s+\w+|question\s+\d+|one|two|three|four|five)[.:]", re.I)


def speaking_plan(script, settings, part_number=None):
    plan = []
    replay_start = None
    used_part_headings = set()
    has_reading_cue = any("[read questions" in x.lower() for x in script.splitlines())
    reading_inserted = False
    inferred_speakers = {}
    for raw_line in script.splitlines():
        line = " ".join(raw_line.strip().split())
        line = re.sub(r"^Girl\?\s+", "Girl: ", line, flags=re.I)
        if not line:
            continue
        if line.lower() == "[replay start]":
            replay_start = len(plan)
            continue
        reading_cue = re.fullmatch(r"\[read questions(?:\s+(\d+)\s*[-–]\s*(\d+))?\]", line, re.I)
        if reading_cue:
            numbers = f" {reading_cue[1]} to {reading_cue[2]}" if reading_cue[1] else ""
            plan.append(("narrator", f"First, you have some time to look at questions{numbers}.", settings.reading_time))
            replay_start = len(plan)
            continue
        pause = re.fullmatch(r"\[pause(?:\s+(\d+(?:\.\d+)?))?\]", line, re.I)
        if pause:
            if not plan:
                raise ValueError("Đặt [Pause] sau ít nhất một câu thoại.")
            role, speech, _ = plan[-1]
            duration = float(pause[1]) if pause[1] else QUESTION_PAUSE
            if duration > MAX_PAUSE:
                raise ValueError(f"Mỗi chỉ dẫn [Pause] được tối đa {MAX_PAUSE} giây.")
            plan[-1] = (role, speech, duration)
            continue
        title = NUMBERED_HEADING.match(line)
        if title:
            if title[2] in used_part_headings:
                continue
            used_part_headings.add(title[2])
            line = re.sub(r"\s*\(\d+ points?\)", "", line, flags=re.I)
        label = re.match(r"^([A-Za-z][A-Za-z .'-]{0,30})\s*:\s*(.*)$", line)
        role, speech = "narrator", line
        if label and not title and not QUESTION.match(line):
            name, speech = label[1].strip().lower(), label[2]
            if name in SPEAKERS:
                role = SPEAKERS[name]
            else:
                role = inferred_speakers.setdefault(name, ("male", "female")[len(inferred_speakers) % 2])
        speech = speech.replace("(ü)", "").replace("✓", "").strip()
        if not speech or re.match(r"^(?:that's|that’s|this is) the end of part\b|^now listen again[.!]?$", speech, re.I):
            continue
        if role != "narrator" and not has_reading_cue and not reading_inserted:
            plan.append(("narrator", "First, you have some time to look at the questions.", settings.reading_time))
            reading_inserted = True
        if QUESTION.match(speech):
            if plan:
                previous_role, previous_speech, previous_pause = plan[-1]
                plan[-1] = (previous_role, previous_speech, max(previous_pause, QUESTION_PAUSE))
            gap = QUESTION_PAUSE
        else:
            gap = INTRO_PAUSE if title or "an example" in speech.lower() else settings.turn_pause
        if speech[-1] not in ".?!":
            speech += "."
        plan.append((role, speech, gap))
        if "that's an example" in speech.lower() or "that’s an example" in speech.lower():
            if replay_start is None:
                replay_start = len(plan)
    if not plan:
        raise ValueError("Script không có câu nào để đọc.")
    if settings.listen_count == 2:
        replay = plan[replay_start:] or plan[:]
        plan += [("narrator", "Now listen again.", REPLAY_PAUSE), *replay]
    end = f"That's the end of Part {part_number}." if part_number else "That's the end of the recording."
    return [*plan, ("narrator", "You now have time to check your answers.", CHECK_TIME), ("narrator", end, END_PAUSE)]


@lru_cache(maxsize=len(VOICE_NAMES))
def load_voice(role):
    from piper_tts import PiperVoice

    name = VOICE_NAMES[role]
    stem = f"en_GB-{name}-medium"
    MODEL_DIR.mkdir(exist_ok=True)
    for suffix in (".onnx", ".onnx.json"):
        filename = stem + suffix
        destination = MODEL_DIR / filename
        if destination.is_file():
            continue
        temporary = destination.with_suffix(destination.suffix + ".part")
        with urllib.request.urlopen(f"{MODEL_BASE}/{name}/medium/{filename}", timeout=90) as response:
            with temporary.open("wb") as output:
                shutil.copyfileobj(response, output)
        temporary.replace(destination)
    return PiperVoice.load(MODEL_DIR / (stem + ".onnx"))


def decode_pcm(ffmpeg, source, audio_format):
    return subprocess.run([
        ffmpeg, "-hide_banner", "-loglevel", "error",
        "-f", audio_format, "-i", str(source), "-ac", "1", "-ar", str(SAMPLE_RATE),
        "-f", "s16le", "pipe:1",
    ], capture_output=True, check=True, timeout=60).stdout


async def synthesize_line(engine, role, speech, folder, settings, ffmpeg):
    speed = NARRATOR_SPEED if role == "narrator" else settings.speed
    voice_role = (settings.voices or {}).get(role, role) if engine == settings.engine else role
    if engine == "edge":
        source = folder / "line.mp3"
        rate = f"{round((speed - 1) * 100):+d}%"
        speaker = edge_tts.Communicate(
            speech, EDGE_VOICES[voice_role], rate=rate, connect_timeout=10, receive_timeout=20,
        )
        await speaker.save(str(source))
        return decode_pcm(ffmpeg, source, "mp3")

    from piper_tts import SynthesisConfig

    source = folder / "line.wav"
    with PIPER_LOCK, wave.open(str(source), "wb") as wav:
        load_voice(voice_role).synthesize_wav(speech, wav, SynthesisConfig(length_scale=1 / speed))
    return decode_pcm(ffmpeg, source, "wav")


async def render(engine, plan, folder, settings, ffmpeg):
    cache = {}
    with wave.open(str(folder / "listening.wav"), "wb") as wav:
        wav.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
        for role, speech, gap in plan:
            key = role, speech
            if key not in cache:
                pcm = await synthesize_line(engine, role, speech, folder, settings, ffmpeg)
                if not pcm:
                    raise RuntimeError("Bộ đọc không tạo được âm thanh.")
                cache[key] = pcm
            wav.writeframes(cache[key])
            wav.writeframes(bytes(2 * round(SAMPLE_RATE * gap)))


def prepare_audio(script, settings, *, start="", stop=""):
    if not script.strip():
        raise ValueError("Hãy tải file hoặc nhập lời thoại.")
    selected_script, part_number = select_script(script, start, stop)
    if len(selected_script) > MAX_SCRIPT_LENGTH:
        raise ValueError(f"Lời thoại mỗi bản thu dài tối đa {MAX_SCRIPT_LENGTH:,} ký tự.")
    plan = speaking_plan(selected_script, settings, part_number)
    if len(plan) > MAX_SPOKEN_SEGMENTS or sum(gap for _, _, gap in plan) > MAX_TOTAL_PAUSE:
        raise ValueError("Bản thu quá dài. Hãy chọn một Part hoặc chia script thành các đoạn ngắn hơn.")
    return plan


async def create_audio(script, settings, on_fallback=None, *, start="", stop=""):
    plan = prepare_audio(script, settings, start=start, stop=stop)
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise RuntimeError("Máy chủ cần cài FFmpeg để xuất âm thanh.")
    used_engine = settings.engine
    with tempfile.TemporaryDirectory() as directory:
        folder = Path(directory)
        try:
            await render(used_engine, plan, folder, settings, ffmpeg)
        except (edge_tts.exceptions.EdgeTTSException, ClientError, OSError, subprocess.SubprocessError):
            if used_engine != "edge":
                raise
            LOGGER.warning("Edge TTS failed, retrying with Piper", exc_info=True)
            used_engine = "piper"
            if on_fallback:
                on_fallback()
            await render(used_engine, plan, folder, settings, ffmpeg)

        mp3_path = folder / "listening.mp3"
        wav_path = folder / "normalized.wav"
        subprocess.run([
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(folder / "listening.wav"),
            "-filter_complex", "highpass=f=65,loudnorm=I=-18:TP=-2:LRA=7,asplit=2[mp3][wav]",
            "-map", "[mp3]", "-ar", str(SAMPLE_RATE), "-c:a", "libmp3lame", "-b:a", "96k", str(mp3_path),
            "-map", "[wav]", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", str(wav_path),
        ], capture_output=True, check=True, timeout=120)
        return {"MP3": mp3_path.read_bytes(), "WAV": wav_path.read_bytes()}, used_engine
