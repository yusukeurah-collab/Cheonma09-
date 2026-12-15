"""Application configuration.

All secrets and tunables come from environment variables (a local .env file is
loaded first when present). `Config.load()` validates everything at once and
raises `ConfigError` listing every problem, so a misconfigured deployment
fails fast with a complete report instead of dying on the first missing var.
"""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or invalid."""


def _split_ids(raw: str) -> tuple[int, ...]:
    out: list[int] = []
    for part in raw.replace(",", " ").split():
        p = part.strip()
        if p.lstrip("-").isdigit():
            out.append(int(p))
    return tuple(out)


WATERMARK_POSITIONS = ("tl", "tr", "bl", "br", "c")

_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    "/Library/Fonts/Arial Bold.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
)


def _find_default_font() -> str:
    """A bold font file for the text watermark, or "" (FFmpeg then falls back
    to fontconfig's default sans)."""
    for cand in _FONT_CANDIDATES:
        if Path(cand).is_file():
            return cand
    return ""


@dataclass(frozen=True, slots=True)
class Config:
    # Telegram
    api_id: int
    api_hash: str
    bot_token: str
    owner_id: int
    authorized_users: tuple[int, ...] = ()
    owner_only: bool = False
    # When on, only the owner, the AUTHORIZED_USERS allowlist, and users with
    # an active paid grant may use the bot. Off = current public behaviour.
    subscription_mode: bool = False

    # Paths
    work_dir: Path = Path("work")
    download_dir: Path = Path("downloads")
    database_path: Path = Path("data/bot.db")
    session_dir: Path = Path("data")

    # External binaries
    ffmpeg_path: str = "ffmpeg"
    ffprobe_path: str = "ffprobe"
    mediainfo_path: str = "mediainfo"
    aria2c_path: str = ""

    # Concurrency / limits
    max_concurrent_encodes: int = 1
    max_concurrent_downloads: int = 2
    max_concurrent_uploads: int = 2
    max_jobs_per_user: int = 5
    max_input_size: int = 4 * 1024**3
    max_output_size: int = 2 * 1024**3
    min_free_disk_gb: float = 2.0
    job_timeout_hours: float = 6.0
    job_retention_hours: float = 72.0

    # Encoding defaults
    default_video_codec: str = "libx264"
    default_audio_codec: str = "aac"
    default_crf: int = 23
    default_preset: str = "veryfast"
    default_resolution: str = "original"
    fallback_font: str = "Arial"
    # Preferred embedded-subtitle language to burn when a Seedr video has no
    # matched external subtitle (e.g. "fr" for VOSTFR releases). Empty = pick
    # the default-disposition track, else the first text subtitle.
    preferred_sub_lang: str = ""

    # Seedr — one or more accounts (comma-separated username/password lists,
    # matched by position). The bot picks whichever account has the most free
    # space when adding a magnet, and remembers which account each job used.
    seedr_accounts: tuple[tuple[str, str], ...] = ()
    # HTTP proxy for Seedr API calls. Needed on datacenter IPs (EC2, Colab,
    # Render …) because Seedr blocks add_torrent from those ranges while
    # read-only calls still work. CDN downloads never use the proxy.
    seedr_proxy: str = ""
    seedr_auto_delete: bool = True
    seedr_poll_interval: float = 10.0
    seedr_timeout_hours: float = 4.0

    # FreeConvert — one or more API keys (comma-separated). The bot uses the
    # first key that still has conversion minutes left (see freeconvert.py).
    fc_api_keys: tuple[str, ...] = ()

    # Dump channels: every uploaded file is also copied (or forwarded) to these
    # chats. Negative ids such as -1001234567890; the bot must be an admin.
    dump_channels: tuple[int, ...] = ()
    dump_mode: str = "copy"          # "copy" (no forward header) | "forward"
    dump_all_users: bool = False     # False = only the owner's uploads

    # UX
    progress_update_interval: float = 4.0

    # Watermark burned into every locally-encoded video (empty = off).
    watermark_text: str = ""
    watermark_image: str = ""        # path to a PNG/JPG logo
    watermark_position: str = "tr"   # tl | tr | bl | br | c
    watermark_opacity: float = 0.6
    watermark_text_size: float = 4.0     # % of the output's shorter side
    watermark_logo_width: float = 15.0   # % of the output width
    watermark_font: str = ""         # .ttf/.otf; empty = auto-detect

    # Derived at load time
    secrets: tuple[str, ...] = field(default=(), repr=False)

    @property
    def seedr_enabled(self) -> bool:
        return bool(self.seedr_accounts)

    @property
    def seedr_username(self) -> str:
        """First account's username (backward-compat / display)."""
        return self.seedr_accounts[0][0] if self.seedr_accounts else ""

    @property
    def seedr_password(self) -> str:
        return self.seedr_accounts[0][1] if self.seedr_accounts else ""

    @property
    def fc_enabled(self) -> bool:
        return bool(self.fc_api_keys)

    @property
    def fc_keys_csv(self) -> str:
        """Keys in the comma-separated form freeconvert.py expects."""
        return ",".join(self.fc_api_keys)

    def seedr_credentials(self, username: str) -> tuple[str, str]:
        """Return (user, pass) for a stored username, else the first account."""
        for u, p in self.seedr_accounts:
            if u == username:
                return u, p
        return (self.seedr_accounts[0] if self.seedr_accounts else ("", ""))

    def is_authorized(self, user_id: int) -> bool:
        if user_id == self.owner_id:
            return True
        if self.owner_only:
            return False
        if self.authorized_users:
            return user_id in self.authorized_users
        return True

    @classmethod
    def load(cls, env_file: str | None = None) -> "Config":
        load_dotenv(env_file or ".env", override=True)
        errors: list[str] = []

        def req(name: str) -> str:
            val = os.environ.get(name, "").strip()
            if not val:
                errors.append(f"{name} is required but not set")
            return val

        def opt(name: str, default: str = "") -> str:
            return os.environ.get(name, default).strip() or default

        def num(name: str, default: float, lo: float, hi: float) -> float:
            raw = os.environ.get(name, "").strip()
            if not raw:
                return default
            try:
                v = float(raw)
            except ValueError:
                errors.append(f"{name} must be a number, got {raw!r}")
                return default
            if not lo <= v <= hi:
                errors.append(f"{name}={v} outside allowed range [{lo}, {hi}]")
                return default
            return v

        api_id_raw = req("API_ID")
        api_hash = req("API_HASH")
        bot_token = req("BOT_TOKEN")
        owner_raw = req("OWNER_ID")

        api_id = 0
        if api_id_raw and not api_id_raw.isdigit():
            errors.append("API_ID must be numeric")
        elif api_id_raw:
            api_id = int(api_id_raw)
        owner_id = 0
        if owner_raw and not owner_raw.lstrip("-").isdigit():
            errors.append("OWNER_ID must be numeric")
        elif owner_raw:
            owner_id = int(owner_raw)

        # One or more accounts: comma-separated usernames and passwords,
        # matched by position. A single account (no commas) still works.
        seedr_users = [u.strip() for u in opt("SEEDR_USERNAME").split(",")
                       if u.strip()]
        seedr_pwds = [p.strip() for p in opt("SEEDR_PASSWORD").split(",")]
        seedr_pwds = [p for p in seedr_pwds if p] if seedr_users else []
        if bool(seedr_users) != bool(seedr_pwds):
            errors.append("SEEDR_USERNAME and SEEDR_PASSWORD must be set together")
        elif len(seedr_users) != len(seedr_pwds):
            errors.append(
                f"SEEDR_USERNAME has {len(seedr_users)} account(s) but "
                f"SEEDR_PASSWORD has {len(seedr_pwds)} — comma-separated counts "
                f"must match"
            )
        seedr_accounts = tuple(zip(seedr_users, seedr_pwds))
        seedr_proxy = opt("SEEDR_PROXY")
        if seedr_proxy and not seedr_proxy.startswith(("http://", "https://")):
            errors.append("SEEDR_PROXY must be an http(s):// proxy URL "
                          "(SOCKS is not supported)")

        ffmpeg_path = opt("FFMPEG_PATH", "ffmpeg")
        ffprobe_path = opt("FFPROBE_PATH", "ffprobe")
        for label, binary in (("FFMPEG_PATH", ffmpeg_path), ("FFPROBE_PATH", ffprobe_path)):
            if shutil.which(binary) is None and not Path(binary).is_file():
                errors.append(f"{label}: executable not found: {binary!r}")

        dump_channels = _split_ids(opt("DUMP_CHANNELS"))
        if any(c == 0 or c > 0 for c in dump_channels):
            errors.append("DUMP_CHANNELS: use channel ids like -1001234567890 "
                          "(negative numbers)")
        dump_mode = opt("DUMP_MODE", "copy").lower()
        if dump_mode not in ("copy", "forward"):
            errors.append("DUMP_MODE must be 'copy' or 'forward'")

        watermark_text = " ".join(opt("WATERMARK_TEXT").split())
        watermark_image = opt("WATERMARK_IMAGE")
        if watermark_image and not Path(watermark_image).is_file():
            errors.append(f"WATERMARK_IMAGE: file not found: {watermark_image!r}")
        watermark_position = opt("WATERMARK_POSITION", "tr").lower()
        if watermark_position not in WATERMARK_POSITIONS:
            errors.append("WATERMARK_POSITION must be one of: "
                          + ", ".join(WATERMARK_POSITIONS))
            watermark_position = "tr"
        watermark_font = opt("WATERMARK_FONT")
        if watermark_font and not Path(watermark_font).is_file():
            errors.append(f"WATERMARK_FONT: file not found: {watermark_font!r}")
        elif watermark_text and not watermark_font:
            watermark_font = _find_default_font()

        if errors:
            raise ConfigError(
                "Configuration invalid:\n  - " + "\n  - ".join(errors)
            )

        fc_api_keys = tuple(k.strip() for k in opt("FC_API_KEYS").split(",")
                            if k.strip())

        secrets = tuple(s for s in (bot_token, api_hash, seedr_proxy,
                                    *seedr_pwds, *fc_api_keys) if s)

        cfg = cls(
            api_id=api_id,
            api_hash=api_hash,
            bot_token=bot_token,
            owner_id=owner_id,
            authorized_users=_split_ids(opt("AUTHORIZED_USERS")),
            owner_only=opt("OWNER_ONLY", "0").lower() in ("1", "true", "yes"),
            subscription_mode=opt("SUBSCRIPTION_MODE", "0").lower()
            in ("1", "true", "yes"),
            work_dir=Path(opt("WORK_DIR", "work")),
            download_dir=Path(opt("DOWNLOAD_DIR", "downloads")),
            database_path=Path(opt("DATABASE_PATH", "data/bot.db")),
            session_dir=Path(opt("SESSION_DIR", "data")),
            ffmpeg_path=ffmpeg_path,
            ffprobe_path=ffprobe_path,
            mediainfo_path=opt("MEDIAINFO_PATH", "mediainfo"),
            aria2c_path=opt("ARIA2C_PATH"),
            max_concurrent_encodes=int(num("MAX_CONCURRENT_ENCODES", 1, 1, 8)),
            max_concurrent_downloads=int(num("MAX_CONCURRENT_DOWNLOADS", 2, 1, 8)),
            max_concurrent_uploads=int(num("MAX_CONCURRENT_UPLOADS", 2, 1, 8)),
            max_jobs_per_user=int(num("MAX_JOBS_PER_USER", 5, 1, 100)),
            max_input_size=int(num("MAX_INPUT_SIZE_MB", 4096, 16, 64 * 1024)) * 1024**2,
            max_output_size=int(num("MAX_OUTPUT_SIZE_MB", 2000, 16, 64 * 1024)) * 1024**2,
            min_free_disk_gb=num("MIN_FREE_DISK_GB", 2.0, 0.0, 1024.0),
            job_timeout_hours=num("JOB_TIMEOUT_HOURS", 6.0, 0.1, 48.0),
            job_retention_hours=num("JOB_RETENTION_HOURS", 72.0, 1.0, 24 * 30),
            default_video_codec=opt("DEFAULT_VIDEO_CODEC", "libx264"),
            default_audio_codec=opt("DEFAULT_AUDIO_CODEC", "aac"),
            default_crf=int(num("DEFAULT_CRF", 23, 0, 51)),
            default_preset=opt("DEFAULT_PRESET", "veryfast"),
            default_resolution=opt("DEFAULT_RESOLUTION", "original"),
            fallback_font=opt("FALLBACK_FONT", "Arial"),
            preferred_sub_lang=opt("PREFERRED_SUB_LANG", ""),
            seedr_accounts=seedr_accounts,
            seedr_proxy=seedr_proxy,
            seedr_auto_delete=opt("SEEDR_AUTO_DELETE", "1").lower() in ("1", "true", "yes"),
            seedr_poll_interval=num("SEEDR_POLL_INTERVAL", 10.0, 3.0, 120.0),
            seedr_timeout_hours=num("SEEDR_TIMEOUT_HOURS", 4.0, 0.1, 24.0),
            fc_api_keys=fc_api_keys,
            dump_channels=dump_channels,
            dump_mode=dump_mode,
            dump_all_users=opt("DUMP_ALL_USERS", "0").lower() in ("1", "true", "yes"),
            progress_update_interval=num("PROGRESS_UPDATE_INTERVAL", 4.0, 2.0, 60.0),
            watermark_text=watermark_text,
            watermark_image=watermark_image,
            watermark_position=watermark_position,
            watermark_opacity=num("WATERMARK_OPACITY", 0.6, 0.05, 1.0),
            watermark_text_size=num("WATERMARK_SIZE", 4.0, 1.0, 20.0),
            watermark_logo_width=num("WATERMARK_LOGO_WIDTH", 15.0, 3.0, 60.0),
            watermark_font=watermark_font,
            secrets=secrets,
        )

        for p in (cfg.work_dir, cfg.download_dir, cfg.session_dir, cfg.database_path.parent):
            p.mkdir(parents=True, exist_ok=True)
        return cfg
