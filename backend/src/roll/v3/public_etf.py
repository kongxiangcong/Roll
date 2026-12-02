"""Collect the native share and NAV inputs to the frozen wide-index flow estimate."""
from roll.market.calendar import extended_sessions
from roll.v3.etf import previous_etf_session
from roll.v3.etf_basket import member_applies
from roll.v3.etf_basket_versions import resolve_comparison_basket
from roll.v3.etf_sources import fetch_etf_fields
from roll.v3.market import available_dates, utc_timestamp
from roll.v3.storage import database, instant


def collect_etf(request, *, client, clock, data_dir):
    options = request.get("etf") or {}
    days = request["missing_sessions"].get("market:etf_flow", [])
    cutoff = request["as_of"]
    with database(data_dir) as db:
        extension = extended_sessions(db)
        current = resolve_comparison_basket(db, cutoff=utc_timestamp(cutoff))
        plans = [(current, days, False)]
        if options.get("trade_date"):
            selected = resolve_comparison_basket(db, cutoff=utc_timestamp(cutoff),
                                                 version=options.get("basket_version"))
            plans.append((selected, [options["trade_date"]], True))
    missing = {"etf_shares": {}, "etf_nav": {}}
    for basket, plan_days, report in plans:
        previous = {day: previous_etf_session(day, extension) for day in plan_days}
        for member in basket["members"]:
            if not report and not member["eligible_by_wide_index_type"]:
                continue
            if instant(member["known_at"]) > instant(cutoff):
                continue
            symbol = member["symbol"]
            applicable = {day for day in plan_days if member_applies(member, day)}
            share_days = applicable | {previous[d] for d in applicable if previous[d]}
            for series, expected in (("etf_shares", share_days), ("etf_nav", applicable)):
                if not expected:
                    continue
                cached = available_dates(data_dir, series=series, symbol=symbol, start=min(expected),
                                         end=max(expected), as_of=cutoff, use_mode=request["purpose"])
                if report and options.get("refresh"):
                    cached.clear()
                if refresh := request.get("refresh_range"):
                    cached = {day for day in cached if not refresh[0] <= day <= refresh[1]}
                missing[series].setdefault(symbol, set()).update(expected - cached)

    observations, problems = [], set()
    for source, series, _, rows, gaps in fetch_etf_fields(client, missing, clock=clock):
        observations.extend(rows)
        problems.update((source, series, item["error"]) for item in gaps)
    gaps = []
    if problems:
        errors = "、".join(f"{source}/{series} {message}" for source, series, message in sorted(problems))
        disconnected = all(message == "FUYAO_API_KEY 未配置" for _, _, message in problems)
        gaps.append(dict(series="market:etf_flow", reason="source_unconnected" if disconnected else "fetch_failed",
                         required_evidence=f"核对交易所份额与同日单位净值：{errors}"))
    return {"native_observations": observations, "gaps": gaps}
