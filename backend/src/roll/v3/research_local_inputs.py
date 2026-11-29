"""Expose native public ETF observations and previously imported stock documents to research."""
from collections import defaultdict
import json

from roll.v3.etf import etf_snapshot_scope, read_etf_days
from roll.v3.etf_basket import ETF_CALCULATION_VERSION, member_applies
from roll.v3.etf_basket_versions import resolve_comparison_basket
from roll.v3.market import utc_timestamp
from roll.v3.research_changes import digest
from roll.v3.research_tasks import task_database
from roll.v3.storage import database, instant


def etf_inputs(data_dir, request, scope, extension):
    """Pin only basket members with local inputs, alongside the scenario series."""
    with database(data_dir) as db:
        symbols = {r[0] for r in db.execute(
            "SELECT DISTINCT symbol FROM observation WHERE series='etf_shares' AND trade_date BETWEEN ? AND ?",
            (scope["start"], scope["end"]))}
        if not symbols:
            return {}, []
        basket = resolve_comparison_basket(db, cutoff=utc_timestamp(request["as_of"]))
    members = {m["symbol"]: m for m in basket["members"] if m["symbol"] in symbols
               and m.get("eligible_by_wide_index_type") and instant(m["known_at"]) <= instant(request["as_of"])}
    return members, etf_snapshot_scope(members, scope["start"], scope["end"], extension)


def native_flows(data_dir, snapshot, members, scope, supplied_dates):
    by_day = defaultdict(dict)
    inputs = defaultdict(list)
    for symbol, member in members.items():
        for row in read_etf_days(data_dir, snapshot, symbol=symbol, start=scope["start"], end=scope["end"],
                                 extension=snapshot["calendar_extension"]):
            day = row["trade_date"]
            if day in supplied_dates or row["flow_cny"] is None or not member_applies(member, day):
                continue
            by_day[day][symbol] = row["flow_cny"]
            for field in row["inputs"].values():
                source = field["selected"]
                if source:
                    inputs[day].append({key: source[key] for key in (
                        "seq", "symbol", "series", "trade_date", "source", "source_ref", "payload", "unit",
                        "available_at", "selected_available_at", "received_at", "available_evidence",
                    )})
    for day, flows in sorted(by_day.items()):
        evidence = inputs[day]
        seq = max(row["seq"] for row in evidence)
        visible = max(row["selected_available_at"] for row in evidence)
        yield dict(series="market:etf_flow", period_date=day, id="etf-" + digest([r["seq"] for r in evidence]),
                   seq=seq, symbol="CN", basis_version=ETF_CALCULATION_VERSION,
                   unit="元", source="Roll 宽基 ETF 报表", locator=", ".join(r["source_ref"] for r in evidence),
                   available_at=visible, selected_available_at=visible, disclosed_at=None,
                   received_at=max(row["received_at"] for row in evidence), inputs=evidence,
                   value={"flows_cny": flows}, content_hash=digest(evidence))


def imported_documents(data_dir, symbol):
    with task_database(data_dir) as db:
        documents = db.execute("""
            SELECT DISTINCT material.value FROM research_task,
                json_each(manifest, '$.materials') AS material
            WHERE json_extract(manifest, '$.symbol')=? AND json_extract(material.value, '$.encoding')='utf-8'
        """, (symbol,))
        return [{**item, "excerpt": item["content"]} for item in (json.loads(r[0]) for r in documents)]
