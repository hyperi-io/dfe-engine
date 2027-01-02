#  Project:      dfe-engine
#  File:         feeds/pack_bounds.py
#  Purpose:      Hold a fetched git pack to a size once its objects are inflated
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A pack states each object's size, and a small one can inflate to far more than memory.

dulwich inflates each object whole to index a pack, so the pack is read here first, a
piece at a time, and refused before dulwich sees it.
"""

import struct
import zlib
from typing import BinaryIO

_PIECE = 64 * 1024
_OFS_DELTA = 6
_REF_DELTA = 7
# A delta's header: the size of its base and of what it makes, each in under ten bytes.
_HEAD = 20
# The bytes of the longest delta offset a 64-bit pack can hold.
_OFFSET = 10


class PackTooLargeError(ValueError):
    """A pack that isn't read: it's malformed, or holds more than the feed may."""


class _Reader:
    def __init__(self, stream: BinaryIO) -> None:
        self._stream = stream
        self._held = b""

    def take(self, count: int) -> bytes:
        while len(self._held) < count:
            more = self._stream.read(_PIECE)
            if not more:
                raise PackTooLargeError("the pack ends early")
            self._held += more
        taken, self._held = self._held[:count], self._held[count:]
        return taken

    def inflate(self, size: int) -> bytes:
        """Read one zlib stream of *size* bytes and return its first few."""
        inflater = zlib.decompressobj()
        head, made, pending = b"", 0, self._held
        while not inflater.eof:
            if not pending:
                pending = self._stream.read(_PIECE)
                if not pending:
                    raise PackTooLargeError("the pack ends early")
            piece = inflater.decompress(pending, _PIECE)
            pending = inflater.unconsumed_tail
            made += len(piece)
            if made > size:
                raise PackTooLargeError("an object is larger than the pack says")
            head += piece[: _HEAD - len(head)]
        self._held = inflater.unused_data
        if made != size:
            raise PackTooLargeError("an object is smaller than the pack says")
        return head


def _made_size(delta: bytes) -> int:
    """The size of the object a delta makes, which the second number of its head states."""
    numbers: list[int] = []
    value, shift = 0, 0
    for byte in delta:
        value |= (byte & 0x7F) << shift
        shift += 7
        if byte & 0x80:
            continue
        numbers.append(value)
        if len(numbers) == 2:
            return value
        value, shift = 0, 0
    raise PackTooLargeError("a delta's header ends early")


def check_pack(stream: BinaryIO, *, most_bytes: int, most_object: int, most_objects: int) -> None:
    """Read a pack through, holding what its objects inflate to.

    Args:
        stream: The pack, at its start.
        most_bytes: The most its objects may come to, inflated, deltas applied.
        most_object: The most any one object may come to.
        most_objects: The most objects it may hold.

    Raises:
        PackTooLargeError: It holds more, or isn't a pack.
        zlib.error: An object's data is damaged.
    """
    reader = _Reader(stream)
    magic, version, count = struct.unpack(">4sLL", reader.take(12))
    if magic != b"PACK" or version not in (2, 3):
        raise PackTooLargeError("the reply isn't a git pack")
    if count > most_objects:
        raise PackTooLargeError(
            f"the repository holds {count} objects, over the {most_objects} allowed"
        )
    over = PackTooLargeError(f"the repository is over {most_bytes} bytes")
    large = PackTooLargeError(f"the repository has an object over {most_object} bytes")
    total = 0
    for _ in range(count):
        byte = reader.take(1)[0]
        kind, size, shift = (byte >> 4) & 7, byte & 0x0F, 4
        while byte & 0x80:
            byte = reader.take(1)[0]
            size |= (byte & 0x7F) << shift
            shift += 7
            if shift > 63:
                raise PackTooLargeError("an object's size is past any size")
        if kind == _OFS_DELTA:
            # Each byte taken copies what the reader holds.
            for _byte in range(_OFFSET):
                if not reader.take(1)[0] & 0x80:
                    break
            else:
                raise PackTooLargeError("a delta's offset is past any size")
        elif kind == _REF_DELTA:
            reader.take(20)
        total += size
        if size > most_object:
            raise large
        if total > most_bytes:
            raise over
        head = reader.inflate(size)
        if kind in (_OFS_DELTA, _REF_DELTA):
            made = _made_size(head)
            total += made
            if made > most_object:
                raise large
            if total > most_bytes:
                raise over
