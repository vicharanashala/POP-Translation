"""Stage 5: the migration -- plan, dry-run, apply, verify.

NOTHING HERE HAS RUN AGAINST REAL DATA. It is tested against an in-memory
database only (tests/). See docs/corpus_sync_runbook.md before using it.

    plan     reads a finished comparison (compare.py) and writes the list of
             changes it allows: plans/<plan_id>/plan.json, items.jsonl,
             excluded.jsonl. Local files only.
    dry-run  (`apply` without --execute) reads the TARGET database through a
             read-only login and says, item by item, what apply would create
             and what it would reuse. Writes nothing to any database.
    apply    (`apply --execute`) carries the plan out, through a write login
             of its own, re-checking every item against the database as it is
             at that moment. Production needs explicit confirmation.
    verify   reads the target again (read-only) and checks every applied item.

WHAT A PLAN MAY DO. Only what the comparison decided with certainty, and only
the cases that need no decision still open (docs/corpus_sync_runbook.md,
"Decisions"):

    create_document                  A: bytes POP does not have. One new unique
                                     document (next free ANNAM id) and one
                                     placement for this file.
    add_placement_to_new_document    D copy_of_new_document_new_folder: another
                                     copy of an A, in another folder. One more
                                     placement on the document its A creates.
    add_placement                    B: POP has the bytes (sha256, own or
                                     merged) but not filed here, and does not
                                     record this file. One placement on the
                                     existing document.

Everything else is EXCLUDED and listed in excluded.jsonl with why: E (manual
review) and F (failed) always; C (already catalogued) because there is nothing
to do; and, until decided, B moved files (`file_moved_since_catalogued`) and
the same-folder copies (D copy_of_existing_placement,
copy_of_new_document_same_folder).

NEVER: deletes, replaces or overwrites a record; creates a state, crop or
organisation; uploads, moves or changes a file in WorkDrive. A new document and
placement reference the corpus file where it is, by its Zoho file id -- as the
September load did (migrate_from_corpus.py) -- so no bytes are copied.

HOW. The application's own helpers make every record: models.new_unique_document,
models.new_document, models.link_placement, models.new_copy_link, models.sha_match,
display_id.free_display_ids / free_row_ids. Writes go through GuardedDatabase,
which allows exactly two inserts (a document, a placement) and the three
updates link_placement makes, and refuses everything else.

IDEMPOTENT AND RESUMABLE. Every item is re-checked live before it is written:
a document is found by sha256 before one is created, a placement by
(document, state, folder) before one is inserted, and a placement this file
already made but did not finish linking is completed. So running the same
plan again -- after a crash, an interruption, or a full success -- creates
nothing twice. Each run appends to its own journal.jsonl: one line per item,
with what happened and the ids involved.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from pymongo.errors import DuplicateKeyError

from dashboard.corpus_sync.catalogue import Catalogue, CatalogueError
from dashboard.corpus_sync.crawl import _write_json_atomic, _write_jsonl_atomic
from dashboard.corpus_sync.fetch import CORPUS_SYNC_ROOT
from dashboard.corpus_sync.report import _read_jsonl
from dashboard.display_id import format_display_id, format_row_id, free_display_ids, free_row_ids
from dashboard.models import (
    COLL_DOCUMENTS,
    COLL_STATES,
    COLL_UNIQUE_DOCUMENTS,
    link_placement,
    new_copy_link,
    new_document,
    new_unique_document,
    normalize_format,
    sha_match,
)

DEFAULT_PLAN_ROOT = CORPUS_SYNC_ROOT / "plans"

CREATE_DOCUMENT = "create_document"
ADD_TO_NEW_DOCUMENT = "add_placement_to_new_document"
ADD_PLACEMENT = "add_placement"
# Documents first: a copy's placement needs the document its A creates.
OP_ORDER = {CREATE_DOCUMENT: 0, ADD_TO_NEW_DOCUMENT: 1, ADD_PLACEMENT: 2}

# Why a comparison row is not in the plan.
PENDING_DECISION = {
    ("B", "file_moved_since_catalogued"): "decision_moved_files",
    ("D", "copy_of_existing_placement"): "decision_same_folder_copies",
    ("D", "copy_of_new_document_same_folder"): "decision_same_folder_copies",
}

# A placement's folder field, by the comparison's folder kind.
FOLDER_FIELD = {"crop": "crop_id", "organization": "organization_id"}
# The crops a placement may reference (dashboard/vocabulary._CROP_VISIBLE).
_CROP_VISIBLE_TYPES = ("crop", None)

# The indexes that make concurrent writes safe (dashboard/db._INDEXES). apply
# refuses to write without them: they are what turns a racing duplicate into
# an error instead of a second record.
REQUIRED_INDEXES = {COLL_UNIQUE_DOCUMENTS: ("uq_display_id", "uq_sha256"), COLL_DOCUMENTS: ("uq_row_id",)}


class MigrationError(Exception):
    """A plan cannot be made, or a run cannot start, safely."""


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _oid(value):
    """A stored id as the database holds it: an ObjectId when it is one."""
    from bson import ObjectId
    from bson.errors import InvalidId

    if value is None or isinstance(value, ObjectId):
        return value
    try:
        return ObjectId(str(value))
    except (InvalidId, TypeError):
        return value


def _shareable_link(file_id: str) -> str:
    # The same form as migrate_from_corpus and zoho_layout.shareable_link.
    return f"https://workdrive.zoho.in/file/{file_id}"


# -- the guarded database ------------------------------------------------------------------


class WriteRefused(AssertionError):
    """A write this package must never make."""


class GuardedCollection:
    def __init__(self, guard: "GuardedDatabase", name: str):
        self._g, self._name, self._c = guard, name, guard._db[name]

    # Reads.
    def find(self, *args, **kwargs):
        return self._c.find(*args, **kwargs)

    def find_one(self, *args, **kwargs):
        return self._c.find_one(*args, **kwargs)

    def index_information(self):
        return self._c.index_information()

    # The only writes there are.
    def insert_one(self, document):
        self._g._check_write(self._name, "insert_one")
        if self._name not in (COLL_UNIQUE_DOCUMENTS, COLL_DOCUMENTS):
            raise WriteRefused(f"insert into {self._name} refused: only documents and placements are created")
        result = self._c.insert_one(document)
        self._g.writes.append(("insert_one", self._name, result.inserted_id))
        return result

    def update_one(self, filter, update, **kwargs):
        """Only the three updates models.link_placement makes, on a unique
        document: pull THIS run's placement's copy entry (a no-op on a new
        row), add the placement to main_row_ids, push a copy entry for a file
        not yet listed. Nothing else is ever set, so no field is overwritten."""
        self._g._check_write(self._name, "update_one")
        ops = set(update)
        ok = self._name == COLL_UNIQUE_DOCUMENTS and not kwargs and set(filter) <= {"_id", "duplicate_links.zoho_file_id"}
        if ok and ops == {"$pull"}:
            pulled = update["$pull"]
            ok = set(pulled) == {"duplicate_links"} and set(pulled["duplicate_links"]) == {"row_id"} \
                and pulled["duplicate_links"]["row_id"] in self._g.linkable_rows
        elif ok and ops == {"$addToSet", "$set"}:
            ok = set(update["$addToSet"]) == {"main_row_ids"} and set(update["$set"]) == {"updated_at"}
        elif ok and ops == {"$push"}:
            ok = set(update["$push"]) == {"duplicate_links"} and "duplicate_links.zoho_file_id" in filter \
                and update["$push"]["duplicate_links"].get("row_id") in self._g.linkable_rows
        else:
            ok = False
        if not ok:
            raise WriteRefused(f"update of {self._name} refused: {json.dumps(update, default=str)[:300]}")
        result = self._c.update_one(filter, update)
        self._g.writes.append(("update_one", self._name, filter.get("_id")))
        return result

    def __getattr__(self, attr):
        raise WriteRefused(f"{self._name}.{attr} is not available to the corpus sync")


class GuardedDatabase:
    """The target database as this module may use it. mode "read": finds only.
    mode "migrate": also the inserts and link updates above. Delete, replace,
    drop, bulk and many-document writes do not exist here at all."""

    def __init__(self, db, *, mode: str):
        if mode not in ("read", "migrate"):
            raise ValueError(mode)
        self._db, self.mode, self.name = db, mode, getattr(db, "name", None)
        self.writes: list[tuple] = []
        # Placements whose copy entry this run may write: ones it created, or
        # ones this file made in an earlier run that did not finish linking.
        self.linkable_rows: set[int] = set()

    def _check_write(self, name: str, op: str) -> None:
        if self.mode != "migrate":
            raise WriteRefused(f"{op} on {name} refused: read-only (dry-run / verify)")

    def __getitem__(self, name: str) -> GuardedCollection:
        return GuardedCollection(self, name)

    def __getattr__(self, attr):
        raise WriteRefused(f"database.{attr} is not available to the corpus sync")


# -- plan ----------------------------------------------------------------------------------


def new_plan_id() -> str:
    return "plan-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def plan_hash(plan_dir: Path) -> str:
    """The first 16 hex digits of items.jsonl's sha256: what --plan-hash must
    repeat, so the plan executed is the plan that was reviewed."""
    return hashlib.sha256((Path(plan_dir) / "items.jsonl").read_bytes()).hexdigest()[:16]


def build_plan(report_dir: Path, plan_dir: Path, *, fetch_root: Path) -> dict:
    """The plan for one comparison report. Refuses a comparison made without a
    complete fetch: without every file's bytes, "new" is not known."""
    report_dir, plan_dir = Path(report_dir), Path(plan_dir)
    summary_path, rows_path = report_dir / "comparison.json", report_dir / "comparison.jsonl"
    if not summary_path.exists() or not rows_path.exists():
        raise MigrationError(f"{report_dir} is not a comparison report (no comparison.json / comparison.jsonl) "
                             "-- run compare first")
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    if not (summary.get("crawl") or {}).get("complete"):
        raise MigrationError("the comparison's crawl is not complete")
    fetch = summary.get("fetch")
    if not fetch or not fetch.get("complete"):
        raise MigrationError("the comparison was made without a complete fetch (--fetch-id): files without a "
                             "sha256 cannot be told new from known. Fetch, compare again, then plan.")
    if plan_dir.exists() and any(plan_dir.iterdir()):
        raise MigrationError(f"{plan_dir} already exists -- a plan is never rewritten; use another --plan-id")
    fetched = {r["file_id"]: r for r in _read_jsonl(Path(fetch_root) / fetch["fetch_id"] / "fetched.jsonl")}

    items, excluded = [], []
    for r in _read_jsonl(rows_path):
        cat, reason = r.get("category"), r.get("reason")
        op = None
        if cat == "A":
            op = CREATE_DOCUMENT
        elif cat == "D" and reason == "copy_of_new_document_new_folder":
            op = ADD_TO_NEW_DOCUMENT
        elif cat == "B" and not reason:
            op = ADD_PLACEMENT
        if op is None or r.get("held_reason"):
            why = PENDING_DECISION.get((cat, reason)) or {
                "A": "unexpected", "B": "unexpected", "C": "already_catalogued", "D": "unexpected",
                "E": "manual_review", "F": "failed"}.get(cat, "unexpected")
            if r.get("held_reason"):
                why = "manual_review"  # a held file is never A, B or a new-folder D; belt and braces
            excluded.append({"file_id": r["file_id"], "category": cat, "reason": reason, "excluded_because": why,
                             "folder_path": r.get("folder_path"), "name": r.get("name")})
            continue
        if not (r.get("sha256") and r.get("state_id") and r.get("folder_id") and r.get("folder_kind") in FOLDER_FIELD):
            excluded.append({"file_id": r["file_id"], "category": cat, "reason": reason,
                             "excluded_because": "incomplete_row", "folder_path": r.get("folder_path"),
                             "name": r.get("name")})
            continue
        f = fetched.get(r["file_id"]) or {}
        items.append({
            "item_id": r["file_id"], "op": op, "file_id": r["file_id"], "sha256": r["sha256"],
            "name": r.get("name"), "extension": r.get("extension"), "num_pages": f.get("page_count"),
            "folder_path": r.get("folder_path"),
            "state_raw": r.get("top_level_folder") or "", "crop_raw": r.get("second_level_folder") or "",
            "state_id": r["state_id"], "state_name": r.get("state_name"),
            "folder_kind": r["folder_kind"], "folder_id": r["folder_id"], "folder_name": r.get("folder_name"),
            "document_id": r.get("document_id") if op == ADD_PLACEMENT else None,
            "display_id": r.get("display_id") if op == ADD_PLACEMENT else None,
            "new_document_representative": r.get("new_document_representative") if op == ADD_TO_NEW_DOCUMENT
            else None,
        })
    items.sort(key=lambda i: (OP_ORDER[i["op"]], i["item_id"]))
    plan_dir.mkdir(parents=True, exist_ok=True)
    _write_jsonl_atomic(plan_dir / "items.jsonl", items)
    _write_jsonl_atomic(plan_dir / "excluded.jsonl", excluded)
    plan = {
        "plan_id": plan_dir.name, "created_at": utcnow_iso(), "plan_hash": plan_hash(plan_dir),
        "report": str(report_dir), "crawl_id": summary["crawl"].get("crawl_id"), "fetch_id": fetch["fetch_id"],
        "catalogue": summary.get("catalogue"),
        "items": dict(Counter(i["op"] for i in items)), "items_total": len(items),
        "excluded": dict(Counter(e["excluded_because"] for e in excluded)), "excluded_total": len(excluded),
        "files_in_comparison": len(items) + len(excluded),
    }
    _write_json_atomic(plan_dir / "plan.json", plan)
    return plan


