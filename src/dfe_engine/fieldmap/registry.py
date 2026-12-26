"""Field Map Registry -- CRUD management for field map definitions.

Two layers. The maps dfe-schemas ships are the base, read where the installed
package holds them, so a new wheel's maps apply with nothing to copy. The
operator's directory sits over them: its file for a standard and source replaces
the shipped one. Writes go to the operator's directory only.

Directory layout, the same in both layers::

    <field_maps_directory>/
        sigma/
            _default.yaml       # Default Sigma field map
            windows_audit.yaml   # Source-specific override
        ecs/
            _default.yaml
        cim/
            _default.yaml

Each file is ``{source_or__default}.yaml`` inside a ``{standard}/``
subdirectory.

Usage:
    from dfe_engine.fieldmap.registry import FieldMapRegistry

    registry = FieldMapRegistry(field_maps_directory="/etc/dfe/field-maps")
    fm = registry.get_map("sigma", "windows_audit")
    registry.save_map(FieldMap(...))
"""

import hashlib
import json
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from scalo.config import DirectoryConfigStore
from scalo.logger import logger

from dfe_engine.fieldmap.models import DEFAULT_MAP_NAME, FieldMap, LogSources, Renames, Values
from dfe_engine.source.models import STANDARD_NAME_PATTERN
from dfe_engine.yaml_utils import yaml_dump, yaml_load


class FieldMapError(Exception):
    """Base exception for field map registry errors."""


class FieldMapNotFoundError(FieldMapError):
    """Field map not found in the registry."""


class FieldMapValidationError(FieldMapError):
    """Field map definition failed validation."""


class FieldMapFileError(FieldMapValidationError):
    """A stored map file doesn't read as a field map."""


class FieldMapReadOnlyError(FieldMapError):
    """A write with no operator directory to take it."""


def shipped_maps_directory() -> Path | None:
    """The field maps the installed dfe-schemas ships, or None when no tree holds any."""
    from dfe_engine.schema.schema_loader import SchemaLoadError, resolve_registry_path

    try:
        return resolve_registry_path("field-maps")
    except SchemaLoadError as e:
        logger.warning(f"Failed to locate the shipped field maps: {e}")
        return None


def _map_files(directory: Path | None) -> dict[str, Path]:
    """``{standard}/{name}`` -> file, for the maps under *directory*."""
    if directory is None:
        return {}
    return {
        f"{path.parent.name}/{path.stem}": path
        for path in sorted(directory.glob("*/*.yaml"))
        if STANDARD_NAME_PATTERN.match(path.parent.name)
    }


def require_known_default_standard(standard: str, field_maps_directory: str | Path) -> None:
    """Refuse a default standard no map file exists for.

    Raises:
        ValueError: The standard is unknown. The message lists the known ones.
    """
    known = known_standards(field_maps_directory)
    # No map anywhere means the maps couldn't be located, which says nothing about the setting.
    if known and standard not in known:
        raise ValueError(
            f"fieldmap.default_standard {standard!r} has no field map. "
            f"Known: {', '.join(sorted(known))}"
        )


def known_standards(
    field_maps_directory: str | Path = "", *, with_default: bool = False
) -> set[str]:
    """Every standard a map file exists for, shipped or in *field_maps_directory*.

    ``with_default`` leaves out a standard with maps for single sources alone.
    """
    tables = set(_map_files(shipped_maps_directory()))
    if field_maps_directory:
        tables |= set(_map_files(Path(field_maps_directory)))
    named = (table.split("/", 1) for table in tables)
    return {standard for standard, name in named if not with_default or name == DEFAULT_MAP_NAME}


