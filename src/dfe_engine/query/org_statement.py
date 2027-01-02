#  Project:      dfe-engine
#  File:         query/org_statement.py
#  Purpose:      Which statements direct SQL refuses before ClickHouse sees them
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Which direct SQL needs a group that covers the whole platform, and what nobody may run.

``EXPLAIN``, ``SAMPLE``, a setting, ``system.tables`` and a row's place in its table describe
whole tables, and no ClickHouse grant withholds them.
"""

import re
from collections.abc import Sequence

from sqlglot.tokens import Token, TokenType

from dfe_engine.clickhouse.function_guard import (
    TABLE_FUNCTIONS,
    CallNotPermittedError,
    UnreadableSqlError,
    read_tokens,
    refuse_calls_to_another_service,
)

_SUBJECT = "direct SQL"
_SIZED_TABLES = frozenset({"tables", "columns"})
# Virtual columns that count rows, granules, blocks or parts over every org's rows.
_ROW_PLACES = frozenset(
    {
        "_block_number",
        "_block_offset",
        "_part",
        "_part_data_version",
        "_part_granule_offset",
        "_part_index",
        "_part_offset",
        "_part_starting_offset",
        "_sample_factor",
    }
)
# Table functions that read no stored table, or read the one query inside them.
_MAKES_ROWS = frozenset(
    {
        "generate_series",
        "generaterandom",
        "generateseries",
        "null",
        "numbers",
        "numbers_mt",
        "primes",
        "values",
        "view",
        "zeros",
        "zeros_mt",
    }
)
# The engine's own record of who ran a statement, and how ClickHouse writes its answer.
_ENGINE_SETS = frozenset({"http_write_exception_in_output_format", "log_comment", "output_format"})
# What can follow a column named settings, and never the word that opens a list of them.
_AFTER_A_COLUMN = frozenset(
    {
        TokenType.ALIAS,
        TokenType.COMMA,
        TokenType.DOT,
        TokenType.EQ,
        TokenType.FROM,
        TokenType.L_BRACKET,
        TokenType.R_PAREN,
    }
)
# Any SQL this misses holds nothing refused_for_all looks for.
_WORTH_READING = re.compile(
    "|".join((r"\\", r"\bai\w", "generateSerialID", *sorted(_ENGINE_SETS))), re.IGNORECASE
)
_PLATFORM = "needs a group that covers the whole platform"


def platform_only(sql: str) -> str | None:
    """Say why *sql* needs a platform-wide group, or None when a one-org group may run it.

    Args:
        sql: The caller's statement.

    Returns:
        The refusal, which says what to write instead. SQL whose tokens ClickHouse may
        read another way is refused too.

    Raises:
        UnreadableSqlError: When *sql* has no tokens to read, as with a quote left open.
    """
    try:
        tokens = read_tokens(sql, subject=_SUBJECT)
    except UnreadableSqlError:
        raise
    except CallNotPermittedError as exc:
        return str(exc)
    for index, token in enumerate(tokens):
        refusal = _refusal(sql, tokens, index, token)
        if refusal is not None:
            return refusal
    return None


def refuse_for_all(sql: str) -> None:
    """Raise for a call that leaves ClickHouse, which its ``readonly`` lets through.

    Args:
        sql: The caller's statement.

    Raises:
        CallNotPermittedError: Naming the call, or when *sql* may hold one and can't be
            read for certain.
    """
    if _WORTH_READING.search(sql):
        refuse_calls_to_another_service(read_tokens(sql, subject=_SUBJECT), subject=_SUBJECT)


def reserved_setting(sql: str) -> str | None:
    """Say which setting *sql* holds that the engine alone sets, or None.

    Args:
        sql: The caller's statement.

    Returns:
        The refusal, which says what to leave out.

    Raises:
        CallNotPermittedError: When *sql* may set it and can't be read for certain.
    """
    if not _WORTH_READING.search(sql):
        return None
    tokens = read_tokens(sql, subject=_SUBJECT)
    listed = False
    for index, token in enumerate(tokens):
        opened = _opens_settings(tokens, index - 1)
        listed = listed or opened
        if not (opened or (listed and _kind(tokens, index - 1) is TokenType.COMMA)):
            continue
        if token.token_type is TokenType.IDENTIFIER and "\\" in _written(sql, token):
            return f"{_SUBJECT} may not use an escape in a setting's name: write the name itself"
        if token.text in _ENGINE_SETS:
            return (
                f"the engine sets {token.text} itself: leave it out, or put a column of that "
                "name in brackets"
            )
    return None


def _opens_settings(tokens: Sequence[Token], index: int) -> bool:
    """Whether the word at *index* opens a list of settings, and is no column's name."""
    if _kind(tokens, index) not in (TokenType.SET, TokenType.SETTINGS):
        return False
    following = _kind(tokens, index + 1)
    return following is not None and following not in _AFTER_A_COLUMN


