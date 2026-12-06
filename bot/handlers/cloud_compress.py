"""/ccompress — cloud compression via FreeConvert, with CloudConvert fallback.

Place this file in bot/handlers/cloud_compress.py
(app.py loads every module of bot.handlers as a pyrogram plugin: no other
change needed in the code.)

Usage:
    /ccompress <direct video url> [360|480|720|1080|orig] [fast|balanced|small|best]
Example:
    /ccompress https://example.com/video.mkv 480 small

Env vars used:
    FC_COMPRESSE or FC_API_KEYS   FreeConvert key(s)
    CLOUDCONVERT_API_KEYS         CloudConvert key(s)
    OWNER_ID, OWNER_ONLY, AUTHORIZED_USERS, DOWNLOAD_DIR
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import tempfile
import time
from urllib.parse import unquote, urlparse

from pyrogram import Client, filters
from pyrogram.types import Message

from bot.services.cloudconvert import compress_with_fallback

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
    "☁️ Compression cloud\n\n"
    "/ccompress <lien direct> [360|480|720|1080|orig] [fast|balanced|small|best]\n\n"
    "Exemple :\n/ccompress https://site.com/video.mkv 480 small"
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


@Client.on_message(filters.command("ccompress") & filters.private)
async def ccompress_cmd(client: Client, message: Message) -> None:
    user_id = message.from_user.id if message.from_user else 0
    if not _allowed(user_id):
        await message.reply_text("⛔ Accès refusé.")
        return

    args = (message.text or "").split()[1:]
    url = next((a for a in args if a.startswith(("http://", "https://"))), "")
    if not url:
        await message.reply_text(USAGE)
        return
    size_key = next((a.lower() for a in args if a.lower() in SIZES), "orig")
    profile = next((a.lower() for a in args if a.lower() in PROFILES), "balanced")

    fc_keys = os.environ.get("FC_COMPRESSE") or os.environ.get("FC_API_KEYS", "")
    cc_keys = os.environ.get("CLOUDCONVERT_API_KEYS", "")
    if not fc_keys and not cc_keys:
        await message.reply_text("❌ Aucune clé FreeConvert / CloudConvert configurée.")
        return

    status = await message.reply_text("☁️ Envoi du travail au cloud…")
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

    base_dir = os.environ.get("DOWNLOAD_DIR") or tempfile.gettempdir()
    os.makedirs(base_dir, exist_ok=True)
    work = tempfile.mkdtemp(prefix="ccompress_", dir=base_dir)
    try:
        path, provider = await compress_with_fallback(
            fc_keys=fc_keys,
            cc_keys=cc_keys,
            video_url=url,
            source_name=_source_name(url),
            dest_dir=work,
            prefer="freeconvert",
            quality_profile=profile,
            resize=SIZES[size_key],
            process_cb=progress,
            download_cb=progress,
        )
        await status.edit_text(f"📤 Envoi sur Telegram… (via {provider})")
        caption = f"✅ {os.path.basename(path)}"
        try:
            await client.send_video(message.chat.id, path, caption=caption,
                                    supports_streaming=True)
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
