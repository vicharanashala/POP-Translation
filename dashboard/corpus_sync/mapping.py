"""Stage 3: which state, and which crop or organisation, each crawled folder means.

The corpus is filed <state folder>/<crop or organisation folder>/<file>. A POP
placement stores `state_id` (pop_states) plus EITHER `crop_id` (the crop master,
pop_crops on staging) OR `organization_id` (pop_org_master) -- the same triple
queue_worker.new_placements_for compares. This stage turns every
(top-level, second-level) folder pair of a crawl into that triple, or says why
it cannot.

EVIDENCE, every piece recorded, none created:

  state   existing_placements   placements whose `state_raw` is this folder name
                                -- how the September load and the people since
                                actually filed it
          corpus_folder_code    dashboard/languages.CORPUS_FOLDER_CODE: folder
                                name -> LGD code -> the pop_states entry
          state_name            the folder name without "State ", against the
                                entry's name and raw_names (case and spacing
                                ignored) -- ONLY for a folder one of the two
                                above already knows. Any other top-level folder
                                (the corpus has "Lakshadweep", "Others",
                                "Temporary" ...) stays unmapped until a reviewed
                                override names its state
  folder  existing_placements   placements with this `crop_raw` under the same
                                state folder; only if there are none, those under
                                any other state folder
          crop_alias            pop_crop_aliases spelling -> crop
          crop_name             the crop master's name (types "crop" or none, as
                                the dashboard offers -- dashboard/vocabulary.py)
          org_name              pop_org_master's org_name
          manual_override       a reviewed folder_mapping.csv, fed back in

A side is MAPPED when its evidence names exactly one entry. Two or more
different entries is AMBIGUOUS; none is UNMAPPED. An existing placement pointing
at an entry that is no longer in the master is not evidence, and is noted. An
override must name an existing entry by id, or the row is INVALID_OVERRIDE.

ONLY LEVELS 1 AND 2 are mapped. A file deeper than its crop or organisation
folder (State Bihar/Paddy/Kharif 2026/x.pdf), or anywhere inside a "Multiple
Uses File" folder, is HELD (held_reason): its pair's mapping is shown, but
Stage 4 never files it automatically -- a sub-folder may be a season, a
programme, or a "Used in <State> <Crop>" parking place for another state's
copy, and nothing here guesses which. folder_mapping.csv counts them in
`files_held_for_review`.

EVERY FOLDER at level 1 or 2 is in folder_mapping.csv, including one with no
files in it or below it: status NO_FILES. Those are listed, not reviewed, and
not in unmapped_folders.csv.

NEVER CREATES vocabulary. An unmapped folder is reported (unmapped_folders.csv)
and its files are held for manual review in Stage 4; it is not given a new
state, crop or organisation.
"""
from __future__ import annotations

import csv
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from dashboard.corpus_sync.catalogue import Catalogue
from dashboard.corpus_sync.crawl import MULTIPLE_USES_PATTERN
from dashboard.languages import CORPUS_FOLDER_CODE

MAPPED, AMBIGUOUS, UNMAPPED, INVALID_OVERRIDE = "mapped", "ambiguous", "unmapped", "invalid_override"
# A folder row with no file in it or below it (mapping_rows only).
NO_FILES = "no_files"
# Why a file is held for manual review whatever its pair maps to.
IN_MULTIPLE_USES, BELOW_CROP_LEVEL = "in_multiple_uses_folder", "below_crop_level"
CROP, ORG = "crop", "organization"
# What the dashboard offers as a crop (dashboard/vocabulary._CROP_VISIBLE).
_CROP_VISIBLE_TYPES = {"crop", None}


def norm(name: str | None) -> str:
    return re.sub(r"\s+", " ", (name or "")).strip().casefold()


def _state_name(folder: str) -> str:
    return re.sub(r"^state\s+", "", norm(folder))


