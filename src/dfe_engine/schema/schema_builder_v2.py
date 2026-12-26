"""Schema builder -- a Source's schema YAML to its CREATE TABLE and view DDL.

Accepts a Source model and produces DDL through one pipeline:

    Source -> SchemaLoader (YAML) -> DDLGenerator (DDL)

Usage:
    from dfe_engine.schema.schema_builder_v2 import SchemaBuilderV2
    from dfe_engine.source.models import Source

    builder = SchemaBuilderV2()
    result = builder.build(source)
    print(result.create_table_ddl)
"""

import hashlib
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from dfe_schemas.clickhouse import Platform
from scalo.logger import logger

from dfe_engine.schema.schema_ddl import DDLConfig, DDLGenerationError, DDLGenerator
from dfe_engine.schema.schema_loader import (
    SchemaLoader,
    SchemaLoadError,
    profile_file_stem,
    resolve_schema_yaml_path,
)
from dfe_engine.source.models import (
    DEFAULT_HEADER_TYPE,
    SchemaColumn,
    Source,
    SourceVersion,
    SourceView,
    inherited_header_version,
)
from dfe_engine.source.type_registry import TypeRegistry

if TYPE_CHECKING:
    from dfe_engine.fieldmap.registry import FieldMapRegistry
    from dfe_engine.settings import DFESettings


class SchemaBuildError(Exception):
    """Error during schema build."""


# Per schema file: a digest of the bytes read and the ``current`` they declare.
_current_versions: dict[Path, tuple[bytes, str | None]] = {}


def _current_version(path: Path) -> str | None:
    """A schema file's ``current``, parsed again only once its bytes change.

    Raises:
        SchemaLoadError: The file does not load.
    """
    try:
        digest = hashlib.sha256(path.read_bytes()).digest()
    except OSError:
        digest = None
    kept = _current_versions.get(path)
    if kept is not None and kept[0] == digest:
        return kept[1]
    current = SchemaLoader.load_version_metadata(path).get("current")
    found = str(current) if current else None
    if digest is not None:
        _current_versions[path] = (digest, found)
    return found


def _authored_header_profile(
    snap: SourceVersion,
    *,
    default_type: str = DEFAULT_HEADER_TYPE,
    default_version: str | None = None,
) -> tuple[str, str] | None:
    """Return ``(type, version)`` when the snapshot names a real profile file.

    An omitted header is unauthored and inherits *default_type* / *default_version*,
    which are the compiled-in header unless the caller passes the admin's override.
    An authored empty type names no file and must not become ``.yaml``.
    """
    if snap.header is None:
        if profile_file_stem(default_type) is None:
            return None
        return default_type, default_version or inherited_header_version()
    raw = snap.header.type or ""
    if profile_file_stem(raw) is None:
        return None
    return raw, snap.header.version


def inherited_builder_kwargs(settings: Any) -> dict[str, Any]:
    """Engine, TTL and header defaults a schema build should inherit from *settings*.

    Callers that build a source for deploy or preview pass this through. Retention
    reconcile does not: it would add the new header's columns to live tables.
    """
    ch = settings.clickhouse
    return {
        "default_standard": getattr(getattr(settings, "fieldmap", None), "default_standard", ""),
        "default_engine": getattr(ch, "default_engine", "") or "MergeTree",
        "default_ttl_days": getattr(ch, "default_ttl_days", None),
        "default_header_type": getattr(ch, "default_header_type", "") or DEFAULT_HEADER_TYPE,
        "default_header_version": getattr(ch, "default_header_version", "")
        or inherited_header_version(),
    }


@dataclass
class SchemaBuildResult:
    """Result of a schema build operation.

    Attributes:
        view_ddls: Dict of standard -> view DDL (e.g. {"sigma": "CREATE ...", "ecs": "CREATE ..."}).
            One entry for each declared view the table can answer a field of.
    """

    source_name: str
    columns: list[SchemaColumn]
    create_table_ddl: str
    view_ddls: dict[str, str] = field(default_factory=dict)
    validation_errors: list[str] = field(default_factory=list)


