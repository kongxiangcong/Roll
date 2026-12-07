"""Daily CSI 300 trailing PE and ChinaBond government yield curve histories."""
import csv
from io import StringIO
from datetime import date, timedelta
from html.parser import HTMLParser
from math import isfinite

import httpx

from roll.v3.research_horizons import CN10Y, PE
from roll.v3.storage import timestamp


CSI = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
CHINABOND = "https://yield.chinabond.com.cn/cbweb-pbc-web/pbc/historyQuery"


class CurveTable(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self.row = []
        self.cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
        elif tag in ("th", "td"):
            self.cell = []

    def handle_data(self, text):
        if self.cell is not None:
            self.cell.append(text)

    def handle_endtag(self, tag):
        if tag in ("th", "td") and self.cell is not None:
            self.row.append("".join(self.cell).strip())
            self.cell = None
        elif tag == "tr" and self.row:
            self.rows.append(self.row)


def index_page(client, start, end):
    response = client.get(CSI, params=dict(indexCode="000300", startDate=start.replace("-", ""),
                                            endDate=end.replace("-", "")))
    response.raise_for_status()
    body = response.json()
    if not isinstance(body, dict) or not isinstance(body.get("data"), list):
        raise ValueError("指数行情返回格式无效")
    for row in body["data"]:
        if row["indexCode"] != "000300":
            raise ValueError("指数代码不符")
        yield row["tradeDate"], row["peg"]


def yield_page(client, start, end):
    response = client.get(CHINABOND, params=dict(startDate=start, endDate=end, qxId="ycqx",
                                                  gjqx=0, locale="cn_ZH"))
    response.raise_for_status()
    table = CurveTable()
    table.feed(response.text)
    header = next((r for r in table.rows if "曲线名称" in r and "日期" in r and "10年" in r), None)
    if not header:
        raise ValueError("缺少收益率表头")
    name, day, level = (header.index(key) for key in ("曲线名称", "日期", "10年"))
    for row in table.rows:
        if len(row) > name and row[name] == "中债国债收益率曲线":
            yield row[day], row[level]


def _pages(scope, request):
    series = scope["series"]
    start = max(scope["start"], "2004-12-31" if series == PE else "2006-03-01")
    end = scope["end"]
    refresh = request.get("refresh_range")
    missing = request.get("missing_sessions", {}).get(series)
    if refresh:
        ranges = [(max(start, refresh[0]), min(end, refresh[1]))]
    elif missing is None:
        ranges = [(start, end)]
    else:
        ranges = []
        for day in missing:
            if day < start or day > end:
                continue
            if ranges and (date.fromisoformat(day) - date.fromisoformat(ranges[-1][1])).days <= 3:
                ranges[-1] = (ranges[-1][0], day)
            else:
                ranges.append((day, day))
    for first, final in ranges:
        while first <= final:
            last = min(final, str(date.fromisoformat(first) + timedelta(days=359)))
            yield first, last
            first = str(date.fromisoformat(last) + timedelta(days=1))


def collect_long(request, *, client, clock, data_dir):
    batch = dict(observations=[], gaps=[])
    sources = {
        PE: (index_page, "中证指数", CSI, "沪深300指数整体滚动市盈率 peg（倍）", "倍"),
        CN10Y: (yield_page, "中债收益率曲线", CHINABOND, "中债国债到期收益率曲线 10年（源单位 %）", "小数"),
    }
    for scope in request["scope"]:
        series = scope["series"]
        if series not in sources:
            continue
        fetch, source, url, basis, unit = sources[series]
        refresh = request.get("refresh_range")
        queried_start = max(scope["start"], refresh[0]) if refresh else scope["start"]
        start, last = scope["start"], scope["end"]
        try:
            for start, last in _pages(scope, request):
                rows = []
                for raw_day, raw in fetch(client, start, last):
                    day = date.fromisoformat(str(raw_day)).isoformat()
                    if not start <= day <= last:
                        raise ValueError("返回日期不属于请求窗口")
                    if raw in (None, "", "--", "-"):
                        continue
                    value = float(raw)
                    if not isfinite(value):
                        raise ValueError("读数无效")
                    if series == CN10Y:
                        value /= 100
                    locator = (f"{CSI}?indexCode=000300&startDate={day.replace('-', '')}"
                               f"&endDate={day.replace('-', '')}#peg" if series == PE else
                               f"{CHINABOND}?startDate={day}&endDate={day}&qxId=ycqx&gjqx=0&locale=cn_ZH#10年")
                    assumptions = {}
                    if request["purpose"] == "RECONSTRUCTED_RESEARCH" and refresh:
                        tomorrow = date.fromisoformat(day) + timedelta(days=1)
                        assumptions = dict(approved_window=list(refresh),
                                           availability_assumption="仅在显式刷新窗口内，假设次日零时可得当日收盘版本；存在修订风险",
                                           assumed_available_at=f"{tomorrow}T00:00:00+08:00", reconstruction_only=True)
                    rows.append(dict(series=series, source=source, locator=locator, period_date=day,
                                     value=value, unit=unit, queried_history_start=queried_start,
                                     basis_version=basis, disclosed_at=None, **assumptions))
                received = timestamp(clock())
                batch["observations"].extend(dict(row, received_at=received, available_at=received) for row in rows)
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, OverflowError) as error:
            status = f"HTTP {error.response.status_code}" if isinstance(error, httpx.HTTPStatusError) else type(error).__name__
            batch["gaps"].append(dict(series=series, reason="fetch_failed",
                                      required_evidence=f"重新获取 {source} {start} 至 {last} 的{basis}（{status}），核验 {url}"))
    return batch