def held_reason(f: dict) -> str | None:
    """Why this crawled file may not be filed under its level-1/2 mapping, or
    None. Inside a Multiple Uses File folder (at any level), or deeper than
    level 2."""
    parts = f.get("path_parts") or []
    if any(MULTIPLE_USES_PATTERN.search(part or "") for part in parts):
        return IN_MULTIPLE_USES
    if max(len(parts), f.get("depth") or 0) > 2:
        return BELOW_CROP_LEVEL
    return None


@dataclass
class Side:
    """One half of a mapping: the state, or the folder under it."""
    status: str = UNMAPPED
    kind: str | None = None            # "state", "crop" or "organization"
    id: str | None = None
    name: str | None = None
    methods: list[str] = field(default_factory=list)
    candidates: list[tuple[str, str, str]] = field(default_factory=list)  # (kind, id, name)
    notes: list[str] = field(default_factory=list)


@dataclass
class FolderMapping:
    top_level_folder: str
    second_level_folder: str
    state: Side
    folder: Side

    @property
    def status(self) -> str:
        sides = (self.state.status, self.folder.status)
        for s in (INVALID_OVERRIDE, AMBIGUOUS, UNMAPPED):
            if s in sides:
                return s
        return MAPPED

    @property
    def placement_key(self) -> tuple[str, str, str] | None:
        """(state_id, folder kind, folder id) -- None unless both sides are mapped."""
        if self.status != MAPPED:
            return None
        return (self.state.id, self.folder.kind, self.folder.id)

    @property
    def reason(self) -> str | None:
        if self.status == MAPPED:
            return None
        parts = []
        for label, side in (("state", self.state), ("folder", self.folder)):
            if side.status != MAPPED:
                parts.append(f"{label}_{side.status}")
        return "+".join(parts)


class Vocabulary:
    """Lookups over the catalogue's masters. Read-only."""

    def __init__(self, cat: Catalogue):
        self.states = {s["_id"]: s for s in cat.states}
        self.crops = {c["_id"]: c for c in cat.crops}
        self.orgs = {o["_id"]: o for o in cat.organizations}
        self.state_by_code: dict[int, list[str]] = defaultdict(list)
        self.state_by_name: dict[str, set[str]] = defaultdict(set)
        for s in cat.states:
            if s.get("is_all"):
                continue
            try:
                self.state_by_code[int(s["state_code"])].append(s["_id"])
            except (KeyError, TypeError, ValueError):
                pass
            for n in [s.get("name"), *(s.get("raw_names") or [])]:
                if n:
                    self.state_by_name[_state_name(n)].add(s["_id"])
        self.crop_by_name: dict[str, set[str]] = defaultdict(set)
        for c in cat.crops:
            if c.get("type") in _CROP_VISIBLE_TYPES and c.get("name"):
                self.crop_by_name[norm(c["name"])].add(c["_id"])
        self.alias: dict[str, set[str]] = defaultdict(set)
        for a in cat.crop_aliases:
            if a.get("spelling") and a.get("crop_id"):
                self.alias[norm(a["spelling"])].add(a["crop_id"])
        self.org_by_name: dict[str, set[str]] = defaultdict(set)
        for o in cat.organizations:
            n = o.get("org_name") or o.get("name")
            if n:
                self.org_by_name[norm(n)].add(o["_id"])

    def name(self, kind: str, entry_id: str) -> str | None:
        table = {"state": self.states, CROP: self.crops, ORG: self.orgs}[kind]
        e = table.get(entry_id)
        if e is None:
            return None
        return e.get("org_name") or e.get("name") if kind == ORG else e.get("name")

    def exists(self, kind: str, entry_id: str | None) -> bool:
        return bool(entry_id) and entry_id in {"state": self.states, CROP: self.crops, ORG: self.orgs}[kind]


def placement_folder(p: dict) -> tuple[str, str] | None:
    if p.get("crop_id"):
        return CROP, p["crop_id"]
    if p.get("organization_id"):
        return ORG, p["organization_id"]
    return None


