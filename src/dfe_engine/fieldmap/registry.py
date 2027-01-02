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

import copy
import hashlib
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from pydantic import ValidationError
from scalo.config import DirectoryConfigStore
from scalo.logger import logger

from dfe_engine.derived_files import DerivedFiles
from dfe_engine.fieldmap.models import DEFAULT_MAP_NAME, FieldMap, LogSources, Renames, Values
from dfe_engine.source.models import STANDARD_NAME_PATTERN
from dfe_engine.yaml_utils import yaml_dump, yaml_load_bytes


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
        for path in sorted(directory.glob("*/*"))
        if path.suffix in (".yaml", ".yml") and STANDARD_NAME_PATTERN.match(path.parent.name)
    }


def require_known_default_standard(
    standard: str, field_maps_directory: str | Path, *, seed: Path | None = None
) -> None:
    """Refuse a default standard no map file exists for.

    Args:
        standard: The configured default.
        field_maps_directory: The operator's maps, or empty.
        seed: A dfe-schemas tree the next start copies in, whose maps count too.

    Raises:
        ValueError: The standard is unknown. The message lists the known ones.
    """
    from dfe_engine.schema.schema_loader import REGISTRIES_SUBDIR

    known = known_standards(field_maps_directory)
    if seed is not None:
        seeded = _map_files(seed / REGISTRIES_SUBDIR / "field-maps")
        known |= {table.split("/", 1)[0] for table in seeded}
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
        # The shipped files' parses, which no caller is handed to change.
        self._kept = DerivedFiles()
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
        # One look at a time, so no write returns while another's listeners still run.
        self._checking = threading.Lock()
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
        """Call *listener* when a map file of either layer changes, whoever changed it.

        Looked at every ``refresh_interval``, so an edit to a file, a sync and a
        write on a replica sharing a directory all reach it.
        """
        self._loaded = self._digest()
        if self._store is not None:
            self._store.refresh()
        self._listeners.append(listener)
        if self._watcher is None and self._refresh_interval > 0:
            self._watcher = threading.Thread(
                target=self._watch, name="field-map-watch", daemon=True
            )
            self._watcher.start()

    def check_for_change(self) -> bool:
        """Read the maps again and tell the listeners if a file differs from the last look."""
        with self._checking:
            # Taken before the read, so a change in between is seen at the next look.
            loaded = self._digest()
            if self._store is not None:
                self._store.refresh()
            if loaded == self._loaded:
                return False
            for listener in self._listeners:
                listener()
            self._loaded = loaded
            return True

    def _digest(self) -> str:
        """A hash of the bytes of every map file, so no content of one can stop it."""
        own: list[tuple[str, Path]] = []
        if self._directory is not None:
            # The store reads ``.yml`` too.
            found = sorted(self._directory.glob("**/*.y*ml"))
            own = [(path.relative_to(self._directory).as_posix(), path) for path in found]
        digest = hashlib.sha256()
        for layer in (list(_map_files(self._shipped).items()), own):
            for name, path in layer:
                try:
                    raw = path.read_bytes()
                except OSError:
                    raw = b""
                entry = f"{name}\0{len(raw)}\0".encode("utf-8", "surrogateescape")
                digest.update(entry + raw)
            digest.update(b"\0")
        return digest.hexdigest()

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
        table = self._table_name(standard, source)
        return copy.deepcopy(self._of_shipped("document", table, yaml_load_bytes))

    def operator_document(self, standard: str, source: str | None = None) -> dict[str, Any] | None:
        """The operator's own map document, or None when the key has none."""
        if self._store is None:
            return None
        return self._store.get(self._table_name(standard, source))

    def operator_map(self, standard: str, source: str | None = None) -> FieldMap | None:
        """The operator's own map, or None where they hold none.

        Raises:
            FieldMapFileError: Their file can't be read, or can't be held as a map.
        """
        own = self.operator_document(standard, source)
        if own is None and self._has_own_file(standard, source):
            # A write the store has yet to read, else a file it can't.
            cast("DirectoryConfigStore", self._store).refresh()
            own = self.operator_document(standard, source)
            if own is None and self._has_own_file(standard, source):
                raise FieldMapFileError(
                    f"field map {self._table_name(standard, source)}.yaml can't be read as a "
                    "YAML mapping"
                )
        if own is None:
            return None
        return self._parsed(own, self._table_name(standard, source))

    def _has_own_file(self, standard: str, source: str | None) -> bool:
        if self._directory is None:
            return False
        name = source if source else DEFAULT_MAP_NAME
        return any((self._directory / standard / f"{name}{s}").is_file() for s in (".yaml", ".yml"))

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
        return self._in_force(standard, source).model_copy(deep=True)

    def _in_force(self, standard: str, source: str | None = None) -> FieldMap:
        """:meth:`get_map` without the copy, so nothing may change what it returns."""
        found = self.operator_map(standard, source) or self._shipped_map(
            self._table_name(standard, source)
        )
        if found is None:
            desc = f"{standard}/{source}" if source else f"{standard}/_default"
            raise FieldMapNotFoundError(f"Field map not found: '{desc}'")
        return found

    def _shipped_map(self, table: str) -> FieldMap | None:
        def derive(raw: bytes, name: str) -> FieldMap | None:
            data = yaml_load_bytes(raw, name)
            return None if data is None else self._parsed(data, table)

        return self._of_shipped("map", table, derive)

    def _of_shipped[T](self, kind: str, table: str, derive: Callable[[bytes, str], T]) -> T | None:
        """What *derive* makes of the shipped file of *table*, kept while its bytes hold."""
        path = _map_files(self._shipped).get(table)
        if path is None:
            return None
        found = self._kept.values(
            (kind, table),
            [(table, path.read_bytes())],
            lambda _, raw: derive(raw, str(path)),
        )
        return cast("T", found[table])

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
        steps = self._in_force(standard).sigma
        if not steps and (shipped := self._shipped_map(self._table_name(standard))):
            steps = shipped.sigma
        return {product: list(held) for product, held in steps.items()}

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

        self._refresh()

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
        # The store reads either suffix, so a delete takes both.
        paths = [self._directory / standard / f"{name}{end}" for end in (".yaml", ".yml")]
        found = [path for path in paths if path.is_file()]

        if not found:
            logger.warning(f"Field map file does not exist: {paths[0]}")
            return

        for path in found:
            path.unlink()

        self._refresh()

        logger.info(f"Deleted field map '{table}'")

    def _refresh(self) -> None:
        """Read a write back and tell the listeners, whose kept answers it makes stale."""
        try:
            self.check_for_change()
        except Exception as exc:  # the file is written, so the write has succeeded
            logger.warning("field map change not checked", error=str(exc))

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

            try:
                config_data = self.document(parsed_std, parsed_src)
                if config_data is None:
                    continue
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
