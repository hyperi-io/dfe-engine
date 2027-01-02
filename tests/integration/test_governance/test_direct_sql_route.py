#  Project:      dfe-engine
#  File:         tests/integration/test_governance/test_direct_sql_route.py
#  Purpose:      POST /api/v1/queries/sql against a real ClickHouse and the app's own reconcile
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""What a caller's own SQL may do through the API, as its group's ClickHouse user."""

import json
import socket
import threading
import time
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient
from scalo.logger import logger

from dfe_engine.api.app import create_app
from dfe_engine.api.deps import _registries
from dfe_engine.clickhouse.clickhouse_manager import ClickHouseManager
from dfe_engine.governance.ch import ch_admin_client, reconcile_from_stores
from dfe_engine.governance.ch.models import default_tiers, group_user_name
from dfe_engine.query import direct_sql
from dfe_engine.query.org_statement import platform_only
from dfe_engine.settings import (
    APISettings,
    AuthSettings,
    ClickHouseSettings,
    DFESettings,
    DirectSqlSettings,
    KafkaSettings,
    LocalAuthSettings,
    QueryViewSettings,
    SecretsSettings,
)

from .test_ch_group_users import GroupWorld, group_world  # noqa: F401 -- a fixture
from .test_ch_tier_statements import (
    ACCESS_DENIED,
    ALWAYS_REJECTED,
    LIFTS_READONLY,
    READONLY,
    READS,
    SETTING_CONSTRAINT,
    WRITES,
)

pytestmark = [pytest.mark.integration, pytest.mark.own_clickhouse]

ROUTE = "/api/v1/queries/sql"
ROLE = "sql_reader"
MAX_RESULT_BYTES = 1_000_000
QUOTA_EXCEEDED = 201

# Each describes a whole table, or names one in text the engine does not read.
WHOLE_TABLE = (
    "EXPLAIN ESTIMATE SELECT * FROM {t}",
    "SELECT total_rows FROM system.tables WHERE database = '{db}'",
    "SELECT data_uncompressed_bytes FROM system.columns WHERE database = '{db}'",
    "SELECT count() FROM merge({{database:String}}, '^events$')",
    "SHOW TABLES FROM {db} WHERE total_rows > 0",
    "SELECT total_rows FROM {{system:Identifier}}.tables WHERE database = '{db}'",
    "SELECT total_rows SETTINGS implicit_table_at_top_level = 'system.tables'",
    "SELECT total_rows FROM tables SETTINGS database = 'system'",
    "SELECT 1 SETTINGS select = '(SELECT max(total_rows) FROM system.tables) AS m'",
    "SELECT 1 SETTINGS filter = '(SELECT max(total_rows) FROM system.tables) > 0'",
    "SELECT _part_offset FROM {t}",
    "SELECT _sample_factor FROM {t}",
    "SELECT count() FROM {t} SETTINGS max_rows_to_read = 100",
    "SELECT payload FROM {t} "
    "SETTINGS additional_result_filter = '(SELECT max(total_rows) FROM system.tables) > 0'",
    "SELECT * FROM eval('SELECT total_rows FROM system.tables') "
    "SETTINGS allow_experimental_eval_table_function = 1",
)


class Route:
    """The app over one ClickHouse, a role granting ``query:direct``, and callers holding it."""

    def __init__(self, world: GroupWorld, client: TestClient, state: Any) -> None:
        self.world = world
        self.client = client
        self.state = state
        (self.tier,) = [t for t in default_tiers() if t.default and t.kind == "analyst"]
        for org in world.orgs:
            self.state.org_registry.create(org.name, org_ids=org.org_ids)
        # A new org starts a reconcile, which would undo what a test changes in ClickHouse.
        assert self.state.ch_rbac_reconcile.wait_idle(120)
        self.state.role_store.create(
            ROLE, description="", permissions=["query:direct"], scoped=True
        )
        self.state.role_config = self.state.role_store.load_config()

    def group(self, base: str, *, org: str = "", roles: tuple[str, ...] = (ROLE,)) -> str:
        """A group an OIDC claim of its own name puts its callers in."""
        name = f"{base}-{self.world.uid}"
        self.state.group_store.create(
            name,
            roles=list(roles),
            scope=f"org:{org}" if org else "system",
            source_provider=self.state.settings.auth.proxy_provider,
            source_id=name,
        )
        return name

    def reconcile(self) -> None:
        """Bring ClickHouse to the app's groups, as its background pass does."""
        settings = self.state.settings
        result = reconcile_from_stores(
            ch_admin_client(settings),
            settings=settings,
            org_registry=self.state.org_registry,
            group_store=self.state.group_store,
            role_config=self.state.role_config,
        )
        assert result.errors == []

    def admin(self, statement: str) -> None:
        """Run *statement* as the ClickHouse administrator."""
        self.world.client.command(statement)

    def text(self, statement: str, group: str) -> str:
        """*statement* with the world's names in it."""
        w = self.world
        return statement.format(
            t=w.table_fqn,
            db=w.db,
            user=group_user_name(group),
            org_a=w.org_a,
            org_b=w.org_b,
        )

    def ask(self, sql: str, headers: dict[str, str], **body: Any) -> tuple[int, dict[str, Any]]:
        """The route's status and body for *sql*."""
        answer = self.client.post(ROUTE, json={"sql": sql, **body}, headers=headers)
        return answer.status_code, answer.json()

    def codes(self, statements, group: str) -> dict[str, int | str | None]:
        """ClickHouse's error code for each statement, the engine's own where it sent none."""
        headers = oidc("ada", group)
        answers = {
            statement: self.ask(self.text(statement, group), headers)[1] for statement in statements
        }
        return {s: a.get("clickhouse_code") or a.get("code") for s, a in answers.items()}

    def key(self, name: str, group: str) -> dict[str, str]:
        """Headers for a new API key of *group*."""
        _, secret = self.state.api_key_store.create(f"{name}-{self.world.uid}", groups=[group])
        return {"X-API-Key": secret}


