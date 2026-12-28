"""Stages 3 and 4, as reports: the folder mapping, and the crawl compared with
everything POP already holds. Read-only: the catalogue is a snapshot
(catalogue.py), and this module writes report files and nothing else.

ONLY A COMPLETE CRAWL is mapped or compared. A crawl that left any folder
uninspected (too deep, skipped by a pattern, failed, not reached) is refused
before the catalogue is read: folders_not_inspected.csv says which, and no
mapping or comparison is written -- a file the crawl never saw would otherwise
look like a file that is not there.

EVERY crawled file gets exactly one category -- not just the downloaded ones,
not just those after the cut-off, and not just those at the state/crop level:

  A  new_unique_document   its bytes (sha256) are in no POP document, its folder
                           maps, and it is the first copy of those bytes in the
                           crawl (earliest created, then file id)
  B  missing_placement     POP has the document (by file id or sha256), but not
                           filed under this file's state and folder. Reason
                           `file_moved_since_catalogued` when POP records this
                           very file id under ANOTHER folder: WorkDrive keeps a
                           file's id when it is moved or its folder renamed.
                           `moved_from` names the old placement, which stays
                           as it is -- nothing here removes a placement
  C  already_catalogued    POP has the document AND this placement, and already
                           records this Zoho file -- in the folder it is in now
  D  duplicate_copy        another physical copy: either POP has the document
                           and the placement but not this file id, or the bytes
                           are new and another file in the crawl is their A
                           (`new_placement` says whether it adds a folder)
  E  manual_review         cannot be decided safely; `reason` says why: the
                           folder does not map, the file is HELD (deeper than
                           its crop or organisation folder, `below_crop_level`,
                           or inside a Multiple Uses File folder,
                           `in_multiple_uses_folder` -- see mapping.held_reason;
                           such a file is never A or B, and is C only when POP
                           already records this very file there), file id and sha256 name
                           different documents, the file changed since it was
                           catalogued, the file moved to a folder that does not
                           map or where the document is already filed
                           (file_moved_since_catalogued:...), an upload of the
                           same bytes is waiting in the queue, or it was not
                           downloaded and POP does not know its file id
  F  failed                download failed or never reached, or the bytes are
                           not a usable PDF -- and POP does not know the file

MATCHING is exact: the Zoho file id (duplicate_links.zoho_file_id,
representative_file_id, pop_documents.source_key) and the sha256 (a document's
own, or one merged into it, as models.sha_match). No name or similarity
matching. So a file created after the cut-off is NOT assumed to be missing: it
is new only when neither its id nor its bytes are known.

The cut-off (default 2026-09-01, by Zoho creation date in IST) only selects the
RECOVERY report: recovery_since_<date>.csv lists the files on or after it, plus
every file with no created date, which are never dropped.
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

from dashboard.corpus_sync.catalogue import Catalogue, save_snapshot
from dashboard.corpus_sync.crawl import _write_json_atomic, _write_jsonl_atomic
from dashboard.corpus_sync.fetch import ist_day_start_ms, ms_to_ist
from dashboard.languages import CORPUS_FOLDER_CODE
from dashboard.corpus_sync.mapping import (
    MAPPED,
    MAPPING_COLUMNS,
    NO_FILES,
    FolderMapping,
    held_reason,
    load_overrides,
    map_folders,
    mapping_rows,
    norm,
    placement_folder,
)
from dashboard.corpus_sync.report import (
    DEFAULT_SINCE,
    NOT_INSPECTED_COLUMNS,
    _read_jsonl,
    _write_csv,
    folders_not_inspected,
)

CATEGORIES = {
    "A": "new_unique_document",
    "B": "missing_placement",
    "C": "already_catalogued",
    "D": "duplicate_copy",
    "E": "manual_review",
    "F": "failed",
}
# A queue item in one of these is an upload still in flight: its bytes may
# become a document any moment, so a file with the same bytes waits for a person.
PENDING_UPLOAD = {"queued", "hashing", "checking_duplicate", "awaiting_review", "uploading"}

COMPARISON_COLUMNS = [
    "category", "category_name", "reason", "file_id", "name", "folder_path", "top_level_folder",
    "second_level_folder", "depth", "held_reason", "extension", "created_at_ist", "created_since_cutoff", "sha256", "fetch_status",
    "fetch_reason", "mapping_status", "state_id", "state_name", "folder_kind", "folder_id", "folder_name",
    "matched_by", "document_id", "display_id", "file_id_recorded", "placement_exists", "placement_row_ids",
    "moved_from",
    "new_document_representative", "new_placement", "queue_item_ids", "zoho_link",
]


def fmt_display(n) -> str | None:
    return f"ANNAM_{int(n):05d}" if isinstance(n, int) or (isinstance(n, str) and n.isdigit()) else None


def fmt_row(n) -> str | None:
    return f"POP_{int(n):05d}" if isinstance(n, int) or (isinstance(n, str) and n.isdigit()) else None


class Index:
    """What the catalogue knows, keyed for exact lookups."""

    def __init__(self, cat: Catalogue):
        self.docs = {d["_id"]: d for d in cat.unique_documents}
        self.by_sha: dict[str, set[str]] = defaultdict(set)
        self.by_file: dict[str, set[str]] = defaultdict(set)
        self.rows_for_file: dict[str, set] = defaultdict(set)
        for d in cat.unique_documents:
            for sha in [d.get("sha256"), *(d.get("merged_sha256s") or [])]:
                if sha:
                    self.by_sha[sha].add(d["_id"])
            if d.get("representative_file_id"):
                self.by_file[d["representative_file_id"]].add(d["_id"])
            for link in d.get("duplicate_links") or []:
                if link.get("zoho_file_id"):
                    self.by_file[link["zoho_file_id"]].add(d["_id"])
                    if link.get("row_id") is not None:
                        self.rows_for_file[link["zoho_file_id"]].add(link["row_id"])
        self.placements = {p.get("row_id"): p for p in cat.placements}
        self.keys_by_doc: dict[str, dict[tuple, list]] = defaultdict(lambda: defaultdict(list))
        for p in cat.placements:
            folder = placement_folder(p)
            if p.get("unique_document_id") and folder:
                self.keys_by_doc[p["unique_document_id"]][(p.get("state_id"), *folder)].append(p.get("row_id"))
            if p.get("source_key"):
                self.rows_for_file[p["source_key"]].add(p.get("row_id"))
                if p.get("unique_document_id"):
                    self.by_file[p["source_key"]].add(p["unique_document_id"])
        self.pending_by_sha: dict[str, list[str]] = defaultdict(list)
        for q in cat.queue_items:
            if q.get("sha256") and q.get("status") in PENDING_UPLOAD:
                self.pending_by_sha[q["sha256"]].append(q["_id"])

    def still_here(self, row_id, key: tuple | None, crawled: dict) -> bool:
        """Is placement `row_id` the folder `crawled` sits in now? By ids when
        the current folder maps (`key`); otherwise by the folder names the
        placement was found under (state_raw / crop_raw)."""
        p = self.placements[row_id]
        if key is not None:
            folder = placement_folder(p)
            return folder is not None and (p.get("state_id"), *folder) == key
        return (norm(p.get("state_raw")), norm(p.get("crop_raw"))) == \
            (norm(crawled.get("top_level_folder")), norm(crawled.get("second_level_folder")))

    def where(self, row_id) -> str:
        p = self.placements[row_id]
        return f"{fmt_row(row_id) or row_id}: {p.get('state_raw') or '?'}/{p.get('crop_raw') or '?'}"

    def own_placement_rows(self, file_id: str, doc_id: str) -> list:
        """Placements that record THIS file, on this document."""
        rows = []
        for row_id in sorted(self.rows_for_file.get(file_id, ()), key=str):
            p = self.placements.get(row_id)
            if p is not None and p.get("unique_document_id") == doc_id:
                rows.append(row_id)
        return rows


def classify(files: list[dict], fetched: dict[str, dict], selection: dict[str, dict] | None,
             mappings: dict[tuple[str, str], FolderMapping], cat: Catalogue, cutoff_ms: int) -> list[dict]:
    idx = Index(cat)
    rows, new_candidates = [], defaultdict(list)
    for f in files:
        fid = f["file_id"]
        res = fetched.get(fid) or {}
        sel = (selection or {}).get(fid)
        m = mappings[(f.get("top_level_folder") or "", f.get("second_level_folder") or "")]
        # A held file is treated as if its folder did not map: it can be C
        # (POP already records this file under these folder names), never A,
        # B or a new-folder D, and its reason says why.
        hold = held_reason(f)
        key = None if hold else m.placement_key
        why = hold or m.reason
        created = f.get("created_time_ms")
        sha = res.get("sha256") if res.get("status") in ("ok", "invalid_pdf") else None
        id_docs = idx.by_file.get(fid, set())
        sha_docs = idx.by_sha.get(sha, set()) if sha else set()
        row = {
            "file_id": fid, "name": f.get("name"), "folder_path": f.get("folder_path"),
            "top_level_folder": f.get("top_level_folder"), "second_level_folder": f.get("second_level_folder"),
            "depth": f.get("depth"), "held_reason": hold,
            "extension": f.get("extension"), "created_time_ms": created, "created_at_ist": ms_to_ist(created),
            "created_since_cutoff": None if created is None else created >= cutoff_ms,
            "sha256": sha, "fetch_status": res.get("status") or (
                "not_selected" if sel and not sel.get("selected") else
                "not_attempted" if sel else "no_fetch_run"),
            "fetch_reason": res.get("reason") or (sel.get("reason") if sel and not sel.get("selected") else None),
            "mapping_status": "held_for_review" if hold else m.status, "state_id": m.state.id, "state_name": m.state.name,
            "folder_kind": m.folder.kind if m.folder.status == MAPPED else None, "folder_id": m.folder.id,
            "folder_name": m.folder.name,
            "matched_by": "+".join(k for k, v in (("file_id", id_docs), ("sha256", sha_docs)) if v) or "none",
            "file_id_recorded": bool(id_docs), "placement_exists": None,
            "zoho_link": f"https://workdrive.zoho.in/file/{fid}",
        }
        docs = id_docs | sha_docs

        def done(category, reason=None, **extra):
            row.update(category=category, category_name=CATEGORIES[category], reason=reason, **extra)
            rows.append(row)

        if len(id_docs) > 1 or len(sha_docs) > 1:
            done("E", "matches_several_documents", document_id="|".join(sorted(docs)))
            continue
        if id_docs and sha_docs and id_docs != sha_docs:
            done("E", "file_id_and_sha256_match_different_documents", document_id="|".join(sorted(docs)))
            continue
        if id_docs and sha and not sha_docs:
            (doc_id,) = id_docs
            done("E", "file_changed_since_catalogued", document_id=doc_id,
                 display_id=fmt_display(idx.docs.get(doc_id, {}).get("display_id")))
            continue
        if docs:
            (doc_id,) = docs
            doc = idx.docs.get(doc_id)
            row["document_id"] = doc_id
            row["display_id"] = fmt_display((doc or {}).get("display_id"))
            if doc is None:
                done("E", "placement_points_at_missing_document")
                continue
            own = idx.own_placement_rows(fid, doc_id)
            at_key = idx.keys_by_doc.get(doc_id, {}).get(key, []) if key else []
            if own:
                # POP records this very file. Is it still where POP filed it?
                # WorkDrive keeps a file's id when it is moved (or its folder
                # renamed), so a match on the id alone is not enough for C.
                here = [r for r in own if idx.still_here(r, key, f)]
                if not here:
                    row["moved_from"] = [idx.where(r) for r in own]
                    row["placement_row_ids"] = [fmt_row(r) or r for r in at_key]
                    row["placement_exists"] = bool(at_key) if key else None
                    if key is None:
                        done("E", f"file_moved_since_catalogued:{why}")
                    elif at_key:
                        # Filed here already (from another copy), while this
                        # file's own record names its old folder.
                        done("E", "file_moved_since_catalogued:already_filed_here")
                    else:
                        done("B", "file_moved_since_catalogued")
                    continue
                own = here
            rows_here = own or at_key
            row["placement_row_ids"] = [fmt_row(r) or r for r in rows_here]
            row["placement_exists"] = bool(rows_here)
            if rows_here:
                if id_docs:
                    done("C")
                else:
                    done("D", "copy_of_existing_placement")
            elif key is None:
                done("E", f"existing_document_folder_{why}")
            else:
                done("B")
            continue
        # -- POP knows neither the file id nor the bytes --
        if not sha:
            if res.get("status") == "failed":
                done("F", f"download_{res.get('reason') or 'failed'}")
            elif row["fetch_status"] == "not_attempted":
                done("F", "download_not_reached")
            elif row["fetch_status"] == "not_selected":
                done("E", f"not_downloaded_file_id_unknown:{row['fetch_reason']}")
            else:
                done("E", "not_downloaded_file_id_unknown:no_fetch_run")
            continue
        if res.get("status") == "invalid_pdf":
            done("F", f"invalid_pdf_{res.get('reason')}")
            continue
        if idx.pending_by_sha.get(sha):
            done("E", "upload_pending_in_queue", queue_item_ids=idx.pending_by_sha[sha])
            continue
        if key is None:
            done("E", f"new_document_folder_{why}")
            continue
        row["placement_exists"] = False
        new_candidates[sha].append(row)

    # The first copy of each new sha256 is the new document; the rest are its copies.
    for sha, members in new_candidates.items():
        members.sort(key=lambda r: (r["created_time_ms"] is None, r["created_time_ms"] or 0, r["file_id"]))
        rep = members[0]
        seen = set()
        for r in members:
            key = (r["state_id"], r["folder_kind"], r["folder_id"])
            new_placement = key not in seen
            seen.add(key)
            r.update(new_document_representative=rep["file_id"], new_placement=new_placement)
            if r is rep:
                r.update(category="A", category_name=CATEGORIES["A"], reason=None)
            else:
                r.update(category="D", category_name=CATEGORIES["D"],
                         reason="copy_of_new_document" + ("_new_folder" if new_placement else "_same_folder"))
            rows.append(r)
    order = {f["file_id"]: i for i, f in enumerate(files)}
    rows.sort(key=lambda r: order[r["file_id"]])
    return rows


def catalogue_files_not_in_crawl(cat: Catalogue, files: list[dict]) -> list[dict]:
    """Placements whose Zoho file (source_key) the crawl did not find. Only
    those under a top-level folder the crawl actually covered are "in scope":
    for the rest the crawl simply did not look."""
    crawled = {f["file_id"] for f in files}
    tops = {(f.get("top_level_folder") or "").strip().casefold() for f in files}
    out = []
    for p in cat.placements:
        key = p.get("source_key")
        if key and key not in crawled:
            out.append({"row_id": fmt_row(p.get("row_id")) or p.get("row_id"), "source_key": key,
                        "unique_document_id": p.get("unique_document_id"), "state_raw": p.get("state_raw"),
                        "crop_raw": p.get("crop_raw"),
                        "in_crawled_scope": (p.get("state_raw") or "").strip().casefold() in tops})
    return out


# -- the crawl must start at the corpus root --------------------------------------------


class CrawlRootError(ValueError):
    """The crawl cannot be mapped: missing, or not started at the corpus root."""


# The corpus root's top level holds all 33 known state and Central folders
# (languages.CORPUS_FOLDER_CODE; the root-only crawl of 2026-12 found all 33,
# plus 8 other folders). At least this many must be there, by exact name, so a
# renamed or removed folder or two does not block a run, while a state folder,
# the folder above the root, or anything else is refused.
MIN_KNOWN_CORPUS_FOLDERS = 30


def check_crawl_root(crawl_dir: Path, expected_root: str | None) -> dict:
    """Refuse a crawl that does not start at the corpus root. Two layers:

    1. IDENTITY. The crawl's root folder id must be `expected_root`, the corpus
       root's id (--corpus-root or ZOHO_CORPUS_FOLDER_ID). It is required: only
       the id tells the corpus from a copy of it, or from a folder that merely
       looks like it. No id, no report.
    2. SHAPE. At least MIN_KNOWN_CORPUS_FOLDERS of the 33 known state and
       Central folder names must be at the crawl's top level, matched exactly
       (surrounding spaces aside, as Stage 3 matches them). This catches a
       wrong id configured in both places -- a state folder's id, say, used for
       both `crawl --root` and the check. Folders the crawl skipped or failed
       to list count, so a root-only crawl (--max-depth 0) of the right root
       passes this check (and is then refused by check_crawl_complete).

    Why it matters: mapping reads a file's first folder below the crawl root
    as its STATE and the second as its crop or organisation. A crawl started
    anywhere else reads them one level off, nothing maps -- or worse, a stray
    folder maps by accident -- and the report would look complete and mean
    nothing. So it is not written.
    """
    summary_path = Path(crawl_dir) / "summary.json"
    if not summary_path.exists():
        raise CrawlRootError(f"no crawl at {crawl_dir} (no summary.json) -- check --crawl-id and --crawl-root")
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    crawl_id, root = summary.get("crawl_id"), summary.get("root_folder_id")
    if not expected_root:
        raise CrawlRootError(
            "no corpus root id: pass --corpus-root <folder id>, or set ZOHO_CORPUS_FOLDER_ID in the environment or "
            ".env. It is the WorkDrive folder id of the corpus root (the folder holding the 'State ...' and "
            "'Central Advisories' folders) -- the same id `crawl --root` takes. Without it a crawl of the wrong "
            "folder cannot be told apart.")
    if root != expected_root:
        raise CrawlRootError(
            f"crawl {crawl_id} started at folder {root}, not at the corpus root {expected_root} "
            "(--corpus-root / ZOHO_CORPUS_FOLDER_ID). Crawl from the corpus root, then map or compare that crawl.")
    tops = set()
    for name in ("folders.jsonl", "skipped_folders.jsonl", "failed_folders.jsonl"):
        for r in _read_jsonl(Path(crawl_dir) / name):
            parts = r.get("path_parts") or []
            if r.get("depth") == 1 and parts:
                tops.add(parts[0])
    tops |= {f["top_level_folder"] for f in _read_jsonl(Path(crawl_dir) / "files.jsonl") if f.get("top_level_folder")}
    present = {t.strip() for t in tops}
    known = sorted(n for n in CORPUS_FOLDER_CODE if n in present)
    missing = sorted(n for n in CORPUS_FOLDER_CODE if n not in present)
    if len(known) < MIN_KNOWN_CORPUS_FOLDERS:
        others = sorted(t for t in tops if t.strip() not in CORPUS_FOLDER_CODE)
        shown = ", ".join(others[:8]) + (f" and {len(others) - 8} more" if len(others) > 8 else "")
        raise CrawlRootError(
            f"crawl {crawl_id} (root folder {root}) does not start at the corpus root: only {len(known)} of the "
            f"{len(CORPUS_FOLDER_CODE)} known state and Central folders are at its top level (at least "
            f"{MIN_KNOWN_CORPUS_FOLDERS} needed). Missing: {', '.join(missing)}. Other top-level folders: "
            f"{shown or 'none'}. Mapping reads the first folder level as the state and the second as the crop or "
            "organisation, so a crawl of any other folder would be read one level off. Check that the corpus root "
            "id is right, crawl from it, and map or compare that crawl.")
    return {"root_folder_id": root, "top_level_folders": len(tops), "known_corpus_folders": len(known),
            "missing_known_corpus_folders": missing,
            "non_state_top_level_folders": sorted(t for t in tops if t.strip() not in CORPUS_FOLDER_CODE)}


# -- the crawl must have inspected every folder -------------------------------------------


class CrawlIncompleteError(ValueError):
    """The crawl did not inspect every folder under the root."""


class FetchOutOfDateError(CrawlIncompleteError):
    """The fetch was made from an earlier, smaller state of the crawl. A kind
    of CrawlIncompleteError so the command line refuses it the same way (exit 4)."""


def check_crawl_complete(crawl_dir: Path, report_dir: Path) -> None:
    """Refuse a crawl that left any folder uninspected. Writes
    folders_not_inspected.csv either way (just the header for a complete
    crawl). A crawl written before every skip counted as incomplete may say
    `complete` and still hold skipped folders: those are found from its folder
    records, not its summary."""
    summary = json.loads((Path(crawl_dir) / "summary.json").read_text(encoding="utf-8"))
    rows = folders_not_inspected(Path(crawl_dir))
    path = Path(report_dir) / "folders_not_inspected.csv"
    _write_csv(path, NOT_INSPECTED_COLUMNS, rows)
    if summary.get("complete") and not rows:
        return
    reasons = Counter(r.get("reason") or r.get("status") for r in rows)
    raise CrawlIncompleteError(
        f"crawl {summary.get('crawl_id')} is not complete ({summary.get('status')}): {len(rows)} folder(s) were "
        f"not inspected ({', '.join(f'{k}: {v}' for k, v in sorted(reasons.items())) or 'see its summary'}), "
        f"listed in {path}. Their files would be missing from every report. Resume the crawl with the same "
        "--crawl-id -- with a larger --max-depth if folders were too deep, and without --skip-folder-pattern -- "
        "until it is complete, then map or compare it. No mapping or comparison was written.")


# -- running it -------------------------------------------------------------------------


def _load(crawl_dir: Path, fetch_dir: Path | None):
    crawl_summary = json.loads((crawl_dir / "summary.json").read_text(encoding="utf-8"))
    files = _read_jsonl(crawl_dir / "files.jsonl")
    fetch_summary, fetched, selection = None, {}, None
    if fetch_dir is not None:
        fetch_summary = json.loads((fetch_dir / "summary.json").read_text(encoding="utf-8"))
        if fetch_summary.get("crawl_id") != crawl_summary.get("crawl_id"):
            raise ValueError(f"fetch {fetch_summary.get('fetch_id')} is of crawl {fetch_summary.get('crawl_id')}, "
                             f"not {crawl_summary.get('crawl_id')}")
        fetched = {r["file_id"]: r for r in _read_jsonl(fetch_dir / "fetched.jsonl")}
        selection = {d["file_id"]: d for d in _read_jsonl(fetch_dir / "selection.jsonl")}
        # selection.jsonl holds a decision for every file the crawl had when
        # the fetch ran. A crawl file missing from it was found later (the
        # crawl was resumed after the fetch): it was never considered for
        # download, so its bytes are unknown and its category would be wrong.
        unseen = [f["file_id"] for f in files if f["file_id"] not in selection]
        if unseen:
            raise FetchOutOfDateError(
                f"fetch {fetch_summary.get('fetch_id')} does not cover crawl {crawl_summary.get('crawl_id')} as it "
                f"is now: {len(unseen)} of its {len(files)} file(s) were found after the fetch ran "
                f"(e.g. {', '.join(unseen[:5])}). Run fetch again against the latest completed crawl "
                f"(--crawl-id {crawl_summary.get('crawl_id')}), then compare with that fetch. "
                "No comparison was written.")
    return crawl_summary, files, fetch_summary, fetched, selection


def _pairs(crawl_dir: Path, files) -> set[tuple[str, str]]:
    """Every (level 1, level 2) folder pair: those holding files, plus every
    listed level-1 or level-2 folder with no file in it or below it."""
    pairs = {(f.get("top_level_folder") or "", f.get("second_level_folder") or "") for f in files}
    tops = {top for top, _ in pairs}
    for r in _read_jsonl(crawl_dir / "folders.jsonl"):
        parts = r.get("path_parts") or []
        if r.get("status") != "listed":
            continue
        if r.get("depth") == 1 and parts[0] not in tops:
            pairs.add((parts[0], ""))
        elif r.get("depth") == 2 and (parts[0], parts[1]) not in pairs:
            pairs.add((parts[0], parts[1]))
    return pairs


def write_mapping(report_dir: Path, mappings, files, cat, cutoff_ms) -> dict:
    rows = mapping_rows(mappings, files, cat, cutoff_ms)
    _write_csv(report_dir / "folder_mapping.csv", MAPPING_COLUMNS, rows)
    unmapped = [r for r in rows if r["status"] not in (MAPPED, NO_FILES)]
    _write_csv(report_dir / "unmapped_folders.csv", MAPPING_COLUMNS, unmapped)
    summary = {
        "folder_pairs": len(rows),
        "by_status": dict(Counter(r["status"] for r in rows)),
        "folders_with_no_files": sum(1 for r in rows if r["status"] == NO_FILES),
        "files_held_for_review": sum(r["files_held_for_review"] for r in rows),
        "files_in_unmapped_folders": sum(r["files"] for r in unmapped),
        "pdf_files_in_unmapped_folders": sum(r["pdf_files"] for r in unmapped),
        "unmapped": [{"top_level_folder": r["top_level_folder"], "second_level_folder": r["second_level_folder"],
                      "status": r["status"], "reason": r["reason"], "files": r["files"]} for r in unmapped],
    }
    _write_json_atomic(report_dir / "mapping.json", summary)
    return summary


def run_mapping(crawl_dir: Path, cat: Catalogue, report_dir: Path, *, since: str = DEFAULT_SINCE,
                overrides_path: Path | None = None, expected_root: str | None) -> dict:
    """Stage 3 alone: folder_mapping.csv, unmapped_folders.csv, mapping.json,
    folders_not_inspected.csv."""
    root_check = check_crawl_root(crawl_dir, expected_root)
    check_crawl_complete(crawl_dir, report_dir)
    crawl_summary, files, *_ = _load(crawl_dir, None)
    mappings = map_folders(_pairs(crawl_dir, files), cat, load_overrides(overrides_path))
    summary = write_mapping(report_dir, mappings, files, cat, ist_day_start_ms(date.fromisoformat(since)))
    summary.update(crawl_id=crawl_summary.get("crawl_id"), crawl_complete=crawl_summary.get("complete"),
                   crawl_root=root_check, catalogue=cat.source)
    _write_json_atomic(report_dir / "mapping.json", summary)
    return summary


def run_compare(crawl_dir: Path, fetch_dir: Path | None, cat: Catalogue, report_dir: Path, *,
                since: str = DEFAULT_SINCE, overrides_path: Path | None = None,
                expected_root: str | None) -> dict:
    """Stages 3 and 4: the mapping reports, then the comparison reports."""
    root_check = check_crawl_root(crawl_dir, expected_root)
    check_crawl_complete(crawl_dir, report_dir)
    crawl_summary, files, fetch_summary, fetched, selection = _load(crawl_dir, fetch_dir)
    cutoff_ms = ist_day_start_ms(date.fromisoformat(since))
    mappings = map_folders(_pairs(crawl_dir, files), cat, load_overrides(overrides_path))
    mapping_summary = write_mapping(report_dir, mappings, files, cat, cutoff_ms)
    rows = classify(files, fetched, selection, mappings, cat, cutoff_ms)

    _write_csv(report_dir / "comparison.csv", COMPARISON_COLUMNS, rows)
    # The same rows, typed, for `plan` (migrate.py): no CSV cell parsing.
    _write_jsonl_atomic(report_dir / "comparison.jsonl", ({k: r.get(k) for k in COMPARISON_COLUMNS} for r in rows))
    for code, name in CATEGORIES.items():
        _write_csv(report_dir / f"{code}_{name}.csv", COMPARISON_COLUMNS, [r for r in rows if r["category"] == code])
    recovery = [r for r in rows if r["created_since_cutoff"] is not False]
    _write_csv(report_dir / f"recovery_since_{since}.csv", COMPARISON_COLUMNS, recovery)
    missing = catalogue_files_not_in_crawl(cat, files)
    _write_csv(report_dir / "catalogue_files_not_in_crawl.csv",
               ["row_id", "source_key", "unique_document_id", "state_raw", "crop_raw", "in_crawled_scope"], missing)
    save_snapshot(cat, report_dir / "catalogue_snapshot.json")

    def by_category(subset):
        c = Counter(r["category"] for r in subset)
        return {f"{k}_{v}": c.get(k, 0) for k, v in CATEGORIES.items()}

    warnings = []
    if fetch_summary is None:
        warnings.append("no fetch: files are matched by Zoho file id only, never by sha256")
    elif not fetch_summary.get("complete"):
        warnings.append(f"the fetch is {fetch_summary.get('status')}: some files have no sha256")
    not_mapped = len(mapping_summary["unmapped"])
    if not_mapped:
        warnings.append(f"{not_mapped} folder pair(s) do not map: their new files are in E (manual review)")
    held = Counter(r["held_reason"] for r in rows if r["held_reason"])
    if held:
        warnings.append(f"{sum(held.values())} file(s) are below their crop/organisation folder or in a Multiple "
                        f"Uses File folder ({', '.join(f'{k}: {v}' for k, v in sorted(held.items()))}): never filed "
                        "automatically; those POP does not already record there are in E (manual review)")

    summary = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "read_only": True,
        "catalogue": cat.source,
        "crawl": {"crawl_id": crawl_summary.get("crawl_id"), "status": crawl_summary.get("status"),
                  "complete": crawl_summary.get("complete"), "files": len(files), "root": root_check,
                  "folders_not_inspected": 0},
        "fetch": None if fetch_summary is None else {
            "fetch_id": fetch_summary.get("fetch_id"), "status": fetch_summary.get("status"),
            "complete": fetch_summary.get("complete")},
        "cutoff": f"{since} 00:00 IST",
        "mapping": {k: v for k, v in mapping_summary.items() if k != "unmapped"},
        # Sums to crawl.files: every crawled file is in exactly one category.
        "all_files_by_category": by_category(rows),
        "files_held_for_review": dict(held),
        "reasons": {code: dict(Counter(r["reason"] for r in rows if r["category"] == code and r["reason"]))
                    for code in CATEGORIES},
        "recovery_since_cutoff": {
            "files": len(recovery),
            "of_which_missing_created_date": sum(1 for r in recovery if r["created_since_cutoff"] is None),
            "by_category": by_category(recovery),
        },
        "would_create_if_applied": {
            "unique_documents": sum(1 for r in rows if r["category"] == "A"),
            # Distinct (document, state, folder): two copies in one folder are one placement.
            "placements": len({(r.get("document_id") or r["sha256"], r["state_id"], r["folder_kind"], r["folder_id"])
                               for r in rows if r["category"] in ("A", "B")
                               or (r["category"] == "D" and r.get("new_placement"))}),
        },
        "catalogue_files_not_in_crawl": {"total": len(missing),
                                         "in_crawled_scope": sum(1 for m in missing if m["in_crawled_scope"])},
        "warnings": warnings,
    }
    _write_json_atomic(report_dir / "comparison.json", summary)
    (report_dir / "comparison.md").write_text(_markdown(summary, since), encoding="utf-8")
    return summary


def _markdown(s: dict, since: str) -> str:
    lines = ["# Corpus sync: comparison with POP", "",
             f"Read-only. Catalogue: {s['catalogue'].get('kind')} "
             f"({s['catalogue'].get('database') or s['catalogue'].get('path')}), read {s['catalogue'].get('read_at')}.",
             f"Crawl `{s['crawl']['crawl_id']}` ({s['crawl']['status']}), {s['crawl']['files']} files. "
             + (f"Fetch `{s['fetch']['fetch_id']}` ({s['fetch']['status']})." if s["fetch"] else "No fetch."), "",
             "## Every crawled file", "", "| Category | Files |", "|---|---|"]
    lines += [f"| {k} | {v} |" for k, v in s["all_files_by_category"].items()]
    r = s["recovery_since_cutoff"]
    lines += ["", f"## Recovery: created on or after {since} (IST), or undated", "",
              f"{r['files']} files, {r['of_which_missing_created_date']} of them with no created date.", "",
              "| Category | Files |", "|---|---|"]
    lines += [f"| {k} | {v} |" for k, v in r["by_category"].items()]
    m = s["mapping"]
    lines += ["", "## Folder mapping", "", f"{m['folder_pairs']} folder pairs: {json.dumps(m['by_status'])}; "
              f"{m['files_in_unmapped_folders']} files in folders that do not map (unmapped_folders.csv).", "",
              "## If applied (not done here)", "",
              f"- New unique documents: {s['would_create_if_applied']['unique_documents']}",
              f"- New placements: {s['would_create_if_applied']['placements']}"]
    if s["warnings"]:
        lines += ["", "## Warnings", ""] + [f"- {w}" for w in s["warnings"]]
    return "\n".join(lines) + "\n"
