from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional
from urllib.parse import unquote

import aiohttp

from bot.services.house_style import apply_hardsub_style, DEFAULT_STYLE_KEY
from bot.services.smart_rename import build_final_name, resolution_label
from bot.services.codec_profiles import (
    RESIZE_CHOICES,
    current_settings,
    fc_video_options,
    merge_fc_video_options,
    normalize_codec,
)

log = logging.getLogger(__name__)

FC_API = "https://api.freeconvert.com/v1"
_TIMEOUT_SHORT = aiohttp.ClientTimeout(total=30)
_TIMEOUT_DOWNLOAD = aiohttp.ClientTimeout(total=7200)

ProgressCB = Optional[Callable[[float, str], Awaitable[None]]]

# ── Taille visée (H.264 à débit fixe, CBR) ──────────────────────────────
from contextvars import ContextVar

# Durée (s) de la vidéo en cours : réglée par fc_pipeline avant l'envoi.
target_duration: ContextVar = ContextVar("target_duration", default=0.0)


def cbr_kbps_for(mb: float, duration_s: float, audio_kbps: int) -> int:
    """Débit vidéo (kbit/s) pour que la vidéo + l'audio pèsent ~ `mb` Mo."""
    total = mb * 1024 * 1024 * 8 / duration_s / 1000
    return max(250, min(16000, int(total - audio_kbps)))


def _target_mb(opts: dict) -> float:
    """80 Mo pour 360p, 180 Mo pour tout le reste (720p, original)."""
    try:
        height = int(str(opts.get("video_screen_size") or "").split(":")[1])
    except (IndexError, ValueError):
        height = 0
    return 80.0 if 0 < height <= 360 else 180.0


def apply_size_target(payload: dict) -> None:
    """Remplace le CRF par un débit fixe sur chaque tâche H.264 du payload."""
    dur = target_duration.get()
    if dur <= 0:
        return                      # durée inconnue : on garde le CRF
    for task in (payload.get("tasks") or {}).values():
        if not isinstance(task, dict) or task.get("operation") != "convert":
            continue
        opts = task.get("options")
        if not isinstance(opts, dict):
            continue
        if opts.get("video_codec") != "libx264" or opts.get("video_rate_control_h264") == "cbr":
            continue
        audio = int(str(opts.get("audio_bitrate_aac", "128k")).rstrip("k") or 128)
        mb = _target_mb(opts)
        kbps = cbr_kbps_for(mb, dur, audio)
        opts.pop("video_crf_h264", None)
        opts["video_rate_control_h264"] = "cbr"
        opts["video_cbr_h264"] = "custom"
        opts["custom_video_cbr_h264"] = kbps
        log.info("Débit visé : %d kbit/s pour ~%d Mo (durée %.0f s)", kbps, mb, dur)



@dataclass(frozen=True)
class QualityProfile:
    key: str
    label: str
    crf: int
    speed: str
    low_res_bonus: int = 0     # +bonus CRF at <=480p, +2*bonus at <=360p (smaller files)
    audio_kbps: int = 0        # 0 = use the Settings audio bitrate; else a cap


QUALITY_PROFILES = {
    "light": QualityProfile("light", "Light", 23, "veryfast",
                            low_res_bonus=0, audio_kbps=96),
    "turbo": QualityProfile("turbo", "Turbo", 25, "ultrafast"),
    "fast": QualityProfile("fast", "Fast", 25, "veryfast"),
    "balanced": QualityProfile("balanced", "Balanced", 23, "medium"),
    "small": QualityProfile("small", "Small", 28, "faster"),
    "best": QualityProfile("best", "Best", 21, "slow"),
}


def normalize_quality_profile(profile: str | None) -> str:
    profile = (profile or "balanced").strip().lower()
    return profile if profile in QUALITY_PROFILES else "balanced"


def quality_label(profile: str | None) -> str:
    return QUALITY_PROFILES[normalize_quality_profile(profile)].label


def parse_api_keys(raw: str) -> list[str]:
    """Keys from a comma-separated string, in order, without duplicates (the
    same key listed twice would only waste a rotation attempt)."""
    keys: list[str] = []
    for key in (raw or "").split(","):
        key = key.strip()
        if key and key not in keys:
            keys.append(key)
    return keys


def _tune_options(options: dict, cfg: QualityProfile, height: int = 0) -> None:
    """Profile tuning on top of the generic options: a slightly higher CRF for
    small resolutions (they hardly show the difference, files get lighter) and
    an audio bitrate cap."""
    if cfg.low_res_bonus and height and "video_crf_h264" in options:
        step = 2 if height <= 360 else 1 if height <= 480 else 0
        options["video_crf_h264"] = options["video_crf_h264"] + step * cfg.low_res_bonus
    if cfg.audio_kbps and options.get("audio_codec") == "aac":
        current = str(options.get("audio_bitrate_aac", "128k")).rstrip("k")
        try:
            kbps = min(int(current), cfg.audio_kbps)
        except ValueError:
            kbps = cfg.audio_kbps
        options["audio_bitrate_aac"] = f"{kbps}k"


async def _profile_for(api_key: str, quality_profile: str,
                       input_format: str) -> QualityProfile:
    """Selected profile; « turbo » uses the fastest encoding speed that
    FreeConvert really offers (never an unsupported value)."""
    from dataclasses import replace
    from bot.services.codec_profiles import fastest_fc_speed
    cfg = QUALITY_PROFILES[normalize_quality_profile(quality_profile)]
    if cfg.key == "turbo":
        cfg = replace(cfg, speed=await fastest_fc_speed(input_format, api_key))
    return cfg


async def _codec_setup(api_key: str, codec: Optional[str], cfg: QualityProfile, input_format: str):
    """→ (codec_effectif, options FC à fusionner, débit audio en kbps).

    codec=None -> codec choisi dans Settings → Encode.
    Pour H.264 les options sont vides : le payload historique ne bouge pas.
    """
    s = current_settings()
    key = normalize_codec(codec or s["codec"])
    effective, opts = await fc_video_options(
        key, cfg.crf, cfg.speed, input_format=input_format, api_key=api_key,
    )
    return effective, opts, s["audio_kbps"]


async def get_account_info(api_key: str) -> dict:
    """
    FreeConvert n'a pas d'endpoint 'credits' aussi direct que CloudConvert ;
    on teste juste que la clé est valide via un ping léger sur /process/jobs.
    """
    headers = {"Authorization": f"Bearer {api_key}"}
    try:
        async with aiohttp.ClientSession(timeout=_TIMEOUT_SHORT) as sess:
            async with sess.get(f"{FC_API}/process/jobs?per_page=1", headers=headers) as resp:
                if resp.status == 200:
                    return {"valid": True, "error": None}
                return {"valid": False, "error": f"HTTP {resp.status}"}
    except Exception as exc:
        return {"valid": False, "error": str(exc)}


