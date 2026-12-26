"""Compression via CloudConvert (API v2) + automatic fallback with FreeConvert.

Place this file in bot/services/cloudconvert.py

Env var: CLOUDCONVERT_API_KEYS  (one or more keys, comma-separated)
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from typing import Awaitable, Callable, Optional
from urllib.parse import unquote

import aiohttp

from bot.services.freeconvert import (
    QUALITY_PROFILES,
    cbr_kbps_for,
    target_duration as _target_duration,
    _download_file,
    convert_remote_url,
    normalize_quality_profile,
    parse_api_keys,
)
from bot.services.smart_rename import build_final_name, resolution_label

log = logging.getLogger(__name__)

CC_API = "https://api.cloudconvert.com/v2"
_TIMEOUT_SHORT = aiohttp.ClientTimeout(total=30)

ProgressCB = Optional[Callable[[float, str], Awaitable[None]]]


def _headers(api_key: str) -> dict:
    return {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}


async def get_credits(api_key: str) -> Optional[int]:
    """Remaining credits, or None if the key is invalid."""
    try:
        async with aiohttp.ClientSession(timeout=_TIMEOUT_SHORT) as sess:
            async with sess.get(f"{CC_API}/users/me", headers=_headers(api_key)) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
                return int((data.get("data") or {}).get("credits", 0))
    except Exception as exc:  # noqa: BLE001
        log.warning("CloudConvert: key check failed: %s", exc)
        return None


async def pick_working_key(api_keys: list[str]) -> str:
    if not api_keys:
        raise RuntimeError("CloudConvert API key is missing.")
    credits = await asyncio.gather(*(get_credits(k) for k in api_keys))
    for key, left in zip(api_keys, credits):
        if left is not None and left > 0:
            return key
    raise RuntimeError("Aucune clé CloudConvert valide avec des crédits restants.")


class CCHttpError(RuntimeError):
    """Job creation refused by CloudConvert (carries the HTTP status)."""

    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


# Key problems: bad/revoked key, out of credits (402), forbidden, rate-limited.
CC_KEY_REFUSED_STATUSES = (401, 402, 403, 429)
_CC_KEY_COOLDOWN = {401: 1800.0, 402: 1800.0, 403: 1800.0, 429: 60.0}
_CC_REFUSED_UNTIL: dict[str, float] = {}


async def cc_with_key_rotation(api_keys: str, run):
    """`await run(api_key)` with each CloudConvert key in turn. Moves on only
    when CloudConvert refuses to CREATE the job because of the key itself
    (401/402/403/429) — nothing has been processed yet, so retrying is safe.
    A key just refused is tried last for a while."""
    import time
    keys = parse_api_keys(api_keys)
    if not keys:
        raise RuntimeError("CloudConvert API key is missing.")
    now = time.monotonic()
    keys.sort(key=lambda k: _CC_REFUSED_UNTIL.get(k, 0.0) > now)   # stable
    last: CCHttpError | None = None
    for i, key in enumerate(keys, 1):
        try:
            result = await run(key)
            _CC_REFUSED_UNTIL.pop(key, None)
            return result
        except CCHttpError as exc:
            if exc.status not in CC_KEY_REFUSED_STATUSES:
                raise
            last = exc
            _CC_REFUSED_UNTIL[key] = time.monotonic() + _CC_KEY_COOLDOWN.get(exc.status, 60.0)
            log.warning("CloudConvert key %d/%d refused (HTTP %s) — %s",
                        i, len(keys), exc.status,
                        "trying the next one" if i < len(keys) else "no key left")
    if len(keys) > 1:
        raise RuntimeError(
            f"Toutes les clés CloudConvert sont refusées ou sans crédit "
            f"({last.status}). Ajoute une clé ou attends la remise à zéro du quota.")
    raise last


async def _post_job(api_key: str, payload: dict) -> dict:
    async with aiohttp.ClientSession(timeout=_TIMEOUT_SHORT) as sess:
        async with sess.post(f"{CC_API}/jobs", json=payload, headers=_headers(api_key)) as resp:
            data = await resp.json()
            if resp.status not in (200, 201):
                raise CCHttpError(
                    data.get("message") or f"CloudConvert job creation failed ({resp.status})",
                    resp.status)
            return data["data"]


async def _job_status(api_key: str, job_id: str) -> dict:
    async with aiohttp.ClientSession(timeout=_TIMEOUT_SHORT) as sess:
        async with sess.get(f"{CC_API}/jobs/{job_id}", headers=_headers(api_key)) as resp:
            data = await resp.json()
            if resp.status != 200:
                raise RuntimeError(data.get("message") or f"CloudConvert job fetch failed ({resp.status})")
            return data["data"]


async def _delete_job(api_key: str, job_id: str) -> None:
    """Best-effort: stop the job so it doesn't keep burning credits."""
    try:
        async with aiohttp.ClientSession(timeout=_TIMEOUT_SHORT) as sess:
            async with sess.delete(f"{CC_API}/jobs/{job_id}", headers=_headers(api_key)) as resp:
                log.info("CloudConvert: delete job %s -> HTTP %s", job_id, resp.status)
    except Exception as exc:  # noqa: BLE001
        log.warning("CloudConvert: could not delete job %s: %s", job_id, exc)


