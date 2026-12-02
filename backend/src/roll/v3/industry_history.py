"""Fill publisher gaps with the matching SW index from the authorized Investoday feed."""
from collections import defaultdict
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
            except ERRORS as error:
                failures.append(dict(window=[days[0], days[-1]], error=str(error)))
                if isinstance(error, httpx.HTTPStatusError) and error.response.status_code in (401, 403, 429):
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
