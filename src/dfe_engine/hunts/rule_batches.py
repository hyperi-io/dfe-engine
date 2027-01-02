#  Project:      dfe-engine
#  File:         hunts/rule_batches.py
#  Purpose:      Many Sigma rules of one hunt read in one statement and written in another
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The statements that run a hunt's Sigma rules many at a time, and what a failure cuts.

Rules that read one table, write one table and mean the same events by their log source
form a :class:`RuleGroup`. A :class:`Part` is some of a group's rules and the statement
that reads the source once for all of them. It returns, for each rule and org, how many
matches aren't stored yet and which come first. The rows themselves are copied by a second
statement, which is sent the list of them and stores none twice.

:class:`PartQueue` runs the parts of one fire. A part that fails is cut up until the rule
at fault is alone, so the others still run. A rule alone misses for a fault of its own text
or data, or for a limit it passes again after a read of other rules has run. Anything else
is a shortage of the server's, which ends the fire with its window kept.
"""

import json
import math
import time
from collections import deque
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import batched
from typing import TYPE_CHECKING, Any
from uuid import UUID

from clickhouse_connect.driver.exceptions import ClickHouseError
from clickhouse_connect.driver.external import ExternalData
from scalo.logger import logger
from urllib3.exceptions import HTTPError

from dfe_engine.clickhouse.errors import (
    ErrorCategory,
    caller_message,
    classify,
    is_too_big,
    parse_code,
    passed_its_own_limit,
    result_is_too_big,
)
from dfe_engine.clickhouse.quoting import quote_identifier, quote_literal
from dfe_engine.hunts.checkpoint import DETECTION_TIME_COLUMNS, predicate
from dfe_engine.hunts.hunt_output import tenant_condition
from dfe_engine.sigma.batch_sql import Batch, write_batches
from dfe_engine.sigma.nodes import Constant, Node
from dfe_engine.sigma.plain_sql import Column, write_condition

if TYPE_CHECKING:
    from dfe_engine.hunts.hunt_spec import HuntStatement

type Table = tuple[str, str]

STATEMENT_BYTES = 2**20
"""The longest read to write."""

READ_LIMITS: Mapping[str, str | int] = {
    # Over the statement's own length, since the client adds a format to it.
    "max_query_size": 2 * STATEMENT_BYTES,
    # A read too big for the runner fails, and its part is cut up.
    "max_result_bytes": 64 * 2**20,
    "result_overflow_mode": "throw",
}

CHUNK_DETECTIONS, CHUNK_BYTES = 10_000, 8 * 2**20
"""The most one INSERT is sent, whichever is reached first."""

_LEAST_SECONDS, MOST_SECONDS = 60, 1800
"""Bounds on one statement's time limit."""

_FAILING_SECONDS = 300, 3600

_WINDOW = ("{dfe_start:Int64}", "{dfe_end:Int64}")
_NEW = "{dfe_new:Int64}"
_KEPT = ("_timestamp", "_timestamp_load", "_org_id", "_uuid")


def _millis(column: str) -> str:
    return f"toUnixTimestamp64Milli(toDateTime64({column}, 3))"


# When a row was loaded and when its event happened, which tell two rows of one id apart.
_LOADED, _HAPPENED = _millis("_timestamp_load"), _millis("_timestamp")

_LIST = "dfe_found"
_LIST_COLUMNS = {
    "rule_id": "String",
    "rule_name": "String",
    "severity": "String",
    "rule_author": "String",
    "rule_tags": "Array(String)",
    "_org_id": "String",
    "_uuid": "UUID",
    "loaded": "Int64",
    "happened": "Int64",
}

type Event = tuple[int, int, UUID]
"""One stored row: its load and event times in epoch milliseconds, and its ``_uuid``."""


class HuntFaultError(RuntimeError):
    """A fire failed for a reason that isn't its rules'."""


class HuntPausedError(HuntFaultError):
    """A fire cut parts up for as long as it may, and the next carries on from there."""


