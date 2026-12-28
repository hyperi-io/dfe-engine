#  Project:      dfe-engine
#  File:         feeds/fetch.py
#  Purpose:      Fetch one feed's files and commit its catalogue
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Fetch a feed and commit what changed in its catalogue, to main or to one review.

The tree is read whole or not at all. When the feed or its catalogue moves while it is
read, the tree is thrown away and fetched again.
"""

import asyncio
import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from scalo.api import ProblemError
from scalo.logger import logger

from dfe_engine.feeds.catalogue import (
    CatalogueChange,
    catalogue_change,
    large_removal,
    parse_tree,
    stopped_rules,
)
from dfe_engine.feeds.lease import Held, Lease, LeaseLostError
from dfe_engine.feeds.models import (
    FETCH_RECORD,
    CatalogueItem,
    Feed,
    FeedFrom,
    FetchRecord,
    RuleChoice,
    RuleGroup,
)
from dfe_engine.feeds.reach import check_reach, feed_directory
from dfe_engine.feeds.store import (
    CATALOGUE,
    CHOICES,
    FEEDS,
    GROUPS,
    FeedFiles,
    item_name,
    read_feed_files,
    running_rules,
)
from dfe_engine.feeds.types import FeedType
from dfe_engine.feeds.upstream import (
    Bounds,
    Deadline,
    Upstream,
    UpstreamError,
    read_directory,
    read_git,
    read_valhalla,
)
from dfe_engine.gitcrud.commit_policy import CommitContext, build_message
from dfe_engine.gitcrud.engine import ConcurrencyConflictError, GitCrud
from dfe_engine.gitcrud.forge import ForgeError, ReviewFinder
from dfe_engine.gitcrud.routing import WriteOutcome, WritePosture, branch_slug
from dfe_engine.gitops.branch_history import BranchHeads, TrackedHistory
from dfe_engine.gitops.repo import ReviewBranchFile
from dfe_engine.outbound_tls import OutboundTls
from dfe_engine.settings import DFESettings

_ROLE = "feeds:write"
_ATTEMPTS = 3


class FetchState(StrEnum):
    """What a fetch did."""

    UNCHANGED = "unchanged"
    FETCHED = "fetched"
    PREVIEW = "preview"
    REVIEW = "review"
    WAITING = "waiting"
    HELD = "held"
    FAILED = "failed"
    OFF = "off"
    BUSY = "busy"


@dataclass(frozen=True, slots=True)
class FetchResult:
    """What a fetch of one feed came to.

    Attributes:
        state: What it did.
        detail: Why, where it did nothing or failed.
        revision: The upstream revision read.
        commit: The commit on main, or on the review branch.
        branch: The review branch that carries the change, or that one waits on.
        branch_at: When that branch was last committed to, seconds since the epoch.
        pr_url: The review's pull request.
        stops: The running rules the change would stop, where that is what holds it.
        stops_hash: What a person sends back to let it stop them.
    """

    state: FetchState
    detail: str = ""
    revision: str | None = None
    commit: str | None = None
    branch: str | None = None
    branch_at: int = 0
    pr_url: str | None = None
    stops: tuple[str, ...] = ()
    stops_hash: str = ""


@dataclass(frozen=True, slots=True)
class FetchDeps:
    """What a fetch runs on."""

    crud: GitCrud
    posture: WritePosture
    settings: DFESettings
    types: Mapping[str, FeedType]
    secrets: Any | None
    work_dir: Path
    lease: Lease


@dataclass(frozen=True, slots=True)
class _Snapshot:
    """What main holds of one feed, at one head."""

    head: str | None
    feed: Feed
    items: dict[str, CatalogueItem]
    record: FetchRecord | None
    broken_items: tuple[str, ...]
    groups: dict[str, RuleGroup]
    choices: dict[str, RuleChoice]
    rules: dict[str, str] = field(default_factory=dict)

    @property
    def key(self) -> tuple[Any, ...]:
        """What the fetched tree was read for. A change of any of it needs another fetch."""
        items = {item_id: item.to_doc() for item_id, item in self.items.items()}
        record = self.record.to_doc() if self.record is not None else None
        return (self.feed.to_doc(), items, record, self.broken_items)

    @property
    def known_revision(self) -> str | None:
        """The upstream revision main already reflects in full, or None."""
        if self.record is None or self.record.origin != self.feed.origin:
            return None
        # Only a fetch puts a broken item right, though upstream hasn't moved.
        if self.broken_items:
            return None
        # An item kept for an edit goes once the edit does, though upstream hasn't moved.
        for item_id, item in self.items.items():
            choice = self.choices.get(item_id)
            if item.dropped and (choice is None or choice.edit is None):
                return None
        return self.record.revision

    def asks_for(self, item: CatalogueItem | None) -> bool:
        """Whether a group asks for *item*, and no person turned it off."""
        if item is None:
            return False
        if (choice := self.choices.get(item.id)) is not None and choice.off:
            return False
        return any(group.asks_for(item.id, item.labels) for group in self.groups.values())


class _Refused(Exception):
    """The fetch can't run, for the reason given."""


