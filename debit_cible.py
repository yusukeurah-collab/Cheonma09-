"""Vise une taille fixe (360p ~80 Mo, 720p ~180 Mo) sur FreeConvert, en H.264 CBR.
A lancer à la racine du repo : python3 debit_cible.py"""
from pathlib import Path

FC = Path("bot/services/freeconvert.py")
PIPE = Path("bot/jobs/fc_pipeline.py")
fc = FC.read_text(encoding="utf-8")
pipe = PIPE.read_text(encoding="utf-8")

if "apply_size_target" in fc:
    raise SystemExit("Déjà appliqué.")


def patch(text, old, new, name):
    if text.count(old) != 1:
        raise SystemExit(f"Rien modifié ({name}) : repère introuvable ou non unique.")
    return text.replace(old, new)


HELPERS = '''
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

'''

fc = patch(fc, "ProgressCB = Optional[Callable[[float, str], Awaitable[None]]]\n",
           "ProgressCB = Optional[Callable[[float, str], Awaitable[None]]]\n" + HELPERS,
           "helpers")
fc = patch(fc, "async def _post_job(api_key: str, payload: dict) -> dict:\n",
           "async def _post_job(api_key: str, payload: dict) -> dict:\n    apply_size_target(payload)\n",
           "_post_job")
fc = patch(fc, 'local_video_path: str = "") -> dict:\n',
           'local_video_path: str = "") -> dict:\n    apply_size_target(payload)\n',
           "_post_job_with_source")

pipe = patch(pipe, '    await rt.repo.transition(job.id, JobStatus.ENCODING, stage="encoding")\n',
'''    # Durée de la vidéo : sert à calculer le débit qui vise la taille en Mo.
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
''', "durée")

for text in (fc, pipe):
    compile(text, "x", "exec")
FC.write_text(fc, encoding="utf-8")
PIPE.write_text(pipe, encoding="utf-8")
print("OK : débit cible appliqué (freeconvert.py, fc_pipeline.py).")
