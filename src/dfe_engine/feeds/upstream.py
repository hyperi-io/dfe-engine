#  Project:      dfe-engine
#  File:         feeds/upstream.py
#  Purpose:      Read the whole of a feed's files from git, a directory or Valhalla
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A feed's files at one revision: a complete tree, or an error and nothing.

Git is read from one commit's objects with no checkout, so a link in the repository is
never followed and no file of the engine's disk can be read through one. Every source is
held to :class:`Bounds`, and one that goes past them is an error.
"""

import asyncio
import hashlib
import json
import os
import re
import shutil
import socket
import ssl
import stat
import tempfile
import threading
import time
from collections.abc import Generator, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, NoReturn
from urllib.parse import SplitResult, unquote, urljoin, urlsplit

import httpx2
from scalo.http import AsyncHttpClient

from dfe_engine.feeds.models import ambiguous_address
from dfe_engine.feeds.pack_bounds import PackTooLargeError, check_pack
from dfe_engine.feeds.types import UnreadableFileError, printable, refuse_deep
from dfe_engine.gitops.dulwich_auth import authed_https_url
from dfe_engine.gitops.dulwich_transport import as_path_bytes, pool_manager, tls_context
from dfe_engine.outbound_tls import OutboundTls

MAX_FILE_BYTES = 1024 * 1024
"""A larger file is skipped by name, and the items it gave stay."""

_TOO_LARGE = f"it is larger than {MAX_FILE_BYTES} bytes"

_VALHALLA_PATH = "/api/v1/getsigma"
# Valhalla's public key, which gives the public set.
_VALHALLA_DEMO_KEY = "1" * 64
# A getsigma entry with neither holds no rule.
_RULE_KEYS = frozenset({"detection", "correlation"})
# The longest wait for a connection, or for the next bytes of a reply.
_IDLE_SECONDS = 30
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_MOST_REDIRECTS = 5
_DEFAULT_PORTS = {"http": 80, "https": 443}
# Characters JSON leaves bare that YAML reads as a line break or refuses.
_YAML_UNSAFE = re.compile("[\x7f-\x9f\u2028\u2029]")
_NOT_RULES = "Valhalla answered with something that isn't a set of rules"
# What the content type of every smart HTTP answer starts with.
_SMART_KIND = "application/x-git-"
# How dulwich words a status it has no class for.
_GIT_STATUS = re.compile(r"unexpected http resp (\d{3})\b")
_PLAIN_HOST = re.compile(r"[a-z0-9._-]+|[0-9a-f:.]+")
_CLOSED = "it closed the connection without a full answer"
# OpenSSL's X509_V_ERR numbers for the faults a person can put right.
_CERTIFICATE_FAULTS = {
    9: "it isn't valid yet",
    10: "it has expired",
    18: "it is self-signed",
    19: "its chain ends in an unknown self-signed certificate",
    20: "its issuer isn't known",
    21: "its issuer isn't known",
    62: "it is for another host",
    64: "it is for another address",
}
# Why a fetch failed, by the first kind found anywhere behind its error.
_REASONS: tuple[tuple[type[BaseException], str], ...] = (
    (socket.gaierror, "its name doesn't resolve"),
    (ssl.SSLError, "the TLS handshake failed"),
    (ConnectionRefusedError, "the connection was refused"),
    (TimeoutError, "it didn't answer in time"),
)


class UpstreamError(Exception):
    """The feed's files couldn't all be read, so none of them are taken."""


class Deadline:
    """The time one fetch of a feed has, from when it is made. None is no limit."""

    def __init__(self, seconds: float | None = None) -> None:
        self._seconds = seconds
        self._ends = None if seconds is None else time.monotonic() + seconds

    def remaining(self) -> float | None:
        """The seconds left, or None for no limit."""
        return None if self._ends is None else max(self._ends - time.monotonic(), 0.0)

    @property
    def expired(self) -> bool:
        """Whether the time has run out."""
        return self.remaining() == 0.0

    def error(self) -> UpstreamError:
        """What a fetch that ran out of time fails with."""
        return UpstreamError(f"the fetch took over {self._seconds:g} seconds")

    def check(self) -> None:
        """Stop a fetch that is out of time.

        Raises:
            UpstreamError: It is.
        """
        if self.expired:
            raise self.error()


@dataclass(frozen=True, slots=True)
class Bounds:
    """The most one fetch of a feed takes.

    Attributes:
        bytes: Received, inflated or read, after any compression.
        files: Files and directories, or Valhalla's rules.
    """

    bytes: int
    files: int


@dataclass(frozen=True, slots=True)
class UpstreamFile:
    """One file of a feed."""

    path: str
    text: str


@dataclass(frozen=True, slots=True)
class Upstream:
    """Every file of a feed at one revision.

    Attributes:
        revision: What names this state of upstream.
        files: The files, by path.
        skipped: Each file left unread, and why.
    """

    revision: str
    files: tuple[UpstreamFile, ...] = ()
    skipped: dict[str, str] = field(default_factory=dict)


def _behind(exc: BaseException) -> Iterator[BaseException]:
    """*exc* and everything it was raised from, each group opened."""
    waiting, seen = [exc], set()
    while waiting:
        found = waiting.pop(0)
        if id(found) in seen:
            continue
        seen.add(id(found))
        yield found
        if isinstance(found, BaseExceptionGroup):
            waiting.extend(found.exceptions)
        if (cause := found.__cause__ or found.__context__) is not None:
            waiting.append(cause)


def _first[E: BaseException](chain: Sequence[BaseException], kind: type[E]) -> E | None:
    return next((found for found in chain if isinstance(found, kind)), None)


def failure_reason(exc: BaseException) -> str:
    """Why a fetch failed: fixed words, a status, an errno's text or the error's class."""
    from dulwich.client import HTTPUnauthorized
    from dulwich.errors import GitProtocolError, HangupException, NotGitRepository

    chain = list(_behind(exc))
    if (refused := _first(chain, ssl.SSLCertVerificationError)) is not None:
        why = _CERTIFICATE_FAULTS.get(getattr(refused, "verify_code", 0))
        return f"its certificate isn't trusted{f' ({why})' if why else ''}"
    for kind, words in _REASONS:
        if _first(chain, kind) is not None:
            return words
    if number := next((e.errno for e in chain if isinstance(e, OSError) and e.errno), None):
        return os.strerror(number)
    if any(_first(chain, kind) for kind in (ConnectionError, httpx2.RemoteProtocolError)):
        return _CLOSED
    if _first(chain, HTTPUnauthorized) is not None:
        return "it asks for credentials, or refuses these"
    if _first(chain, NotGitRepository) is not None:
        return "there is no git repository at that address"
    if (answered := _first(chain, httpx2.HTTPStatusError)) is not None:
        return f"it answered HTTP {answered.response.status_code}"
    if _first(chain, HangupException) is not None:
        return _CLOSED
    if (said := _first(chain, GitProtocolError)) is not None:
        if status := _GIT_STATUS.match(str(said)):
            return f"it answered HTTP {status[1]}"
        return "the git server answered with an error, or with something that isn't git"
    fault = next(found for found in chain if not isinstance(found, BaseExceptionGroup))
    return f"an unexpected {type(fault).__name__}"


def host_of(url: str) -> str:
    """The host *url* names, or "the repository" where it could be part of a credential."""
    unnamed = "the repository"
    try:
        parts = urlsplit(url)
    except ValueError:
        return unnamed
    # A secret holding a slash leaves its "@" past the host.
    rest = unquote(parts.path + parts.query + parts.fragment)
    host = parts.hostname or ""
    return unnamed if "@" in rest or not _PLAIN_HOST.fullmatch(host) else host


def _failure(exc: Exception, url: str) -> UpstreamError:
    """What a fetch of *url* that ended in *exc* fails with."""
    if isinstance(exc, PackTooLargeError):
        return UpstreamError(str(exc))
    if isinstance(exc, json.JSONDecodeError | UnicodeDecodeError):
        return UpstreamError(_NOT_RULES)
    return UpstreamError(f"couldn't fetch from {host_of(url)}: {failure_reason(exc)}")


def _within(path: str, suffixes: Sequence[str]) -> bool:
    return PurePosixPath(path).suffix in suffixes


def _text(data: bytes, path: str, skipped: dict[str, str]) -> UpstreamFile | None:
    if len(data) > MAX_FILE_BYTES:
        skipped[path] = _TOO_LARGE
        return None
    try:
        return UpstreamFile(path, data.decode("utf-8"))
    except UnicodeDecodeError:
        skipped[path] = "it isn't UTF-8"
        return None


def read_git(
    url: str,
    branch: str,
    subdir: str,
    suffixes: Sequence[str],
    *,
    work: Path,
    known: str | None,
    bounds: Bounds,
    username: str = "",
    token: str = "",
    tls: OutboundTls = OutboundTls(),
    deadline: Deadline | None = None,
) -> Upstream | None:
    """Fetch the tip of *branch* without its history and read it, None where unmoved.

    Each call makes its own scratch directory under *work* and removes only that.

    Raises:
        UpstreamError: The fetch failed, the branch or directory isn't there, or it is
            past *bounds*.
    """
    from dulwich.client import get_transport_and_path
    from dulwich.repo import Repo

    deadline = deadline or Deadline()
    authed = authed_https_url(url, username, token)
    scratch = None
    try:
        work.mkdir(parents=True, exist_ok=True)
        scratch = Path(tempfile.mkdtemp(dir=work))
        with Repo.init_bare(str(scratch)) as repo:
            config = repo.get_config_stack()
            pool: dict[str, Any] = {}
            manager = None
            if urlsplit(url).scheme in ("https", "http"):
                # A redirect may take plain http to https, so the profile is set for both.
                secure = urlsplit(url)._replace(scheme="https").geturl()
                context = tls_context(secure, tls, connection="feed git")
                manager = pool_manager(config, base_url=url, context=context, timeout=_IDLE_SECONDS)
                _hold_replies(manager, bounds.bytes, deadline)
                pool["pool_manager"] = manager
            client, host_path = get_transport_and_path(authed, config=config, **pool)
            path = as_path_bytes(host_path)
            with _cut_at(manager, deadline):
                head = client.get_refs(path).refs.get(f"refs/heads/{branch}".encode())
                deadline.check()
                if head is None:
                    raise UpstreamError("the repository has no branch of the name the feed gives")
                if head.decode() == known:
                    return None
                _fetch(client, path, repo, head, bounds, deadline)
            return _read_commit(repo, head, subdir, suffixes, bounds, deadline)
    except UpstreamError:
        raise
    except Exception as exc:
        # A connection cut at the deadline fails with whatever the read made of it.
        if deadline.expired:
            raise deadline.error() from None
        raise _failure(exc, url) from None
    finally:
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)


def _over(bounds_bytes: int) -> UpstreamError:
    return UpstreamError(f"the repository is over {bounds_bytes} bytes")


def _port(parts: SplitResult) -> int | None:
    """The port *parts* connects to, None where it names one that isn't a port."""
    try:
        port = parts.port
    except ValueError:
        return None
    return _DEFAULT_PORTS.get(parts.scheme) if port is None else port


