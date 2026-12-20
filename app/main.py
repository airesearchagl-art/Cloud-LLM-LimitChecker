import os
import asyncio
import base64
import secrets
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from sqlalchemy.orm import Session

from app import crud, models, schemas
from app.calculations import alert_items, limit_to_dashboard
from app.claude_code_usage_cache import load_snapshot as load_claude_code_usage_snapshot
from app import claude_desktop_cloud_usage_cache
from app import claude_duet_credit_cache
from app import codex_usage_cache
from app import codex_rate_limits_cache
from app.codex_rate_limits_adapter import fetch_codex_rate_limits
from app.codex_rate_limits_state import (
    CodexRateLimitsController,
    CodexRateLimitsRefreshCooldownError,
    CodexRateLimitsRefreshInProgressError,
)
from app.codex_rate_limits_scheduler import CodexRateLimitsScheduler
from app.usage_snapshots import UsageSnapshotRecorder, list_snapshots
from app.collectors.importer import (
    CollectorImportError,
    ImportOutcome,
    import_normalized_records_detailed,
    plan_normalized_records,
)
from app.collectors.preflight import all_vendor_preflight_statuses
from app.collectors.claude_collector import (
    ClaudeCollectorConfigError,
    ClaudeManagementAPIError,
    ClaudeManagementNetworkError,
    ClaudeUsageCostCollector,
)
from app.collectors.gemini_collector import (
    GeminiCollectorConfigError,
    GeminiManagementAPIError,
    GeminiManagementNetworkError,
    GeminiUsageCostCollector,
)
from app.collectors.openai_collector import (
    OpenAICollectorConfigError,
    OpenAIManagementAPIError,
    OpenAIManagementNetworkError,
    OpenAIUsageCostCollector,
)
from app.database import Base, SessionLocal, engine, get_db
from app.exporter import export_json, export_limits_csv, export_usage_records_csv
from app.github_actions_billing_cli import fetch_github_actions_billing
from app.github_actions_billing_state import (
    GitHubActionsBillingController,
    GitHubActionsBillingRefreshCooldownError,
    GitHubActionsBillingRefreshInProgressError,
)
from app.github_graphql_diagnostics_controller import (
    GitHubGraphQLDiagnosticsAccountContextChangedError,
    GitHubGraphQLDiagnosticsController,
    GitHubGraphQLDiagnosticsDisabledError,
    GitHubGraphQLDiagnosticsIdentityFetchError,
    GitHubGraphQLDiagnosticsSessionNotFoundError,
)
from app.github_graphql_diagnostics_export import (
    export_github_graphql_samples_csv,
    export_github_graphql_sessions_csv,
)
from app.github_rate_limit_cli import fetch_github_rate_limit
from app.github_rate_limit_state import (
    GitHubRateLimitController,
    GitHubRateLimitRefreshCooldownError,
    GitHubRateLimitRefreshInProgressError,
)
from app.seed import seed_from_yaml
from app.time_utils import app_tz
from app.usage_allowance import build_usage_allowance_payload, sanitized_unavailable_snapshot
from app.safety import (
    CollectorDailyLimitExceededError,
    UnknownCollectorVendorError,
    assert_collector_daily_limit_not_exceeded,
    collector_dry_run_default,
    collector_enabled,
    normalize_collector_vendor,
    vendor_collectors_enabled,
)


#: Static assets, resolved from this file rather than the process working
#: directory. The dashboard has to load identically whether the app is run
#: with `uvicorn app.main:app` from the repository root or from a packaged
#: desktop executable, where the working directory is wherever the user
#: launched it. One code path and no packaging-specific branch here: a
#: packaged build preserves this same relative layout (the bundled `static/`
#: sits one level above this module), so the expression holds in both.
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

#: Identity of this application, for a desktop shell deciding whether an
#: already-listening port belongs to this app or to something else entirely.
#: Deliberately content-free: no version, no path, no account, no credential.
DESKTOP_APP_NAME = "Cloud-LLM-LimitChecker"
DESKTOP_PROTOCOL_VERSION = 1

#: Endpoints a desktop shell must be able to reach before a window exists.
#: Same narrow exemption as the health check: both are constant, read-only
#: and carry nothing about the account or the machine.
_DESKTOP_PREFLIGHT_PATHS = ("/api/health", "/api/desktop/identity")


def is_seed_api_enabled() -> bool:
    return os.getenv("ENABLE_SEED_API", "false").strip().lower() == "true"


def is_basic_auth_enabled() -> bool:
    return os.getenv("ENABLE_BASIC_AUTH", "false").strip().lower() == "true"


def basic_auth_credentials() -> tuple[str, str]:
    return os.getenv("BASIC_AUTH_USERNAME", ""), os.getenv("BASIC_AUTH_PASSWORD", "")


def unauthorized_response(detail: str = "authentication required", status_code: int = 401) -> JSONResponse:
    headers = {"WWW-Authenticate": 'Basic realm="Cloud LLM Limit Checker"'} if status_code == 401 else {}
    return JSONResponse({"detail": detail}, status_code=status_code, headers=headers)


def is_authorized_basic_header(header_value: str | None) -> bool:
    username, password = basic_auth_credentials()
    if not username or not password:
        return False
    if not header_value or not header_value.startswith("Basic "):
        return False
    try:
        decoded = base64.b64decode(header_value.removeprefix("Basic ").strip()).decode("utf-8")
    except Exception:
        return False
    supplied_username, separator, supplied_password = decoded.partition(":")
    if separator != ":":
        return False
    return secrets.compare_digest(supplied_username, username) and secrets.compare_digest(supplied_password, password)


class OptionalBasicAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if request.url.path in _DESKTOP_PREFLIGHT_PATHS:
            return await call_next(request)
        if not is_basic_auth_enabled():
            return await call_next(request)
        username, password = basic_auth_credentials()
        if not username or not password:
            return unauthorized_response("basic auth is enabled but credentials are not configured", status_code=503)
        if not is_authorized_basic_header(request.headers.get("Authorization")):
            return unauthorized_response()
        return await call_next(request)


