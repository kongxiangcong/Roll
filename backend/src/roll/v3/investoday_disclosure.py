"""Supplement missing stock disclosures with traceable Investoday material."""
from collections import defaultdict
from datetime import date, timedelta
from urllib.parse import urlencode

import httpx

from roll.v3.industry_history import BASE
from roll.v3.public_disclosure import ENDS, REPORT, missing_segment_fields
from roll.v3.storage import timestamp


def supplement(client, token, symbol, request, documents, clock):
    code = symbol.split(".")[0]
    end = request["as_of"][:10]
    start, end = request.get("disclosure_window") or (str(date.fromisoformat(end) - timedelta(days=550)), end)
    materials, receipts = [], []
    series = "stock:financial_disclosure"

    def fetch(path, params, post=False):
        url = BASE + path
        receipt = dict(series=series, source="Investoday", endpoint=path, symbol=symbol, params=params)
        receipts.append(receipt)
        try:
            response = client.request("POST" if post else "GET", url, headers={"apiKey": token},
                                      **{"json" if post else "params": params})
            receipt["http_status"] = response.status_code
            response.raise_for_status()
            body = response.json()
            receipt["business_code"] = body["code"]
            if body["code"] != 0 or not isinstance(body["data"], list):
                raise ValueError("接口未返回有效数据列表")
            rows = body["data"]
            receipt.update(status="obtained" if rows else "empty", rows=len(rows))
            return rows, int(body.get("totalCount") or len(rows))
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
            receipt.update(status="fetch_failed", error=type(error).__name__)
            return [], 0

    def pages(path, query, post=False):
        for page in range(1, 4):
            rows, total = fetch(path, {**query, "pageNum": page, "pageSize": 100}, post)
            yield from rows
            if not rows or page * 100 >= total:
                return
        receipts[-1]["status"] = "partial"

    directories = [d for d in documents if d["kind"] == "directory"]
    reports = {d["document_id"]: d for d in documents if d["kind"] == "report"}
    if not directories or any(d["document_id"] not in reports for d in directories):
        by_key = defaultdict(list)
        for doc in directories:
            by_key[(doc["disclosed_at"], doc["title"].split(":")[-1].split("：")[-1])].append(doc)
        seen = set()
        for row in pages("/announcements", dict(stockCode=code, title="报告", beginDate=start, endDate=end)):
            title = row.get("title", "").split(":")[-1].split("：")[-1]
            match = REPORT.search(title)
            day = (row.get("date") or "")[:10]
            aid = row.get("announcementId")
            if (row.get("stockCode") != code or not match or match.end() != len(title)
                    or not start <= day <= end or not aid or aid in seen):
                continue
            seen.add(aid)
            matches = by_key[day, title]
            if len(matches) > 1 or (matches and matches[0]["document_id"] in reports):
                continue
            locator = BASE + "/announcements/content?" + urlencode({"announcementId": aid})
            doc = matches[0] if matches else dict(symbol=symbol, title=title, document_id=f"investoday:{aid}",
                url=row.get("attachmentUrl") or locator, period_date=match[1] + "-" + ENDS[match[2]], disclosed_at=day)
            data, _ = fetch("/announcements/content", dict(announcementId=aid, contentLength=2000))
            for item in data:
                content = item.get("content")
                if str(item.get("announcementId")) == str(aid) and isinstance(content, str) and content.strip():
                    received = timestamp(clock())
                    materials.append({**doc, "kind": "report", "source": "Investoday 公告原文摘录",
                        "locator": locator, "received_at": received, "available_at": received,
                        "available_evidence": "Investoday 公告正文实际取得",
                        "sections": [dict(kind="excerpt", title="公告正文摘录", locator=locator, markdown=content)]})
                    break

    annual = [d for d in directories if d["period_date"].endswith(("06-30", "12-31"))]
    if annual and all(d["document_id"] in reports and not missing_segment_fields(reports[d["document_id"]])
                      for d in annual):
        return materials, receipts
    groups = defaultdict(dict)
    path = "/chain/com-main-pro"
    for row in pages(path, dict(stockCodes=[code], beginDate=start, endDate=end), post=True):
        day = (row.get("publishDate") or "")[:10]
        period = (row.get("reportDateEnd") or "")[:10]
        name = row.get("productName")
        if (row.get("stockCode") == code and start <= day <= end and period and period <= day
                and name and row.get("productIncome") is not None):
            groups[period, day][name] = [name, row["productIncome"], row.get("productIncomeRatio")]
    for (period, day), rows in sorted(groups.items()):
        locator = BASE + path + "#" + urlencode(dict(stockCode=code, reportDateEnd=period, publishDate=day))
        received = timestamp(clock())
        materials.append(dict(kind="report", symbol=symbol, period_date=period, disclosed_at=day,
            source="Investoday 公司主营产品", title=f"{symbol} {period} 已披露主营产品收入",
            document_id=f"investoday:products:{code}:{period}:{day}", locator=locator,
            received_at=received, available_at=received, available_evidence="Investoday 产品数据实际取得",
            sections=[dict(kind="financial", title="主营产品收入及占比", locator=locator, unit="元，占比为小数",
                           columns=["产品", "产品收入（元）", "产品收入占比"],
                           rows=[[name, income, ratio if ratio is not None else "未取得"]
                                 for name, income, ratio in sorted(rows.values())])]))
    return materials, receipts
