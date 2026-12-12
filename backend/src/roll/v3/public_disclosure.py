"""CNINFO announcements and positioned excerpts of their publicly readable reports."""
from collections import defaultdict
from datetime import datetime, time, timedelta
from hashlib import sha256
from html import escape, unescape
from io import BytesIO
from html.parser import HTMLParser
import re
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx

from roll.v3.storage import SHANGHAI, instant, timestamp

CATALOG = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
SECURITIES = "https://www.cninfo.com.cn/new/data/szse_stock.json"
STATIC = "https://static.cninfo.com.cn/"
SINA = "https://vip.stock.finance.sina.com.cn"
REPORT = re.compile(r"(20\d\d)\s*年?\s*(年度|半年度|第一季度|第三季度)报告")
ENDS = {"年度": "12-31", "半年度": "06-30", "第一季度": "03-31", "第三季度": "09-30"}
HEADINGS = re.compile(r"(管理层讨论与分析|经营情况讨论与分析|主要经营情况|经营情况的讨论与分析|可能面对的风险)")
CHALLENGE = re.compile(r"<title[^>]*>[^<]*(验证码|访问验证|安全验证|captcha|access denied)", re.I)


class DisclosureChallenge(ValueError):
    pass


def _html(response):
    response.raise_for_status()
    raw = response.content.lstrip()
    if raw.startswith(b"%PDF-") or b"\x00" in raw[:2000]:
        return ""
    charset = response.charset_encoding
    if not charset:
        declared = re.search(br'charset=["\x27 ]*([\w-]+)', raw[:2000], re.I)
        charset = declared[1].decode("ascii") if declared else "utf-8"
    try:
        text = raw.decode(charset)
    except LookupError as error:
        raise ValueError("披露来源编码无效") from error
    if CHALLENGE.search(text):
        raise DisclosureChallenge("披露来源访问验证")
    return text


class ReportHTML(HTMLParser):
    """Retain document order and cell boundaries, including paragraphs inside cells."""
    def __init__(self):
        super().__init__()
        self.blocks, self.buffer, self.table = [], [], []
        self.row = None
        self.in_cell = False
        self.hidden = False

    def flush(self):
        text = " ".join("".join(self.buffer).split())
        self.buffer.clear()
        return text

    def paragraph(self):
        if self.row is not None:
            return
        rows = []
        for line in "".join(self.buffer).splitlines():
            line = line.strip()
            if not line:
                continue
            cells = (line.strip("|").split("|") if "|" in line else re.split(r"\t+| {2,}", line))
            if len(cells) > 1 and not line.startswith(("单位", "币种")):
                if not all(re.fullmatch(r"[-: ]+", cell) for cell in cells):
                    rows.append([cell.strip() for cell in cells])
                continue
            if rows:
                self.blocks.append(rows)
                rows = []
            self.blocks.append(line)
        if rows:
            self.blocks.append(rows)
        self.buffer.clear()

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden = True
        elif tag == "tr":
            self.paragraph()
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.flush()
            self.in_cell = True
        elif tag in ("p", "br", "table", "div", "h2", "h3"):
            self.paragraph()

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.hidden = False
        elif tag in ("td", "th") and self.in_cell:
            self.row.append(self.flush())
            self.in_cell = False
        elif tag == "tr" and self.row is not None:
            self.table.append(self.row)
            self.row = None
        elif tag == "table":
            self.blocks.append(self.table)
            self.table = []
        elif tag in ("p", "div", "h2", "h3"):
            self.paragraph()

    def handle_data(self, data):
        if not self.hidden and (self.row is None or self.in_cell):
            self.buffer.append(data)


def _category(label):
    matches = [key for key in ("分产品", "分行业", "分地区", "分销售模式") if key in label]
    return matches[0] if len(matches) == 1 and matches[0] in ("分产品", "分行业") else None


def report_sections(text, url):
    if not text or text.lstrip().startswith("%PDF-"):
        return []
    parser = ReportHTML()
    parser.feed(text)
    parser.paragraph()
    sections = []
    heading, unit, operations = "", "", ""
    for pos, block in enumerate(parser.blocks, 1):
        locator = f"{url} · 原文块 {pos}"
        if isinstance(block, str):
            if re.search(r"[.．…·]{2,}\s*\d+\s*$", block):
                continue
            if re.match(r"^第[一二三四五六七八九十百0-9]+节", block):
                heading, operations, unit = "", "", ""
            if "单位" in block and len(block) < 120:
                unit = block
                continue
            if "币种" in block and len(block) < 40:
                unit += " " + block
                continue
            if len(block) < 60 and (match := HEADINGS.search(block)):
                operations = match[0]
            elif re.search("主营业务分|分产品情况|分行业情况", block) and len(block) < 160:
                heading, operations = block, ""
            elif operations and len(block) > 5 and not block.startswith(("https:", "http:")):
                sections.append(dict(kind="operations", title=operations, locator=locator, markdown=block))
            continue
        columns, active = [], None
        category = _category(heading)
        for row in block:
            labels = [cell for cell in row if cell.strip()]
            label = "".join(labels)
            if len(labels) == 1 and re.search("分行业|分产品|分地区|分销售模式", label):
                category, active = _category(label), None
            elif any(key in label for key in ("营业收入", "主营业务收入")):
                if any(key in label for key in ("分行业", "分产品", "分地区", "分销售模式")):
                    category = _category(label)
                columns, active = row, None
            elif category and columns and len(row) == len(columns):
                if active is None:
                    active = dict(kind="segment", title="主营业务" + category, locator=locator,
                                  columns=columns, rows=[], unit=unit)
                    sections.append(active)
                active["rows"].append(row)
        heading, unit = "", ""
    return sections


def missing_segment_fields(doc):
    tables = [s for s in doc["sections"] if s["kind"] == "segment"]
    missing = []
    for title in ("主营业务分行业", "主营业务分产品"):
        if not any(table["title"] == title for table in tables):
            missing.append(title)
    for table in tables:
        columns = table["columns"]
        labels = " ".join(columns)
        units = labels + " " + table["unit"]
        fields = []
        for field, term in (("营业收入", "收入"), ("营业成本", "成本"), ("毛利率", "毛利率")):
            if not any(term in col and not re.search("同比|增减|比上年", col) for col in columns):
                fields.append(field)
        if "毛利率" in labels and not any(
                "毛利率" in col and ("%" in col or "％" in col or any(
                    re.search("[%％]", row[i]) for row in table["rows"])) for i, col in enumerate(columns)):
            fields.append("毛利率百分比单位")
        if not re.search(r"元|人民币[千百万亿]|RMB|CNY|USD|HKD", units, re.I):
            fields.append("金额单位")
        if not re.search(r"人民币|美元|港元|港币|RMB|CNY|USD|HKD", units, re.I):
            fields.append("币种")
        if fields:
            missing.append(table["title"] + "的" + "、".join(fields))
    return missing


def _json(response):
    response.raise_for_status()
    if response.content.lstrip().startswith(b"<"):
        _html(response)  # Classify access challenges before attempting JSON decoding.
    return response.json()


def _catalog(client, symbol, as_of, clock, window=None, *, reports_only=True, max_pages=20):
    code = symbol.split(".")[0]
    response = client.get(SECURITIES)
    org = next((s["orgId"] for s in _json(response)["stockList"] if s["code"] == code), None)
    if not org:
        raise ValueError("公开证券目录缺少该股标识")
    page = 1
    day = instant(as_of).date()
    start, end = window or (str(day - timedelta(days=550)), str(day))
    seen = set()
    while True:
        params = dict(pageNum=str(page), pageSize="30", column="sse" if symbol.endswith(".SH") else "szse",
                      tabName="fulltext", stock=f"{code},{org}", seDate=f"{start}~{end}",
                      category="category_ndbg_szsh;category_bndbg_szsh;category_yjdbg_szsh;category_sjdbg_szsh")
        if not reports_only:
            params["category"] = ""
        response = client.post(CATALOG, data=params)
        result = _json(response)
        notices = result["announcements"]
        if not isinstance(notices, list):
            raise ValueError("公告目录缺少记录列表")
        received = response.extensions.get("received_at") or timestamp(clock())
        count = len(seen)
        for row in notices:
            title = unescape(re.sub("<[^>]+>", "", row["announcementTitle"]))
            report = REPORT.search(title)
            if row["secCode"] != code or (reports_only and (not report or "摘要" in title)):
                continue
            identifier = str(row["announcementId"])
            if not re.fullmatch("[a-zA-Z0-9_-]{1,64}", identifier):
                raise ValueError("公告标识异常")
            if identifier in seen:
                continue
            seen.add(identifier)
            published = datetime.fromtimestamp(row["announcementTime"] / 1000, SHANGHAI)
            disclosed = published.date()
            evidence = "巨潮公告目录 announcementTime"
            if published.time() == time.min:
                published = datetime.combine(disclosed, time(15, 5), SHANGHAI)
                evidence += "，仅日期，公布日盘后可见"
            url = urljoin(STATIC, row["adjunctUrl"])
            parts = urlsplit(url)
            if (parts.scheme != "https" or parts.netloc != "static.cninfo.com.cn"
                    or not start <= str(disclosed) <= end):
                if not reports_only:
                    raise ValueError("目录包含无法核实的原件地址或时间")
                continue
            period = report[1] + "-" + ENDS[report[2]] if report else str(disclosed)
            yield dict(kind="directory", symbol=symbol, title=title, source="巨潮资讯",
                       document_id=f"cninfo:{row['announcementId']}", locator=url, url=url,
                       period_date=period, disclosed_at=str(disclosed),
                       revision=[row.get("storageTime"), row.get("adjunctSize"), title, published.isoformat()],
                       available_at=published.isoformat(), available_evidence=evidence, received_at=received)
        if not result["hasMore"]:
            break
        if page >= max_pages:
            raise ValueError("公告目录超过本轮页数上限")
        if not notices or not reports_only and len(seen) == count:
            raise ValueError("公告目录分页无进展")
        page += 1


class BulletinLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.date, self.href, self.title = None, None, []
        self.matches = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.href = dict(attrs).get("href")
            self.title = []

    def handle_endtag(self, tag):
        if tag == "a" and self.href:
            self.matches.append((self.date, "".join(self.title).strip(), self.href))
            self.href = None

    def handle_data(self, data):
        if self.href:
            self.title.append(data)
        elif day := re.search(r"\d{4}-\d{2}-\d{2}", data):
            self.date = day[0]


def _bulletin_key(day, title):
    report = REPORT.search(title)
    if not report or "摘要" in title:
        return None
    revised = "修订" in title or "更正" in title
    return day, report[1], report[2], revised


def _readable_url(read, doc, listings, identities):
    if not urlsplit(doc["url"]).path.lower().endswith(".pdf"):
        return doc["url"]
    key = _bulletin_key(doc["disclosed_at"], doc["title"])
    if len(identities[key]) != 1:
        return None
    code = doc["symbol"].split(".")[0]
    period = REPORT.search(doc["title"])[2]
    category = {"年度": "ndbg", "半年度": "zqbg", "第一季度": "yjdbg", "第三季度": "sjdbg"}[period]
    index = f"{SINA}/corp/go.php/vCB_Bulletin/stockid/{code}/page_type/{category}.phtml"
    if index not in listings:
        links = BulletinLinks()
        links.feed(read(index))
        listings[index] = links.matches
    candidates = set()
    for day, title, href in listings[index]:
        url = urljoin(SINA, href)
        parts = urlsplit(url)
        if (parts.scheme == "https" and parts.netloc in ("money.finance.sina.com.cn", "vip.stock.finance.sina.com.cn")
            and parts.path == "/corp/view/vCB_AllBulletinDetail.php"
            and parse_qs(parts.query).get("stockid") == [code] and parse_qs(parts.query).get("id")
            and _bulletin_key(day, title) == key):
            candidates.add(url)
    if len(candidates) == 1:
        return candidates.pop()


