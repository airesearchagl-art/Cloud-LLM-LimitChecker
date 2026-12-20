"""History of the Codex / Claude Code percentages in `usage_snapshots`.

Every test uses its own cache files under `tmp_path` and an in-memory
database: nothing here reads the real caches, opens the real database, or
runs Codex or Claude Code.
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import usage_snapshots
from app.database import get_db
from app.main import app
from app.models import UsageSnapshot
from app.usage_snapshots import UsageSnapshotRecorder, collect_rows, list_snapshots, record_once
from tests.helpers import make_session

UTC = timezone.utc
NOW = datetime(2026, 12, 20, 6, 0, tzinfo=UTC)


def iso(value: datetime) -> str:
    return value.isoformat()


def window(used: float, resets_at: datetime, **extra) -> dict:
    return {"used_percentage": used, "remaining_percentage": 100 - used, "resets_at": iso(resets_at), **extra}


def write_codex(path: Path, *, observed_at: datetime, five_hour: float | None = 12.5, weekly: float | None = 40.0) -> None:
    record = {
        "schema_version": 1,
        "source": "codex_app_server",
        "observed_at": iso(observed_at),
        "five_hour": None if five_hour is None else window(five_hour, NOW + timedelta(hours=3), window_duration_minutes=300),
        "weekly": None if weekly is None else window(weekly, NOW + timedelta(days=4), window_duration_minutes=10080),
    }
    path.write_text(json.dumps(record), encoding="utf-8")


def write_claude(path: Path, *, observed_at: datetime, five_hour: float | None = 30.0, seven_day: float | None = 55.0) -> None:
    record = {
        "schema_version": 1,
        "source": "claude_code_statusline",
        "observed_at": iso(observed_at),
        "five_hour": None if five_hour is None else window(five_hour, NOW + timedelta(hours=2)),
        "seven_day": None if seven_day is None else window(seven_day, NOW + timedelta(days=5)),
    }
    path.write_text(json.dumps(record), encoding="utf-8")


@pytest.fixture
def caches(tmp_path):
    codex = tmp_path / "codex-rate-limits.json"
    claude = tmp_path / "claude-code-usage.json"
    write_codex(codex, observed_at=NOW - timedelta(minutes=1))
    write_claude(claude, observed_at=NOW - timedelta(minutes=2))
    return {"codex_path": codex, "claude_path": claude}


@pytest.fixture
def db():
    yield from make_session()


def stored(db) -> list[tuple]:
    rows = db.scalars(select(UsageSnapshot).order_by(UsageSnapshot.source, UsageSnapshot.window_name)).all()
    return [(row.source, row.window_name, row.used_percentage) for row in rows]


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def test_defaults_are_on_every_ten_minutes_for_ninety_days():
    assert usage_snapshots.enabled_from_env({}) is True
    assert usage_snapshots.interval_seconds_from_env({}) == 600
    assert usage_snapshots.retention_days_from_env({}) == 90


@pytest.mark.parametrize("raw", ["0", "false", "No", " off "])
def test_only_a_falsy_word_turns_it_off(raw):
    assert usage_snapshots.enabled_from_env({usage_snapshots.ENV_ENABLED: raw}) is False


@pytest.mark.parametrize(
    ("name", "raw", "expected"),
    [
        (usage_snapshots.ENV_INTERVAL_SECONDS, "900", 900),
        (usage_snapshots.ENV_INTERVAL_SECONDS, "5", 60),
        (usage_snapshots.ENV_INTERVAL_SECONDS, "ten", 600),
        (usage_snapshots.ENV_RETENTION_DAYS, "30", 30),
        (usage_snapshots.ENV_RETENTION_DAYS, "0", 1),
        (usage_snapshots.ENV_RETENTION_DAYS, "", 90),
    ],
)
def test_numbers_fall_back_or_clamp(name, raw, expected):
    read = usage_snapshots.interval_seconds_from_env if name == usage_snapshots.ENV_INTERVAL_SECONDS else usage_snapshots.retention_days_from_env
    assert read({name: raw}) == expected


# ---------------------------------------------------------------------------
# What is read from the caches
# ---------------------------------------------------------------------------


def test_both_caches_give_one_row_per_shown_window(caches):
    rows = collect_rows(now=NOW, **caches)

    assert [(row["source"], row["window_name"], row["used_percentage"]) for row in rows] == [
        ("codex", "five_hour", 12.5),
        ("codex", "weekly", 40.0),
        ("claude_code", "five_hour", 30.0),
        ("claude_code", "seven_day", 55.0),
    ]
    assert rows[0]["observed_at"] == NOW - timedelta(minutes=1)
    assert rows[0]["resets_at"] == NOW + timedelta(hours=3)
    assert all(row["observed_at"].tzinfo is UTC for row in rows)


def test_missing_or_broken_caches_give_nothing(tmp_path):
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")

    assert collect_rows(now=NOW, codex_path=tmp_path / "missing.json", claude_path=broken) == []


def test_a_window_the_cache_does_not_have_is_skipped(caches):
    write_codex(caches["codex_path"], observed_at=NOW, five_hour=None)
    write_claude(caches["claude_path"], observed_at=NOW, seven_day=None)

    rows = collect_rows(now=NOW, **caches)

    assert [(row["source"], row["window_name"]) for row in rows] == [("codex", "weekly"), ("claude_code", "five_hour")]


# ---------------------------------------------------------------------------
# Storing: once per observation, within the retention period
# ---------------------------------------------------------------------------


def test_first_cycle_stores_every_window(db, caches):
    result = record_once(db, now=NOW, retention_days=90, **caches)

    assert result == {"saved": 4, "pruned": 0}
    assert stored(db) == [
        ("claude_code", "five_hour", 30.0),
        ("claude_code", "seven_day", 55.0),
        ("codex", "five_hour", 12.5),
        ("codex", "weekly", 40.0),
    ]


def test_an_unchanged_cache_is_not_stored_again(db, caches):
    record_once(db, now=NOW, retention_days=90, **caches)

    result = record_once(db, now=NOW + timedelta(minutes=10), retention_days=90, **caches)

    assert result == {"saved": 0, "pruned": 0}
    assert len(stored(db)) == 4


def test_a_new_observation_of_one_source_adds_only_its_rows(db, caches):
    record_once(db, now=NOW, retention_days=90, **caches)
    write_codex(caches["codex_path"], observed_at=NOW + timedelta(minutes=9), five_hour=20.0, weekly=41.0)

    result = record_once(db, now=NOW + timedelta(minutes=10), retention_days=90, **caches)

    assert result["saved"] == 2
    codex_rows = db.scalars(
        select(UsageSnapshot).where(UsageSnapshot.source == "codex").order_by(UsageSnapshot.observed_at)
    ).all()
    assert [(row.window_name, row.used_percentage) for row in codex_rows] == [
        ("five_hour", 12.5),
        ("weekly", 40.0),
        ("five_hour", 20.0),
        ("weekly", 41.0),
    ]


def test_rows_past_the_retention_period_are_removed(db, caches):
    record_once(db, now=NOW, retention_days=90, **caches)

    # 91 days later the caches still hold the same (now ancient) observation.
    result = record_once(db, now=NOW + timedelta(days=91), retention_days=90, **caches)

    assert result == {"saved": 0, "pruned": 4}
    assert stored(db) == []


def test_an_observation_older_than_the_retention_period_is_never_stored(db, caches):
    write_claude(caches["claude_path"], observed_at=NOW - timedelta(days=40))

    result = record_once(db, now=NOW, retention_days=30, **caches)

    assert result == {"saved": 2, "pruned": 0}
    assert {row[0] for row in stored(db)} == {"codex"}


def test_stored_history_lists_newest_first_in_utc(db, caches):
    record_once(db, now=NOW, retention_days=90, **caches)
    write_codex(caches["codex_path"], observed_at=NOW + timedelta(minutes=9), weekly=41.0)
    record_once(db, now=NOW + timedelta(minutes=10), retention_days=90, **caches)

    items = list_snapshots(db, source="codex", window_name="weekly", limit=10)

    assert [item["used_percentage"] for item in items] == [41.0, 40.0]
    assert items[0] == {
        "source": "codex",
        "window": "weekly",
        "used_percentage": 41.0,
        "resets_at": iso(NOW + timedelta(days=4)),
        "observed_at": iso(NOW + timedelta(minutes=9)),
        "recorded_at": iso(NOW + timedelta(minutes=10)),
    }


# ---------------------------------------------------------------------------
# The background loop
# ---------------------------------------------------------------------------


def run_loop(recorder: UsageSnapshotRecorder, waits: list[float], *, cycles: int) -> None:
    async def fake_sleep(seconds):
        waits.append(seconds)
        if len(waits) > cycles:
            raise asyncio.CancelledError

    recorder._sleep = fake_sleep

    async def main():
        with pytest.raises(asyncio.CancelledError):
            await recorder._run()

    asyncio.run(main())


def test_loop_waits_a_minute_then_the_interval(db, caches):
    recorder = UsageSnapshotRecorder(
        enabled=True, interval_seconds=600, retention_days=90, session_factory=lambda: _Borrowed(db), clock=lambda: NOW, **caches
    )
    waits: list[float] = []

    run_loop(recorder, waits, cycles=3)

    assert waits == [60, 600, 600, 600]
    assert len(stored(db)) == 4  # three cycles, one observation
    status = recorder.status()
    assert (status["last_saved"], status["last_error_type"], status["running"]) == (0, None, False)
    assert status["last_success_at"] == iso(NOW)


def test_a_failing_cycle_is_recorded_and_the_loop_goes_on(caches):
    calls: list[int] = []

    def broken_session():
        calls.append(1)
        raise OSError("disk full at C:\\secret\\limit_checker.db")

    recorder = UsageSnapshotRecorder(enabled=True, interval_seconds=600, session_factory=broken_session, clock=lambda: NOW, **caches)
    waits: list[float] = []

    run_loop(recorder, waits, cycles=2)

    assert len(calls) == 2
    status = recorder.status()
    assert status["last_error_type"] == "OSError"
    assert status["last_success_at"] is None
    assert "secret" not in json.dumps(status)


def test_disabled_recorder_never_starts(caches):
    recorder = UsageSnapshotRecorder(enabled=False, **caches)

    async def main():
        recorder.start()
        assert recorder._task is None
        await recorder.stop()

    asyncio.run(main())


def test_start_is_idempotent_and_stop_ends_the_task(caches):
    recorder = UsageSnapshotRecorder(enabled=True, session_factory=_forbidden, **caches)

    async def main():
        recorder.start()
        first = recorder._task
        recorder.start()
        assert recorder._task is first
        await asyncio.sleep(0)
        assert recorder.status()["running"] is True
        await recorder.stop()
        assert recorder._task is None
        assert recorder.status()["running"] is False

    asyncio.run(main())


class _Borrowed:
    """Lends an existing session to `with session_factory() as db:` without closing it."""

    def __init__(self, db):
        self._db = db

    def __enter__(self):
        return self._db

    def __exit__(self, *exc):
        return False


def _forbidden():
    raise AssertionError("no cycle may run in this test")


# ---------------------------------------------------------------------------
# API and app wiring
# ---------------------------------------------------------------------------


def test_api_lists_history_and_status_without_recording(db, caches, monkeypatch):
    monkeypatch.setenv("ENABLE_BASIC_AUTH", "false")
    record_once(db, now=NOW, retention_days=90, **caches)
    write_codex(caches["codex_path"], observed_at=NOW + timedelta(minutes=9))

    def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    try:
        response = TestClient(app).get("/api/usage-snapshots", params={"source": "codex", "limit": 1000})
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    body = response.json()
    assert body["limit"] == 500  # clamped
    # Same observation: the later-stored window comes first.
    assert [(item["source"], item["window"]) for item in body["items"]] == [("codex", "weekly"), ("codex", "five_hour")]
    assert body["recorder"]["interval_seconds"] == 600
    assert body["recorder"]["retention_days"] == 90
    assert len(stored(db)) == 4  # the newer Codex observation was not stored by a GET


def test_the_app_starts_and_stops_the_recorder_with_its_lifespan(monkeypatch):
    monkeypatch.setenv("ENABLE_BASIC_AUTH", "false")
    recorder = app.state.usage_snapshot_recorder  # the safe one from tests/conftest.py

    with TestClient(app):
        assert recorder._task is not None
    assert recorder._task is None
