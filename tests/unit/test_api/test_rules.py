"""Tests for the rules router -- RuleCreationService create + validate + CRUD."""

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from common.hunt_files import plant_hunt

from dfe_engine import yaml_utils
from dfe_engine.api.deps import _registries, get_hunt_config_registry, get_rule_registry
from dfe_engine.clickhouse.statements import CLICKHOUSE_DEFAULT_MAX_QUERY_SIZE
from dfe_engine.gitcrud import GitCrud, engine
from dfe_engine.gitops.repo import GitopsRepo
from dfe_engine.hunts.deploy_repo import DeployRepoStore
from dfe_engine.hunts.hunt_config_registry import HuntConfigRegistry
from dfe_engine.hunts.rule_creation_service import RuleCreationService
from dfe_engine.hunts.rule_model import Rule
from dfe_engine.hunts.rule_registry import RuleRegistry
from dfe_engine.source.registry import SourceRegistry
from tests.support.held_callers import caller_in_group, define_role

pytestmark = pytest.mark.usefixtures("rule_sources")

# What HyperDX's search export emitted before it rendered the view's own table:
# the legacy template, which names no table and does not parse.
_HYPERDX_TEMPLATE_SQL = (
    "SELECT _timestamp,_json FROM {{org_id}}.{{source_table_name}} "
    "WHERE ({{timestamp_condition}}) ORDER BY _timestamp DESC"
)

# What the export renders for a search-bar condition and a side-panel filter on `main`.
_HYPERDX_RENDERED_SQL = (
    "SELECT _timestamp,_json FROM dfe.main WHERE (toString(`_tags`.marker) = 'run-1' "
    "AND (toString(_json.event_type) = 'login_failure')) AND "
    "((toString(_json.`user_name`) IN ('root'))) ORDER BY _timestamp DESC"
)


_FILTERED_SQL = "SELECT * FROM default.events WHERE severity = 'high'"


def _sample_create_payload(**overrides):
    payload = {
        "name": "test_rule",
        "display_name": "Test Rule",
        "severity": "high",
        "user_sql": "SELECT * FROM dfe.main WHERE severity = 'high'",
        "source": "main",
    }
    payload.update(overrides)
    return payload


def _where_payload(**overrides):
    """A create body written as a ``where_clause`` on a registered source, with no SQL."""
    payload = _sample_create_payload(where_clause="severity = 'high'", source="windows-audit")
    del payload["user_sql"]
    payload.update(overrides)
    return payload


class TestRulesValidate:
    """POST /api/v1/rules/validate -- validate SQL without creating."""

    def test_validate_valid_sql(self, client, admin_headers):
        resp = client.post(
            "/api/v1/rules/validate",
            json={"sql": "severity = 'high' AND user != 'admin'"},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "valid" in data
        assert "errors" in data

    def test_validate_missing_sql_field(self, client, admin_headers):
        resp = client.post(
            "/api/v1/rules/validate",
            json={},
            headers=admin_headers,
        )
        assert resp.status_code == 422
        assert resp.json()["code"] == "validation_error"


class TestRulesImport:
    """POST /api/v1/rules/import -- a SELECT read into a source and a WHERE, nothing written."""

    def _import(self, client, headers, sql):
        return client.post("/api/v1/rules/import", json={"sql": sql}, headers=headers)

    def test_a_registered_table_becomes_the_source(self, client, admin_headers):
        resp = self._import(
            client,
            admin_headers,
            "SELECT a FROM dfe.`windows-audit` WHERE _timestamp >= now() - INTERVAL 1 HOUR "
            "AND severity = 'high' ORDER BY a LIMIT 10",
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert (body["source"], body["needs_source"]) == ("windows-audit", False)
        assert body["where_clause"] == "severity = 'high'"
        assert {part["kind"] for part in body["dropped"]} == {
            "columns",
            "order_by",
            "limit",
            "time_bound",
        }
        assert client.get("/api/v1/rules", headers=admin_headers).json()["total_size"] == 0

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT * FROM {{org_id}}.{{source_table_name}} WHERE a = 1",
            "SELECT * FROM stranger WHERE a = 1",
        ],
        ids=["template", "unregistered table"],
    )
    def test_a_table_that_is_no_source_needs_a_pick(self, client, admin_headers, sql):
        body = self._import(client, admin_headers, sql).json()
        assert (body["source"], body["needs_source"]) == (None, True)
        assert body["where_clause"] == "a = 1"

    @pytest.mark.parametrize(
        ("sql", "fragment"),
        [
            pytest.param("SELECT count() FROM events GROUP BY a", "GROUP BY", id="group by"),
            pytest.param(
                "SELECT count() FROM events GROUP BY a HAVING count() > 1", "GROUP BY", id="having"
            ),
            pytest.param("SELECT * FROM a JOIN b ON a.x = b.x", "joins", id="join"),
            pytest.param("SELECT * FROM a UNION ALL SELECT * FROM b", "unions", id="union"),
            pytest.param("WITH x AS (SELECT 1) SELECT * FROM x", "WITH", id="with"),
            pytest.param("SELECT * FROM (SELECT * FROM t) WHERE a = 1", "subquery", id="subquery"),
            pytest.param("not sql at all ((", "does not parse", id="garbage"),
        ],
    )
    def test_a_shape_a_rule_cannot_carry_is_422_with_the_reason(
        self, client, admin_headers, sql, fragment
    ):
        resp = self._import(client, admin_headers, sql)
        assert resp.status_code == 422, resp.text
        assert resp.json()["code"] == "import_refused"
        assert fragment in resp.json()["detail"]

    @pytest.mark.parametrize(
        ("sql", "fragment"),
        [
            pytest.param("", "at least 1", id="blank"),
            pytest.param(
                "SELECT * FROM events WHERE a = 1" + " " * CLICKHOUSE_DEFAULT_MAX_QUERY_SIZE,
                f"at most {CLICKHOUSE_DEFAULT_MAX_QUERY_SIZE}",
                id="over max_query_size",
            ),
        ],
    )
    def test_a_blank_or_oversized_body_is_a_validation_error(
        self, client, admin_headers, sql, fragment
    ):
        resp = self._import(client, admin_headers, sql)
        assert resp.status_code == 422
        assert resp.json()["code"] == "validation_error"
        assert fragment in resp.text

    def test_it_needs_a_login(self, client):
        resp = client.post("/api/v1/rules/import", json={"sql": "SELECT * FROM events WHERE a = 1"})
        assert resp.status_code == 401


