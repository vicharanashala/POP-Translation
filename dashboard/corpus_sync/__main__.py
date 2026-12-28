"""Command line for the corpus sync.

    python -m dashboard.corpus_sync crawl  --root <folder id> [--max-depth 10] [--crawl-id ID]
    python -m dashboard.corpus_sync fetch  --crawl-id ID [--created-since 2026-09-01] [--limit N] [--fetch-id ID]
    python -m dashboard.corpus_sync report --crawl-id ID [--fetch-id ID] [--since 2026-09-01]
    python -m dashboard.corpus_sync map     --crawl-id ID (--export-dir DIR | --staging)
    python -m dashboard.corpus_sync compare --crawl-id ID [--fetch-id ID] (--export-dir DIR | --staging
                                                                         | --production-readonly)
    python -m dashboard.corpus_sync plan    --report-id REPORT [--plan-id ID]
    python -m dashboard.corpus_sync apply   --plan-id ID --target staging|production       (a dry-run)
    python -m dashboard.corpus_sync apply   --plan-id ID --target staging --execute --plan-hash H
    python -m dashboard.corpus_sync apply   --plan-id ID --target production --execute --plan-hash H \
                                            --confirm-production <database> --backup-ref <backup id>
    python -m dashboard.corpus_sync verify  --plan-id ID --run-id RUN (--export-dir DIR | --staging
                                                                      | --production-readonly)

See docs/corpus_sync_runbook.md for the order, the checks and the decisions
still open. NOTHING here has been run against real data.

Pass an existing --crawl-id / --fetch-id to resume it. crawl and fetch only READ
from WorkDrive; report reads local files only. map and compare READ the POP
catalogue -- from a local export, or from staging through a read-only login --
and write report files only. Nothing here writes to a database or to WorkDrive.

--staging reads CORPUS_SYNC_DB_URL and CORPUS_SYNC_DB_NAME (environment first,
then .env): a READ-ONLY staging login of its own, never the application's
STAGING_DB_URL. It refuses the production database and any login that can
write; see catalogue.py.

--production-readonly reads CORPUS_SYNC_PROD_RO_DB_URL and
CORPUS_SYNC_PROD_RO_DB_NAME: a READ-ONLY production login, refused if it can
write anything, and only for the production database itself (PROD_DB_NAME).
The crop and organisation masters are read from agriai (CROP_MASTER_DB_NAME,
CROP_MASTER_COLLECTION, ORG_MASTER_COLLECTION override where).

apply --execute writes through CORPUS_SYNC_WRITE_DB_URL / CORPUS_SYNC_WRITE_DB_NAME,
a login used for nothing else. --target staging refuses production; --target
production refuses anything else and needs --confirm-production, --plan-hash
and --backup-ref. A dry-run (no --execute) reads through the read-only login of
its target and never through the write login. apply exits 0 when every item
was done or already done, 2 when some failed or the run was interrupted.

map and compare REQUIRE the corpus root's folder id -- --corpus-root, or
ZOHO_CORPUS_FOLDER_ID -- and refuse a crawl that did not start there, or whose
top level does not hold at least 30 of the 33 known state and Central folders
(compare.check_crawl_root): the folder levels would be read one level off.
Setting ZOHO_CORPUS_FOLDER_ID in .env also makes it crawl's default --root.
They also refuse a crawl that is not complete -- any folder too deep, skipped,
failed or not reached -- and write folders_not_inspected.csv saying which
(compare.check_crawl_complete). Exit status 4 for any of these refusals, and
for an unreadable catalogue.

crawl lists EVERY folder under the root, whatever its name, down to
--max-depth (default 10); no folder is skipped by default. A folder deeper than
--max-depth, or matching a --skip-folder-pattern (for a trial run), is recorded
and makes the crawl incomplete.

--root defaults to ZOHO_CORPUS_FOLDER_ID, the "Repository of Advisories - POP
Bank" folder (not ZOHO_ROOT_FOLDER_ID, the translation pipeline's working area).
Output goes to fix/out/corpus_sync/crawls/<crawl id>/; see crawl.py.

Exit status: 0 complete, 2 incomplete (a folder failed or was not reached),
3 stopped because WorkDrive rejected the credentials, 130 interrupted.

CREDENTIALS are the server's own: ZOHO_CLIENT_ID, ZOHO_CLIENT_SECRET and
ZOHO_REFRESH_TOKEN, from the environment or else from this repository's .env.
Only the Zoho names below are read from .env -- the database URLs, API keys and
everything else in it are left alone, because the crawl needs none of them. A
value already in the environment always wins over .env. No value is ever
printed; an error names the missing setting and the file that was read.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from dashboard.corpus_sync.catalogue import (
    CatalogueError,
    check_is_production,
    check_not_production,
    check_read_only,
    load_from_export,
    load_from_mongo,
    load_from_production_readonly,
    production_sources,
)
from dashboard.corpus_sync.compare import (
    CrawlIncompleteError,
    CrawlRootError,
    check_crawl_complete,
    check_crawl_root,
    run_compare,
    run_mapping,
)
from dashboard.corpus_sync.crawl import (
    DEFAULT_MAX_DEPTH,
    DEFAULT_OUT_ROOT,
    CrawlConfigError,
    CrawlOptions,
    crawl,
)
from dashboard.corpus_sync.fetch import (
    DEFAULT_FETCH_ROOT,
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_MAX_BYTES,
    FetchConfigError,
    FetchOptions,
    fetch,
)
from dashboard.corpus_sync.report import DEFAULT_REPORT_ROOT, DEFAULT_SINCE, report
from dashboard.corpus_sync import migrate

REPO_ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = REPO_ROOT / ".env"

# What the crawl takes from .env, and nothing else.
REQUIRED_ZOHO_SETTINGS = ("ZOHO_CLIENT_ID", "ZOHO_CLIENT_SECRET", "ZOHO_REFRESH_TOKEN")
ZOHO_SETTINGS = REQUIRED_ZOHO_SETTINGS + ("ZOHO_ROOT_FOLDER_ID", "ZOHO_CORPUS_FOLDER_ID")
# What --staging takes from .env: the read-only login, and the production names
# only so that they can be refused.
CATALOGUE_SETTINGS = ("CORPUS_SYNC_DB_URL", "CORPUS_SYNC_DB_NAME", "PROD_DB_NAME", "PROD_DB_URL")
# What --production-readonly takes: its own read-only login, the production
# database's name, and where production keeps the masters.
MASTER_SETTINGS = ("CROP_MASTER_DB_NAME", "CROP_MASTER_COLLECTION", "ORG_MASTER_COLLECTION")
PROD_RO_SETTINGS = ("CORPUS_SYNC_PROD_RO_DB_URL", "CORPUS_SYNC_PROD_RO_DB_NAME", "PROD_DB_NAME") + MASTER_SETTINGS
# What apply --execute takes: the write login, and the production names it is checked against.
WRITE_SETTINGS = ("CORPUS_SYNC_WRITE_DB_URL", "CORPUS_SYNC_WRITE_DB_NAME", "PROD_DB_NAME", "PROD_DB_URL") \
    + MASTER_SETTINGS


def _read_env_file(path: Path) -> dict[str, str]:
    """KEY=VALUE pairs from an env file, without changing os.environ.

    python-dotenv's parser when it is installed (it is in the project's .venv);
    otherwise a plain one for the simple lines a .env holds. The old code only
    used python-dotenv and silently read nothing without it, which is how a
    crawl run with a Python that lacks the package found no credentials.
    """
    try:
        from dotenv import dotenv_values
    except ImportError:
        values: dict[str, str] = {}
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            if key.startswith("export "):
                key = key[len("export "):].strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            else:
                value = value.split(" #", 1)[0].strip()  # trailing comment
            values[key] = value
        return values
    return {k: (v or "") for k, v in dotenv_values(path).items()}


def load_zoho_settings(env_file: Path | None = None, names=ZOHO_SETTINGS) -> list[str]:
    """Put the Zoho settings from `env_file` (default: this repository's .env)
    into os.environ, only where the environment does not already hold a
    non-empty value. Returns the names it set (never the values)."""
    env_file = Path(env_file) if env_file is not None else ENV_FILE
    if not env_file.is_file():
        return []
    values = _read_env_file(env_file)
    loaded = []
    for name in names:
        value = (values.get(name) or "").strip()
        if value and not (os.environ.get(name) or "").strip():
            os.environ[name] = value
            loaded.append(name)
    return loaded


def _zoho_client():
    """The server's own WorkDrive client, so authentication, throttling and
    retries are the ones already in use."""
    load_zoho_settings()
    missing = [n for n in REQUIRED_ZOHO_SETTINGS if not (os.environ.get(n) or "").strip()]
    if missing:
        where = ENV_FILE if ENV_FILE.is_file() else f"{ENV_FILE} (file not found)"
        raise SystemExit(f"Missing Zoho settings: {', '.join(missing)} -- not in the environment or in {where}")
    # ZohoWorkDrive() requires ZOHO_ROOT_FOLDER_ID although the crawl never uses
    # it (it is the translation pipeline's folder). Defaulted for this process
    # only, and only when .env does not have it.
    os.environ.setdefault("ZOHO_ROOT_FOLDER_ID", "")
    from helpers.zoho_workdrive import ZohoWorkDrive

    return ZohoWorkDrive()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m dashboard.corpus_sync", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    c = sub.add_parser("crawl", help="List the WorkDrive corpus (read-only).")
    c.add_argument("--root", default=None, help="Folder id to crawl. Default: $ZOHO_CORPUS_FOLDER_ID.")
    c.add_argument("--max-depth", type=int, default=DEFAULT_MAX_DEPTH,
                   help="Deepest folder level listed below the root (root=0, state=1, crop/org=2). Deeper folders "
                        f"are recorded as not inspected and the crawl is incomplete. Default {DEFAULT_MAX_DEPTH}.")
    c.add_argument("--crawl-id", default=None,
                   help="Name of the crawl directory. Pass an existing one to resume it. Default: a new timestamped id.")
    c.add_argument("--out", type=Path, default=DEFAULT_OUT_ROOT, help=f"Default: {DEFAULT_OUT_ROOT}")
    c.add_argument("--refresh", action="store_true", help="Ignore cached listings and list every folder again.")
    c.add_argument("--skip-folder-pattern", action="append", default=None, metavar="REGEX",
                   help="For a trial run only: skip folders whose name matches (case-insensitive). Repeatable. "
                        "Skipped folders are recorded and the crawl is incomplete. Default: none.")

    f = sub.add_parser("fetch", help="Download and fingerprint the files of a finished crawl (read-only).")
    f.add_argument("--crawl-id", required=True, help="The crawl to fetch (fix/out/corpus_sync/crawls/<id>).")
    f.add_argument("--fetch-id", default=None, help="Pass an existing one to resume it. Default: a new timestamped id.")
    f.add_argument("--created-since", default=None, metavar="YYYY-MM-DD",
                   help="Only files created on or after this IST date. Files with no created time are still fetched.")
    f.add_argument("--file-ids", type=Path, default=None,
                   help="Only these Zoho file ids: a text file, one id per line (or the first CSV column).")
    f.add_argument("--limit", type=int, default=None, help="At most this many files (a trial run).")
    f.add_argument("--extensions", default="pdf", help="Comma-separated extensions to fetch. Default: pdf.")
    f.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES,
                   help=f"Larger files are recorded as too_large, not fetched. Default {DEFAULT_MAX_BYTES}.")
    f.add_argument("--max-attempts", type=int, default=DEFAULT_MAX_ATTEMPTS,
                   help=f"Stop retrying a failing file after this many attempts in total. Default {DEFAULT_MAX_ATTEMPTS}.")
    f.add_argument("--no-keep-files", action="store_true", help="Hash and check, but do not keep the PDFs on disk.")
    f.add_argument("--allow-incomplete-crawl", action="store_true",
                   help="Fetch from a crawl that is not complete (the reports will say so).")
    f.add_argument("--crawl-root", type=Path, default=DEFAULT_OUT_ROOT)
    f.add_argument("--out", type=Path, default=DEFAULT_FETCH_ROOT, help=f"Default: {DEFAULT_FETCH_ROOT}")

    r = sub.add_parser("report", help="Write the crawl and download reports (local files only).")
    r.add_argument("--crawl-id", required=True)
    r.add_argument("--fetch-id", default=None)
    r.add_argument("--since", default=DEFAULT_SINCE, metavar="YYYY-MM-DD",
                   help=f"Cut-off for the created-since report, in IST. Default {DEFAULT_SINCE}.")
    r.add_argument("--report-id", default=None)
    r.add_argument("--crawl-root", type=Path, default=DEFAULT_OUT_ROOT)
    r.add_argument("--fetch-root", type=Path, default=DEFAULT_FETCH_ROOT)
    r.add_argument("--out", type=Path, default=DEFAULT_REPORT_ROOT, help=f"Default: {DEFAULT_REPORT_ROOT}")

    for name, help_ in (("map", "Stage 3: map the crawl's folders onto the POP vocabularies (read-only)."),
                        ("compare", "Stages 3 and 4: map the folders and compare the crawl with POP (read-only).")):
        m = sub.add_parser(name, help=help_)
        m.add_argument("--crawl-id", required=True)
        if name == "compare":
            m.add_argument("--fetch-id", default=None,
                           help="The fetch whose sha256s to match. Without one, files match by Zoho file id only.")
            m.add_argument("--fetch-root", type=Path, default=DEFAULT_FETCH_ROOT)
        source = m.add_mutually_exclusive_group(required=True)
        source.add_argument("--export-dir", type=Path, default=None,
                            help="A directory of mongoexport files, one per collection (<collection>.json).")
        source.add_argument("--staging", action="store_true",
                            help="Read staging through CORPUS_SYNC_DB_URL / CORPUS_SYNC_DB_NAME (a read-only login).")
        source.add_argument("--production-readonly", action="store_true",
                            help="Read PRODUCTION through CORPUS_SYNC_PROD_RO_DB_URL / CORPUS_SYNC_PROD_RO_DB_NAME "
                                 "(a read-only login; refused if it can write).")
        m.add_argument("--corpus-root", default=None, metavar="FOLDER_ID",
                       help="WorkDrive folder id of the corpus root; the crawl must have started there. "
                            "Default: $ZOHO_CORPUS_FOLDER_ID. Required one way or the other.")
        m.add_argument("--mapping-overrides", type=Path, default=None,
                       help="A reviewed folder_mapping.csv with override_* columns filled in (existing ids only).")
        m.add_argument("--since", default=DEFAULT_SINCE, metavar="YYYY-MM-DD",
                       help=f"Cut-off for the recovery report, by Zoho creation date in IST. Default {DEFAULT_SINCE}.")
        m.add_argument("--report-id", default=None)
        m.add_argument("--crawl-root", type=Path, default=DEFAULT_OUT_ROOT)
        m.add_argument("--out", type=Path, default=DEFAULT_REPORT_ROOT, help=f"Default: {DEFAULT_REPORT_ROOT}")

    pl = sub.add_parser("plan", help="Stage 5: the changes a finished comparison allows (local files only).")
    pl.add_argument("--report-id", required=True, help="A compare report made with a complete --fetch-id.")
    pl.add_argument("--report-root", type=Path, default=DEFAULT_REPORT_ROOT)
    pl.add_argument("--fetch-root", type=Path, default=DEFAULT_FETCH_ROOT)
    pl.add_argument("--plan-id", default=None)
    pl.add_argument("--out", type=Path, default=migrate.DEFAULT_PLAN_ROOT)

    ap = sub.add_parser("apply", help="Dry-run a plan against its target, or --execute it.")
    ap.add_argument("--plan-id", required=True)
    ap.add_argument("--plan-root", type=Path, default=migrate.DEFAULT_PLAN_ROOT)
    ap.add_argument("--target", required=True, choices=("staging", "production"))
    ap.add_argument("--execute", action="store_true", help="Write. Without it, a dry-run that writes nothing.")
    ap.add_argument("--plan-hash", default=None, help="The plan's hash, as the dry-run printed it. Required to write.")
    ap.add_argument("--confirm-production", default=None, metavar="DATABASE",
                    help="Production only: the production database's name, typed back.")
    ap.add_argument("--backup-ref", default=None, help="Production only: the backup taken just before this run.")
    ap.add_argument("--run-id", default=None)

    ve = sub.add_parser("verify", help="Check an applied run against a fresh read-only snapshot of the target.")
    ve.add_argument("--plan-id", required=True)
    ve.add_argument("--run-id", required=True)
    ve.add_argument("--plan-root", type=Path, default=migrate.DEFAULT_PLAN_ROOT)
    vsource = ve.add_mutually_exclusive_group(required=True)
    vsource.add_argument("--export-dir", type=Path, default=None)
    vsource.add_argument("--staging", action="store_true")
    vsource.add_argument("--production-readonly", action="store_true")

    args = parser.parse_args(argv)
    if args.command == "plan":
        return _plan(args)
    if args.command == "apply":
        return _apply(args)
    if args.command == "verify":
        return _verify(args)
    if args.command == "fetch":
        return _fetch(args)
    if args.command == "report":
        return _report(args)
    if args.command in ("map", "compare"):
        return _compare(args)
    load_zoho_settings()
    root = args.root or (os.environ.get("ZOHO_CORPUS_FOLDER_ID") or "").strip()
    if not root:
        parser.error(f"no root folder: pass --root, or set ZOHO_CORPUS_FOLDER_ID in the environment or {ENV_FILE}")

    options = CrawlOptions(root_folder_id=root, max_depth=args.max_depth,
                           skip_patterns=tuple(args.skip_folder_pattern or ()), refresh=args.refresh)
    try:
        summary = crawl(_zoho_client(), options, crawl_id=args.crawl_id, out_root=args.out)
    except CrawlConfigError as e:
        print(f"[crawl] {e}", file=sys.stderr)
        return 2
    if summary["status"] == "interrupted":
        return 130
    if summary["status"] == "auth_failed":
        return 3
    return 0 if summary["complete"] else 2


def _read_ids(path: Path) -> tuple[str, ...]:
    ids = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        value = line.split(",", 1)[0].strip().strip('"')
        if value and value.lower() not in ("file_id", "zoho_file_id", "id"):
            ids.append(value)
    return tuple(ids)


def _fetch(args) -> int:
    from datetime import date

    if args.created_since:
        date.fromisoformat(args.created_since)  # fail on a bad date before any download
    options = FetchOptions(
        crawl_id=args.crawl_id,
        extensions=tuple(e.strip() for e in args.extensions.split(",") if e.strip()),
        created_since=args.created_since,
        file_ids=_read_ids(args.file_ids) if args.file_ids else None,
        limit=args.limit, max_bytes=args.max_bytes, keep_files=not args.no_keep_files,
        max_attempts=args.max_attempts, allow_incomplete_crawl=args.allow_incomplete_crawl)
    load_zoho_settings()
    try:
        summary = fetch(_zoho_client(), options, fetch_id=args.fetch_id, crawl_root=args.crawl_root,
                        fetch_root=args.out)
    except FetchConfigError as e:
        print(f"[fetch] {e}", file=sys.stderr)
        return 2
    return {"complete": 0, "interrupted": 130, "auth_failed": 3}.get(summary["status"], 2)


def _report(args) -> int:
    coverage = report(args.crawl_id, args.fetch_id, since=args.since, report_id=args.report_id,
                      crawl_root=args.crawl_root, fetch_root=args.fetch_root, report_root=args.out)
    print(f"[report] {len(coverage['reports'])} report(s) written; coverage: "
          f"{json.dumps(coverage['every_crawled_file_by_outcome'])}")
    return 0 if coverage["crawl"]["complete"] else 2


def _env_values(names) -> dict[str, str]:
    load_zoho_settings(names=names)
    return {n: (os.environ.get(n) or "").strip() for n in names}


def _masters(env: dict) -> dict:
    return {"master_db": env.get("CROP_MASTER_DB_NAME") or None,
            "crop_master": env.get("CROP_MASTER_COLLECTION") or None,
            "org_master": env.get("ORG_MASTER_COLLECTION") or None}


def mongo_client(url: str, *, write: bool):
    """The one place a live MongoClient is made (tests replace it)."""
    from pymongo import MongoClient

    return MongoClient(url, appname="pop-corpus-sync-" + ("migrate" if write else "readonly"),
                       serverSelectionTimeoutMS=15000, retryWrites=write)


def _catalogue(args):
    if args.export_dir is not None:
        return load_from_export(args.export_dir)
    if getattr(args, "production_readonly", False):
        env = _env_values(PROD_RO_SETTINGS)
        return load_from_production_readonly(
            env["CORPUS_SYNC_PROD_RO_DB_URL"], env["CORPUS_SYNC_PROD_RO_DB_NAME"],
            prod_db_name=env["PROD_DB_NAME"] or None, **_masters(env),
            client_factory=lambda u: mongo_client(u, write=False))
    load_zoho_settings(names=CATALOGUE_SETTINGS)
    env = {n: (os.environ.get(n) or "").strip() for n in CATALOGUE_SETTINGS}
    return load_from_mongo(env["CORPUS_SYNC_DB_URL"], env["CORPUS_SYNC_DB_NAME"],
                           prod_db_name=env["PROD_DB_NAME"] or None, prod_db_url=env["PROD_DB_URL"] or None)


# -- plan / apply / verify -------------------------------------------------------------------


def _plan(args) -> int:
    plan_id = args.plan_id or migrate.new_plan_id()
    try:
        plan = migrate.build_plan(args.report_root / args.report_id, args.out / plan_id, fetch_root=args.fetch_root)
    except migrate.MigrationError as e:
        print(f"[plan] {e}", file=sys.stderr)
        return 4
    print(f"[plan] {plan['plan_id']}: {plan['items_total']} item(s) {json.dumps(plan['items'])}; "
          f"{plan['excluded_total']} excluded {json.dumps(plan['excluded'])}. Plan hash: {plan['plan_hash']}. "
          f"Output: {args.out / plan_id}")
    return 0


def _open_target(target: str, *, write: bool):
    """(client, GuardedDatabase, masters) for the target. A dry-run opens the
    target's READ-ONLY login and checks with the server that it cannot write;
    --execute opens the write login. Either way the target is checked to be
    the one named: staging is never production, production is never anything
    else."""
    if write:
        env = _env_values(WRITE_SETTINGS)
        url, name, setting = env["CORPUS_SYNC_WRITE_DB_URL"], env["CORPUS_SYNC_WRITE_DB_NAME"], "CORPUS_SYNC_WRITE_DB_URL"
    elif target == "production":
        env = _env_values(PROD_RO_SETTINGS + ("PROD_DB_URL",))
        url, name, setting = (env["CORPUS_SYNC_PROD_RO_DB_URL"], env["CORPUS_SYNC_PROD_RO_DB_NAME"],
                              "CORPUS_SYNC_PROD_RO_DB_URL")
    else:
        env = _env_values(CATALOGUE_SETTINGS + MASTER_SETTINGS)
        url, name, setting = env["CORPUS_SYNC_DB_URL"], env["CORPUS_SYNC_DB_NAME"], "CORPUS_SYNC_DB_URL"
    if not url or not name:
        raise CatalogueError(f"{setting} and {setting.replace('_URL', '_NAME')} must both be set")
    if target == "production":
        check_is_production(name, prod_db_name=env.get("PROD_DB_NAME") or None)
    else:
        check_not_production(url, name, prod_db_name=env.get("PROD_DB_NAME") or None,
                             prod_db_url=env.get("PROD_DB_URL") or None, setting=setting)
    client = mongo_client(url, write=write)
    if not write:
        check_read_only(client[name], target)
    db = migrate.GuardedDatabase(client[name], mode="migrate" if write else "read")
    if target == "production":
        sources = production_sources(name, **_masters(env))
        crop_db, crop_coll = sources["pop_crops"]
        org_db, org_coll = sources["pop_org_master"]
        masters = {"crop": migrate.GuardedDatabase(client[crop_db], mode="read")[crop_coll],
                   "organization": migrate.GuardedDatabase(client[org_db], mode="read")[org_coll]}
    else:
        masters = {"crop": db["pop_crops"], "organization": db["pop_org_master"]}
    return client, db, masters


def _apply(args) -> int:
    plan_dir = args.plan_root / args.plan_id
    try:
        plan, _items = migrate.load_plan(plan_dir)
        if args.execute and args.plan_hash != plan["plan_hash"]:
            raise migrate.MigrationError("--execute needs --plan-hash, the plan's hash as the dry-run printed it")
        if not args.execute and (args.confirm_production or args.backup_ref):
            raise migrate.MigrationError("--confirm-production and --backup-ref go with --execute")
        client, db, masters = _open_target(args.target, write=args.execute)
        try:
            summary = migrate.run_apply(
                plan_dir, db, masters, target=args.target, execute=args.execute, run_id=args.run_id,
                production_confirmation={"confirm_database": args.confirm_production,
                                         "confirm_plan_hash": args.plan_hash, "backup_ref": args.backup_ref}
                if args.target == "production" else None)
        finally:
            client.close()
    except (CatalogueError, migrate.MigrationError) as e:
        print(f"[apply] {e}", file=sys.stderr)
        return 4
    if not args.execute:
        print(f"[dry-run] nothing was written. To apply exactly this plan: --execute --plan-hash {plan['plan_hash']}")
    return 0 if summary["status"] == "finished" else 2


def _verify(args) -> int:
    try:
        cat = _catalogue(args)
        result = migrate.verify(args.plan_root / args.plan_id, args.run_id, cat)
    except (CatalogueError, migrate.MigrationError) as e:
        print(f"[verify] {e}", file=sys.stderr)
        return 4
    print(f"[verify] {result['checked']} item(s) checked, {result['problems']} with problems; "
          f"verified: {result['verified']}")
    return 0 if result["verified"] else 2


def _compare(args) -> int:
    from datetime import date, datetime, timezone

    date.fromisoformat(args.since)
    report_id = args.report_id or f"{args.command}-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    report_dir = args.out / report_id
    # The corpus root the crawl must have started at: --corpus-root, else
    # ZOHO_CORPUS_FOLDER_ID (environment, then .env -- only that one Zoho name is
    # read here; the credentials are not needed). Required: without it the
    # check below refuses, before anything is read.
    load_zoho_settings(names=("ZOHO_CORPUS_FOLDER_ID",))
    expected_root = (args.corpus_root or "").strip() or (os.environ.get("ZOHO_CORPUS_FOLDER_ID") or "").strip() or None
    try:
        # Checked before the catalogue is read: a crawl that cannot be mapped
        # is refused without connecting to anything.
        check_crawl_root(args.crawl_root / args.crawl_id, expected_root)
        check_crawl_complete(args.crawl_root / args.crawl_id, report_dir)
        cat = _catalogue(args)
        if args.command == "map":
            summary = run_mapping(args.crawl_root / args.crawl_id, cat, report_dir, since=args.since,
                                  overrides_path=args.mapping_overrides, expected_root=expected_root)
            print(f"[map] {summary['folder_pairs']} folder pairs: {json.dumps(summary['by_status'])}. "
                  f"Output: {report_dir}")
            return 0
        summary = run_compare(args.crawl_root / args.crawl_id,
                              args.fetch_root / args.fetch_id if args.fetch_id else None, cat, report_dir,
                              since=args.since, overrides_path=args.mapping_overrides,
                              expected_root=expected_root)
    except (CatalogueError, CrawlRootError, CrawlIncompleteError) as e:
        print(f"[{args.command}] {e}", file=sys.stderr)
        return 4
    print(f"[compare] {json.dumps(summary['all_files_by_category'])}. Output: {report_dir}")
    for w in summary["warnings"]:
        print(f"[compare] warning: {w}")
    return 0 if (summary["fetch"] or {}).get("complete") else 2


if __name__ == "__main__":
    sys.exit(main())
