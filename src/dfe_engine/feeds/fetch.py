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

import httpx2
from scalo.api import ProblemError
from scalo.logger import logger
from scalo.outbound import BlockedUrlError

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
    HUNTS,
    RULES,
    TUNINGS,
    FeedFiles,
    FeedRule,
    item_name,
    log_skipped,
    take_feed_files,
    take_running_rules,
)
from dfe_engine.feeds.types import FeedType
from dfe_engine.feeds.upstream import (
    Bounds,
    Deadline,
    Upstream,
    UpstreamError,
    failure_reason,
    host_of,
    read_directory,
    read_git,
    read_valhalla,
)
from dfe_engine.gitcrud.commit_policy import CommitContext, build_message
from dfe_engine.gitcrud.engine import ConcurrencyConflictError, GitCrud
from dfe_engine.gitcrud.forge import ForgeError, ForgeProvider, PullRequest, ReviewRecords
from dfe_engine.gitcrud.routing import WriteOutcome, WritePosture, branch_slug
from dfe_engine.gitops.branch_history import BranchHeads, TrackedHistory
from dfe_engine.gitops.repo import ReviewBranchFile
from dfe_engine.outbound_tls import OutboundTls
from dfe_engine.settings import DFESettings
from dfe_engine.yaml_utils import STORED_YAML_ERRORS, yaml_load_string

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
        stops_titles: The title of each rule in *stops*, by its name.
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
    stops_titles: dict[str, str] = field(default_factory=dict)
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
    rules: dict[str, FeedRule] = field(default_factory=dict)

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


# What each code of a BlockedUrlError means for a feed.
_BLOCKED = {
    "bad_url": "location isn't a URL",
    "bad_url_scheme": "location must be http(s)",
    "host_blocked": "the host is blocked",
    "host_not_allowed": "the host isn't an allowed host",
}


class _Refused(Exception):
    """The fetch can't run, for the reason given."""


def _snapshot(crud: GitCrud, name: str) -> _Snapshot:
    try:
        with crud.reading():
            head = crud.head_revision()
            feed_files = take_feed_files(crud)
            running = take_running_rules(crud, name)
    except OSError as exc:
        kinds = (FEEDS, GROUPS, TUNINGS, CHOICES, CATALOGUE, RULES, HUNTS)
        within = Path(str(exc.filename or "").removeprefix(str(crud.repo_path))).parts
        kind = next((kind for kind in kinds if kind in within), "a file")
        raise _Refused(f"{kind} in the deploy repo can't be read: {failure_reason(exc)}") from None
    files: FeedFiles = feed_files()
    rules = running()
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


def review_waiting(
    crud: GitCrud, name: str, heads: BranchHeads, forge: ForgeProvider | None, deadline: Deadline
) -> tuple[str, int] | None:
    """The latest review of *name*'s catalogue that is open and would still change main.

    Args:
        crud: The deploy repo.
        name: The feed.
        heads: The branches to look at.
        forge: Says which reviews a person closed. One it doesn't answer for counts as open.
        deadline: The time the forge has to answer.

    Returns:
        The branch and when it was committed to, or None.
    """
    for files in _waiting_reviews(crud, name, heads):
        branch = files[0].branch
        review = None
        if not deadline.expired:
            review = _review_of(forge, crud.repo.branch, name, branch, deadline, asks=False)
        if review is None or not review.closed:
            return branch, files[0].committed_at
    return None


def unusable_branches(crud: GitCrud, heads: BranchHeads) -> list[str]:
    """The catalogue review branches whose name isn't UTF-8, which no feed reads."""
    rc = crud.resource_class(CATALOGUE)
    reviews = f"refs/heads/dfe/{rc.rbac_prefix or rc.name}/".encode()
    found: list[str] = []
    for ref in heads.refs:
        if not ref.startswith(reviews):
            continue
        try:
            ref.decode()
        except UnicodeDecodeError:
            branch = ref.removeprefix(b"refs/heads/")
            found.append(branch.decode("utf-8", "backslashreplace"))
            log_skipped(found[-1])
    return found


