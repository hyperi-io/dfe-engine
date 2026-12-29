#  Project:      dfe-engine
#  File:         tests/e2e/flows/conftest.py
#  Purpose:      The flow suite's fixtures, its parametrisation, and its skip policy
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""What the flow suite needs before it can assert anything.

The skip policy is why this is a conftest rather than a fixture module: a suite
that reports green with half its cases skipped has proved nothing, so every skip
has to be one a fixture DECLARED. Anything else fails the run, whatever the
individual tests did.

Waiting is the shared ``poll_until`` from the parent conftest - a flow case waits
on Argo's next poll, which is minutes away and not a duration to sleep for.

In production with gitops mode team the engine answers a governed write with a
review on the deploy repo's forgejo and leaves main alone. ``FlowEngine.write`` merges
that review through the forge's API and waits for the engine to show the write, so a
case runs the same on a deployment that holds writes as on one that commits them.
"""

from __future__ import annotations

import base64
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx2
import pytest

from tests.e2e.conftest import E2EConfig, poll_until
from tests.e2e.engine_api import EngineAPI
from tests.e2e.flows import shapes

# Every skip this suite reports, so pytest_sessionfinish can judge them. Module
# state rather than the config stash: a sub-directory conftest is registered as a
# plugin late, and this has to survive however it was loaded.
_SKIPS: list[tuple[str, str]] = []


# The response headers dfe-engine's api/review.py sets on a write it held.
REVIEW_HEADER = "X-DFE-Review-Required"
PR_URL_HEADER = "X-DFE-PR-Url"
# How long the forge gets to take a merge, which it refuses while it still checks the branch.
MERGE_DEADLINE = 60.0
# How long a merged create gets to show in an engine read.
CREATE_DEADLINE = 60.0
# Three of the engine's default gitops.converge_interval_seconds (60), the tick that applies a merged deploy.
DEPLOY_DEADLINE = 180.0
MERGE_POLL = 2.0
# The review link as the forge prints it: the owner, the repo and the pull number.
_PULL = re.compile(r"/([^/]+)/([^/]+)/pulls/(\d+)/?$")


@dataclass(frozen=True)
class Forge:
    """The deploy repo's forgejo, and the login the engine itself pushes to it with."""

    base: str
    user: str
    password: str = field(repr=False)


def held_review(response: httpx2.Response) -> str | None:
    """The review a write was sent to, or None when it went to main.

    The engine says it in headers where the body is the resource itself, and in the
    body's ``review_required`` and ``pr_url`` where the body is a write result.

    Returns:
        The review link, empty when the engine held the write and named none.
    """
    try:
        body = response.json() if response.content else None
    except ValueError:
        body = None
    fields = body if isinstance(body, dict) else {}
    held = response.headers.get(REVIEW_HEADER, "").lower() == "true"
    if not (held or fields.get("review_required") is True):
        return None
    return str(response.headers.get(PR_URL_HEADER) or fields.get("pr_url") or "")


def merge_review(
    forge: Forge | None,
    url: str,
    *,
    deadline: float = MERGE_DEADLINE,
    interval: float = MERGE_POLL,
) -> str:
    """Merge the review a held write opened, through the forge's API, and say what happened.

    The host in *url* is the in-cluster or public one, so only its owner, repo and
    pull number are used and the call goes to the forwarded forge. The forge refuses a
    merge while it is still checking the branch, so that answer is retried until
    *deadline*. Redirects are never followed: the login would go with them.

    Args:
        forge: The forge to merge on, or None when the run was given none.
        url: The review link the engine reported.
        deadline: Seconds the forge gets to take the merge.
        interval: Seconds between tries.

    Returns:
        One phrase for the result, such as ``merged (200)``.
    """
    if forge is None:
        pytest.fail(
            f"the engine held this write for review at {url or '(no link)'}, and the forge is "
            "not reachable: DFE_E2E_FORGE_URL is unset, so nothing here can merge it"
        )
    pull = _PULL.search(url.split("?")[0])
    if pull is None:
        pytest.fail(f"the review link {url!r} names no pull request to merge")
    route = f"{forge.base.rstrip('/')}/api/v1/repos/{pull[1]}/{pull[2]}/pulls/{pull[3]}"
    until = time.monotonic() + deadline
    login = (forge.user, forge.password)
    # The forge's 401 can quote the Authorization header, which carries the login encoded.
    encoded = base64.b64encode(f"{forge.user}:{forge.password}".encode()).decode()
    with httpx2.Client(auth=login, timeout=30.0, follow_redirects=False) as client:
        while True:
            try:
                answer = client.post(f"{route}/merge", json={"Do": "merge"})
                status, reading = answer.status_code, " ".join(answer.text.split())
            except httpx2.TransportError as exc:
                status, reading = 0, f"{forge.base} did not answer ({type(exc).__name__})"
            for secret in (forge.password, encoded):
                if secret:
                    reading = reading.replace(secret, "[redacted]")
            reading = reading[:160]
            if 200 <= status < 300:
                return f"merged ({status})"
            if status in (401, 403, 404):
                # A wrong credential or a wrong pull answers the same on every try.
                pytest.fail(f"the forge refused to merge {url}: {status} {reading}")
            state = _pull_state(client, route)
            if state == "merged":
                return f"merged (already merged, the merge call answered {status})"
            if state == "closed":
                pytest.fail(f"the review {url} was closed without being merged")
            if time.monotonic() >= until:
                pytest.fail(
                    f"the forge did not take the merge of {url} within {deadline:.0f}s, "
                    f"last answer {status or 'none'} {reading}"
                )
            time.sleep(interval)


