from datetime import date, timedelta

import pytest

from roll.market.calendar import is_session
from roll.v3.research_pipeline import ResearchService

STOCK = "600362.SH"
INDUSTRY = "801055.SI"
OLD = "801050.SI"
AS_OF = "2026-11-26T18:00:00+08:00"


def observation(series, day, value, **fields):
    return dict(series=series, period_date=day, source="fixture", locator=f"公开记录 {series} {day}",
                unit=dict(amount="元", price="元", turnover_rate="%"), basis_version="raw",
                received_at=AS_OF, available_at=AS_OF, value=value, **fields)


def market_fixture():
    day = date(2026, 11, 26)
    dates = []
    while len(dates) < 121:
        if is_session(day):
            dates.append(day.isoformat())
        day -= timedelta(days=1)
    dates.reverse()
    rows = []
    for i, day in enumerate(dates):
        close = 100 if i < 119 else (45 if i == 119 else 54)
        for series, value in [("daily_bar", close), ("index:000300.SH", 100 + i),
                              ("industry:" + OLD, 10), ("industry:" + INDUSTRY, 200 + i)]:
            rows.append(observation(series, day, dict(close=value, amount=119 if i == 120 else 99, turnover_rate=2)))
    rows.append(observation("adjustment_factor", dates[-2], dict(multiplier=0.5, offset=0)))
    for code, start, end in [(OLD, "2000-01-01", dates[-42]), (INDUSTRY, dates[-41], dates[-1])]:
        rows.append(observation("industry_membership", start,
                                dict(index_symbol=code, effective_start=start, effective_end=end), symbol=STOCK))
    return dates, rows


def test_stock_returns_use_daily_reference_and_each_sessions_industry(tmp_path):
    dates, rows = market_fixture()
    service = ResearchService(tmp_path, provider=lambda _: {"observations": rows})
    result = service.run(target_type="stock", target_id=STOCK, as_of=AS_OF)
    assert result["scenario_id"] == "stock_initial"
    m = result["precomputed_metrics"]
    for w, stock, sector in [(1, .2, 320/319-1), (5, .08, 320/315-1), (20,.08,320/300-1),
                             (60,.08,320/279-1), (120,.08,320/279-1)]:
        r = m["windows"][str(w)]
        bench = 220 / (220-w) - 1
        assert [r[k] for k in ("stock", "industry", "benchmark", "stock_minus_industry", "stock_minus_benchmark")] == pytest.approx(
            [stock,sector,bench,stock-sector,stock-bench])
    assert m["turnover_rate"] == 2
    assert m["amount_to_mean20"] == pytest.approx(1.19)
    assert m["max_drawdown_60"] == pytest.approx(-.1)
    assert m["daily_factors"][-2]["basis"] == "adjustment_factor"
    assert m["daily_factors"][-2]["factor"] == pytest.approx(.9)
    assert m["coverage"]["effective_count"] == 121


def test_suspended_stock_and_industry_context_share_historical_membership(tmp_path):
    dates, rows = market_fixture()
    rows[-7]["value"]["trading_status"] = "suspended"  # last session stock
    service = ResearchService(tmp_path, provider=lambda _: {"observations": rows})
    stock = service.run(target_type="stock", target_id=STOCK, as_of=AS_OF)["precomputed_metrics"]
    assert stock["coverage"]["suspended_dates"] == [dates[-1]]
    assert stock["windows"]["1"]["stock"] is None
    result = service.run(target_type="industry", target_id=INDUSTRY, as_of=AS_OF)
    ctx = result["precomputed_metrics"]
    assert ctx["windows"]["120"]["industry"] == pytest.approx(.6)
    assert [(m["symbol"], m["effective_start"]) for m in ctx["memberships"]] == [(STOCK, dates[-41])]


def test_stock_initial_checks_for_changes_before_starting_recheck(tmp_path):
    _, all_rows = market_fixture()
    rows = all_rows[:1]
    service = ResearchService(tmp_path, provider=lambda _: {"observations": rows})
    args = dict(target_type="stock", target_id=STOCK, as_of=AS_OF)
    first = service.run(**args, question="自产矿是否受益铜价？外购精矿冶炼是否受 TC/RC 压力？", thread_kind="canonical")
    repeat = service.run(**args)
    assert repeat["result_id"] == first["result_id"] and len(service.tasks()) == 1
    rows[0] = {**rows[0], "value": {"close": 110}}
    recheck = service.run(**args)
    assert recheck["scenario_id"] == "stock_recheck" and recheck["parent_result_id"] == first["result_id"]
    assert recheck["public_input"]["decision_reason"] == "revised_rerun"
    assert service.run(**args)["result_id"] == recheck["result_id"]
    assert service.current(STOCK, "stock_initial", target_type="stock") == recheck


