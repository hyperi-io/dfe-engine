#!/usr/bin/env python3
#  Project:      dfe-engine
#  File:         scripts/route_map.py
#  Purpose:      Generate the API route map: where each operation moves in the resource hierarchy
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

r"""Write ``docs/reference/api-route-map.md``: where each API operation goes in the resource hierarchy.

The page joins three inputs and is never edited by hand:

- the app's own spec, so every operation in it has exactly one row
- ``route-plan.toml``, where each operation goes and why
- ``route-consumers.json``, how many files in each consumer repo name each path

A row's operation id and CLI command come from its new path, parsed by the
``HIERARCHY`` the app names its own operations with. A new path that breaks a
hierarchy rule, an operation with no row and a row for no operation all stop the
run, so the page cannot drift from the code. A route the app serves but leaves out
of the spec has no row, and the page lists it under its own heading.

Usage::

    uv run python scripts/generate_openapi.py
    uv run python scripts/route_map.py --refresh-consumers \
        --repo dfe-ui=/projects/dfe-ui --repo dfe-infra=/projects/dfe-infra \
        --repo dfe-docker=/projects/dfe-docker

The first regenerates the spec and this page. The second searches each consumer at
``--ref`` (default ``origin/main``) and this repo's CLI at HEAD, rewrites
``route-consumers.json``, then the page.
"""

import argparse
import json
import re
import subprocess
import sys
import tomllib
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi.routing import APIRoute, iter_route_contexts
from scalo.api import OperationName
from scalo.logger import setup

from dfe_engine.api.conventions import HIERARCHY

SPEC_DIR = Path(__file__).resolve().parent
REPO_ROOT = SPEC_DIR.parent
PLAN_FILE = SPEC_DIR / "route-plan.toml"
CONSUMERS_FILE = SPEC_DIR / "route-consumers.json"
MAP_FILE = REPO_ROOT / "docs" / "reference" / "api-route-map.md"

STATUSES = ("moved", "merged", "unchanged", "frozen", "decide", "removed")
STATUS_LABELS = {"merged": "merged into"}
# A row in these states names where it goes, so its target is parsed and checked.
PLACED = frozenset({"moved", "merged", "unchanged"})
METHODS = frozenset({"GET", "PUT", "PATCH", "POST", "DELETE"})
METHOD_ORDER = ("GET", "POST", "PUT", "PATCH", "DELETE")

# Each consumer: its label in the page, the paths searched, and paths skipped as generated from the spec.
CONSUMERS: dict[str, tuple[str, tuple[str, ...], tuple[str, ...]]] = {
    "dfe-ui": (
        "ui",
        ("apps", "packages"),
        ("packages/dfe-engine-types/specs", "packages/dfe-engine-types/types"),
    ),
    "dfe-infra": ("infra", ("scripts",), ()),
    "dfe-docker": ("docker", (".",), ()),
    "dfe-engine": ("cli", ("src/dfe_engine/cli",), ()),
}
SELF = "dfe-engine"

_SEGMENT = r"(?:\$\{[^}/]*\}|\{[^}/]*\}|%[sd]|[A-Za-z0-9_-])+"
_CANDIDATE = re.compile(rf"/api/v1((?:/{_SEGMENT})*)(/?)")
_PARAM = re.compile(r"\{[^}]*\}")


class RouteMapError(ValueError):
    """The plan disagrees with the app, or proposes a path the hierarchy refuses."""


@dataclass(frozen=True, slots=True)
class Row:
    """One operation the engine serves today, and where it goes."""

    method: str
    path: str
    status: str
    new_method: str
    new_path: str
    verb: str | None
    note: str | None

    @property
    def key(self) -> str:
        """``"<METHOD> <path>"`` the engine serves today."""
        return f"{self.method} {self.path}"

    @property
    def target(self) -> str:
        """``"<METHOD> <path>"`` it moves to, the same as :attr:`key` when it stays."""
        return f"{self.new_method} {self.new_path}"


