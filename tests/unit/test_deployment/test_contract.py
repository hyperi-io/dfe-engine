"""Unit tests for dfe-engine's deployment contract.

Verifies that :func:`dfe_engine.deployment_contract.engine_deployment_contract`
is well-formed and that scalo's generators emit a valid Dockerfile runtime
stage and container manifest from it.

The published thin chart is assembled from this contract at release time, so
no chart is committed to compare against. The committed ``Dockerfile`` is.

These tests are the dfe-engine analogue of dfe-loader's
``tests/integration/helm_contract.rs`` + ``tests/integration/deployment.rs``:
they catch drift between the contract and committed artefacts before CI does.
"""

import json
import re
from pathlib import Path

import pytest

from dfe_engine.deployment_contract import engine_deployment_contract

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DOCKERFILE = PROJECT_ROOT / "Dockerfile"

# Where _get_env_overrides() puts each Secret-fed variable the contract names.
_OVERRIDE_PATHS = {
    "DFE_ENGINE_CLICKHOUSE_PASSWORD": ("clickhouse", "password"),
    "DFE_ENGINE_API_JWT_SECRET": ("api", "jwt_secret"),
    "DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD": ("auth", "local", "admin_password"),
    "DFE_ENGINE_AUTH_BREAKGLASS_PASSWORD": ("auth", "local", "breakglass_password"),
    "DFE_ENGINE_KAFKA_SASL_MECHANISM": ("kafka", "sasl_mechanism"),
    "DFE_ENGINE_KAFKA_SASL_USERNAME": ("kafka", "sasl_username"),
    "DFE_ENGINE_KAFKA_SASL_PASSWORD": ("kafka", "sasl_password"),
    "DFE_ENGINE_GITOPS_USERNAME": ("gitops", "username"),
    "DFE_ENGINE_GITOPS_TOKEN": ("gitops", "token"),
}
_SEED_ACCOUNTS = "DFE_ENGINE_AUTH_LOCAL_SEED_ACCOUNTS"
# Each app's own ClickHouse user: the secret group, its variable and the service role.
_SERVICE_PASSWORDS = {
    "hunt-runner": ("DFE_ENGINE_CLICKHOUSE_HUNT_RUNNER_PASSWORD", "hunt_runner"),
    "loader": ("DFE_ENGINE_CLICKHOUSE_LOADER_PASSWORD", "loader"),
    "query-reader": ("DFE_ENGINE_CLICKHOUSE_QUERY_READER_PASSWORD", "query_reader"),
    "otel-writer": ("DFE_ENGINE_CLICKHOUSE_OTEL_WRITER_PASSWORD", "otel_writer"),
}


def _secret_env_vars() -> list[str]:
    return [env.env_var for group in engine_deployment_contract().secrets for env in group.env_vars]


def _selected_python() -> str:
    """The major.minor Python `.python-version` selects."""
    pinned = (PROJECT_ROOT / ".python-version").read_text(encoding="utf-8").strip()
    return ".".join(pinned.split(".")[:2])


def _stage_images() -> dict[str, str]:
    """Each named stage's base image in the committed Dockerfile, ARG defaults expanded."""
    args: dict[str, str] = {}
    stages: dict[str, str] = {}
    for line in DOCKERFILE.read_text(encoding="utf-8").splitlines():
        words = line.split()
        if words[:1] == ["ARG"] and "=" in line:
            name, _, value = line[len("ARG ") :].partition("=")
            args[name.strip()] = value.strip()
        elif words[:1] == ["FROM"] and len(words) == 4 and words[2].upper() == "AS":
            image = words[1]
            for name, value in args.items():
                image = image.replace(f"${{{name}}}", value)
            stages[words[3]] = image
    return stages


# ---------------------------------------------------------------------------
# Contract well-formedness
# ---------------------------------------------------------------------------


