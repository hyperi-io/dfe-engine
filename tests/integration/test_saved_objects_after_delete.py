#  Project:      dfe-engine
#  File:         tests/integration/test_saved_objects_after_delete.py
#  Purpose:      A delete takes its saved objects out of a real ClickHouse, at once or once it answers
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Org and account deletes against a real ClickHouse that goes away and comes back.

The engine reaches the server through a relay, which drops every connection while the
server is meant to be down.
"""

import contextlib
import socket
import threading
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from scalo.metrics import create_metrics

from dfe_engine.api.app import create_app
from dfe_engine.api.deps import _registries
from dfe_engine.clickhouse.clickhouse_manager import ClickHouseManager
from dfe_engine.repository.store import RepositoryStore
from dfe_engine.settings import DFESettings
from tests.support.accounts import admin_on_its_own_password
from tests.support.engine_stack import ADMIN_PASSWORD, api_settings
from tests.support.reauth import waive_reauth

pytestmark = [pytest.mark.integration, pytest.mark.own_clickhouse]

ORGS = "/api/v1/orgs"
ACME = [("org", "acme"), ("group", "acme-admins"), ("group", "acme-viewers")]
KEPT = [("org", "beta")]
EXTRA_ID = ("org", "t-beta")
CAROL = ("user", "carol")
ACCOUNTS = "/api/v1/auth/accounts"
PASSWORD = "A-long-enough-passphrase-1"
ACCOUNT = {"username": "carol", "password": PASSWORD, "name": "carol", "groups": ["dfe-viewers"]}


class _Relay:
    """A TCP relay to the server that can drop every connection, as a stopped server does."""

    def __init__(self, target: tuple[str, int]) -> None:
        self._target = target
        self.down = threading.Event()
        self._server = socket.create_server(("127.0.0.1", 0))
        self.port = self._server.getsockname()[1]
        self._open: list[socket.socket] = []
        self._lock = threading.Lock()
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        with contextlib.suppress(OSError):
            while True:
                client, _ = self._server.accept()
                with self._lock:
                    if self.down.is_set():
                        client.close()
                        continue
                    upstream = socket.create_connection(self._target)
                    self._open += [client, upstream]
                for source, sink in ((client, upstream), (upstream, client)):
                    threading.Thread(target=self._pump, args=(source, sink), daemon=True).start()

    def _pump(self, source: socket.socket, sink: socket.socket) -> None:
        with contextlib.suppress(OSError):
            while data := source.recv(65536):
                sink.sendall(data)
        with contextlib.suppress(OSError):
            sink.shutdown(socket.SHUT_RDWR)

    def stop(self) -> None:
        with self._lock:
            self.down.set()
            for sock in self._open:
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)
                sock.close()
            self._open.clear()

    def start(self) -> None:
        self.down.clear()

    def close(self) -> None:
        self.stop()
        self._server.close()


@pytest.fixture
def stack(
    ch_params: dict[str, Any], ch_client, clickhouse_test_database, tmp_path: Path, monkeypatch
) -> Iterator[tuple[TestClient, FastAPI, _Relay, RepositoryStore]]:
    """A running engine behind the relay, and the repository table read past it."""
    from dfe_schemas.clickhouse import PlatformProbe

    from dfe_engine.schema.plan import render_one

    database = clickhouse_test_database
    platform = PlatformProbe(ch_client).platform
    for statement in render_one(
        "data.repository", data_database=database, platform=platform
    ).statements:
        ch_client.command(statement)

    relay = _Relay((ch_params["host"], ch_params["port"]))
    settings: DFESettings = api_settings(
        ch_params={**ch_params, "host": "127.0.0.1", "port": relay.port},
        database=database,
        tmp_path=tmp_path,
    )
    settings.clickhouse.interactive_budget_seconds = 2.0
    monkeypatch.setattr("dfe_engine.settings._settings", settings)
    RepositoryStore._ensured_databases.clear()
    ClickHouseManager.reset_instance()
    app = create_app(
        settings=settings,
        metrics_manager=create_metrics("test", backend="prometheus", enable_auto_update=False),
    )
    waive_reauth(app)
    manager = ClickHouseManager(
        {
            "ch_host": ch_params["host"],
            "ch_port": ch_params["port"],
            "ch_username": ch_params["username"],
            "ch_password": ch_params["password"],
            "ch_secure": ch_params.get("secure", False),
        }
    )
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            admin_on_its_own_password(app)
            login = client.post(
                "/api/v1/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD}
            )
            client.headers["Authorization"] = f"Bearer {login.json()['access_token']}"
            store = RepositoryStore(manager.get_clickhouse_client(), database=database)
            for body in ({"name": "acme"}, {"name": "beta", "org_ids": ["beta", "t-beta"]}):
                resp = client.post(ORGS, json=body)
                assert resp.status_code == 201, resp.text
            resp = client.post(ACCOUNTS, json=ACCOUNT)
            assert resp.status_code == 201, resp.text
            for scope, scope_id in [*ACME, *KEPT, EXTRA_ID, CAROL]:
                store.put(
                    scope, scope_id, "preferences", "default", b"{}", f"x/{uuid.uuid4()}", "someone"
                )
            yield client, app, relay, store
    finally:
        relay.close()
        manager.close()
        _registries.clear()
        ClickHouseManager.reset_instance()
        RepositoryStore._ensured_databases.clear()


def _saved(store: RepositoryStore) -> set[tuple[str, str]]:
    scopes = [*ACME, *KEPT, EXTRA_ID, CAROL]
    return {pair for pair in scopes if store.list(*pair, "preferences")}


def _marked(app: FastAPI) -> bool:
    return (app.state.org_registry._dir / ".deleting" / "acme").exists()


def _reconcile(app: FastAPI) -> None:
    trigger = app.state.saved_objects_reconcile
    trigger.request()
    assert trigger.wait_idle(60)


def test_an_org_delete_takes_its_saved_objects(stack):
    client, app, _, store = stack
    assert _saved(store) == {*ACME, *KEPT, EXTRA_ID, CAROL}

    assert client.delete(f"{ORGS}/acme").status_code == 204

    assert _saved(store) == {*KEPT, EXTRA_ID, CAROL}
    assert not _marked(app)


def test_the_reconcile_takes_them_once_clickhouse_answers(stack):
    client, app, relay, store = stack
    relay.stop()
    assert client.delete(f"{ORGS}/acme").status_code == 204
    assert _marked(app)

    relay.start()
    _reconcile(app)

    assert _saved(store) == {*KEPT, EXTRA_ID, CAROL}
    assert not _marked(app)


def test_a_create_of_the_name_waits_for_them(stack):
    client, app, relay, store = stack
    relay.stop()
    assert client.delete(f"{ORGS}/acme").status_code == 204

    refused = client.post(ORGS, json={"name": "acme"})
    assert (refused.status_code, refused.json()["code"]) == (503, "service_unavailable")

    app.state.saved_objects_reconcile.close(5)  # so only the create can clear them
    relay.start()
    created = client.post(ORGS, json={"name": "acme"})

    assert created.status_code == 201, created.text
    assert _saved(store) == {*KEPT, EXTRA_ID, CAROL}
    assert not _marked(app)


def test_an_account_deleted_with_clickhouse_down_loses_its_objects_later(stack):
    client, app, relay, store = stack
    relay.stop()
    assert client.delete(f"{ACCOUNTS}/carol").status_code == 204

    relay.start()
    _reconcile(app)

    assert _saved(store) == {*ACME, *KEPT, EXTRA_ID}


def test_a_create_of_the_account_name_waits_for_them(stack):
    client, app, relay, store = stack
    relay.stop()
    assert client.delete(f"{ACCOUNTS}/carol").status_code == 204

    refused = client.post(ACCOUNTS, json=ACCOUNT)
    assert (refused.status_code, refused.json()["code"]) == (503, "service_unavailable")

    app.state.saved_objects_reconcile.close(5)
    relay.start()
    created = client.post(ACCOUNTS, json=ACCOUNT)

    assert created.status_code == 201, created.text
    assert CAROL not in _saved(store)


def test_a_dropped_tenant_id_loses_its_objects(stack):
    client, app, relay, store = stack
    relay.stop()
    resp = client.put(f"{ORGS}/beta", json={"org_ids": ["beta"]})
    assert resp.status_code == 200, resp.text

    relay.start()
    _reconcile(app)

    assert _saved(store) == {*ACME, *KEPT, CAROL}
