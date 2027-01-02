#  Project:      dfe-engine
#  File:         governance/actions.py
#  Purpose:      Defined-action store + atomic invoke (Governed Ops Tier-2)
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Curated defined actions: CRUD their YAML in gitops, and invoke them atomically.

An action bundles var changes behind one RBAC handle. Invoking applies ALL changes
in ONE commit (atomic - a protected-var violation fails the whole action), honours
the protected-var policy, and supports dry-run (returns the diff without writing).
The invoke result carries every document as the action leaves it, so the router
can hold an action to the guards a direct write to the same class meets. Preview
takes the same guard as a callable and reports its refusals for every value a param
can land: each enum map branch, each value of a bare enum, both bounds of a number.

A hunt or rule document an action leaves behind is validated as the hunts API
validates one, since the hunt runner compiles it straight off the deploy repo.
"""

import builtins
import copy
import functools
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

from pydantic import ValidationError
from scalo.logger import logger

from dfe_engine.appmgmt import contract, instances
from dfe_engine.appmgmt.appconfig import OverlayConflictError
from dfe_engine.appmgmt.catalogue import AppDescriptor
from dfe_engine.appmgmt.scaling import keda_by_default
from dfe_engine.gitcrud import GitCrud, ResourceNotFoundError, del_path, get_path, set_path
from dfe_engine.gitcrud.commit_policy import CommitPolicyError, added_violations
from dfe_engine.gitcrud.registry import UnknownResourceClassError
from dfe_engine.gitops.repo import GitopsPathEscapeError, PublishResult
from dfe_engine.hunts.checkpoint import TIMESTAMP_FIELD
from dfe_engine.hunts.customers import CUSTOMER_TENANT_IDS, ORG_LISTS
from dfe_engine.hunts.rule_compiler import detection_clause
from dfe_engine.hunts.rule_guard import refuse_rule_condition
from dfe_engine.hunts.rule_names import is_generated_hunt, rule_entries
from dfe_engine.hunts.rule_rewriter import RuleRewriter
from dfe_engine.hunts.validator import HuntValidator
from dfe_engine.packs.record import RECORD_CLASS
from dfe_engine.source.site_writes import SourceBoundError
from dfe_engine.yaml_utils import STORED_YAML_ERRORS

from .models import UNSET, ActionDef, VarChange, is_unset, param_ref
from .policies import PolicyStore, ProtectedVarError

ACTION_CLASS = "actions"
"""The gitops class action definitions are stored in."""

HUNT_CLASS = "hunts"
"""The gitops class the hunt runner reads hunt definitions from."""

RULE_CLASS = "rules"
"""The gitops class the hunt runner reads detection rules from."""

_HUNT_READ_KEYS = frozenset({"query", "customers", CUSTOMER_TENANT_IDS, ORG_LISTS})
"""The hunt keys deciding which orgs' rows it reads, which no action may set."""

CREDENTIAL_REFUSAL = (
    "an action definition is stored in the deploy repo's history, so it may not carry "
    "a credential: set credentials through the vars routes (PUT "
    "/api/v1/apps/{service}/{instance}/config or /api/v1/helm/files/{name}/vars/{path})"
)
"""Why a change that would store a credential is refused, in the words the caller reads."""

type ChangeGuard = Callable[[str, str, str, dict], str | None]
"""Takes a change's class, resource, path and the document the action leaves there.

Returns why invoke would refuse that change, or None where it would not.
"""

type Told = Callable[[str, str, str | Exception], str | None]
"""Takes a class, a resource and why a change there is refused.

Returns what the caller is told of it, or None to say nothing.
"""


@functools.cache
def _warn_stored_credential(name: str, targets: tuple[str, ...]) -> None:
    """Log once per process that a stored definition carries a credential.

    Cached on its arguments, so a definition read on every request warns once.
    ``_warn_stored_credential.cache_clear()`` lets it warn again.
    """
    logger.warning(
        "Action definition stores a credential; move it to the vars routes",
        action=name,
        changes=list(targets),
    )


class ActionForbiddenError(PermissionError):
    """Raised when an action tries to do something actions are not allowed to do."""


class CredentialInActionError(ValueError):
    """Raised when an action definition would store a credential in the deploy repo."""


class InvalidParamsError(ValueError):
    """Raised when supplied invoke params violate the action's declared constraints."""


