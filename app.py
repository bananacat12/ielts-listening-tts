import asyncio
import logging
import re

import streamlit as st

from listening_tts import AudioSettings, create_audio, prepare_audio, read_script

LOGGER = logging.getLogger(__name__)
st.set_page_config(page_title="IELTS Listening TTS", page_icon="🎧")
st.title("IELTS Listening TTS")
st.caption("Chuyển lời thoại thành bản nghe MP3 hoặc WAV.")

script = st.text_area(
    "Lời thoại", placeholder="Phần 6:\nBoy: Hello!\nGirl: Hi!", height=230,
)
with st.expander("Hoặc tải file Word/TXT"):
    upload = st.file_uploader("File Word hoặc TXT", type=["docx", "txt"])
    if upload is not None:
        try:
            uploaded_script = read_script(upload.name, upload.getvalue())
        except Exception:
            st.error("Không đọc được file. Hãy dùng file .docx hợp lệ hoặc .txt mã hóa UTF-8.")
        else:
            if script.strip():
                st.caption("App dùng lời thoại đã dán. Xóa ô dán để dùng file.")
            else:
                script = uploaded_script

engine = st.selectbox(
    "Bộ đọc", ["edge", "piper"],
    format_func=lambda value: "Edge (online)" if value == "edge" else "Piper (CPU)",
    help="Edge gửi lời thoại đến dịch vụ TTS trực tuyến. Piper tạo giọng trên máy chủ của app.",
)
role_names = {"narrator": "Người dẫn", "male": "Vai nam", "female": "Vai nữ"}
voice_names = {
    "edge": {"narrator": "Ryan · Anh–Anh", "male": "Guy · Anh–Mỹ", "female": "Natasha · Anh–Úc"},
    "piper": {"narrator": "Alba · Anh–Anh", "male": "Northern English Male · Anh–Anh", "female": "Jenny · Anh–Anh"},
}[engine]

with st.form("listening"):
    first, second = st.columns(2)
    start = first.text_input(
        "Bắt đầu từ", placeholder="6, Phần 6 hoặc tên tiêu đề",
        help="Nhập số phần hoặc nguyên một dòng trong lời thoại. Bỏ trống để đọc từ đầu.",
    )
    stop = second.text_input(
        "Dừng trước (không bắt buộc)", placeholder="Ví dụ: Phần 7",
        help="Với tiêu đề đánh số, app tự dừng ở phần kế tiếp. Với dòng tùy ý, app đọc đến cuối nếu bạn bỏ trống.",
    )
    with st.expander("Chọn giọng theo vai"):
        voices = {
            role: st.selectbox(
                label, list(voice_names), index=index, key=f"voice_{engine}_{role}",
                format_func=voice_names.__getitem__,
            )
            for index, (role, label) in enumerate(role_names.items())
        }

    with st.expander("Tùy chỉnh bản nghe"):
        speed = st.slider("Tốc độ hội thoại", 0.5, 1.5, 1.0, 0.05, format="%.2fx")
        col1, col2, col3 = st.columns(3)
        turn_pause = col1.number_input("Nghỉ giữa lượt (giây)", 0.0, 10.0, 0.42, step=0.1, format="%.2f")
        reading_time = col2.number_input("Đọc đề (giây)", 0, 120, 25)
        listen_count = col3.selectbox("Lượt nghe", [1, 2])

    submitted = st.form_submit_button("Tạo audio", type="primary", disabled=not script.strip())
    preview = st.form_submit_button("Xem trước lời thoại", disabled=not script.strip())

if submitted or preview:
    status = st.empty()
    try:
        settings = AudioSettings(
            speed=speed, turn_pause=turn_pause, reading_time=reading_time,
            listen_count=listen_count, engine=engine, voices=voices,
        )
        if preview:
            plan = prepare_audio(script, settings, start=start, stop=stop)
            with st.expander("Lời thoại sẽ được đọc", expanded=True):
                st.text("\n".join(f"{role_names[role]}: {speech}" for role, speech, _ in plan))
        else:
            st.session_state.pop("audio_result", None)
            status.info("Đang tạo audio…")
            st.session_state.audio_result = asyncio.run(create_audio(
                script, settings, start=start, stop=stop,
                on_fallback=lambda: status.info("Edge chưa phản hồi. Đang dùng giọng mặc định của Piper…"),
            ))
    except ValueError as error:
        st.error(str(error))
    except Exception:
        LOGGER.exception("Could not create listening audio")
        st.error("Chưa tạo được audio. Hãy thử lại hoặc chọn bộ đọc khác.")
    finally:
        status.empty()

if result := st.session_state.get("audio_result"):
    audio, used_engine = result
    st.success(f"Đã tạo audio bằng {'Edge' if used_engine == 'edge' else 'Piper'}.")
    st.audio(audio["MP3"], format="audio/mpeg")
    format_col, name_col = st.columns([1, 2])
    export_format = format_col.selectbox("Định dạng tải về", ["MP3", "WAV"])
    typed_name = name_col.text_input("Tên file", value="IELTS_Listening", max_chars=120)
    file_stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", typed_name).strip(" .")
    if file_stem.lower().endswith((".mp3", ".wav")):
        file_stem = file_stem[:-4].rstrip(" .")
    file_name = f"{file_stem or 'IELTS_Listening'}.{export_format.lower()}"
    mime = "audio/mpeg" if export_format == "MP3" else "audio/wav"
    st.download_button(f"Tải {export_format}", audio[export_format], file_name=file_name, mime=mime)