def _failure_reason(job: dict) -> str:
    for task in job.get("tasks") or []:
        if str(task.get("status") or "").lower() == "error":
            msg = task.get("message") or task.get("code") or "failed"
            return f"{task.get('name') or 'task'}: {msg}"
    return "Unknown CloudConvert error"


def _export_url(job: dict) -> str:
    for task in job.get("tasks") or []:
        if task.get("name") == "export":
            files = (task.get("result") or {}).get("files") or []
            if files and files[0].get("url"):
                return str(files[0]["url"])
    return ""


def _progress(job: dict) -> tuple[float, str]:
    tasks = job.get("tasks") or []
    finished = sum(1 for t in tasks if str(t.get("status")).lower() == "finished")
    pct = min(95.0, finished / len(tasks) * 100.0) if tasks else 0.0
    running = next((t.get("name") for t in tasks if str(t.get("status")).lower() == "processing"), None)
    label = {"import-video": "Import", "convert": "Compression", "export": "Export",
             "watermark": "Watermark", "import-logo": "Import",
             "keep-audio": "Voix FR"}.get(running or "", "CloudConvert")
    return pct, f"{label} · {pct:.0f}%"


async def _wait_for_job(api_key: str, job_id: str, progress_cb: ProgressCB = None,
                        timeout_s: int = 3600) -> dict:
    deadline = time.time() + timeout_s
    try:
        while time.time() < deadline:
            job = await _job_status(api_key, job_id)
            status = str(job.get("status") or "").lower()
            if status == "finished":
                if progress_cb:
                    await progress_cb(100.0, "Compression 100%")
                return job
            if status == "error":
                raise RuntimeError(_failure_reason(job))
            if progress_cb:
                pct, msg = _progress(job)
                await progress_cb(pct, msg)
            await asyncio.sleep(3)
    except asyncio.CancelledError:
        await _delete_job(api_key, job_id)
        raise
    raise RuntimeError(f"CloudConvert job {job_id} timed out.")


def _apply_cc_bitrate(convert: dict, resize: Optional[tuple[int, int]]) -> None:
    """Remplace le CRF par un débit vidéo (kbit/s) qui vise la taille voulue.
    360p -> ~80 Mo avec audio 96k ; autres -> ~180 Mo avec audio 128k.
    Sans durée connue, le CRF est gardé."""
    dur = _target_duration.get()
    if dur <= 0:
        return
    height = resize[1] if resize else 0
    small = 0 < height <= 360
    mb = 80.0 if small else 180.0
    audio = 96 if small else 128
    kbps = cbr_kbps_for(mb, dur, audio)
    convert.pop("crf", None)
    convert["video_bitrate"] = kbps
    convert["audio_bitrate"] = audio
    log.info("CloudConvert : débit visé %d kbit/s pour ~%d Mo (durée %.0f s)",
             kbps, mb, dur)


def _build_payload(*, video_url: str, input_format: str, output_filename: str,
                   crf: int, preset: str, resize: Optional[tuple[int, int]]) -> dict:
    convert: dict = {
        "operation": "convert",
        "input": "import-video",
        "input_format": input_format,
        "output_format": "mp4",
        "engine": "ffmpeg",
        "filename": os.path.basename(output_filename),
        "video_codec": "x264",
        "crf": crf,
        "preset": preset,
        "audio_codec": "aac",
        "audio_bitrate": 128,
    }
    if resize:
        convert["width"], convert["height"] = resize
    _apply_cc_bitrate(convert, resize)
    return {
        "tasks": {
            "import-video": {"operation": "import/url", "url": video_url},
            "convert": convert,
            "export": {"operation": "export/url", "input": "convert"},
        }
    }


