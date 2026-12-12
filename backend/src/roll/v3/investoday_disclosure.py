"""Supplement missing stock disclosures with traceable Investoday material."""
from collections import defaultdict
from datetime import date, timedelta
import os
import re
from urllib.parse import urlencode

import httpx

from roll.v3.industry_history import BASE
from roll.v3.public_disclosure import ENDS, REPORT
from roll.v3.storage import session_time, timestamp


def recover_disclosure(client, symbol, kind, keyword, window, cutoff, docs):
    """One directory and at most one excerpt, never a paid keyword search."""
    from roll.v3.research_materials import freeze_disclosure

    titles = {"report": "报告", "meeting": "说明会", "contract": "合同", "event": "公告",
              "inquiry": "问询", "correction": "更正"}
    title = titles[kind]
    start, end = window
    if docs:
        start = min(d["disclosed_at"] for d in docs)
        end = max(d["disclosed_at"] for d in docs)
    client.revision = sorted((d["document_id"], d["revision"]) for d in docs)
    headers = {"apiKey": os.environ["INVESTODAY_API_KEY"]}

    def get(path, **params):
        reply = client.get(BASE + path, params=params, headers=headers)
        body = reply.json()
        if body.get("code") != 0 or not isinstance(body.get("data"), list):
            raise ValueError("供应商无有效回执")
        return body["data"], reply.extensions["received_at"]

    code = symbol.split(".")[0]
    rows, _ = get("/announcements", stockCode=code, title=title, beginDate=start,
                  endDate=end, pageNum=1, pageSize=100)
    candidates = []
    for row in rows:
        name = row.get("title", "").split(":")[-1].split("：")[-1]
        day = (row.get("date") or "")[:10]
        aid = str(row.get("announcementId") or "")
        if (row.get("stockCode") != code or title not in name or not start <= day <= end
                or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", aid)
                or session_time(day, 15, 5) > cutoff
                or kind == "report" and (not REPORT.search(name) or "摘要" in name)):
            continue
        matches = [d for d in docs if d["disclosed_at"] == day
                   and d["title"].split(":")[-1].split("：")[-1] == name]
        if docs and len(matches) != 1:
            continue
        candidates.append((day, name, aid, matches[0] if matches else None))
    if not candidates:
        return None
    day, name, aid, original = max(candidates, key=lambda x: (bool(keyword and keyword in x[1]), x[0]))
    if sum(1 for row in candidates if row[:2] == (day, name)) != 1:
        return None
    client.revision = [original["document_id"], original["revision"]] if original else ""
    contents, received = get("/announcements/content", announcementId=aid, contentLength=2000)
    locator = BASE + "/announcements/content?" + urlencode({"announcementId": aid})
    for item in contents:
        content = item.get("content")
        if (str(item.get("announcementId")) != aid or item.get("stockCode", code) != code
                or not isinstance(content, str) or not content.strip()
                or keyword and keyword not in name and keyword not in content[:2000]):
            continue
        doc = original or dict(document_id="investoday:" + aid, title=name, url=locator)
        material = freeze_disclosure({**doc, "kind": "report", "source": "Investoday 公告原文摘录",
            "locator": locator, "received_at": received, "excerpt": content[:2000]}, received)
        if material:
            return {**material, "symbol": symbol, "disclosed_at": day, "available_at": received,
                    "extraction_version": "investoday-excerpt-v1"}
    return None


def supplement(client, token, symbol, request, documents, clock, *, reports_needed=True, products_needed=True):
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
            if isinstance(error, httpx.HTTPStatusError):
                receipt["http_status"] = error.response.status_code
            receipt.update(status="fetch_failed", error=type(error).__name__)
            return [], 0
        finally:
            if getattr(client, "receipts", None):
                trace = client.receipts[-1]
                receipt.update(transport_status=trace["status"], **{
                    k: trace[k] for k in ("requested", "reserved_today", "daily_limit",
                                          "charged_amount", "received_at") if k in trace})

    def pages(path, query, post=False):
        for page in range(1, 4):
            rows, total = fetch(path, {**query, "pageNum": page, "pageSize": 100}, post)
            yield from rows
            if not rows or page * 100 >= total:
                return
        receipts[-1]["status"] = "partial"

    directories = [d for d in documents if d["kind"] == "directory"]
    reports = {d["document_id"]: d for d in documents if d["kind"] == "report"}
    if directories and not request.get("disclosure_window"):
        # The public report set, rather than today's moving window, owns this request.
        start, end = min(d["disclosed_at"] for d in directories), max(d["disclosed_at"] for d in directories)
    if reports_needed and (not directories or any(d["document_id"] not in reports for d in directories)):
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
            prior = getattr(client, "revision", None)
            if prior is not None:
                client.revision = [doc["document_id"], doc["revision"]] if matches else ""
            try:
                data, _ = fetch("/announcements/content", dict(announcementId=aid, contentLength=2000))
            finally:
                if prior is not None:
                    client.revision = prior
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
    # This endpoint supplies product revenue. It cannot resolve currencies,
    # gross margins, industry classifications or the status of a contract.
    if not products_needed or (annual and all(d["document_id"] in reports and any(
            section.get("title") == "主营业务分产品" and section.get("rows") and any(
                "收入" in col and "增减" not in col for col in section.get("columns", []))
            for section in reports[d["document_id"]]["sections"]) for d in annual)):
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
