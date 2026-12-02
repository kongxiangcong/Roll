from roll.v3.research_pipeline import ResearchService
from test_v3_research_pipeline import CUTOFF, index_observation, run_short


def test_frozen_financial_excerpt_has_row_boundaries_and_source_location(tmp_path):
    rows = ["| 产品 | 利润（万元） |", "| --- | ---: |"] + [f"| 精矿{i} | {i} |" for i in range(2000)]
    table = "\n".join(rows)
    material = dict(title="年度报告", source="交易所", document_id="2026-report", locator="报告",
                    received_at=CUTOFF, sections=[
                        dict(kind="paragraph", title="综述", locator="p.2", markdown="背景" * 8000),
                        dict(kind="segment", title="分产品利润", locator="p.72 表六", markdown=table)])
    source = {"observations": [index_observation()], "materials": [material]}
    report = run_short(ResearchService(tmp_path, provider=lambda _: source))
    frozen, = report["public_input"]["materials"]
    section, = frozen["sections"]
    assert section["locator"] == "p.72 表六" and section["title"] == "分产品利润"
    assert section["markdown"] == table[section["start"]:section["end"]]
    assert section["markdown"].splitlines()[:2] == rows[:2]
    assert section["markdown"].splitlines()[-1] in rows[2:]
    assert section["markdown"] in frozen["content"] and len(frozen["content"]) <= frozen["character_budget"]
    assert "精矿1999" not in frozen["content"]
    assert frozen["source"] == "交易所" and frozen["id"] in report["public_input"]["evidence_ids"]


def test_binary_and_catalog_only_disclosures_are_gaps_without_evidence_ids(tmp_path):
    docs = [dict(title="附件", source="交易所", document_id="attachment", locator="附件",
                 received_at=CUTOFF, excerpt="%PDF-1.7"),
            dict(title="目录", source="交易所", document_id="index", locator="目录",
                 received_at=CUTOFF, kind="directory", excerpt="经营讨论……12")]
    source = {"observations": [index_observation()], "materials": docs}
    report = run_short(ResearchService(tmp_path, provider=lambda _: source))
    assert not report["public_input"]["materials"]
    assert report["public_input"]["evidence_ids"] == [r["id"] for r in report["public_input"]["observations"]]
    assert {"附件", "目录"} <= {g["question"] for g in report["gaps"]}


def test_structured_segment_fields_freeze_units_column_names_and_values(tmp_path):
    material = dict(title="半年报", source="交易所", document_id="interim", locator="分部表", received_at=CUTOFF,
                    sections=[dict(kind="segment", title="主营分产品", locator="第 72 页 表三", unit="万元",
                                   columns=["产品", "本期毛利", "上期毛利"], rows=[["自产铜精矿", 125, 100]])])
    result = run_short(ResearchService(tmp_path, provider=lambda _: {
        "observations": [index_observation()], "materials": [material]}))
    section, = result["public_input"]["materials"][0]["sections"]
    assert "| 产品 | 本期毛利 | 上期毛利 |" in section["markdown"]
    assert "| 自产铜精矿 | 125 | 100 |" in section["markdown"]
    assert "万元" in result["public_input"]["materials"][0]["content"]


def test_reacquiring_identical_disclosure_keeps_first_receipt_and_waterline(tmp_path):
    doc = dict(title="季报", source="交易所", document_id="report", locator="表二", received_at="2026-11-19T15:00:00+08:00",
               period_date="2026-09-30", excerpt="收入同比增加。")
    source = {"observations": [index_observation()], "materials": [doc]}
    service = ResearchService(tmp_path, provider=lambda _: source)
    first = run_short(service)
    doc["received_at"] = CUTOFF
    second = run_short(service, question="有哪些更新？")
    assert second["public_input"]["snapshot"]["max_seq"] == first["public_input"]["snapshot"]["max_seq"]
    assert second["public_input"]["materials"] == first["public_input"]["materials"]
