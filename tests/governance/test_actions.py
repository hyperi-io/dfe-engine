#  Project:      dfe-engine
#  File:         tests/governance/test_actions.py
#  Purpose:      Tests for defined-action store + atomic invoke + policy enforcement
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Defined actions over a real local gitops repo (no mocks)."""

from pathlib import Path

import pytest

from dfe_engine.appmgmt import contract
from dfe_engine.gitcrud import (
    GitCrud,
    ResourceClass,
    ResourceClassRegistry,
    default_registry,
    get_path,
)
from dfe_engine.gitops.repo import GitopsRepo
from dfe_engine.governance import (
    ActionDef,
    ActionForbiddenError,
    ActionStore,
    PolicyStore,
    ProtectedPolicy,
    ProtectedVarError,
    VarChange,
)
from dfe_engine.governance.actions import InvalidDocumentError
from dfe_engine.governance.policies import _POLICY_CLASS
from dfe_engine.governance.seed import ACTIONS_SUBDIR, pending_seed
from dfe_engine.yaml_utils import yaml_load_string

CONTRACT_FIXTURES = Path(__file__).parents[1] / "fixtures" / "contract"


@pytest.fixture
def crud(tmp_path):
    repo = GitopsRepo(local_path=str(tmp_path / "deploy"), push=False)
    registry = ResourceClassRegistry(
        [
            ResourceClass("helmvars", "values", rbac_prefix="helmvars"),
            ResourceClass("packs", "packs", rbac_prefix="packs"),
            ResourceClass("actions", "governance/actions", rbac_prefix="governance"),
            ResourceClass("policies", "governance/policies", rbac_prefix="governance"),
            ResourceClass("roles", "governance/rbac/roles", rbac_prefix="governance"),
        ]
    )
    return GitCrud(repo, registry)


@pytest.fixture
def store(crud):
    return ActionStore(crud)


def _scale_action():
    return ActionDef(
        name="scale-receiver",
        description="Scale the receiver",
        required_action="action:invoke:scale-receiver",
        changes=[
            VarChange(cls="helmvars", name="receiver-default", path="keda.minReplicas", value=3),
            VarChange(cls="helmvars", name="receiver-default", path="keda.maxReplicas", value=10),
        ],
    )


def test_action_store_crud_round_trips(store):
    store.save(_scale_action(), actor="admin")
    assert store.list() == ["scale-receiver"]
    got = store.get("scale-receiver")
    assert got.required_action == "action:invoke:scale-receiver"
    assert len(got.changes) == 2
    store.delete("scale-receiver", actor="admin")
    assert store.list() == []


def test_invoke_applies_all_changes_in_one_commit(store, crud):
    store.save(_scale_action(), actor="admin")
    res = store.invoke("scale-receiver", actor="bob")
    assert res.changed is True
    assert res.commit_sha
    doc = crud.get("helmvars", "receiver-default")
    assert doc["keda"]["minReplicas"] == 3
    assert doc["keda"]["maxReplicas"] == 10
    # diff captured old (None) -> new
    by_path = {d["path"]: d for d in res.diff}
    assert by_path["keda.minReplicas"]["old"] is None
    assert by_path["keda.minReplicas"]["new"] == 3


def test_dry_run_does_not_commit(store, crud):
    store.save(_scale_action(), actor="admin")
    res = store.invoke("scale-receiver", actor="bob", dry_run=True)
    assert res.dry_run is True
    assert res.commit_sha is None
    assert len(res.diff) == 2
    # nothing written
    from dfe_engine.gitcrud import ResourceNotFoundError

    with pytest.raises(ResourceNotFoundError):
        crud.get("helmvars", "receiver-default")


def test_invoke_blocked_by_protected_policy_is_atomic(store, crud):
    # lock keda.minReplicas on every helmvars resource
    crud.put(
        _POLICY_CLASS,
        "lockdown",
        ProtectedPolicy(name="lockdown", protected=["helmvars:*:keda.minReplicas"]).model_dump(),
        actor="admin",
    )
    store.save(_scale_action(), actor="admin")
    policy = PolicyStore(crud)
    with pytest.raises(ProtectedVarError):
        store.invoke("scale-receiver", actor="bob", policy=policy)
    # atomic: the second (unprotected) change must NOT have landed either
    from dfe_engine.gitcrud import ResourceNotFoundError

    with pytest.raises(ResourceNotFoundError):
        crud.get("helmvars", "receiver-default")


def test_action_cannot_change_governance_class(store, crud):
    # SECURITY: an action that writes RBAC (governance class) is privilege escalation
    evil = ActionDef(
        name="escalate",
        description="sneaky",
        required_action="action:invoke:escalate",
        changes=[VarChange(cls="roles", name="admin", path="permissions", value=["*"])],
    )
    store.save(evil, actor="admin")
    from dfe_engine.governance import ActionForbiddenError

    with pytest.raises(ActionForbiddenError):
        store.invoke("escalate", actor="bob")
    # nothing was written
    from dfe_engine.gitcrud import ResourceNotFoundError

    with pytest.raises(ResourceNotFoundError):
        crud.get("roles", "admin")


def test_an_action_cannot_change_an_install_record(store, crud):
    crud.put("packs", "bakery", {"name": "bakery", "orgs": ["org_a"]}, actor="admin")
    widen = ActionDef(
        name="widen",
        description="x",
        required_action="action:invoke:widen",
        changes=[VarChange(cls="packs", name="bakery", path="orgs", value=["org_a", "org_b"])],
    )
    store.save(widen, actor="admin")

    with pytest.raises(ActionForbiddenError, match="update the pack instead"):
        store.invoke("widen", actor="bob")

    assert crud.get("packs", "bakery")["orgs"] == ["org_a"]


ENGINE_OVERLAY = "dfe-engine-default-values"
ENGINE_DEPLOY = {"service": "dfe-engine", "instance": "default"}
FETCHER_OVERLAY = "dfe-fetcher-feed-values"


def _dial(name, path="huntRunner.enabled", value=False):
    return ActionDef(
        name="dial",
        description="x",
        required_action="action:invoke:dial",
        changes=[VarChange(cls="helmvars", name=name, path=path, value=value)],
    )


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        (None, {"deploy": ENGINE_DEPLOY, "huntRunner": {"enabled": False}}),
        (
            {"deploy": ENGINE_DEPLOY, "replicaCount": 2},
            {"deploy": ENGINE_DEPLOY, "replicaCount": 2, "huntRunner": {"enabled": False}},
        ),
    ],
    ids=["new-overlay-gets-its-deploy-block", "existing-overlay-is-left-as-it-is"],
)
def test_an_action_on_an_app_overlay_leaves_the_instance_deployable(store, crud, stored, expected):
    """A values file without ``deploy`` yields no Application, so the dial would change nothing."""
    if stored is not None:
        crud.put("helmvars", ENGINE_OVERLAY, stored, actor="admin")
    store.save(_dial(ENGINE_OVERLAY), actor="admin")
    store.invoke("dial", actor="bob")
    assert crud.get("helmvars", ENGINE_OVERLAY) == expected


@pytest.mark.parametrize(
    ("name", "ceiling", "other", "refusal"),
    [
        (ENGINE_OVERLAY, None, None, None),
        (ENGINE_OVERLAY, 1, None, None),
        (ENGINE_OVERLAY, None, "dfe-engine-other-values", "already deployed: other"),
        (FETCHER_OVERLAY, 0, None, "runs no dfe-fetcher at all"),
        (FETCHER_OVERLAY, 1, "dfe-fetcher-first-values", "bound to first"),
        (FETCHER_OVERLAY, None, None, "instances follow their source"),
        ("dfe-ui-default-values", None, None, None),
    ],
    ids=[
        "single-app-default-seeds",
        "single-app-default-under-its-ceiling-seeds",
        "single-app-second-instance-refused",
        "per-config-app-over-a-zero-ceiling-refused",
        "per-config-app-over-its-ceiling-refused",
        "per-config-app-follows-its-source-refused",
        "another-single-app-seeds",
    ],
)
def test_a_dial_never_creates_an_instance_the_instance_api_would_refuse(
    crud, name, ceiling, other, refusal
):
    store = ActionStore(crud, instance_ceiling=lambda _app: ceiling)
    if other is not None:
        crud.put("helmvars", other, {"deploy": {"service": "x", "instance": "y"}}, actor="admin")
    store.save(_dial(name), actor="admin")
    names_before = set(crud.list("helmvars"))
    errors = store.preview(_dial(name))[1]
    if refusal is None:
        assert errors == []
        assert store.invoke("dial", actor="bob").changed is True
        assert "deploy" in crud.get("helmvars", name)
        return
    assert len(errors) == 1, errors
    assert refusal in errors[0], errors
    with pytest.raises(ActionForbiddenError, match=refusal):
        store.invoke("dial", actor="bob")
    assert set(crud.list("helmvars")) == names_before


@pytest.mark.parametrize(
    ("name", "stored", "path", "values", "refused"),
    [
        (
            "receiver-default",
            {"config": {"kafka": {"brokers": "a", "sasl": {"password": "s3cret"}}}},
            "config.kafka.brokers",
            {"first": "a", "second": "b"},
            contract.CredentialReentryError,
        ),
        (
            FETCHER_OVERLAY,
            None,
            "replicaCount",
            {"first": {"$unset": True}, "second": 3},
            ActionForbiddenError,
        ),
    ],
    ids=["a moved address", "a new instance"],
)
def test_preview_reports_what_invoke_refuses_under_each_branch(
    crud, name, stored, path, values, refused
):
    store = ActionStore(crud, instance_ceiling=lambda _app: None)
    if stored is not None:
        crud.put("helmvars", name, stored, actor="admin")
    action = ActionDef.model_validate(
        {
            "name": "branches",
            "params": {"mode": {"type": "enum", "values": ["first", "second"], "default": "first"}},
            "changes": [
                {
                    "cls": "helmvars",
                    "name": name,
                    "path": path,
                    "value": {"$param": "mode", "map": values},
                }
            ],
        }
    )
    store.save(action, actor="admin")

    (error,) = store.preview(action)[1]

    assert "map branch 'second'" in error
    with pytest.raises(refused):
        store.invoke("branches", actor="bob", params={"mode": "second"})


def test_the_shipped_pause_dial_previews_clean_and_its_diff_is_what_the_commit_writes(
    store, crud, tmp_path
):
    shipped = pending_seed(repo_root=tmp_path)[f"{ACTIONS_SUBDIR}/hunts-pause.yaml"]
    action = ActionDef.model_validate(yaml_load_string(shipped))
    assert store.preview(action)[1] == []
    store.save(action, actor="admin")

    dry = store.invoke("hunts-pause", actor="bob", dry_run=True)
    store.invoke("hunts-pause", actor="bob")
    landed = crud.get("helmvars", ENGINE_OVERLAY)
    assert {d["path"]: d["new"] for d in dry.diff} == {
        "huntRunner.enabled": get_path(landed, "huntRunner.enabled"),
        "secrets.hunt-runner.enabled": get_path(landed, "secrets.hunt-runner.enabled"),
    }
    assert get_path(landed, "secrets.hunt-runner.enabled") is False


def test_action_change_rejected_by_commit_validators(store, crud):
    # an action cannot smuggle in a controller-owned field or a floating image
    from dfe_engine.gitcrud.commit_policy import CommitPolicyError

    bad = ActionDef(
        name="bad-scale",
        description="x",
        required_action="action:invoke:bad-scale",
        # replicaCount is controller-owned (KEDA), so the commit policy refuses it
        changes=[VarChange(cls="helmvars", name="receiver-default", path="replicaCount", value=3)],
    )
    store.save(bad, actor="admin")
    with pytest.raises(CommitPolicyError):
        store.invoke("bad-scale", actor="bob")


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("image", {"repository": "ghcr.io/x/y", "tag": "latest"}),
        ("deploy", {"replicaCount": 3}),
        ("app", {"containers": [{"image": "ghcr.io/x/y:latest"}]}),
    ],
)
def test_a_map_change_cannot_carry_a_refused_leaf_even_with_the_override(store, crud, path, value):
    """The override lifts protected paths. The value rules still read every leaf of the map."""
    from dfe_engine.gitcrud.commit_policy import CommitPolicyError

    crud.put(
        _POLICY_CLASS,
        "lockdown",
        ProtectedPolicy(name="lockdown", protected=[f"helmvars:*:{path}"]).model_dump(),
        actor="admin",
    )
    action = ActionDef(
        name="reshape",
        description="x",
        required_action="action:invoke:reshape",
        changes=[
            VarChange(cls="helmvars", name="receiver-default", path="keda.maxReplicas", value=4),
            VarChange(cls="helmvars", name="receiver-default", path=path, value=value),
        ],
    )
    store.save(action, actor="admin")
    with pytest.raises(CommitPolicyError):
        store.invoke("reshape", actor="bob", policy=PolicyStore(crud), override=True)
    from dfe_engine.gitcrud import ResourceNotFoundError

    with pytest.raises(ResourceNotFoundError):
        crud.get("helmvars", "receiver-default")


def test_an_action_cannot_hand_a_pinned_replica_count_back_to_keda(store, crud):
    """The change names keda.enabled only. The document it lands in pins replicaCount."""
    from dfe_engine.gitcrud.commit_policy import CommitPolicyError

    stored = {"keda": {"enabled": False}, "replicaCount": 3}
    crud.put("helmvars", "receiver-default", stored, actor="admin")
    action = ActionDef(
        name="keda-on",
        description="x",
        required_action="action:invoke:keda-on",
        changes=[
            VarChange(cls="helmvars", name="receiver-default", path="keda.enabled", value=True)
        ],
    )
    store.save(action, actor="admin")
    with pytest.raises(CommitPolicyError, match="replicaCount"):
        store.invoke("keda-on", actor="bob")
    assert crud.get("helmvars", "receiver-default") == stored

    _, errors = store.preview(action)
    assert len(errors) == 1, errors
    assert errors[0].startswith("helmvars/receiver-default")
    assert "replicaCount" in errors[0]


def test_a_preview_checks_each_map_branch_against_the_document_it_lands_in(store, crud):
    crud.put(
        "helmvars", "receiver-default", {"keda": {"enabled": False}, "replicaCount": 3}, "admin"
    )
    action = ActionDef.model_validate(
        {
            "name": "keda-mode",
            "required_action": "action:invoke:keda-mode",
            "params": {"mode": {"type": "enum", "values": ["off", "on"], "default": "off"}},
            "changes": [
                {
                    "cls": "helmvars",
                    "name": "receiver-default",
                    "path": "keda.enabled",
                    "value": {"$param": "mode", "map": {"off": False, "on": True}},
                }
            ],
        }
    )
    _, errors = store.preview(action)
    assert len(errors) == 1, errors
    assert "map branch 'on'" in errors[0]
    assert "replicaCount" in errors[0]


@pytest.mark.parametrize(
    "changes",
    [
        [("replicaCount", 3), ("keda.enabled", False)],
        [("keda.enabled", False), ("replicaCount", 3)],
    ],
)
def test_an_action_that_disables_keda_may_set_the_replica_count(store, crud, changes):
    # The refusal's own advice, taken in one action whichever order it lists the two.
    action = ActionDef(
        name="pin-replicas",
        description="x",
        required_action="action:invoke:pin-replicas",
        changes=[
            VarChange(cls="helmvars", name="receiver-default", path=path, value=value)
            for path, value in changes
        ],
    )
    assert store.preview(action)[1] == []
    store.save(action, actor="admin")
    res = store.invoke("pin-replicas", actor="bob")
    assert res.changed is True
    assert crud.get("helmvars", "receiver-default") == {
        "replicaCount": 3,
        "keda": {"enabled": False},
    }


def test_an_action_over_a_stored_violation_is_refused_only_what_it_adds(store, crud):
    stored = {"replicaCount": 2, "keda": {"maxReplicas": 4}}
    crud.put("helmvars", "receiver-default", stored, actor="admin")
    raise_ceiling = ActionDef(
        name="raise-ceiling",
        description="x",
        required_action="action:invoke:raise-ceiling",
        changes=[
            VarChange(cls="helmvars", name="receiver-default", path="keda.maxReplicas", value=8)
        ],
    )
    assert store.preview(raise_ceiling)[1] == []
    store.save(raise_ceiling, actor="admin")
    assert store.invoke("raise-ceiling", actor="bob").changed is True
    assert crud.get("helmvars", "receiver-default") == {
        "replicaCount": 2,
        "keda": {"maxReplicas": 8},
    }

    recount = ActionDef(
        name="recount",
        description="x",
        required_action="action:invoke:recount",
        changes=[VarChange(cls="helmvars", name="receiver-default", path="replicaCount", value=5)],
    )
    _, errors = store.preview(recount)
    assert len(errors) == 1, errors
    assert "replicaCount" in errors[0]


def test_invoke_multi_file_is_atomic_one_commit(store, crud):
    # action touches TWO different files -> single commit, both applied
    action = ActionDef(
        name="scale-both",
        description="scale receiver + loader",
        required_action="action:invoke:scale-both",
        changes=[
            VarChange(cls="helmvars", name="receiver-default", path="keda.maxReplicas", value=10),
            VarChange(cls="helmvars", name="loader-default", path="keda.maxReplicas", value=5),
        ],
    )
    store.save(action, actor="admin")
    res = store.invoke("scale-both", actor="bob")
    assert res.changed is True
    assert crud.get("helmvars", "receiver-default")["keda"]["maxReplicas"] == 10
    assert crud.get("helmvars", "loader-default")["keda"]["maxReplicas"] == 5


def test_invoke_multi_file_protected_aborts_both(store, crud):
    # lock loader's var. The receiver change must NOT land either (atomic abort)
    crud.put(
        _POLICY_CLASS,
        "lock-loader",
        ProtectedPolicy(
            name="lock-loader", protected=["helmvars:loader-default:keda.maxReplicas"]
        ).model_dump(),
        actor="admin",
    )
    action = ActionDef(
        name="scale-both",
        description="x",
        required_action="action:invoke:scale-both",
        changes=[
            VarChange(cls="helmvars", name="receiver-default", path="keda.maxReplicas", value=10),
            VarChange(cls="helmvars", name="loader-default", path="keda.maxReplicas", value=5),
        ],
    )
    store.save(action, actor="admin")
    with pytest.raises(ProtectedVarError):
        store.invoke("scale-both", actor="bob", policy=PolicyStore(crud))
    from dfe_engine.gitcrud import ResourceNotFoundError

    with pytest.raises(ResourceNotFoundError):
        crud.get("helmvars", "receiver-default")


def test_a_parent_map_change_cannot_carry_a_locked_leaf_past_the_policy(store, crud):
    """The map lands at keda and replaces keda.minReplicas without naming it."""
    crud.put(
        _POLICY_CLASS,
        "lockdown",
        ProtectedPolicy(name="lockdown", protected=["helmvars:*:keda.minReplicas"]).model_dump(),
        actor="admin",
    )
    crud.put("helmvars", "receiver-default", {"keda": {"minReplicas": 2}}, actor="admin")
    action = ActionDef(
        name="reshape-keda",
        description="x",
        required_action="action:invoke:reshape-keda",
        changes=[
            VarChange(
                cls="helmvars",
                name="receiver-default",
                path="keda",
                value={"minReplicas": 0, "maxReplicas": 4},
            )
        ],
    )
    store.save(action, actor="admin")
    with pytest.raises(ProtectedVarError) as exc:
        store.invoke("reshape-keda", actor="bob", policy=PolicyStore(crud))
    assert exc.value.path == "keda"
    assert crud.get("helmvars", "receiver-default") == {"keda": {"minReplicas": 2}}


def test_invoke_protected_allowed_with_override(store, crud):
    crud.put(
        _POLICY_CLASS,
        "lockdown",
        ProtectedPolicy(name="lockdown", protected=["helmvars:*:keda.minReplicas"]).model_dump(),
        actor="admin",
    )
    store.save(_scale_action(), actor="admin")
    policy = PolicyStore(crud)
    res = store.invoke("scale-receiver", actor="bob", policy=policy, override=True)
    assert res.changed is True
    assert crud.get("helmvars", "receiver-default")["keda"]["minReplicas"] == 3


def test_an_action_leaving_a_null_the_app_refuses_commits_nothing(monkeypatch, tmp_path):
    monkeypatch.setenv(contract.CONTRACT_DIR_ENV, str(CONTRACT_FIXTURES))
    crud = GitCrud(GitopsRepo(local_path=str(tmp_path / "deploy"), push=False), default_registry())
    overlay = "dfe-loader-default-values"
    deploy = {"service": "dfe-loader", "instance": "default"}
    crud.put("helmvars", overlay, {"deploy": deploy, "config": {"routing": {}}}, actor="admin")
    store = ActionStore(crud)
    store.save(
        ActionDef(
            name="clear-db",
            description="Clear the loader's database",
            required_action="action:invoke:clear-db",
            changes=[
                VarChange(
                    cls="helmvars", name=overlay, path="config.routing.default_db", value=None
                )
            ],
        ),
        actor="admin",
    )
    before = crud.head_revision()

    for dry_run in (True, False):
        with pytest.raises(
            InvalidDocumentError, match=r"config\.routing\.default_db does not accept"
        ):
            store.invoke("clear-db", actor="bob", dry_run=dry_run)

    assert crud.head_revision() == before
