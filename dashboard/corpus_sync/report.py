"""Stage 6 (first part): the reports that need only a crawl and a fetch.

Writes, under fix/out/corpus_sync/reports/<report_id>/ (CSV in UTF-8 with a BOM,
so Excel opens names in Indian scripts correctly):

    crawl_files.csv           every file the crawl found, with whether it was
                              selected for download and what came of it
    crawl_folders.csv         every folder: listed, skipped (and why), failed, pending
    folders_not_inspected.csv every folder whose contents the crawl does not
                              hold: skipped (depth or pattern), failed, pending
    download_report.csv       every selected file: status, sha256, pages, size, flags
    created_since_<date>.csv  files created on or after the cut-off (IST)
    missing_dates.csv         files with no created or no modified time -- for
                              review, never dropped by the date filter
    unique_documents.csv      one row per distinct sha256 among the downloads
    duplicate_copies.csv      every copy in a sha256 group of two or more
    folder_inventory.csv      one row per (top-level, second-level) folder pair:
                              the input to the Stage 3 folder mapping
    coverage.json / coverage.md   the reconciliation: every crawled file is
                              accounted for exactly once, by reason

The unmapped-folder report (Stage 3) and the comparison with existing POP
records (Stage 4) need the catalogue, so compare.py writes them.

Nothing here talks to WorkDrive or a database; it reads the files the crawl and
fetch stages wrote.
"""
from __future__ import annotations

import csv
import json
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

from dashboard.corpus_sync.crawl import INSPECTED_SKIP_REASONS, _write_json_atomic
from dashboard.corpus_sync.fetch import (
    CORPUS_SYNC_ROOT,
    DEFAULT_CRAWL_ROOT,
    DEFAULT_FETCH_ROOT,
    ist_day_start_ms,
    ms_to_ist,
)

DEFAULT_REPORT_ROOT = CORPUS_SYNC_ROOT / "reports"
DEFAULT_SINCE = "2026-09-01"


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _write_csv(path: Path, columns: list[str], rows: list[dict]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: _cell(row.get(k)) for k in columns})
    tmp.replace(path)
    return len(rows)


def _cell(value):
    if isinstance(value, (list, tuple)):
        return "|".join(str(v) for v in value)
    if isinstance(value, bool):
        return "yes" if value else "no"
    return "" if value is None else value


NOT_INSPECTED_COLUMNS = ["folder_id", "path", "depth", "parent_id", "status", "reason", "http_status", "error",
                         "zoho_link"]


def folders_not_inspected(crawl_dir: Path) -> list[dict]:
    """Every folder of the crawl whose contents it does not hold: skipped (by
    depth or a skip pattern -- not `already_visited`, which was listed by
    another path), failed, or still pending. Empty for a complete crawl."""
    rows, seen = [], set()
    for r in _read_jsonl(crawl_dir / "folders.jsonl"):
        if r.get("status") in ("failed", "pending") or (
                r.get("status") == "skipped" and r.get("reason") not in INSPECTED_SKIP_REASONS):
            rows.append(r)
            seen.add(r.get("folder_id"))
    # A run that ended on an unexpected error records it in failed_folders.jsonl only.
    rows += [r for r in _read_jsonl(crawl_dir / "failed_folders.jsonl") if r.get("folder_id") not in seen]
    return [{**r, "zoho_link": f"https://workdrive.zoho.in/folder/{r['folder_id']}" if r.get("folder_id") else None}
            for r in rows]


FILE_COLUMNS = [
    "file_id", "name", "extension", "folder_path", "top_level_folder", "second_level_folder", "depth",
    "listed_size", "created_at_ist", "modified_at_ist", "created_time_ms", "modified_time_ms",
    "created_since_cutoff", "selected", "selection_reason", "fetch_status", "fetch_reason",
    "sha256", "page_count", "downloaded_size", "encrypted", "pdf_lang", "flags", "attempts", "error",
    "zoho_link",
]


