"""/mp4 <magnet> — direct torrent → simple MP4 (+ watermark), without Seedr.

aria2c downloads the chosen video, then ONE FFmpeg pass converts it to MP4 and
burns the watermark in the same encode. Live French panel with ❌ Annuler,
same look as the cloud compression (cancel button handled by `ccx_cancel`).
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
import shutil
import tempfile
import time

from pyrogram import Client, StopPropagation, enums, filters
from pyrogram.types import (CallbackQuery, InlineKeyboardButton,
                            InlineKeyboardMarkup, Message)

from bot.handlers.cloud_compress import (
    _ACTIVE, _CANCELLED, _OWNERS, _CloudPanel, _allowed, _safe_edit,
    _send_like_bot)
from bot.services import torrent_dl as td
from bot.services.smart_rename import build_final_name, resolution_label
from bot.services.watermark import WatermarkSettings, encode_mp4, encode_slot
from bot.ui.panels import _fr_size
from bot.utils.validation import MAGNET_IN_TEXT, ValidationError, validate_magnet

log = logging.getLogger(__name__)

HEIGHTS = ("360", "480", "720", "1080")
PENDING_TTL = 900          # seconds the file list stays clickable
MAX_BUTTONS = 20

USAGE = (
    "🧲 <b>Torrent → MP4</b> (sans Seedr)\n\n"
    "<code>/mp4 magnet:?xt=urn:btih:…</code>  → 720p max, rapide\n"
    "<code>/mp4 magnet:?… 480</code>  → plus petit et encore plus rapide\n"
    "<code>/mp4 magnet:?… orig</code>  → résolution d'origine (plus lent)\n"
    "<code>/mp4 magnet:?… sans</code>  → sans watermark (quasi instantané si la "
    "vidéo est déjà en H.264)\n\n"
    "Tu peux aussi répondre à un message contenant le magnet avec /mp4.\n"
    "Le bot télécharge la vidéo, la convertit en MP4 et ajoute ton watermark "
    "en même temps. Sous-titres non inclus."
)

# token → state of a torrent waiting for the user to pick a file
_PENDING: dict[str, dict] = {}


def _default_height() -> int | None:
    """MP4_MAX_HEIGHT (default 720): fewer pixels = a much faster encode.
    "0" or "orig" keeps the original resolution."""
    raw = (os.environ.get("MP4_MAX_HEIGHT") or "720").strip().lower()
    return int(raw) if raw.isdigit() and int(raw) > 0 else None


def parse_mp4_args(words: list[str]) -> tuple[int | None, bool]:
    """(max height or None = original, no_watermark) from the extra words."""
    words = [w.lower() for w in words]
    height = next((int(w) for w in words if w in HEIGHTS), None)
    if height is None and not any(w in ("orig", "original") for w in words):
        height = _default_height()
    no_wm = any(w in ("sans", "nowm", "sanswm") for w in words)
    return height, no_wm


def _base_dir() -> str:
    return os.environ.get("DOWNLOAD_DIR") or tempfile.gettempdir()


def _owner_ok(uid: int, owner_uid: int) -> bool:
    return uid == owner_uid or str(uid) == os.environ.get("OWNER_ID", "")


def _drop_pending(tok: str) -> None:
    st = _PENDING.pop(tok, None)
    if st:
        if st.get("timer"):
            st["timer"].cancel()
        shutil.rmtree(st["work"], ignore_errors=True)


# ── command ──────────────────────────────────────────────────────────────
@Client.on_message(filters.command(["mp4", "mdl"]) & filters.private)
async def mp4_cmd(client: Client, message: Message) -> None:
    user_id = message.from_user.id if message.from_user else 0
    if not _allowed(user_id):
        await message.reply_text("⛔ Accès refusé.")
        return
    text = message.text or message.caption or ""
    reply = message.reply_to_message
    if reply:
        text += " " + (reply.text or reply.caption or "")
    m = MAGNET_IN_TEXT.search(text)
    if not m:
        await message.reply_text(USAGE, parse_mode=enums.ParseMode.HTML)
        return
    magnet = m.group(0)
    try:
        validate_magnet(magnet)
    except ValidationError as exc:
        await message.reply_text(f"⚠️ {exc}")
        return
    height, no_wm = parse_mp4_args(text.replace(magnet, " ").split()[1:])

    status = await message.reply_text("🧲 Récupération des infos du torrent…")
    await run_magnet_job(client, message.chat.id, user_id, status,
                         magnet=magnet, height=height, no_wm=no_wm)


# ── job runner (cancellable like the cloud compression) ──────────────────
async def run_magnet_job(client, chat_id: int, user_id: int, status, *,
                         magnet: str, height: int | None, no_wm: bool = False,
                         work: str | None = None,
                         torrent_path: str | None = None,
                         chosen: "td.TorrentFile | None" = None) -> None:
    token = secrets.token_hex(4)
    task = asyncio.ensure_future(_process(
        client, chat_id, user_id, status, magnet=magnet, height=height,
        no_wm=no_wm, work=work, torrent_path=torrent_path, chosen=chosen,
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


async def _process(client, chat_id: int, user_id: int, status, *, magnet: str,
                   height: int | None, no_wm: bool, work: str | None,
                   torrent_path: str | None, chosen, token: str) -> None:
    aria2c = os.environ.get("ARIA2C_PATH") or "aria2c"
    ffmpeg = os.environ.get("FFMPEG_PATH") or "ffmpeg"
    ffprobe = os.environ.get("FFPROBE_PATH") or "ffprobe"
    trackers = td.trackers_from_env()
    wm = WatermarkSettings() if no_wm else WatermarkSettings.from_env()
    started = time.monotonic()

    if work is None:
        base = _base_dir()
        os.makedirs(base, exist_ok=True)
        work = tempfile.mkdtemp(prefix="mp4dl_", dir=base)
    keep_work = False

    steps = ["Métadonnées", "Téléchargement",
             "Encodage + watermark" if wm.enabled else "Conversion MP4",
             "Envoi Telegram"]
    size_label = f"{height}p max" if height else "Original"
    panel = _CloudPanel(
        status, token, steps=steps, size_label=size_label, title="TORRENT → MP4",
        filename="magnet", profile_line=f"MP4 · H.264 · {size_label}",
        engine_line="aria2 + FFmpeg" + (" · watermark" if wm.enabled else ""))
    try:
        # ① metadata
        if torrent_path is None:
            await panel.render(force=True)
            torrent_path = await td.fetch_torrent(
                magnet, os.path.join(work, "meta"), aria2c=aria2c,
                trackers=trackers)
        with open(torrent_path, "rb") as fh:
            tname, files = td.parse_torrent(fh.read())
        videos = [f for f in files if f.is_video]
        if not videos:
            raise td.TorrentError("Aucun fichier vidéo dans ce torrent.")

        if chosen is None:
            if len(videos) > 1:
                keep_work = await _ask_which(status, user_id, chat_id, magnet,
                                             height, no_wm, work, torrent_path,
                                             tname, videos)
                return
            chosen = videos[0]

        panel.filename = chosen.name
        panel.source_size = chosen.size
        free = shutil.disk_usage(work).free
        if free < chosen.size * 2.2 + 300 * 1024 ** 2:
            raise td.TorrentError(
                f"Pas assez d'espace disque : {_fr_size(free)} libres pour "
                f"un fichier de {_fr_size(chosen.size)}.")

        # ② download
        await panel.enter("Téléchargement")

        async def dl_cb(pct: float, info: dict) -> None:
            panel.pct = pct
            panel.written = info["written"] or None
            ips = f"{_fr_size(info['speed'])}/s" if info["speed"] else "…"
            panel.speed = f"{ips} · {info['conns']} connexions"
            panel.eta = info["eta"]
            await panel.render()

        dl_dir = os.path.join(work, "dl")
        await td.download_file(torrent_path, chosen.index, dl_dir, aria2c=aria2c,
                               progress_cb=dl_cb, trackers=trackers)
        src = td.local_path(dl_dir, tname, files, chosen)
        if not os.path.isfile(src):
            raise td.TorrentError("Le fichier téléchargé est introuvable.")

        # ③ one pass: MP4 + watermark
        await panel.enter(steps[2])
        out_name = build_final_name(
            chosen.name, override_quality=resolution_label(height) if height else None,
            output_ext="mp4")
        out = os.path.join(work, out_name)
        enc_cb = panel.cb(steps[2])

        async def on_engine(label: str) -> None:
            panel.engine_line = f"FFmpeg · {label}"
            await panel.render(force=True)

        slot = encode_slot()
        if slot.locked():
            panel.engine_line = "⏳ En attente d'un autre encodage…"
            await panel.render(force=True)
        async with slot:
            await encode_mp4(src, out, wm, max_height=height, ffmpeg=ffmpeg,
                             ffprobe=ffprobe, progress_cb=enc_cb,
                             on_engine=on_engine)
        os.remove(src)                      # free the disk before the upload

        limit_mb = int(os.environ.get("MAX_OUTPUT_SIZE_MB") or 2000)
        out_size = os.path.getsize(out)
        if out_size > limit_mb * 1024 ** 2:
            raise td.TorrentError(
                f"Le MP4 fait {_fr_size(out_size)}, au-dessus de la limite "
                f"Telegram ({limit_mb} Mo). Relance avec une taille max : "
                f"/mp4 <magnet> 720")

        # ④ upload
        await panel.enter("Envoi Telegram")
        label = "Original" if not height else f"{height}p"
        await _send_like_bot(client, chat_id, user_id, out, work, out_name,
                             f"Torrent · {label} · mp4", started,
                             panel.cb("Envoi Telegram"))
        try:
            await status.delete()
        except Exception:  # noqa: BLE001
            pass
    except td.TorrentError as exc:
        await _safe_edit(status, f"❌ {exc}")
    except Exception as exc:  # noqa: BLE001
        log.exception("magnet mp4 failed")
        await _safe_edit(status, f"❌ Échec : {str(exc)[:300]}")
    finally:
        if not keep_work:
            shutil.rmtree(work, ignore_errors=True)


async def _ask_which(status, user_id: int, chat_id: int, magnet: str,
                     height: int | None, no_wm: bool, work: str, torrent_path: str,
                     tname: str, videos: list) -> bool:
    """Several videos: let the user pick one. Returns True (work dir kept)."""
    tok = secrets.token_hex(4)
    shown = videos[:MAX_BUTTONS]
    rows = []
    for n, f in enumerate(shown, 1):
        label = f"{n}. {f.name}"
        label = (label[:46] + "…") if len(label) > 47 else label
        rows.append([InlineKeyboardButton(f"🎬 {label} · {_fr_size(f.size)}",
                                          callback_data=f"mpf:{tok}:{f.index}")])
    rows.append([InlineKeyboardButton("❌ Annuler", callback_data=f"mpf:{tok}:x")])
    extra = (f"\n<i>({len(videos) - MAX_BUTTONS} autres fichiers non affichés)</i>"
             if len(videos) > MAX_BUTTONS else "")
    await _safe_edit(
        status,
        f"🧲 <b>Plusieurs vidéos dans ce torrent</b>\n<code>{tname[:80]}</code>"
        f"\n\nChoisis celle à convertir en MP4 :{extra}",
        reply_markup=InlineKeyboardMarkup(rows),
        parse_mode=enums.ParseMode.HTML)
    loop = asyncio.get_running_loop()
    _PENDING[tok] = {
        "user_id": user_id, "chat_id": chat_id, "magnet": magnet,
        "height": height, "no_wm": no_wm, "work": work,
        "torrent_path": torrent_path,
        "videos": {f.index: f for f in shown},
        "timer": loop.call_later(PENDING_TTL, _expire, tok, status),
    }
    return True


def _expire(tok: str, status) -> None:
    if tok in _PENDING:
        _drop_pending(tok)
        asyncio.ensure_future(_safe_edit(
            status, "⌛ Choix expiré. Relance /mp4 avec le magnet."))


@Client.on_callback_query(filters.regex(r"^mpf:([0-9a-f]{8}):(\d+|x)$"), group=-1)
async def mpf_choose(client: Client, cb: CallbackQuery) -> None:
    tok, sel = cb.matches[0].group(1), cb.matches[0].group(2)
    uid = cb.from_user.id if cb.from_user else 0
    st = _PENDING.get(tok)
    if st is None:
        await cb.answer("Ce choix a expiré. Relance /mp4.", show_alert=True)
    elif not _owner_ok(uid, st["user_id"]):
        await cb.answer("Ce torrent n'est pas le tien.", show_alert=True)
    elif sel == "x":
        _drop_pending(tok)
        await cb.answer("Annulé.")
        await _safe_edit(cb.message, "❌ <b>Conversion annulée.</b>",
                         parse_mode=enums.ParseMode.HTML)
    else:
        chosen = st["videos"].get(int(sel))
        if chosen is None:
            await cb.answer("Fichier inconnu.", show_alert=True)
        else:
            st = _PENDING.pop(tok)
            if st.get("timer"):
                st["timer"].cancel()
            await cb.answer("C'est parti !")
            asyncio.ensure_future(run_magnet_job(
                client, st["chat_id"], st["user_id"], cb.message,
                magnet=st["magnet"], height=st["height"], no_wm=st["no_wm"],
                work=st["work"],
                torrent_path=st["torrent_path"], chosen=chosen))
    raise StopPropagation
