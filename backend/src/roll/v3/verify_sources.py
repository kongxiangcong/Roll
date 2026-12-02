"""Explicit, isolated verification of the public inputs used by scenario research."""
from collections import defaultdict
from datetime import date, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from urllib.parse import parse_qsl

import httpx

from roll.market.calendar import lookback_sessions
from roll.v3.industry_sources import ShenwanCAError, shenwan_mounts
from roll.v3.market_sources import ACTION_PATH, FUYAO, fuyao_data
from roll.v3.public_macro import NBS_SCHEDULE
from roll.v3.public_research import PublicResearchProvider, research_service
from roll.v3.research_materials import freeze_disclosure
from roll.v3.research_horizons import CN10Y, PE, calculate_long
from roll.v3.research_scenarios import OfflineExecutor, SCENARIOS
from roll.v3.research_series import storage_key
from roll.v3.storage import instant

DISCLOSURE = "stock:financial_disclosure"
GROUPS = {
    "csindex": (PE,), "chinabond": (CN10Y,),
    "pbc": ("macro:tsf_yoy", "macro:m1_yoy"),
    "nbs": ("macro:pmi_new_orders", "macro:cpi_yoy", "macro:ppi_yoy"),
    "indices": ("index:000300.SH", "index:000852.SH"),
    "breadth": ("market:breadth",), "margin": ("market:margin_buy",), "etf": ("market:etf_flow",),
    "stock-quotes": ("daily_bar", "adjustment_factor"),
    "industry": ("industry_membership",), "disclosure": (DISCLOSURE,),
}
SCENARIO_KEYS = {name: {d["series"]: d for d in scenario.dependencies}
                 for name, scenario in SCENARIOS.items() if name != "industry_context"}
SCENARIO_KEYS["stock_initial"][DISCLOSURE] = {"required": False}
SCENARIO_KEYS["stock_recheck"][DISCLOSURE] = {"required": False}
ALL_KEYS = set().union(*SCENARIO_KEYS.values())
SAFE_PARAMS = set("""startDate endDate indexCode qxId gjqx locale detailsDate stockCode pageHelp.pageNo
    pageHelp.pageSize thscode start_date end_date start_time end_time from to param STAT_DATE TABKEY reportTime
    swindexcode indextype period page page_size stock seDate pageNum pageSize category api_name ts_code
    is_new stockid id start end range nav_type txtStart txtEnd CATALOGID sqlId""".split())


def register_verification(commands):
    command = commands.add_parser("verify-sources", help="在独立子目录采集并复拉，输出逐源签收回执")
    command.add_argument("--source", action="append", choices=sorted(ALL_KEYS | GROUPS.keys()),
                         help="仅验证所选来源或序列，可重复给出")
    command.add_argument("--symbol", default="600362.SH")
    command.add_argument("--start", type=date.fromisoformat, help="观察起日（含）")
    command.add_argument("--end", type=date.fromisoformat, help="观察止日（含）")
    command.set_defaults(handler=verify_sources)