def _field_path(loc: tuple[int | str, ...]) -> str:
    """A fault's place in a definition, a key that is no plain name left out."""
    return ".".join(
        str(p) if str(p).replace("-", "_").isidentifier() or isinstance(p, int) else "?"
        for p in loc
    )


class UnloadableActionError(ValueError):
    """Raised when a stored definition does not load, naming the fields at fault and no value."""

    def __init__(self, name: str, fault: ValidationError | None = None) -> None:
        # Only the check of the changes against the params names no field.
        errors = fault.errors() if fault else []
        fields = dict.fromkeys(_field_path(e["loc"]) or "changes" for e in errors)
        reason = (
            f"fix {', '.join(fields)} in its file" if fields else "its file is not a YAML mapping"
        )
        super().__init__(f"action '{name}' can't be loaded: {reason}")


class InvalidDocumentError(ValueError):
    """Raised when an action would leave a hunt or rule document the hunts API refuses."""


def _loaded(name: str, doc: dict) -> ActionDef:
    """The stored definition *doc* of the action *name*.

    Raises:
        UnloadableActionError: It is not a valid definition.
    """
    try:
        return ActionDef.model_validate(doc)
    except ValidationError as exc:
        raise UnloadableActionError(name, exc) from None


def resolve_params(
    action: ActionDef, params: dict[str, Any] | None, *, masked: Collection[str] = ()
) -> dict[str, Any]:
    """Validate supplied params against the declared constraints, applying defaults.

    Raises InvalidParamsError on an unknown name, a missing no-default param, or
    a value outside its closed constraint, which the error leaves out for a param in
    ``masked``. Returns the full resolved mapping.
    """
    given = dict(params or {})
    unknown = sorted(set(given) - set(action.params))
    if unknown:
        raise InvalidParamsError(f"unknown params: {', '.join(unknown)}")
    resolved: dict[str, Any] = {}
    for pname, spec in action.params.items():
        if pname in given:
            value = given[pname]
        elif spec.default is not None:
            value = spec.default
        else:
            raise InvalidParamsError(f"missing required param '{pname}'")
        try:
            resolved[pname] = spec.check(pname, value)
        except ValueError as exc:
            if pname in masked:
                raise InvalidParamsError(
                    f"param '{pname}' must be a value the action allows"
                ) from None
            raise InvalidParamsError(str(exc)) from exc
    return resolved


def _substitute(value: Any, resolved: dict[str, Any]) -> Any:
    """Whole-value substitution of a param reference. Literals pass through.

    The define-time model validator guarantees the reference resolves and any
    map covers every enum value, so lookups here cannot miss.
    """
    ref = param_ref(value)
    if ref is None:
        return value
    pname, mapping = ref
    pvalue = resolved[pname]
    return mapping[pvalue] if mapping is not None else pvalue


def _branches(action: ActionDef, value: Any) -> list[tuple[str, Any]]:
    """Each value a param reference can land, as (label, param value).

    A literal has none.

    An enum map yields each mapped value and a bare enum each of its values. A bare
    number yields its two bounds, because every refusal of a number shows at one: a
    member count and a hunt's buffer or lookback are refused below a threshold, and
    the KEDA ``replicaCount`` rule for every value but the stored one. The model
    refuses a number without both bounds, so there is always a pair.
    """
    ref = param_ref(value)
    if ref is None:
        return []
    pname, mapping = ref
    if mapping is not None:
        return [(f"map branch {key!r}", key) for key in mapping]
    spec = action.params[pname]
    if spec.type == "enum":
        return [(f"param {pname!r} = {v!r}", v) for v in spec.values or []]
    ends = [int(b) if spec.type == "int" else b for b in (spec.min, spec.max) if b is not None]
    return [(f"param {pname!r} = {end!r}", end) for end in ends]


def _apply(doc: dict, path: str, value: Any) -> None:
    """Set ``path`` to ``value``, or remove it for an unset marker.

    Removing a key leaves no empty map behind, so ``keda: {}`` does not outlive the
    only key it held. An absent path is a no-op.
    """
    if not is_unset(value):
        set_path(doc, path, value)
        return
    del_path(doc, path)
    parents = path.split(".")[:-1]
    for depth in range(len(parents), 0, -1):
        parent = get_path(doc, ".".join(parents[:depth]))
        if parent != {}:
            break
        del_path(doc, ".".join(parents[:depth]))


