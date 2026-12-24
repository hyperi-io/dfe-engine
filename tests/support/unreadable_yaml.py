#  Project:      dfe-engine
#  File:         tests/support/unreadable_yaml.py
#  Purpose:      YAML that parses to a value Python cannot build
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Hand-edited YAML that ruamel refuses with whatever error the bad value raised."""

UNREADABLE = {
    "date": "created_at: 2026-13-45\n",
    "offset": "created_at: 2026-01-01T00:00:00+99:99\n",
    "integer": "severity: !!int x\n",
    "float": "severity: !!float x\n",
    "long number": f"severity: {'9' * 5000}\n",
    "syntax": "severity: [\n",
}