class RecordingTransport(httpx.BaseTransport):
    def __init__(self, transport):
        self.upstream = transport
        self.client = (httpx.Client(transport=httpx.HTTPTransport(), mounts=shenwan_mounts())
                       if transport is None else None)
        self.events = []
        self.stopped = {}
        self.skipped = []

    def handle_request(self, request):
        # Copy only public request selectors. Headers, tokens, response text and
        # exception strings can contain credentials and never belong in a receipt.
        scope = request.url.host, request.url.path if request.url.host == "query.sse.com.cn" else ""
        fields = dict(request.url.params)
        if request.method == "POST":
            if "json" in request.headers.get("content-type", ""):
                body = json.loads(request.content)
                fields.update(body.get("params", {}), api_name=body.get("api_name"))
            else:
                fields.update(parse_qsl(request.content.decode()))
        event = dict(method=request.method, locator=f"{request.url.scheme}://{request.url.host}{request.url.path}",
                     inputs={k: v for k, v in fields.items() if k in SAFE_PARAMS}, status_code=None)
        stopped = self.stopped.get(scope)
        schedule_after_timeout = (stopped and stopped.get("timeout") and event["locator"] == NBS_SCHEDULE
                                  and stopped["locator"] != NBS_SCHEDULE)
        if stopped and not schedule_after_timeout:
            event.update(error="source_stopped", stopped_after=stopped)
            self.skipped.append(event)
            raise httpx.RequestError("本次验收已停止访问受限来源", request=request)
        self.events.append(event)
        try:
            response = (self.client.send(request, stream=True) if self.client else
                        self.upstream.handle_request(request))
            event["status_code"] = response.status_code
            content = response.read()
            event["sha256"] = sha256(content).hexdigest()
            if event["locator"] == FUYAO + ACTION_PATH and response.status_code == 200:
                try:
                    data = fuyao_data(content, ACTION_PATH, fields["thscode"])
                    event["no_events"] = not data["item"]
                except (KeyError, TypeError, ValueError):
                    event["no_events"] = False
            prefix = content[:8192].decode("utf-8", errors="ignore")
            challenge = ("<" in prefix and re.search(
                r"(?:<title[^>]*>[^<]*|<html[^>]*>\s*)(?:验证码|访问验证|安全验证|captcha|access denied|just a moment)",
                prefix, re.I))
            if response.status_code in (401, 403, 429) or challenge:
                self.stopped[scope] = dict(locator=event["locator"], status_code=response.status_code)
            if challenge:
                event["error"] = "access_challenge"
                response.close()
                raise httpx.RequestError("公开来源返回访问验证", request=request)
            return response
        except (httpx.HTTPError, ShenwanCAError) as error:
            event.setdefault("error", type(error).__name__)
            self.stopped[scope] = dict(locator=event["locator"], status_code=event["status_code"], error=event["error"],
                                       timeout=isinstance(error, httpx.TimeoutException))
            raise


def evidence(row):
    value = row.get("value", row.get("payload"))
    day = row.get("period_date", row.get("trade_date"))
    if isinstance(value, dict) and row.get("series", "").startswith(("industry:", "industry_membership")):
        value = {k: v for k, v in value.items() if k not in ("version_hash", "queried_history_start")}
    if value is None and row.get("kind"):
        value = {"kind": row["kind"], "title": row["title"],
                 "sections": [s["title"] for s in row.get("sections", [])]}
    frozen = freeze_disclosure(row, row["received_at"]) if row.get("kind") == "report" else None
    fingerprint = frozen["sha256"] if frozen else row.get("sha256") or sha256(
        json.dumps(value, sort_keys=True, default=str, ensure_ascii=False).encode()).hexdigest()
    return dict(period_date=day, source=row.get("source"), locator=row.get("locator") or row.get("source_ref"),
                unit=row.get("unit"), basis_version=row.get("basis_version", row.get("revision")),
                disclosed_at=row.get("disclosed_at"), received_at=row.get("received_at"),
                available_at=row.get("available_at"), selected_available_at=row.get("selected_available_at"),
                value=value, symbol=row.get("symbol"),
                sha256=fingerprint)


