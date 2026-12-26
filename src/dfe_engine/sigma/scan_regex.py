#  Project:      dfe-engine
#  File:         sigma/scan_regex.py
#  Purpose:      Rewrite a rule's regular expression for ClickHouse's many-pattern scan
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Decide which regular expressions ClickHouse's many-pattern scan can look for.

``match()`` runs RE2 and ``multiMatchAllIndices()`` runs Vectorscan, and the two read some
patterns differently. The scan only finds the events worth a ``match()``, so it may hit too
often and must never miss one. What Vectorscan can't take is loosened, never tightened, and
a pattern holding anything not listed here gets no scan.
"""

import re
from dataclasses import dataclass
from typing import NamedTuple

import re2

_MOST_STATES = 500
"""Vectorscan refuses a pattern past its state limit, which would fail the whole query."""
_WIDE = 7
"""The states of a set that takes a character outside ASCII, which are counted by byte."""
_MOST_REPEATS = 50
"""ClickHouse refuses a longer counted repeat in a scan."""
_MOST_COPIED = 60
"""Past this a repeated group is scanned for as one or more of itself."""
_COUNTED = re.compile(r"\{\s*(\d+)\s*(?:,\s*(\d*)\s*)?\}")

_FLAGS = re.compile(r"(?:\(\?[is]*(?:-s)?\))*")
_MEMBER = r"\\[^A-Za-z0-9\s]|\\[dwstnrf]|[^\[\]\\]"
_TOKEN = re.compile(
    rf"""
      (?P<open>\((?:\?:)?)
    | (?P<close>\))
    | (?P<either>\|)
    | (?P<start>\^)
    | (?P<edge>\$|\\[bB])
    | (?P<repeat>(?:[*+?]|\{{(?P<low>\d+)(?P<comma>,(?P<high>\d*))?\}})\??)
    | (?P<atom>
          \[\^?(?:{_MEMBER})+\]
        | \\[^A-Za-z0-9\s]
        | \\[dDwWsStnrf]
        | [^\\\[(){{}}*+?|^$]
      )
    """,
    re.VERBOSE | re.ASCII,
)
_NEGATED = re.compile(r"\[\^|\\[DWS]")
"""A set by what it leaves out, which ClickHouse before 26.12 matches too freely."""
_NO_SPACE = r"[^\t\n\f\r ]"
_SET_MEMBER = re.compile(r"\\[^A-Za-z0-9\s]|\\[a-zA-Z]|.", re.DOTALL)
_KINDS = {
    r"\s": r"\t\n\f\r ",
    r"\S": r"\S\x0b",
    **{kind: kind for kind in (r"\d", r"\D", r"\w", r"\W")},
}
"""The classes a set may hold. Vectorscan counts a vertical tab as a space and RE2 doesn't."""
_FOLDS_TO_ASCII = "\u017f\u212a"
"""The long s and the Kelvin sign, which RE2 takes for s and k when case is ignored."""


def has_cased_letter_outside_ascii(text: str) -> bool:
    """Whether *text* holds a letter whose case Vectorscan and ClickHouse may fold apart."""
    return any(not c.isascii() and (c.lower() != c or c.upper() != c) for c in text)


@dataclass(slots=True)
class _Group:
    """What has been read of a group so far.

    Attributes:
        size: Its states.
        begun: Whether something in the pattern comes before the next token.
        opened_begun: Whether something came before the group.
        starts: Whether it holds a ``^``.
    """

    size: int = 0
    begun: bool = False
    opened_begun: bool = False
    starts: bool = False


class Scan(NamedTuple):
    """A pattern for the scan.

    Attributes:
        pattern: The pattern.
        exact: Whether it finds just what ``match()`` does.
        holds: The longest text every match holds, in small letters, or nothing.
    """

    pattern: str
    exact: bool
    holds: str


def scan_pattern(pattern: str) -> Scan | None:
    r"""Return a pattern for the scan that finds *pattern* wherever ``match()`` does.

    Args:
        pattern: A valid RE2 pattern.

    Returns:
        What to scan for, or None when there is none or it would find every event. An
        exact scan is exact on valid UTF-8.
    """
    flags = _FLAGS.match(pattern)
    at = flags.end() if flags else 0
    written = [pattern[:at]]
    caseless = "i" in pattern[:at]
    if "\0" in pattern or (caseless and has_cased_letter_outside_ascii(pattern)):
        return None
    group = _Group()
    outer: list[_Group] = []
    last: int | None = None
    exact = single = True
    runs, either = [""], False
    while at < len(pattern):
        token = _TOKEN.match(pattern, at)
        if token is None:
            return None
        text, before, last = token[0], last, None
        if token["open"]:
            runs.append("")
            outer.append(group)
            group = _Group(begun=group.begun, opened_begun=group.begun)
        elif token["close"]:
            if not outer:
                return None
            inner, group = group, outer.pop()
            last, single = inner.size, False
            group.size += inner.size
            group.begun |= inner.size > 0
            group.starts |= inner.starts
            repeatable = not inner.starts
        elif token["either"]:
            group.begun = group.opened_begun
            either |= not outer
        elif token["repeat"]:
            if not (before and repeatable):
                return None
            text, count = _repeat(token, None if single else before)
            exact &= text == token[0]
            group.size += before * (count - 1)
            if single and not outer:
                if token[0][0] in "*?" or int(token["low"] or 1) == 0:
                    runs[-1] = runs[-1][:-1]
                runs.append("")
        elif token["start"]:
            # Vectorscan refuses a start with anything before it.
            text = "" if group.begun else "^"
            exact &= not group.begun
            group.starts = True
        elif token["edge"]:
            # Vectorscan's \z misses hits, and its $ also stops before a last newline.
            text = "$" if text == "$" and token.end() == len(pattern) else ""
            exact = False
        else:
            exact &= not (_NEGATED.match(text) or (caseless and text.startswith("[")))
            spelled = _spelled_out(text, caseless=caseless)
            if spelled is None:
                return None
            char = text[1:] if text[0] == "\\" and not text[1:].isalpha() else text
            if outer or len(char) > 1 or text == "." or has_cased_letter_outside_ascii(char):
                runs.append("")
            else:
                runs[-1] += char.lower()
            text, single, repeatable = spelled, True, True
            last = _states(text)
            group.size += last
            group.begun = True
        if group.size > _MOST_STATES:
            return None
        written.append(text)
        at = token.end()
    scan = "".join(written)
    # ClickHouse reads a count in a set, where it is plain text, as a repeat too.
    counts = (int(n) for pair in _COUNTED.findall(scan) for n in pair if n)
    if max(counts, default=0) > _MOST_REPEATS:
        return None
    try:
        finds_every_event = re2.search(scan, "")
    except re2.error:
        return None
    if finds_every_event:
        return None
    return Scan(scan, exact, "" if either else max(runs, key=len))


def _states(atom: str) -> int:
    """Return how many states Vectorscan takes at most for *atom*."""
    if atom == "." or _NEGATED.match(atom) or (atom.startswith("[") and not atom.isascii()):
        return _WIDE
    return 1


def _repeat(token: re.Match[str], group: int | None) -> tuple[str, int]:
    """Return a repeat ClickHouse takes, and how many copies it makes.

    Args:
        token: The repeat.
        group: How many states the repeated group holds, or None for a single character.
    """
    if token["low"] is None:
        return token[0], 1
    low = int(token["low"])
    most = max(low, int(token["high"] or 0))
    if most <= _MOST_REPEATS and most * (group or 1) <= _MOST_COPIED:
        return token[0], max(most, 1)
    if group is None:
        return f"{{{min(low, _MOST_REPEATS)},}}", max(min(low, _MOST_REPEATS), 1)
    return "+" if low else "*", 1


def _spelled_out(atom: str, *, caseless: bool) -> str | None:
    """Return *atom* as Vectorscan has to be told it to find all RE2 does, or None."""
    match atom:
        case "]":
            return r"\]"
        case r"\S":
            return _NO_SPACE
        case r"\s":
            return r"[\t\n\f\r ]"
        case r"\w" if caseless:
            return rf"[\w{_FOLDS_TO_ASCII}]"
    return _spelled_out_set(atom, caseless=caseless) if atom.startswith("[") else atom


def _spelled_out_set(atom: str, *, caseless: bool) -> str | None:
    """Return a set with its members one by one, a plain ``-`` told apart from a range."""
    negated = atom.startswith("[^")
    members = _SET_MEMBER.findall(atom[2 if negated else 1 : -1])
    written = []
    while members:
        low = members.pop(0)
        if low in _KINDS:
            # Case ignored, RE2 leaves the long s and the Kelvin sign out of \W.
            if negated and caseless and low == r"\W":
                return None
            written.append(_KINDS[low])
        elif len(members) > 1 and members[0] == "-":
            written.append(f"{_member(low)}-{_member(members[1])}")
            del members[:2]
        else:
            written.append(_member(low))
    folded = _FOLDS_TO_ASCII if caseless and not negated else ""
    return f"[{'^' * negated}{''.join(written)}{folded}]"


def _member(char: str) -> str:
    plain = len(char) > 1 or not char.isascii() or char.isalnum() or char.isspace()
    return char if plain else f"\\{char}"