def load_plan(plan_dir: Path) -> tuple[dict, list[dict]]:
    plan_dir = Path(plan_dir)
    if not (plan_dir / "plan.json").exists():
        raise MigrationError(f"no plan at {plan_dir}")
    plan = json.loads((plan_dir / "plan.json").read_text(encoding="utf-8"))
    if plan_hash(plan_dir) != plan.get("plan_hash"):
        raise MigrationError(f"plan {plan.get('plan_id')} was changed after it was made (items.jsonl no longer "
                             "matches its plan_hash) -- make a new plan")
    return plan, _read_jsonl(plan_dir / "items.jsonl")


# -- the safety checks before writing ------------------------------------------------------


def check_production_confirmation(plan: dict, db_name: str, *, confirm_database: str | None = None,
                                  confirm_plan_hash: str | None = None, backup_ref: str | None = None) -> None:
    """Production writes need all three: the database named back, the plan's
    hash (shown by the dry-run), and a reference to the backup taken first."""
    problems = []
    if confirm_database != db_name:
        problems.append(f"--confirm-production must name the target database ({db_name})")
    if confirm_plan_hash != plan.get("plan_hash"):
        problems.append("--plan-hash must be the plan's hash, as the dry-run printed it")
    if not (backup_ref or "").strip():
        problems.append("--backup-ref must name the backup (snapshot id or archive) taken just before this run")
    if problems:
        raise MigrationError("refusing to write to production: " + "; ".join(problems))


