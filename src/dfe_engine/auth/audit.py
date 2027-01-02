#  Project:      dfe-engine
#  File:         src/dfe_engine/auth/audit.py
#  Purpose:      SOC2 audit event emitters for authentication and authorisation decisions.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""SOC2 audit logging via structured log events.

Each function emits a single structured log event. Events flow through the
OTel pipeline automatically: scalo.logger -> structured JSON ->
OTel Collector -> ClickHouse -> HyperDX.

No custom ClickHouse tables are needed -- the log events are the audit trail.

Event naming convention: ``auth.<domain>.<outcome>``
- Success events: ``logger.info``
- Denied/failure events: ``logger.warning``

scalo masks a field whose name holds a credential word, such as ``auth`` or ``token``,
so each field here is named to reach the log in clear.
"""

from scalo.logger import logger as _engine_logger

from dfe_engine.http_errors import describe_http_error

# scalo keeps a line bound with ``audit`` where its full log queue drops the others.
logger = _engine_logger.bind(audit=True)


def audit_login_success(
    user_id: str,
    auth_path: str,
    client_ip: str | None,
    roles: list[str],
) -> None:
    """Emit an audit event for a successful authentication.

    Args:
        user_id: Authenticated identity (sub, ``apikey:<name>``, etc.).
        auth_path: Which auth path succeeded (``oidc``, ``api_key``, ``jwt``, ``disabled``),
            logged as ``login_method``.
        client_ip: Client IP address, or None if unavailable.
        roles: Roles resolved for this identity.
    """
    logger.info(
        "auth.login.success",
        user_id=user_id,
        login_method=auth_path,
        client_ip=client_ip,
        roles=roles,
    )


def audit_login_denied(
    user_id: str,
    auth_path: str,
    client_ip: str | None,
    reason: str,
    *,
    reference: str = "",
) -> None:
    """Emit an audit event for a failed or denied authentication attempt.

    Args:
        user_id: Best-effort identity (key prefix, ``anonymous``, etc.).
        auth_path: Which auth path was attempted (``oidc``, ``api_key``, ``jwt``, ``none``),
            logged as ``login_method``.
        client_ip: Client IP address, or None if unavailable.
        reason: Short machine-readable reason (e.g. ``invalid_key``, ``no_credentials``).
        reference: The reference the refusal answered with, when it named one.
    """
    fields = {"reference": reference} if reference else {}
    logger.warning(
        "auth.login.denied",
        user_id=user_id,
        login_method=auth_path,
        client_ip=client_ip,
        reason=reason,
        **fields,
    )


def audit_breakglass_login(
    client_ip: str | None,
    allowed: bool,
    reason: str = "",
) -> None:
    """Emit an audit event for every break-glass login attempt, allowed or not.

    The break-glass account bypasses the IdP, so its use is always noteworthy --
    emitted at warning even on success so it stands out in the log stream.

    Args:
        client_ip: Client IP address, or None if unavailable.
        allowed: Whether the account was permitted to attempt authentication.
        reason: Why it was refused, when it was.
    """
    logger.warning(
        "auth.breakglass.login",
        user_id="breakglass",
        login_method="jwt",
        client_ip=client_ip,
        allowed=allowed,
        reason=reason,
    )


def audit_recovery_admin(
    actor: str,
    username: str,
    action: str,
    client_ip: str | None,
) -> None:
    """Emit an audit event for the local admin a recovery session made or reset.

    The one change break-glass or a recovery token may make, so it is logged at
    warning to stand out, as the break-glass login is.

    Args:
        actor: The recovery session's subject.
        username: The local admin it created or reset.
        action: ``created`` or ``reset``.
        client_ip: Client IP address, or None if unavailable.
    """
    logger.warning(
        "auth.recovery.admin",
        user_id=actor,
        username=username,
        action=action,
        client_ip=client_ip,
    )


def audit_recovery_session_end(actor: str, username: str, end_published: bool) -> None:
    """Emit an audit event for the end of the recovery session that made *username*.

    Args:
        actor: The recovery session's subject.
        username: The local admin it made.
        end_published: Whether the deploy repo holds the session's end. False leaves a
            token session open for this one username. A break-glass session then ended
            on this replica's store alone, or is open for that username if it couldn't.
    """
    logger.warning(
        "auth.recovery.session_end",
        user_id=actor,
        username=username,
        end_published=end_published,
    )


def audit_recovery_token_login(
    token_id: str,
    client_ip: str | None,
    allowed: bool,
    remaining: int | None = None,
) -> None:
    """Emit an audit event for every recovery-token sign-in, opened or refused.

    Logged at warning like the break-glass login, because a token is the same
    recovery credential.

    Args:
        token_id: The id the token names, empty when it was not a token at all.
        client_ip: Client IP address, or None if unavailable.
        allowed: Whether a recovery session was opened.
        remaining: The other tokens not yet spent, when one was.
    """
    logger.warning(
        "auth.recovery_token.login",
        short_id=token_id,
        client_ip=client_ip,
        allowed=allowed,
        remaining=remaining,
    )


def audit_recovery_tokens_issued(actor: str, count: int) -> None:
    """Emit an audit event for a new recovery token set, which revokes the old one.

    Args:
        actor: The admin who issued it.
        count: How many tokens the set holds.
    """
    logger.warning("auth.recovery_token.issued", admin_id=actor, count=count)


def audit_permission_denied(
    user_id: str,
    action: str,
    roles: list[str],
    reason: str,
) -> None:
    """Emit an audit event when an authorisation check fails.

    Args:
        user_id: Authenticated identity attempting the action.
        action: The action that was denied (e.g. ``source:write``).
        roles: Roles held by the user at time of denial.
        reason: Human-readable reason from the authorisation engine.
    """
    logger.warning(
        "auth.permission.denied",
        user_id=user_id,
        action=action,
        roles=roles,
        reason=reason,
    )


def audit_direct_sql(
    user_id: str,
    *,
    group: str,
    org: str,
    clickhouse_user: str,
    query_id: str,
    duration_ms: int,
    row_count: int,
    outcome: str,
    clickhouse_code: int | None,
) -> None:
    """Emit an audit event for SQL a caller ran as its group's ClickHouse user.

    Args:
        user_id: Authenticated identity that sent the SQL.
        group: The group whose ClickHouse user ran it.
        org: The org that user reads, or ``""`` for the whole platform.
        clickhouse_user: The ClickHouse user that ran it.
        query_id: The id ClickHouse logs the statement and its text under.
        duration_ms: How long the caller waited.
        row_count: Rows returned.
        outcome: ``ok``, the code of the problem answered, or ``cancelled`` for a caller that left.
        clickhouse_code: ClickHouse's error code where it stopped the statement.
    """
    logger.info(
        "query.direct_sql",
        user_id=user_id,
        group=group,
        org=org,
        clickhouse_user=clickhouse_user,
        query_id=query_id,
        duration_ms=duration_ms,
        row_count=row_count,
        outcome=outcome,
        clickhouse_code=clickhouse_code,
    )


def audit_account_change(
    admin_id: str,
    target_user: str,
    change: str,
    details: dict | None = None,
) -> None:
    """Emit an audit event for a local account change.

    Args:
        admin_id: Identity of the caller making the change. The account's own
            identity when the owner changes it.
        target_user: Username of the affected account.
        change: What happened, e.g. ``"created"``, ``"updated"``, ``"deleted"``,
            ``"password_reset"``.
        details: Optional structured details. Never a password or a hash.
    """
    logger.info(
        f"auth.account.{change}",
        admin_id=admin_id,
        target_user=target_user,
        change=change,
        details=details,
    )


def audit_group_change(
    admin_id: str,
    group_name: str,
    change: str,
    details: dict | None = None,
) -> None:
    """Emit an audit event for a group change.

    Args:
        admin_id: Identity of the admin performing the change.
        group_name: Name of the affected group.
        change: What happened, e.g. ``"created"``, ``"updated"``, ``"deleted"``,
            ``"member_added"``.
        details: Optional structured details, e.g. the roles or member involved.
    """
    logger.info(
        f"auth.group.{change}",
        admin_id=admin_id,
        group_name=group_name,
        change=change,
        details=details,
    )


def audit_api_key_change(
    admin_id: str,
    key_name: str,
    short_token: str,
    change: str,
    details: dict | None = None,
) -> None:
    """Emit an audit event for an API key create, update or revoke.

    Args:
        admin_id: Identity of the admin performing the change.
        key_name: Human-readable name of the API key.
        short_token: The key's public lookup token, never the secret half of the key,
            logged as ``short_id``.
        change: One of ``"created"``, ``"updated"``, ``"revoked"``.
        details: Optional structured details. Never the full key or its hash.
    """
    logger.info(
        f"auth.api_key.{change}",
        admin_id=admin_id,
        key_name=key_name,
        short_id=short_token,
        change=change,
        details=details,
    )


def audit_role_change(
    admin_id: str,
    role_name: str,
    change: str,
    details: dict | None = None,
) -> None:
    """Emit an audit event for an RBAC role create/update/delete.

    Args:
        admin_id: Identity of the admin performing the change.
        role_name: Name of the affected role.
        change: One of ``"created"``, ``"updated"``, ``"deleted"``.
        details: Optional structured details, e.g. the permissions the role now grants.
    """
    logger.info(
        f"auth.role.{change}",
        admin_id=admin_id,
        role_name=role_name,
        change=change,
        details=details,
    )


def audit_org_change(
    admin_id: str,
    org_name: str,
    change: str,
    details: dict | None = None,
) -> None:
    """Emit an audit event for an org create/update/delete.

    Args:
        admin_id: Identity of the admin performing the change.
        org_name: Name of the affected org.
        change: One of ``"created"``, ``"updated"``, ``"deleted"``, ``"home"``.
        details: Optional additional structured details.
    """
    logger.info(
        f"org.{change}", admin_id=admin_id, org_name=org_name, change=change, details=details
    )


def audit_org_hyperdx_provisioned(org_name: str, team_id: str) -> None:
    """Emit an audit event when the deployment's HyperDX team answers for a new org.

    Args:
        org_name: Name of the org being created.
        team_id: ID of the deployment's HyperDX team.
    """
    logger.info("org.hyperdx.team_created", org_name=org_name, team_id=team_id)


def audit_org_hyperdx_failed(org_name: str, exc: BaseException | None = None) -> None:
    """Emit an audit event when HyperDX provisioning fails for an org.

    The event carries the failure's class, HTTP status and error code, never its
    text: the text names the request URL.

    Args:
        org_name: Name of the org that failed provisioning.
        exc: The failure the HyperDX call raised, or None when HyperDX answered
            with no team.
    """
    failure = describe_http_error(exc) if exc is not None else {"reason": "no_team"}
    logger.warning("org.hyperdx.provision_failed", org_name=org_name, **failure)


def audit_jit_account_created(
    user_id: str,
    source_provider: str,
    groups: list[str],
    org_ids: list[str],
) -> None:
    """Emit an audit event when a JIT account is created on first OIDC login.

    Args:
        user_id: Identity of the newly created account.
        source_provider: OIDC provider name that triggered creation.
        groups: Groups resolved from the OIDC provider at creation time.
        org_ids: Org IDs the account was assigned to.
    """
    logger.info(
        "auth.jit.account_created",
        user_id=user_id,
        source_provider=source_provider,
        groups=groups,
        org_ids=org_ids,
    )


def audit_jit_groups_updated(user_id: str, added: list[str], removed: list[str]) -> None:
    """Emit an audit event when a JIT account's groups are updated on re-login.

    Args:
        user_id: Identity of the account being updated.
        added: Groups added since last login.
        removed: Groups removed since last login.
    """
    logger.info(
        "auth.jit.groups_updated", user_id=user_id, added_groups=added, removed_groups=removed
    )


def audit_jit_login_refused(user_id: str, source_provider: str, reason: str) -> None:
    """Emit an audit event when an OIDC login is refused.

    Warning level: the IdP asserted a subject that resolves onto a local account,
    a recovery credential, or another provider's or another subject's account, or
    one that would hold no role, so an operator needs to see it whether it is a
    misconfiguration or an attempt.

    Args:
        user_id: The IdP-asserted subject that was refused.
        source_provider: OIDC provider name that asserted it.
        reason: ``protected_account``, ``local_account``, ``provider_mismatch``,
            ``subject_mismatch``, ``subject_unconfirmed``, ``second_subject``,
            ``api_key_subject``, ``account_disabled``, ``account_blocked``,
            ``account_emptied``, ``no_role_granted``, ``name_case_differs`` or ``link_stale``.
    """
    logger.warning(
        "auth.jit.login_refused",
        user_id=user_id,
        source_provider=source_provider,
        reason=reason,
    )


def audit_jit_team_assigned(user_id: str, team_name: str, reason: str) -> None:
    """Emit an audit event when a JIT account is assigned to a team.

    Args:
        user_id: Identity of the account being assigned.
        team_name: Name of the team assigned.
        reason: Reason for the assignment (e.g. group mapping rule name).
    """
    logger.info("auth.jit.team_assigned", user_id=user_id, team_name=team_name, reason=reason)


def audit_jit_hdx_invited(user_id: str, team_name: str) -> None:
    """Emit an audit event when a JIT user is invited to a HyperDX team.

    Args:
        user_id: Identity of the user being invited.
        team_name: Name of the HyperDX team.
    """
    logger.info("auth.jit.hdx_invited", user_id=user_id, team_name=team_name)


def audit_jit_failed(user_id: str, exc: BaseException) -> None:
    """Emit an audit event when JIT provisioning fails.

    The event carries the failure's class and, where it has one, its HTTP status and
    error code. The text of the exception is left out: it names the paths and URLs
    the failed call touched.

    Args:
        user_id: Identity for which provisioning failed.
        exc: The failure provisioning raised.
    """
    logger.warning("auth.jit.provision_failed", user_id=user_id, **describe_http_error(exc))


def audit_identity_link_skipped(*, reason: str, source_provider: str, user_id: str) -> None:
    """Emit a warning when a first IdP sign-in matched accounts by email but was not linked to any, so it got its own account."""
    logger.warning(
        "auth.identity.link_skipped",
        reason=reason,
        source_provider=source_provider,
        user_id=user_id,
    )


def audit_identity_linked(*, account: str, method: str, source_provider: str, user_id: str) -> None:
    """Emit an event when an IdP sign-in is linked to an account, ``method`` being ``verified_email`` or ``password``."""
    logger.info(
        "auth.identity.linked",
        account=account,
        method=method,
        source_provider=source_provider,
        user_id=user_id,
    )


def audit_identity_unlinked(*, account: str, admin_id: str, key: str) -> None:
    """Emit an event when an admin unlinks an IdP sign-in, leaving its record a standalone account."""
    logger.info("auth.identity.unlinked", account=account, admin_id=admin_id, key=key)


def audit_resource_change(
    admin_id: str,
    resource_type: str,
    resource_name: str,
    change: str,
    details: dict | None = None,
) -> None:
    """Emit an audit event for a generic resource create/update/delete.

    Args:
        admin_id: Identity of the admin performing the change.
        resource_type: Type of resource (e.g. ``"source"``, ``"fieldmap"``).
        resource_name: Name/identifier of the affected resource.
        change: One of ``"created"``, ``"updated"``, ``"deleted"``.
        details: Optional additional structured details.
    """
    logger.info(
        f"resource.{resource_type}.{change}",
        admin_id=admin_id,
        resource_type=resource_type,
        resource_name=resource_name,
        change=change,
        details=details,
    )
