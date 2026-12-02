"""Display acknowledgements and closed hypotheses, separate from immutable replies."""
import json

from roll.v3.storage import ensure_schema, instant, json_text

SCHEMA = """
CREATE TABLE IF NOT EXISTS research_display (
    result_id TEXT PRIMARY KEY, receipt TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS research_closed_hypothesis (
    target_id TEXT NOT NULL, purpose TEXT NOT NULL, hypothesis_id TEXT NOT NULL, record TEXT NOT NULL,
    PRIMARY KEY(target_id, purpose, hypothesis_id)
)
"""


def history(db, target_id, purpose):
    ensure_schema(db, SCHEMA)
    rows = db.execute("SELECT record FROM research_closed_hypothesis WHERE target_id=? AND purpose=? ORDER BY rowid",
                      (target_id, purpose))
    return [json.loads(row[0]) for row in rows]


def open_hypotheses(current, closed, as_of=None):
    if not current:
        return []
    ids = {r["hypothesis"]["id"] for r in closed if as_of is None or instant(r["confirmed_at"]) <= instant(as_of)}
    return [h for h in current["payload"]["hypotheses"] if h["id"] not in ids][:5]


def display_receipt(db, result_id):
    row = db.execute("SELECT receipt FROM research_display WHERE result_id=?", (result_id,)).fetchone()
    return json.loads(row[0]) if row else None


def closure_review(result, hypotheses):
    basis = {h["id"]: [] for h in hypotheses if h["status"] == "falsified"}
    if basis:
        public = result["public_input"]
        sources = {r["id"]: r for r in public["observations"] + public["materials"]
                   if r.get("source") and r.get("locator")}
        for finding in result["payload"]["findings"]:
            linked = basis.keys() & set(finding.get("hypothesis_ids", []))
            if not linked or not finding["statement"].strip():
                continue
            citations = [dict(id=ref, source=sources[ref]["source"], locator=sources[ref]["locator"])
                         for ref in finding["evidence_refs"] if ref in sources]
            if citations:
                for key in linked:
                    basis[key].append(dict(statement=finding["statement"], citations=citations))
    return dict(basis=basis, can_confirm=all(basis.values()))


def confirm(db, result, confirmed_at, fulfilled_ids, displayed_hypothesis_ids=None):
    ensure_schema(db, SCHEMA)
    result_id = result["result_id"]
    prior = display_receipt(db, result_id)
    if prior:
        return prior
    receipt = dict(result_id=result_id, confirmed_at=confirmed_at, archived_ids=[])
    head = db.execute("SELECT result_id FROM research_current WHERE target_type='stock' AND target_id=? "
                      "AND purpose=? AND scenario_id='stock_initial'", (result["target_id"], result["purpose"])).fetchone()
    if not head or head[0] != result_id:
        raise ValueError("只能确认当前已交付的个股主干，请重新查看最新依据")
    hypotheses = result["payload"]["hypotheses"]
    if displayed_hypothesis_ids is not None:
        hypotheses = open_hypotheses(result, history(db, result["target_id"], result["purpose"]))
        review = closure_review(result, hypotheses)
        if not review["can_confirm"]:
            raise ValueError("缺少已证伪假设的结案依据，请补入材料后重核")
        if review["basis"].keys() - set(displayed_hypothesis_ids):
            raise ValueError("请先查看已证伪假设的结案依据")
    for hypothesis in hypotheses:
        key = hypothesis["id"]
        if hypothesis["status"] != "falsified" and key not in fulfilled_ids:
            continue
        reason = "falsified" if hypothesis["status"] == "falsified" else "fulfilled"
        closed = dict(hypothesis=hypothesis, result_id=result_id, confirmed_at=confirmed_at, reason=reason)
        added = db.execute("INSERT OR IGNORE INTO research_closed_hypothesis VALUES (?,?,?,?)",
                           (result["target_id"], result["purpose"], key, json_text(closed)))
        if added.rowcount:
            receipt["archived_ids"].append(key)
    db.execute("INSERT INTO research_display VALUES (?,?)", (result_id, json_text(receipt)))
    return receipt
