import json

import pytest

from roll.v3.cli import run
from roll.v3.storage import database


def test_research_import_versions_and_future_receipt(tmp_path):
    path = tmp_path / "rows.json"

    def ingest(*rows):
        path.write_text(json.dumps(rows), encoding="utf-8")
        return run(["market", "import", str(path)], data_dir=tmp_path)

    row = dict(series="risk:gpr", source="fixture", period_date="2020-01-01",
               received_at="2020-01-02T00:00:00Z", available_at="2020-01-02T00:00:00Z",
               value=12.5, basis_version="v1", unit="points", locator="release")
    assert ingest(row)["appended"] == 1
    ledger = dict(series=row["series"], source=row["source"], symbol="CN", trade_date=row["period_date"],
                  received_at="2020-01-03T00:00:00Z", available_at="2020-01-03T00:00:00Z",
                  unit=row["unit"], source_ref="mirror", payload=dict(value=12.5, basis_version="v1"))
    assert ingest(ledger)["appended"] == 0
    revised = dict(row, value=13.5)
    with pytest.raises(ValueError, match="received_at"):
        ingest(revised, dict(row, received_at="2099-01-01T00:00:00Z"))
    assert ingest(revised) == {"appended": 1, "max_seq": 2}
    with database(tmp_path) as db:
        payload, parent = db.execute("SELECT payload,supersedes_seq FROM observation WHERE seq=2").fetchone()
    payload = json.loads(payload)
    assert parent == 1
    assert payload["scenario_value"] == 13.5
    assert payload["scenario_unit"] == "points"
    assert len(payload["content_hash"]) == len(payload["version_hash"]) == 64

def import_rows(data_dir, *rows):
    path = data_dir / "input.json"
    path.write_text(json.dumps(rows), encoding="utf-8")
    return run(["market", "import", str(path)], data_dir=data_dir)


def test_policy_import_reaches_horizon_metrics_and_preserves_withdrawal(tmp_path):
    from roll.v3.market import LIVE_RUN, read_snapshot
    from roll.v3.research_horizons import CN10Y, PE, calculate_long, calculate_mid
    from roll.v3.research_series import _public_rows, _selection

    day = "2020-01-02"
    at = day + "T09:00:00Z"
    statement = dict(measure="降费", target="企业", effective_at=day)
    common = dict(source="fixture", symbol="CN", received_at=at, available_at=at, unit="原文")
    plan = dict(common, series="policy:plan", period_date=day, locator="release",
                basis_version="v1", value=statement, disclosed_at=day)
    notice = dict(common, series="policy:notice", trade_date=day, source_ref="notice",
                  payload=dict(statement, disclosed_at=day))
    other = dict(notice, item_id="second", payload=dict(scenario_value=dict(statement, measure="减税"), disclosed_at=day))
    pe = dict(plan, series=PE, value=20, unit="倍")
    rate = dict(plan, series=CN10Y, value=2, unit="%")
    assert import_rows(tmp_path, plan, notice, other, pe, rate)["appended"] == 5
    names = {(key, "CN"): key for key in ("policy:plan", "policy:notice", PE, CN10Y)}
    scope = [dict(series=k, symbol=s, start=day, end=day) for k, s in names]

    def selected():
        snapshot = _selection(tmp_path, dict(as_of=at, requested_at=at, purpose=LIVE_RUN), scope)
        view = read_snapshot(tmp_path, snapshot, series=None)
        return _public_rows(view, names, None)[0]

    rows = selected()
    assert calculate_long(rows)["plans"] == [dict(statement, period_date=day, disclosed_at=day)]
    assert {r["measure"] for r in calculate_mid(rows)["policy"]} == {"降费", "减税"}
    assert import_rows(tmp_path, dict(other, withdrawn=True, payload={}))["appended"] == 1
    assert [r["measure"] for r in calculate_mid(selected())["policy"]] == ["降费"]


def test_policy_rejects_unreadable_rows_before_writing_batch(tmp_path):
    day = "2020-01-02"
    base = dict(series="policy:plan", source="fixture", symbol="CN", received_at=day+"T09:00:00Z",
                trade_date=day, source_ref="release")
    fields = dict(measure="降费", target="企业", effective_at=day)
    valid = dict(base, payload=dict(fields, disclosed_at=day))
    invalid = dict(base, payload=dict(value=fields, disclosed_at=day))
    with pytest.raises(ValueError, match="第 2 行 policy:plan.*measure, target, effective_at"):
        import_rows(tmp_path, valid, invalid)
    provider = dict(base, series="policy:notice", period_date=day, locator="notice", unit="原文",
                    basis_version="v1", value=dict(fields, effective_at=None))
    with pytest.raises(ValueError, match="第 2 行 policy:notice.*disclosed_at, effective_at"):
        import_rows(tmp_path, valid, provider)
    assert import_rows(tmp_path, valid) == {"appended": 1, "max_seq": 1}


def test_scalar_import_unit_fallback_and_input_diagnostics(tmp_path):
    row = dict(series="risk:gpr", symbol="CN", trade_date="2020-01-02", source="fixture",
               received_at="2020-01-02T09:00:00Z", source_ref="release",
               payload=dict(scenario_unit="points", basis_version="v1", value=10))
    assert import_rows(tmp_path, row)["appended"] == 1
    for invalid, field in [
        (["oops"], "JSON 对象"),
        ({}, "series"),
        (dict(row, payload=dict(value=10, basis_version="v1")), "unit"),
        (dict(row, period_date=row["trade_date"], unit="points", basis_version="v1"), "value"),
    ]:
        with pytest.raises(ValueError, match=f"第 2 行.*{field}"):
            import_rows(tmp_path, row, invalid)

def test_reimport_existing_chinabond_version(tmp_path):
    from roll.v3.market import append_observations

    # Persisted hashes from the 2006-03-01 delivery row, independent of today's writer.
    at = "2026-12-02T15:36:27.783930+00:00"
    payload = dict(scenario_value=0.028999999999999998, scenario_unit="小数",
                   basis_version="中债国债到期收益率曲线 10年（源单位 %）", disclosed_at=None,
                   approved_window=None, queried_history_start="1990-01-01",
                   content_hash="32d1417aa8f6048554d9cf89820b60a7acacc3ca92fbd27d1caff77f2c4484f0",
                   version_hash="8c1ecaee3621f6c8bd4cc40e78c7a1a77cd3a5560616de23bdd23aa9c6a9328f")
    row = dict(series="macro:cn10y", symbol="CN", trade_date="2006-03-01", source="中债收益率曲线",
               source_ref="historyQuery", received_at=at, available_at=at, unit="小数", payload=payload)
    assert append_observations(tmp_path, [row])["appended"] == 1
    assert import_rows(tmp_path, row) == {"appended": 0, "max_seq": 1}
