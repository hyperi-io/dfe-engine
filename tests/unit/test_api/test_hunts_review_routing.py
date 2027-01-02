#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_hunts_review_routing.py
#  Purpose:      Hunt and rule writes report a review branch instead of claiming success
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A production+team hunt or rule write lands on a review branch, and says so.

Without the signal a POST answers 201 and a DELETE answers 204 while the change
sits unmerged, so the hunt runner keeps running exactly what the operator was told
had changed. The header contract is the one governance's fixed-body 201/204
endpoints already use.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta

import pytest
from common.hunt_files import plant_hunt
from dulwich import graph, porcelain
from scalo.secrets import SecretsError

from dfe_engine import yaml_utils
from dfe_engine.api.deps import _registries, get_hunt_config_registry, get_rule_registry
from dfe_engine.api.v1 import hunts as hunts_module
from dfe_engine.auth import api_keys
from dfe_engine.gitcrud import GitCrud, default_registry
from dfe_engine.gitcrud.forge import ForgeError, PullRequest
from dfe_engine.gitcrud.log import read_log
from dfe_engine.gitops import repo as repo_module
from dfe_engine.gitops.repo import GitopsRemoteError, GitopsRepo, GitopsUnavailableError
from dfe_engine.hunts.alert import AlertDestination, AlertDestinationRegistry
from dfe_engine.hunts.deploy_repo import DeployRepoStore
from dfe_engine.hunts.hunt_config_registry import HuntConfigRegistry
from dfe_engine.hunts.rule_model import Rule
from dfe_engine.hunts.rule_registry import RuleRegistry, rule_to_yaml_dict
from tests.support.accounts import session_token
from tests.support.held_callers import caller_in_group, define_role
from tests.support.unreadable_yaml import UNREADABLE

pytestmark = pytest.mark.usefixtures("customer_orgs")

_HUNT = {
    "display_name": "Certutil Abuse",
    "cron": "*/5 * * * *",
    "customers": ["org_a"],
    "rules": ["certutil"],
    "global_source_table_name": "dfe.main",
    "global_target_table_name": "dfe.detection",
}


class _RecordingForge:
    """ForgeProvider double: records the PR a write opens, one for each branch as a forge does."""

    def __init__(self, url: str = "http://forge/pr/11") -> None:
        self.calls: list[dict] = []
        self._url = url

    def open_pull_request(self, *, head, base, title, body) -> PullRequest:
        if head in [call["head"] for call in self.calls]:
            raise ForgeError(f"A pull request already exists for acme:{head}.", status=422)
        self.calls.append({"head": head, "base": base, "title": title, "body": body})
        return PullRequest(number=11, url=self._url, branch=head)


class _FindingForge(_RecordingForge):
    """A forge that also answers the open PR of a branch it was asked for."""

    def find_open_pull_request(self, *, head, base) -> PullRequest | None:
        if head in [call["head"] for call in self.calls]:
            return PullRequest(number=11, url=self._url, branch=head)
        return None


def _left_behind(events: list[dict]) -> list[list[str]]:
    """The destinations each hunt delete's audit event reports it left behind."""
    return [
        sorted(left)
        for event in events
        if event.get("resource_type") == "hunt" and event.get("change") == "deleted"
        if (left := (event.get("details") or {}).get("destinations_left"))
    ]


def _store(crud, cls_name, *, environment, mode, forge=None) -> DeployRepoStore:
    return DeployRepoStore(crud, cls_name, environment=environment, mode=mode, forge=forge)


def _rebind(crud, *, environment: str, mode: str, forge=None, on_change=None) -> None:
    """Point the app's hunt and rule registries at the deploy repo, at one posture.

    Closes whatever it replaces: the lifespan built directory-backed registries with
    background refresh threads, and the shutdown only closes what is in the dict.
    """
    replacements = {
        "hunt_configs": HuntConfigRegistry(
            deploy_repo=_store(crud, "hunts", environment=environment, mode=mode, forge=forge),
            on_change=on_change,
        ),
        "rules": RuleRegistry(
            deploy_repo=_store(crud, "rules", environment=environment, mode=mode, forge=forge)
        ),
    }
    for key, registry in replacements.items():
        previous = _registries.get(key)
        if previous is not None:
            previous.close()
        _registries[key] = registry


@pytest.fixture
def deploy_repo(client, api_settings, tmp_path):
    """A real local deploy repo behind the running app's hunt and rule registries.

    ``client`` first: the app lifespan builds the directory-backed registries, and
    these replace them.
    """
    repo = GitopsRepo(local_path=str(tmp_path / "deploy"), push=False)
    crud = GitCrud(repo, default_registry())
    # An empty repo has no base to branch from, so main carries a first commit.
    crud.put("hunts", "seed", dict(_HUNT), "seed")
    return crud


def _store_certutil(crud) -> None:
    """Store the ``certutil`` rule the hunts name, which a hunt write refuses to name until it exists."""
    crud.put(
        "rules", "certutil", {"display_name": "Certutil Abuse", "where_clause": "1 = 1"}, "seed"
    )


def _rule_payload(name: str = "certutil") -> dict:
    return {
        "name": name,
        "display_name": "Certutil Abuse",
        "severity": "high",
        "source": "main",
        "where_clause": "severity = 'high'",
    }


class TestDevPostureIsUnchanged:
    def test_a_hunt_create_in_dev_carries_no_review_header(
        self, client, admin_headers, deploy_repo
    ):
        _store_certutil(deploy_repo)
        _rebind(deploy_repo, environment="dev", mode="team")
        resp = client.post(
            "/api/v1/hunts", json={"name": "windows_hunt", **_HUNT}, headers=admin_headers
        )
        assert resp.status_code == 201, resp.text
        assert "X-DFE-Review-Required" not in resp.headers
        assert (deploy_repo.repo_path / "config" / "hunts" / "windows_hunt.yaml").is_file()