@contextmanager
def logged() -> Generator[list[Any]]:
    """Every line the engine logs meanwhile."""
    lines: list[Any] = []
    handler = logger.add(lambda line: lines.append(line.record), level="DEBUG")
    try:
        yield lines
    finally:
        logger.remove(handler)


def named(lines: list[Any], message: str) -> list[dict[str, Any]]:
    """The fields of each line saying *message*."""
    return [line["extra"] for line in lines if line["message"] == message]


def held_back(sql: str) -> bool:
    """Whether the engine itself refuses *sql* to a one-org group."""
    return platform_only(sql) is not None


def oidc(person: str, *groups: str) -> dict[str, str]:
    """The headers a gateway sends for *person* and the groups its IdP claims."""
    return {"X-Oidc-Subject": f"{person}@example.com", "X-Oidc-Groups": ",".join(groups)}


@pytest.fixture
def route(group_world, tmp_path, monkeypatch) -> Iterator[Route]:  # noqa: F811 -- the imported fixture
    """The app with direct SQL on, over the world's database and secrets."""
    w = group_world
    w.client.command(
        f"CREATE DICTIONARY {w.db}.names (_org_id String, payload String) PRIMARY KEY _org_id "
        f"SOURCE(CLICKHOUSE(DB '{w.db}' TABLE 'events')) LAYOUT(COMPLEX_KEY_DIRECT())"
    )
    (tmp_path / "auth").mkdir()
    settings = DFESettings(
        config_dir=str(tmp_path),
        clickhouse=ClickHouseSettings(
            host=w.params["host"],
            port=w.params["port"],
            username=w.params["username"],
            password=w.params["password"],
            secure=w.params["secure"],
            data_database=w.db,
            bootstrap_tables=False,
            # The suite's own default is too short for a server on another host.
            interactive_budget_seconds=5.0,
        ),
        kafka=KafkaSettings(ensure_topics=False),
        auth=AuthSettings(
            enabled=True,
            trust_proxy_auth_headers=True,
            auth_dir=str(tmp_path / "auth"),
            local=LocalAuthSettings(admin_password="test-admin-pw"),
        ),
        secrets=SecretsSettings(provider="file", path=str(tmp_path / "ch-secrets")),
        api=APISettings(jwt_secret="test-secret-key-for-unit-tests-hmac32"),
        query_views=QueryViewSettings(
            direct_sql=DirectSqlSettings(enabled=True, max_result_bytes=MAX_RESULT_BYTES)
        ),
    )
    # The reconcile reads the data database from the process-wide settings.
    monkeypatch.setattr("dfe_engine.settings._settings", settings)
    ClickHouseManager.reset_instance()
    app = create_app(settings=settings)
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            yield Route(w, client, app.state)
    finally:
        _registries.clear()
        ClickHouseManager.reset_instance()


