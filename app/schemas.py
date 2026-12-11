import math
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app import claude_duet_credit_cache


class ServiceCreate(BaseModel):
    name: str
    provider: str
    plan_name: str = "manual"
    account_type: str = "web_subscription"


class ServiceRead(ServiceCreate):
    id: int
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class LimitCreate(BaseModel):
    service_id: int
    model_name: str
    limit_type: str
    max_value: float | None = None
    unit: str
    reset_interval_type: str = "manual"
    reset_interval_value: int = 1
    next_reset_at: datetime | None = None
    warning_threshold: float = 70.0
    critical_threshold: float = 85.0
    source_type: str = "manual"


class LimitRead(LimitCreate):
    id: int
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class LimitUpdate(BaseModel):
    model_name: str
    max_value: float | None = None
    unit: str
    reset_interval_type: Literal["hours", "days", "weeks", "months", "manual"] = "manual"
    reset_interval_value: int = 1
    next_reset_at: datetime | None = None

    @model_validator(mode="after")
    def validate_limit_update(self) -> "LimitUpdate":
        if not self.model_name.strip():
            raise ValueError("model_name must not be empty")
        if not self.unit.strip():
            raise ValueError("unit must not be empty")
        if self.max_value is not None and self.max_value < 0:
            raise ValueError("max_value must not be negative")
        if self.reset_interval_value < 1:
            raise ValueError("reset_interval_value must be at least 1")
        return self


class UsageCreate(BaseModel):
    used_value: float
    mode: Literal["add", "adjust", "set"] = "add"
    source_type: str = "manual"
    note: str | None = None
    recorded_at: datetime | None = None

    @model_validator(mode="after")
    def validate_usage_mode(self) -> "UsageCreate":
        if self.mode == "add" and self.used_value <= 0:
            raise ValueError("mode 'add' requires used_value > 0")
        if self.mode == "adjust":
            if self.used_value == 0:
                raise ValueError("mode 'adjust' requires non-zero used_value")
            if not self.note or not self.note.strip():
                raise ValueError("mode 'adjust' requires note")
        return self


class UsageRead(BaseModel):
    id: int
    limit_id: int
    used_value: float
    recorded_at: datetime
    source_type: str
    note: str | None

    model_config = {"from_attributes": True}


class UsageRecordWithLimit(BaseModel):
    usage_record_id: int
    limit_id: int
    service_name: str
    provider: str
    plan_name: str
    account_type: str
    model_name: str
    limit_type: str
    used_value: float
    unit: str
    source_type: str
    note: str | None
    recorded_at: datetime


class DashboardLimit(BaseModel):
    limit_id: int
    service_id: int
    service_name: str
    provider: str
    plan_name: str
    account_type: str
    model_name: str
    limit_type: str
    max_value: float | None
    used_value: float
    remaining_value: float | None
    usage_percent: float | None
    unit: str
    next_reset_at: datetime | None
    source_type: str
    status: str
    last_updated_at: datetime | None


class AlertRead(BaseModel):
    limit_id: int
    alert_level: str
    message: str
    usage_percent: float | None
    next_reset_at: datetime | None


class ClaudeCodeUsageWindow(BaseModel):
    used_percentage: float
    remaining_percentage: float
    resets_at: str


class ClaudeCodeUsageSnapshot(BaseModel):
    available: bool
    stale: bool
    status: str
    observed_at: str | None
    source: str | None
    five_hour: ClaudeCodeUsageWindow | None
    seven_day: ClaudeCodeUsageWindow | None
    error_message: str | None


class ClaudeDesktopCloudUsageWindowInput(BaseModel):
    # extra="forbid" rejects any field beyond the two documented here (in
    # particular `used_percentage`, which the server always derives itself
    # and must never accept from the client) instead of silently ignoring it.
    model_config = ConfigDict(extra="forbid")

    remaining_percentage: float
    resets_at: datetime

    @field_validator("remaining_percentage", mode="before")
    @classmethod
    def reject_non_numeric_remaining_percentage(cls, value: object) -> object:
        # Deliberately stricter than Pydantic's default lax-float coercion,
        # which would otherwise accept numeric strings like "42" or "42.0" —
        # this field only ever accepts an actual int/float, matching the
        # manual-entry-only contract documented for this endpoint.
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("remaining_percentage must be an int or float (not bool, str, null, list, or dict)")
        return value

    @model_validator(mode="after")
    def validate_window_input(self) -> "ClaudeDesktopCloudUsageWindowInput":
        if not (0 <= self.remaining_percentage <= 100):
            raise ValueError("remaining_percentage must be between 0 and 100")
        if self.resets_at.tzinfo is None or self.resets_at.tzinfo.utcoffset(self.resets_at) is None:
            raise ValueError("resets_at must be timezone-aware")
        return self