def _decide(side: Side, evidence: list[tuple[str, str, str]], vocab: Vocabulary) -> Side:
    """evidence: (method, kind, id). Mapped when it names exactly one entry."""
    found: dict[tuple[str, str], list[str]] = defaultdict(list)
    for method, kind, entry_id in evidence:
        if not vocab.exists(kind, entry_id):
            side.notes.append(f"{method} points at {kind} {entry_id}, which is not in the master")
            continue
        if method not in found[(kind, entry_id)]:
            found[(kind, entry_id)].append(method)
    side.candidates = [(k, i, vocab.name(k, i) or "") for k, i in sorted(found)]
    side.methods = sorted({m for ms in found.values() for m in ms})
    if len(found) == 1:
        (kind, entry_id), = found
        side.status, side.kind, side.id, side.name = MAPPED, kind, entry_id, vocab.name(kind, entry_id)
    elif found:
        side.status = AMBIGUOUS
    return side


def _apply_override(side: Side, kind: str, entry_id: str, vocab: Vocabulary) -> Side:
    if kind not in ("state", CROP, ORG) or not vocab.exists(kind, entry_id):
        side.status = INVALID_OVERRIDE
        side.notes.append(f"override names {kind} {entry_id!r}, which is not in the master")
        return side
    side.notes.append("manual override" + (f" (evidence said {side.status})" if side.status != MAPPED
                                           or side.id != entry_id else ""))
    side.status, side.kind, side.id, side.name = MAPPED, kind, entry_id, vocab.name(kind, entry_id)
    side.methods = sorted({*side.methods, "manual_override"})
    return side


def load_overrides(path: Path | None) -> dict[tuple[str, str], dict]:
    """A reviewed folder_mapping.csv (or any CSV with its key and override
    columns). Rows with no override filled in are ignored."""
    if path is None:
        return {}
    out = {}
    with Path(path).open(encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            state = (row.get("override_state_id") or "").strip()
            kind = (row.get("override_folder_kind") or "").strip().lower()
            folder_id = (row.get("override_folder_id") or "").strip()
            if state or kind or folder_id:
                out[(row.get("top_level_folder") or "", row.get("second_level_folder") or "")] = {
                    "state_id": state, "folder_kind": kind, "folder_id": folder_id}
    return out


def map_folders(pairs, cat: Catalogue, overrides: dict | None = None) -> dict[tuple[str, str], FolderMapping]:
    """A FolderMapping for every (top-level, second-level) folder pair."""
    vocab = Vocabulary(cat)
    overrides = overrides or {}
    by_state_raw: dict[str, list[str]] = defaultdict(list)
    by_pair: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)
    by_crop_raw: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for p in cat.placements:
        if p.get("state_raw") and p.get("state_id"):
            by_state_raw[norm(p["state_raw"])].append(p["state_id"])
        folder = placement_folder(p)
        if folder and p.get("crop_raw"):
            by_pair[(norm(p.get("state_raw")), norm(p["crop_raw"]))].append(folder)
            by_crop_raw[norm(p["crop_raw"])].append(folder)

    out = {}
    for top, second in sorted(set(pairs)):
        # -- the state --
        ev = [("existing_placements", "state", sid) for sid in sorted(set(by_state_raw.get(norm(top), [])))]
        code = CORPUS_FOLDER_CODE.get(top.strip()) if top else None
        if code is not None:
            ids = vocab.state_by_code.get(code, [])
            ev += [("corpus_folder_code", "state", sid) for sid in ids]
        # A name match counts only for a folder already known to be a corpus
        # state folder: one in CORPUS_FOLDER_CODE, or one placements were
        # filed from. Any other top-level folder -- "Lakshadweep", "Others",
        # "Temporary" -- is left unmapped for a person, even when pop_states
        # has an entry of that name: a folder outside the corpus's own state
        # list may not be a state at all, and nothing here guesses.
        known_folder = code is not None or bool(by_state_raw.get(norm(top)))
        if known_folder:
            ev += [("state_name", "state", sid) for sid in sorted(vocab.state_by_name.get(_state_name(top), ()))]
        state = _decide(Side(kind="state"), ev, vocab)
        if code is not None and not vocab.state_by_code.get(code):
            state.notes.append(f"LGD code {code} has no pop_states entry")
        if top and not known_folder:
            state.notes.append(f"{top!r} is not a known corpus state folder (languages.CORPUS_FOLDER_CODE) and no "
                               "placement was filed from it: not mapped by name. If it is a state, give its "
                               "pop_states id in override_state_id.")

        # -- the folder under it --
        folder = Side()
        if not second:
            folder.notes.append("files directly in the state folder: no crop or organisation folder")
        else:
            same = by_pair.get((norm(top), norm(second)), [])
            placed = same or by_crop_raw.get(norm(second), [])
            method = "existing_placements" if same else "existing_placements_other_states"
            ev = [(method, k, i) for k, i in sorted(set(placed))]
            ev += [("crop_alias", CROP, i) for i in sorted(vocab.alias.get(norm(second), ()))]
            ev += [("crop_name", CROP, i) for i in sorted(vocab.crop_by_name.get(norm(second), ()))]
            ev += [("org_name", ORG, i) for i in sorted(vocab.org_by_name.get(norm(second), ()))]
            folder = _decide(folder, ev, vocab)

        o = overrides.get((top, second))
        if o:
            if o["state_id"]:
                state = _apply_override(state, "state", o["state_id"], vocab)
            if o["folder_kind"] or o["folder_id"]:
                folder = _apply_override(folder, o["folder_kind"], o["folder_id"], vocab)
        out[(top, second)] = FolderMapping(top, second, state, folder)
    return out


