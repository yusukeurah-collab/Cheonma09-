"""FreeConvert (cloud) hardsub pipeline.

    resolve video URL → resolve subtitle → FreeConvert hardsub → upload

The video never touches the bot's disk on the way in: FreeConvert imports it
straight from the URL (a direct link, or a signed Seedr CDN link). Only the
small subtitle file is handled locally. Subtitles come from one of:

    upload         — sent by the user in the wizard (direct-link flow)
    seedr          — external subtitle matched in the torrent
    embedded_auto  — the video's own French text track (stream extractor)

If no French text track exists the job pauses and asks for a subtitle file
instead of failing.
"""
from __future__ import annotations

import asyncio
import os
import logging
import time
from pathlib import Path
from typing import Any

from bot.jobs.models import InputType, Job
from bot.jobs.states import JobStatus
from bot.runtime import Runtime
from bot.services import freeconvert
from bot.services.audio_pick import keep_only_audio, should_filter
from bot.services.codec_profiles import RESIZE_CHOICES
from bot.services.dump import send_to_dumps
from bot.services.extraction import extract_text_subtitle
from bot.services.ffprobe import MediaInfo, ProbeError, probe_media
from bot.services.house_style import (
    NO_CHANGE_KEY, STYLE_PRESET_LABELS, is_no_change)
from bot.services.seedr import SeedrClient
from bot.services.subtitles import SubtitleError, prepare_subtitle_file
from bot.services.thumbnail import make_thumbnails
from bot.services.upload import (
    build_caption, should_send_as_video, upload_file,
)
from bot.ui import keyboards, panels
from bot.utils.paths import create_job_dirs, free_disk_bytes
from bot.utils.progress import ProgressReporter
from bot.utils.subprocesses import CancelToken
from bot.utils.validation import ValidationError

log = logging.getLogger(__name__)

# Reading a subtitle track out of a remote MKV means streaming the whole file
# (tracks are interleaved with the video), so allow plenty of time.
_REMOTE_EXTRACT_TIMEOUT = 3600

FC_SUB_LANG = "fr"


