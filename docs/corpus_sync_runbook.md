# POP corpus sync: runbook

For the person who runs the corpus migration against real data (Aryan). It
covers what the tool does, what it needs, the order of commands, and what is
still undecided.

> **Status.** None of this has been run against real Zoho data, staging or
> production. Every stage is tested only against a fake WorkDrive and an
> in-memory database (`tests/test_corpus_sync_*.py`, kept local). Run it on
> staging first, end to end, before any production step.

## 1. What it does

| Stage | Command | Touches | Writes |
|---|---|---|---|
| 1 Crawl | `crawl` | WorkDrive, read-only listings | local files |
| 2 Fetch | `fetch` | WorkDrive, read-only downloads | local files (PDFs, hashes) |
| – Reports | `report` | local files | local files |
| 3+4 Map and compare | `map`, `compare` | database, read-only login | local files |
| 5 Plan | `plan` | local files | local files |
| 5 Dry-run | `apply` (no `--execute`) | database, read-only login | local files |
| 5 Apply | `apply --execute` | database, **write login** | `pop_unique_documents`, `pop_documents` |
| 5 Verify | `verify` | database, read-only login | local files |

All output is under `fix/out/corpus_sync/` (gitignored): `crawls/`,
`fetches/`, `reports/`, `plans/<plan_id>/runs/<run_id>/`.

### Where the PDFs live

The application keeps POP files in **Zoho WorkDrive, not in MongoDB**. A
document (`pop_unique_documents`) names its file by `representative_file_id`
and `shareable_link`. Each physical copy is a `duplicate_links` entry, and
each placement (`pop_documents`) has `source_key` set to the copy's Zoho file
id. The September load (`dashboard/migrate_from_corpus.py`) referenced the
corpus files **where they are**.

`apply` does the same. A new document and placement point at the corpus
file's own Zoho file id. Nothing is uploaded, copied, moved or changed in
WorkDrive. The downloaded bytes are used only to compute the sha256, check the
PDF and count its pages. They are never stored in the database. This needs
your confirmation (decision D2 below).

## 2. Settings

Names only; never put values in a document or a ticket. Each is read from the
environment first, then from this repository's `.env`, and only the names a
command needs are read.

| Setting | Used by | What it is |
|---|---|---|
| `ZOHO_CLIENT_ID`, `ZOHO_CLIENT_SECRET`, `ZOHO_REFRESH_TOKEN` | crawl, fetch | the server's own WorkDrive credentials (`helpers/zoho_workdrive.py`) |
| `ZOHO_CORPUS_FOLDER_ID` | crawl (default `--root`), map, compare | the corpus root ("Repository of Advisories - POP Bank"); map/compare refuse a crawl from any other folder |
| `CORPUS_SYNC_DB_URL`, `CORPUS_SYNC_DB_NAME` | `--staging`, staging dry-run | a **read-only** staging login; refused if it can write, and refused for production |
| `CORPUS_SYNC_PROD_RO_DB_URL`, `CORPUS_SYNC_PROD_RO_DB_NAME` | `--production-readonly`, production dry-run | a **read-only** production login; refused if it can write anything, and only for the production database itself |
| `CORPUS_SYNC_WRITE_DB_URL`, `CORPUS_SYNC_WRITE_DB_NAME` | `apply --execute` only | the login that writes; used for nothing else |
| `PROD_DB_NAME`, `PROD_DB_URL` | every database command | how production is recognised (default name `pop_dashboard`); the application's existing names |
| `CROP_MASTER_DB_NAME`, `CROP_MASTER_COLLECTION`, `ORG_MASTER_COLLECTION` | production modes (optional) | where production keeps the masters; default `agriai.crop_master` and `agriai.organizations`, as in `dashboard/config.py` |

The application's own `STAGING_DB_URL` and `PROD_DB_URL` logins are **never**
used to connect.

### Accounts to create

1. **Staging, read-only**: MongoDB role `read` on the staging database. Atlas
   IP access is needed from wherever it runs.
2. **Production, read-only**: role `read` on the production dashboard database
   and on `agriai` (for `crop_master` and `organizations`). No other role:
   `connectionStatus` is checked and any non-read privilege is refused.
