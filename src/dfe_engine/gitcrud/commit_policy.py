#  Project:      dfe-engine
#  File:         gitcrud/commit_policy.py
#  Purpose:      Enforce the DFE GitOps Commit Standard in code
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Build + validate Governed Ops commit messages, and resolve direct-vs-PR mode.

Callers never hand-write commit messages. They pass a CommitContext and this module
produces a conforming message (type(scope): summary <=50, ASCII, audit trailers, and
[skip ci], since the deploy repo's release workflow runs on every push to main). See
docs/control-plane/gitops-commit-standard.md.
"""

import copy
import re
from dataclasses import dataclass, field

from scalo.logger import logger

from dfe_engine.names import InvalidNameError
from dfe_engine.settings import is_dev_posture

# Gitops-operational commit types (NOT release fix/feat - an engine commit never
# releases the deploy repo). See the standard.
ALLOWED_TYPES = frozenset(
    {"cfg", "hunt", "rule", "rbac", "action", "ops", "schema", "seed", "lifecycle"}
)

# Map a resource CLASS prefix -> its commit type.
_CLASS_TYPE = {
    "helmvars": "cfg",
    "governance": "rbac",  # rbac/actions/policies, action invokes override to "action"
    "hunts": "hunt",
    "rule": "rule",
    "datamodel": "schema",
    "schema": "schema",
}

SUBJECT_MAX = 50

# Ends the message of a commit made straight to main.
SKIP_CI = "[skip ci]"

# A resource name is BOTH a file-path component (values/<name>.yaml) and a commit
# subject input (scope). Keep it boring: letters/digits/dot/underscore/dash only.
# ``fullmatch`` (not ``match``) anchors the whole string, so a trailing newline is
# rejected -- ``$`` would otherwise match just before it and let a name smuggle a
# ``DFE-Role:``/``DFE-Action:`` trailer line into the commit body.
# Not names.VALID_NAME: a deploy-repo name has no leading-character rule.
_NAME_RE = re.compile(r"[A-Za-z0-9._-]+")

# The longest name yaml_dump can write: its temporary file ".<name>.yaml.XXXXXXXX.tmp" adds 19 bytes to a 255-byte filename limit.
NAME_MAX = 236

# A digest-pinned image reference ends in ``@sha256:`` and the full 64-hex digest.
_DIGEST_RE = re.compile(r"@sha256:[0-9a-f]{64}$")

# The value rules, named so a violation can be matched against the stored document's.
RULE_UNPINNED_IMAGE = "unpinned_image"
RULE_KEDA_REPLICAS = "keda_replicas"
RULE_RESERVED_LABEL = "reserved_label"

# The deployment's NetworkPolicies grant an app's egress on this pod label, which the
# shared values set from the chart name, so a document setting it would claim another app's.
_RESERVED_LABEL_PATHS = ("podLabels.dfe.hyperi.io/app", "commonLabels.dfe.hyperi.io/app")
_RESERVED_LABEL_SUFFIXES = tuple(f".{p}" for p in _RESERVED_LABEL_PATHS)

_ABSENT = object()


class CommitPolicyError(ValueError):
    """Raised when a commit message or change violates the standard.

    Attributes:
        path: The dot-path of the leaf a value rule refused, empty for any other refusal.
        rule: The value rule that refused it, empty for any other refusal.
    """

    def __init__(self, message: str, *, path: str = "", rule: str = "") -> None:
        super().__init__(message)
        self.path = path
        self.rule = rule


class ResourceNameError(CommitPolicyError, InvalidNameError):
    """A resource name no file in the deploy repo can carry."""


def validate_name(name: str) -> None:
    """Reject a resource name that could traverse the tree or inject a trailer.

    Defence in depth for the gitcrud write path: a ``/`` would escape the class
    ``values/`` directory, ``..`` would climb out of it, and a newline could forge
    ``DFE-Role``/``DFE-Action`` audit trailers in the commit message. Anything
    outside ``[A-Za-z0-9._-]``, containing ``..``, or longer than :data:`NAME_MAX`
    is refused.

    Raises:
        ResourceNameError: The name breaks any of those rules.
    """
    if not name or len(name) > NAME_MAX or ".." in name or not _NAME_RE.fullmatch(name):
        raise ResourceNameError(f"invalid resource name: {name!r}")


def validate_resource_path(name: str) -> None:
    """The same rule for a class whose names carry directory segments.

    Every segment goes through :func:`validate_name`, so the one chokepoint still
    decides what a name may contain, and only the separator is permitted extra.
    """
    if not name or name.startswith("/") or name.endswith("/") or "//" in name:
        raise ResourceNameError(f"invalid resource name: {name!r}")
    for segment in name.split("/"):
        validate_name(segment)


def type_for_class(rbac_class: str) -> str:
    """Commit type for a resource class (defaults to 'cfg')."""
    return _CLASS_TYPE.get(rbac_class, "cfg")


@dataclass
class CommitContext:
    """Everything needed to build one standard commit + its audit trailers."""

    ctype: str  # one of ALLOWED_TYPES
    scope: str  # resource name / action name
    summary: str  # imperative, lowercase-ish, no trailing period
    actor: str
    role: str = ""
    action: str = ""  # the defined-action name, if via an action
    request_id: str = ""
    base_revision: str = ""
    audit_id: str = ""
    trailers_extra: dict[str, str] = field(default_factory=dict)


def fit_subject(ctype: str, scope: str, summary: str) -> str:
    """A ``type(scope): summary`` subject trimmed to fit ``SUBJECT_MAX``.

    The scope names the resource being changed and the summary only describes
    the edit, so the summary gives way first and the scope survives whole, and the
    commit's file list records the change exactly either way. Only a scope that
    would overrun the budget on its own is elided.

    Long scopes are the normal case, not the exotic one: a per-instance overlay
    is named ``{service}-{instance}-values``, which passes 31 characters as soon
    as an app runs more than one instance.
    """
    head = f"{ctype}({scope})"
    room = SUBJECT_MAX - len(head) - len(": ")
    if room > 0:
        return f"{head}: {summary[:room].rstrip()}"
    if len(head) <= SUBJECT_MAX:
        return head
    keep = SUBJECT_MAX - len(ctype) - len("()")
    return f"{ctype}({scope[: max(keep, 1)]})"


def build_message(ctx: CommitContext) -> str:
    """Render the conforming commit message (subject + trailers + [skip ci])."""
    subject = fit_subject(ctx.ctype, ctx.scope, ctx.summary)
    validate_subject(subject)

    trailers: list[str] = [f"DFE-Actor: {ctx.actor}"]
    if ctx.role:
        trailers.append(f"DFE-Role: {ctx.role}")
    if ctx.action:
        trailers.append(f"DFE-Action: {ctx.action}")
    if ctx.request_id:
        trailers.append(f"DFE-Request-Id: {ctx.request_id}")
    if ctx.base_revision:
        trailers.append(f"DFE-Base-Revision: {ctx.base_revision}")
    if ctx.audit_id:
        trailers.append(f"DFE-Audit-Id: {ctx.audit_id}")
    for k, v in ctx.trailers_extra.items():
        trailers.append(f"{k}: {v}")

    body = "\n".join(trailers)
    return f"{subject}\n\n{body}\n\n{SKIP_CI}"


def review_message(message: str) -> str:
    """``message`` as a review branch's commit carries it, so the PR's checks run."""
    return message.replace(SKIP_CI, "").rstrip()


def with_actor(message: str, actor: str) -> str:
    """``message`` with a ``DFE-Actor`` trailer, unless a line of it already names one.

    The audit log attributes a commit with no trailer to the engine's git author. The
    actor is joined onto one line, so a newline in it cannot add a trailer of its own.

    Args:
        message: The commit message as its caller wrote it.
        actor: Who made the change.

    Returns:
        The message, with ``DFE-Actor: <actor>`` after a blank line where it had none.
    """
    if any(line.startswith("DFE-Actor:") for line in message.splitlines()[1:]):
        return message
    return f"{message.rstrip()}\n\nDFE-Actor: {' '.join(actor.split())}"


def message_actor(message: str) -> str | None:
    """Who ``message``'s first ``DFE-Actor`` trailer names, or None when it has none."""
    trailer = "DFE-Actor:"
    lines = (line for line in message.splitlines()[1:] if line.startswith(trailer))
    return next((line.removeprefix(trailer).strip() for line in lines), None)


def validate_subject(subject: str) -> None:
    """ASCII-only, single-line, <=50 chars, an allowed type prefix."""
    if not subject.isascii():
        raise CommitPolicyError(f"non-ASCII subject: {subject!r}")
    # A newline in the subject would split into the commit body and could forge
    # DFE-* audit trailers -- reject CR/LF outright.
    if "\n" in subject or "\r" in subject:
        raise CommitPolicyError(f"newline in subject: {subject!r}")
    if len(subject) > SUBJECT_MAX:
        raise CommitPolicyError(f"subject > {SUBJECT_MAX} chars: {subject!r}")
    ctype = subject.split("(", 1)[0].split(":", 1)[0]
    if ctype not in ALLOWED_TYPES:
        raise CommitPolicyError(f"type {ctype!r} not in {sorted(ALLOWED_TYPES)}")


def keda_owns_replicas(enabled: object, *, keda_by_default: bool) -> bool:
    """Whether KEDA owns the replica count, given what the document sets ``keda.enabled`` to.

    An explicit boolean decides. Anything else leaves the chart's own default, which
    the caller resolves from what the document configures
    (``appmgmt.scaling.keda_by_default``).

    Args:
        enabled: The document's ``keda.enabled``, or None where it sets none.
        keda_by_default: Whether the chart runs KEDA when the document does not say.
    """
    if isinstance(enabled, bool):
        return enabled
    return keda_by_default


def document_violations(doc: dict, *, keda_by_default: bool) -> list[CommitPolicyError]:
    """Every value-rule violation in a finished document, one per offending leaf.

    - An image ref is pinned: no ``latest``, no untagged ref. An ``image`` string
      carries a tag or an ``@sha256`` digest.
    - A ``replicaCount`` is refused wherever KEDA owns the count: the chart omits
      ``replicas`` and the ScaledObject sets it, so Argo self-heal and KEDA would
      fight over it.
    - The ``dfe.hyperi.io/app`` pod label is refused under ``podLabels`` or
      ``commonLabels``: it selects the app's NetworkPolicy egress.

    Args:
        doc: The document as a write would leave it.
        keda_by_default: Whether the chart this document configures runs KEDA when
            the document does not set ``keda.enabled``.
    """
    from .engine import flatten

    keda = doc.get("keda")
    enabled = keda.get("enabled") if isinstance(keda, dict) else None
    owned = keda_owns_replicas(enabled, keda_by_default=keda_by_default)
    found: list[CommitPolicyError] = []
    for leaf_path, leaf_value in flatten(doc).items():
        try:
            _validate_leaf(leaf_path, leaf_value, keda_owns=owned)
        except CommitPolicyError as exc:
            found.append(exc)
    return found


def added_violations(
    stored: dict, result: dict, *, keda_by_default: bool
) -> list[CommitPolicyError]:
    """The violations ``result`` carries that ``stored`` did not.

    One the stored document already had, at the same leaf under the same rule and
    with the same value, is not the write's doing. A new value written at a refused
    leaf is, so a stored violation never licenses the next value written over it.

    Args:
        stored: The document as stored, empty when the resource is new.
        result: The document as the write would leave it.
        keda_by_default: As for :func:`document_violations`.
    """
    from .engine import flatten

    before = flatten(stored)
    after = flatten(result)
    held = {(v.path, v.rule) for v in document_violations(stored, keda_by_default=keda_by_default)}
    added: list[CommitPolicyError] = []
    for violation in document_violations(result, keda_by_default=keda_by_default):
        unchanged = _same(before.get(violation.path, _ABSENT), after[violation.path])
        if (violation.path, violation.rule) not in held or not unchanged:
            added.append(violation)
    return added


def validate_result(
    stored: dict, result: dict, *, keda_by_default: bool
) -> list[CommitPolicyError]:
    """Refuse a write that adds a value-rule violation to the document it lands in.

    The KEDA rule reads two fields, so only the finished document can say whether a
    write breaks it: setting ``keda.enabled`` over a stored ``replicaCount`` names no
    refused path, and setting both in one write is allowed. A document that already
    breaks a rule stays writable, because refusing every write to it would refuse
    the writes that repair it too, and what it already carries is logged and returned.

    Args:
        stored: The document as stored, empty when the resource is new.
        result: The document as the write would leave it.
        keda_by_default: As for :func:`document_violations`.

    Returns:
        The violations the stored document already carried and the write leaves.

    Raises:
        CommitPolicyError: The first violation the write adds.
    """
    added = added_violations(stored, result, keda_by_default=keda_by_default)
    if added:
        raise added[0]
    kept = document_violations(result, keda_by_default=keda_by_default)
    if kept:
        logger.warning(
            "Write leaves value-rule violations the document already carried",
            violations=[str(v) for v in kept],
        )
    return kept


def validate_write(
    stored: dict, path: str, value: object, *, keda_by_default: bool
) -> list[CommitPolicyError]:
    """:func:`validate_result` for ``stored`` once ``value`` is set at ``path``.

    A map or list value is checked leaf by leaf under each leaf's full dot-path, so
    ``image: {tag: latest}`` is refused exactly as ``image.tag: latest`` is.

    Raises:
        CommitPolicyError: The write adds a violation.
    """
    from .engine import set_path

    result = copy.deepcopy(stored)
    set_path(result, path, value)
    return validate_result(stored, result, keda_by_default=keda_by_default)


def validate_revert(stored: dict, path: str, *, keda_by_default: bool) -> list[CommitPolicyError]:
    """:func:`validate_result` for ``stored`` once ``path`` is removed.

    Raises:
        CommitPolicyError: The revert adds a violation.
    """
    from .engine import del_path

    result = copy.deepcopy(stored)
    del_path(result, path)
    return validate_result(stored, result, keda_by_default=keda_by_default)


def _validate_leaf(path: str, value: object, *, keda_owns: bool) -> None:
    """Apply the value rules to one scalar at ``path``."""
    if path in _RESERVED_LABEL_PATHS or path.endswith(_RESERVED_LABEL_SUFFIXES):
        raise CommitPolicyError(
            f"{path} is set by the deployment from the chart name and decides the pod's "
            "network egress, so no values document may set it",
            path=path,
            rule=RULE_RESERVED_LABEL,
        )
    leaf = path.rsplit(".", 1)[-1]
    if leaf in {"tag", "image"} and isinstance(value, str):
        v = value.strip()
        if v == "" or v.endswith(":latest") or v == "latest":
            raise CommitPolicyError(
                f"unpinned/floating image ref at {path}: {value!r}",
                path=path,
                rule=RULE_UNPINNED_IMAGE,
            )
        if leaf == "image" and _untagged(v):
            raise CommitPolicyError(
                f"unpinned image ref at {path}: {value!r} carries no tag and no @sha256 digest",
                path=path,
                rule=RULE_UNPINNED_IMAGE,
            )
    if (path == "replicaCount" or path.endswith(".replicaCount")) and keda_owns:
        raise CommitPolicyError(
            f"{path} is owned by KEDA unless the document sets keda.enabled to false. "
            "Scale with keda.minReplicaCount/maxReplicaCount instead, or keep "
            f"keda.enabled false in any document that sets {path}",
            path=path,
            rule=RULE_KEDA_REPLICAS,
        )


def _same(before: object, after: object) -> bool:
    """Whether a leaf holds the same value, ``True`` and ``1`` counting as different."""
    return type(before) is type(after) and before == after


def _untagged(ref: str) -> bool:
    """Whether an image reference pins neither a tag nor a sha256 digest."""
    if _DIGEST_RE.search(ref):
        return False
    # A registry port also carries a colon, so the tag is read off the last segment.
    last = ref.split("@", 1)[0].rsplit("/", 1)[-1]
    return not last.partition(":")[2]


def resolve_mode(
    *,
    environment: str,
    rbac_class: str,
    protected: bool = False,
    auto_merge: bool = False,
) -> str:
    """'pr' for production posture / protected / governance, else 'direct'.

    PRs for production-controlling changes, direct-commit for low-risk - enforced at
    the git level (the standard). Production posture is anything DFE_ENGINE_ENV does not
    declare as dev (is_dev_posture), matching auto_merge.gate(). auto_merge=True
    (the solo/dev fast path) force-directs EVERYTHING - the caller is responsible
    for gating + loud warnings (see gitcrud/auto_merge.py).
    """
    if auto_merge:
        return "direct"
    if protected or rbac_class == "governance" or not is_dev_posture(environment):
        return "pr"
    return "direct"