def build(crawl_dir: Path, fetch_dir: Path | None, report_dir: Path, *, since: str = DEFAULT_SINCE) -> dict:
    crawl_summary = json.loads((crawl_dir / "summary.json").read_text(encoding="utf-8"))
    files = _read_jsonl(crawl_dir / "files.jsonl")
    folders = _read_jsonl(crawl_dir / "folders.jsonl")
    fetch_summary = None
    selection: dict[str, dict] = {}
    fetched: dict[str, dict] = {}
    if fetch_dir is not None:
        fetch_summary = json.loads((fetch_dir / "summary.json").read_text(encoding="utf-8"))
        if fetch_summary.get("crawl_id") != crawl_summary.get("crawl_id"):
            raise ValueError(f"fetch {fetch_summary.get('fetch_id')} is of crawl {fetch_summary.get('crawl_id')}, "
                             f"not {crawl_summary.get('crawl_id')}")
        selection = {d["file_id"]: d for d in _read_jsonl(fetch_dir / "selection.jsonl")}
        fetched = {r["file_id"]: r for r in _read_jsonl(fetch_dir / "fetched.jsonl")}

    cutoff_ms = ist_day_start_ms(date.fromisoformat(since))
    rows = []
    for f in files:
        sel = selection.get(f["file_id"], {})
        res = fetched.get(f["file_id"], {})
        created = f.get("created_time_ms")
        rows.append({
            **f,
            "listed_size": f.get("size"),
            "created_at_ist": ms_to_ist(created),
            "modified_at_ist": ms_to_ist(f.get("modified_time_ms")),
            # Unknown, not "no", when there is no date: missing_dates.csv lists them.
            "created_since_cutoff": None if created is None else created >= cutoff_ms,
            "selected": sel.get("selected") if sel else None,
            "selection_reason": sel.get("reason"),
            "fetch_status": res.get("status") or ("not_attempted" if sel.get("selected") else None),
            "fetch_reason": res.get("reason"),
            "sha256": res.get("sha256"),
            "page_count": res.get("page_count"),
            "downloaded_size": res.get("downloaded_size"),
            "encrypted": res.get("encrypted"),
            "pdf_lang": res.get("pdf_lang"),
            "flags": res.get("flags") or [],
            "attempts": res.get("attempts"),
            "error": res.get("error"),
            "zoho_link": f"https://workdrive.zoho.in/file/{f['file_id']}",
        })

    out = {}
    out["crawl_files.csv"] = _write_csv(report_dir / "crawl_files.csv", FILE_COLUMNS, rows)
    out["crawl_folders.csv"] = _write_csv(
        report_dir / "crawl_folders.csv",
        ["folder_id", "path", "depth", "status", "reason", "source", "files", "subfolders", "pages",
         "http_status", "error", "listed_at"], folders)
    out["folders_not_inspected.csv"] = _write_csv(report_dir / "folders_not_inspected.csv", NOT_INSPECTED_COLUMNS,
                                                  folders_not_inspected(crawl_dir))
    selected_rows = [r for r in rows if r["selected"]]
    out["download_report.csv"] = _write_csv(report_dir / "download_report.csv", FILE_COLUMNS, selected_rows)
    since_name = f"created_since_{since}.csv"
    out[since_name] = _write_csv(report_dir / since_name, FILE_COLUMNS,
                                 [r for r in rows if r["created_since_cutoff"] is True])
    missing = []
    for r in rows:
        gaps = [k for k, field in (("created", "created_time_ms"), ("modified", "modified_time_ms"))
                if r.get(field) is None]
        if gaps:
            missing.append({**r, "missing": gaps})
    out["missing_dates.csv"] = _write_csv(report_dir / "missing_dates.csv", ["missing"] + FILE_COLUMNS, missing)

    # -- distinct content among the downloads --------------------------------------
    groups: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        if r.get("sha256"):
            groups[r["sha256"]].append(r)
    unique = []
    for sha, members in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        first = min(members, key=lambda m: (m.get("created_time_ms") or 0, m["file_id"]))
        unique.append({
            "sha256": sha, "copies": len(members), "first_file_id": first["file_id"], "first_name": first["name"],
            "first_folder_path": first["folder_path"], "earliest_created_at_ist": first["created_at_ist"],
            "page_count": first.get("page_count"), "size": first.get("downloaded_size"),
            "file_ids": [m["file_id"] for m in members], "folder_paths": sorted({m["folder_path"] for m in members}),
            "names_differ": len({m["name"] for m in members}) > 1,
            "any_created_since_cutoff": any(m["created_since_cutoff"] for m in members),
        })
    out["unique_documents.csv"] = _write_csv(
        report_dir / "unique_documents.csv",
        ["sha256", "copies", "first_file_id", "first_name", "first_folder_path", "earliest_created_at_ist",
         "page_count", "size", "names_differ", "any_created_since_cutoff", "folder_paths", "file_ids"], unique)
    dup_rows = [{**m, "group_copies": len(ms)} for sha, ms in groups.items() if len(ms) > 1 for m in ms]
    dup_rows.sort(key=lambda r: (r["sha256"], r["folder_path"], r["name"]))
    out["duplicate_copies.csv"] = _write_csv(report_dir / "duplicate_copies.csv", ["group_copies"] + FILE_COLUMNS,
                                             dup_rows)

    # -- the folder pairs Stage 3 has to map -------------------------------------------
    inv: dict[tuple, Counter] = defaultdict(Counter)
    for r in rows:
        key = (r.get("top_level_folder") or "", r.get("second_level_folder") or "")
        c = inv[key]
        c["files"] += 1
        c["pdf_files"] += r.get("extension") == "pdf"
        c["created_since_cutoff"] += r["created_since_cutoff"] is True
        c["missing_created_time"] += r.get("created_time_ms") is None
        c["downloaded_ok"] += r["fetch_status"] == "ok"
    out["folder_inventory.csv"] = _write_csv(
        report_dir / "folder_inventory.csv",
        ["top_level_folder", "second_level_folder", "files", "pdf_files", "created_since_cutoff",
         "missing_created_time", "downloaded_ok"],
        [{"top_level_folder": k[0], "second_level_folder": k[1], **v} for k, v in sorted(inv.items())])

    coverage = _coverage(crawl_summary, fetch_summary, rows, groups, since)
    coverage["reports"] = out
    _write_json_atomic(report_dir / "coverage.json", coverage)
    (report_dir / "coverage.md").write_text(_coverage_md(coverage), encoding="utf-8")
    return coverage


