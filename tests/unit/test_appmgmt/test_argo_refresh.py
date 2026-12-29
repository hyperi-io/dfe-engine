#  Project:      dfe-engine
#  File:         tests/unit/test_appmgmt/test_argo_refresh.py
#  Purpose:      The engine asks Argo CD for a hard refresh of the Applications a push changed
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A webhook refresh folded into a running compare leaves a push unseen, so the engine annotates.

The compare itself is Argo's. These tests pin what the engine owes it: the right
PATCH to every Application that reads the overlay, never one for an Application the
push did not write, and never a failure of the push when the cluster refuses.
"""

import json

import httpx2
import pytest

from dfe_engine.appmgmt import argo_refresh
from dfe_engine.kube_health import kube_health

APPLICATIONS = "/apis/argoproj.io/v1alpha1/namespaces/argocd/applications"


def _application(name: str, overlay: str, server: str = "https://kubernetes.default.svc") -> dict:
    """An Application as dfe-infra's layer2-apps ApplicationSet renders it."""
    return {
        "metadata": {"name": name},
        "spec": {
            "destination": {"server": server, "namespace": "dfe"},
            "sources": [
                {
                    "path": ".",
                    "helm": {
                        "valueFiles": [
                            "$infra/argocd/values/common.yaml",
                            "$values/infra/common.yaml",
                            f"$values/values/{overlay}.yaml",
                        ]
                    },
                },
                {"ref": "infra"},
                {"ref": "values"},
            ],
        },
    }


DEPLOYED = [
    _application("dfe-receiver-default-dfe-aws", "dfe-receiver-default-values"),
    _application("dfe-loader-default-a", "dfe-loader-default-values", "https://10.9.9.9"),
    _application("dfe-loader-default-dfe-aws", "dfe-loader-default-values"),
    _application("dfe-gone-default-dfe-aws", "dfe-gone-default-values"),
    # One source, as an operator's own Application may be written, and one with no Helm.
    {"metadata": {"name": "single"}, "spec": {"source": {"helm": {"valueFiles": ["one.yaml"]}}}},
    {"metadata": {"name": "manifests"}, "spec": {"source": {"path": "manifests"}}},
    {"spec": {"source": {"helm": {"valueFiles": ["nameless.yaml"]}}}},
]


@pytest.fixture
def cluster(tmp_path, monkeypatch):
    """A mounted service account and a cluster that records every request it gets."""
    account = tmp_path / "serviceaccount"
    account.mkdir()
    (account / "token").write_text("tkn\n", encoding="utf-8")
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    monkeypatch.setenv("KUBERNETES_SERVICE_PORT_HTTPS", "443")
    monkeypatch.setattr(argo_refresh, "_names", {})
    monkeypatch.setattr(argo_refresh, "_warned", {})
    seen: list[httpx2.Request] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        if request.url.path == APPLICATIONS:
            return httpx2.Response(200, json={"items": DEPLOYED})
        name = request.url.path.removeprefix(f"{APPLICATIONS}/")
        if name == "dfe-gone-default-dfe-aws":
            return httpx2.Response(404, json={})
        one = next(a for a in DEPLOYED if a.get("metadata", {}).get("name") == name)
        return httpx2.Response(200, json=one)

    return account, seen, httpx2.MockTransport(respond)


def _patched(seen: list[httpx2.Request]) -> list[str]:
    return [r.url.path.removeprefix(f"{APPLICATIONS}/") for r in seen if r.method == "PATCH"]


@pytest.mark.parametrize(
    ("overlays", "patched", "failed"),
    [
        pytest.param(
            ["dfe-receiver-default-values", "dfe-receiver-default-values"],
            ["dfe-receiver-default-dfe-aws"],
            [],
            id="named-for-its-cluster-and-asked-once",
        ),
        pytest.param(
            ["dfe-loader-default-values"],
            ["dfe-loader-default-a", "dfe-loader-default-dfe-aws"],
            [],
            id="one-overlay-on-two-clusters",
        ),
        pytest.param(["one"], ["single"], [], id="single-source"),
        pytest.param(
            ["dfe-gone-default-values", "dfe-receiver-default-values"],
            ["dfe-receiver-default-dfe-aws"],
            ["dfe-gone-default-values"],
            id="a-refused-one-is-reported-and-the-rest-go",
        ),
        pytest.param(["dfe-fetcher-new-values"], [], [], id="not-created-yet"),
        pytest.param(["nameless"], [], ["nameless"], id="malformed-item"),
        pytest.param(["dfe-receiver"], [], [], id="part-of-a-file-name-matches-nothing"),
    ],
)
def test_every_application_reading_a_pushed_overlay_is_patched(cluster, overlays, patched, failed):
    account, seen, transport = cluster

    assert (
        argo_refresh.refresh_applications(overlays, transport=transport, service_account=account)
        == failed
    )

    assert _patched(seen) == patched
    assert seen[0].headers["authorization"] == "Bearer tkn"
    for request in (r for r in seen if r.method == "PATCH"):
        assert request.headers["content-type"] == "application/merge-patch+json"
        assert json.loads(request.content) == {
            "metadata": {"annotations": {"argocd.argoproj.io/refresh": "hard"}}
        }


