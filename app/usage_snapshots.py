"""Periodic history of the Codex and Claude Code rate-limit percentages.

The dashboard's live numbers come from two local JSON caches, each holding
only the latest observation:

- `codex-rate-limits.json`, refreshed every 10 minutes by
  `app.codex_rate_limits_scheduler`;
- `claude-code-usage.json`, written by Claude Code's statusLine hook through
  `app.claude_code_usage_bridge`.

This module copies what those caches say into the `usage_snapshots` table on
a fixed interval, so the values are kept after the caches move on. It only
reads the two files through their existing loaders (which validate them and
never run Codex, Claude Code, or anything on the network) and writes this
app's own database. No API key, no paid call, no external service.

One row per source, window, and observation:

- A cache that has not changed since the last cycle adds nothing, so a
  stale cache (Claude Code not in use, say) is stored once, not every cycle.
- Observations older than the retention period are neither stored nor kept.

Process-local, like the Codex scheduler: one recorder per backend process,
started and stopped only by the FastAPI lifespan.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app import claude_code_usage_cache, codex_rate_limits_cache
from app.models import UsageSnapshot

DEFAULT_INTERVAL_SECONDS = 600
MIN_INTERVAL_SECONDS = 60
DEFAULT_RETENTION_DAYS = 90
MIN_RETENTION_DAYS = 1
#: After the Codex scheduler's own 30 s cold-start refresh, so the first
#: cycle normally sees a fresh Codex value.
INITIAL_DELAY_SECONDS = 60

ENV_ENABLED = "CLOUD_LLM_USAGE_SNAPSHOT_ENABLED"
ENV_INTERVAL_SECONDS = "CLOUD_LLM_USAGE_SNAPSHOT_SECONDS"
ENV_RETENTION_DAYS = "CLOUD_LLM_USAGE_SNAPSHOT_RETENTION_DAYS"

SOURCE_CODEX = "codex"
SOURCE_CLAUDE_CODE = "claude_code"

#: Which windows are kept from each cache: the ones the dashboard shows.
#: Codex's per-bucket windows (`buckets`) are not stored.
SOURCE_WINDOWS: dict[str, tuple[str, ...]] = {
    SOURCE_CODEX: ("five_hour", "weekly"),
    SOURCE_CLAUDE_CODE: ("five_hour", "seven_day"),
}

_FALSE_VALUES = {"0", "false", "no", "off"}


def enabled_from_env(env: Mapping[str, str] | None = None) -> bool:
    """Default true. Only a recognized falsy string disables it."""
    raw = (env if env is not None else os.environ).get(ENV_ENABLED)
    if raw is None:
        return True
    return raw.strip().lower() not in _FALSE_VALUES


def _int_from_env(env: Mapping[str, str] | None, name: str, default: int, minimum: int) -> int:
    """Unparseable values fall back to the default; values below the floor are
    clamped up to it rather than silently ignored."""
    raw = (env if env is not None else os.environ).get(name)
    if raw is None:
        return default
    try:
        value = int(str(raw).strip())
    except (ValueError, TypeError):
        return default
    return max(value, minimum)


def interval_seconds_from_env(env: Mapping[str, str] | None = None) -> int:
    return _int_from_env(env, ENV_INTERVAL_SECONDS, DEFAULT_INTERVAL_SECONDS, MIN_INTERVAL_SECONDS)


def retention_days_from_env(env: Mapping[str, str] | None = None) -> int:
    return _int_from_env(env, ENV_RETENTION_DAYS, DEFAULT_RETENTION_DAYS, MIN_RETENTION_DAYS)


def _utc(value: str | datetime) -> datetime:
    parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    if parsed.tzinfo is None:
        # SQLite hands stored values back without a zone; they are UTC.
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def collect_rows(*, now: datetime, codex_path: Path | None = None, claude_path: Path | None = None) -> list[dict]:
    """What both caches currently say, one dict per available window.

    Read-only, and never raises for a missing or broken cache: the loaders
    report those as unavailable, which simply yields no rows.
    """
    loaders = (
        (SOURCE_CODEX, codex_rate_limits_cache.load_snapshot, codex_path),
        (SOURCE_CLAUDE_CODE, claude_code_usage_cache.load_snapshot, claude_path),
    )
    rows: list[dict] = []
    for source, load, path in loaders:
        snapshot = load(now=now, path=path)
        if not snapshot.get("available"):
            continue
        observed_at = _utc(snapshot["observed_at"])
        for window_name in SOURCE_WINDOWS[source]:
            window = snapshot.get(window_name)
            if not window:
                continue
            rows.append(
                {
                    "source": source,
                    "window_name": window_name,
                    "used_percentage": float(window["used_percentage"]),
                    "resets_at": _utc(window["resets_at"]),
                    "observed_at": observed_at,
                }
            )
    return rows


def record_once(
    db: Session,
    *,
    now: datetime,
    retention_days: int,
    codex_path: Path | None = None,
    claude_path: Path | None = None,
) -> dict:
    """Store what is new, drop what is past the retention period, commit."""
    now = _utc(now)
    cutoff = now - timedelta(days=retention_days)
    saved = 0
    for row in collect_rows(now=now, codex_path=codex_path, claude_path=claude_path):
        if row["observed_at"] < cutoff:
            continue  # would be pruned at once, and stored again next cycle
        already = db.scalar(
            select(UsageSnapshot.id)
            .where(
                UsageSnapshot.source == row["source"],
                UsageSnapshot.window_name == row["window_name"],
                UsageSnapshot.observed_at == row["observed_at"],
            )
            .limit(1)
        )
        if already is None:
            db.add(UsageSnapshot(**row, recorded_at=now))
            saved += 1
    pruned = db.execute(delete(UsageSnapshot).where(UsageSnapshot.observed_at < cutoff)).rowcount or 0
    db.commit()
    return {"saved": saved, "pruned": pruned}


def list_snapshots(
    db: Session,
    *,
    source: str | None = None,
    window_name: str | None = None,
    limit: int,
    offset: int = 0,
) -> list[dict]:
    """Newest observation first."""
    stmt = select(UsageSnapshot).order_by(UsageSnapshot.observed_at.desc(), UsageSnapshot.id.desc())
    if source is not None:
        stmt = stmt.where(UsageSnapshot.source == source)
    if window_name is not None:
        stmt = stmt.where(UsageSnapshot.window_name == window_name)
    return [
        {
            "source": row.source,
            "window": row.window_name,
            "used_percentage": row.used_percentage,
            "resets_at": _utc(row.resets_at).isoformat() if row.resets_at else None,
            "observed_at": _utc(row.observed_at).isoformat(),
            "recorded_at": _utc(row.recorded_at).isoformat(),
        }
        for row in db.scalars(stmt.limit(limit).offset(max(0, offset)))
    ]


def _default_session_factory() -> Session:
    # Looked up on each use, not at import, so it follows the app's engine.
    from app import database

    return database.SessionLocal()


class UsageSnapshotRecorder:
    def __init__(
        self,
        *,
        enabled: bool | None = None,
        interval_seconds: int | None = None,
        retention_days: int | None = None,
        session_factory: Callable[[], Session] | None = None,
        codex_path: Path | None = None,
        claude_path: Path | None = None,
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], "asyncio.Future"] | None = None,
    ) -> None:
        self._enabled = enabled if enabled is not None else enabled_from_env()
        self._interval_seconds = interval_seconds if interval_seconds is not None else interval_seconds_from_env()
        self._retention_days = retention_days if retention_days is not None else retention_days_from_env()
        self._session_factory = session_factory or _default_session_factory
        self._codex_path = codex_path
        self._claude_path = claude_path
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._sleep = sleep or asyncio.sleep

        self._task: asyncio.Task | None = None
        self._running = False
        self._next_attempt_at: datetime | None = None
        self._last_attempt_at: datetime | None = None
        self._last_success_at: datetime | None = None
        self._last_saved: int | None = None
        self._last_pruned: int | None = None
        self._last_error_type: str | None = None

    def status(self) -> dict:
        def iso(value: datetime | None) -> str | None:
            return value.isoformat() if value else None

        return {
            "enabled": self._enabled,
            "interval_seconds": self._interval_seconds,
            "retention_days": self._retention_days,
            "running": self._running,
            "next_attempt_at": iso(self._next_attempt_at),
            "last_attempt_at": iso(self._last_attempt_at),
            "last_success_at": iso(self._last_success_at),
            "last_saved": self._last_saved,
            "last_pruned": self._last_pruned,
            "last_error_type": self._last_error_type,
        }

    def record_now(self) -> dict:
        """One cycle, synchronously. Raises whatever storing raised."""
        now = self._clock()
        with self._session_factory() as db:
            return record_once(
                db,
                now=now,
                retention_days=self._retention_days,
                codex_path=self._codex_path,
                claude_path=self._claude_path,
            )

    def start(self) -> None:
        """Idempotent, and a no-op when disabled. Only the lifespan calls it."""
        if self._task is not None or not self._enabled:
            return
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """Cancels the background task and waits for it to finish."""
        task = self._task
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        self._task = None
        self._running = False

    async def _run(self) -> None:
        self._running = True
        try:
            wait_seconds: float = INITIAL_DELAY_SECONDS
            while True:
                self._next_attempt_at = self._clock() + timedelta(seconds=wait_seconds)
                await self._sleep(wait_seconds)
                await self._attempt()
                wait_seconds = self._interval_seconds
        finally:
            self._running = False

    async def _attempt(self) -> None:
        """One cycle. Never raises, so the loop cannot die from it."""
        self._last_attempt_at = self._clock()
        try:
            result = await asyncio.to_thread(self.record_now)
        except Exception as error:
            # The type only: a message could carry a path or a value.
            self._last_error_type = type(error).__name__
            return
        self._last_success_at = self._last_attempt_at
        self._last_saved = result["saved"]
        self._last_pruned = result["pruned"]
        self._last_error_type = None
