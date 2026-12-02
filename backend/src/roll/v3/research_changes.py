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


def input_fingerprint(metrics, rows, gaps, materials):
    versions = sorted(((r["series"], r["period_date"], _version(r)) for r in rows
                       if r["series"] != "market:breadth"), key=lambda v: v[:2])
    breadth = metrics.get("breadth")
    if breadth:
        versions.extend((r["series"], r["period_date"], r["basis_version"], r["source"], r["unit"])
                        for r in rows if r["series"] == "market:breadth" and r["period_date"] == breadth["period_date"])
    if "etf_flow" in metrics:
        # Observation IDs locate the frozen rows. Their content and versions already appear above.
        metrics = {**metrics, "etf_flow": {k: v for k, v in metrics["etf_flow"].items() if k != "source_refs"}}
    return digest([metrics, versions, sorted(gaps, key=digest), sorted(m["sha256"] for m in materials)])


def compare(previous, rows, methods, materials):
    if not previous:
        return "baseline", []
    changes = [f"{key}: {previous[key]} → {value}" for key, value in methods.items() if previous[key] != value]
    if changes:
        return "method_upgrade_rerun", changes
    prior = {(r["series"], r["period_date"]): r for r in previous["public_input"]["observations"]}
    revisions = []
    additions = []
    for row in rows:
        key = row["series"], row["period_date"]
        before = prior.get(key)
        if before and _version(before) != _version(row):
            revisions.append(f"{key[0]} {key[1]} 修订 {before['value']} → {row['value']}，{row['source']} {row['locator']}")
        elif before is None:
            additions.append(f"{key[0]} 新增 {key[1]}，{row['source']} {row['locator']}")
    previous_materials = {m.get("document_id") or m["url"]: m
                          for m in previous["public_input"]["materials"]}
    for material in materials:
        before = previous_materials.get(material.get("document_id") or material["url"])
        reference = f"{material['source']}《{material['title']}》{material['locator']}"
        if before and before["sha256"] != material["sha256"]:
            revisions.append(f"公告更正 {reference}，原文指纹 {before['sha256']} → {material['sha256']}")
        elif before is None:
            additions.append(f"新增材料 {reference}")
    return ("revised_rerun", revisions + additions) if revisions else ("partial_rerun", additions)
