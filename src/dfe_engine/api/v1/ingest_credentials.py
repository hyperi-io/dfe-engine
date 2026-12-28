#  Project:      dfe-engine
#  File:         api/v1/ingest_credentials.py
#  Purpose:      An org's ingest credentials: the bearer tokens dfe-receiver holds to orgs
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Ingest credentials, owned by an org and nested under it.

GET    /api/v1/orgs/{org}/ingest-credentials                       -> list
GET    /api/v1/orgs/{org}/ingest-credentials/{credential}          -> get
PUT    /api/v1/orgs/{org}/ingest-credentials/{credential}          -> apply
DELETE /api/v1/orgs/{org}/ingest-credentials/{credential}          -> delete
POST   /api/v1/orgs/{org}/ingest-credentials/{credential}/rotate   -> rotate

A credential is a bearer token a sender presents to dfe-receiver, and the orgs its
records may land in. The receiver holds each record's ``_org_id`` to them, so a
record lands only in an org its credential binds. ``apply`` creates with
``If-None-Match: *`` and mints the token, which comes back in that response and
never again, or updates the binding with ``If-Match``. ``rotate`` mints a new token
in place of the old one. Every mutation takes ``dry_run``. A mutation another write
gets to first changes nothing. It answers 412 where its precondition no longer holds,
else 409 ``conflict``, and may be sent again as it is. The exception is a delete that
has revoked the token by then: it keeps the credential without it and answers 409, and
a rotate gives the credential a new one.

A listener is every org's, so only a caller holding ``org:ingest_credentials:write`` at
system scope closes one: by ``POST /ingest/listeners/{listener}/close``, or by applying a
credential that lists it. Anyone else's apply that lists an open listener answers 409
``listener_open``. A listener stays closed after its last credential goes. A delete names
the listeners it leaves like that in ``closed_listeners``, and
``POST /ingest/listeners/{listener}/open`` opens one.

