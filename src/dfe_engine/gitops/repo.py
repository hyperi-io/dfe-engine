#  Project:      dfe-engine
#  File:         gitops/repo.py
#  Purpose:      Git mechanics for the deploy-specific gitops repo (dulwich)
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Git mechanics for the deploy-specific gitops repo.

Uses ``dulwich.porcelain`` (the same library scalo's DirectoryConfigStore
uses internally) so there is no shell-out to ``git``.

Every remote op goes through :meth:`GitopsRepo._remote_op`: dulwich writes the
remote URL verbatim to its ``errstream`` and into its failure messages, and on the
HTTPS path that URL carries the deploy token (F-GITOPS-TOKEN).

A read's remote calls are held to the ``gitops.read`` timeout and a failure leaves
the clone serving what it has. A write's fetch and push take the longer
``gitops.write`` timeout, and a transient failure is retried inside that budget
before the write raises :class:`GitopsUnavailableError`, which the API answers 503.
Once enough writes in a row run out of budget, a circuit breaker answers the next
ones the same way at once, without calling the forge, until a probe write gets
through.
"""

import math
import os
import re
import shutil
import stat
import sys
import threading
import time
import zlib
from collections.abc import Callable, Collection, Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeVar, cast

from dulwich import porcelain
from dulwich.errors import (
    ChecksumMismatch,
    FileFormatException,
    NotTreeError,
    ObjectFormatException,
)
from scalo.logger import logger
from scalo.resilience import (
    CircuitBreaker,
    CircuitBreakerConfig,
    CircuitState,
    ReconnectingResilience,
    ResilienceConfig,
    ServiceUnavailable,
)

from ..outbound_tls import OutboundTls
from ..settings import GitopsPackSettings, GitopsReadSettings, GitopsWriteSettings
from .branch_history import BranchHeads, TrackedHistory, damaged_object_errors
from .dulwich_auth import (
    RedactingErrStream,
    authed_https_url,
    lower_scheme,
    redact_credentials,
    remove_reflogs,
    scrub_remote_credentials,
)
from .dulwich_transport import (
    HTTP_SCHEMES,
    as_path_bytes,
    default_git_config,
    fetch_url,
    pool_manager,
    tls_context,
)
from .metrics import GitopsMetrics, WriteOp

if TYPE_CHECKING:
    import urllib3
    from dulwich.client import FetchPackResult, LsRemoteResult, SendPackResult
    from dulwich.config import Config
    from dulwich.objects import Commit

T = TypeVar("T")


# urllib3 refuses a timeout of zero, which is what a retry started at the budget's end
# would otherwise get.
_MIN_ATTEMPT_TIMEOUT_SECONDS = 0.05

# dulwich reports a non-200 answer only in its message. These are the ones a forge or
# its proxy gives while restarting or overloaded.
_TRANSIENT_HTTP_STATUS = re.compile(r"unexpected http resp (?:408|429|5\d\d)\b")

# Writes already run one at a time under the writer lock, so a second probe slot
# could never be used.
_BREAKER_PROBES = 1

# An object that does not read back, which is damage to the clone rather than a disk
# refusing a write.
_CORRUPT_OBJECT = (ChecksumMismatch, FileFormatException, ObjectFormatException, zlib.error)


@dataclass(slots=True)
class _WriteOutcome:
    """What the remote calls of one write have shown the breaker so far."""

    # The breaker admitted this write, so it owes the breaker an outcome.
    admitted: bool = False
    # Admitted as the half-open probe, which must end however the write does.
    probing: bool = False
    # A call got an answer from the forge, a refusal included.
    answered: bool = False
    # A call ran out of budget, and the breaker was told.
    failed: bool = False


def _corruption_fields(exc: BaseException) -> dict[str, str]:
    """Log fields for a corrupt object: the error, its reason, and the SHA where it has one.

    dulwich's pack loop does not say which object it was reading, so only a checksum
    mismatch names the object.
    """
    fields = {"error": type(exc).__name__, "reason": str(exc)}
    if isinstance(exc, ChecksumMismatch):
        fields["sha"] = exc.expected
    return fields


def _is_transient(exc: BaseException, *, outer: BaseException | None = None) -> bool:
    """Whether a remote op failed in a way another attempt could fix.

    dulwich wraps a urllib3 failure in ``GitProtocolError``, so the chain is walked
    rather than the outer type alone: every ``__cause__``, and a ``__context__`` only
    where Python did not suppress it. The walk stops at ``outer`` -- the exception
    already being handled when the op began, a caller's or an earlier attempt's --
    and at any GitopsRemoteError below the top, because neither describes this
    failure. A refusal, a diverged ref, a missing repo or bad credentials are not
    transient: another attempt fails the same way.
    """
    import urllib3.exceptions
    from dulwich.errors import GitProtocolError, HangupException

    transient_types = (
        TimeoutError,
        ConnectionError,
        HangupException,
        urllib3.exceptions.TimeoutError,
        urllib3.exceptions.ProtocolError,
    )
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and current is not outer and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, GitopsRemoteError):
            return current is exc and current.transient
        if isinstance(current, transient_types):
            return True
        if isinstance(current, GitProtocolError) and _TRANSIENT_HTTP_STATUS.search(str(current)):
            return True
        if current.__cause__ is not None:
            current = current.__cause__
        elif current.__suppress_context__:
            current = None
        else:
            current = current.__context__
    return False


# Where a clone is made before it is moved into the tree.
_CLONE_STAGING = ".clone-staging"
# In ``.git``: the paths of a write that hasn't finished, for a process killed part way.
_UNFINISHED_WRITE = "dfe-unfinished-write"
# What a HEAD that names something holds: a branch or a commit SHA.
_HEAD_NAMES = re.compile(rb"ref: refs/|[0-9a-f]{40}")
_TAKE_OFF = "take off "
# The held repo this context is taking up.
_TAKING_UP: ContextVar[GitopsRepo | None] = ContextVar("dfe_gitops_taking_up", default=None)
# The clones whose head this scope has already taken. None outside a scope.
_READ_SCOPE: ContextVar[set[GitopsRepo] | None] = ContextVar("dfe_gitops_read_scope", default=None)


@contextmanager
def read_scope() -> Generator[None]:
    """Answer every read in this block from one view of the deploy repo.

    A request reads many documents and a listing reads them all, so without this
    each one pays its own ref advertisement. The first read takes the remote's head
    and the rest of the block reuses it. The next block asks again. Outside a scope
    -- the CLI, background work -- every read asks, which is what they want.
    """
    # Restored by setting the previous value, not by resetting a token: a token
    # reset raises when the block exits in a different context (see tags_context).
    previous = _READ_SCOPE.get()
    _READ_SCOPE.set(set())
    try:
        yield
    finally:
        _READ_SCOPE.set(previous)


class GitopsRemoteError(RuntimeError):
    """A remote git op failed, with any URL credentials stripped from the message.

    Attributes:
        transient: Whether another attempt could succeed -- a timeout, a refused or
            reset connection, a 5xx -- rather than a failure retrying cannot fix.
        unconfirmed: A push went out and whether the remote holds it isn't known.
    """

    def __init__(self, message: str, *, transient: bool = False) -> None:
        super().__init__(message)
        self.transient = transient
        self.unconfirmed = False


class GitopsUnavailableError(GitopsRemoteError, ServiceUnavailable):
    """A write's remote call kept failing transiently until its retry budget ran out.

    Also raised without calling the forge while the write breaker is open. The API
    answers it 503 with ``Retry-After``: the deploy repo is unreachable, the request
    was not wrong.

    Attributes:
        remote: The deploy repo URL, credentials stripped.
        cloned: The repo is cloned, and the engine hasn't been able to start from it.
        unrecovered: The clone holds what a failed rollback left.
        retry_after_seconds: How long a caller should wait before trying again.
    """

    def __init__(self, message: str, *, waking: bool = False) -> None:
        super().__init__(message, transient=True)
        self.waking = waking
        self.remote = ""
        self.cloned = False
        self.unrecovered = False
        self.retry_after_seconds = 1


class GitopsRefusedError(GitopsRemoteError):
    """The remote answered a push and refused a ref."""


class DamagedReviewError(GitopsRemoteError):
    """A git object of a review branch is missing or damaged, so what it changes isn't known."""

    def __init__(self, ref: bytes, cause: Exception) -> None:
        super().__init__(f"review branch {_branch_name(ref)} has a damaged git object: {cause}")


class GitopsDivergedError(GitopsRemoteError):
    """This clone holds a commit the remote branch does not, so it cannot fast-forward.

    Attributes:
        local: The clone's head commit SHA.
        remote: The remote branch's head commit SHA.
    """

    def __init__(self, branch: str, local: str, remote: str) -> None:
        super().__init__(
            f"the deploy repo clone diverged from {branch}: local {local[:12]} "
            f"is not behind remote {remote[:12]}"
        )
        self.local = local
        self.remote = remote


class GitopsHandEditsError(Exception):
    """A fast-forward would write over files changed by hand and not committed.

    Attributes:
        paths: The files, repo-relative.
    """

    def __init__(self, paths: list[str]) -> None:
        super().__init__("the gitops clone holds files changed and not committed")
        self.paths = paths


class GitopsPathEscapeError(ValueError):
    """A write's directory resolves, through a committed symlink, outside the checkout."""


class GitopsIgnoredPathError(ValueError):
    """A write's files are ones the deploy repo's ``.gitignore`` keeps out of git."""

    def __init__(self, paths: Sequence[str]) -> None:
        super().__init__(f"the deploy repo's .gitignore leaves out {', '.join(paths[:5])}")
        self.paths = tuple(paths)


class GitopsHeadMovedError(Exception):
    """A conditional write found the deploy repo's head moved off the revision it was made on.

    Attributes:
        expected: The revision the write was made against.
        head: The head this clone holds now.
    """

    def __init__(self, *, expected: str, head: str) -> None:
        super().__init__(f"the deploy repo moved from {expected[:12]} to {head[:12]}")
        self.expected = expected
        self.head = head


class GitopsPutBackError(Exception):
    """A write found the clone held and put it right, and staged nothing of its own.

    Attributes:
        head: The head this clone holds now.
    """

    def __init__(self, head: str | None) -> None:
        super().__init__("the gitops clone held an undone write, so read again before writing")
        self.head = head


class GitopsFileExistsError(Exception):
    """A create-only write found its file on main, or on a review branch not yet merged.

    Attributes:
        path: The repo-relative path that is taken.
        branch: The review branch that holds it, None when it is on main.
    """

    def __init__(self, path: str, branch: str | None = None) -> None:
        super().__init__(f"{path} is already in the deploy repo")
        self.path = path
        self.branch = branch


@dataclass
class PublishResult:
    """Outcome of a publish: what changed and the resulting commit."""

    changed: bool
    files: list[str] = field(default_factory=list)
    commit_sha: str | None = None
    pushed: bool = False
    # Set to the short-lived branch name when the commit was routed to a review
    # branch (PR mode) instead of the tracked branch. None => committed to main.
    branch: str | None = None


@dataclass(frozen=True, slots=True)
class Recovered:
    """What :meth:`GitopsRepo.recover_unfinished` put right. False where that was nothing."""

    paths: tuple[str, ...] = ()
    """The paths put back (the write's, then any other edit not committed), then the lock files."""
    taken_off: str | None = None
    """The commit taken off the tracked branch."""
    unasked: str = ""
    """Why the remote couldn't say whether it holds that commit."""

    def __bool__(self) -> bool:
        return bool(self.paths or self.taken_off)


@dataclass(frozen=True, slots=True)
class ReviewBranchFile:
    """A file a review branch changes, and what the branch's merge base held there."""

    branch: str
    name: str
    content: str
    base_content: str | None
    message: str = field(default="", compare=False)
    """The message of the branch's last commit that is no merge, which names who made it."""
    committed_at: int = field(default=0, compare=False)
    """When that commit was made, in seconds since the epoch."""
    base: str | None = field(default=None, compare=False)
    """The commit id of that merge base, None when the branches share no history."""
    removed: bool = False
    """Whether the branch removes the file, where *content* is empty."""


@dataclass(frozen=True, slots=True)
class UnmergedBranch:
    """A review branch whose head isn't in the tracked branch's history.

    Attributes:
        name: The branch.
        head: Its head.
        base: Its merge base with the tracked branch, None when they share no history.
        committed_at: When its last commit that is no merge was made, in seconds since the epoch.
    """

    name: str
    head: bytes
    base: bytes | None
    committed_at: int


# Every review branch gitcrud opens is named under this (gitcrud/routing.pr_branch_name).
_REVIEW_REF_PREFIX = b"refs/heads/dfe/"


type Admit = Callable[[Mapping[str, str | bytes], list[str]], None]
"""Judges a write's files and removals against the tree they go onto, raising to refuse it."""


