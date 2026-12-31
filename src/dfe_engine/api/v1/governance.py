#  Project:      dfe-engine
#  File:         api/v1/governance.py
#  Purpose:      Governed Ops Tier-2 - defined actions + admin CRUD
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Tier-2 defined actions (the curated big dials) + admin CRUD of actions/policies.

GET  /api/v1/governance/actions                 -> list actions (governance:read)
GET  /api/v1/governance/actions/{name}          -> get an action (governance:read)
POST /api/v1/governance/actions/{name}/invoke   -> invoke (per-action required_action)
GET  /api/v1/governance/policies                -> list policies (governance:read)
GET  /api/v1/governance/policies/{name}         -> get a policy (governance:read)
POST /api/v1/governance/admin/actions/validate  -> check a def + diff, no commit
POST/PUT/DELETE /api/v1/governance/admin/actions[/{name}]   -> CRUD defs (governance:write)
POST/DELETE     /api/v1/governance/admin/policies[/{name}]  -> CRUD policies (governance:write)

GET /api/v1/governance/hunt-schedule            -> schedule mode + load flatness (hunt:read)
PUT /api/v1/governance/hunt-schedule            -> choose the mode (governance:write)

The hunt schedule pair reads and writes one engine-wide setting, so both take a platform
role: a change moves every org's hunts.

Operators get curated actions via `action:invoke:<name>`. Raw class CRUD stays with
admins (governance:write). Everything commits to gitops via the engine.
"""

import contextlib
import functools
from collections.abc import Generator
from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from scalo.api import (
    DryRun,
    ListParams,
    Page,
    PreconditionHeaders,
    ProblemError,
    etag_of,
    paginate,
)
from scalo.logger import logger

from dfe_engine.api.deps import (
    CurrentUser,
    OptionalHuntConfigReg,
    Settings,
    check_action,
    is_action_allowed,
    live_role_config,
    require_action,
    require_platform_action,
    sees_relays,
    shown_bindings,
    signed_sites_refusal,
    source_bound_detail,
    without_relay_reason,
)
from dfe_engine.api.errors import ErrorCode, backend_failure, hide_backend_text
from dfe_engine.api.review import (
    ReviewFields,
    apply_review_headers,
    open_review_url,
    review_audit_detail,
    set_review_headers,
)
from dfe_engine.api.v1.backing_services import SCALE_DOWN_REFUSAL, guard_action_change
from dfe_engine.api.v1.gitops import keeps_var, may_read_resource
from dfe_engine.api.v1.helm import has_override
from dfe_engine.api.v1.hunts import hunt_targets, schedule_flatness
from dfe_engine.api.write_turn import WRITE_TURN
from dfe_engine.appmgmt import contract
from dfe_engine.appmgmt.instances import HELMVARS_CLASS
from dfe_engine.auth import AuthContext, AuthorizationError
from dfe_engine.auth.audit import audit_permission_denied, audit_resource_change
from dfe_engine.auth.rbac_scopes import scopes_dict
from dfe_engine.gitcrud import GitCrud, ResourceNotFoundError
from dfe_engine.gitcrud.commit_policy import (
    CommitContext,
    CommitPolicyError,
    build_message,
    validate_name,
)
from dfe_engine.gitcrud.engine import get_path, set_path
from dfe_engine.gitcrud.registry import UnknownResourceClassError
from dfe_engine.gitcrud.routing import (
    ReviewRequiredError,
    WriteOutcome,
    WritePosture,
    route_write,
)
from dfe_engine.gitops.repo import GitopsRemoteError
from dfe_engine.governance import (
    ActionDef,
    ActionForbiddenError,
    ActionStore,
    CredentialInActionError,
    InvalidDocumentError,
    InvalidParamsError,
    PolicyStore,
    ProtectedPolicy,
    ProtectedVarError,
)
from dfe_engine.governance.actions import HUNT_CLASS, Told, landed_values
from dfe_engine.hunts.deploy_repo import DeployRepoStore, PendingDoc
from dfe_engine.hunts.rule_creation_service import service_from_settings
from dfe_engine.hunts.schedule_mode import CLASS as SCHEDULE_CLASS
from dfe_engine.hunts.schedule_mode import KEY as SCHEDULE_KEY
from dfe_engine.hunts.schedule_mode import NAME as SCHEDULE_NAME
from dfe_engine.hunts.schedule_mode import ScheduleMode, StoredMode, mode_of, stored_mode
from dfe_engine.source.flow import stage_instance_ceiling
from dfe_engine.source.site_writes import SourceBoundError

router = APIRouter(prefix="/governance", tags=["Governed Ops: Actions"], dependencies=[WRITE_TURN])

_POLICY_CLASS = "policies"

_UNREAD_REFUSAL = "refused, and the reason is not shown because you may not read it"

_CH_UNAVAILABLE = "ClickHouse is unreachable; the engine log has the connection error"


class InvokeRequest(BaseModel):
    """Optional invoke body: values for the action's declared params."""

    params: dict[str, Any] = {}


