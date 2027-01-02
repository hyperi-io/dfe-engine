"""Hunt config registry -- CRUD for scheduled hunt YAML definitions.

Two interchangeable backends behind one registry surface:

- **deploy repo** (when gitops is on): the deploy repo's ``config/hunts`` is the
  SSoT and every mutation is one gitcrud commit, because that is the directory
  the k8s hunt runner git-syncs. Pass ``deploy_repo=DeployRepoStore(...)``.
- **DirectoryConfigStore**: ``hunts.hunt_dir`` as SSoT -- the shared config volume
  the docker hunt runner reads.

Each hunt is stored as ``{name}.yaml``. The ``display_name`` field inside the YAML is the
label used by the hunt engine at runtime (legacy YAML may use ``name`` instead).
"""

import copy
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from scalo.config import DirectoryConfigStore
from scalo.logger import logger

from dfe_engine.gitcrud.engine import ResourceExistsError, UnreadableResourceError
from dfe_engine.hunts.customers import (
    ORG_LISTS,
    customer_tenant_ids,
    hunt_customers,
    with_org_tenant_ids,
)
from dfe_engine.hunts.deploy_repo import read_stored, refuse_edited, stored_text
from dfe_engine.hunts.rule_names import rule_entries
from dfe_engine.yaml_utils import STORED_YAML_ERRORS, contained_yaml_file, yaml_dump

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence

    from dfe_engine.gitcrud.routing import WriteOutcome
    from dfe_engine.hunts.deploy_repo import DeployRepoStore

_DISPLAY_NAME_WORD = re.compile(r"[a-zA-Z0-9]+")
# What stands between two words of a YAML file.
_YAML_MARKS = re.compile(r"""[\s,:\[\]{}'"]+""")


@dataclass(frozen=True, slots=True)
class HeldTenantIds:
    """Tenant ids a hunt reads for an org, on main or once a review branch merges."""

    hunt: str
    org: str
    tenant_ids: list[str]
    branch: str | None = None


def _held_for_others(
    hunt: str,
    doc: dict[str, Any],
    base: dict[str, Any] | None,
    org: str,
    wanted: set[str],
    branch: str | None,
) -> list[HeldTenantIds]:
    """The ids of ``wanted`` that ``doc`` holds for an org other than ``org``.

    With a ``base``, only the ids ``doc`` adds to it count, because a merge brings a
    branch's changes and leaves the rest as main has them.
    """
    before = customer_tenant_ids(base) if base is not None else {}
    held = []
    for holder, ids in customer_tenant_ids(doc).items():
        if holder == org:
            continue
        added = set(ids) - set(before.get(holder, []))
        if hit := sorted(added & wanted):
            held.append(HeldTenantIds(hunt=hunt, org=holder, tenant_ids=hit, branch=branch))
    return held


def default_display_name(hunt_name: str) -> str:
    """Derive a human-readable label from the hunt file stem."""
    words = _DISPLAY_NAME_WORD.findall(hunt_name.replace("_", " ").replace("-", " "))
    if not words:
        label = hunt_name
    else:
        label = " ".join(words)
    return label[0].upper() + label[1:] if label else hunt_name


def resolve_display_name(config: dict[str, Any], file_stem: str) -> str:
    """Resolve runtime / API display label from YAML (``display_name`` or legacy ``name``)."""
    for key in ("display_name", "name"):
        val = config.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return default_display_name(file_stem)


def strip_identity_fields_from_yaml(config: dict[str, Any]) -> dict[str, Any]:
    """Remove file identity keys that must not be persisted inside hunt YAML."""
    data = dict(config)
    data.pop("hunt_id", None)
    data.pop("name", None)
    return data


def alert_destination_names_from_config(config: dict[str, Any]) -> list[str]:
    """Named alert destinations referenced in hunt YAML ``alerts.destinations``.

    A name YAML reads as another type is its text, and a name in place of the list is
    the only one in it, as the runner delivers to them.

    Raises:
        ValueError: The file is not a mapping, so what it names is unknown.
    """
    if not isinstance(config, dict):
        raise ValueError("the hunt file is not a YAML mapping")
    alerts = config.get("alerts")
    if not isinstance(alerts, dict):
        return []
    destinations = alerts.get("destinations")
    if not isinstance(destinations, list):
        destinations = [destinations]
    return [str(name) for name in destinations if name not in (None, "")]


