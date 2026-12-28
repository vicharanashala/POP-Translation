"""Stage 2 of the corpus sync: download the crawled files and fingerprint them.

Reads a crawl (crawl.py) and writes, under fix/out/corpus_sync/fetches/<fetch_id>/:

    config.json          the crawl it reads and the options it was started with
    selection.jsonl      EVERY file of the crawl, with whether it was selected
                         for download and, if not, why -- so a report can show
                         that nothing was left out without a reason
    files/<id>.pdf       the downloaded bytes, named by Zoho file id
    results/<id>.json    one result per selected file: the resume cache
    fetched.jsonl        every selected file's result, in crawl order
    failures.jsonl       the selected files that did not end with a usable result
    summary.json         counts, and whether every selected file has a result

FINGERPRINT. sha256 is computed from the downloaded bytes and nothing else. The
September pass cached hashes by FILE NAME (scripts/hash_and_embed_report_true.py),
so two different files with one name could share a hash; here the cache is keyed
by Zoho file id, and a name is never used to skip a download.

VALIDITY. A usable PDF has a `%PDF-` header in its first 1024 bytes (where the
PDF specification allows it), opens in PyMuPDF and has at least one page. A file
that fails any of these is kept with its hash and marked `invalid_pdf`, for
review -- it is not dropped. Encrypted PDFs and files whose downloaded size
differs from the size WorkDrive listed are usable but flagged.

DOWNLOADS go through the WorkDrive client's own _get(), to the same two
endpoints ZohoWorkDrive.download_file() tries, in the same order. They are not
made through download_file() itself because it turns every failure -- a 401
included -- into one FileNotFoundError, and an authentication failure must stop
the run (as in the crawl) rather than be recorded against one file and repeated
for the next. Nothing is ever uploaded, moved, renamed or deleted.

RESUME AND RETRY. Each result is written as soon as its file is done; a rerun
with the same --fetch-id skips every file with a usable result whose local copy
is still present, and retries the ones that failed, up to --max-attempts in
total. A download is a single request, so an interrupted one is simply made
again: partial bytes are never kept or hashed.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from dashboard.corpus_sync.crawl import (
    SERVER_ERROR_STATUSES,
    WD_BASE,
    AuthenticationError,
    _write_json_atomic,
    _write_jsonl_atomic,
    _zoho_errors,
    utcnow_iso,
)

CORPUS_SYNC_ROOT = Path(__file__).resolve().parents[2] / "fix" / "out" / "corpus_sync"
DEFAULT_FETCH_ROOT = CORPUS_SYNC_ROOT / "fetches"
DEFAULT_CRAWL_ROOT = CORPUS_SYNC_ROOT / "crawls"

# India Standard Time. The September cut-off is a calendar date in the Agri
# team's time zone, so "created on or after 2026-09-01" means 00:00 IST. A fixed
# offset rather than zoneinfo: IST has no daylight saving, and zoneinfo needs the
# tzdata package on Windows.
IST = timezone(timedelta(hours=5, minutes=30), "IST")

# The largest file downloaded by default. The biggest known corpus file is
# ~300 MB (docs/first_render_backend.md); anything larger is recorded as
# `too_large` for review rather than fetched.
DEFAULT_MAX_BYTES = 500 * 1024 * 1024
DEFAULT_MAX_ATTEMPTS = 5
# Persistent 429s on this many files in a row stop the run: the client has
# already waited out Retry-After eight times for each, so carrying on would only
# keep the account at its limit.
MAX_CONSECUTIVE_RATE_LIMITED = 3

_DOWNLOAD_URLS = (("download", WD_BASE + "/download/{id}"), ("content", WD_BASE + "/files/{id}/content"))


class DownloadError(Exception):
    def __init__(self, message: str, *, reason: str, status: int | None = None):
        super().__init__(message)
        self.reason = reason
        self.status = status


class FetchConfigError(Exception):
    """The fetch directory belongs to another crawl, or the crawl is not usable."""


def ms_to_ist(ms: int | None) -> str | None:
    """Zoho epoch milliseconds as an IST timestamp, e.g. 2026-09-01T05:30:00+05:30."""
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=IST).isoformat(timespec="seconds")


def ist_day_start_ms(day: date) -> int:
    """Epoch milliseconds of 00:00 IST on `day`."""
    return int(datetime(day.year, day.month, day.day, tzinfo=IST).timestamp() * 1000)


def _safe_id(file_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", file_id)


# -- the PDF check --------------------------------------------------------------


def inspect_pdf(data: bytes) -> dict:
    """What can be learned from the bytes without OCR: is it a PDF, does it
    open, how many pages, is it encrypted, and its own /Lang tag if it has one
    (the same signal get_file_metadata's `pdf_language` reports)."""
    out = {"pdf_signature": b"%PDF-" in data[:1024], "pdf_openable": False, "page_count": None,
           "encrypted": None, "pdf_lang": None, "pdf_error": None}
    if not out["pdf_signature"]:
        out["pdf_error"] = "no %PDF- header in the first 1024 bytes"
        return out
    try:
        import fitz

        with fitz.open(stream=data, filetype="pdf") as doc:
            out["encrypted"] = bool(doc.needs_pass or doc.is_encrypted)
            out["page_count"] = doc.page_count
            if not doc.needs_pass:
                try:
                    kind, value = doc.xref_get_key(doc.pdf_catalog(), "Lang")
                    if kind == "string" and value:
                        out["pdf_lang"] = value[:35]
                except Exception:  # noqa: BLE001 -- /Lang is a bonus, never a failure
                    pass
    except Exception as e:  # noqa: BLE001 -- whatever MuPDF raises, the file is not usable
        out["pdf_error"] = f"{e.__class__.__name__}: {str(e)[:200]}"
        return out
    if not out["page_count"]:
        out["pdf_error"] = "the PDF has no pages"
        return out
    out["pdf_openable"] = True
    return out


# -- downloading ------------------------------------------------------------------


class Downloader:
    """Downloads one file's bytes, or raises DownloadError / AuthenticationError.
    Only `client._get` is called, and only for the two download endpoints."""

    def __init__(self, client, *, server_error_retries: int = 3,
                 sleep: Callable[[float], None] | None = None):
        self._client = client
        self._server_error_retries = server_error_retries
        self._sleep = sleep or (lambda seconds: time.sleep(seconds))

    def download(self, file_id: str) -> tuple[bytes, str]:
        """(bytes, which endpoint served them)."""
        notes: list[str] = []
        statuses: list[int] = []
        for label, template in _DOWNLOAD_URLS:
            url = template.format(id=file_id)
            server_errors = 0
            while True:
                try:
                    resp = self._client._get(url, timeout=(10, 400), hard_timeout=400)
                except Exception as e:  # noqa: BLE001 -- _get raises after its own retries
                    # The message is the request library's: a WorkDrive URL and
                    # an error, never a credential (those travel in a header).
                    notes.append(f"{label}: {e.__class__.__name__}: {str(e)[:200]}")
                    statuses.append(-1)
                    break
                status = resp.status_code
                error_ids, is_auth = _zoho_errors(resp) if status != 200 or _is_error_body(resp) else ([], False)
                if status == 401 or is_auth:
                    raise AuthenticationError(
                        f"authentication rejected downloading {file_id} (HTTP {status}"
                        + (f", Zoho error {', '.join(error_ids)}" if error_ids else "") + ")",
                        status=status, zoho_error_ids=error_ids)
                if status == 200 and not _is_error_body(resp):
                    return resp.content, label
                if status in SERVER_ERROR_STATUSES and server_errors < self._server_error_retries:
                    server_errors += 1
                    self._sleep(min(5 * 2 ** (server_errors - 1), 60))
                    continue
                kind = (resp.headers.get("Content-Type") or "").split(";")[0] if status == 200 else ""
                notes.append(f"{label}: HTTP {status}" + (f" ({kind} instead of the file)" if kind else "")
                             + (f" Zoho error {', '.join(error_ids)}" if error_ids else ""))
                statuses.append(status)
                break
        if statuses and all(s == 429 for s in statuses):
            reason = "rate_limited"
        elif statuses and all(s == 404 for s in statuses):
            reason = "not_found"
        elif any(s == 403 for s in statuses):
            reason = "forbidden"
        elif any(s == -1 for s in statuses):
            reason = "request_error"
        else:
            reason = "download_failed"
        real = [s for s in statuses if s > 0]
        raise DownloadError("; ".join(notes), reason=reason, status=real[-1] if real else None)


def _is_error_body(resp) -> bool:
    """A 200 that is JSON or HTML is an error page, not a file -- the same test
    ZohoWorkDrive.download_file applies before moving on to the next endpoint."""
    if resp.status_code != 200:
        return False
    kind = (resp.headers.get("Content-Type") or "").lower()
    return "json" in kind or "html" in kind


# -- choosing what to fetch -----------------------------------------------------------


@dataclass
class FetchOptions:
    crawl_id: str
    extensions: tuple[str, ...] = ("pdf",)
    # Download only files created on or after this IST date. Files with NO
    # created time are still downloaded -- a missing date is a reason to look,
    # never a reason to drop.
    created_since: str | None = None
    # Download only these Zoho file ids (e.g. the ones the catalogue does not
    # know yet). None means every file the other rules allow.
    file_ids: tuple[str, ...] | None = None
    limit: int | None = None
    max_bytes: int = DEFAULT_MAX_BYTES
    keep_files: bool = True
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    allow_incomplete_crawl: bool = False


def load_crawl(crawl_dir: Path, *, allow_incomplete: bool = False) -> tuple[dict, list[dict]]:
    """(summary, files) of a finished crawl. An incomplete crawl is refused
    unless asked for: a list that is known to be partial must not be fetched
    and reported as though it were the corpus."""
    summary_path = crawl_dir / "summary.json"
    files_path = crawl_dir / "files.jsonl"
    if not summary_path.exists() or not files_path.exists():
        raise FetchConfigError(f"{crawl_dir} has no finished crawl (summary.json / files.jsonl)")
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    if not summary.get("complete") and not allow_incomplete:
        raise FetchConfigError(
            f"crawl {summary.get('crawl_id')} is {summary.get('status')}, not complete -- resume it first, "
            "or pass --allow-incomplete-crawl to fetch what it found (the reports will say it is partial)")
    files = [json.loads(line) for line in files_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return summary, files


def select(files: list[dict], options: FetchOptions) -> list[dict]:
    """One decision per crawled file: {"file_id", "selected", "reason"}."""
    since_ms = ist_day_start_ms(date.fromisoformat(options.created_since)) if options.created_since else None
    wanted_ids = set(options.file_ids) if options.file_ids is not None else None
    exts = {e.lower().lstrip(".") for e in options.extensions}
    decisions, chosen = [], 0
    for f in files:
        reason = None
        flags = []
        if (f.get("extension") or "") not in exts:
            reason = "not_selected_extension"
        elif wanted_ids is not None and f["file_id"] not in wanted_ids:
            reason = "not_in_id_list"
        elif since_ms is not None and f.get("created_time_ms") is not None and f["created_time_ms"] < since_ms:
            reason = "created_before_since"
        elif f.get("size") is not None and f["size"] > options.max_bytes:
            reason = "too_large"
        elif options.limit is not None and chosen >= options.limit:
            reason = "over_limit"
        if since_ms is not None and f.get("created_time_ms") is None:
            flags.append("missing_created_time")
        if reason is None:
            chosen += 1
        decisions.append({"file_id": f["file_id"], "selected": reason is None, "reason": reason, "flags": flags})
    return decisions


# -- the run ------------------------------------------------------------------------


class Fetcher:
    def __init__(self, downloader: Downloader, crawl_dir: Path, fetch_dir: Path, options: FetchOptions,
                 *, fetch_id: str | None = None, log: Callable[[str], None] = print):
        self.downloader = downloader
        self.crawl_dir = Path(crawl_dir)
        self.dir = Path(fetch_dir)
        self.options = options
        self.fetch_id = fetch_id or self.dir.name
        self.log = log

    def _result_path(self, file_id: str) -> Path:
        return self.dir / "results" / (_safe_id(file_id) + ".json")

    def _file_path(self, file_id: str) -> Path:
        return self.dir / "files" / (_safe_id(file_id) + ".pdf")

    def _load_result(self, file_id: str) -> dict | None:
        path = self._result_path(file_id)
        if not path.exists():
            return None
        try:
            result = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return result if isinstance(result, dict) and result.get("file_id") == file_id else None

    def _check_config(self, crawl_summary: dict) -> None:
        path = self.dir / "config.json"
        if path.exists():
            previous = json.loads(path.read_text(encoding="utf-8"))
            if previous.get("crawl_id") != self.options.crawl_id:
                raise FetchConfigError(
                    f"{self.dir} fetches crawl {previous.get('crawl_id')!r}, not {self.options.crawl_id!r} "
                    "-- use another --fetch-id")
        _write_json_atomic(path, {"fetch_id": self.fetch_id, **asdict(self.options),
                                  "crawl_status": crawl_summary.get("status"),
                                  "crawl_root_folder_id": crawl_summary.get("root_folder_id"),
                                  "written_at": utcnow_iso()})

    def _reusable(self, previous: dict | None) -> bool:
        """A finished result is reused only if its local copy is still there and
        the right size -- otherwise the file is fetched again."""
        if not previous or previous.get("status") not in ("ok", "invalid_pdf"):
            return False
        if not self.options.keep_files:
            return True
        local = self._file_path(previous["file_id"])
        return local.exists() and local.stat().st_size == previous.get("downloaded_size")

    def run(self) -> dict:
        crawl_summary, files = load_crawl(self.crawl_dir, allow_incomplete=self.options.allow_incomplete_crawl)
        self._check_config(crawl_summary)
        decisions = select(files, self.options)
        _write_jsonl_atomic(self.dir / "selection.jsonl", decisions)
        by_id = {f["file_id"]: f for f in files}
        selected = [d["file_id"] for d in decisions if d["selected"]]

        started = utcnow_iso()
        counts = Counter()
        results: dict[str, dict] = {}
        status = "running"
        consecutive_429 = 0
        index = 0
        try:
            for index, file_id in enumerate(selected):
                previous = self._load_result(file_id)
                if self._reusable(previous):
                    results[file_id] = previous
                    counts["from_cache"] += 1
                    continue
                if previous and previous.get("status") == "failed" \
                        and previous.get("attempts", 0) >= self.options.max_attempts:
                    results[file_id] = previous
                    counts["attempts_exhausted"] += 1
                    continue
                result = self._fetch_one(by_id[file_id], previous)
                results[file_id] = result
                counts["attempted"] += 1
                if result["status"] == "failed" and result.get("reason") == "rate_limited":
                    consecutive_429 += 1
                    if consecutive_429 >= MAX_CONSECUTIVE_RATE_LIMITED:
                        status = "rate_limited"
                        self.log(f"[fetch] STOPPED: {consecutive_429} files in a row still rate-limited "
                                 "after the client's retries. Rerun later with the same --fetch-id.")
                        index += 1
                        break
                else:
                    consecutive_429 = 0
            else:
                index = len(selected)
        except AuthenticationError as e:
            status = "auth_failed"
            file_id = selected[index]
            previous = self._load_result(file_id)
            results[file_id] = self._record(by_id[file_id], previous, status="failed",
                                            reason="authentication_failed", error=str(e),
                                            http_status=e.status, zoho_error_ids=e.zoho_error_ids)
            index += 1
            self.log("[fetch] STOPPED: WorkDrive rejected the credentials. No further file was "
                     "requested. Check the Zoho settings, then rerun with the same --fetch-id.")
        except KeyboardInterrupt:
            status = "interrupted"
            self.log("[fetch] interrupted -- rerun with the same --fetch-id to resume")
        return self._finish(files, decisions, selected, results, counts, started, status, crawl_summary)

    def _fetch_one(self, crawled: dict, previous: dict | None) -> dict:
        file_id = crawled["file_id"]
        try:
            data, endpoint = self.downloader.download(file_id)
        except DownloadError as e:
            self.log(f"[fetch] FAILED {crawled.get('folder_path')}/{crawled.get('name')}: {e.reason}")
            return self._record(crawled, previous, status="failed", reason=e.reason, error=str(e),
                                http_status=e.status)
        sha256 = hashlib.sha256(data).hexdigest()
        pdf = inspect_pdf(data)
        if self.options.keep_files:
            path = self._file_path(file_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".part")
            tmp.write_bytes(data)
            tmp.replace(path)
        flags = []
        if pdf["encrypted"]:
            flags.append("encrypted")
        if crawled.get("size") is not None and crawled["size"] != len(data):
            flags.append("size_differs_from_listing")
        usable = pdf["pdf_signature"] and pdf["pdf_openable"]
        result = self._record(
            crawled, previous, status="ok" if usable else "invalid_pdf",
            reason=None if usable else ("not_a_pdf" if not pdf["pdf_signature"] else "unopenable_pdf"),
            error=pdf["pdf_error"], sha256=sha256, downloaded_size=len(data), endpoint=endpoint,
            local_file=str(self._file_path(file_id).relative_to(self.dir)) if self.options.keep_files else None,
            flags=flags, **{k: pdf[k] for k in ("pdf_signature", "pdf_openable", "page_count", "encrypted", "pdf_lang")})
        self.log(f"[fetch] {result['status']} {crawled.get('folder_path')}/{crawled.get('name')} "
                 f"{len(data)} bytes, {pdf['page_count']} page(s)")
        return result

    def _record(self, crawled: dict, previous: dict | None, *, status: str, reason: str | None,
                error: str | None = None, **fields) -> dict:
        result = {
            "file_id": crawled["file_id"],
            "name": crawled.get("name"),
            "folder_path": crawled.get("folder_path"),
            "top_level_folder": crawled.get("top_level_folder"),
            "second_level_folder": crawled.get("second_level_folder"),
            "extension": crawled.get("extension"),
            "listed_size": crawled.get("size"),
            "created_time_ms": crawled.get("created_time_ms"),
            "created_at_ist": ms_to_ist(crawled.get("created_time_ms")),
            "modified_time_ms": crawled.get("modified_time_ms"),
            "modified_at_ist": ms_to_ist(crawled.get("modified_time_ms")),
            "status": status,
            "reason": reason,
            "error": error,
            "sha256": None, "downloaded_size": None, "endpoint": None, "local_file": None,
            "pdf_signature": None, "pdf_openable": None, "page_count": None, "encrypted": None,
            "pdf_lang": None, "flags": [], "http_status": None,
            "attempts": (previous or {}).get("attempts", 0) + 1,
            "fetched_at": utcnow_iso(),
        }
        result.update(fields)
        _write_json_atomic(self._result_path(crawled["file_id"]), result)
        return result

    def _finish(self, files, decisions, selected, results, counts, started, status, crawl_summary) -> dict:
        ordered = [results[fid] for fid in selected if fid in results]
        pending = [fid for fid in selected if fid not in results]
        failures = [r for r in ordered if r["status"] == "failed"]
        if status == "running":
            status = "complete" if not failures and not pending else "incomplete"
        by_status = Counter(r["status"] for r in ordered)
        summary = {
            "fetch_id": self.fetch_id,
            "crawl_id": self.options.crawl_id,
            "crawl_status": crawl_summary.get("status"),
            "status": status,
            # Every selected file ended with a result that is either a usable PDF
            # or a recorded invalid one. Failures and unreached files make it false.
            "complete": status == "complete",
            "started_at": started,
            "finished_at": utcnow_iso(),
            "options": asdict(self.options),
            "crawl_files": len(files),
            "selected": len(selected),
            "not_selected_by_reason": dict(Counter(d["reason"] for d in decisions if not d["selected"])),
            "selected_missing_created_time": sum(1 for d in decisions
                                                 if d["selected"] and "missing_created_time" in d["flags"]),
            "results": {
                "ok": by_status.get("ok", 0),
                "invalid_pdf": by_status.get("invalid_pdf", 0),
                "failed": by_status.get("failed", 0),
                "pending": len(pending),
                "failed_by_reason": dict(Counter(r["reason"] for r in failures)),
                "invalid_by_reason": dict(Counter(r["reason"] for r in ordered if r["status"] == "invalid_pdf")),
                "flagged": dict(Counter(flag for r in ordered for flag in r.get("flags") or [])),
            },
            "this_run": {"attempted": counts["attempted"], "reused": counts["from_cache"],
                         "skipped_attempts_exhausted": counts["attempts_exhausted"]},
            "distinct_sha256": len({r["sha256"] for r in ordered if r.get("sha256")}),
            "bytes_downloaded_total": sum(r.get("downloaded_size") or 0 for r in ordered),
        }
        _write_jsonl_atomic(self.dir / "fetched.jsonl", ordered)
        _write_jsonl_atomic(self.dir / "failures.jsonl", failures)
        _write_json_atomic(self.dir / "summary.json", summary)
        self.log(f"[fetch] {status}: {summary['results']['ok']} ok, {summary['results']['invalid_pdf']} invalid, "
                 f"{summary['results']['failed']} failed, {len(pending)} not reached, of {len(selected)} "
                 f"selected ({len(files)} crawled). Output: {self.dir}")
        return summary


def new_fetch_id() -> str:
    return "fetch-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def fetch(client, options: FetchOptions, *, fetch_id: str | None = None,
          crawl_root: Path = DEFAULT_CRAWL_ROOT, fetch_root: Path = DEFAULT_FETCH_ROOT,
          sleep: Callable[[float], None] | None = None, log: Callable[[str], None] = print) -> dict:
    """Run (or resume) one fetch of crawl `options.crawl_id`."""
    fetch_id = fetch_id or new_fetch_id()
    return Fetcher(Downloader(client, sleep=sleep), Path(crawl_root) / options.crawl_id,
                   Path(fetch_root) / fetch_id, options, fetch_id=fetch_id, log=log).run()