class InvokeResponse(BaseModel):
    """Outcome of invoking a defined action: the diff, and the commit or review PR it made."""

    dry_run: bool
    changed: bool
    commit_sha: str | None = None
    auto_merged: bool = False
    # Set when a production+team invoke was routed to a review PR instead of main.
    review_required: bool = False
    pr_url: str | None = None
    diff: list[dict[str, Any]]
    not_shown: list[str] = Field(
        default=[],
        description="Each class/name the action changes that the caller may not read, left out of diff",
    )


def _gitcrud(request: Request) -> GitCrud:
    gc = getattr(request.app.state, "gitcrud", None)
    if gc is None:
        raise ProblemError(503, "gitops is not enabled", code="not_configured")
    return gc


def _actions(request: Request) -> ActionStore:
    settings = request.app.state.settings
    return ActionStore(
        _gitcrud(request),
        lookup_databases=settings.hunts.lookup_databases,
        instance_ceiling=functools.partial(stage_instance_ceiling, settings=settings),
    )


def _policies(request: Request) -> PolicyStore:
    return PolicyStore(_gitcrud(request))


def _forge(request: Request):
    """The deploy-repo forge client for opening review PRs (None -> refuse)."""
    return getattr(request.app.state, "forge", None)


def _check_name(name: str) -> None:
    """400 on a resource name that could traverse the tree or forge a trailer."""
    try:
        validate_name(name)
    except CommitPolicyError as exc:
        raise ProblemError(400, str(exc), code="invalid_name") from exc


def _unreadable(request: Request, user: AuthContext, action: ActionDef) -> list[str]:
    """Each ``class/name`` ``action`` changes whose vars ``/gitops/classes`` keeps from the caller.

    No action may change a governance or an unknown class, so neither is ever read.
    """
    gc = _gitcrud(request)
    kept = []
    changed: dict[tuple[str, str], list[str]] = {}
    for change in action.changes:
        changed.setdefault((change.cls, change.name), []).append(change.path)
    for (cls, name), paths in changed.items():
        try:
            opened = gc.registry.get(cls).rbac_prefix != "governance"
        except UnknownResourceClassError:
            continue
        if opened and (
            not may_read_resource(request, user, gc, cls, name)
            or any(keeps_var(request, user, cls, path) for path in paths)
        ):
            kept.append(f"{cls}/{name}")
    return kept


def _worded(request: Request, user: AuthContext, reason: str | Exception) -> str:
    """*reason* as the caller may be told it, and logged where that leaves something out."""
    if isinstance(reason, str):
        return reason
    told = without_relay_reason(request, user, reason)
    if told is not None:
        return hide_backend_text(told, reason, event="action refused")
    if isinstance(reason, SourceBoundError):
        return source_bound_detail(request, user, reason)
    return str(reason)


def _shown_diff(
    request: Request, user: Any, diff: list[dict[str, Any]], unreadable: list[str]
) -> list[dict[str, Any]]:
    """The entries of ``diff`` on resources the caller may read, as they read them."""

    def _shown(path: str, value: Any) -> Any:
        doc: dict[str, Any] = {}
        set_path(doc, path, value)
        return get_path(shown_bindings(request, user, doc), path)

    return [
        {**entry, **{side: _shown(entry["path"], entry[side]) for side in ("old", "new")}}
        for entry in diff
        if f"{entry['cls']}/{entry['name']}" not in unreadable
    ]


def _new_hunt_targets(request: Request, name: str, document: dict) -> list[tuple[str, str]]:
    """The results tables hunt ``name`` writes to once it is ``document`` and doesn't yet.

    A disabled hunt writes to none, so switching one on makes each of its tables new.
    """
    gc = _gitcrud(request)
    rules_dir = _actions(request).rules_dir

    def written(hunt: dict) -> dict[tuple[str, str], None]:
        if hunt.get("enabled", True) is False:
            return {}
        return hunt_targets(hunt, request.app.state.settings, rules_dir)

    try:
        held = written(gc.get(HUNT_CLASS, name))
    except ResourceNotFoundError:
        held = {}
    return [target for target in written(document) if target not in held]


def _target_refusal(request: Request, cls: str, name: str, document: dict) -> str | None:
    """Why the runner can't write to a results table ``document`` moves a hunt to, or None."""
    if cls != HUNT_CLASS:
        return None
    service = service_from_settings(request.app.state.settings)
    return service.targets_error(_new_hunt_targets(request, name, document))


