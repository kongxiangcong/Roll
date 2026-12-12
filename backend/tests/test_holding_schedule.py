from types import SimpleNamespace

import pytest

from roll.v3.cli import run
from roll.v3.holding_schedule import run_due
from roll.v3.storage import instant


STOCK = "600150.SH"


def test_cli_forwards_research_question_and_tracking_scope(tmp_path, monkeypatch):
    from roll.v3.research_pipeline import ResearchService

    def ask(self, symbol, question, *, track, purpose):
        return symbol, question, track, purpose, self.executor_name

    monkeypatch.setattr(ResearchService, "ask", ask)
    assert run(["research", "ask", STOCK, "--question", "利润", "--only-once", "--executor", "offline",
                "--purpose", "RECONSTRUCTED_RESEARCH"], data_dir=tmp_path) == (
                    STOCK, "利润", False, "RECONSTRUCTED_RESEARCH", "offline")


def test_cli_review_writes_one_daily_and_reuses_it_for_weekly(tmp_path, monkeypatch):
    monkeypatch.setenv("ROLL_ENV", "test")
    def call(*args):
        return run(["research", *args], data_dir=tmp_path, clock=lambda: instant("2026-12-11T16:10:00+08:00"))

    daily = call("review", STOCK, "--no-refresh")
    assert daily["period"] == "daily" and daily["status"] == "pending"
    weekly = call("review", STOCK, "--period", "weekly", "--no-refresh")
    assert weekly["days"][-1]["review_id"] == daily["review_id"]
    scheduled = call("schedule", STOCK, "--once")
    assert [r["period"] for r in scheduled["runs"]] == ["daily", "weekly"]
    assert call("schedule", STOCK, "--once")["runs"] == []


@pytest.mark.parametrize("confirmed_at,expected", [
    ("15:30", ["daily", "weekly"]),
    ("15:45", ["daily", "daily", "weekly"]),
    ("16:15", ["daily", "daily", "weekly", "daily", "weekly"]),
    ("17:00", ["daily", "daily", "weekly", "daily"]),
])
def test_final_quote_stops_retries_and_late_confirmation_amends_week(tmp_path, monkeypatch, confirmed_at, expected):
    calls = []
    def check(service, symbol, *, period, **options):
        calls.append(period)
        return dict(status="pending" if service.clock().strftime("%H:%M") < confirmed_at else "complete")

    monkeypatch.setattr("roll.v3.holding_review.review", check)
    for t in ["15:29", "15:30", "15:31", "15:45", "16:00", "16:15", "17:00"]:
        service = SimpleNamespace(data_dir=tmp_path, clock=lambda: instant("2026-12-11T" + t))
        run_due(service, STOCK)
        assert run_due(service, STOCK)["runs"] == []
    assert calls == expected


def test_calendar_holiday_weekend_and_missing_annual_calendar(tmp_path, monkeypatch):
    monkeypatch.setattr("roll.v3.holding_review.review", lambda *a, **kw: {"status": "closed"})
    def run_at(day):
        service = SimpleNamespace(data_dir=tmp_path, clock=lambda: instant(day + "T16:00"))
        return run_due(service, STOCK)
    assert [r["period"] for r in run_at("2026-10-02")["runs"]] == ["weekly"]
    assert run_at("2026-12-12")["runs"] == []
    assert run_at("2027-01-04")["status"] == "calendar_unavailable"


def test_same_pending_daily_receipt_does_not_notify_again(tmp_path, monkeypatch):
    monkeypatch.setattr("roll.v3.holding_review.review", lambda *a, **kw: {"status": "pending", "review_id": "r"})
    for minute, notify in [(30, True), (45, False)]:
        service = SimpleNamespace(data_dir=tmp_path, clock=lambda: instant(f"2026-12-10T15:{minute}"))
        assert run_due(service, STOCK)["runs"][0]["notify"] is notify
