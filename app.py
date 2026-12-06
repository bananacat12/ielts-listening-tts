import asyncio
import logging

import streamlit as st

from listening_tts import MAX_SCRIPT_LENGTH, AudioSettings, create_audio, read_script

LOGGER = logging.getLogger(__name__)
st.set_page_config(page_title="IELTS Listening TTS", page_icon="🎧")
st.title("IELTS Listening TTS")
st.caption("Chuyển lời thoại thành bản nghe MP3.")

source = st.radio("Nguồn lời thoại", ["Tải file", "Dán văn bản"], horizontal=True)
with st.form("listening"):
    if source == "Tải file":
        upload = st.file_uploader("File Word hoặc TXT", type=["docx", "txt"])
    else:
        pasted = st.text_area(
            "Lời thoại", placeholder="Boy: Hello!\nGirl: Hi!", height=230, max_chars=MAX_SCRIPT_LENGTH,
        )

    first, second = st.columns(2)
    part = first.selectbox(
        "Phần", [None, 1, 2, 3, 4], index=1,
        format_func=lambda value: "Toàn bộ" if value is None else f"Part {value}",
    )
    engine = second.selectbox(
        "Bộ đọc", ["edge", "piper"],
        format_func=lambda value: "Edge (online)" if value == "edge" else "Piper (CPU)",
        help="Edge gửi lời thoại đến dịch vụ TTS trực tuyến. Piper tạo giọng trên máy chủ của app.",
    )

    with st.expander("Tùy chỉnh bản nghe"):
        speed = st.slider("Tốc độ hội thoại", 0.5, 1.5, 1.0, 0.05, format="%.2fx")
        col1, col2, col3 = st.columns(3)
        turn_pause = col1.number_input("Nghỉ giữa lượt (giây)", 0.0, 10.0, 0.42, step=0.1, format="%.2f")
        reading_time = col2.number_input("Đọc đề (giây)", 0, 120, 25)
        listen_count = col3.selectbox("Lượt nghe", [1, 2])

    submitted = st.form_submit_button("Tạo audio", type="primary")

if submitted:
    st.session_state.pop("audio_result", None)
    status = st.empty()
    try:
        if source == "Tải file":
            if upload is None:
                raise ValueError("Hãy chọn một file Word hoặc TXT.")
            if upload.size > 2 * 1024 * 1024:
                raise ValueError("File tải lên tối đa 2 MB.")
            try:
                script = read_script(upload.name, upload.getvalue())
            except Exception as error:
                raise ValueError("Không đọc được file. Hãy dùng file .docx hợp lệ hoặc .txt mã hóa UTF-8.") from error
        else:
            script = pasted

        settings = AudioSettings(
            part=part, speed=speed, turn_pause=turn_pause, reading_time=reading_time,
            listen_count=listen_count, engine=engine,
        )
        status.info("Đang tạo audio…")
        st.session_state.audio_result = asyncio.run(create_audio(
            script, settings, on_fallback=lambda: status.info("Edge chưa phản hồi. Đang tạo lại bằng Piper…"),
        ))
    except ValueError as error:
        st.error(str(error))
    except Exception:
        LOGGER.exception("Could not create listening audio")
        st.error("Chưa tạo được MP3. Hãy thử lại hoặc chọn bộ đọc khác.")
    finally:
        status.empty()

if result := st.session_state.get("audio_result"):
    audio, used_engine = result
    st.success(f"Đã tạo MP3 bằng {'Edge' if used_engine == 'edge' else 'Piper'}.")
    st.audio(audio, format="audio/mp3")
    st.download_button("Tải MP3", audio, file_name="IELTS_Listening.mp3", mime="audio/mpeg")
