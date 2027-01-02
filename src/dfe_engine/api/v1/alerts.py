"""Alerts router -- alert destination CRUD.

Alert destinations are Apprise notification URLs kept by the
``AlertDestinationRegistry``: the URL and enabled flag in the secrets backend,
the description and owning hunt in the engine's destinations directory. The
hunt runner reads the same secrets backend by name, so a destination created
here is resolvable by a hunt straight away.

An Apprise URL carries its own credential -- a Slack token, an SMTP password, a
webhook secret -- and it is whole: the token sits wherever that service's scheme
puts it, so no part of the URL can be shown safely. ``alert:read`` reaches a
viewer role, so a stored URL is masked on every read and the scheme is reported
separately for what a reader actually needs. A PUT that hands the placeholder
back keeps the stored URL, as every other credential write does.

GET    /api/v1/alerts/destinations            -> Paginated list
POST   /api/v1/alerts/destinations            -> Create destination
GET    /api/v1/alerts/destinations/{name}     -> Get destination
PUT    /api/v1/alerts/destinations/{name}     -> Update destination
DELETE /api/v1/alerts/destinations/{name}     -> Delete destination
"""

from functools import partial
from typing import TYPE_CHECKING, Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, Field
from scalo.api import (
    ListQuery,
    Page,
    ProblemError,
    filter_by_search,
    list_query,
    paginate,
    scalo_extra,
    sort_by_order,
)
from scalo.logger import logger
from scalo.secrets import SecretsError

from dfe_engine.api.deps import (
    AlertDestRegistry,
    CurrentUser,
    held_orgs,
    reads_every_org,
    require_action,
    require_platform_action,
)
from dfe_engine.api.review import (
    ReviewFields,
    apply_review_headers,
    open_review_url,
    review_audit_detail,
)
from dfe_engine.api.write_turn import WRITE_TURN
from dfe_engine.appmgmt import contract
from dfe_engine.auth.audit import audit_permission_denied, audit_resource_change
from dfe_engine.auth.rbac_scopes import scopes_dict
from dfe_engine.gitops.repo import GitopsRemoteError
from dfe_engine.hunts.alert import DESTINATION_NAME_RULE, is_destination_name
from dfe_engine.hunts.alert import AlertDestination as RegistryAlertDestination
from dfe_engine.hunts.alert_hunt_link import (
    add_destination_to_hunt,
    require_hunt,
)
from dfe_engine.hunts.customers import hunt_customers
from dfe_engine.hunts.deploy_repo import EditedMeanwhileError
from dfe_engine.hunts.hunt_config_registry import HuntConfigNotFoundError
from dfe_engine.outbound_url import confine_apprise_url
from dfe_engine.yaml_utils import STORED_YAML_ERRORS

if TYPE_CHECKING:
    from dfe_engine.gitcrud.routing import WriteOutcome

# Writes take the engine's write turn: each one syncs the whole mirror Secret, and a
# hunt write or delete changes destinations too, so two in flight could land an older view.
router = APIRouter(prefix="/alerts", tags=["Alerts"], dependencies=[WRITE_TURN])


def _get_hunt_config_registry_optional() -> Any | None:
    from dfe_engine.api.deps import _registries

    return _registries.get("hunt_configs")


OptionalHuntConfigReg = Annotated[Any | None, Depends(_get_hunt_config_registry_optional)]


# -- Models ----------------------------------------------------


class AlertDestination(BaseModel):
    """An alert destination, with its URL masked on every read."""

    name: str = Field(description="Unique destination identifier (used as filename)")
    url: str = Field(
        description=(
            "Apprise notification URL (slack://, mailto://, etc.). Masked on every read; "
            "write the mask back to keep the stored URL"
        )
    )
    description: str = Field(default="", description="Human-readable description")
    enabled: bool = Field(default=True)
    url_scheme: str = Field(
        default="", description="URL scheme (slack, mailto, etc.); read-only, set from the URL"
    )
    hunt_name: str | None = Field(
        default=None,
        description="Hunt file stem when this destination is owned by a hunt (set via API)",
    )


