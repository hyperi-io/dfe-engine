"""Source ClickHouse plan/deploy -- build artifacts, dry-run plans, and deploy execution."""

from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, NamedTuple, TypeVar

from dfe_schemas.clickhouse import Platform
from pydantic import BaseModel, Field, model_validator
from scalo.logger import logger

from dfe_engine.clickhouse.statements import ddl_settings
from dfe_engine.schema.applier import (
    LiveTtl,
    live_columns,
    live_tables,
    plan_source_table,
    read_table,
    settings_move_for,
    table_target,
    ttl_move,
)
from dfe_engine.schema.schema_builder_v2 import SchemaBuilderV2, SchemaBuildResult
from dfe_engine.source.models import Source, semver_tuple, validate_source_name
from dfe_engine.source.type_registry import TypeRegistry
from dfe_engine.yaml_utils import yaml_dump, yaml_load

if TYPE_CHECKING:
    from dfe_engine.fieldmap.registry import FieldMapRegistry

TDoc = TypeVar("TDoc", bound=BaseModel)


class SourceBuildVersionRecord(BaseModel):
    """Build output for one source version.

    The legacy separately-persisted ``sigma_view_ddl`` is folded into
    ``view_ddls["sigma"]`` on read (older on-disk source-builds carry it).
    """

    built_at: str
    validation_errors: list[str] = Field(default_factory=list)
    create_table_ddl: str = ""
    view_ddls: dict[str, str] = Field(default_factory=dict)
    column_count: int = 0

    @model_validator(mode="before")
    @classmethod
    def _fold_legacy_sigma_view(cls, data: Any) -> Any:
        if isinstance(data, dict):
            legacy = data.pop("sigma_view_ddl", None)
            if legacy:
                views = dict(data.get("view_ddls") or {})
                views.setdefault("sigma", legacy)
                data["view_ddls"] = views
        return data


class TtlChange(BaseModel):
    """The TTL move a deploy makes on a table that already exists."""

    move: str = Field(
        description=(
            "<live> -> <declared>: whole days as a number, 'none' for no TTL, or the "
            "live interval as ClickHouse prints it when it is not whole days"
        )
    )
    expires_rows: bool = Field(
        description=(
            "True when the move deletes rows the table keeps today: the new TTL is "
            "shorter, the table had none, or its live TTL is not whole days"
        )
    )
    statement: str = Field(description="The ALTER TABLE that makes the move")


class SettingsChange(BaseModel):
    """The table-settings move a deploy makes on a table that already exists."""

    assignments: list[str] = Field(
        description="'name = value' for each setting the move sets, 'reset name' for each it resets",
    )
    statements: list[str] = Field(
        description=(
            "The ALTER TABLE statements that make the move: a MODIFY SETTING, then a "
            "RESET SETTING, each present only when it has work"
        )
    )


class SourcePlanVersionRecord(BaseModel):
    """Dry-run deploy plan for one source version."""

    planned_at: str
    table_exists: bool = False
    validation_errors: list[str] = Field(default_factory=list)
    statements: list[str] = Field(default_factory=list)
    create_table_ddl: str = ""
    view_ddls: dict[str, str] = Field(default_factory=dict)
    ready: bool = Field(
        description="True when there are no validation errors and deploy statements are present"
    )
    ready_reason: str | None = Field(
        default=None,
        description="Why the plan is or is not ready to deploy",
    )
    ttl_change: TtlChange | None = None