def _coverage(crawl_summary, fetch_summary, rows, groups, since) -> dict:
    """Every crawled file accounted for exactly once, and the crawl's own gaps
    stated, so a reader can check that nothing relevant went missing."""
    def bucket(r):
        if r["selected"] is None:
            return "no fetch run"
        if not r["selected"]:
            return f"not selected: {r['selection_reason']}"
        return f"fetch {r['fetch_status']}" + (f": {r['fetch_reason']}" if r.get("fetch_reason") else "")

    accounted = Counter(bucket(r) for r in rows)
    pdf_rows = [r for r in rows if r.get("extension") == "pdf"]
    return {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cutoff": f"{since} 00:00 IST",
        "crawl": {
            "crawl_id": crawl_summary.get("crawl_id"),
            "status": crawl_summary.get("status"),
            "complete": crawl_summary.get("complete"),
            "root_folder_id": crawl_summary.get("root_folder_id"),
            "max_depth": (crawl_summary.get("options") or {}).get("max_depth"),
            "folders": crawl_summary.get("folders"),
            "files": len(rows),
            "pdf_files": len(pdf_rows),
            "files_created_since_cutoff": sum(1 for r in rows if r["created_since_cutoff"] is True),
            "pdf_files_created_since_cutoff": sum(1 for r in pdf_rows if r["created_since_cutoff"] is True),
            "files_missing_created_time": sum(1 for r in rows if r.get("created_time_ms") is None),
        },
        "fetch": None if fetch_summary is None else {
            "fetch_id": fetch_summary.get("fetch_id"),
            "status": fetch_summary.get("status"),
            "complete": fetch_summary.get("complete"),
            "selected": fetch_summary.get("selected"),
            "results": fetch_summary.get("results"),
            "distinct_sha256": len(groups),
            "sha256_groups_with_copies": sum(1 for ms in groups.values() if len(ms) > 1),
        },
        # Sums to crawl.files: every file is in exactly one bucket.
        "every_crawled_file_by_outcome": dict(accounted.most_common()),
        "relevant_pdfs_since_cutoff_not_downloaded": sum(
            1 for r in pdf_rows if r["created_since_cutoff"] is not False and r["fetch_status"] != "ok"),
        "pending": ["folder mapping and unmapped_folders.csv (Stage 3) and the comparison with existing POP "
                    "records (Stage 4): written by `python -m dashboard.corpus_sync compare`, which needs the "
                    "catalogue (an export, or read-only staging access)"],
    }