@asynccontextmanager
async def lifespan(app_instance: FastAPI) -> AsyncIterator[None]:
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        seed_from_yaml(db)
    # Captured on the real running event loop so the reset-aware auto-refresh
    # timer (scheduled from a sync, threadpool-executed endpoint) can be
    # registered via `call_soon_threadsafe` onto the loop that's actually
    # running — not a throwaway loop implicitly created on a worker thread.
    app_instance.state.event_loop = asyncio.get_running_loop()
    # Strong references to in-flight auto-refresh Tasks, so they are not
    # garbage-collected mid-execution (a well-known asyncio.create_task
    # pitfall). Discarded automatically once each task finishes.
    app_instance.state.auto_refresh_tasks = set()
    # Exactly one periodic Codex rate limit refresh task per process, started
    # only here (never at module import time) and always cancelled + awaited
    # on shutdown — so re-entering this lifespan (as TestClient does per
    # `with` block) never leaves a task running or accumulates a second one.
    # `start()` lives inside the `try` (not before it) so that even if it
    # were ever to raise, `finally` still runs `stop()` — which is itself a
    # no-op when no task was actually created. Exactly one `yield` below;
    # this function must never yield a second time.
    scheduler = app_instance.state.codex_rate_limits_scheduler
    # GraphQL Diagnostics (v0.1): any session left ACTIVE by a prior process
    # that didn't shut down cleanly is reconciled to ABORTED here — see
    # GitHubGraphQLDiagnosticsController.reconcile_on_startup's docstring.
    # This never starts the diagnostics sampler itself (it only starts in
    # response to a new POST .../start call after a restart).
    diagnostics_controller = app_instance.state.github_graphql_diagnostics_controller
    # Copies the Codex / Claude Code cache values into `usage_snapshots` on a
    # fixed interval (see app.usage_snapshots). Same start/stop contract as
    # the Codex scheduler above.
    snapshot_recorder = app_instance.state.usage_snapshot_recorder
    try:
        scheduler.start()
        snapshot_recorder.start()
        await diagnostics_controller.reconcile_on_startup()
        yield
    finally:
        await scheduler.stop()
        await snapshot_recorder.stop()
        await diagnostics_controller.shutdown()


app = FastAPI(title="Cloud LLM Limit Checker", version="0.1.0", lifespan=lifespan)
app.add_middleware(OptionalBasicAuthMiddleware)

# Process-local only (see GitHubRateLimitController docstring): not persisted,
# not shared across worker processes. Page load never triggers a fetch here —
# only the POST refresh endpoint below calls the CLI adapter.
app.state.github_rate_limit_controller = GitHubRateLimitController()

# Process-local only (see GitHubActionsBillingController docstring): a
# separate quota from github_rate_limit_controller above (monthly Actions
# minutes entitlement, not hourly API request quota). Page load never
# triggers a fetch here either — only the POST refresh endpoint calls `gh`.
app.state.github_actions_billing_controller = GitHubActionsBillingController()

# Process-local only (see GitHubGraphQLDiagnosticsController docstring):
# opt-in (GITHUB_GRAPHQL_DIAGNOSTICS_ENABLED, default false) diagnostic
# sampling of the same `gh api rate_limit` REST endpoint the two controllers
# above already use — never GitHub's GraphQL API itself. The periodic
# sampler only runs while at least one diagnostic session is ACTIVE; page
# load never starts it (GET /api/github-graphql-diagnostics is a pure
# DB-state read).
app.state.github_graphql_diagnostics_controller = GitHubGraphQLDiagnosticsController()

# Process-local only (see CodexRateLimitsController docstring): the actual
# rate limit data lives in the file-based cache, not here. Page load never
# starts Codex App Server — only the POST refresh endpoint below does.
app.state.codex_rate_limits_controller = CodexRateLimitsController()

# Process-local only (see CodexRateLimitsScheduler docstring): reuses the
# same controller/adapter the manual refresh endpoint uses, so a periodic
# attempt and a manual click are mutually exclusive through the same lock.
# Constructed here (env-driven enabled/interval read once, not re-read on
# each cycle) but only started/stopped inside `lifespan` above.
app.state.codex_rate_limits_scheduler = CodexRateLimitsScheduler(
    controller=app.state.codex_rate_limits_controller,
    fetch=fetch_codex_rate_limits,
)

# Process-local only (see app.usage_snapshots): reads the two local cache
# files and writes this app's own DB; never runs Codex or Claude Code itself.
# Settings are read once here, but it is only started inside `lifespan`.
app.state.usage_snapshot_recorder = UsageSnapshotRecorder()


def _current_utc_time() -> datetime:
    return datetime.now(timezone.utc)


# Codex/Claude Desktop Cloud usage and Claude Duet credit input is user-typed (never a stored secret),
# but a mistyped value pasted into the wrong field could still be something
# sensitive-looking. FastAPI/Pydantic's default 422 body echoes the raw
# offending value back in each error's `input` (and sometimes `ctx`) —
# harmless for every other endpoint in this app, but specifically avoided
# here per these endpoints' own "never echo raw input" contract. Every other
# route keeps the default behavior unchanged.
_SANITIZED_VALIDATION_ERROR_PATHS = {"/api/codex-usage", "/api/claude-code-usage/manual", "/api/claude-duet-credit"}


