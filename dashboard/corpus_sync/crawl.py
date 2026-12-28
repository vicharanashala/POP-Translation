"""Stage 1 of the corpus sync: list the WorkDrive corpus, strictly.

What it produces, under fix/out/corpus_sync/crawls/<crawl_id>/:

    config.json            the root and options this crawl was started with
    listings/<id>.json     one COMPLETE folder listing per folder -- the resume
                           cache. Written only once every page of the folder
                           came back, so a file here is never half a folder.
    files.jsonl            every file found: id, name, type, extension, size,
                           created/modified time, parent id, folder path
    folders.jsonl          every folder met, with what happened to it
    skipped_folders.jsonl  folders deliberately not listed, and why
    failed_folders.jsonl   folders whose listing failed, and why
    summary.json           counts, and whether the crawl is COMPLETE

STRICT, unlike ZohoWorkDrive.list_folder(). That method stops at the first
non-200 page and returns what it has, so a rate-limited or failed folder looks
exactly like a short one. Here a folder is either listed in full or recorded as
failed, and any failure makes the whole crawl `incomplete` -- the later stages
must not read an incomplete crawl as "these are all the files there are", and
in particular must never infer that a file was deleted from its absence.

RETRIES. Every request goes through the client's own _get(), which already
throttles (0.15 s between requests), retries 429/502/503 honouring Retry-After,
retries connection failures and timeouts, and refreshes the token on a 401.
_get() hands back a 500 or 504 as-is, so this module retries those a few times
itself before giving up on the folder.

SCOPE: EVERYTHING under the corpus root. Every folder is listed, whatever its
name -- known state folders, unknown ones (Lakshadweep, Others, Temporary ...),
organisation folders and "Multiple Uses File" folders alike -- down to
--max-depth (default 10). Depth counts folders below the root: the root is 0, a
state folder 1, a crop or organisation folder 2. Unlike the September crawl
(two levels, Multiple Uses File skipped), nothing is left out by default.

A folder that is NOT inspected -- deeper than --max-depth, matching a
--skip-folder-pattern given for a trial run, failed, or not reached -- is
written down with its reason and makes the crawl `incomplete`. Only a folder
reached a second time by another path (`already_visited`) is not counted: it
was listed once already. Stages 3 and 4 refuse an incomplete crawl.

READ-ONLY. The only call made is a GET of a folder's listing. Nothing is
uploaded, moved, renamed or deleted, and no file is downloaded.
"""
from __future__ import annotations

import json
import os
import re
import time
from collections import Counter, deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

WD_BASE = "https://workdrive.zoho.in/api/v1"

# WorkDrive's page size for a folder listing. A page shorter than this is the
# last one, the same rule ZohoWorkDrive.list_folder uses.
PAGE_LIMIT = 50

# A folder holding more pages than this is treated as a pagination fault rather
# than listed forever: 1,000 pages is 50,000 entries in one folder, an order of
# magnitude past anything in the corpus.
MAX_PAGES = 1000

# Statuses _get() returns without retrying that are still worth another try.
SERVER_ERROR_STATUSES = frozenset({500, 504})
SERVER_ERROR_RETRIES = 3

# Deepest folder level listed by default. The corpus is three or four levels
# deep where it is deepest; 10 leaves room, and still bounds a folder loop.
DEFAULT_MAX_DEPTH = 10

# No folder is skipped by name by default: the whole corpus is discovered.
# (September skipped "Multiple Uses File" folders; they are now listed, and
# their files held for manual review in Stage 4 -- see MULTIPLE_USES_PATTERN.)
DEFAULT_SKIP_PATTERNS: tuple[str, ...] = ()

# "Multiple Uses File" (and its spelling variants): where WorkDrive users park
# extra copies of a document, in "Used in <State> <Crop>" sub-folders. Listed
# like any folder; Stage 4 never files their contents automatically.
MULTIPLE_USES_PATTERN = re.compile(r"^\s*multiple\s+uses?\s+files?\s*$", re.IGNORECASE)

# Skip reasons that do NOT leave anything uninspected.
INSPECTED_SKIP_REASONS = frozenset({"already_visited"})

DEFAULT_OUT_ROOT = Path(__file__).resolve().parents[2] / "fix" / "out" / "corpus_sync" / "crawls"


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ListingError(Exception):
    """A folder could not be listed in full. `reason` is a short machine-readable
    word for the summary; the message is for people."""

    def __init__(self, message: str, *, reason: str, status: int | None = None):
        super().__init__(message)
        self.reason = reason
        self.status = status