3. **Write, one per target**: `readWrite` on that target's dashboard database
   only. Read on `agriai` is enough for the masters, which are never written.
   Create it for the migration window and remove it afterwards.

## 3. Decisions still open

`apply` does only what these do not affect. Everything that depends on them is
left out of the plan (listed in `excluded.jsonl`) and is never written.

| # | Question | Until decided |
|---|---|---|
| D1 | **Placement model for several copies in one folder.** September made one placement per file per folder, so two copies in one folder became two placements. The upload path makes one placement per (document, state, folder). | Same-folder copies (`D copy_of_existing_placement`, `copy_of_new_document_same_folder`) are excluded: `decision_same_folder_copies`. |
| D2 | **Reference in place vs copy into the dashboard's upload folder.** Evidence (September, the copy-link model) says reference in place. | `apply` references in place. Confirm before the first staging run. |
| D3 | **Moved files.** POP records the file id under its old folder, and it now sits elsewhere. Add a new placement and keep the old one, or re-point the old one? Re-pointing overwrites an existing record. | Excluded: `decision_moved_files`. |
| D4 | **New documents' metadata.** Language (September inferred it from the state with `language_source="state"`), collection date (from the Zoho created date), and the manual fields. | New documents get `language: null`, `language_source: null` and empty manual fields. `num_pages` comes from the fetch. Confirm this is acceptable for translation and the dashboard. |
| D5 | **Non-PDF files.** September loaded every format; the fetch hashes PDFs only. | Non-PDFs are E (manual review), never migrated. |
| D6 | **Production window.** Pause uploads and merges during `apply`? Who takes the backup, and how? | `apply` is safe against concurrent uploads of the same bytes (the unique sha256, display_id and row_id indexes) but cannot see a merge in progress. Pausing is recommended. |
| D7 | **Deeper files and Multiple Uses File folders** (about 7,000 in September). | Held for manual review (E); never filed automatically. |

## 4. The workflow

Run every step on **staging** first. Each command exits 0 on success, 2 when
the result is incomplete, and 4 when it refused to run.

```sh
PY=".venv/Scripts/python.exe -m dashboard.corpus_sync"   # .venv/bin/python on Linux

# 1. Crawl the whole corpus (read-only). Resume with the same --crawl-id.
$PY crawl --crawl-id crawl-2027-01
#    Must end "complete". If folders were too deep, re-run with --max-depth 15.
$PY report --crawl-id crawl-2027-01          # check folders_not_inspected.csv is empty

# 2. Download, hash and check every PDF (read-only). Resume with the same --fetch-id.
$PY fetch --crawl-id crawl-2027-01 --fetch-id fetch-2027-01
#    Must end "complete": the plan refuses an incomplete fetch.

# 3+4. Compare with the target catalogue (read-only).
$PY compare --crawl-id crawl-2027-01 --fetch-id fetch-2027-01 --staging --report-id cmp-staging-1
#    production:  ... --production-readonly --report-id cmp-prod-1

# Review (people, not the tool):
#   unmapped_folders.csv   fill override_* with EXISTING ids, re-run compare with
#                          --mapping-overrides <the reviewed file>
#   E_manual_review.csv    decide by hand; the tool never migrates these
#   F_failed.csv           fix the cause, re-fetch, re-compare
#   comparison.md          totals; "If applied" is what a plan would contain

# 5a. Plan: local files only. Prints the plan hash.
$PY plan --report-id cmp-staging-1 --plan-id plan-staging-1

# 5b. Dry-run: read-only; lists every record it would create or reuse, with provisional ids.
$PY apply --plan-id plan-staging-1 --target staging
#    Read plans/plan-staging-1/runs/<dryrun-...>/journal.jsonl.

# 5c. Apply (staging).
$PY apply --plan-id plan-staging-1 --target staging --execute --plan-hash <hash>

# 5d. Verify against a fresh read-only snapshot.
$PY verify --plan-id plan-staging-1 --run-id <apply-...> --staging

# 5e. Compare again: every applied file should now be C, and a new plan empty.
$PY compare --crawl-id crawl-2027-01 --fetch-id fetch-2027-01 --staging --report-id cmp-staging-2
```

### Production

Only after staging has been applied, verified and checked in the dashboard,
and decisions D1 to D7 are settled:

