#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_thread_switch.py
#  Purpose:      The API runs on the thread switch interval its settings give
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A request shares the interpreter with rule passes that compute for seconds."""

import sys

from fastapi.testclient import TestClient

from dfe_engine.settings import DFESettings


def test_startup_sets_the_thread_switch_interval(
    api_settings: DFESettings, request, monkeypatch
) -> None:
    before = sys.getswitchinterval()
    monkeypatch.setattr(api_settings.api, "thread_switch_seconds", 0.002)
    try:
        client: TestClient = request.getfixturevalue("client")
        assert client.get("/livez").status_code == 200
        assert round(sys.getswitchinterval(), 6) == 0.002
    finally:
        sys.setswitchinterval(before)