async def pick_working_key(api_keys: list[str]) -> str:
    if not api_keys:
        raise RuntimeError("FreeConvert API key is missing.")
    if len(api_keys) == 1:
        return api_keys[0]

    results = await asyncio.gather(*(get_account_info(key) for key in api_keys))
    for key, info in zip(api_keys, results):
        if info.get("valid"):
            return key
    raise RuntimeError("Aucune clé FreeConvert valide/disponible.")


class FCHttpError(RuntimeError):
    """Job creation refused by FreeConvert (carries the HTTP status)."""

    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


# Key problems: bad/revoked key, out of credits (402), forbidden, rate-limited.
KEY_REFUSED_STATUSES = (401, 402, 403, 429)


# A key that was just refused goes to the back of the line for a while, so the
# next jobs do not waste a request on it first (it is still tried last).
_KEY_COOLDOWN = {401: 1800.0, 402: 1800.0, 403: 1800.0, 429: 60.0}
_REFUSED_UNTIL: dict[str, float] = {}


async def with_key_rotation(api_keys: str, run):
    """Call `await run(api_key)` with each key in turn until one is accepted.

    Moves on to the next key only when FreeConvert refuses to CREATE the job
    because of the key itself (401/402/403/429); nothing has been processed
    at that point, so retrying is safe. Any other error is raised at once.
    """
    keys = parse_api_keys(api_keys)
    if not keys:
        raise RuntimeError("FreeConvert API key is missing.")
    now = time.monotonic()
    keys.sort(key=lambda k: _REFUSED_UNTIL.get(k, 0.0) > now)   # stable
    last: FCHttpError | None = None
    for i, key in enumerate(keys, 1):
        try:
            result = await run(key)
            _REFUSED_UNTIL.pop(key, None)
            return result
        except FCHttpError as exc:
            if exc.status not in KEY_REFUSED_STATUSES:
                raise
            last = exc
            _REFUSED_UNTIL[key] = time.monotonic() + _KEY_COOLDOWN.get(exc.status, 60.0)
            log.warning("FreeConvert key %d/%d refused (HTTP %s) — %s",
                        i, len(keys), exc.status,
                        "trying the next one" if i < len(keys) else "no key left")
    if len(keys) > 1:
        raise FCHttpError(
            f"Toutes les clés FreeConvert sont refusées ou sans crédit "
            f"({last.status}). Ajoute une clé ou attends la remise à zéro du quota.",
            last.status)
    raise last


async def _post_job(api_key: str, payload: dict) -> dict:
    apply_size_target(payload)
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    async with aiohttp.ClientSession(timeout=_TIMEOUT_SHORT) as sess:
        async with sess.post(f"{FC_API}/process/jobs", json=payload, headers=headers) as resp:
            data = await resp.json()
            if resp.status not in (200, 201):
                if resp.status == 402:
                    raise FCHttpError(
                        "Crédits FreeConvert épuisés (402) — ajoute une autre clé "
                        "(FC_API_KEYS / FC_COMPRESSE) ou attends la remise à zéro du quota.", 402)
                raise FCHttpError(
                    data.get("message") or f"FreeConvert job creation failed ({resp.status})",
                    resp.status)
    return data


async def _job_status(api_key: str, job_id: str) -> dict:
    headers = {"Authorization": f"Bearer {api_key}"}
    async with aiohttp.ClientSession(timeout=_TIMEOUT_SHORT) as sess:
        async with sess.get(f"{FC_API}/process/jobs/{job_id}", headers=headers) as resp:
            data = await resp.json()
            if resp.status != 200:
                raise RuntimeError(data.get("message") or f"FreeConvert job fetch failed ({resp.status})")
    return data


async def _delete_job(api_key: str, job_id: str) -> None:
    """Best-effort : demande à FreeConvert de supprimer/annuler le job
    (appelé quand la tâche du bot est annulée, pour que le job ne continue
    pas à tourner et consommer des crédits côté FreeConvert).

    NOTE : l'endpoint DELETE /process/jobs/{id} n'a pas pu être confirmé
    dans la doc FreeConvert. Le résultat (HTTP xxx) est loggué : un 404/405
    veut dire qu'il faut corriger l'URL. Ne lève jamais d'exception."""
    headers = {"Authorization": f"Bearer {api_key}"}
    try:
        async with aiohttp.ClientSession(timeout=_TIMEOUT_SHORT) as sess:
            async with sess.delete(f"{FC_API}/process/jobs/{job_id}", headers=headers) as resp:
                log.info("FreeConvert : suppression du job %s -> HTTP %s", job_id, resp.status)
    except Exception as exc:
        log.warning("FreeConvert : impossible de supprimer le job %s: %s", job_id, exc)


def _find_task(job: dict, name: str) -> Optional[dict]:
    for task in job.get("tasks", []):
        if task.get("name") == name:
            return task
    return None


def _task_export_url(task: dict) -> str:
    result = task.get("result") or {}
    url = result.get("url")
    if url:
        return str(url)
    files = result.get("files") or []
    if files and files[0].get("url"):
        return str(files[0]["url"])
    return ""


def _export_url(job: dict) -> str:
    export_task = _find_task(job, "export")
    if not export_task:
        return ""
    return _task_export_url(export_task)


def _job_failure_reason(job: dict) -> str:
    for task in job.get("tasks", []):
        if str(task.get("status") or "").lower() in {"error", "failed"}:
            msg = task.get("message") or (task.get("result") or {}).get("message")
            name = task.get("name") or task.get("operation") or "task"
            return f"{name}: {msg}" if msg else f"{name} failed"
    return str(job.get("message") or "Unknown FreeConvert error")


def _stage_pct(status: str) -> float:
    """Convertit le statut (grossier) d'une tâche FreeConvert en un
    pourcentage indicatif. L'API FreeConvert ne renvoie qu'un statut par
    tâche (waiting/processing/completed), jamais de pourcentage continu
    -- ce n'est donc qu'une estimation par palier (0/50/100), pas une
    progression fluide comme pour le téléchargement du résultat."""
    status = (status or "").lower()
    if status == "completed":
        return 100.0
    if status in {"processing", "running"}:
        return 50.0
    return 0.0


