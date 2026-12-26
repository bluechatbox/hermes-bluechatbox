"""Spoken replies as BlueChatBox voice notes. The apps know a voice note by its name ("Voice note 0:12.m4a") and by AAC
sound (audio/mp4); they show an MP3 as music. Hermes's speech usually is MP3, so it's converted here with ffmpeg.
Without ffmpeg the sound still goes out, as an ordinary audio file."""

import asyncio
import logging
import os
import shutil
import tempfile
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

AUDIO = {".mp3", ".m4a", ".aac", ".ogg", ".oga", ".opus", ".wav", ".webm", ".flac"}


def mp4_seconds(b: bytes) -> Optional[float]:
    """Length from an MP4 file's header (``mvhd``), or None when it isn't one."""
    i = b.find(b"mvhd") if b[4:8] == b"ftyp" else -1
    if i < 0 or i + 36 > len(b):
        return None
    if b[i + 4] == 1:
        scale, length = int.from_bytes(b[i + 24:i + 28], "big"), int.from_bytes(b[i + 28:i + 36], "big")
    else:
        scale, length = int.from_bytes(b[i + 16:i + 20], "big"), int.from_bytes(b[i + 20:i + 24], "big")
    s = length / scale if scale else 0
    return s if 0 < s < 86400 else None


def _clock(s: float) -> str:
    t = max(1, round(s))
    return f"{t // 60}:{t % 60:02d}"


async def _to_m4a(data: bytes, ext: str) -> Optional[bytes]:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    with tempfile.TemporaryDirectory(prefix="bcb-voice-") as d:  # only this user can open it
        src, out = os.path.join(d, f"in{ext}"), os.path.join(d, "out.m4a")
        with open(src, "wb") as f:
            f.write(data)
        p = await asyncio.create_subprocess_exec(
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", src, "-vn", "-map_metadata", "-1", "-ac", "1", "-ar", "44100",
            "-c:a", "aac", "-b:a", "48k", "-movflags", "+faststart", out,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        try:
            await asyncio.wait_for(p.wait(), 60)
        except BaseException:
            if p.returncode is None:
                p.kill()
                await p.wait()
            raise
        if p.returncode != 0:
            return None
        with open(out, "rb") as f:
            return f.read()


async def as_voice_note(data: bytes, name: str) -> Optional[Tuple[bytes, str, str]]:
    """(bytes, name, type) of the voice note, or None when it isn't sound or can't be converted here."""
    ext = os.path.splitext(name)[1].lower()
    if ext not in AUDIO:
        return None
    try:
        ready = data if ext == ".m4a" and b"mp4a" in data else await _to_m4a(data, ext)
    except Exception as e:
        logger.info("BlueChatBox: a spoken reply goes out as an audio file (%s)", type(e).__name__)
        return None
    seconds = mp4_seconds(ready) if ready else None
    return (ready, f"Voice note {_clock(seconds)}.m4a", "audio/mp4") if ready and seconds else None