def _waiting_reviews(crud: GitCrud, name: str, heads: BranchHeads) -> list[list[ReviewBranchFile]]:
    """What each waiting review branch of *name*'s catalogue changes, latest first."""
    rc = crud.resource_class(CATALOGUE)
    directory = f"{rc.directory}/{name}"
    resource = f"{CATALOGUE}/{item_name(name, FETCH_RECORD)}"
    prefix = f"dfe/{rc.rbac_prefix or rc.name}/{branch_slug(resource)}/"
    changed: dict[str, list[ReviewBranchFile]] = {}
    unusable_branches(crud, heads)

    def ours(branch: str) -> bool:
        # A name that isn't UTF-8 comes back altered, so its head can't be looked up.
        return branch.startswith(prefix) and f"refs/heads/{branch}".encode() in heads.refs

    for file in crud.repo.review_branch_files(directory, heads=heads, only=ours, deletions=True):
        changed.setdefault(file.branch, []).append(file)
    if not changed:
        return []
    with crud.repo.history(heads) as history:
        waiting = [
            files
            for files in changed.values()
            if not _taken_before(history, heads, directory, files)
        ]
    return sorted(waiting, key=lambda files: (files[0].committed_at, files[0].branch), reverse=True)


def _taken_before(
    history: TrackedHistory, heads: BranchHeads, directory: str, files: list[ReviewBranchFile]
) -> bool:
    """Whether main has held what a branch changes, as after a squash merge and a later edit."""
    head = heads.refs[f"refs/heads/{files[0].branch}".encode()]
    held = {path: history.blob(head, path) for path in (f"{directory}/{f.name}" for f in files)}
    base = None if files[0].base is None else files[0].base.encode()

    def took(commit: bytes, path: str, blob: bytes | None) -> bool:
        if history.blob(commit, path) != blob:
            return False
        # A line cut before the file was added lacks it too, having removed nothing.
        return blob is not None or any(
            history.blob(parent, path) is not None for parent in history.parents(commit)
        )

    return any(
        all(took(commit, path, blob) for path, blob in held.items())
        for commit in history.since(base)
    )


def _holds(
    files: list[ReviewBranchFile], snapshot: _Snapshot, tree: Upstream, change: CatalogueChange
) -> bool:
    """Whether a review branch already holds what this fetch would write, at any revision."""
    held: dict[str, Any] = {}
    for file in files:
        try:
            doc = None if file.removed else yaml_load_string(file.content)
        except STORED_YAML_ERRORS:
            return False
        if not file.removed and not isinstance(doc, dict):
            return False
        held[file.name.removesuffix(".yaml")] = doc
    record = held.pop(FETCH_RECORD, None)
    if record is None and snapshot.record is not None:
        record = snapshot.record.to_doc()
    written: dict[str, Any] = {key: item.to_doc() for key, item in change.writes.items()}
    written |= dict.fromkeys(change.deletions)
    new = _record(snapshot, tree, change)
    # Neither an upstream commit nor what couldn't be read is a change to any item.
    apart = ("revision", "problems")
    before = {key: value for key, value in (record or {}).items() if key not in apart}
    after = {key: value for key, value in new.items() if key not in apart}
    return held == written and before == after


def _review_of(
    forge: ForgeProvider | None,
    base: str,
    name: str,
    branch: str,
    deadline: Deadline,
    *,
    asks: bool,
) -> PullRequest | None:
    """The pull request of a waiting *branch*, opened where *asks* and it never had one.

    None where the forge doesn't say, so a review is neither opened twice nor passed over.
    """
    if forge is None:
        return None
    try:
        if isinstance(forge, ReviewRecords):
            found = forge.find_pull_request(head=branch, base=base, seconds=deadline.remaining())
            if found is not None:
                return found
        if not asks:
            return None
        return forge.open_pull_request(
            head=branch,
            base=base,
            title=f"cfg({name}): fetch",
            body=f"A fetch of the feed {name}, which waits for review.",
        )
    except ForgeError as exc:
        if not exc.exists:
            logger.warning(
                "A review was not found or opened",
                feed=name,
                branch=branch,
                reason=failure_reason(exc),
            )
        return None


def _read_upstream(
    deps: FetchDeps, name: str, feed: Feed, known: str | None, deadline: Deadline
) -> Upstream | None:
    try:
        check_reach(feed, deps.settings)
    except BlockedUrlError as exc:
        why = _BLOCKED.get(exc.code, "the engine may not call it")
        raise _Refused(f"couldn't fetch from {host_of(feed.location)}: {why}") from None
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
            fault, why = type(exc).__name__, failure_reason(exc)
            said = why if fault in why else f"{fault}, {why}"
            raise _Refused(
                f"secret_path can't be read from the {deps.secrets.provider} backend: {said}"
            ) from exc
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
        broken=snapshot.broken_items,
    )


