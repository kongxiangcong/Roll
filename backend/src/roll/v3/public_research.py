"""Shared composition root for Web and CLI scenario research."""
import os

import httpx

from roll.v3.etf_sources import BROWSER
from roll.v3.industry_sources import collect_industry, shenwan_mounts
from roll.v3.public_etf import collect_etf
from roll.v3.public_short import collect_short
from roll.v3.research_pipeline import ResearchService
from roll.v3.storage import instant


class PublicResearchProvider:
    def __init__(self, data_dir, clock, transport):
        self.data_dir, self.clock, self.transport = data_dir, clock, transport

    def __call__(self, request):
        return self.acquire(request, None)

    def acquire(self, request, commit):
        series = {dep["series"] for dep in request["dependencies"]}
        collectors = []
        if "industry_index" in request.get("native_series", ()):
            collectors.append(collect_industry)
        if series & {"index:000300.SH", "index:000852.SH", "market:breadth", "market:margin_buy", "daily_bar"}:
            collectors.append(collect_short)
        if "market:etf_flow" in series:
            collectors.append(collect_etf)
        if "commodity:copper" in series and request["target_id"] == "600362.SH":
            from roll.v3.public_macro import collect_copper
            collectors.append(collect_copper)
        from roll.v3.public_long import FRED_SERIES, collect_fred
        if series.intersection(FRED_SERIES):
            collectors.append(collect_fred)
        if series & {"valuation:000300.SH:pe_ttm", "macro:cn10y"}:
            from roll.v3.public_long import collect_long
            collectors.append(collect_long)
        if series & {"macro:tsf_yoy", "macro:pmi_new_orders", "macro:m1_yoy", "macro:cpi_yoy", "macro:ppi_yoy"}:
            from roll.v3.public_macro import collect_macro
            collectors.append(collect_macro)
        if request["target_type"] in {"stock", "industry"} or request.get("watch_symbols"):
            from roll.v3.public_stock import collect_stock
            collectors.append(collect_stock)
        batch = dict(observations=[], native_observations=[], materials=[], gaps=[], source_receipts=[])
        # Access denials apply to the rest of this acquisition, including another
        # collector sharing the same credential. Independent SSE datasets have
        # separate endpoints and can still provide evidence.
        denied = set()

        def source_scope(url):
            return (url.host, url.path if url.host == "query.sse.com.cn" else "")

        def authorize(req):
            if source_scope(req.url) in denied:
                raise httpx.RequestError("本次采集已停止访问受限来源", request=req)

        def after_response(response):
            if response.status_code in {401, 403, 429}:
                denied.add(source_scope(response.request.url))

        mounts = shenwan_mounts(self.transport)
        with httpx.Client(transport=self.transport, mounts=mounts, timeout=20, headers={"User-Agent": BROWSER}, follow_redirects=False,
                          event_hooks={"request": [authorize], "response": [after_response]}) as client:
            for collect in collectors:
                options = {"commit": commit} if collect.__name__ in {"collect_macro", "collect_short", "collect_industry"} else {}
                if collect is collect_short:
                    options["benchmark_receipt"] = next((r for r in batch["source_receipts"]
                        if r.get("symbol") == "000300.SH" and r["series"] == "daily_bar"), None)
                result = collect(request, client=client, clock=self.clock, data_dir=self.data_dir, **options)
                denied.update(source_scope(httpx.URL(url)) for url in result.get("stopped_sources", ()))
                for key in batch:
                    batch[key].extend(result.get(key, []))
        return batch


def research_service(data_dir, *, research_provider=None, transport=None, clock=instant, **options):
    if research_provider is None and os.environ.get("ROLL_ENV") != "test":
        research_provider = PublicResearchProvider(data_dir, clock, transport)
    return ResearchService(data_dir, provider=research_provider, clock=clock,
                           resolve_executor=os.environ.get("ROLL_ENV") != "test", **options)
