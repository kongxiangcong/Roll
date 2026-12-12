"""Comparison of frozen input versions for one research scenario."""
from hashlib import sha256
import json


def digest(value):
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return sha256(encoded.encode()).hexdigest()


def _version(row):
    return (row["source"], row["locator"], row["unit"], row["basis_version"], row["disclosed_at"],
            row["available_at"], row.get("content_hash"), row.get("availability_assumption"),
            row.get("approved_window"), row["value"])


def _identity(row):
    key = row["series"], row["period_date"], row.get("symbol")
    if row["series"] == "industry_membership":
        value = row["value"]
        return (*key, value.get("classification"), value.get("level", 2),
                value.get("index_symbol"), value.get("effective_start"), value.get("effective_end"))
    return key


def input_fingerprint(metrics, rows, gaps, materials):
    versions = sorted(((_identity(r), _version(r)) for r in rows
                       if r["series"] != "market:breadth"), key=digest)
    breadth = metrics.get("breadth")
    if breadth:
        versions.extend((r["series"], r["period_date"], r["basis_version"], r["source"], r["unit"])
                        for r in rows if r["series"] == "market:breadth" and r["period_date"] == breadth["period_date"])
    if "etf_flow" in metrics:
        # Observation IDs locate the frozen rows. Their content and versions already appear above.
        metrics = {**metrics, "etf_flow": {k: v for k, v in metrics["etf_flow"].items() if k != "source_refs"}}
    if "memberships" in metrics:
        metrics = {**metrics, "memberships": sorted(metrics["memberships"], key=digest)}
    documents = [(m.get("document_id") or m.get("url"), m.get("original_sha256"), m["sha256"])
                 for m in materials]
    return digest([metrics, versions, sorted(gaps, key=digest), sorted(documents, key=digest)])


def compare(previous, rows, methods, materials):
    if not previous:
        return "baseline", []
    changes = [f"{key}: {previous[key]} → {value}" for key, value in methods.items() if previous[key] != value]
    if changes:
        return "method_upgrade_rerun", changes
    prior = {_identity(r): r for r in previous["public_input"]["observations"]}
    revisions = []
    additions = []
    for row in rows:
        key = _identity(row)
        before = prior.get(key)
        if before and _version(before) != _version(row):
            revisions.append(f"{key[0]} {key[1]} 修订 {before['value']} → {row['value']}，{row['source']} {row['locator']}")
        elif before is None:
            additions.append(f"{key[0]} 新增 {key[1]}，{row['source']} {row['locator']}")
    previous_materials = {}
    for m in previous["public_input"]["materials"]:
        previous_materials.setdefault(m.get("document_id") or m["url"], []).append(m)
    for material in materials:
        candidates = previous_materials.get(material.get("document_id") or material["url"], ())
        before = max(candidates, key=lambda m: (m["sha256"] == material["sha256"],
                     m["locator"] == material["locator"], m["source"] == material["source"]), default=None)
        reference = f"{material['source']}《{material['title']}》{material['locator']}"
        if before and before.get("original_sha256") and material.get("original_sha256") and (
                before["original_sha256"] != material["original_sha256"]):
            revisions.append(f"原件内容变动，待核更正关系 {reference}")
        elif before and before["source"] != material["source"]:
            additions.append(f"同一公告来源切换 {before['source']} → {reference}")
        elif before and before["locator"] != material["locator"]:
            additions.append(f"同一公告补充定位 {reference}")
        elif before and before["sha256"] != material["sha256"]:
            revisions.append(f"同一公告摘录更新 {reference}")
        elif before is None:
            if material.get("correction_of") in previous_materials:
                revisions.append(f"公告更正 {material['correction_of']} → {reference}")
            else:
                additions.append(f"新增材料 {reference}")
    return ("revised_rerun", revisions + additions) if revisions else ("partial_rerun", additions)
