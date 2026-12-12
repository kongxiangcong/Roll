"""Assemble local, reviewable trading constraints from a delivered stock result."""
import json

from roll.v3.account import AccountLedger
from roll.v3.market import utc_timestamp
from roll.v3.plan import PlanLedger
from roll.v3.research import ResearchDossiers, _PUBLIC_EVIDENCE_FIELDS, has_fundamental_evidence
from roll.v3.research_result_store import read_result, visible_results
from roll.v3.strategy import StrategyRegistry
from roll.v3.subjective_plans import SubjectivePlans, TradingTerms
from roll.v3.watchlist import normalize_symbol


def _market(db, cutoff, gaps):
    briefs = {}
    for scenario in ("market_long", "market_mid", "market_short"):
        base = dict(target_type="market", target_id="CN", purpose="LIVE_RUN", scenario_id=scenario)
        briefs[scenario] = None
        for row in visible_results(db, base, cutoff):
            result = json.loads(row["record"])
            if utc_timestamp(result["delivered_at"]) <= cutoff:
                briefs[scenario] = {key: result[key] for key in
                                    ("result_id", "snapshot_id", "delivered_at", "basis_date", "scenario_id")}
                briefs[scenario]["headline"] = result["payload"]["headline"]
                break
        if briefs[scenario] is None:
            gaps.append(f"{scenario}：截止时点缺少已交付的市场环境简报")
    return briefs


def _local_account(data_dir, db, book, cutoff, gaps):
    ledger = AccountLedger(data_dir, db=db)
    try:
        account = ledger.snapshot(book, as_of=cutoff).as_dict()
    except ValueError as error:
        if "没有已知基线" not in str(error):
            raise
        gaps.append(str(error))
        return None, None
    if account["risk_budget"] is None:
        gaps.append("账本在截止时点缺少有效风险预算")
    return account, PlanLedger(data_dir, db=db).commitment_summary(book, as_of=cutoff)


def _evidence(result, previous):
    evidence = {item["id"]: item for item in previous.get("evidence", [])}
    public = result["public_input"]
    notices = {(doc.get("document_id"), doc.get("url"), doc["source"], doc["title"])
               for doc in (public.get("followup") or {}).get("materials", [])}
    for item in public["materials"]:
        if all(item.get(key) for key in ("id", "source", "title", "locator")) and (item.get("document_id") or item.get("url")):
            entry = {key: item[key] for key in _PUBLIC_EVIDENCE_FIELDS if key in item}
            identity = (item.get("document_id"), item.get("url"), item["source"], item["title"])
            if identity in notices or any(section["kind"] in ("financial", "operations", "segment")
                                          for section in item.get("sections", ())):
                entry.setdefault("classification", "disclosure")
            if item.get("symbol") and item["symbol"] != result.get("target_id", item["symbol"]):
                entry["classification"] = "external"
            evidence[item["id"]] = entry
    linked_refs = {ref for finding in result["payload"]["findings"] if finding["hypothesis_ids"]
                   for ref in finding["evidence_refs"]}
    for obs in public["observations"]:
        if obs["id"] in linked_refs:
            evidence[obs["id"]] = dict(id=obs["id"], source=obs["source"], locator=obs["locator"],
                title=f'{obs["symbol"]} {obs["series"]} {obs["period_date"]}', received_at=obs["received_at"],
                document_id=result["snapshot_id"], snapshot_id=result["snapshot_id"])
    return evidence


def _hypotheses(payload, evidence):
    rows = []
    for hypothesis in payload["hypotheses"]:
        findings = [f for f in payload["findings"] if hypothesis["id"] in f["hypothesis_ids"]]
        refs = sorted({ref for f in findings for ref in f["evidence_refs"] if ref in evidence})
        state = hypothesis["status"] if refs else "pending_evidence"
        gaps = []
        if state == "pending_evidence":
            gaps.append(f'{hypothesis["id"]} 待补证：{hypothesis["next_check_event"]}')
        rows.append({**hypothesis, "effective_status": state, "evidence_refs": refs, "findings": findings, "gaps": gaps})
    return rows


def field_change(current, suggested):
    empty = (None, [], {}, "")
    if current == suggested or (current in empty and suggested in empty):
        return "unchanged"
    if current in empty:
        return "added"
    if suggested in empty:
        return "removed"
    return "modified"


