#!/usr/bin/env python3
"""rm_listing.py -- answer many `rmapi stat` questions with a few folder listings.

Why this exists (2026-10-01). rm_pull used to ask the cloud
about each ledger entry with its own `rmapi stat`, one rmapi process per
document. A live whole-ledger dry run drew a 429 on the reMarkable SYNC
endpoint at the 36th process, ~19s in. stat_many asks the same question with
one `rmapi -json ls` per distinct ancestor folder: the 12-entry reading desk
costs 3 calls instead of 12, and the 112-entry ledger about 5 instead of 112,
because a folder that is gone answers for every document under it.

The contract is PARITY WITH `rmapi stat`, read off the rmapi source at the
pinned 74a8e2e rather than assumed:

  - stat resolves every segment by EXACT, case-sensitive name
    (model.Node.FindByName) and answers "file doesn't exist" otherwise.
  - `ls <folder>` resolves its LAST segment as a case-insensitive glob
    (FindByPattern), and when that glob matches several nodes it lists the
    nodes themselves rather than their children.

So a listing is never trusted to be the folder that was asked for. The
folder's ID comes from its PARENT's listing (matched exactly, like stat), and
every child the folder's own listing returns must carry that ID as `parent`.
Anything that cannot be verified -- duplicate names, a parent mismatch, an
rmapi too old for -json -- is answered by the caller's per-path stat instead.
A guess is never returned: an "absent" here is a listing that was read and did
not contain the name, which is exactly what stat's "file doesn't exist" means.

Results carry the same shape and the same three statuses as rm_pull's
rmapi_stat: ("found", <stat JSON keys>), ("absent", None) or
("unreachable", None). The `-json ls` fields are the same Document fields stat
serialises, lower-camel-cased, so ModifiedClient comes back verbatim.

A 429 is not handled here: run_rmapi raises RmapiThrottledError and this lets
it through, so the whole batch stops, as every other throttled call does.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from rm_config import RmapiError, run_rmapi

StatResult = tuple[str, "dict[str, Any] | None"]
Runner = Callable[..., subprocess.CompletedProcess]

FOLDER_TYPE = "CollectionType"
LIST_TIMEOUT_S = 120.0

# rmapi's not-found wordings (old release / build 74a8e2e). rm_pull and
# rm_lightroom keep the same pattern.
_ABSENT_RE = re.compile(r"(?:entry|file) doesn'?t exist")
# What an rmapi older than 256aeac (v0.0.33, 2025-12) says about -json.
_NO_JSON_FLAG = "flag provided but not defined"

# Document field names as `rmapi stat` prints them (model.Document has no json
# tags), mapped from the lower-camel names `rmapi -json ls` prints.
_STAT_KEYS = {"id": "ID", "name": "Name", "version": "Version",
              "modifiedClient": "ModifiedClient", "type": "Type",
              "currentPage": "CurrentPage", "starred": "Starred",
              "parent": "Parent", "tags": "Tags"}


@dataclass(frozen=True)
class BatchStat:
    """Every requested path's answer, plus what it cost."""
    results: dict[str, StatResult]
    listings: int   # rmapi -json ls calls made
    fallbacks: int  # paths handed to the per-path stat


@dataclass(frozen=True)
class _Folder:
    status: str                       # ok | absent | unreachable | unverified
    children: tuple[dict, ...] = ()


def _segments(path: str) -> tuple[str, ...]:
    """Path segments as rmapi's NodeByPath walks them ("" and "." skipped)."""
    if not path.startswith("/"):
        raise ValueError(f"device path must be absolute: {path!r}")
    segs = tuple(s for s in path.split("/") if s not in ("", "."))
    if not segs:
        raise ValueError(f"device path names no entry: {path!r}")
    return segs


def _as_stat(child: dict) -> dict[str, Any]:
    return {stat_key: child.get(ls_key) for ls_key, stat_key in _STAT_KEYS.items()}