Reads need ``org:read`` at the owning org's scope. Writes need
``org:ingest_credentials:write`` there, and at the scope of every other org the
credential binds, because a credential writes into each of them. ``org:*`` grants
it, ``org:write`` alone does not, so a role can hold it without org create and edit.
A credential with ``wec`` signs Windows hosts in, and every write of one needs it at
system scope.
"""

import functools
import re
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from scalo.api import (
    DryRun,
    FieldError,
    ListParams,
    Page,
    PreconditionHeaders,
    Preconditions,
    ProblemError,
    etag_of,
    paginate,
)
from scalo.concurrency import run_blocking
from scalo.logger import logger
from scalo.secrets.exceptions import SecretsError

from dfe_engine.api.deps import (
    CurrentUser,
    check_action,
    is_action_allowed,
    require_credential_reauth,
    require_org_action,
)
from dfe_engine.api.errors import ErrorCode, backend_failure
from dfe_engine.api.v1.orgs import reconcile_tenancy
from dfe_engine.api.write_turn import WRITE_TURN
from dfe_engine.auth import Scope
from dfe_engine.auth.audit import audit_resource_change
from dfe_engine.auth.rbac_scopes import scopes_dict
from dfe_engine.gitcrud import ConcurrencyConflictError
from dfe_engine.kafka.topics import ensure_wec_bookmarks
from dfe_engine.orgs.credential_lock import CredentialLockError
from dfe_engine.orgs.ingest_credentials import (
    BEARER_LISTENERS,
    CREDENTIAL_ID_PATTERN,
    SYNTHETIC_DATA_CREDENTIAL,
    CredentialChangedError,
    CredentialGoneError,
    CredentialIdTakenError,
    IngestCredential,
    IngestListener,
    RecordNotChangedError,
    RevokedCredentialChangedError,
)
from dfe_engine.orgs.ingest_tokens import (
    credential_secret_path,
    drop_token,
    listeners_left_closed,
    listeners_needing_token,
    mint_token,
    new_token_id,
    store_token,
    sync_bearer_tokens,
)
from dfe_engine.orgs.registry import OrgRegistry, UnreadableOrgError
from dfe_engine.orgs.tenancy import Tenancy
from dfe_engine.orgs.token_listeners import UnreadableListenersError
from dfe_engine.orgs.wec import WecIdentity, clash
from dfe_engine.secrets import DfeSecrets

router = APIRouter(
    prefix="/orgs/{org}/ingest-credentials",
    tags=["Ingest credentials"],
    dependencies=[WRITE_TURN],
)

_READ = Depends(require_org_action(scopes_dict["org_read"]))
_WRITE = Depends(require_org_action(scopes_dict["org_ingest_credentials_write"]))
# A credential is issued, changed or revoked only on a fresh sign-in, as an API key is.
_REAUTH = Depends(require_credential_reauth)

_RESOURCE = "ingest_credential"

_TOKEN_DESCRIPTION = (
    "The bearer token a sender presents as `Authorization: Bearer <token>`. Returned "
    "once, by the request that mints it, and never again"
)


# -- Request / Response models -----------------------------------------------


class IngestCredentialSpec(BaseModel):
    """What an operator sets on an ingest credential."""

    model_config = ConfigDict(extra="forbid")

    orgs: list[str] | None = Field(
        default=None,
        description="The orgs its records may land in, the owning org among them. Unset is "
        "the owning org alone",
    )
    default_org: str | None = Field(
        default=None,
        description="The org a record takes when no rule picks one of orgs. Unset is the "
        "owning org",
    )
    listeners: list[IngestListener] = Field(
        default_factory=lambda: list(BEARER_LISTENERS),
        min_length=1,
        description="The receiver listeners that accept its token. Unset is every one",
    )
    wec: WecIdentity | None = Field(
        default=None,
        description="The Windows hosts it signs in, in place of a token. Such a credential "
        "binds the owning org alone and takes no listeners",
    )


class IngestCredentialResponse(BaseModel):
    """An ingest credential, never its token."""

    name: str = Field(description="The credential id, unique across every org")
    org: str = Field(description="The org that owns it")
    orgs: list[str] = Field(description="The orgs its records may land in")
    default_org: str = Field(description="The org a record takes when no rule picks one")
    listeners: list[IngestListener] = Field(description="The listeners that accept its token")
    created_at: str = Field(description="When it was created (ISO 8601)")
    rotated_at: str | None = Field(
        description="When its current token was minted (ISO 8601), null on one with wec"
    )
    wec: WecIdentity | None = Field(
        default=None, description="The Windows hosts it signs in. One with these has no token"
    )


class IngestCredentialWriteResponse(IngestCredentialResponse):
    """The credential a write leaves, and the token when this write minted one."""

    token: str | None = Field(default=None, description=_TOKEN_DESCRIPTION)
    dry_run: bool = Field(description="Nothing was written: this is what the write would do")
    apps_synced: list[str] = Field(
        default_factory=list, description="The app overlays the binding change rewrote"
    )
    apps_sync_error: str | None = Field(
        default=None,
        description="Why the app overlays were not brought into step, or after an edit or a "
        "rotate the receiver's bearer secrets, if not",
    )
    restart_required: list[str] = Field(
        default_factory=list, description="One command per app that cannot take the change in place"
    )


class IngestCredentialDeleteResponse(BaseModel):
    """What deleting a credential leaves behind."""

    closed_listeners: list[IngestListener] = Field(
        description="The deleted credential's listeners that no accepted credential lists "
        "now. Each stays closed to operator tokens until an operator opens it"
    )
    dry_run: bool = Field(description="Nothing was written: this is what the delete would do")
    apps_synced: list[str] = Field(
        default_factory=list, description="The app overlays the delete rewrote"
    )
    apps_sync_error: str | None = Field(
        default=None, description="Why the app overlays were not brought into step, if not"
    )
    restart_required: list[str] = Field(
        default_factory=list, description="One command per app that cannot take the change in place"
    )


_BEHIND_A_ROTATE = (
    "The token is rotated, but rewriting the receiver's bearer secrets failed, so until the "
    "next sync a listener may still take the old token or reject this one. The engine log has "
    "the reason"
)
_BEHIND_AN_EDIT = (
    "The edit is stored, but rewriting the receiver's bearer secrets failed, so until the next "
    "sync a listener it added may reject the token. The "
    "engine log has the reason"
)

# -- Helpers -----------------------------------------------------------------


def _registry(request: Request) -> OrgRegistry:
    return request.app.state.org_registry


def _secrets(request: Request) -> DfeSecrets:
    return request.app.state.dfe_secrets


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _require_org(registry: OrgRegistry, org: str) -> None:
    """Raises: ProblemError: 404 ``not_found`` when no org is named *org*."""
    if registry.get(org) is None:
        raise ProblemError(404, f"Org '{org}' not found", code="not_found")


def _owned(registry: OrgRegistry, org: str, name: str) -> IngestCredential | None:
    """The credential *name* when *org* owns it. One another org owns reads as absent here."""
    held = registry.ingest_credentials.get(name)
    return held if held is not None and held.org == org else None


def _absent(org: str, name: str) -> ProblemError:
    """404 ``not_found`` for a credential *org* does not own."""
    return ProblemError(
        404, f"Ingest credential '{name}' not found in org '{org}'", code="not_found"
    )


def _require_owned(registry: OrgRegistry, org: str, name: str) -> IngestCredential:
    """Raises: ProblemError: 404 ``not_found`` unless *org* owns a credential *name*."""
    held = _owned(registry, org, name)
    if held is None:
        raise _absent(org, name)
    return held


def credential_etag(credential: IngestCredential) -> str:
    """The credential's ETag, over the fields an operator sets."""
    return etag_of(credential.content())


def _shown(credential: IngestCredential) -> dict[str, Any]:
    return {**credential.model_dump(), "rotated_at": credential.rotated_at or None}


def _response(credential: IngestCredential) -> IngestCredentialResponse:
    return IngestCredentialResponse.model_validate(_shown(credential))


def _written(
    credential: IngestCredential,
    *,
    dry_run: bool,
    token: str | None = None,
    synced: Any = None,
    behind: str | None = None,
) -> IngestCredentialWriteResponse:
    failed = [behind, synced.error if synced is not None else None]
    return IngestCredentialWriteResponse(
        **_shown(credential),
        token=token,
        dry_run=dry_run,
        apps_synced=list(synced.changes) if synced is not None else [],
        apps_sync_error="; ".join(filter(None, failed)) or None,
        restart_required=synced.restart_required if synced is not None else [],
    )


