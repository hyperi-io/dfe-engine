#  Project:      dfe-engine
#  File:         test_repository_ddl.py
#  Purpose:      Guards for the repository table spec (dedup invariants + engine form)
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Guards for the repository table, rendered from its dfe-schemas definition.

The definition is ``tables/internal/repository.yaml``, so what is asserted here
are the invariants a rendering must never break: the dedup key, the absence of a
partition, and the one Replicated engine form with its version columns.
"""

from dfe_engine.schema.plan import reference_statement

_DB = "dfe_internal"


def _render() -> str:
    return reference_statement("data.repository", data_database=_DB)


def test_no_org_id_column() -> None:
    """No _org_id by design - keeps ChRbacReconciler _org_id discovery away."""
    assert "_org_id" not in _render()


def test_no_partition_by() -> None:
    """No PARTITION BY - ReplacingMergeTree dedup must stay within one part tree."""
    assert "PARTITION BY" not in _render().upper()


def test_no_projection() -> None:
    """No projection - the data-table default would add one nothing reads."""
    assert "PROJECTION" not in _render().upper()


def test_engine_and_key() -> None:
    """Dedup invariants: the version columns ride the Replicated form, and the full scope key."""
    ddl = _render()
    assert "ENGINE = ReplicatedReplacingMergeTree(updated_at, is_deleted)" in ddl
    assert "ORDER BY (`scope`, `scope_id`, `namespace`, `key`)" in ddl


def test_targets_the_internal_database() -> None:
    """The table is qualified against whatever database it is rendered for."""
    assert f"CREATE TABLE IF NOT EXISTS `{_DB}`.`repository`" in _render()