def _refusal(sql: str, tokens: Sequence[Token], index: int, token: Token) -> str | None:
    """Why the name at *index* needs a platform-wide group, or None."""
    if token.token_type is TokenType.STRING:
        return None
    quoted = token.token_type is TokenType.IDENTIFIER
    if quoted and "\\" in _written(sql, token):
        return f"{_SUBJECT} may not use an escape in a quoted name: write the name itself"
    name = token.text.lower()
    if name in _ROW_PLACES:
        return f"{name} {_PLATFORM}: it counts rows of every org"
    previous = _kind(tokens, index - 1)
    if previous is TokenType.DOT:
        return None
    if name == "identifier" and previous is TokenType.COLON:
        return f"an Identifier parameter {_PLATFORM}: write the name in the statement"
    clause = None if quoted else _clause_refusal(tokens, index)
    return clause or _table_refusal(tokens, index, name)


def _clause_refusal(tokens: Sequence[Token], index: int) -> str | None:
    """Why the clause that opens at *index* needs a platform-wide group, or None."""
    word, kind = tokens[index].text.upper(), tokens[index].token_type
    if word == "EXPLAIN":
        return f"EXPLAIN {_PLATFORM}: run the statement itself, or quote a column of that name"
    if _opens_settings(tokens, index):
        return (
            f"{word} {_PLATFORM}: leave it out, as the group's tier sets the limits, or quote "
            "a column of that name"
        )
    if kind is TokenType.TABLE_SAMPLE and _kind(tokens, index + 1) is TokenType.NUMBER:
        return f"SAMPLE {_PLATFORM}: it counts rows of every org"
    opens = _kind(tokens, index - 1) in (None, TokenType.L_PAREN)
    if kind is TokenType.SHOW and opens:
        if any(token.token_type is TokenType.WHERE for token in tokens[index:]):
            return f"SHOW with a WHERE {_PLATFORM}: use LIKE"
    return None


def _table_refusal(tokens: Sequence[Token], index: int, name: str) -> str | None:
    """Why the table or table function at *index* needs a platform-wide group, or None."""
    following = _kind(tokens, index + 1)
    if following is TokenType.DOT:
        table = tokens[index + 2].text.lower() if index + 2 < len(tokens) else ""
        sized = name == "system" and table in _SIZED_TABLES
        if sized or name == "information_schema":
            return (
                f"{name}.{table} {_PLATFORM}: SHOW TABLES and DESCRIBE TABLE give names and types"
            )
    if following is TokenType.L_PAREN and name in TABLE_FUNCTIONS - _MAKES_ROWS:
        return f"{tokens[index].text}() {_PLATFORM}: name the table itself"
    return None


def _kind(tokens: Sequence[Token], index: int) -> TokenType | None:
    return tokens[index].token_type if 0 <= index < len(tokens) else None


def _written(sql: str, token: Token) -> str:
    """The token as the caller wrote it, before sqlglot reads its escapes."""
    return sql[token.start : token.end + 1]
