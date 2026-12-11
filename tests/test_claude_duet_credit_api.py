"""Claude Duet credit (manual entry): cache module and GET/PUT /api/claude-duet-credit.

Modeled on tests/test_claude_desktop_cloud_usage_api.py. Every test points the
cache at tmp_path, so the real %LOCALAPPDATA% file is never read or written.
"""

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.claude_duet_credit_cache import (
    MAX_OBSERVED_AT_FUTURE_SKEW_SECONDS,
    NOTE_MAX_LENGTH,
    STALE_THRESHOLD_SECONDS,
    CacheValidationError,
    load_snapshot,
    local_today,
    resolve_cache_path,
    validate_cache_record,
    write_cache_atomic,
)
from app.main import app

NOW = datetime(2026, 1, 15, 12, 0, 0, tzinfo=timezone.utc)

# Far enough from NOW that the machine's local time zone cannot change the outcome.
FUTURE_EXPIRY = "2026-02-28"
PAST_EXPIRY = "2025-12-31"

SAMPLE_RECORD = {
    "schema_version": 1,
    "source": "claude_duet_manual",
    "observed_at": NOW.isoformat(),
    "used_amount": 12.34,
    "currency": "USD",
    "expires_on": FUTURE_EXPIRY,
}

ALLOWED_KEYS = {"schema_version", "source", "observed_at", "used_amount", "currency", "expires_on", "note"}


@pytest.fixture(autouse=True)
def default_basic_auth_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENABLE_BASIC_AUTH", "false")


def _base_record(**overrides) -> dict:
    record = json.loads(json.dumps(SAMPLE_RECORD))
    record.update(overrides)
    return record


def _use_cache(monkeypatch: pytest.MonkeyPatch, cache_path: Path) -> None:
    monkeypatch.setattr("app.claude_duet_credit_cache.resolve_cache_path", lambda env=None: cache_path)
    monkeypatch.setattr("app.main._current_utc_time", lambda: NOW)


# ---------------------------------------------------------------------------
# cache module: load_snapshot / validate_cache_record / write_cache_atomic
# ---------------------------------------------------------------------------


def test_load_snapshot_missing_file_returns_not_observed(tmp_path: Path) -> None:
    snapshot = load_snapshot(now=NOW, path=tmp_path / "missing.json")
    assert snapshot["available"] is False
    assert snapshot["status"] == "not_observed"
    assert snapshot["stale"] is False
    assert snapshot["expired"] is False
    assert snapshot["used_amount"] is None
    assert snapshot["expires_on"] is None


def test_load_snapshot_invalid_json_returns_invalid_cache(tmp_path: Path) -> None:
    cache_path = tmp_path / "cache.json"
    cache_path.write_text("{not valid json", encoding="utf-8")
    snapshot = load_snapshot(now=NOW, path=cache_path)
    assert snapshot["available"] is False
    assert snapshot["status"] == "invalid_cache"
    assert snapshot["used_amount"] is None


def test_load_snapshot_valid_record_is_available_fresh_and_not_expired(tmp_path: Path) -> None:
    cache_path = tmp_path / "cache.json"
    write_cache_atomic(SAMPLE_RECORD, cache_path)
    snapshot = load_snapshot(now=NOW, path=cache_path)
    assert snapshot["available"] is True
    assert snapshot["status"] == "ok"
    assert snapshot["stale"] is False
    assert snapshot["expired"] is False
    assert snapshot["source"] == "claude_duet_manual"
    assert snapshot["used_amount"] == 12.34
    assert snapshot["currency"] == "USD"
    assert snapshot["expires_on"] == FUTURE_EXPIRY
    assert snapshot["observed_at"] == NOW.isoformat()
    assert snapshot["note"] is None


def test_load_snapshot_older_than_seven_days_is_stale(tmp_path: Path) -> None:
    cache_path = tmp_path / "cache.json"
    observed_at = NOW - timedelta(seconds=STALE_THRESHOLD_SECONDS + 1)
    write_cache_atomic(_base_record(observed_at=observed_at.isoformat()), cache_path)
    snapshot = load_snapshot(now=NOW, path=cache_path)
    assert snapshot["available"] is True
    assert snapshot["stale"] is True
    assert snapshot["status"] == "stale"


