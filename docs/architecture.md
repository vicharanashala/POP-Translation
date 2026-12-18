# Architecture

## High-level component map

```
┌──────────────────────────────────────────────────────────┐
│                     Clients / UI                         │
└────────────────────────┬─────────────────────────────────┘
                         │ HTTP (port 8032)
┌────────────────────────▼─────────────────────────────────┐
│                   FastAPI  pop_server.py                  │
│                                                           │
│  ┌─────────────┐                                         │
│  │  REST API   │                                         │
│  │  endpoints  │                                         │
│  └──────┬──────┘                                         │
│         └────────────────┐                               │
│                          │                               │
└──────────────────────────┼───────────────────────────────┘
                           │
          ┌────────────────▼────────────────┐
          │   Pipeline  (scripts/)          │
          │   run_pop_to_docx_…_docx.py     │
          │                                 │
          │   Stage 1: split_pdf            │
          │   Stage 2: translate (Gemini)   │
          │   Stage 3: inject_images        │
          │   Stage 4: convert_to_docx      │
          │   Stage 5: merge_docx           │
          └──────┬──────────────┬───────────┘
                 │              │
    ┌────────────▼──┐    ┌──────▼───────────────────┐
    │  Gemini API   │    │  Zoho WorkDrive           │
    │  (translate)  │    │  helpers/zoho_workdrive.py│
    └───────────────┘    └──────────────────────────-┘
```

## Module inventory

| File | Role |
|------|------|
| `pop_server.py` | Entry point; FastAPI app, all route handlers |
| `_job_ctl.py` | Thread-safe job cancellation primitives (Events, proc registry) |
| `scripts/run_pop_to_docx_updated_pagewise_docx.py` | Self-contained pipeline; also usable as a CLI |
| `helpers/zoho_workdrive.py` | Zoho WorkDrive REST client (CRUD, upload, download, token refresh) |
| `helpers/__init__.py` | Empty package marker |
| `prompts/page_to_pdf.txt` | Translation system prompt for Gemini |

---

## Storage layout

### Zoho WorkDrive (persistent)

```
<ZOHO_ROOT_FOLDER_ID>/
├── Data/
│   └── <State>/                         ← e.g. Karnataka
│       └── <Crop>/                      ← e.g. Ginger
│           └── <document>.pdf           ← source PDFs
│
└── Workdir/
    └── <State>/
        └── <Crop>/
            └── <document_stem>/
                └── final_output/
                    ├── <stem>_translated_pages_001_to_NNN.docx
                    └── audit_<stem>_audited.docx  ← optional reviewed version
```

### Local disk (temporary scratch, mounted volume)

```
/app/pop-data/                           ← Docker volume mount point
└── POP_Work/
    └── Workdir/
        └── <State>/<Crop>/<stem>/       ← created on job start, deleted when done
            ├── page_001/
            │   ├── page_001.pdf
            │   ├── translated.html
            │   ├── images/
            │   │   └── image_1.png
            │   └── final_with_images.html
            ├── page_002/ ...
            ├── pipeline_runtime.log
            ├── translation_summary.json
            ├── image_injection_summary.json
            ├── page_docx_summary.json
            └── final_output/
                ├── page_docx/
                │   ├── <stem>_page_001.docx
                │   └── ...
                └── <stem>_translated_pages_001_to_NNN.docx
```

> Local workdir is deleted after DOCX is uploaded to Zoho. The `pop-data/` directory is a Docker named volume so it survives container restarts during active long-running jobs.

---

## Thread safety model

| Resource | Guard |
|----------|-------|
| Zoho access token | `ZohoWorkDrive._lock` (threading.Lock) |
| Log file writes | `LOG_LOCK` (threading.Lock) in pipeline script |
| Job stdout capture | `_tl_stdout` (threading.local) — per-thread buffer |