UNREAD_HUNT = "The hunt's file doesn't read as YAML, so the runner can't fire it"


def _listing_row(name: str, config: dict[str, Any]) -> dict[str, Any]:
    """What a listing says of a stored hunt.

    Raises:
        ValueError: The file holds nothing.
    """
    if not config:
        raise ValueError("the hunt file is empty")
    cron = config.get("cron", [])
    if isinstance(cron, str):
        cron_exprs = [cron]
    else:
        cron_exprs = list(cron) if isinstance(cron, list) else []
    return {
        "name": name,
        "display_name": resolve_display_name(config, name),
        "customers": hunt_customers(config),
        "cron": cron_exprs[0] if len(cron_exprs) == 1 else cron_exprs,
        "rules": [entry["rule_name"] for entry in rule_entries(config.get("rules"))],
        "source_table": str(config.get("global_source_table_name") or ""),
        "target_table": str(config.get("global_target_table_name") or ""),
        "enabled": config.get("enabled", True),
        "has_org_lists": ORG_LISTS in config,
    }


class HuntConfigRegistryError(Exception):
    """Base exception for hunt config registry errors."""


class HuntConfigNotFoundError(HuntConfigRegistryError):
    """Hunt config not found in the registry."""


class HuntExistsError(HuntConfigRegistryError):
    """A new hunt's name is taken.

    Attributes:
        branch: The review branch that holds it, None when it is on main.
    """

    def __init__(self, name: str, branch: str | None = None) -> None:
        super().__init__(f"Hunt '{name}' already exists")
        self.branch = branch


