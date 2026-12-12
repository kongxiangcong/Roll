"""Read public company disclosures for a single research question.

The researcher may name a security, topic, catalog ID or page. It cannot
supply a URL, credential, file, arbitrary query parameter or HTTP method.
"""
from datetime import date, timedelta
from hashlib import sha256
from io import BytesIO
import os
import re
import sqlite3
import time

import httpx
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from roll.v3.public_disclosure import REPORT, ReportHTML, _bulletin_key, _catalog, _html, _readable_url
from roll.v3.public_fetch import PublicFetch
from roll.v3.mineru_evidence import parse_public_pdf
from roll.v3.research_materials import freeze_disclosure
from roll.v3.storage import instant, timestamp


KINDS = {
    "all": None,
    "report": REPORT,
    "contract": re.compile("合同|订单|中标|协议|签约|意向书|框架协议"),
    "event": re.compile("公告|临时|停牌|复牌|重组|分派|权益|诉讼|处罚|问询|撤销|变更|终止|解除"),
    "meeting": re.compile("说明会|投资者关系|业绩会|调研|路演"),
    "inquiry": re.compile("问询|监管|关注函|回复函|工作函"),
    "correction": re.compile("更正|修订|补充公告|澄清|撤销|取消|终止|勘误"),
}
ERRORS = (httpx.HTTPError, ValueError, TypeError, KeyError, IndexError, AttributeError,
          OverflowError, PyPdfError, OSError, sqlite3.Error)


def _plain_html(response):
    parser = ReportHTML()
    parser.feed(_html(response))
    parser.paragraph()
    lines = []
    for block in parser.blocks:
        if isinstance(block, str):
            lines.append(block)
        else:
            lines.extend(" | ".join(row) for row in block)
    return "\n".join(lines)


def _pages(response, page, keyword, deadline, parsed=None):
    """Retain layout, and surrounding table headers/notes on adjacent pages."""
    if parsed:
        count = parsed["page_count"]

        def read(i):
            return parsed["pages"].get(str(i), "")
    elif response.content.startswith(b"%PDF-"):
        reader = PdfReader(BytesIO(response.content))
        count = len(reader.pages)
        if count > 1500:
            raise ValueError("原文页数超过本轮上限")

        def read(i):
            if time.monotonic() >= deadline:
                raise httpx.TimeoutException("本轮公开资料核查到时")
            return reader.pages[i - 1].extract_text(extraction_mode="layout") or ""
    else:
        if response.request.url.path.lower().endswith(".pdf"):
            raise ValueError("公告原件不是可读 PDF")
        count = 1

        def read(_):
            return _plain_html(response)

    if page and page > count:
        raise ValueError("指定页超出原文页数")
    primary, pages = [], {}
    if page:
        primary = [page]
    elif keyword:
        readable, blank = False, False
        for i in range(1, count + 1):
            text = read(i)
            readable |= bool(text.strip())
            blank |= not text.strip()
            if keyword.casefold() in text.casefold():
                pages[i] = text
                primary.append(i)
                if len(primary) == 3:
                    break
        if not readable or (not primary and blank):
            raise ValueError("原页无可读文本，需核对扫描件")
    elif count:
        primary = [1]
    output = []
    for index in primary:
        if index not in pages:
            pages[index] = read(index)
        if not pages[index].strip():
            raise ValueError("原页无可读文本，需核对扫描件")
        positions = [index] if len(primary) > 1 else [index - 1, index, index + 1]
        for i in positions:
            if i < 1 or i > count:
                continue
            text = pages[i] if i in pages else read(i)
            if not text.strip():
                continue
            match = text.casefold().find(keyword.casefold()) if keyword else -1
            offset = max(0, match - 900) if i == index else max(0, len(text) - 1600) if i < index else 0
            limit = 5500 if i == index else 1600
            excerpt = text[offset:offset + limit].strip()
            output.append(dict(kind="excerpt", title=f"第{i}页（共{count}页）",
                               locator=f"{response.request.url}#page={i}", markdown=excerpt))
    return output, count