@app.exception_handler(RequestValidationError)
async def _validation_exception_handler(request: Request, exc: RequestValidationError):
    if request.url.path not in _SANITIZED_VALIDATION_ERROR_PATHS:
        return await request_validation_exception_handler(request, exc)
    sanitized = [{"type": error.get("type"), "loc": error.get("loc"), "msg": error.get("msg")} for error in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": sanitized})


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/desktop/identity")
def desktop_identity() -> dict[str, object]:
    """Constant identity handshake for the desktop shell.

    A port answering `/api/health` proves only that *something* is there.
    The shell attaches to an already-running instance only when this exact
    payload comes back, and refuses to open a window over a foreign service
    otherwise. The response is fixed at build time and never reflects the
    request, the environment, or any stored data.
    """
    return {"app": DESKTOP_APP_NAME, "desktop_protocol": DESKTOP_PROTOCOL_VERSION}


@app.post("/api/seed")
def run_seed(db: Session = Depends(get_db)) -> dict[str, int]:
    if not is_seed_api_enabled():
        raise HTTPException(status_code=403, detail="seed API is disabled")
    return seed_from_yaml(db)


@app.get("/api/services", response_model=list[schemas.ServiceRead])
def services(db: Session = Depends(get_db)) -> list[models.Service]:
    return crud.list_services(db)


@app.post("/api/services", response_model=schemas.ServiceRead)
def create_service(payload: schemas.ServiceCreate, db: Session = Depends(get_db)) -> models.Service:
    return crud.create_service(db, payload)


@app.get("/api/limits", response_model=list[schemas.LimitRead])
def limits(service_id: int | None = None, db: Session = Depends(get_db)) -> list[models.Limit]:
    return crud.list_limits(db, service_id)


@app.post("/api/limits", response_model=schemas.LimitRead)
def create_limit(payload: schemas.LimitCreate, db: Session = Depends(get_db)) -> models.Limit:
    if db.get(models.Service, payload.service_id) is None:
        raise HTTPException(status_code=404, detail="service not found")
    return crud.create_limit(db, payload)


@app.put("/api/limits/{limit_id}", response_model=schemas.LimitRead)
def update_limit(limit_id: int, payload: schemas.LimitUpdate, db: Session = Depends(get_db)) -> models.Limit:
    try:
        return crud.update_limit(db, limit_id, payload)
    except crud.LimitNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/limits/{limit_id}/usage", response_model=schemas.UsageRead)
def add_usage(limit_id: int, payload: schemas.UsageCreate, db: Session = Depends(get_db)) -> models.UsageRecord:
    try:
        return crud.add_usage(db, limit_id, payload)
    except crud.LimitNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except crud.UnsupportedUsageModeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except crud.InvalidUsageValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/usage-records", response_model=list[schemas.UsageRecordWithLimit])
def usage_records(limit_id: int | None = None, db: Session = Depends(get_db)) -> list[dict]:
    return crud.list_usage_records_with_limit(db, limit_id=limit_id)


@app.post("/api/collect/{vendor}", response_model=schemas.CollectorRunRead)
def run_collector(
    vendor: str,
    dry_run: bool | None = None,
    db: Session = Depends(get_db),
) -> models.CollectorRun | schemas.CollectorRunRead:
    try:
        vendor_name = normalize_collector_vendor(vendor)
    except UnknownCollectorVendorError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    dry_run_value = collector_dry_run_default() if dry_run is None else dry_run
    if not vendor_collectors_enabled():
        run = crud.create_collector_run(db, vendor_name, dry_run_value)
        crud.finish_collector_run_blocked(db, run.id, "vendor collectors are disabled")
        raise HTTPException(status_code=403, detail="vendor collectors are disabled")
    if not collector_enabled(vendor_name):
        run = crud.create_collector_run(db, vendor_name, dry_run_value)
        crud.finish_collector_run_blocked(db, run.id, f"{vendor_name} collector is disabled")
        raise HTTPException(status_code=403, detail=f"{vendor_name} collector is disabled")

    try:
        assert_collector_daily_limit_not_exceeded(db, vendor_name)
    except CollectorDailyLimitExceededError as exc:
        run = crud.create_collector_run(db, vendor_name, dry_run_value)
        crud.finish_collector_run_blocked(db, run.id, str(exc))
        raise HTTPException(status_code=429, detail=str(exc)) from exc

    run = crud.create_collector_run(db, vendor_name, dry_run_value)
    if vendor_name == "gemini":
        return run_gemini_collector(db, run, dry_run_value)
    if vendor_name == "claude":
        return run_claude_collector(db, run, dry_run_value)
    if vendor_name != "openai":
        return crud.finish_collector_run_success(db, run.id, records_found=0, records_saved=0)

    return run_openai_collector(db, run, dry_run_value)


def run_openai_collector(db: Session, run: models.CollectorRun, dry_run: bool) -> schemas.CollectorRunRead:
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not api_key:
        crud.finish_collector_run_blocked(db, run.id, "OPENAI_API_KEY is not configured")
        raise HTTPException(status_code=400, detail="OPENAI_API_KEY is not configured")
    try:
        rows = OpenAIUsageCostCollector(api_key=api_key).collect()
    except OpenAICollectorConfigError as exc:
        crud.finish_collector_run_blocked(db, run.id, str(exc))
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OpenAIManagementAPIError as exc:
        crud.finish_collector_run_failed(db, run.id, str(exc))
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except OpenAIManagementNetworkError as exc:
        crud.finish_collector_run_failed(db, run.id, str(exc))
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        crud.finish_collector_run_failed(db, run.id, "unexpected OpenAI collector error")
        raise HTTPException(status_code=500, detail="unexpected OpenAI collector error") from exc
    return finish_collector_import(db, run, rows, dry_run)


def run_gemini_collector(db: Session, run: models.CollectorRun, dry_run: bool) -> schemas.CollectorRunRead:
    access_token = os.getenv("GOOGLE_CLOUD_ACCESS_TOKEN", "").strip() or None
    project_id = os.getenv("GOOGLE_CLOUD_PROJECT", "").strip() or os.getenv("GEMINI_PROJECT_ID", "").strip() or None
    # GEMINI_API_KEY is intentionally never read here: Cloud Monitoring and
    # Service Usage (the only APIs this collector calls) require OAuth2
    # credentials, never an API key. This app only accepts a static,
    # caller-supplied OAuth2 bearer access token (GOOGLE_CLOUD_ACCESS_TOKEN)
    # — it does not implement Application Default Credentials discovery or
    # token refresh. See app/collectors/gemini_collector.py and
    # docs/vendor-collector-production-readiness.md ("Gemini Security").
    if not access_token or not project_id:
        message = (
            "A Google Cloud OAuth2 access token (GOOGLE_CLOUD_ACCESS_TOKEN) and "
            "project (GOOGLE_CLOUD_PROJECT or GEMINI_PROJECT_ID) are not configured. "
            "A Gemini API key alone cannot authenticate to the management APIs, and "
            "Application Default Credentials discovery is not implemented — a static "
            "access token must be supplied directly."
        )
        crud.finish_collector_run_blocked(db, run.id, message)
        raise HTTPException(status_code=400, detail=message)
    try:
        rows = GeminiUsageCostCollector(
            access_token=access_token,
            project_id=project_id,
        ).collect()
    except GeminiCollectorConfigError as exc:
        crud.finish_collector_run_blocked(db, run.id, str(exc))
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except GeminiManagementAPIError as exc:
        crud.finish_collector_run_failed(db, run.id, str(exc))
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except GeminiManagementNetworkError as exc:
        crud.finish_collector_run_failed(db, run.id, str(exc))
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        crud.finish_collector_run_failed(db, run.id, "unexpected Gemini collector error")
        raise HTTPException(status_code=500, detail="unexpected Gemini collector error") from exc
    return finish_collector_import(db, run, rows, dry_run)


def run_claude_collector(db: Session, run: models.CollectorRun, dry_run: bool) -> schemas.CollectorRunRead:
    api_key = os.getenv("ANTHROPIC_API_KEY", "").strip()
    organization_id = os.getenv("ANTHROPIC_ORGANIZATION_ID", "").strip() or None
    workspace_id = os.getenv("ANTHROPIC_WORKSPACE_ID", "").strip() or None
    if not api_key:
        crud.finish_collector_run_blocked(db, run.id, "ANTHROPIC_API_KEY is not configured")
        raise HTTPException(status_code=400, detail="ANTHROPIC_API_KEY is not configured")
    try:
        rows = ClaudeUsageCostCollector(
            api_key=api_key,
            organization_id=organization_id,
            workspace_id=workspace_id,
        ).collect()
    except ClaudeCollectorConfigError as exc:
        crud.finish_collector_run_blocked(db, run.id, str(exc))
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ClaudeManagementAPIError as exc:
        crud.finish_collector_run_failed(db, run.id, str(exc))
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except ClaudeManagementNetworkError as exc:
        crud.finish_collector_run_failed(db, run.id, str(exc))
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        crud.finish_collector_run_failed(db, run.id, "unexpected Claude collector error")
        raise HTTPException(status_code=500, detail="unexpected Claude collector error") from exc
    return finish_collector_import(db, run, rows, dry_run)


def _outcomes_to_schema(outcomes: list[ImportOutcome]) -> list[schemas.CollectorImportOutcomeRead]:
    return [
        schemas.CollectorImportOutcomeRead(
            reason=outcome.reason,
            vendor=outcome.vendor,
            model_name=outcome.model_name,
            limit_type=outcome.limit_type,
            metric_kind=outcome.metric_kind,
            detail=outcome.detail,
        )
        for outcome in outcomes
    ]


def finish_collector_import(
    db: Session,
    run: models.CollectorRun,
    rows: list[dict],
    dry_run: bool,
) -> schemas.CollectorRunRead:
    if dry_run:
        # dry_run still validates every row and computes the same
        # imported/updated/duplicate/unsupported_metric_kind decision
        # import_normalized_records_detailed would make — it just never
        # writes anything (see plan_normalized_records).
        result = plan_normalized_records(db, rows)
        finished = crud.finish_collector_run_success(db, run.id, records_found=len(rows), records_saved=0)
    else:
        try:
            result = import_normalized_records_detailed(db, rows)
        except CollectorImportError as exc:
            crud.finish_collector_run_failed(db, run.id, str(exc))
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        finished = crud.finish_collector_run_success(
            db, run.id, records_found=len(rows), records_saved=result.records_saved
        )
    response = schemas.CollectorRunRead.model_validate(finished)
    return response.model_copy(update={"outcomes": _outcomes_to_schema(result.outcomes)})


@app.get("/api/usage-snapshots")
def usage_snapshots(
    source: str | None = None,
    window: str | None = None,
    limit: int = 100,
    offset: int = 0,
    db: Session = Depends(get_db),
) -> dict:
    """Read-only: the stored Codex / Claude Code history, newest first, and
    the recorder's own status. Never triggers a recording."""
    effective_limit = crud.clamp_limit(limit)
    return {
        "items": list_snapshots(db, source=source, window_name=window, limit=effective_limit, offset=offset),
        "limit": effective_limit,
        "offset": max(0, offset),
        "recorder": app.state.usage_snapshot_recorder.status(),
    }


@app.get("/api/collector-runs", response_model=list[schemas.CollectorRunRead])
def collector_runs(vendor: str | None = None, db: Session = Depends(get_db)) -> list[models.CollectorRun]:
    return crud.list_collector_runs(db, vendor=vendor)


@app.get("/api/collector-preflight", response_model=list[schemas.CollectorPreflightStatusRead])
def collector_preflight() -> list:
    """Read-only, network-free configuration status for each vendor collector.

    Never calls any vendor API and never returns any part of a credential
    value (no keys, tokens, paths, account/organization identifiers,
    lengths, prefixes, or hashes) — see app/collectors/preflight.py.
    """
    return all_vendor_preflight_statuses()


@app.get("/api/dashboard", response_model=list[schemas.DashboardLimit])
def dashboard(db: Session = Depends(get_db)) -> list[dict]:
    rows = [limit_to_dashboard(db, limit) for limit in crud.list_limits(db)]
    db.commit()
    return rows


@app.get("/api/alerts", response_model=list[schemas.AlertRead])
def alerts(db: Session = Depends(get_db)) -> list[dict]:
    return alert_items(db)


@app.get("/api/export/json")
def export(db: Session = Depends(get_db)) -> JSONResponse:
    return JSONResponse(jsonable_encoder(export_json(db)))


@app.get("/api/export/limits.csv")
def export_limits_as_csv(db: Session = Depends(get_db)) -> Response:
    return Response(
        content=export_limits_csv(db),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="limits.csv"'},
    )


@app.get("/api/export/usage-records.csv")
def export_usage_records_as_csv(db: Session = Depends(get_db)) -> Response:
    return Response(
        content=export_usage_records_csv(db),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="usage-records.csv"'},
    )


@app.get("/api/github-rate-limit")
def get_github_rate_limit() -> dict:
    """Return the currently held state only — never runs `gh` here."""
    controller: GitHubRateLimitController = app.state.github_rate_limit_controller
    return controller.snapshot()


def _run_scheduled_auto_refresh() -> None:
    """Timer callback, fired once on the event loop thread by `call_later`.

    Must return immediately: it only schedules an asyncio Task and never
    calls the blocking CLI adapter itself here, or the event loop would be
    frozen for the duration of the `gh` subprocess call (up to its timeout).
    The actual fetch happens inside `_run_scheduled_auto_refresh_async`, off
    the event loop thread via `asyncio.to_thread`.
    """
    task = asyncio.create_task(_run_scheduled_auto_refresh_async())
    app.state.auto_refresh_tasks.add(task)
    task.add_done_callback(app.state.auto_refresh_tasks.discard)


async def _run_scheduled_auto_refresh_async() -> None:
    """Runs the one scheduled auto-refresh attempt without blocking the loop.

    `controller.maybe_run_auto_refresh` (which calls the blocking, subprocess
    based `fetch_github_rate_limit`) runs via `asyncio.to_thread`, so other
    requests keep being served while `gh` runs. If the resulting snapshot
    shows a *new* auto-refresh was armed (a fresh `reset_at_utc` appeared),
    a follow-up one-shot timer is scheduled the same way a manual refresh
    would. Any unexpected exception is swallowed unconditionally — this task
    has no caller waiting on it, and nothing about the exception (which
    could otherwise reference subprocess internals) is surfaced anywhere.
    """
    controller: GitHubRateLimitController = app.state.github_rate_limit_controller
    try:
        snapshot = await asyncio.to_thread(
            controller.maybe_run_auto_refresh,
            now=_current_utc_time(),
            fetch=fetch_github_rate_limit,
            tz=app_tz(),
        )
    except Exception:
        return
    if snapshot is not None:
        _schedule_auto_refresh_if_pending(snapshot)


def _schedule_auto_refresh_if_pending(snapshot: dict) -> None:
    """Arm a one-shot timer on the real event loop for a pending auto-refresh.

    Process-local and best-effort: the timer lives only in this process's
    event loop, is lost on restart, and (like the rest of this controller)
    is not shared across worker processes. `call_soon_threadsafe` is used
    because this runs from a synchronous, threadpool-executed endpoint —
    calling `loop.call_later` directly from that thread would not be safe.
    A stale/duplicate timer firing later is harmless: `maybe_run_auto_refresh`
    always re-checks `auto_refresh_pending` first and no-ops if already
    consumed, so this never causes more than one real attempt per reset.
    """
    if not snapshot.get("auto_refresh_pending") or not snapshot.get("next_auto_refresh_at"):
        return
    loop: asyncio.AbstractEventLoop | None = getattr(app.state, "event_loop", None)
    if loop is None:
        return
    next_at = datetime.fromisoformat(snapshot["next_auto_refresh_at"])
    delay_seconds = max(0.0, (next_at - _current_utc_time()).total_seconds())
    loop.call_soon_threadsafe(loop.call_later, delay_seconds, _run_scheduled_auto_refresh)


@app.post("/api/github-rate-limit/refresh")
def refresh_github_rate_limit() -> dict:
    """The only manually-triggered endpoint that invokes the GitHub CLI adapter."""
    controller: GitHubRateLimitController = app.state.github_rate_limit_controller
    try:
        snapshot = controller.refresh(now=_current_utc_time(), fetch=fetch_github_rate_limit, tz=app_tz())
    except GitHubRateLimitRefreshCooldownError as exc:
        raise HTTPException(
            status_code=429,
            detail={
                "error_type": "cooldown_active",
                "user_message": "更新の間隔が短すぎます。しばらく待ってから再度お試しください。",
                "retry_after_seconds": exc.retry_after_seconds,
            },
        ) from exc
    except GitHubRateLimitRefreshInProgressError as exc:
        raise HTTPException(
            status_code=429,
            detail={
                "error_type": "already_refreshing",
                "user_message": "更新を実行中です。しばらく待ってから再度お試しください。",
                "retry_after_seconds": 0,
            },
        ) from exc
    _schedule_auto_refresh_if_pending(snapshot)
    return snapshot


@app.get("/api/github-actions-billing")
def get_github_actions_billing() -> dict:
    """Return the currently held state only — never runs `gh` here."""
    controller: GitHubActionsBillingController = app.state.github_actions_billing_controller
    return controller.snapshot(now=_current_utc_time())


@app.post("/api/github-actions-billing/refresh")
def refresh_github_actions_billing() -> dict:
    """The only manually-triggered endpoint that invokes the GitHub CLI adapter
    for Actions billing. Separate cooldown/state from
    /api/github-rate-limit/refresh — see GitHubActionsBillingController."""
    controller: GitHubActionsBillingController = app.state.github_actions_billing_controller
    try:
        snapshot = controller.refresh(now=_current_utc_time(), fetch=fetch_github_actions_billing)
    except GitHubActionsBillingRefreshCooldownError as exc:
        raise HTTPException(
            status_code=429,
            detail={
                "error_type": "cooldown_active",
                "user_message": "更新の間隔が短すぎます。しばらく待ってから再度お試しください。",
                "retry_after_seconds": exc.retry_after_seconds,
            },
        ) from exc
    except GitHubActionsBillingRefreshInProgressError as exc:
        raise HTTPException(
            status_code=429,
            detail={
                "error_type": "already_refreshing",
                "user_message": "更新を実行中です。しばらく待ってから再度お試しください。",
                "retry_after_seconds": 0,
            },
        ) from exc
    return snapshot


# ---------------------------------------------------------------------------
# GitHub GraphQL Consumption Diagnostics (v0.1)
#
# Temporal correlation only, never exact per-consumer attribution — see
# app/github_graphql_diagnostics.py's module docstring and
# docs/github-graphql-consumption-diagnostics.md. This app never calls
# GitHub's GraphQL API for this feature; only `gh api rate_limit` (already
# used by /api/github-rate-limit above) and, once per session start,
# `gh api user` (login/numeric id only — see
# app/github_graphql_diagnostics_identity.py).
# ---------------------------------------------------------------------------


def _github_graphql_diagnostics_controller() -> GitHubGraphQLDiagnosticsController:
    return app.state.github_graphql_diagnostics_controller


@app.get("/api/github-graphql-diagnostics", response_model=schemas.GitHubGraphQLDiagnosticsStatus)
def get_github_graphql_diagnostics() -> dict:
    """Pure DB-state read (like /api/github-rate-limit) — never triggers a
    fetch or touches the sampler. Safe to call on every page load."""
    return _github_graphql_diagnostics_controller().status_snapshot()


@app.post("/api/github-graphql-diagnostics/start")
async def start_github_graphql_diagnostics(body: schemas.GitHubGraphQLDiagnosticsStartRequest) -> dict:
    controller = _github_graphql_diagnostics_controller()
    try:
        result = await controller.start_session(
            actor_type=body.actor_type,
            label=body.label,
            repository=body.repository,
            pr_number=body.pr_number,
        )
    except GitHubGraphQLDiagnosticsDisabledError as exc:
        raise HTTPException(
            status_code=400,
            detail={
                "error_type": "diagnostics_disabled",
                "user_message": "GraphQL消費診断は現在無効です。GITHUB_GRAPHQL_DIAGNOSTICS_ENABLEDを確認してください。",
            },
        ) from exc
    except GitHubGraphQLDiagnosticsIdentityFetchError as exc:
        raise HTTPException(
            status_code=502,
            detail={"error_type": exc.result.error_type, "user_message": exc.result.user_message},
        ) from exc
    except GitHubGraphQLDiagnosticsAccountContextChangedError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "error_type": "account_context_changed",
                "user_message": "現在activeな診断Sessionと異なるGitHubアカウントが検出されました。既存Sessionを終了してから開始してください。",
            },
        ) from exc
    return {"session": result["session"], "baseline_sample": result["sample"]}


