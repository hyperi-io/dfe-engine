#  Project:      dfe-engine
#  File:         feeds/runner_trials.py
#  Purpose:      Count what a condition matched over stored events, as the hunt runner reads
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Trials on ClickHouse, with the runner's own statements, probing and row policies.

Each read goes out as the hunt runner's user under the rule role, held to the org's tenant
ids, so ClickHouse returns no other org's rows whatever the statement says. Nothing is
written.
"""

from collections.abc import Callable, Collection, Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from functools import partial
from types import MappingProxyType
from typing import Any

from dfe_engine.clickhouse.errors import caller_message
from dfe_engine.clickhouse.quoting import quote_identifier
from dfe_engine.feeds.trial import Condition, DayCounts, TrialUnavailableError
from dfe_engine.feeds.types import SourceView
from dfe_engine.hunts.checkpoint import TIMESTAMP_FIELD, predicate
from dfe_engine.hunts.hunt_output import matching_rows, row_alias
from dfe_engine.hunts.org_fence import rule_settings
from dfe_engine.hunts.rule_batches import (
    READ_LIMITS,
    BatchRule,
    Calls,
    Found,
    HuntFaultError,
    Miss,
    Part,
    PartQueue,
    failing_seconds,
    fault_message,
    group_rules,
    tried_alone,
    window_parameters,
)
from dfe_engine.hunts.rule_compiler import refuse_column
from dfe_engine.hunts.rule_guard import refuse_rule_condition
from dfe_engine.hunts.rule_rewriter import strip_time_placeholder
from dfe_engine.settings import FeedsSettings
from dfe_engine.sigma.bound_condition import BoundCondition, from_yaml


@contextmanager
def _reading(source: SourceView, check: Callable[[], None] = lambda: None) -> Generator[None]:
    """Turn whatever stops a read of *source* into the pass stopping.

    Where *check* is what stopped it, it raises again here, with the reason a queue of
    statements takes for a fault of its own.
    """
    try:
        yield
    except TrialUnavailableError:
        raise
    except HuntFaultError as exc:
        check()
        raise TrialUnavailableError(f"source {source.name}: {exc}") from exc
    except Exception as exc:  # whatever the client raises, nothing is judged on it
        check()
        raise TrialUnavailableError(
            f"source {source.name} can't be read: {caller_message(exc)}"
        ) from exc


class RunnerTrials:
    """Counts rules with the statements the hunt runner writes, held to the org as it is."""

    def __init__(
        self,
        client: Callable[[], Any],
        settings: Callable[[], FeedsSettings],
        *,
        lookup_databases: Callable[[], Collection[str]] = tuple,
    ) -> None:
        """Keep where the hunt runner's client and the limits are read from.

        Args:
            client: Gives None while the runner's user has no password.
            settings: Gives the limits.
            lookup_databases: Gives ``hunts.lookup_databases``, which an edited rule may read.
        """
        self._client = client
        self._settings = settings
        self._lookup_databases = lookup_databases

    def ready(self, source: SourceView, tenants: Collection[str]) -> frozenset[str]:
        """The tenant ids of *tenants* with an event in *source* a day old.

        A table that isn't there, or has no tenant policy yet, has none.

        Raises:
            TrialUnavailableError: The source can't be read at present.
        """
        sql = (
            f"SELECT 1 FROM {_table(source)} WHERE _org_id = {{org:String}} "  # noqa: S608 - quoted names
            f"AND {quote_identifier(TIMESTAMP_FIELD)} < now() - INTERVAL 1 DAY LIMIT 1"
        )
        found: set[str] = set()
        if not tenants:
            return frozenset()
        with _reading(source):
            client = self._connect()
            limits = self._limits(client)
            granted = f"CHECK GRANT SELECT ON {_table(source)}"
            if client.command(granted, settings=rule_settings(tenants)) == 0:
                return frozenset()
            for tenant in tenants:
                held = limits | rule_settings([tenant])
                if client.query(sql, parameters={"org": tenant}, settings=held).result_rows:
                    found.add(tenant)
        return frozenset(found)

    def count(
        self,
        rules: Mapping[str, Condition],
        source: SourceView,
        tenants: Sequence[str],
        day: date,
        *,
        check: Callable[[], None],
    ) -> DayCounts:
        """What each condition of *rules*, by version, matched on *day*.

        *check* runs before each statement, and what it raises ends the count.

        Raises:
            TrialUnavailableError: The source can't be read at present.
        """
        failed: dict[str, dict[str, str]] = {}

        def miss(version: str, why: str, orgs: Iterable[str] = tenants) -> None:
            failed.setdefault(version, {}).update(dict.fromkeys(orgs, why))

        batch: list[BatchRule] = []
        edited: dict[str, str] = {}
        for version, condition in rules.items():
            try:
                if (bound := _bound(condition)) is None:
                    edited[version] = self._runnable(condition.where_clause)
                else:
                    batch.append(_rule(version, bound, source, tenants))
            except ValueError as exc:
                miss(version, str(exc))
        found: dict[str, dict[str, int]] = {version: {} for version in rules}
        midnight = datetime(day.year, day.month, day.day, tzinfo=UTC)
        start, end = (int((midnight + timedelta(days=n)).timestamp()) for n in (0, 1))
        window = window_parameters(start, end)
        parts: list[Part] = []
        for group in group_rules(batch, hunt_id="", cap=None, timestamp_field=TIMESTAMP_FIELD):
            made, refused = group.parts(group.rules)
            parts += made
            for version, why in refused.items():
                miss(version, why)
        with _reading(source, check):
            client = self._connect()
            limits: dict[str, Any] = self._limits(client) | rule_settings(tenants)

            def ask(sql: str, more: Mapping[str, Any] = MappingProxyType({})) -> Any:
                check()
                return client.query(sql, parameters=window, settings={**limits, **more}).result_rows

            def read(part: Part) -> list[Found]:
                return part.found(ask(part.sql, READ_LIMITS))

            def run(part: Part) -> dict[str, Miss]:
                for one in read(part):
                    found[one.rule.rule_id][one.org] = one.matches
                return {}

            def probe(part: Part) -> None:
                ask(part.group.probe_sql)

            def by_org(part: Part) -> dict[str, int]:
                return {str(org): int(events) for org, events in ask(part.group.by_org_sql)}

            patience = failing_seconds(self._settings().trial_seconds)
            # One org's events are read last where they are most of a day, and still read.
            queue = PartQueue(parts, patience=patience, apart_allowance=patience)
            queue.work(Calls(run, read, probe, by_org))

            def alone(version: str, where: str) -> None:
                rows = ask(_by_org(source, where, tenants, start, end))
                found[version] = {str(org): int(matches) for org, matches in rows}

            probe_sql = _by_org(source, "", tenants, start, end)
            for version, where in edited.items():
                try:
                    alone(version, where)
                except Exception as exc:
                    fault = tried_alone(
                        partial(alone, version, where), exc, partial(ask, probe_sql)
                    )
                    if fault is not None:
                        miss(version, fault_message(fault))
        for version, why in queue.refused.items():
            miss(version, why)
        for part, missed in queue.ended:
            for version, one in missed.items():
                miss(version, one.reason, one.orgs or part.orgs_of(version)[0])
        for part in queue.waiting:
            for version in part.rule_ids:
                late = "its events take longer to read than a trial has for them"
                miss(version, late, part.orgs_of(version)[0])
        return DayCounts(found, failed)

    def _runnable(self, where_clause: str) -> str:
        """The SQL the hunt runner runs for an edited rule.

        Raises:
            ValueError: The runner refuses it.
        """
        where = strip_time_placeholder(where_clause)
        if not where:
            raise ValueError("the rule was edited and has no where_clause left to run")
        lookups = self._lookup_databases()
        if refusal := refuse_rule_condition(where, lookup_databases=lookups):
            raise ValueError(refusal)
        return where

    def _connect(self) -> Any:
        if (client := self._client()) is None:
            raise TrialUnavailableError("the hunt runner's ClickHouse user has no password yet")
        return client

    def _limits(self, client: Any) -> dict[str, str]:
        """Half the server's cores, and the most memory and time one statement may take."""
        settings = self._settings()
        [[cores]] = client.query("SELECT getSetting('max_threads')").result_rows
        return {
            "max_threads": str(max(1, int(cores) // 2)),
            "max_memory_usage": str(settings.trial_memory_bytes),
            "max_execution_time": str(settings.trial_seconds),
        }


def _table(source: SourceView) -> str:
    return f"{quote_identifier(source.database)}.{quote_identifier(source.table)}"


def _bound(condition: Condition) -> BoundCondition | None:
    """What the hunt runner tests for a rule, None where it runs the ``where_clause``."""
    try:
        return from_yaml(dict(condition.block), condition.where_clause)
    except ValueError:
        return None


def _by_org(source: SourceView, where: str, tenants: Sequence[str], start: int, end: int) -> str:
    """Count by org the rows of ``[start, end)`` that *where* matches, all of them if empty."""
    window = predicate(start, end, TIMESTAMP_FIELD, row=row_alias(where))
    matched = matching_rows(
        source.database, source.table, ("_org_id",), where, window, tenant_ids=tenants
    )
    return f"SELECT toString(_org_id), count() FROM {matched} GROUP BY _org_id"  # noqa: S608 - quoted names, the condition is the rule itself


def _rule(
    version: str, bound: BoundCondition, source: SourceView, tenants: Sequence[str]
) -> BatchRule:
    """One condition as the runner batches it.

    Raises:
        ValueError: A column of it says more than a rule may.
    """
    for column in bound.fields.values():
        refuse_column(column)
    table = (source.database, source.table)
    return BatchRule(
        rule_id=version,
        name=version,
        severity="medium",
        source=table,
        target=table,
        log_source=bound.log_source,
        condition=bound.condition,
        fields=bound.fields,
        tenant_ids=tuple(tenants),
    )