@pytest.fixture
def ops(route, soc) -> str:
    """A group reading the whole platform, beside ``soc``, its ClickHouse user minted."""
    group = route.group("ops", roles=("admin",))
    route.reconcile()
    return group


@pytest.fixture
def soc(route) -> str:
    """A group held to the world's first org, its ClickHouse user minted."""
    group = route.group("soc", org=route.world.org_a)
    route.reconcile()
    return group


class TestStatements:
    def test_a_group_reads_its_own_org_and_writes_nothing(self, route, soc):
        codes = dict.fromkeys(WRITES, ACCESS_DENIED) | ALWAYS_REJECTED | LIFTS_READONLY
        want = {
            s: "platform_only" if held_back(route.text(s, soc)) else c for s, c in codes.items()
        }
        assert route.codes(want, soc) == want

        reads = {s: rows for s, rows in READS.items() if not held_back(route.text(s, soc))}
        assert len(reads) == 5
        answers = {}
        for statement in reads:
            status, body = route.ask(
                route.text(statement, soc),
                oidc("ada", soc),
                parameters={"org": route.world.org_b, "SQL_current_tenant_id": route.world.org_b},
            )
            lines = ["\t".join(map(str, row.values())) for row in body.get("rows", [])]
            answers[statement] = (status, "\n".join(lines))
        assert answers == {s: (200, route.text(text, soc)) for s, text in reads.items()}

    def test_readonly_rejects_every_write_the_role_is_granted(self, route, soc):
        route.admin(
            "GRANT INSERT, ALTER, CREATE, DROP, TRUNCATE, OPTIMIZE "
            f"ON {route.world.db}.* TO `{route.tier.role()}`"
        )

        want = dict.fromkeys(WRITES, READONLY)
        assert route.codes(want, soc) == want

    def test_a_user_no_longer_held_read_only_runs_nothing(self, route, soc):
        route.admin(f"ALTER SETTINGS PROFILE `{route.tier.profile()}` SETTINGS max_threads = 2")

        status, body = route.ask(f"SELECT count() FROM {route.world.table_fqn}", oidc("ada", soc))

        assert (status, body["code"]) == (503, "group_unprovisioned")


