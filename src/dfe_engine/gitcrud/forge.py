#  Project:      dfe-engine
#  File:         gitcrud/forge.py
#  Purpose:      Provider-agnostic interface to open and find review PRs on the deploy repo
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Open a pull/merge request on the deploy repo's git forge, and find the open one.

When a production+team governed write may NOT commit straight to main (see
gitcrud/routing.py + docs/control-plane/gitops-commit-standard.md section 4), the engine pushes
a short-lived branch and opens a PR for review. The forge REST call is injectable:
Forgejo/Gitea, GitHub and GitLab plug in behind one ``ForgeProvider`` protocol,
selected from settings. REST goes over scalo's HTTP clients (retries +
raise_for_status baked in) -- never a git CLI, matching the rest of the gitops
bridge.
"""

import asyncio
import base64
import itertools
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, override, runtime_checkable
from urllib.parse import quote, urlsplit

import httpx2
from scalo.http import AsyncHttpClient, HttpClient
from scalo.logger import logger

from dfe_engine.gitops.dulwich_auth import lower_scheme, redact_credentials
from dfe_engine.outbound_tls import OutboundTls

if TYPE_CHECKING:
    from dfe_engine.settings import GitopsSettings


@dataclass(frozen=True)
class PullRequest:
    """A review PR (or merge request)."""

    number: int
    url: str
    branch: str
    closed: bool = False


# GitHub and Forgejo say "pull request already exists", GitLab "open merge request already exists".
_PR_EXISTS = re.compile(r"(pull|merge) request already exists", re.IGNORECASE)
# A read waits on the forge, so this bounds a whole lookup, however many requests it makes.
_LOOKUP_TIMEOUT_SECONDS = 5.0


class ForgeError(RuntimeError):
    """Raised when the forge refuses or fails to open the PR.

    Attributes:
        status: The HTTP status the forge answered, None when it did not answer.
    """

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status

    @property
    def exists(self) -> bool:
        """Whether the forge refused a PR its branch has open: 422 on GitHub, 409 elsewhere.

        Both statuses refuse a PR for other reasons too, so the text decides.
        """
        return self.status in (409, 422) and bool(_PR_EXISTS.search(str(self)))


class ForgeProvider(Protocol):
    """Anything that can open a review PR for a pushed branch."""

    def open_pull_request(self, *, head: str, base: str, title: str, body: str) -> PullRequest:
        """Open a review PR from *head* into *base*."""


@runtime_checkable
class ReviewFinder(Protocol):
    """A forge that can also find the review PR a branch has open."""

    def find_open_pull_request(self, *, head: str, base: str) -> PullRequest | None:
        """The open review PR from *head* into *base*, None where there is none."""


@runtime_checkable
class ReviewRecords(Protocol):
    """A forge that can also find a review PR a person closed."""

    def find_pull_request(
        self, *, head: str, base: str, seconds: float | None = None
    ) -> PullRequest | None:
        """The newest review PR from *head* into *base*, open or closed, else None."""


@dataclass(frozen=True)
class _RepoCoords:
    scheme: str
    # Bare hostname, no port -- what provider inference and the github.com check want.
    host: str
    # host:port when the remote carried one. The API's authority. Kept separate from
    # `host` so a port can never leak into a hostname comparison.
    authority: str
    owner: str
    repo: str


def _split_repo_url(repo_url: str) -> _RepoCoords:
    """Parse ``owner`` + ``repo`` (and host) from an HTTPS or SSH remote URL.

    Handles ``https://host/owner/repo(.git)`` and the two SSH shapes
    ``git@host:owner/repo(.git)`` and ``ssh://git@host/owner/repo(.git)``.
    """
    url = lower_scheme(repo_url.strip())
    if url.startswith(("http://", "https://", "ssh://")):
        parts = urlsplit(url)
        is_ssh = parts.scheme == "ssh"
        scheme = "https" if parts.scheme in ("ssh", "") else parts.scheme
        host = parts.hostname or ""
        # The REST API lives on the same host:port as an http(s) remote, so the port
        # has to survive. urlsplit().hostname DROPS it, which sent every review PR to
        # :80 on a self-hosted forge -- and a self-hosted Forgejo on :3000 is the DFE
        # default, so the PR just hung until the 15s client timeout. An ssh:// port is
        # the SSH port, not the API's, so it is deliberately NOT carried over.
        authority = host if is_ssh or not parts.port else f"{host}:{parts.port}"
        path = parts.path
    elif "@" in url and ":" in url.split("@", 1)[1]:
        # scp-like SSH: git@host:owner/repo.git (the part after ':' is the path,
        # never a port -- so there is nothing to carry).
        host_part, path = url.split("@", 1)[1].split(":", 1)
        host = host_part
        authority = host
        scheme = "https"
    else:
        raise ValueError(f"unrecognised repo_url: {repo_url!r}")

    segments = [s for s in path.strip("/").split("/") if s]
    if len(segments) < 2:
        raise ValueError(f"repo_url has no owner/repo: {repo_url!r}")
    owner = "/".join(segments[:-1])  # GitLab allows nested groups
    repo = segments[-1]
    if repo.endswith(".git"):
        repo = repo[:-4]
    if not host or not owner or not repo:
        raise ValueError(f"repo_url missing host/owner/repo: {repo_url!r}")
    return _RepoCoords(scheme=scheme, host=host, authority=authority, owner=owner, repo=repo)


def _infer_provider(host: str) -> str:
    h = host.lower()
    if "github" in h:
        return "github"
    if "gitlab" in h:
        return "gitlab"
    return "forgejo"  # Forgejo/Gitea is the self-hosted default


class _RestForge:
    """Shared REST plumbing: the calls, their failures and the links they answer."""

    provider = "rest"

    def __init__(
        self,
        *,
        api_base: str,
        owner: str,
        repo: str,
        token: str = "",
        username: str = "",
        client: HttpClient | None = None,
        tls: OutboundTls = OutboundTls(),
    ) -> None:
        self._base = api_base.rstrip("/")
        self._owner = owner
        self._repo = repo
        self._token = token
        self._username = username
        self._client = client
        self._tls = tls

    def open_pull_request(self, *, head: str, base: str, title: str, body: str) -> PullRequest:
        """Each provider maps this to its own PR/merge-request REST endpoint."""
        raise NotImplementedError

    def find_open_pull_request(self, *, head: str, base: str) -> PullRequest | None:
        """The open review PR from *head* into *base*, None where there is none.

        Raises:
            ForgeError: The forge refused, or did not answer inside the lookup's time.
        """
        return self._looked_up(head, base, _LOOKUP_TIMEOUT_SECONDS, closed=False)

    def find_pull_request(
        self, *, head: str, base: str, seconds: float | None = None
    ) -> PullRequest | None:
        """The newest review PR from *head* into *base*, open or closed, else None.

        Args:
            head: The branch the PR is from.
            base: The branch it is into.
            seconds: The time the caller has left, where that is less than a lookup's own.

        Raises:
            ForgeError: The forge refused, or did not answer inside the lookup's time.
        """
        most = _LOOKUP_TIMEOUT_SECONDS if seconds is None else min(seconds, _LOOKUP_TIMEOUT_SECONDS)
        return self._looked_up(head, base, most, closed=True)

    def _looked_up(
        self, head: str, base: str, seconds: float, *, closed: bool
    ) -> PullRequest | None:
        # A loop of its own: closing it doesn't wait for a name lookup still running.
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(
                asyncio.wait_for(self._lookup(head, base, closed=closed), seconds)
            )
        except TimeoutError as exc:
            raise ForgeError(f"{self.provider} PR lookup timed out") from exc
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise ForgeError(f"{self.provider} PR lookup answered an unexpected shape") from exc
        finally:
            loop.close()

    async def _lookup(self, head: str, base: str, *, closed: bool) -> PullRequest | None:
        async with AsyncHttpClient(
            timeout=_LOOKUP_TIMEOUT_SECONDS,
            connect_timeout=_LOOKUP_TIMEOUT_SECONDS,
            retries=0,
            **self._tls.http_kwargs(self._base),
        ) as client:
            return await self._find(client, head, base, closed=closed)

    async def _find(
        self, client: AsyncHttpClient, head: str, base: str, *, closed: bool
    ) -> PullRequest | None:
        """Each provider maps this to its own lookup by source and target branch.

        With *closed* the newest is answered whatever its state.
        """
        raise NotImplementedError

    def _post(self, url: str, *, json: dict, headers: dict[str, str]) -> Any:
        client = self._client or HttpClient(timeout=15.0, **self._tls.http_kwargs(self._base))
        return self._send(client, lambda: client.post(url, json=json, headers=headers))

    def _opened(self, data: Any, branch: str, number: str, *links: str) -> PullRequest:
        """The PR the reply *data* says was opened from *branch*.

        Raises:
            ForgeError: The reply isn't a PR.
        """
        try:
            link = next(filter(None, map(data.get, links)), None)
            return PullRequest(number=int(data[number]), url=self._link(link), branch=branch)
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise ForgeError(f"{self.provider} PR answered an unexpected shape") from exc

    async def _get(
        self,
        client: AsyncHttpClient,
        url: str,
        *,
        headers: dict[str, str],
        params: dict | None = None,
    ) -> Any:
        try:
            resp = await client.get(url, params=params, headers=headers)
        except httpx2.HTTPError as exc:
            raise self._failed(exc) from exc
        return self._parsed(resp)

    def _send(self, client: HttpClient, call: Callable[[], httpx2.Response]) -> Any:
        try:
            resp = call()
        except httpx2.HTTPError as exc:
            raise self._failed(exc) from exc
        finally:
            if self._client is None:
                client.close()
        return self._parsed(resp)

    def _parsed(self, resp: httpx2.Response) -> Any:
        try:
            return resp.json()
        except ValueError as exc:  # non-JSON body
            raise ForgeError(f"{self.provider} PR returned non-JSON body") from exc

    def _failed(self, exc: httpx2.HTTPError) -> ForgeError:
        """*exc* as a ForgeError whose text holds no credential."""
        if not isinstance(exc, httpx2.HTTPStatusError):
            # A transport error's text can quote the URL whole.
            return ForgeError(f"{self.provider} PR request error: {type(exc).__name__}")
        status = exc.response.status_code
        # The body says why, and Forgejo's 401 quotes the credential it was sent.
        text = exc.response.text
        sent = exc.request.headers.get("authorization", "").partition(" ")[2]
        for secret in filter(None, (self._token, sent)):
            text = text.replace(secret, "[redacted]")
        return ForgeError(
            f"{self.provider} PR failed: {status} {redact_credentials(text)}", status=status
        )

    def _link(self, url: object) -> str:
        """*url* where it is a plain web link holding no credential, else empty."""
        if not isinstance(url, str) or (self._token and self._token in url):
            return ""
        try:
            parts = urlsplit(url)
        except ValueError:
            return ""
        plain = parts.scheme in ("http", "https") and "@" not in parts.netloc
        return url if plain and not (parts.query or parts.fragment) else ""


class ForgejoForge(_RestForge):
    """Forgejo / Gitea: ``POST /api/v1/repos/{owner}/{repo}/pulls``."""

    provider = "forgejo"

    def _auth(self) -> dict[str, str]:
        if self._token and self._username:
            # Basic takes the push password or an access token. The token scheme takes only a token.
            basic = base64.b64encode(f"{self._username}:{self._token}".encode()).decode()
            return {"Authorization": f"Basic {basic}"}
        return {"Authorization": f"token {self._token}"} if self._token else {}

    @override
    async def _find(
        self, client: AsyncHttpClient, head: str, base: str, *, closed: bool
    ) -> PullRequest | None:
        url = f"{self._base}/api/v1/repos/{self._owner}/{self._repo}/pulls"
        shut = None
        if closed:
            # Of this repo's own branches, no fork's, but one PR alone whatever its state.
            pair = f"{url}/{quote(base, safe='')}/{quote(head, safe='')}"
            try:
                known = await self._get(client, pair, headers=self._auth())
            except ForgeError as exc:
                if exc.status == 404:
                    return None
                raise
            shut = PullRequest(
                number=int(known.get("number", 0)),
                url=self._link(known.get("html_url")),
                branch=head,
                closed=known["state"] != "open",
            )
            if not shut.closed:
                return shut
        # The list takes no branch filter, so it is read a page at a time.
        for page in itertools.count(1):
            params = {"state": "open", "sort": "recentupdate", "limit": 50, "page": page}
            found = await self._get(client, url, headers=self._auth(), params=params)
            if not found:
                break
            for pr in found:
                source, target = pr["head"], pr["base"]
                # A fork may name its branch the same.
                named = (source["ref"], target["ref"], source["repo_id"])
                number = int(pr.get("number", 0))
                newest = shut is None or number > shut.number
                if newest and named == (head, base, target["repo_id"]):
                    return PullRequest(
                        number=number,
                        url=self._link(pr.get("html_url")),
                        branch=head,
                    )
        return shut

    @override
    def open_pull_request(self, *, head: str, base: str, title: str, body: str) -> PullRequest:
        url = f"{self._base}/api/v1/repos/{self._owner}/{self._repo}/pulls"
        headers = {"Content-Type": "application/json"} | self._auth()
        data = self._post(
            url, json={"head": head, "base": base, "title": title, "body": body}, headers=headers
        )
        return self._opened(data, head, "number", "html_url", "url")


class GitHubForge(_RestForge):
    """GitHub: ``POST /repos/{owner}/{repo}/pulls``."""

    provider = "github"

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/vnd.github+json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    @override
    async def _find(
        self, client: AsyncHttpClient, head: str, base: str, *, closed: bool
    ) -> PullRequest | None:
        found = await self._get(
            client,
            f"{self._base}/repos/{self._owner}/{self._repo}/pulls",
            headers=self._headers(),
            params={
                "state": "all" if closed else "open",
                "head": f"{self._owner}:{head}",
                "base": base,
            },
        )
        if not found:
            return None
        first = max(found, key=lambda pr: pr.get("number", 0))
        return PullRequest(
            number=int(first.get("number", 0)),
            url=self._link(first.get("html_url")),
            branch=head,
            closed=first["state"] != "open",
        )

    @override
    def open_pull_request(self, *, head: str, base: str, title: str, body: str) -> PullRequest:
        url = f"{self._base}/repos/{self._owner}/{self._repo}/pulls"
        data = self._post(
            url,
            json={"head": head, "base": base, "title": title, "body": body},
            headers=self._headers(),
        )
        return self._opened(data, head, "number", "html_url")


def _not_forked(merge_requests: list[dict]) -> list[dict]:
    """Those opened from this project's own branch, which a fork may name the same."""
    return [mr for mr in merge_requests if mr["source_project_id"] == mr["target_project_id"]]