def _same_place(url: str, target: str) -> None:
    """Follow a redirect only to the host and port already checked, or from plain http to https.

    The step to https is taken only between the two default ports, and never back.

    Raises:
        UpstreamError: *target* is anywhere else.
    """
    asked, given = urlsplit(url), urlsplit(target)
    downgraded = asked.scheme == "https" and given.scheme != "https"
    stepped_up = (asked.scheme, _port(asked), given.scheme, _port(given)) == (
        "http",
        _DEFAULT_PORTS["http"],
        "https",
        _DEFAULT_PORTS["https"],
    )
    moved = given.hostname != asked.hostname or not (stepped_up or _port(given) == _port(asked))
    unclear = ambiguous_address(target)
    if given.scheme not in ("http", "https") or moved or downgraded or unclear:
        raise UpstreamError("it redirects to another address, which isn't followed")


def _smart_only(response: Any) -> None:
    """Close and refuse a good answer that isn't git's smart protocol.

    dulwich reads any other as a dumb server's, whose objects no bound here covers.

    Raises:
        GitProtocolError: Its content type isn't git's.
    """
    from dulwich.errors import GitProtocolError

    kind = response.headers.get("content-type", "")
    if response.status == 200 and not kind.startswith(_SMART_KIND):
        response.close()
        raise GitProtocolError("the answer isn't git's smart protocol")