def _detailed_progress(job: dict) -> tuple[float, str]:
    """Construit un message de progression détaillé "Import X% ·
    Compression Y%, Z%" à partir des tâches du job. Générique : marche
    aussi bien pour un job hardsub_remote_url/convert_remote_url (une
    seule tâche "hardsub"/"convert") que pour convert_local_file_multi
    (plusieurs tâches "convert_{quality}"). Les tâches "export_*"
    (préparation du lien de téléchargement côté FreeConvert, rapide) ne
    sont pas affichées séparément, elles comptent juste dans le calcul
    du pourcentage global.
    """
    tasks = job.get("tasks") or []

    import_status = None
    convert_stages: list[tuple[str, str]] = []  # (label, status)

    for task in tasks:
        name = str(task.get("name") or "")
        status = str(task.get("status") or "")

        if name == "import-video":
            import_status = status
        elif name == "hardsub" or name == "convert" or name.startswith("convert_"):
            label = name.split("_", 1)[1] if "_" in name else "vidéo"
            convert_stages.append((label, status))

    parts = []
    if import_status is not None:
        parts.append(f"Import {_stage_pct(import_status):.0f}%")
    if convert_stages:
        detail = ", ".join(f"{label} {_stage_pct(status):.0f}%" for label, status in convert_stages)
        parts.append(f"Compression {detail}")

    msg = " · ".join(parts) if parts else str(job.get("status") or "FreeConvert")

    finished = sum(1 for t in tasks if str(t.get("status")).lower() == "completed")
    overall_pct = min(95.0, (finished / len(tasks) * 100.0)) if tasks else 0.0
    return overall_pct, msg


_FINAL_STATES = {"completed", "failed", "error", "cancelled", "canceled"}
_DEAD_STATES = {"failed", "error", "cancelled", "canceled"}


def _quality_settled(job: dict, quality: str) -> bool:
    """True once a quality can no longer change: its export has a link / has
    ended, or its conversion (or the shared import) failed."""
    export = _find_task(job, f"export_{quality}")
    if export and (_task_export_url(export)
                   or str(export.get("status") or "").lower() in _FINAL_STATES):
        return True
    for name in (f"convert_{quality}", "import-video"):
        task = _find_task(job, name)
        if task and str(task.get("status") or "").lower() in _DEAD_STATES:
            return True
    return False


def _multi_ready(job: dict, qualities: list[str]) -> bool:
    """A multi-quality job is done when EVERY quality is settled. FreeConvert
    can report the whole job "completed" while another quality is still being
    compressed, so the job status alone can't be trusted here."""
    if all(_quality_settled(job, q) for q in qualities):
        return True
    if str(job.get("status") or "").lower() in {"failed", "error"}:
        # Failed job: if nothing is still running, nothing more will arrive.
        return not any(str(t.get("status") or "").lower() in {"processing", "running"}
                       for t in job.get("tasks") or [])
    return False


async def _wait_for_job(
    api_key: str,
    job_id: str,
    progress_cb: ProgressCB = None,
    timeout_s: int = 3600,
    ready: Optional[Callable[[dict], bool]] = None,
    on_poll: Optional[Callable[[dict], Awaitable[None]]] = None,
) -> dict:
    """Attend la fin du job FreeConvert. Si la tâche du bot est annulée
    pendant l'attente (bouton Cancel), le job est aussi supprimé côté
    FreeConvert (best-effort, voir _delete_job) avant de repropager
    l'annulation.

    `ready` (optionnel) : prédicat « tout est vraiment fini » pour les jobs
    à plusieurs sorties. Avec lui, un job « completed » dont une sortie est
    encore en cours continue d'être attendu, et un job « failed » est rendu
    à l'appelant (qui lit tâche par tâche) au lieu de lever tout de suite."""
    deadline = time.time() + timeout_s
    try:
        while time.time() < deadline:
            job = await _job_status(api_key, job_id)
            if on_poll:
                await on_poll(job)     # may raise: that stops the wait
            status = str(job.get("status") or "")
            done = ready(job) if ready else True
            if status == "completed" and done:
                if progress_cb:
                    await progress_cb(100.0, "Import 100% · Compression 100%")
                return job
            if status in {"failed", "error"}:
                if ready is None:
                    raise RuntimeError(_job_failure_reason(job))
                if done:
                    return job

            pct, detail_msg = _detailed_progress(job)
            if progress_cb:
                await progress_cb(pct, detail_msg)
            await asyncio.sleep(3)
    except asyncio.CancelledError:
        await _delete_job(api_key, job_id)
        raise
    raise RuntimeError(f"FreeConvert job {job_id} timed out.")


async def _download_file_aiohttp(url: str, dest_path: str, progress_cb: ProgressCB = None) -> str:
    """Fallback mono-connexion (utilisé seulement si aria2c est indisponible)."""
    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    async with aiohttp.ClientSession(timeout=_TIMEOUT_DOWNLOAD) as sess:
        async with sess.get(url) as resp:
            if resp.status != 200:
                raise RuntimeError(f"FreeConvert export download failed ({resp.status}).")
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            if progress_cb:
                await progress_cb(0.0, "Téléchargement du résultat (mono-connexion)")
            with open(dest_path, "wb") as fh:
                async for chunk in resp.content.iter_chunked(1024 * 512):
                    fh.write(chunk)
                    done += len(chunk)
                    if progress_cb and total > 0:
                        await progress_cb(min(100.0, done / total * 100.0), "Téléchargement du résultat")
    if progress_cb:
        await progress_cb(100.0, "Téléchargement terminé")
    return dest_path


def _parse_aria2_pct(line: str) -> Optional[float]:
    """Extrait le pourcentage d'une ligne de log aria2c du style '12MiB/345MiB(3%)'."""
    if "ETA:" not in line:
        return None
    try:
        parts = line.split()
        token = next((p for p in parts if "(" in p and ")" in p and "/" in p), None)
        if not token:
            return None
        pct_str = token[token.find("(") + 1: token.find(")")]
        match = re.findall(r"\d+\.\d+|\d+", pct_str)
        if not match:
            return None
        return max(0.0, min(100.0, float(match[0])))
    except Exception:
        return None