def _stops(snapshot: _Snapshot, change: CatalogueChange) -> list[str]:
    return stopped_rules(
        {name: rule.item for name, rule in snapshot.rules.items()},
        # A broken item has no labels to match, so its running rule counts as asked for.
        lambda item: item in snapshot.broken_items or snapshot.asks_for(snapshot.items.get(item)),
        lambda item: (
            (
                item in snapshot.broken_items
                and item not in change.catalogue
                and item not in change.deletions
            )
            or snapshot.asks_for(change.catalogue.get(item))
        ),
    )


def stops_hash(stops: list[str]) -> str:
    """What names a list of rules a person was shown."""
    return hashlib.sha256("\n".join(stops).encode()).hexdigest()[:32]


def _record(snapshot: _Snapshot, tree: Upstream, change: CatalogueChange) -> dict[str, Any]:
    return FetchRecord.model_validate(
        {**snapshot.feed.origin, "revision": tree.revision, "problems": list(change.problems)}
    ).to_doc()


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
    record = _record(snapshot, tree, change)
    writes = [(CATALOGUE, item_name(name, FETCH_RECORD), record)]
    writes += [
        (CATALOGUE, item_name(name, item_id), item.to_doc())
        for item_id, item in sorted(change.writes.items())
    ]
    deletions = [(CATALOGUE, item_name(name, item_id)) for item_id in change.deletions]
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


def _waits(files: list[ReviewBranchFile], review: PullRequest | None) -> FetchResult:
    closed = review is not None and review.closed
    return FetchResult(
        FetchState.WAITING,
        "the review of this change was closed" if closed else "the last fetch is not merged yet",
        branch=files[0].branch,
        branch_at=files[0].committed_at,
        pr_url=(review.url or None) if review is not None else None,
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
        closed: list[tuple[list[ReviewBranchFile], PullRequest]] = []
        repo = deps.crud.repo
        waiting = _waiting_reviews(deps.crud, name, repo.branch_heads()) if reviewed else []
        for files in waiting:
            deadline.check()
            review = _review_of(
                deps.posture.forge,
                repo.branch,
                name,
                files[0].branch,
                deadline,
                asks=not dry_run,
            )
            if review is None or not review.closed:
                return _waits(files, review)
            closed.append((files, review))
        if snapshot.key != read_for:
            tree = _read_upstream(deps, name, snapshot.feed, snapshot.known_revision, deadline)
            read_for = snapshot.key
        if tree is None:
            revision = snapshot.record.revision if snapshot.record is not None else None
            return FetchResult(FetchState.UNCHANGED, revision=revision)

        change = _change(deps, snapshot, tree, deadline)
        for files, review in closed:
            if _holds(files, snapshot, tree, change):
                return _waits(files, review)
        stops = _stops(snapshot, change)
        titles = {name: snapshot.rules[name].title for name in stops}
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
                stops_titles=titles,
                stops_hash=stops_hash(stops) if large and not reviewed else "",
            )
        if large and not reviewed and confirm != stops_hash(stops):
            return FetchResult(
                FetchState.HELD,
                f"it would stop {len(stops)} of {len(snapshot.rules)} running rules",
                revision=tree.revision,
                stops=tuple(stops),
                stops_titles=titles,
                stops_hash=stops_hash(stops),
            )
        held.check()
        try:
            outcome = _commit(deps, name, snapshot, tree, change, actor=actor, stops=stops)
        except ConcurrencyConflictError:
            snapshot = _snapshot(deps.crud, name)
            continue
        if not outcome.changed:
            return FetchResult(FetchState.UNCHANGED, revision=tree.revision)
        return FetchResult(
            FetchState.REVIEW if outcome.review_required else FetchState.FETCHED,
            revision=tree.revision,
            commit=outcome.commit_sha,
            branch=outcome.branch,
            pr_url=outcome.pr_url,
        )
    return FetchResult(FetchState.BUSY, "the deploy repo kept changing under the fetch")


def _fault(exc: ForgeError | OSError) -> str:
    """:func:`failure_reason`, naming the forge's host where the forge refused."""
    refused = exc.__cause__
    if isinstance(exc, ForgeError) and isinstance(refused, httpx2.HTTPStatusError):
        host = host_of(str(refused.request.url))
        return f"the forge at {host} answered HTTP {refused.response.status_code}"
    return failure_reason(exc)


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
    except (_Refused, UpstreamError, LeaseLostError, ProblemError) as exc:
        why = str(exc)
    except (ForgeError, OSError) as exc:
        why = f"the fetch failed: {_fault(exc)}"
    logger.warning("A feed was not fetched", feed=name, reason=why)
    return FetchResult(FetchState.FAILED, why)
