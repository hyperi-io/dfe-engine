#  Project:      dfe-engine
#  File:         file_lock.py
#  Purpose:      What every flock taken on a file that can be removed has to check
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""What every ``flock`` taken on a file that can be removed has to check."""

import os
from pathlib import Path


def still_named(fd: int, path: Path) -> bool:
    """Whether *path* still names the file open as *fd*, so a lock taken on it guards something.

    A file removed, moved or replaced while its opener waited for the lock is no longer the one
    the path names, and the lock is taken again on that one.
    """
    try:
        return os.path.samestat(os.fstat(fd), os.stat(path))
    except FileNotFoundError, NotADirectoryError:
        return False