async def _download_file(url: str, dest_path: str, progress_cb: ProgressCB = None) -> str:
    """
    Télécharge le résultat FreeConvert.

    IMPORTANT : contrairement à un download classique, le lien d'export
    FreeConvert semble être à usage unique / ne pas supporter les requêtes
    multi-plages (multi-connexion) — ouvrir plusieurs connexions vers cette
    URL fait planter le download (voire invalide le lien). On force donc
    UNE SEULE connexion (-x1 -s1), avec un timeout de sécurité pour ne
    jamais rester bloqué indéfiniment si le lien pose problème.

    Si la tâche du bot est annulée pendant le téléchargement, le process
    aria2c est tué (sinon il continuerait en arrière-plan).
    """
    dest_dir = os.path.dirname(dest_path) or "."
    dest_name = os.path.basename(dest_path)
    os.makedirs(dest_dir, exist_ok=True)

    cmd = [
        "aria2c",
        "-x1", "-s1",
        "--seed-time=0",
        "--summary-interval=1",
        "--max-tries=3",
        "--retry-wait=2",
        "--console-log-level=notice",
        "-d", dest_dir,
        "-o", dest_name,
        url,
    ]

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
    except FileNotFoundError:
        log.warning("aria2c introuvable, fallback sur aiohttp mono-connexion.")
        return await _download_file_aiohttp(url, dest_path, progress_cb)

    if progress_cb:
        await progress_cb(0.0, "Téléchargement (aria2c mono-connexion)")

    assert proc.stdout is not None

    async def _read_output():
        while True:
            line_bytes = await proc.stdout.readline()
            if not line_bytes:
                break
            line = line_bytes.decode("utf-8", errors="replace")
            pct = _parse_aria2_pct(line)
            if pct is not None and progress_cb:
                await progress_cb(pct, "Téléchargement (aria2c mono-connexion)")

    try:
        await asyncio.wait_for(_read_output(), timeout=1800)
        code = await asyncio.wait_for(proc.wait(), timeout=30)
    except asyncio.CancelledError:
        # Annulation demandée (bouton Cancel) : on ne laisse pas aria2c
        # tourner en tâche de fond.
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass
        raise
    except asyncio.TimeoutError:
        log.warning("aria2c bloqué trop longtemps, on force l'arrêt et fallback sur aiohttp.")
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass
        return await _download_file_aiohttp(url, dest_path, progress_cb)

    if code != 0 or not os.path.exists(dest_path):
        log.warning("aria2c a échoué (code %s), fallback sur aiohttp.", code)
        return await _download_file_aiohttp(url, dest_path, progress_cb)

    if progress_cb:
        await progress_cb(100.0, "Téléchargement terminé")
    return dest_path


def _encode_subtitle_b64(subtitle_path: str) -> str:
    with open(subtitle_path, "rb") as fh:
        return base64.b64encode(fh.read()).decode("ascii")


def _source_task(video_url: str) -> dict:
    """import/url for a remote video, import/upload for a local one
    (video_url empty → the file is uploaded right after the job is created)."""
    if video_url:
        return {"operation": "import/url", "url": video_url}
    return {"operation": "import/upload"}


async def _post_job_with_source(api_key: str, payload: dict,
                                local_video_path: str = "") -> dict:
    apply_size_target(payload)
    """Create the job; when the video is a local file (import/upload), wait
    for the upload form and send the file. The job is deleted on any failure."""
    job = await _post_job(api_key, payload)
    if not local_video_path:
        return job
    job_id = job.get("id", "?")
    try:
        form = None
        for _ in range(30):
            task = _find_task(job, "import-video")
            form = ((task or {}).get("result") or {}).get("form")
            if form:
                break
            await asyncio.sleep(2)
            job = await _job_status(api_key, job_id)
        if not form:
            raise RuntimeError("FreeConvert n'a pas renvoyé de formulaire d'upload.")
        await _upload_file(form["url"], form.get("parameters") or {}, local_video_path)
    except BaseException:
        await _delete_job(api_key, job_id)
        raise
    return job


def _prepare_subtitle_b64(subtitle_path: str, dest_dir: str, base: str,
                          style_key: str) -> str:
    """Styled subtitle, base64-encoded for FreeConvert. Empty `subtitle_path`
    → "" : no subtitle at all (the video is only converted)."""
    if not subtitle_path:
        return ""
    styled_sub_path = os.path.join(dest_dir, f"{base}.VOSTFR.ass")
    apply_hardsub_style(subtitle_path, styled_sub_path, style_key=style_key)
    try:
        return _encode_subtitle_b64(styled_sub_path)
    finally:
        if os.path.exists(styled_sub_path):
            try:
                os.remove(styled_sub_path)
            except Exception as exc:
                log.warning("Impossible de supprimer le sous-titre stylé temporaire: %s", exc)


def _add_subtitle_options(options: dict, subtitle_b64: str) -> None:
    """Burn-in options — only when there is a subtitle to burn."""
    if subtitle_b64:
        options["subtitle_add"] = "upload"
        options["subtitle"] = subtitle_b64
        options["subtitle_mode"] = "hard"


def _create_hardsub_payload(
    *,
    video_url: str,
    input_format: str,
    output_format: str,
    output_filename: str,
    subtitle_b64: str,
    crf: int,
    speed: str,
    resize: Optional[tuple[int, int]] = None,
) -> dict:
    options = {
        "video_codec": "libx264",
        "video_rate_control_h264": "crf",
        "video_crf_h264": crf,
        "video_encoding_speed_h264_265": speed,
        "audio_codec": "aac",
        "audio_bitrate_aac": "128k",
    }
    _add_subtitle_options(options, subtitle_b64)
    if resize:
        width, height = resize
        options["adjust_video_settings"] = "change-resolution"
        options["video_screen_size"] = f"{width}:{height}"

    return {
        "tasks": {
            "import-video": _source_task(video_url),
            "hardsub": {
                "operation": "convert",
                "input": "import-video",
                "input_format": input_format,
                "output_format": output_format,
                "filename": os.path.basename(output_filename),
                "options": options,
            },
            "export": {
                "operation": "export/url",
                "input": ["hardsub"],
            },
        }
    }


