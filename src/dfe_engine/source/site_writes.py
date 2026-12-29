#  Project:      dfe-engine
#  File:         source/site_writes.py
#  Purpose:      What a site may write, and the changes that would stop it writing
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""What a site may write, and the changes that would stop it writing."""

from collections.abc import Collection, Iterator
from typing import Any

from dfe_engine.source.models import Source


class SourceBoundError(Exception):
    """A change would stop a site writing a source.

    Attributes:
        sites: The credential ids of those sites, which the text leaves out.
    """

    def __init__(self, source: str, sites: Collection[str]) -> None:
        super().__init__(
            f"A site writes to source '{source}' and this change would stop it: take the "
            "source out of that site's writes first"
        )
        self.sites = sorted(set(sites))


def source_is_readable(
    fetcher_orgs: Collection[str], held: set[str] | None, external_orgs: Collection[str] = ()
) -> bool:
    """Whether a source is readable by a caller held to ``held`` (None reads every org).

    A source definition is shared by every org, so only one that names an org belongs to
    an org: a fetcher source, and one with an external pipeline bound to an org. Its reads
    return every version, so the caller holds the org of each version's fetcher. A fetcher
    naming none belongs to no org (an empty name), so only a caller reading every org reads it.
    """
    return held is None or held.issuperset([*fetcher_orgs, *external_orgs])


def source_trouble(name: str, stored: Source | None, org: str, home: str | None) -> str | None:
    """Why a site may not write the source *name* to *org*, None where it may.

    *stored* is None where no source of that name reads, and *home* is your org.
    """
    if stored is None or stored.source != name:
        return f"'{name}' is not a source"
    fetched = stored.fetcher_orgs()
    if org == home:
        # A fetcher that names no org collects for yours.
        fetched.discard("")
    if not source_is_readable(fetched, {org}, stored.external_orgs()):
        return f"source '{name}' belongs to another org than '{org}'"
    if (label := stored.landing_label()) != name:
        return f"source '{name}' lands its records as '{label}', so none carries its name"
    return None


def reads_alike(before: Source, after: Source) -> bool:
    """Whether every site may write *after* exactly where it may write *before*."""

    def judged(source: Source) -> tuple[str, set[str], set[str], str]:
        return (
            source.source,
            source.fetcher_orgs(),
            source.external_orgs(),
            source.landing_label(),
        )

    return judged(before) == judged(after)


def _writers(tenancy: Any, name: str) -> Iterator[tuple[str, str]]:
    """Each site that writes *name*, with the org it writes it to."""
    for credential in tenancy.credentials:
        if credential.relay is None:
            continue
        for entry in credential.relay.writes:
            if name in entry.sources:
                yield credential.name, entry.org


def refuse_bound_delete(name: str, tenancy: Any) -> None:
    """Raises: SourceBoundError: A site writes *name*."""
    if sites := [site for site, _ in _writers(tenancy, name)]:
        raise SourceBoundError(name, sites)


def refuse_added_trouble(
    name: str, before: Source | None, after: Source | None, tenancy: Any, home_after: str | None
) -> None:
    """Refuse a change that adds trouble to a source a site writes.

    A site that could not write it before is no reason to refuse.

    Raises:
        SourceBoundError: A site that may write *before* may not write *after*.
    """
    sites = [
        site
        for site, org in _writers(tenancy, name)
        if source_trouble(name, before, org, tenancy.home) is None
        and source_trouble(name, after, org, home_after) is not None
    ]
    if sites:
        raise SourceBoundError(name, sites)