async def _compress_remote_url_one(
    api_key: str,
    video_url: str,
    source_name: str,
    dest_dir: str,
    *,
    quality_profile: str = "balanced",
    resize: Optional[tuple[int, int]] = None,
    process_cb: ProgressCB = None,
    download_cb: ProgressCB = None,
    url_cb: Optional[Callable[[str], Awaitable[None]]] = None,
) -> str:
    """Compress a video (direct URL) with CloudConvert. Returns the local file path."""
    cfg = QUALITY_PROFILES[normalize_quality_profile(quality_profile)]
    clean_name = unquote(source_name)
    input_format = os.path.splitext(clean_name)[1].lstrip(".").lower() or "mp4"
    suffix = resolution_label(resize[1]) if resize else None
    output_name = build_final_name(clean_name, override_quality=suffix, output_ext="mp4", keep_quality_tag=True)
    output_path = os.path.join(dest_dir, output_name)

    payload = _build_payload(video_url=video_url, input_format=input_format,
                             output_filename=output_name, crf=cfg.crf,
                             preset=cfg.speed, resize=resize)
    job = await _post_job(api_key, payload)
    job = await _wait_for_job(api_key, job.get("id", "?"), process_cb)

    url = _export_url(job)
    if not url:
        raise RuntimeError("CloudConvert a terminé sans URL d'export.")
    if url_cb:
        try:
            await url_cb(url)
        except Exception as exc:  # noqa: BLE001
            log.warning("url_cb failed (non-blocking): %s", exc)
    return await _download_file(url, output_path, download_cb)


async def compress_remote_url(api_keys: str, *args, **kwargs):
    """compress_remote_url() trying each CloudConvert key in turn when one is out of
    credit or refused (see `cc_with_key_rotation`)."""
    return await cc_with_key_rotation(
        api_keys, lambda key: _compress_remote_url_one(key, *args, **kwargs))


async def _compress_local_file_one(api_key: str, local_path: str, dest_dir: str, *,
                                   quality_profile: str = "balanced",
                                   resize=None, process_cb: ProgressCB = None,
                                   download_cb: ProgressCB = None) -> str:
    from bot.services.freeconvert import _upload_file

    cfg = QUALITY_PROFILES[normalize_quality_profile(quality_profile)]
    name = os.path.basename(local_path)
    input_format = os.path.splitext(name)[1].lstrip(".").lower() or "mp4"
    suffix = resolution_label(resize[1]) if resize else None
    output_name = build_final_name(name, override_quality=suffix, output_ext="mp4", keep_quality_tag=True)

    payload = _build_payload(video_url="", input_format=input_format,
                             output_filename=output_name, crf=cfg.crf,
                             preset=cfg.speed, resize=resize)
    payload["tasks"]["import-video"] = {"operation": "import/upload"}
    job = await _post_job(api_key, payload)
    job_id = job.get("id", "?")
    try:
        form = None
        for _ in range(30):
            for task in job.get("tasks") or []:
                if task.get("name") == "import-video":
                    form = (task.get("result") or {}).get("form")
            if form:
                break
            await asyncio.sleep(2)
            job = await _job_status(api_key, job_id)
        if not form:
            raise RuntimeError("CloudConvert n'a pas renvoyé de formulaire d'upload.")
        await _upload_file(form["url"], form.get("parameters") or {}, local_path)
        job = await _wait_for_job(api_key, job_id, process_cb)
    except BaseException:
        await _delete_job(api_key, job_id)
        raise

    url = _export_url(job)
    if not url:
        raise RuntimeError("CloudConvert a terminé sans URL d'export.")
    return await _download_file(url, os.path.join(dest_dir, output_name), download_cb)


async def compress_local_file(api_keys: str, *args, **kwargs):
    return await cc_with_key_rotation(
        api_keys, lambda key: _compress_local_file_one(key, *args, **kwargs))


