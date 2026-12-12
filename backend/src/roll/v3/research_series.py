"""Fetch public series and freeze selections using the market observation ledger."""
from datetime import date, timedelta
from hashlib import sha256
import json

from roll.market.calendar import extended_sessions, lookback_sessions

from roll.v3.market import (
    RESEARCH_SELECTION_RULES, append_observations, persist_snapshot, prepare_snapshot, read_snapshot, utc_timestamp,
)
from roll.v3.storage import database, instant, timestamp
from roll.v3.research_local_inputs import etf_inputs, imported_documents, native_flows
from roll.v3.etf_observations import ETF_SERIES
from roll.v3.research_materials import material_records
from roll.v3.research_availability import version_hash
from roll.v3.research_horizons import CN10Y, PE


def storage_key(series, target_id):
    if series.startswith(("index:", "industry:")):
        return "daily_bar", series.split(":", 1)[1]
    if series.startswith("macro:"):
        return series, "CN"
    return series, target_id


def series_request(data_dir, dependencies, request):
    end = instant(request["as_of"]).date()
    scope = []
    names = {}
    for dep in dependencies:
        series, symbol = storage_key(dep["series"], request["target_id"])
        window = dep["window"]
        days = dep.get("lookback_days", window * 2 + 7 if isinstance(window, int) else 380)
        scope.append(dict(series=series, symbol=symbol, start=dep.get("history_start") or str(end - timedelta(days=days)), end=str(end)))
        names[series, symbol.upper()] = dep["series"]
    if not scope and request["target_type"] == "stock":
        scope.append(dict(series="research_material:stock", symbol=request["target_id"],
                          start=str(end - timedelta(days=1100)), end=str(end)))
    initial = _selection(data_dir, request, scope)
    existing = read_snapshot(data_dir, initial, series=None)["observations"]
    available = {(r["series"], r["symbol"], r["trade_date"]) for r in existing
                 if not (r["series"] == "market:breadth" and r["payload"].get("scenario_value", {}).get("partial"))}
    missing = {}
    refresh = request.get("refresh_range")
    for dep, window in zip(dependencies, scope):
        if dep["series"] in (PE, CN10Y):
            history = [r for r in existing if r["series"] == dep["series"]
                       and r["payload"].get("queried_history_start")]
            if history and min(r["payload"]["queried_history_start"] for r in history) <= window["start"]:
                first = min(r["trade_date"] for r in history)
                days = lookback_sessions(str(end), (end - date.fromisoformat(first)).days + 1,
                                         initial["calendar_extension"])
                # Before the local exchange calendar starts, the paired source supplies observed dates.
                paired = {r["trade_date"] for r in existing if r["series"] in (PE, CN10Y)}
                known = {r["trade_date"] for r in history}
                missing[dep["series"]] = sorted(d for d in paired.union(days) - known
                                                 if first <= d <= window["end"])
            continue
        if "交易日" not in dep["cadence"]:
            continue
        required = lookback_sessions(str(end), dep["window"], initial["calendar_extension"])
        missing[dep["series"]] = sorted(d for d in required if
            (window["series"], window["symbol"].upper(), d) not in available or
            (refresh and refresh[0] <= d <= refresh[1]))
    covered_periods = {
        dep["series"]: sorted({date for series, symbol, date in available
                                if (series, symbol) == (window["series"], window["symbol"].upper())})
        for dep, window in zip(dependencies, scope) if "交易日" not in dep["cadence"]
    }
    return {**request, "dependencies": dependencies, "scope": scope,
            "missing_sessions": missing, "covered_periods": covered_periods,
            "revision_periods": {key: days[-3:] for key, days in covered_periods.items()}}, names


def acquire_series(provider, request, data_dir, names):
    if not provider:
        return {}
    if not hasattr(provider, "acquire"):
        return provider(request)
    appended = 0

    def commit(rows, *, native=False):
        nonlocal appended
        records = rows if native else _observation_records(rows, request["target_id"], names)
        appended += append_observations(data_dir, records)["appended"]

    batch = provider.acquire(request, commit)
    return {**batch, "segment_appended": appended}