class Acquisition:
    def __init__(self, provider, transport, selected, start, end):
        self.provider, self.transport, self.selected = provider, transport, selected
        self.start, self.end = start, end
        self.receipts = {key: dict(http=[], scopes=[], gaps=[], deliveries=[], parsed=dict(count=0, coverage=[]))
                         for key in sorted(selected)}
        self.rows = defaultdict(dict)

    def __call__(self, request):
        return self.acquire(request, None)

    def acquire(self, request, commit):
        batch = dict(observations=[], native_observations=[], materials=[], gaps=[], source_receipts=[])
        deps = {d["series"]: d for d in request["dependencies"]}
        for group, keys in GROUPS.items():
            chosen = set(keys) & self.selected
            wanted = chosen & deps.keys()
            if group == "industry" and chosen:
                wanted.update(k for k in deps if k.startswith("industry:"))
            if (group == "disclosure" and chosen and request["target_type"] == "stock"
                    and "industry_membership" in deps):
                wanted.add(DISCLOSURE)
            if not wanted:
                continue
            relevant = [deps[k] if k in deps else dict(series=k) for k in sorted(wanted)]
            # Adjustment factors share the authorized stock quote endpoint.
            if wanted == {"adjustment_factor"}:
                relevant.append(deps["daily_bar"])
            windows, missing = [], {}
            for dep in relevant:
                key = dep["series"]
                stored = storage_key(key, request["target_id"])
                window = next((w for w in request["scope"] if (w["series"], w["symbol"]) == stored), None)
                if window is None:
                    continue
                start, end = self.start or window["start"], self.end or window["end"]
                if key == "industry_membership" and not self.start:
                    sessions = lookback_sessions(end, dep["window"])
                    start = sessions[0] if sessions else end
                elif not self.start and self.end and not dep.get("history_start"):
                    span = date.fromisoformat(window["end"]) - date.fromisoformat(window["start"])
                    start = str(date.fromisoformat(end) - span)
                windows.append({**window, "start": start, "end": end})
                if "交易日" in dep.get("cadence", ""):
                    period = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
                    count = min(period, dep["window"]) if not self.start else period
                    missing[key] = [d for d in lookback_sessions(end, count) if d >= start]
            end = self.end or request["as_of"][:10]
            start = self.start or min((w["start"] for w in windows), default=end)
            incoming = dict(request, dependencies=relevant, scope=windows, missing_sessions=missing,
                            revision_periods={}, refresh_range=[start, end], verification_group=group)
            if group == "disclosure":
                start = self.start or str(date.fromisoformat(end) - timedelta(days=550))
                incoming["disclosure_window"] = [start, end]
            offset = len(self.transport.events)
            skipped = len(self.transport.skipped)
            streamed = []

            def record_segment(rows):
                commit(rows)
                streamed.extend(rows)

            response = self.provider.acquire(incoming, record_segment if commit else None)
            recipients = wanted & chosen or chosen
            for key in recipients:
                rec = self.receipts[key]
                rec.setdefault("attempts", []).extend(r for r in response.get("source_receipts", []) if r["series"] == key)
                rec["http"].extend(self.transport.events[offset:])
                if stopped := self.transport.skipped[skipped:]:
                    rec.setdefault("stopped_sources", []).extend(stopped)
                rec["scopes"].append(dict(target=request["target_id"], scenario=request["scenario_id"],
                                          start=start, end=end))
                for gap in response.get("gaps", []):
                    if gap["series"] == key or (group == "industry" and gap["series"].startswith("industry:")):
                        if gap not in rec["gaps"]:
                            rec["gaps"].append(gap)
                for row in streamed + response.get("observations", []) + response.get("native_observations", []) + response.get("materials", []):
                    series = row.get("series", DISCLOSURE)
                    if series == "daily_bar" and row.get("symbol") in ("000300.SH", "000852.SH"):
                        series = "index:" + row["symbol"]
                    if series != key and not (group == "industry" and series.startswith("industry:") or
                                              group == "etf" and series in ("etf_shares", "etf_nav")):
                        continue
                    sample = evidence(row)
                    self.rows[key][series, sample["symbol"], sample["period_date"], sample["sha256"], sample["locator"]] = sample
            for bucket in batch:
                batch[bucket].extend(response.get(bucket, []))
        return batch


def evidence_version(sample):
    return sample["period_date"], sample["locator"], sample["sha256"], sample["disclosed_at"]