class SchemaBuilderV2:
    """Orchestrates the schema v2 build pipeline.

    Given a Source model:
    1. Loads the common header profile (timeseries, minimal, passthrough)
    2. Loads source schema columns (meta_schema + derived + additional)
    3. Composes profile + source columns
    4. Validates against TypeRegistry
    5. Generates CREATE TABLE DDL
    6. Generates naming-standard view DDLs for the source's declared views
    """

    def __init__(
        self,
        registry: TypeRegistry | None = None,
        *,
        schemas_base_dir: str | Path | None = None,
        derived_base_dir: str | Path | None = None,
        field_map_registry: FieldMapRegistry | None = None,
        default_engine: str = "MergeTree",
        default_ttl_days: int | None = None,
        default_header_type: str = DEFAULT_HEADER_TYPE,
        default_header_version: str = "",
        default_standard: str = "",
        platform: Platform = Platform.SELF_HOSTED,
    ) -> None:
        """Initialize the schema builder.

        Args:
            registry: TypeRegistry for type resolution. Defaults to TypeRegistry.default().
            schemas_base_dir: Base directory for schema YAML files (meta_schema,
                              derived_schema, additional_fields). Schema file paths
                              in the Source model are resolved relative to this.
                              If None, paths must be absolute.
            derived_base_dir: Root a ``derived/...`` reference resolves under. A
                              deployment with gitops stores derived schemas in the
                              deploy repo rather than the schemas tree, so the two
                              roots differ. Pass
                              ``DerivedSchemaRegistry.reference_root``. None keeps
                              them in the schemas tree. The meta schemas a
                              deployment writes sit under the same root.
            field_map_registry: Optional FieldMapRegistry for generating standard
                                views (sigma, ecs, cim, ocsf). When provided and the
                                source declares views, view DDLs are included
                                in the build result.
            default_engine: MergeTree-family engine used for tables whose source
                                schema leaves ``engine`` empty (the inherit sentinel).
                                Pass the deployment value
                                (``settings.clickhouse.default_engine``) so an
                                operator can make e.g. ReplacingMergeTree the default.
                                Falls back to the MergeTree variant.
            default_ttl_days: Retention for a source whose schema leaves ``ttl_days``
                                unset. Pass the deployment value
                                (``settings.clickhouse.default_ttl_days``); 0 declares
                                no TTL, which removes a live one, and None leaves it alone.
            default_header_type: Common-header profile an unauthored source inherits.
            default_header_version: Version of that profile.
            default_standard: Naming standard for a view that names none. Empty reads
                                the process settings when such a view renders.
            platform: The ClickHouse platform the DDL is for, which picks a JSON
                                table's platform-only settings. A path that applies
                                DDL to a live server passes what that server's
                                probe names.
        """
        self._registry = registry or TypeRegistry.default()
        self._schemas_base_dir = Path(schemas_base_dir) if schemas_base_dir else None
        self._derived_base_dir = Path(derived_base_dir) if derived_base_dir else None
        self._ddl_gen = DDLGenerator(self._registry, platform=platform)
        self._field_map_registry = field_map_registry
        self._default_standard = default_standard
        self._default_engine = default_engine or "MergeTree"
        self._default_ttl_days = default_ttl_days
        self._default_header_type = default_header_type or DEFAULT_HEADER_TYPE
        # Empty until a header is actually inherited, which is when the profile's current version is read.
        self._default_header_version = default_header_version

    # -- Main entry points -------------------------------------------

    def build(self, source: Source) -> SchemaBuildResult:
        """Build the complete schema for a Source (deployed version)."""
        return self.build_for_source_version(source, source_version=source.runtime_version_id())

    def build_for_source_version(
        self,
        source: Source,
        *,
        source_version: str | None = None,
    ) -> SchemaBuildResult:
        """Build schema DDL for a specific source version snapshot.

        Defaults to ``source.deployed_version`` when *source_version* is omitted.
        """
        version_id = source_version or source.runtime_version_id()
        if version_id not in source.versions:
            raise SchemaBuildError(
                f"Source version '{version_id}' is not defined for source '{source.source}'"
            )
        snap = source.versions[version_id]

        profile_columns = self.load_profile_for_snapshot(source.source, snap)
        source_columns = self._load_source_columns_for_snapshot(source.source, snap)
        columns = SchemaLoader.compose(profile_columns, source_columns)

        errors = SchemaLoader.validate_columns(columns, self._registry)
        if errors:
            for err in errors:
                logger.warning(f"Schema validation: {err}")

        ddl_config = self._build_ddl_config_for_snapshot(snap)
        # Callers answer SchemaBuildError with a 400: refused text is the source's fault.
        try:
            create_ddl = self._ddl_gen.generate_create_table(
                source.table_name,
                columns,
                ddl_config,
                generated_time=datetime.now(tz=UTC).strftime("%Y-%m-%d %H:%M:%S UTC"),
            )
            view_ddls = self._generate_view_ddls(
                source, snap.views, db=ddl_config.db, columns=[c.name for c in columns]
            )
        except DDLGenerationError as exc:
            raise SchemaBuildError(f"Source {source.source!r}: {exc}") from exc

        return SchemaBuildResult(
            source_name=source.source,
            columns=columns,
            create_table_ddl=create_ddl,
            view_ddls=view_ddls,
            validation_errors=errors,
        )

    def column_type(self, column: SchemaColumn) -> str:
        """The ClickHouse type this builder declares *column* as."""
        return self._ddl_gen.resolve_type(column)[0]

    def load_columns_for_source_version(
        self,
        source: Source,
        *,
        source_version: str | None = None,
    ) -> list[SchemaColumn]:
        """Load composed schema columns for a specific source version snapshot.

        Uses the version's ``header`` for the common profile and ``schema`` for
        meta/derived/additional YAML references (including ``meta_schema_version``).
        Defaults to ``source.deployed_version`` when *source_version* is omitted.
        """
        version_id = source_version or source.runtime_version_id()
        if version_id not in source.versions:
            raise SchemaBuildError(
                f"Source version '{version_id}' is not defined for source '{source.source}'"
            )
        snap = source.versions[version_id]
        profile_columns = self.load_profile_for_snapshot(source.source, snap)
        source_columns = self._load_source_columns_for_snapshot(source.source, snap)
        return SchemaLoader.compose(profile_columns, source_columns)

    @staticmethod
    def version_snapshot_has_schema_files(snap: SourceVersion) -> bool:
        """True when the snapshot references at least one schema YAML file."""
        cfg = snap.effective_schema()
        return bool(cfg.meta_schema or cfg.derived_schema or cfg.additional_fields)

    def build_ddl_config_for_version(self, source: Source, version_id: str) -> DDLConfig:
        """DDL config for a specific source version snapshot."""
        if version_id not in source.versions:
            raise SchemaBuildError(
                f"Source version '{version_id}' is not defined for source '{source.source}'"
            )
        return self._build_ddl_config_for_snapshot(source.versions[version_id])

    # -- Views -------------------------------------------------------

    def build_view_ddls(
        self,
        source: Source,
        views: list[SourceView],
        *,
        table_columns: Collection[str],
    ) -> dict[str, str]:
        """These views of a source over a table holding *table_columns*.

        For a caller that re-renders a deployed source's views without building its
        table. The database stays the ``{db}`` placeholder.

        Raises:
            SchemaBuildError: A view's field-map pin or one of its fields is invalid.
        """
        return self._generate_view_ddls(source, views, db="{db}", columns=table_columns)

    def _generate_view_ddls(
        self,
        source: Source,
        views: list[SourceView],
        *,
        db: str,
        columns: Collection[str],
    ) -> dict[str, str]:
        """Standard -> view DDL for the declared views.

        The registry's maps are the base (a view's ``field_map`` pin replaces the
        source name for the override layer) and the view's inline
        ``custom_mappings`` win per field. A mapping the table's columns can't
        answer is left out, and a view left with none is not rendered, so a deploy
        never applies a view ClickHouse refuses.

        Raises:
            SchemaBuildError: A pin, a field or a view name is invalid.
        """
        # Imported here: the field-map layer reads this package's DDL rules.
        from dfe_engine.fieldmap.registry import FieldMapError, FieldMapFileError
        from dfe_engine.fieldmap.remap_view import RemapViewError, build_source_view_ddl
        from dfe_engine.fieldmap.resolver import view_mappings

        ddls: dict[str, str] = {}
        seen: set[str] = set()
        for view in views:
            standard = view.standard or self._deployment_standard()
            if standard in seen:
                raise SchemaBuildError(
                    f"Source {source.source!r} declares two views for standard {standard!r}"
                )
            seen.add(standard)
            # Build callers answer SchemaBuildError with a 400: a bad view is the source's fault.
            try:
                ddl = build_source_view_ddl(
                    standard,
                    source.table_name,
                    view_mappings(view, standard, source.source, self._field_map_registry),
                    columns,
                    db=db,
                    include_source_columns=view.include_source_columns,
                )
            # The operator's file is at fault, not the source, so it keeps its own answer.
            except FieldMapFileError:
                raise
            except (FieldMapError, RemapViewError) as exc:
                raise SchemaBuildError(
                    f"Source {source.source!r} view {standard!r}: {exc}"
                ) from exc
            if ddl:
                ddls[standard] = ddl
        return ddls

    def _deployment_standard(self) -> str:
        if self._default_standard:
            return self._default_standard
        from dfe_engine.settings import get_settings

        return get_settings().fieldmap.default_standard

    # -- Internal: loading -------------------------------------------

    def load_profile_for_snapshot(
        self, source_name: str, snap: SourceVersion
    ) -> list[SchemaColumn]:
        """Load the common header profile a source version snapshot builds with.

        The snapshot's own header, else this builder's default header. Empty when
        the snapshot names no profile file.

        Raises:
            SchemaBuildError: The profile does not load.
        """
        # The same derivation _build_ddl_config_for_snapshot uses, so the columns
        # loaded are the ones the DDL config declares a profile and a TTL over.
        profile_ref = _authored_header_profile(
            snap,
            default_type=self._default_header_type,
            default_version=self._default_header_version or None,
        )
        if profile_ref is None:
            return []
        profile_name, profile_version = profile_ref
        try:
            return SchemaLoader.load_profile(profile_name, profile_version=profile_version)
        except SchemaLoadError as e:
            raise SchemaBuildError(
                f"Failed to load profile {profile_name!r} for source {source_name!r}: {e}"
            ) from e

    def _load_source_columns_for_snapshot(
        self, source_name: str, snap: SourceVersion
    ) -> list[SchemaColumn]:
        """Load meta/derived/additional columns from a source version snapshot."""
        schema_cfg = snap.effective_schema()
        columns: list[SchemaColumn] = []

        if schema_cfg.meta_schema:
            meta_path = self.resolve_meta_path(schema_cfg.meta_schema)
            try:
                columns = SchemaLoader.load_columns(
                    meta_path, version=schema_cfg.meta_schema_version
                )
            except SchemaLoadError as e:
                raise SchemaBuildError(
                    f"Failed to load meta_schema for source {source_name!r}: {e}"
                ) from e

        if schema_cfg.derived_schema:
            derived_path = self.resolve_derived_path(schema_cfg.derived_schema)
            columns = SchemaLoader.apply_derived_schema(
                columns, derived_path, version=schema_cfg.derived_schema_version
            )

        if schema_cfg.additional_fields:
            additional_path = self._resolve_path(schema_cfg.additional_fields)
            columns = SchemaLoader.apply_additional_fields(columns, additional_path)

        return columns

    def effective_meta_schema_version(self, snap: SourceVersion) -> str | None:
        """The meta-schema version a snapshot's table is built from.

        The snapshot's pin, else the meta-schema file's ``current``: the same choice
        :meth:`_load_source_columns_for_snapshot` makes. None when the snapshot names
        no meta schema or the file is unversioned.

        Raises:
            SchemaLoadError: The meta-schema file does not load.
        """
        schema_cfg = snap.effective_schema()
        if not schema_cfg.meta_schema:
            return None
        if schema_cfg.meta_schema_version:
            return schema_cfg.meta_schema_version
        return _current_version(self.resolve_meta_path(schema_cfg.meta_schema))

    def effective_derived_schema_version(self, snap: SourceVersion) -> str | None:
        """The derived-schema version a snapshot's table is built from.

        The snapshot's pin, else the derived schema's ``current``: the same choice
        :meth:`_load_source_columns_for_snapshot` makes. None when the snapshot names
        no derived schema or the file declares no ``current``.

        Raises:
            SchemaLoadError: The derived-schema file does not load.
        """
        schema_cfg = snap.effective_schema()
        if not schema_cfg.derived_schema:
            return None
        if schema_cfg.derived_schema_version:
            return schema_cfg.derived_schema_version
        return _current_version(self.resolve_derived_path(schema_cfg.derived_schema))

    def _resolve_path(self, path_str: str) -> Path:
        """Resolve a schema file path (relative to schemas_base_dir or absolute)."""
        if self._schemas_base_dir:
            return resolve_schema_yaml_path(self._schemas_base_dir, path_str)
        return Path(path_str)

    def resolve_meta_path(self, path_str: str) -> Path:
        """Resolve a meta-schema reference in the deploy repo, then the schemas tree.

        With gitops on, the schemas an operator writes sit beside the derived ones
        under ``derived_base_dir``. The schemas tree holds the shipped ones.
        """
        from dfe_engine.schema.registry import meta_deploy_root, resolve_meta_reference

        if not self._schemas_base_dir:
            return Path(path_str)
        deploy_root = meta_deploy_root(self._derived_base_dir, self._schemas_base_dir)
        return resolve_meta_reference(path_str, self._schemas_base_dir, deploy_root)

    def resolve_derived_path(self, path_str: str) -> Path:
        """Resolve a ``derived/...`` reference under its own root, then the schemas tree.

        The derived-schema store is the deploy repo when gitops is on, so the
        reference is looked for there first. A derived schema the release ships
        and the store does not hold resolves under the schemas tree.
        """
        from dfe_engine.schema.derived_registry import resolve_derived_reference

        return resolve_derived_reference(path_str, self._derived_base_dir, self._schemas_base_dir)

    # -- Internal: DDL config ----------------------------------------

    def _build_ddl_config_for_snapshot(self, snap: SourceVersion) -> DDLConfig:
        """Build DDLConfig from a source version snapshot."""
        schema_cfg = snap.effective_schema()
        authored = _authored_header_profile(
            snap,
            default_type=self._default_header_type,
            default_version=self._default_header_version or None,
        )
        # Empty engine or unset ttl_days = inherit the deployment default. A per-source pin wins.
        return DDLConfig(
            engine=schema_cfg.engine or self._default_engine,
            ttl_days=schema_cfg.ttl_days
            if schema_cfg.ttl_days is not None
            else self._default_ttl_days,
            profile_name=authored[0] if authored else None,
            profile_version=authored[1] if authored else None,
        )


