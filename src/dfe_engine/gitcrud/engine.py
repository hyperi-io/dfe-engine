#  Project:      dfe-engine
#  File:         gitcrud/engine.py
#  Purpose:      Generic YAML-in-git CRUD engine (Governed Ops foundation)
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""One engine for every resource class.

Enumerate resources, read + flatten to dot-paths, set/delete a single path, write
a whole doc, delete a resource - every mutation ends in ONE git commit via
GitopsRepo (dulwich, no git CLI). This is the single common path the survey called
for and the foundation Tier-1/Tier-2/operations build on.

A class declares its layout (see ``models.Layout``). FILE is one YAML document per
resource and the default. BUNDLE is a directory per resource - a manifest plus
payload files - for a class storing authored content that some tool other than the
engine parses. ``put_bundle`` writes the manifest and its files in one commit, and
every doc-level operation keeps working against the manifest unchanged.
"""

import builtins
import os
from collections.abc import Callable, Collection, Generator, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager
from contextvars import ContextVar
from pathlib import Path
from stat import S_ISREG
from typing import Any

from pydantic import ValidationError
from scalo.logger import logger

from dfe_engine.derived_files import DerivedFiles, Unreadable
from dfe_engine.gitops.dulwich_auth import redact_credentials
from dfe_engine.gitops.repo import (
    GitopsFileExistsError,
    GitopsHeadMovedError,
    GitopsPutBackError,
    GitopsRepo,
    PublishResult,
)
from dfe_engine.yaml_utils import (
    STORED_YAML_ERRORS,
    yaml_dump_string,
    yaml_load_scoped,
    yaml_load_stored,
    yaml_load_string,
)

from .commit_policy import (
    ResourceNameError,
    validate_name,
    validate_resource_path,
    with_actor,
)
from .registry import ResourceClass, ResourceClassRegistry, default_registry

_MISSING = object()

# The resources an open batch wrote conditionally, so a push that loses its race names one.
_BATCH_CONDITIONAL: ContextVar[list[tuple[str, str]] | None] = ContextVar(
    "gitcrud_batch_conditional", default=None
)


class ResourceNotFoundError(FileNotFoundError):
    """Raised when a named resource does not exist in its class."""


class UnreadableResourceError(ValueError):
    """A resource's file is there, but it can't be read as a YAML mapping."""


def _mapping(doc: Any, rel: str) -> dict:
    """*doc* as the mapping it has to be, where an empty file is an empty one."""
    if doc is None:
        return {}
    if not isinstance(doc, dict):
        raise UnreadableResourceError(f"{rel} is not a YAML mapping")
    return doc


def _oversize(cls: ResourceClass, rel: str, size: int) -> str:
    """Say so where a file of *size* bytes is over what its class allows."""
    over = cls.max_bytes is not None and size > cls.max_bytes
    return f"{rel} holds {size} bytes, and the most is {cls.max_bytes}" if over else ""


def load_fault(exc: Exception) -> str:
    """Why a stored file doesn't load, from the fault's kind and line, with no value from it."""
    if isinstance(exc, UnreadableResourceError):
        return str(exc)
    if (mark := getattr(exc, "problem_mark", None)) is not None:
        return f"line {mark.line + 1} is not valid"
    if isinstance(exc, ValidationError):
        first = exc.errors(include_url=False, include_context=False, include_input=False)[0]
        if key := ".".join(str(part) for part in first["loc"]):
            fault = "missing" if first["type"] == "missing" else "not valid"
            return f"the value of {key} is {fault}"
    return "its content is not valid"


def printable_name(name: str) -> str:
    """*name* as an answer can send it, with each byte that isn't UTF-8 as an escape."""
    return name.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")


class UnsafePathError(ValueError):
    """Raised when a bundle payload path would escape the resource's directory."""


class ResourceExistsError(Exception):
    """A create-only write found the resource there.

    Attributes:
        name: The resource.
        branch: The review branch that holds it, None when it is on main.
    """

    def __init__(self, cls_name: str, name: str, branch: str | None = None) -> None:
        super().__init__(f"{cls_name}/{name} already exists")
        self.name = name
        self.branch = branch


class ConcurrencyConflictError(Exception):
    """Raised when a write's base revision is stale (HEAD moved underneath it).

    Carries the current doc + revision so the caller (router) can build a 3-way
    view: current-at-head vs the caller's intended change vs theirs.
    """

    def __init__(self, cls: str, name: str, current: dict, head: str | None) -> None:
        super().__init__(f"{cls}/{name}: base revision is stale (HEAD={head})")
        self.cls = cls
        self.name = name
        self.current = current
        self.head = head


