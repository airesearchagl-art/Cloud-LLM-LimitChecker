"""Claude Duet credit (manual entry): /compact card, admin panel helpers, and wiring.

Like tests/test_claude_desktop_cloud_usage_admin_js.py and
tests/test_claude_desktop_cloud_usage_display_js.py, pure functions are run
under plain Node via require(); DOM wiring is checked against source text.
"""

import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "static" / "app.js"
COMPACT_JS = ROOT / "static" / "compact.js"
INDEX_HTML = ROOT / "static" / "index.html"
COMPACT_HTML = ROOT / "static" / "compact.html"


def _run_node(module_path: Path, alias: str, expression: str):
    script = f"""
const {alias} = require({json.dumps(str(module_path))});
const result = ({expression});
process.stdout.write(JSON.stringify(result));
"""
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, encoding="utf-8", check=True)
    return json.loads(proc.stdout)


def run_compact_js(expression: str):
    return _run_node(COMPACT_JS, "compact", expression)


def run_app_js(expression: str):
    return _run_node(APP_JS, "app", expression)


FRESH = {
    "available": True,
    "stale": False,
    "expired": False,
    "status": "ok",
    "observed_at": "2026-01-15T12:00:00+00:00",
    "source": "claude_duet_manual",
    "used_amount": 12.34,
    "currency": "USD",
    "expires_on": "2026-02-28",
    "note": None,
    "error_message": None,
}
NOT_OBSERVED = {"available": False, "stale": False, "expired": False, "status": "not_observed"}
INVALID_CACHE = {"available": False, "stale": False, "expired": False, "status": "invalid_cache"}

STALE_TEXT = "(古い可能性があります)"


def _card(data) -> str:
    return run_compact_js(f"compact.claudeDuetCreditCardHtml({json.dumps(data)})")


# ---------------------------------------------------------------------------
# /compact: claudeDuetCreditCardHtml
# ---------------------------------------------------------------------------


def test_compact_card_not_entered() -> None:
    html = _card(NOT_OBSERVED)
    assert "Claude Duet クレジット: 未入力" in html
    assert "USD" not in html


def test_compact_card_null_data_is_not_entered() -> None:
    assert "未入力" in _card(None)


def test_compact_card_invalid_cache_is_unavailable_not_zero() -> None:
    html = _card(INVALID_CACHE)
    assert "取得不可" in html
    assert "0.00" not in html


def test_compact_card_shows_amount_expiry_last_entry_and_manual_badge() -> None:
    html = _card(FRESH)
    assert "Claude Duet クレジット" in html
    assert "今週の使用額" in html
    assert "12.34 USD" in html
    assert "有効期限: 2026/02/28" in html
    assert "最終入力:" in html
    assert "手動確認値" in html
    assert "古い可能性" not in html
    assert "有効期限切れ" not in html


def test_compact_card_stale_shows_notice_exactly_once() -> None:
    html = _card({**FRESH, "stale": True, "status": "stale"})
    assert html.count(STALE_TEXT) == 1
    assert html.count("古い可能性") == 1


def test_compact_card_expired_says_so() -> None:
    html = _card({**FRESH, "expired": True})
    assert "有効期限切れ" in html
    assert "2026/02/28" in html


def test_compact_card_stale_and_expired_shows_both_once() -> None:
    html = _card({**FRESH, "stale": True, "expired": True})
    assert html.count(STALE_TEXT) == 1
    assert html.count("有効期限切れ") == 1


def test_compact_card_escapes_unexpected_strings() -> None:
    html = _card({**FRESH, "expires_on": "<img src=x>", "observed_at": "<script>"})
    assert "<img" not in html
    assert "<script>" not in html


def test_compact_card_has_no_layout_card_id() -> None:
    # The Duet card is outside the layout-customization registry, so the
    # existing Claude 5-hour / 7-day card order and visibility stay as they were.
    assert "data-card-id" not in _card(FRESH)


def test_fmt_usd_amount_two_decimals() -> None:
    assert run_compact_js("compact.fmtUsdAmount(5)") == "5.00 USD"
    assert run_compact_js("compact.fmtUsdAmount(1234.5)") == "1,234.50 USD"
    assert run_compact_js("compact.fmtUsdAmount(null)") == "未取得"


def test_fmt_calendar_date_does_not_shift_by_time_zone() -> None:
    assert run_compact_js('compact.fmtCalendarDate("2026-01-01")') == "2026/01/01"
    assert run_compact_js('compact.fmtCalendarDate("garbage")') == "不明"


def test_claude_section_layout_registry_is_unchanged() -> None:
    cards = run_compact_js('compact.CARD_META_BY_SECTION["section.claude"].map((c) => c.id)')
    assert cards == ["claude.five_hour", "claude.seven_day"]


# ---------------------------------------------------------------------------
# /compact: buildCompactRenderPlan and page wiring
# ---------------------------------------------------------------------------


def _ok(data):
    return {"ok": True, "data": data}


