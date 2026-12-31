"""DFE Engine API v1 router assembly."""

from fastapi import APIRouter, Depends, Request

from dfe_engine.api.middleware.access_log import route_template
from dfe_engine.api.v1.account_groups import router as account_groups_router
from dfe_engine.api.v1.accounts import router as accounts_router
from dfe_engine.api.v1.admin_links import router as admin_links_router
from dfe_engine.api.v1.alerts import router as alerts_router
from dfe_engine.api.v1.api_keys import router as api_keys_router
from dfe_engine.api.v1.app_contracts import router as app_contracts_router
from dfe_engine.api.v1.apps import router as apps_router
from dfe_engine.api.v1.auth import router as auth_router
from dfe_engine.api.v1.authoring import router as authoring_router
from dfe_engine.api.v1.backing_services import router as backing_services_router
from dfe_engine.api.v1.cel import router as cel_router
from dfe_engine.api.v1.config import router as config_router
from dfe_engine.api.v1.derived_schemas import router as derived_schemas_router
from dfe_engine.api.v1.feeds import router as feeds_router
from dfe_engine.api.v1.fieldmaps import router as fieldmaps_router
from dfe_engine.api.v1.gitops import router as gitops_router
from dfe_engine.api.v1.governance import router as governance_router
from dfe_engine.api.v1.helm import router as helm_router
from dfe_engine.api.v1.hunts import router as hunts_router
from dfe_engine.api.v1.hyperdx import router as hyperdx_router
from dfe_engine.api.v1.ingest import router as ingest_router
from dfe_engine.api.v1.ingest_credentials import router as ingest_credentials_router
from dfe_engine.api.v1.kafka_topics import router as kafka_topics_router
from dfe_engine.api.v1.library import router as library_router
from dfe_engine.api.v1.lifecycle import router as lifecycle_router
from dfe_engine.api.v1.oidc_login import router as oidc_login_router
from dfe_engine.api.v1.oidc_providers import router as oidc_providers_router
from dfe_engine.api.v1.operations import router as operations_router
from dfe_engine.api.v1.orgs import router as orgs_router
from dfe_engine.api.v1.packs import router as packs_router
from dfe_engine.api.v1.pipeline import router as pipeline_router
from dfe_engine.api.v1.queries import router as queries_router
from dfe_engine.api.v1.recovery import router as recovery_router
from dfe_engine.api.v1.repository import router as repository_router
from dfe_engine.api.v1.roles import router as roles_router
from dfe_engine.api.v1.rule_groups import decisions_router as rule_decisions_router
from dfe_engine.api.v1.rule_groups import router as rule_groups_router
from dfe_engine.api.v1.rule_tunings import router as rule_tunings_router
from dfe_engine.api.v1.rules import router as rules_router
from dfe_engine.api.v1.rulesV2 import router as rules_v2_router
from dfe_engine.api.v1.sampler import router as sampler_router
from dfe_engine.api.v1.schemas import router as schemas_router
from dfe_engine.api.v1.scim import router as scim_router
from dfe_engine.api.v1.services import router as services_router
from dfe_engine.api.v1.sources import router as sources_router
from dfe_engine.api.v1.synthetic_data import router as synthetic_data_router
from dfe_engine.api.v1.system import router as system_router
from dfe_engine.api.v1.usage import router as usage_router
from dfe_engine.clickhouse.attribution import tags_context
from dfe_engine.gitops.repo import read_scope


async def _deploy_repo_scope():
    """One view of the deploy repo per request.

    Each engine replica reads its own clone, so the first read of the request takes
    the remote's head and every read after it answers from that same view. The next
    request checks again. Without the scope a listing would ask the deploy repo once
    per source.
    """
    with read_scope():
        yield


async def _attribution_scope(request: Request):
    """Scope CH query attribution to the request (feature = the route template).

    Every ClickHouse query the request issues is stamped with this feature in its
    ``log_comment`` (via the ClickHouseClientWrapper hook + ``current_tags``), so
    ``system.query_log`` and the query_log_archive cost leaderboard attribute cost
    per endpoint. It is the template, never the path, so no login or other value in
    the path is stored with the query.
    Auth-agnostic (no user dependency) so it runs on public routes
    too. User/tenant enrichment is a follow-up needing the per-route auth context.
    """
    with tags_context(feature=route_template(request.scope)):
        yield