class DeployRepoBusyError(Exception):
    """A conditional write lost to another writer on every attempt, so it was not made."""


# Attempts a conditional write gets before it gives up as busy.
WRITE_ATTEMPTS = 3


def flatten(doc: Any, prefix: str = "") -> dict[str, Any]:
    """Flatten a nested dict/list to dot-paths (list items indexed as ``key[i]``)."""
    out: dict[str, Any] = {}
    if isinstance(doc, dict):
        for k, v in doc.items():
            key = f"{prefix}.{k}" if prefix else str(k)
            if isinstance(v, (dict, list)):
                out.update(flatten(v, key))
            else:
                out[key] = v
    elif isinstance(doc, list):
        for i, v in enumerate(doc):
            key = f"{prefix}[{i}]"
            if isinstance(v, (dict, list)):
                out.update(flatten(v, key))
            else:
                out[key] = v
    elif prefix:
        out[prefix] = doc
    return out


def _set_path(doc: dict, dotpath: str, value: Any) -> None:
    parts = dotpath.split(".")
    cur = doc
    for p in parts[:-1]:
        nxt = cur.get(p)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[p] = nxt
        cur = nxt
    cur[parts[-1]] = value


def set_path(doc: dict, dotpath: str, value: Any) -> None:
    """Public dot-path setter (creates intermediate dicts). Mutates ``doc``."""
    _set_path(doc, dotpath, value)


def get_path(doc: dict, dotpath: str, default: Any = None) -> Any:
    """Read a dot-path value, or ``default`` if absent."""
    cur: Any = doc
    for p in dotpath.split("."):
        if not isinstance(cur, dict) or p not in cur:
            return default
        cur = cur[p]
    return cur


def del_path(doc: dict, dotpath: str) -> bool:
    """Public dot-path remover. Returns whether anything was there. Mutates ``doc``."""
    return _del_path(doc, dotpath)


def _del_path(doc: dict, dotpath: str) -> bool:
    parts = dotpath.split(".")
    cur = doc
    for p in parts[:-1]:
        nxt = cur.get(p)
        if not isinstance(nxt, dict):
            return False
        cur = nxt
    return cur.pop(parts[-1], _MISSING) is not _MISSING