def _field(field: str, detail: str) -> FieldError:
    return FieldError(field=field, location="body", detail=detail, code="invalid_binding")


def _desired(
    registry: OrgRegistry,
    org: str,
    name: str,
    spec: IngestCredentialSpec,
) -> IngestCredential:
    """The credential *spec* describes, refused where the receiver could not hold it.

    Raises:
        ProblemError: 422 ``invalid_binding`` with one field error per problem: an
            org that is not registered or is listed twice, an ``orgs`` without the
            owning org, a ``default_org`` outside ``orgs``, or a listener listed twice.
    """
    orgs = spec.orgs if spec.orgs is not None else [org]
    default_org = spec.default_org if spec.default_org is not None else org
    listed, unreadable = registry.snapshot()
    if broken := sorted(unreadable.intersection(orgs)):
        raise UnreadableOrgError(broken)
    known = {registered.name for registered in listed}
    errors: list[FieldError] = []
    for index, bound in enumerate(orgs):
        if bound not in known:
            errors.append(_field(f"orgs.{index}", f"'{bound}' is not a registered org"))
        elif orgs.index(bound) != index:
            errors.append(_field(f"orgs.{index}", f"'{bound}' is listed twice"))
    if org not in orgs:
        errors.append(_field("orgs", f"the owning org '{org}' is not one of them"))
    if default_org not in orgs:
        errors.append(
            _field(
                "default_org",
                f"'{default_org}' is not one of orgs, so its records would land outside the "
                "binding the receiver holds them to",
            )
        )
    if len(set(spec.listeners)) != len(spec.listeners):
        errors.append(_field("listeners", "a listener is listed twice"))
    if spec.wec is not None:
        if orgs != [org]:
            errors.append(
                _field("orgs", f"Windows hosts send to one org, so leave this out or list '{org}'")
            )
        if "listeners" in spec.model_fields_set:
            errors.append(_field("listeners", "Windows hosts present no token, so leave this out"))
    if errors:
        raise ProblemError(
            422,
            "The credential's binding is one the receiver could not hold",
            code="invalid_binding",
            errors=errors,
        )
    return IngestCredential(
        name=name,
        org=org,
        orgs=orgs,
        default_org=default_org,
        listeners=spec.listeners if spec.wec is None else [],
        wec=spec.wec,
    )


def _check_bound_orgs(request: Request, user: Any, credential: IngestCredential) -> None:
    """``org:ingest_credentials:write`` at every org it binds beyond its owner, which the route checked."""
    action = scopes_dict["org_ingest_credentials_write"]
    for bound in credential.orgs:
        if bound != credential.org:
            check_action(request, user, action, scope=Scope(type="org", id=bound))


def _refuse_open_listeners(request: Request, user: Any, credential: IngestCredential) -> None:
    """409 ``listener_open`` where *credential* would close a listener for a caller who may not.

    Raises:
        ProblemError: 409 ``listener_open``, or 503 ``service_unavailable`` where the list of
            closed listeners can't be read.
    """
    if is_action_allowed(request, user, scopes_dict["org_ingest_credentials_write"]):
        return
    registry = _registry(request)
    try:
        closed = registry.token_listeners.get()
    except Exception as exc:  # what can't be read can't be said to be closed
        raise backend_failure(
            503,
            ErrorCode.SERVICE_UNAVAILABLE,
            "The list of closed ingest listeners can't be read, so nothing was written; the "
            "engine log has the reason",
            exc,
            event="closed ingest listeners not read",
        ) from exc
    shut = listeners_needing_token(replace(Tenancy.read(registry), token_listeners=closed))
    opened = [name for name in credential.listeners if name not in shut]
    if not opened:
        return
    named = ", ".join(f"'{name}'" for name in opened)
    closes = " and ".join(f"POST /api/v1/ingest/listeners/{name}/close" for name in opened)
    raise ProblemError(
        409,
        f"No token is needed yet on listener {named}, which every org's senders share. Ask an "
        f"operator to close it first: {closes}",
        code="listener_open",
    )


def _check_operator(request: Request, user: Any) -> None:
    """``org:ingest_credentials:write`` at system scope, which every write of a ``wec`` credential takes.

    One names files, a secret and a realm or CA that no org admin controls.
    """
    check_action(request, user, scopes_dict["org_ingest_credentials_write"])