def _route_admin_write(
    request: Request, *, resource: str, actor: str, title: str, body: str, write
) -> WriteOutcome:
    """route_write for a governance-class admin CRUD write (201/204 endpoints).

    Direct commit in dev/solo. A production+team write is pushed to a review branch
    and a PR opened (or 409 ``review_required`` when no forge is configured). The
    caller surfaces any PR via response headers since these bodies are fixed.
    """
    settings = request.app.state.settings
    try:
        return route_write(
            gc=_gitcrud(request),
            forge=_forge(request),
            environment=settings.env,
            mode=settings.gitops.mode,
            rbac_class="governance",
            resource=resource,
            actor=actor,
            title=title,
            body=body,
            write=write,
        )
    except ReviewRequiredError as exc:
        raise ProblemError(409, str(exc), code="review_required") from exc


@router.get("/actions", dependencies=[Depends(require_action(scopes_dict["governance_read"]))])
def list_actions(query: ListParams, user: CurrentUser, request: Request) -> Page[str]:
    """List the defined actions by name."""
    return paginate(_actions(request).list(), query)


@router.get(
    "/actions/{name}", dependencies=[Depends(require_action(scopes_dict["governance_read"]))]
)
def get_action(name: str, user: CurrentUser, request: Request) -> ActionDef:
    """One defined action. A credential a legacy definition still carries comes back masked.

    So do the path and value of each change that sets dfe-fetcher's ``signed_files.sites``,
    for a caller without ``org:read`` over every org.
    """
    try:
        return _actions(request).get_shown(name, sites=sees_relays(request, user, "org_read"))
    except ResourceNotFoundError as exc:
        raise ProblemError(404, str(exc), code="not_found") from exc


@router.get("/policies", dependencies=[Depends(require_action(scopes_dict["governance_read"]))])
def list_policies(query: ListParams, user: CurrentUser, request: Request) -> Page[str]:
    """List the protected-var policies by name."""
    return paginate(_policies(request).list(), query)


@router.get(
    "/policies/{name}", dependencies=[Depends(require_action(scopes_dict["governance_read"]))]
)
def get_policy(name: str, user: CurrentUser, request: Request) -> ProtectedPolicy:
    """Return one protected-var policy."""
    _check_name(name)
    try:
        return _policies(request).get(name)
    except ResourceNotFoundError as exc:
        raise ProblemError(404, str(exc), code="not_found") from exc


@contextlib.contextmanager
def _invoke_refusals() -> Generator[None]:
    """Answer each refusal of an action's walk with its status and code."""
    try:
        yield
    except InvalidParamsError as exc:
        raise ProblemError(422, str(exc), code="invalid_params") from exc
    except InvalidDocumentError as exc:
        raise ProblemError(422, str(exc), code="invalid_document") from exc
    except ProtectedVarError as exc:
        raise ProblemError(403, str(exc), code="protected_var") from exc
    except ActionForbiddenError as exc:
        raise ProblemError(403, str(exc), code="action_forbidden") from exc
    except CommitPolicyError as exc:
        raise ProblemError(403, str(exc), code="policy_violation") from exc
    except contract.MaskedValueError as exc:
        raise ProblemError(400, str(exc), code=exc.code) from exc