async def _hardsub_remote_url_one(
    api_key: str,
    video_url: str,
    source_name: str,
    subtitle_path: str,
    dest_dir: str,
    *,
    quality_profile: str = "balanced",
    resize: Optional[tuple[int, int]] = None,
    style_key: str = DEFAULT_STYLE_KEY,
    codec: Optional[str] = None,
    local_video_path: str = "",
    process_cb: ProgressCB = None,
    download_cb: ProgressCB = None,
    url_cb: Optional[Callable[[str], Awaitable[None]]] = None,
) -> str:
    """
    Brûle des sous-titres dans une vidéo via FreeConvert, en forçant le style
    ASS (police/contour/ombre) avant envoi puisque FreeConvert applique
    tel quel le style écrit dans le fichier sous-titre reçu.

    `style_key` sélectionne le preset de rendu ("a", "b", "c", "d", voir
    house_style.STYLE_PRESETS) ou "orig" (No change : le sous-titre part
    avec son style d'origine, voir house_style.NO_CHANGE_KEY).

    resize : optionnel — (largeur, hauteur) cible.

    codec : optionnel — "h264" | "hevc" | "av1". None = codec choisi dans
    Settings → Encode (H.264 par défaut). Si FreeConvert ne propose pas le
    codec demandé en MP4, repli sur H.264 (le nom du fichier suit).

    url_cb : optionnel — appelé avec le lien de téléchargement direct dès
    que FreeConvert a fini son job, AVANT qu'on commence à télécharger le
    résultat.
    """

    clean_source_name = unquote(source_name)

    base = os.path.splitext(os.path.basename(clean_source_name))[0]
    input_format = os.path.splitext(clean_source_name)[1].lstrip(".").lower() or "mkv"
    cfg = await _profile_for(api_key, quality_profile, input_format)

    codec_key, fc_codec_opts, audio_kbps = await _codec_setup(api_key, codec, cfg, input_format)

    quality_override = resolution_label(resize[1]) if resize else None
    output_name = build_final_name(
        clean_source_name, override_quality=quality_override, output_ext="mp4",
        lang_tag=bool(subtitle_path),
    )
    output_path = os.path.join(dest_dir, output_name)

    subtitle_b64 = _prepare_subtitle_b64(subtitle_path, dest_dir, base, style_key)

    payload = _create_hardsub_payload(
        video_url=video_url,
        input_format=input_format,
        output_format="mp4",
        output_filename=output_name,
        subtitle_b64=subtitle_b64,
        crf=cfg.crf,
        speed=cfg.speed,
        resize=resize,
    )
    merge_fc_video_options(payload["tasks"]["hardsub"]["options"], fc_codec_opts, audio_kbps)
    _tune_options(payload["tasks"]["hardsub"]["options"], cfg,
                  resize[1] if resize else 0)

    job = await _post_job_with_source(api_key, payload, local_video_path)
    job_id = job.get("id", "?")
    job = await _wait_for_job(api_key, job_id, process_cb)
    url = _export_url(job)
    if not url:
        raise RuntimeError("FreeConvert a terminé sans URL d'export.")

    if url_cb:
        try:
            await url_cb(url)
        except Exception as exc:
            log.warning("url_cb a échoué (non bloquant): %s", exc)

    return await _download_file(url, output_path, download_cb)


async def hardsub_remote_url(api_keys: str, *args, **kwargs):
    """hardsub_remote_url() trying each FreeConvert key in turn when one is out of
    credit or refused (see `with_key_rotation`)."""
    return await with_key_rotation(
        api_keys, lambda key: _hardsub_remote_url_one(key, *args, **kwargs))


def _create_hardsub_multi_payload(
    *,
    video_url: str,
    input_format: str,
    output_format: str,
    qualities: dict[str, Optional[tuple[int, int]]],
    output_filenames: dict[str, str],
    subtitle_b64: str,
    crf: int,
    speed: str,
) -> dict:
    """Un seul import/url de la vidéo, puis un hardsub + un export par entrée
    de `qualities` — le sous-titre (déjà stylé) et la vidéo ne sont envoyés
    qu'une fois, quel que soit le nombre de sorties demandées."""
    tasks: dict = {
        "import-video": _source_task(video_url),
    }
    for quality, resize in qualities.items():
        options = {
            "video_codec": "libx264",
            "video_rate_control_h264": "crf",
            "video_crf_h264": crf,
            "video_encoding_speed_h264_265": speed,
            "audio_codec": "aac",
            "audio_bitrate_aac": "128k",
        }
        _add_subtitle_options(options, subtitle_b64)
        if resize:
            width, height = resize
            options["adjust_video_settings"] = "change-resolution"
            options["video_screen_size"] = f"{width}:{height}"
        convert_name = f"convert_{quality}"
        tasks[convert_name] = {
            "operation": "convert",
            "input": "import-video",
            "input_format": input_format,
            "output_format": output_format,
            "filename": os.path.basename(output_filenames[quality]),
            "options": options,
        }
        tasks[f"export_{quality}"] = {
            "operation": "export/url",
            "input": [convert_name],
        }
    return {"tasks": tasks}


def _task_problem(job: dict, quality: str) -> str:
    """Why a quality produced no file: status/message of its FreeConvert tasks."""
    parts: list[str] = []
    for name in (f"convert_{quality}", f"export_{quality}"):
        task = _find_task(job, name)
        if not task:
            parts.append(f"{name} missing in FreeConvert's answer")
            continue
        status = str(task.get("status") or "?")
        msg = str(task.get("message") or task.get("code") or "").strip()
        if status != "completed" or msg:
            parts.append(f"{name} {status}" + (f" ({msg[:100]})" if msg else ""))
    return "; ".join(parts) or "no export URL returned"