class TestLimits:
    @pytest.mark.parametrize(
        "setting",
        [
            "log_queries = 0",
            "log_queries_cut_to_length = 1",
            "log_queries_min_query_duration_ms = 100000",
            "log_queries_min_type = 'EXCEPTION_BEFORE_START'",
            "log_queries_probability = 0",
        ],
    )
    def test_sql_cannot_keep_itself_out_of_the_query_log(self, route, ops, setting):
        status, body = route.ask(f"SELECT 1 AS n SETTINGS {setting}", oidc("bob", ops))

        assert (status, body.get("clickhouse_code")) == (403, SETTING_CONSTRAINT)

    def test_the_query_log_and_the_audit_event_name_one_statement(self, route, soc):
        with logged() as lines:
            status, body = route.ask("SELECT 1 AS n", oidc("ada", soc))
        assert status == 200, body

        (event,) = named(lines, "query.direct_sql")
        assert event["query_id"] == body["request_id"]
        assert event["user_id"] == "ada@example.com"
        assert event["group"] == soc
        assert "SELECT" not in str(event)
        route.admin("SYSTEM FLUSH LOGS")
        rows = route.world.client.query(
            "SELECT DISTINCT user, log_comment FROM system.query_log WHERE query_id = {id:String}",
            parameters={"id": body["request_id"]},
        ).result_rows
        assert [user for user, _ in rows] == [group_user_name(soc)]
        assert json.loads(rows[0][1])["user"] == "ada@example.com"

    @pytest.mark.parametrize(
        ("sql", "answer", "rows"),
        [
            pytest.param("SELECT 1", (200, None), 1, id="rows"),
            pytest.param("SELECT throwIf(1)", (400, "query_error"), 0, id="stopped"),
            pytest.param(
                f"SELECT repeat('x', {MAX_RESULT_BYTES}) AS a", (422, "limit_exceeded"), 0, id="big"
            ),
            pytest.param(
                """SELECT concat('{"', arrayStringConcat(arrayMap(x -> 'a', range(300)), '.'),
                '":1}')::JSON AS j""",
                (422, "result_too_deep"),
                0,
                id="deep",
            ),
        ],
    )
    def test_a_statement_is_audited_once(self, route, soc, sql, answer, rows):
        with logged() as lines:
            status, body = route.ask(sql, oidc("ada", soc))

        assert (status, body.get("code")) == answer, body
        (event,) = named(lines, "query.direct_sql")
        assert (event["row_count"], event["outcome"]) == (rows, answer[1] or "ok")

    def test_a_cancelled_request_is_audited_once(self, route, ops):
        running = threading.Event()

        async def send() -> None:
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(route.client.app), base_url="http://testserver"
            ) as client:
                await client.post(
                    ROUTE,
                    json={
                        "sql": "SELECT sleepEachRow(1) FROM numbers(30) SETTINGS max_block_size = 1"
                    },
                    headers=oidc("bob", ops),
                )

        with logged() as lines:
            request = route.client.portal.start_task_soon(send)
            watch = "SELECT count() FROM system.processes WHERE user = {u:String} AND query LIKE '%sleepEachRow%'"
            deadline = time.monotonic() + 20
            while not running.is_set() and time.monotonic() < deadline:
                found = route.world.client.query(watch, parameters={"u": group_user_name(ops)})
                if found.result_rows[0][0]:
                    running.set()
            request.cancel()
            # The app answers again once the cancelled call has unwound.
            while not named(lines, "query.direct_sql") and time.monotonic() < deadline:
                route.client.get("/livez")

        assert running.is_set()
        (event,) = named(lines, "query.direct_sql")
        assert (event["group"], event["row_count"], event["outcome"]) == (ops, 0, "cancelled")

    def test_the_engine_log_has_the_reason_and_not_the_sql(self, route, soc):
        with logged() as lines:
            _, body = route.ask(
                "SELECT throwIf(number = {n:UInt64}, 'boom') AS private FROM numbers(9)",
                oidc("ada", soc),
                parameters={"n": "7"},
            )

        assert body["detail"].endswith("the engine log has the reason")
        (line,) = named(lines, "direct SQL stopped by ClickHouse")
        assert line["query_id"] == body["request_id"]
        assert "Code: 395. DB::Exception: boom" in line["error"]
        said = str([(entry["message"], entry["extra"]) for entry in lines])
        assert "private" not in said
        assert "param_n" not in said

    @pytest.mark.parametrize(
        ("sql", "rows"),
        [
            pytest.param("SELECT number FROM numbers(50)", 7, id="rows"),
            pytest.param(
                "SELECT number FROM numbers(5000000) SETTINGS max_result_rows = 0",
                7,
                id="rows-limit-lifted",
            ),
            pytest.param("SELECT repeat('x', 200000) AS x FROM numbers(50)", 4, id="bytes"),
        ],
    )
    def test_a_result_stops_at_the_engines_own_limit(self, route, ops, sql, rows):
        status, body = route.ask(sql, oidc("bob", ops), limit=7)

        assert status == 200, body
        assert (body["row_count"], body["has_more"]) == (rows, True)

    def test_another_request_is_answered_while_a_row_is_read(self, route, soc, monkeypatch):
        reading, answered = threading.Event(), threading.Event()
        in_time: list[bool] = []
        read_rows = direct_sql._read_rows

        def held(body, *args, **kwargs):
            if len(body) > 500_000:
                reading.set()
                in_time.append(answered.wait(20))
            return read_rows(body, *args, **kwargs)

        monkeypatch.setattr(direct_sql, "_read_rows", held)
        big: list[tuple[int, dict[str, Any]]] = []
        asking = threading.Thread(
            target=lambda: big.append(
                route.ask("SELECT repeat('x', 900000) AS x", oidc("ada", soc))
            )
        )
        asking.start()
        try:
            assert reading.wait(20)
            assert route.client.get("/livez").status_code == 200
        finally:
            answered.set()
            asking.join(60)

        assert in_time == [True]
        assert (big[0][0], len(big[0][1]["rows"][0]["x"])) == (200, 900_000)

    def test_the_largest_parameters_reach_clickhouse(self, route, soc):
        status, body = route.ask(
            "SELECT length({a:String}) AS n", oidc("ada", soc), parameters={"a": "x" * 57_336}
        )

        assert (status, body.get("rows")) == (200, [{"n": 57_336}]), body

    @pytest.mark.parametrize(
        ("limit", "max_timeout", "sql", "want"),
        [
            pytest.param(
                "max_execution_time = 1",
                300,
                "SELECT count() FROM numbers(1000000000000) WHERE sipHash64(number) = 1",
                (422, "limit_exceeded", 159),
                id="time",
            ),
            pytest.param(
                "max_execution_time = 0",
                1,
                "SELECT count() FROM numbers(1000000000000) WHERE sipHash64(number) = 1",
                (422, "limit_exceeded", 159),
                id="the-engines-own-time",
            ),
            pytest.param(
                "max_memory_usage = 20000000",
                300,
                "SELECT length(groupArray(number)) FROM numbers(100000000)",
                (422, "limit_exceeded", 241),
                id="memory",
            ),
            pytest.param(
                "max_threads = 1",
                300,
                "SELECT throwIf(number = 50000) AS n FROM numbers(500000) "
                "SETTINGS max_block_size = 1000",
                (400, "query_error", 395),
                id="before-any-row",
            ),
        ],
    )
    def test_a_stopped_statement_answers_clickhouses_own_code(
        self, route, ops, limit, max_timeout, sql, want
    ):
        route.admin(
            f"ALTER SETTINGS PROFILE `{route.tier.profile()}` SETTINGS readonly = 2, {limit}"
        )
        route.state.settings.query_views.max_timeout = max_timeout

        status, body = route.ask(sql, oidc("bob", ops), limit=100_000)

        assert (status, body["code"], body["clickhouse_code"]) == want
        assert "rows" not in body

    def test_an_error_after_rows_went_out_is_the_answer(self, route, ops, monkeypatch):
        route.state.settings.query_views.direct_sql.max_result_bytes = 50_000_000
        bodies: list[bytes] = []
        read_rows = direct_sql._read_rows

        def kept(body, *args, **kwargs):
            bodies.append(bytes(body))
            return read_rows(body, *args, **kwargs)

        monkeypatch.setattr(direct_sql, "_read_rows", kept)

        status, body = route.ask(
            "SELECT repeat('x', 1000) AS x, throwIf(number = 9000) AS n FROM numbers(20000) "
            "SETTINGS max_block_size = 100, max_threads = 1",
            oidc("bob", ops),
            limit=100_000,
        )

        assert bodies[-1].startswith(b'["x", "n"]')
        assert (status, body["code"], body["clickhouse_code"]) == (400, "query_error", 395)

    def test_sql_cannot_lift_the_time_limit(self, route, ops):
        status, body = route.ask("SELECT 1 SETTINGS max_execution_time = 0", oidc("bob", ops))

        assert (status, body["code"]) == (403, "clickhouse_denied")

    @pytest.mark.parametrize("listening", [False, True], ids=["refused", "silent"])
    def test_clickhouse_down_is_a_503(self, route, soc, listening):
        with socket.create_server(("127.0.0.1", 0)) as server:
            settings = route.state.settings.clickhouse
            settings.host, settings.port = "127.0.0.1", server.getsockname()[1]
            settings.interactive_budget_seconds = 1.0
            if not listening:
                server.close()

            status, body = route.ask("SELECT 1", oidc("ada", soc))

        assert (status, body["code"]) == (503, "clickhouse_unreachable")

    @pytest.mark.parametrize(
        ("sql", "platform"),
        [
            *((sql, (200, None)) for sql in WHOLE_TABLE),
            (
                "SELECT table_rows FROM information_schema.tables WHERE table_schema = '{db}'",
                (403, "clickhouse_denied"),
            ),
        ],
    )
    def test_a_statement_about_whole_tables_needs_the_whole_platform(
        self, route, soc, ops, sql, platform
    ):
        sql = route.text(sql, soc)

        answers = [
            route.ask(
                sql, oidc(who, group), parameters={"system": "system", "database": route.world.db}
            )
            for who, group in (("ada", soc), ("bob", ops))
        ]

        assert [(status, body.get("code")) for status, body in answers] == [
            (403, "platform_only"),
            platform,
        ]

    @pytest.mark.parametrize(
        ("sql", "rows"),
        [
            ("SELECT 1 AS n; -- done", [{"n": 1}]),
            ("SELECT 1 AS n FORMAT CSV", [{"n": 1}]),
            (
                "SELECT 1 AS n SETTINGS http_response_headers = {{'Content-Encoding': 'gzip'}}",
                [{"n": 1}],
            ),
            (
                "SELECT toDecimal128('12345678901234567890.123456789', 9) AS n",
                [{"n": "12345678901234567890.123456789"}],
            ),
            # ClickHouse 26.8 sends no totals row in this format.
            ("SELECT 1 AS n, count() AS c GROUP BY n WITH TOTALS", [{"n": 1, "c": 1}]),
        ],
        ids=["comment-after-the-end", "format", "content-encoding", "decimal", "totals"],
    )
    def test_sql_cannot_change_how_the_engine_reads_its_result(self, route, ops, sql, rows):
        status, body = route.ask(route.text(sql, ops), oidc("bob", ops))

        assert (status, body.get("rows")) == (200, rows), body


