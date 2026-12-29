#  Project:      dfe-engine
#  File:         packs/feed_files.py
#  Purpose:      Every file of a feed, which go in one commit
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A later feed of the same name would be given what an earlier one left."""

from dfe_engine.feeds.store import CATALOGUE, CHOICES, FEEDS, feed_item_names
from dfe_engine.gitcrud.engine import GitCrud
from dfe_engine.packs.record import Ref


def feed_files(crud: GitCrud, name: str) -> list[Ref]:
    """Return the feed *name* with its items, its fetch record and the choices made on it.

    Raises:
        OSError: A directory of them is there and can't be listed.
    """
    kept = [
        (kind, held) for kind in (CATALOGUE, CHOICES) for held in feed_item_names(crud, kind, name)
    ]
    return [(FEEDS, name), *kept]