class SchemaDeployResult(BaseModel):
    """Persisted (and API) result of planning/deploying a source version's schema.

    Same object returned by ``POST /api/v1/sources/{name}/deploy`` and nested under
    ``source_deployment`` on version detail.
    """

    source_name: str
    version: str
    dry_run: bool = Field(description="True = plan only; the DDL was NOT applied")
    applied: bool = Field(description="Whether the DDL was executed against ClickHouse")
    review_required: bool = Field(
        default=False,
        description=(
            "True when production+team sent the deployed-version record to a review "
            "branch: nothing is applied yet, and the engine deploys the version once "
            "the review merges"
        ),
    )
    pr_url: str | None = Field(default=None, description="The review PR for that record")
    review_branch: str | None = Field(default=None, description="The branch carrying it")
    create_table: str = Field(description="CREATE TABLE DDL")
    views: dict[str, str] = Field(default_factory=dict, description="View name -> DDL")
    validation_errors: list[str] = Field(default_factory=list)
    views_skipped: list[str] = Field(
        default_factory=list,
        description="Standards whose view was not created because a table holds its name",
    )
    statements_applied: int = 0
    topics_ensured: list[str] = Field(
        default_factory=list,
        description="Kafka topics this source needs that now exist (created or already present)",
    )
    topics_failed: list[str] = Field(
        default_factory=list,
        description=(
            "Kafka topics that could not be created. Never fails the deploy - the "
            "schema is live and Kafka may not be in the path at all."
        ),
    )
    topics_removed: list[str] = Field(
        default_factory=list,
        description=(
            "Kafka topics this deploy deleted: the ``_load`` topic an earlier version "
            "with a transform wrote, which stops the loader reading the source's "
            "``_land`` topic. Deleted once the deploy repo carries no transform "
            "instance writing it, the transform's consumer group has no live member, "
            "and no consumer group has records left to read on it."
        ),
    )
    topics_pending_removal: list[str] = Field(
        default_factory=list,
        description=(
            "Stranded ``_load`` topics kept because a transform instance writing them "
            "is still in the deploy repo, the transform's consumer group has a live "
            "member or cannot be named, or a consumer group has records left to read on "
            "them. The apps reconcile after a later source write, POST "
            "/api/v1/sources/reconcile-apps, or the engine's next start deletes each "
            "once all three clear. Without a deploy repo the engine cannot see the "
            "instance, so the topic is kept."
        ),
    )
    apps_synced: list[str] = Field(
        default_factory=list,
        description=(
            "Deploy-repo writes this deploy made so the apps follow the sources: the "
            "receiver and loader routing, and a fetcher instance for a fetcher-based "
            "source (service/instance: action)"
        ),
    )
    apps_sync_error: str | None = Field(
        default=None,
        description=(
            "Why the apps could not be brought into step. Never fails the deploy - "
            "the schema is live; POST /api/v1/sources/reconcile-apps retries it."
        ),
    )
    hyperdx_source_teams: int | None = Field(
        default=None,
        description="How many Search teams now carry a source over this source's table",
    )
    hyperdx_source_error: str | None = Field(
        default=None,
        description=(
            "Why Search was not pointed at the table. Never fails the deploy - "
            "the schema is live and Search may be down or not deployed at all."
        ),
    )
    hyperdx_source_columns: list[str] | None = Field(
        default=None,
        description=(
            "The column names the Search source was built from, which pick its event-time "
            "column. Kept so the engine can send the same source again if Search was away "
            "at the deploy."
        ),
    )
    restart_required: list[str] = Field(
        default_factory=list,
        description=(
            "One command per app whose running process cannot take this deploy's "
            "config change where it stands. Empty where every write was hot, or "
            "where a GitOps controller rolls the pod itself."
        ),
    )
    ttl_change: TtlChange | None = Field(
        default=None,
        description=(
            "The TTL move this deploy makes (or, on a dry run, would make) on the "
            "table it already has; null when the TTL does not move"
        ),
    )
    settings_change: SettingsChange | None = Field(
        default=None,
        description=(
            "On a dry run, the table-settings move the deploy would make on the "
            "table it already has; null when the settings do not move"
        ),
    )
    columns_added: list[str] = Field(
        default_factory=list,
        description=(
            "The columns this deploy adds (or, on a dry run, would add) to the table "
            "it already has, in the order the version declares them. Empty when the "
            "table is new or already carries every column"
        ),
    )
    live_table_error: str | None = Field(
        default=None,
        description=(
            "On a dry run, why the deployed table could not be read; its TTL and "
            "settings moves are then unknown. Null otherwise."
        ),
    )


class VersionedSourceArtifactDocument(BaseModel):
    """One YAML file per source (mirrors ``sources/{name}.yaml`` layout)."""

    source: str
    current: str = Field(description="Most recently written version id for this artifact type")
    versions: dict[str, Any] = Field(default_factory=dict)


class SourceBuildDocument(VersionedSourceArtifactDocument):
    """Every stored build of one source, by version."""

    versions: dict[str, SourceBuildVersionRecord] = Field(default_factory=dict)


class SourcePlanDocument(VersionedSourceArtifactDocument):
    """Every stored plan of one source, by version."""

    versions: dict[str, SourcePlanVersionRecord] = Field(default_factory=dict)