@app.post("/api/github-graphql-diagnostics/{session_id}/stop")
async def stop_github_graphql_diagnostics(session_id: int) -> dict:
    controller = _github_graphql_diagnostics_controller()
    try:
        result = await controller.stop_session(session_id=session_id)
    except GitHubGraphQLDiagnosticsSessionNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail={"error_type": "session_not_found", "user_message": "指定されたSessionが見つかりません。"},
        ) from exc
    return {"session": result["session"], "final_sample": result["sample"]}


@app.get("/api/github-graphql-diagnostics/samples")
def list_github_graphql_diagnostics_samples(
    limit: int = 100, offset: int = 0, db: Session = Depends(get_db)
) -> dict:
    """`limit` is clamped server-side to `[1, crud.SAFE_MAX_LIMIT]` inside
    `crud.list_rate_samples` — never an unbounded query. The response's
    `"limit"`/`"offset"` reflect the ACTUAL values applied (clamped/floored),
    not the raw request values, so a caller can tell what was really used."""
    effective_offset = max(0, offset)
    rows = crud.list_rate_samples(db, limit=limit, offset=effective_offset)
    return {
        "items": [schemas.GitHubRateSampleRead.model_validate(row).model_dump(mode="json") for row in rows],
        "limit": crud.clamp_limit(limit),
        "offset": effective_offset,
    }


