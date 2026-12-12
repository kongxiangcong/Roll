"""Normalize the publisher's Shenwan classification, quotes and membership evidence."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from datetime import date, datetime, time, timedelta
from math import isfinite
from pathlib import Path
from functools import cache
from threading import Lock
import json
import os
import socket
import ssl
from urllib.parse import urlencode

import httpx

from roll.config import load_runtime_environment
from roll.market.calendar import extended_sessions, lookback_sessions
from roll.v3.market import SHANGHAI, _SCHEMA, utc_timestamp
from roll.v3.public_receipts import source_receipt
from roll.v3.storage import database, ensure_schema, instant, sessions, timestamp


STOCK = '600362.SH'
INDUSTRIAL_METALS = '801055.SI'
SHENWAN = 'https://www.swsresearch.com/institute-sw/api/index_publish'
CLASSIFICATION = '申万行业分类（2021版）'
CLASSIFICATION_REF = 'https://wxweb.swsresearch.com/swsreport/2021_08/328340.pdf'
METALS_ETF = {
    'symbol': '512400.SH',
    'name': '南方中证申万有色金属ETF',
    'tracked_index': '中证申万有色金属指数',
    'source_ref': 'https://www.sse.com.cn/assortment/fund/list/etfinfo/basic/index.shtml?FUNDID=512400',
}
MEMBERSHIP_FIELDS = (
    'index_symbol', 'index_name', 'level', 'classification', 'classification_ref',
    'effective_start', 'effective_end', 'member_name', 'membership_basis',
)


SW2021_START = "2021-12-13"
ANALYSIS = SHENWAN.rsplit("/", 1)[0] + "/index_analysis"
SOURCE_ERRORS = (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, IndexError, ArithmeticError)
BAR_FIELDS = {"open": "openindex", "high": "maxindex", "low": "minindex", "close": "closeindex",
              "volume": "bargainamount", "amount": "bargainsum"}
BAR_UNIT = {"price": "index_point", "volume": "Shenwan bargainamount", "amount": "Shenwan bargainsum"}


class ShenwanCAError(ValueError):
    """The configured publisher CA file could not be loaded."""


def shenwan_verification(ca_file=None):
    path = ca_file or os.environ.get("ROLL_SHENWAN_CA_FILE")
    if not path:
        context = ssl.create_default_context()
        context.load_verify_locations(cafile=Path(__file__).with_name("shenwan-intermediate.pem"))
        context.verify_flags &= ~ssl.VERIFY_X509_PARTIAL_CHAIN
        return context
    try:
        return ssl.create_default_context(cafile=path)
    except OSError as error:
        raise ShenwanCAError("ROLL_SHENWAN_CA_FILE 文件不可读或不是有效的 CA PEM") from error


class _ShenwanTransport(httpx.BaseTransport):
    """Load the CA only when a request actually needs the official publisher."""
    def __init__(self, ca_file=None):
        self.ca_file = ca_file
        self.transport = None

    def handle_request(self, request):
        if self.transport is None:
            self.transport = httpx.HTTPTransport(verify=shenwan_verification(self.ca_file))
        return self.transport.handle_request(request)

    def close(self):
        if self.transport:
            self.transport.close()


def shenwan_mounts(transport=None, *, ca_file=None):
    load_runtime_environment()
    if transport is None:
        return {"https://www.swsresearch.com": _ShenwanTransport(ca_file)}
    return {}


def shenwan_failure(error):
    if isinstance(error, ShenwanCAError):
        return str(error)
    if isinstance(error, httpx.TimeoutException):
        return f"请求超时（{type(error).__name__}）"
    cause = error
    while cause:
        if isinstance(cause, socket.gaierror):
            return "DNS 域名解析失败"
        if isinstance(cause, ssl.SSLCertVerificationError):
            code = getattr(cause, "verify_code", None)
            if code in (2, 20, 21):
                guidance = "签发链不完整，请从可信渠道取得含所需中间 CA 的 PEM 文件，配置 ROLL_SHENWAN_CA_FILE 后重试"
                if not os.environ.get("TUSHARE_TOKEN"):
                    guidance += "；也可配置 TUSHARE_TOKEN 获取历史行业归属"
                return guidance
            if code == 10:
                return "证书已过期"
            if code == 62:
                return "证书主机名不匹配"
            return f"证书校验失败（OpenSSL 错误码 {code}）" if code else "证书校验失败"
        cause = cause.__cause__ or cause.__context__
    return None


def fetch_shenwan(ca_file=None, *, client=None, index_code=INDUSTRIAL_METALS.split(".")[0]):
    """Fetch the publisher's separate quote and membership datasets."""
    verification = shenwan_verification(ca_file)
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                             "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/114.0.0.0 Safari/537.36"}
    with (nullcontext(client) if client is not None else httpx.Client(headers=headers, verify=verification, timeout=20)) as client:
        def capture(route, **params):
            response = client.get(f"{SHENWAN}/{route}/", params={"swindexcode": index_code, **params})
            response.raise_for_status()
            return {"received_at": datetime.now(SHANGHAI).isoformat(),
                    "data": json.loads(response.content, parse_float=str)}

        return capture("trend", period="DAY"), capture("details/component_stocks", page=1, page_size=10000)


