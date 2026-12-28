"""A read-only snapshot of the POP catalogue, for Stages 3 and 4.

Stages 3 and 4 compare the crawl with what POP already holds. They read seven
collections, ONCE, into memory, and then work only on that snapshot:

    pop_unique_documents   pop_documents       pop_states       pop_crops
    pop_org_master         pop_crop_aliases    pop_upload_queue_items

about 20k small rows in all, with only the fields named in FIELDS below. ALL
records are read: the comparison is against everything POP holds, not just the
records from before or after a date.

THREE SOURCES, the same snapshot:

  load_from_export(dir)   files exported by someone with access (mongoexport,
                          one file per collection, JSON lines or a JSON array,
                          Extended JSON for ids and dates). Nothing connects
                          anywhere.
  load_from_mongo(...)    a direct connection to STAGING, from
                          CORPUS_SYNC_DB_URL / CORPUS_SYNC_DB_NAME -- names of
                          their own, so the application's read-write staging
                          login (STAGING_DB_URL) is never picked up by accident.
                          Refuses production.
  load_from_production_readonly(...)
                          PRODUCTION, read-only, and only when asked for by
                          name (--production-readonly): CORPUS_SYNC_PROD_RO_DB_URL
                          / CORPUS_SYNC_PROD_RO_DB_NAME, a login of its own with
                          the read role only. The database must BE the
                          production dashboard database (PROD_DB_NAME), so the
                          two modes cannot be swapped by a wrong setting, and
                          the crop and organisation masters are read where
                          production keeps them (agriai.crop_master,
                          agriai.organizations -- dashboard/db.py), not from the
                          staging copies.

READ-ONLY, enforced, not merely intended. Before reading, both live loaders:
  * load_from_mongo refuses the production database: its name (PROD_DB_NAME,
    or the default "pop_dashboard"), and any URL on the same host as
    PROD_DB_URL; load_from_production_readonly refuses anything else;
  * asks the server what this login may do (connectionStatus with privileges)
    and refuses a login that can write, create, drop or administer anything --
    so a read-write user cannot be used even by mistake;
  * then reads through ReadOnlyCollection, which offers `find` and nothing else.
There is no write, update, delete, index or create call anywhere in this
package. The URL is never printed: it carries the password.

The crop master on staging is the local copy `pop_crops`, and the organisation
master `pop_org_master` (dashboard/db.py). Production's masters live in
agriai.*, which only load_from_production_readonly reads. An export of
production names them by the collection the snapshot expects: export
agriai.crop_master as pop_crops.json and agriai.organizations as
pop_org_master.json.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

from dashboard.models import (
    COLL_CROP_ALIASES,
    COLL_CROPS,
    COLL_DOCUMENTS,
    COLL_ORG_MASTER,
    COLL_STATES,
    COLL_UNIQUE_DOCUMENTS,
    COLL_UPLOAD_QUEUE_ITEMS,
)

# Collection -> the fields read from it. A projection, so a large field
# (chunk_embeddings, metadata) is never transferred, and so an export can be
# made with the same list (mongoexport --fields).
FIELDS: dict[str, tuple[str, ...]] = {
    COLL_UNIQUE_DOCUMENTS: ("_id", "display_id", "sha256", "merged_sha256s", "representative_file_id",
                            "duplicate_links", "main_row_ids", "shareable_name", "num_pages"),
    COLL_DOCUMENTS: ("_id", "row_id", "unique_document_id", "state_id", "crop_id", "organization_id",
                     "state_raw", "crop_raw", "subpath", "source_key"),
    COLL_STATES: ("_id", "name", "state_code", "raw_names", "is_all"),
    COLL_CROPS: ("_id", "name", "type"),
    COLL_ORG_MASTER: ("_id", "org_name", "name"),
    COLL_CROP_ALIASES: ("_id", "spelling", "crop_id"),
    COLL_UPLOAD_QUEUE_ITEMS: ("_id", "filename", "status", "sha256", "placements", "created_document_id",
                              "created_row_ids", "created_at"),
}
REQUIRED_COLLECTIONS = tuple(FIELDS)

# The production dashboard database's default name (dashboard/config.py).
DEFAULT_PROD_DB_NAME = "pop_dashboard"

# What a read-only login may do. Anything else -- insert, update, remove,
# createIndex, dropCollection, a role grant -- makes load_from_mongo refuse.
READ_ACTIONS = frozenset({
    "find", "listCollections", "listIndexes", "collStats", "dbStats", "dbHash", "changeStream",
    "killCursors", "listSearchIndexes", "planCacheRead", "listDatabases", "connPoolStats",
    "serverStatus", "hostInfo", "getParameter", "getCmdLineOpts", "getLog", "netstat", "top",
    "replSetGetStatus", "replSetGetConfig", "inprog", "indexStats", "validate", "getShardMap",
    "listShards", "useUUID", "bypassDefaultMaxTimeMS", "checkMetadataConsistency",
    "analyzeShardKey", "listSessions", "killAnySession", "getDefaultRWConcern",
})


class CatalogueError(Exception):
    """The catalogue cannot be read safely or completely."""


@dataclass
class Catalogue:
    """Every row of the seven collections, as plain dicts with ids as strings."""
    unique_documents: list[dict]
    placements: list[dict]
    states: list[dict]
    crops: list[dict]
    organizations: list[dict]
    crop_aliases: list[dict]
    queue_items: list[dict]
    source: dict = field(default_factory=dict)

    def counts(self) -> dict:
        return {COLL_UNIQUE_DOCUMENTS: len(self.unique_documents), COLL_DOCUMENTS: len(self.placements),
                COLL_STATES: len(self.states), COLL_CROPS: len(self.crops),
                COLL_ORG_MASTER: len(self.organizations), COLL_CROP_ALIASES: len(self.crop_aliases),
                COLL_UPLOAD_QUEUE_ITEMS: len(self.queue_items)}


def _plain(value):
    """ObjectIds as strings, recursively, so ids compare by value whatever the
    source (a live ObjectId, an export's {"$oid": ...}, or a string)."""
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    if value.__class__.__name__ == "ObjectId":
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _project(row: dict, fields: tuple[str, ...]) -> dict:
    return {k: _plain(row[k]) for k in fields if k in row}


def _build(rows: dict[str, list[dict]], source: dict) -> Catalogue:
    p = {name: [_project(r, FIELDS[name]) for r in rows[name]] for name in REQUIRED_COLLECTIONS}
    return Catalogue(
        unique_documents=p[COLL_UNIQUE_DOCUMENTS], placements=p[COLL_DOCUMENTS], states=p[COLL_STATES],
        crops=p[COLL_CROPS], organizations=p[COLL_ORG_MASTER], crop_aliases=p[COLL_CROP_ALIASES],
        queue_items=p[COLL_UPLOAD_QUEUE_ITEMS],
        source={**source, "read_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "counts": {name: len(p[name]) for name in REQUIRED_COLLECTIONS}})


# -- from an export ------------------------------------------------------------------


def _read_export_file(path: Path) -> list[dict]:
    from bson import json_util  # Extended JSON: {"$oid": ...}, {"$date": ...}

    text = path.read_text(encoding="utf-8-sig").strip()
    if not text:
        return []
    try:
        if text.startswith("["):
            return list(json_util.loads(text))
        return [json_util.loads(line) for line in text.splitlines() if line.strip()]
    except (ValueError, TypeError) as e:
        raise CatalogueError(f"{path.name} is not a mongoexport JSON file: {e}") from None


def load_from_export(export_dir: Path) -> Catalogue:
    """The catalogue from `<export_dir>/<collection>.json` (or .jsonl), one file
    per required collection. A missing file is an error, never an empty
    collection: an absent pop_documents would make every file look new."""
    export_dir = Path(export_dir)
    rows, missing, files = {}, [], {}
    for name in REQUIRED_COLLECTIONS:
        path = next((export_dir / f"{name}{ext}" for ext in (".json", ".jsonl")
                     if (export_dir / f"{name}{ext}").exists()), None)
        if path is None:
            missing.append(name)
            continue
        rows[name] = _read_export_file(path)
        files[name] = path.name
    if missing:
        raise CatalogueError(f"{export_dir} has no export of: {', '.join(missing)} "
                             f"(expected <collection>.json or .jsonl)")
    return _build(rows, {"kind": "export", "path": str(export_dir), "files": files})


# -- from staging ----------------------------------------------------------------------


class ReadOnlyCollection:
    """A collection with `find` and nothing else."""

    def __init__(self, collection):
        self._c = collection

    def find(self, filter: dict, projection: dict):
        return self._c.find(filter, projection)


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def check_not_production(url: str, db_name: str, *, prod_db_name: str | None, prod_db_url: str | None,
                         setting: str = "CORPUS_SYNC_DB_URL") -> None:
    names = {DEFAULT_PROD_DB_NAME, *([prod_db_name] if prod_db_name else [])}
    if db_name in names:
        raise CatalogueError(f"refusing database {db_name!r}: that is the production dashboard database")
    if prod_db_url and _host(url) and _host(url) == _host(prod_db_url):
        raise CatalogueError(f"refusing: {setting} is on the production cluster")


def write_privileges(status: dict) -> list[str]:
    """Every privilege this login holds that is not a read, as "db.collection:action"."""
    privileges = ((status or {}).get("authInfo") or {}).get("authenticatedUserPrivileges")
    if privileges is None:
        # No privilege list means the server would not say what this login can
        # do -- which is not evidence that it cannot write.
        return ["unknown: the server returned no privilege list"]
    out = []
    for p in privileges:
        resource = p.get("resource") or {}
        where = ("cluster" if resource.get("cluster") else
                 f"{resource.get('db') or '*'}.{resource.get('collection') or '*'}")
        out += [f"{where}:{a}" for a in p.get("actions") or [] if a not in READ_ACTIONS]
    return sorted(set(out))


def _readonly_client(url: str, client_factory: Callable | None):
    if client_factory is None:
        from pymongo import MongoClient

        def client_factory(u):
            return MongoClient(u, appname="pop-corpus-sync-readonly", readPreference="secondaryPreferred",
                               serverSelectionTimeoutMS=15000, retryWrites=False)
    return client_factory(url)


def check_read_only(db, label: str) -> None:
    """Refuse unless the server says this login can only read. Used by every
    live read in this package, before the first find."""
    try:
        status = db.command("connectionStatus", showPrivileges=True)
    except Exception as e:  # noqa: BLE001 -- the driver's message names the host, not the password
        raise CatalogueError(f"could not reach the {label} database: {e.__class__.__name__}") from None
    writes = write_privileges(status)
    if writes:
        shown = ", ".join(writes[:8]) + (f" and {len(writes) - 8} more" if len(writes) > 8 else "")
        raise CatalogueError("refusing: this login can do more than read (" + shown + "). "
                             "Use a login with the read role only.")


def _read_live(client, db_name: str, sources: dict[str, tuple[str, str]], source: dict, label: str) -> Catalogue:
    """Read every required collection. `sources`: snapshot name -> (database,
    collection) it is read from."""
    db = client[db_name]
    check_read_only(db, label)
    rows = {}
    for name, fields in FIELDS.items():
        where_db, where_coll = sources[name]
        rows[name] = list(ReadOnlyCollection(client[where_db][where_coll]).find({}, {f: 1 for f in fields}))
    missing = [n for n in REQUIRED_COLLECTIONS if not rows[n]
               and n not in (COLL_CROP_ALIASES, COLL_UPLOAD_QUEUE_ITEMS)]
    if missing:
        raise CatalogueError(f"{db_name} has no rows in: {', '.join(missing)} -- wrong database?")
    return _build(rows, source)


def load_from_mongo(url: str, db_name: str, *, prod_db_name: str | None = None, prod_db_url: str | None = None,
                    client_factory: Callable | None = None) -> Catalogue:
    """The catalogue from a live STAGING database, through a login that can only read."""
    if not url or not db_name:
        raise CatalogueError("CORPUS_SYNC_DB_URL and CORPUS_SYNC_DB_NAME must both be set")
    check_not_production(url, db_name, prod_db_name=prod_db_name, prod_db_url=prod_db_url)
    client = _readonly_client(url, client_factory)
    try:
        return _read_live(client, db_name, {name: (db_name, name) for name in FIELDS},
                          {"kind": "mongo", "database": db_name, "host": _host(url)}, "staging")
    finally:
        client.close()


# Where production keeps the masters another application owns (dashboard/config.py,
# dashboard/db.py crops_collection / organizations_collection). The same env
# names override them.
DEFAULT_MASTER_DB_NAME = "agriai"
DEFAULT_CROP_MASTER_COLLECTION = "crop_master"
DEFAULT_ORG_MASTER_COLLECTION = "organizations"


def production_sources(db_name: str, *, master_db: str | None = None, crop_master: str | None = None,
                       org_master: str | None = None) -> dict[str, tuple[str, str]]:
    """Snapshot name -> (database, collection) on production: our own pop_*
    collections, and the two masters where production keeps them."""
    sources = {name: (db_name, name) for name in FIELDS}
    master_db = master_db or DEFAULT_MASTER_DB_NAME
    sources[COLL_CROPS] = (master_db, crop_master or DEFAULT_CROP_MASTER_COLLECTION)
    sources[COLL_ORG_MASTER] = (master_db, org_master or DEFAULT_ORG_MASTER_COLLECTION)
    return sources


def check_is_production(db_name: str, *, prod_db_name: str | None) -> str:
    """The production dashboard database's name, if `db_name` is it; refuses
    anything else, so the production mode cannot be pointed at staging (or at
    any other database) by a wrong setting."""
    expected = prod_db_name or DEFAULT_PROD_DB_NAME
    if db_name != expected:
        raise CatalogueError(
            f"refusing: --production-readonly reads the production dashboard database {expected!r} "
            f"(PROD_DB_NAME), and CORPUS_SYNC_PROD_RO_DB_NAME names {db_name!r}. Use --staging for staging.")
    return expected


def load_from_production_readonly(url: str, db_name: str, *, prod_db_name: str | None = None,
                                  master_db: str | None = None, crop_master: str | None = None,
                                  org_master: str | None = None,
                                  client_factory: Callable | None = None) -> Catalogue:
    """The catalogue from PRODUCTION, through a login that can only read.

    Explicit and separate from load_from_mongo, whose production refusal is
    unchanged. The login must hold no privilege beyond reading (checked with
    the server, as for staging), on any database -- so a read-write production
    user is refused even here."""
    if not url or not db_name:
        raise CatalogueError("CORPUS_SYNC_PROD_RO_DB_URL and CORPUS_SYNC_PROD_RO_DB_NAME must both be set")
    check_is_production(db_name, prod_db_name=prod_db_name)
    sources = production_sources(db_name, master_db=master_db, crop_master=crop_master, org_master=org_master)
    client = _readonly_client(url, client_factory)
    try:
        return _read_live(client, db_name, sources,
                          {"kind": "mongo-production-readonly", "database": db_name, "host": _host(url),
                           "masters": {COLL_CROPS: ".".join(sources[COLL_CROPS]),
                                       COLL_ORG_MASTER: ".".join(sources[COLL_ORG_MASTER])}}, "production")
    finally:
        client.close()


def save_snapshot(catalogue: Catalogue, path: Path) -> None:
    """The snapshot as read, so a report can be re-run or checked later
    without reading the database again."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"source": catalogue.source, "unique_documents": catalogue.unique_documents,
            "placements": catalogue.placements, "states": catalogue.states, "crops": catalogue.crops,
            "organizations": catalogue.organizations, "crop_aliases": catalogue.crop_aliases,
            "queue_items": catalogue.queue_items}
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, default=str), encoding="utf-8")
    tmp.replace(path)
