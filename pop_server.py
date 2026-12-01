from dotenv import load_dotenv
load_dotenv()
import sys
import threading
import time as _time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import List, Optional

import requests as _requests
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from helpers.service_key import ServiceKeyMiddleware, configured_keys

# ---------------------------------------------------------------------------
# Thread-local stdout capture: routes print() output per job thread
# ---------------------------------------------------------------------------

_tl_stdout = threading.local()
_real_stdout = sys.stdout


class _ThreadLocalStdout:
    def write(self, s: str):
        buf = getattr(_tl_stdout, "buf", None)
        if buf is not None:
            buf.append(s)
        else:
            _real_stdout.write(s)

    def flush(self):
        if getattr(_tl_stdout, "buf", None) is None:
            _real_stdout.flush()

    def __getattr__(self, name):
        return getattr(_real_stdout, name)


sys.stdout = _ThreadLocalStdout()

# ---------------------------------------------------------------------------
# Pipeline imports
# ---------------------------------------------------------------------------

sys.path.insert(0, str(Path(__file__).parent / "scripts"))

import run_pop_to_docx_updated_pagewise_docx as _pop_script  # noqa: E402

# ---------------------------------------------------------------------------
# LLM provider — chosen once at startup from LLM_PROVIDER ("gemini" or
# "minimax", default "gemini"). Architecture/prompts are shared; only the
# model call inside the pipeline script differs per provider.
# ---------------------------------------------------------------------------

LLM_PROVIDER = _pop_script.resolve_provider()
DEFAULT_MODEL = _pop_script.DEFAULT_MODELS[LLM_PROVIDER]
LLM_API_KEY_ENV = "MINIMAX_API_KEY" if LLM_PROVIDER == "minimax" else "GEMINI_API_KEY"

# ---------------------------------------------------------------------------
# Paths — POP_WORK / Workdir is local scratch; all persistent data lives in Zoho
# ---------------------------------------------------------------------------

POP_DATA = Path(__file__).resolve().parent / "pop-data"
POP_WORK = POP_DATA / "POP_Work"
PROMPT_FILE = Path(__file__).resolve().parent / "prompts" / "page_to_pdf.txt"

# ---------------------------------------------------------------------------
# Zoho WorkDrive singleton
# ---------------------------------------------------------------------------

_zoho_instance = None
_zoho_lock = threading.Lock()


def _get_zoho():
    global _zoho_instance
    if _zoho_instance is None:
        with _zoho_lock:
            if _zoho_instance is None:
                from helpers.zoho_workdrive import ZohoWorkDrive
                _zoho_instance = ZohoWorkDrive()
    return _zoho_instance


# ---------------------------------------------------------------------------
# Path validation for Zoho paths (no traversal, no absolute)
# ---------------------------------------------------------------------------


def _validate_zoho_path(path: str) -> str:
    if not path:
        raise ValueError("empty path")
    if path.startswith("/"):
        raise ValueError(f"absolute paths not allowed: {path!r}")
    for part in path.split("/"):
        if part == "..":
            raise ValueError(f"path traversal not allowed: {path!r}")
        if "\x00" in part:
            raise ValueError(f"null bytes not allowed: {path!r}")
    return path


# ---------------------------------------------------------------------------
# Zoho tree builder with 60-second TTL cache
# ---------------------------------------------------------------------------

_tree_cache: dict = {"data": None, "workdir": None, "ts_data": 0.0, "ts_workdir": 0.0}
_TREE_TTL = 60.0


