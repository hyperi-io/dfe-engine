#  Project:      dfe-engine
#  File:         ai/sampling.py
#  Purpose:      List the keys in sampled _json rows to feed AI authoring
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""List the keys present in sampled ``_json`` rows, for the authoring AI."""

import json


def discover_json_keys(samples: list[str], *, max_keys: int = 200) -> list[str]:
    """Top-level keys present across sampled ``_json`` rows (sorted, deduped).

    Parsed in Python, so ClickHouse JSON-type quirks do not matter. Feeds the
    query-builder's available-columns list and the VRL parser's field discovery.
    """
    keys: set[str] = set()
    for sample in samples:
        try:
            obj = json.loads(sample)
        except ValueError, TypeError:
            continue
        if isinstance(obj, dict):
            keys.update(str(k) for k in obj)
            if len(keys) >= max_keys:
                break
    return sorted(keys)[:max_keys]
