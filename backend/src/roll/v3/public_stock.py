"""Historical SW industry evidence and stock-specific announcement acquisition."""
from datetime import date, timedelta
import os
import re

import httpx

from roll.market.calendar import lookback_sessions
from roll.v3.industry_sources import CLASSIFICATION, CLASSIFICATION_REF, _pages, _sw_data, shenwan_failure
from roll.v3.public_disclosure import DisclosureChallenge, disclosures, missing_segment_fields
from roll.v3.public_fetch import PublicFetch
from roll.v3.storage import timestamp

HISTORY = "https://api.tushare.pro"
SOURCE_ERRORS = (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError, AttributeError, OverflowError)


def _membership(symbol, index, name, stock_name, start, end, source, ref, received):
    return dict(series="industry_membership", symbol=symbol, period_date=start, source=source, locator=ref,
                received_at=received, available_at=received, unit="行业代码", basis_version=CLASSIFICATION,
                value=dict(index_symbol=index, index_name=name, classification=CLASSIFICATION,
                           classification_ref=CLASSIFICATION_REF, member_name=stock_name,
                           effective_start=start, effective_end=end, membership_basis=ref))


def _history(client, symbol, token, clock):
    for current in ("N", "Y"):
        params = {"ts_code": symbol, "is_new": current}
        response = client.post(HISTORY, json=dict(api_name="index_member_all", token=token, params=params,
                               fields="ts_code,name,l2_code,l2_name,in_date,out_date"))
        response.raise_for_status()
        body = response.json()
        if body["code"] != 0:
            raise ValueError("申万行业成分授权接口未返回成功")
        data = body["data"]
        received = timestamp(clock())
        for values in data["items"]:
            row = dict(zip(data["fields"], values, strict=True))
            if row["ts_code"] != symbol:
                continue
            end = str(date.fromisoformat(row["out_date"]) - timedelta(days=1)) if row["out_date"] else received[:10]
            yield _membership(symbol, row["l2_code"], row["l2_name"], row["name"],
                              str(date.fromisoformat(row["in_date"])), end, "Tushare 申万行业成分",
                              f"https://tushare.pro/document/2?doc_id=335#{symbol}/{current}", received)


def _missing_intervals(members, start, end):
    cursor = date.fromisoformat(start)
    limit = date.fromisoformat(end)
    missing = []
    for interval in sorted((row["value"] for row in members), key=lambda item: item["effective_start"]):
        left = max(cursor, date.fromisoformat(interval["effective_start"]))
        right = min(limit, date.fromisoformat(interval["effective_end"]))
        if left > right:
            continue
        if left > cursor:
            missing.append([cursor.isoformat(), (left - timedelta(days=1)).isoformat()])
        cursor = right + timedelta(days=1)
    if cursor <= limit:
        missing.append([cursor.isoformat(), end])
    return missing


def _members(client, symbol, clock):
    for sector, _ in _pages(client, "current", {"indextype": "二级行业"}):
        code = sector["swindexcode"]
        for member, ref in _pages(client, "details/component_stocks", {"swindexcode": code}):
            if member["stockcode"] != symbol.split(".")[0]:
                continue
            received = timestamp(clock())
            yield _membership(symbol, code + ".SI", sector["swindexname"], member["stockname"],
                              str(date.fromisoformat(member["beginningdate"][:10])), received[:10],
                              "申万宏源研究", ref, received)
            return


def _industry_quotes(client, series, days, clock):
    if not days:
        return
    symbol = series.split(":")[1]
    code = symbol.split(".")[0]
    data, ref = _sw_data(client, "trend", {"swindexcode": code, "period": "DAY"})
    received = timestamp(clock())
    for row in data:
        if row["swindexcode"] != code:
            raise ValueError("行业行情代码不符")
        day = row["bargaindate"]
        if day in days:
            close = float(row["closeindex"])
            if close <= 0:
                raise ValueError("指数收盘点位无效")
            yield dict(series=series, symbol=symbol, period_date=day, value=dict(close=close),
                       unit={"price": "index_point"}, basis_version=CLASSIFICATION, source="申万宏源研究",
                       locator=ref, received_at=received, available_at=received)


