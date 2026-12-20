"""/cloud_watermark — watermark a video IN THE CLOUD (CloudConvert), fast.

Send (or reply to) a video, or give a direct link:
    /cloud_watermark                      → uses WATERMARK_TEXT / WATERMARK_IMAGE
    /cloud_watermark br                   → same, bottom-right
    /cloud_watermark br @MonCanal         → custom text (and position)
    /cloud_watermark https://site/v.mp4   → from a direct link (nothing is
                                            downloaded here: CloudConvert
                                            fetches it itself)

The Colab CPU does no encoding. If CloudConvert is not configured or fails, the
bot falls back on the fast local pass (GPU when available), so the command
always delivers a watermarked file.
"""
from __future__ import annotations

import asyncio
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
from bot.handlers.watermark_cmd import POSITION_LABELS, build_settings, parse_args
from bot.services.cloudconvert import watermark_cloud
from bot.services.watermark import (
    WatermarkSettings, _probe, encode_mp4, encode_slot)
from bot.ui.panels import _fr_size
from bot.utils.validation import ValidationError, validate_download_url

log = logging.getLogger(__name__)

STEP_WM = "Watermark"
STEP_RX = "Réception"
STEP_TG = "Envoi Telegram"
STEP_DL = "Téléchargement"

USAGE = (
    "☁️ <b>Watermark cloud</b> (rapide, sans encoder sur Colab)\n\n"
    "Envoie une vidéo avec la légende <code>/cloud_watermark</code>, ou réponds "
    "à une vidéo avec <code>/cloud_watermark</code>.\n\n"
    "<code>/cloud_watermark</code> — utilise ton réglage (WATERMARK_TEXT)\n"
    "<code>/cloud_watermark br</code> — en bas à droite (tr tl br bl c)\n"
    "<code>/cloud_watermark br @MonCanal</code> — texte et position\n"
    "<code>/cloud_watermark https://…/video.mp4</code> — depuis un lien direct"
)


def font_size_for(height: int, text_size_pct: float) -> int:
    """CloudConvert wants a font size in pixels; the local setting is a % of
    the video height (same meaning as WATERMARK_SIZE)."""
    if height <= 0:
        return 36
    return max(12, round(height * text_size_pct / 100))


@Client.on_message(filters.command("cloud_watermark") & filters.private)
async def cloud_watermark_cmd(client: Client, message: Message) -> None:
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
            "ou écris-le dans la commande : "
            "<code>/cloud_watermark @MonCanal</code>",
            parse_mode=enums.ParseMode.HTML)
        return
    status = await message.reply_text("☁️ Préparation…")
    await run_cloud_watermark_job(client, message.chat.id, user_id, status,
                                  url=url, media=media, wm=wm)


async def run_cloud_watermark_job(client, chat_id: int, user_id: int, status, *,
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

    cc_keys = os.environ.get("CLOUDCONVERT_API_KEYS", "")
    ffmpeg = os.environ.get("FFMPEG_PATH") or "ffmpeg"
    ffprobe = os.environ.get("FFPROBE_PATH") or "ffprobe"
    started = time.monotonic()
    base = os.environ.get("DOWNLOAD_DIR") or tempfile.gettempdir()
    os.makedirs(base, exist_ok=True)
    work = tempfile.mkdtemp(prefix="cwmk_", dir=base)

    name = os.path.basename(_source_name(url) if url else
                            (getattr(media, "file_name", None) or "video.mp4"))
    what = f"« {wm.text} »" if wm.text else "logo"
    steps = ([] if url else [STEP_DL]) + [STEP_WM, STEP_RX, STEP_TG]
    panel = _CloudPanel(
        status, token, steps=steps, size_label=POSITION_LABELS.get(wm.position, wm.position),
        title="WATERMARK CLOUD", filename=name,
        profile_line=f"{what} · opacité {round(wm.opacity * 100)} %",
        engine_line="CloudConvert" if cc_keys else "FFmpeg (CloudConvert non configuré)",
        source_size=getattr(media, "file_size", None) if media else None)
    try:
        await panel.render(force=True)
        src = ""
        # Telegram video: it has to be on disk to be uploaded to the cloud.
        if media is not None:
            src = os.path.join(work, "src_" + name)

            async def tg_progress(current: int, total: int) -> None:
                if total:
                    await panel.cb(STEP_DL)(current / total * 100)
            await panel.enter(STEP_DL)
            await client.download_media(media, file_name=src, progress=tg_progress)
            if not os.path.isfile(src):
                raise RuntimeError("Le téléchargement a échoué.")
            panel.source_size = os.path.getsize(src)

        out = ""
        await panel.enter(STEP_WM)
        if cc_keys:
            try:
                height = 0
                try:
                    _, height, _ = await _probe(src or url, ffprobe)
                except Exception:  # noqa: BLE001 — size is only a hint
                    pass
                out = await watermark_cloud(
                    cc_keys, dest_dir=work, source_name=name,
                    video_url=url, local_path=src, text=wm.text,
                    image_path=wm.image, position=wm.position,
                    opacity=wm.opacity,
                    font_size=font_size_for(height, wm.text_size),
                    process_cb=panel.cb(STEP_WM), download_cb=panel.cb(STEP_RX))
            except Exception as exc:  # noqa: BLE001 — CancelledError passes through
                log.warning("cloud watermark failed (%s): local fallback", exc)
                out = ""
                panel.engine_line = "⚠️ Cloud indisponible → repli local rapide"
                await panel.render(force=True)

        if not out:                                   # fast local fallback
            if not src:
                src = os.path.join(work, "src_" + name)
                panel.engine_line = "Téléchargement du lien…"
                await panel.render(force=True)
                await fc._download_file(url, src, panel.cb(STEP_WM))
                panel.source_size = os.path.getsize(src)
            out = os.path.join(work, os.path.splitext(name)[0] + ".mp4")

            async def on_engine(label: str) -> None:
                panel.engine_line = f"FFmpeg · {label}"
                await panel.render(force=True)

            slot = encode_slot()
            if slot.locked():
                panel.engine_line = "⏳ En attente d'un autre encodage…"
                await panel.render(force=True)
            async with slot:
                await encode_mp4(src, out, wm, ffmpeg=ffmpeg, ffprobe=ffprobe,
                                 progress_cb=panel.cb(STEP_WM), on_engine=on_engine)
        if src and os.path.exists(src):
            os.remove(src)

        limit_mb = int(os.environ.get("MAX_OUTPUT_SIZE_MB") or 2000)
        out_size = os.path.getsize(out)
        if out_size > limit_mb * 1024 ** 2:
            raise RuntimeError(f"Le fichier fait {_fr_size(out_size)}, au-dessus "
                               f"de la limite Telegram ({limit_mb} Mo).")

        await panel.enter(STEP_TG)
        await _send_like_bot(client, chat_id, user_id, out, work,
                             os.path.basename(out), "Watermark cloud", started,
                             panel.cb(STEP_TG))
        try:
            await status.delete()
        except Exception:  # noqa: BLE001
            pass
    except Exception as exc:  # noqa: BLE001
        log.exception("cloud watermark job failed")
        await _safe_edit(status, f"❌ Échec : {str(exc)[:300]}")
    finally:
        shutil.rmtree(work, ignore_errors=True)