class TestProductionTeamWritesReportReview:
    def test_a_hunt_create_says_review_required_and_names_the_pr(
        self, client, admin_headers, deploy_repo
    ):
        _store_certutil(deploy_repo)
        forge = _RecordingForge(url="http://forge/pr/42")
        _rebind(deploy_repo, environment="production", mode="team", forge=forge)

        resp = client.post(
            "/api/v1/hunts", json={"name": "windows_hunt", **_HUNT}, headers=admin_headers
        )

        assert resp.status_code == 201, resp.text
        assert resp.headers["X-DFE-Review-Required"] == "true"
        assert resp.headers["X-DFE-PR-Url"] == "http://forge/pr/42"
        # main never got the file, so the git-sync sidecar does not serve it
        assert not (deploy_repo.repo_path / "config" / "hunts" / "windows_hunt.yaml").exists()

    @pytest.mark.parametrize(
        ("route", "body", "stored", "kind"),
        [
            pytest.param(
                "/api/v1/hunts",
                {"name": "windows_hunt", **_HUNT},
                "config/hunts/windows_hunt.yaml",
                "hunt",
                id="hunt",
            ),
            pytest.param(
                "/api/v1/rules",
                _rule_payload("unused"),
                "config/rules/unused.yaml",
                "rule",
                id="rule",
            ),
        ],
    )
    @pytest.mark.parametrize("team", [False, True], ids=["dev_solo", "production_team"])
    def test_a_delete_through_the_api_is_a_governed_commit(
        self, client, admin_headers, deploy_repo, route, body, stored, kind, team
    ):
        """Dev commits the delete to main under the standard, production+team to a review branch."""
        if route.endswith("/hunts"):
            _store_certutil(deploy_repo)
        _rebind(deploy_repo, environment="dev", mode="solo")
        assert client.post(route, json=body, headers=admin_headers).status_code == 201
        main_before = deploy_repo.head_revision()
        forge = _RecordingForge(url="http://forge/pr/43")
        if team:
            _rebind(deploy_repo, environment="production", mode="team", forge=forge)

        resp = client.delete(f"{route}/{body['name']}", headers=admin_headers)

        assert resp.status_code == 204
        assert (deploy_repo.repo_path / stored).is_file() is team
        if team:
            assert resp.headers["X-DFE-Review-Required"] == "true"
            assert resp.headers["X-DFE-PR-Url"] == "http://forge/pr/43"
            assert deploy_repo.head_revision() == main_before
            assert forge.calls[0]["title"] == f"{kind}({body['name']}): delete"
            return
        assert "X-DFE-Review-Required" not in resp.headers
        newest = read_log(deploy_repo, limit=1)[0][0]
        assert (newest.ctype, newest.scope, newest.summary) == (kind, body["name"], "delete")
        assert newest.conforming is True

    def test_a_rule_a_hunt_gives_by_its_name_alone_is_not_deleted(
        self, client, admin_headers, deploy_repo
    ):
        _store_certutil(deploy_repo)
        _rebind(deploy_repo, **_DIRECT)

        resp = client.delete("/api/v1/rules/certutil", headers=admin_headers)

        assert resp.status_code == 409
        assert "seed" in resp.text

    @pytest.mark.parametrize(
        ("environment", "mode", "published"),
        [("dev", "solo", 1), ("production", "team", 0)],
        ids=["direct", "review_branch"],
    )
    def test_a_hunt_create_publishes_the_schedule_only_where_the_runner_reads_it(
        self, client, admin_headers, deploy_repo, environment, mode, published
    ):
        """A review branch leaves main as it was, so the schedule KEDA reads has nothing to follow."""
        _store_certutil(deploy_repo)
        publishes: list = []
        _rebind(
            deploy_repo,
            environment=environment,
            mode=mode,
            forge=_RecordingForge(),
            on_change=publishes.append,
        )

        resp = client.post(
            "/api/v1/hunts", json={"name": "windows_hunt", **_HUNT}, headers=admin_headers
        )

        assert resp.status_code == 201, resp.text
        assert len(publishes) == published

    def test_a_rule_create_says_review_required(self, client, admin_headers, deploy_repo):
        forge = _RecordingForge(url="http://forge/pr/44")
        _rebind(deploy_repo, environment="production", mode="team", forge=forge)

        resp = client.post("/api/v1/rules", json=_rule_payload(), headers=admin_headers)

        assert resp.status_code == 201, resp.text
        assert resp.headers["X-DFE-Review-Required"] == "true"
        assert resp.headers["X-DFE-PR-Url"] == "http://forge/pr/44"
        assert forge.calls[0]["title"] == "rule(certutil): create"
        assert not (deploy_repo.repo_path / "config" / "rules" / "certutil.yaml").exists()

    def test_linking_an_alert_destination_to_a_hunt_says_review_required(
        self, client, admin_headers, deploy_repo
    ):
        """The link is a hunt write, so the hunt does not alert until it merges."""
        # The shared app fixture configures no destinations dir, and the destination
        # store itself is not the subject here -- only the hunt write the link makes.
        _registries["alert_destinations"] = AlertDestinationRegistry()
        _store_certutil(deploy_repo)
        _rebind(deploy_repo, environment="dev", mode="solo")
        assert (
            client.post(
                "/api/v1/hunts", json={"name": "windows_hunt", **_HUNT}, headers=admin_headers
            ).status_code
            == 201
        )

        forge = _RecordingForge(url="http://forge/pr/46")
        _rebind(deploy_repo, environment="production", mode="team", forge=forge)
        resp = client.post(
            "/api/v1/alerts/destinations",
            json={"name": "oncall", "url": "slack://token", "hunt_name": "windows_hunt"},
            headers=admin_headers,
        )

        assert resp.status_code == 201, resp.text
        assert resp.headers["X-DFE-Review-Required"] == "true"
        assert resp.headers["X-DFE-PR-Url"] == "http://forge/pr/46"

    @pytest.mark.parametrize("held", [False, True], ids=["direct", "held-for-review"])
    def test_a_destination_delete_takes_it_out_of_every_hunt_in_one_commit(
        self, client, admin_headers, deploy_repo, audit_events, held
    ):
        destinations = AlertDestinationRegistry()
        _registries["alert_destinations"] = destinations
        destinations.add(AlertDestination(name="oncall", url="slack://token"))
        for name, named in (("first", ["oncall", "kept"]), ("second", ["oncall"])):
            deploy_repo.put("hunts", name, {**_HUNT, "alerts": {"destinations": named}}, "seed")
        broken = deploy_repo.repo_path / "config" / "hunts" / "broken.yaml"
        broken.write_bytes(b"alerts: [\n")
        _rebind(
            deploy_repo,
            environment="production" if held else "dev",
            mode="team",
            forge=_RecordingForge(),
        )
        before = deploy_repo.head_revision()

        resp = client.delete("/api/v1/alerts/destinations/oncall", headers=admin_headers)

        assert resp.status_code == 204, resp.text
        assert "oncall" not in destinations
        assert resp.headers.get("X-DFE-Review-Required") == ("true" if held else None)
        (event,) = [e for e in audit_events if e["event"] == "resource.alert_destination.deleted"]
        assert event["details"]["hunts_unlinked"] == ["first", "second"]
        main = [
            deploy_repo.get("hunts", name)["alerts"]["destinations"] for name in ("first", "second")
        ]
        if held:
            assert main == [["oncall", "kept"], ["oncall"]]
            assert deploy_repo.head_revision() == before
            files = deploy_repo.repo.review_branch_files("config/hunts")
            assert len({file.branch for file in files}) == 1
            assert {
                file.name: yaml_utils.yaml_load_string(file.content)["alerts"]["destinations"]
                for file in files
            } == {"first.yaml": ["kept"], "second.yaml": []}
            return
        assert main == [["kept"], []]
        with porcelain.open_repo_closing(str(deploy_repo.repo_path)) as repo:
            assert repo.get_parents(repo.head()) == [before.encode()]

    @pytest.mark.parametrize(
        ("edit", "status", "left"),
        [({"cron": "7 * * * *"}, 204, []), ({"customers": ["org_b"]}, 403, ["oncall"])],
        ids=["another-cron", "another-org"],
    )
    def test_a_destination_delete_reads_a_hunt_edit_that_lands_while_it_runs(
        self, app, client, api_settings, deploy_repo, monkeypatch, edit, status, left
    ):
        define_role(app, "alert_editor", ["alert:*", "hunt:*"], scoped=True)
        caller = caller_in_group(
            app, api_settings, "editor", roles=["alert_editor"], org_ids=["org_a"]
        )
        destinations = AlertDestinationRegistry()
        _registries["alert_destinations"] = destinations
        destinations.add(AlertDestination(name="oncall", url="slack://token"))
        named = {**_HUNT, "alerts": {"destinations": ["oncall"]}}
        deploy_repo.put("hunts", "edited", named, "seed")
        _rebind(deploy_repo, environment="dev", mode="team", forge=_RecordingForge())
        read, edits = HuntConfigRegistry._without_destination, [named | edit]

        def beaten(self, name):
            found = read(self, name)
            if edits:
                deploy_repo.put("hunts", "edited", edits.pop(), "another replica")
            return found

        monkeypatch.setattr(HuntConfigRegistry, "_without_destination", beaten)

        resp = caller.delete("/api/v1/alerts/destinations/oncall")

        assert resp.status_code == status, resp.text
        assert deploy_repo.get("hunts", "edited") == named | edit | {
            "alerts": {"destinations": left}
        }
        assert ("oncall" in destinations) is (status == 403)

    @pytest.mark.parametrize(
        ("method", "helper", "named"),
        [
            ("put", "add_destination_to_hunt", []),
            ("delete", "remove_destination_from_hunt", ["oncall"]),
        ],
    )
    def test_a_destination_change_is_to_the_hunt_the_request_read(
        self, client, admin_headers, deploy_repo, monkeypatch, method, helper, named
    ):
        destinations = AlertDestinationRegistry()
        _registries["alert_destinations"] = destinations
        destinations.add(AlertDestination(name="oncall", url="slack://token"))
        hunt = {**_HUNT, "alerts": {"destinations": named}}
        deploy_repo.put("hunts", "windows_hunt", hunt, "seed")
        _rebind(deploy_repo, environment="dev", mode="solo")
        edited = {**hunt, "customers": ["org_b"]}
        write = getattr(hunts_module, helper)

        def beaten(*args, **kwargs):
            deploy_repo.put("hunts", "windows_hunt", edited, "another replica")
            return write(*args, **kwargs)

        monkeypatch.setattr(hunts_module, helper, beaten)

        resp = client.request(
            method, "/api/v1/hunts/windows_hunt/alert-destinations/oncall", headers=admin_headers
        )

        assert (resp.status_code, resp.json()["code"]) == (409, "conflict")
        assert deploy_repo.get("hunts", "windows_hunt") == edited

    @pytest.mark.parametrize("held", [True, False], ids=["held-for-review", "direct"])
    def test_a_destination_is_linked_to_one_hunt_and_the_list_says_what_waits(
        self, client, admin_headers, deploy_repo, held
    ):
        destinations = AlertDestinationRegistry()
        _registries["alert_destinations"] = destinations
        destinations.add(AlertDestination(name="oncall", url="slack://token"))
        deploy_repo.put("hunts", "windows_hunt", dict(_HUNT), "seed")
        forge = _FindingForge(url="http://forge/pr/47")
        _rebind(deploy_repo, environment="production" if held else "dev", mode="team", forge=forge)
        client.app.state.gitcrud, client.app.state.forge = deploy_repo, forge
        link = "/api/v1/hunts/windows_hunt/alert-destinations/oncall"

        before = deploy_repo.head_revision()
        checked = client.put(link, params={"dry_run": True}, headers=admin_headers)
        assert checked.status_code == 204, checked.text
        assert "X-DFE-Review-Required" not in checked.headers
        assert deploy_repo.head_revision() == before

        first = client.put(link, headers=admin_headers)
        again = client.put(link, headers=admin_headers)

        assert (first.status_code, again.status_code) == (204, 204), first.text + again.text
        assert first.headers.get("X-DFE-Review-Required") == ("true" if held else None)
        stored = deploy_repo.get("hunts", "windows_hunt")
        assert stored.get("alerts") == (None if held else {"destinations": ["oncall"]})
        listed = client.get(
            "/api/v1/alerts/destinations", params={"hunt": "windows_hunt"}, headers=admin_headers
        )
        (item,) = listed.json()["items"]
        assert (item["name"], item["url_scheme"]) == ("oncall", "slack")
        assert item["hunts"] == ([] if held else ["windows_hunt"])
        assert (item["pending_change"], item["review_required"], item["pr_url"]) == (
            ("add", True, "http://forge/pr/47") if held else (None, False, None)
        )
        assert bool(item["review_branch"]) is held

    @pytest.mark.parametrize("held", [True, False], ids=["held-for-review", "direct"])
    def test_a_destination_taken_off_one_hunt_stays_for_the_others(
        self, client, admin_headers, deploy_repo, audit_events, held
    ):
        destinations = AlertDestinationRegistry()
        _registries["alert_destinations"] = destinations
        for name in ("oncall", "kept"):
            destinations.add(
                AlertDestination(name=name, url="slack://token", hunt_name="windows_hunt")
            )
        hunt = {**_HUNT, "alerts": {"destinations": ["oncall", "kept"]}}
        deploy_repo.put("hunts", "windows_hunt", hunt, "seed")
        forge = _FindingForge(url="http://forge/pr/48")
        _rebind(deploy_repo, environment="production" if held else "dev", mode="team", forge=forge)
        client.app.state.gitcrud, client.app.state.forge = deploy_repo, forge
        listing = {"params": {"hunt": "windows_hunt"}, "headers": admin_headers}

        link = "/api/v1/hunts/windows_hunt/alert-destinations/oncall"
        before = deploy_repo.head_revision()
        checked = client.delete(link, params={"dry_run": True}, headers=admin_headers)
        assert checked.status_code == 204, checked.text
        assert deploy_repo.head_revision() == before
        assert destinations.get("oncall").hunt_name == "windows_hunt"

        resp = client.delete(link, headers=admin_headers)

        assert resp.status_code == 204, resp.text
        assert resp.headers.get("X-DFE-Review-Required") == ("true" if held else None)
        main = deploy_repo.get("hunts", "windows_hunt")["alerts"]["destinations"]
        assert main == (["oncall", "kept"] if held else ["kept"])
        # Its owner no longer takes it with it, once the change is in.
        assert destinations.get("oncall").hunt_name == ("windows_hunt" if held else None)
        (event,) = [e for e in audit_events if e["event"] == "resource.hunt.updated"]
        assert event["details"]["destination_unlinked"] == "oncall"

        listed = client.get("/api/v1/alerts/destinations", **listing).json()["items"]
        waiting = {item["name"]: (item["pending_change"], item["pr_url"]) for item in listed}
        unchanged = {"kept": (None, None)}
        assert waiting == unchanged | ({"oncall": ("remove", "http://forge/pr/48")} if held else {})

        # Another hunt's review with a damaged commit leaves this one's change on the list.
        torn = "dfe/hunt/other_hunt/1"
        deploy_repo.repo.publish({"governance/hunts/other_hunt.yaml": "a: 1\n"}, "r", branch=torn)
        sha = deploy_repo.repo.branch_heads().refs[f"refs/heads/{torn}".encode()].decode()
        commit = deploy_repo.repo.path / ".git" / "objects" / sha[:2] / sha[2:]
        commit.chmod(0o644)
        commit.write_bytes(b"torn")
        listed = client.get("/api/v1/alerts/destinations", **listing).json()["items"]
        assert {item["name"]: item["pending_change"] for item in listed} == {
            name: change for name, (change, _url) in waiting.items()
        }

        # Deleted everywhere since, it is still on the hunt until the review merges.
        destinations.remove("oncall")
        listed = client.get("/api/v1/alerts/destinations", **listing).json()["items"]
        names = {item["name"]: item["pending_change"] for item in listed}
        assert names == {"kept": None} | ({"oncall": "remove"} if held else {})

        listing["params"]["search"] = "ONC"
        found = client.get("/api/v1/alerts/destinations", **listing)
        assert found.status_code == 200, found.text
        assert [item["name"] for item in found.json()["items"]] == (["oncall"] if held else [])

    @pytest.mark.parametrize(
        ("method", "hunt", "destination", "status"),
        [
            ("put", "no_such_hunt", "oncall", 404),
            ("put", "windows_hunt", "no_such", 404),
            ("delete", "no_such_hunt", "oncall", 404),
            ("delete", "windows_hunt", "oncall", 404),
        ],
        ids=["link-no-hunt", "link-no-destination", "unlink-no-hunt", "unlink-not-on-the-hunt"],
    )
    def test_a_link_to_nothing_is_404_and_writes_nothing(
        self, client, admin_headers, deploy_repo, method, hunt, destination, status
    ):
        destinations = AlertDestinationRegistry()
        _registries["alert_destinations"] = destinations
        destinations.add(AlertDestination(name="oncall", url="slack://token"))
        deploy_repo.put("hunts", "windows_hunt", dict(_HUNT), "seed")
        _rebind(deploy_repo, environment="dev", mode="solo")
        before = deploy_repo.head_revision()

        resp = client.request(
            method, f"/api/v1/hunts/{hunt}/alert-destinations/{destination}", headers=admin_headers
        )

        assert resp.status_code == status, resp.text
        assert deploy_repo.head_revision() == before

    @pytest.mark.parametrize("method", ["put", "delete"])
    def test_linking_takes_the_right_to_edit_the_hunt(
        self, client, viewer_headers, deploy_repo, method
    ):
        _registries["alert_destinations"] = AlertDestinationRegistry()
        before = deploy_repo.head_revision()

        resp = client.request(
            method, "/api/v1/hunts/seed/alert-destinations/oncall", headers=viewer_headers
        )

        assert resp.status_code == 403, resp.text
        assert deploy_repo.head_revision() == before

    def test_unreadable_review_branches_leave_the_list_answering_from_main(
        self, client, admin_headers, deploy_repo, monkeypatch
    ):
        destinations = AlertDestinationRegistry()
        _registries["alert_destinations"] = destinations
        destinations.add(AlertDestination(name="oncall", url="slack://token"))
        deploy_repo.put(
            "hunts", "windows_hunt", {**_HUNT, "alerts": {"destinations": ["oncall"]}}, "seed"
        )
        _rebind(deploy_repo, environment="production", mode="team", forge=_FindingForge())

        def unreachable(*_args, **_kwargs):
            raise GitopsRemoteError("the deploy repo can't be reached")

        monkeypatch.setattr(HuntConfigRegistry, "destination_changes_in_review", unreachable)

        listed = client.get(
            "/api/v1/alerts/destinations", params={"hunt": "windows_hunt"}, headers=admin_headers
        )

        assert listed.status_code == 200, listed.text
        (item,) = listed.json()["items"]
        assert (item["name"], item["pending_change"]) == ("oncall", None)

    @pytest.mark.parametrize("held", [True, False], ids=["held-for-review", "refused"])
    def test_a_hunt_delete_that_has_not_landed_keeps_its_alert_destinations(
        self, client, admin_headers, deploy_repo, monkeypatch, audit_events, held
    ):
        """The hunt still runs and alerts, and a removed destination's webhook is gone for good."""
        destinations = AlertDestinationRegistry()
        _registries["alert_destinations"] = destinations
        for name in ("oncall", "shared"):
            destinations.add(
                AlertDestination(name=name, url="slack://token", hunt_name="windows_hunt")
            )
        hunt = {**_HUNT, "alerts": {"destinations": ["oncall", "shared"]}}
        deploy_repo.put("hunts", "windows_hunt", hunt, "seed")
        other = {**_HUNT, "alerts": {"destinations": ["shared"]}}
        deploy_repo.put("hunts", "other_hunt", other, "seed")
        _rebind(
            deploy_repo,
            environment="production" if held else "dev",
            mode="team",
            forge=_RecordingForge(),
        )
        if not held:

            def refuse(*_args, **_kwargs):
                raise GitopsUnavailableError("the deploy repo can't be reached")

            monkeypatch.setattr(HuntConfigRegistry, "delete", refuse)

        resp = client.delete("/api/v1/hunts/windows_hunt", headers=admin_headers)

        assert resp.status_code == (204 if held else 503), resp.text
        assert destinations.resolve("oncall") == "slack://token"
        assert destinations.get("oncall").hunt_name == "windows_hunt"
        assert destinations.get("shared").hunt_name == (None if held else "windows_hunt")
        assert _left_behind(audit_events) == ([["oncall"]] if held else [])

    @pytest.mark.parametrize(
        ("fault", "other", "left"),
        [
            pytest.param(SecretsError, None, ["b"], id="backend-refuses-one"),
            pytest.param(OSError, None, ["b"], id="disk-refuses-one"),
            pytest.param("list", None, ["a", "b", "c"], id="cannot-list"),
            pytest.param(None, b"alerts: [\n", ["a", "b", "c"], id="other-hunt-unparsable"),
            pytest.param(None, b"- a\n", ["a", "b", "c"], id="other-hunt-a-list"),
            pytest.param(None, b"just text\n", ["a", "b", "c"], id="other-hunt-a-string"),
            pytest.param(None, b"a: \xff\xfe\n", ["a", "b", "c"], id="other-hunt-not-utf8"),
            pytest.param(None, b"a: 2026-13-45\n", ["a", "b", "c"], id="other-hunt-bad-date"),
            pytest.param(None, b"a: !!int x\n", ["a", "b", "c"], id="other-hunt-bad-int"),
        ],
    )
    def test_a_clean_up_that_fails_does_not_fail_the_delete(
        self, client, admin_headers, deploy_repo, audit_events, fault, other, left
    ):
        class Faulty(AlertDestinationRegistry):
            def list(self):
                if fault == "list":
                    raise SecretsError("the secrets backend can't be reached")
                return super().list()

            def remove(self, name):
                if name == "b" and isinstance(fault, type):
                    raise fault("refused")
                return super().remove(name)

        destinations = Faulty()
        _registries["alert_destinations"] = destinations
        for name in ("a", "b", "c"):
            destinations.add(AlertDestination(name=name, url="slack://t", hunt_name="gone"))
        deploy_repo.put(
            "hunts", "gone", {**_HUNT, "alerts": {"destinations": ["a", "b", "c"]}}, "x"
        )
        if other is not None:
            (deploy_repo.repo_path / "config" / "hunts" / "other.yaml").write_bytes(other)
        _rebind(deploy_repo, environment="dev", mode="team", forge=_RecordingForge())

        resp = client.delete("/api/v1/hunts/gone", headers=admin_headers)

        assert resp.status_code == 204, resp.text
        assert sorted(d.name for d in AlertDestinationRegistry.list(destinations)) == left
        assert _left_behind(audit_events) == ([left] if left else [])

    def test_no_forge_still_reports_review_rather_than_committing_to_main(
        self, client, admin_headers, deploy_repo
    ):
        """No forge means no PR to name, but the change is still off main."""
        _store_certutil(deploy_repo)
        _rebind(deploy_repo, environment="production", mode="team")
        main_before = deploy_repo.head_revision()

        resp = client.post(
            "/api/v1/hunts", json={"name": "windows_hunt", **_HUNT}, headers=admin_headers
        )

        assert resp.status_code == 201, resp.text
        assert resp.headers["X-DFE-Review-Required"] == "true"
        assert "X-DFE-PR-Url" not in resp.headers
        assert deploy_repo.head_revision() == main_before