@router.post("/actions/{name}/invoke", response_model=InvokeResponse)
def invoke_action(
    name: str,
    user: CurrentUser,
    request: Request,
    dry_run: DryRun,
    body: InvokeRequest | None = None,
) -> InvokeResponse:
    """Invoke a defined action - gated on the action's OWN required_action.

    ``body.params`` supplies values for the action's declared params (422 on a
    constraint violation. Omitted params take their defaults). A hunt or rule
    document the action would leave invalid is 422 ``invalid_document``, with the
    hunts API's own message. So is an action that sets dfe-fetcher's ``signed_files.sites``
    or a mapping that holds it, or moves a ``deploy.service`` to or from dfe-fetcher, from a
    caller without ``org:read`` over every org. A change to the infra overlay meets the backing-services
    guards on what the action leaves, dry run included, whatever the caller holds:
    409 ``managed_by_provider`` for a read-only value of a service DFE does not run,
    then 400 ``scale_down_refused`` where it lowers or un-declares a node or broker
    count.
    A hunt moved to a results table the runner can't write to is 422 ``invalid_target``.
    ``diff`` holds the changes to what the caller may read, and ``not_shown`` names the
    rest. A refusal there gives no reason that depends on what is stored, and is 403
    ``action_forbidden`` where its own code would give one.
    Direct commit in dev/solo. A production+team invoke is routed to a review PR (or
    409 ``review_required`` when no forge is configured).
    """
    _check_name(name)
    store = _actions(request)
    settings = request.app.state.settings
    params = body.params if body else None
    try:
        action = store.get(name)
    except ResourceNotFoundError as exc:
        raise ProblemError(404, str(exc), code="not_found") from exc

    # Per-action RBAC: the action declares the permission needed to run it.
    check_action(request, user, action.required_action)
    if refused := _site_refusals(request, user, action):
        raise ProblemError(422, "; ".join(refused.values()), code="invalid_document")

    policy = getattr(request.app.state, "policy_store", None)
    override = has_override(request, user)
    unreadable = _unreadable(request, user, action)

    def told(cls: str, resource: str, reason: str | Exception) -> str:
        if f"{cls}/{resource}" in unreadable:
            return _UNREAD_REFUSAL
        return _worded(request, user, reason)

    # Validate + build the diff via a dry run first: this surfaces protected-var /
    # forbidden / policy / param violations BEFORE any review-vs-direct routing,
    # so a bad invoke never opens a PR (and 4xx keeps precedence over 409).
    with _invoke_refusals():
        preview = store.invoke(
            name,
            user.user_id,
            params=params,
            policy=policy,
            dry_run=True,
            override=override,
            told=told,
        )

    # The infra overlay's guards judge what the action leaves, as on a direct write there.
    for change in action.changes:
        document = preview.documents.get((change.cls, change.name))
        # An unset on a file that isn't there leaves no document.
        if document is None:
            continue
        try:
            guard_action_change(request, change.cls, change.name, change.path, document)
        except ProblemError as exc:
            target = f"{change.cls}/{change.name}"
            if target not in unreadable or exc.problem.code != SCALE_DOWN_REFUSAL:
                raise
            raise ProblemError(
                403, f"{target}:{change.path}: {_UNREAD_REFUSAL}", code="action_forbidden"
            ) from exc

    for (cls, resource), document in preview.documents.items():
        refusal = _target_refusal(request, cls, resource, document)
        if refusal is None:
            continue
        target = f"{cls}/{resource}"
        if target in unreadable:
            raise ProblemError(403, f"{target}: {_UNREAD_REFUSAL}", code="action_forbidden")
        raise ProblemError(422, f"{target}: {refusal}", code=ErrorCode.INVALID_TARGET)

    masked = store.masked_params(action)
    diff = _shown_diff(request, user, preview.diff, unreadable)
    if dry_run:
        return InvokeResponse(
            dry_run=True, changed=False, commit_sha=None, diff=diff, not_shown=unreadable
        )

    for (cls, resource), document in preview.documents.items():
        if cls == HUNT_CLASS:
            service_from_settings(settings).fence_targets(
                _new_hunt_targets(request, resource, document)
            )

    def _write(branch: str):
        # The write walks the action again, over whatever landed since the dry run.
        with _invoke_refusals():
            return store.invoke(
                name,
                user.user_id,
                params=params,
                policy=policy,
                dry_run=False,
                override=override,
                branch=branch,
                told=told,
            )

    try:
        outcome = route_write(
            gc=_gitcrud(request),
            forge=_forge(request),
            environment=settings.env,
            mode=settings.gitops.mode,
            rbac_class="governance",
            resource=f"action/{name}",
            actor=user.user_id,
            title=f"action({name}): invoke",
            body=f"Invoke action '{name}' by {user.user_id}. Opened for review "
            "because production+team may not commit straight to main.",
            write=_write,
        )
    except ReviewRequiredError as exc:
        raise ProblemError(409, str(exc), code="review_required") from exc
    shown_params = {
        key: contract.REDACTED if key in masked else value for key, value in (params or {}).items()
    }
    audit_resource_change(
        user.user_id,
        "action",
        name,
        "invoked",
        {"commit": outcome.commit_sha, "pr": outcome.pr_url, "params": shown_params},
    )
    return InvokeResponse(
        dry_run=False,
        changed=outcome.changed,
        commit_sha=outcome.commit_sha,
        auto_merged=outcome.auto_merged,
        review_required=outcome.review_required,
        pr_url=outcome.pr_url,
        diff=diff,
        not_shown=unreadable,
    )


class ValidateResponse(BaseModel):
    """Outcome of checking an action definition without saving or invoking it."""

    valid: bool
    errors: list[str]
    diff: list[dict[str, Any]]
    not_shown: list[str] = Field(
        default=[],
        description=(
            "Each class/name the definition changes that the caller may not read, left out of "
            "diff. An error on one gives no reason"
        ),
    )