class NeedSubtitle(Exception):
    """No usable subtitle yet — the job pauses and asks the user for a file."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def pick_french_stream(media: MediaInfo):
    """Best French TEXT subtitle track, or None.

    Bitmap tracks (PGS/VobSub) can't be burned as text, so they are skipped.
    Among French tracks a full (non-forced) one wins; then the default one.
    """
    french = [s for s in media.subtitles
              if not s.is_bitmap and (s.language or "").lower()[:2] == FC_SUB_LANG]
    if not french:
        return None
    french.sort(key=lambda s: (s.forced, not s.default, s.type_index))
    return french[0]


def target_size(res: int, src_w: int = 0, src_h: int = 0) -> tuple[int, int] | None:
    """Output size for a chosen height. 0 = keep the original.

    With a known source ratio the width follows it (even number), so a 4:3 or
    scope source isn't squashed into 16:9; otherwise the standard 16:9 size.
    """
    fixed = RESIZE_CHOICES.get(int(res))
    if fixed is None:
        return None
    if src_w > 0 and src_h > 0:
        width = round(int(res) * src_w / src_h / 2) * 2
        return max(width, 2), int(res)
    return fixed


def fc_res_list(options: dict) -> list[int]:
    """Heights chosen for the run, in the order picked (0 = original).
    Falls back to the single legacy ``fc_res`` option."""
    out: list[int] = []
    raw = options.get("fc_res_list")
    if isinstance(raw, (list, tuple)):
        for x in raw:
            try:
                v = int(x)
            except (TypeError, ValueError):
                continue
            if v not in out:
                out.append(v)
    if not out:
        try:
            out = [int(options.get("fc_res", 0) or 0)]
        except (TypeError, ValueError):
            out = [0]
    return out[:keyboards.FC_MAX_QUALITIES]


def _res_label(res: int) -> str:
    return "Original" if res == 0 else f"{res}p"


def _settings_line(job: Job, res: int | None = None) -> str:
    """One-line summary. ``res`` pins the line to a single quality (used for
    each output's caption in a multi-quality run)."""
    choices = [res] if res is not None else fc_res_list(job.options)
    if len(choices) == 1:
        q = dict(keyboards.FC_QUALITIES).get(str(choices[0]),
                                             "Original quality")
    else:
        q = " + ".join(_res_label(r) for r in choices)
    key = str(job.options.get("fc_style", "a"))
    st = ("Sans sous-titres" if is_no_change(key)
          else STYLE_PRESET_LABELS.get(key, "Style A"))
    return f"FreeConvert · {q} · {st}"


async def _resolve_video_url(rt: Runtime, job: Job, work: Path,
                             token: CancelToken) -> str:
    """URL FreeConvert will import. For Seedr episodes this also downloads
    the matched external subtitle, if any (small file)."""
    if job.input_type == InputType.URL:
        return job.input_ref
    if job.input_type != InputType.SEEDR_FILE:
        raise ValidationError("FreeConvert hardsub needs a link or a Seedr episode.")

    from bot.jobs.worker import _seedr_file_url
    from bot.services.download import download_url

    cfg = rt.config
    folder_id = job.seedr.get("folder_id")
    user, pwd = cfg.seedr_credentials(job.seedr.get("account", ""))
    async with SeedrClient(user, pwd, proxy=cfg.seedr_proxy) as sc:
        url = await _seedr_file_url(sc, int(job.input_ref), folder_id,
                                    job.input_name, prefer_video=True)
        sub_id = job.seedr.get("sub_id")
        have_sub = job.options.get("subtitle_file") and Path(
            str(job.options["subtitle_file"])).exists()
        if sub_id and not have_sub:
            sub_name = str(job.seedr.get("sub_name") or "sub.ass")
            suffix = Path(sub_name).suffix.lower() or ".ass"
            sub_url = await _seedr_file_url(sc, int(sub_id), folder_id,
                                            sub_name, prefer_video=False)
            dest = work / "subtitles" / f"raw_sub{suffix}"
            await download_url(sub_url, dest, max_bytes=64 * 1024**2,
                               cancel_token=token)
            job.options["subtitle_file"] = str(dest)
            await rt.repo.update_fields(job.id, options=job.options)
    return url


async def _resolve_subtitle(rt: Runtime, job: Job, video_url: str,
                            work: Path, token: CancelToken) -> tuple[str, MediaInfo | None]:
    """→ (path of a clean .ass/.srt, probe of the video if we made one)."""
    cfg = rt.config
    source = str(job.options.get("subtitle_source", ""))
    media: MediaInfo | None = None

    if source == "embedded_auto":
        try:
            media = await probe_media(video_url, ffprobe=cfg.ffprobe_path, timeout=60)
        except ProbeError as exc:
            raise SubtitleError(f"Could not read the video's tracks: {exc}") from exc
        stream = pick_french_stream(media)
        if stream is None:
            raise NeedSubtitle(
                "This video has no French text track to extract.")
        log.info("Job %s: extracting French subtitle stream #%d (%s)",
                 job.id, stream.type_index, stream.codec)
        raw = await extract_text_subtitle(
            video_url, stream, work / "subtitles", ffmpeg=cfg.ffmpeg_path,
            cancel_token=token, timeout=_REMOTE_EXTRACT_TIMEOUT,
        )
    else:
        raw = str(job.options.get("subtitle_file", ""))
        if not raw or not Path(raw).exists():
            # e.g. a retry after the work dir was cleaned up.
            raise NeedSubtitle("The subtitle file is no longer on the server.")

    fps = media.main_video.fps if media and media.main_video else 23.976
    prepared = prepare_subtitle_file(raw, work / "subtitles", fps=fps)
    return str(prepared.path), media


# FreeConvert encoding profile. "light" = fast AND light files (veryfast, CRF 27,
# a bit more at 480p/360p, audio 96k). Others: turbo (fastest, bigger files),
# fast, balanced, small, best — set FC_QUALITY_PROFILE to change.
FC_PROFILE = os.environ.get("FC_QUALITY_PROFILE", "light")


async def _french_audio_source(rt: Runtime, job: Job, video_url: str,
                               media: MediaInfo | None, work: Path,
                               token: CancelToken, reporter: ProgressReporter,
                               style: str, cleanups: list | None = None,
                               with_subs: bool = False,
                               ) -> tuple[str, str, MediaInfo | None]:
    """Several voices in the source and one of them French → a copy that has
    ONLY the French audio (stream copy, no re-encode).

    Returns (local_path, remote_url, media):
      * remote_url set — the copy was made ON CLOUDCONVERT (nothing touches
        this server's disk); FreeConvert imports that temporary URL;
      * local_path set — CloudConvert unavailable/failed: the copy was made
        here and FreeConvert gets it by upload;
      * both empty — nothing to do (single voice, no French track, or any
        failure): plain URL import, exactly as before.
    """
    import os
    from bot.services import cloudconvert
    from bot.services.download import DownloadError, download_url

    cfg = rt.config
    if with_subs:
        # With a subtitle (hardsub) the French-voice copy is skipped: no probe,
        # no CloudConvert copy, so the analysis stays fast.
        return "", "", media
    if media is None:
        try:
            media = await probe_media(video_url, ffprobe=cfg.ffprobe_path,
                                      timeout=60)
        except ProbeError as exc:
            log.info("Job %s: audio probe failed (%s) — plain URL import",
                     job.id, exc)
            return "", "", None
    fr = should_filter(media.audio)
    if fr is None:
        return "", "", media

    # ── 1. On CloudConvert ──────────────────────────────────────────────
    cc_keys = os.environ.get("CLOUDCONVERT_API_KEYS", "")
    if cc_keys:
        cc_started = time.monotonic()

        async def _cc_progress(pct: float, detail: str) -> None:
            await reporter.update(
                panels.stage_panel(
                    title="Voix française · CloudConvert", icon="🇫🇷",
                    filename=job.input_name,
                    stages=panels.pipeline_stages("analyse", with_subtitles=with_subs),
                    note=detail, pct=pct,
                    elapsed=time.monotonic() - cc_started, style=style),
                reply_markup=keyboards.cancel_only(job.id))

        try:
            copy = await _cancellable(
                cloudconvert.keep_audio_cloud(
                    cc_keys, video_url=video_url, source_name=job.input_name,
                    audio_index=fr, process_cb=_cc_progress),
                token)
        except Exception as exc:  # noqa: BLE001 — cancellation passes through
            log.warning("Job %s: CloudConvert French-audio step failed (%s) — "
                        "local fallback", job.id, exc)
        else:
            if cleanups is not None:
                cleanups.append(copy.delete)
            log.info("Job %s: French audio (track %d) isolated on CloudConvert",
                     job.id, fr)
            return "", copy.url, media

    # ── 2. Fallback: done here, uploaded to FreeConvert ─────────────────
    if free_disk_bytes(cfg.work_dir) < (media.size or 0) * 2.5 + 1024**3:
        log.warning("Job %s: not enough disk to isolate the French audio", job.id)
        return "", "", media

    suffix = Path(job.input_name).suffix.lower() or ".mkv"
    src = work / "input" / f"src{suffix}"
    out = work / "input" / f"fr{suffix}"
    src.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    stages = panels.pipeline_stages("download", with_subtitles=with_subs)

    async def _progress(done: int, total: int) -> None:
        elapsed = time.monotonic() - started
        await reporter.update(
            panels.transfer_panel(
                title="Voix française", icon="🇫🇷", filename=job.input_name,
                done=done, total=total,
                speed=done / elapsed if elapsed > 1 else 0.0, elapsed=elapsed,
                source="Source 🔗", stages=stages, style=style),
            reply_markup=keyboards.cancel_only(job.id),
        )

    try:
        await download_url(video_url, src, max_bytes=cfg.max_input_size,
                           progress_cb=_progress, cancel_token=token)
        token.raise_if_cancelled()
        await reporter.update(
            panels.stage_panel(
                title="Voix française", icon="🇫🇷", filename=job.input_name,
                stages=panels.pipeline_stages("analyse", with_subtitles=with_subs),
                note="Conservation de la piste audio française uniquement…",
                show_bar=False, style=style),
            reply_markup=keyboards.cancel_only(job.id), force=True)
        ok = await keep_only_audio(src, out, fr, ffmpeg=cfg.ffmpeg_path,
                                   keep_subs=False)
    except (DownloadError, OSError) as exc:
        log.warning("Job %s: French-audio preparation failed (%s) — "
                    "plain URL import", job.id, exc)
        ok = False
    finally:
        src.unlink(missing_ok=True)
    if not ok:
        out.unlink(missing_ok=True)
        return "", "", media
    log.info("Job %s: French audio isolated locally (track %d) → %s",
             job.id, fr, out.name)
    return str(out), "", media


async def _ask_for_subtitle(rt: Runtime, job: Job, reporter: ProgressReporter,
                            reason: str) -> None:
    """No usable subtitle: pause the job and wait for a subtitle file."""
    job.options["await"] = "subtitle"
    job.options["step"] = "fcsub"
    job.options["subtitle_source"] = "upload"
    await rt.repo.update_fields(job.id, options=job.options)
    await rt.repo.transition(job.id, JobStatus.WAITING_FOR_INPUT,
                             stage="needs_subtitle")
    await reporter.update(
        "💬 <b>SUBTITLE NEEDED</b>\n" + panels.SEP + "\n"
        f"📄 <code>{panels.short_name(job.input_name)}</code>\n\n"
        f"{reason} Send the subtitle file (.ass, .srt…) and the cloud "
        "encode will start right away.",
        reply_markup=keyboards.cancel_only(job.id), force=True,
    )


async def _cancellable(coro, token: CancelToken):
    """Run `coro`, cancelling it as soon as the job's token is cancelled.

    FreeConvert's wait loop only stops on task cancellation, and it deletes
    the cloud job when that happens — so Cancel really stops the encode.
    """
    task = asyncio.ensure_future(coro)
    try:
        while not task.done():
            if token.cancelled:
                task.cancel()
                break
            await asyncio.wait({task}, timeout=1.0)
        return await task
    except asyncio.CancelledError:
        task.cancel()
        raise


async def run_fc_job(rt: Runtime, job: Job, token: CancelToken,
                     reporter: ProgressReporter, started: float,
                     settings: dict | None, style: str) -> None:
    cleanups: list = []         # e.g. delete the CloudConvert voice-FR copy
    try:
        await _run_fc_job(rt, job, token, reporter, started, settings, style,
                          cleanups)
    finally:
        for fn in cleanups:
            try:
                await fn()
            except Exception as exc:  # noqa: BLE001 — best effort
                log.warning("Job %s: cleanup failed: %s", job.id, exc)


async def _run_fc_job(rt: Runtime, job: Job, token: CancelToken,
                      reporter: ProgressReporter, started: float,
                      settings: dict | None, style: str,
                      cleanups: list) -> None:
    from bot.jobs.worker import _maybe_delete_seedr_folder
    from bot.services.cleanup import cleanup_job_dir

    cfg = rt.config
    if not cfg.fc_enabled:
        raise ValidationError("FreeConvert isn't configured (set FC_API_KEYS).")
    work = Path(job.work_dir) if job.work_dir else Path()
    if not job.work_dir or not work.exists():
        work = create_job_dirs(cfg.work_dir, job.user_id, job.id)
        await rt.repo.update_fields(job.id, work_dir=str(work))
    if free_disk_bytes(cfg.work_dir) < cfg.min_free_disk_gb * 1024**3:
        raise ValidationError(
            "Not enough free disk space on the server — try again later.")

    o = job.options
    resolutions = fc_res_list(o)
    style_key = str(o.get("fc_style", "a"))
    no_subs = is_no_change(style_key)      # « Sans changement » → no subtitle
    with_subs = not no_subs
    settings_line = _settings_line(job)
    stages = panels.pipeline_stages("analyse", with_subtitles=with_subs)

    # ── 1. Resolve the video URL (+ external subtitle) ──────────────────
    await rt.repo.transition(job.id, JobStatus.DOWNLOADING, stage="preparing")
    await reporter.update(
        panels.stage_panel(
            title="Preparing", icon="🔎", filename=job.input_name,
            profile=settings_line, stages=stages, show_bar=False,
            style=style),
        reply_markup=keyboards.cancel_only(job.id),
    )
    video_url = await _resolve_video_url(rt, job, work, token)
    token.raise_if_cancelled()

    # ── 2. Subtitle (upload / matched / extracted French track) ─────────
    # None at all for « Sans changement »: the video is only converted.
    sub_path, media = "", None
    if with_subs:
        await rt.repo.transition(job.id, JobStatus.PREPARING_SUBTITLES,
                                 stage="subtitles")
        await reporter.update(
            panels.stage_panel(
                title="Preparing subtitles", icon="💬", filename=job.input_name,
                stages=panels.pipeline_stages("subtitles", with_subtitles=with_subs),
                note=("Extracting the French track…"
                      if o.get("subtitle_source") == "embedded_auto" else ""),
                show_bar=False, style=style),
            reply_markup=keyboards.cancel_only(job.id),
        )
        try:
            sub_path, media = await _resolve_subtitle(rt, job, video_url, work, token)
        except NeedSubtitle as exc:
            await _ask_for_subtitle(rt, job, reporter, exc.reason)
            return
    token.raise_if_cancelled()

    # Several voices → send FreeConvert a copy that has only the French one.
    fr_local, fr_remote, media = await _french_audio_source(
        rt, job, video_url, media, work, token, reporter, style, cleanups,
        with_subs)
    if fr_local:
        await reporter.update(
            panels.stage_panel(
                title="FreeConvert", icon="☁️", filename=job.input_name,
                profile=settings_line,
                stages=panels.pipeline_stages("encode", with_subtitles=with_subs),
                note="Envoi de la version voix française…",
                show_bar=False, style=style),
            reply_markup=keyboards.cancel_only(job.id), force=True)
    token.raise_if_cancelled()

    # Source size: from the probe we just made, else the link-intake probe.
    src_w = src_h = 0
    if media and media.main_video:
        src_w, src_h = media.main_video.width, media.main_video.height
    else:
        probe = o.get("probe") or {}
        src_w, src_h = int(probe.get("width") or 0), int(probe.get("height") or 0)
    sizes = {r: target_size(r, src_w, src_h) for r in resolutions}
    multi = len(resolutions) > 1

    # ── 3. FreeConvert ──────────────────────────────────────────────────
    # Durée de la vidéo : sert à calculer le débit qui vise la taille en Mo.
    dur_info = media
    if dur_info is None or not dur_info.duration:
        try:
            dur_info = await probe_media(fr_local or video_url,
                                         ffprobe=cfg.ffprobe_path, timeout=60)
        except ProbeError as exc:
            log.warning("Job %s: durée inconnue (%s) — CRF par défaut", job.id, exc)
            dur_info = None
    freeconvert.target_duration.set(float(dur_info.duration) if dur_info else 0.0)
    await rt.repo.transition(job.id, JobStatus.ENCODING, stage="encoding")
    out_dir = work / "output"
    out_dir.mkdir(parents=True, exist_ok=True)
    fc_started = time.monotonic()
    last: dict[str, Any] = {"phase": "encode", "provider": "FreeConvert"}

    def _prov(s: str) -> str:
        return s.replace("FreeConvert", str(last.get("provider", "FreeConvert")), 1)

    async def _on_process(pct: float, detail: str) -> None:
        await rt.repo.update_fields(job.id, progress=pct)
        await reporter.update(
            panels.stage_panel(
                title=_prov("FreeConvert"), icon="☁️", filename=job.input_name,
                profile=settings_line,
                stages=panels.pipeline_stages("encode", with_subtitles=with_subs),
                note=detail, pct=pct,
                elapsed=time.monotonic() - fc_started, style=style),
            reply_markup=keyboards.cancel_only(job.id),
        )

    async def _on_download(pct: float, detail: str) -> None:
        last["phase"] = "download"
        await rt.repo.update_fields(job.id, progress=pct)
        await reporter.update(
            panels.stage_panel(
                title="Fetching result", icon="📥", filename=job.input_name,
                stages=panels.pipeline_stages("upload", with_subtitles=with_subs),
                note=detail, pct=pct,
                elapsed=time.monotonic() - fc_started, style=style),
            reply_markup=keyboards.cancel_only(job.id),
        )

    # Optional backup: the temporary FreeConvert link, sent the moment the
    # cloud encode finishes (before the download) when the user turned
    # "🔗 FC link" on in /settings.
    from bot.services.user_settings import value_of as _setting
    send_link = _setting(settings or {}, "fc_link") == "on"

    async def _send_link(label: str, url: str) -> None:
        import html as _html
        from pyrogram import enums
        title = f"🔗 <b>FreeConvert link</b>" + (f" · {_html.escape(label)}" if label else "")
        try:
            await rt.client.send_message(
                job.chat_id,
                f"{title}\n<a href=\"{_html.escape(url, quote=True)}\">⬇️ Download</a>\n"
                "<i>Temporary link — keep it private. Use it if the upload "
                "to Telegram fails.</i>",
                parse_mode=enums.ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except Exception as exc:  # noqa: BLE001 — a backup must never break the job
            log.warning("Could not send the FreeConvert link: %s", exc)

    # ── 4. Delivery ─────────────────────────────────────────────────────
    # Each finished quality is validated, uploaded and dumped by `_deliver`.
    # In a multi-quality run it is called while FreeConvert is still
    # compressing the others, so the first version reaches you without
    # waiting for the slowest one.
    from bot.services.user_settings import value_of
    upload_pref = value_of(settings or {}, "upload_as")
    upload_stages = panels.pipeline_stages("upload", with_subtitles=with_subs)
    limit_mb = cfg.max_output_size // 1024**2
    skipped: list[str] = []
    delivered: list[tuple[int, Path, int]] = []     # (quality, file, bytes)
    seen_paths: set[str] = set()
    stage = {"uploading": False}

    async def _deliver(res_h: int, output_path: Path) -> None:
        if str(output_path) in seen_paths:          # idempotent
            return
        seen_paths.add(str(output_path))
        token.raise_if_cancelled()
        out_size = output_path.stat().st_size if output_path.exists() else 0
        if out_size == 0:
            if not multi:
                raise ValidationError("FreeConvert returned an empty file.")
            skipped.append(f"{_res_label(res_h)}: empty file")
            return
        if out_size > cfg.max_output_size:
            if not multi:
                raise ValidationError(
                    f"The encoded file ({out_size // 1024**2} MB) exceeds the "
                    f"configured output limit ({limit_mb} MB). "
                    "Pick a lower quality and try again.")
            skipped.append(f"{_res_label(res_h)}: {out_size // 1024**2} MB "
                           f"is over the {limit_mb} MB limit")
            return

        if not stage["uploading"]:
            stage["uploading"] = True
            await rt.repo.update_fields(job.id, output_path=str(output_path))
            await rt.repo.transition(job.id, JobStatus.UPLOADING,
                                     stage="uploading")
        out_media: MediaInfo | None = None
        try:
            out_media = await probe_media(str(output_path),
                                          ffprobe=cfg.ffprobe_path)
        except ProbeError:
            log.warning("Output probe failed for %s — uploading anyway", job.id)
        thumbs = await make_thumbnails(
            str(output_path), out_dir,
            out_media.duration if out_media else (media.duration if media else 0.0),
            media=out_media, ffmpeg=cfg.ffmpeg_path, cancel_token=token,
        )
        upload_started = time.monotonic()
        title = ("Uploading" if not multi
                 else f"Uploading {len(delivered) + 1}/{len(resolutions)}")

        async def _upl_progress(done: int, total: int) -> None:
            await rt.repo.update_fields(
                job.id, progress=done / total * 100 if total else 0)
            elapsed_ul = time.monotonic() - upload_started
            speed = done / elapsed_ul if elapsed_ul > 1 else 0.0
            await reporter.update(
                panels.transfer_panel(
                    title=title, icon="📤", filename=output_path.name,
                    done=done, total=total, speed=speed, elapsed=elapsed_ul,
                    source="Telegram 📲", stages=upload_stages, style=style,
                ),
                reply_markup=keyboards.cancel_only(job.id),
            )

        caption = build_caption(
            original_name=job.input_name, out_path=output_path,
            media=out_media,
            plan_summary=(_prov(_settings_line(job, res_h)) if multi
                          else _prov(settings_line)),
            encode_seconds=time.monotonic() - started,
            template=str(o.get("caption_template", "")),
        )
        async with rt.manager.upload_sem:
            token.raise_if_cancelled()
            sent = await upload_file(
                rt.client, job.chat_id, output_path,
                media=out_media, caption=caption,
                thumb=thumbs.thumb, cover=thumbs.cover,
                as_video=should_send_as_video(
                    output_path, out_media,
                    str(o.get("upload_as") or upload_pref or "auto")),
                progress_cb=_upl_progress,
                cancelled=lambda: token.cancelled,
            )
        await send_to_dumps(rt.client, cfg, job.user_id, sent, db=rt.db)
        delivered.append((res_h, output_path, out_size))

    # ── 3. FreeConvert ──────────────────────────────────────────────────
    # What FreeConvert imports, best option first. The French-only copy made
    # on CloudConvert can be refused by FreeConvert's importer ("import-video
    # failed"): then the same copy is uploaded instead, and as a last resort
    # the original link is used (all voices kept) so the job still delivers.
    async def _call_cc(cc_keys: str, cc_url: str) -> None:
        from bot.services import cloudconvert
        last["provider"] = "CloudConvert"

        async def _one(res_h: int) -> None:
            out = await cloudconvert.compress_remote_url(
                cc_keys, cc_url, job.input_name, str(out_dir),
                quality_profile=FC_PROFILE, resize=sizes[res_h],
                process_cb=_on_process, download_cb=_on_download)
            await _deliver(res_h, Path(out))

        results = await _cancellable(
            asyncio.gather(*(_one(r) for r in resolutions), return_exceptions=True),
            token)
        for res_h, res in zip(resolutions, results):
            if isinstance(res, asyncio.CancelledError):
                raise res
            if isinstance(res, BaseException):
                skipped.append(f"{_res_label(res_h)}: CloudConvert — {res}")
        if not delivered:
            raise ValidationError("CloudConvert n'a livré aucune qualité : "
                                  + "; ".join(skipped))

    async def _call_fc(fc_video_url: str, fr_local: str) -> None:
        try:
            await _run_fc(fc_video_url, fr_local)
        except freeconvert.FCHttpError as exc:
            cc_keys = os.environ.get("CLOUDCONVERT_API_KEYS", "")
            if (with_subs or delivered or not cc_keys
                    or exc.status not in freeconvert.KEY_REFUSED_STATUSES):
                raise
            log.warning("Job %s: FreeConvert unavailable (%s) — CloudConvert",
                        job.id, exc)
            await _call_cc(cc_keys, fc_video_url or video_url)

    async def _run_fc(fc_video_url: str, fr_local: str) -> None:
        if multi:
            # One FreeConvert job: the video is imported once and the subtitle is
            # sent once; every selected quality is its own convert + export task.
            keyed = {(f"{r}p" if r else "orig"): r for r in resolutions}
            fc_failures: dict[str, str] = {}

            async def _on_ready(label: str, path: str) -> None:
                await _deliver(keyed[label], Path(path))

            produced = await _cancellable(
                freeconvert.hardsub_remote_url_multi(
                    cfg.fc_keys_csv, fc_video_url, job.input_name, sub_path,
                    str(out_dir),
                    qualities={k: sizes[r] for k, r in keyed.items()},
                    quality_profile=FC_PROFILE, style_key=style_key,
                    codec="h264", local_video_path=fr_local,
                    process_cb=_on_process,
                    download_cb=_on_download, failures=fc_failures,
                    url_cb=((lambda k, u: _send_link(
                        _res_label(keyed[k]), u)) if send_link else None),
                    on_ready=_on_ready,
                ),
                token,
            )
            # Anything not already delivered while FreeConvert was still working.
            for label, path in produced.items():
                await _deliver(keyed[label], Path(path))
            for label, reason in fc_failures.items():
                skipped.append(f"{_res_label(keyed[label])}: FreeConvert — {reason}")
        else:
            res = resolutions[0]
            output = await _cancellable(
                freeconvert.hardsub_remote_url(
                    cfg.fc_keys_csv, fc_video_url, job.input_name, sub_path,
                    str(out_dir),
                    quality_profile=FC_PROFILE, resize=sizes[res],
                    style_key=style_key, codec="h264",
                    local_video_path=fr_local,
                    process_cb=_on_process, download_cb=_on_download,
                    url_cb=((lambda u: _send_link("", u)) if send_link else None),
                ),
                token,
            )
            await _deliver(res, Path(output))

    attempts: list[tuple[str, str]] = []             # (label, kind)
    if fr_remote:
        attempts += [("cc-url", "url"), ("cc-upload", "upload")]
    elif fr_local:
        attempts += [("local-upload", "upload")]
    attempts.append(("original", "url"))
    voice_note = ""
    for n, (label, kind) in enumerate(attempts):
        token.raise_if_cancelled()
        try:
            if label == "cc-url":
                await _call_fc(fr_remote, "")
            elif label == "cc-upload":
                from bot.services.download import download_url
                copy = work / "input" / ("fr_cc" + (Path(job.input_name).suffix
                                                    or ".mkv"))
                copy.parent.mkdir(parents=True, exist_ok=True)
                await download_url(fr_remote, copy, max_bytes=cfg.max_input_size,
                                   cancel_token=token)
                fr_local = str(copy)
                await _call_fc("", fr_local)
            elif label == "local-upload":
                await _call_fc("", fr_local)
            else:
                if fr_remote or fr_local:
                    voice_note = ("⚠️ Voix française non isolée "
                                  "(toutes les voix conservées).")
                await _call_fc(video_url, "")
            break
        except ValidationError:
            raise
        except Exception as exc:  # noqa: BLE001 — CancelledError passes through
            if delivered or n == len(attempts) - 1:
                raise
            log.warning("Job %s: FreeConvert attempt '%s' failed (%s) — "
                        "trying '%s'", job.id, label, exc, attempts[n + 1][0])
            await reporter.update(
                panels.stage_panel(
                    title="FreeConvert", icon="☁️", filename=job.input_name,
                    profile=settings_line,
                    stages=panels.pipeline_stages("encode", with_subtitles=with_subs),
                    note="Nouvel essai (import différent)…",
                    show_bar=False, style=style),
                reply_markup=keyboards.cancel_only(job.id), force=True)
    token.raise_if_cancelled()
    if not delivered:
        raise ValidationError("No output could be delivered: "
                              + "; ".join(skipped))

    await rt.repo.transition(job.id, JobStatus.COMPLETED, stage="done")
    shown = (delivered[0][1].name if len(delivered) == 1 else
             f"{len(delivered)} files · " + " + ".join(_res_label(r)
                                                       for r, _, _ in delivered))
    done_text = panels.done_panel(
        filename=shown, out_size=sum(sz for _, _, sz in delivered),
        elapsed=time.monotonic() - started,
        settings_line=_prov(settings_line), job_id=job.id)
    if skipped:
        done_text += "\n⚠️ Skipped: " + "; ".join(skipped)
    if voice_note:
        done_text += "\n" + voice_note
    await reporter.update(done_text, force=True)
    await cleanup_job_dir(rt.repo, cfg.work_dir, job.id)
    await _maybe_delete_seedr_folder(rt, job.id)