@dataclass(frozen=True, slots=True)
class Miss:
    """Why a rule missed a window.

    Attributes:
        reason: What stopped it.
        orgs: The orgs it missed, none for every one it was read for.
    """

    reason: str
    orgs: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class BatchRule:
    """A Sigma rule that can share a statement.

    Attributes:
        rule_id: The rule's file name, which its detections carry.
        name: Its display name.
        severity: Its severity.
        source: The (database, table) it reads.
        target: The (database, table) its detections go to.
        log_source: Which events its log source means, true for every one.
        condition: What it tests in them.
        fields: Where each field either of those tests is.
        tenant_ids: The orgs it is for.
        held: Those of them it leaves out.
        author: Who wrote it.
        tags: Its tags.
        digest: The hash of its condition's text, which tells ``1`` from ``1.0``.
    """

    rule_id: str
    name: str
    severity: str
    source: Table
    target: Table
    log_source: Node
    condition: Node
    fields: Mapping[str | None, Column]
    tenant_ids: tuple[str, ...]
    held: frozenset[str] = frozenset()
    author: str = ""
    tags: tuple[str, ...] = ()
    digest: str = ""


LONGEST_REST = 86_400
"""Seconds a rule that keeps missing is left out for, unless its hunt's interval is longer."""

REJOIN_SECONDS = 3600
"""How long parts too slow together are left cut, or two intervals if longer."""

_PIECES = 8
"""How many a part that failed is cut in."""


@dataclass(frozen=True, slots=True)
class Rest:
    """How long a rule that missed is left out.

    Attributes:
        rule: The rule as it was when it missed.
        reason: Why it missed.
        fire: The fire it missed.
        wait: Seconds from that fire to the first that tries it again.
    """

    rule: BatchRule | HuntStatement
    reason: str
    fire: int
    wait: int

    def covers(self, fire: int) -> bool:
        """Whether *fire* leaves the rule out."""
        return fire < self.fire + self.wait

    def said_at(self, fire: int) -> str:
        """Why the rule misses *fire*."""
        return self.reason if fire == self.fire else f"not tried again yet after: {self.reason}"


@dataclass(frozen=True, slots=True)
class Found:
    """What one read returned for one rule and org.

    Attributes:
        rule: The rule.
        org: The org's tenant id.
        matches: Its matches that aren't stored yet.
        last_ts: Their latest event time, epoch milliseconds.
        last_load: Their latest load time, epoch milliseconds.
        stored: Its detections of the window's own events, from a try of this fire that
            didn't finish.
        first: The matches to store, up to the cap.

    A group with no cap returns every match, stored or not, and none of the last four.
    """

    rule: BatchRule
    org: str
    matches: int
    last_ts: int = 0
    last_load: int = 0
    stored: int = 0
    first: Sequence[Event] = ()