def _coverage_md(c: dict) -> str:
    crawl, fetch = c["crawl"], c["fetch"]
    lines = [f"# Corpus sync coverage", "", f"Cut-off: created on or after **{c['cutoff']}**.", "",
             "## Crawl", "",
             f"- Crawl `{crawl['crawl_id']}`: **{crawl['status']}** (complete: {crawl['complete']}), "
             f"max depth {crawl['max_depth']}",
             f"- Folders: {json.dumps(crawl['folders'])}",
             f"- Files: {crawl['files']} ({crawl['pdf_files']} PDF)",
             f"- Created since the cut-off: {crawl['files_created_since_cutoff']} "
             f"({crawl['pdf_files_created_since_cutoff']} PDF)",
             f"- Missing a created time: {crawl['files_missing_created_time']} (see missing_dates.csv)", ""]
    if fetch:
        lines += ["## Downloads", "",
                  f"- Fetch `{fetch['fetch_id']}`: **{fetch['status']}** (complete: {fetch['complete']})",
                  f"- Selected: {fetch['selected']}; results: {json.dumps(fetch['results'])}",
                  f"- Distinct SHA-256: {fetch['distinct_sha256']}; groups with more than one copy: "
                  f"{fetch['sha256_groups_with_copies']}", ""]
    lines += ["## Every crawled file, by outcome", "", "| Outcome | Files |", "|---|---|"]
    lines += [f"| {k} | {v} |" for k, v in c["every_crawled_file_by_outcome"].items()]
    lines += ["", f"PDFs created since the cut-off (or with no date) that are **not** downloaded: "
                  f"**{c['relevant_pdfs_since_cutoff_not_downloaded']}**", "", "## Not yet produced", ""]
    lines += [f"- {p}" for p in c["pending"]]
    if not crawl["complete"]:
        lines += ["", "**The crawl is not complete: these reports describe part of the corpus only.**"]
    return "\n".join(lines) + "\n"


def new_report_id() -> str:
    return "report-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def report(crawl_id: str, fetch_id: str | None = None, *, since: str = DEFAULT_SINCE,
           report_id: str | None = None, crawl_root: Path = DEFAULT_CRAWL_ROOT,
           fetch_root: Path = DEFAULT_FETCH_ROOT, report_root: Path = DEFAULT_REPORT_ROOT) -> dict:
    report_id = report_id or new_report_id()
    return build(Path(crawl_root) / crawl_id, Path(fetch_root) / fetch_id if fetch_id else None,
                 Path(report_root) / report_id, since=since)