def delivered(result, key, acquired):
    public = result["public_input"]
    rows = [r for r in public["observations"] if r["series"] == key
            or (key == "industry_membership" and r["series"].startswith("industry:"))]
    if key == DISCLOSURE:
        rows = public["materials"]

    identities = {evidence_version(sample) for sample in acquired.values()}

    def matches(row):
        if key == "market:etf_flow":
            return any(evidence_version(evidence(r)) in identities for r in row.get("inputs", []))
        return evidence_version(evidence(row)) in identities
    matched = [r for r in rows if matches(r)]
    cited = {ref for finding in result["payload"]["findings"] for ref in finding["evidence_refs"]}
    return dict(status=result["status"], snapshot_id=result["snapshot_id"], result_id=result["result_id"], scenario=result["scenario_id"],
                basis_date=result["basis_date"], selected_count=len(matched), frozen_count=len(rows),
                cited_count=sum(r["id"] in cited for r in matched),
                selected_sample=evidence(matched[-1]) if matched else None,
                latest_selected=max((r.get("period_date") or "" for r in rows), default=None),
                gaps=[g for g in public["gaps"] if g["series"] == key])


def public_receipt(value, secrets):
    """Upstream-supplied document locators can include signed download parameters."""
    if isinstance(value, dict):
        return {key: public_receipt(item, secrets) for key, item in value.items()}
    if isinstance(value, list):
        return [public_receipt(item, secrets) for item in value]
    if isinstance(value, str):
        value = re.sub(r"([?&])([\w.-]+)=([^&#\s]*)",
                       lambda m: m[0] if m[2] in SAFE_PARAMS else m[1] + m[2] + "=[redacted]", value)
        for secret in secrets:
            value = value.replace(secret, "[redacted]")
    return value


