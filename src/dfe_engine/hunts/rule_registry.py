"""Rule Registry -- CRUD for hunt detection rules (API-persisted YAML).

Each rule is stored as ``{name}.yaml``, in one of two interchangeable backends:

- **deploy repo** (when gitops is on): the deploy repo's ``config/rules`` is the
  SSoT and every mutation is one gitcrud commit, because that is the directory
  the k8s hunt runner git-syncs. Pass ``deploy_repo=DeployRepoStore(...)``.
- **DirectoryConfigStore**: ``hunts.rules_dir`` as SSoT -- the shared config
  volume the docker hunt runner reads.
"""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from scalo.config import DirectoryConfigStore
from scalo.logger import logger

from dfe_engine.gitcrud.engine import ResourceExistsError, UnreadableResourceError, load_fault
from dfe_engine.hunts.deploy_repo import read_mapping, read_stored, refuse_edited
from dfe_engine.hunts.hunt_config_registry import (
    resolve_display_name,
    strip_identity_fields_from_yaml,
)
from dfe_engine.hunts.rule_model import Rule
from dfe_engine.hunts.rule_names import RuleNameError, rule_file
from dfe_engine.yaml_utils import STORED_YAML_ERRORS, yaml_dump

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from dfe_engine.gitcrud.routing import WriteOutcome
    from dfe_engine.hunts.deploy_repo import DeployRepoStore


def rule_to_yaml_dict(rule: Rule) -> dict[str, Any]:
    """Return the doc a rule is stored as, under its own file name."""
    data = rule.model_dump()
    data.pop("rule_id", None)
    display = data.pop("name")
    data["display_name"] = display
    # A null key would appear on every rule that has none.
    for name in ("description", "bound_condition", "origin"):
        if data.get(name) is None:
            data.pop(name, None)
    return data


def _rule_from_stored(name: str, config: dict[str, Any]) -> Rule:
    # Every field has a default, so an emptied or cut-short file would load as a rule.
    if not config:
        raise ValueError("the rule file is empty")
    display = resolve_display_name(config, name)
    payload = strip_identity_fields_from_yaml(config)
    payload["rule_id"] = name
    payload["name"] = display
    return Rule.model_validate(payload)


def _readable(name: str, config: dict[str, Any] | None) -> Rule | None:
    """The rule a stored doc holds, or None when there is no doc or it is no rule."""
    try:
        return _rule_from_stored(name, config) if config else None
    except ValueError:
        return None


def _listing_row(name: str, config: dict[str, Any]) -> dict[str, Any] | None:
    """What a listing says of a stored doc, or None where it is no rule."""
    try:
        rule = _rule_from_stored(name, dict(config))
    except Exception:
        return None
    return {
        "name": name,
        "display_name": rule.name,
        "description": rule.description,
        "severity": rule.severity,
        "source": rule.source,
        "source_db": rule.source_db,
        "source_table": rule.source_table,
        "hunt_name": rule.hunt_name,
        "created_at": rule.created_at,
    }


# A condition stored as plain text, not one in double quotes, which escapes characters, or
# one that an anchor, a tag or a comment comes before.
_UNESCAPED_WHERE = re.compile(r"^where_clause: [\w('|>]", re.MULTILINE)
_FOLDS_AND_QUOTES = re.compile(r"[\s']+")


def may_store(text: str, where: str) -> bool:
    """Whether a rule file's *text* could hold the condition *where*, told without parsing it.

    Parsing takes about 50 ms at 80 KB. A YAML scalar may fold at a space and doubles its
    single quotes, so the two are compared with neither.
    """
    if text.count("where_clause") != 1 or not _UNESCAPED_WHERE.search(text):
        return True
    return _FOLDS_AND_QUOTES.sub("", where) in _FOLDS_AND_QUOTES.sub("", text)


class RuleRegistryError(Exception):
    """Base exception for rule registry errors."""


class RuleNotFoundError(RuleRegistryError):
    """Rule not found in the registry."""


class RuleExistsError(RuleRegistryError):
    """A new rule's name is taken.

    Attributes:
        branch: The review branch that holds it, None when it is on main.
    """

    def __init__(self, name: str, branch: str | None = None) -> None:
        super().__init__(f"Rule '{name}' already exists")
        self.branch = branch


@dataclass(frozen=True, slots=True)
class PendingRule:
    """A rule name a review branch not yet merged is for, and the rule asked after if it holds it.

    Attributes:
        name: The rule's file stem.
        branch: The review branch.
        rule: None where the branch holds no rule of that name that was asked after.
        actor: Who committed that rule.
        committed_at: When, in seconds since the epoch.
    """

    name: str
    branch: str
    rule: Rule | None = None
    actor: str | None = None
    committed_at: int = 0


