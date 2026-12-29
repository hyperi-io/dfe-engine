#  Project:      dfe-engine
#  File:         hunts/execution_cost.py
#  Purpose:      Alert-volume estimate recorded on a hunt fire
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The cost estimate a hunt fire stores beside its row count.

A fire's row count is what that window wrote. The estimate is the same preview a
rule gets when it is saved: how many events each compiled rule matches over the
deployment's lookback, summed across the hunt's rules. The Sigma rules it runs in
batches are estimated from what the fire found, over a count of their table. A
direct query has no compiled condition, so its estimate stays unmeasured. A
preview that cannot finish does not fail the fire.
"""

import time
from typing import Any

from clickhouse_connect.driver.exceptions import ClickHouseError
from scalo.resilience import ServiceUnavailable

from dfe_engine.hunts.hunt_spec import HuntSpec
from dfe_engine.hunts.org_fence import rule_settings
from dfe_engine.hunts.rule_creation_service import CostEstimate, preview_failure_reason
from dfe_engine.hunts.rule_guard import (
    VolumeMeasure,
    preview_settings,
    preview_sql,
    unmeasured_warning,
    volume_verdict,
)
from dfe_engine.settings import DetectionGuardSettings

_NO_RULE = "This hunt has no compiled rule, so its alert volume was not estimated."
_NO_ORG = "the hunt reads no org"


def measure_hunt_cost(
    client: Any, spec: HuntSpec, guard: DetectionGuardSettings, batched_per_minute: float = 0
) -> tuple[int, str]:
    """Count what *spec*'s rules match over the preview window.

    The rules that share statements aren't read again: what the fire found stands for them.

    Args:
        client: The hunt runner's ClickHouse client, exposing ``query``.
        spec: The hunt that just fired. Only statements with a source and a
            detection condition are counted.
        guard: The deployment's preview bounds and the window length.
        batched_per_minute: What the batches matched for each minute the fire covered.

    Returns:
        The window in minutes, and the :class:`CostEstimate` as JSON.
    """
    window = guard.preview_window_minutes
    statements = [
        statement
        for statement in spec.queries
        if statement.source is not None and statement.where_clause.strip()
    ]
    if not statements and not spec.batches:
        estimate = CostEstimate(window_minutes=window, warnings=[_NO_RULE])
        return window, estimate.model_dump_json()

    # A compiled rule always reads a fenced set of orgs, so no fence counts nothing.
    if not spec.tenant_ids:
        estimate = CostEstimate(window_minutes=window, warnings=[unmeasured_warning(_NO_ORG)])
        return window, estimate.model_dump_json()

    started = time.monotonic()
    matched = round(batched_per_minute * window)
    totals: dict[tuple[str, str], int] = {}
    warnings: list[str] = []
    reads = [(s.source, s.where_clause, s.tenant_ids) for s in statements]
    # Matches no event, for the count of those read.
    reads += [(group.source, "0", group.tenant_ids) for group in spec.batches]
    orgs: dict[Any, dict[str, None]] = {}
    for source, _where, tenant_ids in reads:
        orgs.setdefault(source, {}).update(dict.fromkeys(tenant_ids))
    # A table read for different orgs is counted over all of them, once.
    reads += [
        (source, "0", tuple(every))
        for source, every in orgs.items()
        if not any(read[0] == source and every.keys() == set(read[2]) for read in reads)
    ]
    for source, where, tenant_ids in reads:
        # The fire waits on the counts, so together they get the time one may take.
        if time.monotonic() - started > guard.preview_timeout_seconds:
            warnings.append(unmeasured_warning("the counts before it took all the time allowed"))
            break
        source_db, source_table = source or ("", "")
        sql = preview_sql(
            source_db,
            source_table,
            spec.timestamp_field,
            where,
            window,
            tenant_ids=tenant_ids,
        )
        try:
            settings = preview_settings(guard) | rule_settings(spec.tenant_ids)
            rows = client.query(sql, settings=settings).result_rows
        except ServiceUnavailable:
            warnings.append(unmeasured_warning("ClickHouse could not be reached"))
            continue
        except ClickHouseError as exc:
            reason = preview_failure_reason(exc, guard, window, f"{source_db}.{source_table}")
            warnings.append(unmeasured_warning(reason))
            continue
        if not rows:
            warnings.append(unmeasured_warning("ClickHouse returned no count"))
            continue
        total, hits = (int(value) for value in rows[0])
        totals[source_db, source_table] = max(total, totals.get((source_db, source_table), 0))
        matched += hits

    duration_ms = (time.monotonic() - started) * 1000
    if not totals:
        estimate = CostEstimate(
            window_minutes=window,
            duration_ms=duration_ms,
            warnings=warnings or [unmeasured_warning("ClickHouse returned no count")],
        )
        return window, estimate.model_dump_json()

    measure = VolumeMeasure(window_minutes=window, total=sum(totals.values()), matched=matched)
    source = ", ".join(sorted(f"{db}.{table}" for db, table in totals))
    band, band_warnings = volume_verdict(measure, guard, source)
    estimate = CostEstimate(
        estimated_rows=matched,
        rows_in_window=measure.total,
        projected_per_day=measure.per_day if measure.total else None,
        match_ratio=measure.ratio,
        band=band,
        window_minutes=window,
        duration_ms=duration_ms,
        warnings=[*band_warnings, *warnings],
    )
    return window, estimate.model_dump_json()