def _max_valid_interval_delta(db: Session, session: models.GitHubDiagnosticSession) -> int | None:
    """The largest single-interval OBSERVED delta (fetch_status="ok" only)
    among samples taken strictly AFTER this session started, up to
    ended_at-or-now -- a "worst single observed interval" indicator,
    distinct from the session's own start-to-end total
    (`graphql_delta_total`). `None` if no valid-delta sample falls within
    the window (e.g. every sample in range hit a reset boundary/counter
    regression/fetch failure, or none were taken). Never fabricates a value
    for an empty/invalid set.

    The session's own baseline sample (collected_at == started_at) is
    deliberately excluded here via a strict `>` comparison: that sample's
    delta describes the interval BEFORE this session existed (the same
    baseline-exclusion rationale as `_start_session_sync`'s
    `active_session_count=len(active)` -- see Finding 2), so including it
    would let a large pre-session usage gap masquerade as "the worst
    interval observed during this session". `crud.list_rate_samples_between`
    itself keeps its general-purpose inclusive-at-start `[start, end]`
    contract unchanged; the exclusion is applied only here, for this one
    derived metric.
    """
    end = session.ended_at or _current_utc_time()
    samples = crud.list_rate_samples_between(db, start=session.started_at, end=end)
    valid_deltas = [
        s.graphql_delta
        for s in samples
        if s.collected_at > session.started_at and s.fetch_status == "ok" and s.graphql_delta is not None
    ]
    return max(valid_deltas) if valid_deltas else None