class HuntConfigRegistry:
    """YAML-backed store for hunt scheduler configuration documents."""

    def __init__(
        self,
        hunts_directory: str | Path | None = None,
        writable: bool | None = None,
        refresh_interval: int = 30,
        *,
        deploy_repo: DeployRepoStore | None = None,
        on_change: Callable[[Path], None] | None = None,
    ) -> None:
        """Initialise the registry.

        Args:
            hunts_directory: YAML hunt directory (DirectoryConfigStore backend;
                ignored when ``deploy_repo`` is given).
            writable: Whether writes are allowed. None = auto-detect.
            refresh_interval: Seconds between background cache refresh polls.
            deploy_repo: Deploy-repo backend over the gitcrud ``hunts`` class.
                When provided, ``config/hunts`` in the deploy repo is the SSoT
                and every mutation is one commit the hunt runner git-syncs.
            on_change: Called with the hunt directory after a save or delete lands
                where the runner reads it. It must not raise: the write is done.
        """
        self._deploy = deploy_repo
        self._on_change = on_change
        self._store: DirectoryConfigStore | None = None

        if deploy_repo is not None:
            self._hunts_directory = deploy_repo.directory
            return

        if hunts_directory is None:
            raise HuntConfigRegistryError("hunts_directory is required without a deploy repo")
        self._hunts_directory = Path(hunts_directory)
        self._hunts_directory.mkdir(parents=True, exist_ok=True)

        self._store = DirectoryConfigStore(
            directory=self._hunts_directory,
            refresh_interval=refresh_interval,
            writable=writable,
        )
        self._store.start()

    def close(self) -> None:
        """Stop the backing store."""
        if self._store is not None:
            self._store.stop()

    @property
    def directory(self) -> Path:
        """Where each hunt is stored as ``{name}.yaml``, the directory the hunt runner reads."""
        return self._hunts_directory

    def committed_elsewhere(self) -> None:
        """Report hunts that another writer committed to main, as a save here reports its own."""
        self._changed(None)

    def _changed(self, outcome: WriteOutcome | None) -> None:
        """Report a write to ``on_change``, unless it went to a review branch the runner does not read."""
        if self._on_change is None or (outcome is not None and outcome.review_required):
            return
        self._on_change(self._hunts_directory)

    def republish(self) -> None:
        """Report the hunts to ``on_change`` again, as after a change that moves when they fire."""
        if self.directory.is_dir():  # with no hunts folder there is no offset to move
            self._changed(None)

    def _require_store(self) -> DirectoryConfigStore:
        """Narrow the Optional store once: the directory backend always builds one."""
        if self._store is None:
            raise HuntConfigRegistryError("no DirectoryConfigStore backend (deploy repo is active)")
        return self._store

    def _names(self) -> list[str]:
        """All stored hunt names (file stems), which are the runner's hunt ids."""
        if self._deploy is not None:
            return self._deploy.names()
        return list(self._require_store().list_tables())

    def _get_raw(self, name: str) -> dict[str, Any] | None:
        """Raw stored doc for a hunt, or None when absent.

        The store strips a leading ``/`` before it looks a name up, so a name whose
        file would sit outside the directory is absent here, as it is to a write.
        """
        if self._deploy is not None:
            return self._deploy.get(name)
        if contained_yaml_file(self._hunts_directory, name) is None:
            return None
        return self._require_store().get(name)

    def _put_raw(
        self,
        name: str,
        doc: dict[str, Any],
        *,
        created_by: str | None,
        create_only: bool = False,
        expected: str | None = None,
    ) -> WriteOutcome | None:
        """Write one hunt doc and log where it landed. Returns the git outcome.

        Deploy repo: ONE routed commit, and the doc is stored verbatim because the
        runner's spec_loader parses this exact file. Directory backend: plain YAML
        write, then a cache refresh, and no routing outcome to report.
        """
        if self._deploy is not None:
            try:
                outcome = self._deploy.put(
                    name,
                    doc,
                    actor=created_by or "engine",
                    create_only=create_only,
                    expected=expected,
                )
            except ResourceExistsError as exc:
                raise HuntExistsError(name, exc.branch) from exc
            logger.info(f"Saved hunt config '{name}' -> deploy repo config/hunts")
            return outcome

        store = self._require_store()
        yaml_path = contained_yaml_file(self._hunts_directory, name)
        if yaml_path is None:
            raise HuntConfigRegistryError(
                f"Hunt name {name!r} resolves outside the hunts directory"
            )
        yaml_path.parent.mkdir(parents=True, exist_ok=True)
        with store._write_lock(yaml_path):
            if create_only and self.name_exists(name):
                raise HuntExistsError(name)
            refuse_edited(yaml_path, expected)
            yaml_dump(doc, yaml_path)
        store.refresh()
        logger.info(f"Saved hunt config '{name}' -> {yaml_path}")
        return None

    def _delete_raw(
        self, name: str, *, created_by: str | None, expected: str | None
    ) -> tuple[bool, WriteOutcome | None]:
        """Remove one hunt doc. False when it did not exist, plus the git outcome."""
        if self._deploy is not None:
            outcome = self._deploy.delete(name, actor=created_by or "engine", expected=expected)
            return outcome is not None, outcome

        store = self._require_store()
        yaml_path = contained_yaml_file(self._hunts_directory, name)
        if yaml_path is None or not yaml_path.exists():
            return False, None
        with store._write_lock(yaml_path):
            if not yaml_path.exists():
                return False, None
            refuse_edited(yaml_path, expected)
            yaml_path.unlink()
        store.refresh()
        return True, None

    # -----------------------------------------------------------------
    # CRUD Operations
    # -----------------------------------------------------------------

    def exists(self, name: str) -> bool:
        """Whether a hunt of this name exists."""
        return self._get_raw(name) is not None

    def name_exists(self, name: str) -> bool:
        """True if a hunt file stem is taken (exact or case-insensitive)."""
        if self.exists(name):
            return True
        key = name.casefold()
        return any(table.casefold() == key for table in self._names())

    def get(self, name: str) -> dict[str, Any]:
        """The named hunt config, raising HuntConfigNotFoundError."""
        config_data = self._get_raw(name)
        if config_data is None:
            raise HuntConfigNotFoundError(f"Hunt not found: '{name}'")
        return dict(config_data)

    def read(self, name: str) -> tuple[str, dict[str, Any] | None]:
        """A hunt's file as it stands, for a :meth:`save` made from it, and the config in it.

        Raises:
            ValueError: No hunt can have the name, or the file isn't a mapping.
            YAMLError: The file isn't YAML.
        """
        path = contained_yaml_file(self._hunts_directory, name)
        if path is None:
            raise ValueError(f"Hunt name {name!r} resolves outside the hunts directory")
        return read_stored(path, name, self._deploy)

    def alert_destination_names_for_hunt(self, hunt_name: str) -> list[str]:
        """Destination names listed under ``alerts.destinations`` for a hunt config."""
        return alert_destination_names_from_config(self.get(hunt_name))

    def save(
        self,
        name: str,
        config: dict[str, Any],
        *,
        created_by: str | None = None,
        create_only: bool = False,
        expected: str | None = None,
    ) -> WriteOutcome | None:
        """Persist one hunt config. Returns the git routing outcome, None off gitops.

        A production+team write lands on a review branch rather than the branch the
        runner git-syncs, so the caller has to be able to say so.

        Raises:
            EditedMeanwhileError: The file no longer holds *expected*, as :meth:`read` gave it.
            HuntExistsError: ``create_only``, and the name is taken on main or on an open
                review branch.
        """
        payload = strip_identity_fields_from_yaml(config)
        outcome = self._put_raw(
            name, payload, created_by=created_by, create_only=create_only, expected=expected
        )
        self._changed(outcome)
        return outcome

    def save_many(
        self,
        configs: dict[str, dict[str, Any]],
        *,
        created_by: str,
        scope: str,
        summary: str,
        base_revision: str | None = None,
    ) -> WriteOutcome | None:
        """Persist several hunt configs as one change, and return the git routing outcome.

        On the deploy repo they are ONE commit, routed by posture as one change. The
        directory backend writes each file as :meth:`save` does, and returns None.

        Args:
            configs: Each hunt's whole config, by name.
            created_by: Who made the change.
            scope: What the commit subject names the change by.
            summary: The commit subject's summary.
            base_revision: The deploy repo revision they were read at. None writes over
                any change since.

        Raises:
            ConcurrencyConflictError: The deploy repo moved off *base_revision*.
        """
        payloads = {name: strip_identity_fields_from_yaml(c) for name, c in configs.items()}
        if self._deploy is not None:
            outcome = self._deploy.put_many(
                payloads,
                actor=created_by,
                scope=scope,
                summary=summary,
                base_revision=base_revision,
            )
            logger.info(f"Saved hunt configs {sorted(payloads)} -> deploy repo config/hunts")
            self._changed(outcome)
            return outcome
        for name, payload in payloads.items():
            self._put_raw(name, payload, created_by=created_by)
        self._changed(None)
        return None

    def _rewrite(
        self,
        read: Callable[[], dict[str, dict[str, Any]]],
        *,
        created_by: str,
        scope: str,
        summary: str,
    ) -> tuple[list[str], WriteOutcome | None]:
        """Save what *read* finds to change, reading again when the deploy repo moves first.

        Returns:
            The hunts rewritten, sorted, and where the change landed: None when no
            hunt changed or off gitops.
        """

        def attempt(base: str | None) -> tuple[list[str], WriteOutcome | None]:
            changed = read()
            if not changed:
                return [], None
            outcome = self.save_many(
                changed, created_by=created_by, scope=scope, summary=summary, base_revision=base
            )
            return sorted(changed), outcome

        return attempt(None) if self._deploy is None else self._deploy.on_read_head(attempt)

    def store_org_tenant_ids(
        self, org: str, tenant_ids: list[str] | None, *, created_by: str
    ) -> tuple[list[str], WriteOutcome | None]:
        """Store ``org``'s tenant ids afresh in every hunt naming it, as one change.

        A hunt file that does not load is left as it is.

        Args:
            org: The org created, updated or deleted.
            tenant_ids: Its tenant ids now, or None for a deleted org
                (:func:`~dfe_engine.hunts.customers.with_org_tenant_ids`).
            created_by: Who changed the org.

        Returns:
            The hunts rewritten, sorted, and where the change landed: None when no
            hunt changed or off gitops.
        """

        def read() -> dict[str, dict[str, Any]]:
            changed: dict[str, dict[str, Any]] = {}
            for name, config in self._configs():
                updated = with_org_tenant_ids(config, org, tenant_ids)
                if updated is not None:
                    changed[name] = updated
            return changed

        return self._rewrite(
            read, created_by=created_by, scope=f"org-{org}", summary="store tenant ids"
        )

    def tenant_id_holders(
        self,
        org: str,
        tenant_ids: Iterable[str],
        *,
        bound: Literal["read", "write"] = "write",
    ) -> list[HeldTenantIds]:
        """Every hunt that reads one of ``tenant_ids`` for an org other than ``org``.

        A hunt on main reads what it stores. A review branch not yet merged counts for
        the ids it adds, since merging it gives the hunt those ids. A hunt file that does
        not load holds the ids in its text, unless ``org`` is in it too.

        Args:
            org: The org about to declare ``tenant_ids``.
            tenant_ids: Its tenant ids once written.
            bound: How the review-branch fetch waits on the forge
                (``GitopsRepo.review_branch_files``).

        Returns:
            Each hunt and the org it holds the ids for, main first, then by branch.

        Raises:
            GitopsRemoteError: The deploy repo's review branches could not be fetched.
        """
        wanted = set(tenant_ids)
        held: list[HeldTenantIds] = []
        unread: list[str] = []
        for name, config in self._configs(unread):
            held += _held_for_others(name, config, None, org, wanted, None)
        for name in unread:
            words = self._words(name)
            if org not in words and (named := sorted(words & wanted)):
                held.append(HeldTenantIds(hunt=name, org="unknown", tenant_ids=named))
        if self._deploy is not None:
            for change in self._deploy.pending(bound=bound):
                held += _held_for_others(
                    change.name, change.doc, change.base, org, wanted, change.branch
                )
        return held

    def _words(self, name: str) -> set[str]:
        """The words in a hunt file that does not load, none where it can't be opened."""
        try:
            if self._deploy is not None:
                text = self._deploy.text(name, errors="replace")
            else:
                text = stored_text(self._hunts_directory / f"{name}.yaml", errors="replace")
        except UnreadableResourceError:
            return set()
        return set(_YAML_MARKS.split(text))

    def delete(
        self, name: str, created_by: str | None = None, *, expected: str | None = None
    ) -> WriteOutcome | None:
        """Remove one hunt config. Returns the git routing outcome, None off gitops.

        Raises:
            EditedMeanwhileError: The file no longer holds *expected*, as :meth:`read` gave it.
        """
        found, outcome = self._delete_raw(name, created_by=created_by, expected=expected)
        if not found:
            raise HuntConfigNotFoundError(f"Hunt not found: '{name}'")
        logger.info(f"Deleted hunt config '{name}'")
        self._changed(outcome)
        return outcome

    def _listing(self) -> dict[str, dict[str, Any] | None]:
        """Each stored hunt's listing row by name, None where its file doesn't read."""
        if self._deploy is not None:
            return {
                name: copy.deepcopy(row) if isinstance(row, dict) else None
                for name, row in self._deploy.derived(_listing_row).items()
            }
        unread: list[str] = []
        rows = {name: _listing_row(name, config) for name, config in self._configs(unread)}
        return rows | dict.fromkeys(unread)

    def list_hunts(self) -> list[dict[str, Any]]:
        """Return metadata dicts for all stored hunt configs.

        A hunt whose file doesn't read is listed by its name, with ``error`` saying so.
        """
        return [
            row
            if row is not None
            else {**_listing_row(name, {"enabled": True}), "error": UNREAD_HUNT}
            for name, row in self._listing().items()
        ]

    def rule_names_in_review(self, parts: Sequence[str]) -> set[str]:
        """The rules that hunts waiting for review would run.

        Args:
            parts: Only a hunt whose file holds one of these, in any case, is looked at.

        Raises:
            GitopsRemoteError: The deploy repo's review branches could not be fetched.
        """
        deploy = self._deploy
        if deploy is None or not deploy.holds_for_review:
            return set()

        def names_one(_hunt: str, read: Callable[[], str]) -> bool:
            text = read().casefold()
            return any(part in text for part in parts)

        return {
            entry["rule_name"]
            for hunt in deploy.pending(holds=names_one)
            for entry in rule_entries(hunt.doc.get("rules"))
        }

    def _destinations_by_hunt(
        self, unread: list[str] | None = None
    ) -> Iterator[tuple[str, dict[str, Any], set[str]]]:
        """Each hunt's name, its config and the alert destinations it names, as :meth:`_configs`."""
        for hunt_name, config in self._configs(unread):
            yield hunt_name, config, set(alert_destination_names_from_config(config))

    def _configs(self, unread: list[str] | None = None) -> Iterator[tuple[str, dict[str, Any]]]:
        """Each hunt's name and its config.

        A hunt file that does not load is logged and left out, its name added to *unread*.
        """
        for hunt_name in self._names():
            try:
                config = self._get_raw(hunt_name)
                if config is None and self._deploy is not None:
                    continue
                # The directory backend holds None for a file it never parsed.
                if not isinstance(config, dict) or not config:
                    raise ValueError("the hunt file holds no YAML mapping")
            except STORED_YAML_ERRORS as exc:
                logger.warning(f"Hunt '{hunt_name}' does not load ({type(exc).__name__})")
                if unread is not None:
                    unread.append(hunt_name)
                continue
            yield hunt_name, dict(config)

    def configs_that_may_use(self, destination_name: str) -> tuple[list[dict[str, Any]], list[str]]:
        """The config of each hunt naming ``destination_name``, on main or waiting for review.

        Returns:
            Those configs, and the names of the hunts whose file does not load to say.

        Raises:
            GitopsRemoteError: The deploy repo's review branches could not be fetched.
        """
        unread: list[str] = []
        naming = [
            config
            for _hunt, config, named in self._destinations_by_hunt(unread)
            if destination_name in named
        ]
        if self._deploy is not None and self._deploy.holds_for_review:
            naming += [
                change.doc
                for change in self._deploy.pending(holds=lambda _, read: destination_name in read())
                if destination_name in alert_destination_names_from_config(change.doc)
            ]
        return naming, unread

    def unlink_destination(
        self, destination_name: str, *, created_by: str, check: Callable[[], None] | None = None
    ) -> tuple[list[str], WriteOutcome | None]:
        """Take ``destination_name`` out of every hunt naming it, as one change.

        A hunt file that does not load is left as it is.

        Args:
            destination_name: The destination.
            created_by: Who removes it.
            check: Called before each read of the hunts, a read again after another
                writer's commit included. What it raises stops the change.

        Returns:
            The hunts rewritten, sorted, and where the change landed: None when no
            hunt changed or off gitops.
        """

        def read() -> dict[str, dict[str, Any]]:
            if check is not None:
                check()
            return self._without_destination(destination_name)

        return self._rewrite(
            read,
            created_by=created_by,
            scope=f"alert-{destination_name}",
            summary="remove a deleted destination",
        )

    def _without_destination(self, destination_name: str) -> dict[str, dict[str, Any]]:
        """Each hunt naming ``destination_name``, as it reads with the name taken out."""
        changed: dict[str, dict[str, Any]] = {}
        for hunt_name, config, named in self._destinations_by_hunt():
            if destination_name not in named:
                continue
            kept = [n for n in alert_destination_names_from_config(config) if n != destination_name]
            changed[hunt_name] = {**config, "alerts": {**config["alerts"], "destinations": kept}}
        return changed

    def destination_changes_in_review(
        self, hunt_name: str
    ) -> dict[str, tuple[Literal["add", "remove"], str]]:
        """The alert destinations review branches would add to or take off *hunt_name*.

        Returns:
            Each destination's change and the branch carrying it, the newest branch
            winning where two change one. A branch that deletes the hunt is left out.

        Raises:
            GitopsRemoteError: The deploy repo's review branches could not be fetched.
        """
        deploy = self._deploy
        if deploy is None or not deploy.holds_for_review:
            return {}
        changes = deploy.pending(
            bound="read", holds=lambda name, _read: name == hunt_name, leave_out_damaged=True
        )
        found: dict[str, tuple[Literal["add", "remove"], str]] = {}
        for change in sorted(changes, key=lambda doc: doc.committed_at):
            if not change.doc:
                continue
            before = set(alert_destination_names_from_config(change.base))
            after = set(alert_destination_names_from_config(change.doc))
            found |= {name: ("add", change.branch) for name in after - before}
            found |= {name: ("remove", change.branch) for name in before - after}
        return found

    def destination_users(self) -> dict[str, list[str]]:
        """Each alert destination a hunt names, with the hunts naming it."""
        users: dict[str, list[str]] = {}
        for hunt_name, _config, named in self._destinations_by_hunt():
            for destination in named:
                users.setdefault(destination, []).append(hunt_name)
        return {destination: sorted(hunts) for destination, hunts in users.items()}

    def hunt_names_referencing_destination(self, destination_name: str) -> list[str]:
        """Hunt configs whose ``alerts.destinations`` includes ``destination_name``.

        Raises:
            UnreadableResourceError: A hunt file does not load, so what it names is unknown.
        """
        unread: list[str] = []
        hunts = self._destinations_by_hunt(unread)
        names = [hunt for hunt, _config, named in hunts if destination_name in named]
        if unread:
            raise UnreadableResourceError(f"hunts that do not load: {', '.join(unread)}")
        return names