class RuleRegistry:
    """YAML-backed store for :class:`Rule` documents."""

    def __init__(
        self,
        rules_directory: str | Path | None = None,
        writable: bool | None = None,
        refresh_interval: int = 30,
        *,
        deploy_repo: DeployRepoStore | None = None,
    ) -> None:
        """Initialise the registry.

        Args:
            rules_directory: YAML rules directory (DirectoryConfigStore backend;
                ignored when ``deploy_repo`` is given).
            writable: Whether writes are allowed. None = auto-detect.
            refresh_interval: Seconds between background cache refresh polls.
            deploy_repo: Deploy-repo backend over the gitcrud ``rules`` class.
                When provided, ``config/rules`` in the deploy repo is the SSoT
                and every mutation is one commit the hunt runner git-syncs.
        """
        self._deploy = deploy_repo
        self._store: DirectoryConfigStore | None = None

        if deploy_repo is not None:
            self._rules_directory = deploy_repo.directory
            return

        if rules_directory is None:
            raise RuleRegistryError("rules_directory is required without a deploy repo")
        self._rules_directory = Path(rules_directory)
        self._rules_directory.mkdir(parents=True, exist_ok=True)

        self._store = DirectoryConfigStore(
            directory=self._rules_directory,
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
        """Where each rule is written as ``{name}.yaml``, the directory the hunt runner reads."""
        return self._rules_directory

    def _require_store(self) -> DirectoryConfigStore:
        """Narrow the Optional store once: the directory backend always builds one."""
        if self._store is None:
            raise RuleRegistryError("no DirectoryConfigStore backend (deploy repo is active)")
        return self._store

    def names(self) -> list[str]:
        """All stored rule names (file stems), which the rule compiler resolves by."""
        if self._deploy is not None:
            return self._deploy.names()
        return list(self._require_store().list_tables())

    def pending_creates(
        self, could_be: Callable[[str], bool], where: str, wanted: Callable[[Rule], bool]
    ) -> list[PendingRule]:
        """The rules *could_be* picks by name that wait on review branches and not on main.

        A branch's name gives its rule, so no other branch is read, and only the branch of a
        *wanted* rule is compared with main. Empty where the deployment writes straight to main.

        A review closed without merging counts as waiting until its branch is deleted, since
        git records no close and the forge is not asked.

        Args:
            could_be: Picks a rule by its file stem, which a branch's name gives without the
                dashes it ends in.
            where: The condition every *wanted* rule has. A file without it is not parsed.
            wanted: Picks the rules to return whole.

        Raises:
            GitopsRemoteError: The deploy repo's review branches could not be fetched.
        """
        deploy = self._deploy
        if deploy is None or not deploy.holds_for_review:
            return []
        stored = {name.casefold() for name in self.names()}
        named: dict[str, str] = {}
        slugs: set[str] = set()
        waiting: list[str] = []

        def slug(name: str) -> str:
            return (deploy.branch_name_of(name) or "").casefold()

        def reads(branch: str) -> bool:
            name = deploy.branch_resource(branch)
            if name is None or name.casefold() in stored or not could_be(name):
                return False
            named[branch] = name
            slugs.add(name.casefold())
            return True

        def holds(name: str, read: Callable[[], str]) -> bool:
            if slug(name) not in slugs or not could_be(name):
                return False
            text = read()
            rule = _readable(name, read_mapping(text)) if may_store(text, where) else None
            return rule is not None and wanted(rule)

        found = {
            change.branch: PendingRule(
                name=change.name,
                branch=change.branch,
                rule=_readable(change.name, change.doc),
                actor=change.actor,
                committed_at=change.committed_at,
            )
            for change in deploy.pending(only=reads, holds=holds, unmerged=waiting.append)
            if slug(change.name) == named[change.branch].casefold()
        }
        return [
            found.get(branch) or PendingRule(name=named[branch], branch=branch)
            for branch in waiting
        ]

    def _get_raw(self, name: str) -> dict[str, Any] | None:
        """Raw stored doc for a rule, or None when absent."""
        if self._deploy is not None:
            return self._deploy.get(name)
        return self._require_store().get(name)

    def _put_raw(
        self,
        name: str,
        doc: dict[str, Any],
        *,
        created_by: str | None,
        create_only: bool,
        expected: str | None,
    ) -> WriteOutcome | None:
        """Write one rule doc and log where it landed. Returns the git outcome.

        Deploy repo: ONE routed commit, and the doc is stored verbatim because the
        runner's rule_compiler parses this exact file. Directory backend: plain YAML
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
                raise RuleExistsError(name, exc.branch) from exc
            logger.info(f"Saved rule '{name}' -> deploy repo config/rules")
            return outcome

        store = self._require_store()
        yaml_path = rule_file(self._rules_directory, name, ".yaml")
        with store._write_lock(yaml_path):
            if create_only and self.name_exists(name):
                raise RuleExistsError(name)
            refuse_edited(yaml_path, expected)
            yaml_dump(doc, yaml_path)
        store.refresh()
        logger.info(f"Saved rule '{name}' -> {yaml_path}")
        return None

    def _delete_raw(
        self, name: str, *, created_by: str | None, expected: str | None
    ) -> tuple[bool, WriteOutcome | None]:
        """Remove one rule doc. False when it did not exist, plus the git outcome."""
        if self._deploy is not None:
            outcome = self._deploy.delete(name, actor=created_by or "engine", expected=expected)
            return outcome is not None, outcome

        store = self._require_store()
        try:
            yaml_path = rule_file(self._rules_directory, name, ".yaml")
        except RuleNameError:
            return False, None
        if not yaml_path.exists():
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
        """Whether a rule of this name exists."""
        return self._get_raw(name) is not None

    def name_exists(self, name: str) -> bool:
        """True if a rule file stem is taken (exact or case-insensitive)."""
        key = name.casefold()
        # The names first: a file that doesn't read still holds its name.
        return any(table.casefold() == key for table in self.names()) or self.exists(name)

    def get(self, name: str) -> Rule:
        """The named rule.

        Raises:
            RuleNotFoundError: There is no such rule.
            UnreadableResourceError: Its file holds no rule.
        """
        try:
            config_data = self._get_raw(name)
            if config_data is None:
                raise RuleNotFoundError(f"Rule not found: '{name}'")
            return _rule_from_stored(name, dict(config_data))
        except STORED_YAML_ERRORS as exc:
            raise UnreadableResourceError(f"rule '{name}': {load_fault(exc)}") from exc

    def read(self, name: str) -> tuple[str, Rule | None]:
        """A rule's file as it stands, for a :meth:`save` made from it, and the rule in it.

        Raises:
            ValueError: No rule can have the name, or the file holds no rule.
            YAMLError: The file isn't YAML.
        """
        path = rule_file(self._rules_directory, name, ".yaml")
        text, config = read_stored(path, name, self._deploy)
        return text, None if config is None else _rule_from_stored(name, config)

    def get_storing(self, name: str, where: str) -> Rule | None:
        """The named rule, or None when it is absent, unreadable or stores no condition *where*."""
        try:
            if self._deploy is not None and not may_store(self._deploy.text(name), where):
                return None
            return self.get(name)
        except Exception:  # ruamel raises what a bad value does, and the runner refuses it too
            return None

    def save(
        self,
        rule: Rule,
        *,
        created_by: str | None = None,
        create_only: bool = False,
        expected: str | None = None,
    ) -> WriteOutcome | None:
        """Persist one rule. Returns the git routing outcome, None off gitops.

        A production+team write lands on a review branch rather than the branch the
        runner git-syncs, so the caller has to be able to say so.

        Raises:
            EditedMeanwhileError: The file no longer holds *expected*, as :meth:`read` gave it.
            RuleExistsError: ``create_only``, and the name is taken when the write commits.
        """
        return self._put_raw(
            rule.rule_id,
            rule_to_yaml_dict(rule),
            created_by=created_by,
            create_only=create_only,
            expected=expected,
        )

    def delete(
        self, name: str, created_by: str | None = None, *, expected: str | None = None
    ) -> WriteOutcome | None:
        """Remove one rule. Returns the git routing outcome, None off gitops.

        Raises:
            EditedMeanwhileError: The file no longer holds *expected*, as :meth:`read` gave it.
            RuleNotFoundError: There is no such rule.
        """
        found, outcome = self._delete_raw(name, created_by=created_by, expected=expected)
        if not found:
            raise RuleNotFoundError(f"Rule not found: '{name}'")
        logger.info(f"Deleted rule '{name}'")
        return outcome

    def list_rules(self) -> list[dict[str, Any]]:
        """Return metadata dicts for all stored rules."""
        results: list[dict[str, Any]] = []
        for name, row in self._listing_rows():
            # Anything but a row is why the file gave none.
            if not isinstance(row, dict):
                logger.warning(f"Failed to parse rule '{name}', skipping")
                continue
            results.append(dict(row))
        return results

    def _listing_rows(self) -> Iterator[tuple[str, object]]:
        """Each stored name with its listing row, the deploy repo's parsed once per content."""
        if self._deploy is not None:
            yield from self._deploy.derived(_listing_row).items()
            return
        store = self._require_store()
        for name in store.list_tables():
            config = store.get(name)
            if config is not None:
                yield name, _listing_row(name, config)