def verify_sources(args, path):
    selected = set().union(*(GROUPS.get(name, (name,)) for name in args.source)) if args.source else ALL_KEYS
    options = args.research_options
    if os.environ.get("ROLL_ENV") == "test" and options["transport"] is None:
        raise ValueError("ROLL_ENV=test 的逐源验收需要注入离线 HTTP transport")
    clock = options.get("clock", instant)
    today = instant(clock()).date()
    if args.end and args.end > today or args.start and args.start > (args.end or today):
        raise ValueError("观察区间须按日期升序，且不得晚于采集日")
    symbol = args.symbol.upper()
    if not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", symbol):
        raise ValueError("股票须使用六位代码及交易所后缀")
    directory = Path(path) / "verify-sources"
    transport = RecordingTransport(options["transport"])
    acquisition = Acquisition(PublicResearchProvider(directory, clock, transport), transport, selected,
                              args.start.isoformat() if args.start else None, args.end.isoformat() if args.end else None)
    service = research_service(directory, research_provider=acquisition, clock=clock,
                               executor=options["executor"] or OfflineExecutor())
    passes = []
    try:
        for _ in range(2):
            results = {}
            for scenario, deps in SCENARIO_KEYS.items():
                if not selected.intersection(deps):
                    continue
                stock = scenario.startswith("stock")
                result = service.run(target_type="stock" if stock else "market", target_id=symbol if stock else "CN",
                                     scenario_id=scenario)
                results[scenario] = result
                for key in selected.intersection(deps):
                    info = delivered(result, key, acquisition.rows[key])
                    if info not in acquisition.receipts[key]["deliveries"]:
                        acquisition.receipts[key]["deliveries"].append(info)
            with service.database() as db:
                passes.append(dict(results={name: r["result_id"] for name, r in results.items()},
                                   observations=db.execute("SELECT COUNT(*) FROM observation").fetchone()[0],
                                   attempts=db.execute("SELECT COUNT(*) FROM research_attempt").fetchone()[0]))
    finally:
        if options["transport"] is None:
            transport.client.close()
    required_failures = []
    for key, rec in acquisition.receipts.items():
        samples = sorted(acquisition.rows[key].values(), key=lambda s: s["period_date"] or "")
        if samples:
            rec["parsed"] = dict(count=len(samples), sample=samples[-1],
                                 coverage=[samples[0]["period_date"], samples[-1]["period_date"]])
        deps = [d[key] for d in SCENARIO_KEYS.values() if key in d]
        rec["required"] = any(dep["required"] for dep in deps)
        rec["status"] = "obtained" if samples and any(x["selected_count"] for x in rec["deliveries"]) else "missing"
        if key == "adjustment_factor" and not samples and not rec["gaps"]:
            events = [e for e in [*rec["http"], *rec.get("stopped_sources", [])]
                      if e["locator"] == FUYAO + ACTION_PATH and e["inputs"].get("thscode") == symbol]
            if events and all(e.get("no_events") and not e.get("error") for e in events):
                rec["status"] = "obtained"
                rec["parsed"]["note"] = "核验窗口内无除权除息事件"
        if rec["status"] == "missing":
            gaps = [gap for delivery in rec["deliveries"] for gap in delivery["gaps"]]
            if (rec["http"] or key == "adjustment_factor") and not samples and not rec["gaps"]:
                rec["gaps"].append(dict(series=key, reason="fetch_failed",
                                        required_evidence=f"核验 {key} 的来源响应、字段及指定窗口是否有有效记录"))
            elif gaps:
                rec["status"] = gaps[-1]["reason"]
            elif samples:
                rec["gaps"].append(dict(series=key, reason="outside_delivery_window",
                                        required_evidence="核验统计期、可见时点及交付的快照选择范围"))
        if rec["gaps"]:
            rec["status"] = rec["gaps"][-1]["reason"]
        if rec.get("attempts") and rec["attempts"][-1]["status"] == "partial":
            rec["status"] = "partial"
        if rec["required"] and (rec["status"] != "obtained" or any(
                g.get("blocking") for d in rec["deliveries"] for g in d["gaps"])):
            required_failures.append(key)
    if not args.source:
        short = results["market_short"]["precomputed_metrics"]
        for index in ("000300.SH", "000852.SH"):
            returns = short.get("index_returns", {}).get(index, {})
            if (returns.get("20") is None or short.get("amount_change_20d", {}).get(index) is None):
                required_failures.append(f"index:{index}:20_sessions")
        if not (short.get("breadth") or {}).get("effective_count"):
            required_failures.append("market:breadth:comparable_closes")
    long_result = results.get("market_long", {})
    delivered_pair = long_result.get("precomputed_metrics", {}).get("erp", {}).get("seven_years", {})
    versions = {key: {evidence_version(s) for s in acquisition.rows[key].values()}
                for key in selected & {PE, CN10Y}}
    paired_rows = [row for row in long_result.get("public_input", {}).get("observations", [])
                   if row["series"] in (PE, CN10Y)
                   and (not acquisition.start or row["period_date"] >= acquisition.start)
                   and (not acquisition.end or row["period_date"] <= acquisition.end)
                   and (row["series"] not in versions or evidence_version(evidence(row)) in versions[row["series"]])]
    pair = calculate_long(paired_rows).get("erp", {}).get("seven_years", {})
    pair_ready = pair.get("covered_months", 0) >= 84
    if {PE, CN10Y} <= selected and not pair_ready:
        required_failures.append("long_pair_84_months")
    failed_selected = args.source and any(rec["status"] != "obtained" for rec in acquisition.receipts.values())
    def head_state(receipt):
        heads = receipt["results"].copy()
        if "stock_recheck" in heads:
            heads.pop("stock_initial", None)
        return heads, receipt["observations"], receipt["attempts"]
    unchanged = head_state(passes[0]) == head_state(passes[1])
    passed = unchanged and not required_failures and not failed_selected
    receipt = dict(operation="verify-sources", status="passed" if passed else "not_passed", data_dir=str(directory),
                symbol=symbol, sources=acquisition.receipts, long_pair=pair, delivered_long_pair=delivered_pair,
                long_pair_status=("passed" if pair_ready else "not_passed") if selected & {PE, CN10Y} else "not_requested",
                required_failures=required_failures,
                idempotence=dict(unchanged=unchanged, passes=passes))
    secrets = [os.environ[name] for name in ("FUYAO_API_KEY", "TUSHARE_TOKEN") if os.environ.get(name)]
    return public_receipt(receipt, secrets)