def check_indexes(db: GuardedDatabase) -> None:
    missing = []
    for coll, names in REQUIRED_INDEXES.items():
        have = set(db[coll].index_information())
        missing += [f"{coll}.{n}" for n in names if n not in have]
    if missing:
        raise MigrationError(f"refusing to write: the target lacks the unique indexes {', '.join(missing)} that "
                             "make repeated and concurrent writes safe (dashboard/db.init_db creates them)")


# -- apply ---------------------------------------------------------------------------------


@dataclass
class _Run:
    db: GuardedDatabase
    masters: dict
    execute: bool
    display_pool: list[int] = field(default_factory=list)
    row_pool: list[int] = field(default_factory=list)
    # sha256 -> item id, for documents this DRY-RUN would create.
    would_create: dict[str, str] = field(default_factory=dict)


def _next(run: _Run, pool: str, count_left: int) -> int:
    values = getattr(run, pool)
    if not values:
        refill = free_display_ids if pool == "display_pool" else free_row_ids
        values.extend(refill(run.db, max(1, count_left)))
    return values.pop(0)


def _master_entry(run: _Run, kind: str, entry_id) -> dict | None:
    coll = run.db[COLL_STATES] if kind == "state" else run.masters[kind]
    entry = coll.find_one({"_id": _oid(entry_id)})
    if entry is not None and kind == "crop" and entry.get("type") not in _CROP_VISIBLE_TYPES:
        return None
    return entry


