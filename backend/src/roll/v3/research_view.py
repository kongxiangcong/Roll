"""Restore workbench columns from delivered results and the latest persisted checks."""
import json

from roll.v3.research_hypotheses import SCHEMA as HYPOTHESIS_SCHEMA
from roll.v3.research_hypotheses import closure_review, display_receipt, history, open_hypotheses
from roll.v3.research_result_store import history_records, read_result
from roll.v3.research_tasks import ACTIVE, ACTIVE_PARAMS
from roll.v3.market import _SCHEMA as MARKET_SCHEMA
from roll.v3.research_upstream import stock_status_for_head
from roll.v3.storage import ensure_schema, timestamp


def brief_result(result):
    summary = {key: result[key] for key in (
        "result_id", "scenario_id", "target_type", "target_id", "purpose", "thread_kind", "attempt_id",
        "status", "basis_date", "delivered_at", "parent_result_id", "precomputed_metrics", "payload", "gaps",
    )}
    summary["executor_model_id"] = result.get("executor_model_id")
    if summary["executor_model_id"] == "offline@v1":
        headline = summary["payload"]["headline"]
        if not headline.startswith("离线模板 · "):
            summary["payload"] = {**summary["payload"], "headline": "离线模板 · " + headline}
    public = result["public_input"]
    summary["public_input"] = {"question": public.get("question"), "snapshot": {"as_of": public["snapshot"]["as_of"]}, "materials": [
        {key: material[key] for key in ("id", "title", "source", "locator") if key in material}
        for material in public["materials"]
    ]}
    return summary


def followup_result(result):
    summary = brief_result(result)
    refs = {ref for finding in result["payload"]["findings"] for ref in finding["evidence_refs"]}
    public = result["public_input"]
    summary["citations"] = {
        item["id"]: {"source": item.get("source"), "locator": item.get("locator"),
                     "date": item.get("period_date") or item.get("received_at"),
                     "title": item.get("title") or item.get("series")}
        for item in public["observations"] + public["materials"] if item["id"] in refs
    }
    return summary


def latest_check(db, key, current_id):
    row = db.execute("""
        SELECT l.record FROM research_sync_log l
        JOIN data_snapshot s ON s.snapshot_id=json_extract(l.record,'$.snapshot_id')
        WHERE json_extract(l.record,'$.target_type')=? AND json_extract(l.record,'$.target_id')=?
        AND json_extract(l.record,'$.purpose')=?
        AND (json_extract(l.record,'$.scenario_id')=? OR json_extract(l.record,'$.target_type')='stock')
        AND json_extract(l.record,'$.thread_kind')='canonical'
        AND (? IS NULL OR (s.as_of,s.max_seq,s.rowid) >= (
            SELECT h.as_of,h.max_seq,h.rowid FROM research_result r
            JOIN data_snapshot h USING(snapshot_id) WHERE r.result_id=?))
        ORDER BY s.as_of DESC,s.max_seq DESC,s.rowid DESC,l.rowid DESC LIMIT 1
    """, (*key, current_id, current_id)).fetchone()
    return json.loads(row[0]) if row else None


def research_view(service, target_type, target_id, purpose, *, include_history=False):
    scenarios = ("market_long", "market_mid", "market_short") if target_type == "market" else ("stock_initial",)
    layers = {}
    stock = {}
    now = timestamp(service.clock())
    with service.database() as db:
        # Read every head and its attempt at one waterline, including deliveries racing this request.
        ensure_schema(db, MARKET_SCHEMA)
        if target_type == "stock":
            ensure_schema(db, HYPOTHESIS_SCHEMA)
        db.execute("BEGIN")
        followups = [followup_result(r) for r in history_records(db, target_type, target_id, purpose, None, "adhoc")]
        if include_history:
            stock["history"] = [dict(row) for row in db.execute("""
                SELECT result_id, scenario_id, basis_date, delivered_at FROM research_result
                WHERE target_type=? AND target_id=? AND purpose=? AND thread_kind='canonical'
                ORDER BY delivered_at DESC, rowid DESC
            """, (target_type, target_id, purpose))]
        attempts = db.execute(f"""
            SELECT a.receipt, json_extract(t.manifest, '$.question') FROM research_attempt a
            JOIN research_task t USING(task_id)
            WHERE json_extract(a.receipt, '$.target_type')=? AND json_extract(a.receipt, '$.target_id')=?
            AND json_extract(a.receipt, '$.purpose')=? AND (
                json_extract(a.receipt, '$.status') IN ({ACTIVE_PARAMS}) OR (
                json_extract(a.receipt, '$.thread_kind')='adhoc' AND json_extract(a.receipt, '$.status') != 'delivered'))
            AND a.rowid=(SELECT MAX(b.rowid) FROM research_attempt b WHERE b.task_id=a.task_id)
            ORDER BY a.rowid DESC
        """, (target_type, target_id, purpose, *ACTIVE))
        canonical_attempts = {scenario: [] for scenario in scenarios}
        followup_attempts = []
        for record, question in attempts:
            receipt = json.loads(record)
            item = {key: receipt[key] for key in ("attempt_id", "status", "scenario_id", "basis_date")}
            if receipt["thread_kind"] == "adhoc":
                followup_attempts.append({**item, "question": question,
                                          "error": receipt.get("error") or receipt.get("termination_reason")})
            else:
                layer = "stock_initial" if target_type == "stock" else receipt["scenario_id"]
                canonical_attempts[layer].append(item)
        for scenario in scenarios:
            key = (target_type, target_id, purpose, scenario)
            head = db.execute("SELECT result_id FROM research_current WHERE target_type=? AND target_id=? "
                              "AND purpose=? AND scenario_id=?", key).fetchone()
            result = read_result(db, head[0]) if head else None
            current = brief_result(result) if result else None
            check = latest_check(db, key, head[0] if head else None)
            receipt = None
            if check and check.get("attempt_id"):
                attempt = db.execute("SELECT receipt FROM research_attempt WHERE attempt_id=?",
                                     (check["attempt_id"],)).fetchone()
                receipt = json.loads(attempt[0])
            if check and receipt:
                check["attempt_status"] = receipt["status"]
                check["error"] = receipt.get("error") or receipt.get("termination_reason")
            insufficient = (brief_result(read_result(db, check["result_id"]))
                            if check and check["decision_reason"] == "insufficient_evidence" else None)
            previous = brief_result(read_result(db, current["parent_result_id"])) if current and current["parent_result_id"] else None
            layers[scenario] = dict(current=current, previous=previous, latest_check=check, insufficient_result=insufficient,
                                    attempts=canonical_attempts[scenario], attempt=receipt if receipt and receipt["status"] in ACTIVE else None)
        if target_type == "stock":
            closed = history(db, target_id, purpose)
            active = open_hypotheses(result, closed)
            stock.update(stock_status=stock_status_for_head(db, target_id, now, purpose, now, result, active),
                         hypothesis_history=closed, active_hypotheses=active, closure_review=closure_review(result, active),
                         display_receipt=display_receipt(db, current["result_id"]) if current else None)
    return {**stock, "followups": followups, "followup_attempts": followup_attempts, "layers": layers, "today": now[:10]}
