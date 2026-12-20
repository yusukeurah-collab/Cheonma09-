"""Watermark for files produced OUTSIDE the local FFmpeg pipeline.

FreeConvert (and CloudConvert) compress or hardsub the video in the cloud and
we only get the finished file back, so the watermark cannot be part of that
encode. This module adds it afterwards with one local FFmpeg pass, using the
very same filters as the local encodes (bot.services.ffmpeg), so the result
looks identical wherever the video was produced.

The pass re-encodes the video (fast preset, audio is copied). It never raises:
if anything goes wrong the original file is kept and delivery continues.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from bot.services.encoding import EncodePlan
from bot.services.ffmpeg import WATERMARK_POSITIONS, build_video_filter
from bot.services.gpu import gpu_status

log = logging.getLogger(__name__)

_TIMEOUT_S = 2 * 3600
_X264_PRESETS = ("ultrafast", "superfast", "veryfast", "faster", "fast",
                 "medium")


def _speed_from_env() -> tuple[str, int]:
    """(x264 preset, crf). Defaults favour speed: ultrafast is about 2-3x
    quicker than veryfast, at the price of a somewhat bigger file."""
    preset = (os.environ.get("WATERMARK_PRESET") or "ultrafast").strip().lower()
    if preset not in _X264_PRESETS:
        preset = "ultrafast"
    try:
        crf = int(os.environ.get("WATERMARK_CRF") or 24)
    except ValueError:
        crf = 24
    return preset, min(35, max(16, crf))


def _use_gpu() -> bool:
    """Try NVENC when an NVIDIA GPU is present (Colab GPU runtime), unless
    WATERMARK_GPU=0. WATERMARK_GPU=1 forces the attempt. Falls back to x264."""
    mode = (os.environ.get("WATERMARK_GPU") or "auto").strip().lower()
    if mode in ("0", "off", "no", "false"):
        return False
    if mode in ("1", "on", "yes", "true"):
        return True
    return shutil.which("nvidia-smi") is not None


@dataclass(frozen=True, slots=True)
class WatermarkSettings:
    text: str = ""
    image: str = ""
    position: str = "tr"
    opacity: float = 0.6
    text_size: float = 4.0
    logo_width: float = 15.0
    font: str = ""

    @property
    def enabled(self) -> bool:
        return bool(self.text or self.image)

    @classmethod
    def from_config(cls, cfg) -> "WatermarkSettings":
        return cls(
            text=cfg.watermark_text, image=cfg.watermark_image,
            position=cfg.watermark_position, opacity=cfg.watermark_opacity,
            text_size=cfg.watermark_text_size,
            logo_width=cfg.watermark_logo_width, font=cfg.watermark_font,
        )

    @classmethod
    def from_env(cls) -> "WatermarkSettings":
        """Same variables and defaults as Config.load()."""
        from bot.config import _find_default_font

        def num(name: str, default: float, lo: float, hi: float) -> float:
            try:
                return min(hi, max(lo, float(os.environ.get(name, "") or default)))
            except ValueError:
                return default

        text = " ".join((os.environ.get("WATERMARK_TEXT") or "").split())
        image = os.environ.get("WATERMARK_IMAGE", "").strip()
        if image and not Path(image).is_file():
            image = ""
        position = (os.environ.get("WATERMARK_POSITION") or "tr").strip().lower()
        if position not in WATERMARK_POSITIONS:
            position = "tr"
        font = os.environ.get("WATERMARK_FONT", "").strip()
        if font and not Path(font).is_file():
            font = ""
        if text and not font:
            font = _find_default_font()
        return cls(
            text=text, image=image, position=position,
            opacity=num("WATERMARK_OPACITY", 0.6, 0.05, 1.0),
            text_size=num("WATERMARK_SIZE", 4.0, 1.0, 20.0),
            logo_width=num("WATERMARK_LOGO_WIDTH", 15.0, 3.0, 60.0),
            font=font,
        )


async def _probe(path: str, ffprobe: str) -> tuple[int, int, float]:
    """(width, height, duration_s) of the first video stream."""
    proc = await asyncio.create_subprocess_exec(
        ffprobe, "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height:format=duration",
        "-of", "json", path,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    out, _ = await proc.communicate()
    data = json.loads(out or b"{}")
    streams = data.get("streams") or []
    if not streams:
        return 0, 0, 0.0
    try:
        dur = float((data.get("format") or {}).get("duration") or 0)
    except ValueError:
        dur = 0.0
    return int(streams[0].get("width") or 0), int(streams[0].get("height") or 0), dur


async def _read_progress(stream, duration: float, cb) -> None:
    """Parse `ffmpeg -progress pipe:1` and report (pct, info) to `cb`."""
    block: dict[str, str] = {}
    while True:
        line = await stream.readline()
        if not line:
            return
        key, _, val = line.decode(errors="ignore").strip().partition("=")
        block[key] = val
        if key != "progress":
            continue
        if cb and duration > 0:
            try:
                t_us = int(block.get("out_time_us") or block.get("out_time_ms") or 0)
                size = int(block.get("total_size") or 0)
            except ValueError:
                t_us, size = 0, 0
            pct = min(99.0, max(0.0, t_us / 1e6 / duration * 100))
            try:
                await cb(pct, {"speed": (block.get("speed") or "").strip(),
                               "fps": (block.get("fps") or "").strip(),
                               "size": size})
            except Exception:  # noqa: BLE001 — UI errors never stop the encode
                pass
        block = {}


async def apply_watermark(path: str | Path, settings: WatermarkSettings, *,
                          ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe",
                          progress_cb=None) -> str:
    """Burn the watermark into `path` (replaced in place). Returns the path.

    No-op when disabled. On any failure the original file is left untouched.
    `progress_cb(pct, info)` (optional, async) gets the encode progress with
    info = {"speed": "20.2x", "fps": "485", "size": bytes_written}.
    """
    path = str(path)
    if not settings.enabled or not os.path.isfile(path):
        return path
    tmp = path + ".wm" + (Path(path).suffix or ".mp4")
    try:
        width, height, duration = await _probe(path, ffprobe)
        if not width or not height:
            log.warning("watermark skipped: no video stream in %s", path)
            return path
        plan = EncodePlan(
            video_codec="libx264", pix_fmt="yuv420p",
            wm_text=settings.text, wm_image=settings.image,
            wm_position=settings.position, wm_opacity=settings.opacity,
            wm_text_size_pct=settings.text_size,
            wm_logo_width_pct=settings.logo_width, wm_font=settings.font,
            wm_out_width=width, wm_out_height=height,
        )
        vf = build_video_filter(plan)
        preset, crf = _speed_from_env()
        x264 = ["-c:v", "libx264", "-preset", preset, "-crf", str(crf),
                "-threads", "0"]
        nvenc = ["-c:v", "h264_nvenc", "-preset", "p1", "-cq", str(crf + 1),
                 "-b:v", "0"]
        attempts = ([nvenc] if _use_gpu() else []) + [x264]

        err = b""
        for video_args in attempts:
            cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostats",
                   "-progress", "pipe:1", "-y",
                   "-i", path, "-map", "0:v:0", "-map", "0:a?", "-map", "0:s?",
                   "-vf", vf, *video_args, "-pix_fmt", "yuv420p",
                   "-c:a", "copy", "-c:s", "copy",
                   "-movflags", "+faststart", tmp]
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE)
            prog = asyncio.ensure_future(
                _read_progress(proc.stdout, duration, progress_cb))
            errt = asyncio.ensure_future(proc.stderr.read())
            try:
                await asyncio.wait_for(proc.wait(), _TIMEOUT_S)
            except asyncio.TimeoutError:
                proc.kill()
                raise RuntimeError("watermark pass timed out")
            except asyncio.CancelledError:      # user pressed ❌ Annuler
                proc.kill()
                raise
            finally:
                for t in (prog, errt):
                    if not t.done():
                        try:
                            await asyncio.wait_for(asyncio.shield(t), 5)
                        except Exception:  # noqa: BLE001
                            t.cancel()
            err = errt.result() if errt.done() and not errt.cancelled() else b""
            if (proc.returncode == 0 and os.path.isfile(tmp)
                    and os.path.getsize(tmp) > 0):
                break
            log.info("watermark attempt with %s failed, trying next",
                     video_args[1])
        else:
            raise RuntimeError((err or b"").decode(errors="replace")[-300:])
        os.replace(tmp, path)
        return path
    except Exception as exc:  # noqa: BLE001 — never block delivery
        log.warning("watermark failed (%s): keeping the original file", exc)
        return path
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


# ── One-pass "simple MP4" conversion (watermark in the same encode) ──────
_ENC_SEM: "asyncio.Semaphore | None" = None


def encode_slot() -> "asyncio.Semaphore":
    """Shared limit for /watermark and /cloud_watermark encodes (MP4_CONCURRENT_ENCODES,
    default 1): on Colab's 2 CPU cores two parallel encodes are each twice as
    slow, so extra jobs wait their turn instead."""
    global _ENC_SEM
    if _ENC_SEM is None:
        try:
            n = int(os.environ.get("MP4_CONCURRENT_ENCODES") or 1)
        except ValueError:
            n = 1
        _ENC_SEM = asyncio.Semaphore(max(1, n))
    return _ENC_SEM


_MP4_AUDIO_COPY = ("aac", "mp3", "ac3", "eac3")


async def _probe_streams(path: str, ffprobe: str) -> dict:
    proc = await asyncio.create_subprocess_exec(
        ffprobe, "-v", "error", "-show_entries",
        "stream=codec_type,codec_name,pix_fmt,width,height:stream_tags=language,title:format=duration",
        "-of", "json", path,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    out, _ = await proc.communicate()
    return json.loads(out or b"{}")


async def encode_mp4(src: str, dst: str, settings: WatermarkSettings, *,
                     max_height: int | None = None, ffmpeg: str = "ffmpeg",
                     ffprobe: str = "ffprobe", progress_cb=None,
                     on_engine=None) -> str:
    """Convert any video to a plain MP4 (H.264 + AAC) and burn the watermark
    in the SAME encode. Raises RuntimeError on failure (unlike apply_watermark).

    - first video stream + ONE audio stream (the French one when several voices), no subtitles/chapters;
    - audio is copied when already MP4-compatible, otherwise AAC 192k;
    - video is stream-copied when nothing needs to change (H.264 8-bit, no
      watermark, no resize), which makes the conversion almost instant;
    - `max_height` only ever shrinks the picture.
    - uses the GPU (NVENC + CUDA decoding) when FFmpeg can really use it,
      otherwise x264 on the CPU; `on_engine(label)` is awaited at the start of
      each attempt so the UI can show what is running. Returns the label of
      the engine that succeeded.
    """
    data = await _probe_streams(src, ffprobe)
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    audio = audios[0] if audios else None
    # Several voices → keep the French one only (copy / AAC, no extra cost).
    from types import SimpleNamespace
    from bot.services.audio_pick import should_filter
    fr_idx = should_filter([SimpleNamespace(
        language=(a.get("tags") or {}).get("language", ""),
        title=(a.get("tags") or {}).get("title", "")) for a in audios])
    audio_pos = fr_idx or 0
    if fr_idx is not None:
        audio = audios[fr_idx]
    if not video or not video.get("width"):
        raise RuntimeError("Aucun flux vidéo dans ce fichier.")
    try:
        duration = float((data.get("format") or {}).get("duration") or 0)
    except ValueError:
        duration = 0.0
    width, height = int(video["width"]), int(video["height"])

    shrink = bool(max_height) and height > int(max_height)
    out_w, out_h = width, height
    if shrink:
        out_h = int(max_height)
        out_w = max(2, round(width * out_h / height / 2) * 2)

    wm_on = settings.enabled
    copy_video = (not wm_on and not shrink and video.get("codec_name") == "h264"
                  and (video.get("pix_fmt") or "yuv420p") in ("yuv420p", "yuvj420p"))
    plan = EncodePlan(
        video_codec="libx264", pix_fmt="yuv420p",
        width=out_w if shrink else None, height=out_h if shrink else None,
        wm_text=settings.text, wm_image=settings.image,
        wm_position=settings.position, wm_opacity=settings.opacity,
        wm_text_size_pct=settings.text_size,
        wm_logo_width_pct=settings.logo_width, wm_font=settings.font,
        wm_out_width=out_w, wm_out_height=out_h)

    maps = ["-map", "0:v:0"] + (["-map", f"0:a:{audio_pos}"] if audio else [])
    acodec = (audio or {}).get("codec_name") or ""
    audio_args = ([] if not audio else
                  ["-c:a", "copy"] if acodec in _MP4_AUDIO_COPY else
                  ["-c:a", "aac", "-b:a", "192k", "-ac", "2"])
    common = ["-sn", "-dn", "-map_chapters", "-1", "-map_metadata", "-1"]

    # attempts: (label, input options, video args)
    if copy_video:
        attempts = [("Copie directe (sans réencodage)", [], ["-c:v", "copy"])]
        vf_args: list[str] = []
    else:
        preset, crf = _speed_from_env()
        x264 = ["-c:v", "libx264", "-preset", preset, "-crf", str(crf),
                "-threads", "0", "-pix_fmt", "yuv420p"]
        attempts = []
        gpu = await gpu_status(ffmpeg)
        if gpu.nvenc_ok:
            nvenc = ["-c:v", "h264_nvenc", "-preset", "p1", "-rc", "vbr",
                     "-cq", str(crf + 2), "-b:v", "0", "-pix_fmt", "yuv420p"]
            attempts += [(gpu.label, ["-hwaccel", "cuda"], nvenc),
                         (gpu.label, [], nvenc)]
        attempts.append((f"CPU x264 · {preset}", [], x264))
        vf_args = ["-vf", build_video_filter(plan)]

    tmp = dst + ".part.mp4"
    err = b""
    try:
        for label, in_opts, video_args in attempts:
            if on_engine:
                try:
                    await on_engine(label)
                except Exception:  # noqa: BLE001
                    pass
            cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostats",
                   "-progress", "pipe:1", "-y", *in_opts, "-i", src, *maps,
                   *common, *vf_args, *video_args, *audio_args,
                   "-movflags", "+faststart", tmp]
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE)
            prog = asyncio.ensure_future(
                _read_progress(proc.stdout, duration, progress_cb))
            errt = asyncio.ensure_future(proc.stderr.read())
            try:
                await proc.wait()
            except asyncio.CancelledError:        # ❌ Annuler
                proc.kill()
                raise
            finally:
                for t in (prog, errt):
                    if not t.done():
                        try:
                            await asyncio.wait_for(asyncio.shield(t), 5)
                        except Exception:  # noqa: BLE001
                            t.cancel()
            err = errt.result() if errt.done() and not errt.cancelled() else b""
            if (proc.returncode == 0 and os.path.isfile(tmp)
                    and os.path.getsize(tmp) > 0):
                os.replace(tmp, dst)
                return label
            log.info("mp4 encode attempt (%s) failed, trying next: %s",
                     label, (err or b"").decode(errors="replace")[-160:])
        raise RuntimeError("Conversion MP4 échouée : "
                           + (err or b"").decode(errors="replace")[-300:])
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