@pytest.mark.parametrize(
    ("busy_reads", "wait_seconds", "patched", "failed"),
    [
        pytest.param(3, 60.0, ["loader", "receiver"], [], id="asked-once-it-clears"),
        pytest.param(99, 0.0, ["loader"], ["receiver"], id="never-clears"),
    ],
)
def test_a_running_refresh_is_waited_out_and_holds_up_no_other(
    cluster, monkeypatch, busy_reads, wait_seconds, patched, failed
):
    """Argo CD drops a request made during a refresh when that refresh ends."""
    account, _seen, _transport = cluster
    monkeypatch.setattr(argo_refresh, "_POLL_SECONDS", 0.0)
    asked: list[str] = []
    reads = 0

    def respond(request: httpx2.Request) -> httpx2.Response:
        nonlocal reads
        if request.url.path == APPLICATIONS:
            both = [_application("receiver", "receiver"), _application("loader", "loader")]
            return httpx2.Response(200, json={"items": both})
        name = request.url.path.removeprefix(f"{APPLICATIONS}/")
        one = _application(name, name)
        if request.method == "PATCH":
            asked.append(name)
        elif name == "receiver":
            reads += 1
            if reads <= busy_reads:
                one["metadata"]["annotations"] = {"argocd.argoproj.io/refresh": "normal"}
        return httpx2.Response(200, json=one)

    assert (
        argo_refresh.refresh_applications(
            ["receiver", "loader"],
            transport=httpx2.MockTransport(respond),
            service_account=account,
            wait_seconds=wait_seconds,
        )
        == failed
    )
    assert asked == patched


@pytest.mark.parametrize(
    ("code", "text"),
    [
        pytest.param(403, '{"message": "forbidden"}', id="refused"),
        pytest.param(200, "<html>", id="not-json"),
        pytest.param(200, '{"items": [{"spec": null}]}', id="malformed"),
    ],
)
def test_unreadable_applications_refresh_none_and_raise_nothing(cluster, code, text):
    account, _seen, _transport = cluster
    transport = httpx2.MockTransport(lambda _request: httpx2.Response(code, text=text))
    overlays = ["dfe-receiver-default-values"]

    assert (
        argo_refresh.refresh_applications(overlays, transport=transport, service_account=account)
        == overlays
    )
    assert (
        argo_refresh.read_application(overlays[0], transport=transport, service_account=account)
        is None
    )
    assert [entry.use for entry in kube_health().broken()] == ["argo_applications"]


def test_a_status_read_lists_the_applications_once(cluster):
    account, seen, transport = cluster

    for _ in range(3):
        found = argo_refresh.read_application(
            "dfe-loader-default-values", transport=transport, service_account=account
        )
        assert found is not None
        assert found["metadata"]["name"] == "dfe-loader-default-dfe-aws"

    one = f"{APPLICATIONS}/dfe-loader-default-dfe-aws"
    assert [r.url.path for r in seen] == [APPLICATIONS, one, one]


@pytest.mark.parametrize(
    "known",
    [
        pytest.param("dfe-gone-default-dfe-aws", id="gone"),
        pytest.param("dfe-loader-default-dfe-aws", id="reads-another-overlay"),
    ],
)
def test_a_name_that_no_longer_reads_the_overlay_is_looked_up_again(cluster, monkeypatch, known):
    account, seen, transport = cluster
    monkeypatch.setitem(argo_refresh._names, "dfe-receiver-default-values", known)

    found = argo_refresh.read_application(
        "dfe-receiver-default-values", transport=transport, service_account=account
    )

    assert found is not None
    assert found["metadata"]["name"] == "dfe-receiver-default-dfe-aws"
    assert [r.url.path for r in seen] == [
        f"{APPLICATIONS}/{known}",
        APPLICATIONS,
    ]


def test_an_overlay_no_application_reads_has_no_status(cluster):
    account, _seen, transport = cluster

    assert (
        argo_refresh.read_application(
            "dfe-fetcher-new-values", transport=transport, service_account=account
        )
        is None
    )


@pytest.mark.parametrize("host", ["10.0.0.1", "fd00:10::1"])
def test_the_api_is_dialled_at_the_pods_own_address(cluster, monkeypatch, host):
    account, seen, transport = cluster
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", host)
    monkeypatch.setenv("KUBERNETES_SERVICE_PORT_HTTPS", "6443")

    failed = argo_refresh.refresh_applications(
        ["dfe-receiver-default-values"], transport=transport, service_account=account
    )

    assert failed == []
    assert (seen[0].url.host, seen[0].url.port) == (host, 6443)


def test_with_no_service_account_nothing_is_sent(tmp_path, cluster):
    _account, seen, transport = cluster

    failed = argo_refresh.refresh_applications(
        ["dfe-receiver-default-values"], transport=transport, service_account=tmp_path / "absent"
    )

    assert failed == ["dfe-receiver-default-values"]
    assert seen == []


def test_nothing_to_refresh_sends_nothing(cluster):
    account, seen, transport = cluster

    assert argo_refresh.refresh_applications([], transport=transport, service_account=account) == []
    assert seen == []