class ClaudeDesktopCloudUsageInput(BaseModel):
    # extra="forbid" rejects any unexpected top-level field (e.g. `source`,
    # `observed_at`, or an arbitrary field like `token`) instead of silently
    # ignoring it — both windows are always server-normalized, never passed
    # through from client input.
    model_config = ConfigDict(extra="forbid")

    five_hour: ClaudeDesktopCloudUsageWindowInput | None = None
    seven_day: ClaudeDesktopCloudUsageWindowInput | None = None

    @model_validator(mode="after")
    def validate_both_windows_required(self) -> "ClaudeDesktopCloudUsageInput":
        # Unlike Codex's manual fallback (where auto always wins over manual whenever
        # both are available, so a partial manual snapshot never hides auto data),
        # Claude's display picks whichever snapshot has the newer observed_at as a
        # whole unit (see resolveClaudeCodeUsageDisplay in static/compact.js) and
        # never mixes windows across auto/manual. A partial manual snapshot that's
        # newer than a complete auto snapshot would therefore silently hide a
        # window the user could previously see. Requiring both windows here keeps
        # every manual snapshot self-contained, matching Claude Desktop's own usage
        # panel which always shows both the 5-hour and 7-day windows together.
        if self.five_hour is None or self.seven_day is None:
            raise ValueError("both five_hour and seven_day are required")
        return self


class ClaudeDuetCreditSnapshot(BaseModel):
    available: bool
    stale: bool
    expired: bool
    status: str
    observed_at: str | None
    source: str | None
    used_amount: float | None
    currency: str | None
    expires_on: str | None
    note: str | None
    error_message: str | None


class ClaudeDuetCreditInput(BaseModel):
    # extra="forbid" rejects any field outside this allowlist (e.g. `source`,
    # `observed_at`, or an arbitrary field like `token`) instead of silently
    # ignoring it: `schema_version`, `source` and `observed_at` are always set
    # by the server, never taken from client input.
    model_config = ConfigDict(extra="forbid")

    used_amount: float
    currency: Literal["USD"] = "USD"
    expires_on: str
    note: str | None = None

    @field_validator("used_amount", mode="before")
    @classmethod
    def reject_non_numeric_used_amount(cls, value: object) -> object:
        # Stricter than Pydantic's lax float coercion, which would accept "12.5".
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("used_amount must be an int or float (not bool, str, null, list, or dict)")
        return value

    @field_validator("used_amount")
    @classmethod
    def validate_used_amount(cls, value: float) -> float:
        if not math.isfinite(value) or value < 0:
            raise ValueError("used_amount must be a finite number of 0 or more")
        return value

    @field_validator("expires_on")
    @classmethod
    def validate_expires_on(cls, value: str) -> str:
        if claude_duet_credit_cache.parse_expires_on(value) is None:
            raise ValueError("expires_on must be a YYYY-MM-DD date")
        return value

    @field_validator("note")
    @classmethod
    def validate_note(cls, value: str | None) -> str | None:
        try:
            return claude_duet_credit_cache.validate_note(value)
        except claude_duet_credit_cache.CacheValidationError as exc:
            raise ValueError("note must be a single line of 200 characters or fewer") from exc


class CodexUsageWindow(BaseModel):
    used_percentage: float
    remaining_percentage: float
    resets_at: str


class CodexUsageSnapshot(BaseModel):
    available: bool
    stale: bool
    status: str
    observed_at: str | None
    source: str | None
    five_hour: CodexUsageWindow | None
    weekly: CodexUsageWindow | None
    error_message: str | None


class CodexUsageWindowInput(BaseModel):
    # extra="forbid" rejects any field beyond the two documented here (in
    # particular `used_percentage`, which the server always derives itself
    # and must never accept from the client) instead of silently ignoring it.
    model_config = ConfigDict(extra="forbid")

    remaining_percentage: float
    resets_at: datetime

    @field_validator("remaining_percentage", mode="before")
    @classmethod
    def reject_non_numeric_remaining_percentage(cls, value: object) -> object:
        # Deliberately stricter than Pydantic's default lax-float coercion,
        # which would otherwise accept numeric strings like "42" or "42.0" —
        # this field only ever accepts an actual int/float, matching the
        # manual-entry-only contract documented for this endpoint.
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("remaining_percentage must be an int or float (not bool, str, null, list, or dict)")
        return value

    @model_validator(mode="after")
    def validate_window_input(self) -> "CodexUsageWindowInput":
        if not (0 <= self.remaining_percentage <= 100):
            raise ValueError("remaining_percentage must be between 0 and 100")
        if self.resets_at.tzinfo is None or self.resets_at.tzinfo.utcoffset(self.resets_at) is None:
            raise ValueError("resets_at must be timezone-aware")
        return self