class SourceDeployDocument(BaseModel):
    """Deploy history file -- includes ``deployed_version`` like ``Source``."""

    source: str
    deployed_version: str | None = Field(
        default=None,
        description="Last successfully deployed version (at most one live deploy)",
    )
    versions: dict[str, SchemaDeployResult] = Field(default_factory=dict)
    views_version: str | None = Field(
        default=None, description="Version whose view SQL was last applied"
    )
    view_columns: list[str] = Field(
        default_factory=list, description="Table columns that version's deploy applied"
    )
    live_views: dict[str, str] = Field(
        default_factory=dict,
        description="Standard -> SQL of each view the engine created and has not dropped",
    )


def _semver_sort_key(version_id: str) -> tuple[int, int, int]:
    return semver_tuple(version_id) or (0, 0, 0)


def previous_deployed_version_ids(
    source: Source,
    deploy_doc: SourceDeployDocument | None,
) -> list[str]:
    """Applied deploy history for this source, excluding the live ``deployed_version``."""
    if deploy_doc is None:
        return []
    live = source.deployed_version
    ids: list[str] = []
    for version_id, record in deploy_doc.versions.items():
        if not record.applied:
            continue
        if live is not None and version_id == live:
            continue
        if version_id not in source.versions:
            continue
        ids.append(version_id)
    return sorted(ids, key=_semver_sort_key)


# Per-version views used by API helpers (flattened from documents).
class SourceBuildArtifact(BaseModel):
    """The DDL a build produced for one source version."""

    source_name: str
    version: str
    built_at: str
    validation_errors: list[str] = Field(default_factory=list)
    create_table_ddl: str = ""
    view_ddls: dict[str, str] = Field(default_factory=dict)
    column_count: int = 0


class SourcePlanArtifact(BaseModel):
    """The statements a plan would run for one source version, and whether it is ready."""

    source_name: str
    version: str
    planned_at: str
    table_exists: bool = False
    validation_errors: list[str] = Field(default_factory=list)
    statements: list[str] = Field(default_factory=list)
    create_table_ddl: str = ""
    view_ddls: dict[str, str] = Field(default_factory=dict)
    ready: bool = False
    ready_reason: str | None = None
    ttl_change: TtlChange | None = None


def qualify_ddl_statements(statements: list[str], db: str) -> list[str]:
    """Replace ``{db}`` placeholders with the target data database."""
    return [stmt.replace("{db}", db) for stmt in statements if stmt.strip()]


def _assert_version_on_source(source: Source, version_id: str) -> None:
    if version_id not in source.versions:
        raise ValueError(
            f"Version '{version_id}' is not defined on source '{source.source}' "
            f"(defined: {sorted(source.versions.keys())})"
        )


def _prune_versions_to_source(
    versions: dict[str, Any],
    source: Source,
) -> dict[str, Any]:
    allowed = set(source.versions.keys())
    return {vid: rec for vid, rec in versions.items() if vid in allowed}


def build_from_artifact(artifact: SourceBuildArtifact) -> SchemaBuildResult:
    """Reconstruct a build result from a saved source-build artifact."""
    return SchemaBuildResult(
        source_name=artifact.source_name,
        columns=[],
        create_table_ddl=artifact.create_table_ddl,
        view_ddls=dict(artifact.view_ddls),
        validation_errors=list(artifact.validation_errors),
    )


def artifact_from_build(result: SchemaBuildResult, *, version: str) -> SourceBuildArtifact:
    """The build artefact for *result* at *version*."""
    return SourceBuildArtifact(
        source_name=result.source_name,
        version=version,
        built_at=datetime.now(tz=UTC).isoformat(),
        validation_errors=list(result.validation_errors),
        create_table_ddl=result.create_table_ddl or "",
        view_ddls=dict(result.view_ddls or {}),
        column_count=len(result.columns),
    )


class DeployStatements(NamedTuple):
    """What a deploy of one source version runs, and the TTL move and added columns among it."""

    statements: list[str]
    table_exists: bool
    ttl_change: TtlChange | None
    columns_added: tuple[str, ...] = ()
    views: Mapping[str, str] = MappingProxyType({})