def collect_stock(request, *, client, clock, data_dir):
    deps = {d["series"] for d in request["dependencies"]}
    observations, materials, gaps = [], [], []

    def failure(series, source, error, *, publisher=False):
        status = f"HTTP {error.response.status_code}" if isinstance(error, httpx.HTTPStatusError) else type(error).__name__
        if publisher:
            status = shenwan_failure(error) or status
        gaps.append(dict(series=series, reason="fetch_failed", required_evidence=f"重新核验{source}（{status}）"))

    symbol = request["target_id"]
    receipts = []
    membership_targets = [symbol] if request["target_type"] == "stock" and "industry_membership" in deps else []
    if "industry_membership" in request.get("native_series", ()):
        membership_targets = request.get("watch_symbols", ())
    quote_days = {s: set(request["missing_sessions"].get(s, ())) for s in deps if s.startswith("industry:")}
    scope = next((w for w in request.get("scope", ()) if w["series"] == "industry_membership"), {})
    end = scope.get("end", request["as_of"][:10])
    history_days = lookback_sessions(end, 121) if membership_targets else ()
    start = max(history_days[0] if history_days else end, scope.get("start", ""))
    if request.get("verification_group") == "industry" and scope:
        start = scope["start"]
    elif window := request.get("refresh_range"):
        start, end = window
    sync_days = history_days if "industry_index" in request.get("native_series", ()) else ()
    for target in membership_targets:
        members = []
        offset = len(gaps)
        if token := os.environ.get("TUSHARE_TOKEN"):
            try:
                members.extend(_history(client, target, token, clock))
            except SOURCE_ERRORS as error:
                failure("industry_membership", "Tushare 申万行业历史归属", error)
        missing = _missing_intervals(members, start, end)
        if missing:
            try:
                current = next(_members(client, target, clock), None)
                if current is None:
                    raise ValueError("缺少有据的归属区间")
                members.append(current)
                missing = _missing_intervals(members, start, end)
            except SOURCE_ERRORS as error:
                failure("industry_membership", "申万行业归属与有效期", error, publisher=True)
        observations.extend(members)
        if missing and not token and len(gaps) == offset:
            gaps.append(dict(series="industry_membership", reason="source_unconnected",
                             required_evidence=f"{target} 历史归属缺少 Tushare 数据连接"))
        if missing and members:
            ranges = "、".join(f"{left} 至 {right}" for left, right in missing)
            gaps.append(dict(series="industry_membership", reason="fetch_failed",
                             required_evidence=f"补齐 {target} 在 {ranges} 的有据行业归属"))
        failures = gaps[offset:]
        intervals = [{key: row["value"][key] for key in ("index_symbol", "effective_start", "effective_end")}
                     for row in members]
        status = "partial" if failures else "obtained"
        if missing == [[start, end]]:
            status = "fetch_failed"
        receipts.append(dict(series="industry_membership", symbol=target, status=status,
                             window=[start, end], remaining_intervals=missing, history_source_configured=bool(token),
                             source=sorted({r["source"] for r in members}), failures=failures, intervals=intervals))
        for interval in intervals:
            days = {day for day in sync_days if interval["effective_start"] <= day <= interval["effective_end"]}
            if days:
                quote_days.setdefault("industry:" + interval["index_symbol"], set()).update(days)
    for series, days in sorted(quote_days.items()):
        try:
            observations.extend(_industry_quotes(client, series, days, clock))
        except SOURCE_ERRORS as error:
            failure(series, "申万行业指数", error, publisher=True)
            receipts.append(dict(series=series, source="申万宏源研究", status="fetch_failed", failures=gaps[-1:]))
            break
    targets = []
    body = request["target_type"] == "stock" and (
        request.get("disclosures_only") or
        "stock:financial_disclosure" in deps or
        ("industry_membership" in deps and request.get("verification_group") is None))
    if body:
        targets = [symbol]
    elif "announcement" in request.get("native_series", ()):
        targets = request.get("watch_symbols", ())
    for target in targets:
        docs = []
        fetch = PublicFetch(data_dir, client, clock, symbol=target)
        reader = client if request.get("verification_group") else fetch
        try:
            docs.extend(disclosures(reader, request, target, clock=clock, body=body))
        except SOURCE_ERRORS as error:
            failure("stock:financial_disclosure", f"{target} 定期报告目录及分部原表", error)
            if (isinstance(error, DisclosureChallenge) or isinstance(error, httpx.HTTPStatusError)
                    and error.response.status_code in (401, 403, 429)) and not body:
                materials.extend(docs)
                break
        if body and (key := os.environ.get("INVESTODAY_API_KEY")):
            from roll.v3.investoday_disclosure import supplement
            question = request.get("question") or ""
            want_products = bool(re.search("分产品|主营产品|产品收入|产品占比", question))
            want_reports = bool(question or request.get("disclosures_only") or request.get("verification_group"))
            directories = [d for d in docs if d["kind"] == "directory"]
            fetch.revision = sorted((doc["document_id"], doc["revision"]) for doc in directories)
            if (fetch.limit("report") and want_reports) or (fetch.limit("products") and want_products):
                extra, attempts = supplement(fetch, key, target, request, docs, clock,
                    reports_needed=want_reports and bool(fetch.limit("report")),
                    products_needed=want_products and bool(fetch.limit("products")))
            else:
                extra, attempts = [], []
                receipts.append(dict(series="stock:financial_disclosure", source="Investoday",
                    status="not_requested", requested=False, reason="缺少本次取证需要或费用授权"))
            docs.extend(extra)
            receipts.extend(attempts)
            for attempt in attempts:
                if attempt["status"] in ("fetch_failed", "partial"):
                    gaps.append(dict(series="stock:financial_disclosure", reason="fetch_failed",
                        required_evidence=f"核验 Investoday {attempt['endpoint']}（{attempt['status']}，"
                        f"HTTP {attempt.get('http_status')}，业务码 {attempt.get('business_code')}）"))
        receipts.extend(r for r in fetch.receipts if r["source"] != "Investoday")
        materials.extend(docs)
        for doc in docs:
            if (doc["kind"] == "report" and doc["period_date"].endswith(("06-30", "12-31"))
                    and doc["source"] != "Investoday 公司主营产品" and (missing := missing_segment_fields(doc))):
                gaps.append(dict(series="stock:financial_disclosure", reason="source_unconnected",
                                 required_evidence=f"{doc['title']}（{doc['document_id']}）需核实原表" + "、".join(missing)))
    return dict(observations=observations, materials=materials, gaps=gaps, source_receipts=receipts)