def _refuse_wec(request: Request, credential: IngestCredential) -> None:
    """Refuse a credential for Windows hosts that the receiver could not load.

    Raises:
        ProblemError: 409 ``wec_certificate_unset`` while the deployer has named no server
            certificate, or 409 ``wec_hosts_taken``, naming the other credential, where the
            receiver could not tell its hosts from that one's.
    """
    if credential.wec is None:
        return
    if not request.app.state.settings.ingest.wec.certificate_named:
        raise ProblemError(
            409,
            "No server certificate is named for the Windows event listeners. Set "
            "DFE_ENGINE_INGEST_WEC_CERT_FILE and DFE_ENGINE_INGEST_WEC_KEY_FILE to its paths in "
            "dfe-receiver's container, then send this again",
            code="wec_certificate_unset",
        )
    for other in _registry(request).ingest_credentials.list():
        if other.wec is None or other.name == credential.name:
            continue
        if found := clash(credential.wec, other.wec):
            field, reason = found
            raise ProblemError(
                409,
                "The receiver could not tell this credential's hosts from those of "
                f"'{other.name}' in org '{other.org}': {reason}",
                code="wec_hosts_taken",
                errors=[
                    FieldError(field=field, location="body", detail=reason, code="wec_hosts_taken")
                ],
            )


def _ensure_bookmarks(request: Request, credential: IngestCredential) -> None:
    """Create the topic the receiver keeps Windows hosts' positions in, before one may sign in.

    Raises:
        ProblemError: 503 ``service_unavailable`` when the broker does not hold it.
    """
    outcome = ensure_wec_bookmarks([credential], request.app.state.settings)
    if outcome.failed:
        failed = "; ".join(f"{name}: {reason}" for name, reason in outcome.failed)
        logger.error("Windows event bookmark topic not created", reason=failed)
        raise ProblemError(
            503,
            "The topic that holds each Windows host's position could not be created, so "
            "nothing was written; the engine log has the reason",
            code=ErrorCode.SERVICE_UNAVAILABLE,
        )


def unreadable_listeners(exc: UnreadableListenersError) -> ProblemError:
    """409 ``ingest_listeners_unreadable``, naming the doc to fix and what is wrong with it."""
    logger.warning("closed ingest listeners not readable", error=str(exc))
    return ProblemError(
        409,
        "The stored list of closed listeners cannot be read, fix "
        f"governance/settings/ingest_listeners.yaml: {exc.fault}",
        code="ingest_listeners_unreadable",
    )


def _secrets_failure(exc: Exception) -> ProblemError:
    return backend_failure(
        503,
        "secrets_unavailable",
        "the secrets backend refused an ingest credential token; the engine log has the reason",
        exc,
        event="ingest credential token not written",
    )


# -- Writes, run off the event loop ------------------------------------------


def _sync_tokens(request: Request) -> None:
    """Rewrite the receiver's bearer secrets from the credentials as they now are.

    Raises:
        ProblemError: 503 ``secrets_unavailable`` when the secrets backend refuses.
    """
    try:
        sync_bearer_tokens(
            _registry(request),
            _secrets(request),
            getattr(request.app.state, "bearer_mirror", None),
        )
    except SecretsError as exc:
        raise _secrets_failure(exc) from exc


def _changed_since_read(
    request: Request, credential: IngestCredential, preconditions: Preconditions
) -> ProblemError:
    """The answer for a write another write got to first, judged on the credential as it is now.

    A precondition that no longer holds answers its own 412, with the ETag as it is now.
    One that still holds, or none, lost to a change no ETag shows, such as a rotate's
    new token, and answers 409 ``conflict``.
    """
    now = _owned(_registry(request), credential.org, credential.name)
    try:
        preconditions.check(None if now is None else credential_etag(now), require=False)
    except ProblemError as failed:
        return failed
    return ProblemError(
        409,
        "The ingest credential changed while this request was writing it, retry",
        code=ErrorCode.CONFLICT,
    )


def _require_added_orgs(
    registry: OrgRegistry, credential: IngestCredential, current: IngestCredential | None
) -> None:
    """Raise 409 ``conflict`` where an org *credential* adds has gone since the request was checked.

    One *current* binds already cannot go, since an org delete refuses while it is bound.
    """
    bound = current.orgs if current is not None else []
    gone = [org for org in credential.orgs if org not in bound and registry.get(org) is None]
    if gone:
        raise ProblemError(
            409,
            f"Org '{gone[0]}' was deleted while this request was writing the credential",
            code=ErrorCode.CONFLICT,
        )


def _store(
    request: Request,
    credential: IngestCredential,
    preconditions: Preconditions,
    *,
    new: bool = False,
    current: IngestCredential | None = None,
) -> frozenset[IngestListener]:
    """Store *credential*, returning the listeners it newly closed.

    ``new`` stores it only where no credential has its id, and ``current`` only where
    the stored one is still that credential.

    Raises:
        ProblemError: 409 ``credential_id_taken`` when another org took the id first.
        ProblemError: 412 or 409 ``conflict`` when another write created, changed or
            removed it since, as :func:`_changed_since_read` judges, and 409
            ``conflict`` when the deploy repo kept moving under the listener list, or an
            org it names was deleted.
        ListenersNotStoredError: Answered 503, an edit that drops a listener the list
            could not be shown to hold.
    """
    registry = _registry(request)

    def admit() -> None:
        _require_added_orgs(registry, credential, current)
        # Again under the store's lock, where no other row can land first.
        _refuse_wec(request, credential)

    try:
        return registry.ingest_credentials.put(credential, new=new, current=current, admit=admit)
    except CredentialIdTakenError as exc:
        raise ProblemError(409, str(exc), code="credential_id_taken") from exc
    except CredentialChangedError as exc:
        raise _changed_since_read(request, credential, preconditions) from exc
    except UnreadableListenersError as exc:
        raise unreadable_listeners(exc) from exc
    except ConcurrencyConflictError as exc:
        raise ProblemError(
            409,
            "The deploy repo changed while the closed listeners were being stored, retry",
            code=ErrorCode.CONFLICT,
        ) from exc