class AuthenticationError(ListingError):
    """WorkDrive did not accept the credentials -- a 401, or an error body that
    names the OAuth token or authentication. Unlike every other listing error
    this is not about one folder: every further request would fail the same way
    and, through the client, try to refresh the token again first. So the crawl
    stops here rather than moving on to the next folder.

    Only Zoho's short error ids are kept (`zoho_error_ids`), never the response
    body or any header, so nothing credential-like can reach the crawl files."""

    def __init__(self, message: str, *, status: int | None, zoho_error_ids: list[str]):
        super().__init__(message, reason="authentication_failed", status=status)
        self.zoho_error_ids = zoho_error_ids


class CrawlConfigError(Exception):
    """The crawl directory belongs to a different crawl (another root)."""


# An error title that means "these credentials were not accepted" rather than
# "you may not read this folder".
_AUTH_ERROR_TITLE = re.compile(r"oauth|token|unauthori[sz]ed|authenticat|credential", re.IGNORECASE)


def _zoho_errors(resp) -> tuple[list[str], bool]:
    """(error ids, any of them about authentication) from a WorkDrive error
    body, e.g. {"errors": [{"id": "F7003", "title": "Invalid OAuth Token"}]}.
    The ids are reduced to short alphanumeric codes; titles are only matched,
    never kept."""
    try:
        body = resp.json()
    except Exception:  # noqa: BLE001 -- an unreadable body has no error codes
        return [], False
    errors = body.get("errors") if isinstance(body, dict) else None
    if not isinstance(errors, list):
        return [], False
    ids, auth = [], False
    for err in errors:
        if not isinstance(err, dict):
            continue
        code = re.sub(r"[^A-Za-z0-9_.-]", "", str(err.get("id") or err.get("code") or ""))[:40]
        if code:
            ids.append(code)
        if _AUTH_ERROR_TITLE.search(str(err.get("title") or err.get("message") or "")):
            auth = True
    return ids, auth


def _int_or_none(value) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return None


def _extension(attrs: dict, name: str) -> str | None:
    """WorkDrive's `extn`, else the file name's suffix. Lower-case, no dot."""
    extn = (attrs.get("extn") or "").strip().lower().lstrip(".")
    if extn:
        return extn
    suffix = Path(name or "").suffix.lower().lstrip(".")
    return suffix or None


def parse_item(raw: dict, listed_parent_id: str) -> dict:
    """One entry of a listing page, reduced to the fields this sync keeps.

    The attribute names follow what helpers/zoho_workdrive.py already reads
    (`name`, `type`, `extn`, `storage_info.size_in_bytes`,
    `created_time_in_millisecond`) plus `modified_time_in_millisecond`,
    `parent_id` and `is_folder`. A value WorkDrive does not send is stored as
    None and counted in the summary, never guessed.
    """
    if not isinstance(raw, dict) or not raw.get("id"):
        raise ListingError(f"listing entry without an id: {str(raw)[:200]}", reason="malformed_response")
    attrs = raw.get("attributes") or {}
    name = attrs.get("name") or ""
    kind = attrs.get("type") or ""
    is_folder = attrs.get("is_folder") is True or kind == "folder"
    storage = attrs.get("storage_info") or {}
    size = storage.get("size_in_bytes", attrs.get("size"))
    return {
        "id": raw["id"],
        "name": name,
        "type": kind,
        "is_folder": is_folder,
        "size": _int_or_none(size),
        "extension": None if is_folder else _extension(attrs, name),
        "created_time_ms": _int_or_none(attrs.get("created_time_in_millisecond")),
        "modified_time_ms": _int_or_none(attrs.get("modified_time_in_millisecond")),
        # The listing's own parent id when it sends one; otherwise the folder we
        # listed, which is the parent by construction.
        "parent_id": attrs.get("parent_id") or listed_parent_id,
    }


