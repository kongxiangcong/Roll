"""Opt-in tracking stays local and separate from publication and execution."""
from threading import Event

from fastapi.testclient import TestClient
import pytest

from roll.v3 import holding_schedule
from roll.v3.holding_adoption import AdoptionConflict, journey, read_adoption, run_adopted, set_adoption
from roll.v3.holding_review import read_reviews, review
from roll.v3.research_pipeline import ResearchService
from roll.v3.storage import instant
from roll.v3.watchlist import add_watchlist, remove_watchlist
from roll.v3.web import create_app
from test_holding_research import Analyst, evidence, NOW, STOCK


OTHER = "600362.SH"
PATH = "/api/research/holdings/" + STOCK


class Model(Analyst):
    def __call__(self, manifest):
        reply = super().__call__(manifest)
        if "assessment" in reply:
            reply["assessment"].update(stance="hold", thesis_breaker="合同取消")
            reply["capital_argument"] = dict(choice="candidate", advantage="预收款", failure="回款延期",
                required_signal="预付款到账", evidence_refs=["doc-601866.SH"])
        return reply


def ask(service, symbol=STOCK, **kwargs):
    result = service.ask(symbol, "订单进展", acquire=evidence, **kwargs)
    assert result["status"] == "delivered", result.get("error")
    return result["result_id"]


def adopt(service, result, *, symbol=STOCK, active=True, book="real"):
    return set_adoption(service, symbol, book_id=book, result_id=result, active=active)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("ROLL_ENV", "test")


def test_http_adopt_starts_daily_and_weekly_only_for_selected_book(tmp_path, monkeypatch):
    app = create_app(tmp_path, scenario_executor=Model(), clock=lambda: NOW)
    service = app.state.research_service
    result = ask(service)
    body = dict(book_id="real", result_id=result, active=True)
    called = Event()
    original = holding_schedule.run_due

    def run(*args, **kwargs):
        checked = original(*args, **kwargs)
        called.set()
        return checked

    monkeypatch.setattr(holding_schedule, "run_due", run)
    with TestClient(app) as client:
        before = client.get("/api/plans").json()
        assert client.get(PATH).json()["adoption"] is None
        assert client.get("/api/research/journey").json() == {"items": []}
        assert client.post(PATH + "/adoption", json=body).status_code == 400
        client.post("/api/watchlist", json={"symbol": STOCK}).raise_for_status()
        assert client.post(PATH + "/adoption", json={**body, "active": "false"}).status_code == 422
        assert client.post(PATH + "/adoption", json={**body, "result_id": "old"}).status_code == 409
        assert not called.is_set()
        state = client.post(PATH + "/adoption", json=body).raise_for_status().json()
        assert called.wait(5)
        assert client.post(PATH + "/adoption", json=body).json() == state
        assert state["active"] is True and state["result_id"] == result
        page = client.get(PATH).json()
        assert page["answer"]["adoptable"] is True
        assert page["adoption"] == state and page["daily"] and page["weekly"]
        assert page["daily"]["review_id"] == page["weekly"]["days"][-1]["review_id"]
        other = client.get(PATH, params={"book_id": "m0a-example"}).json()
        assert other["adoption"] is None and other["daily"] is None
        item, = client.get("/api/research/journey").json()["items"]
        assert item == dict(symbol=STOCK, result_id=result, headline="订单确定性需要核对",
                            preferred="unresolved", stance="hold", active=True, adopted_id=result,
                            signal="预付款到账", next_check="等待审批", notice="")
        assert client.get("/api/plans").json() == before
    assert read_adoption(ResearchService(tmp_path), STOCK) == state
    # An already enabled subscription runs again at the next service startup.
    called.clear()
    with TestClient(create_app(tmp_path, scenario_executor=Model(), clock=lambda: NOW)) as client:
        assert called.wait(5)
        assert client.post(PATH + "/adoption", json={**body, "active": False}).json()["active"] is False
        assert not client.get("/api/research/journey").json()["items"][0]["active"]
    assert run_adopted(service) == []


def test_stale_answer_cannot_replace_current_or_stop_newer_adoption(tmp_path):
    service = ResearchService(tmp_path, executor=Model(), clock=lambda: NOW)
    add_watchlist(tmp_path, STOCK)
    old = ask(service)
    state = adopt(service, old)
    for other in (ask(service, track=False), ask(service, purpose="RECONSTRUCTED_RESEARCH"), ask(service, OTHER)):
        with pytest.raises(AdoptionConflict):
            adopt(service, other)
    assert read_adoption(service, STOCK) == state
    new = ask(service)
    assert new != old
    with pytest.raises(AdoptionConflict):
        adopt(service, old)
    item = next(x for x in journey(service)["items"] if x["symbol"] == STOCK)
    assert item["adopted_id"] == old and item["result_id"] == new and "重新采纳" in item["notice"]
    assert run_adopted(service) == []
    assert not adopt(service, old, active=False)["active"]
    adopt(service, new)
    with pytest.raises(AdoptionConflict):
        adopt(service, old, active=False)
    assert read_adoption(service, STOCK)["result_id"] == new


def test_rejoin_never_restores_previous_opt_in_and_slow_checks_recheck_membership(tmp_path, monkeypatch):
    service = ResearchService(tmp_path, executor=Model(), clock=lambda: NOW)
    add_watchlist(tmp_path, STOCK)
    first = ask(service, OTHER)
    second = ask(service)
    adopt(service, first, symbol=OTHER)
    adopt(service, second)
    adopt(service, second, book="paper")
    calls = []

    def run(_service, symbol, *, book_id, guard):
        calls.append((symbol, book_id))
        if symbol == OTHER:
            remove_watchlist(tmp_path, STOCK)
            add_watchlist(tmp_path, STOCK)
            raise RuntimeError("single symbol error")
        return dict(status="checked")

    monkeypatch.setattr(holding_schedule, "run_due", run)
    assert run_adopted(service)[0]["status"] == "failed"
    assert calls == [(OTHER, "real")]
    assert read_adoption(service, STOCK) is None and read_adoption(service, STOCK, "paper") is None
    assert all(not item["active"] for item in journey(service, "paper")["items"])
    adopt(service, second)
    adopt(service, first, active=False, symbol=OTHER)
    assert run_adopted(service) == [dict(status="checked")]
    assert calls[-1] == (STOCK, "real")