def _pull_state(client: httpx2.Client, route: str) -> str:
    """``merged``, the pull's own state, or empty when the forge would not say."""
    try:
        answer = client.get(route)
        document = answer.json() if answer.status_code == 200 else None
    except httpx2.TransportError, ValueError:
        return ""
    if not isinstance(document, dict):
        return ""
    return "merged" if document.get("merged") else str(document.get("state") or "")


@dataclass
class FlowEngine(EngineAPI):
    """The engine API, finishing a write the deployment held for review.

    A direct write (a dev environment, or auto-merge on) opens no review, so
    ``write`` is ``call`` for it: no forge call and no wait.
    """

    forge: Forge | None = None

    def write(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        landed: Callable[[httpx2.Response], bool] | None = None,
        deadline: float = CREATE_DEADLINE,
    ) -> httpx2.Response:
        """One write. When the engine holds it for review, merge the review and wait for the engine to show it.

        Args:
            method: The HTTP verb.
            path: The route under /api/v1.
            body: The JSON body.
            landed: A read, given the held reply, that is true once the engine shows the
                write. None where the case's own wait covers it.
            deadline: Seconds the engine gets to show the write once it merged.

        Returns:
            The engine's own reply, whatever its status: a held create answers 202.
        """
        response = self.call(method, path, body)
        url = held_review(response)
        if url is None:
            return response
        what = f"{method} {path}"
        print(f"{what} was held for review {url or '(no link)'}: {merge_review(self.forge, url)}")
        if landed is not None:
            poll_until(
                lambda: landed(response),
                timeout=deadline,
                desc=f"the engine to show {what} after its review merged",
            )
        return response

    def source_read(self, name: str) -> Callable[[httpx2.Response], bool]:
        """A read that is true once source *name* is there."""
        return lambda _held: self.call("GET", f"/sources/{name}").status_code == 200

    def deploy(self, name: str) -> dict[str, Any]:
        """Deploy a source and return what the deploy did.

        A deployment that holds writes answers with the record as held, applied false.
        Its engine applies the version on its next converge tick once the review merges
        and overwrites that record, so the result is read from there.
        """
        response = self.write(
            "POST",
            f"/sources/{name}/deploy",
            landed=lambda held: self._applied(name, str(held.json()["version"])),
            deadline=DEPLOY_DEADLINE,
        )
        assert response.status_code < 300, (
            f"POST /sources/{name}/deploy -> {response.status_code}: {response.text}"
        )
        body = response.json()
        if held_review(response) is None:
            return body
        return dict(self._deploy_record(name, str(body["version"])))

    def _deploy_record(self, name: str, version: str) -> dict[str, Any]:
        source = self.call("GET", f"/sources/{name}").json()
        return source["versions"][version].get("source_deployment") or {}

    def _applied(self, name: str, version: str) -> bool:
        return self._deploy_record(name, version).get("applied") is True


@pytest.fixture(scope="session")
def engine(e2e: E2EConfig) -> FlowEngine:
    """An authenticated engine API, or the reason the suite cannot run.

    Fails rather than skips: the caller named a transport to prove, so a run that
    cannot reach the engine has not proved it.
    """
    if not e2e.engine_url or not e2e.engine_password:
        pytest.fail(
            "the flow suite writes sources through the engine, so it needs "
            "DFE_E2E_ENGINE_URL and DFE_E2E_ENGINE_PASSWORD"
        )
    forge = (
        Forge(e2e.forge_url, e2e.forge_user, e2e.forge_password or "") if e2e.forge_url else None
    )
    api = FlowEngine(
        base=e2e.engine_url.rstrip("/"),
        user=e2e.engine_user,
        password=e2e.engine_password,
        verify=e2e.verify,
        new_password=e2e.engine_new_password,
        forge=forge,
    )
    api.login()
    return api


@pytest.fixture(scope="session")
def deployment(engine: EngineAPI) -> dict[str, Any]:
    """What the deployment says it is, read once for every fact taken off it."""
    return engine.json("GET", "/system/deployment")


@pytest.fixture(scope="session")
def carried(deployment: dict[str, Any]) -> tuple[str, ...]:
    """The transports this deployment carries, read from the deployment itself.

    A profile binds every stage to one at deploy time, and a fixture cannot know
    which profile it is being run against, so this is what decides whether a case
    proves a landing or proves a refusal.
    """
    carries = tuple(deployment["transports"]["available"])
    assert carries, f"the deployment reports no transport at all: {deployment['transports']}"
    return carries


