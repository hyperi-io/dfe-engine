#  Project:      dfe-engine
#  File:         api/errors.py
#  Purpose:      Engine problem codes, the domain exceptions they answer, and backend-text hiding
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Engine errors as RFC 9457 problem+json, through scalo's ``Problem``.

A route raises :class:`scalo.api.ProblemError` with a stable snake_case ``code``.
The domain exceptions below are answered the same way wherever they are raised.
"""

from collections.abc import Sequence
from typing import Any, NoReturn

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from ruamel.yaml import YAMLError
from scalo.api import ProblemError, problem_response
from scalo.logger import logger
from starlette.routing import BaseRoute

from dfe_engine.api.middleware.access_log import route_template
from dfe_engine.auth.accounts import AccountFileError
from dfe_engine.auth.models import AuthContext
from dfe_engine.http_errors import failure_reference, referenced
from dfe_engine.log_limit import LineLimit
from dfe_engine.orgs.credential_lock import CredentialLockError
from dfe_engine.source.registry import SourceUnreadableError
from dfe_engine.source.site_writes import SourceBoundError

TOPICS_NOT_CREATED = "topics_not_created"
ACCESS_RULES_NOT_APPLIED = "access_rules_not_applied"


# -- Error codes ----------------------------------------------


class ErrorCode:
    """Machine-readable problem codes the console branches on."""

    UNAUTHORIZED = "unauthorized"
    FORBIDDEN = "forbidden"
    VALIDATION_ERROR = "validation_error"
    NOT_FOUND = "not_found"
    INVALID_NAME = "invalid_name"
    CONFLICT = "conflict"
    PROTECTED_ACCOUNT = "protected_account"
    PASSWORD_CHANGE_REQUIRED = "password_change_required"  # noqa: S105, RUF100 - an error code, not a password
    INVALID_SQL = "invalid_sql"
    RULE_MATCHES_EVERYTHING = "rule_matches_everything"
    RULE_EMPTY_FILTER = "rule_empty_filter"
    IMPORT_REFUSED = "import_refused"
    INVALID_TARGET = "invalid_target"
    INTERNAL_ERROR = "internal_error"
    SERVICE_UNAVAILABLE = "service_unavailable"
    SECRETS_UNAVAILABLE = "secrets_unavailable"
    UNRESOLVED_REFERENCE = "unresolved_reference"
    TOO_MANY_TASKS = "too_many_tasks"
    DEPLOY_REPO_BUSY = "deploy_repo_busy"
    CHANGE_UNCONFIRMED = "change_unconfirmed"
    FILE_UNREADABLE = "file_unreadable"
    CREDENTIALS_BUSY = "credentials_busy"
    SETTING_REFUSED = "setting_refused"


def empty_filter_refusal(result: Any) -> ProblemError | None:
    """The 422 for SQL that left no filter, or None when the checked rule has one.

    The hunt window owns time on every rule, so a search filtered only by time has
    nothing left to detect with. ``dropped_bounds`` lists the time bounds taken out,
    empty when the SQL carried no filter at all.
    """
    if not result.empty_filter:
        return None
    bounds = list(result.dropped_bounds)
    message = (
        f"The query filters only on time ({'; '.join(bounds)}). The hunt window already "
        "bounds time for every rule, so this one would match every event."
        if bounds
        else "Rule has empty detection logic (WHERE clause)."
    )
    return ProblemError(
        422,
        f"Rule not saved: {message}",
        code=ErrorCode.RULE_EMPTY_FILTER,
        sql_errors=[{"message": message}],
        dropped_bounds=bounds,
    )


SERVICE_UNAVAILABLE_MESSAGE = "Backing service is unreachable, retry shortly"
SECRETS_UNAVAILABLE_MESSAGE = (
    "The secrets backend refused the request, and the engine log has the reason"
)
CREDENTIALS_BUSY_MESSAGE = "Another change to {guards} is still running, so send the request again"
GITOPS_UNAVAILABLE_MESSAGE = "The deploy repo is unreachable, retry in {seconds}s"
GITOPS_HELD_MESSAGE = (
    "The deploy repo is cloned and the engine hasn't started from it yet, retry in {seconds}s. "
    "If this lasts, the engine log gives the reason"
)
GITOPS_UNRECOVERED_MESSAGE = (
    "The engine hasn't finished undoing an earlier change to the deploy repo that failed, retry "
    "in {seconds}s. If this lasts, the engine log gives the reason"
)
CHANGE_UNCONFIRMED_WHY = "The git server didn't confirm the change."
CHANGE_UNCONFIRMED_MESSAGE = (
    f"{CHANGE_UNCONFIRMED_WHY} It may have landed, so read it again before sending it again"
)
DEPLOY_REPO_CHANGED_MESSAGE = (
    "The deploy repo changed while this was being saved, so it wasn't saved. Send the request again"
)
FILE_UNREADABLE_MESSAGE = (
    "A stored file this request needs can't be read. The engine log names it, and the "
    "request can be sent again once it is fixed"
)
REVIEW_NOT_OPENED_MESSAGE = (
    "The change is on a review branch, but its pull request couldn't be opened. "
    "Read it again before sending it again"
)
LISTENERS_NOT_STORED_MESSAGE = (
    "The credentials are unchanged, and any token this request would revoke stays live."
)
LISTENERS_UNCONFIRMED_MESSAGE = (
    "The git server didn't confirm that the listeners now need a token, so send the request again"
)
LISTENERS_UNREADABLE_MESSAGE = (
    "The closed-listener list cannot be read, so fix governance/settings/ingest_listeners.yaml"
)
LIST_WRITE_REFUSED_MESSAGE = (
    "The deploy repo refused the write of governance/settings/ingest_listeners.yaml"
)
DEPLOY_REPO_FAILED_MESSAGE = (
    "The request to the deploy repo failed and a retry will not fix it, so check the engine log"
)


RECORD_NOT_CHANGED_MESSAGE = (
    "The record was not changed, and a token it still holds goes back on the receiver at the "
    "next sync, so send the request again"
)


def listener_list_failure(exc: BaseException | None) -> tuple[str, int | None]:
    """What a caller can do about the closed-listener list failing with *exc*.

    Returns:
        The sentence to tell them, and the ``Retry-After`` seconds where trying again helps.
    """
    from dfe_engine.gitcrud.engine import ConcurrencyConflictError
    from dfe_engine.gitops.repo import (
        GitopsRefusedError,
        GitopsRemoteError,
        GitopsUnavailableError,
    )
    from dfe_engine.orgs.token_listeners import (
        ListNotReadError,
        ListWriteRefusedError,
        UnreadableListenersError,
    )

    if isinstance(exc, ListNotReadError):
        return "The closed-listener list could not be read, so send the request again", 1
    if isinstance(exc, UnreadableListenersError | YAMLError):
        return LISTENERS_UNREADABLE_MESSAGE, None
    if isinstance(exc, ListWriteRefusedError):
        exc = exc.__cause__
    if isinstance(exc, GitopsRefusedError):
        return LIST_WRITE_REFUSED_MESSAGE, None
    if isinstance(exc, GitopsRemoteError):
        # Closing a listener twice changes nothing, so this one is safe to send again.
        if exc.unconfirmed:
            return LISTENERS_UNCONFIRMED_MESSAGE, getattr(exc, "retry_after_seconds", 1)
        if not exc.transient:
            return DEPLOY_REPO_FAILED_MESSAGE, None
        if isinstance(exc, GitopsUnavailableError) and exc.unrecovered:
            seconds = exc.retry_after_seconds
            return GITOPS_UNRECOVERED_MESSAGE.format(seconds=seconds), seconds
        return (
            "The deploy repo is unreachable, so send the request again once it is back",
            getattr(exc, "retry_after_seconds", 1),
        )
    if isinstance(exc, ConcurrencyConflictError):
        return "The deploy repo kept changing under the write, so send the request again", 1
    if isinstance(exc, OSError):
        return "The closed-listener list could not be written, and the engine log says why", None
    return (
        "The deploy repo does not hold the closed-listener list yet, so send the request again",
        1,
    )


def listeners_problem(
    exc: BaseException, *, route: str, told: str = "", again: str = ""
) -> ProblemError:
    """503 for the closed-listener list failing, its own text logged and not sent.

    Args:
        exc: The failure. A ``ListenersNotStoredError`` is judged on its cause, a
            ``ListNotReadError`` on itself.
        route: The route's template, for the log line.
        told: What the request did before it stopped, ahead of what to do about it.
        again: Asks for the request to be sent again, and is left out where a retry fails.
    """
    from dfe_engine.orgs.token_listeners import ListenersNotStoredError, ListNotReadError

    wraps = isinstance(exc, ListenersNotStoredError) and not isinstance(exc, ListNotReadError)
    reason, retry_after = listener_list_failure(exc.__cause__ if wraps else exc)
    if retry_after is None:
        again = ""
    message = hide_backend_text(
        " ".join(part for part in (told, again, reason) if part),
        exc,
        event="closed-listener list failed",
        route=route,
    )
    return ProblemError(
        503,
        message,
        code=ErrorCode.SERVICE_UNAVAILABLE,
        headers={} if retry_after is None else {"Retry-After": str(retry_after)},
        service="gitops",
    )


def hide_backend_text(
    message: str,
    exc: BaseException,
    *,
    event: str,
    limit: LineLimit | None = None,
    **fields: Any,
) -> str:
    """Log ``exc``'s text under ``event`` and return ``message`` for the caller in its place.

    A backend's own error text can carry statement fragments, user names and password
    hashes, so it reaches the engine log and never a response.

    Args:
        message: What the caller is told instead.
        exc: The backend failure whose text is logged.
        event: The log line's message.
        limit: Writes the line at most once a period, for an event any caller can repeat.
        **fields: Further structured fields for the log line.

    Returns:
        ``message``, unchanged.
    """
    if limit is None:
        logger.warning(event, error=str(exc), **fields)
    else:
        limit.warning(event, error=str(exc), **fields)
    return message


def backend_failure(
    status_code: int,
    code: str,
    message: str,
    exc: BaseException,
    *,
    event: str,
    headers: dict[str, str] | None = None,
    reference: str = "",
    limit: LineLimit | None = None,
    **fields: Any,
) -> ProblemError:
    """The ProblemError a route raises for a failure whose text is logged instead of sent.

    The answer and the log line carry the same reference, so whoever reads the
    answer can find the reason.

    Args:
        status_code: The HTTP status to answer.
        code: The machine-readable error code.
        message: What the caller is told, before the reference.
        exc: The failure whose text is logged.
        event: The log line's message.
        headers: Response headers, such as a 401's ``WWW-Authenticate``.
        reference: The reference to answer when another line already carries it. Empty
            makes a fresh one.
        limit: Writes the line at most once a period. A caller passing one logs the
            reference on a line of its own, since a held-back line carries none.
        **fields: Further structured fields for the log line.

    Returns:
        The exception to raise, chained from ``exc`` by the caller.
    """
    reference = reference or failure_reference()
    told = hide_backend_text(message, exc, event=event, limit=limit, reference=reference, **fields)
    return ProblemError(status_code, referenced(told, reference), code=code, headers=headers)


def setting_refused(
    request: Request, user: AuthContext, exc: Exception, *, event: str
) -> ProblemError | None:
    """409 ``setting_refused`` where *user* may not be told *exc*'s text, None where they may."""
    from dfe_engine.api.deps import without_relay_reason

    told = without_relay_reason(request, user, exc)
    if told is None:
        return None
    return backend_failure(
        409,
        ErrorCode.SETTING_REFUSED,
        told,
        exc,
        event=event,
        route=route_template(request.scope),
    )