def ttl_change_for_table(
    builder: SchemaBuilderV2,
    source: Source,
    version_id: str,
    result: SchemaBuildResult,
    *,
    db: str,
    live: LiveTtl | None,
) -> TtlChange | None:
    """The TTL move a deploy of *version_id* makes on a table whose TTL is *live*.

    None when the TTL does not move.
    """
    move = ttl_move(
        target=table_target(db, source.table_name),
        wanted=builder.build_ddl_config_for_version(source, version_id).ttl_days,
        definition=read_table(result.create_table_ddl),
        live=live,
    )
    if not move.statement:
        return None
    return TtlChange(move=move.move, expires_rows=move.expires_rows, statement=move.statement)


def settings_change_for_table(
    builder: SchemaBuilderV2,
    source: Source,
    result: SchemaBuildResult,
    *,
    db: str,
    client: Any,
) -> SettingsChange | None:
    """The settings move a deploy of *result* makes on the table the server holds.

    None when the settings do not move, or the table has no JSON column to carry any.

    Raises:
        SchemaApplyError: ClickHouse could not be read.
    """
    move = settings_move_for(
        client, read_table(result.create_table_ddl), database=db, table=source.table_name
    )
    if not move.statements:
        return None
    return SettingsChange(assignments=list(move.assignments), statements=list(move.statements))


def columns_added_for_table(
    source: Source,
    result: SchemaBuildResult,
    *,
    db: str,
    client: Any,
) -> tuple[str, ...]:
    """The columns a deploy of *result* adds to the table the server holds, in declared order.

    Raises:
        SchemaApplyError: ClickHouse could not be read.
    """
    live = live_columns(client=client, database=db, table=source.table_name)
    return tuple(name for name in read_table(result.create_table_ddl).columns if name not in live)


def view_names_held_by_tables(
    ch_client: Any | None,
    db: str,
    table_name: str,
    view_ddls: dict[str, str],
) -> set[str]:
    """The standards whose ``{table}_{standard}`` name a table holds, so no view may take it.

    ``CREATE OR REPLACE VIEW`` replaces whatever has the name, a table and its rows
    included, and a standard's name is the operator's to choose.

    Raises:
        SchemaApplyError: ClickHouse could not be read.
    """
    if ch_client is None or not view_ddls:
        return set()
    present = live_tables(ch_client, db)
    taken = {
        standard
        for standard in view_ddls
        if (held := present.get(f"{table_name}_{standard}")) is not None and held.engine != "View"
    }
    for standard in sorted(taken):
        logger.error(f"view {db}.{table_name}_{standard} not created: a table has that name")
    return taken


def plan_deploy_statements(
    builder: SchemaBuilderV2,
    source: Source,
    version_id: str,
    result: SchemaBuildResult,
    *,
    db: str,
    ch_client: Any | None = None,
) -> DeployStatements:
    """DDL statements to apply for *version_id*, using a prior build result.

    The table's statements come from :func:`~dfe_engine.schema.applier.plan_source_table`,
    or its CREATE alone when there is no client to read the table with. Views follow.

    Raises:
        SchemaApplyError: ClickHouse could not be read, so what the table holds is unknown.
    """
    create = result.create_table_ddl or ""
    statements: list[str] = [create.strip()] if create.strip() else []
    table_exists = False
    ttl_change: TtlChange | None = None
    columns_added: tuple[str, ...] = ()
    if ch_client is not None and create:
        planned = plan_source_table(
            ch_client,
            create,
            database=db,
            table=source.table_name,
            ttl_days=builder.build_ddl_config_for_version(source, version_id).ttl_days,
        )
        statements, table_exists = list(planned.statements), planned.exists
        columns_added = planned.columns_added
        if planned.ttl.statement:
            ttl_change = TtlChange(
                move=planned.ttl.move,
                expires_rows=planned.ttl.expires_rows,
                statement=planned.ttl.statement,
            )
    taken = view_names_held_by_tables(ch_client, db, source.table_name, result.view_ddls)
    views = {name: ddl for name, ddl in (result.view_ddls or {}).items() if name not in taken}
    statements += [view_ddl.strip() for view_ddl in views.values()]
    return DeployStatements(
        qualify_ddl_statements(statements, db), table_exists, ttl_change, columns_added, views
    )