def test_load_snapshot_exactly_seven_days_old_is_not_stale(tmp_path: Path) -> None:
    cache_path = tmp_path / "cache.json"
    observed_at = NOW - timedelta(seconds=STALE_THRESHOLD_SECONDS)
    write_cache_atomic(_base_record(observed_at=observed_at.isoformat()), cache_path)
    snapshot = load_snapshot(now=NOW, path=cache_path)
    assert snapshot["stale"] is False
    assert snapshot["status"] == "ok"


def test_stale_threshold_is_seven_days() -> None:
    assert STALE_THRESHOLD_SECONDS == 7 * 24 * 60 * 60


def test_load_snapshot_past_expiry_is_expired(tmp_path: Path) -> None:
    cache_path = tmp_path / "cache.json"
    write_cache_atomic(_base_record(expires_on=PAST_EXPIRY), cache_path)
    snapshot = load_snapshot(now=NOW, path=cache_path)
    assert snapshot["available"] is True
    assert snapshot["expired"] is True
    # Expiry and staleness are independent flags: a fresh entry can still be expired.
    assert snapshot["stale"] is False


def test_load_snapshot_expiry_day_itself_is_not_expired(tmp_path: Path) -> None:
    cache_path = tmp_path / "cache.json"
    today = local_today(NOW)
    write_cache_atomic(_base_record(expires_on=today.isoformat()), cache_path)
    assert load_snapshot(now=NOW, path=cache_path)["expired"] is False


def test_load_snapshot_day_after_expiry_is_expired(tmp_path: Path) -> None:
    cache_path = tmp_path / "cache.json"
    yesterday = local_today(NOW) - timedelta(days=1)
    write_cache_atomic(_base_record(expires_on=yesterday.isoformat()), cache_path)
    assert load_snapshot(now=NOW, path=cache_path)["expired"] is True


def test_load_snapshot_can_be_both_stale_and_expired(tmp_path: Path) -> None:
    cache_path = tmp_path / "cache.json"
    observed_at = NOW - timedelta(days=30)
    write_cache_atomic(_base_record(observed_at=observed_at.isoformat(), expires_on=PAST_EXPIRY), cache_path)
    snapshot = load_snapshot(now=NOW, path=cache_path)
    assert snapshot["stale"] is True
    assert snapshot["expired"] is True


MALFORMED_CACHE_CASES = [
    ("root_list", []),
    ("schema_version_wrong", _base_record(schema_version=2)),
    ("schema_version_missing", {k: v for k, v in SAMPLE_RECORD.items() if k != "schema_version"}),
    ("source_wrong", _base_record(source="claude_desktop_cloud_manual")),
    ("currency_jpy", _base_record(currency="JPY")),
    ("currency_missing", {k: v for k, v in SAMPLE_RECORD.items() if k != "currency"}),
    ("used_amount_negative", _base_record(used_amount=-0.01)),
    ("used_amount_string", _base_record(used_amount="12.34")),
    ("used_amount_bool", _base_record(used_amount=True)),
    ("used_amount_null", _base_record(used_amount=None)),
    ("expires_on_slashes", _base_record(expires_on="2026/02/28")),
    ("expires_on_compact", _base_record(expires_on="20260228")),
    ("expires_on_datetime", _base_record(expires_on="2026-02-28T00:00:00+00:00")),
    ("expires_on_nonexistent_day", _base_record(expires_on="2026-02-30")),
    ("expires_on_missing", {k: v for k, v in SAMPLE_RECORD.items() if k != "expires_on"}),
    ("observed_at_naive", _base_record(observed_at="2026-01-15T12:00:00")),
    ("observed_at_garbage", _base_record(observed_at="yesterday")),
    ("note_not_string", _base_record(note=123)),
    ("note_too_long", _base_record(note="a" * (NOTE_MAX_LENGTH + 1))),
    ("note_control_char", _base_record(note="line1\nline2")),
]
MALFORMED_CACHE_IDS = [label for label, _ in MALFORMED_CACHE_CASES]


