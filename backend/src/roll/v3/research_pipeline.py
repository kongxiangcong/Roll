"""Local read-only research delivery over frozen public observations."""
from contextlib import contextmanager, ExitStack
from copy import copy
from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4

from roll.v3.market import _SCHEMA as MARKET_SCHEMA, utc_timestamp
from roll.v3.harness_settings import select_harness
from roll.v3.research_changes import compare, digest, input_fingerprint
from roll.v3.research_horizons import has_core, horizon_gaps
from roll.v3.research_harness import HarnessFailure
from roll.v3.scenario_execution import initialize_scenario_receipt, execute_scenario
from roll.v3.research_lifecycle import AttemptStopped, attempt_lock
from roll.v3.research_runner import scenario_runner
from roll.v3.research_result_store import (SCHEMA, archive, canonical_hit, context_for, history_records,
                                           in_flight, layer_status, log_check, promote, read_result, visible_results)
from roll.v3.research_scenarios import OfflineExecutor, SCENARIOS, ScenarioReply
from roll.v3.research_stock import financial_sections, disclosure_gap
from roll.v3.research_series import ensure_series_ready
from roll.v3.research_tasks import cancel_attempt, cancelled, get_attempt, list_tasks, store_receipt, task_database
from roll.v3.storage import ensure_schema, instant, json_text, timestamp


def identity(prefix):
    return prefix + "-" + uuid4().hex


def _validate(raw, public):
    model = ScenarioReply
    if public.get("inquiry"):
        from roll.v3.holding_research import InvestmentReply
        model = InvestmentReply
    reply = model.model_validate(raw, strict=True).model_dump()
    if (reply["scenario_id"], reply["prompt_version"]) != (public["scenario_id"], public["prompt_version"]):
        raise ValueError("研究回包的场景或提示词版本不匹配")
    ids = set(public["evidence_ids"])
    if "assessment" in reply and not ids.issuperset(reply["assessment"]["evidence_refs"]):
        raise ValueError("研究取舍引用未冻结的证据")
    if public.get("inquiry"):
        from roll.v3.investment_case import capital_check, reconcile
        reply["capital_argument"] = capital_check(public, reply)
        reply["review"] = reconcile(public, reply)
        if reply["diff_from_previous"]["previous_result_id"] != public["parent_result_id"]:
            raise ValueError("复核引用的上一版研究不一致")
        if not reply["findings"] and public["executor_model_id"] != "offline@v1":
            raise ValueError("研究未提供带证据的判断")
        if len({h["id"] for h in reply["hypotheses"]}) != len(reply["hypotheses"]):
            raise ValueError("研究假设编号重复")
    if any(set(f["evidence_refs"]) - ids for f in reply["findings"]):
        raise ValueError("研究判断引用未冻结的可读证据")
    hypotheses = {h["id"] for h in reply["hypotheses"]}
    if any(set(f["hypothesis_ids"]) - hypotheses for f in reply["findings"]):
        raise ValueError("研究判断引用未交付的假设")
    removed = []
    prior_roles = {h["id"]: h["role"] for h in public.get("active_hypotheses", []) if h.get("role")}
    for hypothesis in reply["hypotheses"]:
        if hypothesis["id"] in prior_roles:
            hypothesis.setdefault("role", prior_roles[hypothesis["id"]])
        tags = hypothesis["depends_on"]
        removed.extend(tag for tag in tags if tag not in public["allowed_dependencies"])
        hypothesis["depends_on"] = [tag for tag in tags if tag in public["allowed_dependencies"]]
    return reply, removed


def independent_update(scenario, failures, calculation_rows, previous, calendar_extension):
    from roll.v3.research_gaps import eligible_for_calculation

    failed = {g["series"] for g in failures}
    current = [r for r in calculation_rows if r["series"] not in failed]
    if not has_core(scenario.scenario_id, scenario.calculate(current, calendar_extension)):
        return False
    public = previous["public_input"]
    prior = eligible_for_calculation(public["observations"], [g for g in public["gaps"] if "treatment" in g])
    return {r["id"] for r in prior if r["series"] not in failed} != {r["id"] for r in current}