def _create_document(run: _Run, item: dict, left: int) -> tuple[dict, str]:
    """(document, "created" | "reused"). The sha256 index is the arbiter: a
    document that appears between the find and the insert is joined."""
    for _attempt in range(6):
        existing = run.db[COLL_UNIQUE_DOCUMENTS].find_one(sha_match(item["sha256"]))
        if existing is not None:
            return existing, "reused"
        doc = new_unique_document(
            display_id=_next(run, "display_pool", left), sha256=item["sha256"],
            num_pages=item.get("num_pages"), format_original=normalize_format(item.get("extension")) or "pdf",
            shareable_name=item.get("name"), shareable_link=_shareable_link(item["file_id"]),
            representative_file_id=item["file_id"])
        try:
            doc["_id"] = run.db[COLL_UNIQUE_DOCUMENTS].insert_one(doc).inserted_id
            return doc, "created"
        except DuplicateKeyError as e:
            if "display_id" in ((e.details or {}).get("keyPattern") or {}):
                run.display_pool.clear()  # another writer took it: draw again
            # A sha256 duplicate: the loop finds it and joins it.
    raise MigrationError(f"could not create a document for {item['file_id']} after 6 attempts")


def _insert_placement(run: _Run, row: dict, left: int) -> dict:
    for _attempt in range(6):
        row["row_id"] = _next(run, "row_pool", left)
        try:
            row["_id"] = run.db[COLL_DOCUMENTS].insert_one(row).inserted_id
            return row
        except DuplicateKeyError as e:
            if "row_id" not in ((e.details or {}).get("keyPattern") or {}):
                raise
            row.pop("_id", None)
            run.row_pool.clear()
    raise MigrationError(f"could not allocate a row id for {row.get('source_key')} after 6 attempts")