def credentials_busy(exc: CredentialLockError) -> ProblemError | None:
    """503 ``credentials_busy`` for a wait that ran out, None where the lock file itself failed."""
    if exc.__cause__ is not None:
        return None
    return backend_failure(
        503,
        ErrorCode.CREDENTIALS_BUSY,
        CREDENTIALS_BUSY_MESSAGE.format(guards=exc.guards),
        exc,
        event=f"{exc.guards} busy",
        headers={"Retry-After": "1"},
    )


def engine_message(exc: BaseException, fallback: str, *, event: str, **fields: Any) -> str:
    """``exc``'s own message when the engine wrote it, else ``fallback`` with its text logged.

    The error types this serves are raised ``from`` a backend exception whenever they
    carry that backend's text, and with no cause when the engine composed the message.

    Args:
        exc: The error a route is about to report.
        fallback: What the caller is told when ``exc`` carries a backend's text.
        event: The log line's message.
        **fields: Further structured fields for the log line.

    Returns:
        The message that is safe to send.
    """
    if exc.__cause__ is None:
        return str(exc)
    return hide_backend_text(fallback, exc, event=event, **fields)


def no_schema_error(source: str, version_id: str) -> ProblemError:
    """Build the 404 for a source version that names no schema, saying how to give it one."""
    return ProblemError(
        404,
        f"Source {source!r} version {version_id!r} has no schema configured. "
        "Set schema.meta_schema, schema.derived_schema or schema.additional_fields "
        "on the source, importing a meta schema with POST /api/v1/schemas/import "
        "first if none fits",
        code="no_schema",
    )