def _put(
    request: Request,
    credential: IngestCredential,
    current: IngestCredential,
    preconditions: Preconditions,
) -> str | None:
    """Store *credential* where the stored one is still *current*, then rewrite the bearer secrets.

    *credential* names *current*'s token, so a rotate that lands first keeps its own: its
    record and new token stand, and this write changes nothing.

    Returns:
        None, or what to tell the caller when the bearer secrets were not rewritten.

    Raises:
        ProblemError: 409 ``credential_id_taken`` when another org took the id first.
        ProblemError: 412 or 409 ``conflict`` when another write changed or removed it since.
    """
    _store(request, credential, preconditions, current=current)
    # An edit that only drops listeners wrote the bearer secrets before the record.
    if set(credential.listeners) < set(current.listeners):
        return None
    try:
        sync_bearer_tokens(
            _registry(request),
            _secrets(request),
            getattr(request.app.state, "bearer_mirror", None),
        )
    except Exception as exc:  # the edit is stored, so a 503 would say it was not
        logger.error(
            "bearer secrets not rewritten after an edit",
            ingest_id=credential.name,
            error=str(exc),
        )
        return _BEHIND_AN_EDIT
    return None


def _drop_quietly(secrets: DfeSecrets, credential: IngestCredential) -> None:
    """Drop the token stored under *credential*'s ``token_id``, logging whatever stops it."""
    try:
        drop_token(secrets, credential)
    except Exception as exc:  # the write this follows has its own answer to give
        logger.warning(
            "ingest credential token not dropped", ingest_id=credential.name, error=str(exc)
        )


def _drop_unless_named(request: Request, credential: IngestCredential) -> None:
    """Drop the token stored under *credential*'s ``token_id`` unless the stored record names it.

    A put-back that never landed leaves the record on this token, and dropping it would
    leave a record pointing at nothing. A record that cannot be read keeps the token too,
    because an orphan token is inert.
    """
    try:
        stored = _registry(request).ingest_credentials.get(credential.name)
    except Exception as exc:  # The caller's own failure must reach it, whatever the read raises.
        logger.warning(
            "ingest credential token kept, its record could not be read",
            ingest_id=credential.name,
            path=credential_secret_path(credential),
            error=str(exc),
        )
        return
    if stored is None or stored.token_id != credential.token_id:
        _drop_quietly(_secrets(request), credential)


def _put_back_record(request: Request, credential: IngestCredential) -> None:
    """Remove the record a create stored, while it is still *credential*.

    The removal fires the org listeners, so the bearer secrets are rewritten without it.
    A record another write removed, changed or took since is left as that write made it,
    and logged. Any other failure raises.
    """
    credentials = _registry(request).ingest_credentials
    try:
        # Its token was never handed out, so nothing has to be closed for it.
        credentials.delete(credential.name, current=credential, hold=False)
    except (KeyError, CredentialChangedError) as exc:
        logger.warning("ingest credential not put back", ingest_id=credential.name, error=str(exc))


def _left_closed_by_a_create(
    failed: ProblemError, closed: frozenset[IngestListener], synced: Any
) -> ProblemError:
    """*failed*, saying how to open what the create it ends leaves closed.

    Opening them back here could open a listener another replica's write relies on.
    *synced* is the reconcile that told the receiver, None where there is none.
    """
    opens = " and ".join(f"POST /api/v1/ingest/listeners/{name}/open" for name in sorted(closed))
    detail = [
        f"{failed.problem.detail}. No credential was created, and what it closed stays closed "
        f"to requests without a token. To open: {opens}"
    ]
    if synced is not None:
        if synced.error:
            detail.append(f"The receiver may not have been updated: {synced.error}")
        detail.extend(synced.restart_required)
    return ProblemError(
        failed.status,
        ". ".join(detail),
        code=failed.problem.code,
        headers=failed.headers,
    )