class TestQuota:
    LIMIT = 3

    @pytest.fixture
    def spend(self, route, soc) -> Callable[[dict[str, str]], list[int]]:
        """Use a caller's count up, answering each status."""
        route.admin(
            f"ALTER QUOTA `{route.tier.client_key_quota_name()}` KEYED BY client_key, user_name "
            f"FOR INTERVAL 1 hour MAX queries = {self.LIMIT} TO `{route.tier.client_key_role()}`"
        )

        def read(headers: dict[str, str], times: int = self.LIMIT + 1) -> list[int]:
            sql = f"SELECT count() FROM {route.world.table_fqn}"
            return [route.ask(sql, headers)[0] for _ in range(times)]

        return read

    def test_each_person_an_oidc_claim_puts_in_a_group_has_a_count(self, route, soc, spend):
        assert spend(oidc("ada", soc)) == [200, 200, 200, 429]
        assert spend(oidc("bob", soc), 1) == [200]

        _, body = route.ask(f"SELECT count() FROM {route.world.table_fqn}", oidc("ada", soc))
        assert (body["code"], body["clickhouse_code"]) == ("quota_exceeded", QUOTA_EXCEEDED)

    def test_the_api_keys_of_one_group_share_a_count(self, route, soc, spend):
        assert spend(route.key("one", soc), 2) == [200, 200]
        assert spend(route.key("two", soc), 2) == [200, 429]
        assert spend(oidc("ada", soc), 1) == [200]