def _link(run: _Run, doc: dict, row: dict, item: dict) -> None:
    run.db.linkable_rows.add(row["row_id"])
    link_placement(run.db, doc["_id"], row_obj_id=row["_id"], row_id=row["row_id"],
                   copy_link=new_copy_link(zoho_file_id=item["file_id"], shareable_link=_shareable_link(item["file_id"]),
                                           shareable_name=item.get("name")))


def _linked(doc: dict, row: dict, file_id: str) -> bool:
    return row["_id"] in (doc.get("main_row_ids") or []) and \
        any(c.get("zoho_file_id") == file_id for c in doc.get("duplicate_links") or [])


def apply_item(run: _Run, item: dict, left: int) -> dict:
    """One item, against the database as it is now. Returns its journal entry."""
    out = {"item_id": item["item_id"], "op": item["op"], "file_id": item["file_id"], "sha256": item["sha256"],
           "state_id": item["state_id"], "folder_kind": item["folder_kind"], "folder_id": item["folder_id"]}

    def end(outcome, **extra):
        out.update(outcome=outcome, at=utcnow_iso(), **extra)
        return out

    # -- the masters are referenced, never created --
    if _master_entry(run, "state", item["state_id"]) is None:
        return end("failed", error=f"state {item['state_id']} is not in pop_states")
    if _master_entry(run, item["folder_kind"], item["folder_id"]) is None:
        return end("failed", error=f"{item['folder_kind']} {item['folder_id']} is not in its master")
    folder_field = FOLDER_FIELD[item["folder_kind"]]
    state_oid, folder_oid = _oid(item["state_id"]), _oid(item["folder_id"])
    docs = run.db[COLL_UNIQUE_DOCUMENTS]

    # -- the document --
    doc, doc_outcome = None, None
    if item["op"] == CREATE_DOCUMENT:
        doc = docs.find_one(sha_match(item["sha256"]))
        if doc is not None:
            doc_outcome = "reused"
        elif not run.execute:
            doc_outcome = "would_create"
            run.would_create[item["sha256"]] = item["item_id"]
    elif item["op"] == ADD_TO_NEW_DOCUMENT:
        doc = docs.find_one(sha_match(item["sha256"]))
        if doc is None:
            if not run.execute and item["sha256"] in run.would_create:
                doc_outcome = "would_use_new"
            else:
                return end("blocked", error=f"its document (from {item.get('new_document_representative')}) does "
                                            "not exist yet: that item failed or has not run. Re-run the plan.")
        else:
            doc_outcome = "reused"
    else:
        doc = docs.find_one({"_id": _oid(item["document_id"])})
        if doc is None:
            return end("failed", error=f"document {item['document_id']} no longer exists")
        if item["sha256"] != doc.get("sha256") and item["sha256"] not in (doc.get("merged_sha256s") or []):
            return end("failed", error=f"document {item['document_id']} no longer holds these bytes")
        doc_outcome = "reused"

    # -- the placement --
    existing = None
    if doc is not None:
        existing = run.db[COLL_DOCUMENTS].find_one(
            {"unique_document_id": doc["_id"], "state_id": state_oid, folder_field: folder_oid})
    if existing is not None:
        if existing.get("source_key") != item["file_id"]:
            return end("skipped", reason="the document is already filed in this folder (from another copy)",
                       document_id=str(doc["_id"]), display_id=format_display_id(doc.get("display_id")),
                       row_id=format_row_id(existing.get("row_id")))
        # This file's own placement, from an earlier run. Finish linking it.
        if not _linked(doc, existing, item["file_id"]):
            if not run.execute:
                return end("would_complete_link", document_id=str(doc["_id"]),
                           display_id=format_display_id(doc.get("display_id")),
                           row_id=format_row_id(existing.get("row_id")))
            _link(run, doc, existing, item)
            return end("completed_link", document_id=str(doc["_id"]),
                       display_id=format_display_id(doc.get("display_id")), row_id=format_row_id(existing["row_id"]))
        return end("already_done", document_id=str(doc["_id"]), display_id=format_display_id(doc.get("display_id")),
                   row_id=format_row_id(existing.get("row_id")))
    elsewhere = run.db[COLL_DOCUMENTS].find_one({"source_key": item["file_id"]})
    if elsewhere is not None:
        return end("failed", error=f"this Zoho file is already catalogued as {format_row_id(elsewhere.get('row_id'))} "
                                   "elsewhere (it was filed or moved since the plan was made): compare again")

    if not run.execute:
        preview = {}
        if doc_outcome == "would_create":
            preview["display_id"] = format_display_id(_next(run, "display_pool", left)) + " (provisional)"
        else:
            preview["document_id"] = str(doc["_id"]) if doc is not None else None
            preview["display_id"] = format_display_id(doc.get("display_id")) if doc is not None else \
                "the document created above"
        preview["row_id"] = format_row_id(_next(run, "row_pool", left)) + " (provisional)"
        return end("would_create", document=doc_outcome, **preview)

    if doc is None:
        doc, doc_outcome = _create_document(run, item, left)
    row = _insert_placement(run, new_document(
        row_id=-1, unique_document_id=doc["_id"], state_id=state_oid, state_raw=item["state_raw"],
        crop_raw=item["crop_raw"], **{folder_field: folder_oid}, source_key=item["file_id"]), left)
    _link(run, doc, row, item)
    return end("created", document=doc_outcome, document_id=str(doc["_id"]),
               display_id=format_display_id(doc.get("display_id")), row_id=format_row_id(row["row_id"]))


