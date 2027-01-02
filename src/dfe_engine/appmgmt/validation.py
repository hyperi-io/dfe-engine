#  Project:      dfe-engine
#  File:         appmgmt/validation.py
#  Purpose:      Syntax validation for authored transform files
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Check an authored transform before it reaches the deploy repo.

dfe-transform-vrl compiles every VRL program at startup and hard-fails on one it
cannot compile, so an editor with no syntax check writes a crashloop into git.

The VRL backend is ``vectordotdev``, which is imported INSIDE the call and never at
module scope: it links against compiled Vector artifacts that a deployment need not
have, and dfe-engine has to start without it. An absent or broken backend reports
``unavailable`` rather than raising, so validation can never be the reason a save
fails when the checker itself is the thing that is missing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum

from dfe_engine.yaml_utils import STORED_YAML_ERRORS, yaml_load_string

from .catalogue import ConsumedFileSet


class ValidationStatus(StrEnum):
    """Outcome of a validation attempt."""

    VALID = "valid"
    INVALID = "invalid"

    UNAVAILABLE = "unavailable"
    """No backend could answer. The content was not checked."""

    DISABLED = "disabled"
    """Validation is switched off for this deployment."""


@dataclass(frozen=True, slots=True)
class ValidationResult:
    """What a validator concluded about one file."""

    status: ValidationStatus
    backend: str = ""
    message: str = ""
    errors: tuple[str, ...] = field(default_factory=tuple)
    refused: bool = False
    """The content was refused on policy, so the write stops whether or not syntax checks block."""

    @property
    def blocks_write(self) -> bool:
        """Whether this outcome should stop the file being committed."""
        return self.status is ValidationStatus.INVALID


# VRL functions that reach outside the event: the pod's environment (which holds the
# Kafka credential) and the network. dfe-transform-vrl ships them switched on.
_HOST_FUNCTIONS = {
    "get_env_var": "reads the pod environment",
    "get_secret": "reads a secret the host holds",
    "http_request": "sends requests to another host",
    "dns_lookup": "queries DNS",
    "reverse_dns": "queries DNS",
}
_HOST_CALL_RE = re.compile(rf"\b({'|'.join(_HOST_FUNCTIONS)})\s*!?\s*\(")
_VRL_LITERAL_OPENERS = "\"'"


def _mask_vrl_literals(content: str) -> str:
    """The program with comments and the inside of string literals blanked, line breaks kept.

    A function name in a string or a comment is data, so it is not a call.
    """
    out: list[str] = []
    i, size = 0, len(content)
    while i < size:
        ch = content[i]
        if ch == "#":
            while i < size and content[i] != "\n":
                out.append(" ")
                i += 1
            continue
        if ch in _VRL_LITERAL_OPENERS:
            # A raw string (s'..', r'..', t'..') has no escapes, a plain double-quoted one has.
            raw = ch == "'"
            out.append(ch)
            i += 1
            while i < size and content[i] != ch:
                if content[i] == "\\" and not raw and i + 1 < size:
                    out.append("  ")
                    i += 2
                    continue
                out.append("\n" if content[i] == "\n" else " ")
                i += 1
            if i < size:
                out.append(ch)
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def vrl_host_function_calls(content: str) -> tuple[str, ...]:
    """Each call to a VRL function that reaches the pod environment or the network, with its line."""
    masked = _mask_vrl_literals(content)
    return tuple(
        f"line {masked.count(chr(10), 0, found.start()) + 1}: {found.group(1)}() "
        f"{_HOST_FUNCTIONS[found.group(1)]}"
        for found in _HOST_CALL_RE.finditer(masked)
    )


def _refuse_host_functions(content: str) -> ValidationResult | None:
    """A refusal naming each host-reaching call in the program, or None when it has none."""
    calls = vrl_host_function_calls(content)
    if not calls:
        return None
    return ValidationResult(
        status=ValidationStatus.INVALID,
        backend="vrl-functions",
        message="a VRL transform may not call functions that reach the host: " + "; ".join(calls),
        errors=calls,
        refused=True,
    )


def _validate_vrl(content: str) -> ValidationResult:
    """Compile-check a VRL program through vectordotdev, if it is installed."""
    try:
        from vectordotdev import vrl_check  # ty: ignore[import-not-found]
    except ImportError as exc:
        return ValidationResult(
            status=ValidationStatus.UNAVAILABLE,
            backend="vectordotdev",
            message=f"vectordotdev is not installed: {exc}",
        )

    try:
        outcome = vrl_check(content)
    except ImportError as exc:
        # vectordotdev ships stubs that raise ImportError when its compiled
        # bindings are absent, so the package importing is not proof it can run.
        return ValidationResult(
            status=ValidationStatus.UNAVAILABLE,
            backend="vectordotdev",
            message=f"vectordotdev bindings are unavailable: {exc}",
        )
    except Exception as exc:
        return ValidationResult(
            status=ValidationStatus.UNAVAILABLE,
            backend="vectordotdev",
            message=f"vectordotdev failed to run: {exc}",
        )

    return _interpret_vrl(outcome)


