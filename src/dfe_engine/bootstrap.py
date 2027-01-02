#  Project:      dfe-engine
#  File:         bootstrap.py
#  Purpose:      Ensure schemas/config directories exist and seed schemas once
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Ensure the schemas and config storage directories exist, seeding schemas once.

Schemas are seeded from the image-baked ``dfe-schemas`` tree when the schemas directory's ``.seeded`` marker is absent or names a different engine version, so an upgrade refreshes the shipped defaults over a tree an older image seeded while leaving files the deployment added. Config is only ensured to exist. The config directory falls back to a baked default when unset. The schemas directory is bootstrapped only when configured (the container image sets ``DFE_ENGINE_SCHEMAS_DIR``), so an unconfigured schemas directory is skipped rather than forced onto an absolute default path. Both directories are expected to sit on a persistent volume.
"""

import os
import shutil
from pathlib import Path

from scalo.logger import logger

from dfe_engine import __version__
from dfe_engine.schema.schema_loader import DEFAULT_SCHEMAS_SEED_DIR, SEED_DIR_ENV_VAR
from dfe_engine.schema_cache import clear_schema_caches
from dfe_engine.settings import DFESettings

DEFAULT_CONFIG_DIR = "/app/config"
SEED_MARKER_NAME = ".seeded"

SEED_SKIPPED = frozenset({".git", "catalogue"})
"""Seed entries the schemas directory never takes: git metadata, and the source catalogue the engine reads from its installed package."""


def _seed_stamp() -> str:
    """Identify the shipped tree, so a marker written by another version re-seeds."""
    return f"dfe-engine {__version__}"


def _copy_seed(*, schemas_dir: Path, seed_dir: Path) -> bool:
    """Copy every entry from the seed directory into the schemas directory, bar the ones it never takes.

    Returns:
        Whether every entry was copied. One that can't be is logged, and the others are still copied.
    """
    copied = True
    for entry in sorted(seed_dir.iterdir()):
        if entry.name in SEED_SKIPPED:
            continue
        destination = schemas_dir / entry.name
        try:
            if entry.is_dir():
                shutil.copytree(dirs_exist_ok=True, dst=destination, src=entry)
            else:
                shutil.copy2(dst=destination, src=entry)
        except OSError as exc:
            copied = False
            logger.error(
                "a schema seed entry can't be copied, so the next start seeds again",
                path=str(destination),
                error=str(exc),
            )
    return copied


def _ensure_dir(*, path: Path) -> None:
    """Create the directory and any missing parents. A no-op if it already exists."""
    path.mkdir(exist_ok=True, parents=True)


def _resolve_dir(*, configured: str, default: str) -> Path:
    """Return the configured directory, or the baked default when it is unset."""
    resolved = (configured) or (default)
    return Path(resolved)


def pending_seed(settings: DFESettings) -> Path | None:
    """The seed tree :func:`ensure_storage` would copy at the next start, or None."""
    if not settings.schemas.schemas_dir:
        return None
    seed_dir = _seed_dir()
    seeded_by = _seeded_by(Path(settings.schemas.schemas_dir))
    return seed_dir if seeded_by != _seed_stamp() and seed_dir.is_dir() else None


def _seed_dir() -> Path:
    """The image's seed tree."""
    return Path(os.environ.get(SEED_DIR_ENV_VAR, "").strip() or DEFAULT_SCHEMAS_SEED_DIR)


def _seeded_by(schemas_dir: Path) -> str:
    """The stamp of the engine that last seeded *schemas_dir*, or empty where nothing readable says."""
    marker = schemas_dir / SEED_MARKER_NAME
    try:
        return marker.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning(
            "the schema seed marker can't be read", path=str(marker), error=type(exc).__name__
        )
        return ""


def ensure_storage(*, settings: DFESettings) -> None:
    """Ensure the config directory exists and, when configured, seed schemas on first run.

    The config directory is filled with its baked default when unset. The schemas directory is bootstrapped only when ``schemas.schemas_dir`` is set. When it is unset the schemas bootstrap is skipped entirely, so the downstream registry bootstrap (which is itself gated on a configured directory) simply observes no schemas rather than an invented absolute default path.
    """
    config_dir = _resolve_dir(configured=settings.config_dir, default=DEFAULT_CONFIG_DIR)
    _ensure_dir(path=config_dir)
    settings.config_dir = str(config_dir)

    if not (settings.schemas.schemas_dir):
        logger.info("Schemas directory not configured; skipping schema storage bootstrap")
        return

    schemas_dir = Path(settings.schemas.schemas_dir)
    seed_dir = _seed_dir()

    _ensure_dir(path=schemas_dir)
    settings.schemas.schemas_dir = str(schemas_dir)

    stamp = _seed_stamp()
    seeded_by = _seeded_by(schemas_dir)
    if seeded_by == stamp:
        logger.info(f"Schemas already seeded by {stamp!r}; skipping")
        return
    if not (seed_dir.is_dir()):
        logger.warning(f"Schema seed {str(seed_dir)!r} not found; leaving schemas dir empty")
        return

    copied = _copy_seed(schemas_dir=schemas_dir, seed_dir=seed_dir)
    # Anything read before this seed came from the old tree.
    clear_schema_caches()
    if not copied:
        return
    marker = schemas_dir / SEED_MARKER_NAME
    try:
        marker.write_text(f"{stamp}\n")
    except OSError as exc:
        logger.error(
            "the schema seed marker can't be written, so the next start seeds again",
            path=str(marker),
            error=type(exc).__name__,
        )
    if seeded_by:
        logger.info(f"Re-seeded schemas over a tree seeded by {seeded_by!r}; now {stamp!r}")
        return
    logger.info(f"Seeded schemas from {str(seed_dir)!r} into {str(schemas_dir)!r}")