def plan_ready_status(
    *,
    validation_errors: list[str],
    statements: list[str],
    table_exists: bool,
) -> tuple[bool, str]:
    """Return whether a plan can deploy and a human-readable explanation."""
    if validation_errors:
        head = validation_errors[0]
        suffix = f" (+{len(validation_errors) - 1} more)" if len(validation_errors) > 1 else ""
        return False, f"Schema validation failed: {head}{suffix}"
    if not statements:
        # A deploy also fences the table, ensures topics, moves the version pointer and
        # reconciles the apps and HyperDX, so a table already in shape is still deployable.
        if table_exists:
            return (
                True,
                "ClickHouse table already matches this version (no DDL to apply); "
                "deploy applies routing, topics and the deployed version",
            )
        return False, "No deploy DDL was generated for this version"
    count = len(statements)
    noun = "statement" if count == 1 else "statements"
    return True, f"{count} DDL {noun} ready to apply"


def plan_from_build(
    result: SchemaBuildResult,
    *,
    version: str,
    statements: list[str],
    table_exists: bool,
    ttl_change: TtlChange | None = None,
) -> SourcePlanArtifact:
    """The plan a deploy of *version* would carry out. A TTL move that expires rows is named."""
    errors = list(result.validation_errors)
    ready, ready_reason = plan_ready_status(
        validation_errors=errors,
        statements=statements,
        table_exists=table_exists,
    )
    if ttl_change is not None and ttl_change.expires_rows:
        ready_reason = (
            f"{ready_reason}; the TTL moves {ttl_change.move}, "
            "and rows past the new TTL are deleted"
        )
    return SourcePlanArtifact(
        source_name=result.source_name,
        version=version,
        planned_at=datetime.now(tz=UTC).isoformat(),
        table_exists=table_exists,
        validation_errors=errors,
        statements=statements,
        create_table_ddl=result.create_table_ddl or "",
        view_ddls=dict(result.view_ddls or {}),
        ready=ready,
        ready_reason=ready_reason,
        ttl_change=ttl_change,
    )


def execute_ddl(client: Any, statement: str) -> Any:
    """Run one deploy DDL statement with the ``max_query_size`` it needs.

    A wide vendor schema renders a table definition several times ClickHouse's
    256 KiB parse limit, which the server refuses unless the query raises it.

    Raises:
        StatementTooLargeError: The statement needs more than the configured ceiling.
    """
    return client.execute(statement, settings=ddl_settings(statement))


def _build_record_from_artifact(artifact: SourceBuildArtifact) -> SourceBuildVersionRecord:
    return SourceBuildVersionRecord(
        built_at=artifact.built_at,
        validation_errors=list(artifact.validation_errors),
        create_table_ddl=artifact.create_table_ddl,
        view_ddls=dict(artifact.view_ddls),
        column_count=artifact.column_count,
    )


def _build_artifact_from_record(
    source_name: str,
    version: str,
    record: SourceBuildVersionRecord,
) -> SourceBuildArtifact:
    return SourceBuildArtifact(
        source_name=source_name,
        version=version,
        built_at=record.built_at,
        validation_errors=list(record.validation_errors),
        create_table_ddl=record.create_table_ddl,
        view_ddls=dict(record.view_ddls),
        column_count=record.column_count,
    )


def _plan_record_from_artifact(artifact: SourcePlanArtifact) -> SourcePlanVersionRecord:
    return SourcePlanVersionRecord(
        planned_at=artifact.planned_at,
        table_exists=artifact.table_exists,
        validation_errors=list(artifact.validation_errors),
        statements=list(artifact.statements),
        create_table_ddl=artifact.create_table_ddl,
        view_ddls=dict(artifact.view_ddls),
        ready=artifact.ready,
        ready_reason=artifact.ready_reason,
        ttl_change=artifact.ttl_change,
    )


def _plan_artifact_from_record(
    source_name: str,
    version: str,
    record: SourcePlanVersionRecord,
) -> SourcePlanArtifact:
    return SourcePlanArtifact(
        source_name=source_name,
        version=version,
        planned_at=record.planned_at,
        table_exists=record.table_exists,
        validation_errors=list(record.validation_errors),
        statements=list(record.statements),
        create_table_ddl=record.create_table_ddl,
        view_ddls=dict(record.view_ddls),
        ready=record.ready,
        ready_reason=record.ready_reason,
        ttl_change=record.ttl_change,
    )