def _read(client, doc, page, keyword, deadline):
    client.revision = [doc["document_id"], doc["revision"]]
    response = client.get(doc["url"])
    auto_summary = REPORT.search(doc["title"]) and not keyword and not page
    if auto_summary:
        # Financial and operating summaries are usually beyond the cover.
        keyword = "主要会计数据"
    parsed, original_error = None, None
    try:
        sections, total = _pages(response, page, keyword, deadline)
        if not sections and auto_summary:
            sections, total = _pages(response, 1, "", deadline)
    except (ValueError, PyPdfError) as error:
        if str(error).startswith("指定页"):
            raise
        original_error = error
        sections = []
    table = re.search("表格|原表|分产品|分行业|分部|毛利率|现金流量表|资产负债表|利润表|单位|币种", keyword)
    text = "\n".join(s["markdown"] for s in sections)
    columns = re.compile(r"\d[\d,.]*\s{2,}[-\d]|<table|\|.*\|", re.I)
    missing_table = table and sections and not columns.search(text)
    if response.content.startswith(b"%PDF-") and (original_error or missing_table):
        alternative = parse_public_pdf(client, response, deadline)
        if alternative:
            restored, count = _pages(response, page, keyword, deadline, alternative)
            if not restored and auto_summary:
                restored, count = _pages(response, 1, "", deadline, alternative)
            if restored:
                parsed, sections, total = alternative, restored, count
    if original_error and not sections:
        raise original_error
    if not sections:
        return None
    received = timestamp(instant(parsed["received_at"])) if parsed else response.extensions["received_at"]
    locator = next((s["locator"] for s in sections if page and s["locator"].endswith(f"#page={page}")),
                   next((s["locator"] for s in sections if keyword and keyword in s["markdown"]), sections[0]["locator"]))
    material = freeze_disclosure({**doc, "kind": "report", "sections": sections, "locator": locator,
                                  "received_at": received}, received, character_budget=18000)
    if not material:
        return None
    if table and not any(columns.search(s["markdown"]) for s in sections):
        material["unverified_table"] = True
    return {**material, "symbol": doc["symbol"], "available_at": doc["available_at"],
            "disclosed_at": doc["disclosed_at"], "period_date": doc["period_date"], "page_count": total,
            "original_sha256": sha256(response.content).hexdigest(),
            "extraction_version": "focus-mineru-v1" if parsed else "public-page-v1",
            "parser": parsed["provider"] if parsed else "public-page"}


def _mirror(client, doc, keyword, listings, identities):
    """A mirror can locate text, never establish the original page number."""
    def read(url):
        return _html(client.get(url))

    url = _readable_url(read, doc, listings, identities)
    if not url or url == doc["url"]:
        return None
    response = client.get(url)
    text = _plain_html(response)
    term = keyword or "主要会计数据"
    pos = text.casefold().find(term.casefold())
    if keyword and pos < 0:
        return None
    offset = max(0, pos - 900)
    locator = f"{url} · 镜像正文第 {offset + 1} 字起"
    received = response.extensions["received_at"]
    material = freeze_disclosure({**doc, "kind": "report", "source": "新浪财经公开报告正文（巨潮资讯公告目录）",
                                  "locator": locator, "received_at": received, "excerpt": text[offset:offset + 5000]},
                                 received)
    if material:
        return {**material, "symbol": doc["symbol"], "available_at": doc["available_at"],
                "disclosed_at": doc["disclosed_at"], "period_date": doc["period_date"],
                "mirror_sha256": sha256(response.content).hexdigest(), "extraction_version": "public-mirror-v1"}


def _failure(error):
    if isinstance(error, httpx.HTTPStatusError):
        return f"HTTP {error.response.status_code}"
    if type(error) is ValueError and str(error).startswith(("原页", "公告", "指定页", "原文", "目录")):
        return str(error)
    return type(error).__name__


