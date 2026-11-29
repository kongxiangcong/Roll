"""Interpret provider acquisition states for the affected scenario question."""
from collections import defaultdict

from roll.v3.storage import instant


def classify_gaps(dependencies, selected, reported, as_of):
    periods = defaultdict(list)
    for row in selected:
        periods[row["series"]].append(row["period_date"])
    supplied = {g["series"]: g for g in reported}
    gaps = []
    for dep in dependencies:
        series = dep["series"]
        prior = max(periods[series], default=None)
        if prior and series not in supplied:
            continue
        status = supplied.get(series, {})
        reason = status.get("reason", "source_unconnected")
        required = dep["required"]
        gap = dict(series=series, question=dep["question"], required=required, blocking=required,
                   reason=reason, latest_period=prior)
        evidence = f"导入 {series}，口径 {dep['basis']}，单位 {dep['unit']}"
        if reason == "source_unconnected":
            fields = ("series", "period_date", "source", "locator", "unit", "basis_version", "value",
                      "disclosed_at", "received_at", "available_at")
            gap.update(treatment="block_question" if required else "limit_scope", import_fields=list(fields))
            evidence += "；JSON 观测字段：" + ", ".join(fields)
        elif reason == "fetch_failed":
            fallback = "use_dated_prior" if prior else "omit_unavailable"
            gap.update(treatment="retain_previous_result" if required else fallback, retry_next_check=True)
            evidence = f"下次检查重新获取 {series}，核验来源、所属期及最新可见版本"
        elif reason == "incomparable_basis":
            gap["treatment"] = "stop_comparison" if required else "omit_incomparable"
            evidence = f"导入覆盖断点前后的同口径 {dep['basis']} 回溯值，注明 {dep['unit']} 及口径版本"
        elif reason == "not_yet_published":
            window = status.get("expected_release_window") or dep["cadence"]
            valid_until = status.get("valid_until")
            valid = prior and (not valid_until or instant(valid_until) >= instant(as_of))
            gap.update(expected_release_window=window, blocking=bool(required and not valid),
                       treatment="use_dated_prior" if valid else "await_publication")
            evidence = f"等待 {series} 的下一期公开读数，预计发布窗口为 {window}"
        gap["required_evidence"] = status.get("required_evidence") or evidence
        gaps.append(gap)
    return gaps

def eligible_for_calculation(selected, gaps):
    """Keep every observed version in the snapshot while restricting unsupported calculations."""
    effects = {gap["series"]: gap for gap in gaps}
    eligible = []
    for row in selected:
        gap = effects.get(row["series"])
        if gap:
            treatment = gap["treatment"]
            if treatment in ("await_publication", "omit_incomparable", "limit_scope", "block_question"):
                continue
            if treatment == "stop_comparison" and row["period_date"] != gap["latest_period"]:
                continue
        eligible.append(row)
    return eligible