class StrictLister:
    """Lists one folder completely, or raises ListingError.

    `client` is a helpers.zoho_workdrive.ZohoWorkDrive (or anything with the
    same `_get(url, **kwargs) -> response`). Only `_get` is ever called.
    """

    def __init__(self, client, *, server_error_retries: int = SERVER_ERROR_RETRIES,
                 sleep: Callable[[float], None] | None = None, max_pages: int = MAX_PAGES):
        self._client = client
        self._server_error_retries = server_error_retries
        # Looked up when called, not bound here, so a patched time.sleep applies.
        self._sleep = sleep or (lambda seconds: time.sleep(seconds))
        self._max_pages = max_pages
        self.pages_requested = 0

    def list_folder(self, folder_id: str) -> tuple[list[dict], int]:
        """(items, pages) for every entry of the folder, in listing order."""
        items: list[dict] = []
        seen: set[str] = set()
        offset = 0
        pages = 0
        while True:
            if pages >= self._max_pages:
                raise ListingError(
                    f"more than {self._max_pages} pages -- refusing to page further",
                    reason="too_many_pages")
            batch = self._get_page(folder_id, offset)
            pages += 1
            for raw in batch:
                item = parse_item(raw, folder_id)
                if item["id"] in seen:
                    # Offset paging over a folder that changed mid-listing can
                    # repeat or skip entries. A repeat is the visible half of
                    # that, so the listing is not trusted.
                    raise ListingError(
                        f"entry {item['id']} returned twice -- the folder changed while it was being listed",
                        reason="inconsistent_pagination")
                seen.add(item["id"])
                items.append(item)
            if len(batch) < PAGE_LIMIT:
                return items, pages
            offset += PAGE_LIMIT

    def _get_page(self, folder_id: str, offset: int) -> list:
        url = f"{WD_BASE}/files/{folder_id}/files"
        params = {"page[limit]": PAGE_LIMIT, "page[offset]": offset}
        server_errors = 0
        while True:
            self.pages_requested += 1
            try:
                resp = self._client._get(url, params=params, timeout=(10, 30))
            except Exception as e:  # noqa: BLE001 -- _get raises after its own retries
                raise ListingError(f"request failed at offset {offset}: {e.__class__.__name__}: {e}",
                                   reason="request_error") from e
            status = resp.status_code
            if status == 200:
                try:
                    body = resp.json()
                except ValueError as e:
                    raise ListingError(f"invalid JSON at offset {offset}", reason="malformed_response") from e
                data = body.get("data") if isinstance(body, dict) else None
                if not isinstance(data, list):
                    error_ids, is_auth = _zoho_errors(resp)
                    if is_auth:
                        raise AuthenticationError(
                            f"authentication rejected (HTTP 200 error body {error_ids}) at offset {offset}",
                            status=status, zoho_error_ids=error_ids)
                    raise ListingError(f"no `data` list in the response at offset {offset}",
                                       reason="malformed_response", status=status)
                return data
            # Checked before any retry: the client has already tried one token
            # refresh on a 401, and retrying here would only ask it to again.
            error_ids, is_auth = _zoho_errors(resp)
            if status == 401 or is_auth:
                raise AuthenticationError(
                    f"authentication rejected (HTTP {status}"
                    + (f", Zoho error {', '.join(error_ids)}" if error_ids else "") + f") at offset {offset}",
                    status=status, zoho_error_ids=error_ids)
            if status in SERVER_ERROR_STATUSES and server_errors < self._server_error_retries:
                server_errors += 1
                wait = min(5 * 2 ** (server_errors - 1), 60)
                print(f"[crawl] HTTP {status} listing {folder_id} at offset {offset} -- "
                      f"retrying in {wait}s ({server_errors}/{self._server_error_retries})", flush=True)
                self._sleep(wait)
                continue
            if status == 429:
                reason = "rate_limited"  # still 429 after _get's own Retry-After retries
            elif status >= 500:
                reason = "server_error"
            elif status == 403:
                # Not an authentication failure (those are caught above): the
                # credentials work, this one folder is not readable.
                reason = "forbidden"
            elif status == 404:
                reason = "not_found"
            else:
                reason = "http_error"
            raise ListingError(f"HTTP {status} at offset {offset}", reason=reason, status=status)