def raise_exchange_http(exc: Exception) -> NoReturn:
    """Map an import/export failure to its HTTP answer.

    A conflict is 409, matching the core-resource guard's answer elsewhere. A
    reference this deployment cannot resolve is its own code, because the fix is
    to move dfe-schemas rather than to edit the document.
    """
    from dfe_engine.exchange.schemas import ExchangeConflictError, ExchangeUnresolvedError

    if isinstance(exc, ExchangeConflictError):
        raise ProblemError(409, str(exc), code=ErrorCode.CONFLICT) from exc
    if isinstance(exc, ExchangeUnresolvedError):
        raise ProblemError(422, str(exc), code=ErrorCode.UNRESOLVED_REFERENCE) from exc
    raise ProblemError(422, str(exc), code=ErrorCode.VALIDATION_ERROR) from exc


# -- Exception handlers ---------------------------------------


def _answer(
    status: int, code: str, detail: str, headers: dict[str, str] | None = None, **extensions: Any
) -> JSONResponse:
    error = ProblemError(status, detail, code=code, headers=headers, **extensions)
    return problem_response(error.problem, error.headers)


def _distinct_errors(errors: Sequence[Any]) -> list[Any]:
    """*errors* once each, since a route whose dependencies also declare its body reports each body error once per declaration."""
    seen = set()
    kept = []
    for error in errors:
        key = (tuple(error.get("loc", ())), error.get("type"), error.get("msg"))
        if key not in seen:
            seen.add(key)
            kept.append(error)
    return kept