def _class_write_refusals(request: Request, user: AuthContext, action: ActionDef) -> list[str]:
    """Each class ``action`` changes that the caller may not write directly, with the missing grant.

    An unknown class is left to the store, which refuses it.
    """
    registry = _gitcrud(request).registry
    refusals = []
    for cls in sorted({change.cls for change in action.changes}):
        try:
            found = registry.get(cls)
        except UnknownResourceClassError:
            continue
        needs = found.action("write")
        if not is_action_allowed(request, user, needs):
            refusals.append(f"{cls}: defining an action that changes this class needs '{needs}'")
    return refusals


def _site_refusals(request: Request, user: AuthContext, action: ActionDef) -> dict[int, str]:
    """Why ``user`` may not make each change :func:`signed_sites_refusal` refuses, by its index.

    A change is judged on every value its param can land.

    Raises:
        ProblemError: 503 ``not_configured`` with no deploy repo.
    """
    _gitcrud(request)
    refusals = {}
    for index, change in enumerate(action.changes):
        if change.cls != HELMVARS_CLASS:
            continue
        written = [(change.path, value) for value in landed_values(action, change.value)]
        if refusal := signed_sites_refusal(request, user, change.name, written):
            refusals[index] = f"{change.cls}/{change.name}: {refusal}"
    return refusals


def _told(
    request: Request,
    user: AuthContext,
    unreadable: list[str],
    cls: str,
    name: str,
    reason: str | Exception,
) -> str | None:
    """What the caller is told of ``reason``, which quotes the stored ``cls``/``name``.

    None where they may not write the class either: a line would tell them how the
    stored document compares, and the missing write grant already refuses them.
    """
    if f"{cls}/{name}" not in unreadable:
        return _worded(request, user, reason)
    writes = _gitcrud(request).registry.get(cls).action("write")
    return _UNREAD_REFUSAL if is_action_allowed(request, user, writes) else None


def _change_refusal(
    request: Request, told: Told, cls: str, name: str, path: str, document: dict
) -> str | None:
    """The message invoke refuses this change with under the overlay guards or the results table check, or None."""
    refusal = _target_refusal(request, cls, name, document)
    if refusal is not None:
        return told(cls, name, refusal)
    try:
        guard_action_change(request, cls, name, path, document)
    except ProblemError as exc:
        reason = exc.problem.detail or ""
        # Only the count guard compares with a stored value.
        return told(cls, name, reason) if exc.problem.code == SCALE_DOWN_REFUSAL else reason
    return None


@router.post(
    "/admin/actions/validate",
    response_model=ValidateResponse,
    dependencies=[Depends(require_action("governance:write"))],
)
def validate_action(body: ActionDef, user: CurrentUser, request: Request) -> ValidateResponse:
    """Dry-check an action definition: every violation + the would-be diff.

    Nothing is committed - this is the authoring hand-hold, run before the
    define endpoint so a wizard can show the full diff and every problem in
    one round trip. That includes each class the caller lacks write on, and each change invoke would refuse under the
    infra overlay guards (``managed_by_provider``, ``scale_down_refused``) or for a
    hunt's results table (``invalid_target``), on every enum map branch, reported by its
    message. ``diff`` holds the changes to what the caller may read, and ``not_shown``
    names the rest.
    """
    _check_name(body.name)
    refused = _site_refusals(request, user, body)
    kept = [change for index, change in enumerate(body.changes) if index not in refused]
    policy = getattr(request.app.state, "policy_store", None)
    override = has_override(request, user)
    unreadable = _unreadable(request, user, body)
    told = functools.partial(_told, request, user, unreadable)
    # Without the refused changes, whose own checks read what is stored.
    diff, errors = _actions(request).preview(
        body.model_copy(update={"changes": kept}),
        policy=policy,
        override=override,
        guard=functools.partial(_change_refusal, request, told),
        told=told,
    )
    errors += dict.fromkeys(refused.values())
    errors += _class_write_refusals(request, user, body)
    return ValidateResponse(
        valid=not errors,
        errors=errors,
        diff=_shown_diff(request, user, diff, unreadable),
        not_shown=unreadable,
    )