def _split(operation: str, where: str) -> tuple[str, str]:
    method, _, path = operation.partition(" ")
    if method not in METHODS or not path.startswith("/"):
        raise RouteMapError(f"{where}: {operation!r} is not '<METHOD> <path>'")
    return method, path


def load_plan(path: Path = PLAN_FILE) -> tuple[list[Row], dict[str, str]]:
    """The plan's rows and notes, each row checked for the fields its status needs.

    Raises:
        RouteMapError: Naming every malformed row.
    """
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    notes: dict[str, str] = data.get("notes", {})
    rows: list[Row] = []
    errors: list[str] = []
    for entry in data.get("routes", []):
        try:
            method, old = _split(entry["old"], "old")
            status = entry["status"]
            if status not in STATUSES:
                raise RouteMapError(f"{entry['old']}: unknown status {status!r}")
            new = entry.get("new")
            if status in {"moved", "merged"} and not new:
                raise RouteMapError(f"{entry['old']}: a {status} row names its new path")
            if status not in {"moved", "merged"} and new:
                raise RouteMapError(f"{entry['old']}: a {status} row names no new path")
            new_method, new_path = _split(new, "new") if new else (method, old)
            note = entry.get("note")
            if status in {"decide", "frozen"} and not note:
                raise RouteMapError(f"{entry['old']}: a {status} row names its note")
            if note and note not in notes:
                raise RouteMapError(f"{entry['old']}: no note {note!r} in [notes]")
            rows.append(Row(method, old, status, new_method, new_path, entry.get("verb"), note))
        except (KeyError, RouteMapError) as exc:
            errors.append(str(exc) if isinstance(exc, RouteMapError) else f"{entry}: missing {exc}")
    unused = sorted(set(notes) - {row.note for row in rows})
    errors.extend(f"note {name!r} is used by no row" for name in unused)
    if errors:
        raise RouteMapError("\n".join(errors))
    return rows, notes


def _target_name(row: Row) -> OperationName:
    return HIERARCHY.parse(f"{row.new_path}", row.new_method, verb=row.verb)


def check_plan(rows: list[Row], operations: set[str]) -> None:
    """Hold the plan to the app's operations and to the hierarchy.

    Args:
        rows: The plan's rows.
        operations: ``"<METHOD> <path>"`` for each operation the app serves.

    Raises:
        RouteMapError: Naming every operation with no row, row for no operation,
            new path the hierarchy refuses, shared target, dangling merge and question named for a root.
    """
    errors: list[str] = []
    seen = Counter(row.key for row in rows)
    errors.extend(f"{key}: {count} rows" for key, count in sorted(seen.items()) if count > 1)
    placed = {row.target for row in rows if row.status in {"moved", "unchanged"}}
    for operation in sorted(operations):
        if operation not in seen and operation not in placed:
            errors.append(f"{operation}: served, but the plan has no row for it")
    for row in rows:
        if row.key not in operations and not (row.status in PLACED and row.target in operations):
            errors.append(f"{row.key}: neither it nor its new path is served")
    targets: dict[str, list[str]] = defaultdict(list)
    for row in rows:
        if row.status not in PLACED:
            continue
        name = _target_name(row)
        problems = list(name.problems)
        if name.depth > HIERARCHY.max_depth:
            problems.append(f"{name.depth} levels, over {HIERARCHY.max_depth}")
        if problems:
            errors.append(f"{row.key} -> {row.target}: {'; '.join(problems)}")
        if row.status != "merged":
            targets[name.operation_id].append(row.key)
    errors.extend(
        f"{oid}: the target of {', '.join(keys)}"
        for oid, keys in sorted(targets.items())
        if len(keys) > 1
    )
    for row in rows:
        if row.status == "merged" and row.target not in placed:
            errors.append(
                f"{row.key}: merged into {row.target}, which no moved or unchanged row produces"
            )
    roots = {_target_name(row).group for row in rows if row.status in PLACED}
    questions = {row.note for row in rows if row.status == "decide"}
    errors.extend(
        f"{name}: a question named for a root takes the root's heading anchor"
        for name in sorted(roots & questions)
    )
    if errors:
        raise RouteMapError("\n".join(errors))


