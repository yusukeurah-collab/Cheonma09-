"""☁️ FreeConvert compression: /ccompress command AND "☁️ FC Compress" button.

Place this file in bot/handlers/cloud_compress.py

Command:
  Reply to a video (or send one with the caption):  /ccompress 480 small
  Or with a direct link:                            /ccompress https://site/video.mkv 480 small
Options (any order): 360 | 480 | 720 | 1080 | orig   and   fast | balanced | small | best

Button: after two small edits (see the install notes) the "Video received" menu
gets a "☁️ FC Compress" button → pick size → pick profile → result.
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
from pathlib import Path
from urllib.parse import unquote, urlparse

from pyrogram import Client, StopPropagation, enums, filters
from pyrogram.types import (CallbackQuery, InlineKeyboardButton,
                            InlineKeyboardMarkup, Message)

from bot.services import freeconvert as fc
from bot.services.cloudconvert import compress_with_fallback
from bot.services.smart_rename import build_final_name, resolution_label
from bot.ui.panels import cloud_panel

log = logging.getLogger(__name__)

SIZES = {
    "360": (640, 360),
    "480": (854, 480),
    "720": (1280, 720),
    "1080": (1920, 1080),
    "orig": None,
}
PROFILES = ("fast", "balanced", "small", "best")
PROFILE_LABELS = {
    "fast": "⚡ Fast",
    "balanced": "⚖️ Balanced",
    "small": "🤏 Small size",
    "best": "💎 Best quality",
}

USAGE = (
    "☁️ Compression FreeConvert\n\n"
    "• Réponds à une vidéo avec :\n/ccompress 480 small\n\n"
    "• Ou avec un lien direct :\n/ccompress https://site.com/video.mkv 480 small\n\n"
    "Tailles : 360 · 480 · 720 · 1080 · orig\n"
    "Profils : fast · balanced · small · best"
)

SIZE_LABELS = {"360": "360p", "480": "480p SD", "720": "720p HD",
               "1080": "1080p FHD", "orig": "Original"}

_background: set[asyncio.Task] = set()

# Running compressions, keyed by the token carried by the ❌ Annuler button.
_ACTIVE: dict[str, "asyncio.Future"] = {}
_OWNERS: dict[str, int] = {}
_CANCELLED: set[str] = set()


class _CloudPanel:
    """Live French panel (steps, bar, cadence, ETA, ❌ Annuler) kept on the
    `status` message. Edits are throttled; a change of step is shown at once."""

    def __init__(self, status, token: str, *, steps: list[str], size_label: str,
                 filename: str, profile_line: str, engine_line: str,
                 source_size: int | None = None,
                 title: str = "COMPRESSION") -> None:
        self.status = status
        self.title = title
        self.steps = steps
        self.size_label = size_label
        self.filename = filename
        self.profile_line = profile_line
        self.engine_line = engine_line
        self.source_size = source_size
        self.started = time.monotonic()
        self.stage = 0
        self.stage_started = self.started
        self.pct: float | None = None
        self.written: int | None = None
        self.speed = ""
        self.eta: float | None = None
        self._last = 0.0
        self.markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton("❌ Annuler", callback_data=f"ccx:{token}")]])

    async def render(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last < 4:
            return
        self._last = now
        text = cloud_panel(
            title=self.title, size_label=self.size_label, steps=self.steps, current=self.stage,
            filename=self.filename, profile_line=self.profile_line,
            engine_line=self.engine_line, source_size=self.source_size,
            pct=self.pct, elapsed=now - self.started, written=self.written,
            speed_line=self.speed, eta=self.eta)
        await _safe_edit(self.status, text, reply_markup=self.markup,
                         parse_mode=enums.ParseMode.HTML)

    async def enter(self, name: str) -> None:
        """Switch to a step (marks the previous ones done)."""
        if name not in self.steps:
            return
        idx = self.steps.index(name)
        if idx != self.stage or self.pct is not None:
            self.stage = idx
            self.stage_started = time.monotonic()
            self.pct, self.written, self.speed, self.eta = None, None, "", None
        await self.render(force=True)

    def cb(self, name: str):
        """Progress callback for one step: cb(pct, info_or_text)."""
        async def _cb(pct: float, info=None) -> None:
            if name in self.steps and self.steps.index(name) != self.stage:
                await self.enter(name)
            self.pct = min(100.0, max(0.0, float(pct)))
            if isinstance(info, dict):
                self.written = info.get("size") or None
                spd = (info.get("speed") or "").replace("x", "×").replace(".", ",")
                try:
                    ips = int(float(info.get("fps") or 0))
                except ValueError:
                    ips = 0
                self.speed = (f"{spd} · {ips} ips" if spd not in ("", "N/A") and ips
                              else "" if spd in ("", "N/A") else spd)
            spent = time.monotonic() - self.stage_started
            self.eta = (spent * (100 - self.pct) / self.pct
                        if self.pct >= 3 and spent >= 2 else None)
            await self.render()
        return _cb


# ── helpers ─────────────────────────────────────────────────────────────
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


def _fc_keys() -> str:
    keys = os.environ.get("FC_COMPRESSE") or os.environ.get("FC_API_KEYS", "")
    if keys:
        return keys
    try:
        from bot.runtime import get_runtime
        return getattr(get_runtime().config, "fc_keys_csv", "") or ""
    except Exception:  # noqa: BLE001
        return ""


async def _run(*cmd: str) -> str:
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    out, _ = await proc.communicate()
    return out.decode(errors="ignore")


async def _video_meta(path: str, work: str):
    """Duration, width, height and a thumbnail (fallback delivery only)."""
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


async def _send_like_bot(client, chat_id: int, user_id: int, path: str, work: str,
                         display_name: str, plan: str, started: float,
                         progress) -> None:
    """Deliver exactly like the bot's own jobs: same caption, thumbnail,
    upload routine and dump channels (reuses the bot's services)."""
    from bot.runtime import get_runtime
    from bot.services.dump import send_to_dumps
    from bot.services.ffprobe import probe_media
    from bot.services.thumbnail import make_thumbnails
    from bot.services.upload import build_caption, should_send_as_video, upload_file

    rt = get_runtime()
    cfg = rt.config
    out = Path(path)
    media = await probe_media(path, ffprobe=cfg.ffprobe_path)
    thumbs = await make_thumbnails(path, Path(work), media.duration,
                                   media=media, ffmpeg=cfg.ffmpeg_path)
    caption = build_caption(
        original_name=display_name, out_path=out, media=media,
        plan_summary=plan, encode_seconds=time.monotonic() - started, template="",
    )

    async def _upl(done: int, total: int) -> None:
        if total:
            await progress(done / total * 100, "Envoi sur Telegram")

    sent = await upload_file(
        client, chat_id, out, media=media, caption=caption,
        thumb=thumbs.thumb, cover=thumbs.cover,
        as_video=should_send_as_video(out, media, "auto"),
        progress_cb=_upl, cancelled=lambda: False,
    )
    await send_to_dumps(client, cfg, user_id, sent, db=rt.db)


async def _fc_compress_file(api_keys: str, local_path: str, dest_dir: str, *,
                            profile: str, resize, process_cb, download_cb) -> str:
    """Upload a local file to FreeConvert, compress it, download the result.
    Each configured key is tried in turn if one is out of credit (402)."""
    return await fc.with_key_rotation(
        api_keys,
        lambda key: _fc_compress_file_one(
            key, local_path, dest_dir, profile=profile, resize=resize,
            process_cb=process_cb, download_cb=download_cb))


async def _fc_compress_file_one(api_key: str, local_path: str, dest_dir: str, *,
                                profile: str, resize, process_cb, download_cb) -> str:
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


# ── core job (shared by the command and the button) ─────────────────────
async def process_cloud_compress(client, chat_id: int, user_id: int, status, *,
                                 url: str, media, size_key: str,
                                 profile: str) -> tuple[bool, str]:
    """Run one cloud compression with a live panel and a ❌ Annuler button.
    Returns (ok, error_text); error_text == "annulé" when the user cancelled."""
    token = secrets.token_hex(4)
    task = asyncio.ensure_future(_process_cloud_compress(
        client, chat_id, user_id, status, url=url, media=media,
        size_key=size_key, profile=profile, token=token))
    _ACTIVE[token] = task
    _OWNERS[token] = user_id
    try:
        return await task
    except asyncio.CancelledError:
        if token in _CANCELLED:          # cancelled with the button
            return False, "annulé"
        task.cancel()                     # the caller itself was cancelled
        raise
    finally:
        _ACTIVE.pop(token, None)
        _OWNERS.pop(token, None)
        _CANCELLED.discard(token)


async def _process_cloud_compress(client, chat_id: int, user_id: int, status, *,
                                  url: str, media, size_key: str,
                                  profile: str, token: str) -> tuple[bool, str]:
    fc_keys = _fc_keys()
    cc_keys = os.environ.get("CLOUDCONVERT_API_KEYS", "")
    if not fc_keys and not cc_keys:
        msg = "❌ Aucune clé FreeConvert configurée (FC_COMPRESSE / FC_API_KEYS)."
        await _safe_edit(status, msg)
        return False, msg

    steps = ([] if url else ["Téléchargement"]) + ["Compression cloud", "Réception",
                                                    "Envoi Telegram"]
    prof = fc.QUALITY_PROFILES[fc.normalize_quality_profile(profile)]
    size_label = SIZE_LABELS.get(size_key, size_key)
    provider_label = "FreeConvert" if fc_keys else "CloudConvert"
    display_name = _source_name(url) if url else (getattr(media, "file_name", None) or "video.mp4")
    panel = _CloudPanel(
        status, token, steps=steps, size_label=size_label, filename=display_name,
        profile_line=f"{size_label} · CRF {prof.crf}",
        engine_line=f"{provider_label} · {prof.speed}",
        source_size=getattr(media, "file_size", None) if media else None)
    await panel.render(force=True)

    async def tg_progress(current: int, total: int) -> None:
        if total:
            await panel.cb("Téléchargement")(current / total * 100)

    base_dir = os.environ.get("DOWNLOAD_DIR") or tempfile.gettempdir()
    os.makedirs(base_dir, exist_ok=True)
    work = tempfile.mkdtemp(prefix="ccompress_", dir=base_dir)
    started = time.monotonic()
    resize = SIZES.get(size_key)
    src_size = None
    try:
        provider = "freeconvert"
        if url:
            await panel.enter("Compression cloud")
            path, provider = await compress_with_fallback(
                fc_keys=fc_keys, cc_keys=cc_keys, video_url=url,
                source_name=display_name, dest_dir=work, prefer="freeconvert",
                quality_profile=profile, resize=resize,
                process_cb=panel.cb("Compression cloud"),
                download_cb=panel.cb("Réception"),
            )
        else:
            fname = display_name if "." in display_name else display_name + ".mp4"
            fname = re.sub(r"[\\/:*?\"<>|]", "_", fname)
            display_name = fname
            src_path = os.path.join(work, fname)
            await panel.enter("Téléchargement")
            await client.download_media(media, file_name=src_path, progress=tg_progress)
            src_size = os.path.getsize(src_path)
            panel.source_size = src_size
            await panel.enter("Compression cloud")
            try:
                if not fc_keys:
                    raise RuntimeError("Aucune clé FreeConvert.")
                path = await _fc_compress_file(
                    fc_keys, src_path, work, profile=profile, resize=resize,
                    process_cb=panel.cb("Compression cloud"),
                    download_cb=panel.cb("Réception"),
                )
            except Exception as exc:  # noqa: BLE001
                if not cc_keys:
                    raise
                log.warning("FreeConvert failed (%s) — CloudConvert", exc)
                from bot.services import cloudconvert
                path = await cloudconvert.compress_local_file(
                    cc_keys, src_path, work, quality_profile=profile,
                    resize=resize, process_cb=panel.cb("Compression cloud"),
                    download_cb=panel.cb("Réception"),
                )
                provider = "cloudconvert"
            try:
                os.remove(src_path)
            except OSError:
                pass

        provider_label = "CloudConvert" if provider == "cloudconvert" else "FreeConvert"
        panel.engine_line = f"{provider_label} · {prof.speed}"
        await panel.enter("Envoi Telegram")
        out_size = os.path.getsize(path)
        plan = f"{provider_label} · {'Original' if size_key == 'orig' else size_key + 'p'} · {profile}"
        try:
            await _send_like_bot(client, chat_id, user_id, path, work,
                                 display_name, plan, started,
                                 panel.cb("Envoi Telegram"))
        except Exception as exc:  # noqa: BLE001 — plain delivery as a fallback
            log.warning("bot-style delivery failed (%s), plain send", exc)
            duration, width, height, thumb = await _video_meta(path, work)
            caption = f"✅ {os.path.basename(path)}\n📦 {out_size / 1048576:.1f} MB"
            if width and height:
                caption += f" · {width}x{height}"
            try:
                await client.send_video(chat_id, path, caption=caption,
                                        duration=duration, width=width, height=height,
                                        thumb=thumb, supports_streaming=True)
            except Exception as exc2:  # noqa: BLE001
                log.warning("send_video failed (%s), sending as document", exc2)
                await client.send_document(chat_id, path, caption=caption)
        if src_size and out_size >= src_size:
            await client.send_message(
                chat_id,
                f"⚠️ Résultat plus gros que l'original ({src_size / 1048576:.1f} Mo → "
                f"{out_size / 1048576:.1f} Mo) : la source était déjà très compressée.")
        try:
            await status.delete()
        except Exception:  # noqa: BLE001
            pass
        return True, ""
    except Exception as exc:  # noqa: BLE001
        log.exception("cloud compress failed")
        await _safe_edit(status, f"❌ Échec : {str(exc)[:300]}")
        return False, str(exc)
    finally:
        shutil.rmtree(work, ignore_errors=True)


async def _safe_edit(msg, text: str, **kw) -> None:
    try:
        await msg.edit_text(text, **kw)
    except Exception:  # noqa: BLE001 — FloodWait / message not modified
        pass


# ── ❌ Annuler button ───────────────────────────────────────────────────
@Client.on_callback_query(filters.regex(r"^ccx:([0-9a-f]{8})$"), group=-1)
async def ccx_cancel(client: Client, cb: CallbackQuery) -> None:
    token = cb.matches[0].group(1)
    uid = cb.from_user.id if cb.from_user else 0
    task = _ACTIVE.get(token)
    if task is None or task.done():
        await cb.answer("Déjà terminé.")
    elif uid != _OWNERS.get(token) and str(uid) != os.environ.get("OWNER_ID", ""):
        await cb.answer("Cette compression n'est pas la tienne.", show_alert=True)
    else:
        _CANCELLED.add(token)
        task.cancel()
        await cb.answer("Annulation…")
        await _safe_edit(cb.message, "❌ <b>Compression annulée.</b>",
                         parse_mode=enums.ParseMode.HTML)
    raise StopPropagation


# ── /ccompress command ──────────────────────────────────────────────────
@Client.on_message(filters.command("ccompress") & filters.private)
async def ccompress_cmd(client: Client, message: Message) -> None:
    user_id = message.from_user.id if message.from_user else 0
    if not _allowed(user_id):
        await message.reply_text("⛔ Accès refusé.")
        return

    args = (message.text or message.caption or "").split()[1:]
    url = next((a for a in args if a.startswith(("http://", "https://"))), "")
    media = None if url else _find_media(message)
    if not url and not media:
        await message.reply_text(USAGE)
        return
    size_key = next((a.lower() for a in args if a.lower() in SIZES), "orig")
    profile = next((a.lower() for a in args if a.lower() in PROFILES), "balanced")

    status = await message.reply_text("☁️ Préparation…")
    await process_cloud_compress(client, message.chat.id, user_id, status,
                                 url=url, media=media, size_key=size_key,
                                 profile=profile)


# ── "☁️ FC Compress" button (called from callbacks._handle_action) ──────
async def handle_fc_compress_action(rt, cb: CallbackQuery, job, action: str) -> bool:
    """Returns True when `action` belonged to this feature (and was handled)."""
    if not (action == "fccmp" or action.startswith("fcz") or action.startswith("fcp:")):
        return False

    from bot.ui.keyboards import _btn, _nav_row
    from pyrogram.types import InlineKeyboardMarkup

    if not _fc_keys():
        await cb.answer("FreeConvert n'est pas configuré (FC_API_KEYS).", show_alert=True)
        return True

    if action == "fccmp":
        rows = [
            [_btn("📱 360p", "a", job.id, "fcz360"), _btn("📺 480p", "a", job.id, "fcz480")],
            [_btn("💻 720p", "a", job.id, "fcz720"), _btn("🖥 1080p", "a", job.id, "fcz1080")],
            [_btn("♻️ Original", "a", job.id, "fczorig")],
            _nav_row(job.id),
        ]
        await cb.answer()
        await _safe_edit(cb.message, "☁️ <b>FreeConvert · Compress</b>\n\nChoose the output size:",
                         reply_markup=InlineKeyboardMarkup(rows),
                         parse_mode=enums.ParseMode.HTML)
        return True

    if action.startswith("fcz"):
        size = action[3:]
        if size not in SIZES:
            await cb.answer("Unknown size.", show_alert=True)
            return True
        rows = [[_btn(PROFILE_LABELS[p], "a", job.id, f"fcp:{size}:{p}")] for p in PROFILES]
        rows.append([_btn("⬅️ Back", "a", job.id, "fccmp"), _btn("✖️ Cancel", "x", job.id)])
        await cb.answer()
        await _safe_edit(cb.message, "☁️ <b>FreeConvert · Compress</b>\n\nChoose the profile:",
                         reply_markup=InlineKeyboardMarkup(rows),
                         parse_mode=enums.ParseMode.HTML)
        return True

    # action = "fcp:<size>:<profile>"
    _, size, profile = (action.split(":") + ["", ""])[:3]
    if size not in SIZES or profile not in PROFILES:
        await cb.answer("Unknown option.", show_alert=True)
        return True

    from bot.jobs.models import InputType
    url = job.input_ref if job.input_type == InputType.URL else ""
    media = None if url else _find_media(cb.message)
    if not url and not media:
        await cb.answer("Je ne trouve pas la vidéo. Utilise /ccompress en répondant à la vidéo.",
                        show_alert=True)
        return True

    await cb.answer("Starting…")
    uid = cb.from_user.id if cb.from_user else 0
    await _safe_edit(cb.message, "☁️ Préparation…")

    async def _bg() -> None:
        ok, err = await process_cloud_compress(
            rt.client, job.chat_id, uid, cb.message,
            url=url, media=media, size_key=size, profile=profile)
        try:
            from bot.jobs.states import JobStatus
            if ok:
                await rt.repo.transition(job.id, JobStatus.COMPLETED)
            elif err == "annulé":
                await rt.repo.transition(job.id, JobStatus.CANCELLED)
            else:
                await rt.repo.transition(job.id, JobStatus.FAILED, error=err[:200])
        except Exception as exc:  # noqa: BLE001
            log.warning("could not close job %s: %s", job.id, exc)

    task = asyncio.create_task(_bg())
    _background.add(task)
    task.add_done_callback(_background.discard)
    return True