def _all_ok_results(**overrides) -> dict:
    results = {
        "dashboard": _ok([]),
        "github": _ok(None),
        "githubActionsBilling": _ok(None),
        "claudeAuto": _ok({"available": False, "status": "not_observed"}),
        "claudeManual": _ok({"available": False, "status": "not_observed"}),
        "claudeDuetCredit": _ok(FRESH),
        "codexRateLimits": _ok({"available": False, "status": "not_observed"}),
        "codexUsage": _ok({"available": False, "status": "not_observed"}),
    }
    results.update(overrides)
    return results


def test_render_plan_includes_duet_card() -> None:
    plan = run_compact_js(f"compact.buildCompactRenderPlan({json.dumps(_all_ok_results())})")
    assert "12.34 USD" in plan["claudeDuetCreditCards"]


def test_render_plan_duet_failure_is_isolated_from_five_hour_and_weekly() -> None:
    plan = run_compact_js(
        f"compact.buildCompactRenderPlan({json.dumps(_all_ok_results(claudeDuetCredit={'ok': False}))})"
    )
    assert "Claude Duet クレジットの取得に失敗しました" in plan["claudeDuetCreditCards"]
    assert "取得に失敗" not in plan["claudeCodeUsageCards"]


def test_render_plan_without_duet_key_renders_nothing() -> None:
    results = _all_ok_results()
    del results["claudeDuetCredit"]
    plan = run_compact_js(f"compact.buildCompactRenderPlan({json.dumps(results)})")
    assert plan["claudeDuetCreditCards"] == ""


def test_compact_html_places_duet_container_inside_claude_section_after_usage_cards() -> None:
    html = COMPACT_HTML.read_text(encoding="utf-8")
    section_start = html.index('id="claudeSection"')
    section_end = html.index("</section>", section_start)
    section = html[section_start:section_end]
    assert 'id="claudeDuetCreditCards"' in section
    assert section.index('id="claudeCodeUsageCards"') < section.index('id="claudeDuetCreditCards"')


def test_compact_js_fetches_duet_credit_with_get_only() -> None:
    js = COMPACT_JS.read_text(encoding="utf-8")
    assert 'fetchJsonSafe("/api/claude-duet-credit")' in js
    assert '#claudeDuetCreditCards").innerHTML = plan.claudeDuetCreditCards' in js
    assert "PUT" not in js


# ---------------------------------------------------------------------------
# Admin screen ("/"): pure helpers
# ---------------------------------------------------------------------------


def test_build_payload_valid_input_uses_allowlisted_keys_only() -> None:
    result = run_app_js(
        'app.buildClaudeDuetCreditPayload({used_amount: "12.34", expires_on: "2026-02-28", note: "", extra: "x"})'
    )
    assert result == {"ok": True, "payload": {"used_amount": 12.34, "currency": "USD", "expires_on": "2026-02-28"}}


def test_build_payload_keeps_trimmed_note() -> None:
    result = run_app_js('app.buildClaudeDuetCreditPayload({used_amount: "0", expires_on: "2026-02-28", note: "  memo "})')
    assert result["ok"] is True
    assert result["payload"]["used_amount"] == 0
    assert result["payload"]["note"] == "memo"


def test_build_payload_requires_amount_and_expiry() -> None:
    assert run_app_js('app.buildClaudeDuetCreditPayload({used_amount: "", expires_on: "2026-02-28"})')["ok"] is False
    assert run_app_js('app.buildClaudeDuetCreditPayload({used_amount: "1", expires_on: ""})')["ok"] is False
    assert run_app_js("app.buildClaudeDuetCreditPayload({})")["ok"] is False


def test_build_payload_rejects_negative_or_non_numeric_amount() -> None:
    assert run_app_js('app.buildClaudeDuetCreditPayload({used_amount: "-1", expires_on: "2026-02-28"})')["ok"] is False
    assert run_app_js('app.buildClaudeDuetCreditPayload({used_amount: "abc", expires_on: "2026-02-28"})')["ok"] is False


def test_build_payload_rejects_bad_or_nonexistent_dates() -> None:
    for bad in ("2026/02/28", "20260228", "2026-02-30", "2026-13-01"):
        result = run_app_js(f'app.buildClaudeDuetCreditPayload({{used_amount: "1", expires_on: {json.dumps(bad)}}})')
        assert result["ok"] is False, bad


def test_confirm_save_defaults_true_without_window() -> None:
    assert run_app_js('app.confirmClaudeDuetCreditSave({used_amount: 1, expires_on: "2026-02-28"})') is True