def acquire_evidence(data_dir, *, symbol, as_of, kind="all", keyword="", document_id="", page=None,
                     clock=instant, transport=None, timeout=20, catalog_only=False, start=None):
    """Search the CNINFO catalog, then read at most three matching originals.

    LIVE_RUN only. The caller freezes inputs at completion. Keywords never
    leave the machine. An incomplete scan cannot report a clean no-event day.
    """
    symbol = symbol.strip().upper()
    if not re.fullmatch(r"(?:6[0-9]{5}\.SH|[03][0-9]{5}\.SZ)", symbol):
        raise ValueError("仅支持沪深 A 股代码")
    if kind not in KINDS or not isinstance(keyword, str) or len(keyword) > 64:
        raise ValueError("无效公告类型或关键词")
    if document_id and not re.fullmatch(r"cninfo:[0-9]{1,30}", document_id):
        raise ValueError("请使用目录内的公告编号")
    if page is not None and (not document_id or type(page) is not int or not 1 <= page <= 1500):
        raise ValueError("翻页须指定公告编号和有效页码")
    if not 0 < timeout <= 120:
        raise ValueError("核查时限须在 120 秒以内")
    keyword = keyword.strip()
    cutoff = min(instant(as_of), instant(clock()))
    end = cutoff.date()
    lookback = 550 if kind == "report" or document_id else 180
    first = date.fromisoformat(start) if start else end - timedelta(days=lookback)
    if first > end or (end - first).days > 1100:
        raise ValueError("公开目录查询区间无效或过长")
    window = [str(first), str(end)]
    deadline = time.monotonic() + timeout
    docs, materials, gaps, receipts = [], [], [], []
    if transport is None:
        from roll.config import load_runtime_environment
        load_runtime_environment()
    status = "empty"
    scope = dict(series="announcement", source="巨潮资讯", symbol=symbol, window=window,
                 kind=kind, catalog_only=catalog_only, reviewed_ids=[])
    receipts.append(scope)

    def gap(reason, description):
        gaps.append(dict(reason=reason, required_evidence=description, blocking=False))

    try:
        with httpx.Client(transport=transport, timeout=timeout, follow_redirects=False) as http:
            client = PublicFetch(data_dir, http, clock, deadline=deadline, symbol=symbol, cache_catalog=True)
            client.allow_mineru = transport is None and not catalog_only and bool(keyword or page or document_id)
            try:
                for doc in _catalog(client, symbol, cutoff, clock, window,
                                    reports_only=(kind == "report" and not document_id), max_pages=12):
                    if instant(doc["available_at"]) > cutoff:
                        continue
                    if document_id and doc["document_id"] != document_id:
                        continue
                    if not document_id and KINDS[kind] and not KINDS[kind].search(doc["title"]):
                        continue
                    if kind == "report" and not document_id and "摘要" in doc["title"]:
                        continue
                    docs.append(doc)
                    if document_id:
                        break
            except ERRORS as error:
                gap("fetch_failed", f"{symbol} 公告目录覆盖不完整（{_failure(error)}），不能推定没有重大事件")
            catalog_complete = not gaps
            docs.sort(key=lambda doc: (bool(keyword and keyword in doc["title"]), doc["available_at"],
                                       doc["document_id"]), reverse=True)
            scope["catalog_count"] = len(docs)
            if docs and not catalog_only:
                identities, listings = {}, {}
                for item in docs:
                    key = _bulletin_key(item["disclosed_at"], item["title"])
                    identities.setdefault(key, set()).add(item["document_id"])
                for doc in docs[:3]:
                    if time.monotonic() >= deadline:
                        gap("timeout", "本轮原文检索到时，仍有公告未读")
                        break
                    scope["reviewed_ids"].append(doc["document_id"])
                    try:
                        term = "" if keyword and keyword in doc["title"] else keyword
                        material = _read(client, doc, page, term, deadline)
                        if material:
                            materials.append(material)
                            if material.get("unverified_table"):
                                gap("missing_table", f"{doc['document_id']} 正文可读，原表数值与单位仍待核")
                        else:
                            gap("not_found", f"{doc['document_id']} 未取得关键词所在原页")
                    except ERRORS as error:
                        gap("fetch_failed", f"{doc['document_id']} 需核实原件（{_failure(error)}）")
                        if catalog_complete and not page and not document_id and REPORT.search(doc["title"]):
                            try:
                                alternate = _mirror(client, doc, term, listings, identities)
                                if alternate:
                                    materials.append(alternate)
                            except ERRORS as mirror_error:
                                gap("fetch_failed", f"{doc['document_id']} 镜像不可读（{_failure(mirror_error)}）")
                if len(docs) > len(scope["reviewed_ids"]):
                    gap("limited_scope", "仅核查优先匹配的原件，请按目录编号继续核查其余材料")
            if document_id and not docs and not gaps:
                gap("not_found", "未找到本股在指定时点可见的公告编号")
            if (not materials and not catalog_only and not page and not document_id and kind != "all"
                    and any(g["reason"] == "fetch_failed" for g in gaps)
                    and os.getenv("INVESTODAY_API_KEY") and client.limit("report")):
                from roll.v3.investoday_disclosure import recover_disclosure
                try:
                    item = recover_disclosure(client, symbol, kind, keyword, window, cutoff, docs)
                    if item:
                        materials.append(item)
                except ERRORS as error:
                    gap("fetch_failed", f"公告补证未完成（{_failure(error)}）")
            receipts.extend(client.receipts)
    except ERRORS as error:
        gap("fetch_failed", f"公告核查失败（{_failure(error)}）")
    if gaps:
        status = "partial" if materials or (docs and catalog_only) else (
            "fetch_failed" if any(g["reason"] in ("timeout", "fetch_failed") for g in gaps) else "unavailable")
    elif docs:
        status = "obtained"
    scope.update(status=status, readable_count=len(materials))
    return dict(status=status, materials=materials, documents=docs, gaps=gaps, source_receipts=receipts)