def _hold_replies(manager: Any, most: int, deadline: Deadline) -> None:
    """Count what every reply through *manager* gives, decoded, and stop past *most*.

    Redirects are followed here, so one to another address is never connected to.
    """
    send = manager.request
    received = 0

    def counting(response: Any) -> Any:
        read = response.read

        def counted(amt: int | None = None) -> bytes:
            nonlocal received
            deadline.check()
            # urllib3 inflates no further than the size asked for.
            left = most - received + 1
            data = read(left if amt is None or amt < 0 else min(amt, left))
            received += len(data)
            if received > most:
                raise _over(most)
            return data

        response.read = counted
        return response

    def request(method: str, url: str, **kwargs: Any) -> Any:
        # A retry would open a connection after the deadline had cut the last one.
        kwargs["retries"] = False
        for _ in range(_MOST_REDIRECTS + 1):
            deadline.check()
            response = counting(send(method, url, **kwargs))
            if response.status not in _REDIRECTS:
                _smart_only(response)
                response.url = url
                return response
            response.close()
            target = urljoin(url, response.headers.get("location", ""))
            _same_place(url, target)
            url = target
        raise UpstreamError(f"it redirects more than {_MOST_REDIRECTS} times")

    manager.request = request


def _shut(sock: socket.socket) -> None:
    with suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)