def ensure_series_ready(data_dir, dependencies, request, provider, *, completion_clock=None):
    if request["target_type"] == "stock" and request.get("disclosures_only"):
        dependencies = []
    incoming, names = series_request(data_dir, dependencies, request)
    scope = incoming["scope"]
    end = instant(request["as_of"]).date()
    try:
        local_only = request.get("evidence_only") and not request.get("disclosures_only")
        response = {} if local_only else acquire_series(provider, incoming, data_dir, names)
    except (OSError, TimeoutError) as error:
        response = {"gaps": [dict(series=d["series"], reason="fetch_failed",
                                  required_evidence=f"重新获取 {d['series']}（{type(error).__name__}）")
                             for d in dependencies or [{"series": "stock:financial_disclosure"}]]}
    freeze_field = "as_of"
    if request["purpose"] == "RECONSTRUCTED_RESEARCH":
        # Preserve the click time in the request log. The snapshot can use receipts
        # acquired during this reconstruction while its historical cutoff stays fixed.
        request = dict(request)
        freeze_field = "requested_at"
    if completion_clock:
        request[freeze_field] = timestamp(completion_clock())
    if native := response.get("native_observations"):
        append_observations(data_dir, native)
    if request["target_type"] == "stock":
        response = {**response, "materials": [*imported_documents(data_dir, request["target_id"]),
                                              *response.get("materials", []),
                                              *request.get("followup", {}).get("materials", [])]}
        # Select memberships by purpose/cutoff before asking for each historical index.
        members = [r for r in response.get("observations", []) if r["series"] == "industry_membership"]
        append_observations(data_dir, _observation_records(members, request["target_id"], names))
        selected = read_snapshot(data_dir, _selection(data_dir, request, scope),
                                 series="industry_membership")["observations"]
        quote_scope = next((w for w in scope if w["series"] == "daily_bar" and w["symbol"] == request["target_id"]), None)
        codes = {r["payload"]["index_symbol"] for r in selected if quote_scope and r["payload"].get("index_symbol")
                 and (r["payload"].get("effective_end") or str(end)) >= quote_scope["start"]}
        sector_deps = []
        for code in sorted(codes):
            dep = {**next(d for d in dependencies if d["series"] == "daily_bar"),
                   "series": "industry:" + code, "question": "个股相对行业表现", "required": False,
                   "unit": "点", "basis": "历史所属申万行业指数"}
            sector_deps.append(dep)
            scope.append({**quote_scope, "symbol": code})
            names["daily_bar", code.upper()] = dep["series"]
        if sector_deps:
            dependencies = [*dependencies, *sector_deps]
            extra = _fetch_industry_windows(data_dir, request, sector_deps, scope[-len(sector_deps):],
                                           response.get("observations", []), None if local_only else provider)
            response = {**response, "observations": [*response.get("observations", []), *extra.get("observations", [])],
                        "gaps": [*response.get("gaps", []), *extra.get("gaps", [])]}
    elif request["target_type"] == "industry":
        target = request["target_id"]
        with database(data_dir) as db:
            candidates = {r[0] for r in db.execute("""SELECT DISTINCT symbol FROM observation
                WHERE series='industry_membership' AND json_extract(payload,'$.index_symbol')=?""", (target,))}
        candidates.update(r["symbol"] for r in response.get("observations", []) if
                          r["series"] == "industry_membership" and r["value"].get("index_symbol") == target)
        for member in sorted(candidates):
            scope.append(dict(series="industry_membership", symbol=member, start="1900-01-01", end=str(end)))
            names["industry_membership", member.upper()] = "industry_membership"
    if completion_clock:
        request[freeze_field] = timestamp(completion_clock())
    records = _observation_records(response.get("observations", []), request["target_id"], names)
    material_series, material_rows, unreadable = material_records(
        {**request, "requested_at": request["as_of"]} if completion_clock and request["purpose"] == "LIVE_RUN" else request, response)
    scope.append(dict(series=material_series, symbol=request["target_id"],
                      start=min(w["start"] for w in scope), end=str(end)))
    append_observations(data_dir, records + material_rows)
    selection = _selection(data_dir, request, scope)
    members = {}
    if request["scenario_id"] == "market_short":
        flow_scope = next(w for w in scope if w["series"] == "market:etf_flow")
        members, native_scope = etf_inputs(data_dir, request, flow_scope, selection["calendar_extension"])
        selection["scope"].extend(native_scope)
    snapshot = persist_snapshot(data_dir, selection)
    view = read_snapshot(data_dir, snapshot, series=None)
    selected, materials = _public_rows(view, names, material_series)
    if members:
        supplied = {row["period_date"] for row in selected if row["series"] == "market:etf_flow"}
        selected.extend(native_flows(data_dir, snapshot, members, flow_scope, supplied))
    if request["target_type"] == "stock":
        selected = [r for r in selected if r["series"] != "daily_bar" or raw_price_basis(r)]
    if request["target_type"] == "industry":
        selected = [r for r in selected if r["series"] != "industry_membership"
                    or r["value"].get("index_symbol") == request["target_id"]]
    from roll.v3.research_gaps import classify_gaps, eligible_for_calculation

    gaps = classify_gaps(dependencies, selected, response.get("gaps", []), request["as_of"])
    if request["target_type"] == "stock":
        from roll.v3.research_stock import disclosure_gap
        for failure in response.get("gaps", []):
            if failure["series"] == "stock:financial_disclosure":
                gaps.append({**disclosure_gap(), **failure, "treatment": "use_dated_prior" if materials else "omit_unavailable",
                             "latest_period": max((m.get("period_date") or m.get("disclosed_at") for m in materials
                                                   if m.get("period_date") or m.get("disclosed_at")), default=None)})
    return snapshot, selected, view["coverage"], {**response, "gaps": gaps + unreadable,
                                                "calculation_rows": eligible_for_calculation(selected, gaps),
                                                "materials": sorted(materials, key=lambda m: m["id"])}