class CodexUsageInput(BaseModel):
    # extra="forbid" rejects any unexpected top-level field (e.g. `source`,
    # `observed_at`, or an arbitrary field like `token`) instead of silently
    # ignoring it — both windows are always server-normalized, never passed
    # through from client input.
    model_config = ConfigDict(extra="forbid")

    five_hour: CodexUsageWindowInput | None = None
    weekly: CodexUsageWindowInput | None = None

    @model_validator(mode="after")
    def validate_at_least_one_window(self) -> "CodexUsageInput":
        if self.five_hour is None and self.weekly is None:
            raise ValueError("at least one of five_hour or weekly is required")
        return self


class CodexRateLimitsWindow(BaseModel):
    used_percentage: float
    remaining_percentage: float
    resets_at: str
    window_duration_minutes: int


class CodexRateLimitsSnapshot(BaseModel):
    fetched: bool
    available: bool
    stale: bool
    status: str
    observed_at: str | None
    source: str | None
    five_hour: CodexRateLimitsWindow | None
    weekly: CodexRateLimitsWindow | None
    error_type: str | None
    user_message: str | None
    refresh_in_progress: bool
    cooldown_remaining_seconds: int
    fallback_available: bool
    fallback_source: str | None
    auto_refresh_enabled: bool
    auto_refresh_interval_seconds: int
    auto_refresh_running: bool
    next_auto_refresh_at: str | None
    last_auto_refresh_attempt_at: str | None
    last_auto_refresh_success_at: str | None
    last_auto_refresh_error_type: str | None


class CollectorImportOutcomeRead(BaseModel):
    reason: str
    vendor: str
    model_name: str
    limit_type: str
    metric_kind: str | None = None
    detail: str | None = None

    model_config = {"from_attributes": True}


class CollectorRunRead(BaseModel):
    id: int
    vendor: str
    dry_run: bool
    status: str
    started_at: datetime
    finished_at: datetime | None
    records_found: int
    records_saved: int
    error_message: str | None
    created_at: datetime
    # Per-record import decisions for this run. Not persisted anywhere (only
    # the aggregate records_found/records_saved counts above are stored on
    # CollectorRun) — populated only on the direct POST /api/collect/{vendor}
    # response; always null when read back later via GET /api/collector-runs.
    outcomes: list[CollectorImportOutcomeRead] | None = None

    model_config = {"from_attributes": True}


def _normalize_naive_utc(value: object) -> object:
    # SQLite (used in dev/tests; see `app.database.DATABASE_URL`'s default)
    # has no native timezone-aware storage type -- even a column declared
    # `DateTime(timezone=True)` silently round-trips a tz-aware value as
    # naive on that backend. Every datetime these two models ever store is
    # UTC (written exclusively by GitHubGraphQLDiagnosticsController, whose
    # clock defaults to `timezone.utc`), so a naive value read back is
    # unambiguous: re-attach UTC rather than let it serialize as an
    # offset-less string, which downstream JS `Date` parsing would silently
    # treat as browser-local time instead of UTC (mirrors
    # app.github_graphql_diagnostics_controller._normalize_utc).
    if isinstance(value, datetime) and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


class GitHubDiagnosticSessionRead(BaseModel):
    id: int
    actor_type: str
    label: str
    repository: str | None
    pr_number: int | None
    started_at: datetime
    ended_at: datetime | None
    github_login: str | None
    github_user_id: int | None
    reset_at_start: datetime | None
    graphql_used_start: int | None
    graphql_used_end: int | None
    graphql_delta_total: int | None
    attribution_status: str
    status: str
    stop_reason: str | None

    model_config = {"from_attributes": True}

    @field_validator("started_at", "ended_at", "reset_at_start", mode="before")
    @classmethod
    def normalize_naive_utc(cls, value: object) -> object:
        return _normalize_naive_utc(value)


class GitHubRateSampleRead(BaseModel):
    id: int
    collected_at: datetime
    core_used: int | None
    graphql_used: int | None
    search_used: int | None
    graphql_limit: int | None
    graphql_remaining: int | None
    graphql_reset_at: datetime | None
    graphql_delta: int | None
    fetch_status: str
    attribution_status: str
    trigger_session_id: int | None

    model_config = {"from_attributes": True}

    @field_validator("collected_at", "graphql_reset_at", mode="before")
    @classmethod
    def normalize_naive_utc(cls, value: object) -> object:
        return _normalize_naive_utc(value)


class GitHubGraphQLDiagnosticsStatus(BaseModel):
    enabled: bool
    sampler_running: bool
    sample_seconds: int
    max_minutes: int
    active_sessions: list[GitHubDiagnosticSessionRead]
    last_sample: GitHubRateSampleRead | None