@contextmanager
def _cut_at(manager: Any, deadline: Deadline) -> Generator[None]:
    """Shut every connection *manager* opens once *deadline* passes.

    The per-read timeout never fires on a server that sends a byte at a time.
    """
    remaining = deadline.remaining()
    if manager is None or remaining is None:
        yield
        return
    held: list[socket.socket] = []
    lock = threading.Lock()

    def keeping(connection: Any) -> type:
        class Kept(connection):
            def _new_conn(self) -> socket.socket:
                sock = super()._new_conn()
                # TLS detaches the socket it wraps, and a duplicate still shuts it.
                with lock:
                    held.append(sock.dup())
                    if deadline.expired:
                        _shut(held[-1])
                return sock

        return Kept

    manager.pool_classes_by_scheme = {
        scheme: type(pool.__name__, (pool,), {"ConnectionCls": keeping(pool.ConnectionCls)})
        for scheme, pool in manager.pool_classes_by_scheme.items()
    }

    def cut() -> None:
        with lock:
            for sock in held:
                _shut(sock)

    timer = threading.Timer(remaining, cut)
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()
        with lock:
            for sock in held:
                sock.close()


def _fetch(
    client: Any, path: bytes, repo: Any, head: bytes, bounds: Bounds, deadline: Deadline
) -> None:
    """Add to *repo* the commit *head* and its tree, checked before the pack is indexed."""
    pack, commit, abort = repo.object_store.add_pack()
    received = 0

    def take(data: bytes) -> int:
        nonlocal received
        deadline.check()
        received += len(data)
        if received > bounds.bytes:
            raise _over(bounds.bytes)
        return pack.write(data)

    try:
        client.fetch_pack(
            path,
            lambda refs, depth=None: [head],
            repo.get_graph_walker(),
            take,
            depth=1,
        )
        deadline.check()
        pack.seek(0)
        # A tree is parsed whole, so one object is held well under the total.
        check_pack(
            pack,
            most_bytes=bounds.bytes,
            most_object=bounds.bytes // 8,
            most_objects=3 * bounds.files,
        )
        pack.seek(0, 2)
    except BaseException:
        abort()
        raise
    commit()


def _entries(
    repo: Any, tree_id: bytes, most: int, deadline: Deadline
) -> Iterator[tuple[bytes, int, bytes]]:
    """Each file under a tree, giving up past *most* entries.

    Counted as they are walked, because trees that share subtrees expand past their size.
    """
    waiting, seen = [(b"", tree_id)], 0
    while waiting:
        prefix, sha = waiting.pop()
        deadline.check()
        for entry in repo[sha].iteritems():
            seen += 1
            if seen > most:
                raise UpstreamError(f"the repository holds over {most} files and directories")
            name = prefix + entry.path
            if stat.S_ISDIR(entry.mode):
                waiting.append((name + b"/", entry.sha))
            else:
                yield name, entry.mode, entry.sha


def _read_commit(
    repo: Any,
    head: bytes,
    subdir: str,
    suffixes: Sequence[str],
    bounds: Bounds,
    deadline: Deadline,
) -> Upstream:
    from dulwich.object_store import tree_lookup_path
    from dulwich.objects import Blob, Commit, Tree

    commit = repo[head]
    if not isinstance(commit, Commit):
        raise UpstreamError("the branch doesn't point at a commit")
    tree_id = commit.tree
    if subdir:
        try:
            _, tree_id = tree_lookup_path(repo.get_object, tree_id, subdir.encode())
        except KeyError:
            raise UpstreamError("the repository has no directory at the feed's subdir") from None
        if not isinstance(repo[tree_id], Tree):
            raise UpstreamError("the feed's subdir isn't a directory")
    skipped: dict[str, str] = {}
    files: list[UpstreamFile] = []
    held = 0
    for name_bytes, mode, sha in _entries(repo, tree_id, bounds.files, deadline):
        name = name_bytes.decode("utf-8", errors="replace")
        path = printable(f"{subdir}/{name}" if subdir else name)
        if not stat.S_ISREG(mode) or not _within(path, suffixes):
            continue
        blob = repo[sha]
        if not isinstance(blob, Blob):
            continue
        # One object under many names adds up past the pack that holds it once.
        held += blob.raw_length()
        if held > bounds.bytes:
            raise UpstreamError(f"the files come to over {bounds.bytes} bytes")
        if (file := _text(blob.data, path, skipped)) is not None:
            files.append(file)
    return Upstream(head.decode(), tuple(sorted(files, key=lambda f: f.path)), skipped)


