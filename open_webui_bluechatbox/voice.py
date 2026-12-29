"""Spoken answers as BlueChatBox voice notes. The apps know a voice note by its name ("Voice note 0:12.m4a") and by AAC
sound (audio/mp4), so what Open WebUI's text-to-speech makes (usually MP3) is converted with ffmpeg. Without ffmpeg the
sound still goes out, as an ordinary audio file.
"""

from __future__ import annotations

import asyncio
import re
import shutil
import tempfile
from pathlib import Path

MAX_SPOKEN = 3000


def speakable(text: str) -> str:
    """An answer without what doesn't read well aloud: code, links' addresses, markup."""
    t = re.sub(r"```.*?```", " ", text or "", flags=re.S)
    t = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"https?://\S+", "", t)
    t = re.sub(r"^\s*(?:[-*•]|#{1,6})\s+", "", t, flags=re.M)
    t = re.sub(r"[*_`~|>]+", "", t)
    t = re.sub(r"[ \t]+", " ", re.sub(r"\n{2,}", "\n", t)).strip()
    if len(t) > MAX_SPOKEN:
        t = t[:MAX_SPOKEN].rsplit(". ", 1)[0] + "."
    return t


def mp4_seconds(b: bytes) -> float | None:
    """Length from an MP4 file's header (mvhd), or None when it isn't one."""
    i = b.find(b"mvhd")
    if len(b) < 12 or b[4:8] != b"ftyp" or i < 0 or i + 36 > len(b):
        return None
    v1 = b[i + 4] == 1
    at = i + (24 if v1 else 16)
    scale = int.from_bytes(b[at:at + 4], "big")
    length = int.from_bytes(b[at + 4:at + (12 if v1 else 8)], "big")
    s = length / scale if scale else 0
    return s if 0 < s < 86400 else None


def _clock(s: float) -> str:
    t = max(1, round(s))
    return f"{t // 60}:{t % 60:02d}"


async def _to_m4a(data: bytes) -> bytes | None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    with tempfile.TemporaryDirectory(prefix="bcb-voice-") as d:  # only this user can open it
        src, out = Path(d) / "in", Path(d) / "out.m4a"
        src.write_bytes(data)
        p = await asyncio.create_subprocess_exec(
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(src), "-vn", "-map_metadata", "-1", "-ac", "1",
            "-ar", "44100", "-c:a", "aac", "-b:a", "48k", "-movflags", "+faststart", str(out),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        try:
            await asyncio.wait_for(p.wait(), 60)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            p.kill()
            raise
        return out.read_bytes() if out.exists() else None


async def voice_note(data: bytes, mime: str) -> tuple[bytes, str, str]:
    """(bytes, file name, type) for a sound from Open WebUI's text-to-speech."""
    try:
        ready = await _to_m4a(data)
    except (OSError, asyncio.TimeoutError):
        ready = None
    seconds = mp4_seconds(ready) if ready else None
    if ready and seconds:
        return ready, f"Voice note {_clock(seconds)}.m4a", "audio/mp4"
    return data, "answer.wav" if "wav" in mime else "answer.mp3", mime or "audio/mpeg"