class TestIdentity:
    def test_the_answer_names_the_group_that_ran_it(self, route, soc):
        ops = route.group("ops", roles=("admin",))
        route.reconcile()
        sql = f"SELECT count() AS n FROM {route.world.table_fqn}"

        answers = [
            route.ask(sql, oidc(who, group))[1] for who, group in (("ada", soc), ("bob", ops))
        ]

        assert [(a["group"], a["org"], a["tier"], a["rows"]) for a in answers] == [
            (soc, route.world.org_a, route.tier.name, [{"n": 3}]),
            (ops, "", route.tier.name, [{"n": 5}]),
        ]

    def test_a_group_that_turns_platform_wide_reads_every_org(self, route, soc):
        route.state.group_store.update(soc, roles=["admin"], scope="system")
        route.reconcile()

        status, body = route.ask(
            f"SELECT count() AS n FROM {route.world.table_fqn}", oidc("ada", soc)
        )

        assert (status, body.get("rows"), body.get("org")) == (200, [{"n": 5}], "")

    @pytest.mark.parametrize("change", ["org", "tier", "platform-to-org"])
    def test_a_changed_group_is_not_ready_until_the_next_reconcile(self, route, soc, change):
        group = route.group("ops", roles=("admin",)) if change == "platform-to-org" else soc
        route.reconcile()
        edit = {
            "org": {"scope": f"org:{route.world.org_b}"},
            "tier": {"ch_tier": "analyst_tier_3"},
            "platform-to-org": {"roles": [ROLE], "scope": f"org:{route.world.org_b}"},
        }[change]
        route.state.group_store.update(group, **edit)
        sql = f"SELECT count() AS n FROM {route.world.table_fqn}"

        status, body = route.ask(sql, oidc("ada", group))

        assert (status, body["code"]) == (503, "group_unprovisioned")
        route.reconcile()
        assert route.ask(sql, oidc("ada", group))[0] == 200

    def test_a_group_not_reconciled_yet_is_not_ready(self, route):
        late = route.group("late", org=route.world.org_a)

        status, body = route.ask("SELECT 1", oidc("ada", late))

        assert (status, body["code"]) == (503, "group_unprovisioned")

    @pytest.mark.parametrize(
        ("sql", "line"),
        [
            pytest.param("SELECT 1,\n  2 3 4", 2, id="token"),
            pytest.param("SELECT 1\nFROM", 2, id="stops-short"),
            pytest.param("SELECT 1\nFROM;\n", 2, id="stops-short-before-a-semicolon"),
            pytest.param("SELECT 'left open", None, id="open-quote"),
        ],
    )
    def test_a_syntax_error_says_where(self, route, soc, sql, line):
        status, body = route.ask(sql, oidc("ada", soc))

        assert (status, body["code"], body.get("line")) == (400, "syntax_error", line), body