FRED_SERIES = {
    "risk:epu": ("CHNMAINLANDEPU", "点", "中国内地报纸经济政策不确定性月度指数"),
    "risk:tpu": ("CHNMAINLANDTPU", "点", "中国内地报纸贸易政策不确定性月度指数"),
    "macro:us10y": ("DGS10", "%", "美联储 H.15 美国十年期国债固定期限收益率"),
    "macro:usd_cny": ("DEXCHUS", "CNY/USD", "美联储 H.10 纽约午间美元兑人民币即期买入价"),
}


def collect_fred(request, *, client, clock, data_dir):
    observations, gaps = [], []
    for scope in request["scope"]:
        series = scope["series"]
        if series not in FRED_SERIES:
            continue
        code, unit, basis = FRED_SERIES[series]
        start, end = scope["start"], scope["end"]
        if refresh := request.get("refresh_range"):
            start, end = max(start, refresh[0]), min(end, refresh[1])
        if start > end:
            continue
        try:
            response = client.get("https://fred.stlouisfed.org/graph/fredgraph.csv",
                                  params=dict(id=code, cosd=start, coed=end))
            response.raise_for_status()
            reader = csv.DictReader(StringIO(response.text))
            if reader.fieldnames != ["observation_date", code]:
                raise ValueError("返回列与序列不符")
            received = timestamp(clock())
            rows = []
            for item in reader:
                day = date.fromisoformat(item["observation_date"]).isoformat()
                if not start <= day <= end or item[code] in ("", "."):
                    continue
                value = float(item[code])
                if not isfinite(value) or (code == "DEXCHUS" and value <= 0):
                    raise ValueError("无效读数")
                rows.append(dict(series=series, source="Baker, Bloom & Davis / FRED" if series.startswith("risk:") else "Federal Reserve / FRED",
                                 period_date=day,
                                 locator=f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={code}&cosd={day}&coed={day}",
                                 value=value, unit=unit, basis_version=basis,
                                 received_at=received, available_at=received, disclosed_at=None))
            if not rows:
                raise ValueError("区间内没有可用读数")
            observations.extend(rows)
        except (httpx.HTTPError, csv.Error, ValueError, TypeError, KeyError) as error:
            gaps.append(dict(series=series, reason="fetch_failed",
                             required_evidence=f"复核 FRED {code} 的 {start} 至 {end} 读数（{type(error).__name__}）"))
    return dict(observations=observations, gaps=gaps)
