"""Direct torrent download with aria2c — no Seedr.

Two steps, both through aria2c (already installed by the Colab launcher):
  1. fetch_torrent(): resolve a magnet link into a .torrent (metadata only);
  2. download_file(): download ONE file of that torrent (--select-file) and
     report live progress.
parse_torrent() lists the files so the caller can pick the video to convert.
"""
from __future__ import annotations

import asyncio
import glob
import logging
import os
import re
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional

from bot.utils.torrent import TorrentParseError, _decode

log = logging.getLogger(__name__)

VIDEO_EXTS = (".mkv", ".mp4", ".avi", ".webm", ".mov", ".m4v", ".ts",
              ".m2ts", ".wmv", ".flv", ".mpg", ".mpeg")

# Added to the magnet's own trackers to find peers faster. Override with the
# MAGNET_TRACKERS environment variable (comma/space separated; "none" = off).
DEFAULT_TRACKERS = (
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.stealth.si:80/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://exodus.desync.com:6969/announce",
    "udp://tracker.openbittorrent.com:6969/announce",
)

ProgressCB = Optional[Callable[[float, dict], Awaitable[None]]]


class TorrentError(RuntimeError):
    """Readable, user-facing torrent problem."""


@dataclass(frozen=True, slots=True)
class TorrentFile:
    index: int          # 1-based, as aria2c's --select-file expects
    path: str           # relative path inside the torrent
    size: int

    @property
    def name(self) -> str:
        return os.path.basename(self.path)

    @property
    def is_video(self) -> bool:
        return self.path.lower().endswith(VIDEO_EXTS)


def trackers_from_env() -> tuple[str, ...]:
    raw = (os.environ.get("MAGNET_TRACKERS") or "").strip()
    if raw.lower() in ("none", "off", "0"):
        return ()
    if raw:
        return tuple(t for t in re.split(r"[,\s]+", raw) if t)
    return DEFAULT_TRACKERS


def parse_torrent(data: bytes) -> tuple[str, list[TorrentFile]]:
    """(torrent name, files) from raw .torrent bytes."""
    try:
        decoded, _ = _decode(data, 0)
        info = decoded[b"info"]
        name = info[b"name.utf-8" if b"name.utf-8" in info else b"name"]
        name = name.decode("utf-8", errors="replace")
        files: list[TorrentFile] = []
        if b"files" in info:
            for i, f in enumerate(info[b"files"], 1):
                parts = f.get(b"path.utf-8") or f[b"path"]
                rel = "/".join(p.decode("utf-8", errors="replace") for p in parts)
                files.append(TorrentFile(i, rel, int(f[b"length"])))
        else:
            files.append(TorrentFile(1, name, int(info[b"length"])))
    except (KeyError, ValueError, IndexError, TypeError, TorrentParseError) as exc:
        raise TorrentError(f"Fichier .torrent illisible : {exc}") from exc
    return name, files


def local_path(dest_dir: str, torrent_name: str, files: list[TorrentFile],
               chosen: TorrentFile) -> str:
    """Where aria2c writes `chosen`: dest/<name> for a single-file torrent,
    dest/<name>/<path> otherwise."""
    if len(files) == 1:
        return os.path.join(dest_dir, torrent_name)
    return os.path.join(dest_dir, torrent_name, *chosen.path.split("/"))


# ── aria2c output ────────────────────────────────────────────────────────
_UNITS = {"B": 1, "KiB": 1024, "MiB": 1024 ** 2, "GiB": 1024 ** 3, "TiB": 1024 ** 4}
_SIZE = re.compile(r"([\d.]+)\s*([KMGT]?i?B)")
_PROG = re.compile(r"\[#\w+\s+(\S+?)/(\S+?)\((\d+)%\)([^\]]*)\]")


def _to_bytes(text: str) -> int:
    m = _SIZE.fullmatch(text.strip())
    return int(float(m.group(1)) * _UNITS.get(m.group(2), 1)) if m else 0


def _eta_seconds(text: str) -> Optional[float]:
    m = re.fullmatch(r"(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", text.strip())
    if not m or not any(m.groups()):
        return None
    d, h, mi, s = (int(g or 0) for g in m.groups())
    return float(d * 86400 + h * 3600 + mi * 60 + s)


