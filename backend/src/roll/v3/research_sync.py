"""One public acquisition batch followed by local, deterministic workbench reads."""
from roll.v3.decision_controls import conditions
from roll.v3.etf_basket import build_etf_daily_report
from roll.v3.etf_observations import DISCLOSURE_SERIES, ETF_SERIES
from roll.v3.industry import build_industry_report
from roll.v3.market import append_observations, read_snapshot
from roll.v3.overview import build_market_watchlist, tracked_symbols
from roll.v3.research_local_inputs import imported_documents
from roll.v3.research_materials import material_records
from roll.v3.research_series import _selection, _public_rows, _observation_records, acquire_series, series_request, storage_key
from roll.v3.review import DecisionLedger
from roll.v3.storage import database, timestamp


def _sync_dependencies(service):
    by_series = {}
    for scenario_id in ("market_long", "market_mid", "market_short"):
        for dep in service.scenarios[scenario_id].dependencies:
            by_series.setdefault(dep["series"], dep)
    return list(by_series.values())


def _materials_for(materials, request):
    return [item for item in materials if item.get("scenario_id") == request["scenario_id"]
            and item.get("target_id", request["target_id"]) == request["target_id"]]


def prepare_sync(service, request, *, acquire=True, completion_clock=None):
    path = service.data_dir
    symbols = tracked_symbols(path, as_of=request["as_of"])
    request = {**request, "target_type": "market", "scenario_id": "global_sync", "intent": "sync",
               "watch_symbols": symbols, "native_series": ["daily_bar", "adjustment_factor", "industry_index",
                       "industry_membership", *ETF_SERIES, *DISCLOSURE_SERIES, "announcement"]}
    deps = _sync_dependencies(service)
    names, batch = {}, {}
    try:
        if acquire and service.provider:
            incoming, names = series_request(path, deps, request)
            batch = acquire_series(service.provider, incoming, path, names)
    except (OSError, TimeoutError) as error:
        batch = {"gaps": [dict(series=dep["series"], reason="fetch_failed",
                               required_evidence=f"重新获取 {dep['series']}（{type(error).__name__}）") for dep in deps]}
    cutoff = timestamp(completion_clock()) if completion_clock else request["as_of"]
    if completion_clock:
        request = {**request, "requested_at": cutoff}
    rows = batch.get("observations", [])
    for row in rows:
        if row["series"].startswith("industry:") or row.get("symbol") in symbols:
            series, symbol = storage_key(row["series"], row.get("symbol", request["target_id"]))
            names[series, symbol.upper()] = row["series"]
    records = _observation_records(rows, request["target_id"], names)
    materials = batch.get("materials", [])
    for symbol in symbols:
        disclosure = imported_documents(path, symbol)
        disclosure.extend(item for item in materials if (item.get("target_id") or item.get("symbol")) == symbol)
        if disclosure:
            _, stock_materials, _ = material_records(
                {**request, "target_type": "stock", "target_id": symbol}, {"materials": disclosure})
            records.extend(stock_materials)
            catalog_ids = {r["item_id"] for r in stock_materials}
            for item in disclosure:
                document_id = item.get("document_id") or item.get("url")
                if document_id and document_id not in catalog_ids:
                    records.append(dict(series="announcement", symbol=symbol, item_id=document_id,
                                        trade_date=item.get("period_date") or item["received_at"][:10],
                                        source=item["source"], source_ref=item["locator"], received_at=item["received_at"],
                                        available_at=item.get("available_at", item["received_at"]),
                                        available_evidence=item.get("available_evidence"),
                                        payload=dict(title=item["title"], disclosed_at=item.get("disclosed_at"),
                                                     metadata_only=True)))
    ingestion = append_observations(path, [*batch.get("native_observations", []), *records])
    ingestion["appended"] += batch.get("segment_appended", 0)
    etf_options = {k: v for k, v in (request.get("etf") or {}).items() if k in ("trade_date", "basket_version")}
    watchlist = build_market_watchlist(path, as_of=cutoff)
    ledger = DecisionLedger(path)
    open_conditions = {symbol: conditions(path, "real", symbol, at=cutoff) for symbol in symbols}
    followups = {symbol: ledger.research_followups(symbol, as_of=cutoff) for symbol in symbols}
    status = {symbol: {**service.stock_status(symbol, as_of=cutoff, purpose=request["purpose"]),
                       "has_open_condition": bool(open_conditions[symbol]), "has_followup": bool(followups[symbol])}
              for symbol in symbols}
    # Use the same cutoff and visibility rules as the research read. Include empty declared series.
    with database(path) as db:
        scope = [dict(series=r[0], symbol=r[1], start=r[2], end=cutoff[:10]) for r in db.execute(
            "SELECT series,symbol,min(trade_date) FROM observation WHERE series='daily_bar' AND trade_date<=? "
            "GROUP BY series,symbol", (cutoff[:10],))]
    covered = {(w["series"], w["symbol"]) for w in scope}
    for dep in deps:
        series, symbol = storage_key(dep["series"], request["target_id"])
        if (series, symbol) not in covered:
            scope.append(dict(series=series, symbol=symbol, start=dep.get("history_start") or "1990-01-01", end=cutoff[:10]))
            covered.add((series, symbol))
    selection = _selection(path, {**request, "as_of": cutoff}, scope)
    view = read_snapshot(path, selection, series=None)
    coverage = view["coverage"]
    mapping = {storage_key(dep["series"], request["target_id"]): dep["series"] for dep in deps}
    market_rows, _ = _public_rows({"observations": [r for r in view["observations"]
        if (r["series"], r["symbol"]) in mapping]}, mapping, None)
    from roll.v3.research_horizons import CREDIT, DEMAND, calculate_mid, calculate_long
    from roll.v3.research_short import calculate_short
    monthly = calculate_mid(market_rows)["series"]
    core_depth = {key: dict(periods=monthly.get(key, {}).get("comparable_months", 0), threshold=12,
                            sufficient=monthly.get(key, {}).get("comparable_months", 0) >= 12)
                  for key in (CREDIT, DEMAND)}
    long_depth = calculate_long(market_rows).get("depth", {
        key: dict(periods=0, threshold=n, sufficient=False)
        for key, n in (("erp_current", 1), ("erp_change", 2), ("erp_seven_years", 84))})
    short_depth = calculate_short(market_rows, selection["calendar_extension"]).get("depth", {})
    metric_depth = {**core_depth, **long_depth, **short_depth}
    reports = dict(coverage=coverage, metric_depth=metric_depth, coverage_max_seq=selection["max_seq"], source_receipts=batch.get("source_receipts", []), ingestion=ingestion, watchlist=watchlist, industry=build_industry_report(path, as_of=cutoff),
                   etf=build_etf_daily_report(path, as_of=cutoff, **etf_options), conditions=open_conditions, followups=followups,
                   stock_status=status)

    def prefetched(layer):
        wanted = {d["series"] for d in layer["dependencies"]}
        return {"gaps": batch.get("gaps", []), "materials": _materials_for(materials, layer),
                "source_receipts": [r for r in batch.get("source_receipts", []) if r["series"] in wanted]}

    return reports, prefetched