class AlertDestinationSummary(ReviewFields):
    """An alert destination in a listing, without its URL."""

    name: str
    description: str = ""
    enabled: bool = True
    url_scheme: str = Field(default="", description="URL scheme (slack, mailto, etc.)")
    hunts: list[str] = Field(default_factory=list, description="The hunts that notify it")
    pending_change: Literal["add", "remove"] | None = Field(
        default=None,
        description=(
            "With `hunt` set, what a waiting review would do to this hunt's use of the "
            "destination. One deleted since is listed by its name alone"
        ),
    )


# -- Endpoints ------------------------------------------------


_SEARCH_FIELDS = ("name", "description")


DestinationsList = Annotated[
    ListQuery,
    Depends(list_query(order_by=("name", "enabled"), tiebreak="name", search=_SEARCH_FIELDS)),
]


@router.get(
    "/destinations",
    response_model=Page[AlertDestinationSummary],
    dependencies=[Depends(require_platform_action(scopes_dict["alert_read"]))],
)
def list_destinations(
    user: CurrentUser,
    registry: AlertDestRegistry,
    hunt_registry: OptionalHuntConfigReg,
    query: DestinationsList,
    request: Request,
    hunt: str | None = Query(
        None,
        description="Hunt file name (YAML stem); only destinations referenced in that hunt's alerts",
    ),
):
    """List alert destinations.

    With ``hunt``, those it notifies and those a waiting review would add to it, each
    waiting one marked by ``pending_change`` with its review branch and pull request.
    """
    raw = [
        {
            "name": dest.name,
            "url_scheme": _url_scheme(dest.url),
            "description": dest.description,
            "enabled": dest.enabled,
            "hunt_name": dest.hunt_name,
        }
        for dest in sorted(registry.list(), key=lambda dest: dest.name)
    ]

    waiting: dict[str, tuple[Literal["add", "remove"], str]] = {}
    if hunt is not None:
        if hunt_registry is None:
            raise ProblemError(
                503,
                "Hunt config registry not initialized -- set DFE_ENGINE_HUNTS_DIR (hunts.hunt_dir)",
                code="not_configured",
            )
        try:
            allowed = set(hunt_registry.alert_destination_names_for_hunt(hunt))
        except HuntConfigNotFoundError:
            raise ProblemError(404, f"Hunt '{hunt}' not found", code="not_found") from None
        waiting = _waiting_links(hunt_registry, hunt, allowed)
        raw = [item for item in raw if item.get("name") in allowed | waiting.keys()]
        held = {item["name"] for item in raw}
        # A destination deleted since still waits to leave the hunt.
        raw += [
            {"name": name, "enabled": False}
            for name, (change, _branch) in waiting.items()
            if change == "remove" and name not in held
        ]

    raw = filter_by_search(raw, query)
    raw = sort_by_order(raw, query.order_by)

    summaries = [
        AlertDestinationSummary(
            name=item.get("name", ""),
            description=item.get("description", ""),
            enabled=item.get("enabled", True),
            url_scheme=item.get("url_scheme", ""),
        )
        for item in raw
    ]
    page = paginate(summaries, query, bound={"hunt": hunt})
    users = hunt_registry.destination_users() if hunt_registry is not None else {}
    urls: dict[str, str | None] = {}
    for summary in page.items:
        summary.hunts = users.get(summary.name, [])
        if summary.name not in waiting:
            continue
        summary.pending_change, branch = waiting[summary.name]
        summary.review_required, summary.review_branch = True, branch
        if branch not in urls:
            urls[branch] = open_review_url(request, branch)
        summary.pr_url = urls[branch]
    return page