class FieldMapRegistry:
    """Registry for managing field map definitions.

    Backed by DirectoryConfigStore (YAML directory as SSoT).
    Provides CRUD operations and standard-scoped queries.
    """

    def __init__(
        self,
        field_maps_directory: str | Path,
        writable: bool | None = None,
        refresh_interval: int = 30,
        shipped_directory: str | Path | None = None,
    ) -> None:
        """Open the operator's directory over the shipped maps.

        Args:
            field_maps_directory: The operator's maps, created when absent. Empty
                reads the shipped maps alone, and takes no write.
            writable: Passed to the config store.
            refresh_interval: Seconds between reads of the operator's directory.
            shipped_directory: The base maps. None takes the installed dfe-schemas ones.
        """
        self._shipped = (
            Path(shipped_directory) if shipped_directory is not None else shipped_maps_directory()
        )
        self._directory = Path(field_maps_directory) if field_maps_directory else None
        self._store: DirectoryConfigStore | None = None
        if self._directory is not None:
            self._directory.mkdir(parents=True, exist_ok=True)
            self._store = DirectoryConfigStore(
                directory=self._directory,
                refresh_interval=refresh_interval,
                writable=writable,
            )
            self._store.start()
        self._refresh_interval = refresh_interval
        self._listeners: list[Callable[[], None]] = []
        self._loaded = ""
        self._closed = threading.Event()
        self._watcher: threading.Thread | None = None

    @property
    def writable(self) -> bool:
        """Whether there is an operator directory to write to."""
        return self._directory is not None

    # -----------------------------------------------------------------
    # Change notification
    # -----------------------------------------------------------------

    def on_change(self, listener: Callable[[], None]) -> None:
        """Call *listener* when the loaded operator maps change, whoever changed them.

        Looked at every ``refresh_interval``, so an edit to a file, a sync and a
        write on a replica sharing the directory all reach it.
        """
        self._loaded = self._digest()
        self._listeners.append(listener)
        if self._watcher is None and self._store is not None and self._refresh_interval > 0:
            self._watcher = threading.Thread(
                target=self._watch, name="field-map-watch", daemon=True
            )
            self._watcher.start()

    def check_for_change(self) -> bool:
        """Tell the listeners if the loaded maps differ from the last look."""
        loaded = self._digest()
        if loaded == self._loaded:
            return False
        self._loaded = loaded
        for listener in self._listeners:
            listener()
        return True

    def _digest(self) -> str:
        if self._store is None:
            return ""
        maps = {table: self._store.get(table) for table in sorted(self._store.list_tables())}
        return hashlib.sha256(json.dumps(maps, sort_keys=True, default=str).encode()).hexdigest()

    def _watch(self) -> None:
        while not self._closed.wait(self._refresh_interval):
            try:
                self.check_for_change()
            except Exception as exc:  # one bad look must not end the watch
                logger.warning("field map change not checked", error=str(exc))

    # -----------------------------------------------------------------
    # Key Convention
    # -----------------------------------------------------------------

    @staticmethod
    def _table_name(standard: str, source: str | None = None) -> str:
        """Map standard + source to a DirectoryConfigStore table name."""
        name = source if source else DEFAULT_MAP_NAME
        return f"{standard}/{name}"

    @staticmethod
    def _parse_table_name(table: str) -> tuple[str, str | None]:
        """Parse a table name back into (standard, source).

        Returns source=None if the name part is '_default'.
        """
        parts = table.split("/", 1)
        if len(parts) != 2:
            return table, None
        standard, name = parts
        source = None if name == DEFAULT_MAP_NAME else name
        return standard, source

    # -----------------------------------------------------------------
    # CRUD
    # -----------------------------------------------------------------

    def document(self, standard: str, source: str | None = None) -> dict[str, Any] | None:
        """The map document in force: the operator's, else the shipped one, else None."""
        config_data = self.operator_document(standard, source)
        if config_data is not None:
            return config_data
        shipped = _map_files(self._shipped).get(self._table_name(standard, source))
        return yaml_load(shipped) if shipped is not None else None

    def operator_document(self, standard: str, source: str | None = None) -> dict[str, Any] | None:
        """The operator's own map document, or None when the key has none."""
        if self._store is None:
            return None
        return self._store.get(self._table_name(standard, source))

    def get_map(self, standard: str, source: str | None = None) -> FieldMap:
        """Get a field map.

        Args:
            standard: Standard name (e.g. 'sigma').
            source: Source name, or None for the default map.

        Returns:
            FieldMap model.

        Raises:
            FieldMapNotFoundError: Map not found.
            FieldMapFileError: The stored file has a key or a value a map can't hold.
        """
        config_data = self.document(standard, source)
        if config_data is None:
            desc = f"{standard}/{source}" if source else f"{standard}/_default"
            raise FieldMapNotFoundError(f"Field map not found: '{desc}'")
        return self._parsed(config_data, self._table_name(standard, source))

    @staticmethod
    def _parsed(config_data: Any, table: str) -> FieldMap:
        try:
            return FieldMap.model_validate(config_data)
        except ValidationError as exc:
            # The deepest error names the key at fault, where a union reports each shape.
            worst = max(exc.errors(), key=lambda error: len(error["loc"]))
            loc = [str(part) for part in worst["loc"]]
            if loc[:1] == ["mappings"]:
                del loc[2:3]  # the union shape pydantic was trying, not a key in the file
            raise FieldMapFileError(
                f"field map {table}.yaml, key {'.'.join(loc) or '(the whole file)'}: {worst['msg']}"
            ) from exc

    def rule_steps(self, standard: str) -> dict[str, list[str | Renames | Values | LogSources]]:
        """How a Sigma rule's fields are renamed to *standard*, by the rule's product.

        An operator's default map that leaves ``sigma`` out takes the shipped map's.

        Raises:
            FieldMapNotFoundError: The standard has no default map.
            FieldMapFileError: A file has a key or a value a map can't hold.
        """
        if steps := self.get_map(standard).sigma:
            return steps
        table = self._table_name(standard)
        shipped = _map_files(self._shipped).get(table)
        return self._parsed(yaml_load(shipped), table).sigma if shipped else {}

    def save_map(self, field_map: FieldMap | dict[str, Any]) -> FieldMap:
        """Save a field map definition.

        Args:
            field_map: FieldMap model or dict.

        Returns:
            Validated FieldMap model.

        Raises:
            FieldMapValidationError: Validation failed.
        """
        if isinstance(field_map, dict):
            try:
                field_map = FieldMap.model_validate(field_map)
            except Exception as e:
                raise FieldMapValidationError(f"Invalid field map definition: {e}") from e

        if self._directory is None:
            raise FieldMapReadOnlyError("no operator field-map directory is configured")
        config_data = field_map.to_yaml_dict()
        table = self._table_name(field_map.standard, field_map.source)

        # Ensure subdirectory exists
        subdir = self._directory / field_map.standard
        subdir.mkdir(parents=True, exist_ok=True)

        # Write YAML
        name = field_map.source if field_map.source else DEFAULT_MAP_NAME
        yaml_path = subdir / f"{name}.yaml"
        yaml_dump(config_data, yaml_path)

        if self._store is not None:
            self._store.refresh()

        logger.info(f"Saved field map '{table}' -> {yaml_path}")
        return field_map

    def delete_map(self, standard: str, source: str | None = None) -> None:
        """Delete an operator's field map. A shipped map for the same key applies again.

        Args:
            standard: Standard name.
            source: Source name, or None for the default map.
        """
        if self._directory is None:
            raise FieldMapReadOnlyError("no operator field-map directory is configured")
        table = self._table_name(standard, source)
        name = source if source else DEFAULT_MAP_NAME
        yaml_path = self._directory / standard / f"{name}.yaml"

        if not yaml_path.exists():
            logger.warning(f"Field map file does not exist: {yaml_path}")
            return

        yaml_path.unlink()

        if self._store is not None:
            self._store.refresh()

        logger.info(f"Deleted field map '{table}'")

    def list_maps(self, standard: str | None = None) -> list[dict[str, Any]]:
        """List all field maps, optionally filtered by standard.

        Args:
            standard: Optional filter by standard name.

        Returns:
            List of field map metadata dicts.
        """
        results = []
        own = set(self._store.list_tables()) if self._store is not None else set()
        tables = own | set(_map_files(self._shipped))
        for table in sorted(tables):
            parsed_std, parsed_src = self._parse_table_name(table)
            if standard and parsed_std != standard:
                continue

            config_data = self.document(parsed_std, parsed_src)
            if config_data is None:
                continue

            try:
                fm = FieldMap.model_validate(config_data)
            except Exception:
                logger.warning(f"Failed to parse field map '{table}', skipping")
                continue

            # Resolve YAML path for modified-time
            name = parsed_src if parsed_src else DEFAULT_MAP_NAME
            updated_at = None
            if self._directory is not None:
                yaml_path = self._directory / parsed_std / f"{name}.yaml"
                try:
                    stat = yaml_path.stat()
                    updated_at = datetime.fromtimestamp(stat.st_mtime, tz=UTC).isoformat()
                except OSError:
                    updated_at = None

            results.append(
                {
                    "standard": fm.standard,
                    "source": fm.source,
                    "is_default": fm.is_default,
                    "version": fm.version,
                    "mapping_count": len(fm.mappings),
                    "updated_at": updated_at,
                }
            )

        return results

    def operator_map_exists(self, standard: str, source: str | None = None) -> bool:
        """Whether the operator's directory holds a map for the key."""
        return self.operator_document(standard, source) is not None

    # -----------------------------------------------------------------
    # Lifecycle
    # -----------------------------------------------------------------

    def close(self) -> None:
        """Stop background refresh and cleanup."""
        self._closed.set()
        if self._watcher is not None:
            self._watcher.join(timeout=5.0)
        if self._store is not None:
            self._store.stop()