@router.post(
    "/admin/actions",
    status_code=201,
    dependencies=[Depends(require_action(scopes_dict["governance_write"]))],
)
def create_action(
    body: ActionDef, user: CurrentUser, request: Request, response: Response
) -> ActionDef:
    """Define or replace an action.

    400 ``credential_in_action`` where a change targets a credential: the definition
    is committed to the deploy repo, so a credential in it is plaintext in history.
    403 where the caller lacks write on a class the action changes, and 403
    ``action_forbidden`` where it changes the orgs a hunt reads. 409 ``setting_refused``
    where it sets dfe-fetcher's ``signed_files.sites`` or a mapping that holds it, or moves
    a ``deploy.service`` to or from dfe-fetcher, and the caller has no ``org:read`` over
    every org. 409 ``file_unreadable`` where the stored action of that name can't be loaded,
    so delete it first.
    """
    _check_name(body.name)
    refusals = _class_write_refusals(request, user, body)
    if refusals:
        reason = "; ".join(refusals)
        audit_permission_denied(user.user_id, scopes_dict["governance_write"], user.roles, reason)
        raise AuthorizationError(reason)
    if refused := _site_refusals(request, user, body):
        raise ProblemError(409, "; ".join(refused.values()), code=ErrorCode.SETTING_REFUSED)
    try:
        _actions(request).refuse_read_scope(body)
        _actions(request).refuse_credentials(body)
    except ActionForbiddenError as exc:
        raise ProblemError(403, str(exc), code="action_forbidden") from exc
    except CredentialInActionError as exc:
        raise ProblemError(400, str(exc), code="credential_in_action") from exc
    with contextlib.suppress(ResourceNotFoundError):
        _actions(request).get(body.name)

    def _write(branch: str):
        return _actions(request).save(body, user.user_id, branch=branch)

    outcome = _route_admin_write(
        request,
        resource=f"action/{body.name}",
        actor=user.user_id,
        title=f"action({body.name}): define",
        body=f"Define action '{body.name}' by {user.user_id}. Opened for review "
        "because production+team may not commit straight to main.",
        write=_write,
    )
    audit_resource_change(user.user_id, "action", body.name, "created")
    apply_review_headers(response, outcome)
    return body


@router.delete(
    "/admin/actions/{name}",
    status_code=204,
    dependencies=[Depends(require_action(scopes_dict["governance_write"]))],
)
def delete_action(name: str, user: CurrentUser, request: Request, response: Response) -> None:
    """Remove a defined action, one that can't be loaded included."""
    _check_name(name)
    # Surface 404 before any review routing.
    if name not in _actions(request).list():
        raise ProblemError(404, f"Action '{name}' not found", code="not_found")

    def _write(branch: str):
        return _actions(request).delete(name, user.user_id, branch=branch)

    outcome = _route_admin_write(
        request,
        resource=f"action/{name}",
        actor=user.user_id,
        title=f"action({name}): delete",
        body=f"Delete action '{name}' by {user.user_id}. Opened for review "
        "because production+team may not commit straight to main.",
        write=_write,
    )
    audit_resource_change(user.user_id, "action", name, "deleted")
    apply_review_headers(response, outcome)


@router.post(
    "/admin/policies",
    status_code=201,
    dependencies=[Depends(require_action(scopes_dict["governance_write"]))],
)
def create_policy(
    body: ProtectedPolicy, user: CurrentUser, request: Request, response: Response
) -> ProtectedPolicy:
    """Define or replace a protected-var policy."""
    _check_name(body.name)
    gc = _gitcrud(request)

    def _write(branch: str):
        return gc.put(_POLICY_CLASS, body.name, body.model_dump(), user.user_id, branch=branch)

    outcome = _route_admin_write(
        request,
        resource=f"policy/{body.name}",
        actor=user.user_id,
        title=f"rbac({body.name}): define protected-var policy",
        body=f"Define protected-var policy '{body.name}' by {user.user_id}. Opened "
        "for review because production+team may not commit straight to main.",
        write=_write,
    )
    audit_resource_change(user.user_id, "policy", body.name, "created")
    apply_review_headers(response, outcome)
    return body


@router.delete(
    "/admin/policies/{name}",
    status_code=204,
    dependencies=[Depends(require_action(scopes_dict["governance_write"]))],
)
def delete_policy(name: str, user: CurrentUser, request: Request, response: Response) -> None:
    """Remove a protected-var policy."""
    _check_name(name)
    gc = _gitcrud(request)
    # Surface 404 before any review routing.
    try:
        gc.get(_POLICY_CLASS, name)
    except ResourceNotFoundError as exc:
        raise ProblemError(404, str(exc), code="not_found") from exc

    def _write(branch: str):
        return gc.delete(_POLICY_CLASS, name, user.user_id, branch=branch)

    outcome = _route_admin_write(
        request,
        resource=f"policy/{name}",
        actor=user.user_id,
        title=f"rbac({name}): delete protected-var policy",
        body=f"Delete protected-var policy '{name}' by {user.user_id}. Opened for "
        "review because production+team may not commit straight to main.",
        write=_write,
    )
    audit_resource_change(user.user_id, "policy", name, "deleted")
    apply_review_headers(response, outcome)


