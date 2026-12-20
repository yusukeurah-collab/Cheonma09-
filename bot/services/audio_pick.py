"""Automatic French-audio selection for files that carry several voices.

Pure helpers (`pick_french_audio`) plus one fast stream-copy remux
(`keep_only_audio`). No re-encoding is ever done here: the chosen audio track is
copied bit-for-bit, so even a multi-GB file is processed in seconds.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from pathlib import Path
from typing import Sequence

log = logging.getLogger(__name__)

# ISO 639-1/2 codes (and a few BCP-47 variants) that mean "French".
_FR_CODES = {"fr", "fre", "fra", "french", "francais", "français"}
# Track titles that mean French even when the language tag is missing ("und").
_FR_TITLE = re.compile(
    r"\b(fran[cç]ais|french|truefrench|vff|vfq|vfi|vfb|vf)\b", re.IGNORECASE)
# Tracks to avoid when several French ones exist (commentary, audio description).
_BAD_TITLE = re.compile(
    r"comment|audio[\s_-]*desc|descriptive|\bad\b|karaoke|sdh", re.IGNORECASE)


def _is_french(language: str, title: str) -> bool:
    lang = (language or "").strip().lower().replace("_", "-")
    if lang.split("-")[0] in _FR_CODES:
        return True
    return bool(_FR_TITLE.search(title or ""))


def pick_french_audio(audio: Sequence) -> int | None:
    """Position (0-based, among the AUDIO streams) of the French track.

    `audio` is `MediaInfo.audio` (objects with `.language` and `.title`).
    Returns None when no track is French, so callers keep their default.
    A normal French track is preferred over commentary / audio description.
    """
    french = [i for i, a in enumerate(audio)
              if _is_french(getattr(a, "language", ""), getattr(a, "title", ""))]
    if not french:
        return None
    for i in french:
        if not _BAD_TITLE.search(getattr(audio[i], "title", "") or ""):
            return i
    return french[0]


def should_filter(audio: Sequence) -> int | None:
    """Index of the French track, but only when there are SEVERAL audio tracks
    (nothing to filter on a single-voice file)."""
    if len(audio) < 2:
        return None
    return pick_french_audio(audio)


async def keep_only_audio(src: str | Path, dst: str | Path, audio_index: int, *,
                          ffmpeg: str = "ffmpeg", keep_subs: bool = True) -> bool:
    """Stream-copy `src` to `dst` keeping the video, ONE audio track and (for
    Matroska) the subtitles/fonts. Returns True on success; on any failure the
    partial output is removed and False is returned (caller keeps the original).
    """
    src, dst = str(src), str(dst)
    is_mkv = Path(dst).suffix.lower() in (".mkv", ".mka", ".webm")
    maps = ["-map", "0:v?", "-map", f"0:a:{audio_index}"]
    if is_mkv and keep_subs:
        maps += ["-map", "0:s?", "-map", "0:t?"]
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
           "-i", src, *maps, "-c", "copy", "-map_chapters", "0"]
    if Path(dst).suffix.lower() in (".mp4", ".m4v", ".mov"):
        cmd += ["-movflags", "+faststart"]
    cmd.append(dst)
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    try:
        _, err = await proc.communicate()
    except asyncio.CancelledError:
        proc.kill()
        _remove(dst)
        raise
    if proc.returncode == 0 and os.path.isfile(dst) and os.path.getsize(dst) > 0:
        return True
    log.warning("French-audio remux failed: %s",
                (err or b"").decode(errors="replace")[-200:])
    _remove(dst)
    return False


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass
