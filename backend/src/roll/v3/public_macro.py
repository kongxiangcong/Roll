"""Monthly Chinese macro releases from the PBOC and NBS public HTML archives."""
import calendar
import re
from datetime import date, timedelta
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx

from roll.v3.public_receipts import source_receipt
from roll.v3.storage import database, instant, session_time, timestamp

PBC = "https://www.pbc.gov.cn/diaochatongjisi/116219/116225/index.html"
NBS = "https://www.stats.gov.cn/sj/zxfb/index.html"
NBS_PAGES_PER_SYNC = 100
NBS_SCHEDULE = "https://www.stats.gov.cn/sj/fbrc/bnxxfb/"
TSF, M1 = "macro:tsf_yoy", "macro:m1_yoy"
PMI, CPI, PPI = "macro:pmi_new_orders", "macro:cpi_yoy", "macro:ppi_yoy"
BASIS = {TSF: "央行社会融资规模存量同比", PMI: "全国制造业PMI新订单",
         CPI: "全国居民消费价格同比", PPI: "全国工业生产者出厂价格同比"}


class ReleaseHTML(HTMLParser):
    """Keep anchor titles and readable text, including text split over inline spans."""
    def __init__(self, html):
        super().__init__()
        self.links = []
        self.parts = []
        self.link = None
        self.hidden = False
        self.pubdate = None
        self.stamp = False
        self.timestamp_parts = []
        self.rows = []
        self.row = self.cell = None
        self.feed(html)
        self.text = re.sub(r"\s+", "", "".join(self.parts))

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "tr":
            self.row = []
        if tag in ("td", "th") and self.row is not None:
            self.cell = []
        if tag == "meta" and (attrs.get("name") or "").lower() == "pubdate":
            self.pubdate = attrs.get("content")
        if tag == "span" and attrs.get("id") == "shijian":
            self.stamp = True
        if tag in ("script", "style"):
            self.hidden = True
        if tag == "a":
            self.link = (attrs.get("tagname") or attrs.get("href") or "", attrs.get("title") or "", [])
        if tag in ("p", "tr", "td", "div", "br"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.cell is not None and self.row is not None:
            self.row.append("".join(self.cell).strip())
            self.cell = None
        if tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = self.cell = None
        if tag == "span":
            self.stamp = False
        if tag in ("script", "style"):
            self.hidden = False
        if tag == "a" and self.link:
            href, title, parts = self.link
            self.links.append((href, title or "".join(parts).strip()))
            self.link = None

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)
            if self.cell is not None:
                self.cell.append(data)
            if self.stamp:
                self.timestamp_parts.append(data)
            if self.link:
                self.link[2].append(data)


def period_end(year, month):
    return date(year, month, calendar.monthrange(year, month)[1]).isoformat()


def report(title):
    match = re.fullmatch(r"(\d{4})年(?:(\d{1,2})月份?|((?:前)?三季度|一季度|上半年))?(.*)", title)
    if not match:
        return None
    year, month, quarter, subject = match.groups()
    month = int(month) if month else {"一季度": 3, "上半年": 6, "前三季度": 9, "三季度": 9, None: 12}[quarter]
    if not 1 <= month <= 12 or int(year) < 1900:
        return None
    if subject == "金融统计数据报告":
        series = (TSF, M1)
    elif subject == "社会融资规模存量统计数据报告":
        series = (TSF,)
    elif subject == "中国采购经理指数运行情况":
        series = (PMI,)
    elif subject.startswith("居民消费价格"):
        series = (CPI,)
    elif subject.startswith("工业生产者出厂价格"):
        series = (PPI,)
    else:
        return None
    return period_end(int(year), month), series


def read_value(series, text):
    if series == PMI:
        manufacturing = text.partition("一、中国制造业采购经理指数运行情况")[2].split("二、中国非制造业")[0]
        match = re.search(r"新订单指数为(\d+(?:\.\d+)?)%", manufacturing)
        return float(match[1]) if match else None
    lead = {TSF: r"社会融资规模存量为?[\d.]+万亿元[,，]",
            M1: r"狭义货币[（(]M1[)）]余额为?[\d.]+万亿元[,，]",
            CPI: "全国居民消费价格", PPI: r"全国工业生产者出厂价格(?:和购进价格)?"}[series]
    match = re.search(lead + r"同比(?:均)?(?:(增长|上涨|下降)(\d+(?:\.\d+)?)%|持平)", text)
    if not match:
        return None
    return (-1 if match[1] == "下降" else 1) * float(match[2] or 0)


def release_time(disclosed):
    return session_time(disclosed, 15, 5) if len(disclosed) == 10 else instant(disclosed)


def publication(page):
    raw = "".join(page.timestamp_parts).strip() or page.pubdate or ""
    match = re.search(r"(?<!\d)(20\d\d)[/-](\d\d)[/-](\d\d)(?:\s+(\d\d:\d\d(?::\d\d)?))?(?!\d)", raw)
    if match:
        day = date(*(int(x) for x in match.groups()[:3])).isoformat()
        return day if not match[4] else session_time(day, *map(int, match[4].split(":")[:2])).replace(
            second=int(match[4][6:] or 0)).isoformat()


def manufacturing_history(article):
    readings = {}
    column = None
    for cells in article.rows:
        cells = [re.sub(r"\s+", "", cell) for cell in cells]
        if {"生产", "新订单", "原材料库存", "从业人员", "供应商配送时间"}.issubset(cells):
            # The report's first header row spans the period and PMI columns.
            column = 2 + cells.index("新订单") - cells.index("生产")
            continue
        if not cells or column is None:
            continue
        month = re.fullmatch(r"(20\d\d)年(1[0-2]|[1-9])月", cells[0])
        if not month:
            column = None
            continue
        if len(cells) == 7 and 0 <= column < len(cells) and re.fullmatch(r"\d+(?:\.\d+)?", cells[column]):
            readings[period_end(int(month[1]), int(month[2]))] = float(cells[column])
    return readings


def backcast(article):
    if "按可比口径回溯后" not in article.text:
        return {}
    readings = {}
    months = []
    for cells in article.rows:
        cells = [re.sub(r"\s+", "", x) for x in cells if x.strip()]
        if cells and all(re.fullmatch(r"2024年(?:1[0-2]|[1-9])月", x) for x in cells):
            months = [period_end(2024, int(x[5:-1])) for x in cells]
        elif months and cells[:1] == ["同比增速"]:
            if len(months) == len(cells) - 1 and all(re.fullmatch(r"-?\d+(?:\.\d+)?%", x) for x in cells[1:]):
                readings.update(zip(months, (float(x[:-1]) for x in cells[1:])))
            months = []
    return readings


def observation(series, period, value, url, received, disclosed, *, new_basis=False):
    basis = BASIS.get(series)
    if series == M1:
        basis = "央行M1-2025" if new_basis or period >= "2025-01" else "央行M1-旧口径"
    available = instant(received)
    if disclosed:
        available = max(available, release_time(disclosed))
    return dict(series=series, symbol="CN", period_date=period, value=value,
                source="中国人民银行" if series in (M1, TSF) else "国家统计局",
                locator=url, unit="点" if series == PMI else "%", basis_version=basis,
                received_at=received, disclosed_at=disclosed, available_at=timestamp(available),
                available_evidence="公开月报披露与本次实际接收" if disclosed else "本次实际接收")


def fetch_page(client, url):
    response = client.get(url)
    response.raise_for_status()
    if re.search(r"<title[^>]*>[^<]*(验证码|访问验证|安全验证|captcha|access denied|just a moment)", response.text, re.I):
        raise httpx.RequestError("月报来源要求访问验证", request=response.request)
    return ReleaseHTML(response.text)


def statistical_months(start, end):
    month = date.fromisoformat(start).replace(day=1)
    while (last := period_end(month.year, month.month)) <= end:
        yield last
        month = date.fromisoformat(last) + timedelta(days=1)


def archive(client, base, windows, clock, cached, approved, deliver, failures, data_dir, resume):
    # Refresh the directory head for new links and revisions, then continue
    # the saved walk. With one page available, spend it on forward progress.
    cursor_key = ",".join(sorted(windows))
    page_number, url = 0, base
    cursor = None
    if resume:
        with database(data_dir, write=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS nbs_archive_cursor (
                series TEXT PRIMARY KEY, page_number INTEGER NOT NULL, url TEXT NOT NULL)""")
            cursor = db.execute("SELECT page_number, url FROM nbs_archive_cursor WHERE series=?",
                                (cursor_key,)).fetchone()
        if cursor and NBS_PAGES_PER_SYNC == 1:
            page_number, url = cursor
            cursor = None

    def failure(error, locator, affected, period=None):
        failures.append(dict(reason="timeout" if isinstance(error, httpx.TimeoutException) else "fetch_failed",
                             locator=locator, page=page_number, series=list(affected), period=period))

    def remember():
        if resume:
            with database(data_dir, write=True) as db:
                db.execute("INSERT OR REPLACE INTO nbs_archive_cursor VALUES (?,?,?)", (cursor_key, page_number, url))

    rows, failed, found = [], set(), set()
    missing_periods = set()
    visited = set()
    earliest = min(w[0] for w in windows.values())
    seen_pages = set()
    seen_articles = set()
    while True:
        if url in seen_pages:
            break
        if resume and len(seen_pages) >= NBS_PAGES_PER_SYNC:
            remember()
            break
        seen_pages.add(url)
        try:
            page = fetch_page(client, url)
        except httpx.HTTPStatusError as error:
            if page_number == 0 or error.response.status_code != 404:
                failed.update(windows)
                failure(error, url, windows)
                remember()
                return rows, failed, set()
            break
        except httpx.RequestError as error:
            failure(error, url, windows)
            remember()
            return rows, set(windows), set(windows) if isinstance(error, httpx.TimeoutException) else set()
        oldest = None
        fresh = False
        next_page = None
        for href, title in page.links:
            try:
                link = urljoin(url, href)
                location = urlsplit(link)
            except ValueError:
                continue
            if (location.netloc != urlsplit(base).netloc or location.scheme != "https"
                    or location.query or location.fragment):
                continue
            if title == "下一页":
                next_page = link
            dated = re.fullmatch(r"/sj/zxfb/20\d{4}/t(20\d{6})_\d+\.html", location.path)
            if base == NBS and dated and link not in seen_articles:
                seen_articles.add(link)
                fresh = True
                published = f"{dated[1][:4]}-{dated[1][4:6]}-{dated[1][6:]}"
                oldest = min(oldest or published, published)
            entry = report(title)
            if not entry or link in visited:
                continue
            visited.add(link)
            fresh = True
            period, series = entry
            oldest = min(oldest or period, period)
            selected = [s for s in series if s in windows and windows[s][0] <= period <= windows[s][1]
                        and period not in cached[s]]
            if not selected:
                continue
            try:
                article = fetch_page(client, link)
                received = timestamp(clock())
                disclosed = publication(article)
            except httpx.RequestError as error:
                failure(error, link, selected, period)
                remember()
                return rows, set(windows), set(windows) if isinstance(error, httpx.TimeoutException) else set()
            except (httpx.HTTPStatusError, ValueError) as error:
                failure(error, link, selected, period)
                missing_periods.update((s, period) for s in selected)
                if isinstance(error, httpx.HTTPStatusError) and error.response.status_code in (401, 403, 429):
                    return rows, set(windows), set()
                continue
            offset = len(rows)
            for s in selected:
                value = read_value(s, article.text)
                if value is None:
                    failures.append(dict(reason="missing_value", locator=link, page=page_number,
                                         series=[s], period=period))
                    missing_periods.add((s, period))
                    continue
                rows.append(observation(s, period, value, link, received, disclosed))
                found.add(s)
                if s == PMI:
                    for month, number in manufacturing_history(article).items():
                        if windows[s][0] <= month < period:
                            rows.append(observation(s, month, number, link + "#制造业PMI构成指数", received, disclosed))
                if s == M1 and disclosed and (history := backcast(article)):
                    ref = f"{link}#M1-{min(history)}--{max(history)}"
                    for month, number in history.items():
                        if approved[s][0] <= month <= approved[s][1]:
                            rows.append(observation(s, month, number, ref, received, disclosed, new_basis=True))
            for row in rows[offset:]:
                if row["series"] == PMI:
                    row["release_period"] = period
            if rows[offset:]:
                deliver(rows[offset:])
        if not fresh or (oldest and oldest < earliest):
            break
        if not next_page and base == NBS:
            next_page = urljoin(base, f"index_{page_number+1}.html")
        if not next_page or next_page == url:
            break
        page_number += 1
        url = next_page
        if cursor and cursor["page_number"] > 0:
            page_number, url = cursor
            cursor = None
    if resume and url in seen_pages:
        with database(data_dir, write=True) as db:
            db.execute("DELETE FROM nbs_archive_cursor WHERE series=?", (cursor_key,))
    covered = {(row["series"], row["period_date"]) for row in rows}
    failed.update(key for key, _ in missing_periods - covered)
    eligible = windows.keys() - failed if found or seen_articles else set()
    return rows, failed | (windows.keys() - found), eligible


def scheduled_releases(client, cutoff, candidates, rows, scopes):
    day = cutoff.date()
    expected = {PMI: period_end(day.year, day.month),
                CPI: str(day.replace(day=1) - timedelta(days=1)), PPI: str(day.replace(day=1) - timedelta(days=1))}
    pending = {s for s in candidates if scopes[s][0] <= expected[s] <= scopes[s][1]
               and not any(r["series"] == s and r["period_date"] >= expected[s] for r in rows)}
    if not pending:
        return {}
    try:
        page = fetch_page(client, NBS_SCHEDULE)
    except httpx.HTTPError:
        return {}
    if f"{day.year}年国家统计局主要统计信息发布日程表" not in page.text:
        return {}
    labels = {"采购经理指数月度报告": PMI, "居民消费价格指数月度报告": CPI, "工业生产者价格指数月度报告": PPI}
    windows = {}
    for row, times in zip(page.rows, page.rows[1:]):
        if len(row) != 14 or labels.get(row[1]) not in pending or len(times) != 12:
            continue
        # Only map single, unambiguous scheduled releases to their statistical month.
        scheduled_day = re.fullmatch(r"(\d{1,2})/[一二三四五六日]", row[day.month + 1])
        hour = re.fullmatch(r"(\d{1,2}):(\d{2})", times[day.month - 1])
        if scheduled_day and hour:
            try:
                release = session_time(day.replace(day=int(scheduled_day[1])), int(hour[1]), int(hour[2]))
            except ValueError:
                continue
            if release > cutoff:
                series = labels[row[1]]
                windows[series] = (expected[series], f"{release.isoformat()}，依据 {NBS_SCHEDULE}")
    return windows


def collect_macro(request, *, client, clock, data_dir, commit=None):
    """Resolve only requested market series and limit revision scans to the supplied periods."""
    windows = {}
    approved = {}
    cached = {}
    for scope in request.get("scope", ()):
        series = scope["series"]
        if series not in (*BASIS, M1):
            continue
        revisions = request.get("revision_periods", {}).get(series, ())
        start, end = scope["start"], scope["end"]
        if refresh := request.get("refresh_range"):
            start, end = max(start, refresh[0]), min(end, refresh[1])
        approved[series] = [start, end]
        cached[series] = set()
        if revisions and not refresh:
            periods = request.get("covered_periods", {}).get(series, [])
            cached[series] = set(periods) - set(revisions)
            if series in (M1, TSF):
                start = max(start, min(revisions))
            # Revisit holes between observed months as well as the recent revision window.
            for earlier, later in zip(periods, periods[1:]):
                next_month = (date.fromisoformat(earlier).replace(day=28) + timedelta(days=4)).replace(day=1)
                if next_month.isoformat()[:7] < later[:7]:
                    start = min(start, next_month.isoformat())
                    break
        if start <= end:
            windows[series] = (start, end)
    observations, gaps, receipts = [], [], []
    for url, series in ((PBC, (TSF, M1)), (NBS, (PMI, CPI, PPI))):
        relevant = {key: windows[key] for key in series if key in windows}
        if not relevant:
            continue
        def deliver(rows):
            if request.get("purpose") == "RECONSTRUCTED_RESEARCH":
                for row in rows:
                    if disclosed := row["disclosed_at"]:
                        row.update(approved_window=approved[row["series"]],
                                   assumed_available_at=timestamp(release_time(disclosed)),
                                   availability_assumption="按冻结场景窗口重建，假定现存月报的该版本于注明的披露时间可得；仅日期按北京时间15:05，含修订风险。")
            if commit and url == NBS:
                commit(rows)

        failures = []
        rows, failed, eligible = archive(client, url, relevant, clock, cached, approved, deliver, failures, data_dir,
                                         url == NBS and not request.get("refresh_range"))
        waiting = scheduled_releases(client, instant(request["as_of"]), eligible, rows, relevant) if url == NBS else {}
        observations.extend(rows)
        for key in relevant:
            history = [r for r in rows if r["series"] == key]
            latest = max(history, key=lambda r: r["period_date"], default=None)
            if latest and (disclosed := latest["disclosed_at"]):
                release = release_time(disclosed)
                if release > instant(request["as_of"]):
                    waiting[key] = (latest["period_date"], release.isoformat())
            if url == NBS:
                window = approved[key]
                expected = list(statistical_months(*window))
                completed = [r["period_date"] for r in history]
                previous = request.get("covered_periods", {}).get(key, [])
                cutoff = instant(request["as_of"])
                visible = {r["period_date"] for r in history
                           if instant(r["available_at"]) <= cutoff or (
                               request.get("purpose") == "RECONSTRUCTED_RESEARCH"
                               and r.get("assumed_available_at") and instant(r["assumed_available_at"]) <= cutoff)}
                pending = [waiting[key][0]] if key in waiting else []
                receipts.append(source_receipt(url, key, window, expected, previous, completed,
                                               [f for f in failures if key in f["series"]], pending, visible=visible))
        for key, (_, window) in waiting.items():
            if not any(key in f["series"] for f in failures):
                failed.discard(key)
            gaps.append(dict(series=key, reason="not_yet_published", expected_release_window=window))
        gaps.extend(dict(series=key, reason="fetch_failed",
                         required_evidence=f"复核公开月报目录及对应原文 {url}") for key in sorted(failed))
    versions = []
    last = {}
    for row in sorted(observations, key=lambda r: (r["disclosed_at"] or r["received_at"], r["period_date"])):
        key = row["series"], row["period_date"], row["basis_version"]
        if last.get(key) != row["value"]:
            versions.append(row)
            last[key] = row["value"]
    remaining = [r for r in versions if not commit or r["series"] in (TSF, M1)]
    return {"observations": remaining, "gaps": gaps, "source_receipts": receipts}


def collect_copper(request, *, client, clock, data_dir):
    """Read the NBS ten-day spot price with the release's publication time."""
    series = "commodity:copper"
    scope = next(w for w in request["scope"] if w["series"] == series)
    rows, seen = [], set()
    try:
        page = fetch_page(client, NBS)
        for href, title in page.links:
            match = re.fullmatch(r"(\d{4})年(\d{1,2})月([上中下])旬流通领域重要生产资料市场价格变动情况", title)
            url = urljoin(NBS, href)
            if not match or url in seen or urlsplit(url).netloc != "www.stats.gov.cn" or not url.startswith("https://"):
                continue
            seen.add(url)
            year, month = int(match[1]), int(match[2])
            day = str(date(year, month, {"上": 10, "中": 20, "下": calendar.monthrange(year, month)[1]}[match[3]]))
            if not scope["start"] <= day <= scope["end"]:
                continue
            article = fetch_page(client, url)
            disclosed = publication(article)
            if not disclosed or release_time(disclosed) > instant(request["as_of"]):
                continue
            values = {float(cells[2].replace(",", "")) for cells in article.rows
                      if len(cells) >= 3 and cells[0].replace(" ", "") in ("电解铜（1#）", "电解铜(1#)")
                      and cells[1].strip() == "吨"}
            if len(values) != 1:
                raise ValueError("未取得唯一的 1# 电解铜本期价格")
            value, = values
            if not 0 < value < float("inf"):
                raise ValueError("无效铜价")
            received = timestamp(clock())
            rows.append(dict(series=series, period_date=day, source="国家统计局", locator=url+"#电解铜（1#）",
                             basis_version="流通领域重要生产资料 1# 电解铜旬均市场价格",
                             value=value, unit="元/吨", disclosed_at=timestamp(release_time(disclosed)),
                             received_at=received, available_at=received))
        if not rows:
            raise ValueError("最新发布目录内未找到所选区间的铜价")
    except (httpx.HTTPError, ValueError, IndexError) as error:
        return dict(observations=rows, gaps=[dict(series=series, reason="fetch_failed",
                    required_evidence=f"复核国家统计局流通领域旬报电解铜（1#）价格与发布时间（{type(error).__name__}）")])
    return dict(observations=rows, gaps=[])
