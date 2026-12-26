#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_sigma_views.py
#  Purpose:      API tests for what a source's sigma view maps
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The Sigma reads over a source's ``views`` entry, via TestClient.

The entry is the view definition, so it is written through the source API and the
view is built by the source's deploy.
"""

import pytest

from dfe_engine.api.deps import _registries


@pytest.fixture
def sigma_enabled() -> bool:
    """The sigma routes mount only on a deployment that enables them."""
    return True


def _add_mapped_source(name: str, mappings: dict) -> None:
    _registries["source"].save_source(
        {
            "source": name,
            "enabled": True,
            "match": {"field": "tags.collector.type", "value": name},
            "schema": {"engine": "MergeTree"},
            "views": [{"standard": "sigma", "taxonomy": "windows", "custom_mappings": mappings}],
        }
    )


def test_field_map_mappings_report_the_configuration(client, admin_headers):
    """GET mappings is what is configured: each field's column, _json path, or both."""
    _add_mapped_source(
        "winlog",
        {
            "EventID": {"json_path": "EventID", "type": "UInt32"},
            "Image": "process_executable",
        },
    )

    got = client.get("/api/v1/sigma/mappings/winlog", headers=admin_headers)

    assert got.status_code == 200, got.text
    pairs = {
        row["sigma_field"]: (row["column_name"], row["json_path"]) for row in got.json()["mappings"]
    }
    assert pairs["EventID"] == (None, "EventID")
    assert pairs["Image"] == ("process_executable", None)


def test_mappings_source_not_found(client, admin_headers):
    """Returns 503 or 404 when source not configured/found."""
    resp = client.get("/api/v1/sigma/mappings/nonexistent", headers=admin_headers)
    # 503 if SourceRegistry not available for sigma, or 404 if source missing
    assert resp.status_code in (404, 503)


def test_logsource_search(client, admin_headers):
    """Find sources for logsource -- returns list (possibly empty)."""
    resp = client.get(
        "/api/v1/sigma/logsource?product=windows&category=process_creation",
        headers=admin_headers,
    )
    assert resp.status_code in (200, 503)
