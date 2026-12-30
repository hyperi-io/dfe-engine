#  Project:      dfe-engine
#  File:         feeds/reach.py
#  Purpose:      Hold a feed to places the engine may read from
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Where a feed may point. A feed merged by review meets this too, when it is fetched."""

from pathlib import Path

from scalo.api import ProblemError
from scalo.outbound import confine_outbound_url

from dfe_engine.feeds.models import Feed, FeedFrom
from dfe_engine.settings import DFESettings


def feed_directory(feed: Feed, settings: DFESettings) -> Path:
    """The directory a ``files`` feed reads, which sits under the engine's config directory.

    Raises:
        ProblemError: 422 ``path_escape``.
    """
    base = Path(settings.config_dir or "config").resolve()
    named = feed.location.strip()
    given = Path(named)
    directory = given.resolve() if given.is_absolute() else (base / given).resolve()
    if named.startswith("~") or not directory.is_relative_to(base):
        raise ProblemError(
            422, f"a files feed's directory must be under {base}", code="path_escape"
        )
    return directory


def check_reach(feed: Feed, settings: DFESettings) -> None:
    """Refuse a feed naming a place the engine mustn't read. It resolves hosts, so it blocks.

    Raises:
        ProblemError: 422, the location is outside the config directory.
        BlockedUrlError: The location isn't http(s), or its host is blocked or not in
            ``feeds.allowed_hosts``.
    """
    if feed.from_ is FeedFrom.FILES:
        feed_directory(feed, settings)
        return
    allowed = {host.strip().lower() for host in settings.feeds.allowed_hosts if host.strip()}
    confine_outbound_url(feed.location, "location", allowed_hosts=allowed)