async def compress_with_fallback(
    *,
    fc_keys: str,
    cc_keys: str,
    video_url: str,
    source_name: str,
    dest_dir: str,
    prefer: str = "freeconvert",
    **kwargs,
) -> tuple[str, str]:
    """Try the preferred provider, then the other one on failure.

    Returns (file_path, provider_name). kwargs: quality_profile, resize,
    process_cb, download_cb, url_cb.
    """
    attempts = []
    if fc_keys:
        attempts.append(("freeconvert", lambda: convert_remote_url(
            fc_keys, video_url, source_name, dest_dir, **kwargs)))
    if cc_keys:
        attempts.append(("cloudconvert", lambda: compress_remote_url(
            cc_keys, video_url, source_name, dest_dir, **kwargs)))
    if not attempts:
        raise RuntimeError("Aucune clé FreeConvert ni CloudConvert configurée.")
    attempts.sort(key=lambda a: a[0] != prefer)

    last_exc: Optional[Exception] = None
    for name, run in attempts:
        try:
            return await run(), name
        except Exception as exc:  # noqa: BLE001 — CancelledError is not an Exception
            log.warning("Compression via %s failed: %s", name, exc)
            last_exc = exc
    raise RuntimeError(f"Toutes les compressions cloud ont échoué: {last_exc}")


# ── Watermark in the cloud (CloudConvert "watermark" operation) ──────────
_CC_POSITION = {
    "tr": ("top", "right"), "tl": ("top", "left"),
    "br": ("bottom", "right"), "bl": ("bottom", "left"),
    "c": ("center", "center"),
}


def build_watermark_payload(*, source_task: dict, output_filename: str,
                            text: str = "", image_b64: str = "",
                            image_name: str = "logo.png", position: str = "tr",
                            opacity: float = 0.6, font_size: int = 36) -> dict:
    """Job payload: import → watermark → export. Text is used when given,
    otherwise the logo image (sent inline as base64)."""
    vert, horiz = _CC_POSITION.get(position, _CC_POSITION["tr"])
    wm: dict = {
        "operation": "watermark", "input": "import-video",
        "filename": os.path.basename(output_filename),
        "layer": "above",
        "position_vertical": vert, "position_horizontal": horiz,
        "margin_vertical": 20, "margin_horizontal": 20,
        "opacity": max(5, min(100, int(round(opacity * 100)))),
    }
    tasks: dict = {"import-video": source_task}
    if text:
        wm["text"] = text
        wm["font_size"] = max(8, int(font_size))
        wm["font_color"] = "#FFFFFF"
    elif image_b64:
        tasks["import-logo"] = {"operation": "import/base64",
                                "file": image_b64, "filename": image_name}
        wm["image"] = "import-logo"
    else:
        raise RuntimeError("Aucun watermark configuré (texte ou logo).")
    tasks["watermark"] = wm
    tasks["export"] = {"operation": "export/url", "input": "watermark"}
    return {"tasks": tasks}


def _task(job: dict, name: str) -> dict:
    return next((t for t in job.get("tasks") or [] if t.get("name") == name), {})


async def _run_watermark_job(api_key: str, payload: dict, out_path: str, *,
                             upload_path: str = "",
                             process_cb: ProgressCB = None,
                             download_cb: ProgressCB = None) -> str:
    from bot.services.freeconvert import _upload_file

    job = await _post_job(api_key, payload)
    job_id = job.get("id", "?")
    try:
        if upload_path:
            form = None
            for _ in range(30):
                form = ((_task(job, "import-video").get("result") or {}).get("form"))
                if form:
                    break
                await asyncio.sleep(1)
                job = await _job_status(api_key, job_id)
            if not form:
                raise RuntimeError("CloudConvert n'a pas renvoyé de formulaire d'upload.")
            await _upload_file(form["url"], form.get("parameters") or {}, upload_path)
        job = await _wait_for_job(api_key, job_id, process_cb)
    except BaseException:
        await _delete_job(api_key, job_id)
        raise
    url = _export_url(job)
    if not url:
        raise RuntimeError("CloudConvert a terminé sans URL d'export.")
    return await _download_file(url, out_path, download_cb)


def _logo_b64(path: str) -> str:
    import base64
    try:
        with open(path, "rb") as fh:
            return base64.b64encode(fh.read()).decode()
    except OSError:
        return ""


