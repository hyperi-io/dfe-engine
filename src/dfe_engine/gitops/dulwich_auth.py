#  Project:      dfe-engine
#  File:         gitops/dulwich_auth.py
#  Purpose:      Shared dulwich HTTPS credential embed + on-disk scrub (F-GITOPS-TOKEN)
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""dulwich HTTPS-credential helpers: embed for one op, keep it off disk and out of logs.

``dulwich.porcelain`` clone/push/fetch take no username/password kwargs. HTTPS
auth is carried IN THE URL. That has two security hazards:

- ``porcelain.clone`` persists whatever URL it cloned from into the clone's
  ``.git/config`` - so a ``https://user:token@host`` URL leaves the plaintext
  token on disk (a shared / in-cluster volume, readable by any co-located
  sidecar, exec shell, or snapshot);
- every porcelain op writes the URL AS SUPPLIED to its ``errstream`` (stderr by
  default) and into its failure messages - ``Push to <url> successful.`` puts the
  deploy token in the container log in clear.

The safe pattern (F-GITOPS-TOKEN): supply the credentialed URL EXPLICITLY on each
op, scrub the stored remote back to the bare URL, and route the op's output and
errors through the redactors here. These helpers are that pattern, shared by
every dulwich caller (the gitops deploy repo + the rule feed fetch) so
the escaping, the scrub and the redaction are written once.
"""

import contextlib
import io
import re
import shutil
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

from scalo.grippo import mask_url_userinfo
from scalo.logger import logger

_USERINFO_MASK = "***"
"""What stands in for a URL's whole ``user:password`` in a log line."""

# Git sideband progress rewrites one line with \r and only ends it with \n, so a
# \n-only split buffers a whole fetch's progress into one unredacted-until-EOF blob.
_LINE_END_RE = re.compile(rb"[\r\n]")


def redact_credentials(text: str) -> str:
    """Return *text* with the ``user:secret`` userinfo of every URL replaced.

    Applied to anything derived from a credentialed remote URL before it reaches a
    log, a stream or an exception message - dulwich embeds the URL verbatim in all
    three. The userinfo runs to the last ``@`` a host follows, so a token holding
    ``@`` or ``/`` goes whole. A credential-free ``ssh://git@host`` has no colon and is
    left alone.
    """
    return mask_url_userinfo(text, _USERINFO_MASK, keep_user=False)


class RedactingErrStream(io.RawIOBase):
    r"""Binary sink for a dulwich op's ``errstream``, redacted and logged at debug.

    ``porcelain.push`` writes ``Push to <remote_location> successful.`` here, and
    ``remote_location`` is the URL as supplied - including the basic-auth token the
    HTTPS path has to carry. The default errstream is stderr, so that line puts the
    deploy-repo token in the container log in clear.

    Redaction is per LINE, not per chunk: dulwich writes progress in whatever sizes
    the transport hands it, so a URL split across two writes would pass the regex
    unredacted if each chunk were matched on its own. A line ends at ``\r`` or
    ``\n`` -- sideband progress uses the carriage return to overwrite in place.
    """

    def __init__(self) -> None:
        """Start with nothing buffered."""
        self._buffer = bytearray()

    def writable(self) -> bool:
        """Always writable - this stream only ever accepts output."""
        return True

    def write(self, data, /) -> int:
        """Buffer the chunk, log every complete line redacted, report it consumed."""
        raw = bytes(data)
        self._buffer.extend(raw)
        while True:
            match = _LINE_END_RE.search(self._buffer)
            if match is None:
                break
            self._log(bytes(self._buffer[: match.start()]))
            del self._buffer[: match.end()]
        return len(raw)

    def progress(self, data: bytes) -> None:
        """Take one chunk through ``write``, in the callback shape dulwich's fetch reports with."""
        self.write(data)

    def close(self) -> None:
        """Log whatever the last write left unterminated, then close."""
        if self._buffer:
            self._log(bytes(self._buffer))
            self._buffer.clear()
        super().close()

    @staticmethod
    def _log(raw: bytes) -> None:
        line = redact_credentials(raw.decode("utf-8", "replace")).strip()
        if line:
            logger.debug(line)


def lower_scheme(url: str) -> str:
    """Return *url* with its scheme in lower case, which every transport check matches on."""
    scheme, separator, rest = url.partition("://")
    return f"{scheme.lower()}{separator}{rest}" if separator else url


def authed_https_url(
    url: str, username: str | None, token: str | None, *, default_username: str = "x-access-token"
) -> str:
    """Return ``url`` with basic-auth creds spliced in - HTTPS + token only.

    A non-HTTP URL (ssh / local path) or an absent token is returned UNCHANGED
    (SSH auths via the agent, a public repo needs nothing). When a token is
    present the username defaults to ``default_username`` (the git-forge
    token-user convention, e.g. GitHub's ``x-access-token``). The result is passed
    per-op and never persisted - pair every clone with :func:`scrub_remote_credentials` and
    :func:`remove_reflogs`.
    """
    token = (token or "").strip()
    if not token or urlsplit(url).scheme not in ("http", "https"):
        return url
    user = quote(username or default_username, safe="")
    scheme, rest = _without_userinfo(url).split("://", 1)
    return f"{scheme}://{user}:{quote(token, safe='')}@{rest}"


def scrub_remote_credentials(repo_path: str | Path, remote_url: str) -> None:
    """Rewrite ``remote.origin.url`` to ``remote_url`` without its credentials.

    ``porcelain.clone`` writes the URL it cloned from into ``.git/config``. push()/fetch()
    re-supply the authed URL on every call, so the stored remote never needs the
    credential (F-GITOPS-TOKEN). Raises if the config cannot be written - a caller that
    wants best-effort hardening wraps the call.
    """
    from dulwich.repo import Repo

    with Repo(str(repo_path)) as repo:
        config = repo.get_config()
        config.set((b"remote", b"origin"), b"url", _without_userinfo(remote_url).encode())
        config.write_to_path()


def remove_reflogs(repo_path: str | Path) -> None:
    """Delete a clone's reflogs, whose clone entries hold the URL with its credentials.

    The stash list is a reflog too, holds no URL and stays.

    The engine reads no reflog. Call it where nothing else writes to the clone, since dulwich
    logs every ref it moves.

    Raises:
        OSError: A reflog is still on disk.
    """
    logs = Path(repo_path) / ".git" / "logs"
    stash = logs / "refs" / "stash"
    with contextlib.suppress(FileNotFoundError):
        if not stash.is_file():
            shutil.rmtree(logs)
            return
        for path in logs.rglob("*"):
            if path != stash and not path.is_dir():
                path.unlink()


def _without_userinfo(url: str) -> str:
    """Drop ``user:secret@`` from an HTTP(S) URL, which an operator may have set."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        return url
    return urlunsplit(parts._replace(netloc=parts.netloc.rpartition("@")[2]))