@pytest.mark.parametrize("label,record", MALFORMED_CACHE_CASES, ids=MALFORMED_CACHE_IDS)
def test_load_snapshot_rejects_malformed_cache_as_invalid(tmp_path: Path, label: str, record: object) -> None:
    cache_path = tmp_path / "cache.json"
    cache_path.write_text(json.dumps(record), encoding="utf-8")
    snapshot = load_snapshot(now=NOW, path=cache_path)
    assert snapshot["available"] is False, label
    assert snapshot["status"] == "invalid_cache", label
    assert snapshot["used_amount"] is None, label


def test_load_snapshot_rejects_nan_used_amount(tmp_path: Path) -> None:
    cache_path = tmp_path / "cache.json"
    cache_path.write_text(json.dumps(_base_record(used_amount=float("nan"))), encoding="utf-8")
    assert load_snapshot(now=NOW, path=cache_path)["status"] == "invalid_cache"


def test_load_snapshot_allows_observed_at_within_skew_allowance(tmp_path: Path) -> None:
    cache_path = tmp_path / "cache.json"
    observed_at = NOW + timedelta(seconds=MAX_OBSERVED_AT_FUTURE_SKEW_SECONDS)
    write_cache_atomic(_base_record(observed_at=observed_at.isoformat()), cache_path)
    assert load_snapshot(now=NOW, path=cache_path)["available"] is True


def test_load_snapshot_rejects_observed_at_far_future(tmp_path: Path) -> None:
    cache_path = tmp_path / "cache.json"
    observed_at = NOW + timedelta(seconds=MAX_OBSERVED_AT_FUTURE_SKEW_SECONDS + 1)
    write_cache_atomic(_base_record(observed_at=observed_at.isoformat()), cache_path)
    assert load_snapshot(now=NOW, path=cache_path)["status"] == "invalid_cache"


def test_load_snapshot_drops_unknown_keys_instead_of_returning_them(tmp_path: Path) -> None:
    secret_marker = "duet-session-TOKEN-SHOULD-NEVER-LEAK"
    record = _base_record(token=secret_marker, extra_field={"cookie": secret_marker})
    cache_path = tmp_path / "cache.json"
    cache_path.write_text(json.dumps(record), encoding="utf-8")
    snapshot = load_snapshot(now=NOW, path=cache_path)
    assert snapshot["available"] is True
    assert "token" not in snapshot
    assert "extra_field" not in snapshot
    assert secret_marker not in json.dumps(snapshot)


def test_validate_cache_record_rebuilds_from_allowlist_only() -> None:
    validated = validate_cache_record(_base_record(token="x", note="  memo  "), now=NOW)
    assert set(validated) <= ALLOWED_KEYS
    assert "token" not in validated
    assert validated["note"] == "memo"


def test_validate_cache_record_omits_blank_note() -> None:
    validated = validate_cache_record(_base_record(note="   "), now=NOW)
    assert "note" not in validated


def test_validate_cache_record_raises_cache_validation_error_on_bad_input() -> None:
    with pytest.raises(CacheValidationError):
        validate_cache_record(_base_record(used_amount=-1), now=NOW)


def test_write_cache_atomic_leaves_no_temp_files_behind(tmp_path: Path) -> None:
    cache_path = tmp_path / "nested" / "claude-duet-credit.json"
    write_cache_atomic(SAMPLE_RECORD, cache_path)
    write_cache_atomic(_base_record(used_amount=1.0), cache_path)
    assert [p.name for p in cache_path.parent.iterdir()] == ["claude-duet-credit.json"]
    assert json.loads(cache_path.read_text(encoding="utf-8"))["used_amount"] == 1.0


def test_resolve_cache_path_uses_localappdata_and_dedicated_file_name(tmp_path: Path) -> None:
    path = resolve_cache_path({"LOCALAPPDATA": str(tmp_path)})
    assert path == tmp_path / "Cloud-LLM-LimitChecker" / "claude-duet-credit.json"