@dataclass(frozen=True, slots=True)
class RuleGroup:
    """Rules one statement can read together.

    Attributes:
        hunt_id: The hunt they belong to.
        source: The (database, table) they read.
        target: The (database, table) their detections go to.
        log_source: Which events they read.
        tenant_ids: The orgs whose events they read.
        cap: Detections a rule may write for one org in one fire, None to count every match
            and store nothing.
        timestamp_field: The column the hunt's window is over.
        fields: Where each field any of them tests is.
        rules: The rules, by id.
    """

    hunt_id: str
    source: Table
    target: Table
    log_source: Node
    tenant_ids: tuple[str, ...]
    cap: int | None
    timestamp_field: str
    fields: dict[str | None, Column] = field(default_factory=dict)
    rules: dict[str, BatchRule] = field(default_factory=dict)

    def takes(self, rule: BatchRule) -> bool:
        """Whether *rule* reads and writes as the group does, and finds each field where it does."""
        return (
            (self.source, self.target, self.log_source, self.tenant_ids)
            == (rule.source, rule.target, rule.log_source, rule.tenant_ids)
            and rule.rule_id not in self.rules
            and all(self.fields.get(name, at) == at for name, at in rule.fields.items())
        )

    def parts(
        self, rule_ids: Iterable[str], orgs: tuple[str, ...] = (), *, apart: bool = False
    ) -> tuple[list[Part], dict[str, str]]:
        """Write the reads for some of the rules, and say why any left out can't run.

        Args:
            rule_ids: The rules, of which one held for all of *orgs* has no read.
            orgs: The orgs to read for, every one of the group's where none.
            apart: What :attr:`Part.apart` is for them.
        """
        within = set(orgs)
        some = tuple(r for r in rule_ids if not orgs or within - self.rules[r].held)
        around = len(self._read(Batch(some, ""), orgs).encode())
        if len(some) > 1 and around > STATEMENT_BYTES // 2:
            return self.pieces(some, orgs, apart=apart)
        where = [self._events(orgs)]
        if self.log_source != Constant(True):
            where.append(f"({write_condition(self.log_source, self.fields)})")
        own = () if self.timestamp_field in DETECTION_TIME_COLUMNS else (self.timestamp_field,)
        written = write_batches(
            {rule_id: self.rules[rule_id].condition for rule_id in some},
            self.fields,
            events=_quoted(self.source),
            keep=(*_KEPT, *own),
            most_bytes=STATEMENT_BYTES - around,
            where=" AND ".join(where),
        )
        parts = [
            Part(self, batch.rules, self._read(batch, orgs), orgs, apart)
            for batch in written.queries
        ]
        return parts, written.refused

    def pieces(
        self, rule_ids: tuple[str, ...], orgs: tuple[str, ...] = (), *, apart: bool = False
    ) -> tuple[list[Part], dict[str, str]]:
        """Write the reads for a few of the rules at a time, or of the orgs of one rule."""
        if len(rule_ids) > 1:
            cut = [(some, orgs) for some in _cut(rule_ids)]
        else:
            cut = [(rule_ids, some) for some in _cut(orgs or self.tenant_ids)]
        parts: list[Part] = []
        refused: dict[str, str] = {}
        for piece in cut:
            written, why = self.parts(*piece, apart=apart)
            parts += written
            refused |= why
        return parts, refused

    def _events(self, orgs: tuple[str, ...] = ()) -> str:
        """The source rows of the window and the orgs that have an id to be stored by."""
        read = tenant_condition(orgs or self.tenant_ids)
        return f"{self._window()} AND {read} AND isNotNull(_uuid)"

    def _window(self) -> str:
        return predicate(*_WINDOW, self.timestamp_field)

    def _stored(self) -> str:
        """The hunt's detections of the window's events, or all of them over another time."""
        field = self.timestamp_field
        bound = predicate(*_WINDOW, field) if field in DETECTION_TIME_COLUMNS else "1"
        return f"hunt_name = {quote_literal(self.hunt_id)} AND {bound}"

    def _stored_ids(self) -> str:
        return (
            f"SELECT rule_id, _org_id, matched_uuid FROM {_quoted(self.target)} "  # noqa: S608 - quoted names and literals
            f"WHERE {self._stored()}"
        )

    def _read(self, batch: Batch, orgs: tuple[str, ...]) -> str:
        ids = f"[{', '.join(map(quote_literal, batch.rules))}]"
        within = set(orgs or self.tenant_ids)
        held = [
            (number, org)
            for number, rule_id in enumerate(batch.rules, 1)
            for org in sorted(self.rules[rule_id].held & within)
        ]
        kept = "true"
        if held:
            pairs = quote_literal(json.dumps(held, separators=(",", ":")))
            kept = (
                "(toUInt64(rule), toString(_org_id)) NOT IN (SELECT at.1, at.2 FROM (SELECT "  # noqa: S608 - quoted literal
                f"arrayJoin(JSONExtract({pairs}, 'Array(Tuple(UInt64, String))')) AS at))"
            )
        wanted, tested = ["rule", "_org_id", "countIf(kept)"], f"{kept} AS kept"
        some, times = "countIf(kept) > 0", f"{_LOADED}, {_HAPPENED}"
        if self.cap is not None:
            stored = f"({ids}[rule], _org_id, _uuid) IN ({self._stored_ids()})"
            tested = f"{stored} AS stored, {kept} AND NOT stored AS kept"
            when = {"_timestamp_load": "at.1", "_timestamp": "at.2"}.get(self.timestamp_field)
            if when is None:
                when = "at.3"
                times += f", {_millis(quote_identifier(self.timestamp_field))}"
            earlier = f"countIf(stored AND {when} >= {_NEW} * 1000)"
            some += f" OR {earlier} > 0"
            wanted += [
                "maxIf(at.2, kept)",
                "maxIf(at.1, kept)",
                earlier,
                f"groupArraySortedIf({self.cap})((at.1, at.2, _uuid), kept)",
            ]
        # Grouped by event first, so one stored twice counts once, by its first row that
        # matched. ``kept`` is a value and no filter, because ClickHouse works a filter back
        # through every rule's tests to the table's indexes, which takes it 0.1 s a rule.
        return (
            f"SELECT {', '.join(wanted)} FROM (SELECT rule, _org_id, _uuid, "  # noqa: S608 - quoted names and literals
            f"min(({times})) AS at, {tested} "
            f"FROM ({batch.sql}) GROUP BY rule, _org_id, _uuid) "
            f"GROUP BY rule, _org_id HAVING {some}"
        )

    @property
    def probe_sql(self) -> str:
        """Count the source and any detections over the window, with no rule in it."""
        if self.cap is None:
            return f"SELECT count() FROM {_quoted(self.source)} WHERE {self._events()}"  # noqa: S608 - quoted names and literals
        return (
            f"SELECT (SELECT count() FROM {_quoted(self.source)} WHERE {self._events()}), "  # noqa: S608 - quoted names and literals
            f"(SELECT count() FROM {_quoted(self.target)} WHERE {self._stored()})"
        )

    @property
    def by_org_sql(self) -> str:
        """Count the window's events by org."""
        return (
            f"SELECT toString(_org_id), count() FROM {_quoted(self.source)} "  # noqa: S608 - quoted names and literals
            f"WHERE {self._events()} GROUP BY _org_id"
        )

    def insert_sql(self, columns: Sequence[str]) -> str:
        """Return the statement that stores those of :func:`detections` not stored yet.

        Args:
            columns: The results columns to fill, which
                :meth:`~dfe_engine.hunts.hunt_output.HuntResultSchema.insert_columns` names.
        """
        values = {
            "matched_uuid": "e._uuid",
            "source_table": quote_literal(self.source[1]),
            "hunt_name": quote_literal(self.hunt_id),
        }
        copied = [c for c in columns if c not in values and c not in _LIST_COLUMNS]
        key = "_org_id, _uuid, loaded, happened"
        kept = ", ".join(
            (*copied, "_org_id", "_uuid", f"{_LOADED} AS loaded", f"{_HAPPENED} AS happened")
        )
        for column in columns:
            values.setdefault(column, f"{'d' if column in _LIST_COLUMNS else 'e'}.{column}")
        # Filtered to the listed events first, so ``_json`` is read for those alone. Two rows
        # may share an id, so the row copied is the one with the times of the match. The orgs
        # are the list's own: ClickHouse takes no more than 128 KiB of SQL beside a list.
        return (
            f"INSERT INTO {_quoted(self.target)} ({', '.join(columns)}) "  # noqa: S608 - quoted names and literals
            f"SELECT {', '.join(values[column] for column in columns)} FROM ("
            f"SELECT {kept} FROM {_quoted(self.source)} WHERE {self._window()} "
            f"AND ({key}) IN (SELECT {key} FROM {_LIST}) LIMIT 1 BY {key}) AS e "
            f"INNER JOIN {_LIST} AS d ON e._org_id = d._org_id AND e._uuid = d._uuid "
            "AND e.loaded = d.loaded AND e.happened = d.happened "
            f"WHERE (d.rule_id, d._org_id, d._uuid) NOT IN ({self._stored_ids()})"
        )

    @property
    def stored_sql(self) -> str:
        """Count those of :func:`detections` that are stored."""
        return (
            f"SELECT count() FROM {_LIST} "  # noqa: S608 - quoted names and literals
            f"WHERE (rule_id, _org_id, _uuid) IN ({self._stored_ids()})"
        )