class SourceDeploymentStore:
    """Filesystem store: ``{dir}/{source}.yaml`` with a ``versions`` map."""

    def __init__(
        self,
        *,
        builds_dir: Path,
        plans_dir: Path,
        deploys_dir: Path,
    ) -> None:
        self.builds_dir = builds_dir
        self.plans_dir = plans_dir
        self.deploys_dir = deploys_dir
        for path in (builds_dir, plans_dir, deploys_dir):
            path.mkdir(parents=True, exist_ok=True)

    @classmethod
    def from_settings(cls, settings: Any) -> SourceDeploymentStore:
        """A store under the directories the settings name, beside the sources by default."""
        src = settings.source
        builds = Path(src.builds_dir or Path(src.sources_dir).parent / "source-builds")
        plans = Path(src.plans_dir or Path(src.sources_dir).parent / "source-plans")
        deploys = Path(src.deploys_dir or Path(src.sources_dir).parent / "source-deploys")
        return cls(builds_dir=builds, plans_dir=plans, deploys_dir=deploys)

    @staticmethod
    def _source_file(root: Path, source_name: str) -> Path:
        """The record file for *source_name* under *root*.

        Raises:
            ValueError: *source_name* is not a source label, so no record holds it.
        """
        return root / f"{validate_source_name(source_name)}.yaml"

    @staticmethod
    def _load_yaml_dict(path: Path) -> dict[str, Any] | None:
        if not path.is_file():
            return None
        data = yaml_load(path)
        return data if isinstance(data, dict) else None

    def _migrate_legacy_version_files(
        self,
        root: Path,
        source_name: str,
        *,
        version_key: str = "version",
        track_deployed_version: bool = False,
    ) -> dict[str, Any] | None:
        """Merge ``{root}/{source}/{version}.yaml`` into a single-document dict."""
        legacy_dir = root / source_name
        if not legacy_dir.is_dir():
            return None
        merged_versions: dict[str, Any] = {}
        for path in sorted(legacy_dir.glob("*.yaml")):
            data = self._load_yaml_dict(path)
            if not data:
                continue
            vid = str(data.pop(version_key, path.stem))
            data.pop("source_name", None)
            data.pop("source", None)
            merged_versions[vid] = data
        if not merged_versions:
            return None
        latest = max(merged_versions, key=_semver_sort_key)
        out: dict[str, Any] = {
            "source": source_name,
            "current": latest,
            "versions": merged_versions,
        }
        if track_deployed_version:
            deployed = None
            for vid, rec in merged_versions.items():
                if isinstance(rec, dict) and rec.get("applied"):
                    deployed = vid
            out["deployed_version"] = deployed
        return out

    def _read_document(
        self,
        root: Path,
        source_name: str,
        doc_class: type[TDoc],
        *,
        legacy_version_key: str = "version",
        track_deployed_version: bool = False,
    ) -> TDoc | None:
        path = self._source_file(root, source_name)
        data = self._load_yaml_dict(path)
        if data is None:
            data = self._migrate_legacy_version_files(
                root,
                source_name,
                version_key=legacy_version_key,
                track_deployed_version=track_deployed_version,
            )
            if data is not None:
                yaml_dump(data, path)
        if data is None:
            return None
        return doc_class.model_validate(data)

    def save_build(self, artifact: SourceBuildArtifact, source: Source) -> Path:
        """Store a build, keeping only the versions the source still has."""
        _assert_version_on_source(source, artifact.version)
        doc = self._read_document(
            self.builds_dir, source.source, SourceBuildDocument
        ) or SourceBuildDocument(
            source=source.source,
            current=artifact.version,
            versions={},
        )
        doc.versions[artifact.version] = _build_record_from_artifact(artifact)
        doc.current = artifact.version
        doc.versions = _prune_versions_to_source(doc.versions, source)
        path = self._source_file(self.builds_dir, source.source)
        yaml_dump(doc.model_dump(mode="json"), path)
        return path

    def delete_build(self, source_name: str, version: str, *, source: Source | None = None) -> bool:
        """Remove one version entry from source-builds (or delete the file if empty)."""
        path = self._source_file(self.builds_dir, source_name)
        doc = self._read_document(self.builds_dir, source_name, SourceBuildDocument)
        if doc is None or version not in doc.versions:
            return False
        del doc.versions[version]
        if source is not None:
            doc.versions = _prune_versions_to_source(doc.versions, source)
        if not doc.versions:
            if path.is_file():
                path.unlink()
            return True
        if doc.current not in doc.versions:
            doc.current = max(doc.versions, key=_semver_sort_key)
        yaml_dump(doc.model_dump(mode="json"), path)
        return True

    def delete_source_records(self, source_name: str) -> list[Path]:
        """Remove every build, plan and deploy record for a source. Return what went.

        A record left behind outlives the source it describes, and the next source
        to take that name inherits it -- reporting itself built and deployed before
        it ever was.
        """
        removed = []
        for root in (self.builds_dir, self.plans_dir, self.deploys_dir):
            path = self._source_file(root, source_name)
            if path.is_file():
                path.unlink()
                removed.append(path)
        return removed

    def retire_source_records(self, source_name: str) -> None:
        """Empty a deleted source's records, leaving a deploy record that still names it.

        The empty record keeps a held delete's cleanup due, and a source that later
        takes the name reads no history from it.
        """
        path = self._source_file(self.deploys_dir, source_name)
        yaml_dump(SourceDeployDocument(source=source_name).model_dump(mode="json"), path)
        for root in (self.builds_dir, self.plans_dir):
            self._source_file(root, source_name).unlink(missing_ok=True)

    @property
    def _search_removals_dir(self) -> Path:
        # No source name holds a dot, so this is never a source's own record folder.
        return self.deploys_dir / ".search-removals"

    def mark_search_removal(self, source_name: str) -> None:
        """Record that a deleted source's Search source still has to go."""
        self._search_removals_dir.mkdir(exist_ok=True)
        self._source_file(self._search_removals_dir, source_name).touch()

    def clear_search_removal(self, source_name: str) -> None:
        """Drop the mark for a source name, where there is one."""
        self._source_file(self._search_removals_dir, source_name).unlink(missing_ok=True)

    def pending_search_removals(self) -> list[str]:
        """Every source name whose Search source is marked to go."""
        return sorted(path.stem for path in self._search_removals_dir.glob("*.yaml"))

    def load_build(self, source_name: str, version: str) -> SourceBuildArtifact | None:
        """The stored build of a source version, or None."""
        doc = self._read_document(self.builds_dir, source_name, SourceBuildDocument)
        if doc is None or version not in doc.versions:
            return None
        return _build_artifact_from_record(source_name, version, doc.versions[version])

    def save_plan(self, artifact: SourcePlanArtifact, source: Source) -> Path:
        """Store a plan, keeping only the versions the source still has."""
        _assert_version_on_source(source, artifact.version)
        doc = self._read_document(
            self.plans_dir, source.source, SourcePlanDocument
        ) or SourcePlanDocument(
            source=source.source,
            current=artifact.version,
            versions={},
        )
        doc.versions[artifact.version] = _plan_record_from_artifact(artifact)
        doc.current = artifact.version
        doc.versions = _prune_versions_to_source(doc.versions, source)
        path = self._source_file(self.plans_dir, source.source)
        yaml_dump(doc.model_dump(mode="json"), path)
        return path

    def load_plan(self, source_name: str, version: str) -> SourcePlanArtifact | None:
        """The stored plan of a source version, or None."""
        doc = self._read_document(self.plans_dir, source_name, SourcePlanDocument)
        if doc is None or version not in doc.versions:
            return None
        return _plan_artifact_from_record(source_name, version, doc.versions[version])

    def save_deploy(
        self, result: SchemaDeployResult, source: Source, *, deployed: bool | None = None
    ) -> Path:
        """Store a deploy result, recording its version as deployed when it applied.

        ``deployed`` marks the version deployed in place of ``result.applied``, so a
        record can be stored before its apps reconcile without reading as applied.
        """
        _assert_version_on_source(source, result.version)
        doc = self._read_document(
            self.deploys_dir,
            source.source,
            SourceDeployDocument,
            track_deployed_version=True,
        ) or SourceDeployDocument(
            source=source.source,
            deployed_version=None,
            versions={},
        )
        doc.versions[result.version] = result
        if result.applied if deployed is None else deployed:
            doc.deployed_version = result.version
        doc.versions = _prune_versions_to_source(doc.versions, source)
        path = self._source_file(self.deploys_dir, source.source)
        yaml_dump(doc.model_dump(mode="json"), path)
        return path

    def save_live_views(
        self,
        source: Source,
        version: str,
        *,
        applied: Mapping[str, str],
        dropped: Collection[str] = (),
        columns: Sequence[str] | None = None,
    ) -> None:
        """Record the views just applied or dropped for *version*, by standard.

        Call it under the schema lease the DDL ran under, so a view converge that
        takes the lease next reads what the server holds.
        """
        _assert_version_on_source(source, version)
        doc = self._read_document(
            self.deploys_dir,
            source.source,
            SourceDeployDocument,
            track_deployed_version=True,
        ) or SourceDeployDocument(source=source.source, deployed_version=None, versions={})
        live = {**doc.live_views, **applied}
        for standard in dropped:
            live.pop(standard, None)
        doc.views_version = version
        doc.live_views = live
        if columns is not None:
            doc.view_columns = list(columns)
        yaml_dump(doc.model_dump(mode="json"), self._source_file(self.deploys_dir, source.source))

    def mark_views_unfenced(self, source: Source, standards: Iterable[str]) -> None:
        """Have the next view converge make or drop each view again, under the lease its DDL ran under.

        A source no deploy is recorded for has nothing for a converge to read.
        """
        doc = self.load_deploy_document(source.source)
        if doc is None:
            return
        # No view renders as empty SQL, so none is taken for the one on the server.
        doc.live_views = {**doc.live_views, **dict.fromkeys(standards, "")}
        yaml_dump(doc.model_dump(mode="json"), self._source_file(self.deploys_dir, source.source))

    def load_deploy_document(self, source_name: str) -> SourceDeployDocument | None:
        """Every stored deploy of a source, or None."""
        return self._read_document(
            self.deploys_dir,
            source_name,
            SourceDeployDocument,
            track_deployed_version=True,
        )

    def load_deploy(self, source_name: str, version: str) -> SchemaDeployResult | None:
        """The stored deploy of a source version, or None."""
        doc = self._read_document(
            self.deploys_dir,
            source_name,
            SourceDeployDocument,
            track_deployed_version=True,
        )
        if doc is None or version not in doc.versions:
            return None
        return doc.versions[version]


