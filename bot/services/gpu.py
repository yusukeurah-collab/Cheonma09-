"""GPU (NVENC) detection for FFmpeg — Colab GPU runtimes.

The check really encodes half a second with h264_nvenc, because "nvidia-smi
works" does not mean FFmpeg can use the GPU encoder: Colab often lacks the
NVENC library (libnvidia-encode). The result is cached; `/gpu` refreshes it.
"""
from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass

_TEST_ARGS = ["-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
              "color=c=black:s=256x144:r=25:d=0.4", "-c:v", "h264_nvenc",
              "-preset", "p1", "-pix_fmt", "yuv420p", "-f", "null", "-"]


@dataclass(frozen=True, slots=True)
class GpuStatus:
    name: str = ""          # e.g. "Tesla T4" ("" = no GPU visible)
    driver: str = ""        # e.g. "535.104.05"
    nvenc_ok: bool = False
    reason: str = ""        # why NVENC is not usable (French, user-facing)

    @property
    def label(self) -> str:
        return f"GPU NVENC ({self.name})" if self.name else "GPU NVENC"


_CACHE: dict[str, GpuStatus] = {}


def explain_failure(output: str, *, gpu_seen: bool) -> str:
    """Turn FFmpeg's NVENC error into a short French explanation."""
    low = output.lower()
    if "unknown encoder" in low or "encoder not found" in low or "unrecognized option" in low:
        return "Ce FFmpeg n'a pas l'encodeur NVENC."
    if "libnvidia-encode" in low:
        return ("La bibliothèque NVENC (libnvidia-encode) est absente de cette "
                "machine.")
    if "libcuda" in low or "could not dynamically load cuda" in low:
        return ("Aucun GPU utilisable : passe Colab en runtime GPU "
                "(Exécution → Modifier le type d'exécution → GPU).")
    if "no nvenc capable devices" in low or "openencodesessionex failed" in low:
        return "Ce GPU ou ce driver n'expose pas l'encodage NVENC."
    if "driver does not support the required nvenc api" in low:
        return "Le driver est trop ancien pour cette version de FFmpeg."
    last = [l.strip() for l in output.splitlines() if l.strip()]
    tail = last[-1][:160] if last else "échec sans message"
    return ("NVENC inutilisable : " + tail) if gpu_seen else (
        "Aucun GPU détecté. " + tail)


async def _run(cmd: list[str], timeout: float = 25) -> tuple[int, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    except FileNotFoundError:
        return 127, f"{cmd[0]}: introuvable"
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return 124, "délai dépassé"
    return proc.returncode or 0, out.decode(errors="replace")


def _disabled() -> bool:
    return (os.environ.get("WATERMARK_GPU") or "auto").strip().lower() in (
        "0", "off", "no", "false")


async def gpu_status(ffmpeg: str = "ffmpeg", *, refresh: bool = False) -> GpuStatus:
    if _disabled():
        return GpuStatus(reason="Désactivé (WATERMARK_GPU=0).")
    if not refresh and ffmpeg in _CACHE:
        return _CACHE[ffmpeg]
    name = driver = ""
    rc, out = await _run(["nvidia-smi", "--query-gpu=name,driver_version",
                          "--format=csv,noheader"], timeout=10)
    if rc == 0 and out.strip():
        first = out.strip().splitlines()[0]
        name, _, driver = (p.strip() for p in first.partition(","))
    rc, out = await _run([ffmpeg, *_TEST_ARGS])
    if rc == 0:
        status = GpuStatus(name=name, driver=driver, nvenc_ok=True)
    else:
        status = GpuStatus(name=name, driver=driver, nvenc_ok=False,
                           reason=explain_failure(out, gpu_seen=bool(name)))
    _CACHE[ffmpeg] = status
    return status


def clear_cache() -> None:
    _CACHE.clear()