@app.get("/api/github-graphql-diagnostics/sessions")
def list_github_graphql_diagnostics_sessions(
    limit: int = 100, offset: int = 0, db: Session = Depends(get_db)
) -> dict:
    """See `list_github_graphql_diagnostics_samples` — same clamp-and-report-
    actual-values policy. Each item also carries `max_valid_interval_delta`
    (see `_max_valid_interval_delta`), computed per-session — acceptable
    for this feature's scale (`limit` is capped at `crud.SAFE_MAX_LIMIT`)."""
    effective_offset = max(0, offset)
    rows = crud.list_diagnostic_sessions(db, limit=limit, offset=effective_offset)
    items = []
    for row in rows:
        item = schemas.GitHubDiagnosticSessionRead.model_validate(row).model_dump(mode="json")
        item["max_valid_interval_delta"] = _max_valid_interval_delta(db, row)
        items.append(item)
    return {
        "items": items,
        "limit": crud.clamp_limit(limit),
        "offset": effective_offset,
    }


@app.get("/api/export/github-graphql-samples.csv")
def export_github_graphql_samples_as_csv(db: Session = Depends(get_db)) -> Response:
    rows = crud.list_rate_samples(db, limit=crud.SAFE_MAX_LIMIT, offset=0)
    dict_rows = [schemas.GitHubRateSampleRead.model_validate(row).model_dump(mode="json") for row in rows]
    return Response(
        content=export_github_graphql_samples_csv(dict_rows),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="github-graphql-samples.csv"'},
    )