# Declared, since the path alone names the same action as GET /destinations.
@router.post(
    "/destinations",
    response_model=AlertDestination,
    status_code=201,
    dependencies=[Depends(require_action(scopes_dict["alert_write"]))],
    openapi_extra=scalo_extra(verb="create-destination"),
)
def create_destination(
    body: AlertDestination,
    user: CurrentUser,
    registry: AlertDestRegistry,
    hunt_registry: OptionalHuntConfigReg,
    request: Request,
    response: Response,
):
    """Create an alert destination.

    Linking it to a hunt writes the hunt YAML, so in production+team that link is
    routed to a review branch and ``X-DFE-Review-Required`` says so. A URL whose scheme
    Apprise has no service for is 422 ``unsupported_url_scheme``, and one naming a
    loopback, link-local or cloud metadata host is 422 ``host_blocked``. A caller held
    to some orgs is 403 ``org_not_granted`` where a hunt using it reads another.
    """
    if not is_destination_name(body.name):
        raise ProblemError(
            422,
            f"Alert destination name {body.name!r} must be {DESTINATION_NAME_RULE}",
            code="validation_error",
        )
    if body.name in registry:
        # A retry of a create the mirror refused lands here, so it still repairs the mirror.
        registry.sync_mirror()
        raise ProblemError(409, f"Alert destination '{body.name}' already exists", code="conflict")
    # Nothing is stored yet, so the mask has nothing to restore from and is refused.
    body.url = _typed_url(body.url, "")
    confine_apprise_url(body.url, "url")
    if body.hunt_name is not None:
        _ensure_hunt_for_link(hunt_registry, body.hunt_name)
    refuse_other_orgs_hunts(
        request, user, scopes_dict["alert_write"], hunt_registry, body.name, body.hunt_name
    )
    _write_destination(registry, body, hunt_name=body.hunt_name)
    if body.hunt_name is not None and hunt_registry is not None:
        try:
            apply_review_headers(
                response, _link_to_hunt(hunt_registry, body.hunt_name, body.name, user)
            )
        except Exception as exc:
            # A push that may have landed leaves a hunt naming the destination, so it stays.
            if getattr(exc, "unconfirmed", False):
                audit_resource_change(user.user_id, "alert_destination", body.name, "created")
            else:
                _take_back(registry, body.name)
            raise
    audit_resource_change(user.user_id, "alert_destination", body.name, "created")
    return _destination_from_registry(registry.get(body.name))


@router.get(
    "/destinations/{name}",
    response_model=AlertDestination,
    dependencies=[Depends(require_platform_action(scopes_dict["alert_read"]))],
)
def get_destination(name: str, user: CurrentUser, registry: AlertDestRegistry):
    """Get an alert destination by name."""
    if name not in registry:
        raise ProblemError(404, f"Alert destination '{name}' not found", code="not_found")
    return _destination_from_registry(registry.get(name))


@router.put(
    "/destinations/{name}",
    response_model=AlertDestination,
    dependencies=[Depends(require_action(scopes_dict["alert_write"]))],
)
def update_destination(
    name: str,
    body: AlertDestination,
    user: CurrentUser,
    registry: AlertDestRegistry,
    hunt_registry: OptionalHuntConfigReg,
    request: Request,
    response: Response,
):
    """Update an alert destination.

    Linking it to a hunt writes the hunt YAML, so in production+team that link is
    routed to a review branch and ``X-DFE-Review-Required`` says so. A changed URL is
    checked as a create checks it. A caller held to some orgs is 403 ``org_not_granted``
    where a hunt using it reads another.
    """
    if name not in registry:
        raise ProblemError(404, f"Alert destination '{name}' not found", code="not_found")
    existing = registry.get(name)
    body.name = name
    body.url = _typed_url(body.url, existing.url)
    if body.url != existing.url:
        confine_apprise_url(body.url, "url")
    hunt_to_link = body.hunt_name
    if hunt_to_link is not None:
        _ensure_hunt_for_link(hunt_registry, hunt_to_link)
    refuse_other_orgs_hunts(
        request,
        user,
        scopes_dict["alert_write"],
        hunt_registry,
        name,
        existing.hunt_name,
        hunt_to_link,
    )
    stored_hunt_name = hunt_to_link if hunt_to_link is not None else existing.hunt_name
    _write_destination(registry, body, hunt_name=stored_hunt_name)
    audit_resource_change(user.user_id, "alert_destination", name, "updated")
    if hunt_to_link is not None and hunt_registry is not None:
        apply_review_headers(response, _link_to_hunt(hunt_registry, hunt_to_link, name, user))
    return _destination_from_registry(registry.get(name))


