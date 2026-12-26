#  Project:      dfe-engine
#  File:         file_lock.py
#  Purpose:      What every flock taken on a file that can be removed has to check
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""What every ``flock`` taken on a file that can be removed has to check."""

import os


def still_linked(fd: int) -> bool:
    """Whether the file open as *fd* still has a name, so a lock taken on it guards something.

    A file removed or replaced while its opener waited for the lock has none, and the lock is
    taken again on the file the path names now.
    """
    return os.fstat(fd).st_nlink > 0