@dataclass(frozen=True, slots=True)
class Part:
    """Some of a group's rules, and the statement that reads for them.

    Attributes:
        group: The group.
        rule_ids: The rules, whose place here is their number in the read, from 1.
        sql: The read, which takes :func:`window_parameters`.
        orgs: The orgs it reads for, every one of the group's where none.
        apart: Whether those orgs' events hold up the rest, so they are read last and for
            less time.
    """

    group: RuleGroup
    rule_ids: tuple[str, ...]
    sql: str
    orgs: tuple[str, ...] = ()
    apart: bool = False

    def pieces(self) -> tuple[list[Part], dict[str, str]]:
        """Return the part cut up, and why any rule left out can't run."""
        return self.group.pieces(self.rule_ids, self.orgs, apart=self.apart)

    def orgs_of(self, rule_id: str) -> tuple[frozenset[str], int]:
        """The orgs the part reads for a rule, and how many the rule is for."""
        every = frozenset(self.group.tenant_ids) - self.group.rules[rule_id].held
        return every.intersection(self.orgs or every), len(every)

    def found(self, rows: Iterable[Sequence[Any]]) -> list[Found]:
        """Return the read's rows with their rules, each with no more to store than its cap."""
        found = [Found(self.group.rules[self.rule_ids[row[0] - 1]], *row[1:]) for row in rows]
        if (cap := self.group.cap) is None:
            return found
        return [replace(one, first=one.first[: max(0, cap - one.stored)]) for one in found]