def _mint(
    request: Request,
    credential: IngestCredential,
    token: str,
    preconditions: Preconditions,
    *,
    user: Any,
    previous: IngestCredential | None = None,
) -> str | None:
    """Store *token* under the credential's own ``token_id``, then the credential, then the bearer secrets.

    The token goes first, so a stored credential never names a token that is not
    there. Its secret is this mint's alone, so storing it touches no other write's
    token. The record then decides a race: a create stores it only where no credential
    has its id, a rotate only where the stored one is still *previous*. The write that
    loses drops its own token and nothing else. A replica that dies between the two
    leaves a token no record names, which nothing ever presents.

    A create whose bearer secrets cannot be written is put back: its caller got no token.
    It leaves nothing of the credential, but the listeners it closed stay closed, which
    its error says once the apps are reconciled for *user*. The token it minted is
    dropped once the put-back has ended, unless the
    stored record still names it, as it does after a put-back that never landed. A
    put-back that fails raises in place of the caller's error.

    A rotate is never put back once its record holds the new token, because the receiver
    may hold that token already. Its old token's secret is dropped, the bearer secrets are
    rewritten, and nothing that fails from there costs the caller the new token.

    Returns:
        None, or what to tell a rotate's caller when the bearer secrets were not rewritten.

    Raises:
        ProblemError: 409 ``credential_id_taken`` when another org took the id first,
            503 ``secrets_unavailable`` when the secrets backend refuses the token, or a
            create's bearer secrets cannot be written.
        ProblemError: 412 or 409 ``conflict`` when another write created, changed or
            removed it first.
    """
    secrets = _secrets(request)
    try:
        store_token(secrets, credential, token)
    except SecretsError as exc:
        raise _secrets_failure(exc) from exc
    try:
        closed = _store(request, credential, preconditions, new=previous is None, current=previous)
    except BaseException:
        _drop_quietly(secrets, credential)
        raise
    if previous is None:
        try:
            _sync_tokens(request)
        except Exception as exc:
            try:
                _put_back_record(request, credential)
            except CredentialLockError:
                # Nobody was given the token, so it goes now and no sync can make it live.
                _drop_quietly(secrets, credential)
                _registry(request).leave(
                    f"put-back:{credential.token_id}",
                    functools.partial(_put_back_record, request, credential),
                )
                raise
            finally:
                _drop_unless_named(request, credential)
            if closed:
                synced = reconcile_tenancy(request, user)
                if isinstance(exc, ProblemError):
                    raise _left_closed_by_a_create(exc, closed, synced) from exc
            raise
        return None
    _drop_quietly(secrets, previous)
    # Synced after the drop, so an old record another replica put back names no token.
    try:
        sync_bearer_tokens(
            _registry(request), secrets, getattr(request.app.state, "bearer_mirror", None)
        )
    except Exception as exc:  # the caller must still get the new token
        logger.error(
            "bearer secrets not rewritten after a rotate",
            ingest_id=credential.name,
            error=str(exc),
        )
        return _BEHIND_A_ROTATE
    return None


def _revoke(request: Request, credential: IngestCredential) -> None:
    """Drop *credential*'s token, then rewrite the bearer secrets without it.

    With no token stored every later sync leaves the credential out, so a delete that
    stops here never brings the token back.

    Raises:
        ProblemError: 503 ``secrets_unavailable`` when the secrets backend or mirror refuses.
    """
    try:
        drop_token(_secrets(request), credential)
    except SecretsError as exc:
        raise _secrets_failure(exc) from exc
    _sync_tokens(request)


def _delete(
    request: Request,
    credential: IngestCredential,
    preconditions: Preconditions,
    *,
    actor: str,
) -> None:
    """Revoke the token, then remove the credential where it is still *credential*.

    A write that lands before the token is revoked keeps the credential, and this delete
    changes nothing. One that lands after keeps the record without the token this delete
    held, which is audited against *actor*. A delete that stops part way leaves the
    record, to be sent again.

    Raises:
        ProblemError: 503 ``secrets_unavailable`` when the secrets backend or mirror
            refuses, or ``service_unavailable`` when the record cannot be removed.
        ProblemError: 412 or 409 ``conflict`` when another write changed or removed it since.
        ProblemError: 409 ``conflict`` when it changed once its token was off, 404
            ``not_found`` when it went.
        ListenersNotStoredError: Answered 503, its listeners could not be closed first.
    """
    try:
        _registry(request).ingest_credentials.delete(
            credential.name,
            current=credential,
            revoke=functools.partial(_revoke, request, credential)
            if credential.wec is None
            else None,
        )
    except CredentialGoneError as exc:
        raise _absent(credential.org, credential.name) from exc
    except RevokedCredentialChangedError as exc:
        audit_resource_change(actor, _RESOURCE, credential.name, "revoked", {"org": credential.org})
        raise ProblemError(
            409,
            "The ingest credential changed while it was being deleted, so it is kept, but the "
            "token it had is off the receiver. Read it, then send the delete again to remove "
            "it or rotate it for a new token",
            code=ErrorCode.CONFLICT,
        ) from exc
    except (KeyError, CredentialChangedError) as exc:
        raise _changed_since_read(request, credential, preconditions) from exc
    except RecordNotChangedError as exc:
        # The token's own secret is dropped by now, so no later sync writes it back.
        raise backend_failure(
            503,
            ErrorCode.SERVICE_UNAVAILABLE,
            "The token is revoked but the credential is still there, so send the delete again"
            if credential.wec is None
            else "The credential is still there and its Windows hosts are still accepted, so send "
            "the delete again",
            exc.__cause__ or exc,
            event="ingest credential record not removed",
        ) from exc


# -- Endpoints ---------------------------------------------------------------


@router.get("", response_model=Page[IngestCredentialResponse], dependencies=[_READ])
def list_ingest_credentials(
    org: str, request: Request, query: ListParams
) -> Page[IngestCredentialResponse]:
    """List the ingest credentials an org owns, by id. Takes no filter or order_by."""
    registry = _registry(request)
    _require_org(registry, org)
    return paginate([_response(c) for c in registry.ingest_credentials.owned_by(org)], query)


