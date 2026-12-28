#  Project:      dfe-engine
#  File:         hunts/safe_horizon.py
#  Purpose:      Read the safe horizon a hunt fire must not read past
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The safe horizon: the newest ``_timestamp_load`` every replica already holds.

A hunt never reads past it. A row whose load time is before the fire but whose part
has not reached the replica answering the hunt is otherwise never matched, because
the watermark moves past it. ClickHouse reports how far a replica is behind in
``system.replicas.absolute_delay``, so the horizon is the server's clock less the
largest delay over the hunt's source and detection tables, less a commit allowance for
an insert not yet in the queue.

Each replica reports its own delay, and any of them may answer the hunt's next
statement, so all are asked. One that doesn't answer may be behind by any amount, so a
fixed margin goes on the largest delay known. Asking takes ``READ ON REMOTE``. Without it,
or with no cluster to ask, the delay is that of the replica answering. Any other failure
leaves the delay unknown, which holds the fire.

A table nothing is replicating into has no delay, so a quiet table never holds a
fire, and a server with no replicated table reports none at all.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from functools import cache
from typing import Any

from clickhouse_connect.driver.exceptions import ClickHouseError
from scalo.logger import logger

from dfe_engine.clickhouse.errors import parse_code
from dfe_engine.clickhouse.quoting import quote_literal

# The coordinator's per-hunt marks: when the hunt was first held, and where its next
# fire re-reads from after the cap let one run short of the horizon.
DEFERRED_SINCE = "deferred_since"
SAFE_FROM = "safe_from"

# The macro every self-hosted server the engine accepts defines.
_EVERY_REPLICA = "clusterAllReplicas('{cluster}', system.replicas)"
_THIS_REPLICA = "system.replicas"
# The grant is missing, the server defines no cluster macro, or it has no such cluster.
_CANNOT_ASK = frozenset({497, 62, 701})
_SILENT_REPLICA_SECONDS = 60


@dataclass(frozen=True, slots=True)
class SafeHorizon:
    """What the replicas a hunt may read from hold, read once per fire.

    Attributes:
        now: The server's clock, epoch seconds.
        delay_seconds: The largest replication delay over the hunt's tables.
        commit_allowance_seconds: How far the horizon trails the delay once there is one.
        target_delay_seconds: The largest delay over the hunt's detection tables alone,
            where the dedupe looks for what it already detected.
    """

    now: int
    delay_seconds: int
    commit_allowance_seconds: int
    target_delay_seconds: int = 0

    @property
    def horizon(self) -> int:
        """Return the newest load time, epoch seconds, every replica already holds."""
        if self.delay_seconds <= 0:
            return self.now
        return self.now - self.delay_seconds - self.commit_allowance_seconds

    def seconds_behind(self, fire: int) -> int:
        """Return how far the horizon is short of *fire*, 0 when it has reached it.

        A replica with no delay holds every committed row, so it is never behind, even
        for a fire the server's clock has not reached.
        """
        if self.delay_seconds <= 0:
            return 0
        return max(0, fire - self.horizon)


def _listed(pairs: Iterable[tuple[str, str]]) -> str:
    return ", ".join(f"({quote_literal(db)}, {quote_literal(table)})" for db, table in pairs)


def safe_horizon_sql(
    tables: Iterable[tuple[str, str]],
    targets: Iterable[tuple[str, str]] = (),
    *,
    replicas: str = _THIS_REPLICA,
) -> str:
    """The query reading the server's clock, the largest delay over *tables*, and over *targets*.

    Raises:
        ValueError: If *tables* is empty, since the read would measure nothing.
    """
    pairs = sorted(set(tables))
    if not pairs:
        raise ValueError("a safe horizon over no table measures nothing")
    target_pairs = sorted(set(targets))
    target_delay = "0"
    if target_pairs:
        target_delay = f"toInt64(maxIf(delay, (database, table) IN ({_listed(target_pairs)})))"
    return (
        f"SELECT toInt64(now()), toInt64(max(delay)), {target_delay}, max(replicas > answered) "  # noqa: S608 - quoted literals
        "FROM (SELECT database, table, max(absolute_delay) AS delay, "
        "max(total_replicas) AS replicas, uniqExact(replica_name) AS answered "
        f"FROM {replicas} WHERE (database, table) IN ({_listed(pairs)}) "
        "GROUP BY database, table, zookeeper_path)"
    )


@cache
def _judge_one_replica(code: int | None) -> None:
    """Say once for each reason that the other replicas can't be asked."""
    logger.warning(
        "the safe horizon covers the answering replica alone: the others can't be read",
        clickhouse_code=code,
    )


def read_safe_horizon(
    ch: Any,
    tables: Iterable[tuple[str, str]],
    *,
    commit_allowance_seconds: int,
    targets: Iterable[tuple[str, str]] = (),
) -> SafeHorizon:
    """Read the safe horizon for *tables* over every replica, or the one answering.

    Args:
        ch: A clickhouse-connect client.
        tables: The (database, table) pairs the fire reads and writes.
        commit_allowance_seconds: How far the horizon trails a non-zero delay.
        targets: The detection tables among *tables*, whose delay is also read alone.

    Returns:
        The reading. A table with no replica row counts as no delay.
    """
    tables, targets = list(tables), list(targets)
    silent = 0
    try:
        found = ch.query(
            safe_horizon_sql(tables, targets, replicas=_EVERY_REPLICA),
            settings={"skip_unavailable_shards": 1},
        )
        silent = _SILENT_REPLICA_SECONDS * bool(found.result_rows[0][3])
    except ClickHouseError as exc:
        if parse_code(exc) not in _CANNOT_ASK:
            raise
        _judge_one_replica(parse_code(exc))
        found = ch.query(safe_horizon_sql(tables, targets))
    # An aggregate with no GROUP BY returns one row, with a delay of 0 over no replica row.
    now, delay, target_delay, _silent = found.result_rows[0]
    return SafeHorizon(
        now=int(now),
        delay_seconds=int(delay or 0) + silent,
        commit_allowance_seconds=commit_allowance_seconds,
        target_delay_seconds=int(target_delay or 0) + silent,
    )