def parse_aria2_progress(line: str) -> Optional[dict]:
    """'[#a1b2c3 12MiB/100MiB(12%) CN:20 SD:4 DL:1.2MiB ETA:1m14s]' →
    {"pct", "written", "total", "speed" (B/s), "conns", "seeds", "eta"}."""
    m = _PROG.search(line)
    if not m:
        return None
    rest = m.group(4)

    def tok(name: str) -> str:
        t = re.search(rf"{name}:(\S+)", rest)
        return t.group(1) if t else ""

    return {
        "pct": float(m.group(3)),
        "written": _to_bytes(m.group(1)),
        "total": _to_bytes(m.group(2)),
        "speed": _to_bytes(tok("DL")),
        "conns": int(tok("CN") or 0),
        "seeds": int(tok("SD") or 0),
        "eta": _eta_seconds(tok("ETA")) if tok("ETA") else None,
    }


async def _kill(proc: "asyncio.subprocess.Process") -> None:
    try:
        proc.kill()
        await proc.wait()
    except Exception:  # noqa: BLE001
        pass


def _tail(text: str, n: int = 3) -> str:
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    return " | ".join(lines[-n:])[:300]


async def fetch_torrent(magnet: str, dest_dir: str, *, aria2c: str = "aria2c",
                        timeout: float = 240, trackers: tuple[str, ...] = ()) -> str:
    """Resolve a magnet link to a .torrent file (metadata only)."""
    os.makedirs(dest_dir, exist_ok=True)
    cmd = [aria2c, "--bt-metadata-only=true", "--bt-save-metadata=true",
           "--follow-torrent=false", "--seed-time=0", "--enable-dht=true",
           "--bt-enable-lpd=false", "--console-log-level=warn",
           "--summary-interval=0", "--enable-color=false",
           "--show-console-readout=false", "-d", dest_dir]
    if trackers:
        cmd.append("--bt-tracker=" + ",".join(trackers))
    cmd.append(magnet)
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    except FileNotFoundError as exc:
        raise TorrentError("aria2c est introuvable (installe le paquet aria2).") from exc
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        await _kill(proc)
        raise TorrentError(
            f"Impossible de récupérer les infos du torrent en {int(timeout)} s "
            "(aucun pair trouvé). Le magnet est peut-être mort.")
    except asyncio.CancelledError:
        await _kill(proc)
        raise
    found = sorted(glob.glob(os.path.join(dest_dir, "*.torrent")),
                   key=os.path.getmtime)
    if not found:
        raise TorrentError("Métadonnées introuvables : "
                           + (_tail(out.decode(errors="replace")) or "aria2c a échoué."))
    return found[-1]


async def download_file(torrent_path: str, index: int, dest_dir: str, *,
                        aria2c: str = "aria2c", progress_cb: ProgressCB = None,
                        stall_timeout: int = 600,
                        trackers: tuple[str, ...] = ()) -> None:
    """Download file #`index` of the torrent into `dest_dir` (no seeding)."""
    os.makedirs(dest_dir, exist_ok=True)
    cmd = [aria2c, "--seed-time=0", f"--select-file={index}",
           "--file-allocation=none", f"--bt-stop-timeout={stall_timeout}",
           "--bt-max-peers=200", "--bt-request-peer-speed-limit=10M",
           "--disk-cache=64M", "--summary-interval=1",
           "--show-console-readout=false", "--console-log-level=warn",
           "--enable-color=false", "--allow-overwrite=true",
           "--auto-file-renaming=false", "--bt-remove-unselected-file=true",
           "-d", dest_dir]
    if trackers:
        cmd.append("--bt-tracker=" + ",".join(trackers))
    cmd.append(torrent_path)
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    except FileNotFoundError as exc:
        raise TorrentError("aria2c est introuvable (installe le paquet aria2).") from exc

    seen: list[str] = []
    try:
        assert proc.stdout is not None
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break
            line = raw.decode(errors="replace")
            info = parse_aria2_progress(line)
            if info is None:
                if line.strip():
                    seen.append(line)
                    del seen[:-20]
                continue
            if progress_cb:
                try:
                    await progress_cb(info["pct"], info)
                except Exception:  # noqa: BLE001 — UI problems never stop a download
                    pass
        code = await proc.wait()
    except asyncio.CancelledError:      # ❌ Annuler: never leave aria2c running
        await _kill(proc)
        raise
    if code != 0:
        tail = _tail("".join(seen))
        if "timeout" in tail.lower() or code == 7:
            raise TorrentError(
                f"Téléchargement bloqué : aucune donnée reçue depuis "
                f"{stall_timeout // 60} min (pas assez de sources).")
        raise TorrentError(f"aria2c a échoué (code {code}) : {tail}")