def _row(name, current, suggested, reason, refs=(), gaps=()):
    return dict(name=name, current=current, suggested=suggested, reason=reason, evidence_refs=list(refs),
                gaps=list(gaps), change=field_change(current, suggested))


def _dossier(result, previous, hs, evidence, cutoff):
    basis = {name: dict(entry) for name, entry in previous.get("constraint_basis", {}).items()}
    fields = []
    gate_basis = basis.get("fundamental_gate", {}).get("evidence_refs", [])
    gate = previous.get("fundamental_gate", "unknown")
    if gate == "pass" and not has_fundamental_evidence(gate_basis, evidence):
        gate = "unknown"
    fields.append(_row("fundamental_gate", previous.get("fundamental_gate"), gate,
                       "逐项核对当前档案的基本面依据", gate_basis,
                       ["需核对该股基本面风险事实及对应引用"] if gate == "unknown" else []))
    prior_triggers = previous.get("invalidation_triggers", [])
    thesis_basis = basis.get("thesis_status", {})
    linked_ids = thesis_basis.get("hypothesis_ids", [])
    if linked_ids:
        affected = [h for h in hs if h["id"] in linked_ids and h.get("role", "core") == "core"]
    else:
        # Older dossiers can have an independently reviewed thesis without explicit hypothesis links.
        prior_basis = thesis_basis.get("evidence_refs") or thesis_basis.get("rationale")
        affected = [h for h in hs if h.get("role", "core") == "core"
                    and (h["effective_status"] != "pending_evidence" or not prior_basis)]
    statuses = {h["effective_status"] for h in affected}
    refs = sorted({ref for h in affected for ref in h["evidence_refs"]})
    reasons = [f'{h["id"]}（{h["proposition"]}）：{h["effective_status"]}' for h in affected]
    gaps = [g for h in affected for g in h["gaps"]]
    if "supported" in statuses and statuses.intersection({"weakened", "falsified"}):
        gaps.append("假设证据方向冲突，请逐项复核对整体投资逻辑的影响")
    thesis = previous.get("thesis_status", "unknown")
    for state, suggestion in (("falsified", "broken"), ("weakened", "watch"),
                              ("pending_evidence", "unknown"), ("supported", "intact")):
        if state in statuses:
            thesis = suggestion
            break
    if affected:
        if set(linked_ids) - {h["id"] for h in affected}:
            refs = sorted(set(refs).union(thesis_basis.get("evidence_refs", ())))
        basis["thesis_status"] = {"evidence_refs": refs, "hypothesis_ids": linked_ids or [h["id"] for h in affected]}
    elif thesis == "intact" and not (thesis_basis.get("evidence_refs") or thesis_basis.get("rationale")):
        thesis = "unknown"
    fields.append(_row("thesis_status", previous.get("thesis_status"), thesis,
                       "；".join(reasons) or "核对当前档案中的投资逻辑依据",
                       basis.get("thesis_status", {}).get("evidence_refs", []), gaps))
    allowed = previous.get("strategy_whitelist", [])
    allow_basis = basis.get("strategy_whitelist", {})
    confirmed = allow_basis.get("evidence_refs") or allow_basis.get("rationale")
    fields.append(_row("strategy_whitelist", previous.get("strategy_whitelist"), allowed if confirmed else [],
                       "沿用有对应依据或人工理由的白名单", allow_basis.get("evidence_refs", []),
                       ["需填写白名单依据"] if allowed and not confirmed else []))
    # Do not silently remove prior published controls when a new research
    # question introduces a forecast with the same local identifier.
    ids = {h["id"] for h in hs if h.get("role", "core") == "core"}
    triggers = [t for t in previous.get("invalidation_triggers", [])
                if not (t.get("source_kind") == "pending_hypothesis" and t.get("hypothesis_id") in ids)]
    trigger_links = set(basis.get("invalidation_triggers", {}).get("hypothesis_ids", []))
    trigger_links.update(t.get("hypothesis_id") for t in prior_triggers)
    trigger_review = [h for h in hs if h["id"] in ids and (h in affected or h["id"] in trigger_links)]
    for h in trigger_review:
        if h["effective_status"] == "pending_evidence":
            key = "hypothesis:" + h["id"]
            triggers.append(dict(id=key, feature=key, hypothesis_id=h["id"], source_kind="pending_hypothesis",
                                 effect="block_new_risk", description=h["counter_evidence_condition"],
                                 evidence_refs=h["evidence_refs"]))
    if triggers != prior_triggers:
        trigger_refs = sorted({r for t in triggers for r in t.get("evidence_refs", [])})
        trigger_ids = sorted({t["hypothesis_id"] for t in triggers if t.get("hypothesis_id")})
        basis["invalidation_triggers"] = {**basis.get("invalidation_triggers", {}),
                                          "hypothesis_ids": trigger_ids, "evidence_refs": trigger_refs}
    fields.append(_row("invalidation_triggers", previous.get("invalidation_triggers"), triggers,
                       "；".join(f'{h["id"]}：{h["counter_evidence_condition"]}' for h in trigger_review)
                       or "沿用现行失效条件",
                       sorted({r for h in trigger_review for r in h["evidence_refs"]}),
                       [g for h in trigger_review for g in h["gaps"]]))
    expiry = previous.get("valid_until")
    if expiry and utc_timestamp(expiry) <= cutoff:
        expiry = None
    fields.append(_row("valid_until", previous.get("valid_until"), expiry, "沿用仍有效的档案期限",
                       gaps=[] if expiry else ["需作者填写本次档案有效期"]))
    body = result["payload"]["headline"]
    if capital := result["payload"].get("capital_argument"):
        choices = {"candidate": "优先研究本股", "cash": "保留现金", "alternative": "优先替代资产",
                   "unresolved": "尚未证明值得占用资金"}
        body += "\n\n12 个月资金取舍　" + choices[capital["preferred"]] + "。" + capital["advantage"]
        if capital.get("limits"):
            body += "\n\n仍需证明　" + "，".join(capital["limits"])
    if revision := result["payload"].get("review"):
        if revision.get("explanation"):
            body += "\n\n前次判断复核　" + revision["explanation"]
    if assessment := result["payload"].get("assessment"):
        if assessment.get("decision_change"):
            body += "\n\n本次变化　" + assessment["decision_change"]
        if assessment.get("thesis_breaker"):
            body += "\n\n改变判断的条件　" + assessment["thesis_breaker"]
        body += "\n\n" + "\n\n".join(label + "　" + assessment[key] for key, label in (
            ("horizon", "期限"), ("valuation", "估值依据"), ("counterargument", "最强反证"),
            ("alternatives", "持有与现金对照"), ("next_check", "下次核查")))
    prior_body = previous.get("markdown", "").split("---", 2)[-1].strip()
    fields.append(_row("body", prior_body or None, body, "所选个股研究结果摘要"))
    fields.extend([
        _row("version", previous.get("version"), result["result_id"], "使用本次交付标识作为新档案版本"),
        _row("constraint_basis", previous.get("constraint_basis"), basis, "保留和更新逐字段的已登记依据", refs),
        _row("evidence", previous.get("evidence"), list(evidence.values()), "汇总原档案与本次冻结材料", evidence),
    ])
    metadata = {"symbol", "version", "body", "markdown", "task_id", "attempt_id", "as_of", "valid_until",
                "source_result_id", "previous_version", "imported_at", "review_status", "reviewer", "published_at",
                "effective_at", "evidence_refs", "gaps"}
    known = metadata | {field["name"] for field in fields}
    for name, value in previous.items():
        if name not in known:
            fields.append(_row(name, value, value, "沿用当前已发布档案中的条款",
                               basis.get(name, {}).get("evidence_refs", [])))
    draft = {f["name"]: f["suggested"] for f in fields}
    draft.update(source_result_id=result["result_id"], as_of=cutoff, evidence_refs=list(evidence))
    return draft, fields


