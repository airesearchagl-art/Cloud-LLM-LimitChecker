"""Read/write access to the local Claude Duet credit manual-entry cache file.

There is no official way for this app to retrieve Claude Duet credit (this
week's spend and the credit's expiry date), so this module stores only what
the user reads off the official screen and types into this app. It is never
populated by an inference API call, scraping, OCR, cookie/token extraction,
or any undocumented API, and no value is ever estimated or filled in on the
user's behalf (see docs/claude-duet-credit-manual.md).

The cache is deliberately its own file, separate from the 5-hour / 7-day
usage caches (`claude-code-usage.json` from the statusLine bridge and
`claude-desktop-cloud-usage.json` from the Desktop Cloud manual entry). The
Duet credit is a spend amount, not a usage percentage, and is never merged
into, compared with, or used to select either of those snapshots.

Only allowlisted keys are ever written or returned: a record is rebuilt key
by key from the documented fields, so an unknown key in a hand-edited file is
dropped rather than stored again or echoed back.
"""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
import unicodedata
from collections.abc import Mapping
from datetime import date, datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 1
SOURCE_NAME = "claude_duet_manual"
CURRENCY = "USD"

# Manual confirmation, not a feed: staleness means "the user hasn't re-checked
# the official screen in a while". The value describes "this week", so a
# record older than a week no longer reliably describes the current week.
STALE_THRESHOLD_SECONDS = 7 * 24 * 60 * 60

# Same tolerance as the other manual caches: `observed_at` is set by the
# server at save time, so a timestamp far in the future means corrupt data.
MAX_OBSERVED_AT_FUTURE_SKEW_SECONDS = 5 * 60

NOTE_MAX_LENGTH = 200

_CACHE_DIR_NAME = "Cloud-LLM-LimitChecker"
_CACHE_FILE_NAME = "claude-duet-credit.json"

# `date.fromisoformat` also accepts other ISO 8601 spellings (e.g. "20261231"
# or week dates); only the plain calendar form is accepted here.
_EXPIRES_ON_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")

STATUS_NOT_OBSERVED = "not_observed"
STATUS_INVALID_CACHE = "invalid_cache"
STATUS_OK = "ok"
STATUS_STALE = "stale"

_INVALID_CACHE_ERROR_MESSAGE = "credit cache could not be read"

_EMPTY_SNAPSHOT_BASE = {
    "observed_at": None,
    "source": None,
    "used_amount": None,
    "currency": None,
    "expires_on": None,
    "note": None,
    "error_message": None,
}


class CacheValidationError(ValueError):
    """Raised by `validate_cache_record` when a record doesn't conform to the documented schema."""


def _parse_aware_utc_datetime(value: object) -> datetime | None:
    """Parse an ISO datetime string, rejecting naive datetimes instead of guessing a zone."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.tzinfo.utcoffset(parsed) is None:
        return None
    return parsed.astimezone(timezone.utc)


def parse_expires_on(value: object) -> date | None:
    """Parse a `YYYY-MM-DD` calendar date. Anything else (including other ISO spellings) is `None`."""
    if not isinstance(value, str) or not _EXPIRES_ON_PATTERN.match(value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def validate_used_amount(value: object) -> float:
    """A finite, non-negative int/float. bool and numeric strings are rejected, never coerced."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CacheValidationError("used_amount is not a number")
    if not math.isfinite(value):
        raise CacheValidationError("used_amount is not finite")
    if value < 0:
        raise CacheValidationError("used_amount is negative")
    return float(value)