async def _hardsub_remote_url_multi_one(
    api_key: str,
    video_url: str,
    source_name: str,
    subtitle_path: str,
    dest_dir: str,
    *,
    qualities: dict[str, Optional[tuple[int, int]]],
    quality_profile: str = "balanced",
    style_key: str = DEFAULT_STYLE_KEY,
    codec: Optional[str] = None,
    local_video_path: str = "",
    process_cb: ProgressCB = None,
    download_cb: ProgressCB = None,
    failures: Optional[dict[str, str]] = None,
    url_cb: Optional[Callable[[str, str], Awaitable[None]]] = None,
    on_ready: Optional[Callable[[str, str], Awaitable[None]]] = None,
) -> dict[str, str]:
    """Hardsub en PLUSIEURS qualités avec un seul job FreeConvert.

    `qualities` : {étiquette: (largeur, hauteur) | None}, ex.
    {"720p": (1280, 720), "480p": (854, 480)} (None = résolution d'origine,
    étiquette "orig"). Le sous-titre est stylé et envoyé une seule fois, la
    vidéo n'est importée qu'une fois ; chaque qualité devient une tâche
    convert + export.

    Livraison au fil de l'eau : dès qu'une qualité a son lien d'export, elle
    est téléchargée puis remise à `on_ready(étiquette, chemin)` (l'envoi vers
    Telegram, par ex.) pendant que FreeConvert continue de compresser les
    autres — pas besoin d'attendre la plus lente.

    Retourne {étiquette: chemin_du_fichier}. Une qualité dont l'export a
    échoué est absente du résultat (log warning) plutôt que de faire échouer
    tout le job ; si aucune n'a abouti, une erreur est levée.
    """

    clean_source_name = unquote(source_name)
    base = os.path.splitext(os.path.basename(clean_source_name))[0]
    input_format = os.path.splitext(clean_source_name)[1].lstrip(".").lower() or "mkv"
    cfg = await _profile_for(api_key, quality_profile, input_format)

    codec_key, fc_codec_opts, audio_kbps = await _codec_setup(api_key, codec, cfg, input_format)

    output_filenames: dict[str, str] = {}
    output_paths: dict[str, str] = {}
    for quality, resize in qualities.items():
        suffix = resolution_label(resize[1]) if resize else None
        name = build_final_name(
            clean_source_name, override_quality=suffix, output_ext="mp4",
            keep_quality_tag=len(qualities) > 1,
            lang_tag=bool(subtitle_path),
        )
        output_filenames[quality] = name
        output_paths[quality] = os.path.join(dest_dir, name)

    subtitle_b64 = _prepare_subtitle_b64(subtitle_path, dest_dir, base, style_key)

    payload = _create_hardsub_multi_payload(
        video_url=video_url, input_format=input_format, output_format="mp4",
        qualities=qualities, output_filenames=output_filenames,
        subtitle_b64=subtitle_b64, crf=cfg.crf, speed=cfg.speed,
    )
    for task_name, task in payload["tasks"].items():
        if task_name.startswith("convert_"):
            merge_fc_video_options(task["options"], fc_codec_opts, audio_kbps)
            size = qualities.get(task_name[len("convert_"):])
            _tune_options(task["options"], cfg, size[1] if size else 0)

    job = await _post_job_with_source(api_key, payload, local_video_path)
    job_id = job.get("id", "?")
    quality_names = list(qualities)

    def _cb_for(quality: str):
        if not download_cb:
            return None

        async def _quality_download_cb(pct: float, msg: str) -> None:
            await download_cb(pct, f"{quality} — {msg}")
        return _quality_download_cb

    results: dict[str, str] = {}
    urls: dict[str, str] = {}
    queued: set[str] = set()
    queue: asyncio.Queue = asyncio.Queue()
    busy = False        # a finished quality is being downloaded / delivered

    async def _quiet_process(pct: float, msg: str) -> None:
        # While a finished quality is downloading/uploading, the polling
        # progress must not overwrite that panel.
        if not busy and process_cb:
            await process_cb(pct, msg)

    downloads: dict[str, asyncio.Future] = {}

    async def _deliver_worker() -> None:
        nonlocal busy
        while True:
            quality = await queue.get()
            if quality is None:
                return
            busy = True
            try:
                # The download started the moment the link appeared (see
                # _on_poll) — usually already running or done while the
                # previous quality was being delivered.
                path = await downloads[quality]
                results[quality] = path
                if on_ready:
                    await on_ready(quality, path)
            finally:
                busy = False

    worker = asyncio.ensure_future(_deliver_worker())

    async def _on_poll(snapshot: dict) -> None:
        if worker.done():
            worker.result()       # a failed delivery stops the polling at once
        for quality in quality_names:
            if quality in queued:
                continue
            task = _find_task(snapshot, f"export_{quality}")
            url = _task_export_url(task) if task else ""
            if not url:
                continue
            queued.add(quality)
            urls[quality] = url
            # The link goes out the moment it exists, before any download.
            if url_cb:
                try:
                    await url_cb(quality, url)
                except Exception as exc:
                    log.warning("url_cb a échoué (non bloquant): %s", exc)
            # One connection per link (FreeConvert links dislike more), but
            # the different qualities download side by side.
            downloads[quality] = asyncio.ensure_future(
                _download_file(url, output_paths[quality], _cb_for(quality)))
            queue.put_nowait(quality)

    try:
        job = await _wait_for_job(api_key, job_id, _quiet_process,
                                  ready=lambda j: _multi_ready(j, quality_names),
                                  on_poll=_on_poll)
        await _on_poll(job)        # final snapshot (idempotent)
        queue.put_nowait(None)
        await worker               # every ready quality downloaded + delivered
    except BaseException as exc:
        worker.cancel()
        for dl_task in downloads.values():
            dl_task.cancel()
        if not isinstance(exc, asyncio.CancelledError):
            await _delete_job(api_key, job_id)   # stop paying for the rest
        raise

    # A quality the grouped job never delivered is retried on its own (one
    # FreeConvert job per missing quality) before giving up on it.
    missing = {q: _task_problem(job, q) for q in quality_names if q not in queued}
    for quality, reason in missing.items():
        log.warning("⚠️ FreeConvert : pas de fichier pour la qualité %s — %s",
                    quality, reason)
        log.info("🔁 FreeConvert : nouvel essai de %s en job séparé", quality)
        try:
            path = await hardsub_remote_url(
                api_key, video_url, source_name, subtitle_path, dest_dir,
                quality_profile=quality_profile, resize=qualities[quality],
                style_key=style_key, codec=codec,
                local_video_path=local_video_path,
                process_cb=process_cb, download_cb=_cb_for(quality),
                url_cb=(None if url_cb is None else
                        (lambda u, _q=quality: url_cb(_q, u))),
            )
            results[quality] = path
            if on_ready:
                await on_ready(quality, path)
        except Exception as exc:  # noqa: BLE001 — CancelledError isn't an Exception
            log.warning("⚠️ FreeConvert : l'essai séparé de %s a échoué: %s",
                        quality, exc)
            if failures is not None:
                failures[quality] = f"{reason}; retry failed: {str(exc)[:120]}"
    if not results:
        raise RuntimeError("FreeConvert a terminé sans aucun fichier exporté: "
                           + _job_failure_reason(job))
    return results


# Note : l'import par URL distante (task "import/url") fait une simple requête
# HTTP côté serveur FreeConvert. Il faut donc une URL directe vers le fichier
# vidéo (lien CDN, lien Seedr signé…). Pour une source qui n'est pas
# récupérable ainsi, télécharger d'abord le fichier puis utiliser
# convert_local_file_multi() (import/upload).


async def hardsub_remote_url_multi(api_keys: str, *args, **kwargs):
    """hardsub_remote_url_multi() trying each FreeConvert key in turn when one is out of
    credit or refused (see `with_key_rotation`)."""
    return await with_key_rotation(
        api_keys, lambda key: _hardsub_remote_url_multi_one(key, *args, **kwargs))


def _create_convert_payload(
    *,
    video_url: str,
    input_format: str,
    output_format: str,
    output_filename: str,
    crf: int,
    speed: str,
    resize: Optional[tuple[int, int]] = None,
) -> dict:
    options = {
        "video_codec": "libx264",
        "video_rate_control_h264": "crf",
        "video_crf_h264": crf,
        "video_encoding_speed_h264_265": speed,
        "audio_codec": "aac",
        "audio_bitrate_aac": "128k",
    }
    if resize:
        width, height = resize
        options["adjust_video_settings"] = "change-resolution"
        options["video_screen_size"] = f"{width}:{height}"

    return {
        "tasks": {
            "import-video": {
                "operation": "import/url",
                "url": video_url,
            },
            "convert": {
                "operation": "convert",
                "input": "import-video",
                "input_format": input_format,
                "output_format": output_format,
                "filename": os.path.basename(output_filename),
                "options": options,
            },
            "export": {
                "operation": "export/url",
                "input": ["convert"],
            },
        }
    }


