#  Project:      dfe-engine
#  File:         tests/unit/test_entry_point_logging.py
#  Purpose:      Every process the engine starts logs through scalo's logger
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Each entry point sets up logging before its first line, so fields print and secrets don't.

Loguru's default sink prints the message alone. Each case runs a fresh interpreter,
starts one entry point and logs from the first thing it does after its logger setup.
"""

import subprocess
import sys
from pathlib import Path

import pytest

import dfe_engine

_SCRIPTS = Path(__file__).parents[2] / "scripts"
_PROBE = "entry-point-probe"
_FIELD = "reached-7f3a"
_SECRET = "hunter2-7f3a"

_CHILD = """
import sys
from scalo.logger import logger
import {module} as entry


def probe(*_args, **_kwargs):
    logger.warning("{probe}", field="{field}", password="{secret}")
    raise SystemExit(0)


{patch}
sys.argv = {argv!r}
entry.{main}()
"""


@pytest.mark.parametrize(
    ("module", "main", "patch", "argv"),
    [
        (
            "dfe_engine.api",
            "run_dev_server",
            "import scalo.cli.app\nscalo.cli.app._run_check_config = probe",
            ["dfe-engine", "run"],
        ),
        ("dfe_engine.cli.auto.main", "main", "entry.build_cli = probe", ["dfe"]),
        (
            "dfe_engine.hunts.runner_cli",
            "main",
            "entry.load_settings = probe",
            ["dfe-hunt-runner", "run"],
        ),
        (
            "dfe_engine.hunts.runner_cli",
            "main",
            "entry.load_settings = probe",
            ["dfe-hunt-runner", "materialise"],
        ),
        ("dfe_engine.keda_shim.cli", "main", "entry.load_settings = probe", ["dfe-keda-shim"]),
        ("generate_openapi", "main", "entry.product_app = probe", ["generate_openapi.py"]),
        ("route_map", "main", "entry._product = probe", ["route_map.py"]),
    ],
    ids=["api", "cli", "hunt-run", "hunt-materialise", "keda-shim", "openapi", "route-map"],
)
def test_a_field_reaches_the_output_and_a_secret_does_not(tmp_path, module, main, patch, argv):
    child = _CHILD.format(
        module=module,
        main=main,
        patch=patch,
        argv=argv,
        probe=_PROBE,
        field=_FIELD,
        secret=_SECRET,
    )
    # A minimal environment, so nothing from the developer's shell reaches the child.
    env = {
        "HOME": str(tmp_path),
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": f"{Path(dfe_engine.__file__).parents[1]}:{_SCRIPTS}",
        "OTEL_SDK_DISABLED": "true",
        "DFE_ENGINE_ENV": "test",
        "DFE_ENGINE_AUTH_ENABLED": "false",
    }

    proc = subprocess.run(
        [sys.executable, "-c", child],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr
    (line,) = [line for line in proc.stderr.splitlines() if _PROBE in line]
    assert _FIELD in line
    assert _SECRET not in proc.stderr