def _public_data(capture):
    response = capture['data']
    if str(response['code']) != '200':
        raise ValueError(f"申万指数接口业务码 {response['code']}")
    return response['data']


def _trend_bar(row, symbol, ref, received):
    day = row["bargaindate"]
    if row["swindexcode"] != symbol.split(".")[0]:
        raise ValueError("行业行情代码不符")
    return dict(series="daily_bar", symbol=symbol, trade_date=day, source="shenwan", source_ref=ref,
                received_at=received, assumed_available_at=datetime.combine(date.fromisoformat(day), time(15, 5), SHANGHAI),
                availability_assumption="申万历史日线按所属交易日 15:05 完成重建", unit=BAR_UNIT,
                payload={key: row.get(field) for key, field in BAR_FIELDS.items()})


def _member_record(row, symbol, name, ref, received, *, level):
    observed = instant(received).date().isoformat()
    start = date.fromisoformat(row["beginningdate"][:10]).isoformat()
    if level == 1:
        start = max(start, SW2021_START)
    if start > observed:
        return None
    record = dict(series="industry_membership", symbol=_member_stock(row["stockcode"]), trade_date=start,
                item_id=symbol if level == 1 else "", source="shenwan", source_ref=ref, received_at=received,
                payload=dict(index_symbol=symbol, index_name=name, level=level, classification=CLASSIFICATION,
                             classification_ref=CLASSIFICATION_REF, effective_start=start, effective_end=observed,
                             member_name=row["stockname"], membership_basis="申万现行成分表所列计入日期至采集日"))
    if level == 2:
        # Preserve the legacy import's observation version for an unchanged capture.
        record["payload"].pop("level")
        record["payload"]["membership_basis"] = f"申万{name}现行成分表所列纳入日期，连续归属重建截至成分表采集日"
    return record


def shenwan_observations(trend_capture, members_capture, *, start, end, index_symbol=INDUSTRIAL_METALS,
                         index_name="工业金属", stock=STOCK):
    """Import the original two-file research capture for its requested subject."""
    code = index_symbol.split(".")[0]
    trend_ref = f"{SHENWAN}/trend/?" + urlencode(dict(swindexcode=code, period="DAY"))
    for row in _public_data(trend_capture):
        if start <= row["bargaindate"] <= end:
            yield _trend_bar(row, index_symbol, trend_ref, trend_capture["received_at"])
    ref = f"{SHENWAN}/details/component_stocks/?" + urlencode(dict(swindexcode=code, page=1, page_size=10000))
    for row in _public_data(members_capture)["results"]:
        if row["stockcode"] == stock.split(".")[0]:
            member = _member_record(row, index_symbol, index_name, ref, members_capture["received_at"], level=2)
            if member:
                yield member


def _sw_data(client, route, params, base=SHENWAN):
    response = client.get(f"{base}/{route}/", params=params)
    response.raise_for_status()
    body = response.json(parse_float=str)
    if str(body["code"]) != "200":
        raise ValueError("申万来源响应异常")
    return body["data"], str(response.request.url)


def _pages(client, route, params, page_size=1000, base=SHENWAN):
    page, count = 1, 0
    while True:
        data, ref = _sw_data(client, route, {**params, "page": page, "page_size": page_size}, base)
        yield from ((row, ref) for row in data["results"])
        count += len(data["results"])
        if count >= int(data["count"]):
            return
        if not data["results"]:
            raise ValueError("申万分页无进展")
        page += 1


def _member_stock(code):
    if len(code) == 6 and code.isdigit():
        if code.startswith(("6", "900")):
            return code + ".SH"
        if code.startswith(("0", "2", "3")):
            return code + ".SZ"
        if code.startswith(("4", "8", "92")):
            return code + ".BJ"
    raise ValueError(f"无法识别成分证券代码 {code}")


def _valid_number(value, *, positive):
    try:
        number = float(value)
        return isfinite(number) and (number > 0 if positive else number >= 0)
    except (TypeError, ValueError, OverflowError):
        return False


def _full_bar(payload):
    return all(_valid_number(payload.get(k), positive=k not in ("volume", "amount")) for k in BAR_FIELDS)