MAPPING_COLUMNS = [
    "top_level_folder", "second_level_folder", "status", "reason",
    "state_status", "state_id", "state_name", "state_methods", "state_candidates",
    "folder_status", "folder_kind", "folder_id", "folder_name", "folder_methods", "folder_candidates",
    "notes", "files", "pdf_files", "files_created_since_cutoff", "files_missing_created_time",
    "files_held_for_review", "existing_placements",
    # Left blank, for the reviewer: fill these in and pass the file back with
    # --mapping-overrides. Ids only, of entries that already exist.
    "override_state_id", "override_folder_kind", "override_folder_id",
]


def mapping_rows(mappings: dict, files: list[dict], cat: Catalogue, cutoff_ms: int) -> list[dict]:
    counts: dict[tuple[str, str], Counter] = defaultdict(Counter)
    for f in files:
        c = counts[(f.get("top_level_folder") or "", f.get("second_level_folder") or "")]
        c["files"] += 1
        c["pdf_files"] += f.get("extension") == "pdf"
        created = f.get("created_time_ms")
        c["files_created_since_cutoff"] += created is not None and created >= cutoff_ms
        c["files_missing_created_time"] += created is None
        c["files_held_for_review"] += held_reason(f) is not None
    placed = Counter((norm(p.get("state_raw")), norm(p.get("crop_raw"))) for p in cat.placements)
    rows = []
    for key, m in mappings.items():
        cand = lambda side: "|".join(f"{k}:{i}:{n}" for k, i, n in side.candidates)
        empty = counts[key]["files"] == 0
        rows.append({
            "top_level_folder": m.top_level_folder, "second_level_folder": m.second_level_folder,
            "status": NO_FILES if empty else m.status,
            "reason": "no file in this folder or below it" if empty else m.reason,
            "state_status": m.state.status, "state_id": m.state.id, "state_name": m.state.name,
            "state_methods": m.state.methods, "state_candidates": cand(m.state),
            "folder_status": m.folder.status, "folder_kind": m.folder.kind if m.folder.status == MAPPED else None,
            "folder_id": m.folder.id, "folder_name": m.folder.name,
            "folder_methods": m.folder.methods, "folder_candidates": cand(m.folder),
            "notes": m.state.notes + m.folder.notes,
            "existing_placements": placed.get((norm(m.top_level_folder), norm(m.second_level_folder)), 0),
            **{k: counts[key][k] for k in ("files", "pdf_files", "files_created_since_cutoff",
                                            "files_missing_created_time", "files_held_for_review")},
        })
    return rows