def test_resolve_cache_path_never_points_inside_repo_or_claude_settings(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    path = resolve_cache_path({"LOCALAPPDATA": str(tmp_path)})
    assert repo_root not in path.parents
    assert ".claude" not in path.parts


def test_cache_file_is_separate_from_other_claude_caches(tmp_path: Path) -> None:
    from app import claude_desktop_cloud_usage_cache

    env = {"LOCALAPPDATA": str(tmp_path)}
    assert resolve_cache_path(env) != claude_desktop_cloud_usage_cache.resolve_cache_path(env)
    assert resolve_cache_path(env).name not in {"claude-code-usage.json", "claude-desktop-cloud-usage.json"}


# ---------------------------------------------------------------------------
# GET /api/claude-duet-credit
# ---------------------------------------------------------------------------


def test_get_endpoint_not_entered_returns_available_false(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _use_cache(monkeypatch, tmp_path / "claude-duet-credit.json")
    with TestClient(app) as client:
        response = client.get("/api/claude-duet-credit")
    assert response.status_code == 200
    body = response.json()
    assert body["available"] is False
    assert body["status"] == "not_observed"
    assert body["used_amount"] is None


def test_get_endpoint_returns_saved_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache_path = tmp_path / "claude-duet-credit.json"
    write_cache_atomic(_base_record(note="weekly check"), cache_path)
    _use_cache(monkeypatch, cache_path)
    with TestClient(app) as client:
        body = client.get("/api/claude-duet-credit").json()
    assert body["available"] is True
    assert body["used_amount"] == 12.34
    assert body["currency"] == "USD"
    assert body["expires_on"] == FUTURE_EXPIRY
    assert body["note"] == "weekly check"
    assert body["stale"] is False
    assert body["expired"] is False


def test_get_endpoint_reports_expired(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache_path = tmp_path / "claude-duet-credit.json"
    write_cache_atomic(_base_record(expires_on=PAST_EXPIRY), cache_path)
    _use_cache(monkeypatch, cache_path)
    with TestClient(app) as client:
        body = client.get("/api/claude-duet-credit").json()
    assert body["available"] is True
    assert body["expired"] is True


@pytest.mark.parametrize("label,record", MALFORMED_CACHE_CASES, ids=MALFORMED_CACHE_IDS)
def test_get_endpoint_never_500s_on_malformed_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, label: str, record: object
) -> None:
    cache_path = tmp_path / f"cache-{label}.json"
    cache_path.write_text(json.dumps(record), encoding="utf-8")
    _use_cache(monkeypatch, cache_path)
    with TestClient(app) as client:
        response = client.get("/api/claude-duet-credit")
    assert response.status_code == 200, label
    assert response.json()["status"] == "invalid_cache", label


def test_get_endpoint_never_leaks_unknown_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret_marker = "duet-cookie-SHOULD-NEVER-LEAK"
    cache_path = tmp_path / "claude-duet-credit.json"
    cache_path.write_text(json.dumps(_base_record(session_cookie=secret_marker)), encoding="utf-8")
    _use_cache(monkeypatch, cache_path)
    with TestClient(app) as client:
        response = client.get("/api/claude-duet-credit")
    assert response.status_code == 200
    assert secret_marker not in response.text


def test_get_endpoint_never_runs_subprocess(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(*args, **kwargs):
        raise AssertionError("GET /api/claude-duet-credit must never invoke a subprocess")

    monkeypatch.setattr(subprocess, "run", explode)
    monkeypatch.setattr(subprocess, "Popen", explode)
    _use_cache(monkeypatch, tmp_path / "claude-duet-credit.json")
    with TestClient(app) as client:
        assert client.get("/api/claude-duet-credit").status_code == 200


# ---------------------------------------------------------------------------
# PUT /api/claude-duet-credit
# ---------------------------------------------------------------------------

VALID_PAYLOAD = {"used_amount": 12.34, "currency": "USD", "expires_on": FUTURE_EXPIRY}


def _put(client: TestClient, payload: dict):
    return client.put("/api/claude-duet-credit", json=payload)


def test_put_saves_and_returns_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache_path = tmp_path / "claude-duet-credit.json"
    _use_cache(monkeypatch, cache_path)
    with TestClient(app) as client:
        response = _put(client, VALID_PAYLOAD)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["available"] is True
    assert body["source"] == "claude_duet_manual"
    assert body["used_amount"] == 12.34
    assert body["currency"] == "USD"
    assert body["expires_on"] == FUTURE_EXPIRY
    assert body["observed_at"] == NOW.isoformat()

    stored = json.loads(cache_path.read_text(encoding="utf-8"))
    assert stored == {
        "schema_version": 1,
        "source": "claude_duet_manual",
        "observed_at": NOW.isoformat(),
        "used_amount": 12.34,
        "currency": "USD",
        "expires_on": FUTURE_EXPIRY,
    }


def test_put_then_get_round_trips(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _use_cache(monkeypatch, tmp_path / "claude-duet-credit.json")
    with TestClient(app) as client:
        assert _put(client, {**VALID_PAYLOAD, "note": "Duet 画面で確認"}).status_code == 200
        body = client.get("/api/claude-duet-credit").json()
    assert body["available"] is True
    assert body["used_amount"] == 12.34
    assert body["note"] == "Duet 画面で確認"


def test_put_without_currency_defaults_to_usd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _use_cache(monkeypatch, tmp_path / "claude-duet-credit.json")
    with TestClient(app) as client:
        response = _put(client, {"used_amount": 5, "expires_on": FUTURE_EXPIRY})
    assert response.status_code == 200, response.text
    assert response.json()["currency"] == "USD"


def test_put_accepts_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _use_cache(monkeypatch, tmp_path / "claude-duet-credit.json")
    with TestClient(app) as client:
        response = _put(client, {**VALID_PAYLOAD, "used_amount": 0})
    assert response.status_code == 200, response.text
    assert response.json()["used_amount"] == 0.0


def test_put_sets_observed_at_from_server_clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _use_cache(monkeypatch, tmp_path / "claude-duet-credit.json")
    with TestClient(app) as client:
        response = _put(client, VALID_PAYLOAD)
    assert response.json()["observed_at"] == NOW.isoformat()


def test_put_past_expiry_is_saved_and_reported_expired(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _use_cache(monkeypatch, tmp_path / "claude-duet-credit.json")
    with TestClient(app) as client:
        response = _put(client, {**VALID_PAYLOAD, "expires_on": PAST_EXPIRY})
    assert response.status_code == 200, response.text
    assert response.json()["expired"] is True


INVALID_PAYLOAD_CASES = [
    ("used_amount_negative", {**VALID_PAYLOAD, "used_amount": -1}),
    ("used_amount_string", {**VALID_PAYLOAD, "used_amount": "12.34"}),
    ("used_amount_bool", {**VALID_PAYLOAD, "used_amount": True}),
    ("used_amount_null", {**VALID_PAYLOAD, "used_amount": None}),
    ("used_amount_missing", {"currency": "USD", "expires_on": FUTURE_EXPIRY}),
    ("currency_jpy", {**VALID_PAYLOAD, "currency": "JPY"}),
    ("expires_on_missing", {"used_amount": 1, "currency": "USD"}),
    ("expires_on_slashes", {**VALID_PAYLOAD, "expires_on": "2026/02/28"}),
    ("expires_on_compact", {**VALID_PAYLOAD, "expires_on": "20260228"}),
    ("expires_on_datetime", {**VALID_PAYLOAD, "expires_on": "2026-02-28T00:00:00"}),
    ("expires_on_nonexistent_day", {**VALID_PAYLOAD, "expires_on": "2026-02-30"}),
    ("expires_on_number", {**VALID_PAYLOAD, "expires_on": 20260228}),
    ("note_too_long", {**VALID_PAYLOAD, "note": "a" * (NOTE_MAX_LENGTH + 1)}),
    ("note_control_char", {**VALID_PAYLOAD, "note": "line1\nline2"}),
    ("unknown_field", {**VALID_PAYLOAD, "unexpected": 1}),
    ("client_source", {**VALID_PAYLOAD, "source": "claude_duet_manual"}),
    ("client_observed_at", {**VALID_PAYLOAD, "observed_at": NOW.isoformat()}),
    ("client_schema_version", {**VALID_PAYLOAD, "schema_version": 1}),
]
INVALID_PAYLOAD_IDS = [label for label, _ in INVALID_PAYLOAD_CASES]


@pytest.mark.parametrize("label,payload", INVALID_PAYLOAD_CASES, ids=INVALID_PAYLOAD_IDS)
def test_put_rejects_invalid_input_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, label: str, payload: dict
) -> None:
    cache_path = tmp_path / "claude-duet-credit.json"
    _use_cache(monkeypatch, cache_path)
    with TestClient(app) as client:
        response = _put(client, payload)
    assert response.status_code == 422, label
    assert not cache_path.exists(), label


@pytest.mark.parametrize("raw_number", ["NaN", "Infinity", "-Infinity"])
def test_put_rejects_non_finite_used_amount(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw_number: str) -> None:
    cache_path = tmp_path / "claude-duet-credit.json"
    _use_cache(monkeypatch, cache_path)
    body = f'{{"used_amount": {raw_number}, "currency": "USD", "expires_on": "{FUTURE_EXPIRY}"}}'
    with TestClient(app) as client:
        response = client.put("/api/claude-duet-credit", content=body, headers={"Content-Type": "application/json"})
    assert response.status_code == 422
    assert not cache_path.exists()


def test_put_rejected_input_does_not_overwrite_existing_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_path = tmp_path / "claude-duet-credit.json"
    write_cache_atomic(SAMPLE_RECORD, cache_path)
    before = cache_path.read_text(encoding="utf-8")
    _use_cache(monkeypatch, cache_path)
    with TestClient(app) as client:
        assert _put(client, {**VALID_PAYLOAD, "used_amount": -5}).status_code == 422
    assert cache_path.read_text(encoding="utf-8") == before


def test_put_error_response_never_echoes_token_like_value(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret_marker = "sk-ant-DUET-TOKEN-SHOULD-NEVER-ECHO"
    _use_cache(monkeypatch, tmp_path / "claude-duet-credit.json")
    with TestClient(app) as client:
        response = _put(client, {**VALID_PAYLOAD, "token": secret_marker})
        note_response = _put(client, {**VALID_PAYLOAD, "note": secret_marker + "\n"})
    assert response.status_code == 422
    assert secret_marker not in response.text
    assert note_response.status_code == 422
    assert secret_marker not in note_response.text


def test_put_never_runs_subprocess(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(*args, **kwargs):
        raise AssertionError("PUT /api/claude-duet-credit must never invoke a subprocess")

    monkeypatch.setattr(subprocess, "run", explode)
    monkeypatch.setattr(subprocess, "Popen", explode)
    _use_cache(monkeypatch, tmp_path / "claude-duet-credit.json")
    with TestClient(app) as client:
        assert _put(client, VALID_PAYLOAD).status_code == 200


def test_put_does_not_touch_five_hour_or_weekly_caches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    duet_path = tmp_path / "claude-duet-credit.json"
    desktop_cloud_path = tmp_path / "claude-desktop-cloud-usage.json"
    cli_path = tmp_path / "claude-code-usage.json"
    _use_cache(monkeypatch, duet_path)
    monkeypatch.setattr(
        "app.claude_desktop_cloud_usage_cache.resolve_cache_path", lambda env=None: desktop_cloud_path
    )
    monkeypatch.setattr("app.claude_code_usage_cache.resolve_cache_path", lambda env=None: cli_path)

    with TestClient(app) as client:
        assert _put(client, VALID_PAYLOAD).status_code == 200
        manual = client.get("/api/claude-code-usage/manual").json()
        auto = client.get("/api/claude-code-usage").json()

    assert duet_path.exists()
    assert not desktop_cloud_path.exists()
    assert not cli_path.exists()
    assert manual["available"] is False
    assert auto["available"] is False
    assert "used_amount" not in manual
    assert "used_amount" not in auto