def template_parts(path: str) -> list[str]:
    """A route template's segments below ``/api/v1``."""
    return path.removeprefix("/api/v1").strip("/").split("/")


def _resolve(segments: list[str], templates: list[tuple[str, list[str]]]) -> str | None:
    """The most specific template a consumer's path matches: literal segments beat parameters."""
    best, best_score = None, -1
    for template, parts in templates:
        if len(parts) != len(segments):
            continue
        score = 0
        for want, got in zip(parts, segments, strict=True):
            if want.startswith("{"):
                continue
            if "{" in got or "%" in got or want != got:
                break
            score += 1
        else:
            if score > best_score:
                best, best_score = template, score
    return best


def paths_named(text: str, templates: list[tuple[str, list[str]]]) -> tuple[set[str], set[str]]:
    """The engine paths a file names, and the ``/api/v1`` paths it names that match none.

    A segment written as a template expression (``${name}``, ``{name}``, ``%s``)
    matches a path parameter, and a trailing slash stands for one.
    """
    found: set[str] = set()
    unmatched: set[str] = set()
    for match in _CANDIDATE.finditer(text):
        segments = [segment for segment in match.group(1).split("/") if segment]
        if match.group(2):
            segments.append("{}")
        if not segments:
            continue
        template = _resolve(segments, templates)
        if template is None:
            unmatched.add(match.group(0))
        else:
            found.add(template)
    return found, unmatched


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode not in (0, 1):
        raise RouteMapError(f"git {' '.join(args)} in {repo}: {result.stderr.strip()}")
    return result.stdout


def scan_consumer(
    repo: Path, ref: str, name: str, templates: list[tuple[str, list[str]]]
) -> tuple[str, Counter[str], list[str]]:
    """Search one consumer at ``ref``: its commit, files naming each path, and unmatched paths."""
    _, include, exclude = CONSUMERS[name]
    commit = _git(repo, "rev-parse", ref).strip()
    pathspecs = [*include, *(f":(exclude){path}" for path in exclude)]
    listed = _git(repo, "grep", "-l", "-I", "-F", "/api/v1/", commit, "--", *pathspecs)
    counts: Counter[str] = Counter()
    unmatched: set[str] = set()
    for line in listed.splitlines():
        path = line.split(":", 1)[1]
        found, missed = paths_named(_git(repo, "show", f"{commit}:{path}"), templates)
        counts.update(found)
        unmatched |= missed
    return commit, counts, sorted(unmatched)


def refresh_consumers(
    spec: dict[str, Any], repos: dict[str, Path], ref: str, unlisted: Sequence[str] = ()
) -> dict[str, Any]:
    """Search every consumer for each served path and write ``route-consumers.json``."""
    paths = [path for path in spec["paths"] if path.startswith("/api/v1/")]
    paths += [key.split(" ", 1)[1] for key in unlisted]
    templates = [(path, template_parts(path)) for path in dict.fromkeys(paths)]
    snapshot: dict[str, Any] = {"repos": {}, "counts": defaultdict(dict), "unmatched": {}}
    for name in CONSUMERS:
        repo, at = (REPO_ROOT, "HEAD") if name == SELF else (repos[name], ref)
        commit, counts, unmatched = scan_consumer(repo, at, name, templates)
        snapshot["repos"][name] = {"ref": at, "commit": commit}
        for path, files in counts.items():
            snapshot["counts"][path][name] = files
        snapshot["unmatched"][name] = unmatched
    snapshot["counts"] = {
        path: dict(sorted(by.items())) for path, by in sorted(snapshot["counts"].items())
    }
    CONSUMERS_FILE.write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8", newline="\n")
    return snapshot