class TestContractWellFormed:
    """The contract instantiates and exposes the expected shape."""

    def test_contract_instantiates(self) -> None:
        contract = engine_deployment_contract()
        assert contract.app_name == "dfe-engine"
        assert contract.binary_name == "dfe-engine"
        # Observability port (#106). API traffic moved to the `http` extra
        # port. scalo serves health + /metrics on 9090, off the public 8000.
        assert contract.metrics_port == 9090
        assert [(p.name, p.port) for p in contract.extra_ports] == [("http", 8000)]
        assert contract.env_prefix == "DFE_ENGINE"
        # No config file: a non-empty path makes the chart render and mount a dfe-engine-config ConfigMap.
        assert contract.config_mount_path == ""

    def test_contract_is_the_schema_the_library_renders(self) -> None:
        # scalo below 2.31.3 writes schema 3, which the scalo-service library refuses to assemble.
        assert engine_deployment_contract().schema_version == 4

    def test_config_directory_is_a_claim(self) -> None:
        contract = engine_deployment_contract()
        [config] = contract.writable_paths
        assert (config.name, config.path, config.persistent) == ("config", "/config", True)
        # The claim is ReadWriteOnce, so only one pod may hold it.
        assert contract.singleton is True

    def test_contract_health_paths(self) -> None:
        contract = engine_deployment_contract()
        # scalo's health-router paths, which the app serves. /api/v1/system/health
        # 404s (#106). /livez + /readyz are the whole surface -- the
        # /health/live|ready aliases were retired in scalo 2.29.12, so a contract
        # still naming one generates a chart probe that 404s.
        assert contract.health.liveness_path == "/livez"
        assert contract.health.readiness_path == "/readyz"
        assert contract.health.metrics_path == "/metrics"

    def test_contract_secrets(self) -> None:
        contract = engine_deployment_contract()
        assert [g.group_name for g in contract.secrets] == [
            "clickhouse",
            "jwt",
            "admin",
            "breakglass",
            "hunt-runner",
            "loader",
            "query-reader",
            "otel-writer",
            "kafka",
            "gitops",
            "seed-accounts",
        ]
        assert [g.group_name for g in contract.secrets if g.optional] == ["seed-accounts"]

    def test_every_secret_env_var_has_a_reader(self) -> None:
        service = {env_var for env_var, _ in _SERVICE_PASSWORDS.values()}
        expected = set(_OVERRIDE_PATHS) | {_SEED_ACCOUNTS} | service
        assert set(_secret_env_vars()) == expected

    @pytest.mark.parametrize("group", sorted(_SERVICE_PASSWORDS))
    def test_each_app_password_group_feeds_its_service_role(self, group: str) -> None:
        """The chart names one Secret per app, and the engine adopts it for that app's user."""
        env_var, _ = _SERVICE_PASSWORDS[group]
        [found] = [g for g in engine_deployment_contract().secrets if g.group_name == group]
        assert [(e.env_var, e.key_name, e.secret_key) for e in found.env_vars] == [
            (env_var, "password", "password")
        ]

    @pytest.mark.parametrize("env_var", sorted(_OVERRIDE_PATHS))
    def test_secret_env_var_reaches_the_settings(
        self, env_var: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from dfe_engine.settings import _get_env_overrides

        value = f"probe-{env_var.lower()}"
        monkeypatch.setenv(env_var, value)
        node = _get_env_overrides()
        for key in _OVERRIDE_PATHS[env_var]:
            node = node[key]
        assert node == value

    def test_seed_accounts_reach_the_settings(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from dfe_engine.settings import _get_env_overrides

        accounts = [{"username": "probe", "password": "probe-password", "groups": []}]
        monkeypatch.setenv(_SEED_ACCOUNTS, json.dumps(accounts))
        assert _get_env_overrides()["auth"]["local"]["seed_accounts"] == accounts

    @pytest.mark.parametrize("group", sorted(_SERVICE_PASSWORDS))
    def test_each_app_password_reaches_the_settings(
        self, group: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from dfe_engine.settings import provided_service_password

        env_var, role = _SERVICE_PASSWORDS[group]
        monkeypatch.setenv(env_var, f"probe-{group}")
        assert provided_service_password(role) == f"probe-{group}"

    def test_contract_no_keda(self) -> None:
        # dfe-engine is the control plane -- HPA on CPU is sufficient, no KEDA.
        assert engine_deployment_contract().keda is None

    def test_contract_round_trips_through_json(self) -> None:
        """Contract must serialise to JSON and back without losing fidelity."""
        from scalo.deployment import DeploymentContract

        original = engine_deployment_contract()
        as_json = original.to_json()
        restored = DeploymentContract.model_validate_json(as_json)
        assert restored.model_dump() == original.model_dump()


# ---------------------------------------------------------------------------
# Generator outputs
# ---------------------------------------------------------------------------


class TestArtefactGeneration:
    """scalo generators emit non-empty, well-formed artefacts."""

    def test_generate_artefacts_writes_the_contract(self, tmp_path: Path) -> None:
        # The command hyperi-ci's Build job runs to emit the contract the thin chart is assembled from.
        from dfe_engine.api import _DfeEngineApp

        with pytest.raises(SystemExit) as exited:
            _DfeEngineApp()._make_app().cli(["generate-artefacts", "--output-dir", str(tmp_path)])
        assert exited.value.code == 0
        written = (tmp_path / "deployment-contract.json").read_text(encoding="utf-8")
        assert written == engine_deployment_contract().to_json()
        assert json.loads(written)["schema_version"] == 4

    def test_runtime_stage_includes_contract_points(self) -> None:
        from scalo.deployment import generate_runtime_stage

        contract = engine_deployment_contract()
        stage = generate_runtime_stage(contract)

        assert f"FROM {contract.base_image}" in stage
        assert "EXPOSE 9090" in stage  # observability port (#106)
        assert "8000" in stage  # http traffic port, exposed as an extra port
        assert "/livez" in stage  # healthcheck path (#106)
        assert 'org.opencontainers.image.title="dfe-engine"' in stage

    def test_container_manifest_is_valid_json(self) -> None:
        from scalo.deployment import generate_container_manifest

        contract = engine_deployment_contract()
        manifest = json.loads(generate_container_manifest(contract))
        assert manifest["app_name"] == "dfe-engine"
        assert manifest["binary_name"] == "dfe-engine"
        # metrics/obs port first, then the http traffic extra port (#106).
        assert manifest["expose_ports"] == [9090, 8000]
        assert manifest["healthcheck"]["path"] == contract.health.liveness_path
        assert manifest["entrypoint"] == [contract.binary()]
        assert manifest["cmd"] == contract.entrypoint_args


# ---------------------------------------------------------------------------
# Drift detection -- committed artefacts must match the contract
# ---------------------------------------------------------------------------


class TestCommittedArtefactDrift:
    """The committed Dockerfile must stay aligned with the contract.

    This guards against the contract and the deployed image silently drifting
    apart. If you change the contract, regenerate artefacts and commit them;
    if you tweak the Dockerfile by hand, update the contract.
    """

    def test_committed_dockerfile_matches_contract(self) -> None:
        from scalo.deployment import validate_dockerfile

        mismatches = validate_dockerfile(engine_deployment_contract(), DOCKERFILE)
        assert mismatches == [], f"committed Dockerfile drifted from contract: {mismatches}"

    def test_both_stages_start_from_the_contract_base(self) -> None:
        base = engine_deployment_contract().base_image
        assert _stage_images() == {"builder": base, "runtime": base}

    def test_builder_installs_the_selected_python(self) -> None:
        # With no version named, `uv python install` reads .python-version.
        builder = DOCKERFILE.read_text(encoding="utf-8").split(" AS runtime", 1)[0]
        assert "COPY .python-version " in builder
        assert "uv python install --no-bin \\\n" in builder

    def test_runtime_stage_holds_the_builders_python(self) -> None:
        # The virtualenv links into it, so the image cannot start without it at the same path.
        runtime = DOCKERFILE.read_text(encoding="utf-8").split(" AS runtime", 1)[1]
        assert "COPY --from=builder /opt/python /opt/python" in runtime

    def test_contract_python_is_the_selected_python(self) -> None:
        assert engine_deployment_contract().python_version == _selected_python()


# ---------------------------------------------------------------------------
# Round-trip check -- contract output is deterministic
# ---------------------------------------------------------------------------


def test_artefact_generation_is_deterministic() -> None:
    """Generating twice produces byte-identical output."""
    from scalo.deployment import generate_container_manifest, generate_runtime_stage

    contract = engine_deployment_contract()

    pairs = [
        (generate_runtime_stage(contract), generate_runtime_stage(contract)),
        (generate_container_manifest(contract), generate_container_manifest(contract)),
    ]
    for first, second in pairs:
        assert first == second
