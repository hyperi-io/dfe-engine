#  Project:      dfe-engine
#  File:         tests/integration/test_container_hygiene.py
#  Purpose:      Pin the test-container naming and cleanup convention
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The naming and cleanup convention for containers this suite starts.

Several runs share a developer machine -- this suite alone runs under xdist --
so a container has to say what it is, which suite started it, and whose run owns
it. Otherwise ``docker ps`` is a wall of random hex and nobody can tell what is
safe to remove. These tests pin the scheme so it cannot drift back.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time

import pytest
from scalo.deployment.test_support.images import mirror_image
from scalo.deployment.test_support.shared_service import (
    Labelled,
    host_id,
    process_start,
    sweep_removes,
)

from tests.integration.conftest import (
    _container_labels,
    _container_name,
    _reap_stale,
    _remove_container,
    _resolve_tier,
    _spin_ch_on_docker,
    _truthy,
    _worker_owner,
)

# The probe image, tag and digest apart so one Renovate regex covers them.
# renovate: datasource=docker depName=busybox
_BUSYBOX_TAG = "1.38.0"
_BUSYBOX_DIGEST = "sha256:a46257e06c82ad85242d0d38077d0a52d9896389ca60a1a59d3463db586e5fa4"
_BUSYBOX_IMAGE = f"busybox:{_BUSYBOX_TAG}@{_BUSYBOX_DIGEST}"


def test_per_test_container_name_includes_the_test_and_the_process():
    """A throwaway carries the owning test and pid between the suite and the service.

    Two pytest sessions on one docker host run the same node ids. Without the pid
    the second session's network create fails on the first's, and its teardown
    force-removes the first's live replicas mid-test.
    """
    assert (
        _container_name("test_hunt_checkpoint", "clickhouse")
        == f"dfe-engine-test-integration-test-hunt-checkpoint-{os.getpid()}-clickhouse"
    )


def test_shared_container_name_omits_the_test():
    """The DFE_TEST_KEEP instance is shared, so it takes the suite-scoped name."""
    assert _container_name(None, "clickhouse") == "dfe-engine-test-integration-clickhouse"


def test_two_tests_wanting_one_service_do_not_collide():
    """Distinct tests must get distinct names.

    ``ch_params`` is function-scoped and the suite runs under xdist, so tests do
    not share a container. On one common name the first ``docker run`` wins and
    the rest fail with "name is already in use" -- which is why the throwaway path
    is named per test.
    """
    assert _container_name("test_a", "clickhouse") != _container_name("test_b", "clickhouse")


def test_same_named_tests_in_two_modules_do_not_collide():
    """Two modules may define a test of the same name, so the name carries the node id.

    ``test_text_override_is_a_hard_error`` exists in both RBAC modules. Named from
    ``request.node.name`` the two collided whenever xdist ran them together.
    """
    isolation = "tests/integration/test_ch_rbac_isolation.py::test_text_override_is_a_hard_error"
    reconcile = "tests/integration/test_ch_rbac_reconcile.py::test_text_override_is_a_hard_error"
    assert _container_name(isolation, "clickhouse") != _container_name(reconcile, "clickhouse")


def test_one_module_held_by_two_xdist_workers_gets_two_container_names(monkeypatch):
    """``module_ch_params`` is built once per xdist worker, and the name says which worker holds it.

    The owning pid already tells two processes apart. The worker keeps the names
    apart however the workers are run, and shows in ``docker ps`` as the Kafka and
    OpenBao fixtures' do.
    """
    module = "tests/integration/test_schema/test_index_use_cases_ch.py"
    names = {}
    for worker in ("gw0", "gw1"):
        monkeypatch.setenv("PYTEST_XDIST_WORKER", worker)
        names[worker] = _container_name(_worker_owner(module), "clickhouse")

    assert names["gw0"] != names["gw1"]
    assert "-py-gw0-" in names["gw0"]
    assert "-py-gw1-" in names["gw1"]