def _inside(path: Path, directory: Path) -> str:
    """*path* as the feed's *directory* holds it, in characters an answer can send."""
    held = path.relative_to(directory).as_posix()
    return os.fsencode(held).decode("utf-8", "backslashreplace")


def _unreadable(exc: OSError, path: Path, directory: Path) -> NoReturn:
    named = "the directory" if path == directory else _inside(path, directory)
    raise UpstreamError(f"{named} couldn't be read: {failure_reason(exc)}") from None


def _listed(
    root: Path, directory: Path, most: int, deadline: Deadline
) -> list[tuple[Path, os.stat_result]]:
    """Each regular file under *root* with its state, following no link.

    A directory that can't be listed stops the read, since it would read as removals.
    """
    found: list[tuple[Path, os.stat_result]] = []
    seen = 0

    def unlistable(exc: OSError) -> None:
        _unreadable(exc, Path(exc.filename), directory)

    for base, directories, names in os.walk(root, onerror=unlistable):
        deadline.check()
        seen += len(directories) + len(names)
        if seen > most:
            raise UpstreamError(f"the directory holds over {most} files and directories")
        for name in names:
            path = Path(base, name)
            try:
                state = path.lstat()
            except OSError as exc:
                _unreadable(exc, path, directory)
            if stat.S_ISREG(state.st_mode):
                found.append((path, state))
    return sorted(found, key=lambda entry: entry[0])


def _read_listed(found: Path, directory: Path, listed: os.stat_result) -> bytes:
    """A file's bytes, up to one past the limit, as it was when it was listed."""
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(found, flags), "rb") as file:
            data = file.read(MAX_FILE_BYTES + 1)
            now = os.fstat(file.fileno())
    except OSError as exc:
        _unreadable(exc, found, directory)
    if (now.st_size, now.st_mtime_ns) != (listed.st_size, listed.st_mtime_ns):
        named = _inside(found, directory)
        raise UpstreamError(f"{named} changed while the directory was read")
    return data


def read_directory(
    directory: Path,
    subdir: str,
    suffixes: Sequence[str],
    *,
    known: str | None,
    bounds: Bounds,
    deadline: Deadline | None = None,
) -> Upstream | None:
    """Read the files under *directory*, None where none of them changed.

    Raises:
        UpstreamError: There is no such directory, something in it couldn't be read or
            changed while it was, or it is past *bounds*.
    """
    deadline = deadline or Deadline()
    directory = directory.resolve()
    root = (directory / subdir).resolve() if subdir else directory
    if not root.is_relative_to(directory) or not root.is_dir():
        raise UpstreamError("there is no directory at the feed's location and subdir")
    skipped: dict[str, str] = {}
    files: list[UpstreamFile] = []
    digest = hashlib.sha256()
    held = 0
    listing = _listed(root, directory, bounds.files, deadline)
    for found, state in listing:
        path = printable(_inside(found, directory))
        if not _within(path, suffixes):
            continue
        deadline.check()
        data = _read_listed(found, directory, state)
        stored = os.fsencode(found.relative_to(directory).as_posix())
        digest.update(stored + f"\0{state.st_size}\0".encode())
        if len(data) > MAX_FILE_BYTES:
            skipped[path] = _TOO_LARGE
            continue
        held += len(data)
        if held > bounds.bytes:
            raise UpstreamError(f"the files come to over {bounds.bytes} bytes")
        digest.update(hashlib.sha256(data).digest())
        if (file := _text(data, path, skipped)) is not None:
            files.append(file)
    # A file moved between two of its directories is in neither's listing.
    again = _listed(root, directory, bounds.files, deadline)
    before, after = (
        [found for found, _ in each if _within(printable(_inside(found, directory)), suffixes)]
        for each in (listing, again)
    )
    if before != after:
        raise UpstreamError("the directory changed while it was read")
    revision = digest.hexdigest()
    if revision == known:
        return None
    return Upstream(revision, tuple(files), skipped)


