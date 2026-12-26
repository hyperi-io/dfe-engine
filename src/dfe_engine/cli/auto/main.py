#  Project:      dfe-engine
#  File:         cli/auto/main.py
#  Purpose:      Console-script entry point for the generated `dfe` CLI
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""``dfe`` console-script entry point (``[project.scripts] dfe``)."""

import os

from scalo.logger import setup

from .app import build_cli


def main() -> None:
    """Set up logging, build the command tree and dispatch.

    Without ``setup()`` loguru prints a message with no keyword field and scrubs nothing.
    ``./.env`` is not loaded: a command takes its target from its profile and the shell.
    """
    setup(
        level=os.environ.get("LOG_LEVEL"),
        log_format=os.environ.get("LOG_FORMAT"),
        otel_tracing=False,
    )
    build_cli().main()


if __name__ == "__main__":
    main()
