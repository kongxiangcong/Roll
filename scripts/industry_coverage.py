"""Audit a Roll industry API response, or replay the committed acceptance fixture."""
import argparse
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

# Independent SW2021 L1 oracle, publisher current/ capture cited in the fixture.
# Used for diagnostics only. Production discovery must read the publisher catalog.
EXPECTED = {
    code + ".SI" for code in """
    801010 801030 801040 801050 801080 801110 801120 801130 801140 801150
    801160 801170 801180 801200 801210 801230 801710 801720 801730 801740
    801750 801760 801770 801780 801790 801880 801890 801950 801960 801970 801980
    """.split()
}
CLASSIFICATION = "申万行业分类（2021版）"


def fixture_report():
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "backend/src"))
    from roll.v3.industry import build_industry_report
    from roll.v3.market import append_observations

    path = root / "backend/tests/fixtures/market_industry_2026_11_26.json"
    with TemporaryDirectory() as data_dir:
        append_observations(data_dir, json.loads(path.read_text(encoding="utf-8")))
        return build_industry_report(data_dir, trade_date="2026-11-26", as_of="2026-11-27T18:00:00+08:00")


def diagnose(report, target_day=None):
    day = report["trade_date"]
    groups = [g for g in report["groups"] if g["classification"] == CLASSIFICATION]
    rows = {}
    duplicates = set()
    unexpected = set()
    for group in groups:
        for row in group["rows"]:
            code = row["symbol"]
            if code in rows:
                duplicates.add(code)
            if code not in EXPECTED or row["level"] != 1:
                unexpected.add(code)
            else:
                rows[code] = row
    priced, comparable = set(), set()
    history, members, missing_fields = {}, {}, {}
    benchmark = report["benchmark"]
    base = benchmark["bar"] or {}
    base_ready = (benchmark["symbol"] == "000300.SH" and day is not None
                  and base.get("trade_date") == day and base.get("change_pct") is not None)
    for code, row in rows.items():
        bar = row["bar"] or {}
        absent = [key for key in ("open", "high", "low", "close", "volume", "amount") if bar.get(key) is None]
        if absent:
            missing_fields[code] = absent
        if day and bar.get("trade_date") == day and bar.get("close") is not None:
            priced.add(code)
            if base_ready and row["relative_percentage_points"] is not None:
                comparable.add(code)
        history[code] = len({p["trade_date"] for p in row["trend"] if p["relative_percentage_points"] is not None})
        members[code] = len(row["members"])
    declared = [g["coverage"] for g in groups]
    counts = dict(expected=len(EXPECTED), classified=len(rows), priced=len(priced), comparable=len(comparable))
    complete = (comparable == EXPECTED and not (duplicates or unexpected) and declared == [counts]
                and (target_day is None or day == target_day))
    return dict(trade_date=day, requested_date=target_day, classification=CLASSIFICATION, counts=counts, reported=declared,
                missing_identity=sorted(EXPECTED - rows.keys()), missing_close=sorted(rows.keys() - priced),
                priced_without_comparison=sorted(priced - comparable), unexpected=sorted(unexpected),
                duplicates=sorted(duplicates), benchmark_comparable=base_ready,
                missing_bar_fields=missing_fields, comparable_trend_sessions=history,
                visible_member_counts=members, daily_complete=complete)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=argparse.FileType("r", encoding="utf-8"),
                        help="GET /api/market/industry JSON, or - for stdin (stdlib only)")
    parser.add_argument("--trade-date", help="require the response to match this YYYY-MM-DD")
    args = parser.parse_args()
    report = json.load(args.report) if args.report else fixture_report()
    result = diagnose(report, args.trade_date)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["daily_complete"] else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, TypeError, AttributeError, ImportError) as error:
        print(f"诊断输入或运行环境错误: {error}", file=sys.stderr)
        sys.exit(2)