def hunt_as_written(doc: dict) -> dict:
    """A hunt document with each bare rule name as the mapping the hunts API writes."""
    rules = doc.get("rules")
    if not isinstance(rules, list):
        return doc
    entries = [{"rule_name": entry} if isinstance(entry, str) else entry for entry in rules]
    return {**doc, "rules": entries}


def _hunts_api() -> ModuleType:
    """The hunts routes, imported late because they are built on this package."""
    from dfe_engine.api.v1 import hunts

    return hunts


def _hunt_edit_refusal(name: str, stored: dict, doc: dict) -> str | None:
    """Why the hunts API's write could not turn ``stored`` into ``doc``, or None."""
    api = _hunts_api()
    changed = {key for key in {*stored, *doc} if stored.get(key) != doc.get(key)}
    engine_owned = sorted(changed - {"cron", "enabled"})
    if engine_owned and is_generated_hunt(name, stored):
        return (
            "it is written from rule feeds, so only its cron and enabled can change, "
            f"not {', '.join(engine_owned)}"
        )
    if "rules" in changed:
        written = rule_entries(hunt_as_written(doc).get("rules"))
        names = [entry["rule_name"] for entry in written]
        for entry, kept in zip(written, api._rules_keeping_entries(names, stored), strict=True):
            if any(entry.get(key) != kept.get(key) for key in ("orgs", "held")):
                return f"an action may not change which orgs rule '{entry['rule_name']}' reads"
    if "cron" in changed and stored:
        request = api.HuntWriteRequest
        try:
            request.__pydantic_validator__.validate_assignment(
                request.model_construct(), "cron", doc.get("cron")
            )
        except ValidationError:
            return "Invalid 'cron': give one expression, or a list of at least one"
    return None


def _masked(target: dict, path: str, value: Any) -> Any:
    """``value`` as a reader sees it at a credential ``path``.

    Its own credential fields are masked where it has them. Otherwise the path is
    what makes it a credential, and the whole value is masked.
    """
    shown = contract.shown_var(target, path, value)
    if shown != value or value is None or value == "":
        return shown
    return contract.REDACTED


def _mask_param(doc: dict, pname: str) -> None:
    """Mask an enum param whose values are credentials, keeping every map on it valid.

    Each value gets its own placeholder, so a map keyed on the param still covers
    exactly its values and the definition still loads.
    """
    spec = (doc.get("params") or {}).get(pname)
    if not isinstance(spec, dict) or not isinstance(spec.get("values"), list):
        return
    table = {value: f"{contract.REDACTED}{i}" for i, value in enumerate(spec["values"])}
    spec["values"] = [table[value] for value in spec["values"]]
    if spec.get("default") in table:
        spec["default"] = table[spec["default"]]
    for change in doc.get("changes") or ():
        ref = param_ref(change.get("value"))
        if ref is not None and ref[0] == pname and ref[1] is not None:
            change["value"] = {
                "$param": pname,
                "map": {table.get(key, key): item for key, item in ref[1].items()},
            }


def _whole_reason(_cls: str, _name: str, reason: str | Exception) -> str:
    return str(reason)


def _report(errors: list[str], where: str, reason: str | None) -> None:
    """Add ``reason`` to ``errors`` once, unless the caller is not to be told."""
    if reason is not None and f"{where}: {reason}" not in errors:
        errors.append(f"{where}: {reason}")


def _read_scope_refusal(change: VarChange) -> str | None:
    """Why ``change`` may not run for changing what a hunt reads, or None where it doesn't."""
    if change.cls != HUNT_CLASS or change.path.split(".", 1)[0] not in _HUNT_READ_KEYS:
        return None
    return f"an action may not change what hunt {change.name} reads: edit the hunt itself"


@dataclass
class InvokeResult:
    """Outcome of invoking an action."""

    dry_run: bool
    changed: bool
    commit_sha: str | None
    diff: list[dict[str, Any]] = field(default_factory=list)
    documents: dict[tuple[str, str], dict] = field(default_factory=dict)
    """Each resource as the whole action leaves it, keyed by (class, name).

    For a caller that guards a class on the end state, as a write to it directly
    is guarded. Credentials are not masked here, so it never reaches a response.
    """
    branch: str | None = None
    """The review branch the write is on, None when it went to main."""


