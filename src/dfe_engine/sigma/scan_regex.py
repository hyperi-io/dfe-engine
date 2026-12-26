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
_COUNTED = re.compile(r"\{(\d+)(?:,(\d*))?\}")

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
_FOLDS_TO_ASCII = "\u017f\u212a"
"""The long s and the Kelvin sign, which RE2 takes for s and k when case is ignored."""


class Scan(NamedTuple):
    """A pattern for the scan, and whether it finds just what ``match()`` does."""

    pattern: str
    exact: bool


def scan_pattern(pattern: str) -> Scan | None:
    r"""Return a pattern for the scan that finds *pattern* wherever ``match()`` does.

    Args:
        pattern: A valid RE2 pattern.

    Returns:
        What to scan for, or None when there is none or it would find every event.
        ``\s`` is spelled out because Vectorscan counts a vertical tab as a space and RE2
        doesn't. An exact scan is exact on valid UTF-8.
    """
    flags = _FLAGS.match(pattern)
    at = flags.end() if flags else 0
    written = [pattern[:at]]
    caseless = "i" in pattern[:at]
    outer: list[int] = []
    size = last = 0
    single = False
    exact = True
    while at < len(pattern):
        token = _TOKEN.match(pattern, at)
        if token is None:
            return None
        text = token[0]
        if token["open"]:
            outer.append(size)
            size = last = 0
        elif token["close"]:
            if not outer:
                return None
            last, size, single = size, size + outer.pop(), False
        elif token["repeat"]:
            if not last:
                return None
            text, count = _repeat(token, None if single else last)
            exact &= text == token[0]
            size += last * (count - 1)
            last = 0
        elif token["edge"]:
            last = 0
            # Vectorscan's \z misses hits, and its $ also stops before a last newline.
            text = "$" if text == "$" and token.end() == len(pattern) else ""
            exact = False
        elif token["atom"]:
            exact &= not (_NEGATED.match(text) or (caseless and text.startswith("[")))
            text = _spelled_out(text, caseless=caseless)
            last, single = _states(text), True
            size += last
        else:
            last = 0
        if size > _MOST_STATES:
            return None
        written.append(text)
        at = token.end()
    scan = "".join(written)
    # ClickHouse reads a count in a set, where it is plain text, as a repeat too.
    counts = (int(n) for pair in _COUNTED.findall(scan) for n in pair if n)
    if re2.search(scan, "") or max(counts, default=0) > _MOST_REPEATS:
        return None
    return Scan(scan, exact)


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


def _spelled_out(atom: str, *, caseless: bool) -> str:
    """Return *atom* as a set Vectorscan reads the way RE2 does, or a wider one."""
    match atom:
        case "]":
            return r"\]"
        case r"\S":
            return _NO_SPACE
        case r"\s":
            return r"[\t\n\f\r ]"
        case r"\w" if caseless:
            return rf"[\w{_FOLDS_TO_ASCII}]"
    if not atom.startswith("["):
        return atom
    atom = re.sub(r"\\(.)", lambda m: r"\t\n\f\r " if m[1] == "s" else m[0], atom)
    if caseless and not atom.startswith("[^"):
        return f"[{_FOLDS_TO_ASCII}{atom[1:]}"
    return atom
