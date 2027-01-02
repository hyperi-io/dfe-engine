#  Project:      dfe-engine
#  File:         packs/console.py
#  Purpose:      A pack's dashboards and saved searches, and keeping the console in step with them
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The console half of a pack.

The install record holds the content, and the console holds each org's own copy of it.
:func:`push_console` compares the two, so a console that was down catches up on a later pass.
"""

import re
from collections.abc import Awaitable, Callable, Iterator, Mapping
from typing import Any, Protocol

from dfe_engine.packs.manifest import PACK_NAME_PATTERN, PackItem
from dfe_engine.packs.record import ConsoleObject, InstallRecord, StoredRecords, content_hash

DASHBOARDS = "console/dashboards"
SEARCHES = "console/searches"

# What the console's own routes call each kind.
CONSOLE_KINDS: Mapping[str, str] = {DASHBOARDS: "dashboard", SEARCHES: "search"}
# Where a dashboard's filter names several.
_SOURCE_LISTS = ("sources", "appliesToSourceIds")


_BEHIND = "console: the deploy repo's remote didn't answer"


class PackConsole(Protocol):
    """The console's pack routes. Each call returns None when the console didn't answer."""

    async def list_packs(self) -> list[dict[str, Any]] | None:
        """List each pack the console holds, with its digest and whether it is applied."""
        ...

    async def put_pack(self, name: str, body: dict[str, Any]) -> list[dict[str, Any]] | None:
        """Bring the pack's teams to its set, returning each object that could not be written."""
        ...

    async def delete_pack(self, name: str) -> list[dict[str, Any]] | None:
        """Take a pack off every team, returning each object that could not be removed."""
        ...


def _children(doc: Mapping[str, Any], key: str) -> Iterator[Mapping[str, Any]]:
    held = doc.get(key)
    for child in held if isinstance(held, list) else []:
        if isinstance(child, Mapping):
            yield child


def _tile_configs(doc: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    configs = (tile.get("config") for tile in _children(doc, "tiles"))
    return [config for config in configs if isinstance(config, Mapping)]


def _sources_named(doc: Mapping[str, Any]) -> list[Any]:
    """Return what each part of a dashboard or saved search gives as its source.

    A dashboard's part can take it from a ``$variable``, which names none.
    """
    filters, configs = list(_children(doc, "filters")), _tile_configs(doc)
    found = [part.get("source") for part in (*filters, *configs)]
    for held in filters:
        named = [held.get(key) for key in _SOURCE_LISTS]
        found += [name for names in named if isinstance(names, list) for name in names]
    for config in configs:
        match config.get("onClick"):
            case {"type": "search", "target": {"mode": "id", "id": linked}}:
                found.append(linked)
    fixed = [name for name in found if not (isinstance(name, str) and name.startswith("$"))]
    return [name for name in (doc.get("source"), *fixed) if name not in (None, "")]


def sources_read(doc: Mapping[str, Any]) -> set[str]:
    """Return the name of each source a dashboard or saved search reads."""
    return {name for name in _sources_named(doc) if isinstance(name, str)}


def console_problem(item: PackItem) -> str | None:
    """Return why the console could never show a dashboard or saved search, None where it can."""
    if not isinstance(item.doc.get("name"), str) or not item.doc["name"].strip():
        return "it has no name"
    if item.kind == DASHBOARDS and not isinstance(item.doc.get("tiles"), list):
        return "it has no list of tiles"
    if not all(isinstance(name, str) and name.strip() for name in _sources_named(item.doc)):
        return "the name of a source is blank or isn't text"
    if item.kind == SEARCHES and not item.doc.get("source"):
        return "it names no source"
    if any("alert" in config for config in _tile_configs(item.doc)):
        return "a tile has an alert, and a pack alerts through its hunts"
    return None


def push_body(record: InstallRecord, team_of: Callable[[str], str]) -> dict[str, Any]:
    """Return what the console is sent for one installed pack.

    Args:
        record: The pack's install record.
        team_of: Gives the console team an org's users are in.
    """
    body: dict[str, Any] = {
        "teams": [team_of(org) for org in record.orgs],
        "objects": [
            {"kind": CONSOLE_KINDS[held.kind], "name": held.id, "spec": held.doc}
            for held in record.console
        ],
    }
    return {**body, "digest": content_hash(body, ())}


def _refusals(pack: str, failed: list[dict[str, Any]] | None) -> list[str]:
    """Return one line for each object the console didn't take of a change to *pack*."""
    if failed is None:
        return [f"console: it didn't take the change to pack {pack!r}"]
    return [
        f"console: {f.get('kind')} {f.get('name')} of pack {pack!r} on {f.get('team')}: "
        f"{f.get('reason')}"
        for f in failed
    ]


async def push_console(
    console: PackConsole,
    read: Callable[[], Awaitable[StoredRecords | None]],
    team_of: Callable[[str], str],
) -> tuple[dict[str, str] | None, list[str]]:
    """Bring the console to what the install records hold.

    Args:
        console: The console's pack routes.
        read: Reads the install records on main as it is now, None where main can't be read.
        team_of: Gives the console team an org's users are in.

    Returns:
        The digest of each pack the console holds in full, None when it didn't answer.
        Then what it didn't take, each with its reason.
    """
    listed = await console.list_packs()
    if listed is None:
        return None, ["console: it didn't answer"]
    # Any other name could send a delete to a pack that is still wanted.
    held = {
        name: pack
        for pack in listed
        if re.fullmatch(PACK_NAME_PATTERN, name := str(pack.get("name")))
    }
    # Read after the listing, so a pack the console holds and no record names was removed.
    records = await read()
    if records is None:
        return None, [_BEHIND]
    wanted = {name: push_body(r, team_of) for name, r in records.good.items() if r.console}
    applied: dict[str, str] = {}
    left: list[str] = []
    # A pack whose record can't be read keeps what the console has.
    for name in sorted(held.keys() - wanted.keys() - records.broken.keys()):
        # Another engine may have installed it again since.
        if (now := await read()) is None:
            left.append(_BEHIND)
            break
        if name not in now.broken and not (name in now.good and now.good[name].console):
            left += _refusals(name, await console.delete_pack(name))
            # An install that landed while the delete ran is put back below.
            if (after := await read()) and name in after.good and after.good[name].console:
                wanted[name] = push_body(after.good[name], team_of)
                del held[name]
    for name, body in wanted.items():
        there = held.get(name, {})
        if not (there.get("applied") is True and there.get("digest") == body["digest"]):
            if refused := _refusals(name, await console.put_pack(name, body)):
                left += refused
                continue
        applied[name] = body["digest"]
    return applied, left


def console_object(item: PackItem) -> ConsoleObject:
    """Return *item* as the install record holds it."""
    return ConsoleObject(kind=item.kind, id=item.name, doc=dict(item.doc))