def install_exception_handlers(app: FastAPI) -> None:
    """Answer the engine's domain exceptions as problems. Call it after :func:`scalo.api.install`."""
    from scalo.resilience import ServiceUnavailable
    from scalo.secrets import SecretsError

    from dfe_engine.api.password_floor import count_floor_refusal, is_floor_refusal
    from dfe_engine.api.task_manager import TaskCapacityError
    from dfe_engine.api.v1.scim import SCIM_ROOT, scim_error
    from dfe_engine.appmgmt.appconfig import OverlayConflictError
    from dfe_engine.appmgmt.contract import RefusedConfigError
    from dfe_engine.auth.api_keys import UnreadableKeyFileError
    from dfe_engine.auth.auth_settings import AuthSettingsError
    from dfe_engine.auth.models import AuthenticationError, AuthorizationError
    from dfe_engine.auth.protected_accounts import ProtectedAccountError
    from dfe_engine.delete_marks import SavedObjectsLeftError
    from dfe_engine.fieldmap.registry import FieldMapFileError
    from dfe_engine.gitcrud.engine import (
        ConcurrencyConflictError,
        DeployRepoBusyError,
        ResourceNotFoundError,
        UnreadableResourceError,
    )
    from dfe_engine.gitcrud.forge import ForgeError
    from dfe_engine.gitcrud.retention import RetentionUnreadable
    from dfe_engine.gitops.repo import (
        GitopsRefusedError,
        GitopsRemoteError,
        GitopsUnavailableError,
    )
    from dfe_engine.governance import UnloadableActionError
    from dfe_engine.names import InvalidNameError
    from dfe_engine.orgs.ingest_credentials import RecordNotChangedError
    from dfe_engine.orgs.registry import UnreadableOrgError
    from dfe_engine.orgs.token_listeners import (
        ListenersNotStoredError,
        ListWriteRefusedError,
    )
    from dfe_engine.secrets import SecretNameHeldError
    from dfe_engine.yaml_utils import YamlValueError, YamlWriteError

    def is_scim(request: Request) -> bool:
        return request.url.path.startswith(SCIM_ROOT)

    problem_validation = app.exception_handlers[RequestValidationError]

    @app.exception_handler(RequestValidationError)
    async def validation(request: Request, exc: RequestValidationError):
        distinct = _distinct_errors(exc.errors())
        if len(distinct) != len(exc.errors()):
            exc = RequestValidationError(distinct, body=exc.body)
        if is_floor_refusal(exc.errors()):
            count_floor_refusal(request)
        return await problem_validation(request, exc)  # ty: ignore[invalid-await]  # scalo registers an async handler

    @app.exception_handler(AuthenticationError)
    async def unauthenticated(_request: Request, exc: AuthenticationError):
        return _answer(401, ErrorCode.UNAUTHORIZED, str(exc))

    @app.exception_handler(AuthorizationError)
    async def forbidden(request: Request, exc: AuthorizationError):
        if is_scim(request):
            return scim_error(403, str(exc))
        return _answer(403, ErrorCode.FORBIDDEN, str(exc))

    # Starlette matches the most derived handler, so this wins over AuthorizationError.
    @app.exception_handler(ProtectedAccountError)
    async def protected_account(request: Request, exc: ProtectedAccountError):
        if is_scim(request):
            # mutability is the nearest RFC 7644 scimType: the attribute is not
            # mutable on this resource, whatever it is on any other.
            return scim_error(403, str(exc), "mutability")
        return _answer(403, ErrorCode.PROTECTED_ACCOUNT, str(exc))

    @app.exception_handler(TaskCapacityError)
    async def task_capacity(_request: Request, exc: TaskCapacityError):
        return _answer(429, ErrorCode.TOO_MANY_TASKS, str(exc))

    # A conditional write lost to other writers on every attempt, so nothing was written.
    @app.exception_handler(DeployRepoBusyError)
    async def deploy_repo_busy(_request: Request, exc: DeployRepoBusyError):
        return _answer(503, ErrorCode.DEPLOY_REPO_BUSY, str(exc), {"Retry-After": "1"})

    @app.exception_handler(ConcurrencyConflictError)
    async def deploy_repo_changed(request: Request, _exc: ConcurrencyConflictError):
        if is_scim(request):
            return scim_error(409, DEPLOY_REPO_CHANGED_MESSAGE)
        return _answer(409, ErrorCode.CONFLICT, DEPLOY_REPO_CHANGED_MESSAGE)

    @app.exception_handler(FieldMapFileError)
    async def field_map_file(request: Request, exc: FieldMapFileError):
        return _answer(422, ErrorCode.VALIDATION_ERROR, str(exc))

    @app.exception_handler(SourceUnreadableError)
    async def source_unreadable(request: Request, exc: SourceUnreadableError):
        return _answer(409, ErrorCode.CONFLICT, str(exc))

    @app.exception_handler(UnloadableActionError)
    async def action_unloadable(_request: Request, exc: UnloadableActionError):
        return _answer(409, ErrorCode.FILE_UNREADABLE, str(exc))

    # ``waking`` is true while a ClickHouse Cloud auto-wake is in flight, so the
    # console can say "warming up" and back off rather than report an outage.
    @app.exception_handler(ServiceUnavailable)
    async def service_unavailable(request: Request, exc: ServiceUnavailable):
        waking = bool(getattr(exc, "waking", False))
        message = "Backing service is warming up, retry shortly"
        if not waking:
            # scalo's message ends with the backend's last error, verbatim.
            message = hide_backend_text(
                SERVICE_UNAVAILABLE_MESSAGE,
                exc,
                event="backing service unavailable",
                route=route_template(request.scope),
            )
        return _answer(503, ErrorCode.SERVICE_UNAVAILABLE, message, waking=waking)

    # A protected branch or a missing permission, which sending the request again won't fix.
    @app.exception_handler(GitopsRefusedError)
    async def gitops_refused(request: Request, exc: GitopsRefusedError):
        message = hide_backend_text(
            "The deploy repo refused the engine's push. Check that the engine's git "
            "identity can push to it. The engine log says why.",
            exc,
            event="deploy repo refused a push",
            route=route_template(request.scope),
        )
        return _answer(503, ErrorCode.SERVICE_UNAVAILABLE, message, service="gitops")

    def push_unconfirmed(request: Request, exc: GitopsRemoteError) -> JSONResponse:
        """503 with no ``Retry-After``, because a client would resend without reading first."""
        message = hide_backend_text(
            CHANGE_UNCONFIRMED_MESSAGE,
            exc,
            event="deploy repo push not confirmed",
            route=route_template(request.scope),
        )
        return _answer(503, ErrorCode.CHANGE_UNCONFIRMED, message, service="gitops")

    # Only a review write raises this, and its branch is pushed by then.
    @app.exception_handler(ForgeError)
    async def review_not_opened(request: Request, exc: ForgeError):
        message = hide_backend_text(
            REVIEW_NOT_OPENED_MESSAGE,
            exc,
            event="pull request not opened",
            route=route_template(request.scope),
        )
        if is_scim(request):
            return scim_error(503, message)
        return _answer(503, ErrorCode.CHANGE_UNCONFIRMED, message, service="gitops")

    # Any other failure to use the remote: rejected credentials, a missing repo, a diverged clone.
    @app.exception_handler(GitopsRemoteError)
    async def gitops_remote_failed(request: Request, exc: GitopsRemoteError):
        if exc.unconfirmed:
            return push_unconfirmed(request, exc)
        message = hide_backend_text(
            "The engine can't use the deploy repo. The engine log says why.",
            exc,
            event="deploy repo operation failed",
            route=route_template(request.scope),
        )
        return _answer(503, ErrorCode.SERVICE_UNAVAILABLE, message, service="gitops")

    # Starlette matches the most derived handler, so this wins over ServiceUnavailable.
    @app.exception_handler(GitopsUnavailableError)
    async def gitops_unavailable(request: Request, exc: GitopsUnavailableError):
        if exc.unconfirmed:
            return push_unconfirmed(request, exc)
        told = GITOPS_HELD_MESSAGE if exc.cloned else GITOPS_UNAVAILABLE_MESSAGE
        if exc.unrecovered:
            told = GITOPS_UNRECOVERED_MESSAGE
        message = hide_backend_text(
            told.format(seconds=exc.retry_after_seconds),
            exc,
            event="deploy repo unavailable",
            route=route_template(request.scope),
        )
        headers = {"Retry-After": str(exc.retry_after_seconds)}
        return _answer(
            503,
            ErrorCode.SERVICE_UNAVAILABLE,
            message,
            headers,
            service="gitops",
            remote=exc.remote,
        )

    @app.exception_handler(RecordNotChangedError)
    async def record_not_changed(request: Request, exc: RecordNotChangedError):
        error = backend_failure(
            503,
            ErrorCode.SERVICE_UNAVAILABLE,
            RECORD_NOT_CHANGED_MESSAGE,
            exc.__cause__ or exc,
            event="record not changed",
            route=route_template(request.scope),
        )
        return problem_response(error.problem, error.headers)

    @app.exception_handler(UnreadableKeyFileError)
    async def unreadable_key_file(request: Request, exc: UnreadableKeyFileError):
        error = backend_failure(
            503,
            ErrorCode.SERVICE_UNAVAILABLE,
            f"{exc}. Fix the file, then send the request again.",
            exc,
            event="API key file not loadable",
            route=route_template(request.scope),
        )
        return problem_response(error.problem, error.headers)

    # A name a deleted org or group still holds, because ClickHouse would not clear it.
    @app.exception_handler(SavedObjectsLeftError)
    async def saved_objects_left(request: Request, exc: SavedObjectsLeftError):
        error = backend_failure(
            503,
            ErrorCode.SERVICE_UNAVAILABLE,
            f"{exc} so nothing may take its name or ids yet. {exc.advice}",
            exc.__cause__ or exc,
            event="saved objects of a delete not cleared",
            route=route_template(request.scope),
        )
        if is_scim(request):
            response = scim_error(503, str(error.problem.detail))
            response.headers.update(error.headers or {})
            return response
        return problem_response(error.problem, error.headers)

    @app.exception_handler(UnreadableOrgError)
    async def unreadable_org_file(request: Request, exc: UnreadableOrgError):
        error = backend_failure(
            503,
            ErrorCode.SERVICE_UNAVAILABLE,
            f"{exc}. Fix the file, then send the request again.",
            exc,
            event="org file not loadable",
            route=route_template(request.scope),
        )
        return problem_response(error.problem, error.headers)

    # A write that would take a credential off a listener the list does not hold.
    @app.exception_handler(ListenersNotStoredError)
    async def listeners_not_stored(request: Request, exc: ListenersNotStoredError):
        error = listeners_problem(
            exc, route=route_template(request.scope), told=LISTENERS_NOT_STORED_MESSAGE
        )
        return problem_response(error.problem, error.headers)

    @app.exception_handler(ListWriteRefusedError)
    async def list_write_refused(request: Request, exc: ListWriteRefusedError):
        error = listeners_problem(exc, route=route_template(request.scope))
        return problem_response(error.problem, error.headers)

    # A provider's text can name paths, mounts and policies, so it reaches the log only.
    @app.exception_handler(SecretsError)
    async def secrets_unavailable(request: Request, exc: SecretsError):
        error = backend_failure(
            503,
            ErrorCode.SECRETS_UNAVAILABLE,
            SECRETS_UNAVAILABLE_MESSAGE,
            exc,
            event="secrets backend refused",
            route=route_template(request.scope),
        )
        return problem_response(error.problem, error.headers)

    @app.exception_handler(CredentialLockError)
    async def credential_lock_kept(request: Request, exc: CredentialLockError):
        error = credentials_busy(exc)
        if error is None:
            return await secrets_unavailable(request, exc)
        return problem_response(error.problem, error.headers)

    # Starlette matches the most derived handler, so this wins over SecretsError.
    @app.exception_handler(SecretNameHeldError)
    async def secret_name_held(_request: Request, exc: SecretNameHeldError):
        return _answer(409, ErrorCode.CONFLICT, exc.message)

    @app.exception_handler(InvalidNameError)
    async def invalid_name(_request: Request, exc: InvalidNameError):
        return _answer(400, ErrorCode.INVALID_NAME, str(exc))

    # Any write path that reaches the deploy repo with a value or key the app refuses, named by path.
    @app.exception_handler(RefusedConfigError)
    async def refused_config(_request: Request, exc: RefusedConfigError):
        return _answer(400, exc.code, str(exc), paths=exc.paths)

    @app.exception_handler(AuthSettingsError)
    async def auth_settings_unusable(_request: Request, exc: AuthSettingsError):
        return _answer(503, ErrorCode.SERVICE_UNAVAILABLE, str(exc))

    # Any write path to a source, whoever the caller.
    @app.exception_handler(SourceBoundError)
    async def source_bound(request: Request, exc: SourceBoundError):
        from dfe_engine.api.deps import get_current_user, source_bound_detail

        user = await get_current_user(request)
        error = setting_refused(request, user, exc, event="source write refused")
        if error is None:
            return _answer(409, "source_bound", source_bound_detail(request, user, exc))
        return problem_response(error.problem, error.headers)

    # Any write path to an overlay this deployment cannot run, or cannot run safely.
    @app.exception_handler(OverlayConflictError)
    async def overlay_conflict(request: Request, exc: OverlayConflictError):
        from dfe_engine.api.deps import get_current_user

        user = await get_current_user(request)
        error = setting_refused(request, user, exc, event="overlay write refused")
        if error is None:
            return _answer(409, exc.code, str(exc))
        return problem_response(error.problem, error.headers)

    @app.exception_handler(ResourceNotFoundError)
    async def resource_not_found(_request: Request, _exc: ResourceNotFoundError):
        return _answer(404, ErrorCode.NOT_FOUND, "The resource does not exist")

    # A request body nested past the interpreter's stack, met by whichever walk reaches it first.
    @app.exception_handler(RecursionError)
    async def nested_too_deep(request: Request, _exc: RecursionError):
        message = "The request is nested too deeply"
        if is_scim(request):
            return scim_error(422, message)
        return _answer(422, ErrorCode.VALIDATION_ERROR, message)

    # Its own handler, so neither the log nor the server's traceback can quote the file.
    @app.exception_handler(AccountFileError)
    @app.exception_handler(RetentionUnreadable)
    @app.exception_handler(UnreadableResourceError)
    @app.exception_handler(YAMLError)
    @app.exception_handler(YamlValueError)
    async def file_unreadable(request: Request, exc: Exception):
        # A write the engine refused, which no stored file explains.
        if isinstance(exc, YamlWriteError):
            return await unhandled(request, exc)
        # A parse error's own text can quote the file, so its name and line stand for it.
        mark = getattr(exc, "problem_mark", None)
        logger.error(
            "stored file not readable",
            method=request.method,
            route=route_template(request.scope),
            error=f"{mark.name} line {mark.line + 1}" if mark else str(exc),
        )
        if is_scim(request):
            # 503, because an identity provider reads a 409 as a duplicate user.
            return scim_error(503, FILE_UNREADABLE_MESSAGE)
        return _answer(409, ErrorCode.FILE_UNREADABLE, FILE_UNREADABLE_MESSAGE)

    # Registered here, not by scalo, so a SCIM client gets the RFC 7644 envelope.
    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):
        # The route template, since a path can carry a login or other identifier.
        logger.opt(exception=exc).error(
            "Unhandled exception", method=request.method, route=route_template(request.scope)
        )
        message = "An unexpected error occurred"
        if is_scim(request):
            return scim_error(500, message)
        return _answer(500, ErrorCode.INTERNAL_ERROR, message)