def _snapshot(crud: GitCrud, name: str) -> _Snapshot:
    with crud.reading():
        head = crud.head_revision()
        files: FeedFiles = read_feed_files(crud)
        rules = running_rules(crud, name)
    broken = [error.path for error in files.broken]
    blocking = [
        path
        for path in broken
        if path == f"{FEEDS}/{name}"
        or path.startswith(f"{GROUPS}/")
        or path.startswith(f"{CHOICES}/{name}/")
    ]
    if blocking:
        raise _Refused(f"fix {', '.join(blocking)} first")
    if (feed := files.feeds.get(name)) is None:
        raise _Refused(f"there is no feed {name!r}")
    prefix = f"{CATALOGUE}/{name}/"
    return _Snapshot(
        head=head,
        feed=feed,
        items=files.items.get(name, {}),
        record=files.fetched.get(name),
        broken_items=tuple(
            item
            for path in broken
            if path.startswith(prefix) and (item := path.removeprefix(prefix)) != FETCH_RECORD
        ),
        groups={key: group for key, group in files.groups.items() if group.feed == name},
        choices={
            item: choice for (feed_name, item), choice in files.choices.items() if feed_name == name
        },
        rules=rules,
    )


def review_waiting(crud: GitCrud, name: str) -> tuple[str, int] | None:
    """The latest review branch of *name*'s catalogue that merging would still change main.

    Returns:
        The branch and when it was committed to, or None.
    """
    rc = crud.resource_class(CATALOGUE)
    directory = f"{rc.directory}/{name}"
    resource = f"{CATALOGUE}/{item_name(name, FETCH_RECORD)}"
    prefix = f"dfe/{rc.rbac_prefix or rc.name}/{branch_slug(resource)}/"
    heads = crud.repo.branch_heads()
    changed: dict[str, list[ReviewBranchFile]] = {}
    for file in crud.repo.review_branch_files(
        directory, heads=heads, only=lambda branch: branch.startswith(prefix)
    ):
        changed.setdefault(file.branch, []).append(file)
    if not changed:
        return None
    with crud.repo.history(heads) as history:
        waiting = [
            (files[0].committed_at, branch)
            for branch, files in changed.items()
            if not _taken_before(history, heads, directory, files)
        ]
    if not waiting:
        return None
    at, branch = max(waiting)
    return branch, at


def _taken_before(
    history: TrackedHistory, heads: BranchHeads, directory: str, files: list[ReviewBranchFile]
) -> bool:
    """Whether main has held what a branch changes, as after a squash merge and a later edit."""
    head = heads.refs[f"refs/heads/{files[0].branch}".encode()]
    held = {path: history.blob(head, path) for path in (f"{directory}/{f.name}" for f in files)}
    base = None if files[0].base is None else files[0].base.encode()
    return any(
        all(history.blob(commit, path) == blob for path, blob in held.items())
        for commit in history.since(base)
    )


def _review_of(deps: FetchDeps, name: str, branch: str) -> str | None:
    """The pull request of a waiting *branch*, opened where the forge holds none."""
    forge = deps.posture.forge
    if forge is None:
        return None
    base = deps.crud.repo.branch
    try:
        if isinstance(forge, ReviewFinder):
            found = forge.find_open_pull_request(head=branch, base=base)
            if found is not None:
                return found.url or None
        return forge.open_pull_request(
            head=branch,
            base=base,
            title=f"cfg({name}): fetch",
            body=f"A fetch of the feed {name}, which waits for review.",
        ).url
    except ForgeError as exc:
        if not exc.exists:
            logger.warning("A review was not opened", feed=name, branch=branch, reason=str(exc))
        return None


