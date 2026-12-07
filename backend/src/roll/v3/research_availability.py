"""Visibility of one observed version inside a research-purpose snapshot."""
import json

from roll.v3.market import LEGACY_RESEARCH_RULES, LIVE_RUN, STRICT_HISTORICAL_AS_OF, utc_timestamp
from roll.v3.storage import session_time

RECONSTRUCTION_NOTICE = (
    "重建研究口径。历史可得性假设和后续修订可能影响读数。模型记忆可能污染定性判断，"
    "仅供案例复盘、流水线回归或提示词调试，严禁进入量化策略回测或预测胜率统计检验。"
)


def version_hash(content_hash, row):
    from roll.v3.research_changes import digest

    evidence = [row.get(key) for key in ("disclosed_at", "available_evidence", "availability_assumption",
                                         "assumed_available_at", "approved_window")]
    available = row.get("available_at")
    if available:
        available = utc_timestamp(available)
        disclosed = row.get("disclosed_at")
        release = utc_timestamp(session_time(disclosed, 15, 5) if len(disclosed) == 10 else disclosed) if disclosed else None
        receipt = utc_timestamp(row["received_at"])
        if available == receipt or (release and available == max(release, receipt)):
            available = "on_receipt"
    return digest([content_hash, bool(row.get("reconstruction_only")), available, evidence])


def research_visible_at(row, snapshot):
    payload = json.loads(row["payload"])
    disclosed = payload.get("disclosed_at")
    if disclosed:
        disclosed = utc_timestamp(session_time(disclosed, 15, 5) if len(disclosed) == 10 else disclosed)
    mode = snapshot["use_mode"]
    actual = row["received_at"]
    available = row["available_at"]
    if mode == STRICT_HISTORICAL_AS_OF:
        if not (available and disclosed and row["available_evidence"]) or row["reconstruction_only"]:
            return None
        return max(disclosed, actual, available)
    if mode == LIVE_RUN:
        # Native price/industry imports use receipt as their live consumption time.
        # Normalized scenario feeds carry their own explicit availability contract.
        if (not available and snapshot.get("selection_rules_version") != LEGACY_RESEARCH_RULES
                and row["series"] in ("daily_bar", "stock:turnover_rate", "adjustment_factor", "industry_membership")
                and "scenario_unit" not in payload):
            available = actual
        if row["reconstruction_only"] or not available:
            return None
        return max(t for t in (actual, available, disclosed) if t)
    if actual > snapshot["requested_at"]:
        return None
    window = payload.get("approved_window")
    if window and not window[0] <= row["trade_date"] <= window[1]:
        return None
    assumed = row["assumed_available_at"] if window and row["availability_assumption"] else None
    at = assumed or (available if row["available_evidence"] else None)
    if actual > snapshot["as_of"] and not assumed:
        return None
    return max(t for t in (disclosed, at or actual) if t)