class GitCrud:
    """Generic git-native CRUD over YAML resource classes.

    All git mechanics live in ``GitopsRepo``. This layer adds class resolution,
    YAML (de)serialisation, and dot-path edits. ``actor`` is recorded in the commit
    message. Per-actor author/committer split + commit-policy come in the commit
    standard (Task 1.14).
    """

    relays_without_orgs: bool = False
    """Whether a write check that can read no orgs counts a relay credential as held."""

    def __init__(
        self,
        repo: GitopsRepo,
        registry: ResourceClassRegistry | None = None,
        *,
        wait_for_clone: bool = False,
    ) -> None:
        self._repo = repo
        self._registry = registry or default_registry()
        self._derived = DerivedFiles()
        if repo.held:
            return
        try:
            repo.ensure()
        except Exception as exc:  # a server starts whatever is wrong with its clone
            if not wait_for_clone:
                raise
            repo.hold()
            logger.error(
                "Deploy repo not opened: every read and write of it answers 503 until it is",
                error=redact_credentials(str(exc)),
            )

    def _cls(self, cls_name: str) -> ResourceClass:
        return self._registry.get(cls_name)

    def resource_class(self, cls_name: str) -> ResourceClass:
        """Public: resolve a class descriptor (name, directory, rbac_prefix)."""
        return self._cls(cls_name)

    @property
    def repo_path(self) -> Path:
        """Working-tree path of the deploy repo (read-only introspection)."""
        return self._repo.path

    @property
    def repo(self):
        """The underlying GitopsRepo - break-glass raw publish/revert path."""
        return self._repo

    @property
    def registry(self) -> ResourceClassRegistry:
        """Public: the resource-class registry (read-only introspection)."""
        return self._registry

    @staticmethod
    def _check_name(cls: ResourceClass, name: str) -> None:
        """The one name rule, widened to path segments for a nested class."""
        if cls.nested:
            validate_resource_path(name)
        else:
            validate_name(name)

    def can_name(self, cls_name: str, name: str) -> bool:
        """Whether a file of the class can be read and written by *name*."""
        try:
            self._check_name(self._cls(cls_name), name)
        except ResourceNameError:
            return False
        return True

    def _rel(self, cls: ResourceClass, name: str) -> str:
        # Single chokepoint for every read/write path: the name must be safe to
        # splice into a file path AND a commit subject (see validate_name). For a
        # bundle this is the manifest, so every existing doc-level operation keeps
        # working against a directory-per-resource class unchanged.
        self._check_name(cls, name)
        if cls.is_bundle:
            return f"{cls.directory}/{name}/{cls.manifest}"
        return f"{cls.directory}/{name}{cls.suffix}"

    def _rel_dir(self, cls: ResourceClass, name: str) -> str:
        """A bundle resource's directory, repo-relative."""
        self._check_name(cls, name)
        return f"{cls.directory}/{name}"

    def _rel_payload(self, cls: ResourceClass, name: str, relpath: str) -> str:
        """A payload file inside a bundle, repo-relative and proven to stay inside.

        A payload path is caller-supplied, so it is resolved against the bundle
        directory and rejected unless it lands underneath it.
        """
        base = (self._repo.path / self._rel_dir(cls, name)).resolve()
        if not relpath or relpath != relpath.strip() or "\\" in relpath:
            raise UnsafePathError(f"invalid bundle path {relpath!r}")
        target = (base / relpath).resolve()
        if target == base or base not in target.parents:
            raise UnsafePathError(f"bundle path {relpath!r} escapes {self._rel_dir(cls, name)}")
        if target.name == cls.manifest and target.parent == base:
            raise UnsafePathError(f"{cls.manifest} is the manifest, not a payload file")
        return f"{self._rel_dir(cls, name)}/{Path(relpath).as_posix()}"

    def _file(self, cls: ResourceClass, name: str) -> Path:
        return self._repo.path / self._rel(cls, name)

    def _readable(self, path: Path) -> bool:
        """Whether *path* is a file that, symlinks resolved, stays inside the checkout.

        A checkout writes a committed symlink as a real link, so without this a
        resource file linked to the engine's own volume would be read as that file.
        """
        return path.is_file() and path.resolve().is_relative_to(self._repo.path.resolve())

    @staticmethod
    def _there(path: Path) -> bool:
        """Whether the checkout holds *path*, a link that can't be followed included."""
        return path.is_symlink() or path.is_file()

    def check(self, cls_name: str, name: str, doc: dict) -> None:
        """Run every check a write makes on a doc, without writing it.

        A caller that builds a doc before committing it can ask first and refuse in its
        own terms.

        Raises:
            Exception: Whatever a write raises for a doc it refuses.
        """
        cls = self._cls(cls_name)
        rel = self._rel(cls, name)
        text = self._yaml(cls, name, rel, doc)
        if cls.publish_check is not None:
            cls.publish_check(self, {rel: text}, [])

    def check_delete(self, cls_name: str, name: str) -> None:
        """Run what a delete would be judged by, as :meth:`check` does for a write."""
        cls = self._cls(cls_name)
        self._check_delete(cls, name)
        if cls.publish_check is not None:
            cls.publish_check(self, {}, [self._rel(cls, name)])

    def _check_delete(self, cls: ResourceClass, name: str) -> None:
        """Run the class's own ``delete_check`` before a delete, where it names one."""
        if cls.delete_check is not None:
            cls.delete_check(self, name)

    def admit_publish(
        self, artifacts: Mapping[str, str | bytes], deletions: builtins.list[str]
    ) -> None:
        """Run every class's ``publish_check`` over a write about to be committed."""
        for cls in self._registry.all():
            if cls.publish_check is not None:
                cls.publish_check(self, artifacts, deletions)

    @contextmanager
    def _holding(self, *classes: ResourceClass) -> Generator[None]:
        """Hold what each class's checks rely on, from them to the commit."""
        with ExitStack() as held:
            for hold in dict.fromkeys(cls.hold for cls in classes if cls.hold is not None):
                held.enter_context(hold())
            yield

    def _yaml(self, resource_class: ResourceClass, name: str, rel: str, doc: dict) -> str:
        """*doc* as YAML that reads back as *doc*, the one way a resource reaches a commit.

        The class's ``check`` runs first, so no writer commits a doc its reader refuses.
        A refusal raises before anything is staged, so the deploy repo keeps the old
        file and the file is reported degraded until it next writes.

        Raises:
            YamlWriteError: The doc did not dump, or its YAML does not read back as it.
        """
        if resource_class.check is not None:
            resource_class.check(name, doc)
        if resource_class.repo_check is not None:
            resource_class.repo_check(self, name, doc)
        text = yaml_dump_string(doc, target=f"deploy-repo:{rel}")
        if fault := _oversize(resource_class, rel, len(text.encode())):
            # At call time: the contract reads this package.
            from dfe_engine.appmgmt.contract import RefusedConfigError

            raise RefusedConfigError({name: fault})
        return text

    def reading(self) -> AbstractContextManager[None]:
        """Take any write another replica pushed, and hold the tree for the read.

        Each engine replica holds its own clone, so without the refresh a read
        serves whatever this pod last wrote and a write on one replica is invisible
        on every other one. One ref advertisement when the remote has not moved, and
        a burst of reads shares one. The block that follows holds the working tree
        against a concurrent publish or reset -- see GitopsRepo.read_locked.
        """
        return self._repo.read_locked()

    @contextmanager
    def batch(self, message: str) -> Generator[None]:
        """Land every write in the block as one commit and one push (GitopsRepo.batch).

        Every write stays a whole-document operation and reads in the block see it.
        Only the commit and the push wait for the block to end.

        Raises:
            ConcurrencyConflictError: A write in the block carried a base revision and
                the push found the head moved off it. It names the first such write.
                Or the clone was held and is put right, and the block didn't run.
        """
        if _BATCH_CONDITIONAL.get() is not None:
            with self._repo.batch(message):
                yield
            return
        conditional: list[tuple[str, str]] = []
        token = _BATCH_CONDITIONAL.set(conditional)
        try:
            with self._repo.batch(message):
                yield
        except GitopsHeadMovedError as exc:
            if not conditional:
                raise
            raise self._conflict(*conditional[0]) from exc
        except GitopsPutBackError as exc:
            raise ConcurrencyConflictError("batch", message, {}, exc.head) from exc
        finally:
            _BATCH_CONDITIONAL.reset(token)

    def list(self, cls_name: str) -> builtins.list[str]:
        """Enumerate resource names in a class.

        FILE layout: filenames minus the suffix. BUNDLE layout: subdirectories
        holding a manifest, so a half-written directory is not reported as a
        resource.

        Raises:
            UnreadableResourceError: A directory of the class is there and can't be listed.
        """
        cls = self._cls(cls_name)
        with self.reading():
            self._require_listable(cls)
            directory = self._repo.path / cls.directory
            if not directory.is_dir():
                return []
            if cls.is_bundle:
                return sorted(p.name for p in directory.iterdir() if self._there(p / cls.manifest))
            n = len(cls.suffix)
            # A nested class keeps its resources in a tree, so the name a caller
            # reads back is the path from the class directory, not the filename.
            pattern = f"**/*{cls.suffix}" if cls.nested else f"*{cls.suffix}"
            return sorted(
                p.relative_to(directory).as_posix()[:-n]
                for p in directory.glob(pattern)
                if self._there(p)
            )

    def _require_listable(self, cls: ResourceClass) -> None:
        """Refuse a directory that a listing would read as empty. Caller holds the guard."""

        def refuse(exc: OSError) -> None:
            if not isinstance(exc, FileNotFoundError | NotADirectoryError):
                raise UnreadableResourceError(f"the {cls.name} directory can't be listed") from exc

        top = str(self._repo.path / cls.directory)
        for folder, folders, _files in os.walk(top, onerror=refuse):
            if not cls.nested and not (cls.is_bundle and folder == top):
                folders.clear()

    def get(self, cls_name: str, name: str) -> dict:
        """Read a resource's YAML doc.

        Raises:
            ResourceNotFoundError: There is no such file.
            ValueError: Or another of ``STORED_YAML_ERRORS``: it holds no YAML mapping.
        """
        cls = self._cls(cls_name)
        with self.reading():
            return self._read_doc(cls, name)

    def _read_doc(self, cls: ResourceClass, name: str) -> dict:
        """Load a resource's YAML doc off the working tree. Caller holds the guard."""
        f = self._file(cls, name)
        rel = self._rel(cls, name)
        if not self._there(f):
            raise ResourceNotFoundError(rel)
        if not self._readable(f):
            raise UnreadableResourceError(f"{rel} is a link out of the deploy repo")
        try:
            if fault := _oversize(cls, rel, f.stat().st_size):
                raise UnreadableResourceError(fault)
            doc = yaml_load_scoped(f)
        except OSError as exc:
            raise UnreadableResourceError(f"{rel} can't be read") from exc
        return _mapping(doc, rel)

    def derived[T](
        self, cls_name: str, names: Iterable[str], derive: Callable[[str, dict], T]
    ) -> dict[str, T | Unreadable]:
        """Return *derive* of each named resource's doc, parsed only where its bytes changed.

        It parses outside the tree lock, unless the caller holds :meth:`reading`.

        Args:
            cls_name: The resource class.
            names: Every name *derive* is asked about, as :meth:`list` gives them.
            derive: A module-level function, which is what its results are kept under.
                Every caller shares a result, so it must be one none of them changes.

        Returns:
            By name, what *derive* made of the doc, or :class:`Unreadable` where the file
            doesn't read, or *derive* raised one of ``STORED_YAML_ERRORS``.

        Raises:
            UnreadableResourceError: A directory of the class is there and can't be listed.
        """
        return self.taken(cls_name, names, derive)()

    def taken[T](
        self, cls_name: str, names: Iterable[str], derive: Callable[[str, dict], T]
    ) -> Callable[[], dict[str, T | Unreadable]]:
        """Copy each named resource's bytes now, and return what gives :meth:`derived` of them.

        Call it inside one :meth:`reading` block to copy several classes from one revision,
        and call what it returns after the block, so no parse holds the tree.
        """
        cls = self._cls(cls_name)

        def from_bytes(name: str, raw: bytes) -> T | Unreadable:
            rel = self._rel(cls, name)
            try:
                if fault := _oversize(cls, rel, len(raw)):
                    raise UnreadableResourceError(fault)
                doc = yaml_load_stored(raw, str(self._repo.path / rel))
                return derive(name, _mapping(doc, rel))
            except STORED_YAML_ERRORS as exc:
                return Unreadable(load_fault(exc))

        with self.reading():
            self._require_listable(cls)
            contents = builtins.list(self._contents(cls, names))
        return lambda: self._derived.values((cls_name, derive), contents, from_bytes)

    def _contents(
        self, cls: ResourceClass, names: Iterable[str]
    ) -> Generator[tuple[str, bytes | Unreadable]]:
        """Each named resource's bytes. Caller holds the guard."""
        root = self._repo.path.resolve()
        inside: dict[Path, bool] = {}
        for name in names:
            rel = self._rel(cls, name)
            path = self._repo.path / rel
            folder = path.parent
            if folder not in inside:
                inside[folder] = folder.resolve().is_relative_to(root)
            try:
                # _readable resolves every part of a path, too slow for thousands of files.
                plain = inside[folder] and S_ISREG(path.lstat().st_mode)
                if not plain and not self._readable(path):
                    yield name, Unreadable(f"{rel} is a link out of the deploy repo")
                    continue
                raw = path.read_bytes()
            except OSError:
                yield name, Unreadable(f"{rel} can't be read")
                continue
            yield name, raw

    def get_remote(self, cls_name: str, name: str) -> dict:
        """Read a resource's YAML doc as the REMOTE deploy repo holds it right now.

        A write another replica pushed reaches this clone only on its next fetch, so a
        caller that must not act on a stale absence reads through here instead of
        :meth:`get`. Empty when there is no remote or the resource is absent there.

        Raises:
            ValueError: Or another of ``STORED_YAML_ERRORS``: it holds no YAML mapping.
        """
        cls = self._cls(cls_name)
        rel = self._rel(cls, name)
        raw = self._repo.read_remote_file(rel)
        if raw is None:
            return {}
        return _mapping(yaml_load_string(raw), rel)

    def vars(self, cls_name: str, name: str) -> dict[str, Any]:
        """Flatten a resource to dot-path vars (enumeration for Tier-1)."""
        return flatten(self.get(cls_name, name))

    def head_revision(self) -> str | None:
        """Current repo HEAD SHA - the optimistic-concurrency version token."""
        with self.reading():
            return self._repo.head_revision()

    def retry_on_conflict[T](
        self, attempt: Callable[[], T], *, attempts: int = WRITE_ATTEMPTS
    ) -> T:
        """Run a conditional write until it lands on the head it read, or give up.

        *attempt* reads the revision it writes against (``head_revision`` or
        ``get_with_revision``) and passes it as ``base_revision``, so a commit another
        writer lands between its read and its push raises ConcurrencyConflictError
        instead of being written over. Each retry reads again.

        Raises:
            DeployRepoBusyError: The head moved under every one of *attempts*.
        """
        for _attempt in range(attempts):
            try:
                return attempt()
            except ConcurrencyConflictError:
                continue
        raise DeployRepoBusyError("The deploy repo kept changing under this write; try again")

    def get_with_revision(self, cls_name: str, name: str) -> tuple[dict, str | None]:
        """Read a resource doc plus the current HEAD revision (for If-Match writes)."""
        cls = self._cls(cls_name)
        # One guard over both: a publish landing between them would hand back a doc
        # tagged with a revision it did not come from, and the If-Match write that
        # quotes it would overwrite that publish.
        with self.reading():
            return self._read_doc(cls, name), self._repo.head_revision()

    def _guard_revision(self, cls_name: str, name: str, base_revision: str | None) -> None:
        """Raise ConcurrencyConflictError if base_revision is stale (HEAD moved)."""
        if base_revision is None:
            return
        with self.reading():
            head = self._repo.head_revision()
        if head is None or head == base_revision:
            return
        raise self._conflict(cls_name, name)

    def _conflict(self, cls_name: str, name: str) -> ConcurrencyConflictError:
        """The conflict a stale base revision answers, carrying the doc the current head holds."""
        cls = self._cls(cls_name)
        # One guard over both, so the doc handed back is the one at that head.
        with self.reading():
            head = self._repo.head_revision()
            try:
                current = self._doc_or_empty(cls, name)
            except STORED_YAML_ERRORS:  # still a conflict, which a repairing write retries
                current = {}
        return ConcurrencyConflictError(cls_name, name, current, head)

    def _doc_or_empty(self, cls: ResourceClass, name: str) -> dict:
        """The resource's doc, empty where there is no file to read. Caller holds the guard."""
        return self._read_doc(cls, name) if self._readable(self._file(cls, name)) else {}

    def _edit(
        self,
        base_revision: str | None,
        read: Callable[[], dict],
        write: Callable[[dict, str | None], PublishResult],
    ) -> PublishResult:
        """Change a doc as read, so a write that lands in between is never written over.

        *write* takes what *read* gave and the revision to condition on. With no
        *base_revision* of the caller's, a conflict reads and writes again.
        """

        def attempt() -> PublishResult:
            # One guard over both, so the doc is the one at that head.
            with self.reading():
                doc, head = read(), self._repo.head_revision()
            # A batch lands as one commit, so a condition of ours would fail all of it.
            if base_revision is not None or _BATCH_CONDITIONAL.get() is not None:
                head = base_revision
            return write(doc, head)

        return attempt() if base_revision is not None else self.retry_on_conflict(attempt)

    def _publish(
        self,
        cls_name: str,
        name: str,
        artifacts: Mapping[str, str | bytes],
        message: str,
        *,
        base_revision: str | None,
        branch: str,
        deletions: builtins.list[str] | None = None,
        create_only: bool = False,
        edits: Collection[str] = (),
    ) -> PublishResult:
        """Publish one resource's write, conditional on base_revision through the push.

        The deploy repo checks base_revision where it lands the write and again at
        the push, so a conditional write never lands over a moved head.

        Raises:
            ConcurrencyConflictError: The head moved off base_revision, or the clone was
                held and is put right, so the caller reads again.
            ResourceExistsError: ``create_only``, and the resource is there.
        """
        pending = _BATCH_CONDITIONAL.get()
        if base_revision is not None and pending is not None:
            pending.append((cls_name, name))
        try:
            return self._repo.publish(
                artifacts,
                message,
                deletions=deletions,
                branch=branch or None,
                expected_head=base_revision,
                create_only=create_only,
                edits=edits,
                admit=self.admit_publish,
            )
        except (GitopsHeadMovedError, GitopsPutBackError) as exc:
            raise self._conflict(cls_name, name) from exc
        except GitopsFileExistsError as exc:
            raise ResourceExistsError(cls_name, name, exc.branch) from exc

    def put(
        self,
        cls_name: str,
        name: str,
        doc: dict,
        actor: str,
        message: str | None = None,
        base_revision: str | None = None,
        branch: str = "",
        *,
        create_only: bool = False,
    ) -> PublishResult:
        """Write a whole doc and commit. If base_revision is given, enforce it.

        ``branch`` (non-empty) routes the commit to a review branch instead of the
        tracked branch -- the PR path the routing layer uses for production+team.
        ``create_only`` refuses to write over a resource (GitopsRepo.publish).

        Raises:
            ConcurrencyConflictError: The head moved off base_revision.
            ResourceExistsError: ``create_only``, and the resource is there.
        """
        cls = self._cls(cls_name)
        msg = with_actor(message or f"{cls.name}({name}): update by {actor}", actor)
        rel = self._rel(cls, name)
        with self._holding(cls):
            return self._publish(
                cls_name,
                name,
                {rel: self._yaml(cls, name, rel, doc)},
                msg,
                base_revision=base_revision,
                branch=branch,
                create_only=create_only,
            )

    def put_many(
        self,
        items: Sequence[tuple[str, str, dict]],
        actor: str,
        message: str,
        branch: str = "",
        *,
        deletions: Sequence[tuple[str, str]] = (),
        base_revision: str | None = None,
        create_only: bool = False,
        edits: Collection[tuple[str, str]] = (),
    ) -> PublishResult:
        """Write and delete several resources in ONE commit (atomic actions).

        A defined action that touches N resources is one atomic change. ``branch``
        routes it to a review branch (PR mode) instead of the tracked branch.

        Args:
            items: Each resource to write, as (cls_name, name, doc).
            actor: Who made the change.
            message: The commit message.
            branch: The review branch, empty for the tracked one.
            deletions: Each resource to remove, as (cls_name, name), never a bundle.
            base_revision: The head the change was worked out from.
            create_only: Refuse the whole change when any item but *edits* is already there.
            edits: The items a ``create_only`` change may write over, as (cls_name, name).

        Raises:
            ConcurrencyConflictError: The head moved off base_revision. It names the
                first resource of the change.
            ResourceExistsError: ``create_only``, and an item is there.
            ValueError: A deletion names a bundle, whose payload files would stay.
        """
        if bundles := [f"{c}/{n}" for c, n in deletions if self._cls(c).is_bundle]:
            raise ValueError(f"a bundle is deleted by itself: {', '.join(bundles)}")
        named = [(cls_name, name) for cls_name, name, _ in items] + list(deletions)
        with self._holding(*(self._cls(cls_name) for cls_name, _ in named)):
            artifacts: dict[str, str] = {}
            for cls_name, name, doc in items:
                cls = self._cls(cls_name)
                rel = self._rel(cls, name)
                artifacts[rel] = self._yaml(cls, name, rel, doc)
            for cls_name, name in deletions:
                self._check_delete(self._cls(cls_name), name)
            if not named:
                return PublishResult(changed=False)
            return self._publish(
                *named[0],
                artifacts,
                with_actor(message, actor),
                base_revision=base_revision,
                branch=branch,
                deletions=[self._rel(self._cls(cls_name), name) for cls_name, name in deletions],
                create_only=create_only,
                edits=[self._rel(self._cls(cls_name), name) for cls_name, name in edits],
            )

    def payloads(self, cls_name: str, name: str) -> builtins.list[str]:
        """Every payload file in a bundle, as bundle-relative posix paths."""
        cls = self._require_bundle(cls_name)
        with self.reading():
            return self._payload_names(cls, name)

    def _payload_names(self, cls: ResourceClass, name: str) -> builtins.list[str]:
        """Walk a bundle's payload files. Caller holds the guard."""
        base = self._repo.path / self._rel_dir(cls, name)
        if not base.is_dir():
            raise ResourceNotFoundError(self._rel_dir(cls, name))
        return sorted(
            p.relative_to(base).as_posix()
            for p in base.rglob("*")
            if p.is_file() and p.relative_to(base).as_posix() != cls.manifest
        )

    def read_payload_bytes(self, cls_name: str, name: str, relpath: str) -> bytes:
        """Read one payload file out of a bundle, verbatim."""
        cls = self._require_bundle(cls_name)
        rel = self._rel_payload(cls, name, relpath)
        with self.reading():
            target = self._repo.path / rel
            if not target.is_file():
                raise ResourceNotFoundError(rel)
            return target.read_bytes()

    def read_payload(self, cls_name: str, name: str, relpath: str) -> str:
        """Read one text payload file out of a bundle."""
        return self.read_payload_bytes(cls_name, name, relpath).decode("utf-8")

    def put_bundle(
        self,
        cls_name: str,
        name: str,
        doc: dict,
        actor: str,
        writes: dict[str, str | bytes] | None = None,
        removals: builtins.list[str] | None = None,
        message: str | None = None,
        base_revision: str | None = None,
        branch: str = "",
    ) -> PublishResult:
        """Write a bundle's manifest and payload files in ONE commit.

        The manifest and the files it describes move together, so a reader never
        sees a manifest naming content that is not there yet. ``writes`` and
        ``removals`` are bundle-relative paths.
        """
        cls = self._require_bundle(cls_name)
        rel = self._rel(cls, name)
        artifacts: dict[str, str | bytes] = {rel: self._yaml(cls, name, rel, doc)}
        for relpath, content in (writes or {}).items():
            artifacts[self._rel_payload(cls, name, relpath)] = content
        deletions = [self._rel_payload(cls, name, r) for r in (removals or [])]
        msg = with_actor(message or f"{cls.name}({name}): update by {actor}", actor)
        return self._publish(
            cls_name,
            name,
            artifacts,
            msg,
            base_revision=base_revision,
            branch=branch,
            deletions=deletions,
        )

    def _require_bundle(self, cls_name: str) -> ResourceClass:
        cls = self._cls(cls_name)
        if not cls.is_bundle:
            raise ValueError(f"resource class {cls_name!r} is not a bundle class")
        return cls

    def set_key(
        self,
        cls_name: str,
        name: str,
        dotpath: str,
        value: Any,
        actor: str,
        message: str | None = None,
        base_revision: str | None = None,
        branch: str = "",
    ) -> PublishResult:
        """Set a single dot-path (creating intermediates) and commit."""
        cls = self._cls(cls_name)
        msg = with_actor(message or f"{cls.name}({name}): set {dotpath} by {actor}", actor)
        rel = self._rel(cls, name)

        def write(doc: dict, on: str | None) -> PublishResult:
            _set_path(doc, dotpath, value)
            with self._holding(cls):
                return self._publish(
                    cls_name,
                    name,
                    {rel: self._yaml(cls, name, rel, doc)},
                    msg,
                    base_revision=on,
                    branch=branch,
                )

        return self._edit(base_revision, lambda: self._doc_or_empty(cls, name), write)

    def delete_key(
        self,
        cls_name: str,
        name: str,
        dotpath: str,
        actor: str,
        message: str | None = None,
        branch: str = "",
    ) -> PublishResult:
        """Remove a single dot-path (revert to default) and commit."""
        cls = self._cls(cls_name)
        msg = message or f"{cls.name}({name}): delete {dotpath} by {actor}"

        def write(doc: dict, on: str | None) -> PublishResult:
            _del_path(doc, dotpath)
            return self.put(cls_name, name, doc, actor, msg, base_revision=on, branch=branch)

        return self._edit(None, lambda: self._read_doc(cls, name), write)

    def delete(
        self,
        cls_name: str,
        name: str,
        actor: str,
        message: str | None = None,
        base_revision: str | None = None,
        branch: str = "",
    ) -> PublishResult:
        """Delete a whole resource and commit. If base_revision is given, enforce it.

        A bundle takes its payload files with it, in the same commit as its
        manifest - a directory left holding orphaned content would be enumerated
        as neither present nor absent.

        A delete takes the same base_revision condition as a write: removing a
        resource somebody has edited since you read it destroys their change as
        thoroughly as overwriting it would. The head is checked before the absence
        check too, so a stale revision on a resource already gone answers a conflict.
        """
        self._guard_revision(cls_name, name, base_revision)
        cls = self._cls(cls_name)
        # Absence is decided against the tree, so a stale one 404s a resource
        # another replica created and leaves it deployed.
        with self.reading():
            if not self._there(self._file(cls, name)):
                raise ResourceNotFoundError(self._rel(cls, name))
            deletions = [self._rel(cls, name)]
            if cls.is_bundle:
                deletions += [
                    self._rel_payload(cls, name, p) for p in self._payload_names(cls, name)
                ]
        msg = with_actor(message or f"{cls.name}({name}): delete by {actor}", actor)
        with self._holding(cls):
            self._check_delete(cls, name)
            return self._publish(
                cls_name,
                name,
                {},
                msg,
                base_revision=base_revision,
                branch=branch,
                deletions=deletions,
            )