def _read_upstream(
    deps: FetchDeps, name: str, feed: Feed, known: str | None, deadline: Deadline
) -> Upstream | None:
    check_reach(feed, deps.settings)
    feed_type = deps.types.get(feed.type)
    if feed_type is None:
        raise _Refused(f"this engine reads no feed type {feed.type!r}")
    token = ""
    if feed.secret_path:
        if deps.secrets is None:
            raise _Refused("no secrets backend is configured to read secret_path")
        try:
            token = deps.secrets.get(feed.secret_path)
        except Exception as exc:  # whatever the backend raises, the feed isn't fetched
            raise _Refused(f"secret_path can't be read: {type(exc).__name__}") from exc
    tls = OutboundTls(deps.settings.crypto_profile)
    most = deps.settings.feeds
    bounds = Bounds(bytes=most.max_bytes, files=most.max_files)
    match feed.from_:
        case FeedFrom.GIT:
            return read_git(
                feed.location,
                feed.branch,
                feed.subdir,
                feed_type.suffixes,
                work=deps.work_dir / name,
                known=known,
                bounds=bounds,
                username=feed.username,
                token=token,
                tls=tls,
                deadline=deadline,
            )
        case FeedFrom.FILES:
            directory = feed_directory(feed, deps.settings)
            return read_directory(
                directory,
                feed.subdir,
                feed_type.suffixes,
                known=known,
                bounds=bounds,
                deadline=deadline,
            )
        case FeedFrom.VALHALLA:
            return asyncio.run(
                read_valhalla(
                    feed.location,
                    feed_type.suffixes[0],
                    known=known,
                    bounds=bounds,
                    api_key=token,
                    tls=tls,
                    deadline=deadline,
                )
            )


def _linker(feed: Feed) -> Any:
    parts = urlsplit(feed.location)
    bare = parts._replace(netloc=parts.netloc.rpartition("@")[2]).geturl()
    base = bare.removesuffix("/").removesuffix(".git")
    if feed.from_ is not FeedFrom.GIT or not base.startswith(("https://", "http://")):
        return lambda path: ""
    return lambda path: f"{base}/blob/{feed.branch}/{path}"


def _change(
    deps: FetchDeps, snapshot: _Snapshot, tree: Upstream, deadline: Deadline
) -> CatalogueChange:
    feed_type = deps.types[snapshot.feed.type]
    edited = {item for item, choice in snapshot.choices.items() if choice.edit is not None}
    record = snapshot.record
    return catalogue_change(
        parse_tree(tree, feed_type, deadline, max_text=deps.settings.feeds.max_bytes),
        snapshot.items,
        edited=edited,
        link=_linker(snapshot.feed),
        moved=record is not None and record.origin != snapshot.feed.origin,
    )


def _stops(snapshot: _Snapshot, change: CatalogueChange) -> list[str]:
    return stopped_rules(
        snapshot.rules,
        # A broken item has no labels to match, so its running rule counts as asked for.
        lambda item: item in snapshot.broken_items or snapshot.asks_for(snapshot.items.get(item)),
        lambda item: snapshot.asks_for(change.catalogue.get(item)),
    )


def stops_hash(stops: list[str]) -> str:
    """What names a list of rules a person was shown."""
    return hashlib.sha256("\n".join(stops).encode()).hexdigest()[:32]


def _commit(
    deps: FetchDeps,
    name: str,
    snapshot: _Snapshot,
    tree: Upstream,
    change: CatalogueChange,
    *,
    actor: str,
    stops: list[str],
) -> WriteOutcome:
    record = FetchRecord.model_validate(
        {**snapshot.feed.origin, "revision": tree.revision, "problems": list(change.problems)}
    )
    writes = [(CATALOGUE, item_name(name, FETCH_RECORD), record.to_doc())]
    writes += [
        (CATALOGUE, item_name(name, item_id), item.to_doc())
        for item_id, item in sorted(change.writes.items())
    ]
    gone = set(change.deletions) | (set(snapshot.broken_items) - change.catalogue.keys())
    deletions = [(CATALOGUE, item_name(name, item_id)) for item_id in sorted(gone)]
    summary = f"fetch {tree.revision[:12]}"
    if stops:
        summary += f", {len(stops)} running rules stop"
    message = build_message(
        CommitContext(ctype="cfg", scope=name, summary=summary, actor=actor, role=_ROLE)
    )
    stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    return deps.posture.route(
        gc=deps.crud,
        cls_name=CATALOGUE,
        name=item_name(name, FETCH_RECORD),
        actor=actor,
        title=message.splitlines()[0],
        request_id=f"{stamp}-{tree.revision[:12]}",
        write=lambda branch: deps.crud.put_many(
            writes,
            actor,
            message,
            branch=branch,
            deletions=deletions,
            base_revision=snapshot.head,
        ),
    )