@router.get("/{credential}", response_model=IngestCredentialResponse, dependencies=[_READ])
def get_ingest_credential(
    org: str, credential: str, request: Request, response: Response
) -> IngestCredentialResponse:
    """Get one ingest credential, never its token. Its ``ETag`` is an apply's ``If-Match``."""
    held = _require_owned(_registry(request), org, credential)
    response.headers["ETag"] = credential_etag(held)
    return _response(held)


@router.put(
    "/{credential}", response_model=IngestCredentialWriteResponse, dependencies=[_WRITE, _REAUTH]
)
async def apply_ingest_credential(
    org: str,
    credential: str,
    body: IngestCredentialSpec,
    user: CurrentUser,
    request: Request,
    response: Response,
    preconditions: PreconditionHeaders,
    dry_run: DryRun,
) -> IngestCredentialWriteResponse:
    """Create an ingest credential and mint its token, or change what it binds.

    ``If-None-Match: *`` creates it and answers 201 with the token, once.
    ``If-Match: <etag>`` updates its orgs, default org and listeners and keeps its
    token, and answers 503, changing nothing, when it drops a listener the closed
    list cannot record or the token cannot be taken off. Once the edit is stored it
    answers 200, and ``apps_sync_error`` says so where the bearer secrets were not
    rewritten. A credential id is unique across every org, so creating one another org
    holds answers 409 ``credential_id_taken``, as does the engine's own
    ``dfe-engine-synthetic-data``. Below system scope, listing a listener that needs no
    token yet answers 409 ``listener_open``. A binding the receiver could not
    hold answers 422 ``invalid_binding`` with a field error for each problem. A write
    another one got to first answers 412 where its precondition no longer holds, else
    409 ``conflict``, and changes nothing.

    One with ``wec`` signs Windows hosts in and mints no token. Writing one needs
    ``org:ingest_credentials:write`` at system scope. Until the deployer names a server
    certificate it answers 409 ``wec_certificate_unset``. Hosts the receiver could not tell
    from another credential's answer 409 ``wec_hosts_taken``, naming that credential. A
    bookmark topic the broker does not hold answers 503 and stores nothing.
    """
    if re.fullmatch(CREDENTIAL_ID_PATTERN, credential) is None:
        raise ProblemError(
            422,
            "A credential id is 1 to 128 letters, digits, '.', '_' or '-', starting with a "
            "letter or digit",
            code="invalid_credential_id",
        )
    if credential == SYNTHETIC_DATA_CREDENTIAL:
        raise ProblemError(
            409,
            f"Ingest credential id {credential!r} is the engine's own, which its synthetic "
            "data streams present",
            code="credential_id_taken",
        )
    registry = _registry(request)
    _require_org(registry, org)
    current = _owned(registry, org, credential)
    if body.wec is not None or (current is not None and current.wec is not None):
        _check_operator(request, user)
    preconditions.check(None if current is None else credential_etag(current))
    if current is None and registry.ingest_credentials.get(credential) is not None:
        raise ProblemError(
            409,
            f"Ingest credential id '{credential}' is taken: ids are unique "
            "across every org because the receiver keys its bindings on them",
            code="credential_id_taken",
        )
    desired = _desired(registry, org, credential, body)
    _check_bound_orgs(request, user, desired)
    if current is not None and (current.wec is None) != (desired.wec is None):
        raise ProblemError(
            409,
            "A credential that signs Windows hosts in has no token, so one can't become the "
            "other. Delete it and create it again",
            code=ErrorCode.CONFLICT,
        )
    await run_blocking(functools.partial(_refuse_open_listeners, request, user, desired))
    await run_blocking(functools.partial(_refuse_wec, request, desired))
    response.headers["ETag"] = credential_etag(desired)

    if current is not None:
        desired = desired.model_copy(
            update={
                "created_at": current.created_at,
                "rotated_at": current.rotated_at,
                "token_id": current.token_id,
            }
        )
        if dry_run:
            return _written(desired, dry_run=True)
        if desired.wec is not None:
            return await _apply_wec(request, desired, preconditions, user=user, current=current)
        behind = await run_blocking(
            functools.partial(_put, request, desired, current, preconditions)
        )
        audit_resource_change(user.user_id, _RESOURCE, credential, "updated", {"org": org})
        synced = await run_blocking(functools.partial(reconcile_tenancy, request, user))
        # The reconcile rewrites the secrets too, so its success answers for this edit.
        if synced is not None and synced.bearer_current:
            behind = None
        return _written(desired, dry_run=False, synced=synced, behind=behind)

    if dry_run:
        return _written(desired, dry_run=True)
    now = _now()
    if desired.wec is not None:
        desired = desired.model_copy(update={"created_at": now})
        written = await _apply_wec(request, desired, preconditions, user=user)
        response.status_code = 201
        return written
    minted = desired.model_copy(
        update={"created_at": now, "rotated_at": now, "token_id": new_token_id()}
    )
    token = mint_token()
    await run_blocking(functools.partial(_mint, request, minted, token, preconditions, user=user))
    audit_resource_change(user.user_id, _RESOURCE, credential, "created", {"org": org})
    synced = await run_blocking(functools.partial(reconcile_tenancy, request, user))
    response.status_code = 201
    return _written(minted, dry_run=False, token=token, synced=synced)


