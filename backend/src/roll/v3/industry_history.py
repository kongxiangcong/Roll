"""Fill publisher gaps with the matching SW index from the authorized Investoday feed."""
from collections import defaultdict
import os
from urllib.parse import urlencode

import httpx

from roll.v3.storage import timestamp

BASE = "https://data-api.investoday.net/data"
FIELDS = dict(open="openPrice", high="highPrice", low="lowPrice", close="closePrice",
              volume="volume", amount="tradingAmountCny")
ERRORS = (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError)


def _pages(client, token, path, params, *, catalog=False):
    url = BASE + path
    count, page = 0, 1
    while True:
        query = {**params, "pageNum": page, "pageSize": 500}
        headers = {"apiKey": token}
        for attempt in range(2):
            try:
                response = (client.get(url, params=query, headers=headers) if catalog else
                            client.post(url, json=query, headers=headers))
                response.raise_for_status()
                break
            except httpx.TransportError:
                if attempt:
                    raise
            except httpx.HTTPStatusError as error:
                if attempt or error.response.status_code not in (500, 502, 503, 504, 508):
                    raise
        body = response.json(parse_float=str)
        if body["code"] != 0:
            raise ValueError(f"Investoday 业务码 {body['code']}")
        rows = body["data"]
        yield from rows
        count += len(rows)
        if count >= int(body["totalCount"]):
            return
        if not rows:
            raise ValueError("Investoday 分页无进展")
        page += 1


def fill_history(client, token, quote_receipts, expected, clock):
    from roll.v3.industry_sources import _full_bar

    by_date = defaultdict(set)
    for receipt in quote_receipts:
        for day in receipt["remaining_periods"] + receipt["partial_bar_periods"]:
            by_date[day].add(receipt["symbol"])
    if not by_date:
        return [], []
    failures, records = [], []
    try:
        mapping = {row["industryCode"]: row["indexCode"] + ".SI"
                   for row in _pages(client, token, "/industries", {"industryType": "INDUS4_CL"}, catalog=True)
                   if row["industryType"] == "INDUS4_CL" and str(row["industryLevel"]) == "1" and row["indexCode"]}
        # Bound each range to 15 consecutive sessions (at most 465 daily rows).
        consecutive_errors = 0
        for start in range(0, len(expected), 15):
            days = [d for d in expected[start:start + 15] if d in by_date]
            if not days:
                continue
            codes = sorted(k for k, symbol in mapping.items() if any(symbol in by_date[d] for d in days))
            if not codes:
                continue
            params = dict(beginDate=days[0], endDate=days[-1], industryCodes=codes)
            try:
                for row in _pages(client, token, "/industry/quote", params):
                    day = row["date"][:10]
                    code = row["industryCode"]
                    symbol = mapping.get(code)
                    if symbol not in by_date.get(day, ()) or code not in codes:
                        continue
                    payload = {k: row.get(v) for k, v in FIELDS.items()}
                    if _full_bar(payload):
                        ref = BASE + "/industry/quote#" + urlencode(dict(industryCode=code, date=day))
                        records.append(dict(series="daily_bar", symbol=symbol, trade_date=day, source="investoday",
                                            source_ref=ref, received_at=timestamp(clock()), payload=payload,
                                            unit=dict(price="index_point", volume="share", amount="CNY")))
                consecutive_errors = 0
            except ERRORS as error:
                failures.append(dict(window=[days[0], days[-1]], error=str(error)))
                consecutive_errors += 1
                if (isinstance(error, httpx.RequestError) or consecutive_errors >= 2
                        or isinstance(error, httpx.HTTPStatusError) and error.response.status_code in (401, 403, 429)):
                    break
    except ERRORS as error:
        failures.append(dict(error=str(error)))
    filled = {(r["symbol"], r["trade_date"]) for r in records}
    receipts = []
    for prior in quote_receipts:
        symbol = prior["symbol"]
        needed = sorted(set(prior["remaining_periods"] + prior["partial_bar_periods"]))
        if needed:
            left = [d for d in needed if (symbol, d) not in filled]
            receipts.append(dict(series="daily_bar", source="investoday", symbol=symbol,
                                 window=[needed[0], needed[-1]], committed_periods=sorted(set(needed)-set(left)),
                                 remaining_periods=left, failures=failures if left else [],
                                 status="obtained" if not left else "fetch_failed" if left == needed else "partial"))
    return records, receipts


def benchmark_history(client, data_dir, days, extension, request, clock):
    """Fill missing index closes independently in bounded source windows."""
    from roll.v3.industry import _close, _visible_bars
    from roll.v3.market import utc_timestamp
    from roll.v3.overview import BENCHMARK_SYMBOL
    from roll.v3.public_receipts import source_receipt
    from roll.v3.public_short import SOURCE_ERRORS, _quotes
    from roll.v3.storage import database

    with database(data_dir) as db:
        bars = _visible_bars(db, [BENCHMARK_SYMBOL], days, utc_timestamp(request["as_of"]))[BENCHMARK_SYMBOL]
    cached = {day for day, bar in bars.items() if _close(bar) is not None}
    records, failures, completed = [], [], set()
    disabled = set()
    consecutive_errors = defaultdict(int)
    token = os.environ.get("FUYAO_API_KEY")
    sources = ([("fuyao", token)] if token else []) + [("tencent", None)]
    refresh = request.get("refresh_range")
    needed = {day for day in days if day not in cached or refresh and refresh[0] <= day <= refresh[1]}
    etf = request.get("etf") or {}
    if etf.get("refresh") and etf.get("trade_date") in days:
        needed.add(etf["trade_date"])
    # Recent sessions first. Keep each successful batch even if a later window fails.
    for end in range(len(days), 0, -60):
        window = [day for day in days[max(0, end - 60):end] if day in needed]
        for source, credential in sources:
            missing = [day for day in window if day not in completed]
            if not missing or source in disabled:
                continue
            try:
                rows = _quotes(client, credential, BENCHMARK_SYMBOL, missing, extension, clock, index=True)
                usable = {row["trade_date"] for row in rows if row["series"] == "daily_bar"
                          and row["quality"] == "usable" and _close(row) is not None}
                records.extend(row for row in rows if row["trade_date"] in usable)
                completed.update(usable)
                consecutive_errors[source] = 0
            except SOURCE_ERRORS as error:
                failures.append(dict(source=source, window=[missing[0], missing[-1]], error=type(error).__name__))
                consecutive_errors[source] += 1
                if (isinstance(error, httpx.RequestError) or consecutive_errors[source] >= 2
                        or isinstance(error, httpx.HTTPStatusError) and error.response.status_code in (401, 403, 429)):
                    disabled.add(source)
    outstanding = sorted(needed - completed)
    if outstanding:
        failures.append(dict(reason="未取得可用基准收盘", periods=outstanding))
    receipt = source_receipt("沪深300历史日线", "daily_bar", [days[0], days[-1]], days, cached,
                             completed, failures, [])
    receipt["unrefreshed_periods"] = sorted(set(outstanding) & cached)
    if not outstanding:
        receipt["status"] = "obtained"
    return records, {**receipt, "symbol": BENCHMARK_SYMBOL}