def _code(text: str) -> str:
    return f"`{text}`"


def _consumers(path: str, counts: dict[str, dict[str, int]]) -> str:
    by = counts.get(path, {})
    cells = [f"{CONSUMERS[name][0]} {by[name]}" for name in CONSUMERS if by.get(name)]
    return ", ".join(cells) or "0"


def _renamed_only(row: Row) -> bool:
    same_shape = _PARAM.sub("{}", row.path) == _PARAM.sub("{}", row.new_path)
    return (
        row.status == "moved"
        and row.method == row.new_method
        and same_shape
        and row.path != row.new_path
    )


API_PREFIX = "/api/v1"


@dataclass(frozen=True, slots=True)
class Cells:
    """The text of each cell in one row."""

    old: str
    new: str
    operation_id: str
    cli: str
    status: str
    consumers: str
    note: str


def _short(path: str) -> str:
    """``path`` below ``/api/v1``, the prefix every path on the page shares."""
    return path.removeprefix(API_PREFIX) or "/"


def _command(hierarchy: Sequence[str], verb: str) -> str:
    return _code(f"dfe {' '.join(hierarchy)} {verb}")


def _spec_command(operation: dict[str, Any]) -> str:
    """The ``dfe`` command the spec gives an operation, or ``-`` where it hides it from the CLI."""
    declared = operation.get("x-scalo", {})
    if declared.get("cli", {}).get("hidden") or "hierarchy" not in declared:
        return "-"
    return _command(declared["hierarchy"], declared["verb"])


def _row_cells(row: Row, operations: dict[str, Any], notes: dict[str, str], used: str) -> Cells:
    old = _code(f"{row.method} {_short(row.path)}")
    if row.status in PLACED:
        name = _target_name(row)
        note = notes.get(row.note or "", "")
        if not note and _renamed_only(row):
            note = "Same URL: the path parameter is renamed."
        return Cells(
            old,
            _code(f"{row.new_method} {_short(row.new_path)}"),
            _code(name.operation_id),
            _command(name.hierarchy, name.verb),
            STATUS_LABELS.get(row.status, row.status),
            used,
            note,
        )
    if row.status == "frozen":
        operation = operations.get(row.key, {})
        current = _code(operation.get("operationId", "-"))
        return Cells(old, old, current, _spec_command(operation), "frozen", used, "")
    return Cells(old, "-", "-", "-", row.status, used, "")


def _ordered(rows: list[Row]) -> list[Row]:
    """Rows by path, then method, so one path's methods sit together."""
    return sorted(rows, key=lambda row: (row.path, METHOD_ORDER.index(row.method)))


FOLD_ROWS = 16


def _align(values: list[str]) -> str:
    """The delimiter cell for a column: right for numbers, left for anything else."""
    return "---:" if values and all(value.isdigit() for value in values) else "---"


def _grid(header: list[str], body: list[list[str]], numeric_last: bool = False) -> list[str]:
    """A table with one space inside each cell, the last column aligned by what it holds."""
    delimiters = ["---"] * len(header)
    if numeric_last:
        delimiters[-1] = _align([row[-1] for row in body])
    lines = ["| " + " | ".join(header) + " |", "| " + " | ".join(delimiters) + " |"]
    lines += ["| " + " | ".join(row) + " |" for row in body]
    return lines


def _fold(summary: str, lines: list[str], rows: int) -> list[str]:
    """``lines`` inside a ``<details>`` block when the table is long, else as they are."""
    if rows < FOLD_ROWS:
        return lines
    return ["<details>", f"<summary>{summary}</summary>", "", *lines, "", "</details>"]