def _fetch_industry_windows(data_dir, request, dependencies, scope, received, provider):
    if not provider:
        return {}
    selection = _selection(data_dir, request, scope)
    view = read_snapshot(data_dir, selection, series="daily_bar")
    days = lookback_sessions(scope[0]["end"], dependencies[0]["window"], selection["calendar_extension"])
    refresh = request.get("refresh_range")
    missing = {}
    for dep, window in zip(dependencies, scope):
        existing = {r["trade_date"] for r in view["observations"] if r["symbol"] == window["symbol"]}
        supplied = {r["period_date"] for r in received if
                    storage_key(r["series"], r.get("symbol", request["target_id"])) == ("daily_bar", window["symbol"])}
        missing[dep["series"]] = [d for d in days if d not in supplied and
                                   (d not in existing or (refresh and refresh[0] <= d <= refresh[1]))]
    if not any(missing.values()):
        return {}
    try:
        response = provider({**request, "dependencies": dependencies, "scope": scope,
                             "missing_sessions": missing, "revision_periods": {}})
    except (OSError, TimeoutError) as error:
        return {"gaps": [dict(series=d["series"], reason="fetch_failed", required_evidence=f"重新获取行业指数（{type(error).__name__}）")
                         for d in dependencies]}
    if native := response.get("native_observations"):
        append_observations(data_dir, native)
    return {**response, "observations": [r for r in response.get("observations", [])
                                         if storage_key(r["series"], r.get("symbol", request["target_id"])) in
                                         {("daily_bar", w["symbol"]) for w in scope}]}


def raw_price_basis(row):
    basis = " ".join(str(field).lower() for field in
                     (row["basis_version"], row["value"].get("price_basis"), row["value"].get("adjustment")))
    return not any(label in basis for label in ("qfq", "hfq", "前复权", "后复权", "forward_adjusted", "back_adjusted"))