@app.get("/api/export/github-graphql-sessions.csv")
def export_github_graphql_sessions_as_csv(db: Session = Depends(get_db)) -> Response:
    rows = crud.list_diagnostic_sessions(db, limit=crud.SAFE_MAX_LIMIT, offset=0)
    dict_rows = [schemas.GitHubDiagnosticSessionRead.model_validate(row).model_dump(mode="json") for row in rows]
    return Response(
        content=export_github_graphql_sessions_csv(dict_rows),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="github-graphql-sessions.csv"'},
    )


@app.get("/api/claude-code-usage", response_model=schemas.ClaudeCodeUsageSnapshot)
def get_claude_code_usage() -> dict:
    """Read-only load of the local statusLine bridge cache. Never runs Claude Code, never calls out.

    Unchanged since introduction: always reflects only the CLI statusLine
    auto-cache, never the Claude Desktop Cloud manual snapshot below. This
    endpoint's shape and behavior are kept fully backward compatible; the
    manual snapshot is exposed on its own sibling routes instead, and the
    display layer (static/compact.js `resolveClaudeCodeUsageDisplay`)
    chooses which one to show without either GET needing to know about the
    other.
    """
    return load_claude_code_usage_snapshot(now=_current_utc_time())


def _claude_desktop_cloud_window_input_to_record(
    window: schemas.ClaudeDesktopCloudUsageWindowInput | None,
) -> dict | None:
    if window is None:
        return None
    # used_percentage is always derived server-side; the input schema has no
    # such field, so the user can never submit an inconsistent pair.
    return {
        "used_percentage": 100.0 - window.remaining_percentage,
        "remaining_percentage": window.remaining_percentage,
        "resets_at": window.resets_at.isoformat(),
    }


@app.get("/api/claude-code-usage/manual", response_model=schemas.ClaudeCodeUsageSnapshot)
def get_claude_desktop_cloud_usage() -> dict:
    """Read-only load of the manually saved Claude Desktop Cloud usage snapshot.

    Never runs Claude Code, never calls out, never scrapes the Desktop app.
    This is a value the user read off Claude Desktop's own usage panel and
    typed in — see docs/claude-code-usage-bridge.md for why a Cloud-environment
    Code session cannot update the statusLine cache directly.
    """
    return claude_desktop_cloud_usage_cache.load_snapshot(now=_current_utc_time())


@app.put("/api/claude-code-usage/manual", response_model=schemas.ClaudeCodeUsageSnapshot)
def put_claude_desktop_cloud_usage(payload: schemas.ClaudeDesktopCloudUsageInput) -> dict:
    """Save a manually-entered Claude Desktop Cloud usage snapshot. Never runs Claude, never calls out."""
    now = _current_utc_time()
    record = {
        "schema_version": claude_desktop_cloud_usage_cache.SCHEMA_VERSION,
        "source": claude_desktop_cloud_usage_cache.SOURCE_NAME,
        "observed_at": now.isoformat(),
        "five_hour": _claude_desktop_cloud_window_input_to_record(payload.five_hour),
        "seven_day": _claude_desktop_cloud_window_input_to_record(payload.seven_day),
    }
    try:
        validated = claude_desktop_cloud_usage_cache.validate_cache_record(record, now=now)
    except claude_desktop_cloud_usage_cache.CacheValidationError as exc:
        raise HTTPException(status_code=400, detail="invalid Claude Desktop Cloud usage input") from exc
    claude_desktop_cloud_usage_cache.write_cache_atomic(validated, claude_desktop_cloud_usage_cache.resolve_cache_path())
    return claude_desktop_cloud_usage_cache.load_snapshot(now=now)


@app.get("/api/claude-duet-credit", response_model=schemas.ClaudeDuetCreditSnapshot)
def get_claude_duet_credit() -> dict:
    """Read-only load of the manually entered Claude Duet credit.

    Never runs anything, never calls out. There is no official way to fetch
    this value, so it only ever reflects what the user typed in — see
    docs/claude-duet-credit-manual.md. Independent of /api/claude-code-usage*.
    """
    return claude_duet_credit_cache.load_snapshot(now=_current_utc_time())


@app.put("/api/claude-duet-credit", response_model=schemas.ClaudeDuetCreditSnapshot)
def put_claude_duet_credit(payload: schemas.ClaudeDuetCreditInput) -> dict:
    """Save a manually entered Claude Duet credit. `observed_at` is always the server's save time."""
    now = _current_utc_time()
    record = {
        "schema_version": claude_duet_credit_cache.SCHEMA_VERSION,
        "source": claude_duet_credit_cache.SOURCE_NAME,
        "observed_at": now.isoformat(),
        "used_amount": payload.used_amount,
        "currency": payload.currency,
        "expires_on": payload.expires_on,
        "note": payload.note,
    }
    try:
        validated = claude_duet_credit_cache.validate_cache_record(record, now=now)
    except claude_duet_credit_cache.CacheValidationError as exc:
        raise HTTPException(status_code=400, detail="invalid Claude Duet credit input") from exc
    claude_duet_credit_cache.write_cache_atomic(validated, claude_duet_credit_cache.resolve_cache_path())
    return claude_duet_credit_cache.load_snapshot(now=now)


def _codex_window_input_to_record(window: schemas.CodexUsageWindowInput | None) -> dict | None:
    if window is None:
        return None
    # used_percentage is always derived server-side; the input schema has no
    # such field, so the user can never submit an inconsistent pair.
    return {
        "used_percentage": 100.0 - window.remaining_percentage,
        "remaining_percentage": window.remaining_percentage,
        "resets_at": window.resets_at.isoformat(),
    }


@app.get("/api/codex-usage", response_model=schemas.CodexUsageSnapshot)
def get_codex_usage() -> dict:
    """Read-only load of the manually saved Codex usage snapshot. Never runs Codex, never calls out."""
    return codex_usage_cache.load_snapshot(now=_current_utc_time())


