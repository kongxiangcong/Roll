"""Local review of independently publishable dossier and trading plan changes."""
from hashlib import sha256
import json
import re

from roll.v3.market import utc_timestamp
from roll.v3.plan import preview_terms
from roll.v3.research import ResearchDossiers, _validated_draft
from roll.v3.research_proposal_fields import field_change, generate_fields
from roll.v3.storage import database, ensure_schema, json_text
from roll.v3.subjective_plans import SubjectivePlans
from roll.v3.watchlist import normalize_symbol


SCHEMA = """
CREATE TABLE IF NOT EXISTS research_proposal_review (
    book_id TEXT, symbol TEXT, result_id TEXT, part TEXT,
    saved TEXT, receipt TEXT,
    PRIMARY KEY(book_id,symbol,result_id,part)
)
"""
GROUPS = ("dossier", "subjective")


class ReviewConflict(ValueError):
    pass


def read_dossier_draft(data_dir, symbol, version=None, source_result_id=None):
    """Resolve a named research draft without importing another book's proposal into the editor."""
    with database(data_dir) as db:
        draft = ResearchDossiers(data_dir).draft(symbol, version, source_result_id=source_result_id, db=db)
        if draft is not None or version is None:
            return draft
        ensure_schema(db, SCHEMA)
        rows = db.execute("""SELECT result_id, saved FROM research_proposal_review
                             WHERE symbol=? AND part='dossier' AND json_extract(saved,'$.value.version')=?
                             AND (? IS NULL OR result_id=?) LIMIT 2""",
                          (symbol.upper(), version, source_result_id, source_result_id)).fetchall()
        if len(rows) != 1:
            return None
        row = rows[0]
        saved = json.loads(row["saved"])
        return {**saved["value"], "symbol": symbol.upper(), "source_result_id": row["result_id"],
                "previous_version": saved["previous_version"], "markdown": saved["markdown"],
                "review_status": "draft", "imported_at": saved.get("imported_at"),
                "effective_at": None, "published_at": None, "reviewer": None}