class ActionStore:
    """CRUD defined actions (gitops ``actions`` class) and invoke them."""

    def __init__(
        self,
        crud: GitCrud,
        *,
        lookup_databases: Collection[str] = (),
        instance_ceiling: Callable[[AppDescriptor], int | None] | None = None,
    ) -> None:
        """Keep the deploy-repo client and what its checks need.

        Args:
            crud: The deploy-repo client.
            lookup_databases: The databases a rule may look values up in.
            instance_ceiling: How many deployments of an app this deployment can run,
                None meaning unbounded, as the instance API reads it.
        """
        self._crud = crud
        self._lookup_databases = tuple(lookup_databases)
        self._instance_ceiling = instance_ceiling or (lambda _app: None)

    def list(self) -> builtins.list[str]:
        """List the stored action definitions by name."""
        return self._crud.list(ACTION_CLASS)

    def _stored(self, name: str) -> dict:
        try:
            return self._crud.get(ACTION_CLASS, name)
        except CommitPolicyError, GitopsPathEscapeError:
            raise  # a name gitcrud refuses, not a damaged file
        except STORED_YAML_ERRORS:
            raise UnloadableActionError(name) from None

    def get(self, name: str) -> ActionDef:
        """The stored definition as written, credentials included: for invoking it.

        Raises:
            UnloadableActionError: It is not a valid definition.
        """
        return _loaded(name, self._stored(name))

    def get_shown(self, name: str) -> ActionDef:
        """The stored definition for a reader, any credential it carries masked."""
        return ActionDef.model_validate(self.shown_doc(name))

    @staticmethod
    def _new_document(cls: str, name: str) -> dict:
        """The document a change creates where there is none yet.

        A catalogued app's overlay starts with the ``deploy`` block, because a values
        file without one yields no Argo Application and the change would land nowhere.
        """
        app = instances.parse_overlay_name(name) if cls == instances.HELMVARS_CLASS else None
        return instances.initial_overlay(app) if app else {}

    def _creation_refusal(self, cls: str, name: str) -> str | None:
        """Why a change may not create the overlay it names, or None where it may.

        A new app overlay deploys an instance, so it meets the checks the instance API
        applies: the app's multiplicity and this deployment's ceiling. An instance that
        follows a source is created by that source's deploy and by nothing else.
        """
        app = instances.parse_overlay_name(name) if cls == instances.HELMVARS_CLASS else None
        if app is None:
            return None
        allowed, reason = instances.additional_instance_allowed(
            self._crud, app, self._instance_ceiling(app.descriptor)
        )
        if not allowed:
            return f"{cls}/{name} does not exist and may not be created: {reason}"
        if app.descriptor.source_bound or app.descriptor.routing_is_per_instance:
            return (
                f"{cls}/{name} does not exist and may not be created by an action: "
                f"{app.service} instances follow their source, and the source deploy creates them"
            )
        return None

    def _target(self, change: VarChange) -> dict:
        """The document a change writes into, or the one it would create."""
        try:
            return self._crud.get(change.cls, change.name)
        except ResourceNotFoundError:
            return self._new_document(change.cls, change.name)
        except UnknownResourceClassError:
            return {}
        except CommitPolicyError, GitopsPathEscapeError:
            raise
        except STORED_YAML_ERRORS:
            # A damaged file leaves a credential to be judged by its path and value.
            return {}

    def _loads(self, cls: str, name: str) -> bool:
        """Whether the target is a known class with no damaged file."""
        try:
            self._crud.get(cls, name)
        except ResourceNotFoundError:
            return True
        except (UnknownResourceClassError, *STORED_YAML_ERRORS):
            return False
        return True

    def _credential_change(self, action: ActionDef, change: VarChange) -> bool:
        """Whether ``change`` would store a credential, by its path or by any value it can take."""
        target = self._target(change)
        ref = param_ref(change.value)
        if ref is None:
            candidates = [change.value]
        elif ref[1] is not None:
            candidates = list(ref[1].values())
        else:
            # A number has no values to judge.
            candidates = action.params[ref[0]].values or []
        # A toggle stores no credential wherever it sits, and an unset stores no value at all,
        # so only the path of anything else is judged.
        carries_no_value = [isinstance(v, bool) or is_unset(v) for v in candidates]
        if not (candidates and all(carries_no_value)) and contract.credential_var(
            target, change.path
        ):
            return True
        return any(
            contract.credential_var(target, change.path, v) for v in candidates if not is_unset(v)
        )

    def credential_changes(self, action: ActionDef) -> builtins.list[str]:
        """Each change of ``action`` that would store a credential, as ``cls/name:path``."""
        return [
            f"{ch.cls}/{ch.name}:{ch.path}"
            for ch in action.changes
            if self._credential_change(action, ch)
        ]

    def masked_params(self, action: ActionDef) -> frozenset[str]:
        """The params of ``action`` whose own value lands on a path every read masks."""
        refs = [param_ref(ch.value) for ch in action.changes if self._credential_change(action, ch)]
        # Behind a map the secret is the mapped value, and the param is only its label.
        return frozenset(ref[0] for ref in refs if ref is not None and ref[1] is None)

    def refuse_credentials(self, action: ActionDef) -> None:
        """Raise :class:`CredentialInActionError` where ``action`` would store one.

        Raises:
            CredentialInActionError: A change targets a credential.
        """
        found = self.credential_changes(action)
        if found:
            raise CredentialInActionError(
                f"action {action.name!r} changes {', '.join(found)}: {CREDENTIAL_REFUSAL}"
            )

    def refuse_read_scope(self, action: ActionDef) -> None:
        """Raise :class:`ActionForbiddenError` where ``action`` changes what a hunt reads."""
        for change in action.changes:
            refusal = _read_scope_refusal(change)
            if refusal is not None:
                raise ActionForbiddenError(f"{change.cls}/{change.name}:{change.path}: {refusal}")

    def shown_doc(self, name: str) -> dict:
        """A stored definition with every credential it carries masked.

        A definition stored before credentials were refused still invokes with
        what it holds. Only what is read back is masked, and each such definition
        is logged once so an operator can move it to the vars routes.

        Raises:
            UnloadableActionError: It is not a valid definition, so no change in it
                can be judged.
        """
        doc = self._stored(name)
        action = _loaded(name, doc)
        flagged = [i for i, ch in enumerate(action.changes) if self._credential_change(action, ch)]
        if not flagged:
            return doc
        _warn_stored_credential(
            name, tuple(f"{action.changes[i].cls}/{action.changes[i].name}" for i in flagged)
        )
        shown = copy.deepcopy(doc)
        masked_params: set[str] = set()
        for i in flagged:
            change = action.changes[i]
            target = self._target(change)
            ref = param_ref(change.value)
            if ref is None:
                shown["changes"][i]["value"] = _masked(target, change.path, change.value)
            elif ref[1] is not None:
                shown["changes"][i]["value"] = {
                    "$param": ref[0],
                    "map": {
                        k: v if is_unset(v) else _masked(target, change.path, v)
                        for k, v in ref[1].items()
                    },
                }
            else:
                masked_params.add(ref[0])
        for pname in masked_params:
            _mask_param(shown, pname)
        return shown

    def save(self, action: ActionDef, actor: str, branch: str = "") -> PublishResult:
        """Commit an action definition to the deploy repo, replacing any of the same name."""
        return self._crud.put(
            ACTION_CLASS,
            action.name,
            action.model_dump(),
            actor,
            message=f"action({action.name}): define by {actor}",
            branch=branch,
        )

    def delete(self, name: str, actor: str, branch: str = "") -> PublishResult:
        """Remove an action definition from the deploy repo."""
        return self._crud.delete(ACTION_CLASS, name, actor, branch=branch)

    def _walk(
        self,
        action: ActionDef,
        *,
        policy: PolicyStore | None,
        override: bool,
        collect: bool,
        resolved: dict[str, Any] | None = None,
        told: Told = _whole_reason,
    ) -> tuple[dict[tuple[str, str], dict], builtins.list[dict[str, Any]], builtins.list[str]]:
        """Resolve an action's changes into (docs, diff, errors).

        collect=False is the invoke path: the first violation raises, keeping the
        action atomic. collect=True is the validate path: every violation is
        reported in one pass so an author fixes the lot in one round trip.
        ``told`` words each reason taken from a stored document for the caller. On the
        invoke path a commit-policy, credential or creation reason it rewords raises
        :class:`ActionForbiddenError`, because the error's own type gives the reason.
        ``resolved`` carries the checked param values. Substitution happens
        BEFORE commit-policy validation so the resolved literal is what gets
        validated.

        The commit-policy value rules run over each document once every change has
        landed in it, as the direct path does: an action that disables KEDA may set
        replicaCount in the same invoke, and one that re-enables KEDA over a stored
        replicaCount is refused. Only a violation the action adds is refused, again
        as on the direct path.

        A hunt or rule document is then validated whole, as the hunts API
        validates one it writes, and a hunt may change only as that API's write
        can change it. A document that fails is refused with the reason.
        """
        docs: dict[tuple[str, str], dict] = {}
        stored: dict[tuple[str, str], dict] = {}
        diff: list[dict[str, Any]] = []
        errors: list[str] = []

        def refuse(exc: Exception, key: tuple[str, str], where: str) -> None:
            reason = told(*key, str(exc))
            if collect:
                _report(errors, where, reason)
            elif reason == str(exc):
                raise exc
            else:
                raise ActionForbiddenError(f"{where}: {reason}")

        for ch in action.changes:
            value = _substitute(ch.value, resolved or {})
            try:
                # Security: actions are for operational dials, NOT RBAC. An action
                # that could write the governance class is a privilege-escalation
                # path, so forbid it outright - RBAC changes go through admin
                # Tier-1 only.
                if self._crud.resource_class(ch.cls).rbac_prefix == "governance":
                    raise ActionForbiddenError(
                        f"action '{action.name}' may not change the governance class ({ch.cls})"
                    )
                if ch.cls == RECORD_CLASS:
                    raise ActionForbiddenError(
                        f"action '{action.name}' may not change an install record: "
                        "update the pack instead"
                    )
                read_scope = _read_scope_refusal(ch)
                if read_scope is not None:
                    raise ActionForbiddenError(read_scope)
                if policy is not None:
                    # Atomic: a protected-var violation aborts the WHOLE action.
                    policy.enforce(ch.cls, ch.name, ch.path, override=override)
            except (
                UnknownResourceClassError,
                ActionForbiddenError,
                ProtectedVarError,
            ) as exc:
                unknown = isinstance(exc, UnknownResourceClassError)
                msg = f"unknown resource class '{ch.cls}'" if unknown else str(exc)
                if not collect:
                    if unknown:
                        raise ActionForbiddenError(msg) from None
                    raise
                errors.append(f"{ch.cls}/{ch.name}:{ch.path}: {msg}")
                continue
            key = (ch.cls, ch.name)
            if key not in docs:
                try:
                    docs[key] = self._crud.get(ch.cls, ch.name)
                except ResourceNotFoundError:
                    if is_unset(value):
                        # Nothing is stored there to remove, and removing it must not create the file.
                        diff.append(
                            {
                                "cls": ch.cls,
                                "name": ch.name,
                                "path": ch.path,
                                "old": None,
                                "new": UNSET,
                            }
                        )
                        continue
                    refusal = self._creation_refusal(ch.cls, ch.name)
                    if refusal is not None:
                        refused = ActionForbiddenError(refusal)
                        refuse(refused, key, f"{ch.cls}/{ch.name}:{ch.path}")
                        continue
                    docs[key] = self._new_document(ch.cls, ch.name)
                except CommitPolicyError, GitopsPathEscapeError:
                    raise
                except STORED_YAML_ERRORS:
                    if not collect:
                        raise
                    _report(errors, f"{ch.cls}/{ch.name}", "its file can't be read")
                    continue
                stored[key] = copy.deepcopy(docs[key])
            doc = docs[key]
            # A value copied from a masked listing keeps the credential stored there.
            try:
                if not is_unset(value):
                    value = contract.restore_masked_at(doc, ch.path, value)
            except contract.MaskedValueError as exc:
                refuse(exc, key, f"{ch.cls}/{ch.name}:{ch.path}")
                continue
            # The diff is returned to the caller, so a credential in it is masked.
            diff.append(
                {
                    "cls": ch.cls,
                    "name": ch.name,
                    "path": ch.path,
                    "old": contract.shown_var(doc, ch.path, get_path(doc, ch.path)),
                    "new": UNSET if is_unset(value) else contract.shown_var(doc, ch.path, value),
                }
            )
            _apply(doc, ch.path, value)
        new_rules = {name for cls, name in docs if cls == RULE_CLASS}
        for (cls, name), doc in docs.items():
            added = added_violations(
                stored[(cls, name)], doc, keda_by_default=keda_by_default(cls, name)
            )
            for violation in added:
                refuse(violation, (cls, name), f"{cls}/{name}")
            refusal = self._document_refusal(cls, name, doc, new_rules)
            if refusal is not None:
                reason = told(cls, name, refusal)
                if not collect:
                    raise InvalidDocumentError(f"{cls}/{name}: {reason}")
                _report(errors, f"{cls}/{name}", reason)
        return docs, diff, errors

    def _document_refusal(
        self, cls: str, name: str, doc: dict, new_rules: Collection[str] = ()
    ) -> str | Exception | None:
        """Why ``doc`` would be refused at write, or None.

        The hunts API's checks for a hunt or a rule, and the class's own write check
        for any class, such as a null an app's parser refuses in an instance overlay. That
        check's own error is returned, for ``told`` to word by its type.
        """
        try:
            self._crud.check(cls, name, doc)
        except (contract.RefusedConfigError, OverlayConflictError, SourceBoundError) as exc:
            return exc
        try:
            if cls == HUNT_CLASS:
                try:
                    stored = self._crud.get(cls, name)
                except ResourceNotFoundError:
                    stored = {}
                checkpoint = doc.get("checkpoint_timestamp_field") or TIMESTAMP_FIELD
                HuntValidator.validate_hunt_configuration(
                    hunt_as_written(doc),
                    self.rules_dir,
                    checkpoint,
                    hunt_id=name,
                    held_rules={*_hunts_api()._held_rules(stored), *new_rules},
                )
                return _hunt_edit_refusal(name, stored, doc)
            elif cls == RULE_CLASS:
                return self._rule_refusal(name, doc)
        except ValueError as exc:
            return str(exc)
        except (AttributeError, TypeError) as exc:
            # The validator reads the shape the API writes. Any other shape is refused, not a 500.
            return f"it is not a {cls} document the hunts API writes ({type(exc).__name__}: {exc})"
        return None

    def _rule_refusal(self, name: str, doc: dict) -> str | None:
        """Why the runner could not safely run the rule ``doc``, or None."""
        rewriter = RuleRewriter()
        where, source_db, source_table = detection_clause(doc, rewriter)
        source = {"source_db": source_db, "source_table": source_table}
        HuntValidator.validate_rule_source(
            {**doc, **{key: value for key, value in source.items() if value}}, "the rule"
        )
        if where:
            # The runner compiles this unchecked, so it meets the rules API's check here.
            return refuse_rule_condition(where, lookup_databases=self._lookup_databases)
        try:
            stored = self._crud.get(RULE_CLASS, name)
        except ResourceNotFoundError:
            stored = None
        if stored is None or detection_clause(stored, rewriter)[0]:
            return "it would have no detection condition, so the runner could not run it"
        return None

    @property
    def rules_dir(self) -> Path:
        """The deploy-repo directory the hunt runner reads rule files from."""
        return self._crud.repo_path / self._crud.resource_class(RULE_CLASS).directory

    def preview(
        self,
        action: ActionDef,
        *,
        policy: PolicyStore | None = None,
        override: bool = False,
        guard: ChangeGuard | None = None,
        told: Told = _whole_reason,
    ) -> tuple[builtins.list[dict[str, Any]], builtins.list[str]]:
        """Validate an UNSAVED action definition. Nothing is written.

        Returns (diff, errors): the diff the action would apply, plus every
        violation found - unknown class, governance-class target, commit-policy
        ban, protected var without override, a credential, a hunt or rule document
        the hunts API would refuse, and each refusal of ``guard``. Params resolve
        to their default or representative value (closed constraints make one
        always available), so a definition validates without a caller-supplied
        invocation - and every other value a param can land is checked in the
        document it lands in, by the commit policy, the hunts API's document check
        and ``guard``: each enum map BRANCH, each value of a bare enum, both bounds
        of a bare number. No detent or range end can hide a refusal until invoke time.

        Args:
            action: The definition to check.
            policy: The protected-var policy store. None checks no locks.
            override: Whether the caller holds the grant that lifts a lock.
            guard: The check invoke runs on each change against the document the
                whole action leaves. None runs none.
            told: Words a reason taken from a stored document for the caller, or None
                to leave it out. ``guard`` words its own.

        Returns:
            The would-be diff and every violation, each naming the change it refuses.
        """
        representatives = {n: s.representative() for n, s in action.params.items()}
        docs, diff, errors = self._walk(
            action,
            policy=policy,
            override=override,
            collect=True,
            resolved=representatives,
            told=told,
        )
        walked = set(errors)
        new_rules = {name for cls, name in docs if cls == RULE_CLASS}
        for ch in action.changes:
            where = f"{ch.cls}/{ch.name}:{ch.path}"
            key = (ch.cls, ch.name)
            landed = docs.get(key)
            if landed is None:
                if not self._loads(*key):
                    continue
                landed = self._target(ch)
            refusal = guard(ch.cls, ch.name, ch.path, landed) if guard is not None else None
            # Two changes to one path leave one document, so invoke refuses it once.
            if refusal is not None and f"{where}: {refusal}" not in errors:
                errors.append(f"{where}: {refusal}")
            ref = param_ref(ch.value)
            if ref is None:
                continue
            # Invoke judges a value against the stored document. A branch adds only what landed lacks.
            stored = self._target(ch)
            default = keda_by_default(ch.cls, ch.name)
            shown = {str(v) for v in added_violations(stored, landed, keda_by_default=default)}
            landed_document = self._document_refusal(ch.cls, ch.name, landed, new_rules)
            for label, choice in _branches(action, ch.value):
                chosen, _, met = self._walk(
                    action,
                    policy=policy,
                    override=override,
                    collect=True,
                    resolved={**representatives, ref[0]: choice},
                    told=told,
                )
                # A refused change never reaches the document the checks below read.
                for error in met:
                    if error.startswith(f"{where}: ") and error not in walked:
                        _report(errors, f"{where}: {label}", error.removeprefix(f"{where}: "))
                branch = chosen.get(key, landed)
                for violation in added_violations(stored, branch, keda_by_default=default):
                    if str(violation) not in shown:
                        reason = told(ch.cls, ch.name, str(violation))
                        _report(errors, f"{where}: {label}", reason)
                branch_document = self._document_refusal(ch.cls, ch.name, branch, new_rules)
                if branch_document is not None and str(branch_document) != str(landed_document):
                    reason = told(ch.cls, ch.name, branch_document)
                    _report(errors, f"{where}: {label}", reason)
                if guard is None:
                    continue
                branch_refusal = guard(ch.cls, ch.name, ch.path, branch)
                if branch_refusal is not None and branch_refusal != refusal:
                    errors.append(f"{where}: {label}: {branch_refusal}")
        errors.extend(f"{found}: {CREDENTIAL_REFUSAL}" for found in self.credential_changes(action))
        return diff, errors

    def invoke(
        self,
        name: str,
        actor: str,
        *,
        params: dict[str, Any] | None = None,
        policy: PolicyStore | None = None,
        dry_run: bool = False,
        override: bool = False,
        branch: str = "",
        told: Told = _whole_reason,
        base_revision: str | None = None,
    ) -> InvokeResult:
        """Apply all of an action's changes atomically (or preview with dry_run).

        ``params`` are checked against the action's declared constraints
        (InvalidParamsError on violation) and substituted into change values
        before any validation or write. ``told`` words a reason taken from a stored
        document for the caller. ``base_revision`` is the head the caller judged the
        action at, and unset is the head this call reads it at.

        Raises:
            ConcurrencyConflictError: The head moved off that revision, so nothing is written.
        """
        base = base_revision or self._crud.head_revision()
        action = self.get(name)
        resolved = resolve_params(action, params, masked=self.masked_params(action))
        docs, diff, _ = self._walk(
            action,
            policy=policy,
            override=override,
            collect=False,
            resolved=resolved,
            told=told,
        )

        if dry_run:
            return InvokeResult(
                dry_run=True, changed=False, commit_sha=None, diff=diff, documents=docs
            )

        items = [(cls, nm, doc) for (cls, nm), doc in docs.items()]
        res = self._crud.put_many(
            items,
            actor,
            f"action({action.name}): invoke by {actor}",
            branch=branch,
            base_revision=base,
        )
        return InvokeResult(
            dry_run=False,
            changed=res.changed,
            commit_sha=res.commit_sha,
            diff=diff,
            documents=docs,
            branch=res.branch,
        )