async def _watermark_cloud_one(
    api_key: str,
    *,
    dest_dir: str,
    source_name: str,
    video_url: str = "",
    local_path: str = "",
    text: str = "",
    image_path: str = "",
    position: str = "tr",
    opacity: float = 0.6,
    font_size: int = 36,
    process_cb: ProgressCB = None,
    download_cb: ProgressCB = None,
) -> str:
    """Burn a watermark into a video on CloudConvert's servers and download
    the result. Give either `video_url` (direct link, nothing is uploaded from
    here) or `local_path` (uploaded to CloudConvert). Returns the local path.
    """
    if bool(video_url) == bool(local_path):
        raise ValueError("Give exactly one of video_url / local_path.")
    clean = os.path.basename(unquote(source_name)) or "video.mp4"
    out_name = clean if "." in clean else clean + ".mp4"
    out_path = os.path.join(dest_dir, "wm_" + out_name)
    source = ({"operation": "import/url", "url": video_url} if video_url
              else {"operation": "import/upload"})
    payload = build_watermark_payload(
        source_task=source, output_filename=out_name, text=text,
        image_b64=("" if text else _logo_b64(image_path)),
        image_name=os.path.basename(image_path) or "logo.png",
        position=position, opacity=opacity, font_size=font_size)
    return await _run_watermark_job(
        api_key, payload, out_path, upload_path=local_path,
        process_cb=process_cb, download_cb=download_cb)


# ── Keep ONE audio track (the French one) on CloudConvert ───────────────


async def watermark_cloud(api_keys: str, *args, **kwargs):
    """watermark_cloud() trying each CloudConvert key in turn when one is out of
    credit or refused (see `cc_with_key_rotation`)."""
    return await cc_with_key_rotation(
        api_keys, lambda key: _watermark_cloud_one(key, *args, **kwargs))


def _safe_ext(name: str) -> str:
    ext = os.path.splitext(unquote(name or ""))[1].lstrip(".").lower()
    return ext if re.fullmatch(r"[a-z0-9]{2,5}", ext) else "mkv"


def build_keep_audio_payload(*, video_url: str, source_name: str,
                             audio_index: int) -> dict:
    """import/url → ffmpeg `command` (stream copy, video + ONE audio track) →
    export/url. Fixed file names (in.<ext>/out.<ext>) so odd characters in the
    real name can never break the ffmpeg command line."""
    ext = _safe_ext(source_name)
    args = (f"-hide_banner -y -i /input/import-video/in.{ext} "
            f"-map 0:v? -map 0:a:{int(audio_index)} -c copy -map_chapters 0 "
            f"/output/out.{ext}")
    return {"tasks": {
        "import-video": {"operation": "import/url", "url": video_url,
                         "filename": f"in.{ext}"},
        "keep-audio": {"operation": "command", "input": "import-video",
                       "engine": "ffmpeg", "command": "ffmpeg",
                       "arguments": args},
        "export": {"operation": "export/url", "input": "keep-audio"},
    }}


class CloudAudioCopy:
    """A video on CloudConvert's servers that has only the chosen audio track.
    `url` can be imported by FreeConvert; `delete()` removes the job."""

    def __init__(self, url: str, api_key: str, job_id: str) -> None:
        self.url, self._key, self._job_id = url, api_key, job_id

    async def delete(self) -> None:
        await _delete_job(self._key, self._job_id)


async def _keep_audio_cloud_one(api_key: str, *, video_url: str, source_name: str,
                           audio_index: int,
                           process_cb: ProgressCB = None) -> CloudAudioCopy:
    """Nothing is downloaded here: CloudConvert fetches `video_url`, copies the
    video + the audio track number `audio_index` (stream copy, no re-encode)
    and hands back a temporary URL of the result."""
    job = await _post_job(api_key, build_keep_audio_payload(
        video_url=video_url, source_name=source_name, audio_index=audio_index))
    job_id = job.get("id", "?")
    try:
        job = await _wait_for_job(api_key, job_id, process_cb)
    except BaseException:
        await _delete_job(api_key, job_id)
        raise
    url = _export_url(job)
    if not url:
        await _delete_job(api_key, job_id)
        raise RuntimeError("CloudConvert a terminé sans URL d'export.")
    return CloudAudioCopy(url, api_key, job_id)


async def keep_audio_cloud(api_keys: str, *args, **kwargs):
    """keep_audio_cloud() trying each CloudConvert key in turn when one is out of
    credit or refused (see `cc_with_key_rotation`)."""
    return await cc_with_key_rotation(
        api_keys, lambda key: _keep_audio_cloud_one(key, *args, **kwargs))
