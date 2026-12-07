"""Compression via CloudConvert (API v2) + automatic fallback with FreeConvert.

Place this file in bot/services/cloudconvert.py

Env var: CLOUDCONVERT_API_KEYS  (one or more keys, comma-separated)
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Awaitable, Callable, Optional
from urllib.parse import unquote

import aiohttp

from bot.services.freeconvert import (
    QUALITY_PROFILES,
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


async def _post_job(api_key: str, payload: dict) -> dict:
    async with aiohttp.ClientSession(timeout=_TIMEOUT_SHORT) as sess:
        async with sess.post(f"{CC_API}/jobs", json=payload, headers=_headers(api_key)) as resp:
            data = await resp.json()
            if resp.status not in (200, 201):
                raise RuntimeError(data.get("message") or f"CloudConvert job creation failed ({resp.status})")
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
    label = {"import-video": "Import", "convert": "Compression", "export": "Export"}.get(running or "", "CloudConvert")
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
    return {
        "tasks": {
            "import-video": {"operation": "import/url", "url": video_url},
            "convert": convert,
            "export": {"operation": "export/url", "input": "convert"},
        }
    }


async def compress_remote_url(
    api_keys: str,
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
    api_key = await pick_working_key(parse_api_keys(api_keys))
    cfg = QUALITY_PROFILES[normalize_quality_profile(quality_profile)]
    clean_name = unquote(source_name)
    input_format = os.path.splitext(clean_name)[1].lstrip(".").lower() or "mp4"
    suffix = resolution_label(resize[1]) if resize else None
    output_name = build_final_name(clean_name, override_quality=suffix, output_ext="mp4")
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