@router.post(
    "/ch-rbac/reconcile",
    dependencies=[Depends(require_action(scopes_dict["governance_write"]))],
)
def reconcile_ch_rbac_endpoint(
    user: CurrentUser, request: Request, settings: Settings
) -> dict[str, Any]:
    """Reconcile ClickHouse quota tiers, service roles and per-org row policies.

    It mints the service-user secrets in the configured secrets backend, and a repeat run
    changes nothing.
    """
    from dfe_engine.clickhouse.errors import is_connection_error
    from dfe_engine.governance.ch import (
        ch_admin_client,
        note_ch_projection,
        note_ch_rbac_reconciled,
        reconcile_from_stores,
    )

    try:
        admin_client = ch_admin_client(settings)
    except Exception as exc:
        raise backend_failure(
            503,
            "clickhouse_unavailable",
            _CH_UNAVAILABLE,
            exc,
            event="CH RBAC reconcile: ClickHouse unreachable",
        ) from exc

    try:
        result = reconcile_from_stores(
            admin_client,
            settings=settings,
            org_registry=getattr(request.app.state, "org_registry", None),
            group_store=getattr(request.app.state, "group_store", None),
            role_config=live_role_config(request),
        )
    except Exception as exc:
        if not is_connection_error(exc):
            raise
        raise backend_failure(
            503,
            "clickhouse_unavailable",
            _CH_UNAVAILABLE,
            exc,
            event="CH RBAC reconcile: ClickHouse connection lost",
        ) from exc
    note_ch_projection(request.app.state, result)
    # A full clean run covers every identity, so a startup retry still waiting stands down.
    if not result.errors:
        note_ch_rbac_reconciled(request.app.state)
    return {
        "statements": len(result.statements),
        "dropped": len(result.dropped),
        "minted": result.minted,
        "errors": result.errors,
        # The dfe_meta tables not on the server, so the projection was left unwritten.
        "projection_missing": result.projection_missing,
    }


class HuntScheduleState(ReviewFields):
    """How hunts are scheduled, and how flat the load that makes is."""

    mode: ScheduleMode = Field(
        description=(
            "simple: each hunt fires at a fixed point inside its interval. auto_level: a beta "
            "that moves those points to spread the load"
        )
    )
    mode_error: str | None = Field(
        default=None,
        description=(
            "Why the stored settings file was not used, which makes the mode simple until a "
            "PUT rewrites it. Null when it reads cleanly or there is none"
        ),
    )
    pending_mode: ScheduleMode | None = Field(
        default=None,
        description=(
            "The mode a change waiting for review would set, on review_branch. Null when "
            "nothing is waiting"
        ),
    )
    flatness: float | None = Field(
        default=None,
        description=(
            "Peak over mean of the hunt load across one cycle of the intervals, 1.0 when flat. "
            "Null on a PUT answer, when no hunt has a measured cost or ClickHouse cannot answer"
        ),
    )
    costed_hunts: int = Field(default=0, description="Hunts whose measured cost flatness covers")
    would_change: bool | None = Field(
        default=None, description="On a dry run, whether the PUT would write. Null otherwise"
    )


class HuntScheduleRequest(BaseModel):
    """Body for choosing how hunts are scheduled."""

    mode: ScheduleMode


def _pending_schedule(request: Request) -> PendingDoc | None:
    """The newest review branch that changes the settings file, None when none does."""
    gc = getattr(request.app.state, "gitcrud", None)
    if gc is None:
        return None
    settings = request.app.state.settings
    store = DeployRepoStore(gc, SCHEDULE_CLASS, environment=settings.env, mode=settings.gitops.mode)
    wanted = store.branch_name_of(SCHEDULE_NAME)
    try:
        waiting = store.pending(
            bound="read",
            only=lambda branch: store.branch_resource(branch) == wanted,
            holds=lambda name, _read: name == SCHEDULE_NAME,
        )
    except GitopsRemoteError as exc:
        logger.warning("hunt schedule review branches unreadable", error=str(exc))
        return None
    return max(waiting, key=lambda doc: doc.committed_at, default=None)


def _schedule_state(request: Request, stored: StoredMode) -> HuntScheduleState:
    """*stored* and the change waiting on it, without the load figures."""
    state = HuntScheduleState(mode=stored.mode, mode_error=stored.error)
    waiting = _pending_schedule(request)
    if waiting is not None:
        state.pending_mode = mode_of(waiting.doc)
        state.review_required = True
        state.review_branch = waiting.branch
    return state


def _schedule_etag(mode: ScheduleMode) -> str:
    """The entity-tag the schedule answers with, which follows the committed mode."""
    return etag_of({"schedule_mode": mode.value})


