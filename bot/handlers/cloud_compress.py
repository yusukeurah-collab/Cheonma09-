"""/ccompress — cloud compression via FreeConvert.

Place this file in bot/handlers/cloud_compress.py
(app.py loads every module of bot.handlers as a pyrogram plugin.)

Usage:
  1) Reply to a video with:   /ccompress 480 small
     or send a video with the caption:   /ccompress 480 small
  2) Or with a direct link:   /ccompress https://site.com/video.mkv 480 small

Options (any order): 360 | 480 | 720 | 1080 | orig   and   fast | balanced | small | best

Env vars: FC_COMPRESSE or FC_API_KEYS, (optional) CLOUDCONVERT_API_KEYS,
          OWNER_ID, OWNER_ONLY, AUTHORIZED_USERS, DOWNLOAD_DIR
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import tempfile
import time
from urllib.parse import unquote, urlparse

from pyrogram import Client, filters
from pyrogram.types import Message

from bot.services import freeconvert as fc
from bot.services.cloudconvert import compress_with_fallback
from bot.services.smart_rename import build_final_name, resolution_label

log = logging.getLogger(__name__)

SIZES = {
    "360": (640, 360),
    "480": (854, 480),
    "720": (1280, 720),
    "1080": (1920, 1080),
    "orig": None,
}
PROFILES = {"fast", "balanced", "small", "best"}

USAGE = (
    "☁️ Compression FreeConvert\n\n"
    "• Réponds à une vidéo avec :\n/ccompress 480 small\n\n"
    "• Ou avec un lien direct :\n/ccompress https://site.com/video.mkv 480 small\n\n"
    "Tailles : 360 · 480 · 720 · 1080 · orig\n"
    "Profils : fast · balanced · small · best"
)


def _allowed(user_id: int) -> bool:
    owner = os.environ.get("OWNER_ID", "").strip()
    if user_id and str(user_id) == owner:
        return True
    if os.environ.get("OWNER_ONLY", "0") in ("1", "true", "True"):
        return False
    users = [u for u in re.split(r"[,\s]+", os.environ.get("AUTHORIZED_USERS", "")) if u]
    return not users or str(user_id) in users


def _source_name(url: str) -> str:
    name = os.path.basename(unquote(urlparse(url).path)) or "video.mp4"
    return name if "." in name else name + ".mp4"


def _find_media(message: Message):
    """Video (or video-like document) in the message or in the replied message."""
    for msg in (message, message.reply_to_message):
        if not msg:
            continue
        if msg.video:
            return msg.video
        if msg.animation:
            return msg.animation
        doc = msg.document
        if doc and (doc.mime_type or "").startswith("video/"):
            return doc
    return None


async def _run(*cmd: str) -> str:
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    out, _ = await proc.communicate()
    return out.decode(errors="ignore")


async def _video_meta(path: str, work: str):
    """Duration, width, height and a thumbnail, so Telegram shows a proper video."""
    duration = width = height = 0
    thumb = None
    try:
        out = await _run("ffprobe", "-v", "error", "-select_streams", "v:0",
                         "-show_entries", "stream=width,height:format=duration",
                         "-of", "default=nw=1", path)
        for line in out.splitlines():
            key, _, val = line.partition("=")
            try:
                if key == "width":
                    width = int(val)
                elif key == "height":
                    height = int(val)
                elif key == "duration":
                    duration = int(float(val))
            except ValueError:
                pass
        thumb_path = os.path.join(work, "thumb.jpg")
        await _run("ffmpeg", "-y", "-ss", str(max(1, duration // 10)), "-i", path,
                   "-frames:v", "1", "-vf", "scale=320:-2", thumb_path)
        if os.path.exists(thumb_path):
            thumb = thumb_path
    except Exception as exc:  # noqa: BLE001
        log.warning("video meta failed: %s", exc)
    return duration, width, height, thumb


async def _fc_compress_file(api_keys: str, local_path: str, dest_dir: str, *,
                            profile: str, resize, process_cb, download_cb) -> str:
    """Upload a local file to FreeConvert, compress it, download the result."""
    api_key = await fc.pick_working_key(fc.parse_api_keys(api_keys))
    cfg = fc.QUALITY_PROFILES[fc.normalize_quality_profile(profile)]
    name = os.path.basename(local_path)
    input_format = os.path.splitext(name)[1].lstrip(".").lower() or "mp4"
    suffix = resolution_label(resize[1]) if resize else None
    out_name = build_final_name(name, override_quality=suffix, output_ext="mp4")
    out_path = os.path.join(dest_dir, out_name)

    payload = fc._create_upload_multi_convert_payload(
        input_format=input_format, output_format="mp4",
        qualities={"x": resize}, output_filenames={"x": out_name},
        crf=cfg.crf, speed=cfg.speed,
    )
    job = await fc._post_job(api_key, payload)
    job_id = job.get("id", "?")

    try:
        # The upload form may need a moment to appear on the import task.
        form = None
        for _ in range(30):
            task = fc._find_task(job, "import-video")
            form = ((task or {}).get("result") or {}).get("form")
            if form:
                break
            await asyncio.sleep(2)
            job = await fc._job_status(api_key, job_id)
        if not form:
            raise RuntimeError("FreeConvert n'a pas renvoyé de formulaire d'upload.")

        await fc._upload_file(form["url"], form.get("parameters") or {}, local_path)
        job = await fc._wait_for_job(api_key, job_id, process_cb,
                                     ready=lambda j: fc._multi_ready(j, ["x"]))
    except BaseException:
        await fc._delete_job(api_key, job_id)
        raise

    export = fc._find_task(job, "export_x")
    url = fc._task_export_url(export) if export else ""
    if not url:
        raise RuntimeError("FreeConvert: pas de fichier exporté — " + fc._task_problem(job, "x"))
    return await fc._download_file(url, out_path, download_cb)


@Client.on_message(filters.command("ccompress") & filters.private)
async def ccompress_cmd(client: Client, message: Message) -> None:
    user_id = message.from_user.id if message.from_user else 0
    if not _allowed(user_id):
        await message.reply_text("⛔ Accès refusé.")
        return

    text = message.text or message.caption or ""
    args = text.split()[1:]
    url = next((a for a in args if a.startswith(("http://", "https://"))), "")
    media = None if url else _find_media(message)
    if not url and not media:
        await message.reply_text(USAGE)
        return
    size_key = next((a.lower() for a in args if a.lower() in SIZES), "orig")
    profile = next((a.lower() for a in args if a.lower() in PROFILES), "balanced")

    fc_keys = os.environ.get("FC_COMPRESSE") or os.environ.get("FC_API_KEYS", "")
    cc_keys = os.environ.get("CLOUDCONVERT_API_KEYS", "")
    if not fc_keys and not (url and cc_keys):
        await message.reply_text("❌ Aucune clé FreeConvert configurée (FC_COMPRESSE / FC_API_KEYS).")
        return

    status = await message.reply_text("☁️ Préparation…")
    last_edit = 0.0

    async def progress(pct: float, text: str) -> None:
        nonlocal last_edit
        if time.time() - last_edit < 4:
            return
        last_edit = time.time()
        try:
            await status.edit_text(f"☁️ {text}\n{pct:.0f}%")
        except Exception:  # noqa: BLE001 — FloodWait / message not modified
            pass

    async def tg_progress(current: int, total: int) -> None:
        if total:
            await progress(current / total * 100, "Téléchargement depuis Telegram")

    base_dir = os.environ.get("DOWNLOAD_DIR") or tempfile.gettempdir()
    os.makedirs(base_dir, exist_ok=True)
    work = tempfile.mkdtemp(prefix="ccompress_", dir=base_dir)
    try:
        provider = "freeconvert"
        src_size = None
        if url:
            path, provider = await compress_with_fallback(
                fc_keys=fc_keys, cc_keys=cc_keys, video_url=url,
                source_name=_source_name(url), dest_dir=work, prefer="freeconvert",
                quality_profile=profile, resize=SIZES[size_key],
                process_cb=progress, download_cb=progress,
            )
        else:
            fname = getattr(media, "file_name", None) or "video.mp4"
            if "." not in fname:
                fname += ".mp4"
            fname = re.sub(r"[\\/:*?\"<>|]", "_", fname)
            src_path = os.path.join(work, fname)
            await status.edit_text("📥 Téléchargement depuis Telegram…")
            await client.download_media(media, file_name=src_path, progress=tg_progress)
            src_size = os.path.getsize(src_path)
            await status.edit_text("⬆️ Envoi vers FreeConvert…")
            path = await _fc_compress_file(
                fc_keys, src_path, work, profile=profile, resize=SIZES[size_key],
                process_cb=progress, download_cb=progress,
            )
            try:
                os.remove(src_path)
            except OSError:
                pass

        await status.edit_text(f"📤 Envoi sur Telegram… (via {provider})")
        out_size = os.path.getsize(path)
        duration, width, height, thumb = await _video_meta(path, work)
        caption = f"✅ {os.path.basename(path)}\n📦 {out_size / 1048576:.1f} MB"
        if width and height:
            caption += f" · {width}x{height}"
        if src_size and out_size >= src_size:
            caption += (f"\n⚠️ Plus gros que l'original ({src_size / 1048576:.1f} MB): "
                        "la source était déjà très compressée.")
        try:
            await client.send_video(message.chat.id, path, caption=caption,
                                    duration=duration, width=width, height=height,
                                    thumb=thumb, supports_streaming=True)
        except Exception as exc:  # noqa: BLE001
            log.warning("send_video failed (%s), sending as document", exc)
            await client.send_document(message.chat.id, path, caption=caption)
        await status.delete()
    except Exception as exc:  # noqa: BLE001
        log.exception("ccompress failed")
        try:
            await status.edit_text(f"❌ Échec : {str(exc)[:300]}")
        except Exception:  # noqa: BLE001
            pass
    finally:
        shutil.rmtree(work, ignore_errors=True)