@app.put("/api/codex-usage", response_model=schemas.CodexUsageSnapshot)
def put_codex_usage(payload: schemas.CodexUsageInput) -> dict:
    """Save a manually-entered Codex usage snapshot. Never runs Codex, never calls out."""
    now = _current_utc_time()
    record = {
        "schema_version": codex_usage_cache.SCHEMA_VERSION,
        "source": codex_usage_cache.SOURCE_NAME,
        "observed_at": now.isoformat(),
        "five_hour": _codex_window_input_to_record(payload.five_hour),
        "weekly": _codex_window_input_to_record(payload.weekly),
    }
    try:
        validated = codex_usage_cache.validate_cache_record(record, now=now)
    except codex_usage_cache.CacheValidationError as exc:
        raise HTTPException(status_code=400, detail="invalid Codex usage input") from exc
    codex_usage_cache.write_cache_atomic(validated, codex_usage_cache.resolve_cache_path())
    return codex_usage_cache.load_snapshot(now=now)


def _codex_rate_limits_response(now: datetime) -> dict:
    snapshot = codex_rate_limits_cache.load_snapshot(now=now)
    controller: CodexRateLimitsController = app.state.codex_rate_limits_controller
    status = controller.status(now=now)
    error = status["last_error"] or {}
    # Never merges the manual snapshot's own values into this response — only
    # whether it exists, so the display layer can decide when to fall back to
    # it (see docs/codex-rate-limits-auto.md).
    manual_fallback = codex_usage_cache.load_snapshot(now=now)
    scheduler: CodexRateLimitsScheduler = app.state.codex_rate_limits_scheduler
    return {
        "fetched": snapshot["available"],
        "available": snapshot["available"],
        "stale": snapshot["stale"],
        "status": snapshot["status"],
        "observed_at": snapshot["observed_at"],
        "source": snapshot["source"],
        "five_hour": snapshot["five_hour"],
        "weekly": snapshot["weekly"],
        "error_type": error.get("error_type"),
        "user_message": error.get("user_message"),
        "refresh_in_progress": status["refresh_in_progress"],
        "cooldown_remaining_seconds": status["cooldown_remaining_seconds"],
        "fallback_available": manual_fallback["available"],
        "fallback_source": codex_usage_cache.SOURCE_NAME if manual_fallback["available"] else None,
        **scheduler.status(),
    }


@app.get("/api/codex-rate-limits", response_model=schemas.CodexRateLimitsSnapshot)
def get_codex_rate_limits() -> dict:
    """Read-only load of the auto-fetch cache + refresh state. Never starts Codex App Server."""
    return _codex_rate_limits_response(_current_utc_time())


@app.post("/api/codex-rate-limits/refresh", response_model=schemas.CodexRateLimitsSnapshot)
def refresh_codex_rate_limits() -> dict:
    """The only endpoint that launches Codex App Server, for a single account/rateLimits/read call."""
    controller: CodexRateLimitsController = app.state.codex_rate_limits_controller
    now = _current_utc_time()
    try:
        controller.refresh(now=now, fetch=fetch_codex_rate_limits, cache_path=codex_rate_limits_cache.resolve_cache_path())
    except CodexRateLimitsRefreshCooldownError as exc:
        raise HTTPException(
            status_code=429,
            detail={
                "error_type": "cooldown_active",
                "user_message": "更新の間隔が短すぎます。しばらく待ってから再度お試しください。",
                "retry_after_seconds": exc.retry_after_seconds,
            },
        ) from exc
    except CodexRateLimitsRefreshInProgressError as exc:
        raise HTTPException(
            status_code=429,
            detail={
                "error_type": "already_refreshing",
                "user_message": "更新を実行中です。しばらく待ってから再度お試しください。",
                "retry_after_seconds": 0,
            },
        ) from exc
    return _codex_rate_limits_response(_current_utc_time())


def _safe_load_usage_snapshot(load_snapshot: Callable[..., dict], *, now: datetime) -> dict:
    """Load one cache for the aggregate read model, absorbing a raising loader.

    Every loader already turns a missing or malformed cache into a status
    rather than an exception, but each can still raise *before* reaching its
    own try block — resolving the cache path is outside it, for one. On a
    per-provider GET that is one endpoint failing for its own source. Here
    four sources share a single response, so an unguarded raise would take the
    other three down with it and break this endpoint's contract that one
    broken source costs only that source.

    The boundary is deliberately narrow: it wraps the loader call and nothing
    else. A failure inside the projection that follows is a bug in our own
    code, not a source failure, and must keep surfacing rather than be quietly
    relabelled as an unreadable source. The substituted snapshot is built from
    no part of the exception, so nothing about the failure reaches the wire.
    """
    try:
        return load_snapshot(now=now)
    except Exception:
        return sanitized_unavailable_snapshot()


@app.get("/api/usage-allowances", response_model=schemas.UsageAllowanceResponse)
def get_usage_allowances() -> dict:
    """Provider-agnostic read model over the existing local usage caches.

    No outbound I/O, no subprocess, no database, no write — but not "no I/O":
    this reads the same local cache files the per-provider GETs above already
    read, using their own loaders, and then hands the resulting snapshots to a
    pure projection. It never starts Codex App Server, never triggers a
    refresh, and never re-reads a raw vendor payload.

    Adding a provider here must not change any existing endpoint: this route
    is additive and the per-provider GETs stay the compatibility surface.
    """
    now = _current_utc_time()
    return build_usage_allowance_payload(
        generated_at=now,
        codex_rate_limits=_safe_load_usage_snapshot(codex_rate_limits_cache.load_snapshot, now=now),
        codex_manual=_safe_load_usage_snapshot(codex_usage_cache.load_snapshot, now=now),
        claude_code=_safe_load_usage_snapshot(load_claude_code_usage_snapshot, now=now),
        claude_desktop_cloud=_safe_load_usage_snapshot(
            claude_desktop_cloud_usage_cache.load_snapshot, now=now
        ),
    )


@app.get("/compact", include_in_schema=False)
def compact_dashboard() -> FileResponse:
    """Read-only compact dashboard. Serves static HTML only, never triggers a fetch."""
    return FileResponse(STATIC_DIR / "compact.html")


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