@dataclass(slots=True)
class _Batch:
    """The net writes of an open batch, and the subject of each write that changed a file."""

    message: str
    owner: int
    artifacts: dict[str, str | bytes] = field(default_factory=dict)
    deletions: set[str] = field(default_factory=set)
    subjects: list[str] = field(default_factory=list)
    # Set by a conditional write, so a push that loses its race raises rather than re-applies.
    expected_head: str | None = None
    admit: Admit | None = None

    def record(self, artifacts: Mapping[str, str | bytes], deletions: list[str]) -> None:
        """Fold one write into the net set: the last write or removal of a path wins."""
        for rel, content in artifacts.items():
            self.artifacts[rel] = content
            self.deletions.discard(rel)
        for rel in deletions:
            self.deletions.add(rel)
            self.artifacts.pop(rel, None)

    def commit_message(self) -> str:
        """The batch's own subject, with every write it carries listed in the body."""
        subjects = list(dict.fromkeys(s for s in self.subjects if s))
        if not subjects:
            return self.message
        return self.message + "\n\n" + "\n".join(f"- {s}" for s in subjects)


def _directory_blobs(
    repo: Any, commit: bytes | None, directory: str, *, nested: bool = False
) -> dict[bytes, bytes]:
    """Each file in ``directory`` at ``commit``, by name, to its blob id.

    One in a directory below it is left out, or with *nested* is named by its path.

    Raises:
        KeyError: The commit or a tree on the way is missing.
    """
    from dulwich.object_store import iter_tree_contents

    if commit is None:
        return {}
    tree_id = repo[commit].tree
    tree = repo[tree_id]
    for name in filter(None, directory.encode().split(b"/")):
        if name not in tree or not stat.S_ISDIR(tree[name][0]):
            return {}
        tree_id = tree[name][1]
        tree = repo[tree_id]
    entries = iter_tree_contents(repo.object_store, tree_id) if nested else tree.items()
    return {entry.path: entry.sha for entry in entries if stat.S_ISREG(entry.mode)}


def _branch_name(ref: bytes) -> str:
    return ref.removeprefix(b"refs/heads/").decode("utf-8", errors="replace")


def _log_left_out(ref: bytes, exc: Exception) -> None:
    logger.warning(
        "Review branch left out: a git object of it is damaged",
        branch=_branch_name(ref),
        error=str(exc),
    )


def _file_name(name: bytes) -> str:
    return name.decode("utf-8", errors="replace")


def _text(blob: Any) -> str:
    return blob.data.decode("utf-8", errors="replace")


def _last_own_commit(repo: Any, head: bytes) -> Any:
    """The review branch's last commit that is no merge.

    A forge's "update branch" merges main in, under its own message, and keeps the branch
    as the first parent.
    """
    commit = repo[head]
    while len(commit.parents) > 1 and commit.parents[0] in repo:
        commit = repo[commit.parents[0]]
    return commit


def _blob_changes(repo: Any, commit: Any) -> set[tuple[bytes, bytes | None, bytes | None]]:
    """Each path *commit* changes, with the blob before it and the blob after."""
    from dulwich.diff_tree import tree_changes

    before = repo[commit.parents[0]].tree if commit.parents else None
    changes = list(tree_changes(repo.object_store, before, commit.tree))
    olds = {old.path: old.sha for old in (c.old for c in changes) if old and old.path}
    news = {new.path: new.sha for new in (c.new for c in changes) if new and new.path}
    return {(path, olds.get(path), news.get(path)) for path in olds | news}


def _carries(repo: Any, head: bytes, commit: Any) -> bool:
    """Whether the branch at *head* was made to carry *commit*'s change, and still does.

    That is the same message, which names the actor, and the same files going from the same
    contents to the same contents.
    """
    own = _last_own_commit(repo, head)
    if own.message != commit.message:
        return False
    try:
        changes = _blob_changes(repo, commit)
        return _blob_changes(repo, own) == changes and all(
            _directory_blobs(repo, head, directory.decode()).get(name) == new
            for path, _, new in changes
            for directory, _, name in (path.rpartition(b"/"),)
        )
    except KeyError:  # a shallow clone's edge
        return False


def _holds_any(repo: Any, head: bytes, paths: Iterable[str]) -> str | None:
    """The first of *paths* in *head*'s tree, under any case of its name, or None."""
    for path in paths:
        directory, _, name = path.rpartition("/")
        held = {_file_name(file).casefold() for file in _directory_blobs(repo, head, directory)}
        if name.casefold() in held:
            return path
    return None


def _is_ancestor(repo: Any, ancestor: bytes, head: bytes) -> bool:
    """Whether *head*'s history holds *ancestor*, or is it, whatever times the commits carry.

    dulwich's ``can_fast_forward`` looks at no commit older than *ancestor*, and so misses it
    under one from a clock that runs behind. False where a commit is missing.
    """
    from dulwich.graph import find_merge_base
    from dulwich.objects import ObjectID

    try:
        return ancestor in find_merge_base(repo, [ObjectID(ancestor), ObjectID(head)])
    except KeyError:
        return False


def _merge_base(repo: Any, head: bytes, tracked: bytes) -> bytes | None:
    """The merge base of *head* and *tracked*, or None for unrelated ones and a missing commit.

    dulwich lists an ancestor of the merge base beside it when commit times are equal or run
    backwards.
    """
    from dulwich.graph import find_merge_base
    from dulwich.objects import ObjectID

    try:
        bases = find_merge_base(repo, [ObjectID(head), ObjectID(tracked)])
    except KeyError:
        return None
    for base in bases:
        if not any(base != other and _is_ancestor(repo, base, other) for other in bases):
            return base
    return None


def _in_history(repo: Any, tracked: bytes | None, heads: set[bytes]) -> set[bytes]:
    """Those of *heads* in *tracked*'s history, by one walk back to the oldest of them."""
    times: dict[bytes, int] = {}
    for head in heads:
        with suppress(*damaged_object_errors()):
            times[head] = repo[head].commit_time
    if tracked is None or not times:
        return set()
    heads, oldest = set(times), min(times.values())
    seen, queue = {tracked}, [tracked]
    while queue and not heads <= seen:
        try:
            commit = repo[queue.pop()]
        except damaged_object_errors():  # a shallow clone's edge too
            continue
        if commit.commit_time >= oldest:
            queue += (parent for parent in commit.parents if parent not in seen)
            seen.update(commit.parents)
    return heads & seen


def _branch_changes(
    repo: Any,
    ref: bytes,
    head: bytes,
    tracked: bytes | None,
    held: dict[bytes, bytes],
    directory: str,
    holds: Callable[[str, str, Callable[[], str]], bool] | None = None,
    *,
    nested: bool = False,
    deletions: bool = False,
) -> list[ReviewBranchFile]:
    """The files in ``directory`` that merging review branch ``ref`` would change.

    Of those, only the ones *holds* picks. It is asked first, since the walk that finds the
    merge base costs far more than one file. A file the tracked branch has *held* as the
    review branch does is left out before either. With *deletions* a file the branch
    removed, which the tracked branch still has, is listed with empty content.
    """
    branch = _branch_name(ref)
    own = _directory_blobs(repo, head, directory, nested=nested)
    files = {
        name: blob
        for name, blob in own.items()
        if held.get(name) != blob
        and (holds is None or holds(branch, _file_name(name), lambda blob=blob: _text(repo[blob])))
    }
    absent = held.keys() - own.keys() if deletions else set()
    if not files and not absent:
        return []
    base = None if tracked is None else _merge_base(repo, head, tracked)
    before = _directory_blobs(repo, base, directory, nested=nested)
    commit = _last_own_commit(repo, head)
    changed = []
    for name, blob in sorted(files.items()):
        if before.get(name) == blob:
            continue
        prior = before.get(name)
        changed.append(
            ReviewBranchFile(
                branch=branch,
                name=_file_name(name),
                content=_text(repo[blob]),
                base_content=None if prior is None else _text(repo[prior]),
                message=commit.message.decode("utf-8", errors="replace"),
                committed_at=commit.commit_time,
                base=None if base is None else base.decode(),
            )
        )
    changed += [
        ReviewBranchFile(
            branch=branch,
            name=_file_name(name),
            content="",
            base_content=_text(repo[before[name]]),
            message=commit.message.decode("utf-8", errors="replace"),
            committed_at=commit.commit_time,
            base=None if base is None else base.decode(),
            removed=True,
        )
        for name in sorted(absent & before.keys())
    ]
    return changed