@router.delete(
    "/destinations/{name}",
    status_code=204,
    dependencies=[Depends(require_action(scopes_dict["alert_delete"]))],
)
def delete_destination(
    name: str,
    user: CurrentUser,
    registry: AlertDestRegistry,
    hunt_registry: OptionalHuntConfigReg,
    request: Request,
    response: Response,
):
    """Delete an alert destination, and take it out of every hunt that names it.

    The hunts change in one commit, then the destination goes. In production+team
    that commit waits on a review branch (``X-DFE-Review-Required``) while the
    destination goes at once. A caller held to some orgs is 403 ``org_not_granted``
    where a hunt using it reads another.
    """
    detail = None
    if hunt_registry is not None:
        check = partial(
            refuse_other_orgs_hunts,
            request,
            user,
            scopes_dict["alert_delete"],
            hunt_registry,
            name,
            registry.owner(name),
        )
        unlinked, outcome = hunt_registry.unlink_destination(
            name, created_by=user.user_id, check=check
        )
        if unlinked:
            apply_review_headers(response, outcome)
            detail = {**(review_audit_detail(outcome) or {}), "hunts_unlinked": unlinked}
    try:
        removed = registry.remove(name)
    except SecretsError:
        if detail is not None:
            audit_resource_change(user.user_id, "alert_destination", name, "unlinked", detail)
        raise
    # A retry finds the secret gone where the first delete failed after it.
    if not (removed or detail):
        raise ProblemError(404, f"Alert destination '{name}' not found", code="not_found")
    audit_resource_change(user.user_id, "alert_destination", name, "deleted", detail)


# -- Helpers --------------------------------------------------


def hunt_changed_meanwhile(name: str) -> ProblemError:
    """The 409 for a hunt another writer changed while this request was writing it."""
    return ProblemError(
        409,
        f"Hunt '{name}' changed while this request was writing it: read it again",
        code="conflict",
    )


def _link_to_hunt(
    hunt_registry: Any, hunt_name: str, name: str, user: CurrentUser
) -> WriteOutcome | None:
    try:
        return add_destination_to_hunt(hunt_registry, hunt_name, name, created_by=user.user_id)
    except EditedMeanwhileError as exc:
        raise hunt_changed_meanwhile(hunt_name) from exc


def _take_back(registry: Any, name: str) -> None:
    """Remove the destination a refused create stored, so the same create can be sent again."""
    try:
        registry.remove(name)
    except (SecretsError, OSError) as exc:
        logger.warning(
            "alert destination left behind by a refused create",
            destination=name,
            error=type(exc).__name__,
        )