class TestRulesListAndDetail:
    """GET /api/v1/rules and GET /api/v1/rules/{name}."""

    def test_list_empty(self, client, admin_headers):
        resp = client.get("/api/v1/rules", headers=admin_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["items"] == []
        assert data["total_size"] == 0

    def test_list_after_create_with_search(self, client, admin_headers):
        create = client.post(
            "/api/v1/rules",
            json=_sample_create_payload(name="brute_force", display_name="Brute Force Rule"),
            headers=admin_headers,
        )
        assert create.status_code == 201
        rule_name = create.json()["rule"]["name"]

        resp = client.get(
            "/api/v1/rules",
            params={"search": "brute"},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_size"] == 1
        assert data["items"][0]["name"] == rule_name

        # "none" is what a field with no value would read as, and the rule has no hunt.
        for term in ("nonexistent", "none"):
            miss = client.get("/api/v1/rules", params={"search": term}, headers=admin_headers)
            assert miss.json()["total_size"] == 0

    def test_get_rule_detail(self, client, admin_headers):
        create = client.post(
            "/api/v1/rules",
            json=_sample_create_payload(),
            headers=admin_headers,
        )
        assert create.status_code == 201
        rule_name = create.json()["rule"]["name"]

        resp = client.get(f"/api/v1/rules/{rule_name}", headers=admin_headers)
        assert resp.status_code == 200
        assert resp.json()["name"] == rule_name
        assert resp.json()["display_name"] == "Test Rule"
        assert resp.json()["sql_errors"] == []

    def test_get_rule_detail_includes_sql_errors(self, client, admin_headers):
        # The API refuses such a rule, so it is written the way a hand-authored
        # rule file reaches the deploy repo.
        get_rule_registry().save(
            Rule(
                rule_id="bad_sql_rule",
                name="Bad SQL Rule",
                original_sql="INSERT INTO logs VALUES (1)",
            )
        )

        resp = client.get("/api/v1/rules/bad_sql_rule", headers=admin_headers)
        assert resp.status_code == 200
        assert len(resp.json()["sql_errors"]) > 0

    def test_get_rule_not_found(self, client, admin_headers):
        resp = client.get("/api/v1/rules/does-not-exist", headers=admin_headers)
        assert resp.status_code == 404
        assert resp.json()["code"] == "not_found"

    def test_list_requires_read_permission(self, client, viewer_headers):
        resp = client.get("/api/v1/rules", headers=viewer_headers)
        assert resp.status_code == 200

    @pytest.mark.parametrize("path", ["/api/v1/rules", "/api/v1/rules-v2"])
    def test_the_deploy_repos_rules_are_parsed_again_only_when_their_bytes_change(
        self, path, client, admin_headers, tmp_path, monkeypatch
    ):
        # The app's background pass reads whichever source registry is current.
        assert client.app.state.source_delete_retry.close(30.0)
        crud = GitCrud(GitopsRepo(local_path=str(tmp_path / "deploy"), push=False))
        _registries.pop("rules").close()
        _registries["rules"] = RuleRegistry(
            deploy_repo=DeployRepoStore(crud, "rules", environment="dev", mode="team")
        )
        _registries["source"] = SourceRegistry(crud=crud)
        _registries["hunt_configs"] = HuntConfigRegistry(
            deploy_repo=DeployRepoStore(crud, "hunts", environment="dev", mode="team")
        )
        hunts = crud.repo_path / "config" / "hunts"
        hunts.mkdir(parents=True, exist_ok=True)
        (hunts / "nightly.yaml").write_text("rules: [{rule_name: one}]", encoding="utf-8")
        _registries["source"].save_source(
            {
                "source": "events",
                "match": {"field": "tags.collector.type", "value": "events"},
                "schema": {"engine": "MergeTree"},
            }
        )
        for name in ("one", "three", "two"):
            get_rule_registry().save(
                Rule(rule_id=name, name=name, source="events", where_clause="a = 1")
            )
        directory = get_rule_registry().directory
        (directory / "broken.yaml").write_text("severity: [", encoding="utf-8")
        (directory / "no name.yaml").write_text("severity: low", encoding="utf-8")
        parsed: list[str] = []
        load, load_stored = yaml_utils._safe_load, engine.yaml_load_stored

        def stored(raw: bytes, name: str) -> object:
            before = len(parsed)
            try:
                return load_stored(raw, name)
            finally:
                if len(parsed) == before:  # else it fell back to _safe_load, which counted it
                    parsed.append(name)

        monkeypatch.setattr(
            yaml_utils, "_safe_load", lambda text, name: parsed.append(name) or load(text, name)
        )
        monkeypatch.setattr(engine, "yaml_load_stored", stored)

        def listed() -> tuple[list[tuple[str, str]], list[str], int, int]:
            parsed.clear()
            items = client.get(path, headers=admin_headers).json()["items"]
            files = [Path(name) for name in parsed]
            return (
                [(item["name"], item["severity"]) for item in items],
                sorted(file.stem for file in files if file.parent.name == "rules"),
                sum(file.parent.name == "sources" for file in files),
                sum(file.parent.name == "hunts" for file in files),
            )

        rows = [("one", "medium"), ("three", "medium"), ("two", "medium")]
        # v1 reads the one source the rules name, once. v2 counts the hunts instead.
        v1 = path == "/api/v1/rules"
        sources, hunts_first = (1, 0) if v1 else (0, 1)

        assert listed() == (rows, ["broken", "one", "three", "two"], sources, hunts_first)
        assert listed() == (rows, [], sources, 0)

        changed = directory / "two.yaml"
        changed.write_text(
            changed.read_text(encoding="utf-8").replace("medium", "low"), encoding="utf-8"
        )

        assert listed() == ([*rows[:2], ("two", "low")], ["two"], sources, 0)

    @pytest.mark.parametrize(
        ("stored", "listed_under"),
        [
            pytest.param(
                {"source": None, "source_db": "dfe", "source_table": "windows-audit"},
                "windows-audit",
                id="no source, table is a registered source",
            ),
            pytest.param(
                {"source": "stale-label", "source_db": "dfe", "source_table": "events"},
                "events",
                id="unregistered source, table is a registered source",
            ),
            pytest.param(
                {"source": "stale-label", "source_db": "dfe", "source_table": "stranger"},
                "stale-label",
                id="names no registered source, listed as stored",
            ),
            pytest.param(
                {"source": None, "source_db": "dfe", "source_table": "stranger"},
                None,
                id="names nothing, listed with no source",
            ),
        ],
    )
    def test_a_rule_stored_before_sources_were_registered_is_read_as_its_table(
        self, client, admin_headers, stored, listed_under
    ):
        get_rule_registry().save(
            Rule(rule_id="older", name="Older", where_clause="a = 1", **stored)
        )

        listed = client.get("/api/v1/rules", headers=admin_headers).json()["items"][0]
        detail = client.get("/api/v1/rules/older", headers=admin_headers).json()

        assert listed["source"] == listed_under
        assert detail["source"] == listed_under


@pytest.mark.usefixtures("customer_orgs")
class TestRulesUpdateAndDelete:
    """PUT and DELETE /api/v1/rules/{name}."""

    def test_update_rule(self, client, admin_headers):
        create = client.post(
            "/api/v1/rules",
            json=_sample_create_payload(),
            headers=admin_headers,
        )
        assert create.status_code == 201
        rule_name = create.json()["rule"]["name"]
        created_at = create.json()["rule"]["created_at"]

        resp = client.put(
            f"/api/v1/rules/{rule_name}",
            json=_sample_create_payload(display_name="Updated Rule Name"),
            headers=admin_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["rule"]["display_name"] == "Updated Rule Name"
        assert resp.json()["rule"]["created_at"] == created_at

    @pytest.mark.parametrize("api", ["rules", "rules-v2"])
    @pytest.mark.parametrize(
        ("now", "code"),
        [("severity: low\nname: theirs\n", "conflict"), ("[not: valid", "file_unreadable")],
    )
    def test_an_edit_of_a_file_that_is_not_as_read_is_refused(
        self, client, admin_headers, monkeypatch, api, now, code
    ):
        made = client.post("/api/v1/rules", json=_sample_create_payload(), headers=admin_headers)
        name = made.json()["rule"]["name"]
        registry = get_rule_registry()
        file, read = registry.directory / f"{name}.yaml", registry.read

        def read_then_changed(name: str):
            found = read(name)
            file.write_text(now, encoding="utf-8")
            return found

        if code == "conflict":
            monkeypatch.setattr(registry, "read", read_then_changed)
        else:
            file.write_text(now, encoding="utf-8")

        edit = {"severity": "high", "where_clause": "status = 500"}
        resp = client.put(f"/api/v1/{api}/{name}", json=edit, headers=admin_headers)

        assert (resp.status_code, resp.json()["code"]) == (409, code), resp.text
        assert file.read_text(encoding="utf-8") == now

    @pytest.mark.parametrize("api", ["rules", "rules-v2"])
    @pytest.mark.parametrize("damage", ["rules: [", "- a list"])
    def test_an_unreadable_hunt_refuses_the_rule_delete_and_no_other_write(
        self, client, admin_headers, tmp_path, api, damage
    ):
        assert client.app.state.source_delete_retry.close(30.0)
        crud = GitCrud(GitopsRepo(local_path=str(tmp_path / "deploy"), push=False))
        _registries.pop("rules").close()
        _registries["rules"] = RuleRegistry(
            deploy_repo=DeployRepoStore(crud, "rules", environment="dev", mode="team")
        )
        _registries["hunt_configs"] = HuntConfigRegistry(
            deploy_repo=DeployRepoStore(crud, "hunts", environment="dev", mode="team")
        )
        hunts = crud.repo_path / "config" / "hunts"
        hunts.mkdir(parents=True, exist_ok=True)
        broken = hunts / "broken.yaml"
        broken.write_text(damage, encoding="utf-8")

        made = client.post("/api/v1/rules", json=_sample_create_payload(), headers=admin_headers)
        assert made.status_code == 201, made.text
        name = made.json()["rule"]["name"]
        edit = {"severity": "high", "where_clause": "status = 500"}
        edited = client.put(f"/api/v1/{api}/{name}", json=edit, headers=admin_headers)
        assert edited.status_code == 200, edited.text

        removed = client.delete(f"/api/v1/{api}/{name}", headers=admin_headers)

        assert (removed.status_code, removed.json()["code"]) == (409, "file_unreadable")
        assert get_rule_registry().exists(name)
        broken.unlink()
        assert client.delete(f"/api/v1/{api}/{name}", headers=admin_headers).status_code < 300

    def test_update_keeps_the_description_it_cant_carry(self, client, admin_headers):
        created = client.post(
            "/api/v1/rules", json=_sample_create_payload(), headers=admin_headers
        ).json()["rule"]
        registry = get_rule_registry()
        stored = registry.get(created["name"])
        registry.save(stored.model_copy(update={"description": "Said through rules-v2"}))

        client.put(
            f"/api/v1/rules/{created['name']}",
            json=_sample_create_payload(display_name="Renamed"),
            headers=admin_headers,
        ).raise_for_status()

        assert registry.get(created["name"]).description == "Said through rules-v2"

    @pytest.mark.parametrize("title", ["x" * 1025, "holds {unseen}"])
    def test_a_title_no_detection_can_carry_is_refused(self, client, admin_headers, title):
        """The runner refuses such a rule, which would stop its hunt."""
        refused = client.post(
            "/api/v1/rules",
            json=_sample_create_payload(display_name=title),
            headers=admin_headers,
        )

        assert refused.status_code == 422
        assert "its title" in refused.text

    def test_update_rule_ignores_source_type(self, client, admin_headers):
        create = client.post(
            "/api/v1/rules",
            json=_sample_create_payload(name="src_type_rule"),
            headers=admin_headers,
        )
        rule_name = create.json()["rule"]["name"]

        resp = client.put(
            f"/api/v1/rules/{rule_name}",
            json={
                "severity": "high",
                "user_sql": "SELECT * FROM dfe.`windows-audit` WHERE severity = 'high'",
                "source": "windows-audit",
                "source_type": "",
            },
            headers=admin_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["rule"]["source"] == "windows-audit"

    def test_delete_rule(self, client, admin_headers):
        create = client.post(
            "/api/v1/rules",
            json=_sample_create_payload(name="delete_me"),
            headers=admin_headers,
        )
        assert create.status_code == 201
        rule_name = create.json()["rule"]["name"]

        delete = client.delete(f"/api/v1/rules/{rule_name}", headers=admin_headers)
        assert delete.status_code == 204

        get_resp = client.get(f"/api/v1/rules/{rule_name}", headers=admin_headers)
        assert get_resp.status_code == 404

    def test_delete_blocked_when_referenced_by_hunt(self, client, admin_headers):
        rule_name = "hunt_linked_rule"
        create = client.post(
            "/api/v1/rules",
            json=_sample_create_payload(name=rule_name),
            headers=admin_headers,
        )
        assert create.status_code == 201

        hunt_payload = {
            "name": "rule_guard_hunt",
            "cron": "* * * * *",
            "global_target_table_name": "logs_alerts",
            "global_source_table_name": "logs_nxlog",
            "customers": ["org_a"],
            "rules": [rule_name],
        }
        assert (
            client.post("/api/v1/hunts", json=hunt_payload, headers=admin_headers).status_code
            == 201
        )

        delete = client.delete(f"/api/v1/rules/{rule_name}", headers=admin_headers)
        assert delete.status_code == 409
        body = delete.json()
        assert body["code"] == "conflict"
        assert rule_name in body["detail"]
        assert "rule_guard_hunt" in body["detail"]

        assert client.get(f"/api/v1/rules/{rule_name}", headers=admin_headers).status_code == 200
        client.delete("/api/v1/hunts/rule_guard_hunt", headers=admin_headers)
        assert client.delete(f"/api/v1/rules/{rule_name}", headers=admin_headers).status_code == 204

    def test_delete_requires_delete_permission(self, client, viewer_headers, admin_headers):
        create = client.post(
            "/api/v1/rules",
            json=_sample_create_payload(name="viewer_del_test"),
            headers=admin_headers,
        )
        rule_name = create.json()["rule"]["name"]

        resp = client.delete(f"/api/v1/rules/{rule_name}", headers=viewer_headers)
        assert resp.status_code == 403


class TestRulesCreate:
    """POST /api/v1/rules -- create rule via RuleCreationService."""

    def test_create_basic_rule(self, client, admin_headers):
        resp = client.post(
            "/api/v1/rules",
            json=_sample_create_payload(),
            headers=admin_headers,
        )
        assert resp.status_code == 201
        data = resp.json()
        assert "rule" in data
        assert data["rule"]["display_name"] == "Test Rule"
        assert data["rule"]["name"] == "test_rule"
        assert data["rule"]["severity"] == "high"

    def test_create_default_display_name(self, client, admin_headers):
        resp = client.post(
            "/api/v1/rules",
            json={
                "name": "my_rule",
                "severity": "high",
                "user_sql": "SELECT * FROM dfe.`windows-audit` WHERE severity = 'high'",
                "source": "windows-audit",
            },
            headers=admin_headers,
        )
        assert resp.status_code == 201
        assert resp.json()["rule"]["display_name"] == "My rule"

    def test_create_duplicate_name_returns_409(self, client, admin_headers):
        payload = _sample_create_payload(name="dup_rule")
        assert client.post("/api/v1/rules", json=payload, headers=admin_headers).status_code == 201
        dup = client.post("/api/v1/rules", json=payload, headers=admin_headers)
        assert dup.status_code == 409

    def test_create_duplicate_name_case_insensitive_returns_409(self, client, admin_headers):
        first = _sample_create_payload(name="MyRule")
        assert client.post("/api/v1/rules", json=first, headers=admin_headers).status_code == 201
        second = _sample_create_payload(name="myrule")
        dup = client.post("/api/v1/rules", json=second, headers=admin_headers)
        assert dup.status_code == 409

    def test_create_invalid_name_returns_422(self, client, admin_headers):
        resp = client.post(
            "/api/v1/rules",
            json=_sample_create_payload(name="bad/name"),
            headers=admin_headers,
        )
        assert resp.status_code == 422

    def test_create_missing_required_fields(self, client, admin_headers):
        resp = client.post(
            "/api/v1/rules",
            json={"severity": "high"},
            headers=admin_headers,
        )
        assert resp.status_code == 422
        data = resp.json()
        assert data["code"] == "validation_error"

    def test_validate_returns_valid_boolean(self, client, admin_headers):
        resp = client.post(
            "/api/v1/rules/validate",
            json={"sql": "SELECT * FROM events WHERE user = 'admin'"},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data["valid"], bool)
        assert isinstance(data["errors"], list)

    @pytest.mark.parametrize(
        "extra",
        [{}, {"cel_filter": "", "hunt_name": "", "display_name": None}],
        ids=["advanced fields unset", "advanced fields blank"],
    )
    def test_the_console_create_body_is_saved(self, client, admin_headers, extra):
        """The body the console's rule editor posts: full SQL, ``source_type`` raw, no source."""
        body = {
            "name": "console_rule",
            "user_sql": "SELECT * FROM dfe.main WHERE severity = 'high'",
            "severity": "medium",
            "source_type": "raw",
            "estimate_cost": True,
            "cost_window_minutes": 0,
            **extra,
        }

        resp = client.post("/api/v1/rules", json=body, headers=admin_headers)

        assert resp.status_code == 201, resp.text
        assert resp.json()["rule"]["where_clause"] == "severity = 'high'"
        assert resp.json()["sanitize_summary"] == {}

    def test_a_hyperdx_source_type_goes_to_from_hyperdx_instead(self, client, admin_headers):
        resp = client.post(
            "/api/v1/rules",
            json=_sample_create_payload(name="hdx", source_type="hyperdx"),
            headers=admin_headers,
        )

        assert resp.status_code == 422, resp.text
        assert resp.json()["code"] == "validation_error"
        assert client.get("/api/v1/rules/hdx", headers=admin_headers).status_code == 404


# Each refusal leaves nothing written, on create and on update.
_WHERE_REFUSALS = [
    pytest.param(
        {"source": "no-such-source"},
        "invalid_sql",
        "not a registered source",
        id="unknown source",
    ),
    pytest.param({"where_clause": ""}, "invalid_sql", "WHERE clause is empty", id="empty where"),
    pytest.param({"where_clause": "  "}, "invalid_sql", "WHERE clause is empty", id="blank where"),
    pytest.param(
        {"where_clause": "a = 1 AND {timestamp_condition}"},
        "invalid_sql",
        "hunt schedule",
        id="time placeholder",
    ),
    pytest.param(
        {"where_clause": "a = {window}"}, "invalid_sql", "{window}", id="window placeholder"
    ),
    pytest.param(
        {"where_clause": "_timestamp > now() - INTERVAL 1 HOUR"},
        "invalid_sql",
        "hunt window bounds time",
        id="time bound",
    ),
    pytest.param(
        {"where_clause": "a = 1 LIMIT 5"},
        "invalid_sql",
        "more than a row filter",
        id="clause past the filter",
    ),
    pytest.param(
        {"where_clause": "url('http://x') = 1"},
        "invalid_sql",
        "may not call",
        id="call outside the row",
    ),
    pytest.param(
        {"where_clause": "a = 1", "cel_filter": "this is not CEL ("},
        "invalid_sql",
        "CEL filter refused",
        id="cel filter that does not transpile",
    ),
    pytest.param(
        {"where_clause": "1 = 1"}, "rule_matches_everything", "always true", id="matches everything"
    ),
    pytest.param(
        {"user_sql": "SELECT * FROM dfe.main WHERE a = 1"},
        "validation_error",
        "one of the three",
        id="where and sql",
    ),
    pytest.param(
        {"where_clause": "a = 1", "condition": {"field": "a", "operator": "equals", "value": "1"}},
        "validation_error",
        "one of the three",
        id="where and condition",
    ),
]


class TestRulesWrittenAsAWhere:
    """POST and PUT /api/v1/rules with a ``where_clause`` on a registered ``source``."""

    def test_it_reads_the_source_table(self, client, admin_headers):
        resp = client.post("/api/v1/rules", json=_where_payload(), headers=admin_headers)

        assert resp.status_code == 201, resp.text
        rule = client.get("/api/v1/rules/test_rule", headers=admin_headers).json()
        assert rule["source"] == "windows-audit"
        assert (rule["source_db"], rule["source_table"]) == ("dfe", "windows-audit")
        assert rule["where_clause"] == "severity = 'high'"
        assert rule["original_sql"] == "SELECT * FROM `dfe`.`windows-audit` WHERE severity = 'high'"

    def test_a_where_with_no_source_is_a_validation_error(self, client, admin_headers):
        body = _where_payload()
        del body["source"]

        resp = client.post("/api/v1/rules", json=body, headers=admin_headers)

        assert resp.status_code == 422
        assert resp.json()["code"] == "validation_error"

    @pytest.mark.usefixtures("customer_orgs")
    def test_update_moves_the_rule_to_another_source(self, client, admin_headers):
        client.post("/api/v1/rules", json=_where_payload(), headers=admin_headers)

        resp = client.put(
            "/api/v1/rules/test_rule",
            json=_where_payload(source="events", where_clause="user = 'root'"),
            headers=admin_headers,
        )

        assert resp.status_code == 200, resp.text
        stored = client.get("/api/v1/rules/test_rule", headers=admin_headers).json()
        assert (stored["source"], stored["source_table"]) == ("events", "events")
        assert stored["where_clause"] == "user = 'root'"

    @pytest.mark.parametrize(("change", "code", "fragment"), _WHERE_REFUSALS)
    def test_a_refused_create_writes_nothing(self, client, admin_headers, change, code, fragment):
        resp = client.post(
            "/api/v1/rules", json=_where_payload(name="refused", **change), headers=admin_headers
        )

        assert resp.status_code == 422, resp.text
        assert resp.json()["code"] == code
        assert fragment in resp.text
        assert client.get("/api/v1/rules/refused", headers=admin_headers).status_code == 404

    @pytest.mark.parametrize(("change", "code", "fragment"), _WHERE_REFUSALS)
    def test_a_refused_update_keeps_the_stored_rule(
        self, client, admin_headers, change, code, fragment
    ):
        payload = _where_payload(name="kept")
        assert client.post("/api/v1/rules", json=payload, headers=admin_headers).status_code == 201

        resp = client.put(
            "/api/v1/rules/kept", json=_where_payload(**change), headers=admin_headers
        )

        assert resp.status_code == 422, resp.text
        assert resp.json()["code"] == code
        assert fragment in resp.text
        stored = client.get("/api/v1/rules/kept", headers=admin_headers).json()
        assert stored["where_clause"] == payload["where_clause"]
        assert stored["sql_errors"] == []


class TestRulesFromHyperdx:
    """POST /api/v1/rules/from-hyperdx -- create a rule from a HyperDX view."""

    _RAW_SQL = "SELECT * FROM default.events WHERE severity = 'high'"

    def test_from_hyperdx_creates_rule_and_returns_id(self, client, admin_headers):
        resp = client.post(
            "/api/v1/rules/from-hyperdx",
            json={"raw_sql": self._RAW_SQL, "saved_search_name": "High Severity Logins"},
            headers=admin_headers,
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["id"] == "high-severity-logins"
        assert data["display_name"] == "High Severity Logins"

    def test_from_hyperdx_default_id_when_no_name(self, client, admin_headers):
        resp = client.post(
            "/api/v1/rules/from-hyperdx",
            json={"raw_sql": self._RAW_SQL},
            headers=admin_headers,
        )
        assert resp.status_code == 201
        assert resp.json()["id"] == "hyperdx-rule"

    def test_from_hyperdx_dedupes_id(self, client, admin_headers):
        body = {"raw_sql": self._RAW_SQL, "saved_search_name": "Repeat Search"}
        first = client.post("/api/v1/rules/from-hyperdx", json=body, headers=admin_headers)
        other = {**body, "severity": "low"}
        second = client.post("/api/v1/rules/from-hyperdx", json=other, headers=admin_headers)
        assert first.status_code == 201
        assert second.status_code == 201
        assert first.json()["id"] == "repeat-search"
        assert second.json()["id"] == "repeat-search-2"

    def test_from_hyperdx_requires_write_permission(self, client, viewer_headers):
        resp = client.post(
            "/api/v1/rules/from-hyperdx",
            json={"raw_sql": self._RAW_SQL, "saved_search_name": "Viewer Attempt"},
            headers=viewer_headers,
        )
        assert resp.status_code == 403

    def test_from_hyperdx_requires_auth(self, client):
        resp = client.post(
            "/api/v1/rules/from-hyperdx",
            json={"raw_sql": self._RAW_SQL},
        )
        assert resp.status_code == 401

    def test_from_hyperdx_requires_raw_sql(self, client, admin_headers):
        resp = client.post(
            "/api/v1/rules/from-hyperdx",
            json={"saved_search_name": "No SQL"},
            headers=admin_headers,
        )
        assert resp.status_code == 422

    @pytest.mark.parametrize(
        "body",
        [
            {"saved_search_id": "srch_1"},
            {"saved_search_id": "srch_1", "raw_sql": _HYPERDX_RENDERED_SQL},
        ],
        ids=["id_alone", "id_beside_raw_sql"],
    )
    def test_a_saved_search_id_is_refused_and_writes_nothing(self, client, admin_headers, body):
        resp = client.post("/api/v1/rules/from-hyperdx", json=body, headers=admin_headers)

        assert resp.status_code == 422, resp.text
        assert resp.json()["code"] == "validation_error"
        assert "saved_search_id" in resp.text
        assert client.get("/api/v1/rules", headers=admin_headers).json()["total_size"] == 0

    def test_from_hyperdx_refuses_empty_raw_sql(self, client, admin_headers):
        resp = client.post(
            "/api/v1/rules/from-hyperdx", json={"raw_sql": ""}, headers=admin_headers
        )
        assert resp.status_code == 422
        assert resp.json()["code"] == "validation_error"


_SEARCH_WINDOW = (
    "SELECT _timestamp,_json FROM {table} WHERE (_timestamp >= "
    "fromUnixTimestamp64Milli({start}) AND _timestamp <= fromUnixTimestamp64Milli({end})) AND "
    "({where}) ORDER BY _timestamp DESC LIMIT 200"
)
# Quotes, escapes and a long list, which the stored YAML has to give back character for character.
_AWKWARD_WHERE = (
    "match(toString(_json), '(^|[^0-9a-z])(10\\\\.0|\\\\t: #)') OR host = 'it''s  \"a\" ' OR ip IN ("
    + ", ".join(f"'198.51.100.{n}'" for n in range(200))
    + ")"
)


def _search(
    start: int = 1, where: str = "severity = 'high'", table: str = "dfe.events", **fields
) -> dict:
    """The body a Search view sends, whose time window moves with every try."""
    sql = _SEARCH_WINDOW.format(table=table, start=start, end=start + 900, where=where)
    return {"raw_sql": sql, "saved_search_name": "Slow Search", **fields}


class TestARepeatedCreateFromSearch:
    """Sending a create again returns the rule the first one stored."""

    _PATH = "/api/v1/rules/from-hyperdx"

    def _create(self, caller, body, headers=None) -> dict:
        resp = caller.post(self._PATH, json=body, headers=headers)
        assert resp.status_code == 201, resp.text
        return resp.json()

    @staticmethod
    def _files() -> list[str]:
        return sorted(path.name for path in get_rule_registry().directory.glob("*.yaml"))

    @pytest.mark.parametrize(
        "fields",
        [
            pytest.param({}, id="named"),
            pytest.param({"saved_search_name": None}, id="no name"),
            pytest.param({"saved_search_name": "  Padded name "}, id="name with outer spaces"),
            pytest.param({"where": _AWKWARD_WHERE}, id="long list and escapes"),
            pytest.param({"where": "user ILIKE '%u1%'"}, id="stored warning"),
            pytest.param({"source": "events", "hunt_name": "nightly"}, id="source and hunt"),
        ],
    )
    def test_the_same_rule_comes_back_and_one_file_is_left(self, client, admin_headers, fields):
        first = self._create(client, _search(start=1, **fields), admin_headers)
        files = self._files()
        stored = client.get(f"/api/v1/rules/{first['id']}", headers=admin_headers).json()

        again = self._create(client, _search(start=60_000, **fields), admin_headers)

        assert again["id"] == first["id"]
        assert again["warnings"][:-1] == stored["warnings"]
        assert "already saved" in again["warnings"][-1]
        assert "not measured again" in again["warnings"][-1]
        assert self._files() == files == [f"{first['id']}.yaml"]
        kept = client.get(f"/api/v1/rules/{first['id']}", headers=admin_headers).json()
        assert kept == stored

    def test_a_repeat_asks_clickhouse_nothing(self, client, admin_headers, monkeypatch):
        self._create(client, _search(), admin_headers)

        def unreachable(_self):
            raise AssertionError("a repeat has nothing to check")

        monkeypatch.setattr(RuleCreationService, "_query_client", unreachable)

        assert self._create(client, _search(start=2), admin_headers)["id"] == "slow-search"

    @pytest.mark.parametrize(
        "other",
        [
            pytest.param({"saved_search_name": "slow search"}, id="name"),
            pytest.param({"where": "severity = 'low'"}, id="condition"),
            pytest.param({"severity": "low"}, id="severity"),
            pytest.param({"hunt_name": "nightly"}, id="hunt"),
            pytest.param({"table": "dfe.main"}, id="table"),
            pytest.param({"table": "other.events"}, id="database"),
        ],
    )
    def test_any_difference_makes_a_new_rule(self, client, admin_headers, other):
        first = self._create(client, _search(), admin_headers)

        second = self._create(client, _search(**other), admin_headers)
        repeats = [self._create(client, _search(start=9, **f), admin_headers) for f in ({}, other)]

        assert (first["id"], second["id"]) == ("slow-search", "slow-search-2")
        assert [again["id"] for again in repeats] == ["slow-search", "slow-search-2"]
        assert self._files() == ["slow-search-2.yaml", "slow-search.yaml"]

    @pytest.mark.parametrize(
        ("first", "again"), [({}, {"source": "events"}), ({"source": "events"}, {})]
    )
    def test_a_source_left_out_is_the_one_its_table_names(
        self, client, admin_headers, first, again
    ):
        self._create(client, _search(**first), admin_headers)

        assert self._create(client, _search(start=2, **again), admin_headers)["id"] == "slow-search"

    def test_a_rule_stored_under_another_source_is_not_a_repeat(self, client, admin_headers):
        self._create(client, _search(), admin_headers)
        rules = get_rule_registry()
        rules.save(rules.get("slow-search").model_copy(update={"source": "cisco-ios"}))

        assert self._create(client, _search(), admin_headers)["id"] == "slow-search-2"

    def test_a_rule_saved_unchanged_in_the_console_is_still_a_repeat(self, client, admin_headers):
        """The save fills in the source the create left out."""
        self._create(client, _search(), admin_headers)
        shown = client.get("/api/v1/rules/slow-search", headers=admin_headers).json()
        saved = client.put(
            "/api/v1/rules/slow-search",
            json={"severity": shown["severity"], "user_sql": shown["original_sql"]},
            headers=admin_headers,
        )
        assert saved.status_code == 200, saved.text
        assert get_rule_registry().get("slow-search").source == "events"

        assert self._create(client, _search(start=2), admin_headers)["id"] == "slow-search"

    @pytest.mark.parametrize("where", ["1 = 1", "url('http://203.0.113.9/') = 1"])
    def test_a_stored_rule_refused_today_is_refused_as_validate_does(
        self, client, admin_headers, where
    ):
        self._create(client, _search(), admin_headers)
        rules = get_rule_registry()
        rules.save(rules.get("slow-search").model_copy(update={"where_clause": f"({where})"}))

        created, validated = (
            client.post(path, json=_search(where=where), headers=admin_headers)
            for path in (self._PATH, f"{self._PATH}/validate")
        )

        assert created.status_code == 422, created.text
        assert created.json() == validated.json()

    def test_the_numbered_copy_is_found_past_a_deleted_rule(self, client, admin_headers):
        self._create(client, _search(), admin_headers)
        self._create(client, _search(severity="low"), admin_headers)
        deleted = client.delete("/api/v1/rules/slow-search", headers=admin_headers)
        assert deleted.status_code == 204

        again = self._create(client, _search(severity="low"), admin_headers)

        assert again["id"] == "slow-search-2"

    def test_a_rule_edited_since_is_not_a_repeat(self, client, admin_headers):
        self._create(client, _search(), admin_headers)
        edit = client.put(
            "/api/v1/rules/slow-search",
            json={
                "severity": "medium",
                "user_sql": "SELECT * FROM dfe.events WHERE severity = 'x'",
            },
            headers=admin_headers,
        )
        assert edit.status_code == 200, edit.text

        assert self._create(client, _search(), admin_headers)["id"] == "slow-search-2"

    def test_a_refused_search_is_still_refused(self, client, admin_headers):
        self._create(client, _search(), admin_headers)

        resp = client.post(
            self._PATH, json=_search(source="never-registered"), headers=admin_headers
        )

        assert resp.status_code == 422, resp.text
        assert self._files() == ["slow-search.yaml"]

    def test_two_at_once_make_one_rule(self, client, admin_headers, audit_events):
        together = threading.Barrier(2)

        def create(start: int) -> dict:
            together.wait(timeout=10)
            return self._create(client, _search(start=start), admin_headers)

        with ThreadPoolExecutor(2) as pool:
            ids = {made["id"] for made in pool.map(create, (1, 2))}

        assert ids == {"slow-search"}
        assert self._files() == ["slow-search.yaml"]
        assert len([e for e in audit_events if e.get("change") == "created"]) == 1

    def test_a_caller_who_cannot_read_rules_makes_its_own(
        self, app, api_settings, client, admin_headers
    ):
        self._create(client, _search(), admin_headers)
        define_role(app, "rule_writer", ["rule:write"], scoped=False)
        writer = caller_in_group(app, api_settings, "writer", roles=["rule_writer"], org_ids=[])
        assert writer.get("/api/v1/rules/slow-search").status_code == 403

        assert self._create(writer, _search())["id"] == "slow-search-2"

    @pytest.mark.parametrize(
        ("customers", "answered"),
        [
            pytest.param({"globex": ["t-globex"]}, "slow-search-2", id="another org"),
            pytest.param(
                {"acme": ["t-acme"], "globex": ["t-globex"]}, "slow-search-2", id="both orgs"
            ),
            pytest.param({"acme": []}, "slow-search-2", id="org ids not stored"),
            pytest.param(
                {"acme": ["t-acme"], "globex": []}, "slow-search-2", id="one org's ids not stored"
            ),
            pytest.param({"acme": ["t-acme"]}, "slow-search", id="its own org"),
        ],
    )
    @pytest.mark.parametrize("named_by", ["hunt", "rule"])
    def test_a_rule_run_over_another_org_is_not_shown_to_a_held_caller(
        self, app, api_settings, client, admin_headers, customers, answered, named_by
    ):
        """The hunt lists the rule, or the rule names the hunt as its own."""
        search = _search(hunt_name="nightly" if named_by == "rule" else None)
        for org in ("acme", "globex"):
            app.state.org_registry.create(org, org_ids=[f"t-{org}"])
        define_role(app, "org_author", ["rule:*"], scoped=True)
        held = caller_in_group(app, api_settings, "author", roles=["org_author"], org_ids=["acme"])
        self._create(client, search, admin_headers)
        plant_hunt(
            get_hunt_config_registry(),
            "nightly",
            ["slow-search" if named_by == "hunt" else "another"],
            source="dfe.events",
            customers=customers,
        )

        assert self._create(held, search)["id"] == answered


_NEL = "Slow\x85Search"
_V1 = {"name": "labelled", "source": "events", "where_clause": "severity = 'high'"}
_V2 = {"name": "labelled", "where_clause": "severity = 'high'"}
_NEL_TEST = {"field": "host", "operator": "equals", "value": _NEL}


@pytest.mark.parametrize(
    ("path", "body", "field", "value"),
    [
        ("rules/from-hyperdx", _search(), "saved_search_name", _NEL),
        ("rules/from-hyperdx/validate", _search(), "saved_search_name", _NEL),
        ("rules/from-hyperdx", _search(), "hunt_name", _NEL),
        ("rules", _V1, "display_name", _NEL),
        ("rules", _V1, "hunt_name", _NEL),
        ("rules", _V1, "cel_filter", f'host == "{_NEL}"'),
        ("rules", {**_V1, "where_clause": None}, "condition", _NEL_TEST),
        ("rules", {**_V1, "where_clause": None}, "condition", {"any": [_NEL_TEST]}),
        ("rules-v2", _V2, "display_name", _NEL),
        ("rules-v2", _V2, "description", _NEL),
        ("rules-v2", {**_V2, "where_clause": None}, "cel_filter", f'host == "{_NEL}"'),
        ("rules-v2/from-hyperdx", _search(), "saved_search_name", _NEL),
        ("rules-v2/from-hyperdx", _search(), "description", _NEL),
    ],
)
def test_text_a_rule_file_cannot_hold_is_refused_by_field(
    client, admin_headers, path, body, field, value
):
    resp = client.post(f"/api/v1/{path}", json={**body, field: value}, headers=admin_headers)

    assert resp.status_code == 422, resp.text
    [error] = resp.json()["errors"]
    assert error["field"] == field
    assert "U+0085" in error["detail"]


def _assert_refused(resp) -> list[dict]:
    """The invalid_sql refusal, returning the SQL errors it carries."""
    assert resp.status_code == 422, resp.text
    body = resp.json()
    assert body["code"] == "invalid_sql"
    sql_errors = body["sql_errors"]
    assert sql_errors
    assert all(error["message"] for error in sql_errors)
    assert sql_errors[0]["message"] in body["detail"]
    return sql_errors


class TestRulesRefuseUncompilable:
    """A rule the hunt runner cannot compile is refused with 422 and never written."""

    def test_hyperdx_template_is_refused_and_not_saved(self, client, admin_headers):
        resp = client.post(
            "/api/v1/rules/from-hyperdx",
            json={"raw_sql": _HYPERDX_TEMPLATE_SQL},
            headers=admin_headers,
        )

        _assert_refused(resp)
        assert client.get("/api/v1/rules", headers=admin_headers).json()["total_size"] == 0
        assert client.get("/api/v1/rules/hyperdx-rule", headers=admin_headers).status_code == 404

    def test_rendered_hyperdx_view_keeps_its_table_and_filters(self, client, admin_headers):
        resp = client.post(
            "/api/v1/rules/from-hyperdx",
            json={"raw_sql": _HYPERDX_RENDERED_SQL, "saved_search_name": "Root rulecycle"},
            headers=admin_headers,
        )

        assert resp.status_code == 201, resp.text
        assert resp.json()["sql_errors"] == []
        rule = client.get("/api/v1/rules/root-rulecycle", headers=admin_headers).json()
        assert (rule["source_db"], rule["source_table"]) == ("dfe", "main")
        assert "toString(_json.event_type) = 'login_failure'" in rule["where_clause"]
        assert "toString(_json.`user_name`) IN ('root')" in rule["where_clause"]
        assert rule["sql_errors"] == []

    def test_a_substring_warning_stays_on_the_stored_rule(self, client, admin_headers):
        body = {
            "raw_sql": "SELECT * FROM default.events WHERE user ILIKE '%u1%'",
            "saved_search_name": "Loose user",
        }

        checked = client.post(
            "/api/v1/rules/from-hyperdx/validate", json=body, headers=admin_headers
        )
        created = client.post("/api/v1/rules/from-hyperdx", json=body, headers=admin_headers)

        assert created.status_code == 201, created.text
        rule = client.get("/api/v1/rules/loose-user", headers=admin_headers).json()
        for found in (checked.json(), created.json(), rule):
            assert any("'u1' also matches" in w for w in found["warnings"]), found

    @pytest.mark.parametrize(
        ("sql", "bounds"),
        [
            pytest.param(
                "SELECT _timestamp,_json FROM dfe.main ORDER BY _timestamp DESC",
                [],
                id="no_filter_at_all",
            ),
            pytest.param(
                "SELECT _timestamp,_json FROM dfe.main WHERE (_timestamp_load < now()) "
                "ORDER BY _timestamp DESC LIMIT 200",
                ["_timestamp_load < now()"],
                id="constant_bound_on_load_time",
            ),
            pytest.param(
                "SELECT _timestamp,_json FROM dfe.main WHERE "
                "(_timestamp >= fromUnixTimestamp64Milli(1795000000000))",
                ["_timestamp >= fromUnixTimestamp64Milli(1795000000000)"],
                id="epoch_bound_on_event_time",
            ),
            pytest.param(
                "SELECT _timestamp,_json FROM dfe.main WHERE (_timestamp_load < now()) "
                "AND (_timestamp >= fromUnixTimestamp64Milli(1))",
                ["_timestamp_load < now()", "_timestamp >= fromUnixTimestamp64Milli(1)"],
                id="two_bounds",
            ),
        ],
    )
    def test_search_with_no_filter_left_is_refused_with_its_own_code(
        self, client, admin_headers, sql, bounds
    ):
        # The hunt window owns time, so SQL left with no filter has nothing to detect with.
        for path in (
            "/api/v1/rules/from-hyperdx",
            "/api/v1/rules/from-hyperdx/validate",
            "/api/v1/rules-v2/from-hyperdx",
        ):
            resp = client.post(
                path,
                json={"raw_sql": sql, "saved_search_name": "time only"},
                headers=admin_headers,
            )
            body = resp.json()
            assert resp.status_code == 422, resp.text
            assert body["code"] == "rule_empty_filter"
            assert body["dropped_bounds"] == bounds
            (message,) = [e["message"] for e in body["sql_errors"]]
            assert message in body["detail"]
            if bounds:
                assert "filters only on time" in message
                assert all(bound in message for bound in bounds)
            else:
                assert message == "Rule has empty detection logic (WHERE clause)."
        assert client.get("/api/v1/rules", headers=admin_headers).json()["total_size"] == 0

    def test_validate_answers_200_and_writes_nothing(self, client, admin_headers):
        resp = client.post(
            "/api/v1/rules/from-hyperdx/validate",
            json={"raw_sql": _FILTERED_SQL, "saved_search_name": "Check One"},
            headers=admin_headers,
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["valid"] is True
        assert client.get("/api/v1/rules", headers=admin_headers).json()["total_size"] == 0
        saved = client.post(
            "/api/v1/rules/from-hyperdx",
            json={"raw_sql": _FILTERED_SQL, "saved_search_name": "Check One"},
            headers=admin_headers,
        )
        assert saved.status_code == 201
        assert saved.json()["id"] == "check-one"

    def test_create_ignores_a_dry_run_query_and_saves(self, client, admin_headers):
        # The create route takes no dry_run, so an old caller's flag can never skip the write.
        resp = client.post(
            "/api/v1/rules/from-hyperdx?dry_run=true",
            json={"raw_sql": _FILTERED_SQL, "saved_search_name": "Create One"},
            headers=admin_headers,
        )

        assert resp.status_code == 201, resp.text

    def test_validate_keeps_the_other_refusal_codes(self, client, admin_headers):
        resp = client.post(
            "/api/v1/rules/from-hyperdx/validate",
            json={"raw_sql": "SELECT * FROM events WHERE severity = 'high'"},
            headers=admin_headers,
        )

        _assert_refused(resp)
        assert "dropped_bounds" not in resp.json()

    def test_create_refuses_sql_that_does_not_parse(self, client, admin_headers):
        resp = client.post(
            "/api/v1/rules",
            json=_sample_create_payload(
                name="unparsed", user_sql="SELECT count() FROM default.events WHERE x = "
            ),
            headers=admin_headers,
        )

        _assert_refused(resp)
        assert client.get("/api/v1/rules/unparsed", headers=admin_headers).status_code == 404

    def test_create_refuses_a_from_with_no_database(self, client, admin_headers):
        resp = client.post(
            "/api/v1/rules",
            json=_sample_create_payload(
                name="unqualified", user_sql="SELECT * FROM events WHERE severity = 'high'"
            ),
            headers=admin_headers,
        )

        sql_errors = _assert_refused(resp)
        assert any("<db>.<table>" in error["message"] for error in sql_errors)
        assert client.get("/api/v1/rules/unqualified", headers=admin_headers).status_code == 404

    def test_create_refuses_dml(self, client, admin_headers):
        resp = client.post(
            "/api/v1/rules",
            json=_sample_create_payload(name="dml", user_sql="INSERT INTO logs VALUES (1)"),
            headers=admin_headers,
        )

        _assert_refused(resp)
        assert client.get("/api/v1/rules/dml", headers=admin_headers).status_code == 404

    def test_create_refuses_empty_sql(self, client, admin_headers):
        resp = client.post(
            "/api/v1/rules",
            json=_sample_create_payload(name="empty", user_sql=""),
            headers=admin_headers,
        )

        assert resp.status_code == 422, resp.text
        assert client.get("/api/v1/rules/empty", headers=admin_headers).status_code == 404

    def test_update_refuses_and_keeps_the_stored_rule(self, client, admin_headers):
        payload = _sample_create_payload(name="kept")
        assert client.post("/api/v1/rules", json=payload, headers=admin_headers).status_code == 201

        resp = client.put(
            "/api/v1/rules/kept",
            json=_sample_create_payload(user_sql=_HYPERDX_TEMPLATE_SQL),
            headers=admin_headers,
        )

        _assert_refused(resp)
        stored = client.get("/api/v1/rules/kept", headers=admin_headers).json()
        assert stored["original_sql"] == payload["user_sql"]
        assert stored["sql_errors"] == []

    def test_validate_names_the_missing_database(self, client, admin_headers):
        resp = client.post(
            "/api/v1/rules/validate",
            json={"sql": "SELECT * FROM events WHERE severity = 'high'"},
            headers=admin_headers,
        )

        assert resp.status_code == 200
        assert resp.json()["valid"] is False
        assert any("<db>.<table>" in error["message"] for error in resp.json()["errors"])


# Each shape leaves nothing once the time window is stripped: HyperDX's `_json:*`,
# presence checks on header columns, and conditions that are true.
_MATCHES_EVERYTHING = {
    "lucene_star": "notEmpty(toString(`_json`)) = 1",
    "json_present": "notEmpty(_json) = 1",
    "is_not_null": "_json IS NOT NULL",
    "not_blank": "_json <> ''",
    "uuid_present": "isNotNull(_uuid)",
    "one_equals_one": "1 = 1",
    "literal_true": "true",
    "not_zero": "NOT 0",
    "or_tautology": "severity = 'high' OR 1 = 1",
    "presence_pair": "notEmpty(_json) = 1 AND _timestamp_load IS NOT NULL",
}

# Narrow enough for this guard: the volume preview judges how much they match.
_NARROWS = {
    "json_path": "_json.a = 1",
    "negated_value": "severity != 'x'",
    "json_path_present": "notEmpty(toString(`_json`.`user`.`name`)) = 1",
    "presence_and_value": "notEmpty(_json) = 1 AND severity = 'high'",
}


def _assert_matches_everything(resp, where: str) -> str:
    """The rule_matches_everything refusal, returning its message."""
    assert resp.status_code == 422, resp.text
    body = resp.json()
    assert body["code"] == "rule_matches_everything"
    assert body["detail"].startswith("This rule matches every event in dfe.main: ")
    assert body["detail"].endswith("Add a condition that narrows it.")
    assert body["source"] == "dfe.main"
    assert where in body["where_clause"]
    return body["detail"]


class TestRulesRefuseMatchEverything:
    """A rule whose condition matches every event is refused with 422 and never written."""

    @pytest.mark.parametrize("where", _MATCHES_EVERYTHING.values(), ids=_MATCHES_EVERYTHING)
    def test_create_refuses_and_writes_nothing(self, client, admin_headers, where):
        resp = client.post(
            "/api/v1/rules",
            json=_sample_create_payload(
                name="everything", user_sql=f"SELECT * FROM dfe.main WHERE {where}"
            ),
            headers=admin_headers,
        )

        _assert_matches_everything(resp, where)
        assert client.get("/api/v1/rules/everything", headers=admin_headers).status_code == 404

    def test_the_time_window_is_stripped_before_judging(self, client, admin_headers):
        rendered = (
            "SELECT _timestamp,_json FROM dfe.main WHERE (_timestamp >= "
            "fromUnixTimestamp64Milli(1790553600000) AND _timestamp <= "
            "fromUnixTimestamp64Milli(1790557200000)) AND (notEmpty(toString(`_json`)) = 1) "
            "ORDER BY _timestamp DESC LIMIT 200"
        )
        resp = client.post(
            "/api/v1/rules/from-hyperdx",
            json={"raw_sql": rendered, "saved_search_name": "Everything"},
            headers=admin_headers,
        )

        message = _assert_matches_everything(resp, "notEmpty(toString(`_json`)) = 1")
        assert "true whenever _json is present, and every event has it" in message
        assert client.get("/api/v1/rules", headers=admin_headers).json()["total_size"] == 0

    def test_update_refuses_and_keeps_the_stored_rule(self, client, admin_headers):
        payload = _sample_create_payload(name="kept_narrow")
        assert client.post("/api/v1/rules", json=payload, headers=admin_headers).status_code == 201

        resp = client.put(
            "/api/v1/rules/kept_narrow",
            json=_sample_create_payload(user_sql="SELECT * FROM dfe.main WHERE 1 = 1"),
            headers=admin_headers,
        )

        assert "its condition is always true" in _assert_matches_everything(resp, "1 = 1")
        stored = client.get("/api/v1/rules/kept_narrow", headers=admin_headers).json()
        assert stored["original_sql"] == payload["user_sql"]

    def test_an_empty_filter_keeps_its_own_refusal(self, client, admin_headers):
        resp = client.post(
            "/api/v1/rules",
            json=_sample_create_payload(name="bare", user_sql="SELECT * FROM dfe.main"),
            headers=admin_headers,
        )

        assert resp.status_code == 422, resp.text
        assert resp.json()["code"] == "rule_empty_filter"
        assert resp.json()["dropped_bounds"] == []
        assert [e["message"] for e in resp.json()["sql_errors"]] == [
            "Rule has empty detection logic (WHERE clause)."
        ]

    @pytest.mark.parametrize("where", _NARROWS.values(), ids=_NARROWS)
    def test_a_narrowing_condition_is_saved(self, client, admin_headers, where):
        resp = client.post(
            "/api/v1/rules",
            json=_sample_create_payload(
                name="narrow", user_sql=f"SELECT * FROM dfe.main WHERE {where}"
            ),
            headers=admin_headers,
        )

        assert resp.status_code == 201, resp.text
        assert resp.json()["rule"]["where_clause"] == where


class TestRulesVolumePreviewWiring:
    """Every write route runs the volume preview, and with no ClickHouse here it says so."""

    _UNKNOWN = "The alert-volume preview could not finish: "

    def test_create_reports_the_volume_it_could_not_measure(self, client, admin_headers):
        resp = client.post("/api/v1/rules", json=_sample_create_payload(), headers=admin_headers)

        assert resp.status_code == 201, resp.text
        warnings = resp.json()["rule"]["warnings"]
        assert any(w.startswith(self._UNKNOWN) for w in warnings), warnings
        estimate = resp.json()["cost_estimate"]
        assert estimate["band"] == "unmeasured"
        assert estimate["window_minutes"] == 60

    def test_the_reading_is_not_stored_with_the_rule(self, client, admin_headers):
        # A reading of the last hour is stale as soon as data arrives, so a later
        # view of the rule must not replay it.
        assert (
            client.post(
                "/api/v1/rules", json=_sample_create_payload(), headers=admin_headers
            ).status_code
            == 201
        )
        update = client.put(
            "/api/v1/rules/test_rule", json=_sample_create_payload(), headers=admin_headers
        )
        hyperdx = client.post(
            "/api/v1/rules/from-hyperdx",
            json={"raw_sql": _HYPERDX_RENDERED_SQL},
            headers=admin_headers,
        )
        assert update.status_code == 200, update.text
        assert hyperdx.status_code == 201, hyperdx.text

        for name in ("test_rule", hyperdx.json()["id"]):
            viewed = client.get(f"/api/v1/rules/{name}", headers=admin_headers)

            assert viewed.status_code == 200, viewed.text
            assert not any(w.startswith(self._UNKNOWN) for w in viewed.json()["warnings"])

    def test_opting_out_of_the_numbers_still_warns(self, client, admin_headers):
        resp = client.post(
            "/api/v1/rules",
            json=_sample_create_payload(estimate_cost=False, cost_window_minutes=0),
            headers=admin_headers,
        )

        assert resp.status_code == 201, resp.text
        assert resp.json()["cost_estimate"] is None
        assert any(w.startswith(self._UNKNOWN) for w in resp.json()["rule"]["warnings"])

    def test_update_and_from_hyperdx_warn_too(self, client, admin_headers):
        assert (
            client.post(
                "/api/v1/rules", json=_sample_create_payload(), headers=admin_headers
            ).status_code
            == 201
        )
        update = client.put(
            "/api/v1/rules/test_rule", json=_sample_create_payload(), headers=admin_headers
        )
        hyperdx = client.post(
            "/api/v1/rules/from-hyperdx",
            json={"raw_sql": _HYPERDX_RENDERED_SQL},
            headers=admin_headers,
        )

        assert update.status_code == 200, update.text
        assert hyperdx.status_code == 201, hyperdx.text
        assert any(w.startswith(self._UNKNOWN) for w in update.json()["rule"]["warnings"])
        assert any(w.startswith(self._UNKNOWN) for w in hyperdx.json()["warnings"])