async def convert_remote_url(api_keys: str, video_url: str, source_name: str,
                             dest_dir: str, **kwargs) -> str:
    """Compression via URL import, trying each FreeConvert key in turn
    (see `with_key_rotation`)."""
    return await with_key_rotation(
        api_keys,
        lambda key: _convert_remote_url_one(key, video_url, source_name,
                                            dest_dir, **kwargs))


async def _convert_remote_url_one(
    api_key: str,
    video_url: str,
    source_name: str,
    dest_dir: str,
    *,
    quality_profile: str = "balanced",
    resize: Optional[tuple[int, int]] = None,
    codec: Optional[str] = None,
    process_cb: ProgressCB = None,
    download_cb: ProgressCB = None,
    url_cb: Optional[Callable[[str], Awaitable[None]]] = None,
) -> str:
    """
    Conversion/compression simple (sans hardsub) via FreeConvert, par
    import d'URL distante (URL vidéo directe uniquement).

    resize : optionnel — (largeur, hauteur) cible (ex (854, 480) pour du
    480p, (640, 360) pour du 360p). None = pas de changement de résolution,
    juste une compression au profil de qualité choisi.

    codec : optionnel — "h264" | "hevc" | "av1". None = codec choisi dans
    Settings → Encode.
    """
    cfg = QUALITY_PROFILES[normalize_quality_profile(quality_profile)]

    clean_source_name = unquote(source_name)
    input_format = os.path.splitext(clean_source_name)[1].lstrip(".").lower() or "mp4"

    codec_key, fc_codec_opts, audio_kbps = await _codec_setup(api_key, codec, cfg, input_format)

    quality_suffix = resolution_label(resize[1]) if resize else None
    output_name = build_final_name(
        clean_source_name, override_quality=quality_suffix, output_ext="mp4",
    )
    output_path = os.path.join(dest_dir, output_name)

    payload = _create_convert_payload(
        video_url=video_url,
        input_format=input_format,
        output_format="mp4",
        output_filename=output_name,
        crf=cfg.crf,
        speed=cfg.speed,
        resize=resize,
    )
    merge_fc_video_options(payload["tasks"]["convert"]["options"], fc_codec_opts, audio_kbps)

    job = await _post_job(api_key, payload)
    job_id = job.get("id", "?")
    job = await _wait_for_job(api_key, job_id, process_cb)
    url = _export_url(job)
    if not url:
        raise RuntimeError("FreeConvert a terminé sans URL d'export.")

    if url_cb:
        try:
            await url_cb(url)
        except Exception as exc:
            log.warning("url_cb a échoué (non bloquant): %s", exc)

    return await _download_file(url, output_path, download_cb)


# ============================================================
# CONVERSION PAR UPLOAD LOCAL (import/upload)
#
# Pour les sources que FreeConvert ne peut pas récupérer lui-même en
# HTTP simple : on télécharge d'abord le fichier localement, puis on
# l'UPLOAD vers FreeConvert au lieu de lui donner une URL distante.
#
# Endpoint : POST /v1/process/import/upload (ou, comme ici, une tâche
# "operation": "import/upload" dans un job classique) renvoie un
# formulaire pré-signé à usage unique :
#   result.form.url        -> URL dynamique où poster le fichier
#   result.form.parameters -> champs à inclure tels quels (expires,
#                              signature, size_limit, max_file_count...)
# Le fichier s'envoie en multipart/form-data sur cette URL, avec TOUS
# les champs de "parameters" (dans l'ordre reçu) puis le champ "file"
# en dernier — comme un POST de policy S3 classique, l'ordre des champs
# compte, "file" doit être le dernier.
# ============================================================

async def _upload_file(form_url: str, form_parameters: dict, file_path: str) -> None:
    data = aiohttp.FormData()
    for key, value in (form_parameters or {}).items():
        data.add_field(key, str(value))

    with open(file_path, "rb") as fh:
        data.add_field("file", fh, filename=os.path.basename(file_path))
        async with aiohttp.ClientSession(timeout=_TIMEOUT_DOWNLOAD) as sess:
            async with sess.post(form_url, data=data) as resp:
                if resp.status not in (200, 201, 204):
                    text = await resp.text()
                    raise RuntimeError(f"Échec de l'upload FreeConvert ({resp.status}): {text[:300]}")


def _create_upload_multi_convert_payload(
    *,
    input_format: str,
    output_format: str,
    qualities: dict[str, Optional[tuple[int, int]]],
    output_filenames: dict[str, str],
    crf: int,
    speed: str,
) -> dict:
    """Un seul import/upload, plusieurs convert/export en parallèle (un
    par entrée de `qualities`) — le fichier n'est uploadé qu'une fois,
    peu importe le nombre de sorties demandées."""
    tasks: dict = {
        "import-video": {
            "operation": "import/upload",
        },
    }

    for quality, resize in qualities.items():
        options = {
            "video_codec": "libx264",
            "video_rate_control_h264": "crf",
            "video_crf_h264": crf,
            "video_encoding_speed_h264_265": speed,
            "audio_codec": "aac",
            "audio_bitrate_aac": "128k",
        }
        if resize:
            width, height = resize
            options["adjust_video_settings"] = "change-resolution"
            options["video_screen_size"] = f"{width}:{height}"

        convert_name = f"convert_{quality}"
        export_name = f"export_{quality}"

        tasks[convert_name] = {
            "operation": "convert",
            "input": "import-video",
            "input_format": input_format,
            "output_format": output_format,
            "filename": os.path.basename(output_filenames[quality]),
            "options": options,
        }
        tasks[export_name] = {
            "operation": "export/url",
            "input": [convert_name],
        }

    return {"tasks": tasks}