# -- OpenAPI declarations -------------------------------------

_UNAUTHORIZED_DESCRIPTION = (
    "No valid session: the credentials are missing, invalid or expired, or the "
    "account behind them is disabled or blocked"
)
_FORBIDDEN_DESCRIPTION = (
    "Refused: the session lacks the action this route checks, or its account must "
    "replace an issued password first. A SCIM route answers a refused action in the "
    "RFC 7644 error envelope"
)


def declare_auth_errors(openapi: dict[str, Any], routes: Sequence[BaseRoute]) -> None:
    """Declare 401 and 403 on every operation a session guards.

    Those are the routes whose dependency tree reaches
    :func:`~dfe_engine.api.deps.get_current_user`, through ``CurrentUser`` or
    ``require_action`` (:func:`~dfe_engine.api.deps.guarded_operations`). A
    public route carries neither. :func:`scalo.api.install` types both as problems.

    Args:
        openapi: The generated OpenAPI document, updated in place.
        routes: The application's routes, included routers unexpanded.
    """
    from dfe_engine.api.deps import guarded_operations

    for _path, operation in guarded_operations(openapi, routes):
        responses = operation.setdefault("responses", {})
        responses.setdefault("401", {"description": _UNAUTHORIZED_DESCRIPTION})
        responses.setdefault("403", {"description": _FORBIDDEN_DESCRIPTION})
        operation["responses"] = dict(sorted(responses.items()))