1. Crawl and fetch again, or reuse a recent complete crawl and fetch.
2. `compare ... --production-readonly`, review, then `plan`.
3. `apply --target production` as a dry-run, through the read-only production
   login. Review the journal.
4. **Backup.** Take an Atlas snapshot (or `mongodump` of `pop_unique_documents`
   and `pop_documents`) of the production database. Note its id.
5. Pause uploads and merges (D6).
6. Apply:
   ```sh
   $PY apply --plan-id <plan> --target production --execute \
       --plan-hash <hash> --confirm-production <production database name> --backup-ref <snapshot id>
   ```
   It refuses unless all three confirmations match. It also refuses unless
   `CORPUS_SYNC_WRITE_DB_NAME` is the production database, and unless that
   database has the unique indexes `uq_display_id`, `uq_sha256` and
   `uq_row_id`.
7. `verify --production-readonly`, then compare again (step 5e).
8. Resume uploads. Remove the write login.

## 5. What apply does, and does not do

| Comparison category | apply |
|---|---|
| **A** new bytes | creates one document (next free ANNAM number) and one placement for the file |
| **D** copy of a new document in **another** folder | one more placement on that new document |
| **B** known bytes, not filed here, file not recorded | one placement on the existing document |
| B moved file | excluded until D3 |
| D same-folder copy, D copy of an existing placement | excluded until D1 |
| **C** already catalogued | nothing to do |
| **E** manual review (unmapped folder, held deeper or Multiple Uses file, conflicts, non-PDF, pending upload) | never |
| **F** failed download or invalid PDF | never |

Every write is checked live first:
- **Document.** It is found by sha256, own or merged, before one is created.
  The unique sha256 index makes a racing writer's document the one that is
  joined.
- **Placement.** One is created only if the document has no placement in that
  (state, folder) yet. If the file is already catalogued somewhere else, the
  item fails instead.
- **Masters.** A state, crop or organisation must exist in the target's master
  (production: `agriai.*`), or the item fails. None is ever created.
- **What it can write.** Writes go through a guard that allows exactly two
  inserts (a document, a placement) and the three `link_placement` updates on
  a document. It refuses deletes, replaces, many-document updates, bulk
  writes, drops, `$unset`, and any `$set` other than `updated_at`. **Nothing
  existing is overwritten.** An existing document only gains the new placement
  in `main_row_ids` and the new file in `duplicate_links`.
- **Ids.** Records are built with the application's own helpers
  (`models.new_unique_document`, `new_document`, `link_placement`,
  `new_copy_link`, `display_id.free_display_ids` and `free_row_ids`).

**Audit.** Each run has `run.json` (target, database, plan hash, backup
reference, outcome counts, `verified`) and `journal.jsonl`, with one line per
item: what happened (`created`, `already_done`, `completed_link`, `skipped`,
`failed`, `blocked`, or `would_*` in a dry-run), the document id and ANNAM
number, the POP number, and the error. A run is not `verified` until `verify`
says so.

## 6. Interruptions, failures and rollback

- **Interrupted or crashed run.** Run the same command again with the same
  plan. Done items come back `already_done`. A placement inserted but not yet
  linked is finished (`completed_link`). Nothing is created twice.
- **Failed items** are listed in the journal with the reason. Most mean "the
  database changed since the plan": compare again, plan again.
- **Blocked items** are copies whose new document failed. They run once that
  item succeeds.
- **Rollback.** The tool has **no delete or undo**, by design. To undo a run:
  - **Production, whole run:** restore the backup taken in step 4. Any upload
    made since the snapshot is lost by a restore, which is why uploads are
    paused (D6).
  - **Targeted:** every created record is in the journal. `document: created`
    names documents the run made; `row_id` names placements it made.
    Undoing them means deleting those placements and documents and pulling the
    added entries from reused documents' `main_row_ids` and `duplicate_links`.
    No script exists for this. If one is needed, write and review it for the
    specific run rather than keep a delete path in this tool.

## 7. Not done

- Live re-check that each referenced Zoho file still exists at apply time.
  The crawl saw it; step 5e re-checks by comparing again.
- Decisions D1 to D7.
- Any run against real data.