# GitLab locks a merge request while it merges, which isn't closed yet.
_SHUT_MR = ("closed", "merged")


class GitLabForge(_RestForge):
    """GitLab: ``POST /api/v4/projects/{id}/merge_requests`` (a merge request)."""

    provider = "gitlab"

    def _merge_requests(self) -> str:
        project = quote(f"{self._owner}/{self._repo}", safe="")
        return f"{self._base}/api/v4/projects/{project}/merge_requests"

    def _auth(self) -> dict[str, str]:
        return {"PRIVATE-TOKEN": self._token} if self._token else {}

    @override
    async def _find(
        self, client: AsyncHttpClient, head: str, base: str, *, closed: bool
    ) -> PullRequest | None:
        url, headers = self._merge_requests(), self._auth()
        state = "all" if closed else "opened"
        asked = {"state": state, "source_branch": head, "target_branch": base}
        found = await self._get(client, url, headers=headers, params=asked)
        own = _not_forked(found)
        if found and not own:
            # Forks filled the page, so ask for this project's alone by the id they name.
            asked["source_project_id"] = found[0]["target_project_id"]
            own = _not_forked(await self._get(client, url, headers=headers, params=asked))
        if not own:
            return None
        first = max(own, key=lambda mr: mr.get("iid", 0))
        return PullRequest(
            number=int(first.get("iid", 0)),
            url=self._link(first.get("web_url")),
            branch=head,
            closed=first["state"] in _SHUT_MR,
        )

    @override
    def open_pull_request(self, *, head: str, base: str, title: str, body: str) -> PullRequest:
        data = self._post(
            self._merge_requests(),
            json={
                "source_branch": head,
                "target_branch": base,
                "title": title,
                "description": body,
            },
            headers=self._auth(),
        )
        return self._opened(data, head, "iid", "web_url")