def _routing_table(rows: list[Row], cells: dict[str, Cells], lead: str, summary: str) -> list[str]:
    """Where each row goes, its consumer count and a numbered note where the plan gives one."""
    numbers: dict[str, int] = {}
    body = []
    for row in _ordered(rows):
        cell = cells[row.key]
        status = cell.status
        if cell.note:
            status += f" [{numbers.setdefault(cell.note, len(numbers) + 1)}]"
        body.append([cell.old, cell.new, status, cell.consumers])
    lines = [lead, "", *_grid(["Old", "New", "Status", "Consumers"], body, True)]
    if numbers:
        lines += ["", "Notes:", ""]
        lines += [f"{number}. {note}" for note, number in numbers.items()]
    return _fold(summary, lines, len(rows))


def _names_table(rows: list[Row], cells: dict[str, Cells], lead: str, summary: str) -> list[str]:
    """The operation id and CLI command of each new path, once for a path many rows reach."""
    seen: dict[tuple[str, str], list[str]] = {}
    for row in rows:
        cell = cells[row.key]
        key = (row.new_path, row.new_method)
        seen[key] = [f"`{row.new_method} {_short(row.new_path)}`", cell.operation_id, cell.cli]
    ordered = sorted(seen, key=lambda key: (key[0], METHOD_ORDER.index(key[1])))
    body = [seen[key] for key in ordered]
    lines = [lead, "", *_grid(["New", "Operation id", "CLI"], body)]
    return _fold(summary, lines, len(body))


def _frozen_table(rows: list[Row], cells: dict[str, Cells], lead: str, summary: str) -> list[str]:
    body = []
    for row in _ordered(rows):
        cell = cells[row.key]
        body.append([cell.old, cell.operation_id, cell.cli, cell.consumers])
    lines = [
        lead,
        "",
        *_grid(["Operation", "Operation id", "CLI", "Consumers"], body, True),
    ]
    return _fold(summary, lines, len(rows))


def _open_table(rows: list[Row], cells: dict[str, Cells], lead: str, summary: str) -> list[str]:
    body = [[cells[row.key].old, cells[row.key].consumers] for row in _ordered(rows)]
    lines = [lead, "", *_grid(["Operation", "Consumers"], body, True)]
    return _fold(summary, lines, len(rows))


def _unlisted_table(unlisted: Sequence[str], counts: dict[str, dict[str, int]]) -> list[str]:
    """The served operations the spec leaves out, with the consumer files naming each path."""
    body = []
    for key in sorted(unlisted, key=lambda key: (key.split(" ", 1)[1], key)):
        method, path = key.split(" ", 1)
        body.append([_code(f"{method} {_short(path)}"), _consumers(path, counts)])
    return _grid(["Operation", "Consumers"], body, True)


def _count(n: int, what: str) -> str:
    return f"{n} {what}" if n == 1 else f"{n} {what}s"