def _fetch(
    deps: FetchDeps, name: str, held: Held, *, actor: str, confirm: str, dry_run: bool
) -> FetchResult:
    snapshot = _snapshot(deps.crud, name)
    reviewed = deps.posture.holds_for_review

    deadline = Deadline(deps.settings.feeds.fetch_seconds)
    tree: Upstream | None = None
    read_for: tuple[Any, ...] | None = None
    for _ in range(_ATTEMPTS):
        # Asked of each snapshot: another replica may have switched it off or pushed a review.
        if not snapshot.feed.enabled:
            return FetchResult(FetchState.OFF, "the feed is switched off")
        if reviewed and (waiting := review_waiting(deps.crud, name)) is not None:
            branch, at = waiting
            return FetchResult(
                FetchState.WAITING,
                "the last fetch is not merged yet",
                branch=branch,
                branch_at=at,
                pr_url=None if dry_run else _review_of(deps, name, branch),
            )
        if snapshot.key != read_for:
            tree = _read_upstream(deps, name, snapshot.feed, snapshot.known_revision, deadline)
            read_for = snapshot.key
        if tree is None:
            revision = snapshot.record.revision if snapshot.record is not None else None
            return FetchResult(FetchState.UNCHANGED, revision=revision)

        change = _change(deps, snapshot, tree, deadline)
        stops = _stops(snapshot, change)
        feeds = deps.settings.feeds
        large = large_removal(
            stops,
            len(snapshot.rules),
            rules=feeds.large_removal_rules,
            share=feeds.large_removal_share,
        )
        if dry_run:
            return FetchResult(
                FetchState.PREVIEW,
                f"{len(change.writes)} items written, {len(change.deletions)} removed",
                revision=tree.revision,
                stops=tuple(stops),
                stops_hash=stops_hash(stops) if large and not reviewed else "",
            )
        if large and not reviewed and confirm != stops_hash(stops):
            return FetchResult(
                FetchState.HELD,
                f"it would stop {len(stops)} of {len(snapshot.rules)} running rules",
                revision=tree.revision,
                stops=tuple(stops),
                stops_hash=stops_hash(stops),
            )
        held.check()
        try:
            outcome = _commit(deps, name, snapshot, tree, change, actor=actor, stops=stops)
        except ConcurrencyConflictError:
            snapshot = _snapshot(deps.crud, name)
            continue
        return FetchResult(
            FetchState.REVIEW if outcome.review_required else FetchState.FETCHED,
            revision=tree.revision,
            commit=outcome.commit_sha,
            branch=outcome.branch,
            pr_url=outcome.pr_url,
        )
    return FetchResult(FetchState.BUSY, "the deploy repo kept changing under the fetch")


def fetch_feed(
    deps: FetchDeps, name: str, *, actor: str, confirm: str = "", dry_run: bool = False
) -> FetchResult:
    """Fetch one feed under its lease and commit the difference. It blocks.

    Args:
        deps: What it runs on.
        name: The feed.
        actor: Who the commit names.
        confirm: The hash of a held fetch's stopped rules, which lets it stop them.
        dry_run: Say what it would change, and commit nothing.
    """
    try:
        with deps.lease(f"feed_fetch/{name}") as held:
            if held is None:
                return FetchResult(FetchState.BUSY, "another engine is fetching it")
            return _fetch(deps, name, held, actor=actor, confirm=confirm, dry_run=dry_run)
    except (_Refused, UpstreamError, LeaseLostError, ForgeError, ProblemError, OSError) as exc:
        logger.warning("A feed was not fetched", feed=name, reason=str(exc))
        return FetchResult(FetchState.FAILED, str(exc))