def _selection(data_dir, request, scope):
    selection = prepare_snapshot(data_dir, as_of=request["as_of"], use_mode=request["purpose"], scope=scope)
    if request.get("target_type") == "stock":
        # Excerpts of one identified disclosure differ across renderings. Freeze
        # their precedence in this snapshot, including the combined original and mirror.
        selection["source_priority"] = [*selection["source_priority"], "巨潮资讯、新浪财经公开报告正文",
            "巨潮资讯", "新浪财经公开报告正文（巨潮资讯公告目录）", "Investoday 公告原文摘录"]
    selection.update(selection_rules_version=RESEARCH_SELECTION_RULES, requested_at=utc_timestamp(request["requested_at"]))
    with database(data_dir) as db:
        selection["calendar_extension"] = sorted(day for day in extended_sessions(db) if day <= max(s["end"] for s in scope))
    return selection


def _observation_records(observations, target_id, names):
    records = []
    for row in observations:
        series, symbol = storage_key(row["series"], row.get("symbol", target_id))
        if row["series"] == "daily_bar" and not row.get("symbol") and names.get((series, symbol.upper()), "").startswith("industry:"):
            continue
        if (series, symbol.upper()) not in names:
            continue
        quality = row.get("quality", "usable")
        withdrawn = row.get("withdrawn", False)
        semantic = [row["unit"], row["basis_version"], row["value"], row.get("revision"), quality, withdrawn]
        content_hash = sha256(json.dumps(semantic, ensure_ascii=False, sort_keys=True,
                                         separators=(",", ":")).encode()).hexdigest()
        version = version_hash(content_hash, row)
        native_unit = row["unit"]
        if series in ("daily_bar", "industry_membership", "adjustment_factor") and not isinstance(native_unit, dict):
            native_unit = {"price": native_unit} if series == "daily_bar" else {}
        records.append(dict(series=series, symbol=symbol, trade_date=row["period_date"],
                            semantic_hash=version, revision=row.get("revision"), quality=quality,
                            withdrawn=withdrawn, reconstruction_only=row.get("reconstruction_only", False),
                            source=row["source"], source_ref=row["locator"], received_at=row["received_at"],
                            available_at=row.get("available_at"), available_evidence=row.get("available_evidence"),
                            availability_assumption=row.get("availability_assumption"),
                            assumed_available_at=row.get("assumed_available_at"),
                            unit=native_unit, payload={**(row["value"] if series in ("daily_bar", "industry_membership", "adjustment_factor") else
                            {"scenario_value": row["value"]}),
                            **({"release_period": row["release_period"]} if "release_period" in row else {}),
                            **({"queried_history_start": row["queried_history_start"]} if "queried_history_start" in row else {}),
                            "scenario_unit": row["unit"], "approved_window": row.get("approved_window"), "content_hash": content_hash, "version_hash": version,
                            "basis_version": row["basis_version"], "disclosed_at": row.get("disclosed_at")}))
    return records


def public_value(payload):
    if "scenario_value" in payload:
        return payload["scenario_value"]
    return {k: v for k, v in payload.items() if k not in (
        "basis_version", "disclosed_at", "approved_window", "content_hash", "version_hash", "scenario_unit")}


def _public_rows(view, names, material_series):
    selected = []
    materials = []
    for row in view["observations"]:
        payload = row["payload"]
        if row["series"] in ETF_SERIES:
            continue
        if row["series"] == material_series:
            materials.append({**payload, "available_at": row["available_at"],
                              "selected_available_at": row["selected_available_at"]})
            continue
        selected.append(dict(seq=row["seq"], symbol=row["symbol"], id=f"obs-{row['seq']}", series=names[row["series"], row["symbol"]],
                             period_date=row["trade_date"], source=row["source"], locator=row["source_ref"],
                             value=public_value(payload), unit=payload.get("scenario_unit", row["unit"]),
                             basis_version=payload.get("basis_version", row["revision"] or "native"),
                             disclosed_at=payload.get("disclosed_at"), available_at=row["available_at"],
                             content_hash=payload.get("content_hash"), approved_window=payload.get("approved_window"), available_evidence=row["available_evidence"],
                             availability_assumption=row["availability_assumption"], selected_available_at=row["selected_available_at"],
                             received_at=row["received_at"], supersedes_seq=row["supersedes_seq"]))
    return selected, materials