def market_question(question):
    terms = {"market_short": ("广度", "短期", "成交", "资金", "breadth", "风格"),
             "market_mid": ("信用", "社融", "中期", "需求", "credit", "pmi"),
             "market_long": ("估值", "长期", "股债", "valuation", "erp")}
    matches = [scenario for scenario, words in terms.items() if any(word in question.lower() for word in words)]
    across = len(matches) > 1 or any(word in question for word in ("跨期", "跨层", "全景", "多期限"))
    return (matches[0] if matches else "market_short"), across


class ResearchService:
    def __init__(self, data_dir, provider=None, executor=None, clock=instant, *, executor_name=None, timeout=180,
                 scenarios=None, runner=None, resolve_executor=False, start_acquisition=None, submit_sync=None):
        self.data_dir = data_dir
        self.start_acquisition = start_acquisition
        self.submit_sync = submit_sync
        self.provider = provider
        self.runner = runner if runner is not None else scenario_runner(data_dir)
        self.resolve_executor = resolve_executor and executor is None
        self.executor_name = executor_name
        self.timeout = timeout
        self.executor = executor
        if executor is None and not self.resolve_executor:
            self.executor = select_harness(data_dir, executor_name, timeout) or OfflineExecutor()
        self.clock = clock
        self.scenarios = SCENARIOS if scenarios is None else scenarios

    def _bound_service(self, purpose, *, acquisition=False):
        bound = copy(self)
        bound.resolve_executor = False
        executor = select_harness(self.data_dir, self.executor_name, self.timeout)
        if executor is None and purpose == "LIVE_RUN":
            if acquisition:
                return bound
            raise ValueError("实时研究需要真实执行器。请在研究助手设置中选择 DeepSeek、Codex 或 ACP，离线验证请使用 --executor offline --purpose RECONSTRUCTED_RESEARCH。")
        bound.executor = executor or OfflineExecutor()
        return bound

    @contextmanager
    def database(self, *, write=False):
        with task_database(self.data_dir, write=write) as db:
            ensure_schema(db, SCHEMA)
            yield db

    def run(self, *, target_type, target_id, as_of=None, scenario_id=None, question=None,
            purpose="LIVE_RUN", refresh_range=None, thread_kind=None, request_id=None, background: bool = False,
            followup_id=None):
        completion_clock = self.clock if (as_of is None and purpose == "LIVE_RUN") or purpose == "RECONSTRUCTED_RESEARCH" else None
        as_of = as_of or self.clock()
        followup = None
        if followup_id:
            from roll.v3.research_tasks import public_review_followup

            symbol, recorded_at, followup, _ = public_review_followup(self.data_dir, followup_id)
            if "question" in followup:
                question = followup["question"]
                thread_kind = "canonical"
            if target_type != "stock" or symbol != target_id or instant(recorded_at) > instant(as_of):
                raise ValueError("复盘线索与研究标的或截止时点不符")
        service = self._bound_service(purpose) if self.resolve_executor else self
        return service._run(target_type=target_type, target_id=target_id, as_of=as_of, scenario_id=scenario_id,
                         question=(question or "").strip() or None, purpose=purpose, refresh_range=refresh_range, thread_kind=thread_kind,
                         request_id=request_id, provider=self.provider, background=background, followup=followup, completion_clock=completion_clock)

    def ask(self, symbol, question="", *, track=True, background=False, acquire=None, purpose="LIVE_RUN"):
        from roll.v3.holding_research import start
        bound = self._bound_service(purpose) if self.resolve_executor else copy(self)
        bound.acquire_documents = acquire
        return start(bound, symbol, question, track, background, purpose)

    def request_progress(self, db, request_id):
        row = db.execute("""SELECT record FROM research_sync_log
            WHERE json_extract(record,'$.request.request_id')=? ORDER BY rowid DESC LIMIT 1""",
                         (request_id,)).fetchone()
        if not row:
            return dict(status="awaiting_handoff", attempts=[], result_id=None)
        check = json.loads(row["record"])
        attempts = [json.loads(row["receipt"]) for row in db.execute("""
            SELECT receipt FROM research_attempt WHERE task_id=(
                SELECT task_id FROM research_attempt WHERE attempt_id=?) ORDER BY rowid""",
            (check["attempt_id"],))]
        if attempts:
            latest = attempts[-1]
            return dict(status=latest["status"], attempts=attempts, result_id=latest.get("result_id"))
        result = read_result(db, check["result_id"])
        return dict(status=result["status"], attempts=[], result_id=result["result_id"])

    def sync(self, *, as_of=None, target_id="CN", purpose="LIVE_RUN", etf=None):
        if self.resolve_executor:
            return self._bound_service(purpose, acquisition=True).sync(as_of=as_of, target_id=target_id, purpose=purpose, etf=etf)
        from roll.v3.research_sync import prepare_sync
        initial_cutoff = timestamp(as_of or self.clock())
        request = dict(intent="sync", target_type="market", target_id=target_id, as_of=initial_cutoff,
                       purpose=purpose, request_id=identity("sync"), requested_at=timestamp(self.clock()))
        if etf:
            request["etf"] = etf
        completion_clock = self.clock if as_of is None and purpose == "LIVE_RUN" else None
        report, provider = prepare_sync(self, request, acquire=self.submit_sync is None,
                                        completion_clock=completion_clock)
        cutoff = timestamp(completion_clock()) if completion_clock else initial_cutoff
        layers = {}
        for scenario_id in ("market_long", "market_mid", "market_short"):
            if self.submit_sync or self.executor is None:
                head = self.current(target_id, scenario_id, purpose, as_of=cutoff)
                layers[scenario_id] = dict(scenario_id=scenario_id, status="pending" if self.executor else "executor_required",
                    decision_reason="awaiting_acquisition" if self.executor else "select_research_executor", request=request, check_id=None, attempt_id=None,
                    result_id=head["result_id"] if head else None, basis_date=head["basis_date"] if head else None,
                    precomputed_metrics=head["precomputed_metrics"] if head else {})
                continue
            outcome = self._run(target_type="market", target_id=target_id, scenario_id=scenario_id, as_of=cutoff,
                                purpose=purpose, request_id=request["request_id"], provider=provider, background=True)
            with self.database() as db:
                layers[scenario_id] = layer_status(db, request["request_id"], scenario_id, outcome)
        if self.start_acquisition:
            def recheck():
                if self.executor is None:
                    return
                cutoff = self.clock() if as_of is None and purpose == "LIVE_RUN" else initial_cutoff
                self._run(target_type="market", target_id=target_id, as_of=cutoff, purpose=purpose,
                          request_id=request["request_id"], provider=provider, background=True)

            report.update(self.start_acquisition(symbols=list(report["stock_status"]), etf=etf, on_complete=recheck))
        receipt = {**report, "request_id": request["request_id"], "as_of": request["as_of"],
                   "target_id": target_id, "purpose": purpose, "layers": layers}
        if self.submit_sync:
            receipt["acquisition"] = {"status": "running"}
        with self.database(write=True) as db:
            db.execute("INSERT INTO research_sync_receipt VALUES (?,?)", (request["request_id"], json_text(receipt)))
        if self.submit_sync:
            def acquire():
                updated = dict(receipt)
                try:
                    reports, prefetched = prepare_sync(self, request, completion_clock=completion_clock)
                    updated.update(reports)
                    end = completion_clock() if completion_clock else initial_cutoff
                    if self.executor is not None:
                        outcomes = self._run(target_type="market", target_id=target_id, as_of=end, purpose=purpose,
                                         request_id=request["request_id"], provider=prefetched, background=True)
                        with self.database() as db:
                            updated["layers"] = {o["scenario_id"]: layer_status(db, request["request_id"], o["scenario_id"], o)
                                                 for o in outcomes}
                    updated["acquisition"] = {"status": "done"}
                except Exception as error:
                    updated["acquisition"] = {"status": "error", "error": type(error).__name__}
                with self.database(write=True) as db:
                    db.execute("UPDATE research_sync_receipt SET record=? WHERE request_id=?",
                               (json_text(updated), request["request_id"]))
            self.submit_sync(acquire)
        return receipt

    def sync_receipt(self, request_id, *, include_rechecks=False):
        with self.database() as db:
            row = db.execute("SELECT record FROM research_sync_receipt WHERE request_id=?", (request_id,)).fetchone()
            if row is None:
                raise ValueError(f"同步回执不存在 {request_id}")
            receipt = json.loads(row[0])
            if include_rechecks:
                original = {layer["check_id"] for layer in receipt["layers"].values()}
                rows = db.execute("SELECT check_id, record FROM research_sync_log "
                                  "WHERE json_extract(record, '$.request.request_id')=? ORDER BY rowid", (request_id,))
                subsequent = [json.loads(record) for check_id, record in rows if check_id not in original]
                if subsequent:
                    receipt["subsequent_checks"] = subsequent
            return receipt

    def wait(self, attempt_id, timeout=None):
        self.runner.wait(attempt_id, timeout=timeout)
        return self.attempt(attempt_id)

    def _run(self, *, target_type, target_id, as_of, scenario_id=None, question=None,
             purpose="LIVE_RUN", refresh_range=None, thread_kind=None, request_id=None, provider, background=False, followup=None, completion_clock=None):
        request_id = request_id or identity("request")
        thread_kind = thread_kind or ("adhoc" if question else "canonical")
        cross_horizon = False
        if scenario_id is None and target_type == "market" and thread_kind == "adhoc":
            scenario_id, cross_horizon = market_question(question or "")
        if scenario_id is None and target_type == "market":
            return [self._run(target_type=target_type, target_id=target_id, as_of=as_of, scenario_id=layer,
                             purpose=purpose, question=question, refresh_range=refresh_range,
                             request_id=request_id, thread_kind=thread_kind, provider=provider, background=background, completion_clock=completion_clock)
                    for layer in ("market_long", "market_mid", "market_short")]
        if thread_kind not in ("canonical", "adhoc"):
            raise ValueError("未知研究线程类型")
        if target_type == "stock":
            current_stock = self.current(target_id, "stock_initial", purpose, target_type="stock", as_of=as_of)
            scenario_id = current_stock["scenario_id"] if current_stock and thread_kind == "canonical" else "stock_initial"
        if target_type == "industry" and scenario_id is None:
            scenario_id = "industry_context"
        scenario = self.scenarios[scenario_id]
        request = dict(target_id=target_id, target_type=target_type, scenario_id=scenario_id, request_id=request_id,
                       purpose=purpose, as_of=timestamp(as_of), requested_at=timestamp(self.clock()),
                       refresh_range=refresh_range, question=question)
        if target_type == "stock" and current_stock and thread_kind == "canonical" and followup is None:
            prior_followup = current_stock["public_input"].get("followup")
            if prior_followup and "question" not in prior_followup:
                followup = prior_followup
        if followup:
            request["followup"] = followup
        if purpose == "RECONSTRUCTED_RESEARCH":
            from roll.v3.research_availability import RECONSTRUCTION_NOTICE
            request["usage_notice"] = RECONSTRUCTION_NOTICE
        dependencies = scenario.dependencies
        if target_type == "stock" and target_id != "600362.SH":
            dependencies = [d for d in dependencies if d["series"] != "commodity:copper"]
        if scenario_id == "industry_context":
            dependencies = [{**d, "series": "industry:" + target_id} if d["series"] == "daily_bar" else d
                            for d in dependencies]
        extra_dependencies = []
        if target_type == "stock" and current_stock:
            from roll.v3.research_upstream import upstream_dependencies
            active = self._open_hypotheses(current_stock, as_of)
            extra_dependencies = upstream_dependencies(self, active)
            dependencies = dependencies + extra_dependencies
        snapshot, rows, coverage, response = ensure_series_ready(
            self.data_dir, dependencies, request, provider, completion_clock=completion_clock)
        if receipts := response.get("source_receipts"):
            request["source_receipts"] = receipts
        metrics = scenario.calculate(response["calculation_rows"], snapshot["calendar_extension"])
        methods = dict(calc_version=scenario.calc_version, prompt_version=scenario.prompt_version,
                       executor_model_id=getattr(self.executor, "model_id", "offline@v1"))
        gaps = response["gaps"] + horizon_gaps(scenario, metrics)
        if (target_type == "stock" and not any(financial_sections(response["materials"]))
                and not any(g["series"] == "stock:financial_disclosure" for g in gaps)):
            gaps.append(disclosure_gap())
        if target_type == "stock":
            previous = current_stock
        else:
            selector = dict(target_id=target_id, target_type=target_type, purpose=purpose, scenario_id=scenario_id)
            with self.database() as db:
                row = visible_results(db, selector, snapshot["as_of"], snapshot["max_seq"]).fetchone()
            previous = json.loads(row[0]) if row else None
        parent = previous["result_id"] if previous and thread_kind == "canonical" else None
        failures = [g for g in gaps if g.get("treatment") == "retain_previous_result"]
        if parent and failures and independent_update(
                scenario, failures, response["calculation_rows"], previous, snapshot["calendar_extension"]):
            for gap in failures:
                gap["treatment"] = "use_dated_prior" if gap["latest_period"] else "omit_unavailable"
            failures = []
        unchanged = set()
        if extra_dependencies:
            from roll.v3.research_upstream import unchanged_new_dependencies
            unchanged = unchanged_new_dependencies(current_stock, extra_dependencies, rows)
        fingerprint = input_fingerprint(metrics, [r for r in rows if r["series"] not in unchanged],
                                        [g for g in gaps if g["series"] not in unchanged], response["materials"])
        if followup:
            fingerprint = digest([fingerprint, followup, request_id] if "question" in followup
                                 else [fingerprint, followup])
        reuse_key = digest([target_id, scenario_id, fingerprint, *methods.values()])
        base = dict(target_type=target_type, target_id=target_id, scenario_id=scenario_id, purpose=purpose,
                    thread_kind=thread_kind, reuse_key=reuse_key, input_fingerprint=fingerprint, snapshot_id=snapshot["snapshot_id"],
                    basis_date=metrics.get("basis_date") or metrics.get("period_date")
                    or max((r["period_date"] for r in rows), default=None), **methods)
        if "usage_notice" in request:
            base["header"] = request["usage_notice"]
        reason, changes = compare(previous if parent else None, rows, methods, response["materials"])
        if target_type == "stock" and parent and previous["reuse_key"] != reuse_key and scenario_id == "stock_initial":
            scenario_id = "stock_recheck"
            scenario = self.scenarios[scenario_id]
            methods.update(calc_version=scenario.calc_version, prompt_version=scenario.prompt_version)
            reuse_key = digest([target_id, scenario_id, fingerprint, *methods.values()])
            base.update(scenario_id=scenario_id, reuse_key=reuse_key, **methods)
            request["scenario_id"] = scenario_id
        if parent and failures and not (followup and "question" in followup):
            check = {**base, "basis_date": previous["basis_date"], "check_id": identity("check"), "request": request,
                     "decision_reason": "fetch_failed", "gaps": failures, "attempt_id": None, "result_id": parent}
            with self.database(write=True) as db:
                db.execute("INSERT INTO research_sync_log VALUES (?,?)", (check["check_id"], json_text(check)))
            return previous
        if thread_kind == "canonical":
            with self.database(write=True) as db:
                result = canonical_hit(db, base)
                if result:
                    check = {**base, "check_id": identity("check"), "request": request, "decision_reason": "reused",
                             "basis_date": result["basis_date"], "attempt_id": None, "result_id": result["result_id"]}
                    log_check(db, check)
                    return result
                failed = db.execute(
                    "SELECT attempt_id FROM research_attempt WHERE json_extract(receipt, '$.reuse_key')=? "
                    "AND json_extract(receipt, '$.purpose')=? AND json_extract(receipt, '$.target_type')=? "
                    "AND json_extract(receipt, '$.thread_kind')='canonical' "
                    "AND (SELECT as_of FROM data_snapshot WHERE snapshot_id=json_extract(receipt,'$.snapshot_id'))<=? "
                    "AND json_extract(receipt, '$.status') IN ('failed','timed_out','interrupted') "
                    "ORDER BY rowid DESC LIMIT 1", (reuse_key, purpose, target_type, snapshot["as_of"])).fetchone()
            if failed:
                return self._retry(failed["attempt_id"], background=background, request=request)
        previous_materials = {m["id"] for m in previous["public_input"]["materials"]} if parent else set()
        allowed = set(scenario.depends_on)
        if target_type == "stock":
            allowed.update("industry:" + m["index_symbol"] for m in metrics.get("memberships", []))
        public = {**request, **base, "allowed_dependencies": sorted(allowed),
                  "changed_material_ids": [m["id"] for m in response["materials"] if m["id"] not in previous_materials], "snapshot": snapshot, "observations": rows, "coverage": coverage,
                  "precomputed_metrics": metrics, "parent_result_id": parent, "decision_reason": reason, "changed_points": changes,
                  "active_hypotheses": active if scenario_id == "stock_recheck" else [],
                  "gaps": gaps, "materials": response["materials"],
                  "evidence_ids": [row["id"] for row in rows + response["materials"]]}
        if thread_kind == "adhoc":
            with self.database() as db:
                public["canonical_context"] = context_for(db, base, snapshot, cross_horizon)
        if not has_core(scenario_id, metrics) and not (target_type == "stock" and
                any(m.get("content") or m.get("sections") for m in response["materials"])):
            result = dict(**base, result_id=identity("result"), schema_version="v1", status="insufficient_evidence",
                          attempt_id=None, task_id=None, delivered_at=timestamp(self.clock()), raw_reply=None,
                          parent_result_id=parent, public_input=public, precomputed_metrics=metrics, gaps=gaps,
                          frozen_input_ref=snapshot["snapshot_id"], removed_dependency_tags=[],
                          payload=dict(headline="核心依据不足", findings=[], hypotheses=[], gaps=gaps))
            check = dict(**base, check_id=identity("check"), request=request,
                         decision_reason="insufficient_evidence", attempt_id=None, result_id=result["result_id"])
            with self.database(write=True) as db:
                prior = canonical_hit(db, base, insufficient=True, parent=parent) if thread_kind == "canonical" else None
                if prior:
                    result = prior
                    check["result_id"] = prior["result_id"]
                else:
                    archive(db, result)
                log_check(db, check)
            return result
        execution = dict(public_input=public, prompt=scenario.prompt, schema=ScenarioReply.model_json_schema(),
                         model_id=methods["executor_model_id"])
        task_id, attempt_id = identity("task"), identity("attempt")
        check = dict(**base, check_id=identity("check"), request=request, decision_reason=reason,
                     changed_points=changes, attempt_id=attempt_id, result_id=None)
        receipt = dict(**base, task_id=task_id, attempt_id=attempt_id, status="running", receipt_version=2)
        return self._claim(base, execution, receipt, check, new_task=True, background=background)

    def _claim(self, base, execution, receipt, check, *, new_task, background):
        task_id, attempt_id = receipt["task_id"], receipt["attempt_id"]
        with ExitStack() as ownership:
            ownership.enter_context(attempt_lock(self.data_dir, attempt_id))
            receipt["status"] = "pending" if background else "running"
            with self.database(write=True) as db:
                if receipt["thread_kind"] == "canonical":
                    delivered = canonical_hit(db, base)
                    if delivered:
                        log_check(db, {**check, "decision_reason": "reused", "attempt_id": None,
                                       "result_id": delivered["result_id"], "basis_date": delivered["basis_date"]})
                        return delivered
                active = in_flight(db, receipt)
                if active:
                    log_check(db, {**check, "decision_reason": "single_flight", "attempt_id": active["attempt_id"]})
                    return active
                initialize_scenario_receipt(self.data_dir, execution, receipt, self.executor)
                if new_task:
                    db.execute("INSERT INTO research_task VALUES (?,?)", (task_id, json_text(execution["public_input"])))
                db.execute("INSERT INTO research_attempt VALUES (?,?,?)", (attempt_id, task_id, json_text(receipt)))
                log_check(db, check)
            if background:
                lease = ownership.pop_all()
                try:
                    self.runner.submit_job(attempt_id, self._execute_pending, lease, base, execution, receipt, check)
                except (ValueError, RuntimeError):
                    lease.close()
                    raise
                return dict(receipt)
            return self._execute_frozen(base, execution, receipt, check)

    def _execute_pending(self, lease, base, execution, receipt, check):
        with lease:
            with self.database(write=True) as db:
                stored = json.loads(db.execute("SELECT receipt FROM research_attempt WHERE attempt_id=?",
                                               (receipt["attempt_id"],)).fetchone()[0])
                if stored["status"] != "pending":
                    return stored
                receipt = store_receipt(db, {**stored, "status": "running"})
            return self._execute_frozen(base, execution, receipt, check)

    def _execute_frozen(self, base, execution, receipt, check):
        if execution.get("stage") == "explore":
            from roll.v3.holding_research import investigate
            try:
                execution = investigate(self, base, execution, receipt, check)
            except (ValueError, OSError, AttemptStopped) as error:
                with self.database(write=True) as db:
                    return self._finish_failure(db, receipt, error)
        public = execution["public_input"]
        parent = public["parent_result_id"]
        metrics = public["precomputed_metrics"]
        task_id, attempt_id = receipt["task_id"], receipt["attempt_id"]
        thread_kind = public["thread_kind"]
        try:
            if execution.get("stage") == "conclude" and isinstance(self.executor, OfflineExecutor):
                from roll.v3.holding_research import offline_conclusion
                raw = offline_conclusion(public)
            else:
                raw = execute_scenario(self.data_dir, execution, receipt, self.executor)
            reply, removed = _validate(raw, public)
        except (ValueError, OSError, AttemptStopped) as error:
            with self.database(write=True) as db:
                return self._finish_failure(db, receipt, error)
        result = dict(**base, result_id=identity("result"), attempt_id=attempt_id, task_id=task_id,
                      schema_version="v1", status="delivered", delivered_at=timestamp(self.clock()),
                      frozen_input_ref=receipt["input_ref"], parent_result_id=parent, public_input=public,
                      precomputed_metrics=metrics, gaps=public["gaps"], raw_reply=raw, payload=reply,
                      removed_dependency_tags=removed)
        if public.get("inquiry"):
            result["web_leads"] = receipt.get("web_leads", [])
        with self.database(write=True) as db:
            state = db.execute("SELECT receipt FROM research_attempt WHERE attempt_id=?", (attempt_id,)).fetchone()
            stored = json.loads(state[0])
            if stored["status"] != "running":
                return store_receipt(db, cancelled(stored)) if stored["status"] == "cancelling" else stored
            if public.get("inquiry") and thread_kind == "canonical":
                head = db.execute("SELECT result_id FROM research_current WHERE target_type='stock' AND "
                                  "target_id=? AND scenario_id='stock_initial' AND purpose=?",
                                  (base["target_id"], base["purpose"])).fetchone()
                if (head[0] if head else None) != parent:
                    return self._finish_failure(db, receipt, HarnessFailure(
                        "superseded", "本次取证期间已有新判断，请基于新判断追问。"))
            archive(db, result)
            if public.get("inquiry"):
                from roll.v3.holding_evaluation import register_assessment
                register_assessment(db, result)
            if thread_kind == "canonical":
                promote(db, result)
            store_receipt(db, {**receipt, "status": "delivered", "result_id": result["result_id"],
                               "removed_dependency_tags": removed})
            check["result_id"] = result["result_id"]
            check["removed_dependency_tags"] = removed
            db.execute("UPDATE research_sync_log SET record=? WHERE check_id=?",
                       (json_text(check), check["check_id"]))
        return result

    @staticmethod
    def _finish_failure(db, receipt, error):
        stored = json.loads(db.execute("SELECT receipt FROM research_attempt WHERE attempt_id=?",
                                       (receipt["attempt_id"],)).fetchone()[0])
        if stored["status"] == "cancelling":
            return store_receipt(db, cancelled(stored))
        if stored["status"] != "running":
            return stored
        if isinstance(error, AttemptStopped):
            return store_receipt(db, {**receipt, "status": error.status, "termination_reason": error.status,
                                      "error": str(error)})
        kind = error.kind if isinstance(error, HarnessFailure) else "invalid_response"
        return store_receipt(db, {**receipt, "status": "failed", "failure_kind": kind, "error": str(error)})

    def recover_orphans(self):
        from roll.v3.research_runner import recover_orphans
        return recover_orphans(self.data_dir)

    def retry(self, attempt_id, *, background=False):
        service = self._bound_service(self.attempt(attempt_id)["purpose"]) if self.resolve_executor else self
        return service._retry(attempt_id, background=background, request=None)

    def _retry(self, attempt_id, *, background, request):
        previous = self.attempt(attempt_id)
        if previous["status"] not in ("failed", "timed_out", "interrupted", "cancelled"):
            raise ValueError("仅可重试已中断或失败的场景尝试")
        if not previous.get("execution_sha256"):
            raise ValueError("缺少冻结场景请求")
        frozen = (Path(self.data_dir) / previous["input_ref"]).read_bytes()
        if sha256(frozen).hexdigest() != previous["execution_sha256"]:
            raise ValueError("冻结请求的内容指纹不一致")
        execution = json.loads(frozen)
        if execution["model_id"] != getattr(self.executor, "model_id", "offline@v1"):
            raise ValueError("重试须使用冻结请求绑定的模型")
        with self.database() as db:
            check = json.loads(db.execute(
                "SELECT record FROM research_sync_log WHERE json_extract(record, '$.attempt_id')=? "
                "ORDER BY rowid LIMIT 1", (attempt_id,)).fetchone()[0])
        if request is not None:
            check["request"] = request
        # Restore the result context bound to both the original receipt and the frozen public input.
        public = execution["public_input"]
        base = {key: public[key] for key in previous.keys() & public.keys()}
        task_id, new_id = previous["task_id"], identity("attempt")
        check.update(attempt_id=new_id, check_id=identity("check"), decision_reason="retry_frozen",
                     retried_attempt_id=attempt_id, result_id=None)
        receipt = dict(**base, task_id=task_id, attempt_id=new_id, status="running", receipt_version=2)
        return self._claim(base, execution, receipt, check, new_task=False, background=background)

    def replay(self, result_id):
        with self.database() as db:
            return read_result(db, result_id)

    def history(self, target_id, purpose="LIVE_RUN", *, target_type="market", scenario_id=None, thread_kind="canonical"):
        with self.database() as db:
            return history_records(db, target_type, target_id, purpose, scenario_id, thread_kind)

    def current(self, target_id, scenario_id, purpose="LIVE_RUN", *, target_type="market", as_of=None):
        if target_type == "stock":
            scenario_id = "stock_initial"
        with self.database() as db:
            if as_of is not None:
                ensure_schema(db, MARKET_SCHEMA)
                base = dict(target_type=target_type, target_id=target_id, scenario_id=scenario_id, purpose=purpose)
                row = visible_results(db, base, utc_timestamp(as_of)).fetchone()
                return json.loads(row[0]) if row else None
            row = db.execute("SELECT result_id FROM research_current WHERE target_type=? AND target_id=? "
                             "AND scenario_id=? AND purpose=?", (target_type,target_id,scenario_id,purpose)).fetchone()
        return self.replay(row[0]) if row else None

    def stock_status(self, target_id, *, as_of, purpose="LIVE_RUN"):
        from roll.v3.research_upstream import stock_status
        return stock_status(self, target_id, timestamp(as_of), purpose)

    def confirm_display(self, result_id, *, fulfilled_ids=(), displayed_hypothesis_ids=None):
        from roll.v3.research_hypotheses import confirm

        result = self.replay(result_id)
        with self.database(write=True) as db:
            return confirm(db, result, timestamp(self.clock()), set(fulfilled_ids), displayed_hypothesis_ids)

    def hypothesis_history(self, target_id, purpose="LIVE_RUN"):
        from roll.v3.research_hypotheses import history

        with self.database() as db:
            return history(db, target_id, purpose)

    def active_hypotheses(self, target_id, purpose="LIVE_RUN", *, as_of=None):
        current = self.current(target_id, "stock_initial", purpose, target_type="stock", as_of=as_of)
        return self._open_hypotheses(current, as_of)

    def _open_hypotheses(self, current, as_of):
        if not current:
            return []
        from roll.v3.research_hypotheses import open_hypotheses

        return open_hypotheses(current, self.hypothesis_history(current["target_id"], current["purpose"]), as_of)

    def sync_log(self):
        with self.database() as db:
            return [json.loads(row[0]) for row in db.execute("SELECT record FROM research_sync_log ORDER BY rowid")]

    def tasks(self):
        return list_tasks(self.data_dir, kind="scenario")

    def attempt(self, attempt_id):
        return get_attempt(self.data_dir, attempt_id)

    def cancel(self, attempt_id):
        return cancel_attempt(self.data_dir, attempt_id)