def _sector_quotes(client, symbol, expected, request, data_dir, clock, current_bars):
    from roll.v3.industry import _visible_bars, _close

    code = symbol.split(".")[0]
    days = set(expected)
    with database(data_dir) as db:
        existing = _visible_bars(db, [symbol], expected, utc_timestamp(request["as_of"]))[symbol]
    cached = {day for day, row in existing.items() if _close(row) and day in days}
    partial = {day for day in cached if not _full_bar(existing[day]["payload"])}
    needed = (days - cached) | partial
    if refresh := request.get("refresh_range"):
        needed.update(d for d in days if refresh[0] <= d <= refresh[1])
    records, failures, completed = [], [], set()
    if cached and needed == {expected[-1]}:
        try:
            bar = current_bars().get(symbol)
            if bar:
                records.append(bar)
                completed.add(expected[-1])
                partial.discard(expected[-1])
                needed.clear()
        except SOURCE_ERRORS as error:
            failures.append(shenwan_failure(error) or str(error))
    if needed:
        try:
            rows, ref = _sw_data(client, "trend", dict(swindexcode=code, period="DAY"))
            received = timestamp(clock())
            for row in rows:
                day = row["bargaindate"]
                if day in needed:
                    bar = _trend_bar(row, symbol, ref, received)
                    if _full_bar(bar["payload"]):
                        records.append(bar)
                        completed.add(day)
                        partial.discard(day)
                    elif day not in cached and _valid_number(bar["payload"]["close"], positive=True):
                        bar["payload"] = {k: v for k, v in bar["payload"].items()
                                          if _valid_number(v, positive=k not in ("volume", "amount"))}
                        records.append(bar)
                        completed.add(day)
                        partial.add(day)
        except SOURCE_ERRORS as error:
            failures.append(shenwan_failure(error) or str(error))
    holes = days - cached - completed
    if holes:
        try:
            params = dict(index_type="一级行业", start_date=min(holes), end_date=max(holes),
                          type="DAY", swindexcode=code)
            for row, ref in _pages(client, "index_analysis_report", params, base=ANALYSIS):
                day = row["bargaindate"][:10]
                if day not in holes or row["swindexcode"] != code:
                    continue
                close = float(row["closeindex"])
                if isfinite(close) and close > 0:
                    records.append(dict(series="daily_bar", symbol=symbol, trade_date=day, source="shenwan",
                                        source_ref=ref, received_at=timestamp(clock()), unit={"price": "index_point"},
                                        payload={"close": row["closeindex"]}))
                    completed.add(day)
                    partial.add(day)
        except SOURCE_ERRORS as error:
            failures.append(shenwan_failure(error) or str(error))
    receipt = source_receipt("shenwan", "daily_bar", [expected[0], expected[-1]], days, cached,
                             completed, failures, [])
    return records, {**receipt, "symbol": symbol, "partial_bar_periods": sorted(partial)}


def _sector_capture(client, sector, ref, expected, request, data_dir, clock, current_bars):
    code, name = sector["swindexcode"], sector["swindexname"]
    symbol = code + ".SI"
    received = timestamp(clock())
    records = [dict(series="industry_index", symbol=symbol, trade_date=SW2021_START, source="shenwan",
                    source_ref=ref, received_at=received, payload=dict(name=name, level=1, classification=CLASSIFICATION,
                        classification_ref=CLASSIFICATION_REF, classification_size=31, effective_start=SW2021_START,
                        effective_start_ref="https://www.jjckb.cn/2021-12/22/c_1310387965.htm",
                        effective_end=None))]
    bars, quote_receipt = _sector_quotes(client, symbol, expected, request, data_dir, clock, current_bars)
    records.extend(bars)
    members = []
    try:
        for row, member_ref in _pages(client, "details/component_stocks", {"swindexcode": code}, page_size=10000):
            member = _member_record(row, symbol, name, member_ref, timestamp(clock()), level=1)
            if member:
                members.append(member)
        if not members:
            raise ValueError("成分表为空")
        member_status, member_errors = "obtained", []
    except SOURCE_ERRORS as error:
        member_status, member_errors = "fetch_failed", [shenwan_failure(error) or str(error)]
    else:
        records.extend(members)
    return records, [quote_receipt,
                     dict(series="industry_membership", level=1, symbol=symbol, source="shenwan",
                          status=member_status, failures=member_errors, count=len(members) if not member_errors else 0)]


