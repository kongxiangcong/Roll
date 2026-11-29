"""Persist research deliveries and order canonical heads by frozen inputs."""
import json

from roll.v3.storage import json_text


def promote(db, result):
    key = (result["target_type"], result["target_id"],
           "stock_initial" if result["target_type"] == "stock" else result["scenario_id"], result["purpose"])
    current = db.execute("SELECT result_id FROM research_current WHERE target_type=? AND target_id=? "
                         "AND scenario_id=? AND purpose=?", key).fetchone()
    if current:
        def generation(result_id):
            return tuple(db.execute("""
                SELECT s.as_of, s.max_seq, s.rowid, t.rowid FROM research_result r
                JOIN data_snapshot s USING(snapshot_id)
                JOIN research_attempt a USING(attempt_id) JOIN research_task t ON t.task_id=a.task_id
                WHERE r.result_id=?
            """, (result_id,)).fetchone())
        if generation(current[0]) >= generation(result["result_id"]):
            return
    db.execute("INSERT OR REPLACE INTO research_current VALUES (?,?,?,?,?)", (*key, result["result_id"]))


def log_check(db, check):
    db.execute("INSERT INTO research_sync_log VALUES (?,?)", (check["check_id"], json_text(check)))


def canonical_hit(db, base, *, insufficient=False, parent=None):
    # A gap receipt belongs to the effective version it offered for reference.
    condition = "attempt_id IS NULL AND parent_result_id IS ?" if insufficient else "attempt_id IS NOT NULL"
    args = [base[k] for k in ("target_type", "target_id", "scenario_id", "purpose", "reuse_key")]
    if insufficient:
        args.append(parent)
    row = db.execute("SELECT record FROM research_result WHERE target_type=? AND target_id=? "
                     "AND scenario_id=? AND purpose=? AND thread_kind='canonical' AND reuse_key=? "
                     f"AND {condition} AND json_extract(record,'$.public_input.snapshot.as_of')<="
                     "(SELECT as_of FROM data_snapshot WHERE snapshot_id=?) ORDER BY rowid DESC LIMIT 1",
                     (*args, base["snapshot_id"])).fetchone()
    return json.loads(row[0]) if row else None


def in_flight(db, receipt):
    if receipt["thread_kind"] == "canonical":
        row = db.execute("""
            SELECT receipt FROM research_attempt WHERE json_extract(receipt,'$.reuse_key')=?
            AND json_extract(receipt,'$.purpose')=? AND json_extract(receipt,'$.target_type')=?
            AND json_extract(receipt,'$.thread_kind')='canonical'
            AND (SELECT as_of FROM data_snapshot WHERE snapshot_id=json_extract(receipt,'$.snapshot_id'))
                <= (SELECT as_of FROM data_snapshot WHERE snapshot_id=?)
            AND json_extract(receipt,'$.status') IN ('pending','running','cancelling')
            ORDER BY rowid DESC LIMIT 1
        """, (receipt["reuse_key"], receipt["purpose"], receipt["target_type"], receipt["snapshot_id"])).fetchone()
    else:
        row = db.execute("SELECT receipt FROM research_attempt WHERE task_id=? AND json_extract(receipt,'$.status') "
                         "IN ('pending','running','cancelling') ORDER BY rowid DESC LIMIT 1", (receipt["task_id"],)).fetchone()
    return json.loads(row[0]) if row else None


SCHEMA = """
CREATE TABLE IF NOT EXISTS research_result (
    result_id TEXT PRIMARY KEY, schema_version TEXT NOT NULL, target_type TEXT NOT NULL,
    target_id TEXT NOT NULL, scenario_id TEXT NOT NULL, purpose TEXT NOT NULL, thread_kind TEXT NOT NULL,
    reuse_key TEXT NOT NULL, snapshot_id TEXT NOT NULL, attempt_id TEXT, parent_result_id TEXT,
    delivered_at TEXT NOT NULL, basis_date TEXT, record TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS research_followup_result (
    result_id TEXT PRIMARY KEY, schema_version TEXT NOT NULL, target_type TEXT NOT NULL,
    target_id TEXT NOT NULL, scenario_id TEXT NOT NULL, purpose TEXT NOT NULL, thread_kind TEXT NOT NULL,
    reuse_key TEXT NOT NULL, snapshot_id TEXT NOT NULL, attempt_id TEXT, parent_result_id TEXT,
    delivered_at TEXT NOT NULL, basis_date TEXT, record TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS research_current (
    target_type TEXT, target_id TEXT, scenario_id TEXT, purpose TEXT, result_id TEXT NOT NULL,
    PRIMARY KEY (target_type,target_id,scenario_id,purpose)
);
CREATE TABLE IF NOT EXISTS research_sync_receipt (request_id TEXT PRIMARY KEY, record TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS research_sync_log (
    check_id TEXT PRIMARY KEY, record TEXT NOT NULL
)
"""


