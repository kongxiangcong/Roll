"""Select positioned, readable blocks of a disclosure before it reaches a model."""
import re

from roll.v3.market import utc_timestamp
from roll.v3.research_changes import digest
from roll.v3.research_availability import version_hash
from roll.v3.research_tasks import freeze_material
from roll.v3.storage import instant

CHARACTER_BUDGET = 6000
_PRIORITY = {"financial": 0, "segment": 0, "operations": 1, "table": 1}


def _fit(markdown, limit):
    """Keep complete paragraphs, or the header and complete rows of a Markdown table."""
    if len(markdown) <= limit:
        return markdown
    chunks = re.split(r"(?<=\n)\n", markdown)
    selected = []
    used = 0
    for chunk in chunks:
        sep = "\n" if selected else ""
        if used + len(sep) + len(chunk) <= limit:
            selected.append(sep + chunk)
            used += len(sep) + len(chunk)
            continue
        if chunk.lstrip().startswith("|"):
            lines = chunk.splitlines(keepends=True)
            table = []
            size = used + len(sep)
            for line in lines:
                if size + len(line) > limit:
                    break
                table.append(line)
                size += len(line)
            if len(table) >= 3:
                selected.append(sep + "".join(table))
        break
    return "".join(selected).rstrip()


def _markdown(section):
    if "columns" not in section:
        return section.get("markdown")
    columns = section["columns"]
    def line(cells):
        escaped = (str(value).replace("|", r"\|").replace("\n", "<br>") for value in cells)
        return "| " + " | ".join(escaped) + " |"
    return "\n".join([line(columns), line(["---"] * len(columns)), *(line(row) for row in section["rows"])])


def freeze_disclosure(item, cutoff, *, character_budget=CHARACTER_BUDGET):
    if item.get("kind") in ("directory", "catalog") or item.get("metadata_only"):
        return None
    sections = item.get("sections")
    if sections is None:
        sections = [dict(kind="excerpt", title=item["title"], locator=item["locator"], markdown=item.get("excerpt"))]
    selected, blocks = [], []
    remaining = character_budget
    for section in sorted(sections, key=lambda s: _PRIORITY.get(s["kind"], 2)):
        text = _markdown(section)
        if (section["kind"] in ("directory", "catalog") or not isinstance(text, str) or not text.strip()
                or re.fullmatch(r"https?://\S+", text.strip()) or text.lstrip().startswith("%PDF-") or "\x00" in text):
            continue
        header = f"### {section['title']} · {section['locator']}\n\n" if item.get("sections") else ""
        if section.get("unit"):
            header += f"单位：{section['unit']}\n\n"
        excerpt = _fit(text, remaining - len(header))
        if excerpt:
            blocks.append(header + excerpt)
            selected.append(dict(kind=section["kind"], title=section["title"], locator=section["locator"],
                                 start=0, end=len(excerpt), markdown=excerpt))
            remaining -= len(blocks[-1]) + 2
    if not blocks:
        return None
    frozen = freeze_material({**item, "excerpt": "\n\n".join(blocks)}, utc_timestamp(cutoff))
    metadata = {key: item[key] for key in ("original_sha256", "extraction_version", "correction_of") if key in item}
    return {**frozen, **metadata, "sections": selected, "character_budget": character_budget}


def material_records(request, response):
    namespace = "stock" if request["target_type"] == "stock" else request["scenario_id"]
    series = "research_material:" + namespace
    records, unreadable = [], []
    readable_ids = set()
    for item in response.get("materials", []):
        target = item.get("target_id") or item.get("symbol")
        if target and target != request["target_id"]:
            continue
        if request["target_type"] == "market" and item.get("scenario_id", namespace) != namespace:
            continue
        received = item["received_at"]
        if instant(received) > instant(request["requested_at"]):
            continue
        material = freeze_disclosure(item, request["requested_at"])
        if not material:
            unreadable.append((item.get("document_id"), dict(series=series, reason="source_unconnected",
                               question=item.get("title", "公开材料"), blocking=False,
                               required_evidence="需要带出处及定位的可读公开材料正文")))
            continue
        if item.get("document_id"):
            readable_ids.add(item["document_id"])
        dates = {key: item.get(key) for key in ("period_date", "disclosed_at", "approved_window")}
        identity = [material["sha256"], material["locator"], material["title"]]
        for field in ("original_sha256", "extraction_version", "correction_of"):
            if field in material:
                identity.append((field, material[field]))
        content_hash = digest(identity)
        version = version_hash(content_hash, item)
        records.append(dict(series=series, symbol=request["target_id"], semantic_hash=version,
                            reconstruction_only=item.get("reconstruction_only", False),
                            trade_date=item.get("period_date", str(instant(received).date())),
                            source=material["source"], source_ref=material["locator"],
                            item_id=material.get("document_id") or material["url"], unit="Markdown",
                            available_at=item.get("available_at", received), received_at=received,
                            assumed_available_at=item.get("assumed_available_at"),
                            availability_assumption=item.get("availability_assumption"),
                            available_evidence=item.get("available_evidence"), payload={**material, **dates, "content_hash": content_hash, "version_hash": version}))
    return series, records, [gap for doc_id, gap in unreadable if doc_id not in readable_ids]
