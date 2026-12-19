"""/watermark — add the watermark to ANY video. Independent of FreeConvert.

Send (or reply to) a video, or give a direct link:
    /watermark                      → uses WATERMARK_TEXT / WATERMARK_IMAGE
    /watermark br                   → same, bottom-right
    /watermark br @MonCanal         → custom text (and position) for this video
    /watermark https://site/v.mp4   → from a direct link

One local FFmpeg pass; same cancellable live panel as the other commands.
"""
from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
import secrets
import shutil
import tempfile
import time

from pyrogram import Client, enums, filters
from pyrogram.types import Message

from bot.handlers.cloud_compress import (
    _ACTIVE, _CANCELLED, _OWNERS, _CloudPanel, _allowed, _find_media,
    _safe_edit, _send_like_bot, _source_name)
from bot.services.ffmpeg import WATERMARK_POSITIONS
from bot.services.watermark import WatermarkSettings, encode_mp4, encode_slot
from bot.ui.panels import _fr_size
from bot.utils.validation import ValidationError, validate_download_url

log = logging.getLogger(__name__)

POSITION_LABELS = {"tr": "haut droite", "tl": "haut gauche",
                   "br": "bas droite", "bl": "bas gauche", "c": "centre"}

USAGE = (
    "💧 <b>Watermark</b>\n\n"
    "Envoie une vidéo avec la légende <code>/watermark</code>, ou réponds à une "
    "vidéo avec <code>/watermark</code>.\n\n"
    "<code>/watermark</code> — utilise ton réglage (WATERMARK_TEXT)\n"
    "<code>/watermark br</code> — en bas à droite (tr tl br bl c)\n"
    "<code>/watermark br @MonCanal</code> — texte et position pour cette vidéo\n"
    "<code>/watermark https://…/video.mp4</code> — depuis un lien direct"
)


def parse_args(args: list[str]) -> tuple[str, str, str]:
    """(url, position, text) from the words after the command."""
    url = next((a for a in args if a.startswith(("http://", "https://"))), "")
    rest = [a for a in args if a != url]
    position = ""
    if rest and rest[0].lower() in WATERMARK_POSITIONS:
        position = rest.pop(0).lower()
    return url, position, " ".join(rest).strip()


def build_settings(position: str, text: str) -> WatermarkSettings:
    wm = WatermarkSettings.from_env()
    changes: dict = {}
    if position:
        changes["position"] = position
    if text:
        from bot.config import _find_default_font
        changes["text"] = text
        changes["font"] = wm.font or _find_default_font()
    return dataclasses.replace(wm, **changes) if changes else wm


@Client.on_message(filters.command("watermark") & filters.private)
async def watermark_cmd(client: Client, message: Message) -> None:
    user_id = message.from_user.id if message.from_user else 0
    if not _allowed(user_id):
        await message.reply_text("⛔ Accès refusé.")
        return
    args = (message.text or message.caption or "").split()[1:]
    url, position, text = parse_args(args)
    media = None if url else _find_media(message)
    if not url and not media:
        await message.reply_text(USAGE, parse_mode=enums.ParseMode.HTML)
        return
    if url:
        try:
            url = validate_download_url(url) or url
        except ValidationError as exc:
            await message.reply_text(f"⚠️ {exc}")
            return
    wm = build_settings(position, text)
    if not wm.enabled:
        await message.reply_text(
            "⚠️ Aucun watermark configuré. Mets WATERMARK_TEXT dans le launcher "
            "ou écris-le dans la commande : <code>/watermark @MonCanal</code>",
            parse_mode=enums.ParseMode.HTML)
        return
    status = await message.reply_text("💧 Préparation…")
    await run_watermark_job(client, message.chat.id, user_id, status,
                            url=url, media=media, wm=wm)


async def run_watermark_job(client, chat_id: int, user_id: int, status, *,
                            url: str, media, wm: WatermarkSettings) -> None:
    token = secrets.token_hex(4)
    task = asyncio.ensure_future(_process(
        client, chat_id, user_id, status, url=url, media=media, wm=wm,
        token=token))
    _ACTIVE[token] = task
    _OWNERS[token] = user_id
    try:
        await task
    except asyncio.CancelledError:
        if token in _CANCELLED:
            return
        task.cancel()
        raise
    finally:
        _ACTIVE.pop(token, None)
        _OWNERS.pop(token, None)
        _CANCELLED.discard(token)


async def _process(client, chat_id: int, user_id: int, status, *, url: str,
                   media, wm: WatermarkSettings, token: str) -> None:
    from bot.services import freeconvert as fc   # only its generic downloader

    ffmpeg = os.environ.get("FFMPEG_PATH") or "ffmpeg"
    ffprobe = os.environ.get("FFPROBE_PATH") or "ffprobe"
    started = time.monotonic()
    base = os.environ.get("DOWNLOAD_DIR") or tempfile.gettempdir()
    os.makedirs(base, exist_ok=True)
    work = tempfile.mkdtemp(prefix="wmk_", dir=base)

    name = os.path.basename(_source_name(url) if url else
                            (getattr(media, "file_name", None) or "video.mp4"))
    what = f"« {wm.text} »" if wm.text else "logo"
    panel = _CloudPanel(
        status, token, steps=["Téléchargement", "Watermark", "Envoi Telegram"],
        size_label=POSITION_LABELS.get(wm.position, wm.position), title="WATERMARK",
        filename=name,
        profile_line=f"{what} · opacité {round(wm.opacity * 100)} %",
        engine_line="FFmpeg",
        source_size=getattr(media, "file_size", None) if media else None)
    try:
        await panel.render(force=True)
        src = os.path.join(work, "src_" + name)

        # ① download
        if url:
            await fc._download_file(url, src, panel.cb("Téléchargement"))
        else:
            async def tg_progress(current: int, total: int) -> None:
                if total:
                    await panel.cb("Téléchargement")(current / total * 100)
            await client.download_media(media, file_name=src, progress=tg_progress)
        if not os.path.isfile(src):
            raise RuntimeError("Le téléchargement a échoué.")
        panel.source_size = os.path.getsize(src)

        # ② watermark (one local pass)
        await panel.enter("Watermark")
        out_name = os.path.splitext(name)[0] + ".mp4"
        out = os.path.join(work, out_name)

        async def on_engine(label: str) -> None:
            panel.engine_line = f"FFmpeg · {label}"
            await panel.render(force=True)

        slot = encode_slot()
        if slot.locked():
            panel.engine_line = "⏳ En attente d'un autre encodage…"
            await panel.render(force=True)
        async with slot:
            await encode_mp4(src, out, wm, ffmpeg=ffmpeg, ffprobe=ffprobe,
                             progress_cb=panel.cb("Watermark"),
                             on_engine=on_engine)
        os.remove(src)

        limit_mb = int(os.environ.get("MAX_OUTPUT_SIZE_MB") or 2000)
        out_size = os.path.getsize(out)
        if out_size > limit_mb * 1024 ** 2:
            raise RuntimeError(f"Le fichier fait {_fr_size(out_size)}, au-dessus "
                               f"de la limite Telegram ({limit_mb} Mo).")

        # ③ upload
        await panel.enter("Envoi Telegram")
        await _send_like_bot(client, chat_id, user_id, out, work, out_name,
                             "Watermark", started, panel.cb("Envoi Telegram"))
        try:
            await status.delete()
        except Exception:  # noqa: BLE001
            pass
    except Exception as exc:  # noqa: BLE001
        log.exception("watermark job failed")
        await _safe_edit(status, f"❌ Échec : {str(exc)[:300]}")
    finally:
        shutil.rmtree(work, ignore_errors=True)