class GitHubGraphQLDiagnosticsStartRequest(BaseModel):
    actor_type: str = Field(min_length=1, max_length=60)
    label: str = Field(min_length=1, max_length=200)
    repository: str | None = None
    pr_number: int | None = None


class CollectorPreflightStatusRead(BaseModel):
    vendor: str
    configured: bool
    configuration_complete: bool
    auth_mode: str
    live_validation_required: bool
    # Kept for response-shape backward compatibility; always false — see
    # app/collectors/preflight.py's module docstring for why a network-free
    # check can never honestly report true.
    production_ready: bool
    missing_requirements: list[str]
    notes: list[str]

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# Generic Usage Allowance read model
#
# Provider-agnostic view over the per-provider snapshots above. The unit is an
# allowance bucket and its windows, never a model name, so a new model or a
# renamed plan cannot invalidate the contract. See app/usage_allowance.py.
# ---------------------------------------------------------------------------


def _reject_bool(value: object) -> object:
    """Reject bool before pydantic coerces it.

    `bool` is a subclass of `int`, so `True` would otherwise silently become
    `1.0` percent or a 1-minute window.
    """
    if isinstance(value, bool):
        raise ValueError("must not be a boolean")
    return value


class UsageAllowanceWindow(BaseModel):
    """One rolling allowance window inside a bucket.

    Only `used_percent` is required. A source may legitimately report a
    used percentage without a window duration or without a reset time, and
    dropping such a window would silently discard information the source
    did provide — so both are nullable here. Percentages are plain numbers,
    not any one vendor's integer width: a vendor-specific wire type must not
    leak into the generic contract.
    """

    source_slot: str | None = None
    window_duration_minutes: int | None = None
    used_percent: float
    remaining_percent: float | None = None
    resets_at: str | None = None

    model_config = ConfigDict(extra="forbid")

    @field_validator("window_duration_minutes", "used_percent", "remaining_percent", mode="before")
    @classmethod
    def _no_booleans(cls, value: object) -> object:
        return _reject_bool(value)

    @field_validator("used_percent", "remaining_percent")
    @classmethod
    def _finite_percentage_in_range(cls, value: float | None) -> float | None:
        if value is None:
            return value
        if not math.isfinite(value):
            raise ValueError("percentage must be a finite number")
        if not 0.0 <= value <= 100.0:
            raise ValueError("percentage must be between 0 and 100")
        return value


class UsageAllowanceBucket(BaseModel):
    """One allowance bucket for one product surface of one provider.

    `provider`, `product_surface`, `plan_type`, `rate_limit_reached_type` and
    `source_kind` are open strings with a known display mapping, never closed
    enums: a new surface or a new plan must be representable without a schema
    change. `rate_limit_reached_type` stays bucket-level — the sources that
    carry it say which bucket was reached, never which window, so it is never
    lowered onto a window as a `reached` flag.

    Fields a source does not carry are null. They are never estimated, and
    never filled from another source or an older observation.

    No field or combination of fields is a unique key. Two buckets may share
    the same `(provider, product_surface)` — the same surface observed by a
    different source, for example an auto-fetched and a manually entered
    reading of one allowance — and they may disagree. A consumer must not key
    off this shape; a stable identity needs source-provided bucket ids, which
    arrive with the persistence work, not here.
    """

    provider: str
    product_surface: str
    limit_id: str | None = None
    limit_id_origin: str | None = None
    display_name: str | None = None
    plan_type: str | None = None
    rate_limit_reached_type: str | None = None
    # Reuses the existing cache vocabulary: ok | stale | not_observed | invalid_cache.
    status: str
    source_kind: str
    provenance: str | None = None
    observed_at: str | None = None
    windows: list[UsageAllowanceWindow] = Field(default_factory=list)

    model_config = ConfigDict(extra="forbid")


class UnavailableUsageAllowance(BaseModel):
    """A source that exists but currently has nothing to show.

    Unavailability is its own axis, not a `source_kind` value: the source
    kind is still known here, only the data is missing. Listing it
    explicitly keeps "no data" visible instead of letting a surface quietly
    disappear from the response.
    """

    provider: str
    product_surface: str
    status: str
    source_kind: str | None = None

    model_config = ConfigDict(extra="forbid")


class UsageAllowanceResponse(BaseModel):
    """Every allowance bucket currently readable, plus the sources that
    currently have nothing to show."""

    # `extra="forbid"` on this and every model above is load-bearing: it turns
    # an accidental passthrough of a raw source field into a hard failure
    # rather than a silent data leak onto a public surface.

    #: When this projection ran — distinct from each bucket's `observed_at`.
    generated_at: str
    allowances: list[UsageAllowanceBucket] = Field(default_factory=list)
    unavailable: list[UnavailableUsageAllowance] = Field(default_factory=list)

    model_config = ConfigDict(extra="forbid")