def _build_zoho_tree(zoho_path: str) -> dict:
    """Recursively build a tree dict from a Zoho folder path."""
    zwd = _get_zoho()

    def _node(folder_id: str, name: str, path: str) -> dict:
        children = []
        for item in sorted(zwd.list_folder(folder_id), key=lambda x: x["name"]):
            child_path = f"{path}/{item['name']}"
            if item["type"] == "folder":
                children.append(_node(item["id"], item["name"], child_path))
            else:
                children.append({
                    "name": item["name"],
                    "path": child_path,
                    "type": "file",
                    "size": item.get("size", 0),
                })
        return {"name": name, "path": path, "type": "directory", "children": children}

    result = zwd.resolve_path(zoho_path)
    root_name = zoho_path.rsplit("/", 1)[-1]
    if result is None:
        return {"name": root_name, "path": zoho_path, "type": "directory", "children": []}
    folder_id, _ = result
    return _node(folder_id, root_name, zoho_path)


def _cached_workdir_tree() -> dict:
    now = _time.monotonic()
    if _tree_cache["workdir"] is not None and now - _tree_cache["ts_workdir"] < _TREE_TTL:
        return _tree_cache["workdir"]
    result = _build_zoho_tree("Workdir")
    _tree_cache["workdir"] = result
    _tree_cache["ts_workdir"] = now
    return result


def _invalidate_workdir_cache():
    _tree_cache["workdir"] = None
    _tree_cache["ts_workdir"] = 0.0


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class PopRequest(BaseModel):
    state: str
    crop: str
    docs: Optional[List[str]] = None  # PDF filenames; None = all in Data/<state>/<crop>/
    concurrency: int = 1
    overwrite: bool = False
    skip_translation: bool = False
    skip_image_injection: bool = False
    model: str = DEFAULT_MODEL
    max_retries: int = 5
    retry_wait_seconds: int = 15
    disable_google_search: bool = False


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(app: FastAPI):
    (POP_WORK / "Workdir").mkdir(parents=True, exist_ok=True)
    try:
        _get_zoho()
    except Exception as e:
        print(f"[WARN] Zoho WorkDrive init failed at startup: {e}")
    try:
        from dashboard.db import init_db
        init_db()
    except Exception as e:
        print(f"[WARN] dashboard DB init failed at startup: {e}")
    from dashboard.routes_translation import start_batch_poller
    start_batch_poller()  # Gemini batches submitted before a restart are still collected
    yield


app = FastAPI(title="POP Translation Server", lifespan=lifespan, docs_url="/api-docs", redoc_url="/api-redoc")
# The shared-secret gate (helpers/service_key.py). Added BEFORE the CORS
# middleware so CORS stays the outer layer and preflights are answered as ever.
# A set-but-weak POP_SERVICE_KEY raises here, on purpose: refuse to start
# rather than run behind a gate that accepts a guessable key.
_SERVICE_KEYS = configured_keys()
if _SERVICE_KEYS:
    app.add_middleware(ServiceKeyMiddleware, keys=_SERVICE_KEYS)
else:
    print("[WARN] POP_SERVICE_KEY is not set -- every request is accepted without a service key")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    # So the frontend can read a download's real name (and size/range).
    expose_headers=["Content-Disposition", "Content-Length", "Content-Range", "Accept-Ranges"],
)

# ---------------------------------------------------------------------------
# Dashboard — document management + CRUD, new/separate from the translation
# pipeline above. Lives entirely in dashboard/*, wired in here with a single
# include_router call per router. See docs/dashboard_backend_plan.md.
# ---------------------------------------------------------------------------
from helpers.http_headers import content_disposition  # noqa: E402
from dashboard.routes_documents import router as _dashboard_documents_router
from dashboard.routes_uploads import router as _dashboard_uploads_router
from dashboard.routes_translation import router as _dashboard_translation_router
from dashboard.routes_merge import router as _dashboard_merge_router
from dashboard.routes_files import router as _dashboard_files_router
from dashboard.events import router as _dashboard_events_router
from dashboard.routes_access import router as _dashboard_access_router

