from decimal import Decimal

from fastapi.testclient import TestClient

from roll.v3.overview import latest_visible_bar
from roll.v3.web import create_app


def test_benchmark_uses_latest_visible_session_revision_even_across_sources():
    cutoff = "2026-12-04T08:00:00+00:00"
    base = dict(series="daily_bar", reconstruction_only=False, received_at=cutoff, available_at=cutoff,
                available_evidence="published", withdrawn=False, quality="usable")
    rows = [{**base, "seq": 9, "source": "a", "payload": '{"close":200}'},
            {**base, "seq": 4, "source": "b", "payload": '{"close":100}'},
            {**base, "seq": 12, "received_at": "2026-12-05T08:00:00+00:00", "payload": '{"close":300}'}]
    assert latest_visible_bar(rows, cutoff)["close"] == 200
    assert latest_visible_bar([{**rows[0], "withdrawn": True}, *rows[1:]], cutoff) is None


def test_opening_balance_round_trip_and_invalid_lot_does_not_open_book(tmp_path):
    cutoff = "2026-12-04T18:00:00+08:00"
    body = dict(effective_at=cutoff, cash="1000", available_cash="900", cash_reserve="200",
                max_total_exposure="0.80", max_symbol_exposure="0.20", max_industry_exposure="0.40",
                lots=[dict(symbol="600362.SH", quantity=100, known_sellable=300)])
    with TestClient(create_app(tmp_path, clock=lambda: cutoff)) as client:
        path = "/api/account/real/baseline"
        assert client.post(path, json=body).status_code == 400
        assert not next(b for b in client.get("/api/books").json() if b["book_id"] == "real")["initialized"]
        body["lots"][0]["known_sellable"] = 100
        assert client.post(path, json=body).is_success
        assert client.post(path, json=body).is_success
        summary = client.get("/api/overview").json()["account_summary"]
        assert Decimal(summary["cash"]) == 1000
        assert Decimal(summary["risk_budget"]["cash_reserve"]) == 200
        assert summary["lots"][0]["quantity"] == 100
