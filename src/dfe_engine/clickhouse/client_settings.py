#  Project:      dfe-engine
#  File:         clickhouse/client_settings.py
#  Purpose:      Settings every ClickHouse client the engine opens sends
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Settings each of the engine's ClickHouse clients sends with every statement."""

from typing import Final

__all__ = ["JSON_DATES_AS_TEXT"]

JSON_DATES_AS_TEXT: Final[dict[str, int]] = {
    "input_format_try_infer_dates": 0,
    "input_format_try_infer_datetimes": 0,
}
"""Keep a date inside JSON as the text that was sent.

With inference on, ClickHouse stores it as a date, and a ``:String`` read of that
path then finds nothing. The driver sets ``date_time_input_format`` itself, so the
server's default never reaches the engine.
"""
