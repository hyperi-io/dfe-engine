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

from dfe_engine.gitcrud.engine import UnreadableResourceError
from dfe_engine.orgs.ingest_credentials import unread_files
from dfe_engine.orgs.registry import may_name
from dfe_engine.source.models import Source

# What the engine writes in every credential file, so one lacking any was cut short.
_CREDENTIAL_FIELDS = ("org", "orgs", "default_org")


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


def refuse_unread_sites(name: str, tenancy: Any) -> None:
    """Raises: UnreadableResourceError: A credential file that doesn't load may name *name*."""
    files = {path.stem: path for path in tenancy.unread_files}
    held = [
        site
        for site in tenancy.unreadable_credentials
        if site not in files or may_name(files[site], {name}, _CREDENTIAL_FIELDS)
    ]
    if held:
        raise UnreadableResourceError(f"{unread_files(held)} may name source '{name}'")


def refuse_bound_delete(name: str, tenancy: Any) -> None:
    """Refuse deleting a source a site writes.

    Raises:
        SourceBoundError: A site writes *name*.
        UnreadableResourceError: As :func:`refuse_unread_sites`.
    """
    refuse_unread_sites(name, tenancy)
    if sites := [site for site, _ in _writers(tenancy, name)]:
        raise SourceBoundError(name, sites)


def refuse_added_trouble(
    name: str, before: Source | None, after: Source | None, tenancy: Any, home_after: str | None
) -> None:
    """Refuse a change that adds trouble to a source a site writes.

    A site that could not write it before is no reason to refuse.

    Raises:
        SourceBoundError: A site that may write *before* may not write *after*.
        UnreadableResourceError: The two are not written alike, and as
            :func:`refuse_unread_sites`.
    """
    if before is not None and (after is None or not reads_alike(before, after)):
        refuse_unread_sites(name, tenancy)
    sites = [
        site
        for site, org in _writers(tenancy, name)
        if source_trouble(name, before, org, tenancy.home) is None
        and source_trouble(name, after, org, home_after) is not None
    ]
    if sites:
        raise SourceBoundError(name, sites)