class _Resolver:
    """Lists each folder at most once and remembers what it found."""

    def __init__(self, run: Runner) -> None:
        self.run = run
        self.listings = 0
        self._cache: dict[tuple[str, ...], _Folder] = {}

    def folder(self, segs: tuple[str, ...]) -> _Folder:
        if segs not in self._cache:
            self._cache[segs] = self._resolve(segs)
        return self._cache[segs]

    def _resolve(self, segs: tuple[str, ...]) -> _Folder:
        if not segs:
            return self._list("/", expected_parent=None)
        parent = self.folder(segs[:-1])
        if parent.status != "ok":
            return parent
        matches = [c for c in parent.children if c.get("name") == segs[-1]]
        if not matches:
            return _Folder("absent")
        if len(matches) > 1:
            return _Folder("unverified")  # stat takes whichever comes first
        node = matches[0]
        if node.get("type") != FOLDER_TYPE:
            return _Folder("absent")  # a document cannot have children
        return self._list("/" + "/".join(segs), expected_parent=node.get("id"))

    def _list(self, path: str, expected_parent: str | None) -> _Folder:
        self.listings += 1
        try:
            proc = self.run("-json", "ls", path, check=False,
                            timeout=LIST_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            return _Folder("unreachable")
        if proc.returncode != 0:
            combined = f"{proc.stdout or ''}\n{proc.stderr or ''}"
            if _NO_JSON_FLAG in combined:
                return _Folder("unverified")
            if expected_parent is not None and _ABSENT_RE.search(combined.lower()):
                # The parent listing just named this folder; a listing that
                # cannot find it is an inconsistency, not an answer.
                return _Folder("unverified")
            return _Folder("unreachable")
        try:
            children = json.loads(proc.stdout)
        except ValueError:
            return _Folder("unreachable")
        if not isinstance(children, list) or not all(isinstance(c, dict)
                                                     for c in children):
            return _Folder("unreachable")
        if expected_parent is not None and any(
                c.get("parent") != expected_parent for c in children):
            return _Folder("unverified")  # ls's glob found some other node
        return _Folder("ok", tuple(children))


def list_folder(path: str, run: Runner = run_rmapi) -> tuple[str, list[dict]]:
    """One folder's entries as (status, children), children only when "ok".

    status is ok, absent, unreachable or unverified; the last two mean the
    question was not answered, never that the folder is empty.
    """
    folder = _Resolver(run).folder(_segments(path) if path.strip("/") else ())
    return folder.status, list(folder.children)


# ── one entry, for `rmapi mv` and `rmapi rm` ──────────────────────────────

class NotOnTablet(RmapiError):
    """The folder was read and holds no entry of that name."""


class SeveralMatches(RmapiError):
    """rmapi would act on more entries than the one that was named."""


# What rmapi reads as pattern syntax in the last segment of an mv or rm path.
_PATTERN_CHARS = re.compile(r"[*?\[\]\\]")


def one_entry(path: str, run: Runner = run_rmapi) -> tuple[str, dict]:
    """The argument that makes `rmapi mv` or `rm` act on `path` alone, and its entry.

    Both match the last segment as a case-insensitive pattern (FindByPattern at
    74a8e2e): rm deletes every match, mv renames whichever comes first. So a
    title such as "[2+2] Photocycloaddition" does not match itself and does match
    "2 Photocycloaddition". Escaping does not work on Windows, so each pattern
    character is sent as `?`, any one character, and the folder is read first to
    prove that this names one entry, and the right one.
    """
    folder, name = path.rsplit("/", 1)
    status, siblings = list_folder(folder, run)
    if status not in ("ok", "absent"):
        raise RmapiError(f"could not list {folder or '/'} on the tablet ({status})")
    wanted = re.compile("".join(
        "." if _PATTERN_CHARS.match(c) else re.escape(c) for c in name.lower()), re.DOTALL)
    matches = [n for n in siblings if wanted.fullmatch(n["name"].lower())]
    if not any(n["name"] == name for n in matches):
        raise NotOnTablet(f"{path} is not on the tablet")
    if len(matches) > 1:
        raise SeveralMatches(
            f"the tablet would match {len(matches)} entries for this name, not one: "
            + ", ".join(repr(n["name"]) for n in matches)
            + ". Look at each for handwriting, then rename or remove one on the tablet")
    return f"{folder}/{_PATTERN_CHARS.sub('?', name)}", matches[0]


def one_document(path: str, run: Runner = run_rmapi) -> tuple[str, dict]:
    """one_entry, refusing a folder."""
    argument, node = one_entry(path, run)
    if node["type"] == FOLDER_TYPE:
        raise SeveralMatches(f"{path} is a folder, not a document")
    return argument, node


def _answer(folder: _Folder, leaf: str) -> StatResult | None:
    """The stat-equivalent answer for `leaf` in `folder`, or None when only a
    real stat can say."""
    if folder.status == "absent":
        return ("absent", None)
    if folder.status == "unreachable":
        return ("unreachable", None)
    if folder.status != "ok":
        return None
    matches = [c for c in folder.children if c.get("name") == leaf]
    if not matches:
        return ("absent", None)
    if len(matches) > 1:
        return None
    return ("found", _as_stat(matches[0]))


def stat_many(paths: Iterable[str],
              fallback_stat: Callable[[str], StatResult],
              run: Runner = run_rmapi) -> BatchStat:
    """Answer `rmapi stat` for every path with as few rmapi calls as possible.

    `fallback_stat(path)` is the caller's own per-path stat; it answers only
    the paths the listings could not verify. Raises ValueError on a relative
    path and lets RmapiThrottledError (and other lane-wide errors) through.
    """
    resolver = _Resolver(run)
    results: dict[str, StatResult] = {}
    pending: list[str] = []
    for path in dict.fromkeys(paths):
        segs = _segments(path)
        answer = _answer(resolver.folder(segs[:-1]), segs[-1])
        if answer is None:
            pending.append(path)
        else:
            results[path] = answer
    for path in pending:
        results[path] = fallback_stat(path)
    return BatchStat(results=results, listings=resolver.listings,
                     fallbacks=len(pending))
