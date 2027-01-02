#  Project:      dfe-engine
#  File:         tests/unit/test_source/test_view_converge.py
#  Purpose:      What a converge leaves behind when part of it can't be done
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""A converge never drops a view it can't replace, nor records one it hasn't fenced."""

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from dfe_engine.fieldmap.registry import FieldMapRegistry
from dfe_engine.governance.ch import reconciler
from dfe_engine.source.deployment import SourceDeploymentStore
from dfe_engine.source.models import Source
from dfe_engine.source.view_converge import ViewConvergePass, _converge_source, _Deployed

_SOURCE = Source.model_validate(
    {
        "source": "people",
        "current": "1.0.0",
        "versions": {
            "1.0.0": {
                "date_time": "2026-01-01",
                "match": {"field": "f", "value": "v"},
                "views": [{"standard": "acme"}],
            }
        },
    }
)


class _Server:
    """A database holding the views ``people_ecs`` and ``people_acme``, whose drops may fail."""

    def __init__(self, *, drop_fails: bool) -> None:
        self.drop_fails = drop_fails
        self.statements: list[str] = []

    def query(self, sql: str, parameters: dict[str, Any] | None = None) -> SimpleNamespace:
        if "system.columns" in sql:
            return SimpleNamespace(result_rows=[("user_name", "String")])
        views = [(name, "View", "") for name in ("people_ecs", "people_acme")]
        return SimpleNamespace(result_rows=views)

    def execute(self, statement: str, settings: dict[str, Any] | None = None) -> None:
        if self.drop_fails and statement.startswith("DROP"):
            raise ConnectionError("gone")
        self.statements.append(statement)


def _converge(
    tmp_path: Path, server: _Server, *, mapped: bool, map_name: str = "_default"
) -> tuple[ViewConvergePass, SourceDeploymentStore]:
    store = SourceDeploymentStore(
        builds_dir=tmp_path / "builds",
        plans_dir=tmp_path / "plans",
        deploys_dir=tmp_path / "deploys",
    )
    store.save_live_views(_SOURCE, "1.0.0", applied={"ecs": "old"})
    document = store.load_deploy_document("people")
    assert document is not None
    rendered = {"acme": "CREATE OR REPLACE VIEW {db}.people_acme AS SELECT 1"} if mapped else {}
    maps = tmp_path / "maps"
    (maps / "acme").mkdir(parents=True)
    (maps / "acme" / f"{map_name}.yaml").write_text(
        "standard: acme\nmappings:\n  who: user_name\n", encoding="utf-8"
    )
    outcome = ViewConvergePass()
    _converge_source(
        server,
        SimpleNamespace(build_view_ddls=lambda *_a, **_k: rendered),  # ty: ignore[invalid-argument-type]
        store,
        _Deployed(_SOURCE, "1.0.0", _SOURCE.versions["1.0.0"].views, ["user_name"], document),
        SimpleNamespace(
            clickhouse=SimpleNamespace(effective_data_database="dfe"),
            fieldmap=SimpleNamespace(default_standard="ecs"),
        ),
        FieldMapRegistry(maps, refresh_interval=0),
        SimpleNamespace(renew=lambda: None),  # ty: ignore[invalid-argument-type]
        outcome,
    )
    return outcome, store


def test_a_view_no_map_of_its_standard_is_for_drops_nothing(tmp_path):
    server = _Server(drop_fails=False)

    outcome, store = _converge(tmp_path, server, mapped=False, map_name="other")

    assert server.statements == []
    assert outcome.errors == ["people_acme: no field map of 'acme' is for this source"]
    document = store.load_deploy_document("people")
    assert document is not None
    assert document.live_views == {"ecs": "old"}


def test_a_failed_drop_leaves_the_new_view_fenced_and_due(tmp_path, monkeypatch):
    fenced: list[list[str]] = []
    monkeypatch.setattr(
        reconciler, "fence_tables", lambda _client, **kwargs: fenced.append(kwargs["tables"])
    )

    with pytest.raises(ConnectionError):
        _converge(tmp_path, _Server(drop_fails=True), mapped=True)

    assert fenced == [["people", "people_acme"]]
    document = SourceDeploymentStore(
        builds_dir=tmp_path / "builds",
        plans_dir=tmp_path / "plans",
        deploys_dir=tmp_path / "deploys",
    ).load_deploy_document("people")
    assert document is not None
    assert document.live_views == {"ecs": "old", "acme": ""}


def test_a_refused_fence_drops_no_predecessor(tmp_path, monkeypatch):
    def refuse(_client, **_kwargs):
        raise reconciler.TenantFenceError("refused")

    monkeypatch.setattr(reconciler, "fence_tables", refuse)
    server = _Server(drop_fails=False)

    outcome, store = _converge(tmp_path, server, mapped=True)

    document = store.load_deploy_document("people")
    assert document is not None
    assert document.live_views == {"ecs": "old", "acme": ""}
    assert outcome.errors == ["people: access rules not applied to its views"]
    assert not [sql for sql in server.statements if sql.startswith("DROP")]
    assert outcome.dropped == []