def refuse_other_orgs_hunts(
    request: Request,
    user: CurrentUser,
    action: str,
    hunt_registry: Any | None,
    name: str,
    *also: str | None,
) -> None:
    """Refuse a write to destination *name* that reaches a hunt of an org *action* doesn't.

    A destination has no org, so changing it changes what every hunt using it does:
    those that name it, and those in *also*, its owner or one it is being linked to.
    A hunt that does not load or names no org counts as another org's, because nothing
    says whose it is, and so does a change to one that waits for review.

    Raises:
        ProblemError: 403 ``org_not_granted``, which names no other org or hunt.
    """
    if (
        hunt_registry is None
        or not request.app.state.settings.auth.enabled
        or reads_every_org(request, user, action)
    ):
        return
    held = {org.name for org in held_orgs(request, user, action)}
    using, unread = hunt_registry.configs_that_may_use(name)
    for hunt_name in filter(None, also):
        try:
            using.append(hunt_registry.get(hunt_name))
        except HuntConfigNotFoundError:
            continue
        except STORED_YAML_ERRORS:
            unread.append(hunt_name)

    def out_of_reach(config: dict[str, Any]) -> bool:
        customers = set(hunt_customers(config))
        return not customers or not customers <= held

    if unread or any(map(out_of_reach, using)):
        reason = (
            f"a hunt using alert destination '{name}' reads an org '{action}' doesn't reach, "
            "or doesn't load"
        )
        audit_permission_denied(user.user_id, action, user.roles, reason)
        raise ProblemError(
            403,
            f"Alert destination '{name}' may be used by a hunt of an org you may not change, "
            "so nothing was changed",
            code="org_not_granted",
        )


def _waiting_links(
    hunt_registry: Any, hunt: str, linked: set[str]
) -> dict[str, tuple[Literal["add", "remove"], str]]:
    """What reviews would still change about the destinations *hunt* notifies, *linked* now.

    None where the review branches can't be read, so the list answers from main alone.
    """
    try:
        changes = hunt_registry.destination_changes_in_review(hunt)
    except GitopsRemoteError as exc:
        logger.warning("alert destination review branches unreadable", error=str(exc))
        return {}
    return {
        name: (change, branch)
        for name, (change, branch) in changes.items()
        if (change == "add") != (name in linked)
    }


def _destination_url_shown(url: str) -> str:
    """A stored destination URL as every read shows it: the whole URL is the credential."""
    return contract.REDACTED if url else ""


def _destination_from_registry(dest: RegistryAlertDestination) -> AlertDestination:
    """The API response model for a stored destination, its URL masked."""
    return AlertDestination(
        name=dest.name,
        url=_destination_url_shown(dest.url),
        description=dest.description,
        enabled=dest.enabled,
        url_scheme=_url_scheme(dest.url),
        hunt_name=dest.hunt_name,
    )


def _typed_url(written: str, stored: str) -> str:
    """The URL to store: the stored one where the mask was written back, else what was written.

    Raises:
        ProblemError: 400 when the mask stands where no URL is stored, so a
            destination is never saved pointing at the placeholder, or masks only
            part of a URL every read shows whole, whether the rest is right or not.
    """
    shown = _destination_url_shown(stored)
    try:
        return contract.restore_masked(
            written, stored or contract.MISSING, path="url", shown=shown or contract.MISSING
        )
    except contract.MaskedValueError as exc:
        raise ProblemError(400, str(exc), code=exc.code) from exc


def _write_destination(
    registry,
    dest: AlertDestination,
    *,
    hunt_name: str | None = None,
) -> None:
    """Persist a destination via the registry (overwrites if the name exists)."""
    registry.add(
        RegistryAlertDestination(
            name=dest.name,
            url=dest.url,
            description=dest.description,
            enabled=dest.enabled,
            hunt_name=hunt_name,
        )
    )


def _ensure_hunt_for_link(hunt_registry: Any | None, hunt_name: str) -> None:
    if hunt_registry is None:
        raise ProblemError(
            503,
            "Hunt config registry not initialized -- set DFE_ENGINE_HUNTS_DIR (hunts.hunt_dir)",
            code="not_configured",
        )
    try:
        require_hunt(hunt_registry, hunt_name)
    except HuntConfigNotFoundError:
        raise ProblemError(404, f"Hunt '{hunt_name}' not found", code="not_found") from None


def _url_scheme(url: str) -> str:
    """Extract scheme from Apprise URL (e.g. 'slack' from 'slack://...')."""
    if "://" in url:
        return url.split("://")[0]
    return ""
