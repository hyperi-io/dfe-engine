#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_sigma_propagate_compiles.py
#  Purpose:      A hunt sigma propagation writes is one the hunt runner compiles
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""POST /sigma/propagate writes a rule and hunt over ``<data db>.<source>``.

The hunt runner reads a source as ``database.table``. A rule that names no database,
over a source with ``-`` in its name, compiles to nothing. No live ClickHouse.
"""

import pytest

from dfe_engine.api.deps import _registries
from dfe_engine.gitcrud import GitCrud, default_registry
from dfe_engine.gitops.repo import GitopsRepo
from dfe_engine.hunts.schedule_publish import spec_sources
from dfe_engine.hunts.spec_loader import load_specs
from tests.support.meta_schemas import write_meta_schema

pytestmark = pytest.mark.usefixtures("customer_orgs")

_ID = "dddddddd-dddd-dddd-dddd-dddddddddddd"
_BINDING = f"sigma_windows-audit_{_ID.replace('-', '')}"
_HUNT = "sigma_hunt_windows-audit"

_RULE_YAML = f"""title: Suspicious Certutil
id: {_ID}
status: experimental
logsource:
    category: process_creation
    product: windows
detection:
    selection:
        Image|endswith: \\certutil.exe
    condition: selection
level: high
date: 2022-01-01
modified: 2023-05-01
"""


@pytest.fixture
def sigma_enabled() -> bool:
    """The sigma routes mount only on a deployment that enables them."""
    return True


def _propagate(client, app, headers, tmp_path) -> None:
    app.state.gitcrud = GitCrud(
        GitopsRepo(local_path=str(tmp_path / "deploy"), push=False), default_registry()
    )
    # A dev posture, so the catalogue and selection writes land on main, not a review branch.
    app.state.settings.env = "dev"
    schema = write_meta_schema(schemas_dir=_registries["meta_schema"]._directory, name="windows")
    _registries["source"].save_source(
        {
            "source": "windows-audit",
            "enabled": True,
            "match": {"field": "tags.collector.type", "value": "windows-audit"},
            "schema": {"meta_schema": schema, "engine": "MergeTree"},
            "views": [
                {
                    "standard": "sigma",
                    "taxonomy": "windows",
                    "custom_mappings": {"Image": {"json_path": "Image"}},
                }
            ],
        }
    )
    import_dir = tmp_path / "import"
    import_dir.mkdir()
    (import_dir / "a.yml").write_text(_RULE_YAML, encoding="utf-8")
    client.post(
        "/api/v1/sigma/providers",
        json={"name": "files", "kind": "local_files", "options": {"directory": str(import_dir)}},
        headers=headers,
    )
    synced = client.post("/api/v1/sigma/providers/files/sync?wait=30", headers=headers)
    assert synced.status_code == 200, synced.text
    selected = client.post(f"/api/v1/sigma/catalogue/{_ID}/select", headers=headers)
    assert selected.status_code == 200, selected.text
    resp = client.post(
        "/api/v1/sigma/propagate", json={"hunt_customers": ["acme"]}, headers=headers
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["report"]["created"] == [_BINDING]


def test_the_propagated_rule_and_hunt_name_the_data_database(
    client, app, admin_headers, api_settings, tmp_path
):
    _propagate(client, app, admin_headers, tmp_path)
    database = api_settings.clickhouse.effective_data_database

    rule = client.get(f"/api/v1/rules/{_BINDING}", headers=admin_headers).json()
    assert rule["source_db"] == database
    assert rule["source_table"] == "windows-audit"
    hunt = client.get(f"/api/v1/hunts/{_HUNT}", headers=admin_headers).json()
    assert hunt["global_source_table_name"] == f"{database}.windows-audit"


def test_a_propagated_hunt_compiles_over_its_sources_table(
    client, app, admin_headers, api_settings, tmp_path
):
    _propagate(client, app, admin_headers, tmp_path)
    database = api_settings.clickhouse.effective_data_database

    specs = load_specs(api_settings.hunts.hunt_dir, **spec_sources(api_settings, database))

    assert specs[_HUNT].queries == []
    [group] = specs[_HUNT].batches
    assert (group.source, group.target) == ((database, "windows-audit"), (database, "detection"))
    assert list(group.rules) == [_BINDING]
    [part] = group.parts(group.rules)[0]
    assert f"FROM `{database}`.`windows-audit`" in part.sql
    assert "CAST(_json.`Image` AS Nullable(String))" in part.sql