def _subjective(plan, hs, cutoff, thesis_ids):
    terms = plan["terms"] if plan else {}
    rows = []
    requirements = {"entry_low": "入场下限", "entry_high": "入场上限", "stop_loss": "硬止损价",
                    "take_profit": "止盈价", "valid_until": "预案有效期", "invalidation": "失效条件与处置"}
    for name in TradingTerms.model_fields:
        current = terms.get(name)
        value = current
        gaps = []
        refs = []
        reason = f'沿用已确认预案 {plan["version"]} 的条款' if current is not None else "待作者设定"
        if name == "valid_until" and value and utc_timestamp(value) <= cutoff:
            value = None
        if name in {"max_shares", "target_fraction"}:
            if terms.get("quantity_mode") != "reduce_step" and not terms.get("max_shares") and not terms.get("target_fraction"):
                gaps.append("需作者填写目标持仓比例或股数上限")
            weaker = [h for h in hs if h["effective_status"] == "weakened"]
            if weaker:
                gaps.append("研究假设减弱，请复核是否收紧持仓目标")
                refs = sorted({r for h in weaker for r in h["evidence_refs"]})
                reason = "、".join(h["id"] for h in weaker) + " 减弱，具体减仓幅度待作者确认"
        if name == "invalidation":
            affected = [h for h in hs if h["effective_status"] in ("pending_evidence", "falsified")]
            if affected:
                gaps.append("请复核对应假设的失效条件与处置")
                reason = "；".join(f'{h["id"]}：{h["counter_evidence_condition"]}' for h in affected)
                refs = sorted({r for h in affected for r in h["evidence_refs"]})
                if value is None and any(h["effective_status"] == "falsified" and h["id"] in thesis_ids
                                         for h in affected):
                    value = dict(field="thesis_status", operator="==", value="broken", action="pause")
                    reason += "；逻辑破坏时暂停新增风险"
        if name in requirements and value is None:
            gaps.append("需作者补齐" + requirements[name])
        rows.append(_row(name, current, value, reason, refs, gaps))
    return {r["name"]: r["suggested"] for r in rows}, rows