def test_status_text_variants() -> None:
    assert run_app_js(f"app.claudeDuetCreditStatusText({json.dumps(NOT_OBSERVED)})") == "最終入力: 未入力"
    assert "読み込めません" in run_app_js(f"app.claudeDuetCreditStatusText({json.dumps(INVALID_CACHE)})")
    fresh = run_app_js(f"app.claudeDuetCreditStatusText({json.dumps(FRESH)})")
    assert fresh.startswith("最終入力: ")
    assert "古い可能性" not in fresh
    stale_expired = run_app_js(f"app.claudeDuetCreditStatusText({json.dumps({**FRESH, 'stale': True, 'expired': True})})")
    assert stale_expired.count("古い可能性があります") == 1
    assert "有効期限切れ" in stale_expired


# ---------------------------------------------------------------------------
# Admin screen ("/"): wiring against index.html / app.js source
# ---------------------------------------------------------------------------


def _duet_handler_source() -> str:
    js = APP_JS.read_text(encoding="utf-8")
    start = js.index('document.querySelector("#claudeDuetCreditForm")')
    end = js.index("#collectorForm", start)
    return js[start:end]


def test_handler_puts_to_duet_endpoint_after_confirming() -> None:
    handler = _duet_handler_source()
    assert '"/api/claude-duet-credit"' in handler
    assert 'method: "PUT"' in handler
    assert "confirmClaudeDuetCreditSave(built.payload)" in handler
    assert "window.confirm(" not in handler
    assert handler.index("confirmClaudeDuetCreditSave(") < handler.index("/api/claude-duet-credit")


def test_handler_disables_button_and_never_shows_raw_error_text() -> None:
    handler = _duet_handler_source()
    assert "submitButton.disabled = true" in handler
    assert "submitButton.disabled = false" in handler
    assert "finally" in handler
    assert "error.message" not in handler


def test_load_all_reads_duet_credit_and_renders_it() -> None:
    js = APP_JS.read_text(encoding="utf-8")
    assert 'api("/api/claude-duet-credit")' in js
    assert "renderClaudeDuetCredit(claudeDuetCredit);" in js


def _panel_html() -> str:
    html = INDEX_HTML.read_text(encoding="utf-8")
    start = html.index('id="claudeDuetCreditPanel"')
    end = html.index("</section>", start)
    return html[start:end]


def test_panel_is_in_limits_view_right_after_desktop_cloud_panel() -> None:
    html = INDEX_HTML.read_text(encoding="utf-8")
    duet_idx = html.index('id="claudeDuetCreditPanel"')
    section_tag = html[html.rindex("<section", 0, duet_idx) : duet_idx]
    assert 'data-view="limits"' in section_tag
    desktop_cloud_idx = html.index('id="claudeDesktopCloudUsagePanel"')
    assert desktop_cloud_idx < duet_idx
    # nothing else sits between the Desktop Cloud panel's section and the Duet panel's section
    between = html[html.index("</section>", desktop_cloud_idx) : duet_idx]
    assert between.count("<section") == 1


def test_panel_has_expected_field_ids() -> None:
    panel = _panel_html()
    for expected_id in (
        "claudeDuetCreditLastConfirmed",
        "claudeDuetCreditForm",
        "claudeDuetCreditUsedAmount",
        "claudeDuetCreditExpiresOn",
        "claudeDuetCreditNote",
        "claudeDuetCreditSubmit",
        "claudeDuetCreditResult",
    ):
        assert f'id="{expected_id}"' in panel, expected_id


def test_panel_requires_amount_and_expiry_but_not_note() -> None:
    panel = _panel_html()
    for field_id, required in (
        ("claudeDuetCreditUsedAmount", True),
        ("claudeDuetCreditExpiresOn", True),
        ("claudeDuetCreditNote", False),
    ):
        tag_start = panel.index(f'id="{field_id}"')
        tag = panel[tag_start : panel.index("/>", tag_start)]
        assert ("required" in tag) is required, field_id


def test_panel_says_manual_entry_and_has_no_default_values() -> None:
    panel = _panel_html()
    assert "自動取得ではありません" in panel
    assert "公式の取得手段がない" in panel
    assert 'value="' not in panel
    assert 'aria-live="polite"' in panel


# ---------------------------------------------------------------------------
# Out of scope: diagnostics summary and Analysis Pack must not include Duet
# ---------------------------------------------------------------------------


def _function_source(js: str, name: str) -> str:
    start = js.index(f"function {name}(")
    following = re.search(r"\n(?:async function|function|const|let|class) ", js[start + 1 :])
    end = start + 1 + following.start() if following else len(js)
    return js[start:end]


def test_diagnostics_summary_and_analysis_pack_do_not_reference_duet() -> None:
    js = APP_JS.read_text(encoding="utf-8")
    for name in (
        "diagnosticsSummaryItems",
        "renderDiagnosticsSummary",
        "analysisPackSourcesFromState",
        "analysisPackLines",
        "buildAnalysisPack",
    ):
        source = _function_source(js, name)
        assert "duet" not in source.lower(), name


def test_render_duet_credit_does_not_trigger_diagnostics_summary() -> None:
    js = APP_JS.read_text(encoding="utf-8")
    assert "renderDiagnosticsSummary" not in _function_source(js, "renderClaudeDuetCredit")
