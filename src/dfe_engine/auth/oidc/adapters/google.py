#  Project:      DFE Engine
#  File:         src/dfe_engine/auth/oidc/adapters/google.py
#  Purpose:      Google Workspace Admin SDK adapter for OIDC group resolution.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Google Workspace group adapter.

Google puts no groups in its tokens, so a login's groups come from a directory
lookup. By default that lookup runs as the user: the login asks for the
``cloud-identity.groups.readonly`` scope and the adapter reads the user's own
groups from the Cloud Identity Groups API with their access token. That needs
nothing from the customer's Workspace admin.

A service account is optional. When ``service_account_json`` is configured, the
service account reads the Admin SDK Directory API as itself, never as an
impersonated user, which needs the org's admin to have assigned it a groups
admin role. It runs the group sync and the connection test, and answers a login
the user's token could not.

Both paths name a group by its directory id: the Directory API ``id``, and the
Cloud Identity resource name with its ``groups/`` prefix removed. Group files
link on that id, never on the group email, which an admin can rename.
"""

import functools
import json
from typing import TYPE_CHECKING, Any

import httpx2
from scalo.concurrency import run_blocking
from scalo.logger import logger

from dfe_engine.auth.oidc.adapters.base import (
    DirectoryCredentialError,
    DirectoryCredentialUnreadableError,
    DirectoryNotConfiguredError,
    DirectoryPageLimitError,
    LookupFailure,
    NoDirectoryListingError,
    OIDCGroupAdapter,
    first_answer,
    lookup_failure,
    missing_credential,
)
from dfe_engine.auth.oidc.credential_env import (
    ResolvedCredential,
    resolve_credential,
    unreadable_credential_message,
)
from dfe_engine.auth.oidc.models import GroupInfo, OIDCProvider
from dfe_engine.http_errors import describe_http_error, http_failure_message
from dfe_engine.outbound_tls import PUBLIC_SAAS

if TYPE_CHECKING:
    from dfe_engine.secrets import DfeSecrets

# Google Admin SDK scope for read-only group directory access.
_DIRECTORY_SCOPE = "https://www.googleapis.com/auth/admin.directory.group.readonly"

_GROUP_RESOURCE_PREFIX = "groups/"

# Every Google group carries this label: a transitive search must filter on it and a direct search may not, so direct results are filtered here.
_GOOGLE_GROUP_LABEL = "cloudidentity.googleapis.com/groups.discussion_forum"


def _cel_string(value: str) -> str:
    """*value* as a single-quoted CEL string literal. An email may legally hold a quote."""
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def _is_google_group(item: object) -> bool:
    """Whether one membership search result carries the label every Google group has."""
    labels = item.get("labels") if isinstance(item, dict) else None
    return isinstance(labels, dict) and _GOOGLE_GROUP_LABEL in labels


def _group_from_relation(item: object) -> GroupInfo | None:
    """The group one Cloud Identity search result names, or None when it carries no ``groups/<id>`` name."""
    if not isinstance(item, dict):
        return None
    resource = str(item.get("group") or "")
    group_id = resource.removeprefix(_GROUP_RESOURCE_PREFIX)
    if group_id == resource or not group_id or "/" in group_id:
        return None
    group_key = item.get("groupKey")
    email = str(group_key.get("id") or "") if isinstance(group_key, dict) else ""
    return GroupInfo(
        description=str(item.get("description") or ""),
        email=email,
        id=group_id,
        name=str(item.get("displayName") or email or group_id),
    )


class GoogleAdapter(OIDCGroupAdapter):
    """Google Workspace groups: Cloud Identity as the user, else the Directory API as a service account.

    Every method but ``list_all_groups`` fails closed: missing credentials or a
    refused call yield a ``LookupFailure``, never an exception. ``list_all_groups`` is not on
    the login path and raises when no service account is configured, when the one
    configured does not build a client and when the Directory API refuses it.
    """

    CLOUD_IDENTITY_BASE = "https://cloudidentity.googleapis.com/v1"

    def __init__(
        self,
        provider: OIDCProvider,
        *,
        access_token: str = "",
        secrets: DfeSecrets | None = None,
    ) -> None:
        """Keep the login's access token, which Cloud Identity reads the user's own groups with."""
        super().__init__(provider, secrets=secrets)
        self._access_token = access_token

    # ------------------------------------------------------------------
    # Public async interface
    # ------------------------------------------------------------------

    async def resolve_user_groups(self, directory_id: str) -> list[GroupInfo] | LookupFailure:
        """Return the groups the user with email *directory_id* belongs to.

        Asks Cloud Identity with the user's own access token first. Only when
        that cannot answer - no token, or the call was refused or failed - does
        a configured service account ask the Directory API. A user token that
        answers with no groups is the answer: it does not fall through.

        Returns:
            The user's groups keyed by directory id, else why no path answered
            (:func:`first_answer`). A user who declines the Cloud Identity scope, with
            no service account to ask instead, is a refusal and never an outage.
        """
        if not directory_id:
            return []
        by_user: list[GroupInfo] | LookupFailure = LookupFailure.REFUSED
        if self._access_token:
            by_user = await self._groups_with_user_token(email=directory_id)
            if not isinstance(by_user, LookupFailure):
                return by_user
        by_service = await self._groups_with_service_account(user_key=directory_id)
        return first_answer(by_user, by_service)

    async def list_all_groups(self) -> list[GroupInfo]:
        """List every group in ``groups.domain`` through the service account.

        A user token reaches only that user's own groups, so without a service
        account there is nothing to enumerate: link group files by directory id
        instead.

        Returns:
            List of GroupInfo.

        Raises:
            NoDirectoryListingError: No service account is configured, which is the
                default: each login reads its own groups with the user's token.
            DirectoryNotConfiguredError: A service account is configured but
                resolves to nothing.
            DirectoryCredentialUnreadableError: The service account's secret store
                did not answer or refused.
            DirectoryCredentialError: A service account is configured but does not
                build a client. ``_get_service`` logs why.
            DirectoryPageLimitError: Google still handed out a page token at the
                page limit.
            Exception: Whatever the Directory API client raised. A failed listing
                is never returned as an empty one: group sync would record it as a
                directory with no groups.
        """
        service = await run_blocking(self._get_service)
        if service is None:
            if not self._names_a_service_account:
                raise NoDirectoryListingError
            service_account = self._service_account_json
            if service_account.unreadable:
                raise DirectoryCredentialUnreadableError(refused=service_account.refused)
            if not service_account.value:
                raise DirectoryNotConfiguredError
            raise DirectoryCredentialError

        raw = await run_blocking(self._fetch_all_groups_sync, service)
        return [GroupInfo(id=g["id"], name=g["name"], email=g.get("email", "")) for g in raw]

    async def test_connection(self) -> tuple[bool, str]:
        """Probe the Directory API as the service account, when one is configured.

        Returns:
            (True, message) when the probe succeeds or there is no service
            account to probe, else (False, error_message).
        """
        if not self._names_a_service_account:
            return True, (
                "No service account configured: each login reads that user's groups "
                "from Cloud Identity with the user's own token, so there is no "
                "directory credential to test"
            )
        # Runs first: it reads the service account from the store and keeps it for the checks below.
        service = await run_blocking(self._get_service)
        service_account = self._service_account_json
        if service_account.unreadable:
            return False, unreadable_credential_message(
                credential="Google service account JSON", refused=service_account.refused
            )
        if not service_account.value:
            return False, (
                "A service account is configured but resolves to nothing: send it as "
                "'groups.service_account_json' to the provider API, or set the env var "
                "named in groups.service_account_json_env"
            )
        if service is None:
            return False, "Failed to build service from the configured service account JSON"

        try:
            await run_blocking(self._probe_sync, service)
            return True, "OK"
        except Exception as exc:
            logger.warning(
                "Google Admin SDK test_connection failed",
                operation="test_connection",
                provider=self._provider.issuer,
                **describe_http_error(exc),
            )
            return False, http_failure_message(exc, service="Google Admin SDK")

    # ------------------------------------------------------------------
    # Cloud Identity, as the user
    # ------------------------------------------------------------------

    async def _groups_with_user_token(self, *, email: str) -> list[GroupInfo] | LookupFailure:
        """The user's groups from Cloud Identity, else why Cloud Identity gave none.

        Transitive search also names the groups the user holds through nesting,
        but only Enterprise and Cloud Identity Premium editions serve it, so its
        403 falls back to direct groups. Direct search answers a label filter with
        400, though Google's reference requires one, so it asks by member alone and
        keeps the results that carry the group label.
        """
        from scalo.http import AsyncHttpClient

        member = f"member_key_id == {_cel_string(email)}"
        query = f"{member} && '{_GOOGLE_GROUP_LABEL}' in labels"
        headers = {"Authorization": f"Bearer {self._access_token}"}
        async with AsyncHttpClient(**PUBLIC_SAAS.http_kwargs(self.CLOUD_IDENTITY_BASE)) as client:
            try:
                return await self._search(
                    client, headers=headers, method="searchTransitiveGroups", query=query
                )
            except httpx2.HTTPStatusError as exc:
                if exc.response.status_code != 403:
                    return self._lookup_failed(exc=exc, method="searchTransitiveGroups")
                logger.info(
                    "Google Cloud Identity: transitive group search refused, reading direct groups",
                    operation="searchTransitiveGroups",
                    provider=self._provider.issuer,
                    **describe_http_error(exc),
                )
            except (httpx2.HTTPError, ValueError) as exc:
                return self._lookup_failed(exc=exc, method="searchTransitiveGroups")

            try:
                return await self._search(
                    client,
                    headers=headers,
                    method="searchDirectGroups",
                    query=member,
                    groups_only=True,
                )
            except (httpx2.HTTPError, ValueError) as exc:
                return self._lookup_failed(exc=exc, method="searchDirectGroups")

    async def _search(
        self,
        client: Any,
        *,
        headers: dict[str, str],
        method: str,
        query: str,
        groups_only: bool = False,
    ) -> list[GroupInfo] | LookupFailure:
        """Every page of one Cloud Identity membership search, as groups keyed by directory id.

        A refusal when a page is not a JSON object, or the search is still paging at
        :attr:`MAX_LOGIN_PAGES`: the pages read so far are not the user's groups. ``groups_only``
        keeps only the results that carry the Google group label, for a query that could not
        filter on it.
        """
        url = f"{self.CLOUD_IDENTITY_BASE}/groups/-/memberships:{method}"
        params = {"query": query}
        groups: list[GroupInfo] = []
        for _page in range(self.MAX_LOGIN_PAGES):
            response = await client.get(url, headers=headers, params=params)
            body = response.json()
            if not isinstance(body, dict):
                logger.warning(
                    "Google Cloud Identity: a group search page was not a JSON object",
                    method=method,
                    provider=self._provider.issuer,
                    type=type(body).__name__,
                )
                return LookupFailure.REFUSED
            relations = body.get("memberships") or []
            if groups_only:
                relations = [item for item in relations if _is_google_group(item)]
            groups.extend(group for item in relations if (group := _group_from_relation(item)))
            page_token = body.get("nextPageToken")
            if not page_token:
                return groups
            params = {"pageToken": str(page_token), "query": query}
        logger.warning(
            "Google Cloud Identity: group search stopped at the page limit",
            method=method,
            pages=self.MAX_LOGIN_PAGES,
            provider=self._provider.issuer,
        )
        return LookupFailure.REFUSED

    def _lookup_failed(self, *, exc: httpx2.HTTPError | ValueError, method: str) -> LookupFailure:
        """Log a Cloud Identity call that gave no groups as the outage or refusal it was, and return which."""
        failure = lookup_failure(exc)
        status = exc.response.status_code if isinstance(exc, httpx2.HTTPStatusError) else None
        if status == 403:
            message = (
                "Google Cloud Identity refused the user-token group lookup (403): the "
                "Cloud Identity API is disabled in the OAuth client's project, the login "
                "did not grant cloud-identity.groups.readonly, or the organisation "
                "blocks it -- the code says which"
            )
        elif failure is LookupFailure.OUTAGE:
            message = "Google Cloud Identity could not answer the user-token group lookup"
        elif status is not None:
            message = "Google Cloud Identity refused the user-token group lookup"
        else:
            message = "Google Cloud Identity gave the user-token group lookup no usable answer"
        logger.warning(
            message,
            failure=failure,
            operation=method,
            provider=self._provider.issuer,
            **describe_http_error(exc),
        )
        return failure

    # ------------------------------------------------------------------
    # Directory API, as the service account
    # ------------------------------------------------------------------

    async def _groups_with_service_account(
        self, *, user_key: str
    ) -> list[GroupInfo] | LookupFailure:
        """The user's groups from the Directory API, else why none.

        No service account is a refusal, unless one is configured and the secret store
        holding it did not answer.
        """
        # The login deadline cancels this lookup, so the thread is left behind.
        service = await run_blocking(self._get_service, abandon_on_cancel=True)
        if service is None:
            if not self._names_a_service_account:
                return LookupFailure.REFUSED
            account = self._service_account_json
            return missing_credential(unreadable=account.unreadable, refused=account.refused)

        try:
            raw = await run_blocking(
                functools.partial(self._fetch_user_groups_sync, service, user_key),
                abandon_on_cancel=True,
            )
        except Exception as exc:
            failure = lookup_failure(exc)
            logger.warning(
                "Google Admin SDK resolve_user_groups failed",
                failure=failure,
                operation="resolve_user_groups",
                provider=self._provider.issuer,
                **describe_http_error(exc),
            )
            return failure

        return [GroupInfo(id=g["id"], name=g["name"], email=g.get("email", "")) for g in raw]

    @property
    def _names_a_service_account(self) -> bool:
        """Whether the provider points at a service account, readable or not."""
        groups = self._provider.groups
        return bool(groups.service_account_json_path or groups.service_account_json_env)

    @functools.cached_property
    def _service_account_json(self) -> ResolvedCredential:
        """The service account JSON: the secret store first, then the env var.

        Resolved once per adapter, which serves one sync, one connection test or one
        login, so an unreachable store is asked and logged once. The first access reads
        the store, which blocks, so every caller reaches it through ``_get_service``
        under ``run_blocking`` before reading it on the loop.
        """
        return resolve_credential(
            secret_path=self._provider.groups.service_account_json_path,
            env_name=self._provider.groups.service_account_json_env,
            secrets=self._secrets,
        )

    def _get_service(self) -> Any | None:
        """Build a Directory API client that acts as the service account itself.

        Blocking: it reads the service account from the secret store and builds the
        client, so async callers run it with ``run_blocking``.

        Returns:
            A googleapiclient Resource object, or None if no service account is
            configured or its JSON does not build credentials.
        """
        raw_json = self._service_account_json.value
        if not raw_json:
            return None

        try:
            sa_info = json.loads(raw_json)
        except (json.JSONDecodeError, ValueError) as exc:
            logger.warning(
                "Could not parse service account JSON",
                provider=self._provider.issuer,
                **describe_http_error(exc),
            )
            return None

        if not isinstance(sa_info, dict):
            logger.warning(
                "Service account JSON must be an object, got unexpected type",
                provider=self._provider.issuer,
                type=type(sa_info).__name__,
            )
            return None

        try:
            # Lazy import -- google packages may not be installed in all deployments
            from google.oauth2 import service_account  # type: ignore[import-untyped]
            from googleapiclient.discovery import build  # type: ignore[import-untyped]

            creds = service_account.Credentials.from_service_account_info(
                sa_info,
                scopes=[_DIRECTORY_SCOPE],
            )
            return build("admin", "directory_v1", credentials=creds, cache_discovery=False)

        except Exception as exc:
            logger.warning(
                "Failed to build Google Admin SDK service",
                provider=self._provider.issuer,
                **describe_http_error(exc),
            )
            return None

    # ------------------------------------------------------------------
    # Synchronous helpers (called via run_blocking)
    # ------------------------------------------------------------------

    def _fetch_all_groups_sync(self, service: Any) -> list[dict[str, Any]]:
        """Fetch all groups for the configured domain, handling pagination.

        Args:
            service: Google Admin SDK service resource.

        Returns:
            List of raw group dicts from the API response.

        Raises:
            DirectoryPageLimitError: Google still handed out a page token at the
                page limit.
        """
        groups: list[dict[str, Any]] = []
        domain = self._provider.groups.domain
        page_token: str | None = None

        for _page in range(self.MAX_LISTING_PAGES):
            kwargs: dict[str, Any] = {"maxResults": 200}
            if domain:
                kwargs["domain"] = domain
            if page_token:
                kwargs["pageToken"] = page_token

            response = service.groups().list(**kwargs).execute()
            groups.extend(response.get("groups", []))

            page_token = response.get("nextPageToken")
            if not page_token:
                return groups
        raise DirectoryPageLimitError(self.MAX_LISTING_PAGES)

    def _fetch_user_groups_sync(self, service: Any, user_key: str) -> list[dict[str, Any]]:
        """Fetch the groups a single user belongs to, handling pagination.

        Uses ``groups().list(userKey=...)``. ``userKey`` and ``domain`` are
        mutually exclusive in the Directory API, so domain is deliberately NOT
        passed here.

        Args:
            service: Google Admin SDK service resource.
            user_key: The user's primary email or immutable id.

        Returns:
            List of raw group dicts the user is a member of.

        Raises:
            DirectoryPageLimitError: Google still handed out a page token at
                :attr:`MAX_LOGIN_PAGES`, which the caller treats as any other
                failed lookup.
        """
        groups: list[dict[str, Any]] = []
        page_token: str | None = None

        for _page in range(self.MAX_LOGIN_PAGES):
            kwargs: dict[str, Any] = {"userKey": user_key, "maxResults": 200}
            if page_token:
                kwargs["pageToken"] = page_token

            response = service.groups().list(**kwargs).execute()
            groups.extend(response.get("groups", []))

            page_token = response.get("nextPageToken")
            if not page_token:
                return groups
        raise DirectoryPageLimitError(self.MAX_LOGIN_PAGES)

    def _probe_sync(self, service: Any) -> None:
        """Perform a minimal API call to verify connectivity.

        Args:
            service: Google Admin SDK service resource.

        Raises:
            Exception: Any error from the Admin SDK (auth failure, network, etc.)
        """
        domain = self._provider.groups.domain
        kwargs: dict[str, Any] = {"maxResults": 1}
        if domain:
            kwargs["domain"] = domain
        service.groups().list(**kwargs).execute()
