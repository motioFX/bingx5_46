# -*- coding: utf-8 -*-
"""Standard Japanese voice + text briefing delivery utility for bingx5_46.

Primary TTS:
  AivisSpeech Engine (local CPU mode `--no-use_gpu`)
  Speaker: まい (ノーマル), model UUID e9339137-2ae3-4d41-9394-fb757a7e61e6
  speedScale=1.16, intonationScale=0.95, sentence_pause_sec=0.18

Fallback TTS:
  edge-tts (`ja-JP-NanamiNeural`, `rate="+5%"`) when local AivisSpeech Engine is unavailable.
"""
from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import wave
from pathlib import Path
from typing import Iterable, Sequence

import requests

# --- SSoT Voice Configuration ---
AIVIS_ENGINE_URL = os.environ.get("AIVIS_ENGINE_URL", "http://127.0.0.1:10101")
AIVIS_DEFAULT_EXE = Path(
    os.environ.get(
        "AIVIS_ENGINE_EXE",
        str(Path.home() / "AppData" / "Local" / "AivisSpeech-Engine" / "Windows-x64" / "run.exe"),
    )
)
AIVIS_MODEL_UUID = "e9339137-2ae3-4d41-9394-fb757a7e61e6"  # まい
AIVIS_STYLE_NAME = "ノーマル"
AIVIS_FALLBACK_SPEAKER_ID = 1431611904
AIVIS_SPEED_SCALE = 1.16
AIVIS_INTONATION_SCALE = 0.95
AIVIS_PAUSE_SEC = 0.18

EDGE_TTS_VOICE = "ja-JP-NanamiNeural"
EDGE_TTS_RATE = "+5%"

DISCORD_MAX_TEXT_CHARS = 1900
DISCORD_MAX_MP3_BYTES = int(9.5 * 1024 * 1024)
DEFAULT_CRED_PATH = Path(__file__).resolve().parent / "bingx_credentials.json"


def split_speech_sentences(text: str, max_chars: int = 160) -> list[str]:
    """Split Japanese prose into clean, synthesis-safe sentences without dropping text."""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not cleaned:
        return []

    raw_segments: list[str] = []
    for line in cleaned.split("\n"):
        line = line.strip()
        if not line:
            continue
        # Keep terminal punctuation attached to each sentence
        parts = re.findall(r"[^。！？!?]+[。！？!?]*", line)
        for p in parts:
            s = p.strip()
            if s:
                raw_segments.append(s)

    result: list[str] = []
    for seg in raw_segments:
        if len(seg) <= max_chars:
            result.append(seg)
            continue
        # Sub-split long sentences cleanly at Japanese commas or whitespace
        sub_parts = re.findall(r"[^、,]+[、,]*", seg)
        buf = ""
        for sp in sub_parts:
            if len(buf) + len(sp) <= max_chars:
                buf += sp
            else:
                if buf:
                    result.append(buf.strip())
                    buf = ""
                # Hard-slice only if a single clause itself exceeds max_chars
                while len(sp) > max_chars:
                    result.append(sp[:max_chars].strip())
                    sp = sp[max_chars:]
                buf = sp
        if buf.strip():
            result.append(buf.strip())
    return [s for s in result if s]


def split_discord_text(text: str, max_chars: int = DISCORD_MAX_TEXT_CHARS) -> list[str]:
    """Split markdown/plain text into Discord-safe chunks (<= max_chars each)."""
    if max_chars < 50:
        raise ValueError("max_chars must be >= 50")
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not cleaned:
        return []

    chunks: list[str] = []
    current = ""
    for line in cleaned.split("\n"):
        # Handle single lines longer than max_chars
        if len(line) > max_chars:
            if current:
                chunks.append(current)
                current = ""
            pos = 0
            while pos < len(line):
                chunks.append(line[pos : pos + max_chars])
                pos += max_chars
            continue

        candidate = f"{current}\n{line}" if current else line
        if len(candidate) <= max_chars:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = line
    if current:
        chunks.append(current)
    return chunks


def _get_ffmpeg_exe() -> str:
    try:
        import imageio_ffmpeg  # type: ignore

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        found = shutil.which("ffmpeg")
        if found:
            return found
        raise RuntimeError("ffmpeg not found (install imageio-ffmpeg or ffmpeg)")


def is_aivis_engine_alive(engine_url: str = AIVIS_ENGINE_URL, timeout: float = 3.0) -> bool:
    try:
        r = requests.get(f"{engine_url}/speakers", timeout=timeout)
        return r.status_code == 200
    except Exception:
        return False