async def convert_local_file_multi(
    api_keys: str,
    file_path: str,
    dest_dir: str,
    *,
    qualities: dict[str, Optional[tuple[int, int]]],
    quality_profile: str = "balanced",
    codec: Optional[str] = None,
    process_cb: ProgressCB = None,
    upload_cb: ProgressCB = None,
    download_cb: ProgressCB = None,
) -> dict[str, str]:
    """
    Compression FreeConvert à partir d'un fichier LOCAL déjà téléchargé
    (fonctionne pour n'importe quelle source) : un seul upload vers FreeConvert, puis une sortie par entrée
    de `qualities` (ex {"480p": (854, 480), "360p": (640, 360)}).

    Une entrée dont la valeur est None garde la résolution d'origine ; si sa
    clé est "orig"/"original", le nom du fichier ne reçoit pas de tag de
    qualité (voir compress_local_file).

    codec : optionnel — "h264" | "hevc" | "av1". None = codec choisi dans
    Settings → Encode.

    Callbacks (tous optionnels) :
      upload_cb   -> progression de l'upload LOCAL vers FreeConvert
                     (0% au démarrage, 100% une fois posté -- pas de
                     suivi octet par octet, c'est un simple POST
                     multipart d'un coup).
      process_cb  -> progression du traitement CÔTÉ FreeConvert (import
                     + compression). Le message inclut le détail "Import
                     X% · Compression 480p Y%, 360p Z%" -- voir
                     _detailed_progress(), limité aux paliers 0/50/100
                     par tâche (l'API FreeConvert ne donne pas mieux).
      download_cb -> progression du téléchargement de CHAQUE sortie
                     déjà convertie, avec la qualité préfixée dans le
                     message ("480p — Téléchargement...").

    Retourne {quality: chemin_du_fichier_téléchargé}. Une qualité dont
    l'export a échoué est simplement absente du résultat (log warning),
    plutôt que de faire échouer tout le job.
    """
    keys = parse_api_keys(api_keys)
    api_key = await pick_working_key(keys)
    cfg = QUALITY_PROFILES[normalize_quality_profile(quality_profile)]

    file_path = str(file_path)
    source_name = os.path.basename(file_path)
    input_format = os.path.splitext(source_name)[1].lstrip(".").lower() or "mp4"

    codec_key, fc_codec_opts, audio_kbps = await _codec_setup(api_key, codec, cfg, input_format)

    output_filenames: dict[str, str] = {}
    output_paths: dict[str, str] = {}
    for quality, resize in qualities.items():
        if resize:
            suffix = resolution_label(resize[1])
        else:
            suffix = None if quality in ("orig", "original") else quality
        # Plusieurs qualités dans le même job -> le tag (480p, 360p...) reste dans
        # le nom, sinon les fichiers auraient le même nom et s'écraseraient.
        name = build_final_name(
            source_name, override_quality=suffix, output_ext="mp4",
            keep_quality_tag=len(qualities) > 1,
        )
        output_filenames[quality] = name
        output_paths[quality] = os.path.join(dest_dir, name)

    payload = _create_upload_multi_convert_payload(
        input_format=input_format,
        output_format="mp4",
        qualities=qualities,
        output_filenames=output_filenames,
        crf=cfg.crf,
        speed=cfg.speed,
    )
    for task_name, task in payload["tasks"].items():
        if task_name.startswith("convert_"):
            merge_fc_video_options(task["options"], fc_codec_opts, audio_kbps)

    job = await _post_job(api_key, payload)

    import_task = _find_task(job, "import-video")
    if not import_task:
        raise RuntimeError("FreeConvert n'a pas renvoyé de tâche d'upload (import-video introuvable).")
    form = (import_task.get("result") or {}).get("form") or {}
    form_url = form.get("url")
    form_parameters = form.get("parameters") or {}
    if not form_url:
        raise RuntimeError("FreeConvert n'a pas renvoyé d'URL d'upload.")

    if upload_cb:
        await upload_cb(0.0, "Upload vers FreeConvert...")
    await _upload_file(form_url, form_parameters, file_path)
    if upload_cb:
        await upload_cb(100.0, "Upload terminé")

    job_id = job.get("id", "?")
    job = await _wait_for_job(api_key, job_id, process_cb)

    results: dict[str, str] = {}
    for quality in qualities:
        export_task = _find_task(job, f"export_{quality}")
        if not export_task:
            log.warning("⚠️ Tâche d'export introuvable pour la qualité %s", quality)
            continue
        url = _task_export_url(export_task)
        if not url:
            log.warning("⚠️ FreeConvert a terminé sans URL d'export pour la qualité %s", quality)
            continue

        async def _quality_download_cb(pct: float, msg: str, _quality: str = quality) -> None:
            if download_cb:
                await download_cb(pct, f"{_quality} — {msg}")

        results[quality] = await _download_file(
            url, output_paths[quality], _quality_download_cb if download_cb else None
        )

    return results


# ============================================================
# COMPRESSION (sans hardsub) — lit Settings → Encode
#
# Ce sont de simples enveloppes autour de convert_remote_url() et
# convert_local_file_multi() : preset, résolution et codec viennent des
# réglages quand on ne les donne pas. Passer resize=None = garder la
# résolution d'origine (différent de « ne rien préciser »).
# ============================================================

_USE_SETTINGS = object()


def _settings_resize() -> Optional[tuple[int, int]]:
    return RESIZE_CHOICES.get(current_settings()["resize"])


async def compress_remote_url(
    api_keys: str,
    video_url: str,
    source_name: str,
    dest_dir: str,
    *,
    quality_profile: Optional[str] = None,
    resize=_USE_SETTINGS,
    codec: Optional[str] = None,
    process_cb: ProgressCB = None,
    download_cb: ProgressCB = None,
    url_cb: Optional[Callable[[str], Awaitable[None]]] = None,
) -> str:
    """Compresse une vidéo à partir d'une URL directe (sinon, utiliser
    compress_local_file)."""
    s = current_settings()
    return await convert_remote_url(
        api_keys, video_url, source_name, dest_dir,
        quality_profile=quality_profile or s["profile"],
        resize=_settings_resize() if resize is _USE_SETTINGS else resize,
        codec=codec,
        process_cb=process_cb, download_cb=download_cb, url_cb=url_cb,
    )


async def compress_local_file(
    api_keys: str,
    file_path: str,
    dest_dir: str,
    *,
    quality_profile: Optional[str] = None,
    resize=_USE_SETTINGS,
    codec: Optional[str] = None,
    process_cb: ProgressCB = None,
    upload_cb: ProgressCB = None,
    download_cb: ProgressCB = None,
) -> str:
    """Compresse un fichier LOCAL (upload unique vers FreeConvert) et renvoie
    le chemin du fichier compressé."""
    s = current_settings()
    size = _settings_resize() if resize is _USE_SETTINGS else resize
    key = resolution_label(size[1]) if size else "orig"
    results = await convert_local_file_multi(
        api_keys, file_path, dest_dir,
        qualities={key: size},
        quality_profile=quality_profile or s["profile"],
        codec=codec,
        process_cb=process_cb, upload_cb=upload_cb, download_cb=download_cb,
    )
    if not results:
        raise RuntimeError("FreeConvert n'a renvoyé aucun fichier compressé.")
    return next(iter(results.values()))