def pdf_sections(response, url):
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError

    response.raise_for_status()
    if not response.content.startswith(b"%PDF-"):
        return []
    try:
        reader = PdfReader(BytesIO(response.content))
        result = []
        for page_number, page in enumerate(reader.pages, 1):
            text = page.extract_text(extraction_mode="layout") or ""
            if HEADINGS.search(text) or "主营业务分" in text:
                result.extend(report_sections(escape(text), f"{url}#page={page_number}"))
            for match in re.finditer(r"(主营业务分[^\n]{2,40}?)\s*[（(]?单位[：:]\s*"
                                     r"([千万百亿]*元)\s*币种[：:]\s*(人民币|美元|港元)", text):
                result.append(dict(kind="excerpt", title="主营业务原表单位", locator=f"{url}#page={page_number}",
                                   markdown=match[0].strip(), unit=match[2] + " " + match[3]))
            if (page_number <= 5 and "主要会计数据" in text and "营业收入" in text
                    and re.search(r"\d[\d,]+\.\d+", text)):
                start = text.index("主要会计数据")
                result.append(dict(kind="financial", title="主要会计数据（原页摘录）",
                                   locator=f"{url}#page={page_number}", markdown=text[start:].strip()))
        return result
    except (PyPdfError, ValueError, OSError) as error:
        raise ValueError("巨潮 PDF 正文解析失败") from error


def disclosures(client, request, symbol, *, clock, body):
    """Yield directory first so later failures preserve the announcement evidence."""
    catalog, failure = [], None
    try:
        for notice in _catalog(client, symbol, request["as_of"], clock, request.get("disclosure_window")):
            catalog.append(notice)
            yield notice
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
        failure = error
    if not body:
        if failure is not None:
            raise failure
        return
    listings, blocked = {}, {}
    identities = defaultdict(set)
    for doc in catalog:
        identities[_bulletin_key(doc["disclosed_at"], doc["title"])].add(doc["document_id"])

    def read(url):
        host = urlsplit(url).hostname
        if host.endswith(".sina.com.cn"):
            host = "sina.com.cn"
        if host in blocked:
            raise blocked[host]
        try:
            return _html(client.get(url))
        except DisclosureChallenge as error:
            blocked[host] = error
            raise
        except httpx.HTTPStatusError as error:
            if error.response.status_code in (401, 403, 429):
                blocked[host] = error
            raise

    for doc in sorted(catalog, key=lambda d: (d["period_date"], d["disclosed_at"]), reverse=True):
        period = REPORT.search(doc["title"])[2]
        original = []
        if hasattr(client, "revision"):
            client.revision = [doc["document_id"], doc["revision"]]
        if urlsplit(doc["url"]).path.lower().endswith(".pdf") and "static.cninfo.com.cn" not in blocked:
            try:
                response = client.get(doc["url"])
                sections = pdf_sections(response, doc["url"])
            except (httpx.HTTPError, ValueError) as error:
                if isinstance(error, httpx.HTTPStatusError) and error.response.status_code in (401, 403, 429):
                    blocked["static.cninfo.com.cn"] = error
                sections = []
            if sections:
                doc = {**doc, "original_sha256": sha256(response.content).hexdigest()}
                original = sections
                if period not in ("半年度", "年度") or not missing_segment_fields({"sections": original}):
                    yield {**doc, "kind": "report", "sections": original, "received_at": timestamp(clock())}
                    continue
        try:
            url = _readable_url(read, doc, listings, identities)
            sections = report_sections(read(url), url) if url else []
        except (httpx.HTTPError, ValueError) as error:
            failure = error
            sections = []
        if original:
            missing = missing_segment_fields({"sections": original})
            existing = {s["title"] for s in original if s["kind"] == "segment"
                        and not any(field.startswith(s["title"]) for field in missing)}
            extra = [s for s in sections if s["kind"] == "segment" and s["title"] not in existing]
            for table in extra:
                category = table["title"].removeprefix("主营业务")
                units = {s["unit"]: s["locator"] for s in original if s["title"] == "主营业务原表单位"
                         and category in s["markdown"]}
                if len(units) == 1 and not table["unit"]:
                    unit, ref = next(iter(units.items()))
                    table.update(unit=unit, locator=table["locator"] + " · 单位见 " + ref)
            source = doc["source"] + ("、新浪财经公开报告正文" if extra else "")
            yield {**doc, "kind": "report", "source": source, "sections": extra + original,
                   "received_at": timestamp(clock())}
        elif sections:
            source = doc["source"] if url == doc["url"] else "新浪财经公开报告正文（巨潮资讯公告目录）"
            yield {**doc, "kind": "report", "source": source, "sections": sections, "locator": url,
                   "received_at": timestamp(clock())}
    if failure is not None:
        raise failure