def archive(db, result):
    keys = ("result_id", "schema_version", "target_type", "target_id", "scenario_id", "purpose", "thread_kind",
            "reuse_key", "snapshot_id", "attempt_id", "parent_result_id", "delivered_at", "basis_date")
    table = collection(result["thread_kind"])
    db.execute(f"INSERT INTO {table} VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (*[result[k] for k in keys], json_text(result)))


def collection(thread_kind):
    if thread_kind == "canonical":
        return "research_result"
    if thread_kind == "adhoc":
        return "research_followup_result"
    raise ValueError("未知研究线程类型")


def read_result(db, result_id):
    for table in ("research_result", "research_followup_result"):
        row = db.execute(f"SELECT schema_version, record FROM {table} WHERE result_id=?", (result_id,)).fetchone()
        if row:
            if row["schema_version"] != "v1":
                raise ValueError(f"未知结果版本 {row['schema_version']}")
            return json.loads(row["record"])
    raise ValueError(f"研究结果不存在 {result_id}")


def history_records(db, target_type, target_id, purpose, scenario_id, kind):
    tables = [collection(kind)]
    if kind == "adhoc":
        tables.append("research_result")  # Previous installations stored both threads together.
    query = " UNION ALL ".join(f"SELECT rowid AS ordinal,* FROM {table}" for table in tables)
    rows = db.execute(f"SELECT record FROM ({query}) WHERE target_type=? AND target_id=? AND purpose=? "
                      "AND thread_kind=? AND (? IS NULL OR scenario_id=?) ORDER BY delivered_at DESC,ordinal DESC",
                      (target_type, target_id, purpose, kind, scenario_id, scenario_id))
    return [json.loads(row[0]) for row in rows]


def visible_results(db, base, cutoff, waterline=None, across=False):
    return db.execute("""
        SELECT r.record FROM research_result r JOIN data_snapshot s USING(snapshot_id)
        JOIN research_attempt a USING(attempt_id) JOIN research_task t ON t.task_id=a.task_id
        WHERE r.target_type=? AND r.target_id=? AND r.purpose=? AND r.thread_kind='canonical'
          AND r.attempt_id IS NOT NULL AND s.as_of<=? AND (? IS NULL OR s.max_seq<=?)
          AND (? OR r.scenario_id=? OR r.target_type='stock')
        ORDER BY s.as_of DESC,s.max_seq DESC,s.rowid DESC,t.rowid DESC
    """, (base["target_type"], base["target_id"], base["purpose"], cutoff, waterline, waterline,
          across, base["scenario_id"]))


def context_for(db, base, snapshot, across):
    rows = visible_results(db, base, snapshot["as_of"], snapshot["max_seq"], across)
    context = {}
    for row in rows:
        result = json.loads(row[0])
        key = "stock" if result["target_type"] == "stock" else result["scenario_id"]
        if key not in context:
            context[key] = dict(scenario_id=result["scenario_id"], result_id=result["result_id"],
                                headline=result["payload"]["headline"], basis_date=result["basis_date"])
    return list(context.values())


def layer_status(db, request_id, scenario_id, outcome):
    check = json.loads(db.execute(
        "SELECT record FROM research_sync_log WHERE json_extract(record,'$.request.request_id')=? "
        "AND json_extract(record,'$.scenario_id')=? ORDER BY rowid DESC LIMIT 1",
        (request_id, scenario_id)).fetchone()[0])
    if "precomputed_metrics" in outcome:
        metrics = outcome["precomputed_metrics"]
    else:
        manifest = db.execute("SELECT manifest FROM research_task WHERE task_id=?", (outcome["task_id"],)).fetchone()
        metrics = json.loads(manifest[0])["precomputed_metrics"]
    return {**check, "status": outcome["status"], "precomputed_metrics": metrics}