class GitopsRepo:
    """A local working clone of the deploy-specific gitops repo.

    ``ensure()`` makes the working tree present (clone ``repo_url``, or init a
    fresh local repo when ``repo_url`` is empty). ``publish()`` writes a
    ``{path: content}`` artifact map, stages, commits only on change, and pushes
    when ``push`` is set and a remote is configured. ``read`` bounds a read's remote
    calls, and None takes the ``gitops.read`` defaults. ``write`` bounds and retries
    the fetch and push a write makes, and sets when its breaker opens. None takes
    the ``gitops.write`` defaults. ``pack`` sets when a commit packs the loose
    objects and when :meth:`consolidate_if_due` consolidates the packs, and None
    takes the ``gitops.pack`` defaults. ``tls`` is the ``forge`` connection's TLS profile
    and exception, which every HTTPS call to ``repo_url`` handshakes on, with
    ``public-rest`` for a public forge's host.
    """

    def __init__(
        self,
        *,
        local_path: str,
        repo_url: str = "",
        branch: str = "main",
        push: bool = False,
        username: str = "",
        token: str = "",
        author_name: str = "dfe-engine",
        author_email: str = "dfe-engine@hyperi.io",
        metrics: GitopsMetrics | None = None,
        read: GitopsReadSettings | None = None,
        write: GitopsWriteSettings | None = None,
        pack: GitopsPackSettings | None = None,
        tls: OutboundTls = OutboundTls(),
        attach_retry_seconds: float = 10.0,
        attach_retry_max_seconds: float = 300.0,
    ) -> None:
        # Set while what a killed process or a failed rollback left may still be in the tree.
        self._unrecovered = False
        #: The first and longest waits between tries to take up a repo that failed at start.
        self.attach_retry_seconds = attach_retry_seconds
        self.next_attach_seconds = attach_retry_seconds
        self.attach_retry_max_seconds = attach_retry_max_seconds
        # dulwich reads a relative path given to it as one below the repo.
        self._path = Path(local_path).absolute()
        self._repo_url = lower_scheme(repo_url)
        # Minted once here because each context loads the trust store.
        self._ssl_context = tls_context(self._repo_url, tls, connection="forge")
        self._branch = branch
        self._push = push
        self._username = username
        self._token = token
        self._author = f"{author_name} <{author_email}>".encode()
        self._metrics = metrics or GitopsMetrics()
        self._read = read if read is not None else GitopsReadSettings()
        self._write = write if write is not None else GitopsWriteSettings()
        self._pack = pack if pack is not None else GitopsPackSettings()
        # No pooled client to rebuild: every dulwich op builds its own, so a retry
        # only backs off.
        self._write_resilience = ReconnectingResilience(
            ResilienceConfig(
                wait_initial=self._write.wait_initial,
                wait_max=self._write.wait_max,
                wait_multiplier=self._write.wait_multiplier,
                budget_seconds=self._write.budget_seconds,
                waking_budget_seconds=self._write.budget_seconds,
            ),
            name="gitops deploy repo",
            is_transient=lambda exc: isinstance(exc, GitopsRemoteError) and exc.transient,
            is_reconnectable=lambda _exc: False,
            reconnect=lambda: None,
            unavailable_exc=GitopsUnavailableError,
        )
        self._write_breaker = CircuitBreaker(
            "gitops.write",
            CircuitBreakerConfig(
                failure_threshold=self._write.failure_threshold,
                failure_window=self._write.failure_window_seconds,
                reset_timeout=self._write.reset_timeout,
                half_open_max_calls=_BREAKER_PROBES,
            ),
        )
        # The open write's breaker outcome, held under the writer lock.
        self._outcome: _WriteOutcome | None = None
        # When the write breaker last opened, so a rejection can say when to come back.
        self._breaker_opened_at = 0.0
        # The working tree: held to change it or read it, never across a push.
        self._lock = threading.RLock()
        # One writer at a time, push included: a reset between a commit and its push
        # drops the commit, so anything that resets the tree takes this first.
        self._write_lock = threading.RLock()
        # Set between a tracked-branch commit and the end of its push.
        self._pushing = False
        # How deep this thread is in read_locked blocks: a nested read must not wait for
        # the writer lock while holding the tree lock a writer is waiting on.
        self._reads = threading.local()
        # A refresh runs on every read, so an unreachable remote is reported on the
        # transition rather than once per read.
        self._refresh_failed = False
        # Every commit past the threshold tries to pack, so a pack directory that
        # refuses writes is reported on the transition rather than once per commit.
        self._pack_failed = False
        # ensure() can run once per request, so a config it cannot write is reported on
        # the transition rather than once per call.
        self._auto_gc_left_on = False
        # The open batch() block's writes.
        self._batch: _Batch | None = None
        # Set from a failed clone at start until the engine has taken the repo up.
        self._held = False

    @property
    def path(self) -> Path:
        """Working-tree path of the local clone."""
        return self._path

    @property
    def attached(self) -> bool:
        """Whether the tree may be read and written. Always, with no remote and not held."""
        if self._held and _TAKING_UP.get() is not self:
            return False
        if not self._repo_url:
            return True
        # ensure() moves .git into place last, so it is there only with the whole tree.
        return (self._path / ".git").exists()

    @property
    def held(self) -> bool:
        """Whether the engine is still waiting to take this repo up."""
        return self._held

    def hold(self) -> None:
        """Answer every operation as not cloned until :meth:`release`."""
        self._held = True

    def release(self) -> None:
        """Serve the repo."""
        self._held = False

    @contextmanager
    def taking_up(self) -> Generator[None]:
        """Let the caller, and threads that copy its context, work on a held repo."""
        token = _TAKING_UP.set(self)
        try:
            yield
        finally:
            _TAKING_UP.reset(token)

    def require_attached(self) -> None:
        """Stop an operation that needs the deploy repo while there is none to serve.

        Raises:
            GitopsUnavailableError: The deploy repo is not cloned, or not yet taken up.
        """
        if not self.attached:
            raise self._not_serving("gitops deploy repo is not attached yet")

    def _not_serving(self, message: str) -> GitopsUnavailableError:
        """The 503 for a repo the engine can't use yet."""
        exc = GitopsUnavailableError(message)
        exc.remote = redact_credentials(self._repo_url)
        exc.cloned = (self._path / ".git").exists()
        exc.retry_after_seconds = math.ceil(self.next_attach_seconds)
        return exc

    def _require_recovered(self) -> Recovered:
        """Put right what a failed rollback left, before another write goes in.

        Caller holds the writer lock.

        Raises:
            GitopsUnavailableError: It can't be put right yet.
        """
        if not self._unrecovered:
            return Recovered()
        try:
            return self.recover_unfinished()
        except Exception as exc:
            logger.error(
                "Deploy repo clone not recovered: every write to it answers 503 until it is",
                path=str(self._path),
                error=str(exc),
            )
            held = GitopsUnavailableError("the gitops clone holds a write not yet undone")
            held.remote = redact_credentials(self._repo_url)
            held.unrecovered = True
            held.retry_after_seconds = math.ceil(self.attach_retry_seconds)
            raise held from exc

    def _require_unheld(self) -> None:
        """Stop a write whose caller may have read what a failed rollback left.

        Caller holds the writer lock.

        Raises:
            GitopsPutBackError: Something was put back, so the caller reads again.
            GitopsUnavailableError: It can't be put right yet.
        """
        if self._require_recovered():
            raise GitopsPutBackError(self.head_revision())

    @property
    def branch(self) -> str:
        """The tracked branch (commit/push target, and the PR base)."""
        return self._branch

    def merge_target(self) -> str:
        """The branch a review is merged into by hand.

        A clone that does not push commits to whichever branch it has checked out,
        which need not be the tracked one. A detached HEAD reads as the tracked one.
        """
        if self.pushes():
            return self._branch
        with self._lock:
            try:
                return porcelain.active_branch(str(self._path)).decode()
            except IndexError, KeyError, ValueError:
                return self._branch

    def head_revision(self) -> str | None:
        """Current HEAD commit SHA, or None for an empty repo (no commits yet).

        Used as the optimistic-concurrency version token: a read returns it, a
        write requires it, and a moved HEAD means a conflict.
        """
        from dulwich.repo import Repo

        self.require_attached()
        try:
            with Repo(str(self._path)) as repo:
                return repo.head().decode()
        except KeyError, FileNotFoundError:
            return None

    def tree_ids(self, directories: Sequence[str]) -> tuple[str, ...]:
        """The git tree id of each directory at HEAD, empty for one that isn't there."""
        from dulwich.object_store import tree_lookup_path
        from dulwich.objects import Commit
        from dulwich.repo import Repo

        self.require_attached()
        found = []
        with Repo(str(self._path)) as repo:
            try:
                commit = repo[repo.head()]
            except KeyError:
                commit = None
            for directory in directories:
                tree_id = ""
                if isinstance(commit, Commit):
                    try:
                        _, sha = tree_lookup_path(repo.get_object, commit.tree, directory.encode())
                        tree_id = sha.decode()
                    except KeyError:
                        tree_id = ""
                found.append(tree_id)
        return tuple(found)

    @property
    def has_remote(self) -> bool:
        """True when a remote deploy repo is configured (vs a local-only init)."""
        return bool(self._repo_url)

    def read_remote_file(self, rel: str) -> str | None:
        """Fetch the deploy repo and return ``rel``'s content at remote ``<branch>``.

        Read-only: fetches objects into the local store and reads the blob at the
        REMOTE branch head straight from the fetch result -- it never touches the
        working tree, makes a merge commit, or relies on remote-tracking refs (which
        a targeted fetch does not update). Used by the review-PR merge poll so a PR
        an operator merged on the forge is seen without recloning the pod. Returns
        None when there is no remote, the remote branch is unknown, or the path is
        absent in that tree.
        """
        if not self._repo_url:
            return None
        self.require_attached()
        from dulwich.object_store import tree_lookup_path
        from dulwich.objects import Blob, Commit
        from dulwich.repo import Repo

        result = self._remote_op(
            lambda errstream: self._fetch(errstream, timeout=self._read.timeout_seconds)
        )
        self._scrub_remote()
        head = result.refs.get(b"refs/heads/" + self._branch.encode())
        if head is None:
            return None
        with Repo(str(self._path)) as repo:
            try:
                commit = repo[head]
                if not isinstance(commit, Commit):
                    return None
                _mode, blob_sha = tree_lookup_path(repo.get_object, commit.tree, rel.encode())
            except KeyError:
                return None
            blob = repo[blob_sha]
            # A path naming a directory resolves to a tree, which is no file's content.
            if not isinstance(blob, Blob):
                return None
            return blob.data.decode("utf-8")

    def review_branch_files(
        self,
        directory: str,
        *,
        bound: Literal["read", "write"] = "write",
        fetch: bool = True,
        heads: BranchHeads | None = None,
        only: Callable[[str], bool] | None = None,
        holds: Callable[[str, str, Callable[[], str]], bool] | None = None,
        unmerged: Callable[[str], None] | None = None,
        nested: bool = False,
        deletions: bool = False,
        leave_out_damaged: bool = False,
    ) -> list[ReviewBranchFile]:
        """Each file directly in ``directory`` that merging a review branch would change.

        A pushing clone reads the remote's review branches, so deleting a merged or
        abandoned one there releases what it carried. Any other clone reads its own. Each
        file is compared with the branch's merge base with the tracked branch.

        A branch in the tracked branch's history lists nothing, and neither does a file the
        tracked branch holds byte for byte, as it does after a squash or a rebase. Once the
        tracked branch edits or deletes a squashed file, the branch counts as waiting again.
        A review closed without merging counts until its branch is deleted, since git records
        no close.

        Args:
            directory: The repo-relative directory, such as ``config/hunts``.
            bound: How a pushing clone's fetch waits on the forge. ``write`` takes a
                write's timeout and retries, for a check a write is waiting on.
                ``read`` takes the read timeout and fails once, for a caller that
                carries on without the answer.
            fetch: False reads the branches this clone already holds and never
                reaches the forge, for a caller an anonymous request can drive.
            heads: The branches to look at, from :meth:`branch_heads`, instead of a new read.
            only: Picks the branches to read by name. None reads every one.
            holds: Picks the files to list by branch, name and a call that reads one. A branch with
                none is never compared with the tracked branch, which walks their history.
            unmerged: Told the name of each picked branch that the tracked branch's
                history does not hold.
            nested: Look in the directories below it as well, naming each file by its path.
            deletions: List the files a branch removes as well, with empty content.
            leave_out_damaged: Log a branch with a damaged git object and leave it out, for a
                listing that decides nothing.

        Returns:
            The changed files, by branch and then name.

        Raises:
            DamagedReviewError: A picked branch has a damaged git object.
            GitopsUnavailableError: The forge stayed unreachable for the write budget.
            GitopsRemoteError: The fetch failed.
        """
        from dulwich.repo import Repo

        if heads is None:
            heads = self.branch_heads(bound=bound, fetch=fetch)
        refs, tracked = heads.refs, heads.tracked
        found: list[ReviewBranchFile] = []
        picked = {
            ref: head
            for ref, head in sorted(refs.items())
            if ref.startswith(_REVIEW_REF_PREFIX) and (only is None or only(_branch_name(ref)))
        }
        with Repo(str(self._path)) as repo:
            held = _directory_blobs(repo, tracked, directory, nested=nested)
            merged: set[bytes] = set()
            if unmerged is not None:
                merged = _in_history(repo, tracked, set(picked.values()))
            for ref, head in picked.items():
                if head in merged:
                    continue
                if unmerged is not None:
                    unmerged(_branch_name(ref))
                try:
                    found += _branch_changes(
                        repo,
                        ref,
                        head,
                        tracked,
                        held,
                        directory,
                        holds,
                        nested=nested,
                        deletions=deletions,
                    )
                except damaged_object_errors() as exc:
                    if not leave_out_damaged:
                        raise DamagedReviewError(ref, exc) from exc
                    _log_left_out(ref, exc)
        return found

    def branch_heads(
        self, *, bound: Literal["read", "write"] = "write", fetch: bool = True
    ) -> BranchHeads:
        """Every branch from one read: the remote's for a pushing clone, else this clone's own.

        Args:
            bound: How a pushing clone's fetch waits on the forge
                (:meth:`review_branch_files`).
            fetch: False reads the branches this clone already holds.

        Returns:
            The branches, whose objects this clone then has.

        Raises:
            GitopsUnavailableError: The forge stayed unreachable for the write budget.
            GitopsRemoteError: The fetch failed.
        """
        from dulwich.repo import Repo

        self.require_attached()
        if fetch and self.pushes():
            with self._write_lock:
                refs = self._fetch_refs(write=bound == "write")
            return BranchHeads(refs, refs.get(b"refs/heads/" + self._branch.encode()))
        # A clone that does not push commits to whichever branch it checked out.
        with self._lock, Repo(str(self._path)) as repo:
            refs: dict[bytes, bytes] = dict(repo.get_refs().items())
        return BranchHeads(refs, refs.get(b"HEAD"))

    def listed_branch_heads(self) -> BranchHeads:
        """Every branch as the remote lists it now, for a read that mustn't wait on a write.

        It fetches nothing, so a branch whose commit this clone hasn't got yet is left out.
        A remote that doesn't answer inside the read timeout, or a clone that doesn't push,
        gives this clone's own branches.

        Raises:
            GitopsUnavailableError: The deploy repo is not attached.
        """
        return self.heads_among(self.listed_refs())

    def listed_refs(self) -> dict[bytes, bytes] | None:
        """Every ref the remote lists now, None where it doesn't answer or this clone doesn't push.

        Call it outside :meth:`read_locked`, which nothing may hold across a network call.

        Raises:
            GitopsUnavailableError: The deploy repo is not attached.
        """
        self.require_attached()
        if not self.pushes():
            return None
        try:
            listed = self._remote_op(lambda _errstream: self._ls_remote()).refs
        except GitopsRemoteError as exc:
            self._note_unreachable(exc)
            return None
        return {ref: sha for ref, sha in listed.items() if sha is not None}

    def heads_among(self, listed: Mapping[bytes, bytes] | None) -> BranchHeads:
        """Those of the *listed* refs whose commit this clone has, beside its own tracked head.

        None gives this clone's own branches.
        """
        from dulwich.objects import ObjectID
        from dulwich.repo import Repo

        held = self.branch_heads(fetch=False)
        if listed is None:
            return held
        refs: dict[bytes, bytes] = {}
        with Repo(str(self._path)) as repo:
            for ref, sha in listed.items():
                try:
                    if ObjectID(sha) in repo.object_store:
                        refs[ref] = sha
                except damaged_object_errors() as exc:
                    logger.warning(
                        "Branch left out: its head commit is damaged",
                        branch=_branch_name(ref),
                        error=str(exc),
                    )
        return BranchHeads(refs, held.tracked)

    def unmerged_branches(
        self, heads: BranchHeads, only: Callable[[str], bool]
    ) -> list[UnmergedBranch]:
        """The review branches *only* picks that are not merged, newest first.

        One merged by squash or rebase is still listed (:meth:`TrackedHistory.has_taken`), and
        one with a damaged git object is logged and left out.
        """
        from dulwich.repo import Repo

        picked = {
            ref: head
            for ref, head in heads.refs.items()
            if ref.startswith(_REVIEW_REF_PREFIX) and only(_branch_name(ref))
        }
        found: list[UnmergedBranch] = []
        with Repo(str(self._path)) as repo:
            merged = _in_history(repo, heads.tracked, set(picked.values()))
            for ref, head in picked.items():
                if head in merged:
                    continue
                try:
                    base = None if heads.tracked is None else _merge_base(repo, head, heads.tracked)
                    made = _last_own_commit(repo, head).commit_time
                    # A caller reads these files next.
                    TrackedHistory(repo, heads).changed(base, head)
                except damaged_object_errors() as exc:
                    _log_left_out(ref, exc)
                    continue
                found.append(UnmergedBranch(_branch_name(ref), head, base, made))
        return sorted(found, key=lambda b: (b.committed_at, b.name), reverse=True)

    @contextmanager
    def history(self, heads: BranchHeads) -> Generator[TrackedHistory]:
        """The commits behind the tracked branch in *heads*, which keeps each one read."""
        from dulwich.repo import Repo

        with Repo(str(self._path)) as repo:
            yield TrackedHistory(repo, heads)

    def _authed_url(self) -> str:
        """Embed HTTPS credentials in the remote URL whenever a token is set.

        dulwich.porcelain clone/push take no username/password kwargs. HTTPS auth
        is carried in the URL. SSH URLs auth via the agent/keys (no creds here).
        A token with no username goes as the forge token user ``x-access-token``.
        The credentialed URL is supplied per op and never left in ``.git/config``
        -- :meth:`_scrub_remote` rewrites the stored remote back to the bare URL.
        """
        return authed_https_url(self._repo_url, self._username, self._token)

    def _remote_op(self, op: Callable[[RedactingErrStream], T]) -> T:
        """Run a dulwich remote op with the URL's credentials kept out of every output.

        The op's progress/status goes to a redacting stream instead of stderr, and a
        failure is re-raised as :class:`GitopsRemoteError` with the userinfo stripped
        -- dulwich puts the URL as supplied in both. Chained ``from None`` on purpose:
        the original exception's own text is the thing carrying the token.
        """
        # A retry runs inside scalo's handler for the first failure, and a caller may
        # call from inside its own handler. Neither exception is this op's.
        outer = sys.exception()
        stream = RedactingErrStream()
        try:
            return op(stream)
        except Exception as exc:
            raise GitopsRemoteError(
                redact_credentials(str(exc)), transient=_is_transient(exc, outer=outer)
            ) from None
        finally:
            # The stream redacts a line at a time, so closing it flushes whatever
            # the op's last write left unterminated.
            stream.close()

    def _write_op(self, op: WriteOp, call: Callable[[RedactingErrStream, float], T]) -> T:
        """Run a write's remote call, retrying a transient failure inside the write budget.

        ``call`` takes the stream and the timeout for that attempt. The budget runs from
        the first failure, as scalo's retry loop counts it, and a retry's timeout is
        capped at what is left of it, so the retries end with the budget.

        The write breaker counts a write whose calls ran out of budget as a failure, and
        a write whose calls the forge all answered -- a success, or a refusal, bad
        credentials or a missing repo -- as a success, because the breaker tracks
        whether the forge is reachable and those answers prove it is. A fetch the
        forge answers therefore never cancels a push it drops. While it is open no call
        is made.

        Raises:
            GitopsUnavailableError: every attempt failed transiently until the budget ran
                out, or the breaker is open and the forge was not called.
            GitopsRemoteError: a failure another attempt cannot fix, raised at once.
        """
        with self._write_outcome() as outcome:
            self._admit(outcome)
            deadline: float | None = None

            def attempt() -> T:
                nonlocal deadline
                timeout = self._write.timeout_seconds
                if deadline is not None:
                    self._metrics.write_retry(op, "retried")
                    left = max(deadline - time.monotonic(), _MIN_ATTEMPT_TIMEOUT_SECONDS)
                    timeout = min(timeout, left)
                try:
                    return self._remote_op(lambda errstream: call(errstream, timeout))
                except GitopsRemoteError:
                    if deadline is None:
                        deadline = time.monotonic() + self._write.budget_seconds
                    raise

            try:
                result = self._write_resilience.run(attempt)
            except GitopsUnavailableError as exc:
                self._metrics.write_retry(op, "exhausted")
                exc.remote = redact_credentials(self._repo_url)
                # About one back-off step: the pace this clone was retrying at itself.
                exc.retry_after_seconds = max(1, math.ceil(self._write.wait_max))
                if self._record_failure(outcome):
                    exc.retry_after_seconds = self._breaker_retry_after()
                raise
            except GitopsRemoteError:
                outcome.answered = True
                raise
            except BaseException:
                # Not an answer from the forge, so it counts for nothing, but a probe must
                # still end or the breaker never leaves half-open.
                if outcome.probing:
                    self._record_failure(outcome)
                raise
            outcome.answered = True
            return result

    @contextmanager
    def _write_outcome(self) -> Generator[_WriteOutcome]:
        """Count the remote calls of one write as a single outcome for the breaker.

        A write is a fetch and then a push, and the breaker tracks whether writes get
        through, so a fetch the forge answers must not reset the count of a push it
        drops. A failure is told to the breaker as it happens, and a success when the
        write ends. Holds the writer lock, so one write's outcome never mixes with
        another's. A nested block joins the one already open.
        """
        with self._write_lock:
            if self._outcome is not None:
                yield self._outcome
                return
            outcome = self._outcome = _WriteOutcome()
            try:
                yield outcome
            finally:
                self._outcome = None
                if outcome.admitted and outcome.answered and not outcome.failed:
                    self._record_answer()

    def _admit(self, outcome: _WriteOutcome) -> None:
        """Take the breaker's permission for a write's first call, which covers the rest.

        Raises:
            GitopsUnavailableError: the breaker is open and the forge was not called.
        """
        if outcome.admitted:
            return
        if not self._write_breaker.try_acquire_probe():
            self._metrics.write_breaker("rejected")
            raise self._breaker_rejection()
        outcome.admitted = True
        outcome.probing = self._write_breaker.state is CircuitState.HALF_OPEN

    def _record_answer(self) -> None:
        """Tell the breaker a write got through, which closes it and clears the failure count.

        Called under the writer lock, so nothing moves the breaker between the read
        of its state and the record.
        """
        before = self._write_breaker.state
        self._write_breaker.record_success()
        if before is CircuitState.HALF_OPEN:
            self._metrics.write_breaker("closed")
            logger.info("Deploy repo answered a probe write; writes call it again")

    def _record_failure(self, outcome: _WriteOutcome) -> bool:
        """Count a write that ran out of budget. Returns whether the breaker is now open.

        A write counts once however many of its calls ran out of budget. Failures
        inside ``failure_window_seconds`` count towards the threshold, and the
        half-open probe reopens the breaker on its own. Called under the writer lock.
        """
        if outcome.failed:
            return self._write_breaker.state is not CircuitState.CLOSED
        outcome.failed = True
        before = self._write_breaker.state
        self._write_breaker.record_failure()
        opened = before is CircuitState.HALF_OPEN or (
            self._write_breaker.state is not CircuitState.CLOSED
        )
        if not opened:
            return False
        self._breaker_opened_at = time.monotonic()
        self._metrics.write_breaker("opened")
        if before is CircuitState.CLOSED:
            logger.warning(
                "Deploy repo writes ran out of retry budget repeatedly: answering 503 "
                "without calling it until a probe write gets through",
                failures=self._write.failure_threshold,
                window_seconds=self._write.failure_window_seconds,
                probe_after_seconds=self._write.reset_timeout,
            )
        return True

    def _breaker_retry_after(self) -> int:
        """Whole seconds until the open breaker lets a probe write through."""
        left = self._write.reset_timeout - (time.monotonic() - self._breaker_opened_at)
        return max(1, math.ceil(left))

    def _breaker_rejection(self) -> GitopsUnavailableError:
        """The 503 an open breaker answers with, the forge never called."""
        exc = GitopsUnavailableError(
            "gitops deploy repo unreachable: recent writes ran out of retry budget, so "
            "this one was not sent"
        )
        exc.remote = redact_credentials(self._repo_url)
        exc.retry_after_seconds = self._breaker_retry_after()
        return exc

    def _scrub_remote(self, path: Path | None = None) -> None:
        """Rewrite the stored remote back to the credential-free URL.

        ``porcelain.clone`` persists the URL it cloned from, so a credentialed
        clone leaves the deploy token in ``.git/config`` in plaintext. Every push
        and fetch re-supplies the credentials explicitly, so the stored remote
        never needs them. Best-effort: a clone that keeps its credential is a
        hardening miss, not a reason to fail the op.

        Every HTTP(S) remote is scrubbed, so userinfo a clone holds from any
        earlier credentials goes too.
        """
        if not self._repo_url.startswith(("http://", "https://")):
            return
        try:
            scrub_remote_credentials(path or self._path, self._repo_url)
        except Exception as exc:
            logger.warning(
                "Could not scrub the gitops clone's stored credentials",
                path=str(self._path),
                error=redact_credentials(str(exc)),
            )

    def _remove_reflogs(self) -> None:
        """Delete the clone's reflogs, whatever its remote is now. Best-effort, as the scrub is."""
        try:
            remove_reflogs(self._path)
        except OSError as exc:
            logger.warning(
                "Could not delete the gitops clone's reflogs, which may hold a deploy token",
                path=str(self._path),
                error=str(exc),
            )

    def ensure(self) -> Path:
        """Make the working tree present: clone, reuse, or init.

        Every path ends with dulwich's own gc switched off in the clone's config.

        Raises:
            GitopsRemoteError: The clone failed.
            OSError: The clone already there cannot be opened, or put right.
        """
        from dulwich.repo import Repo

        with self._write_lock, self._lock:
            cloned = (self._path / ".git").exists()
            if cloned:
                self._require_openable()
            if self._repo_url and (not cloned or self._is_half_clone()):
                self._clone_into_place()
            elif cloned:
                # Credentials an older clone stored are taken out.
                self._scrub_remote()
            else:
                self._path.mkdir(parents=True, exist_ok=True)
                Repo.init(str(self._path), default_branch=self._branch.encode()).close()
            # A repo held since start has not been recovered yet.
            if self._unrecovered or self._held:
                self.recover_unfinished()
            self._remove_reflogs()
            self._switch_off_auto_gc()
        return self._path

    def _require_openable(self) -> None:
        """Read the clone's config and HEAD, so one that cannot be read stops the caller."""
        from dulwich.repo import Repo

        with Repo(str(self._path)) as repo:
            repo.get_config()
            head_file = Path(repo.controldir()) / "HEAD"
        try:
            head = head_file.read_bytes()
        except FileNotFoundError:
            head = b""
        # With a remote, a HEAD that names nothing is cloned again instead.
        if not self._repo_url and not _HEAD_NAMES.match(head):
            raise ValueError(f"{head_file} names no branch or commit")

    def _is_half_clone(self) -> bool:
        """Whether HEAD names no commit while the tracked branch on the remote has one.

        An empty deploy repo has no commit on either side, so it is a whole clone.

        Raises:
            GitopsRemoteError: HEAD names no commit and the remote cannot be asked.
        """
        from dulwich.refs import HEADREF
        from dulwich.repo import Repo

        with Repo(str(self._path)) as repo:
            if HEADREF in repo.refs:
                _chain, commit = repo.refs.follow(HEADREF)
                if commit is not None:
                    return False
        return self.remote_head() is not None

    def _clone_into_place(self) -> None:
        """Clone beside the tree, then move it in with ``.git`` last.

        The clone directory may be a mount point, which cannot be renamed over, so
        the staging directory is inside it. A clone that fails, or a process killed
        during one, leaves no ``.git`` there and the next call starts over.
        """
        staging = self._path / _CLONE_STAGING
        shutil.rmtree(staging, ignore_errors=True)
        self._path.mkdir(parents=True, exist_ok=True)
        logger.debug("Cloning gitops deploy repo", repo_url=redact_credentials(self._repo_url))
        try:
            self._remote_op(lambda errstream: self._clone(errstream, staging))
            self._scrub_remote(staging)
            entries = sorted(staging.iterdir(), key=lambda e: e.name == ".git")
            # A half clone's .git goes in one rename, so a kill never leaves part of one.
            if (self._path / ".git").exists():
                (self._path / ".git").rename(staging / ".git-replaced")
            for entry in entries:
                target = self._path / entry.name
                if target.is_dir() and not target.is_symlink():
                    shutil.rmtree(target)
                else:
                    target.unlink(missing_ok=True)
                entry.rename(target)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def _switch_off_auto_gc(self) -> None:
        """Zero ``gc.auto`` and ``gc.autoPackLimit`` in the clone's own config.

        dulwich runs a full gc inside any commit, fetch or push that finds either
        limit reached, and that gc rewrites every object the repo holds while the
        caller waits under the locks. dulwich reads both from this file alone, so
        zeroing them here is the whole switch, and the engine packs on ``gitops.pack``
        instead. Written only when either differs, so a reused clone reads it once.

        Best-effort: a config the clone cannot write, read-only or held by a stale
        ``config.lock``, leaves dulwich's gc on and is warned once. Failing ``ensure()``
        instead would leave the engine with no deploy repo at all.
        """
        from dulwich.file import FileLocked
        from dulwich.repo import Repo

        try:
            with Repo(str(self._path)) as repo:
                config = repo.get_config()
                try:
                    current = (
                        config.get((b"gc",), b"auto"),
                        config.get((b"gc",), b"autoPackLimit"),
                    )
                except KeyError:
                    current = None
                if current != (b"0", b"0"):
                    config.set((b"gc",), b"auto", b"0")
                    config.set((b"gc",), b"autoPackLimit", b"0")
                    config.write_to_path()
        except (OSError, FileLocked) as exc:
            if not self._auto_gc_left_on:
                self._auto_gc_left_on = True
                logger.warning(
                    "Could not switch dulwich's own gc off in the gitops clone's config: it "
                    "stays on, so a write, refresh or push that reaches its limits pays for a "
                    "full gc under the locks",
                    error=type(exc).__name__,
                )
            return
        self._auto_gc_left_on = False

    def remote_head(self) -> str | None:
        """The remote branch's head SHA, read without fetching a single object.

        One ref advertisement, so a reader can tell whether its clone is behind
        before paying for a fetch. None when there is no remote configured or the
        remote does not carry the tracked branch.

        Bounded by the ``gitops.read`` timeout on the HTTP(S) transport, and a
        remote that exceeds it raises :class:`GitopsRemoteError` -- the same signal
        an unreachable forge already gives, so :meth:`refresh` serves this clone.
        """
        if not self._repo_url:
            return None
        result = self._remote_op(lambda _errstream: self._ls_remote())
        head = result.refs.get(b"refs/heads/" + self._branch.encode())
        return head.decode() if head is not None else None

    def _ls_remote(self) -> LsRemoteResult:
        """List the remote's refs, with the HTTP(S) transport held to a timeout.

        ``porcelain.ls_remote`` takes no timeout, so the client is built here the
        way porcelain builds it and handed a bounded pool manager. An SSH or local
        remote keeps dulwich's own behaviour.
        """
        from dulwich.client import get_transport_and_path

        url = self._authed_url()
        if not url.startswith(HTTP_SCHEMES):
            return porcelain.ls_remote(url)

        config = default_git_config()
        client, host_path = get_transport_and_path(
            url, config=config, pool_manager=self._bounded_pool(config, self._read.timeout_seconds)
        )
        return client.get_refs(as_path_bytes(host_path))

    def _clone(self, errstream: RedactingErrStream, target: Path) -> None:
        """Clone the tracked branch, with the HTTP(S) transport held to the write timeout.

        The clone runs before the engine serves anything, so a forge that stops
        answering would otherwise hold startup for the OS timeout. It takes the write
        timeout rather than the read one because the forge packs the whole repo before
        it sends the first byte.
        """
        url = self._authed_url()
        pool_manager = None
        if url.startswith(HTTP_SCHEMES):
            pool_manager = self._bounded_pool(default_git_config(), self._write.timeout_seconds)
        porcelain.clone(
            url,
            str(target),
            branch=self._branch.encode(),
            errstream=errstream,
            # dulwich types clone's **kwargs as refspecs, but forwards pool_manager to the transport.
            pool_manager=pool_manager,  # ty: ignore[invalid-argument-type]
        )

    def _fetch(self, errstream: RedactingErrStream, *, timeout: float) -> FetchPackResult:
        """Fetch objects into the local store, with the HTTP(S) transport bounded.

        ``porcelain.fetch`` takes no timeout either, and a read runs it under the tree
        lock, so a forge that stops answering part way through would hold every
        other reader with it. This is porcelain's body for the shape this class uses
        -- a URL remote, which imports no remote-tracking refs and needs no reflog
        entry.
        """
        from dulwich.repo import Repo

        url = self._authed_url()
        if not url.startswith(HTTP_SCHEMES):
            return porcelain.fetch(str(self._path), url, errstream=errstream)

        with Repo(str(self._path)) as repo:
            pool = self._bounded_pool(repo.get_config_stack(), timeout)
            return fetch_url(repo, url, pool, errstream.progress)

    def _send_pack(
        self, refspec: bytes, errstream: RedactingErrStream, *, timeout: float
    ) -> SendPackResult:
        """Push one refspec, with the HTTP(S) transport held to ``timeout``."""
        from dulwich.repo import Repo

        url = self._authed_url()
        if not url.startswith(HTTP_SCHEMES):
            return porcelain.push(str(self._path), url, refspec, errstream=errstream)
        with Repo(str(self._path)) as repo:
            pool = self._bounded_pool(repo.get_config_stack(), timeout)
        return porcelain.push(str(self._path), url, refspec, errstream=errstream, pool_manager=pool)

    def _bounded_pool(self, config: Config, timeout: float) -> urllib3.PoolManager:
        """A urllib3 manager whose connect and read both give up at ``timeout``.

        An HTTPS remote's connections handshake on the ``forge`` TLS profile.

        The read timeout is between reads rather than across the whole transfer, so
        a large pack that keeps moving is not at risk -- only one that stops.
        """
        manager = pool_manager(
            config, base_url=self._repo_url, context=self._ssl_context, timeout=timeout
        )
        # urllib3 retries a failed connect three times by default, which would make
        # the real bound four times the timeout.
        manager.connection_pool_kw["retries"] = False
        return manager

    def refresh(self) -> bool:
        """Take the remote's head when it has moved. Returns whether this clone moved.

        Every engine replica reads its OWN clone, so a resource another replica wrote
        is invisible here until this runs -- the read half of read-your-writes across
        replicas. Cheap when nothing moved: one ref advertisement and no fetch.

        Inside a :func:`read_scope` the head is taken once and the rest of the scope
        reuses it, so a listing of N documents costs one round trip rather than N. A
        publish reopens the check, and a remote this clone cannot reach costs one
        failed connection per scope instead of one per read.

        Only a pushing clone follows the remote: one holding a commit it never pushed
        is the sole copy of it, and a reset would destroy it. Best-effort -- a remote
        this clone cannot reach, or one slower than the ``gitops.read`` timeout,
        leaves it serving what it already has, because a read must not fail on a
        forge blip.

        Raises:
            GitopsUnavailableError: The deploy repo is not attached.
        """
        self.require_attached()
        pending = self._pending_remote_head()
        if pending is None:
            return False
        with self._write_lock, self._lock:
            return self._take_head(pending)

    def follow_remote(self) -> bool:
        """Take the remote's head, and return whether the remote answered this call.

        It asks again inside a :func:`read_scope`. True for a clone that follows no remote,
        which holds the only copy there is.
        """
        self.require_attached()
        if not self.pushes():
            return True
        try:
            pending = self._head_ahead()
        except GitopsRemoteError:
            return False
        if pending is None:
            return True
        with self._write_lock, self._lock:
            return self._take_head(pending) or self.head_revision() == pending

    @contextmanager
    def settled(self) -> Generator[bool]:
        """Take the remote's head with no write in flight, and yield whether it answered.

        False too while what a failed rollback left in the working tree can't be undone.
        A read inside the block sees no commit that is still being pushed, so use it to
        act on what main no longer holds.
        """
        with self._write_lock:
            try:
                self._require_recovered()
                recovered = True
            except GitopsUnavailableError:
                recovered = False
            yield recovered and self.follow_remote()

    @contextmanager
    def read_locked(self) -> Generator[None]:
        """Hold the working tree still while the caller reads it.

        :meth:`publish` stages and commits under this lock and a refresh hard-resets
        under it, so a read that walks the tree outside the block can miss a file
        that exists or load one mid-rewrite. A push runs outside it, so a read never
        waits for one unless the remote holds a commit this clone must take first.
        Never publish inside the block: a write takes the writer lock before this one.

        The ref advertisement runs BEFORE the lock is taken: a forge slow to answer
        would otherwise queue every reader behind one network call.
        """
        self.require_attached()
        depth = getattr(self._reads, "depth", 0)
        # The outer block took the head already, and waiting here could deadlock.
        pending = self._pending_remote_head() if depth == 0 else None
        if pending is not None:
            with self._write_lock, self._lock:
                self._take_head(pending)
        with self._lock:
            self._reads.depth = depth + 1
            try:
                yield
            finally:
                self._reads.depth = depth

    def _pending_remote_head(self) -> str | None:
        """The remote head this clone has not taken yet, or None to stay put.

        Runs the ref advertisement, so callers take the tree lock after it, not
        around it. None inside an open batch, whose staged writes a reset would throw
        away, and while a push is taking this clone past the remote's head, which a
        reset would drop mid-push.
        """
        batch = self._batch
        if batch is not None and batch.owner == threading.get_ident():
            return None
        if not self.pushes():
            return None
        scope = _READ_SCOPE.get()
        if scope is not None:
            if self in scope:
                return None
            scope.add(self)
        try:
            return self._head_ahead()
        except GitopsRemoteError:
            return None

    def _head_ahead(self) -> str | None:
        """The remote's head where this clone, or a push in flight, doesn't have it, else None.

        Raises:
            GitopsRemoteError: The remote didn't answer.
        """
        try:
            remote = self.remote_head()
        except GitopsRemoteError as exc:
            self._note_unreachable(exc)
            raise
        if remote is None or remote == self.head_revision() or self._pushing_past(remote):
            self._note_reachable()
            return None
        return remote

    def _pushing_past(self, remote: str) -> bool:
        """Whether a push in flight carries everything at ``remote`` already."""
        if not self._pushing:
            return False
        head = self.head_revision()
        if head is None:
            return False
        return self._descends(head.encode(), remote.encode())

    def _descends(self, head: bytes, ancestor: bytes) -> bool:
        """Whether ``head``'s history holds ``ancestor`` (or is it).

        False for a commit this clone has never fetched: it cannot prove the history,
        and every caller treats an unproven one as not held.
        """
        from dulwich.repo import Repo

        with Repo(str(self._path)) as repo:
            return _is_ancestor(repo, ancestor, head)

    def _take_head(self, remote: str) -> bool:
        """Reset onto ``remote`` and return whether this clone moved.

        Caller holds the writer lock, then the tree lock.
        """
        # Re-checked under the lock: a publish may have taken this head.
        if remote == self.head_revision():
            self._note_reachable()
            return False
        try:
            self._settle_onto(self._fetch_head(write=False))
        except GitopsRemoteError as exc:
            self._note_unreachable(exc)
            return False
        self._note_reachable()
        return True

    def _note_unreachable(self, exc: GitopsRemoteError) -> None:
        """Report a refresh failure once, not once per read."""
        if self._refresh_failed:
            return
        self._refresh_failed = True
        logger.warning(
            "Cannot reach the deploy repo: serving this clone until it is back",
            branch=self._branch,
            error=str(exc),
        )

    def _note_reachable(self) -> None:
        """Close the warning a run of failed refreshes opened."""
        if not self._refresh_failed:
            return
        self._refresh_failed = False
        logger.info("Deploy repo reachable again; reads are current", branch=self._branch)

    def _fetch_head(self, *, write: bool) -> bytes | None:
        """Fetch the remote's objects and return its tracked branch head.

        Every engine replica holds its own clone of one deploy repo, so the clone a
        write lands on is behind whenever another replica pushed first, and a commit
        made on that head is a non-fast-forward push. None when the remote does not
        carry the branch.

        A read holds the tree lock across this, so its fetch keeps the short read
        bound and fails once. A write runs it under the writer lock alone -- readers
        carry on while a slow forge answers -- with the write timeout and retries.
        Caller holds the writer lock.

        Raises:
            GitopsUnavailableError: a write's fetch ran out of retry budget.
            GitopsRemoteError: the fetch failed.
        """
        return self._fetch_refs(write=write).get(b"refs/heads/" + self._branch.encode())

    def _fetch_refs(self, *, write: bool) -> dict[bytes, bytes]:
        """Fetch as :meth:`_fetch_head` does, and return every ref the remote holds."""
        if write:
            result = self._write_op(
                "fetch", lambda errstream, timeout: self._fetch(errstream, timeout=timeout)
            )
        else:
            result = self._remote_op(
                lambda errstream: self._fetch(errstream, timeout=self._read.timeout_seconds)
            )
        self._scrub_remote()
        return {ref: sha for ref, sha in result.refs.items() if sha is not None}

    def _move_onto(self, remote_head: bytes | None, *, discard_local: bool) -> bool:
        """Fast-forward the tracked branch to a fetched remote head. Returns whether it moved.

        ``discard_local`` drops a local commit the remote never took (a rejected push)
        so the caller can re-apply the write on the remote head. Caller holds the
        writer lock, then the tree lock.

        Raises:
            GitopsDivergedError: this clone holds a commit the remote does not, and
                ``discard_local`` is unset.
        """
        if remote_head is None:
            return False
        from dulwich.repo import Repo

        local = self.head_revision()
        if local == remote_head.decode():
            return False
        if local is not None and not discard_local:
            with Repo(str(self._path)) as repo:
                if not _is_ancestor(repo, local.encode(), remote_head):
                    raise GitopsDivergedError(self._branch, local, remote_head.decode())
        repo_path = str(self._path)
        # It moves the branch last, so one that stops part way is done again by the next refresh.
        porcelain.reset(repo_path, "hard", remote_head)
        logger.info("Gitops clone fast-forwarded to the remote head", commit=remote_head.decode())
        return True

    @contextmanager
    def batch(self, message: str) -> Generator[None]:
        """Land every publish in the block as ONE commit and ONE push.

        Each publish inside the block writes and stages its files as usual, so a read
        sees them, but nothing is committed until the block exits. The commit carries
        ``message``, with the subject of every write that changed a file listed in its
        body. The block holds the writer lock until its push, and the working tree
        only while it stages, commits or discards: a read on another thread waits for
        one staged write, never for the caller's own work between writes. A read in
        the block never refreshes.

        An exception inside the block discards everything it staged, so the deploy
        repo takes all of the block or none of it. A write routed to a review branch
        needs a commit to cut the branch from, so it lands what the block holds first
        and the rest of the block goes into a second commit. A nested block joins the
        one already open.

        Raises:
            GitopsPutBackError: The clone was held and is put right, and the block didn't run.
            GitopsUnavailableError: The clone is held, or the forge stayed unreachable.
        """
        self.require_attached()
        with self._write_outcome():
            if self._batch is not None:
                yield
                return
            self._require_unheld()
            # Taken once here, because no read or write inside the block refreshes.
            remote_head = self._fetch_head(write=True) if self.pushes() else None
            with self._lock:
                self._settle_onto(remote_head)
                self._batch = _Batch(message=message, owner=threading.get_ident())
            # Every read takes the tree lock, so it is never held across the caller's own work.
            try:
                yield
            except BaseException:
                with self._lock:
                    batch, self._batch = self._batch, None
                    # HEAD may be the commit a failed rollback left, which recovery takes off.
                    if not self._unrecovered:
                        self._discard_staged(batch.artifacts)
                self._metrics.batch("discarded")
                raise
            batch, self._batch = self._batch, None
            try:
                landed = self._land(batch)
                self._forget_unfinished()
            except BaseException:
                self._metrics.batch("failed")
                raise
            finally:
                scope = _READ_SCOPE.get()
                if scope is not None:
                    scope.discard(self)
            self._metrics.batch("committed" if landed.changed else "unchanged")

    def _land(self, batch: _Batch) -> PublishResult:
        """Commit what a batch staged and push it. Caller holds the writer lock.

        The batch keeps its net writes so a push that loses the race to another
        replica re-applies all of them on the remote's new head.
        """
        with self._lock:
            self._require_recovered()
            with self._discarding_on_failure(batch.artifacts):
                if not self._has_staged():
                    return PublishResult(changed=False)
                sha = self._commit(batch.commit_message(), unpushed=self.pushes())
            self._pushing = self.pushes()
        written = sorted([*batch.artifacts, *batch.deletions])
        return self._push_tracked(
            sha,
            written,
            dict(batch.artifacts),
            sorted(batch.deletions),
            batch.commit_message(),
            expected_head=batch.expected_head,
            admit=batch.admit,
        )

    def _has_staged(self) -> bool:
        """Whether the index differs from HEAD."""
        # porcelain.status would also stat every file in the tree, under both locks.
        return any(porcelain.get_tree_changes(str(self._path)).values())

    def _discard_staged(self, written: Iterable[str]) -> None:
        """Put the tree and index back on HEAD, dropping what a write or a batch wrote.

        ``written`` is every path the write or batch wrote. A reset leaves a file it
        never got as far as staging in the tree, untracked, and a reader of the
        working tree would load it as committed config, so any of them HEAD does not
        hold is deleted.
        """
        from dulwich.object_store import tree_lookup_path
        from dulwich.objectspec import parse_tree
        from dulwich.repo import Repo

        self._unrecovered = True
        head = self.head_revision()
        if head is not None:
            porcelain.reset(str(self._path), "hard", head.encode())
        with Repo(str(self._path)) as repo:
            if head is None:
                # An empty repo has no commit to reset onto, and everything staged in
                # it came from this write or batch.
                index = repo.open_index()
                index.clear()
                index.write()
                tree = None
            else:
                tree = parse_tree(repo, head.encode()).id
            root = self._path.resolve()
            for rel in written:
                target = self._path / rel
                # A path written through a link out of the repo is not this clone's.
                if not target.is_file() or not target.parent.resolve().is_relative_to(root):
                    continue
                if tree is not None:
                    try:
                        tree_lookup_path(repo.get_object, tree, rel.encode())
                        continue
                    except KeyError, NotTreeError:
                        pass
                target.unlink()
        self._forget_unfinished()

    @contextmanager
    def _discarding_on_failure(self, written: Iterable[str]) -> Generator[None]:
        """Drop what the block staged when it raises, then re-raise.

        A write that fails between staging and its commit otherwise leaves the index
        ahead of HEAD, and the next write on this clone commits that change under its
        own message and author -- and pushes it. Caller holds the tree lock.
        """
        try:
            yield
        except BaseException:
            try:
                self._discard_staged(written)
            except Exception as exc:
                logger.error(
                    "Could not drop a failed gitops write's staged changes: no other write "
                    "goes in until they are dropped",
                    error=type(exc).__name__,
                )
            raise

    def _split_batch(self) -> None:
        """Land what the open batch holds, and open a fresh one for the rest of the block."""
        batch = cast("_Batch", self._batch)
        self._batch = None
        try:
            self._land(batch)
        finally:
            self._batch = _Batch(message=batch.message, owner=batch.owner)
        self._metrics.batch("split")

    def _stage_into_batch(
        self,
        artifacts: Mapping[str, str | bytes],
        message: str,
        deletions: list[str] | None,
        expected_head: str | None = None,
        admit: Admit | None = None,
    ) -> PublishResult:
        """Stage one write into the open batch, whose commit waits for the block to end."""
        batch = cast("_Batch", self._batch)
        self._require_head(expected_head)
        self._run_admit(admit, artifacts, deletions)
        batch.admit = admit or batch.admit
        if expected_head is not None:
            batch.expected_head = expected_head
        changed = self._differs(artifacts, deletions)
        # Recorded first, so a write that fails part way is discarded with the batch.
        batch.record(artifacts, list(deletions or []))
        written = self._stage(artifacts, deletions)
        if changed:
            batch.subjects.append(message.split("\n", 1)[0])
        return PublishResult(changed=changed, files=written)

    def _differs(self, artifacts: Mapping[str, str | bytes], deletions: list[str] | None) -> bool:
        """Whether writing these would change the working tree."""
        for rel, content in artifacts.items():
            target = self._path / rel
            data = content if isinstance(content, bytes) else content.encode("utf-8")
            if not target.is_file() or target.read_bytes() != data:
                return True
        return bool(self._still_held(deletions))

    def _still_held(self, deletions: list[str] | None) -> list[str]:
        """Those of *deletions* that are in the index or on disk, sorted."""
        if not deletions:
            return []
        indexed = set(porcelain.ls_files(str(self._path)))
        return [
            rel
            for rel in sorted(deletions)
            if rel.encode() in indexed or (self._path / rel).exists(follow_symlinks=False)
        ]

    def publish(
        self,
        artifacts: Mapping[str, str | bytes],
        message: str,
        deletions: list[str] | None = None,
        branch: str | None = None,
        expected_head: str | None = None,
        *,
        create_only: bool = False,
        edits: Collection[str] = (),
        admit: Admit | None = None,
    ) -> PublishResult:
        """Write artifacts, optionally remove files, commit-if-changed, push-if-set.

        Text is written UTF-8 with LF endings. ``bytes`` is written verbatim, so a
        binary artefact is stored as itself rather than as an encoding of itself.

        ``branch`` selects the target:
        - ``None`` (default): commit straight onto the tracked branch and push it
          (the direct-to-main path, Argo auto-syncs).
        - a name: PR mode. Commit onto a short-lived ``branch`` OFF the current
          HEAD, push only that branch, and leave the tracked branch untouched
          locally and remotely -- a reviewer merges the PR. This is how a
          production+team write is kept off main (see gitcrud/routing.py). Where an
          open branch for the same resource already carries this change, under the same
          message, that branch is returned and nothing is pushed. Its commit carries no
          skip marker, since a forge skips the checks of a PR whose head has one.

        ``expected_head`` makes the write conditional on that revision. A head that
        has moved off it, when the write fetches or after a refused push, raises
        instead of writing on top, and nothing of this write is left committed.

        ``create_only`` refuses a write whose file is already there, in any case of its
        name. It is checked after each fetch, so a create another replica pushed first
        is never written over. On a review branch the file may also wait on another
        branch for the resource. The push settles two that race, so both must name the
        same ``branch``. ``edits`` names the files such a write may find there.

        ``admit`` is called under the writer lock with the tree on the head the write
        goes onto, and again before the write is re-applied on a head the remote moved
        to. It reads without refreshing, and what it raises refuses the write.

        Raises:
            GitopsHeadMovedError: The head moved off ``expected_head``.
            GitopsFileExistsError: ``create_only``, and the file is there.
            GitopsPutBackError: The clone was held and is put right.
            GitopsUnavailableError: The clone is held, or the forge stayed unreachable.
        """
        from ..gitcrud.commit_policy import review_message

        self.require_attached()
        created = [path for path in artifacts if path not in edits] if create_only else []
        if branch:
            message = review_message(message)
        # The tree lock is taken inside for the local work only, so a read waits for
        # the commit and never for the fetch or the push.
        with self._write_outcome():
            self._require_unheld()
            try:
                result = self._publish_locked(
                    artifacts,
                    message,
                    deletions,
                    branch,
                    expected_head,
                    created=created,
                    admit=admit,
                )
                # A batch's writes are unfinished until the batch lands.
                if self._batch is None:
                    self._forget_unfinished()
                return result
            finally:
                # This clone just wrote, so the next read in this scope asks the
                # remote again instead of reusing the head from before the write.
                scope = _READ_SCOPE.get()
                if scope is not None:
                    scope.discard(self)

    def recover_unfinished(self, *, ask_remote: bool = False) -> Recovered:
        """Put right what a killed process, or a rollback that failed, left behind.

        Its lock files would refuse every later write, and what it staged would be read
        and committed as another write's. A commit it was still pushing is taken off the
        tracked branch, unless a later one is on top. One the remote took just before the
        kill goes too, and is back once the remote is next reached. Taking off a first commit
        leaves an empty clone, which serves nothing until the remote is reached.

        Call as the server starts, with no write of this clone running. :meth:`ensure`
        and the next write call it again where it failed.

        Args:
            ask_remote: Fetch the remote's head first, and keep a commit its history holds.

        Raises:
            OSError: A lock file or the tree can't be put back.
        """
        git_dir = self._path / ".git"
        # A repo held because this failed is still this method's to mend.
        with self.taking_up(), self._write_lock, self._lock:
            self._unrecovered = True
            locks: list[str] = []
            undone: list[str] = []
            taken_off, unasked = None, ""
            fixed = ("index.lock", "HEAD.lock", "config.lock", "packed-refs.lock")
            for lock in [*(git_dir / name for name in fixed), *git_dir.glob("refs/**/*.lock")]:
                if lock.is_file():
                    lock.unlink()
                    locks.append(lock.relative_to(self._path).as_posix())
                    logger.warning("Removed a git lock a killed process left", lock=str(lock))
            if (left := self._unfinished()) is not None:
                commit, paths = left
                landed = False
                others = sorted({os.fsdecode(path) for path in self._edited()} - set(paths))
                if commit and commit == self.head_revision():
                    if ask_remote and self._repo_url:
                        landed, unasked = self._remote_holds(commit)
                    if not landed:
                        self._take_back(commit, None)
                        taken_off = commit
                if not landed:
                    logger.warning(
                        "Undoing a write left part done", paths=len(paths), commit=taken_off
                    )
                    undone = paths
                if others:
                    logger.warning("Putting back edits that were never committed", paths=others)
                    undone = [*undone, *others]
                self._discard_staged(paths)
            self._unrecovered = False
        return Recovered((*undone, *locks), taken_off, unasked)

    def _remote_holds(self, commit: str) -> tuple[bool, str]:
        """Whether the remote's history holds *commit*, and why it couldn't be asked."""
        try:
            remote_head = self._fetch_head(write=False)
        except GitopsRemoteError as exc:
            return False, str(exc)
        return remote_head is not None and self._descends(remote_head, commit.encode()), ""

    def _unfinished(self) -> tuple[str, list[str]] | None:
        """The commit to take off main, else empty, and the paths the write touches."""
        marker = self._path / ".git" / _UNFINISHED_WRITE
        if not marker.is_file():
            return None
        first, *paths = marker.read_text(encoding="utf-8").split("\n")
        # An older engine wrote the head to go back to here, with no prefix.
        commit = first.removeprefix(_TAKE_OFF) if first.startswith(_TAKE_OFF) else ""
        return commit, paths

    def _note_unfinished(self, paths: Iterable[str], *, commit: str = "") -> None:
        """Record what a write is about to touch, before it touches it.

        ``commit`` is the one main is about to move to, which mustn't stay there after a kill.
        """
        marker = self._path / ".git" / _UNFINISHED_WRITE
        noted, held = self._unfinished() or ("", [])
        staged = marker.with_suffix(".new")
        lines = [f"{_TAKE_OFF}{commit or noted}", *sorted({*held, *paths})]
        staged.write_text("\n".join(lines), encoding="utf-8", newline="\n")
        staged.replace(marker)

    def _forget_unfinished(self) -> None:
        """Drop the record of a write that landed or was undone, and stays so where this fails."""
        self._unrecovered = False
        try:
            (self._path / ".git" / _UNFINISHED_WRITE).unlink(missing_ok=True)
        except OSError as exc:
            logger.error("Could not clear a finished gitops write's record", error=str(exc))

    def push_local_commits(self) -> PublishResult:
        """Push commits this clone made with push off, as a fast-forward of the remote.

        :meth:`publish` drops a local commit the remote lacks, because on the write
        path that is a push which lost its race and whose caller re-applies it. A
        commit made here on purpose, such as a break-glass edit, has no one to
        re-apply it, so this pushes it instead, and refuses rather than drop it when
        the remote has moved on. A clone that is only behind moves onto the remote's
        head, with nothing to push, unless that would write over an uncommitted change.

        Raises:
            GitopsDivergedError: the remote holds commits this clone does not. Nothing
                was pushed and the local commits are kept.
            GitopsHandEditsError: the clone is behind and holds uncommitted changes,
                which are kept.
            GitopsUnavailableError: the forge stayed unreachable for the write budget.
            GitopsRemoteError: the fetch or the push failed.
        """
        if not self._repo_url:
            return PublishResult(changed=False)
        self.require_attached()
        with self._write_outcome():
            remote_head = self._fetch_head(write=True)
            with self._lock:
                local = self.head_revision()
                if local is None or (remote_head is not None and remote_head.decode() == local):
                    return PublishResult(changed=False)
                if remote_head is not None and not self._descends(local.encode(), remote_head):
                    behind = self._descends(remote_head, local.encode())
                    if behind and (edited := self._hand_edits(remote_head)):
                        raise GitopsHandEditsError(edited)
                    self._move_onto(remote_head, discard_local=False)
                    return PublishResult(changed=False)
                self._require_branch_checked_out()
                self._pushing = True
            try:
                self._push_refspec(f"refs/heads/{self._branch}".encode())
            finally:
                self._pushing = False
        logger.info("Pushed local gitops commits", commit=local, branch=self._branch)
        return PublishResult(changed=True, commit_sha=local, pushed=True)

    def _require_branch_checked_out(self) -> None:
        """Refuse a push of the branch while the commits in HEAD are on another."""
        from dulwich.refs import HEADREF
        from dulwich.repo import Repo

        with Repo(str(self._path)) as repo:
            names, _sha = repo.refs.follow(HEADREF)
        if names[-1] != f"refs/heads/{self._branch}".encode():
            raise GitopsRemoteError(
                f"the clone hasn't got {self._branch} checked out, so nothing was pushed"
            )

    def _edited(self) -> set[bytes]:
        """The tracked files that differ from HEAD, staged or not."""
        status = porcelain.status(str(self._path), untracked_files="no")
        return {*status.unstaged, *(path for kind in status.staged.values() for path in kind)}

    def _hand_edits(self, remote_head: bytes) -> list[str]:
        """The uncommitted files a move onto *remote_head* would write over, sorted."""
        from dulwich.objectspec import parse_tree
        from dulwich.repo import Repo

        edited = self._edited()
        with Repo(str(self._path)) as repo:
            incoming = repo.object_store.iter_tree_contents(parse_tree(repo, remote_head).id)
            tracked = set(repo.open_index())
            edited |= {
                entry.path
                for entry in incoming
                if entry.path not in tracked
                and (self._path / os.fsdecode(entry.path)).exists(follow_symlinks=False)
            }
        return sorted(os.fsdecode(path) for path in edited)

    def _publish_locked(
        self,
        artifacts: Mapping[str, str | bytes],
        message: str,
        deletions: list[str] | None,
        branch: str | None,
        expected_head: str | None,
        *,
        created: Collection[str],
        admit: Admit | None = None,
    ) -> PublishResult:
        """The publish body. Caller holds the writer lock."""
        if self._batch is not None:
            if created:
                raise ValueError("a create-only write commits on its own, never in a batch")
            if not branch:
                with self._lock:
                    return self._stage_into_batch(
                        artifacts, message, deletions, expected_head, admit
                    )
            self._split_batch()

        # The write goes on the remote's head, never on whatever this clone last saw.
        refs = self._fetch_refs(write=True) if self.pushes() else None
        tracked = None if refs is None else refs.get(b"refs/heads/" + self._branch.encode())
        with self._lock:
            self._settle_onto(tracked)
            self._require_head(expected_head)
            self._require_absent(created)
            self._run_admit(admit, artifacts, deletions)

            # Capture the base BEFORE staging so PR mode can restore the tracked
            # branch to it after committing. An empty repo has no base to branch from.
            base_head = self.head_revision()
            if branch and base_head is None:
                raise ValueError("cannot open a review branch: the deploy repo has no commits yet")

            sha_str, written = self._stage_and_commit(
                artifacts, deletions, message, unpushed=bool(branch) or refs is not None
            )
            if sha_str is None:
                logger.info("Gitops repo unchanged; skipping commit")
                return PublishResult(changed=False, files=written)

            if branch:
                # base_head is non-None here: the empty-repo case raised above. Moved
                # under the tree lock, so no read sees the review commit on main.
                base = cast("str", base_head)
                try:
                    review = self._open_review(sha_str, branch, base, refs, created)
                finally:
                    self._take_off_tracked_branch(base)
                    self._forget_unfinished()
                if review is not None:
                    return review
                side_ref = f"refs/heads/{branch}".encode()
                porcelain.update_ref(str(self._path), side_ref, sha_str.encode())
            else:
                self._pushing = self.pushes()

        if branch:
            if created:
                return self._push_new_review_branch(sha_str, branch, written)
            return self._push_review_branch(sha_str, branch, written)
        return self._push_tracked(
            sha_str,
            written,
            artifacts,
            deletions,
            message,
            expected_head=expected_head,
            created=created,
            admit=admit,
        )

    def _run_admit(
        self,
        admit: Admit | None,
        artifacts: Mapping[str, str | bytes],
        deletions: list[str] | None,
    ) -> None:
        """Run a write's *admit* over the tree as it is. Caller holds the writer and tree locks."""
        if admit is None:
            return
        depth = getattr(self._reads, "depth", 0)
        # A read inside it takes no newer head, so it judges the tree the write goes onto.
        self._reads.depth = depth + 1
        try:
            admit(artifacts, list(deletions or []))
        finally:
            self._reads.depth = depth

    def _require_absent(self, paths: Iterable[str]) -> None:
        """Refuse a create-only write whose file is there, under any case of its name.

        Caller holds the tree lock.

        Raises:
            GitopsFileExistsError: One of *paths* is taken.
        """
        for path in paths:
            target = self._path / path
            if not target.parent.is_dir():
                continue
            wanted = target.name.casefold()
            if any(entry.name.casefold() == wanted for entry in target.parent.iterdir()):
                raise GitopsFileExistsError(path)

    def _open_review(
        self,
        sha: str,
        branch: str,
        base: str,
        refs: Mapping[bytes, bytes] | None,
        created: Iterable[str],
    ) -> PublishResult | None:
        """The open review that already carries commit *sha*'s change, or None.

        It is the same change when an unmerged branch for the same resource made it to the
        same file contents, under the same message, which names the actor. A branch is
        for the same resource when only the last segment of its name differs.

        Args:
            sha: The commit just made on *base*.
            branch: The review branch it is bound for.
            base: The tracked branch's head.
            refs: The remote's refs, None where this clone does not push.
            created: The files no open branch for the resource may hold.

        Raises:
            DamagedReviewError: Such a branch has a damaged git object.
            GitopsFileExistsError: Another change on such a branch holds one of *created*.
        """
        from dulwich.repo import Repo

        resource = f"refs/heads/{branch}".rpartition("/")[0].casefold() + "/"
        with Repo(str(self._path)) as repo:
            commit = repo[sha.encode()]
            for ref, head in sorted((repo.get_refs() if refs is None else refs).items()):
                name = ref.decode("utf-8", errors="replace").casefold()
                if not name.startswith(resource) or head not in repo:
                    continue
                try:
                    same, taken = _carries(repo, head, commit), _holds_any(repo, head, created)
                except damaged_object_errors() as exc:
                    raise DamagedReviewError(ref, exc) from exc
                if not (same or taken) or self._descends(base.encode(), head):
                    continue
                if not same:
                    raise GitopsFileExistsError(cast("str", taken), _branch_name(ref))
                logger.info("This change is already in review", branch=_branch_name(ref))
                return PublishResult(
                    changed=True, commit_sha=head.decode(), branch=_branch_name(ref)
                )
        return None

    def _require_head(self, expected: str | None) -> None:
        """Refuse a conditional write once this clone's head is not the one it was made against.

        An empty repo has no head to compare, the same answer gitcrud's own check gives.
        Caller holds the tree lock.

        Raises:
            GitopsHeadMovedError: The head is another revision.
        """
        if expected is None:
            return
        head = self.head_revision()
        if head is not None and head != expected:
            raise GitopsHeadMovedError(expected=expected, head=head)

    def _push_tracked(
        self,
        sha_str: str,
        written: list[str],
        artifacts: Mapping[str, str | bytes],
        deletions: list[str] | None,
        message: str,
        *,
        expected_head: str | None = None,
        created: Collection[str] = (),
        admit: Admit | None = None,
    ) -> PublishResult:
        """Push a tracked-branch commit, re-applying the write once if the remote moved.

        A push that fails is settled by asking the remote whether it holds the commit.
        When it does, the push landed and only its answer was lost, and a peer may
        already have written on top: re-applying would revert that write. When it
        doesn't, the commit is taken off this clone, so no read serves what the
        deploy repo never took. A write conditional on ``expected_head`` is never
        re-applied: the moved remote is a conflict.

        Caller holds the writer lock and not the tree lock, so reads carry on over
        the committed tree while the push is in flight.

        Raises:
            GitopsHeadMovedError: The push was refused and the write is conditional.
            GitopsFileExistsError: The push was refused, and the commit that beat it holds
                one of *created*.
            GitopsRemoteError: The push failed and the remote doesn't show the commit.
        """
        if not self.pushes():
            logger.info(
                "Published gitops artifacts", commit=sha_str, files=len(written), pushed=False
            )
            return PublishResult(changed=True, files=written, commit_sha=sha_str)
        refspec = f"refs/heads/{self._branch}".encode()
        try:
            beaten = self._push_commit(refspec, sha_str)
            if beaten is not None:
                with self._lock:
                    # A conditional write is a conflict once the remote has moved. Any
                    # other, or one rejected over a ref another push held, is made again.
                    self._require_head(expected_head)
                    self._require_absent(created)
                    self._run_admit(admit, artifacts, deletions)
                    logger.warning(
                        "Gitops push rejected; re-applying the write on the remote head",
                        error=str(beaten),
                    )
                    sha, written = self._stage_and_commit(
                        artifacts, deletions, message, unpushed=True
                    )
                if sha is None:
                    logger.info("Gitops repo unchanged after the remote caught up")
                    return PublishResult(changed=False, files=written)
                sha_str = sha
                beaten = self._push_commit(refspec, sha_str)
                if beaten is not None:
                    with self._lock:
                        self._require_head(expected_head)
                    raise beaten
        finally:
            self._pushing = False

        logger.info(
            "Published gitops artifacts",
            commit=sha_str,
            files=len(written),
            pushed=True,
        )
        return PublishResult(changed=True, files=written, commit_sha=sha_str, pushed=True)

    def _push_commit(self, refspec: bytes, sha: str) -> GitopsRemoteError | None:
        """Push commit *sha* to the tracked branch, or leave this clone without it.

        Returns:
            None once the remote holds the commit. The push's error when the remote
            answered without it, and the clone is on the remote's head for the write to
            be made again.

        Raises:
            GitopsRemoteError: The push went unanswered, or the remote can't be asked,
                and it doesn't show the commit.
        """
        try:
            self._push_refspec(refspec)
        except GitopsRemoteError as exc:
            unanswered = isinstance(exc, GitopsUnavailableError)
            try:
                # An unanswered push has spent the write budget, so it is asked once.
                remote_head = self._fetch_head(write=not unanswered)
            except GitopsRemoteError:
                remote_head = None
            with self._lock:
                if remote_head is not None and self._descends(remote_head, sha.encode()):
                    self._move_onto(remote_head, discard_local=False)
                    self._forget_unfinished()
                    logger.info(
                        "Gitops push had landed; took the remote head past it",
                        commit=sha,
                        remote=remote_head.decode(),
                    )
                    return None
                self._take_back(sha, remote_head)
                self._forget_unfinished()
            if unanswered or remote_head is None:
                exc.unconfirmed = not isinstance(exc, GitopsRefusedError)
                raise
            return exc
        self._forget_unfinished()
        return None

    def _take_back(self, sha: str, remote_head: bytes | None) -> None:
        """Take commit *sha*, which the remote doesn't show, off this clone.

        The clone moves to *remote_head*, else to the commit's parent. A repo's first
        commit has neither, so its branch and files go. Caller holds the writer lock,
        then the tree lock.
        """
        from dulwich.refs import Ref
        from dulwich.repo import Repo

        self._unrecovered = True
        with Repo(str(self._path)) as repo:
            parents = cast("Commit", repo[sha.encode()]).parents
            base = remote_head or (parents[0] if parents else None)
            if base is None:
                index = repo.open_index()
                for path in list(index):
                    (self._path / os.fsdecode(path)).unlink(missing_ok=True)
                    del index[path]
                index.write()
                del repo.refs[Ref(b"refs/heads/" + self._branch.encode())]
                return
        self._move_onto(base, discard_local=True)

    def pushes(self) -> bool:
        """Whether this clone pushes to a remote, and so writes on the remote's head."""
        return self._push and bool(self._repo_url)

    def _settle_onto(self, remote_head: bytes | None) -> None:
        """Fast-forward onto a fetched remote head, dropping a local commit it never took.

        A push that loses the compare-and-swap leaves this clone holding a commit the
        remote refused, and without this every later write on the replica fails against
        it. Caller holds the writer lock, then the tree lock.
        """
        try:
            self._move_onto(remote_head, discard_local=False)
        except GitopsDivergedError as exc:
            logger.warning(
                "Gitops clone diverged from the deploy repo: discarding the local commit "
                "the remote never took -- its content was a seed or a write a caller "
                "re-applies -- and writing on the remote head",
                branch=self._branch,
                local=exc.local,
                remote=exc.remote,
            )
            self._move_onto(remote_head, discard_local=True)

    def _stage(
        self,
        artifacts: Mapping[str, str | bytes],
        deletions: list[str] | None,
    ) -> list[str]:
        """Write and stage the artifacts, and stage the removals. Returns the paths touched.

        A checkout writes a committed symlink as a real link, so a write would follow
        one onto the engine's own volume. A linked file is replaced by the written one,
        and a linked directory leading outside the checkout is refused.

        Raises:
            GitopsPathEscapeError: An artifact's directory resolves outside the checkout.
        """
        root = self._path.resolve()
        written: list[str] = []
        self._note_unfinished([*artifacts, *(deletions or [])])
        for rel, content in sorted(artifacts.items()):
            target = self._path / rel
            if not target.parent.resolve().is_relative_to(root):
                raise GitopsPathEscapeError(f"{rel} is written through a link out of the repo")
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_symlink():
                target.unlink()
            if isinstance(content, bytes):
                target.write_bytes(content)
            else:
                target.write_text(content, encoding="utf-8", newline="\n")
            written.append(rel)
        # One call each, since each rewrites the index and a write may carry thousands of files.
        if written:
            wanted = [str(self._path / rel) for rel in written]
            _, ignored = porcelain.add(str(self._path), paths=wanted)
            if ignored:
                raise GitopsIgnoredPathError(sorted(ignored))

        removed = self._still_held(deletions)
        if removed:
            # Unstaged by hand: porcelain.remove refuses a file whose staged content
            # differs from HEAD, which is what an earlier write in a batch leaves.
            paths = [str(self._path / rel) for rel in removed]
            porcelain.remove(str(self._path), paths=paths, cached=True)
            for rel in removed:
                (self._path / rel).unlink(missing_ok=True)
        return written + removed

    def _stage_and_commit(
        self,
        artifacts: Mapping[str, str | bytes],
        deletions: list[str] | None,
        message: str,
        *,
        unpushed: bool,
    ) -> tuple[str | None, list[str]]:
        """Write and stage the artifacts. Commit when anything changed, as :meth:`_commit` does.

        Returns the commit SHA (None when nothing was staged) and the paths touched.
        """
        with self._discarding_on_failure(artifacts):
            written = self._stage(artifacts, deletions)
            if not self._has_staged():
                return None, written
            return self._commit(message, unpushed=unpushed), written

    def _commit(self, message: str, *, unpushed: bool) -> str:
        """Commit the index as it stands and return the new commit's SHA.

        An ``unpushed`` commit may not stay on the tracked branch if the process is killed,
        so it is on record before the branch moves to it.
        """
        from dulwich.objects import ObjectID
        from dulwich.refs import HEADREF
        from dulwich.repo import Repo

        self._pack_loose_objects()
        head = self.head_revision()
        parent = None if head is None else ObjectID(head.encode())
        author_timezone, commit_timezone = porcelain.get_user_timezones()
        with Repo(str(self._path)) as repo:
            sha = repo.get_worktree().commit(
                message=message.encode(),
                author=self._author,
                author_timezone=author_timezone,
                committer=self._author,
                commit_timezone=commit_timezone,
                ref=None,
                merge_heads=[] if parent is None else [parent],
            )
            if unpushed:
                self._note_unfinished([], commit=sha.decode())
            if not repo.refs.set_if_equals(HEADREF, parent, sha):
                raise RuntimeError("the gitops clone's branch moved during a commit")
        return sha.decode()

    def _pack_loose_objects(self) -> None:
        """Pack the clone's loose objects once ``pack.loose_objects`` have built up.

        Packing the loose objects alone costs the same at any history length, unlike
        dulwich's gc, which rewrites every object and is switched off in the clone.
        ``pack.loose_objects`` of 0 leaves them loose. Caller holds the tree lock.

        Best-effort, because the write this commit belongs to has not failed. A pack the
        disk refuses leaves the objects loose and is warned once. A loose object that
        does not read back is damage to the clone: it is an error every time, no loose
        object is packed while it is there, and the commit still goes ahead.
        """
        from dulwich.repo import Repo

        limit = self._pack.loose_objects
        if limit <= 0:
            return
        with Repo(str(self._path)) as repo:
            store = repo.object_store
            try:
                if store.count_loose_objects() < limit:
                    return
                packed = store.pack_loose_objects()
            except OSError as exc:
                self._metrics.loose_pack("failed")
                if not self._pack_failed:
                    self._pack_failed = True
                    logger.warning(
                        "Could not pack the gitops clone's loose objects: they stay loose "
                        "and commits go ahead",
                        error=type(exc).__name__,
                    )
                return
            except _CORRUPT_OBJECT as exc:
                self._metrics.loose_pack("corrupt")
                logger.error(
                    "A loose object in the gitops clone is corrupt: no loose object is "
                    "packed while it is there, and commits go ahead",
                    **_corruption_fields(exc),
                )
                return
        self._metrics.loose_pack("packed")
        if self._pack_failed:
            self._pack_failed = False
            logger.info("Packing the gitops clone's loose objects works again")
        logger.info("Packed the gitops clone's loose objects", objects=packed)

    def consolidate_if_due(self) -> bool:
        """Consolidate the clone's packs into one once ``pack.packs`` have built up.

        Every fetch that brings objects and every loose-object pack adds a pack, and a
        lookup searches them one by one. dulwich's gc would consolidate them inside a
        write, a read's refresh or a push, where it rewrites every object the repo
        holds, so it is switched off and the engine calls this from a background task
        and after a CLI write instead. It takes both locks, so a write or a read waits
        for it rather than racing it. ``pack.packs`` of 0 never consolidates.

        The gc prunes unreachable objects best-effort only. dulwich ages an object by
        the mtime of the file holding it, and every repack writes what it keeps into a
        new file, so an unreachable object is pruned only by a consolidation two weeks
        or more after the last repack that kept it.

        Best-effort: a gc that fails leaves the packs as they were for the next call. A
        disk that refuses it is a warning, and an object that does not read back is an
        error, because that is damage to the clone.

        Returns:
            Whether the packs were consolidated.
        """
        from dulwich.gc import garbage_collect
        from dulwich.repo import Repo

        limit = self._pack.packs
        if limit <= 0 or not self.attached:
            return False
        with self._write_lock, self._lock, Repo(str(self._path)) as repo:
            try:
                if repo.object_store.count_pack_files() < limit:
                    return False
                stats = garbage_collect(repo, auto=True)
            except OSError as exc:
                self._metrics.pack_consolidation("failed")
                logger.warning(
                    "Could not consolidate the gitops clone's packs: they stay as they were "
                    "until the next check",
                    error=type(exc).__name__,
                )
                return False
            except _CORRUPT_OBJECT as exc:
                self._metrics.pack_consolidation("corrupt")
                logger.error(
                    "An object in the gitops clone is corrupt: its packs are not "
                    "consolidated while it is there",
                    **_corruption_fields(exc),
                )
                return False
        self._metrics.pack_consolidation("consolidated")
        logger.info(
            "Consolidated the gitops clone's packs",
            packs_before=stats.packs_before,
            packs_after=stats.packs_after,
            pruned_objects=len(stats.pruned_objects),
        )
        return True

    def _push_refspec(self, refspec: bytes) -> None:
        """Push one refspec as a compare-and-swap, credentials never logged.

        The update carries the ref's SHA as this clone last saw it, so the remote
        applies it only while the ref still holds that SHA -- another replica's push
        makes it stale, and the deploy repo keeps what it already has.

        A transient failure pushes the same commit again, never a new one. When the
        remote took the first attempt and only its answer was lost, the retry finds
        the ref already at this commit and sends nothing. When a peer has written on
        top since, the retry is refused and :meth:`_push_tracked` sees the commit in
        the remote's history.

        Raises:
            GitopsUnavailableError: the push ran out of retry budget.
            GitopsRemoteError: the op failed, or the remote refused a ref.
        """
        result = self._write_op(
            "push",
            lambda errstream, timeout: self._send_pack(refspec, errstream, timeout=timeout),
        )
        self._raise_on_refused(result)

    def _raise_on_refused(self, result: SendPackResult) -> None:
        """Turn a ref the remote refused into an error.

        ``porcelain.push`` writes a refused ref to its errstream and returns normally,
        so an unread ``ref_status`` is a write the remote never took reported to the
        caller as a success.

        Raises:
            GitopsRefusedError: at least one ref carries a refusal.
        """
        refused = sorted(
            f"{ref.decode()}: {status}"
            for ref, status in (result.ref_status or {}).items()
            if status is not None
        )
        if refused:
            raise GitopsRefusedError(
                redact_credentials("the remote refused the push -- " + "; ".join(refused))
            )

    def _take_off_tracked_branch(self, base_head: str) -> None:
        """Take the review commit just made off the tracked branch, so main is untouched.

        :meth:`_commit` advanced the CURRENT branch (HEAD) to it. We wind the
        tracked branch back to ``base_head`` and hard-reset the work tree. Caller holds
        the tree lock, and points a side branch at the commit.
        """
        self._unrecovered = True
        repo_path = str(self._path)
        tracked_ref = b"refs/heads/" + porcelain.active_branch(repo_path)
        porcelain.update_ref(repo_path, tracked_ref, base_head.encode())
        porcelain.reset(repo_path, "hard", base_head.encode())

    def _asked_refs(self) -> dict[bytes, bytes] | None:
        """Every ref the remote holds, or None when it can't be asked."""
        try:
            return self._fetch_refs(write=False)
        except GitopsRemoteError:
            return None

    def delete_review_branch(self, branch: str) -> None:
        """Delete review *branch*, on the remote for a pushing clone and then here.

        Raises:
            GitopsRemoteError: The remote didn't take the delete.
        """
        with self._write_lock:
            if self.pushes():
                try:
                    self._push_refspec(f":refs/heads/{branch}".encode())
                except GitopsRemoteError:
                    # Only the answer may be lost, so the remote says whether it kept it.
                    refs = self._asked_refs()
                    if refs is None or f"refs/heads/{branch}".encode() in refs:
                        raise
            with self._lock:
                porcelain.branch_delete(str(self._path), branch)

    def _push_new_review_branch(
        self, sha_str: str, branch: str, written: list[str]
    ) -> PublishResult:
        """Push a create's review branch, which one replica alone can make.

        Raises:
            GitopsFileExistsError: Another replica pushed the branch first.
        """
        try:
            return self._push_review_branch(sha_str, branch, written)
        except GitopsUnavailableError:
            raise
        except GitopsRemoteError as exc:
            try:
                there = self._fetch_refs(write=True).get(f"refs/heads/{branch}".encode())
            except GitopsRemoteError:
                raise exc from None
            with self._lock:
                beaten = there is not None and not self._descends(sha_str.encode(), there)
            if beaten:
                raise GitopsFileExistsError(written[0], branch) from None
            raise

    def _push_review_branch(self, sha_str: str, branch: str, written: list[str]) -> PublishResult:
        """Push only the side branch a review commit was moved onto."""
        side_ref = f"refs/heads/{branch}".encode()
        pushed = False
        if self.pushes():
            try:
                self._push_refspec(side_ref + b":" + side_ref)
            except GitopsRemoteError as exc:
                # Only the answer may be lost, so the remote says whether it has the branch.
                refs = self._asked_refs()
                if refs is None or refs.get(side_ref) != sha_str.encode():
                    # Left here, it would read as a review that is open.
                    with self._lock:
                        porcelain.branch_delete(str(self._path), branch)
                    unanswered = refs is None and not isinstance(exc, GitopsRefusedError)
                    exc.unconfirmed = unanswered or isinstance(exc, GitopsUnavailableError)
                    raise
            pushed = True

        logger.info(
            "Published gitops artifacts to a review branch (main untouched)",
            commit=sha_str,
            branch=branch,
            files=len(written),
            pushed=pushed,
        )
        return PublishResult(
            changed=True, files=written, commit_sha=sha_str, pushed=pushed, branch=branch
        )