# Auth sub-routers mounted under /auth prefix
_auth_sub = APIRouter(prefix="/auth")
_auth_sub.include_router(accounts_router)
_auth_sub.include_router(account_groups_router)
_auth_sub.include_router(api_keys_router)
_auth_sub.include_router(roles_router)
_auth_sub.include_router(oidc_providers_router)
# What a break-glass session may do: make one local admin
_auth_sub.include_router(recovery_router)


def build_v1_router() -> APIRouter:
    """Assemble the /v1 API one app serves.

    Returns:
        The /v1 router to include under the app's /api prefix.
    """
    v1_router = APIRouter(
        prefix="/v1", dependencies=[Depends(_attribution_scope), Depends(_deploy_repo_scope)]
    )
    v1_router.include_router(auth_router)
    # OIDC RP login/callback - self-prefixed /auth/oidc, unauthenticated (it IS login)
    v1_router.include_router(oidc_login_router)
    v1_router.include_router(_auth_sub)

    v1_router.include_router(orgs_router)
    # The bearer tokens an org owns, each bound to the orgs its records may land in
    v1_router.include_router(ingest_credentials_router)
    v1_router.include_router(sources_router)
    # The order the sources' receiver rules run in, and the compatibility profiles they bind
    v1_router.include_router(ingest_router)
    # The Kafka topics those sources imply: ensure, converge, status, remove
    v1_router.include_router(kafka_topics_router)
    v1_router.include_router(services_router)
    v1_router.include_router(admin_links_router)
    v1_router.include_router(fieldmaps_router)
    v1_router.include_router(rules_router)
    v1_router.include_router(rules_v2_router)
    v1_router.include_router(alerts_router)
    v1_router.include_router(system_router)
    v1_router.include_router(hunts_router)
    v1_router.include_router(queries_router)
    v1_router.include_router(sampler_router)
    v1_router.include_router(synthetic_data_router)
    v1_router.include_router(pipeline_router)
    v1_router.include_router(operations_router)
    # The licence numbers: cores, node cores, bytes and events per second
    v1_router.include_router(usage_router)
    # Ahead of schemas_router: /definitions/derived/... would otherwise be swallowed
    # by its /definitions/{schema_path:path} routes.
    v1_router.include_router(derived_schemas_router)
    v1_router.include_router(schemas_router)
    # SCIM 2.0 provisioning face (/scim/v2) over the account/group stores
    v1_router.include_router(scim_router)
    v1_router.include_router(cel_router)
    # Governed Ops (Tier-1 helm-var CRUD + Tier-2 actions/admin) - 503 until gitops on
    v1_router.include_router(helm_router)
    # The backing-services half of the same overlay layer -- declared config out,
    # governed writes in, storage model and modes locked by policy
    v1_router.include_router(backing_services_router)
    v1_router.include_router(apps_router)
    # What each app image says its own config is, emitted by the pinned binary itself
    v1_router.include_router(app_contracts_router)
    # The versioned artefact library an app instance links its consumed files to
    v1_router.include_router(library_router)
    v1_router.include_router(governance_router)
    v1_router.include_router(gitops_router)
    # Versioned folders of content, each installed into the deploy repo as one commit
    v1_router.include_router(packs_router)
    # Rule feeds, and which of their rules run for which orgs
    v1_router.include_router(feeds_router)
    v1_router.include_router(rule_groups_router)
    v1_router.include_router(rule_tunings_router)
    v1_router.include_router(rule_decisions_router)
    v1_router.include_router(lifecycle_router)
    v1_router.include_router(authoring_router)
    # Runtime client-config bootstrap for the UI (public, no secrets)
    v1_router.include_router(config_router)
    # Per-org ClickHouse connection material the HyperDX fork seeds a team with
    v1_router.include_router(hyperdx_router)
    v1_router.include_router(repository_router)
    return v1_router


__all__ = ["build_v1_router"]
