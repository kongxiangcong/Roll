"""Read recheck notices directly from committed public observation versions."""
from roll.v3.market import _SCHEMA as MARKET_SCHEMA, utc_timestamp
from roll.v3.research_availability import research_visible_at
from roll.v3.research_series import storage_key
from roll.v3.storage import ensure_schema


def stock_status(service, symbol, as_of, purpose):
    previous = service.current(symbol, "stock_initial", purpose, target_type="stock", as_of=as_of)
    frozen = previous["public_input"]["snapshot"] if previous else None
    consumed = frozen["max_seq"] if frozen else 0
    tags = {tag for h in service.active_hypotheses(symbol, purpose, as_of=as_of) for tag in h["depends_on"]}
    keys = {storage_key(tag, symbol): tag for tag in tags if tag.startswith(("industry:", "macro:"))}
    keys.update({(series, symbol): "disclosure" for series in ("research_material:stock", "announcement")})
    selection = dict(use_mode=purpose, requested_at=utc_timestamp(service.clock()), as_of=utc_timestamp(as_of))
    updates = {}
    with service.database() as db:
        ensure_schema(db, MARKET_SCHEMA)
        for (series, target), tag in keys.items():
            candidates = db.execute(
                "SELECT * FROM observation WHERE series=? AND symbol=? AND trade_date<=? AND "
                "(seq>? OR available_at>? OR received_at>?) ORDER BY seq",
                (series, target, as_of[:10], consumed, frozen["as_of"] if frozen else "",
                 frozen["as_of"] if frozen else ""))
            for row in candidates:
                visible = research_visible_at(row, selection)
                if visible and visible <= selection["as_of"] and (row["seq"] > consumed or visible > frozen["as_of"]):
                    updates[tag] = row["seq"]
    return dict(target_id=symbol, consumed_waterline=consumed, updates=updates,
                stale_by_upstream=any(tag in tags for tag in updates), new_disclosure="disclosure" in updates)


def upstream_dependencies(service, hypotheses):
    tags = {tag for hypothesis in hypotheses for tag in hypothesis["depends_on"]}
    return [{**dep, "required": False} for dep in service.scenarios["market_mid"].dependencies
            if dep["series"] in tags]


def unchanged_new_dependencies(previous, dependencies, rows):
    """A tag first declared by the parent only triggers recheck on a later visible version."""
    public = previous["public_input"]
    known = {row["series"] for row in public["observations"]} | {gap["series"] for gap in public["gaps"]}
    new_tags = {dep["series"] for dep in dependencies} - known
    cutoff = public["snapshot"]["as_of"]
    waterline = public["snapshot"]["max_seq"]
    for row in rows:
        if row["seq"] > waterline or row["selected_available_at"] > cutoff:
            new_tags.discard(row["series"])
    return new_tags