def render(
    spec: dict[str, Any],
    rows: list[Row],
    notes: dict[str, str],
    consumers: dict[str, Any],
    unlisted: Sequence[str] = (),
) -> str:
    """The route map page for ``spec`` under the plan, deterministic for the same inputs.

    Args:
        spec: The app's OpenAPI document.
        rows: The plan's rows.
        notes: The plan's notes.
        consumers: The consumer snapshot.
        unlisted: ``"<METHOD> <path>"`` for each route the app serves that ``spec`` leaves out.

    Returns:
        The page's Markdown.
    """
    operations = {
        f"{m.upper()} {p}": op for p, item in spec["paths"].items() for m, op in item.items()
    }
    counts = consumers.get("counts", {})
    cells = {
        row.key: _row_cells(row, operations, notes, _consumers(row.path, counts)) for row in rows
    }

    by_status = Counter(row.status for row in rows)
    placed_roots: dict[str, list[Row]] = defaultdict(list)
    grouped: dict[str, dict[str, list[Row]]] = {
        "frozen": defaultdict(list),
        "decide": defaultdict(list),
    }
    for row in rows:
        if row.status in PLACED:
            placed_roots[_target_name(row).group].append(row)
        elif row.status in grouped:
            grouped[row.status][row.note or ""].append(row)
    removed = [row for row in rows if row.status == "removed"]

    repos = consumers.get("repos", {})
    sources = ", ".join(
        f"{CONSUMERS[name][0]} = {name} {repos[name]['commit'][:12]}"
        for name in CONSUMERS
        if name in repos
    )
    left_out = (
        " An operation the engine serves but the schema leaves out is listed under "
        "[Not in the schema](#not-in-the-schema)."
        if unlisted
        else ""
    )
    lines = [
        "# API route map",
        "",
        "Where each engine API operation goes in the resource hierarchy. "
        "`scripts/route_map.py` generates this page from the engine's routes, "
        "`scripts/route-plan.toml` and `scripts/route-consumers.json`: "
        "change those and run `uv run python scripts/generate_openapi.py`, never this page.",
        "",
        "One row per operation in the app's spec, which holds every operation a deployment can serve. "
        "**New** is where it goes, and its operation id and `dfe` CLI command come from that path. "
        "**Consumers** counts the files in each repo that name the old path, whatever the method "
        f"({sources or 'not searched yet'}). "
        f"Every path is below `{API_PREFIX}`.{left_out}",
        "",
        "## Summary",
        "",
        f"The {_count(len(rows), 'operation')}, by what happens to each:",
        "",
        "| Status | Operations | Meaning |",
        "| --- | ---: | --- |",
    ]
    meanings = {
        "moved": "A new path, method or both",
        "merged": "Folded into the operation **New** names",
        "unchanged": "Same method and path",
        "frozen": "Kept as it is",
        "decide": "Not placed yet: see its question",
        "removed": "Gone, with nothing in its place",
    }
    for status in STATUSES:
        lines.append(
            f"| {STATUS_LABELS.get(status, status)} | {by_status[status]} | {meanings[status]} |"
        )
    lines += ["| total | " + str(len(rows)) + " | - |", ""]

    questions = sorted(grouped["decide"].items(), key=lambda item: (-len(item[1]), item[0]))
    if questions:
        lines += [
            "## Questions",
            "",
            f"The {_count(len(questions), 'open question')}, with the operations each holds:",
            "",
            "| Question | Operations |",
            "| --- | ---: |",
        ]
        lines += [f"| [{key}](#{key}) | {len(members)} |" for key, members in questions]
        lines.append("")

    for root in sorted(placed_roots):
        members = placed_roots[root]
        lines += [
            f"## {root}",
            "",
            *_routing_table(
                members,
                cells,
                f"{_count(len(members), 'operation')} under {root}, where each goes and how many "
                "consumer files name its old path:",
                f"Routing under {root}",
            ),
            "",
            *_names_table(
                members,
                cells,
                f"The operation id and CLI command of each new path under {root}:",
                f"Names under {root}",
            ),
            "",
        ]
    for note, members in sorted(grouped["frozen"].items()):
        lines += [
            f"## Frozen: {note}",
            "",
            notes[note],
            "",
            *_frozen_table(
                members,
                cells,
                f"The {_count(len(members), 'frozen operation')} "
                f"{'keeps its path' if len(members) == 1 else 'keep their paths'}:",
                f"Frozen operations under {note}",
            ),
            "",
        ]
    if removed:
        lines += [
            "## Removed",
            "",
            *_open_table(
                removed,
                cells,
                f"The {_count(len(removed), 'removed operation')}, with nothing in place:",
                "Removed operations",
            ),
            "",
        ]
    if questions:
        lines += ["## To decide", ""]
        for key, members in questions:
            lines += [
                f"### {key}",
                "",
                notes[key],
                "",
                *_open_table(
                    members,
                    cells,
                    f"The {_count(len(members), 'operation')} this question holds:",
                    f"Operations under {key}",
                ),
                "",
            ]
    if unlisted:
        lines += [
            "## Not in the schema",
            "",
            f"The {_count(len(unlisted), 'operation')} the engine serves that `openapi.json` "
            "leaves out, so the plan holds no row for it:",
            "",
            *_unlisted_table(unlisted, counts),
            "",
        ]
    return "\n".join(lines).rstrip("\n") + "\n"


