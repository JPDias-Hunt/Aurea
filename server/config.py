"""Runtime configuration, read from environment variables (prefix FM_)."""
import os
import secrets
from datetime import date, datetime, timezone, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DATA_DIR = Path(os.environ.get("FM_DATA_DIR", "./data")).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)

DB_PATH = DATA_DIR / "finance.db"
DB_URL = os.environ.get("FM_DB_URL", f"sqlite:///{DB_PATH}")

TIMEZONE = os.environ.get("FM_TIMEZONE", "").strip()  # empty = this computer's own clock
TOKEN_TTL_HOURS = int(os.environ.get("FM_TOKEN_TTL_HOURS", str(24 * 14)))
ALLOW_REGISTRATION = os.environ.get("FM_ALLOW_REGISTRATION", "1") not in ("0", "false", "no")
SCHEDULER_ENABLED = os.environ.get("FM_SCHEDULER", "1") not in ("0", "false", "no")
SCHEDULER_INTERVAL_SECONDS = int(os.environ.get("FM_SCHEDULER_INTERVAL", "3600"))
MAX_UPLOAD_BYTES = int(os.environ.get("FM_MAX_UPLOAD_BYTES", str(5 * 1024 * 1024)))
MAX_IMPORT_ROWS = int(os.environ.get("FM_MAX_IMPORT_ROWS", "50000"))
LOG_LEVEL = os.environ.get("FM_LOG_LEVEL", "INFO")


def _load_secret() -> str:
    env = os.environ.get("FM_SECRET_KEY")
    if env:
        return env
    path = DATA_DIR / "secret.key"
    if path.exists():
        return path.read_text().strip()
    key = secrets.token_urlsafe(48)
    path.write_text(key)
    try:
        path.chmod(0o600)
    except OSError:  # Windows
        pass
    return key


SECRET_KEY = _load_secret()


def resolve_tz(name: str) -> tzinfo | None:
    """None means "use the computer's local time". 'UTC' never needs a timezone database;
    other names do (on Windows that is the `tzdata` package) and fail loudly at startup rather
    than on the first request."""
    if not name:
        return None
    if name.upper() == "UTC":
        return timezone.utc
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError) as e:
        raise RuntimeError(
            f"FM_TIMEZONE={name!r} is not available. Use a name like 'America/Sao_Paulo' and make sure "
            f"the 'tzdata' package is installed (pip install tzdata), or leave FM_TIMEZONE unset to "
            f"use this computer's clock.") from e


_TZ = resolve_tz(TIMEZONE)


def today() -> date:
    """'Today' for recurring processing, budgets and forecasts."""
    return datetime.now(_TZ).date()