app.include_router(_dashboard_documents_router, prefix="/dashboard", tags=["dashboard"])
app.include_router(_dashboard_uploads_router, prefix="/dashboard", tags=["dashboard"])
app.include_router(_dashboard_translation_router, prefix="/dashboard", tags=["dashboard"])
app.include_router(_dashboard_merge_router, prefix="/dashboard", tags=["dashboard"])
app.include_router(_dashboard_files_router, prefix="/dashboard", tags=["dashboard"])
app.include_router(_dashboard_events_router, prefix="/dashboard", tags=["dashboard"])
app.include_router(_dashboard_access_router, prefix="/dashboard", tags=["dashboard"])
# No dedup router: this schema has no embeddings and no duplicate-review flow.
# Duplicates are expected in the main table and grouping them is a later job.


@app.exception_handler(_requests.exceptions.RetryError)
@app.exception_handler(_requests.exceptions.ConnectionError)
async def zoho_unavailable(request, exc):
    return JSONResponse(
        status_code=503,
        content={"detail": f"Zoho WorkDrive unavailable: {exc}"},
    )


# Health
@app.get("/")
def health():
    return {"status": "ok", "service": "pop-server"}


@app.get("/test-zoho")
def test_zoho():
    """End-to-end Zoho connectivity test: creates a temp file, verifies it exists, then deletes it."""
    zwd = _get_zoho()
    test_path = "Data/_zoho_test_"
    test_filename = "_pop_connectivity_test_.txt"
    results: dict = {}

    try:
        parent_id = zwd.ensure_path(test_path)
        results["ensure_path"] = "ok"
    except Exception as e:
        return {"status": "error", "step": "ensure_path", "error": str(e)}

    try:
        file_id = zwd.upload_file(test_filename, b"ping", parent_id)
        results["upload"] = "ok" if file_id else "uploaded_but_no_id"
    except Exception as e:
        return {"status": "error", "step": "upload", "error": str(e), "results": results}

    try:
        found = zwd.find_child(parent_id, test_filename)
        results["find_after_upload"] = "ok" if found else "not_found"
    except Exception as e:
        results["find_after_upload"] = f"error: {e}"

    try:
        resolve_result = zwd.resolve_path(f"{test_path}/{test_filename}")
        results["resolve_path"] = "ok" if resolve_result else "not_found"
        resolved_id = resolve_result[0] if resolve_result else (file_id or "")
    except Exception as e:
        results["resolve_path"] = f"error: {e}"
        resolved_id = file_id or ""

    try:
        ok = zwd.delete(resolved_id) if resolved_id else False
        results["delete"] = "ok" if ok else "failed"
    except Exception as e:
        results["delete"] = f"error: {e}"

    try:
        folder_result = zwd.resolve_path(test_path)
        if folder_result:
            zwd.delete(folder_result[0])
        results["cleanup_folder"] = "ok"
    except Exception as e:
        results["cleanup_folder"] = f"error: {e}"

    all_ok = all(v in ("ok", "uploaded_but_no_id") for v in results.values())
    return {"status": "ok" if all_ok else "partial", "results": results}


# ---------------------------------------------------------------------------
# Data browsing
# ---------------------------------------------------------------------------


@app.get("/output/tree")
def output_tree():
    return _cached_workdir_tree()


# ---------------------------------------------------------------------------
# File operations
# ---------------------------------------------------------------------------


@app.get("/download/{path:path}")
def download_file(path: str):
    try:
        _validate_zoho_path(path)
    except ValueError as e:
        raise HTTPException(400, str(e))
    zwd = _get_zoho()
    result = zwd.resolve_path(path)
    if result is None:
        raise HTTPException(404, "File not found")
    file_id, ftype = result
    if ftype == "folder":
        raise HTTPException(400, "Path is a folder, not a file")
    filename = path.rsplit("/", 1)[-1]

    def _stream():
        resp = zwd.download_file_stream(file_id)
        try:
            for chunk in resp.iter_content(chunk_size=1 << 20):
                yield chunk
        finally:
            resp.close()

    return StreamingResponse(
        _stream(),
        media_type="application/octet-stream",
        headers={"Content-Disposition": content_disposition(filename)},
    )