def _cut(names: tuple[str, ...]) -> Iterator[tuple[str, ...]]:
    return batched(names, math.ceil(len(names) / _PIECES), strict=False)


def _quoted(table: Table) -> str:
    return f"{quote_identifier(table[0])}.{quote_identifier(table[1])}"


def group_rules(
    rules: Iterable[BatchRule],
    *,
    hunt_id: str,
    cap: int | None,
    timestamp_field: str,
) -> list[RuleGroup]:
    """Put a hunt's Sigma rules in the groups that can share a statement.

    Rules that find one field in two places, as when a source's definition changed between
    them, go in groups of their own.

    Args:
        rules: The rules.
        hunt_id: The hunt.
        cap: Detections a rule may write for one org in one fire, None to count every match
            and store nothing.
        timestamp_field: The column the window is over.
    """
    groups: list[RuleGroup] = []
    for rule in rules:
        group = next((group for group in groups if group.takes(rule)), None)
        if group is None:
            group = RuleGroup(
                hunt_id=hunt_id,
                source=rule.source,
                target=rule.target,
                log_source=rule.log_source,
                tenant_ids=rule.tenant_ids,
                cap=cap,
                timestamp_field=timestamp_field,
            )
            groups.append(group)
        group.fields.update(rule.fields)
        group.rules[rule.rule_id] = rule
    return groups


def window_parameters(start: int, end: int, new: int | None = None) -> dict[str, int]:
    """The parameters that bound a statement to ``[start, end)``, in epoch seconds.

    No earlier fire has read from *new* on, *start* unless given.
    """
    return {"dfe_start": start, "dfe_end": end, "dfe_new": start if new is None else new}


