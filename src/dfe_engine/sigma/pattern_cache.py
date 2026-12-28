#  Project:      dfe-engine
#  File:         sigma/pattern_cache.py
#  Purpose:      Keep the pattern scans of one ClickHouse query out of each other's cache slot
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Where ClickHouse keeps a compiled pattern scan.

A server holds 500 of them, each in the one slot the hash of its patterns picks
(``src/Functions/Regexps.h``, ``GlobalCacheTable``). The column searched is no part of the
key, so scans of the same patterns share a compiled set. Two scans of different patterns in
one slot replace each other and are compiled again on every block, which made one 558 rule
query 15 times slower. The hash is boost 1.90's, as ClickHouse 26.3 and later build it.
"""

from collections.abc import Iterable, Sequence

_SLOTS = 500
_TRIES = 64
"""The salts tried for one scan, so that writing a query always ends."""
_EMPTY = "(?:)"
_MASK = (1 << 64) - 1
_STEP, _FACTOR = 0x9E3779B97F4A7C15, 0xDF442D22CE4859B9
_MIX = 0xE9846AF9B1A615D
_NO_EDIT_DISTANCE = 0x12345678
_QUOTED = str.maketrans({c: f"\\{c}" for c in "\0\\|()^$.[]?*+{:-"})


def quote_meta(text: str) -> str:
    """Return *text* as ClickHouse's ``regexpQuoteMeta`` does."""
    return text.translate(_QUOTED)


def _folded_product(x: int, y: int) -> int:
    product = x * y
    return (product & _MASK) ^ (product >> 64)


def _string_hash(data: bytes) -> int:
    """Return ``boost::hash<std::string>`` of *data* on a 64 bit server."""
    length = len(data)
    word = _folded_product(_STEP, _FACTOR)
    hashed = word ^ length
    whole = length - length % 8
    for at in range(0, whole, 8):
        word = (word + _STEP) & _MASK
        value = int.from_bytes(data[at : at + 8], "little")
        hashed ^= _folded_product((value + word) & _MASK, _FACTOR)
    rest, left = data[whole:], length - whole
    value = 0
    if left >= 4:
        value = int.from_bytes(rest[-4:], "little") << (left - 4) * 8 | int.from_bytes(
            rest[:4], "little"
        )
    elif left:
        middle, half = (left - 1) & 2, left >> 1
        value = rest[middle] << middle * 8 | rest[half] << half * 8 | rest[0]
    word = (word + _STEP) & _MASK
    hashed ^= _folded_product((value + word) & _MASK, _FACTOR)
    return _folded_product((hashed + word) & _MASK, _FACTOR)


def _combine(seed: int, value: int) -> int:
    """Return ``boost::hash_combine`` of *value* into *seed*."""
    mixed = (seed + 0x9E3779B9 + value) & _MASK
    mixed ^= mixed >> 32
    mixed = mixed * _MIX & _MASK
    mixed ^= mixed >> 32
    mixed = mixed * _MIX & _MASK
    return mixed ^ mixed >> 28


def _seed(patterns: Iterable[str], seed: int = 0) -> int:
    for pattern in patterns:
        seed = _combine(seed, _string_hash(pattern.encode()))
    return seed


def slot(patterns: Iterable[str]) -> int:
    """Return the slot the scan for *patterns* is cached in."""
    return _combine(_seed(patterns), _NO_EDIT_DISTANCE) % _SLOTS


class Slots:
    """The cache slots one query's scans are written to."""

    def __init__(self) -> None:
        self._taken: set[int] = set()
        self._salts: dict[tuple[str, ...], str] = {}

    def salt(self, patterns: Sequence[str]) -> str:
        """Return the salt that gives a scan of *patterns* a slot to itself.

        It goes before the last pattern. The same patterns get the same salt and so share
        one compiled set. A scan no salt finds a free slot for is left in a taken one.

        Args:
            patterns: The scan's patterns as the server reads them without a salt.

        Returns:
            Empty groups, or nothing where none are needed or none help.
        """
        key = tuple(patterns)
        if key not in self._salts:
            self._salts[key] = self._search(key)
        return self._salts[key]

    def _search(self, patterns: tuple[str, ...]) -> str:
        if len(self._taken) < _SLOTS:
            seed = _seed(patterns[:-1])
            for count in range(_TRIES):
                salt = _EMPTY * count
                last = _seed((salt + patterns[-1],), seed)
                at = _combine(last, _NO_EDIT_DISTANCE) % _SLOTS
                if at not in self._taken:
                    self._taken.add(at)
                    return salt
        return ""