def ensure_aivis_engine_running(
    engine_url: str = AIVIS_ENGINE_URL,
    exe_path: Path = AIVIS_DEFAULT_EXE,
    startup_timeout: float = 45.0,
) -> bool:
    """Return True if AivisSpeech Engine is reachable, auto-starting it in CPU mode if available."""
    if is_aivis_engine_alive(engine_url):
        return True
    if not exe_path.exists():
        return False

    creation_flags = 0
    if sys.platform == "win32":
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)

    try:
        subprocess.Popen(
            [str(exe_path), "--host", "127.0.0.1", "--port", "10101", "--no-use_gpu", "--output_log_utf8"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creation_flags,
        )
    except Exception:
        return False

    deadline = time.time() + startup_timeout
    while time.time() < deadline:
        if is_aivis_engine_alive(engine_url, timeout=2.0):
            return True
        time.sleep(1.5)
    return False


def _ensure_aivis_model_and_speaker_id(
    engine_url: str = AIVIS_ENGINE_URL,
    model_uuid: str = AIVIS_MODEL_UUID,
    style_name: str = AIVIS_STYLE_NAME,
    fallback_speaker_id: int = AIVIS_FALLBACK_SPEAKER_ID,
) -> int:
    r = requests.get(f"{engine_url}/aivm_models", timeout=15)
    r.raise_for_status()
    models = r.json()
    if model_uuid not in models:
        dl_url = f"https://api.aivis-project.com/v1/aivm-models/{model_uuid}/download?model_type=AIVMX"
        inst = requests.post(f"{engine_url}/aivm_models/install", files={"url": (None, dl_url)}, timeout=300)
        inst.raise_for_status()
        r = requests.get(f"{engine_url}/aivm_models", timeout=15)
        r.raise_for_status()
        models = r.json()

    model_info = models.get(model_uuid, {})
    target_sp_uuids = {sp["uuid"] for sp in model_info.get("manifest", {}).get("speakers", [])}
    sp_res = requests.get(f"{engine_url}/speakers", timeout=15)
    sp_res.raise_for_status()
    for sp in sp_res.json():
        if sp.get("speaker_uuid") in target_sp_uuids:
            for st in sp.get("styles", []):
                if st.get("name") == style_name:
                    return int(st["id"])
            if sp.get("styles"):
                return int(sp["styles"][0]["id"])
    return int(fallback_speaker_id)


def synthesize_aivis_mp3(
    speech_text: str,
    out_mp3: Path,
    *,
    engine_url: str = AIVIS_ENGINE_URL,
    model_uuid: str = AIVIS_MODEL_UUID,
    style_name: str = AIVIS_STYLE_NAME,
    speed: float = AIVIS_SPEED_SCALE,
    intonation: float = AIVIS_INTONATION_SCALE,
    pause_sec: float = AIVIS_PAUSE_SEC,
    unload_after: bool = True,
) -> tuple[Path, float]:
    """Synthesize speech_text to MP3 via AivisSpeech Engine. Returns (mp3_path, duration_sec)."""
    sentences = split_speech_sentences(speech_text)
    if not sentences:
        raise ValueError("speech_text is empty")

    speaker_id = _ensure_aivis_model_and_speaker_id(engine_url, model_uuid, style_name)
    pcm_chunks: list[bytes] = []
    params = None
    total_frames = 0
    framerate = 44100

    try:
        for sent in sentences:
            q = requests.post(
                f"{engine_url}/audio_query",
                params={"text": sent, "speaker": speaker_id},
                timeout=60,
            )
            q.raise_for_status()
            query = q.json()
            query["speedScale"] = speed
            query["intonationScale"] = intonation

            syn = requests.post(
                f"{engine_url}/synthesis",
                params={"speaker": speaker_id},
                json=query,
                timeout=120,
            )
            syn.raise_for_status()

            with wave.open(io.BytesIO(syn.content), "rb") as wf:
                if params is None:
                    params = wf.getparams()
                    framerate = wf.getframerate()
                nframes = wf.getnframes()
                pcm_chunks.append(wf.readframes(nframes))
                total_frames += nframes
                pause_frames = int(framerate * pause_sec)
                if pause_frames > 0:
                    pcm_chunks.append(b"\x00" * (pause_frames * wf.getsampwidth() * wf.getnchannels()))
                    total_frames += pause_frames
    finally:
        if unload_after:
            try:
                requests.post(f"{engine_url}/aivm_models/{model_uuid}/unload", timeout=15)
            except Exception:
                pass

    out_mp3.parent.mkdir(parents=True, exist_ok=True)
    wav_path = out_mp3.with_suffix(".wav")
    with wave.open(str(wav_path), "wb") as out_w:
        out_w.setparams(params)
        for ch in pcm_chunks:
            out_w.writeframes(ch)

    ffmpeg_exe = _get_ffmpeg_exe()
    try:
        for bitrate in ("128k", "96k", "64k"):
            subprocess.run(
                [ffmpeg_exe, "-y", "-i", str(wav_path), "-codec:a", "libmp3lame", "-b:a", bitrate, str(out_mp3)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if out_mp3.stat().st_size <= DISCORD_MAX_MP3_BYTES:
                break
    finally:
        wav_path.unlink(missing_ok=True)

    return out_mp3, total_frames / float(framerate)


def synthesize_edge_tts_mp3(
    speech_text: str,
    out_mp3: Path,
    *,
    voice: str = EDGE_TTS_VOICE,
    rate: str = EDGE_TTS_RATE,
) -> Path:
    """Fallback synthesizer using edge-tts."""
    import edge_tts  # type: ignore

    out_mp3.parent.mkdir(parents=True, exist_ok=True)

    async def _run() -> None:
        comm = edge_tts.Communicate(speech_text, voice=voice, rate=rate)
        await comm.save(str(out_mp3))

    asyncio.run(_run())
    return out_mp3


def synthesize_briefing_mp3(
    speech_text: str,
    out_mp3: Path,
    *,
    prefer_aivis: bool = True,
    engine_url: str = AIVIS_ENGINE_URL,
) -> tuple[Path, str]:
    """Synthesize briefing MP3 using AivisSpeech (Mai 1.16x) with automatic edge-tts fallback.

    Returns (mp3_path, backend_label).
    """
    if prefer_aivis and ensure_aivis_engine_running(engine_url=engine_url):
        try:
            mp3_path, dur = synthesize_aivis_mp3(speech_text, out_mp3, engine_url=engine_url)
            return mp3_path, f"AivisSpeech まい（1.16倍 / {dur:.1f}秒）"
        except Exception as exc:
            print(f"[WARN] AivisSpeech failed ({type(exc).__name__}), falling back to edge-tts", file=sys.stderr)

    mp3_path = synthesize_edge_tts_mp3(speech_text, out_mp3)
    return mp3_path, f"edge-tts ({EDGE_TTS_VOICE}, {EDGE_TTS_RATE})"


def load_webhook_url(cred_path: Path = DEFAULT_CRED_PATH, webhook_key: str = "test4_backtest") -> str:
    creds = json.loads(cred_path.read_text(encoding="utf-8"))
    url = creds.get("webhooks", {}).get(webhook_key, "")
    if not url:
        raise KeyError(f"Webhook key '{webhook_key}' not found in credentials")
    return url


def send_briefing_to_discord(
    mp3_path: Path,
    audio_caption: str,
    body_text: str,
    *,
    cred_path: Path = DEFAULT_CRED_PATH,
    webhook_key: str = "test4_backtest",
) -> list[int]:
    """Send MP3 + chunked text to Discord via UTF-8 payload_json without ever logging the webhook URL."""
    webhook_url = load_webhook_url(cred_path=cred_path, webhook_key=webhook_key)
    statuses: list[int] = []

    with mp3_path.open("rb") as fh:
        r_audio = requests.post(
            webhook_url,
            data={"payload_json": json.dumps({"content": audio_caption}, ensure_ascii=False)},
            files={"file": (mp3_path.name, fh, "audio/mpeg")},
            timeout=60,
        )
    if r_audio.status_code >= 400:
        raise RuntimeError(f"Discord audio post failed with HTTP {r_audio.status_code}")
    statuses.append(r_audio.status_code)

    for chunk in split_discord_text(body_text):
        r_txt = requests.post(
            webhook_url,
            data={"payload_json": json.dumps({"content": chunk}, ensure_ascii=False)},
            timeout=30,
        )
        if r_txt.status_code >= 400:
            raise RuntimeError(f"Discord text post failed with HTTP {r_txt.status_code}")
        statuses.append(r_txt.status_code)
    return statuses


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Synthesize and send a Discord voice+text briefing.")
    parser.add_argument("--speech-file", type=Path, required=True, help="UTF-8 text file to read aloud")
    parser.add_argument("--text-file", type=Path, required=True, help="UTF-8 Discord text body file")
    parser.add_argument("--out-mp3", type=Path, required=True, help="Destination MP3 path")
    parser.add_argument("--caption", type=str, required=True, help="Caption shown with MP3 attachment")
    parser.add_argument("--webhook-key", type=str, default="test4_backtest")
    parser.add_argument("--cred-path", type=Path, default=DEFAULT_CRED_PATH)
    parser.add_argument("--no-send", action="store_true", help="Only synthesize MP3 without posting to Discord")
    args = parser.parse_args(argv)

    speech_text = args.speech_file.read_text(encoding="utf-8")
    body_text = args.text_file.read_text(encoding="utf-8")

    mp3_path, backend = synthesize_briefing_mp3(speech_text, args.out_mp3)
    size_kb = mp3_path.stat().st_size / 1024.0
    print(f"Synthesized via {backend}: {mp3_path.name} ({size_kb:.0f} KB)")

    if not args.no_send:
        statuses = send_briefing_to_discord(
            mp3_path,
            f"{args.caption}\n（音声: `{backend}`）",
            body_text,
            cred_path=args.cred_path,
            webhook_key=args.webhook_key,
        )
        print(f"Discord delivery OK: {len(statuses)} posts, HTTP {statuses}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