_FORGES: dict[str, type[_RestForge]] = {
    "forgejo": ForgejoForge,
    "gitea": ForgejoForge,
    "github": GitHubForge,
    "gitlab": GitLabForge,
}


def build_forge(gs: GitopsSettings, tls: OutboundTls = OutboundTls()) -> ForgeProvider | None:
    """Construct the deploy-repo forge client from settings, or None.

    None (the engine then refuses production+team direct writes rather than
    silently committing to main) when: gitops is off, push is off, there is no
    remote URL, or the URL cannot be parsed. Provider is ``gs.forge_provider`` or
    inferred from the host. The API base is ``gs.forge_api_base`` or derived.
    GitHub's API takes ``public-rest`` unless ``tls`` carries an exception.
    """
    if not gs.enabled or not gs.push or not gs.repo_url:
        return None
    try:
        coords = _split_repo_url(gs.repo_url)
    except ValueError as exc:
        # The message quotes repo_url back, which an operator may have configured
        # with an embedded token.
        logger.warning(
            "gitops repo_url not usable for a review-PR forge", error=redact_credentials(str(exc))
        )
        return None

    provider = (gs.forge_provider or _infer_provider(coords.host)).lower()
    forge_cls = _FORGES.get(provider)
    if forge_cls is None:
        logger.warning("unknown gitops forge_provider; review PRs disabled", provider=provider)
        return None

    if gs.forge_api_base:
        api_base = gs.forge_api_base
    elif provider == "github":
        api_base = (
            "https://api.github.com"
            if coords.host.lower() == "github.com"
            else f"{coords.scheme}://{coords.authority}/api/v3"
        )
    else:
        api_base = f"{coords.scheme}://{coords.authority}"

    return forge_cls(
        api_base=api_base,
        owner=coords.owner,
        repo=coords.repo,
        token=gs.token,
        username=gs.username,
        tls=tls.for_url(api_base),
    )