def new_run_id(execute: bool) -> str:
    return ("apply-" if execute else "dryrun-") + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def run_apply(plan_dir: Path, db: GuardedDatabase, masters: dict, *, target: str, execute: bool,
              run_id: str | None = None, production_confirmation: dict | None = None,
              log: Callable[[str], None] = print) -> dict:
    """Dry-run (execute=False) or apply one plan. `db` is GuardedDatabase: mode
    "read" for a dry-run, "migrate" to apply. `masters`: {"crop": collection,
    "organization": collection}, where the target keeps them."""
    plan, items = load_plan(plan_dir)
    if target not in ("staging", "production"):
        raise MigrationError(f"unknown target {target!r}")
    if execute:
        if db.mode != "migrate":
            raise MigrationError("apply needs a migrate-mode database")
        if target == "production":
            check_production_confirmation(plan, db.name, **(production_confirmation or {}))
        check_indexes(db)
    elif db.mode != "read":
        raise MigrationError("a dry-run reads through a read-only database, never a write login")
    run_id = run_id or new_run_id(execute)
    run_dir = Path(plan_dir) / "runs" / run_id
    if run_dir.exists():
        raise MigrationError(f"run {run_id} already exists")
    run_dir.mkdir(parents=True)
    run = _Run(db=db, masters=masters, execute=execute)
    meta = {"run_id": run_id, "plan_id": plan["plan_id"], "plan_hash": plan["plan_hash"], "target": target,
            "database": db.name, "execute": execute, "started_at": utcnow_iso(),
            "backup_ref": (production_confirmation or {}).get("backup_ref")}
    _write_json_atomic(run_dir / "run.json", {**meta, "status": "running"})
    outcomes: Counter = Counter()
    status = "finished"
    journal = (run_dir / "journal.jsonl").open("a", encoding="utf-8")
    try:
        for i, item in enumerate(items):
            try:
                entry = apply_item(run, item, len(items) - i)
            except (WriteRefused, MigrationError):
                raise
            except Exception as e:  # noqa: BLE001 -- recorded; the next item is independent
                entry = {"item_id": item["item_id"], "op": item["op"], "file_id": item["file_id"],
                         "outcome": "failed", "error": f"{e.__class__.__name__}: {e}", "at": utcnow_iso()}
            journal.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
            journal.flush()
            outcomes[entry["outcome"]] += 1
    except KeyboardInterrupt:
        status = "interrupted"
    except BaseException:
        # A refused write or a broken precondition stops the run at once; it is
        # recorded as aborted and the error propagates.
        status = "aborted"
        raise
    finally:
        journal.close()
        failed = outcomes["failed"] + outcomes["blocked"]
        if status == "finished" and failed:
            status = "finished_with_failures"
        summary = {**meta, "status": status, "finished_at": utcnow_iso(), "items": len(items),
                   "outcomes": dict(outcomes),
                   # A run is never "successful" until verify says so.
                   "verified": False}
        _write_json_atomic(run_dir / "run.json", summary)
        log(f"[{'apply' if execute else 'dry-run'}] {status}: {json.dumps(dict(outcomes))}. Journal: "
            f"{run_dir / 'journal.jsonl'}")
    return summary