def source_column_types(
    source: Source, *, settings: DFESettings, source_version: str | None = None
) -> dict[str, str]:
    """Column name -> ClickHouse type for a source's table, as its schema declares them.

    Reads the deployed version, or *source_version*. A table deployed before a schema
    change keeps the type it was created with. ``_json`` and ``_raw`` are left out where
    dfe-loader is told not to fill them.

    Raises:
        SchemaBuildError: The version is not on the source or names no schema, or a schema
            file is unreadable.
        TypeRegistryError: A column's type is not in the registry.
    """
    # Imported here: the derived registry reads this module.
    from dfe_engine.schema.derived_registry import derived_reference_root

    builder = SchemaBuilderV2(
        schemas_base_dir=settings.schemas.schemas_dir or None,
        derived_base_dir=derived_reference_root(settings),
        **inherited_builder_kwargs(settings),
    )
    columns = builder.load_columns_for_source_version(source, source_version=source_version)
    types = {column.name: builder.column_type(column) for column in columns}
    snap = source.versions[source_version or source.runtime_version_id()]
    if not builder.version_snapshot_has_schema_files(snap):
        raise SchemaBuildError(f"{source.source} names no schema, so it has no table of its own")
    schema = snap.effective_schema()
    if schema.derived_schema:
        filled = SchemaLoader.load_derived_capture(
            builder.resolve_derived_path(schema.derived_schema),
            version=schema.derived_schema_version,
        )
        for switch, column in (("capture_json", "_json"), ("capture_raw", "_raw")):
            if not filled[switch]:
                types.pop(column, None)
    return types
