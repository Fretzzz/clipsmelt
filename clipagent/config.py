"""Settings. Read from environment variables, with an optional .env file in the project root.

Defaults are the safe ones: L1 autonomy, dry-run on, no auto-publish.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AUTONOMY_LEVELS = ("L0", "L1", "L2", "L3")


def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)  # real env wins over .env


def _hour(text: str) -> float:
    """"16" or "16:30" as a number of hours."""
    h, _, m = text.strip().partition(":")
    return int(h) + int(m) / 60 if m else int(h)


def _bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    autonomy_level: str = "L1"
    dry_run: bool = True
    auto_publish: bool = False
    browser_assist: bool = False          # stays off: no browser automation of CR or platforms
    database_url: str = ""
    data_dir: Path = field(default_factory=lambda: ROOT / "var")
    whisper_model: str = "small"
    whisper_device: str = "cpu"
    whisper_compute: str = "int8"
    kek_b64: str = ""
    kek_id: str = "kek-1"
    anthropic_api_key: str = ""
    llm_model: str = "claude-opus-5-5"
    youtube_client_id: str = ""
    youtube_client_secret: str = ""
    tiktok_client_key: str = ""
    tiktok_client_secret: str = ""
    tiktok_audited: bool = False
    # platforms where the dashboard's Post button really publishes even while DRY_RUN is on
    live_platforms: tuple[str, ...] = ()
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    # Scheduling policy (§6.5)
    min_gap_minutes: int = 90
    default_daily_cap: int = 3
    prime_hours: tuple[int, ...] = (12, 15, 18, 20, 22)   # local hours, audience timing
    waking_hours: tuple[int, int] = (9, 23)               # queue posts only then, unless submitting is automatic
    audience_hours_utc: tuple[int, int] | None = None     # when submitting is automatic: post while viewers are up
    peak_hours: dict = field(default_factory=dict)       # platform -> (from, to), New York time: the hours expected to get the most views
    approval_reminder_h: int = 12
    approval_expire_h: int = 48
    raw_source_retention_days: int = 30
    delete_posted_clips: bool = False    # once posted everywhere and submitted (tidy.py)

    @property
    def media_dir(self) -> Path:
        return self.data_dir / "media"

    def level_at_least(self, level: str) -> bool:
        return AUTONOMY_LEVELS.index(self.autonomy_level) >= AUTONOMY_LEVELS.index(level)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    _load_dotenv(ROOT / ".env")
    level = os.environ.get("AUTONOMY_LEVEL", "L1").upper()
    if level not in AUTONOMY_LEVELS:
        raise ValueError(f"AUTONOMY_LEVEL must be one of {AUTONOMY_LEVELS}, got {level!r}")
    data_dir = Path(os.environ.get("DATA_DIR", "var"))
    if not data_dir.is_absolute():
        data_dir = ROOT / data_dir
    db = os.environ.get("DATABASE_URL", "")
    if not db:
        db = f"sqlite:///{(data_dir / 'clipagent.db').as_posix()}"
    elif db.startswith("sqlite:///"):
        p = Path(db[len("sqlite:///"):])
        if not p.is_absolute() and str(p) != ":memory:":
            db = f"sqlite:///{(ROOT / p).as_posix()}"
    return Settings(
        autonomy_level=level,
        dry_run=_bool("DRY_RUN", True),
        auto_publish=_bool("AUTO_PUBLISH", False),
        delete_posted_clips=_bool("DELETE_POSTED_CLIPS", False),
        browser_assist=False,
        database_url=db,
        data_dir=data_dir,
        whisper_model=os.environ.get("WHISPER_MODEL", "small"),
        whisper_device=os.environ.get("WHISPER_DEVICE", "cpu"),
        whisper_compute=os.environ.get("WHISPER_COMPUTE", "int8"),
        kek_b64=os.environ.get("CLIPAGENT_KEK", ""),
        kek_id=os.environ.get("CLIPAGENT_KEK_ID", "kek-1"),
        anthropic_api_key=os.environ.get("ANTHROPIC_API_KEY", ""),
        llm_model=os.environ.get("LLM_MODEL", "claude-opus-5-5"),
        audience_hours_utc=(tuple(int(x) for x in os.environ["AUDIENCE_HOURS_UTC"].split("-"))
                            if os.environ.get("AUDIENCE_HOURS_UTC") else None),
        peak_hours={p.strip().lower(): tuple(_hour(x) for x in h.split("-")) for p, _, h in
                    (x.partition(":") for x in os.environ.get("PEAK_HOURS", "").split(",") if ":" in x)},
        waking_hours=tuple(int(x) for x in os.environ.get("WAKING_HOURS", "9-23").split("-")),
        youtube_client_id=os.environ.get("YOUTUBE_CLIENT_ID", ""),
        youtube_client_secret=os.environ.get("YOUTUBE_CLIENT_SECRET", ""),
        tiktok_client_key=os.environ.get("TIKTOK_CLIENT_KEY", ""),
        tiktok_client_secret=os.environ.get("TIKTOK_CLIENT_SECRET", ""),
        tiktok_audited=_bool("TIKTOK_AUDITED", False),
        live_platforms=tuple(p.strip().lower() for p in os.environ.get("LIVE_PLATFORMS", "").split(",") if p.strip()),
        telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN", ""),
        telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID", ""),
    )


def reset_settings_cache() -> None:
    get_settings.cache_clear()
