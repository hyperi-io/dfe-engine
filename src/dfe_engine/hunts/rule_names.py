"""Rule files: the file a rule name points at, refused when it leaves the rules directory.

A rule is created, and newly referenced by a hunt, under
:data:`dfe_engine.names.DETECTION_NAME`. A rule file already on disk resolves under the
wider gitcrud resource-name contract instead, so a hand-written file with a ``.`` in its
name keeps running. Every path built from a name must resolve inside the rules directory.
"""

from collections.abc import Iterable
from pathlib import Path
from typing import Any

from dfe_engine.gitcrud.commit_policy import CommitPolicyError, validate_name
from dfe_engine.hunts.customers import ORG_LISTS

GENERATED_HUNT_PREFIX = "feeds_"
"""What the name of a source's generated hunt starts with, the source's name after it."""


class RuleNameError(ValueError):
    """A rule name that is malformed or resolves outside the rules directory."""


def rule_file(directory: str | Path, name: str, suffix: str) -> Path:
    """The file ``name`` names under ``directory``, refused when it leaves it.

    Args:
        directory: The rules directory.
        name: The rule name.
        suffix: The file extension, dot included.

    Returns:
        The unresolved path, so log lines show the configured directory.

    Raises:
        RuleNameError: The name is invalid, or the path resolves outside the
            directory, through a symlink included.
    """
    try:
        validate_name(name)
    except CommitPolicyError as exc:
        raise RuleNameError(
            f"rule name {name!r} must be letters, digits, '.', '_' or '-', without '..'"
        ) from exc
    base = Path(directory)
    path = base / f"{name}{suffix}"
    if not path.resolve().is_relative_to(base.resolve()):
        raise RuleNameError(f"rule name {name!r} resolves outside the rules directory")
    return path


def feed_origin(doc: Any) -> dict[str, Any] | None:
    """What says the engine wrote a stored rule from a feed, or None where a person did."""
    origin = doc.get("origin") if isinstance(doc, dict) else None
    keys = ("feed", "item", "source")
    if isinstance(origin, dict) and all(origin.get(key) for key in keys):
        # As text, since callers key on these and a hand-edited file may hold a list.
        return origin | {key: str(origin[key]) for key in keys}
    return None


def is_feed_rule(doc: Any) -> bool:
    """Whether the engine wrote a stored rule from a feed."""
    return feed_origin(doc) is not None


def is_generated_hunt(name: str, doc: Any) -> bool:
    """Whether a stored hunt is the one the engine keeps for a source's feed rules."""
    named = name.startswith(GENERATED_HUNT_PREFIX) and name != GENERATED_HUNT_PREFIX
    return named and isinstance(doc, dict) and ORG_LISTS in doc


def runs_feed_rule(hunt: str, doc: Any, rule: Any) -> bool:
    """Whether the hunt may name the stored *rule*, which only its source's own hunt may.

    That hunt alone says which orgs a feed's rule is held for.
    """
    origin = feed_origin(rule)
    if origin is None:
        return True
    return is_generated_hunt(hunt, doc) and hunt == f"{GENERATED_HUNT_PREFIX}{origin['source']}"


def rule_entries(rules: Any) -> list[dict[str, Any]]:
    """A stored hunt's ``rules`` as the runner reads them, each a mapping with a ``rule_name``.

    A hunt written straight to the deploy repo may give a rule by its name alone. An entry
    that names no rule is left out.
    """
    if not isinstance(rules, list):
        return []
    entries = ({"rule_name": e.strip()} if isinstance(e, str) else e for e in rules)
    return [
        {**entry, "rule_name": str(entry["rule_name"])}
        for entry in entries
        if isinstance(entry, dict) and entry.get("rule_name")
    ]


def missing_rules(directory: str | Path, names: Iterable[str]) -> list[str]:
    """The rule names with no ``{name}.yaml`` under ``directory``, each once, in order.

    A name no file can carry counts as missing, since the runner cannot read it either.

    Args:
        directory: The rules directory.
        names: The rule names a hunt carries.

    Returns:
        The names without a rule file.
    """
    missing: list[str] = []
    for name in dict.fromkeys(names):
        try:
            present = rule_file(directory, name, ".yaml").is_file()
        except RuleNameError:
            present = False
        if not present:
            missing.append(name)
    return missing