def validate_note(value: object) -> str | None:
    """An optional single-line note. Empty or whitespace-only becomes `None`."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise CacheValidationError("note is not a string")
    if len(value) > NOTE_MAX_LENGTH:
        raise CacheValidationError("note is too long")
    if any(unicodedata.category(ch) == "Cc" for ch in value):
        raise CacheValidationError("note contains control characters")
    stripped = value.strip()
    return stripped or None


def validate_cache_record(record: object, *, now: datetime) -> dict:
    """Validate a JSON-decoded record and rebuild it from allowlisted keys only.

    Used both before writing (by `PUT /api/claude-duet-credit`) and before
    reading (`load_snapshot`), so a record reaches disk or display only after
    the same checks. Raises `CacheValidationError` (never anything else) on any
    violation; the message never includes any part of the raw input.
    """
    if not isinstance(record, dict):
        raise CacheValidationError("root is not an object")
    if record.get("schema_version") != SCHEMA_VERSION:
        raise CacheValidationError("schema_version mismatch")
    if record.get("source") != SOURCE_NAME:
        raise CacheValidationError("source mismatch")
    if record.get("currency") != CURRENCY:
        raise CacheValidationError("currency mismatch")

    observed_at = _parse_aware_utc_datetime(record.get("observed_at"))
    if observed_at is None:
        raise CacheValidationError("observed_at is not a timezone-aware ISO datetime")
    if (observed_at - now).total_seconds() > MAX_OBSERVED_AT_FUTURE_SKEW_SECONDS:
        raise CacheValidationError("observed_at is too far in the future")

    used_amount = validate_used_amount(record.get("used_amount"))

    expires_on = parse_expires_on(record.get("expires_on"))
    if expires_on is None:
        raise CacheValidationError("expires_on is not a YYYY-MM-DD date")

    note = validate_note(record.get("note"))

    validated = {
        "schema_version": SCHEMA_VERSION,
        "source": SOURCE_NAME,
        "observed_at": observed_at.isoformat(),
        "used_amount": used_amount,
        "currency": CURRENCY,
        "expires_on": expires_on.isoformat(),
    }
    if note is not None:
        validated["note"] = note
    return validated


def resolve_cache_path(env: Mapping[str, str] | None = None) -> Path:
    """Resolve the cache file path. `env` is injectable so tests never touch the real %LOCALAPPDATA%."""
    environ = env if env is not None else os.environ
    local_app_data = environ.get("LOCALAPPDATA")
    if local_app_data:
        base = Path(local_app_data)
    else:
        # Non-Windows fallback (this project targets Windows, but avoid crashing elsewhere).
        base = Path(environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share")))
    return base / _CACHE_DIR_NAME / _CACHE_FILE_NAME


def write_cache_atomic(record: dict, path: Path) -> None:
    """Write `record` as JSON to `path` via a temp file in the same directory and `os.replace`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-claude-duet-credit-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(record, f)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.remove(tmp_name)
        except OSError:
            pass
        raise


def local_today(now: datetime) -> date:
    """The calendar date on this machine's local clock at `now`.

    Expiry is judged by local date because the server and the browser showing
    it run on the same PC, and the date the user typed is a local calendar date.
    """
    return now.astimezone().date()


def _invalid_cache_snapshot() -> dict:
    return {
        "available": False,
        "stale": False,
        "expired": False,
        "status": STATUS_INVALID_CACHE,
        **_EMPTY_SNAPSHOT_BASE,
        "error_message": _INVALID_CACHE_ERROR_MESSAGE,
    }


def load_snapshot(*, now: datetime, path: Path | None = None) -> dict:
    """Read-only load of the cache. Never runs anything, never touches the network.

    Never raises: a missing file is `not_observed`; any I/O error, malformed
    JSON, or schema violation becomes `invalid_cache`.

    `expired` is true once the local date is past `expires_on` (the credit is
    treated as still valid on the expiry date itself). `stale` is true once
    the entry is more than 7 days old. The two are independent flags.
    """
    cache_path = path if path is not None else resolve_cache_path()

    try:
        if not cache_path.exists():
            return {
                "available": False,
                "stale": False,
                "expired": False,
                "status": STATUS_NOT_OBSERVED,
                **_EMPTY_SNAPSHOT_BASE,
            }
        raw_record = json.loads(cache_path.read_text(encoding="utf-8"))
        validated = validate_cache_record(raw_record, now=now)
    except Exception:
        return _invalid_cache_snapshot()

    observed_at = datetime.fromisoformat(validated["observed_at"])
    stale = (now - observed_at).total_seconds() > STALE_THRESHOLD_SECONDS
    expired = local_today(now) > date.fromisoformat(validated["expires_on"])

    return {
        "available": True,
        "stale": stale,
        "expired": expired,
        "status": STATUS_STALE if stale else STATUS_OK,
        "observed_at": validated["observed_at"],
        "source": validated["source"],
        "used_amount": validated["used_amount"],
        "currency": validated["currency"],
        "expires_on": validated["expires_on"],
        "note": validated.get("note"),
        "error_message": None,
    }