def statement_seconds(interval: int, start: int, end: int) -> int:
    """Return the time limit of one statement over ``[start, end)``.

    A fifth of the hunt's interval, at least a minute, for each interval the window covers.
    """
    covered = max(1, math.ceil((end - start) / interval))
    return min(MOST_SECONDS, max(_LEAST_SECONDS, interval // 5) * covered)


def failing_seconds(interval: int) -> int:
    """Return how long one fire may spend on tries that fail."""
    least, most = _FAILING_SECONDS
    return min(most, max(least, interval))


def detections(listed: Iterable[tuple[Found, Event]]) -> Iterator[tuple[int, ExternalData]]:
    """Yield the list of detections each write is sent, after how many it holds."""
    lines: list[bytes] = []
    size = 0
    for one, (loaded, happened, event) in listed:
        line = json.dumps(
            [
                one.rule.rule_id,
                one.rule.name,
                one.rule.severity,
                one.rule.author,
                one.rule.tags,
                one.org,
                str(event),
                loaded,
                happened,
            ]
        ).encode()
        size += len(line) + 1
        if lines and (len(lines) == CHUNK_DETECTIONS or size > CHUNK_BYTES):
            yield len(lines), _listed(lines)
            lines, size = [], len(line) + 1
        lines.append(line)
    if lines:
        yield len(lines), _listed(lines)


def _listed(lines: Iterable[bytes]) -> ExternalData:
    return ExternalData(
        file_name=_LIST,
        data=b"\n".join(lines),
        fmt="JSONCompactEachRow",
        structure=[f"{column} {ch_type}" for column, ch_type in _LIST_COLUMNS.items()],
    )


def _in_the_rules(error: Exception) -> bool:
    """Whether a rule's text or data may be at fault, and not the server or the network."""
    if isinstance(error, ClickHouseError):
        return classify(error) is ErrorCategory.USER_ERROR
    return not isinstance(error, (OSError, HTTPError))


def fewer_may_run(error: Exception) -> bool:
    """Whether part of what a statement did may run where all of it failed."""
    return _in_the_rules(error) or is_too_big(error)


def fault_message(error: Exception, *, orgs: Collection[str] = ()) -> str:
    """What a miss says of *error*, which every org that shares the rule can read.

    ClickHouse may quote the statement, so text that names one of several *orgs* gives way
    to its code.
    """
    if isinstance(error, ClickHouseError):
        if len(orgs) > 1 and any(quote_literal(org) in str(error) for org in orgs):
            return f"ClickHouse stopped with code {parse_code(error)}; the log has the reason"
        return caller_message(error)
    return f"the runner failed with {type(error).__name__}; its log has the reason"


def tried_alone(
    call: Callable[[], object],
    first: Exception,
    proof: Callable[[], object],
    *,
    again: bool = True,
) -> Exception | None:
    """Return the fault of one rule's *call*, or None if it worked the second time.

    A fault in the rule's own text or data is returned as it is, whatever raised it. A limit
    the statement passed by itself is the rule's only when *proof*, another read, runs after
    it and the call passes it again. Without *again* the proof is enough.

    Raises:
        HuntFaultError: The fault is the server's.
    """
    fault = first
    if passed_its_own_limit(first):
        try:
            proof()
        except Exception as down:
            raise shortage(down) from down
        try:
            if again:
                call()
                return None
        except HuntFaultError:
            raise
        except Exception as second:
            fault = second
    if _in_the_rules(fault) or passed_its_own_limit(fault):
        logger.warning("hunt rule failed by itself", error=repr(fault))
        return fault
    raise shortage(fault) from fault


def shortage(error: Exception) -> HuntFaultError:
    """Return the fault that ends a fire for want of something the server lacks."""
    return HuntFaultError(f"ClickHouse can't run the hunt now: {fault_message(error)}")


@dataclass(frozen=True, slots=True)
class Calls:
    """What a queue asks of ClickHouse for a part.

    Attributes:
        run: Reads for it and stores what it found, returning why any rule's detections were
            refused.
        read: Reads for it alone.
        probe: Counts its tables, raising when they can't be read.
        by_org: Counts the events of its table by org.
    """

    run: Callable[[Part], Mapping[str, Miss]]
    read: Callable[[Part], object]
    probe: Callable[[Part], object]
    by_org: Callable[[Part], Mapping[str, int]]


class PartQueue:
    """The parts of one fire, run until each has worked or lost the rule at fault.

    Args:
        parts: The parts to run.
        patience: Seconds the fire may spend on tries that fail.
        back: Parts of one rule each, back from a rest, that run after the others and once.
        allowance: Seconds after which no more of *back* starts, once any part has run.
        apart: Parts that are :attr:`Part.apart`, which run last and once.
        apart_allowance: Seconds after which no more of *apart* starts.
        clock: What the tries are timed on.

    Attributes:
        ended: The parts that ran or whose one rule missed, each with why its rules did.
        missed: Why each rule at fault missed, by rule id.
        partly: Those of *missed* that ran for some of their orgs.
        refused: Those of *missed* no statement can be written for.
        cut: The rules of each part that was cut up.
        settled: Whether a rule newly missed, or one of *back* worked.
        waiting: Those of *back* and *apart* their allowance left untried.
        apart_seconds: How long those of *apart* took.
    """

    def __init__(
        self,
        parts: Iterable[Part],
        *,
        patience: float,
        back: Iterable[Part] = (),
        allowance: float = 0.0,
        apart: Iterable[Part] = (),
        apart_allowance: float = 0.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._left = deque(parts)
        self._back = tuple(back)
        self._patience = patience
        self._allowance = allowance
        self._apart = list(apart)
        self._apart_allowance = apart_allowance
        self._until = math.inf
        self._clock = clock
        self._spent = 0.0
        self._ran: Part | None = None
        # Parts put back since one last ran or was cut up.
        self._put_back = 0
        self.ended: list[tuple[Part, Mapping[str, Miss]]] = []
        self.missed: dict[str, str] = {}
        self.refused: dict[str, str] = {}
        self.cut: list[tuple[str, ...]] = []
        self.settled = False
        self.waiting: list[Part] = list(self._back)
        self.apart_seconds = 0.0
        self.partly: set[str] = set()
        # The orgs each rule missed for, by group and rule, and the tables counted by org.
        self._orgs_missed: dict[tuple[int, str], frozenset[str]] = {}
        self._counted: set[Table] = set()

    @property
    def parts(self) -> list[Part]:
        """Every part as it stands, those not run yet first."""
        ended = (part for part, _missed in self.ended)
        return [*self._left, *self._apart, *self.waiting, *ended]

    def work(self, calls: Calls) -> None:
        """Run every part, cutting up one that fails.

        Raises:
            HuntFaultError: The server is short of something, a part's tables can't be read
                or written, or the tries that failed took longer than the fire may spend.
        """
        self._drain(calls)
        self._back = tuple(self._beside(self.waiting))
        self._left.extend(self._back)
        self.waiting.clear()
        self._until = self._clock() + self._allowance
        self._drain(calls)
        self.waiting += self._left
        self._left = deque(self._apart)
        self._apart.clear()
        began = self._clock()
        self._until = began + self._apart_allowance
        self._drain(calls)
        self.apart_seconds = self._clock() - began
        for part in self._left:
            late = "its events take longer to read than the hunt has for them"
            self._miss(part, dict.fromkeys(part.rule_ids, Miss(late)))
        self.waiting += self._left
        self._left.clear()

    def _beside(self, parts: Iterable[Part]) -> Iterator[Part]:
        """Yield the parts without the orgs set apart, which are read for with theirs."""
        apart = {(part.group.source, org) for part in self._apart for org in part.orgs}
        for part in parts:
            orgs = part.orgs or part.group.tenant_ids
            rest = tuple(org for org in orgs if (part.group.source, org) not in apart)
            if not rest or len(rest) == len(orgs):
                yield part
                continue
            yield from part.group.parts(part.rule_ids, rest)[0]
            late = tuple(org for org in orgs if org not in rest)
            self._apart += part.group.parts(part.rule_ids, late, apart=True)[0]

    def _timed(self, part: Part) -> bool:
        """Whether the part starts only before ``_until``."""
        return self._until < math.inf and (part.apart or self._ran is not None)

    def _drain(self, calls: Calls) -> None:
        """Run the parts left, or as many as start in time."""
        while self._left:
            part = self._left[0]
            began = self._clock()
            if self._timed(part) and began >= self._until:
                return
            try:
                missed = calls.run(part)
            except HuntFaultError:
                raise
            except Exception as exc:
                if self._failed(part, exc, calls):
                    continue
                self._spent += self._clock() - began
                if self._left and self._spent >= self._patience and not self._timed(part):
                    if self._set_apart(part, exc, calls):
                        continue
                    paused = HuntPausedError if self.cut or self.settled else HuntFaultError
                    raise paused(
                        f"tries that failed took {self._spent:.0f}s, so the next fire "
                        f"carries on from here: {fault_message(exc)}"
                    ) from exc
            else:
                self._end(missed)
                self._ran = part

    def _end(self, missed: Mapping[str, Miss]) -> None:
        part = self._left.popleft()
        missed = {
            rule_id: Miss(miss.reason) if part.orgs_of(rule_id)[0] <= miss.orgs else miss
            for rule_id, miss in missed.items()
        }
        self.ended.append((part, missed))
        self.settled |= bool(missed) != (part in self._back)
        self._put_back = 0
        self._miss(part, missed)

    def leave(self, part: Part, reasons: Mapping[str, str]) -> None:
        """Record a part the fire doesn't try, *reasons* saying why for each rule."""
        self._miss(part, {r: Miss(reasons[r]) for r in part.rule_ids}, tried=False)

    def _miss(self, part: Part, missed: Mapping[str, Miss], *, tried: bool = True) -> None:
        """Record why rules of a part missed, and for how many of their orgs."""
        for rule_id, miss in missed.items():
            at = (id(part.group), rule_id)
            orgs, every = part.orgs_of(rule_id)
            orgs = (miss.orgs or orgs) | self._orgs_missed.get(at, frozenset())
            self._orgs_missed[at] = orgs
            reason = miss.reason
            if len(orgs) < every:
                if rule_id in self.missed and rule_id not in self.partly:
                    continue  # It missed another source for every org.
                self.partly.add(rule_id)
                reason = f"for {len(orgs)} of its {every} orgs: {reason}"
            else:
                self.partly.discard(rule_id)
            self.missed[rule_id] = reason
            if not tried:
                continue
            logger.warning(
                "hunt rule missed a window",
                hunt_id=part.group.hunt_id,
                rule_id=rule_id,
                error=reason,
            )

    def _set_apart(self, part: Part, error: Exception, calls: Calls) -> bool:
        """Read one org's events apart from the rest, where they are most of the window.

        They are counted once a fire for each table. Every part left of that table is written
        again without the org, and for the org alone.
        """
        source, limit = part.group.source, passed_its_own_limit(error)
        if not limit or source in self._counted or len(part.orgs or part.group.tenant_ids) < 2:
            return False
        self._counted.add(source)
        try:
            events = calls.by_org(part)
        except Exception as exc:
            logger.warning("hunt events not counted by org", error=repr(exc))
            return False
        org = max(events, key=lambda each: events[each], default="")
        held = org in (part.orgs or part.group.tenant_ids)
        if not held or events[org] * 2 <= sum(events.values()):
            return False
        logger.warning(
            "most of a hunt's window is one org's, so its events are read last",
            hunt_id=part.group.hunt_id,
            org=org,
            events=events[org],
            events_of_every_org=sum(events.values()),
        )
        left, self._left = self._left, deque()
        # Cut for want of time, so each group's are whole again without the org.
        whole: dict[tuple[int, tuple[str, ...]], tuple[RuleGroup, list[str]]] = {}
        for each in left:
            orgs = each.orgs or each.group.tenant_ids
            if each.group.source != source or org not in orgs or len(orgs) < 2:
                self._left.append(each)
                continue
            rest = tuple(other for other in orgs if other != org)
            whole.setdefault((id(each.group), rest), (each.group, []))[1].extend(each.rule_ids)
        for (_group, rest), (group, rule_ids) in whole.items():
            self._left.extend(group.parts(rule_ids, rest)[0])
            self._apart += group.parts(rule_ids, (org,), apart=True)[0]
        self._spent, self._put_back = 0.0, 0
        return True

    def _failed(self, part: Part, error: Exception, calls: Calls) -> bool:
        """Cut up the part that failed, put it back until another has run, or end it.

        Returns:
            Whether one org was set apart instead, which starts the patience again.
        """
        try:
            calls.probe(part)
        except Exception as down:
            raise HuntFaultError(
                f"the source or results table can't be read: {fault_message(down)}"
            ) from down
        orgs = part.orgs or part.group.tenant_ids
        if len(part.rule_ids) > 1 or (len(orgs) > 1 and result_is_too_big(error)):
            if not fewer_may_run(error):
                raise shortage(error) from error
            pieces, refused = part.pieces()
            self._left.popleft()
            self._left.extend(pieces)
            self.cut.append(part.rule_ids)
            self.refused |= refused
            self.missed |= refused
            self._put_back = 0
            return False
        if part not in self._back and self._set_apart(part, error, calls):
            return True
        ran = self._ran
        if ran is None and passed_its_own_limit(error) and not part.apart:
            self._put_back += 1
            if self._put_back > len(self._left):
                raise shortage(error) from error
            self._left.rotate(-1)
            return False
        missed: list[Mapping[str, Miss]] = []
        fault = tried_alone(
            lambda: missed.append(calls.run(part)),
            error,
            lambda: ran and calls.read(ran),
            again=part not in self._back and not part.apart,
        )
        if fault is not None:
            missed = [{part.rule_ids[0]: Miss(fault_message(fault, orgs=part.group.tenant_ids))}]
        self._end(missed[0])
        return False