def test_container_name_is_a_legal_docker_name():
    """Docker only accepts ``[a-zA-Z0-9][a-zA-Z0-9_.-]*``.

    A pytest node name carries brackets and colons once a test is parametrised,
    which docker rejects at create time as what looks like a docker fault. So the
    name is normalised here instead.
    """
    name = _container_name("test_rbac[tenant-a:read]", "ClickHouse")
    assert name == f"dfe-engine-test-integration-test-rbac-tenant-a-read--{os.getpid()}-clickhouse"

    def legal(value: str) -> bool:
        head, tail = value[0], value[1:]
        return head.isalnum() and all(c.isalnum() or c in "_.-" for c in tail)

    assert legal(name), f"{name} is not a legal docker container name"
    assert legal(_container_name(None, "clickhouse"))


def test_names_share_one_greppable_prefix():
    """One `docker ps` filter finds everything this repo's suite started."""
    for name in (
        _container_name(None, "clickhouse"),
        _container_name("some_test", "clickhouse"),
    ):
        assert name.startswith("dfe-engine-test-integration-"), f"{name} lacks the suite prefix"


def _labels(*, keep: bool) -> dict[str, str]:
    """The labels ``docker run`` would set, without their common prefix."""
    args = _container_labels("clickhouse", keep=keep)
    assert args[::2] == ["--label"] * (len(args) // 2)
    return dict(arg.removeprefix("io.hyperi.test.").split("=", 1) for arg in args[1::2])


@pytest.mark.parametrize("keep", [False, True])
def test_labels_identify_the_suite_the_repo_and_the_service(keep):
    labels = _labels(keep=keep)

    named = {key: labels[key] for key in ("suite", "repo", "service")}
    assert named == {
        "suite": "dfe-engine-integration",
        "repo": "dfe-engine",
        "service": "clickhouse",
    }


@pytest.mark.parametrize(
    ("keep", "owner_alive", "swept"),
    [(False, True, False), (False, False, True), (True, True, False), (True, False, False)],
)
def test_the_next_run_sweeps_a_container_once_its_owner_has_gone(keep, owner_alive, swept):
    """scalo's own rule decides, on the labels this suite writes. A kept container is never swept."""
    labels = _labels(keep=keep)
    lease, pid = labels.get("lease-until"), labels.get("owner-pid")
    container = Labelled(
        name="any",
        host=labels.get("owner-host", ""),
        pid_ns=labels.get("owner-pidns", ""),
        pid=int(pid) if pid else None,
        start=labels.get("owner-start", ""),
        lease_until=int(lease) if lease else None,
    )

    taken = sweep_removes(
        container,
        host_id(),
        os.readlink("/proc/self/ns/pid") if os.path.exists("/proc/self/ns/pid") else "none",
        int(time.time()),
        process_start if owner_alive else lambda _pid: None,
    )

    assert taken is swept


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    return (
        subprocess.run(
            ["docker", "info"],
            capture_output=True,
            check=False,
            timeout=30,
        ).returncode
        == 0
    )


def _volumes(name: str) -> list[str]:
    """The docker volumes mounted into container ``name``."""
    fmt = '{{range .Mounts}}{{if eq .Type "volume"}}{{.Name}} {{end}}{{end}}'
    out = subprocess.run(
        ["docker", "inspect", name, "--format", fmt],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        timeout=30,
    )
    return out.stdout.split()


def _volume_exists(volume: str) -> bool:
    out = subprocess.run(
        ["docker", "volume", "inspect", volume], capture_output=True, check=False, timeout=30
    )
    return out.returncode == 0


def test_reap_stale_removes_a_dead_container_but_not_a_live_one():
    """The two halves of the reaper, against real containers.

    A leaked container from a killed run holds its name and would block every
    later run with "name is already in use", so a DEAD one must go. A RUNNING one
    must not: two concurrent runs share the DFE_TEST_KEEP name, and force-removing
    a live one would sabotage a run that did nothing wrong and surface over there
    as a baffling mid-test failure.

    Uses busybox rather than ClickHouse -- this is about the reaper, not the store,
    and a 4MB image keeps it quick.
    """
    if not _docker_available():
        pytest.skip("no docker daemon")

    name = _container_name("test_reap_stale_probe", "busybox")
    docker = ["docker"]

    def exists() -> bool:
        out = subprocess.run(
            ["docker", "ps", "-aq", "-f", f"name=^{name}$"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        return bool(out.stdout.strip())

    def running() -> bool:
        out = subprocess.run(
            ["docker", "ps", "-q", "-f", f"name=^{name}$"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        return bool(out.stdout.strip())

    _remove_container(docker, name)
    try:
        # A LIVE container must survive the reaper. The anonymous volume stands in for
        # the one every image this suite runs declares.
        subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                name,
                *_container_labels("busybox"),
                "--volume",
                "/probe",
                mirror_image(_BUSYBOX_IMAGE),
                "sleep",
                "120",
            ],
            capture_output=True,
            check=True,
            timeout=120,
        )
        assert running(), "the probe container should be up"
        volumes = _volumes(name)
        _reap_stale(docker, name)
        assert running(), "reap_stale must NOT remove a running container"

        # Stopped, it is a leak from someone's killed run, and must go.
        subprocess.run(["docker", "stop", name], capture_output=True, check=True, timeout=60)
        assert exists(), "the probe container should still be present after stop"
        assert not running(), "the probe container should not be running after stop"
        _reap_stale(docker, name)
        assert not exists(), "reap_stale must remove a dead container holding the name"
        assert volumes, "the probe container should carry its anonymous volume"
        assert [v for v in volumes if _volume_exists(v)] == [], "the reaped volume is left behind"
    finally:
        _remove_container(docker, name)


def test_a_torn_down_clickhouse_leaves_no_volume(request):
    """The fixture's teardown removes the volume the ClickHouse image declares.

    The image declares ``VOLUME /var/lib/clickhouse``, so every container gets an
    anonymous volume, which a plain ``docker rm -f`` leaves on the docker host.
    """
    if not _docker_available():
        pytest.skip("no docker daemon")

    _, teardown = _spin_ch_on_docker("local", keep=False, test=request.node.nodeid)
    try:
        volumes = _volumes(_container_name(request.node.nodeid, "clickhouse"))
    finally:
        teardown()

    assert volumes, "the ClickHouse container should carry the volume its image declares"
    assert [v for v in volumes if _volume_exists(v)] == [], "teardown left the volume behind"


# The per-test server is the container this suite names, so the test holds one.
@pytest.mark.own_clickhouse
def test_a_started_container_carries_the_name_and_labels(ch_params, request):
    """A REAL container from the fixture matches the convention.

    The tests above only exercise the naming helpers, which says nothing about
    whether the fixture calls them -- a convention that is never wired up is
    decoration. So this asks docker what actually got created.

    Skips when the fixture resolved to a cluster or a reused DFE_TEST_KEEP
    container, since neither was started by this test. Note the tier is
    auto-resolved: a non-localhost ClickHouse in `.env` puts a developer on the
    cluster tier, where nothing here starts a container -- so the skip names the
    tier rather than leaving it to be guessed. Force the container path with
    `DFE_TEST_TIER=local`.
    """
    if not _docker_available():
        pytest.skip("no docker daemon")
    tier = _resolve_tier()
    if tier == "cluster":
        pytest.skip("resolved tier is 'cluster', so no container was started")

    expected = _container_name(request.node.nodeid, "clickhouse")

    def inspect(fmt: str) -> str | None:
        out = subprocess.run(
            ["docker", "inspect", expected, "--format", fmt],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        return out.stdout.strip() if out.returncode == 0 else None

    name = inspect("{{.Name}}")
    if name is None:
        pytest.skip(
            f"{expected} was not started on this host (tier '{tier}': a reused "
            "DFE_TEST_KEEP container, or a remote docker host)"
        )

    assert name.lstrip("/") == expected, "the container is not named per the convention"
    assert inspect('{{index .Config.Labels "io.hyperi.test.suite"}}') == "dfe-engine-integration"
    assert inspect('{{index .Config.Labels "io.hyperi.test.owner-pid"}}') == str(os.getpid()), (
        "owner-pid must name THIS test process, or it cannot answer whose run left it"
    )
    # ch_params is the fixture under test. Touching it keeps the dependency honest.
    assert ch_params["port"] > 0


def test_a_test_on_the_local_tier_shares_the_runs_clickhouse(ch_params, shared_clickhouse):
    """No server of its own: the run starts one ClickHouse, whichever xdist worker asks first."""
    if _resolve_tier() != "local" or _truthy("DFE_TEST_KEEP"):
        pytest.skip("only the local tier shares the run's ClickHouse")

    assert (ch_params["host"], ch_params["port"]) == (
        shared_clickhouse.host,
        shared_clickhouse.http_port,
    )