def run_source_build(
    source: Source,
    *,
    version_id: str,
    schemas_base_dir: str | Path | None,
    platform: Platform = Platform.SELF_HOSTED,
    settings: Any | None = None,
    field_map_registry: FieldMapRegistry | None = None,
) -> SchemaBuildResult:
    """Build *source* at *version_id* under *settings*, or the process settings when None.

    A caller that has resolved the effective defaults passes its settings, so the
    build carries the retention, header and engine the deploy will apply.
    ``platform`` is the ClickHouse platform the DDL is bound for.
    ``field_map_registry`` supplies the maps a source's declared views render
    from. Without it only a view's inline ``custom_mappings`` render.
    """
    from dfe_engine.schema.derived_registry import derived_reference_root
    from dfe_engine.schema.schema_builder_v2 import inherited_builder_kwargs
    from dfe_engine.settings import get_settings

    settings = get_settings() if settings is None else settings
    builder = SchemaBuilderV2(
        TypeRegistry.default(),
        schemas_base_dir=schemas_base_dir or None,
        derived_base_dir=derived_reference_root(settings),
        platform=platform,
        field_map_registry=field_map_registry,
        **inherited_builder_kwargs(settings),
    )
    return builder.build_for_source_version(source, source_version=version_id)


def ensure_build_artifact(
    store: SourceDeploymentStore,
    source: Source,
    *,
    version_id: str,
    schemas_base_dir: str | Path | None,
    refresh: bool = False,
    platform: Platform = Platform.SELF_HOSTED,
    settings: Any | None = None,
    field_map_registry: FieldMapRegistry | None = None,
) -> tuple[SchemaBuildResult, SourceBuildArtifact]:
    """Load build from source-builds or run build and persist.

    ``platform`` is the live server's ClickHouse platform when the build is bound
    for that server, and the persisted artefact then carries its settings.
    ``settings`` and ``field_map_registry`` are what a fresh build runs under, as
    :func:`run_source_build` describes.
    """
    if not refresh:
        existing = store.load_build(source.source, version_id)
        if existing is not None:
            return build_from_artifact(existing), existing

    result = run_source_build(
        source,
        version_id=version_id,
        schemas_base_dir=schemas_base_dir,
        platform=platform,
        settings=settings,
        field_map_registry=field_map_registry,
    )
    artifact = artifact_from_build(result, version=version_id)
    store.save_build(artifact, source)
    return result, artifact