# -- verify --------------------------------------------------------------------------------

DONE_OUTCOMES = {"created", "completed_link", "already_done"}


def verify(plan_dir: Path, run_id: str, cat: Catalogue) -> dict:
    """Check every item the run says it did, in a fresh read-only snapshot of
    the target: the document holds the bytes the fetch hashed, the placement
    exists with this file's id under the planned state and folder, and the
    document lists both the placement and this file. Writes verification.csv
    and, when every check passes, marks the run verified."""
    from dashboard.corpus_sync.report import _write_csv

    plan, items = load_plan(plan_dir)
    run_dir = Path(plan_dir) / "runs" / run_id
    run = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    if not run.get("execute"):
        raise MigrationError(f"{run_id} is a dry-run: there is nothing to verify")
    by_item = {i["item_id"]: i for i in items}
    docs_by_sha: dict[str, list[dict]] = {}
    for d in cat.unique_documents:
        for sha in [d.get("sha256"), *(d.get("merged_sha256s") or [])]:
            if sha:
                docs_by_sha.setdefault(sha, []).append(d)
    by_source = {}
    for p in cat.placements:
        if p.get("source_key"):
            by_source.setdefault(p["source_key"], []).append(p)
    rows = []
    for entry in _read_jsonl(run_dir / "journal.jsonl"):
        if entry.get("outcome") not in DONE_OUTCOMES:
            continue
        item = by_item[entry["item_id"]]
        problems = []
        docs = docs_by_sha.get(item["sha256"], [])
        doc = docs[0] if len(docs) == 1 else None
        if doc is None:
            problems.append(f"{len(docs)} documents hold the fetched sha256 (expected 1)")
        placements = [p for p in by_source.get(item["file_id"], [])
                      if doc is not None and p.get("unique_document_id") == doc["_id"]]
        p = placements[0] if len(placements) == 1 else None
        if p is None:
            problems.append(f"{len(placements)} placements of this file on its document (expected 1)")
        else:
            if p.get("state_id") != item["state_id"] or p.get(FOLDER_FIELD[item["folder_kind"]]) != item["folder_id"]:
                problems.append("the placement is not under the planned state and folder")
            if p["_id"] not in (doc.get("main_row_ids") or []):
                problems.append("the document's main_row_ids does not list the placement")
        if doc is not None:
            if not any(c.get("zoho_file_id") == item["file_id"] for c in doc.get("duplicate_links") or []):
                problems.append("the document's duplicate_links does not list this Zoho file")
            if not doc.get("representative_file_id"):
                problems.append("the document has no representative_file_id")
        rows.append({"item_id": item["item_id"], "op": item["op"], "file_id": item["file_id"],
                     "display_id": format_display_id(doc.get("display_id")) if doc else None,
                     "row_id": format_row_id(p.get("row_id")) if p else None,
                     "ok": not problems, "problems": problems})
    _write_csv(run_dir / "verification.csv", ["item_id", "op", "file_id", "display_id", "row_id", "ok", "problems"],
               rows)
    bad = [r for r in rows if not r["ok"]]
    result = {"run_id": run_id, "verified_at": utcnow_iso(), "catalogue": cat.source, "checked": len(rows),
              "problems": len(bad),
              # Only a finished run whose every item checks out counts.
              "verified": not bad and run.get("status") == "finished"}
    _write_json_atomic(run_dir / "verification.json", result)
    if result["verified"]:
        _write_json_atomic(run_dir / "run.json", {**run, "verified": True, "verified_at": result["verified_at"]})
    return result


__all__ = [
    "CatalogueError", "GuardedDatabase", "MigrationError", "WriteRefused", "build_plan", "check_indexes",
    "check_production_confirmation", "load_plan", "plan_hash", "run_apply", "verify",
]