async def _apply_wec(
    request: Request,
    credential: IngestCredential,
    preconditions: Preconditions,
    *,
    user: Any,
    current: IngestCredential | None = None,
) -> IngestCredentialWriteResponse:
    """Store a credential for Windows hosts, which has no token, and tell the receiver."""
    await run_blocking(functools.partial(_ensure_bookmarks, request, credential))
    await run_blocking(
        functools.partial(
            _store, request, credential, preconditions, new=current is None, current=current
        )
    )
    audit_resource_change(
        user.user_id,
        _RESOURCE,
        credential.name,
        "created" if current is None else "updated",
        {"org": credential.org},
    )
    synced = await run_blocking(functools.partial(reconcile_tenancy, request, user))
    return _written(credential, dry_run=False, synced=synced)


def _left_closed(request: Request, credential: IngestCredential) -> list[IngestListener]:
    """The listeners deleting *credential* leaves closed with no credential."""
    return listeners_left_closed(Tenancy.read(_registry(request)), credential)


@router.delete(
    "/{credential}",
    response_model=IngestCredentialDeleteResponse,
    dependencies=[_WRITE, _REAUTH],
)
async def delete_ingest_credential(
    org: str,
    credential: str,
    user: CurrentUser,
    request: Request,
    preconditions: PreconditionHeaders,
    dry_run: DryRun,
) -> IngestCredentialDeleteResponse:
    """Delete an ingest credential. Its token stops working once the receiver rereads its secret.

    Its listeners stay closed. ``closed_listeners`` names those no credential lists now,
    and ``dry_run`` answers it without deleting. When the closed list cannot record them
    the delete answers 503 and the token stays live. The token is revoked before the
    credential goes, so any other 503 leaves the credential there to delete again. One
    another write got to first answers 412 where its ``If-Match`` no longer holds, else
    409 ``conflict``, and changes nothing. One changed after its token is off is kept and
    answers 409, and a rotate gives it a new token. One removed by then answers 404.

    One with ``wec`` needs ``org:ingest_credentials:write`` at system scope. Deleting the last
    that signs hosts in by one method closes that method's port on dfe-receiver.
    """
    held = _require_owned(_registry(request), org, credential)
    if held.wec is not None:
        _check_operator(request, user)
    preconditions.check(credential_etag(held))
    closed = await run_blocking(functools.partial(_left_closed, request, held))
    if dry_run:
        return IngestCredentialDeleteResponse(closed_listeners=closed, dry_run=True)
    await run_blocking(functools.partial(_delete, request, held, preconditions, actor=user.user_id))
    audit_resource_change(user.user_id, _RESOURCE, credential, "deleted", {"org": org})
    synced = await run_blocking(functools.partial(reconcile_tenancy, request, user))
    return IngestCredentialDeleteResponse(
        closed_listeners=closed,
        dry_run=False,
        apps_synced=list(synced.changes) if synced is not None else [],
        apps_sync_error=synced.error if synced is not None else None,
        restart_required=synced.restart_required if synced is not None else [],
    )


@router.post(
    "/{credential}/rotate",
    response_model=IngestCredentialWriteResponse,
    dependencies=[_WRITE, _REAUTH],
)
async def rotate_ingest_credential(
    org: str,
    credential: str,
    user: CurrentUser,
    request: Request,
    response: Response,
    preconditions: PreconditionHeaders,
    dry_run: DryRun,
) -> IngestCredentialWriteResponse:
    """Mint a new token for an ingest credential. The old one stops working and the binding stays.

    The new token comes back in this response and never again. ``If-Match`` is
    honoured when sent. A rotate the secrets backend refuses before the record holds the
    new token answers 503 and leaves the old token working. One another write got to
    first answers 412 where its ``If-Match`` no longer holds, else 409 ``conflict``, and
    changes nothing. Once the record holds the new token the rotate answers 200 with it,
    and ``apps_sync_error`` says so where the bearer secrets were not rewritten. One that
    signs Windows hosts in has no token to rotate and answers 409 ``no_token``.
    """
    held = _require_owned(_registry(request), org, credential)
    if held.wec is not None:
        raise ProblemError(
            409,
            f"Ingest credential '{credential}' signs Windows hosts in and has no token to rotate",
            code="no_token",
        )
    preconditions.check(credential_etag(held), require=False)
    response.headers["ETag"] = credential_etag(held)
    if dry_run:
        return _written(held, dry_run=True)
    rotated = held.model_copy(update={"rotated_at": _now(), "token_id": new_token_id()})
    token = mint_token()
    behind = await run_blocking(
        functools.partial(_mint, request, rotated, token, preconditions, user=user, previous=held)
    )
    audit_resource_change(user.user_id, _RESOURCE, credential, "rotated", {"org": org})
    return _written(rotated, dry_run=False, token=token, behind=behind)
