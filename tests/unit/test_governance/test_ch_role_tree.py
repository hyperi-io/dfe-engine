#  Project:      dfe-engine
#  File:         tests/unit/test_governance/test_ch_role_tree.py
#  Purpose:      The reconciler and the schema phase read the ClickHouse roles from one tree
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A role edited in the deployment's schema tree is the role both halves apply."""

import shutil

import pytest
import yaml

from dfe_engine.governance.ch.models import default_service_roles
from dfe_engine.governance.ch.reconciler import resolve_grant_databases
from dfe_engine.governance.ch.render import render_service_role
from dfe_engine.schema.plan import core_schemas_root, render_one
from dfe_engine.schema_cache import clear_schema_caches

_GRANT = "SELECT ON system.one"


@pytest.fixture
def tree(tmp_path, monkeypatch):
    """The shipped tree copied to where a deployment keeps its own."""
    root = tmp_path / "schemas"
    monkeypatch.delenv("DFE_ENGINE_SCHEMAS_DIR", raising=False)
    clear_schema_caches()
    shutil.copytree(core_schemas_root(), root)
    monkeypatch.setenv("DFE_ENGINE_SCHEMAS_DIR", str(root))
    clear_schema_caches()
    yield root
    clear_schema_caches()


def _grant_loader(root) -> None:
    path = root / "roles" / "clickhouse.yaml"
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    roles = document["versions"][document["current"]]["service_roles"]
    next(role for role in roles if role["name"] == "loader")["grants"].append(_GRANT)
    path.write_text(yaml.safe_dump(document), encoding="utf-8", newline="\n")


def _reconciled() -> dict[str, list[str]]:
    roles = resolve_grant_databases(default_service_roles(), "dfe")
    return {role.name: render_service_role(role) for role in roles}


@pytest.mark.parametrize("edited", [False, True], ids=["shipped", "edited"])
def test_the_reconciler_and_the_schema_phase_agree_on_each_role(tree, edited):
    if edited:
        _grant_loader(tree)
        clear_schema_caches()

    reconciled = _reconciled()

    for name, statements in reconciled.items():
        assert statements == list(render_one(f"role.{name}").statements), name
    assert (_GRANT in " ".join(reconciled["loader"])) is edited


def test_a_reseed_after_import_reaches_the_reconciler(tree):
    before = _reconciled()["loader"]
    _grant_loader(tree)
    assert _reconciled()["loader"] == before

    clear_schema_caches()

    assert _GRANT in " ".join(_reconciled()["loader"])