def _valhalla_rules(data: Any) -> list[dict[str, Any]]:
    """The rules of a getsigma answer, ``{"rules": [...]}``.

    An entry with an id and no detection stays in, for the caller to leave out by name.
    Anything else is an error, since a short answer would read as rules withdrawn.
    """
    rules = data.get("rules") if isinstance(data, dict) else None
    if not isinstance(rules, list) or not rules:
        raise UpstreamError(_NOT_RULES)
    if not all(isinstance(r, dict) and (r.get("id") or r.keys() & _RULE_KEYS) for r in rules):
        raise UpstreamError("Valhalla's answer holds an entry that isn't a rule")
    return rules


def _json_text(rule: dict[str, Any]) -> str:
    """One rule as JSON, which YAML reads with every string still a string."""
    text = json.dumps(rule, ensure_ascii=False, indent=1)
    return _YAML_UNSAFE.sub(lambda found: f"\\u{ord(found[0]):04x}", text) + "\n"


async def _valhalla_reply(client: AsyncHttpClient, form: dict[str, str], most: int) -> bytes:
    """Valhalla's answer, asked for uncompressed and read no further than *most* bytes.

    A compressed answer is an error, since a small one can inflate past any bound while
    it is being read.
    """
    url = _VALHALLA_PATH
    total = 0
    for _ in range(_MOST_REDIRECTS + 1):
        # scalo's client has no streaming request, so this takes the httpx2 one it holds.
        async with client._client.stream(
            "POST", url, data=form, headers={"Accept-Encoding": "identity"}
        ) as response:
            target = None
            if response.status_code in _REDIRECTS:
                # httpx2's own join escapes the characters _same_place looks for.
                target = urljoin(str(response.url), response.headers.get("location", ""))
                _same_place(str(response.url), target)
            else:
                response.raise_for_status()
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise UpstreamError("Valhalla compressed its answer though asked not to")
            received = bytearray()
            async for piece in response.aiter_raw():
                received += piece
                total += len(piece)
                if total > most:
                    raise UpstreamError(f"Valhalla's answer is over {most} bytes")
            if target is None:
                return bytes(received)
            url = target
    raise UpstreamError(f"Valhalla redirects more than {_MOST_REDIRECTS} times")


async def read_valhalla(
    base_url: str,
    suffix: str,
    *,
    known: str | None,
    bounds: Bounds,
    api_key: str = "",
    tls: OutboundTls = OutboundTls(),
    deadline: Deadline | None = None,
) -> Upstream | None:
    """Ask Valhalla for its rules, one file each, None where the set is unchanged.

    Raises:
        UpstreamError: The request failed, its answer isn't a set of rules, or it is
            past *bounds*.
    """
    deadline = deadline or Deadline()
    form = {"apikey": api_key or _VALHALLA_DEMO_KEY, "format": "json"}
    try:
        async with (
            asyncio.timeout(deadline.remaining()),
            AsyncHttpClient(
                base_url=base_url.rstrip("/"),
                timeout=_IDLE_SECONDS,
                connect_timeout=_IDLE_SECONDS,
                **tls.for_url(base_url).http_kwargs(base_url),
            ) as client,
        ):
            reply = await _valhalla_reply(client, form, bounds.bytes)
        rules = _valhalla_rules(json.loads(reply))
        if len(rules) > bounds.files:
            raise UpstreamError(f"Valhalla answered with over {bounds.files} rules")
    except UpstreamError:
        raise
    except Exception as exc:
        if deadline.expired:
            raise deadline.error() from None
        raise _failure(exc, base_url) from None
    revision = hashlib.sha256(json.dumps(rules, sort_keys=True).encode()).hexdigest()
    if revision == known:
        return None
    skipped: dict[str, str] = {}
    files: list[UpstreamFile] = []
    for at, rule in enumerate(rules):
        deadline.check()
        name = printable(f"{rule.get('id') or at}{suffix}")
        if not rule.keys() & _RULE_KEYS:
            skipped[name] = "it has no detection, so it may be cut short"
            continue
        try:
            # Indented output grows with the square of the nesting.
            refuse_deep(rule)
        except UnreadableFileError as exc:
            skipped[name] = str(exc)
            continue
        text = _json_text(rule).encode("utf-8", errors="surrogatepass")
        if (file := _text(text, name, skipped)) is not None:
            files.append(file)
    return Upstream(revision, tuple(files), skipped)