_FROM_SEARCH = "/api/v1/rules/from-hyperdx"


def _search(start: int = 1, where: str = "severity = 'high'") -> dict:
    """The body a Search view sends, whose time window moves with every try."""
    sql = (
        f"SELECT _timestamp,_json FROM dfe.events WHERE (_timestamp >= "
        f"fromUnixTimestamp64Milli({start}) AND _timestamp <= "
        f"fromUnixTimestamp64Milli({start + 9})) AND ({where}) ORDER BY _timestamp DESC LIMIT 200"
    )
    return {"raw_sql": sql, "saved_search_name": "Slow Search"}


_REVIEWED = {"environment": "production", "mode": "team"}
_DIRECT = {"environment": "dev", "mode": "solo"}


def _stored(rule_id: str, label: str = "Slow Search", where: str = "(severity = 'high')") -> Rule:
    """The rule a create from ``_search()`` stores, under any id."""
    return Rule(
        rule_id=rule_id,
        name=label,
        source="events",
        source_db="dfe",
        source_table="events",
        where_clause=where,
    )


class _InAMinute(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime.now(tz) + timedelta(minutes=1)


def _caller_of(app, settings, name: str, org: str, *, days_old: int = 1):
    """A client for a new account held to *org*, made *days_old* days ago."""
    client = caller_in_group(app, settings, name, roles=["org_author"], org_ids=[org])
    accounts = app.state.account_store
    account = accounts.get(name)
    made = datetime.fromisoformat(account.created_at) - timedelta(days=days_old)
    accounts.put(account.model_copy(update={"created_at": made.isoformat()}))
    token = session_token(app, settings, {"sub": name})
    client.headers.update({"Authorization": f"Bearer {token}"})
    return client


@pytest.mark.usefixtures("rule_sources")
class TestARepeatedCreateFromSearchUnderReview:
    """In production+team the first create's rule waits on a review branch, never on main."""

    @staticmethod
    def _create(client, headers, body):
        resp = client.post(_FROM_SEARCH, json=body, headers=headers)
        assert resp.status_code == 201, resp.text
        return resp

    @pytest.mark.parametrize("forge", [None, _RecordingForge()], ids=["no_forge", "forge"])
    def test_a_repeat_opens_no_second_review(self, client, admin_headers, deploy_repo, forge):
        _rebind(deploy_repo, environment="production", mode="team", forge=forge)
        first = self._create(client, admin_headers, _search())
        [change] = deploy_repo.repo.review_branch_files("config/rules")

        for start in (2, 3):
            again = self._create(client, admin_headers, _search(start))
            assert again.json()["id"] == first.json()["id"] == "slow-search"
            assert again.headers["X-DFE-Review-Required"] == "true"
            assert again.json()["warnings"][-1] == (
                f"A rule for this search is already waiting for review (branch {change.branch}), "
                "so no new one was made. Its alert volume was not measured again."
            )

        assert deploy_repo.repo.review_branch_files("config/rules") == [change]
        if forge is not None:
            assert [call["head"] for call in forge.calls] == [change.branch]

    def test_another_replica_finds_the_waiting_rule(
        self, client, admin_headers, deploy_repo, tmp_path
    ):
        remote = tmp_path / "remote.git"
        porcelain.init(str(remote), bare=True).close()
        seed = str(deploy_repo.repo_path)
        porcelain.push(seed, str(remote), porcelain.active_branch(seed) + b":refs/heads/main")
        first, second = (
            GitCrud(
                GitopsRepo(local_path=str(tmp_path / name), repo_url=str(remote), push=True),
                default_registry(),
            )
            for name in ("a", "b")
        )
        forge = _RecordingForge()
        _rebind(first, environment="production", mode="team", forge=forge)
        self._create(client, admin_headers, _search())
        _rebind(second, environment="production", mode="team", forge=forge)

        again = self._create(client, admin_headers, _search(2))

        assert again.json()["id"] == "slow-search"
        assert len(forge.calls) == 1

    def test_a_different_search_takes_the_next_id(self, client, admin_headers, deploy_repo):
        _rebind(deploy_repo, environment="production", mode="team", forge=_RecordingForge())
        wheres = ("severity = 'high'", "severity = 'low'")

        made, again = (
            [
                self._create(client, admin_headers, _search(start, where)).json()["id"]
                for where in wheres
            ]
            for start in (1, 2)
        )

        assert made == again == ["slow-search", "slow-search-2"]

    @pytest.mark.parametrize("text", [*UNREADABLE.values(), "where_clause: [1]\n", ""])
    @pytest.mark.parametrize(
        ("of", "made"), [("slow-search", "slow-search-2"), ("other", "slow-search")]
    )
    def test_a_branch_file_that_is_no_rule_only_takes_its_id(
        self, client, admin_headers, deploy_repo, text, of, made
    ):
        _rebind(deploy_repo, environment="production", mode="team", forge=_RecordingForge())
        deploy_repo.repo.publish(
            {f"config/rules/{of}.yaml": text}, "r", branch=f"dfe/rule/rules-{of}/1"
        )

        assert self._create(client, admin_headers, _search()).json()["id"] == made

    @pytest.mark.parametrize("text", [*UNREADABLE.values(), "where_clause: [1]\n", ""])
    def test_a_file_on_main_that_is_no_rule_only_takes_its_id(
        self, client, admin_headers, deploy_repo, text
    ):
        _rebind(deploy_repo, **_REVIEWED)
        deploy_repo.repo.publish({"config/rules/slow-search.yaml": text}, "by hand")

        assert self._create(client, admin_headers, _search()).json()["id"] == "slow-search-2"

    def test_only_a_branch_named_for_this_search_is_read(
        self, client, admin_headers, deploy_repo, monkeypatch
    ):
        _rebind(deploy_repo, environment="production", mode="team", forge=_RecordingForge())
        for name in ("Slow Search", "Slow Search 7", "Slow", "Slow Searches"):
            self._create(client, admin_headers, {**_search(), "saved_search_name": name})
        read = []
        compare = repo_module._branch_changes
        monkeypatch.setattr(
            repo_module,
            "_branch_changes",
            lambda repo, ref, *rest, **named: (
                read.append(ref.split(b"/")[4]) or compare(repo, ref, *rest, **named)
            ),
        )

        assert self._create(client, admin_headers, _search(2)).json()["id"] == "slow-search"
        assert sorted(read) == [b"rules-slow-search", b"rules-slow-search-7"]

    def test_only_the_branch_that_holds_this_search_has_its_history_walked(
        self, client, admin_headers, deploy_repo, monkeypatch
    ):
        """The walk is the slow part, and rules made from unnamed searches all share one name."""
        _rebind(deploy_repo, **_DIRECT)
        self._create(client, admin_headers, _search())
        _rebind(deploy_repo, environment="production", mode="team", forge=_RecordingForge())
        for number in range(3):
            self._create(client, admin_headers, _search(where=f"a = {number}"))
        walked = []
        find = graph.find_merge_base
        monkeypatch.setattr(
            graph, "find_merge_base", lambda repo, ids: walked.append(ids[0]) or find(repo, ids)
        )

        made = [
            self._create(client, admin_headers, _search(2, where)).json()["id"]
            for where in ("a = 3", "a = 1", "severity = 'high'")
        ]

        assert made == ["slow-search-5", "slow-search-3", "slow-search"]
        assert len(set(walked)) == 1

    def test_a_rule_whose_branch_name_reads_the_same_is_not_the_repeat(
        self, client, admin_headers, deploy_repo
    ):
        """A branch name drops a trailing dash, so both rules' branches are named alike."""
        _rebind(deploy_repo, environment="production", mode="team", forge=_RecordingForge())
        named = {
            "name": "slow-search-",
            "display_name": "Slow Search",
            "source": "events",
            "where_clause": "(severity = 'high')",
        }
        assert client.post("/api/v1/rules", json=named, headers=admin_headers).status_code == 201
        [change] = deploy_repo.repo.review_branch_files("config/rules")
        assert change.branch.startswith("dfe/rule/rules-slow-search/")

        assert self._create(client, admin_headers, _search(2)).json()["id"] == "slow-search-2"

    @pytest.mark.parametrize(
        ("hunt_name", "hunt_on_main", "made"),
        [
            pytest.param(None, None, "slow-search", id="no hunt"),
            pytest.param("nightly", None, "slow-search-2", id="hunt not on main"),
            pytest.param("nightly", {"theirs": ["t-theirs"]}, "slow-search-2", id="another org's"),
            pytest.param("nightly", {"ours": ["t-ours"]}, "slow-search", id="its own"),
        ],
    )
    def test_a_held_caller_is_told_of_a_waiting_rule_only_under_a_hunt_it_sees(
        self, app, api_settings, client, admin_headers, deploy_repo, hunt_name, hunt_on_main, made
    ):
        for org in ("ours", "theirs"):
            app.state.org_registry.create(org, org_ids=[f"t-{org}"])
        define_role(app, "org_author", ["rule:*"], scoped=True)
        held = caller_in_group(app, api_settings, "author", roles=["org_author"], org_ids=["ours"])
        if hunt_on_main:
            _rebind(deploy_repo, environment="dev", mode="solo")
            plant_hunt(
                get_hunt_config_registry(),
                "nightly",
                ["another"],
                source="dfe.events",
                customers=hunt_on_main,
            )
        _rebind(deploy_repo, environment="production", mode="team", forge=_RecordingForge())
        self._create(client, admin_headers, {**_search(), "hunt_name": hunt_name})
        [change] = deploy_repo.repo.review_branch_files("config/rules")

        answer = self._create(held, None, {**_search(2), "hunt_name": hunt_name})

        assert answer.json()["id"] == made
        assert (change.branch in answer.text) is (made == "slow-search")

    def test_a_held_caller_is_told_of_its_own_waiting_rule_under_a_hunt_in_review(
        self, app, api_settings, client, deploy_repo
    ):
        """Main can't say whose orgs the hunt reads, so another caller is still told nothing."""
        define_role(app, "org_author", ["rule:*"], scoped=True)
        for org in ("ours", "theirs"):
            app.state.org_registry.create(org, org_ids=[f"t-{org}"])
        author, other = (
            _caller_of(app, api_settings, name, org)
            for name, org in (("author", "ours"), ("other", "theirs"))
        )
        forge = _RecordingForge()
        _rebind(deploy_repo, **_REVIEWED, forge=forge)
        bodies = [{**_search(start), "hunt_name": "nightly"} for start in range(1, 5)]

        own = [self._create(author, None, body).json()["id"] for body in bodies[:3]]
        theirs = self._create(other, None, bodies[3])

        assert own == ["slow-search"] * 3
        assert theirs.json()["id"] == "slow-search-2"
        assert forge.calls[0]["head"] not in theirs.text
        assert len(forge.calls) == 2

    def test_an_api_key_is_told_of_its_own_waiting_rule_and_a_later_key_is_not(
        self, app, client, deploy_repo, monkeypatch
    ):
        define_role(app, "org_author", ["rule:*"], scoped=True)
        app.state.org_registry.create("ours", org_ids=["t-ours"])
        app.state.group_store.create("authors", roles=["org_author"])
        app.state.group_store.update("authors", org_ids=["ours"])
        _rebind(deploy_repo, **_REVIEWED)
        keys = app.state.api_key_store
        body = {**_search(), "hunt_name": "nightly"}
        made, first = keys.create("console", groups=["authors"])
        # A commit's time is in whole seconds, so the rule is made well after its key.
        now = time.time
        monkeypatch.setattr(time, "time", lambda: now() + 5)

        own = [self._create(client, {"X-API-Key": first}, body).json()["id"] for _ in range(2)]
        keys.revoke(made.short_token)
        monkeypatch.setattr(api_keys, "datetime", _InAMinute)
        _, second = keys.create("console", groups=["authors"])
        later = self._create(client, {"X-API-Key": second}, body).json()["id"]

        assert own == ["slow-search"] * 2
        assert later == "slow-search-2"

    def test_a_waiting_rule_is_not_told_to_a_later_account_of_its_authors_name(
        self, app, api_settings, client, deploy_repo
    ):
        define_role(app, "org_author", ["rule:*"], scoped=True)
        for org in ("ours", "theirs"):
            app.state.org_registry.create(org, org_ids=[f"t-{org}"])
        author = _caller_of(app, api_settings, "author", "ours")
        forge = _RecordingForge()
        _rebind(deploy_repo, **_REVIEWED, forge=forge)
        body = {**_search(), "hunt_name": "nightly"}
        assert self._create(author, None, body).json()["id"] == "slow-search"
        app.state.account_store.delete("author")
        app.state.group_store.remove_member("author-group", "author")
        app.state.group_store.delete("author-group")

        later = _caller_of(app, api_settings, "author", "theirs", days_old=-1)
        answer = self._create(later, None, body)

        assert answer.json()["id"] == "slow-search-2"
        assert forge.calls[0]["head"] not in answer.text

    @pytest.mark.parametrize("posture", [_REVIEWED, _DIRECT], ids=["waiting", "on main"])
    def test_a_rule_with_another_condition_is_not_parsed(
        self, client, admin_headers, deploy_repo, monkeypatch, posture
    ):
        """Parsing is the slow part of a large rule, and unnamed searches all share one name."""
        _rebind(deploy_repo, **posture)
        for number in range(3):
            self._create(client, admin_headers, _search(where=f"a = {number}"))
        _rebind(deploy_repo, **_REVIEWED)
        parsed = []
        load = yaml_utils._safe_load
        monkeypatch.setattr(
            yaml_utils, "_safe_load", lambda text, name: parsed.append(text) or load(text, name)
        )

        def conditions_parsed(where: str) -> set[str]:
            parsed.clear()
            self._create(client, admin_headers, _search(2, where))
            rules = [load(text, "") for text in parsed if "\nwhere_clause: " in text]
            return {rule["where_clause"] for rule in rules}

        assert conditions_parsed("a = 1") == {"(a = 1)"}
        assert conditions_parsed("a = 9") <= {"(a = 9)"}

    @pytest.mark.parametrize("posture", [_REVIEWED, _DIRECT], ids=["waiting", "on main"])
    @pytest.mark.parametrize(
        ("label", "older"),
        [("x" * 127 + " tail", "x" * 127 + "-"), ("y" * 125 + "--- tail", "y" * 125 + "--2")],
        ids=["first", "numbered"],
    )
    def test_a_rule_an_older_engine_named_with_the_cut_dash_is_the_repeat(
        self, client, admin_headers, deploy_repo, label, older, posture
    ):
        _rebind(deploy_repo, **posture)
        get_rule_registry().save(_stored(older, label))
        forge = _RecordingForge()
        _rebind(deploy_repo, **_REVIEWED, forge=forge)

        again = self._create(client, admin_headers, {**_search(), "saved_search_name": label})

        assert again.json()["id"] == older
        assert forge.calls == []

    def test_a_long_name_cut_at_a_dash_is_found_again(self, client, admin_headers, deploy_repo):
        _rebind(deploy_repo, **_REVIEWED)
        named = {"saved_search_name": "x" * 127 + " tail"}

        made = [
            self._create(client, admin_headers, {**_search(start), **named}).json()["id"]
            for start in (1, 2)
        ]

        assert made == ["x" * 127] * 2

    def test_a_rule_on_a_branch_named_for_another_is_not_the_repeat(
        self, client, admin_headers, deploy_repo
    ):
        _rebind(deploy_repo, **_REVIEWED)
        name = "slow-search-7"
        get_rule_registry().save(_stored(name, where="(severity = 'low')"))
        deploy_repo.put(
            "rules",
            name,
            rule_to_yaml_dict(_stored(name)),
            "by hand",
            branch="dfe/rule/rules-slow-search/1",
        )

        assert self._create(client, admin_headers, _search()).json()["id"] == "slow-search-2"

    def test_an_edit_to_a_rule_stored_in_another_case_is_not_the_repeat(
        self, client, admin_headers, deploy_repo
    ):
        _rebind(deploy_repo, **_DIRECT)
        get_rule_registry().save(_stored("Slow-Search", where="(severity = 'low')"))
        _rebind(deploy_repo, **_REVIEWED)
        get_rule_registry().save(_stored("Slow-Search"))

        assert self._create(client, admin_headers, _search()).json()["id"] == "slow-search-2"

    def test_the_lowest_number_of_two_equal_waiting_rules_is_the_repeat(
        self, client, admin_headers, deploy_repo
    ):
        _rebind(deploy_repo, **_REVIEWED)
        for name in ("slow-search-10", "slow-search-9"):
            get_rule_registry().save(_stored(name))

        assert self._create(client, admin_headers, _search()).json()["id"] == "slow-search-9"

    def test_a_merged_branch_left_behind_frees_the_id_of_a_deleted_rule(
        self, client, admin_headers, deploy_repo
    ):
        _rebind(deploy_repo, **_REVIEWED)
        self._create(client, admin_headers, _search())
        [change] = deploy_repo.repo.review_branch_files("config/rules")
        porcelain.merge(
            str(deploy_repo.repo_path),
            change.branch.encode(),
            author=b"t <t@t>",
            committer=b"t <t@t>",
        )
        _rebind(deploy_repo, **_DIRECT)
        get_rule_registry().delete("slow-search")
        forge = _RecordingForge()
        _rebind(deploy_repo, **_REVIEWED, forge=forge)

        made = self._create(client, admin_headers, _search(where="severity = 'low'"))

        assert made.json()["id"] == "slow-search"
        assert len(forge.calls) == 1

    def test_an_id_a_hunt_in_review_names_is_not_used_again(
        self, client, admin_headers, deploy_repo
    ):
        """The hunt would run the new rule once it merged."""
        _rebind(deploy_repo, **_DIRECT)
        self._create(client, admin_headers, _search())
        _rebind(deploy_repo, **_REVIEWED)
        hunt = {"name": "nightly", **_HUNT, "rules": ["slow-search"]}
        assert client.post("/api/v1/hunts", json=hunt, headers=admin_headers).status_code == 201
        _rebind(deploy_repo, **_DIRECT)
        get_rule_registry().delete("slow-search")
        _rebind(deploy_repo, **_REVIEWED)

        made = self._create(client, admin_headers, _search(where="severity = 'low'"))

        assert made.json()["id"] == "slow-search-2"

    def test_a_merged_rule_answers_as_stored(self, client, admin_headers, deploy_repo):
        """A squash merge puts the rule on main and leaves the review branch behind."""
        _rebind(deploy_repo, environment="production", mode="team", forge=_RecordingForge())
        self._create(client, admin_headers, _search())
        _rebind(deploy_repo, environment="dev", mode="solo")
        self._create(client, admin_headers, _search())
        _rebind(deploy_repo, environment="production", mode="team", forge=_RecordingForge())

        again = self._create(client, admin_headers, _search(2))

        assert again.json()["id"] == "slow-search"
        assert "X-DFE-Review-Required" not in again.headers
        assert "already saved" in again.json()["warnings"][-1]

        rules = get_rule_registry()
        edited = rules.get("slow-search").model_copy(update={"severity": "low"})
        _rebind(deploy_repo, environment="dev", mode="solo")
        get_rule_registry().save(edited)
        _rebind(deploy_repo, environment="production", mode="team", forge=_RecordingForge())

        # What the merged branch held is no longer the rule.
        assert self._create(client, admin_headers, _search(3)).json()["id"] == "slow-search-2"

    def test_an_edit_waiting_for_review_is_not_the_rule(self, client, admin_headers, deploy_repo):
        _rebind(deploy_repo, environment="dev", mode="solo")
        self._create(client, admin_headers, _search())
        _rebind(deploy_repo, environment="production", mode="team", forge=_RecordingForge())
        edit = client.put(
            "/api/v1/rules/slow-search",
            json={
                "severity": "medium",
                "user_sql": "SELECT * FROM dfe.events WHERE (severity = 'low')",
            },
            headers=admin_headers,
        )
        assert edit.headers["X-DFE-Review-Required"] == "true"

        made = self._create(client, admin_headers, _search(where="severity = 'low'"))

        assert made.json()["id"] == "slow-search-2"
