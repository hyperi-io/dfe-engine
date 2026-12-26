#  Project:      dfe-engine
#  File:         repository/clearer.py
#  Purpose:      Clear the saved objects of a deleted org or group
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Clear the saved objects of a deleted org or group.

A delete waits on this, so it gives up on a down ClickHouse within
``clickhouse.interactive_budget_seconds``.
"""

from typing import TYPE_CHECKING, Any

from dfe_engine.clickhouse.clickhouse_manager import ClickHouseManager
from dfe_engine.repository.store import RepositoryStore
from dfe_engine.settings import get_clickhouse_config

if TYPE_CHECKING:
    from dfe_engine.settings import DFESettings

_ACTOR = "engine"


class SavedObjects:
    """Clears one scope's saved objects in the engine's ClickHouse."""

    def __init__(self, settings: DFESettings) -> None:
        self._settings = settings

    def client(self) -> Any:
        """The pooled client, with the budget of a request somebody waits on."""
        manager = ClickHouseManager.get_instance(get_clickhouse_config(self._settings))
        return manager.get_bounded_client(self._settings.clickhouse.interactive_budget_seconds)

    def __call__(self, scope: str, scope_id: str) -> None:
        """Delete every saved object of ``(scope, scope_id)``."""
        database = self._settings.clickhouse.effective_data_database
        RepositoryStore(self.client(), database=database).clear(scope, scope_id, _ACTOR)
