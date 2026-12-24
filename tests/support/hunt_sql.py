#  Project:      dfe-engine
#  File:         tests/support/hunt_sql.py
#  Purpose:      The subquery every hunt read runs its rule in, spelt out for the unit tests
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The text a hunt's INSERT, count and preview must read their rows through."""

from collections.abc import Sequence

from dfe_engine.hunts.hunt_output import row_alias


def matched_rows(source: str, columns: Sequence[str], conditions: Sequence[str], where: str) -> str:
    """The subquery over ``source``, from its first line to its closing bracket.

    Args:
        source: The quoted source table.
        columns: The columns the outer SELECT reads.
        conditions: The engine's own conditions in order, each before its row alias:
            ``.`_org_id` ...`` is written on the alias, and a placeholder is left alone.
        where: The rule.
    """
    row = row_alias(where)
    name = row.strip("`")
    held = " AND ".join(f"{row}{c}" if c.startswith(".") else c for c in conditions)
    renamed = ", ".join(f"`{name} {column}` AS `{column}`" for column in columns)
    copied = ", ".join(f"{row}.`{column}` AS `{name} {column}`" for column in columns)
    return (
        f"    SELECT {renamed}\n"
        "    FROM (\n"
        f"    SELECT {copied}\n"
        f"    FROM {source} AS {row}\n"
        f"    WHERE {held} AND (\n{where}\n    )\n"
        "    )\n"
        ")"
    )