class ListingCache:
    """Complete folder listings on disk, one JSON file per folder id."""

    def __init__(self, crawl_dir: Path):
        self.dir = crawl_dir / "listings"

    def _path(self, folder_id: str) -> Path:
        return self.dir / (re.sub(r"[^A-Za-z0-9_.-]", "_", folder_id) + ".json")

    def load(self, folder_id: str) -> dict | None:
        """The cached listing, or None. A file that does not parse, or that is
        not a complete listing of THIS folder, is ignored and the folder is
        listed again -- a cache can only save calls, never change a result."""
        path = self._path(folder_id)
        if not path.exists():
            return None
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if (not isinstance(record, dict) or record.get("folder_id") != folder_id
                or record.get("complete") is not True or not isinstance(record.get("items"), list)):
            return None
        return record

    def save(self, folder_id: str, items: list[dict], pages: int) -> dict:
        record = {"folder_id": folder_id, "complete": True, "listed_at": utcnow_iso(),
                  "pages": pages, "items": items}
        _write_json_atomic(self._path(folder_id), record)
        return record


def _write_json_atomic(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _write_jsonl_atomic(path: Path, rows: Iterable[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


@dataclass
class CrawlOptions:
    root_folder_id: str
    max_depth: int = DEFAULT_MAX_DEPTH
    # For a trial run only: a folder matching one is recorded as skipped, and
    # the crawl is then incomplete.
    skip_patterns: tuple[str, ...] = DEFAULT_SKIP_PATTERNS
    # Ignore cached listings and list every folder again.
    refresh: bool = False


@dataclass
class _Folder:
    folder_id: str
    path_parts: list[str]
    depth: int
    parent_id: str | None
    name: str


class _StopCrawl(Exception):
    """Raised by _visit after recording an authentication failure, to end the
    crawl without requesting another folder."""


@dataclass
class _Outcome:
    folders: list[dict] = field(default_factory=list)
    files: list[dict] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)
    failed: list[dict] = field(default_factory=list)


class Crawler:
    def __init__(self, lister: StrictLister, crawl_dir: Path, options: CrawlOptions,
                 *, crawl_id: str | None = None, log: Callable[[str], None] = print):
        if options.max_depth < 0:
            raise ValueError("max_depth must be 0 or more")
        self.lister = lister
        self.dir = Path(crawl_dir)
        self.options = options
        self.crawl_id = crawl_id or self.dir.name
        self.cache = ListingCache(self.dir)
        self.log = log
        self._skip_res = [(p, re.compile(p, re.IGNORECASE)) for p in options.skip_patterns]

    # -- config -----------------------------------------------------------------

    def _check_config(self) -> None:
        """A crawl directory is tied to its root: resuming it against another
        root would mix two folders' listings into one result."""
        path = self.dir / "config.json"
        if path.exists():
            previous = json.loads(path.read_text(encoding="utf-8"))
            if previous.get("root_folder_id") != self.options.root_folder_id:
                raise CrawlConfigError(
                    f"{self.dir} is a crawl of root {previous.get('root_folder_id')!r}, "
                    f"not {self.options.root_folder_id!r} -- use another --crawl-id")
        _write_json_atomic(path, {"crawl_id": self.crawl_id, **asdict(self.options),
                                  "skip_patterns": list(self.options.skip_patterns),
                                  "written_at": utcnow_iso()})

    # -- scope ------------------------------------------------------------------

    def _skip_reason(self, name: str, depth: int) -> str | None:
        """Why a folder at `depth` is not listed, or None to list it."""
        for pattern, regex in self._skip_res:
            if regex.search(name or ""):
                return f"skip_pattern:{pattern}"
        if depth > self.options.max_depth:
            return "max_depth"
        return None

    # -- the crawl ----------------------------------------------------------------

    def run(self) -> dict:
        self._check_config()
        started = utcnow_iso()
        pages_before = self.lister.pages_requested
        out = _Outcome()
        counts = Counter()
        listed_times: list[str] = []
        visited: set[str] = set()
        queue: deque[_Folder] = deque([_Folder(self.options.root_folder_id, [], 0, None, "")])
        status = "running"
        try:
            while queue:
                # Peeked, and removed only once its results are recorded: a
                # crawl interrupted mid-folder still lists that folder as
                # pending, and records none of its entries.
                folder = queue[0]
                self._visit(folder, queue, visited, out, counts, listed_times)
                queue.popleft()
            status = "complete" if not out.failed and not not_inspected_skips(out.skipped) else "incomplete"
        except _StopCrawl:
            # The folder at the head is already recorded as failed; everything
            # behind it is recorded as pending by _finish.
            queue.popleft()
            status = "auth_failed"
            self.log("[crawl] STOPPED: WorkDrive rejected the credentials. No further folder was "
                     "requested. Check the Zoho settings, then rerun with the same --crawl-id to resume.")
        except KeyboardInterrupt:
            status = "interrupted"
            self.log("[crawl] interrupted -- writing what was crawled; rerun with the same --crawl-id to resume")
        except Exception as e:  # noqa: BLE001 -- recorded, then re-raised below
            status = "error"
            counts["unexpected_error"] += 1
            out.failed.append({"folder_id": None, "path": None, "reason": "unexpected_error",
                               "error": f"{e.__class__.__name__}: {e}"})
            self._finish(out, counts, listed_times, queue, started, status, pages_before)
            raise
        return self._finish(out, counts, listed_times, queue, started, status, pages_before)

    def _visit(self, folder: _Folder, queue, visited, out: _Outcome, counts: Counter, listed_times) -> None:
        path = "/".join(folder.path_parts)
        base = {"folder_id": folder.folder_id, "name": folder.name, "path": path,
                "path_parts": folder.path_parts, "depth": folder.depth, "parent_id": folder.parent_id}
        if folder.folder_id in visited:
            # A folder reachable twice (a shortcut, or a listing that moved) is
            # listed once; the second sighting is recorded, not followed.
            row = {**base, "status": "skipped", "reason": "already_visited"}
            out.folders.append(row)
            out.skipped.append(row)
            return

        record = None if self.options.refresh else self.cache.load(folder.folder_id)
        source = "cache"
        if record is None:
            source = "zoho"
            try:
                items, pages = self.lister.list_folder(folder.folder_id)
            except ListingError as e:
                row = {**base, "status": "failed", "reason": e.reason, "http_status": e.status,
                       "error": str(e), "failed_at": utcnow_iso()}
                if isinstance(e, AuthenticationError):
                    row["zoho_error_ids"] = e.zoho_error_ids
                visited.add(folder.folder_id)
                out.folders.append(row)
                out.failed.append(row)
                self.log(f"[crawl] FAILED {path or '<root>'}: {e}")
                if isinstance(e, AuthenticationError):
                    raise _StopCrawl from e
                return
            record = self.cache.save(folder.folder_id, items, pages)

        # Everything below is built locally and committed at the end, so an
        # interruption part-way leaves no half-recorded folder behind.
        children: list[_Folder] = []
        skipped: list[dict] = []
        file_rows: list[dict] = []
        for item in record["items"]:
            if item["is_folder"]:
                child = _Folder(item["id"], folder.path_parts + [item["name"]], folder.depth + 1,
                                folder.folder_id, item["name"])
                reason = self._skip_reason(child.name, child.depth)
                if reason:
                    skipped.append({"folder_id": child.folder_id, "name": child.name,
                                    "path": "/".join(child.path_parts), "path_parts": child.path_parts,
                                    "depth": child.depth, "parent_id": child.parent_id,
                                    "status": "skipped", "reason": reason})
                else:
                    children.append(child)
                continue
            file_rows.append({
                "file_id": item["id"],
                "name": item["name"],
                "type": item["type"],
                "extension": item["extension"],
                "size": item["size"],
                "created_time_ms": item["created_time_ms"],
                "modified_time_ms": item["modified_time_ms"],
                "parent_id": item["parent_id"],
                "folder_id": folder.folder_id,
                "folder_path": path,
                "path_parts": folder.path_parts,
                "depth": folder.depth,
                # The September layout: <state>/<crop or organisation>/<file>.
                # Read off the path here so the plan stage does not have to.
                "top_level_folder": folder.path_parts[0] if len(folder.path_parts) >= 1 else None,
                "second_level_folder": folder.path_parts[1] if len(folder.path_parts) >= 2 else None,
                "listed_at": record["listed_at"],
            })

        visited.add(folder.folder_id)
        counts["listed_from_" + source] += 1
        listed_times.append(record["listed_at"])
        out.folders.append({**base, "status": "listed", "source": source, "pages": record["pages"],
                            "items": len(record["items"]), "files": len(file_rows),
                            "subfolders": len(children) + len(skipped),
                            "listed_at": record["listed_at"]})
        out.folders.extend(skipped)
        out.skipped.extend(skipped)
        out.files.extend(file_rows)
        queue.extend(children)
        self.log(f"[crawl] {'cached' if source == 'cache' else 'listed'} {path or '<root>'}: "
                 f"{len(file_rows)} file(s), {len(children) + len(skipped)} folder(s)")

    def _finish(self, out: _Outcome, counts: Counter, listed_times, queue, started, status, pages_before) -> dict:
        # Folders still queued when the run stopped were never listed. They are
        # written down so an interrupted crawl says exactly what it is missing.
        pending = [{"folder_id": f.folder_id, "name": f.name, "path": "/".join(f.path_parts),
                    "path_parts": f.path_parts, "depth": f.depth, "parent_id": f.parent_id,
                    "status": "pending"} for f in queue]
        if status == "complete" and pending:
            status = "incomplete"
        out.folders.extend(pending)

        files = out.files
        summary = {
            "crawl_id": self.crawl_id,
            "root_folder_id": self.options.root_folder_id,
            "status": status,
            # The one field later stages check. Only a crawl that listed every
            # folder under the root is complete: a folder skipped (by depth or
            # pattern), failed or not reached counts against it.
            "complete": status == "complete",
            # Set when the crawl ended early on purpose rather than finishing.
            "stopped_reason": "authentication_failed" if status == "auth_failed" else None,
            "authentication_failure": next(
                ({k: r.get(k) for k in ("folder_id", "path", "http_status", "zoho_error_ids", "error", "failed_at")}
                 for r in out.failed if r.get("reason") == "authentication_failed"), None),
            "started_at": started,
            "finished_at": utcnow_iso(),
            "options": {**asdict(self.options), "skip_patterns": list(self.options.skip_patterns)},
            "folders": {
                "listed_from_zoho": counts["listed_from_zoho"],
                "listed_from_cache": counts["listed_from_cache"],
                "skipped": len(out.skipped),
                "failed": len(out.failed),
                "pending": len(pending),
                # Skipped (except already_visited), failed and pending: every
                # folder whose contents this crawl does not hold.
                "not_inspected": len(not_inspected_skips(out.skipped)) + len(out.failed) + len(pending),
                "skipped_by_reason": dict(Counter(r["reason"] for r in out.skipped)),
                "failed_by_reason": dict(Counter(r["reason"] for r in out.failed)),
            },
            "files": {
                "total": len(files),
                "by_extension": dict(Counter(f["extension"] or "" for f in files).most_common()),
                "by_top_level_folder": dict(Counter(f["top_level_folder"] or "" for f in files).most_common()),
                # Non-zero here on a real crawl means WorkDrive names an
                # attribute differently from what parse_item expects.
                "missing_size": sum(1 for f in files if f["size"] is None),
                "missing_created_time": sum(1 for f in files if f["created_time_ms"] is None),
                "missing_modified_time": sum(1 for f in files if f["modified_time_ms"] is None),
                "missing_extension": sum(1 for f in files if not f["extension"]),
            },
            "pages_requested_this_run": self.lister.pages_requested - pages_before,
            "listings_oldest": min(listed_times) if listed_times else None,
            "listings_newest": max(listed_times) if listed_times else None,
        }
        _write_jsonl_atomic(self.dir / "files.jsonl", files)
        _write_jsonl_atomic(self.dir / "folders.jsonl", out.folders)
        _write_jsonl_atomic(self.dir / "skipped_folders.jsonl", out.skipped)
        _write_jsonl_atomic(self.dir / "failed_folders.jsonl", out.failed)
        _write_json_atomic(self.dir / "summary.json", summary)
        self.log(f"[crawl] {status}: {summary['folders']['listed_from_zoho']} folder(s) listed, "
                 f"{summary['folders']['listed_from_cache']} from cache, {len(out.skipped)} skipped, "
                 f"{len(out.failed)} failed, {len(pending)} not reached; {len(files)} file(s). "
                 f"Output: {self.dir}")
        return summary


def not_inspected_skips(skipped: list[dict]) -> list[dict]:
    """The skipped folders whose contents were never listed."""
    return [r for r in skipped if r.get("reason") not in INSPECTED_SKIP_REASONS]


def new_crawl_id() -> str:
    return "crawl-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def crawl(client, options: CrawlOptions, *, crawl_id: str | None = None,
          out_root: Path = DEFAULT_OUT_ROOT, sleep: Callable[[float], None] | None = None,
          log: Callable[[str], None] = print) -> dict:
    """Run (or resume) one crawl. Resume by passing the same crawl_id."""
    crawl_id = crawl_id or new_crawl_id()
    lister = StrictLister(client, sleep=sleep)
    return Crawler(lister, Path(out_root) / crawl_id, options, crawl_id=crawl_id, log=log).run()