def unlisted_operations(app: Any, spec: dict[str, Any]) -> list[str]:
    """``"<METHOD> <path>"`` for each ``/api/v1`` route the app serves that ``spec`` leaves out."""
    listed = {f"{m.upper()} {p}" for p, item in spec["paths"].items() for m in item}
    found: set[str] = set()
    for context in iter_route_contexts(app.routes):
        path, methods = context.path_format, context.methods
        if not isinstance(context.original_route, APIRoute) or path is None or methods is None:
            continue
        if not path.startswith(f"{API_PREFIX}/"):
            continue
        found.update(f"{method} {path}" for method in methods & METHODS)
    return sorted(found - listed)


def build(spec: dict[str, Any], unlisted: Sequence[str] = ()) -> str:
    """The page for ``spec`` from the committed plan and consumer counts.

    Args:
        spec: The app's OpenAPI document.
        unlisted: The routes the app serves that ``spec`` leaves out.

    Returns:
        The page's Markdown.

    Raises:
        RouteMapError: When the plan disagrees with the spec or the hierarchy.
    """
    rows, notes = load_plan()
    operations = {f"{m.upper()} {p}" for p, item in spec["paths"].items() for m in item}
    check_plan(rows, operations)
    consumers = (
        json.loads(CONSUMERS_FILE.read_text(encoding="utf-8")) if CONSUMERS_FILE.exists() else {}
    )
    return render(spec, rows, notes, consumers, unlisted)


def write(spec: dict[str, Any], unlisted: Sequence[str] = ()) -> Path:
    """Write the page for ``spec`` and return its path."""
    MAP_FILE.parent.mkdir(parents=True, exist_ok=True)
    MAP_FILE.write_text(build(spec, unlisted), encoding="utf-8", newline="\n")
    return MAP_FILE


def _product() -> tuple[Any, dict[str, Any]]:
    """The product app and its spec, as ``generate_openapi.py`` builds them."""
    sys.path.insert(0, str(SPEC_DIR))
    from generate_openapi import product_app, product_spec

    app = product_app()
    return app, product_spec(app)


def main(argv: list[str] | None = None) -> int:
    """Regenerate the page, refreshing the consumer counts first when asked."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument(
        "--refresh-consumers",
        action="store_true",
        help="search each consumer repo and rewrite route-consumers.json",
    )
    parser.add_argument(
        "--repo",
        action="append",
        default=[],
        metavar="NAME=PATH",
        help=f"a consumer checkout, for each of {', '.join(n for n in CONSUMERS if n != SELF)}",
    )
    parser.add_argument(
        "--ref",
        default="origin/main",
        help="the ref searched in each consumer (default origin/main)",
    )
    args = parser.parse_args(argv)

    setup(otel_tracing=False)
    app, spec = _product()
    unlisted = unlisted_operations(app, spec)
    if args.refresh_consumers:
        repos = dict(item.split("=", 1) for item in args.repo)
        missing = [name for name in CONSUMERS if name != SELF and name not in repos]
        if missing:
            parser.error(f"--refresh-consumers needs --repo for {', '.join(missing)}")
        snapshot = refresh_consumers(
            spec, {name: Path(path) for name, path in repos.items()}, args.ref, unlisted
        )
        unmatched = {name: len(paths) for name, paths in snapshot["unmatched"].items()}
        print(f"Consumer counts written to {CONSUMERS_FILE} (unmatched /api/v1 paths: {unmatched})")
    try:
        path = write(spec, unlisted)
    except RouteMapError as exc:
        print(f"route map refused:\n{exc}", file=sys.stderr)
        return 1
    print(f"Route map written to {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