class ResearchProposal:
    def __init__(self, service, db, book_id, symbol, result_id, as_of):
        self.db = db
        self.data_dir = service.data_dir
        self.now = utc_timestamp(service.clock())
        self.cutoff = utc_timestamp(as_of) if as_of else self.now
        if self.cutoff > self.now:
            raise ValueError("预览截止时点不能晚于当前时间")
        self.symbol = normalize_symbol(symbol)
        self.book_id = book_id
        self.result_id = result_id
        self.key = book_id, self.symbol, result_id
        self.dossiers = ResearchDossiers(self.data_dir)
        self.plans = SubjectivePlans(self.data_dir)
        ensure_schema(db, SCHEMA)
        self.generated = self.generate()

    def generate(self):
        return generate_fields(self.data_dir, self.db, self.book_id, self.symbol, self.result_id, self.cutoff)

    def baseline(self, cutoff):
        dossier = self.dossiers.effective_version(self.symbol, cutoff, db=self.db)
        terms = self.plans.state(self.book_id, self.symbol, cutoff, db=self.db)["current"]
        return {"dossier": dossier and dossier["version"], "subjective": terms and terms["version"]}

    def _records(self):
        return {r["part"]: (json.loads(r["saved"]) if r["saved"] else None,
                            json.loads(r["receipt"]) if r["receipt"] else None)
                for r in self.db.execute("SELECT part,saved,receipt FROM research_proposal_review "
                                         "WHERE book_id=? AND symbol=? AND result_id=?", self.key)}

    def state(self):
        records = self._records()
        state = {**self.generated, "generated": {k: self.generated[k] for k in GROUPS},
                 "baseline": self.baseline(self.cutoff), "reviews": {}, "receipts": {}}
        for group in GROUPS:
            saved, receipt = records.get(group, (None, None))
            state["reviews"][group] = saved and saved["review"]
            state["receipts"][group] = receipt
            if saved:
                state[group] = saved["value"]
        if self.book_id == "real":
            saved, _ = records.get("dossier", (None, None))
            if saved or "dossier" not in records:
                legacy = self.dossiers.draft(self.symbol, saved["value"]["version"] if saved else None,
                                             source_result_id=self.result_id, db=self.db)
                if legacy and legacy["markdown"] != (saved or {}).get("markdown") and not self.dossiers.version(
                        self.symbol, legacy["version"], db=self.db):
                    state["dossier"] = {**self.generated["dossier"], **{k: v for k, v in legacy.items() if k not in
                        ("review_status", "reviewer", "published_at", "effective_at", "imported_at", "markdown")}}
                    state["dossier"]["body"] = re.sub(r"^---\r?\n.*?\r?\n---(?:\r?\n|$)", "",
                                                      legacy["markdown"], count=1, flags=re.S)
                    state["reviews"]["dossier"] = None
        return state

    def _markdown(self, value, previous):
        version = str(value.get("version") or "").strip()
        if not version:
            raise ValueError("请填写档案版本")
        metadata = {k: v for k, v in value.items() if k not in (
            "version", "body", "markdown", "review_status", "reviewer", "imported_at", "published_at", "effective_at")}
        metadata.update(source_result_id=self.result_id, previous_version=previous)
        metadata["evidence_refs"] = [e["id"] for e in metadata.get("evidence", [])]
        front_matter = json.dumps(metadata, ensure_ascii=False, separators=(",", ":"))
        return version, f"---\n{front_matter}\n---\n{value.get('body', '')}"

    def save(self, group, value, baseline):
        current = self.baseline(self.now)
        for part in GROUPS if group == "both" else (group,):
            if baseline[part] != current[part]:
                raise ReviewConflict("基线版本已变更，请查看最新差异后重新保存并确认")
            edit = value[part] if group == "both" else value
            saved = dict(value=edit, previous_version=current[part])
            if part == "dossier":
                version, markdown = self._markdown(edit, current[part])
                draft = self.dossiers.import_draft(self.symbol, markdown, version=version, db=self.db,
                                                   persist=self.book_id == "real")
                saved["imported_at"] = draft["imported_at"]
                saved["markdown"] = markdown
            saved["review"] = sha256(json_text([self.key, part, saved]).encode()).hexdigest()
            self.db.execute("INSERT INTO research_proposal_review VALUES (?,?,?,?,?,NULL) "
                            "ON CONFLICT(book_id,symbol,result_id,part) DO UPDATE SET saved=excluded.saved",
                            (*self.key, part, json_text(saved)))
        return self.state()

    def confirm(self, group, review, confirmed_by, baseline):
        saved, receipt = self._records().get(group, (None, None))
        if not saved and receipt and receipt["review"] == review and receipt["confirmed_by"] == confirmed_by.strip():
            return self.state()
        if not saved or saved["review"] != review:
            raise ReviewConflict("草稿已更改，请重新打开并核对后确认")
        prior = self.baseline(self.now)[group]
        if prior != baseline[group] or prior != saved["previous_version"]:
            raise ReviewConflict("基线版本已变更，请查看最新差异后重新保存并确认")
        edit = saved["value"]
        if group == "subjective":
            record = self.plans.confirm_proposal(self.db, self.book_id, self.symbol, now=self.now, terms=edit,
                                                 previous_version=prior, source_result_id=self.result_id,
                                                 confirmed_by=confirmed_by)
        else:
            version = edit["version"].strip()
            markdown = saved["markdown"]
            draft = None
            if self.book_id != "real":
                draft = self.dossiers.import_draft(self.symbol, markdown, version=version, db=self.db, persist=False)
            record = self.dossiers.publish(self.symbol, version, confirmed_by, reviewed_markdown=markdown, db=self.db,
                                           draft=draft)
        receipt = dict(book_id=self.book_id, symbol=self.symbol, source_result_id=self.result_id, group=group,
                       review=review, previous_version=prior, version=record["version"],
                       confirmed_by=confirmed_by.strip(), effective_at=record["effective_at"])
        self.db.execute("UPDATE research_proposal_review SET saved=NULL, receipt=? "
                        "WHERE book_id=? AND symbol=? AND result_id=? AND part=?", (json_text(receipt), *self.key, group))
        self.generated = self.generate()
        return self.state()

    def discard(self, group):
        records = self._records()
        for part in GROUPS if group == "both" else (group,):
            saved, _ = records.get(part, (None, None))
            if saved and part == "dossier" and self.book_id == "real":
                self.db.execute("DELETE FROM research_draft WHERE symbol=? AND version=? "
                                "AND json_extract(payload,'$.markdown')=?",
                                (self.symbol, saved["value"]["version"], saved["markdown"]))
            self.db.execute("UPDATE research_proposal_review SET saved=NULL "
                            "WHERE book_id=? AND symbol=? AND result_id=? AND part=?", (*self.key, part))
        return self.state()

    def compare_fields(self, dossier, subjective, *, regenerate=False):
        fields = {}
        for group, edit in (("dossier", dossier), ("subjective", subjective)):
            fields[group] = []
            for row in self.generated["fields"][group]:
                value = edit.get(row["name"])
                current, suggested = (value, row["suggested"]) if regenerate else (row["current"], value)
                fields[group].append({**row, "current": current, "suggested": suggested,
                                      "change": field_change(current, suggested)})
        return fields

    def preview(self, dossier, subjective):
        fields = self.compare_fields(dossier, subjective)
        refs = {"as_of": self.cutoff, "result_id": self.result_id}
        try:
            version, markdown = self._markdown(dossier, self.baseline(self.cutoff)["dossier"])
            draft = self.dossiers.import_draft(self.symbol, markdown, version=version, db=self.db, persist=False)
            doc = {**_validated_draft(draft, reviewer="试算"), "review_status": "published",
                   "effective_at": self.cutoff, "published_at": self.cutoff}
            proposed = None
            if any(v is not None and v != "" for v in subjective.values()):
                proposed = self.plans.complete(dict(terms=subjective, symbol=self.symbol, book_id=self.book_id,
                                                     source_result_id=self.result_id), self.cutoff)
                proposed.update(version="draft", confirmed_by=None, effective_at=self.cutoff)
        except (KeyError, ValueError) as exc:
            gaps = [str(exc)]
            doc = proposed = None
        else:
            gaps = []
        try:
            trial = preview_terms(self.data_dir, self.book_id, self.symbol, self.cutoff, proposed_subjective=proposed,
                                  proposed_dossier=doc, db=self.db)
        except (KeyError, ValueError) as exc:
            return dict(before=None, after=None, refs=refs, fields=fields, gaps=[*gaps, str(exc)])
        if gaps:
            trial["after"] = None
        return {**trial, "refs": {**refs, **{k: v for k, v in trial.items() if k not in ("before", "after")}},
                "fields": fields, "gaps": gaps}