def test_notice_only_for_relevant_book_and_new_disclosure(tmp_path, monkeypatch):
    service = ResearchService(tmp_path, executor=Model(), clock=lambda: NOW)
    add_watchlist(tmp_path, STOCK)
    adopt(service, ask(service))
    monkeypatch.setattr("roll.v3.holding_review._disclosures",
        lambda *args: dict(status="obtained", items=[{"title": "更正公告"}]))
    review(service, STOCK)
    assert "公告" in journey(service)["items"][0]["notice"]
    assert journey(service, "paper")["items"][0]["notice"] == ""
    assert read_reviews(service, STOCK, book_id="paper")["daily"] is None


def test_one_failed_check_does_not_block_other_books_or_dismiss_weekly_risk(tmp_path, monkeypatch):
    service = ResearchService(tmp_path, executor=Model(), clock=lambda: NOW)
    add_watchlist(tmp_path, STOCK)
    result = ask(service)
    adopt(service, result)
    adopt(service, result, book="paper")
    run_due = holding_schedule.run_due

    def check(service, symbol, *, book_id, guard):
        if book_id == "paper":
            raise RuntimeError("one unavailable source")
        return run_due(service, symbol, book_id=book_id, guard=guard)

    monkeypatch.setattr(holding_schedule, "run_due", check)
    monkeypatch.setattr("roll.v3.holding_review._disclosures",
        lambda *_: dict(status="obtained", items=[{"title": "合同更正"}]))
    checks = run_adopted(service)
    assert [(x["book_id"], x["status"]) for x in checks] == [("paper", "failed"), ("real", "checked")]
    assert read_reviews(service, STOCK)["weekly"]["research"]["result_id"] == result
    assert read_reviews(service, STOCK, book_id="paper")["weekly"] is None
    assert "公告" in journey(service)["items"][0]["notice"]
    assert journey(service, "paper")["items"][0]["notice"] == ""


def test_offline_placeholder_and_future_delivery_not_eligible(tmp_path):
    service = ResearchService(tmp_path, executor=Model(), clock=lambda: NOW)
    add_watchlist(tmp_path, STOCK)
    result = ask(service)
    early = ResearchService(tmp_path, clock=lambda: instant("2026-12-10T14:00:00+08:00"))
    assert not journey(early)["items"]
    with pytest.raises(AdoptionConflict):
        adopt(early, result)
    offline = ResearchService(tmp_path, clock=lambda: NOW)
    placeholder = ask(offline, OTHER)
    with pytest.raises(AdoptionConflict):
        adopt(offline, placeholder, symbol=OTHER)
    assert [x["symbol"] for x in journey(service)["items"]] == [STOCK]


@pytest.mark.parametrize("change", ["stop", "replace", "rejoin", "restart"])
def test_adoption_changed_during_refresh_cannot_write_or_consume_friday_slot(tmp_path, monkeypatch, change):
    from roll.v3 import holding_review
    service = ResearchService(tmp_path, executor=Model(), clock=lambda: NOW)
    add_watchlist(tmp_path, STOCK)
    old = ask(service)
    adopt(service, old)
    original = holding_review._disclosures

    def during_refresh(*args):
        if change == "replace":
            ask(service)
        elif change == "rejoin":
            remove_watchlist(tmp_path, STOCK)
            add_watchlist(tmp_path, STOCK)
            adopt(service, old)
        else:
            adopt(service, old, active=False)
            if change == "restart":
                adopt(service, old)  # Same clock, same result, new user action.
        return original(*args)

    monkeypatch.setattr(holding_review, "_disclosures", during_refresh)
    check, = run_adopted(service)
    assert check["status"] == "cancelled" and not check["runs"]
    assert read_reviews(service, STOCK) == dict(daily=None, weekly=None, rules=None)
    with service.database() as db:
        assert db.execute("SELECT COUNT(*) FROM holding_schedule_run").fetchone()[0] == 0
    monkeypatch.setattr(holding_review, "_disclosures", original)
    current = service.current(STOCK, "stock_initial", target_type="stock")["result_id"]
    adopt(service, current)
    retry, = run_adopted(service)
    assert [r["period"] for r in retry["runs"]] == ["daily", "weekly"]
    assert all(r["report"]["research"]["result_id"] == current for r in retry["runs"])


def test_stopping_after_daily_commit_prevents_friday_weekly_review(tmp_path, monkeypatch):
    from roll.v3 import holding_review
    service = ResearchService(tmp_path, executor=Model(), clock=lambda: NOW)
    add_watchlist(tmp_path, STOCK)
    result = ask(service)
    adopt(service, result)
    original = holding_review.review

    def stop_after_daily(*args, **kwargs):
        report = original(*args, **kwargs)
        if report["period"] == "daily":
            adopt(service, result, active=False)
        return report

    monkeypatch.setattr(holding_review, "review", stop_after_daily)
    check, = run_adopted(service)
    assert check["status"] == "cancelled" and [r["period"] for r in check["runs"]] == ["daily"]
    stored = read_reviews(service, STOCK)
    assert stored["daily"]["research"]["result_id"] == result and stored["weekly"] is None
