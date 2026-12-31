#  Project:      dfe-engine
#  File:         api/v1/helm.py
#  Purpose:      Governed Ops Tier-1 - generic helm-var CRUD over gitops
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Tier-1 generic helm-var CRUD (admin-grade).

GET    /api/v1/helm/files                  -> list overlay resources
GET    /api/v1/helm/files/{name}/vars      -> flattened dot-path vars (+ protected)
PUT    /api/v1/helm/files/{name}/vars/{path}   -> set a var (-> gitops commit)
DELETE /api/v1/helm/files/{name}/vars/{path}   -> revert a var to default

Every mutation ends in a git commit via the engine (no live cluster writes). RBAC
is bound at the class: helmvars:read / helmvars:write (+ helmvars:override for
protected vars). Optimistic concurrency via the If-Match header (commit SHA).
"""

from typing import Any

from fastapi import APIRouter, Depends, Header, Request
from pydantic import BaseModel
from scalo.api import ListParams, Page, ProblemError, paginate

from dfe_engine.api.deps import (
    CurrentUser,
    is_action_allowed,
    refuse_signed_sites,
    require_action,
    sees_relays,
    shown_bindings,
)
from dfe_engine.api.write_turn import WRITE_TURN
from dfe_engine.appmgmt import contract, scaling
from dfe_engine.auth.audit import audit_resource_change
from dfe_engine.auth.rbac_scopes import scopes_dict
from dfe_engine.gitcrud import ConcurrencyConflictError, GitCrud
from dfe_engine.gitcrud.commit_policy import (
    CommitContext,
    CommitPolicyError,
    build_message,
    validate_name,
    validate_revert,
    validate_write,
)
from dfe_engine.gitcrud.engine import ResourceNotFoundError, flatten
from dfe_engine.gitcrud.routing import ReviewRequiredError, route_write
from dfe_engine.governance import ACTION_CLASS, ActionStore, PolicyStore, ProtectedVarError
from dfe_engine.orgs.tenancy import logged_path, writes_signed_sites

router = APIRouter(prefix="/helm", tags=["Governed Ops: Helm Vars"], dependencies=[WRITE_TURN])

_CLASS = "helmvars"


class SetVarRequest(BaseModel):
    """Body for setting one helm var."""

    value: Any


class WriteResult(BaseModel):
    """The outcome of a helm var write: its commit, or the review PR it went to."""

    changed: bool
    commit_sha: str | None = None
    auto_merged: bool = False
    # Set when a production+team write was routed to a review PR instead of main.
    review_required: bool = False
    pr_url: str | None = None


def gitcrud_of(request: Request) -> GitCrud:
    """The app's GitCrud engine, or a 503 when gitops is off."""
    gc = getattr(request.app.state, "gitcrud", None)
    if gc is None:
        raise ProblemError(503, "gitops is not enabled", code="not_configured")
    return gc


def policy_of(request: Request) -> PolicyStore | None:
    """The app's policy store, or None when none is configured."""
    return getattr(request.app.state, "policy_store", None)


def has_override(request: Request, user: Any, cls: str = "helmvars") -> bool:
    """Whether *user* holds the override grant of resource class *cls*."""
    return is_action_allowed(request, user, f"{cls}:override")


def forge_of(request: Request):
    """The deploy-repo forge client for opening review PRs (None -> refuse)."""
    return getattr(request.app.state, "forge", None)


def conflict_error(exc: ConcurrencyConflictError, request: Request, user: Any) -> ProblemError:
    """The 409 for a write whose base revision is stale, the stored document masked.

    ``head`` is the revision to re-read against. ``current`` is the document as it
    stands at head, masked as every read of the deploy repo is, so a stale
    ``If-Match`` never reads a credential back.
    """
    return ProblemError(
        409,
        f"{exc}. Read it again, then resend the change",
        code="conflict",
        current=contract.shown_resource(shown_bindings(request, user, exc.current)),
        head=exc.head,
    )


def check_name(name: str) -> None:
    """400 on a resource name that could traverse the tree or forge a trailer."""
    try:
        validate_name(name)
    except CommitPolicyError as exc:
        raise ProblemError(400, str(exc), code="invalid_name") from exc