@pytest.fixture(scope="session")
def applies_routing(deployment: dict[str, Any]) -> bool:
    """Whether a deployed source's routing reaches the apps that run it.

    Read for the same reason the transports are: a Compose stack mounts each app's
    config file read-only, so the overlay the engine writes stops at the deploy
    repo and no source created through the API ever reaches the receiver. A
    deployment that does not report the fact is one this suite cannot judge.
    """
    fact = deployment.get("applies_routing")
    assert fact is not None, (
        "the deployment reports no applies_routing, so it runs an engine older "
        "than the fact the routed shapes read"
    )
    return bool(fact)


def catalogue(engine: EngineAPI) -> list[dict[str, Any]]:
    """Return every app GET /apps lists, read from its one page."""
    page = engine.json("GET", "/apps?page_size=1000")
    assert page.get("next_page_token") is None, "the app catalogue ran past one page"
    return list(page["items"])


def app_instance(engine: EngineAPI, service: str) -> str:
    """The stack's single instance of a stack-scoped app."""
    entry = next(a for a in catalogue(engine) if a["service"] == service)
    assert entry["instances"], f"the deployment carries no {service} instance"
    return str(entry["instances"][0])


def catchall_names(engine: EngineAPI) -> tuple[str, str]:
    """The catch-all's two names on this deployment: (source label, table).

    Two reads because they are two facts, each owned by a different app: the
    receiver stamps the label, the loader picks the table. Read rather than
    assumed - the name is being changed, so a suite that hardcoded either one
    would assert against a table the deployment does not have the moment it
    moved, and reading only one hides a rename that landed on one side.
    """
    receiver = engine.json(
        "GET", f"/apps/dfe-receiver/{app_instance(engine, 'dfe-receiver')}/routing"
    )
    loader = engine.json("GET", f"/apps/dfe-loader/{app_instance(engine, 'dfe-loader')}/routing")
    label = ((receiver.get("deployed") or {}).get("routing") or {}).get("default_source")
    table = ((loader.get("deployed") or {}).get("routing") or {}).get("default_table")
    return str(label or shapes.CATCHALL), str(table or shapes.CATCHALL)


@pytest.fixture(scope="session")
def catchall(engine: EngineAPI) -> tuple[str, str]:
    """The catch-all's (source label, table) on this deployment, read once."""
    return catchall_names(engine)


@pytest.fixture(scope="session")
def offered(engine: EngineAPI) -> tuple[str, ...]:
    """The apps this deployment offers, judged against its own profile by the engine.

    Read rather than derived for the same reason the transports are: a profile
    deploys a subset of the catalogue, a fixture cannot know which one it is
    running against, and a shape whose origin needs an app this tier does not
    deploy is refused at save exactly as a source on the other transport is.
    """
    apps = catalogue(engine)
    return tuple(str(a["service"]) for a in apps if a.get("offered", True))


@pytest.fixture(scope="session")
def per_config(engine: EngineAPI) -> tuple[str, ...]:
    """The apps this deployment runs one deployment of PER SOURCE.

    Read off the catalogue for the same reason the offer is: whether a stage
    arrives with its source is the manifest's to say, and a target that cannot
    configure such an instance refuses the source rather than storing one nothing
    runs.
    """
    apps = catalogue(engine)
    return tuple(str(a["service"]) for a in apps if a.get("multiplicity") == "per_config")


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    """Parametrise every flow test over shapes x the transports asked for.

    Reading the request here rather than inside a test is what makes ``both`` a
    pair of real cases: each one then FAILS on a deployment that cannot carry it,
    instead of the pair collapsing into one skip.
    """
    if not {"shape", "transport"} <= set(metafunc.fixturenames):
        return
    requested = os.getenv("DFE_E2E_TRANSPORT") or "both"
    metafunc.parametrize(
        ("shape", "transport"),
        [
            pytest.param(shape, transport, id=f"{shape.name}-{transport}")
            for shape in shapes.load_shapes()
            for transport in shapes.transports_for(requested)
        ],
    )


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo):
    outcome = yield
    report = outcome.get_result()
    if report.skipped and isinstance(report.longrepr, tuple):
        _SKIPS.append((report.nodeid, str(report.longrepr[2])))


def undeclared_skips(skips: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """The skips no fixture declared - the ones that make a green run a lie.

    Args:
        skips: (node id, reason) for every skip the session reported.

    Returns:
        The subset whose reason does not carry the expected-skip marker.
    """
    return [(node, why) for node, why in skips if shapes.EXPECTED_SKIP not in why]


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Fail the run on any skip a fixture did not declare.

    A flow case skips for one of two reasons: a gap the fixture NAMES, or
    something that went wrong. The second must not read as a pass, and pytest's
    own exit status cannot tell them apart.
    """
    undeclared = undeclared_skips(_SKIPS)
    if not undeclared:
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if reporter is not None:
        reporter.write_line("")
        reporter.write_line(
            f"flow suite: {len(undeclared)} case(s) skipped for a reason no fixture "
            "declared, so this run proved less than it reports:",
            red=True,
        )
        for node, why in undeclared:
            reporter.write_line(f"  {node}: {why}", red=True)
    session.exitstatus = 1
