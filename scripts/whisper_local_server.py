"""Local OpenAI-compatible Whisper transcription server for Freefall (`whisper-local`).

Listens ONLY on 127.0.0.1:8178 (loopback) and keeps `faster-whisper` `small`
(int8) warm in GPU VRAM (NVIDIA RTX 3050 4 GB, ~1.5-2 GB VRAM) for low-latency
Thai + English code-switching transcription.
"""

from __future__ import annotations

import io
import os
import sys
import time
import wave
from contextlib import asynccontextmanager

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

from fastapi import FastAPI, File, Form, UploadFile
from fastapi.responses import JSONResponse
import numpy as np
import uvicorn

DEFAULT_MODEL = os.environ.get("FREEFALL_WHISPER_MODEL", "large-v3-turbo")
DEFAULT_DEVICE = os.environ.get("FREEFALL_WHISPER_DEVICE", "auto")
DEFAULT_COMPUTE = os.environ.get("FREEFALL_WHISPER_COMPUTE", "int8")
DEFAULT_PORT = int(os.environ.get("FREEFALL_WHISPER_PORT", "8178"))
DEFAULT_PROMPT = os.environ.get(
    "FREEFALL_WHISPER_PROMPT",
    "คำสั่งภาษาไทยผสมชื่อแอปและศัพท์อังกฤษ: เปิด Notepad, เปิด Google Chrome, เปิด Line, "
    "เปิด VS Code, เปิด Brave, เปิด Edge, เปิด Discord, เปิด Terminal, เปิด PowerShell, "
    "เปิด Calculator, เปิด File Explorer, สลับแท็บ, ปิดแท็บ, เลื่อนลง, พิมพ์, คลิก, "
    "Git, git status, git commit, git push, branch, pull request, Python, Rust, YouTube",
)

_model = None
_active_device = "unknown"


def _add_nvidia_dll_dirs() -> None:
    """Ensure pip-installed NVIDIA cuBLAS / cuDNN DLLs are discoverable on Windows."""
    if sys.platform != "win32":
        return
    try:
        import site

        for root in site.getsitepackages():
            nvidia_dir = os.path.join(root, "nvidia")
            if not os.path.isdir(nvidia_dir):
                continue
            for sub in ("cublas", "cudnn", "cuda_runtime"):
                bin_dir = os.path.join(nvidia_dir, sub, "bin")
                if os.path.isdir(bin_dir):
                    os.add_dll_directory(bin_dir)
                    os.environ["PATH"] = bin_dir + os.pathsep + os.environ.get("PATH", "")
    except Exception:
        pass


def _load_model():
    global _model, _active_device
    _add_nvidia_dll_dirs()
    from faster_whisper import WhisperModel

    candidates = (
        [(DEFAULT_DEVICE, DEFAULT_COMPUTE)]
        if DEFAULT_DEVICE != "auto"
        else [("cuda", DEFAULT_COMPUTE), ("cpu", "int8")]
    )
    last_err = None
    for dev, compute in candidates:
        try:
            t0 = time.perf_counter()
            print(f"[whisper-local] Loading faster-whisper model={DEFAULT_MODEL} device={dev} compute={compute}...")
            _model = WhisperModel(DEFAULT_MODEL, device=dev, compute_type=compute)
            _active_device = f"{dev}/{compute}"
            dt = time.perf_counter() - t0
            print(f"[whisper-local] Ready on {_active_device} in {dt:.2f}s (http://127.0.0.1:{DEFAULT_PORT}/v1)")
            return
        except Exception as exc:
            last_err = exc
            print(f"[whisper-local] Could not init on {dev}/{compute}: {exc}", file=sys.stderr)
    raise RuntimeError(f"Failed to load faster-whisper model {DEFAULT_MODEL!r}: {last_err}")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _load_model()
    yield


app = FastAPI(title="Freefall Local Whisper", lifespan=lifespan)


@app.get("/v1/models")
def list_models():
    return {
        "object": "list",
        "data": [
            {
                "id": DEFAULT_MODEL,
                "object": "model",
                "owned_by": f"faster-whisper ({_active_device})",
            }
        ],
    }


def _decode_wav_to_f32_16k(raw: bytes) -> np.ndarray | io.BytesIO:
    """Fast pure-stdlib/numpy WAV decoder (bypasses PyAV version mismatches and
    cuts per-request overhead). Falls back to BytesIO for non-WAV formats."""
    if not raw.startswith(b"RIFF"):
        return io.BytesIO(raw)
    with wave.open(io.BytesIO(raw), "rb") as w:
        channels = w.getnchannels()
        sampwidth = w.getsampwidth()
        rate = w.getframerate()
        frames = w.readframes(w.getnframes())
    if sampwidth != 2 or not frames:
        return np.zeros(0, dtype=np.float32)
    audio = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    if channels > 1:
        audio = audio.reshape(-1, channels).mean(axis=1)
    if rate != 16000 and audio.size > 1:
        target_len = max(1, int(round(audio.size * 16000.0 / rate)))
        x_old = np.linspace(0.0, 1.0, num=audio.size, endpoint=False)
        x_new = np.linspace(0.0, 1.0, num=target_len, endpoint=False)
        audio = np.interp(x_new, x_old, audio).astype(np.float32)
    return audio


@app.post("/v1/audio/transcriptions")
async def transcribe(
    file: UploadFile = File(...),
    model: str = Form(default=DEFAULT_MODEL),
    language: str | None = Form(default=None),
    prompt: str | None = Form(default=None),
    response_format: str = Form(default="json"),
):
    del model, response_format
    if _model is None:
        return JSONResponse({"error": "model not loaded"}, status_code=503)
    raw = await file.read()
    if not raw:
        return {"text": ""}

    lang = (language or "").strip().lower() or None
    if lang == "auto":
        lang = None

    audio_input = _decode_wav_to_f32_16k(raw)
    if isinstance(audio_input, np.ndarray):
        if audio_input.size == 0:
            return {"text": ""}
        # Add 150 ms silence padding on both ends so short push-to-talk clips
        # do not clip the first syllable ("เปิด") or last word ("Line"/"Chrome").
        pad = 2400  # 150 ms at 16 kHz
        audio_input = np.pad(audio_input, (pad, pad), mode="constant")

    t0 = time.perf_counter()
    segments, info = _model.transcribe(
        audio_input,
        language=lang,
        beam_size=5,
        # Push-to-talk clips are already user-gated; disabling VAD for short
        # recordings prevents clipping the opening word ("เปิด...").
        vad_filter=False,
        initial_prompt=(prompt or DEFAULT_PROMPT),
        condition_on_previous_text=False,
    )
    text = " ".join(seg.text.strip() for seg in segments if seg.text.strip()).strip()
    ms = (time.perf_counter() - t0) * 1000.0
    try:
        print(f"[whisper-local] {ms:.0f}ms lang={info.language} text={text!r}", flush=True)
    except Exception:
        print(f"[whisper-local] {ms:.0f}ms lang={info.language} text={ascii(text)}", flush=True)
    return {"text": text}


def main() -> None:
    uvicorn.run(app, host="127.0.0.1", port=DEFAULT_PORT, log_level="warning")


if __name__ == "__main__":
    main()
