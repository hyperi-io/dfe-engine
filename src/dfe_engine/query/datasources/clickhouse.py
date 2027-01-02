#  Project:      dfe-engine
#  File:         src/dfe_engine/query/datasources/clickhouse.py
#  Purpose:      ClickHouse connections behind the query views
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The ClickHouse connections query views use: the engine's own, and the restricted reader's."""

from typing import Any


class RestrictedReaderUnavailableError(Exception):
    """The restricted reader has no password yet, so views cannot run as it."""


def restricted_password(settings: Any) -> str:
    """The restricted reader's password: the configured one, else the minted user's own."""
    qv = settings.query_views
    if qv.restricted_password:
        return qv.restricted_password
    from dfe_engine.governance.ch.bootstrap import service_user_password

    return service_user_password(settings, qv.restricted_user)


class ClickHouseAdapter:
    """The engine's ClickHouse connection, and the restricted reader's on request."""

    def __init__(self, target: str, config: dict[str, Any] | None = None):
        self.target = target
        self.config = config or {}
        self._manager = None
        self._restricted_manager = None
        self._restricted_client = None

    @property
    def manager(self):
        """This adapter's ClickHouseManager, built on first use.

        A config gets a manager of its own, which ``close()`` cleans up. With no config
        the adapter uses the process-wide manager the engine seeds at startup, and never
        closes it.
        """
        if self._manager is None:
            from dfe_engine.clickhouse import ClickHouseManager

            if self.config:
                self._manager = ClickHouseManager(self.config)
            else:
                self._manager = ClickHouseManager.get_instance()
        return self._manager

    def get_restricted_client(self, settings: Any = None) -> Any:
        """Get a restricted client for parameterized view execution.

        Args:
            settings: The engine settings. None reads the process-wide ones.

        Returns:
            A client authenticated as ``query_views.restricted_user``, whose queries
            reconnect and give up as the engine's own do.

        Raises:
            RestrictedReaderUnavailableError: When the reader has no password yet.
            ServiceUnavailable: When ClickHouse cannot be reached within the budget.
        """
        if self._restricted_client is None:
            from dfe_engine.clickhouse import ClickHouseManager
            from dfe_engine.settings import get_settings

            settings = settings or get_settings()
            ch = settings.clickhouse
            qv = settings.query_views
            password = restricted_password(settings)
            if not password:
                raise RestrictedReaderUnavailableError(
                    f"ClickHouse user {qv.restricted_user!r} has no password yet"
                )
            manager = ClickHouseManager(
                {
                    "ch_host": ch.host,
                    "ch_port": ch.port,
                    "ch_username": qv.restricted_user,
                    "ch_password": password,
                    "ch_secure": ch.secure,
                    "ch_ca_cert": ch.ca_cert,
                },
                settings=settings,
                database=ch.database,
            )
            # Connected now, so a server that cannot be reached is a 503 here.
            try:
                manager.run_resilient(manager._live_client)
            except Exception:
                manager.close()
                raise
            self._restricted_manager = manager
            self._restricted_client = manager.get_clickhouse_client()

        return self._restricted_client

    def close(self) -> None:
        """Close what this adapter opened: its restricted client, and a manager it built."""
        if self._restricted_manager is not None:
            self._restricted_manager.close()
            self._restricted_manager = None
            self._restricted_client = None
        if self._manager is not None and self.config:
            self._manager.close()
        self._manager = None