def generate_fields(data_dir, db, book_id, symbol, result_id, as_of):
    symbol, cutoff = normalize_symbol(symbol), utc_timestamp(as_of)
    result = read_result(db, result_id)
    if (result["target_type"] != "stock" or result["target_id"] != symbol or result["purpose"] != "LIVE_RUN"
            or result["status"] != "delivered" or utc_timestamp(result["delivered_at"]) > cutoff
            or utc_timestamp(result["public_input"]["snapshot"]["as_of"]) > cutoff):
        raise ValueError("请选择本标的截至预览时点已交付的 LIVE_RUN 个股研究结果")
    gaps = [gap["required_evidence"] for gap in result["payload"]["gaps"]]
    market = _market(db, cutoff, gaps)
    account, commitments = _local_account(data_dir, db, book_id, cutoff, gaps)
    previous = ResearchDossiers(data_dir).effective_version(symbol, cutoff, db=db) or {}
    state = SubjectivePlans(data_dir).state(book_id, symbol, cutoff, db=db)
    associated = state["current"] if state["associated"] else None
    evidence = _evidence(result, previous)
    hypotheses = _hypotheses(result["payload"], evidence)
    draft, dossier_fields = _dossier(result, previous, hypotheses, evidence, cutoff)
    thesis_ids = draft["constraint_basis"].get("thesis_status", {}).get("hypothesis_ids", [])
    terms, term_fields = _subjective(associated, hypotheses, cutoff, thesis_ids)
    strategies = StrategyRegistry(data_dir).for_symbol(symbol, cutoff, db=db)
    inputs = dict(strategy_versions=[entry["strategy"]["version"] for entry in strategies], book_id=book_id, symbol=symbol, as_of=cutoff, result_id=result_id, snapshot_id=result["snapshot_id"],
                  parent_result_id=result["parent_result_id"], headline=result["payload"]["headline"],
                  delivered_at=result["delivered_at"], market=market, hypotheses=hypotheses,
                  account=account, account_snapshot_id=account and account["snapshot_id"],
                  risk_budget=account and account["risk_budget"], commitments=commitments,
                  dossier_version=previous.get("version"), subjective_version=state["current"] and state["current"]["version"],
                  subjective_associated=state["associated"])
    gaps.extend(g for h in hypotheses for g in h["gaps"])
    gaps.extend(g for field in dossier_fields + term_fields for g in field["gaps"])
    return dict(dossier=draft, subjective=terms, fields=dict(dossier=dossier_fields, subjective=term_fields),
                inputs=inputs, gaps=list(dict.fromkeys(gaps)))