def collect_industry(request, *, client, clock, data_dir, commit=None):
    cutoff = instant(request["as_of"])
    end = str(cutoff.date() - timedelta(days=cutoff.time() < time(15, 5)))
    with database(data_dir) as db:
        ensure_schema(db, _SCHEMA)
        extension = extended_sessions(db)
        start, last = request.get("industry_window", (SW2021_START, end))
        start = max(SW2021_START, date.fromisoformat(start).isoformat())
        last = date.fromisoformat(last).isoformat()
        if "industry_window" in request and (last > end or start > last):
            raise ValueError("请选择申万 2021 版生效后已收盘的区间")
        expected = list(sessions(start, last, extension))
        if not expected and "industry_window" in request:
            raise ValueError("所选区间没有已收盘的行业交易日")
        if expected:
            # A return on the first requested date needs the preceding close.
            prior = lookback_sessions(expected[0], 2, extension)[:-1]
            expected = [d for d in prior if d >= SW2021_START] + expected
    native, receipts = [], []
    if expected:
        try:
            catalog = list(_pages(client, "current", {"indextype": "一级行业"}, page_size=50))
            codes = {row["swindexcode"] for row, _ in catalog}
            if len(codes) != 31 or len(catalog) != 31 or not all(
                len(code) == 6 and code.isdigit() for code in codes
            ) or not all(row["swindexname"] for row, _ in catalog):
                raise ValueError(f"申万一级行业名录应有31个独立行业，收到{len(codes)}个")
        except SOURCE_ERRORS as error:
            receipts.append(dict(series="industry_index", source="shenwan", status="fetch_failed",
                                 failures=[shenwan_failure(error) or str(error)]))
            # A catalog outage must not hide holes in previously verified industries.
            from roll.v3.industry import _active_industries, _close, _visible_bars
            cutoff_at = utc_timestamp(request["as_of"])
            with database(data_dir) as db:
                symbols = [r["symbol"] for r in _active_industries(db, expected[-1], cutoff_at)
                           if r["payload"]["classification"] == CLASSIFICATION]
                existing = _visible_bars(db, symbols, expected, cutoff_at) if symbols else {}
            for symbol in symbols:
                bars = existing[symbol]
                cached = {day for day, row in bars.items() if _close(row) is not None}
                partial = sorted(day for day in cached if not _full_bar(bars[day]["payload"]))
                refresh = request.get("refresh_range")
                skipped = [d for d in expected if refresh and refresh[0] <= d <= refresh[1]]
                needs_source = partial or skipped or set(expected) - cached
                failures = [shenwan_failure(error) or str(error)] if needs_source else []
                receipt = source_receipt("shenwan", "daily_bar", [expected[0], expected[-1]], expected,
                                         cached, [], failures, [])
                receipt["unrefreshed_periods"] = sorted(set(skipped) & cached)
                receipts.append({**receipt, "symbol": symbol, "partial_bar_periods": partial})
        else:
            receipts.append(dict(series="industry_index", source="shenwan", status="obtained", count=len(catalog),
                                 source_ref=catalog[0][1]))
            # The publisher's dated cross-section covers all indices in one incremental request.
            day = expected[-1]
            lock = Lock()

            @cache
            def dated_quotes():
                params = dict(indextype="一级行业", start_date=day, end_date=day)
                result = {}
                for row, ref in _pages(client, "history", params, page_size=50):
                    if row["bargaindate"][:10] == day and row["swindexcode"] in codes:
                        symbol = row["swindexcode"] + ".SI"
                        bar = _trend_bar({**row, "bargaindate": day}, symbol, ref, timestamp(clock()))
                        if _full_bar(bar["payload"]):
                            result[symbol] = bar
                return result

            def current_bars():
                with lock:
                    return dated_quotes()

            with ThreadPoolExecutor(max_workers=4) as pool:
                tasks = [pool.submit(_sector_capture, client, row, ref, expected, request, data_dir, clock, current_bars)
                         for row, ref in catalog]
                for task in as_completed(tasks):
                    records, results = task.result()
                    if commit is None:
                        native.extend(records)
                    else:
                        commit(records, native=True)
                    receipts.extend(results)
    if token := os.environ.get("INVESTODAY_API_KEY"):
        from roll.v3.industry_history import fill_history
        from roll.v3.public_fetch import PublicFetch
        fetch = PublicFetch(data_dir, client, clock)
        if fetch.limit("industry"):
            supplement, results = fill_history(fetch, token, [r for r in receipts if r["series"] == "daily_bar"],
                                               expected, clock)
        else:
            supplement = []
            results = [dict(series="industry_index", source="Investoday", requested=False,
                            status="not_requested", reason="未授权增量请求")]
        if supplement and commit:
            commit(supplement, native=True)
        else:
            native.extend(supplement)
        receipts.extend(results)
        receipts.extend(fetch.receipts)
    if expected:
        from roll.v3.industry_history import benchmark_history
        bars, receipt = benchmark_history(client, data_dir, expected, extension, request, clock)
        if bars and commit:
            commit(bars, native=True)
        else:
            native.extend(bars)
        receipts.append(receipt)
    return dict(native_observations=native, source_receipts=receipts)
