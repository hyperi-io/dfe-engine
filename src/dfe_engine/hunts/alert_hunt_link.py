"""Link API-managed alert destinations to hunt YAML ``alerts.destinations``."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from scalo.logger import logger
from scalo.secrets import SecretsError

from dfe_engine.hunts.hunt_config_registry import (
    HuntConfigNotFoundError,
    HuntConfigRegistry,
    alert_destination_names_from_config,
)
from dfe_engine.yaml_utils import STORED_YAML_ERRORS

if TYPE_CHECKING:
    from dfe_engine.gitcrud.routing import WriteOutcome
    from dfe_engine.hunts.alert import AlertDestinationRegistry


def add_destination_to_hunt(
    registry: HuntConfigRegistry,
    hunt_name: str,
    destination_name: str,
    *,
    created_by: str,
    held: tuple[str, dict[str, Any]] | None = None,
) -> WriteOutcome | None:
    """Append ``destination_name`` to the hunt's ``alerts.destinations`` list (idempotent).

    *held* is the hunt's text and config where the caller has read it, so the save is of
    the hunt it checked. Returns the hunt write's git routing outcome: in production+team
    the link sits on a review branch, so the hunt does not alert that destination until it
    merges.

    Raises:
        EditedMeanwhileError: The hunt changed since it was read.
    """
    text, config = held or _read_hunt(registry, hunt_name)
    alerts = config.get("alerts")
    alerts = dict(alerts) if isinstance(alerts, dict) else {}
    destinations = alert_destination_names_from_config(config)
    if destination_name not in destinations:
        destinations.append(destination_name)
    config["alerts"] = alerts | {"destinations": destinations}
    return registry.save(hunt_name, config, created_by=created_by, expected=text)


def remove_destination_from_hunt(
    registry: HuntConfigRegistry,
    hunt_name: str,
    destination_name: str,
    *,
    created_by: str,
    held: tuple[str, dict[str, Any]],
) -> WriteOutcome | None:
    """Take ``destination_name`` out of the hunt's ``alerts.destinations`` list.

    *held* is the hunt's text and config as the caller read them. Returns the hunt write's
    git routing outcome: in production+team the change sits on a review branch, so the
    hunt keeps alerting that destination until it merges.

    Raises:
        EditedMeanwhileError: The hunt changed since it was read.
    """
    text, config = held
    named = alert_destination_names_from_config(config)
    if destination_name not in named:
        return None
    config["alerts"]["destinations"] = [name for name in named if name != destination_name]
    return registry.save(hunt_name, config, created_by=created_by, expected=text)


def _read_hunt(registry: HuntConfigRegistry, hunt_name: str) -> tuple[str, dict[str, Any]]:
    text, config = registry.read(hunt_name)
    if config is None:
        raise HuntConfigNotFoundError(f"Hunt not found: '{hunt_name}'")
    return text, config


def disown_destination(registry: AlertDestinationRegistry, hunt_name: str, name: str) -> None:
    """Stop *hunt_name* owning destination *name*, so deleting that hunt leaves it.

    A failure is logged and never fails the unlink, which has been written by then.
    """
    try:
        destination = registry.get(name)
        if destination.hunt_name == hunt_name:
            registry.add(destination.model_copy(update={"hunt_name": None}))
    except KeyError:
        return
    except (SecretsError, OSError, *STORED_YAML_ERRORS) as exc:
        logger.warning(
            "alert destination still owned by the hunt it left",
            hunt=hunt_name,
            destination=name,
            error=type(exc).__name__,
        )


def require_hunt(registry: HuntConfigRegistry, hunt_name: str) -> None:
    """Raise ``HuntConfigNotFoundError`` if the hunt file stem does not exist."""
    registry.get(hunt_name)


def delete_destinations_owned_by_hunt(
    registry: AlertDestinationRegistry,
    hunt_registry: HuntConfigRegistry,
    hunt_name: str,
    *,
    named: list[str],
    held: bool,
) -> list[str]:
    """Delete the destinations a deleted hunt owned and no other hunt names.

    A shared one loses its owner. While the delete is held for review the hunt
    still alerts, so none is removed. A failure never fails the delete.

    Args:
        registry: The alert destinations.
        hunt_registry: The hunts, read for another that names a destination.
        hunt_name: The deleted hunt.
        named: The destinations the hunt file names, reported if none can be listed.
        held: The delete waits on a review branch.

    Returns:
        The names left for the operator to remove.
    """
    failures = (SecretsError, OSError, *STORED_YAML_ERRORS)
    left: list[str] = []
    failed: list[str] = []
    errors: set[str] = set()
    try:
        owned = [dest for dest in registry.list() if dest.hunt_name == hunt_name]
    except failures as exc:
        owned, failed, errors = [], list(named), {type(exc).__name__}
    for dest in owned:
        try:
            users = hunt_registry.hunt_names_referencing_destination(dest.name)
            if any(user != hunt_name for user in users):
                registry.add(dest.model_copy(update={"hunt_name": None}))
            elif held:
                left.append(dest.name)
            else:
                registry.remove(dest.name)
        except failures as exc:
            failed.append(dest.name)
            errors.add(type(exc).__name__)
    if errors:
        logger.warning(
            "alert destinations left behind by a hunt delete",
            hunt=hunt_name,
            destinations=failed,
            errors=sorted(errors),
        )
    return left + failed