def shown_vars(request: Request, user: Any, gc: GitCrud, cls: str, name: str) -> dict[str, Any]:
    """One resource's flattened vars, credentials masked, for any route that lists them.

    An action definition's credentials sit in change values the name rule cannot
    see, so it is masked by the action rule first.

    Raises:
        ResourceNotFoundError: The resource does not exist. The caller maps it.
    """
    if cls == ACTION_CLASS:
        doc = ActionStore(gc).shown_doc(name, sites=sees_relays(request, user, "org_read"))
    else:
        doc = gc.get(cls, name)
    try:
        shown = contract.redact_resource(shown_bindings(request, user, doc))
    except contract.ContractError as exc:
        raise ProblemError(500, str(exc), code="contract_unreadable") from exc
    return flatten(shown)


def _stored_doc(gc: GitCrud, cls: str, name: str) -> dict:
    """The document a var write lands in. Empty when the resource does not exist yet."""
    try:
        return gc.get(cls, name)
    except ResourceNotFoundError:
        return {}


def enforce_protected(request: Request, user: Any, cls: str, name: str, path: str) -> bool:
    """403 unless the caller may write this var. Returns whether it is protected."""
    policy = policy_of(request)
    if policy is None:
        return False
    protected = policy.is_protected(cls, name, path)
    try:
        policy.enforce(cls, name, path, override=has_override(request, user))
    except ProtectedVarError as exc:
        raise ProblemError(403, str(exc), code="protected_var") from exc
    return protected


def set_var_governed(
    cls: str,
    name: str,
    path: str,
    value: Any,
    user: Any,
    request: Request,
    if_match: str | None,
) -> WriteResult:
    """Set one var in one resource class: policy, routing, commit, audit.

    Shared by every governed-var surface, so a new class binds to the same
    guarantees rather than reimplementing them one check short.
    """
    check_name(name)
    gc = gitcrud_of(request)
    settings = request.app.state.settings
    if cls == _CLASS:
        refuse_signed_sites(request, user, name, [(path, value)])

    stored = _stored_doc(gc, cls, name)
    # The vars routes read credentials masked, so one written back as read keeps its value.
    try:
        value = contract.restore_masked_at(stored, path, value)
    except contract.MaskedValueError as exc:
        raise ProblemError(400, str(exc), code=exc.code) from exc
    try:
        validate_write(stored, path, value, keda_by_default=scaling.keda_by_default(cls, name))
    except CommitPolicyError as exc:
        raise ProblemError(403, str(exc), code="policy_violation") from exc

    protected = enforce_protected(request, user, cls, name, path)

    named = logged_path(path, value)
    msg = build_message(
        CommitContext(
            ctype="cfg",
            scope=name,
            summary=f"set {named.split('.')[-1]}",
            actor=user.user_id,
            role="helmvars:write",
            base_revision=if_match or "",
        )
    )

    def _write(branch: str):
        return gc.set_key(
            cls, name, path, value, user.user_id, message=msg, base_revision=if_match, branch=branch
        )

    # The review PR's text leaves the deploy repo, so a credential is named, not shown.
    hides = writes_signed_sites(path, value, roots=False)
    shown = "" if hides else f"={contract.shown_var(stored, path, value)!r}"
    try:
        outcome = route_write(
            gc=gc,
            forge=forge_of(request),
            environment=settings.env,
            mode=settings.gitops.mode,
            rbac_class=cls,
            resource=f"{cls}/{name}:{named}",
            actor=user.user_id,
            protected=protected,
            title=f"cfg({name}): set {named}",
            body=f"Governed helm-var change to {name} ({named}{shown}) "
            f"by {user.user_id}. Opened for review because production+team may "
            "not commit straight to main.",
            write=_write,
        )
    except ConcurrencyConflictError as exc:
        raise conflict_error(exc, request, user) from exc
    except ReviewRequiredError as exc:
        raise ProblemError(409, str(exc), code="review_required") from exc
    audit_resource_change(
        user.user_id,
        cls,
        name,
        "updated",
        {"path": named, "commit": outcome.commit_sha, "pr": outcome.pr_url},
    )
    return WriteResult(
        changed=outcome.changed,
        commit_sha=outcome.commit_sha,
        auto_merged=outcome.auto_merged,
        review_required=outcome.review_required,
        pr_url=outcome.pr_url,
    )