@router.get(
    "/hunt-schedule",
    response_model=HuntScheduleState,
    dependencies=[Depends(require_platform_action(scopes_dict["hunt_read"]))],
)
def get_hunt_schedule(
    user: CurrentUser, request: Request, response: Response, settings: Settings
) -> HuntScheduleState:
    """How hunts are scheduled and how flat the load is.

    Each hunt's next run is ``next_due`` on the hunts list. Without a deploy repo the mode
    is simple.
    """
    stored = stored_mode(getattr(request.app.state, "gitcrud", None))
    state = _schedule_state(request, stored)
    if state.review_branch:
        # Git holds the branch and not its PR, so the forge is asked, only while one waits.
        state.pr_url = open_review_url(request, state.review_branch)
    state.flatness, state.costed_hunts = schedule_flatness(settings, state.mode)
    response.headers["ETag"] = _schedule_etag(state.mode)
    return state


@router.put(
    "/hunt-schedule",
    response_model=HuntScheduleState,
    dependencies=[Depends(require_platform_action(scopes_dict["governance_write"]))],
    responses={
        412: {"description": "A precondition failed: the mode changed since it was read"},
        428: {"description": "precondition_required: send If-Match"},
        503: {"description": "not_configured: this engine has no deploy repo"},
    },
)
def put_hunt_schedule(
    body: HuntScheduleRequest,
    user: CurrentUser,
    request: Request,
    response: Response,
    settings: Settings,
    hunts: OptionalHuntConfigReg,
    preconditions: PreconditionHeaders,
    dry_run: DryRun,
) -> HuntScheduleState:
    """Choose how every org's hunts are scheduled, as one audited commit.

    The runner and next_due follow without a restart. A production+team write goes to a
    review branch: ``mode`` then stays as it was, ``pending_mode`` names the change and the
    ``X-DFE-Review-Required`` header is set. A broken settings file is written afresh.
    ``If-Match`` takes the ETag of the GET. The answer carries no ``flatness``.
    503 ``not_configured`` without a deploy repo.
    """
    gc = _gitcrud(request)
    summary = f"hunt schedule mode {body.mode.value}"
    message = build_message(
        CommitContext(
            ctype="rbac",
            scope=SCHEDULE_NAME,
            summary=summary,
            actor=user.user_id,
            role=scopes_dict["governance_write"],
        )
    )
    posture = WritePosture.from_settings(settings, forge=getattr(request.app.state, "forge", None))

    def _attempt() -> tuple[bool, WriteOutcome | None]:
        with gc.reading():
            stored = stored_mode(gc)
            base = gc.head_revision()
        preconditions.check(_schedule_etag(stored.mode))
        # The stored file alone says whether this writes, whatever waits for review.
        unchanged = stored.error is None and body.mode is stored.mode
        if unchanged or dry_run:
            return unchanged, None

        def _write(branch: str):
            target, value = (SCHEDULE_CLASS, SCHEDULE_NAME), body.mode.value
            guard = (user.user_id, message, base, branch)
            if stored.error:
                return gc.put(*target, {SCHEDULE_KEY: value}, *guard)
            return gc.set_key(*target, SCHEDULE_KEY, value, *guard)

        return unchanged, posture.route(
            gc=gc,
            cls_name=SCHEDULE_CLASS,
            name=SCHEDULE_NAME,
            actor=user.user_id,
            title=f"rbac({SCHEDULE_NAME}): {summary}",
            write=_write,
        )

    unchanged, outcome = gc.retry_on_conflict(_attempt)
    if outcome is not None:
        if outcome.changed:
            audit_resource_change(
                user.user_id,
                "governance",
                "hunt-schedule",
                "updated",
                {"mode": body.mode.value} | (review_audit_detail(outcome) or {}),
            )
        apply_review_headers(response, outcome)
        if not outcome.review_required and hunts is not None:
            # A runner scaled to zero publishes nothing, so the engine moves the schedule KEDA reads.
            hunts.republish()
    state = _schedule_state(request, stored_mode(gc))
    response.headers["ETag"] = _schedule_etag(state.mode)
    if dry_run:
        state.would_change = not unchanged
    if outcome is not None and outcome.review_required:
        state.pending_mode = body.mode
        state.review_required = True
        state.pr_url = outcome.pr_url or None
        state.review_branch = outcome.branch
    if state.review_branch and not state.pr_url:
        # A forge that already has the PR names none in refusing a second.
        state.pr_url = open_review_url(request, state.review_branch)
        if outcome is not None:
            set_review_headers(
                response, review_required=outcome.review_required, pr_url=state.pr_url
            )
    return state