def _interpret_vrl(outcome: object) -> ValidationResult:
    """Map vectordotdev's answer onto a result without assuming its exact shape.

    The binding is being reworked, so accept a bool, a (ok, errors) pair or a
    mapping, and report ``unavailable`` for anything else rather than guessing.
    """
    backend = "vectordotdev"
    if isinstance(outcome, bool):
        return ValidationResult(
            status=ValidationStatus.VALID if outcome else ValidationStatus.INVALID,
            backend=backend,
            message="" if outcome else "VRL did not compile",
        )
    if isinstance(outcome, dict):
        ok = bool(outcome.get("ok", outcome.get("valid", False)))
        raw = outcome.get("errors") or ([] if ok else [str(outcome.get("error", ""))])
        errors = tuple(str(e) for e in raw if str(e))
        return ValidationResult(
            status=ValidationStatus.VALID if ok else ValidationStatus.INVALID,
            backend=backend,
            message="" if ok else "; ".join(errors) or "VRL did not compile",
            errors=errors,
        )
    if isinstance(outcome, tuple) and len(outcome) == 2:
        ok, raw = outcome
        errors = tuple(str(e) for e in (raw or ()) if str(e))
        return ValidationResult(
            status=ValidationStatus.VALID if ok else ValidationStatus.INVALID,
            backend=backend,
            message="" if ok else "; ".join(errors) or "VRL did not compile",
            errors=errors,
        )
    return ValidationResult(
        status=ValidationStatus.UNAVAILABLE,
        backend=backend,
        message=f"unrecognised vectordotdev result: {type(outcome).__name__}",
    )


def _validate_vector_yaml(content: str) -> ValidationResult:
    """Check a Vector transform file has the shape dfe-transform-vector loads.

    That shape is Vector's own: a ``transforms`` map of named components, each
    declaring a ``type``. A file missing it loads no components at all, and the
    supervisor turns the failed assembly into a rolled-back reload rather than a
    visible error - so it is worth catching before the write.

    Only the structure is checked here. Whether the type exists and its options
    are valid is Vector's own answer, and needs Vector to give it.
    """
    try:
        parsed = yaml_load_string(content)
    except STORED_YAML_ERRORS as exc:
        return ValidationResult(
            status=ValidationStatus.INVALID,
            backend="yaml",
            message=f"not valid YAML: {exc}",
            errors=(str(exc),),
        )
    if not isinstance(parsed, dict):
        return ValidationResult(
            status=ValidationStatus.INVALID,
            backend="yaml",
            message="a Vector transform file must be a mapping",
        )
    components = parsed.get("transforms")
    if not isinstance(components, dict) or not components:
        return ValidationResult(
            status=ValidationStatus.INVALID,
            backend="yaml",
            message="a Vector transform file must declare a 'transforms' mapping of "
            "named components",
        )
    errors = tuple(
        f"transform {name!r} declares no 'type'"
        for name, component in components.items()
        if not isinstance(component, dict) or not str(component.get("type", "")).strip()
    )
    if errors:
        return ValidationResult(
            status=ValidationStatus.INVALID,
            backend="yaml",
            message="; ".join(errors),
            errors=errors,
        )
    return ValidationResult(status=ValidationStatus.VALID, backend="yaml")


_BACKENDS = {
    "vrl": _validate_vrl,
    "yaml": _validate_vector_yaml,
}


def validate_language(
    language: str, content: str, *, enabled: bool, allow_host_functions: bool = False
) -> ValidationResult:
    """Validate content written in a language.

    ``enabled`` is the deployment's switch. Off returns ``disabled`` rather than
    silently passing, so a caller can tell "checked and fine" from "not checked".
    A language with no registered backend reports ``unavailable``.

    A VRL program calling a function that reaches the host is refused whether or not
    syntax checking is enabled, unless ``allow_host_functions`` lifts it.
    """
    if language == "vrl" and not allow_host_functions:
        refusal = _refuse_host_functions(content)
        if refusal is not None:
            return refusal
    if not enabled:
        return ValidationResult(status=ValidationStatus.DISABLED)
    backend = _BACKENDS.get(language)
    if backend is None:
        return ValidationResult(
            status=ValidationStatus.UNAVAILABLE,
            message=f"no validator for {language!r}",
        )
    return backend(content)


def validate(
    file_set: ConsumedFileSet, content: str, *, enabled: bool, allow_host_functions: bool = False
) -> ValidationResult:
    """Validate content for the app that will consume it."""
    return validate_language(
        file_set.language, content, enabled=enabled, allow_host_functions=allow_host_functions
    )