def delete_var_governed(cls: str, name: str, path: str, user: Any, request: Request) -> WriteResult:
    """Revert one var to its chart default.

    Reverting a protected var IS changing it, so the same override grant applies as
    on a set, and a revert may not add a value-rule violation to the document any
    more than a set may.
    """
    check_name(name)
    gc = gitcrud_of(request)
    settings = request.app.state.settings
    if cls == _CLASS:
        refuse_signed_sites(request, user, name, [(path, None)])
    try:
        validate_revert(
            _stored_doc(gc, cls, name), path, keda_by_default=scaling.keda_by_default(cls, name)
        )
    except CommitPolicyError as exc:
        raise ProblemError(403, str(exc), code="policy_violation") from exc
    protected = enforce_protected(request, user, cls, name, path)
    named = logged_path(path)

    def _write(branch: str):
        return gc.delete_key(cls, name, path, user.user_id, branch=branch)

    try:
        outcome = route_write(
            gc=gc,
            forge=forge_of(request),
            environment=settings.env,
            mode=settings.gitops.mode,
            rbac_class=cls,
            resource=f"{cls}/{name}:{named}",
            actor=user.user_id,
            protected=protected,
            title=f"cfg({name}): revert {named}",
            body=f"Revert helm-var {name} ({named}) by {user.user_id}. Opened for "
            "review because production+team may not commit straight to main.",
            write=_write,
        )
    except ReviewRequiredError as exc:
        raise ProblemError(409, str(exc), code="review_required") from exc
    audit_resource_change(user.user_id, cls, name, "updated", {"path": named, "revert": True})
    return WriteResult(
        changed=outcome.changed,
        commit_sha=outcome.commit_sha,
        auto_merged=outcome.auto_merged,
        review_required=outcome.review_required,
        pr_url=outcome.pr_url,
    )


@router.get("/files", dependencies=[Depends(require_action(scopes_dict["helmvars_read"]))])
def list_files(query: ListParams, user: CurrentUser, request: Request) -> Page[str]:
    """List helm-var overlay resources."""
    return paginate(gitcrud_of(request).list(_CLASS), query)


@router.get(
    "/files/{name}/vars", dependencies=[Depends(require_action(scopes_dict["helmvars_read"]))]
)
def list_vars(
    query: ListParams, name: str, user: CurrentUser, request: Request
) -> Page[dict[str, Any]]:
    """Flattened dot-path vars for a resource, each marked protected or not.

    Credentials come back masked, as the app surface's values route masks them.
    """
    check_name(name)
    gc = gitcrud_of(request)
    policy = policy_of(request)
    out: list[dict[str, Any]] = []
    for path, value in shown_vars(request, user, gc, _CLASS, name).items():
        protected = bool(policy and policy.is_protected(_CLASS, name, path))
        out.append({"path": path, "value": value, "protected": protected})
    return paginate(out, query)


@router.put(
    "/files/{name}/vars/{path}",
    response_model=WriteResult,
    dependencies=[Depends(require_action(scopes_dict["helmvars_write"]))],
)
def set_var(
    name: str,
    path: str,
    body: SetVarRequest,
    user: CurrentUser,
    request: Request,
    if_match: str | None = Header(default=None, alias="If-Match"),
) -> WriteResult:
    """Set a helm var.

    A direct commit in dev or solo, and routed to a review PR (or 409
    'review_required') in production+team. 409 on a stale If-Match, 403 if protected. 409
    ``setting_refused`` for dfe-fetcher's ``signed_files.sites`` or a mapping that holds it,
    or for a ``deploy.service`` moved to or from dfe-fetcher, from a caller without
    ``org:read`` over every org.
    """
    return set_var_governed(_CLASS, name, path, body.value, user, request, if_match)


@router.delete(
    "/files/{name}/vars/{path}",
    response_model=WriteResult,
    dependencies=[Depends(require_action(scopes_dict["helmvars_write"]))],
)
def delete_var(name: str, path: str, user: CurrentUser, request: Request) -> WriteResult:
    """Revert a helm var to its chart default.

    Routed like set_var (a PR in prod+team). 403 if protected, since reverting a
    locked var changes it as surely as setting it. 409 ``setting_refused`` as set_var
    answers it.
    """
    return delete_var_governed(_CLASS, name, path, user, request)
