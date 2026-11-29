"""Display acknowledgements and closed hypotheses, separate from immutable replies."""
import json

from roll.v3.storage import ensure_schema, json_text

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


def confirm(db, result, confirmed_at, fulfilled_ids):
    ensure_schema(db, SCHEMA)
    result_id = result["result_id"]
    prior = db.execute("SELECT receipt FROM research_display WHERE result_id=?", (result_id,)).fetchone()
    if prior:
        return json.loads(prior[0])
    receipt = dict(result_id=result_id, confirmed_at=confirmed_at, archived_ids=[])
    if result["target_type"] == "stock" and result["thread_kind"] == "canonical":
        for hypothesis in result["payload"]["hypotheses"]:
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