def test_jiangxi_copper_recheck_cites_new_adverse_and_supporting_disclosures(tmp_path):
    _, rows = market_fixture()
    materials = []
    service = ResearchService(tmp_path, clock=lambda: AS_OF,
                              provider=lambda _: {"observations": rows, "materials": materials})
    args = dict(target_type="stock", target_id=STOCK, as_of=AS_OF)
    first = service.run(**args, question="自产矿是否受益铜价？外购精矿冶炼是否受 TC/RC 压力？", thread_kind="canonical")
    assert {g["series"] for g in first["gaps"]} >= {"stock:financial_disclosure"}
    assert len(first["payload"]["hypotheses"]) == 2
    assert {f["dimension"] for f in first["payload"]["findings"]} >= {"相对表现"}
    assert "industry:" + INDUSTRY in first["payload"]["hypotheses"][0]["depends_on"]
    materials.append(dict(title="半年报", source="江西铜业", locator="第五章", document_id="H1", received_at=AS_OF,
        sections=[dict(kind="segment", title="主营分产品", locator="第31页表2",
                       markdown="| 产品 | 毛利变化 |\n| --- | --- |\n| 自产铜精矿 | 铜价上行带动毛利增长 |"),
                  dict(kind="operations", title="加工费压力", locator="第32页第3段",
                       markdown="外购精矿 TC/RC 加工费下降，冶炼利润受到挤压。")]))
    second = service.run(**args)
    assert second["scenario_id"] == "stock_recheck"
    assert "stock:financial_disclosure" not in {g["series"] for g in second["gaps"]}
    findings = second["payload"]["findings"]
    assert "第32页第3段" in findings[0]["statement"]
    assert any("第31页表2" in f["statement"] for f in findings)
    assert [h["status"] for h in second["payload"]["hypotheses"]] == ["supported","weakened"]
    assert any("半年报" in point for point in second["payload"]["diff_from_previous"]["changed_points"])
    assert service.replay(first["result_id"]) == first


def test_forward_adjusted_prices_cannot_supply_stock_returns(tmp_path):
    row = observation("daily_bar", "2026-11-26", {"close": 101})
    row["basis_version"] = "qfq"
    result = ResearchService(tmp_path, provider=lambda _: {"observations": [row]}).run(
        target_type="stock", target_id=STOCK, as_of=AS_OF)
    assert result["status"] == "insufficient_evidence"
    assert any(g["series"] == "daily_bar" and "原始" in g["required_evidence"] for g in result["gaps"])


def test_provider_can_fill_historical_industry_windows_by_declared_dependency(tmp_path):
    _, rows = market_fixture()
    def provider(request):
        names = {d["series"] for d in request["dependencies"]}
        return {"observations": [r for r in rows if r["series"] in names]}
    result = ResearchService(tmp_path, provider=provider).run(target_type="stock", target_id=STOCK, as_of=AS_OF)
    assert result["precomputed_metrics"]["windows"]["120"]["industry"] == pytest.approx(320/279-1)
    assert {r["symbol"] for r in result["public_input"]["observations"] if r["series"].startswith("industry:")} == {OLD, INDUSTRY}


def test_recheck_only_evaluates_new_evidence_for_each_active_proposition(tmp_path):
    materials = []
    rows = [observation("daily_bar", "2026-11-26", {"close": 100}),
            {**observation("commodity:copper", "2026-11-26", 78000), "unit": "元/吨"}]
    service = ResearchService(tmp_path, clock=lambda: AS_OF, provider=lambda _: {"observations":rows,"materials":materials})
    args = dict(target_type="stock", target_id=STOCK, as_of=AS_OF)
    first = service.run(**args, question="自产矿是否受益铜价？外购精矿冶炼是否受 TC/RC 压力？", thread_kind="canonical")
    assert any(f["dimension"] == "产业价格" for f in first["payload"]["findings"])
    materials.append(dict(title="半年报", source="公司", document_id="H1", locator="经营讨论第3段", received_at=AS_OF,
                          excerpt="本期公司已停止外购精矿冶炼业务。"))
    second = service.run(**args)
    assert [h["status"] for h in second["payload"]["hypotheses"]] == ["pending_evidence", "falsified"]
    assert second["payload"]["findings"][0]["dimension"] == "反证"


def test_disclosure_on_other_product_does_not_confirm_mine_margin(tmp_path):
    materials = []
    rows = [observation("daily_bar", "2026-11-26", {"close": 100})]
    service = ResearchService(tmp_path, clock=lambda: AS_OF, provider=lambda _: {"observations": rows, "materials": materials})
    args = dict(target_type="stock", target_id=STOCK, as_of=AS_OF)
    service.run(**args, question="自产矿是否受益铜价？", thread_kind="canonical")
    materials.append(dict(title="主营分部表", source="公司", document_id="Q1", locator="表2", received_at=AS_OF,
                          excerpt="| 产品 | 毛利变化 |\n|---|---|\n| 自产铜精矿 | 未披露 |\n| 副产品 | 毛利增长 |"))
    result = service.run(**args)
    assert result["payload"]["hypotheses"][0]["status"] == "pending_evidence"


def test_default_copper_questions_use_the_stocks_public_context(tmp_path):
    _, rows = market_fixture()
    service = ResearchService(tmp_path, provider=lambda _: {"observations": rows})
    args = dict(target_type="stock", as_of=AS_OF)
    first = service.run(target_id=STOCK, **args)
    mine, smelting = first["payload"]["hypotheses"]
    assert "自产矿" in mine["proposition"] and "铜价" in mine["proposition"]
    assert "外购精矿" in smelting["proposition"] and "TC/RC" in smelting["proposition"]
    assert {mine["status"], smelting["status"]} == {"pending_evidence"}
    assert all("毛利" not in f["statement"] for f in first["payload"]["findings"])
    other = service.run(target_id="000001.SZ", **args)
    assert [h["id"] for h in other["payload"]["hypotheses"]] == ["relative-performance"]
