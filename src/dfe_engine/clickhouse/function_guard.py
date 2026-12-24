#  Project:      dfe-engine
#  File:         clickhouse/function_guard.py
#  Purpose:      Refuse caller SQL that calls a ClickHouse function reading outside the row
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""THE one list of ClickHouse calls caller-supplied SQL may not make.

A caller writes SQL in three places: a sampler filter, a detection rule's
condition, and a schema column's default expression. Each is spliced into a
statement the engine runs against ClickHouse as a user that may read anything,
so a call such as ``url()`` turns a filter into an outbound HTTP request
carrying the row, and ``s3()`` or an ``ai*`` call does the same to another
service. ClickHouse's ``readonly=1`` refuses ``url()`` but not an ``ai*`` call,
and a statement that must write cannot set it at all, so the refusal has to
happen before the SQL is sent.

Three families, each its own refusal:

* a table function, a dictionary reader, or a scalar that reads a Join table or
  another table's schema -- it reads outside the row;
* the function forms of ``IN`` (``in``, ``globalIn``, ``notIn`` and the rest),
  each of which resolves a name in its second argument as a table;
* a call that posts its arguments to another service (``ai*``) or writes a
  counter to Keeper (``generateSerialID``).

The check reads the text that will run: every name directly followed by ``(``
is looked up, so a quoted call name is caught as well as a bare one.

The ``IN`` operator's keyword is also followed by ``(``. It is left alone when
the token before it, past ``NOT`` and ``GLOBAL``, can end an operand: a name, a
literal, a closing bracket, or a keyword sqlglot also accepts as a name. Any
other token puts the ``in(`` where an operand starts, and it is refused as the
call. ``CASE``, ``DIV``, ``INTERVAL``, ``LIKE``, ``LIMIT``, ``MOD`` and ``OFFSET``
are words sqlglot accepts as a name that ClickHouse 26.9.4 reads an operand
after, as in ``a MOD in(b, t)``, so they count as starting one, and a column
with one of those names must be backtick-quoted before ``IN``. Any other keyword
sqlglot accepts as a name, such as ``END`` or ``SETTINGS``, is read as ending an
operand, and ClickHouse 26.9.4 refuses ``x END in(...)`` and its like as a
syntax error.

The check holds only while sqlglot and ClickHouse split the text into the same
tokens, so :func:`tokenize` refuses text the two may split differently. Every path
that takes caller SQL reads its tokens there.
"""

import itertools
import re
from collections.abc import Sequence
from typing import ClassVar

from sqlglot.dialects.clickhouse import ClickHouse
from sqlglot.dialects.dialect import Dialect
from sqlglot.errors import SqlglotError
from sqlglot.tokens import Token, TokenType

_CLICKHOUSE = Dialect.get_or_raise("clickhouse")


class _CallerTokenizer(ClickHouse.Tokenizer):
    """ClickHouse's tokens, with a statement word such as SHOW read as any other word."""

    COMMANDS: ClassVar[set[TokenType]] = set()  # noqa: V107


# Text sqlglot and ClickHouse 26.8 and 26.10 split into the same tokens. A match ends at
# the first character the two may read differently.
_READ_ALIKE = re.compile(
    r"""
    (?: [\t\n\r !%&()*+,:;<=>?@\[\]^|}~]
      # ClickHouse reads no escape in a hex or binary literal, x'4a' or b'01'.
      | [xXbB] ' [0-9A-Fa-f]*+ ' (?!')
      | (?! [xXbB] ' ) [A-Za-z_] \w*+
      | 0 (?: [xX][0-9A-Fa-f]++ | [bB][01]++ ) (?![\w.])
      | \d++ (?:_\d++)*+ (?: \. (?:\d++ (?:_\d++)*+ )?+ )?+ (?:[eE][+-]?\d++)?+ (?![\w.])
      | \. \d++ (?:_\d++)*+ (?:[eE][+-]?\d++)?+ (?![\w.])
      # A path segment, which may start with a digit, as in _json.4xx.
      | (?<= [\w)\]"`] ) \. (?: (?! \d++ [eE][+-] | [xXbB] ' ) \w++ )?+
      | --[^\n]*+
      | -(?!\|-)
      | \{(?!\{[-+]|[%#])
      | /\* (?: (?!/\*|\*/) . )*+ \*/
      | /(?![/*])
      | \#[ !][^\n]*+
      | ' (?: [^'\\] | \\. | '' )*+ '
      | " (?: [^"\\] | \\. | "" )*+ "
      | ` (?: [^`\\] | \\. | `` )*+ `
    )*+
    """,
    re.VERBOSE | re.DOTALL | re.ASCII,
)

# What to write in place of a character that ends _READ_ALIKE.
_PLAIN_FORMS = {
    "$": "put a name or text holding it in plain quotes",
    "/": "write a comment as -- to the end of the line, or as /* */ with no comment inside it",
    "#": "write a comment as -- to the end of the line",
    ".": "write a number with a digit before its point, and a path with no space in it",
    "-": "put a space after it",
    "{": "write a template's value in place of its braces",
    "\\": "put text holding it in plain quotes",
}


class CallNotPermittedError(ValueError):
    """Caller SQL calls a function that reads outside the row or calls out."""


# ClickHouse 26.10.2 table functions, bar format and fuzzQuery, whose scalars read only their args.
TABLE_FUNCTIONS = frozenset(
    {
        "arrowflight",
        "azureblobstorage",
        "azureblobstoragecluster",
        "bigquery",
        "cluster",
        "clusterallreplicas",
        "cosn",
        "deltalake",
        "deltalakeazure",
        "deltalakeazurecluster",
        "deltalakecluster",
        "deltalakelocal",
        "deltalakes3",
        "deltalakes3cluster",
        "dictionary",
        "elasticsearch",
        "eval",
        "executable",
        "file",
        "filecluster",
        "filesystem",
        "fuzzjson",
        "gcs",
        "generate_series",
        "generaterandom",
        "generateseries",
        "hdfs",
        "hdfscluster",
        "hive",
        "hudi",
        "hudicluster",
        "iceberg",
        "icebergazure",
        "icebergazurecluster",
        "icebergcluster",
        "iceberghdfs",
        "iceberghdfscluster",
        "iceberglocal",
        "iceberglocalcluster",
        "icebergs3",
        "icebergs3cluster",
        "input",
        "jdbc",
        "loop",
        "merge",
        "mergetreeanalyzeindexes",
        "mergetreeanalyzeindexesuuid",
        "mergetreecodecblockcounts",
        "mergetreeindex",
        "mergetreeprojection",
        "mergetreetextindex",
        "mongodb",
        "mysql",
        "null",
        "numbers",
        "numbers_mt",
        "obfuscate",
        "odbc",
        "oss",
        "paimon",
        "paimonazure",
        "paimonazurecluster",
        "paimoncluster",
        "paimonhdfs",
        "paimonhdfscluster",
        "paimonlocal",
        "paimons3",
        "paimons3cluster",
        "postgresql",
        "primes",
        "prometheusquery",
        "prometheusqueryrange",
        "redis",
        "remote",
        "remotesecure",
        "s3",
        "s3cluster",
        "sqlite",
        "sqlstandardvalues",
        "timeseriesdata",
        "timeseriesmetricfamilies",
        "timeseriesmetrics",
        "timeseriessamples",
        "timeseriesselector",
        "timeseriestags",
        "timeseriestimeranges",
        "traceview",
        "url",
        "urlcluster",
        "values",
        "view",
        "viewexplain",
        "viewifpermitted",
        "ytsaurus",
        "zeros",
        "zeros_mt",
    }
)

# Scalars that read a Join table, another table's schema, or a dictionary by a model name.
OUTSIDE_READERS = frozenset(
    {
        "hascolumnintable",
        "joinget",
        "joingetornull",
        "naivebayesclassifier",
        "naivebayesclassifierwithallprobs",
        "naivebayesclassifierwithprob",
    }
)
# dict* read external dictionaries and region* the embedded ones.
DICTIONARY_READER_PREFIXES = ("dict", "region")

# generateSerialID writes a counter named by its argument to Keeper.
REMOTE_CALLERS = frozenset({"generateserialid"})
# ai* post their arguments to an LLM provider, and readonly=1 does not stop them.
REMOTE_CALLER_PREFIXES = ("ai",)

# The function forms of IN, each of which resolves a name in its second argument as a table.
IN_FUNCTION = re.compile(r"(global)?(not)?(null)?in(ignoreset)?", re.IGNORECASE)

# Keywords sqlglot accepts as a name that ClickHouse 26.9.4 reads an in() call after, as in CASE in(a, t).
_EXPRESSION_LEADS = frozenset(
    {
        TokenType.CASE,
        TokenType.DIV,
        TokenType.INTERVAL,
        TokenType.LIKE,
        TokenType.LIMIT,
        TokenType.OFFSET,
    }
)

# Infix operator words sqlglot tokenises as a plain name, as in a MOD in(b, t).
_EXPRESSION_LEAD_WORDS = frozenset({"mod"})

# Tokens an operand ends with, so an IN keyword after one is the operator, not an in() call.
# sqlglot counts IN itself as a name, but the IN operator never ends one: x IN in(a, t) is a call.
_OPERAND_ENDS = (
    (
        frozenset(_CLICKHOUSE.parser_class.ID_VAR_TOKENS)
        | {
            TokenType.BIT_STRING,
            TokenType.BYTE_STRING,
            TokenType.HEREDOC_STRING,
            TokenType.HEX_STRING,
            TokenType.NATIONAL_STRING,
            TokenType.NUMBER,
            TokenType.RAW_STRING,
            TokenType.R_BRACE,
            TokenType.R_BRACKET,
            TokenType.R_PAREN,
            TokenType.STRING,
            TokenType.UNICODE_STRING,
            # Statement words ClickHouse reads as a column before IN.
            TokenType.ALTER,
            TokenType.CREATE,
            TokenType.DROP,
            TokenType.FETCH,
            TokenType.GRANT,
            TokenType.REVOKE,
        }
    )
    - _EXPRESSION_LEADS
    - {TokenType.IN}
)

# Words between an operand and the IN operator: x NOT IN (...), x GLOBAL IN (...).
_IN_MODIFIERS = frozenset({TokenType.GLOBAL, TokenType.NOT})

# Words that follow an operand and don't name it: operators, and the words inside a CASE,
# a lookup, a column modifier, or a call such as overlay(x PLACING y FROM 1).
_FOLLOW_AN_OPERAND = frozenset(
    {
        *("and", "at", "between", "div", "global", "ilike", "in", "is", "like", "mod", "not"),
        *("or", "regexp", "else", "end", "then", "when", "apply", "except", "replace"),
        *("for", "from", "placing", "where", "zone"),
    }
)
_BEFORE_AN_OPERAND = _FOLLOW_AN_OPERAND - {"end"} | {"both", "leading", "trailing"}

_INTERVAL_UNITS = frozenset(
    {
        "day",
        "hour",
        "microsecond",
        "millisecond",
        "minute",
        "month",
        "nanosecond",
        "quarter",
        "second",
        "week",
        "year",
    }
)

# Calls written with FROM between their arguments, as in extract(day FROM ts).
_CALLS_TAKING_FROM = frozenset({"extract", "overlay", "substring", "trim"})

# ClickHouse's array* and map* functions take another function by its name alone, as in
# arrayMap(lower, names), and so does the APPLY column modifier. Names keep their case.
_HIGHER_ORDER = re.compile(r"(?:array|map)[A-Z]\w*")
_REFUSED_BY_NAME = re.compile(
    r"file|dict(?:Get|Has|Is)\w*|region(?:To|In|Hierarchy)\w*|joinGet\w*|hasColumnInTable"
    r"|naiveBayes\w*|(?:ai|AI)[A-Z]\w*|generateSerialID"
)

_NAME_TOKENS = frozenset({TokenType.VAR, TokenType.IDENTIFIER, TokenType.DOT})
_LITERAL_TOKENS = frozenset(
    {TokenType.STRING, TokenType.NUMBER, TokenType.HEX_STRING, TokenType.BIT_STRING}
)

_OPENING = frozenset({TokenType.L_PAREN, TokenType.L_BRACKET, TokenType.L_BRACE})
_CLOSING = frozenset({TokenType.R_PAREN, TokenType.R_BRACKET, TokenType.R_BRACE})


def _leads_an_expression(token: Token) -> bool:
    """Whether ClickHouse reads an operand after this token, so a following in( is a call."""
    if token.token_type in _EXPRESSION_LEADS:
        return True
    return token.token_type is TokenType.VAR and token.text.lower() in _EXPRESSION_LEAD_WORDS


def reads_outside_the_row(function_name: str) -> bool:
    """Whether a call by this name reads a table, file, dictionary or Join table."""
    name = function_name.lower()
    return (
        name in TABLE_FUNCTIONS
        or name in OUTSIDE_READERS
        or name.startswith(DICTIONARY_READER_PREFIXES)
    )


def calls_another_service(function_name: str) -> bool:
    """Whether a call by this name sends its arguments to an AI provider or Keeper."""
    name = function_name.lower()
    return name in REMOTE_CALLERS or name.startswith(REMOTE_CALLER_PREFIXES)


def tokenize(sql: str, *, subject: str) -> list[Token]:
    """Tokenize ``sql`` as ClickHouse, turning a failure into a refusal.

    Args:
        sql: The caller's SQL.
        subject: What the caller supplied, for the message ("filter", ...).

    Returns:
        The tokens.

    Raises:
        CallNotPermittedError: If ClickHouse's tokens cannot be read, which
            leaves the calls in the SQL unknown, or if a query has no SELECT.
    """
    try:
        tokens = _CallerTokenizer(dialect=_CLICKHOUSE).tokenize(sql)
    except SqlglotError as exc:
        detail = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        raise CallNotPermittedError(f"{subject} is not ClickHouse SQL: {detail}") from exc
    # sqlglot raises AttributeError and RecursionError on some input it cannot read.
    except Exception as exc:
        raise CallNotPermittedError(f"{subject} is not ClickHouse SQL") from exc
    _refuse_text_read_two_ways(sql, subject)
    _refuse_from_without_select(tokens, subject)
    return tokens


def _refuse_text_read_two_ways(sql: str, subject: str) -> None:
    """Raise at the first character outside quotes and comments that has two readings."""
    alike = _READ_ALIKE.match(sql)
    end = alike.end() if alike else 0
    if end == len(sql):
        return
    character = sql[end]
    shown = character if "!" <= character <= "~" else f"U+{ord(character):04X}"
    form = _PLAIN_FORMS.get(character, "use plain quotes and spaces")
    if character.isdecimal():
        form = "put a space after a number, and quote a name that starts with a digit"
    raise CallNotPermittedError(
        f"{subject} may not use {shown} outside quotes (character {end + 1}): {form}"
    )


def _refuse_from_without_select(tokens: Sequence[Token], subject: str) -> None:
    """Raise for a query written without SELECT, which ClickHouse reads as ``SELECT *``."""
    for index, token in enumerate(tokens):
        if token.token_type is not TokenType.FROM or not _may_start_a_from_clause(tokens, index):
            continue
        opener, selects = _own_brackets(tokens, index)
        argument = opener is not None and 0 < opener < index - 1
        if selects or (argument and tokens[opener - 1].text.lower() in _CALLS_TAKING_FROM):
            continue
        raise CallNotPermittedError(
            f"{subject} may not use FROM without a SELECT: "
            "a column named from must be backtick-quoted, as `from`"
        )


def _may_start_a_from_clause(tokens: Sequence[Token], index: int) -> bool:
    """Whether the FROM at ``index`` has a table after it.

    It has none as a path segment (``_json.from``), in ``IS DISTINCT FROM`` or before
    an operator (``from = 'a'``).
    """
    before = [token.token_type for token in tokens[max(index - 2, 0) : index]]
    if before[-1:] == [TokenType.DOT]:
        return False
    if before[-1:] == [TokenType.DISTINCT] and before[0] in (TokenType.IS, TokenType.NOT):
        return False
    if index + 1 == len(tokens):
        return False
    following = tokens[index + 1]
    # ClickHouse takes a string as a table's name too.
    return following.token_type in _OPENING | {TokenType.STRING} or names_a_table(following)


def _own_brackets(tokens: Sequence[Token], index: int) -> tuple[int | None, bool]:
    """The bracket open around ``index``, None at the top, and whether it holds a SELECT."""
    selects = False
    opener = None
    for step, ends in ((-1, TokenType.L_PAREN), (1, TokenType.R_PAREN)):
        depth = 0
        at = index + step
        while 0 <= at < len(tokens):
            kind = tokens[at].token_type
            if kind is ends and depth == 0:
                opener = at if step < 0 else opener
                break
            if kind in (TokenType.L_PAREN, TokenType.R_PAREN):
                depth += -1 if kind is ends else 1
            selects = selects or (kind is TokenType.SELECT and depth == 0)
            at += step
    return opener, selects


def names_a_table(token: Token) -> bool:
    """Whether a token can be part of a table name: a word, a quoted name or a dot.

    sqlglot reads a pair such as ``DOUBLE PRECISION`` as one token, and ClickHouse may
    read it as a table and its alias.
    """
    if token.token_type in _NAME_TOKENS:
        return True
    words = token.text.split()
    return token.token_type not in _LITERAL_TOKENS and all(word.isidentifier() for word in words)


def in_takes_a_table(tokens: Sequence[Token], index: int) -> bool:
    """Whether the IN at ``index`` takes a table: ``IN t``, ``IN db.t``, ``IN (t)``, ``IN ((t))``.

    ClickHouse reads a lone name after IN, bracketed or not, as a table unless a
    column of that name shadows it. Anything but a bracket after IN is refused, and
    a bracket holding nothing but a name is too.
    """
    following = tokens[index + 1 :]
    opened = 0
    while opened < len(following) and following[opened].token_type is TokenType.L_PAREN:
        opened += 1
    if not opened:
        return True
    inside = following[opened:]
    run = 0
    while run < len(inside) and names_a_table(inside[run]):
        run += 1
    return 0 < run < len(inside) and inside[run].token_type is TokenType.R_PAREN


def first_alias(tokens: Sequence[Token]) -> str | None:
    """The first alias ``tokens`` give an expression, or None.

    ``x AS y``, or ``x y`` where a word follows the end of an operand. ClickHouse takes
    the second in a lookup's columns and in calls such as CAST and trim, and there it
    reads nearly any word as a name. One pass, since a condition may be 240 KiB long.
    """
    # Each open bracket's index, and whether it holds a type's parts, as in x::Tuple(a String).
    brackets: list[tuple[int, bool]] = []
    in_interval = False
    for index, token in enumerate(tokens):
        kind = token.token_type
        opener, in_type = brackets[-1] if brackets else (0, False)
        if kind in _OPENING:
            before_name = tokens[index - 2].token_type if index > 1 else None
            starts_type = before_name in (TokenType.ALIAS, TokenType.DCOLON)
            brackets.append((index, in_type or starts_type))
        elif kind in _CLOSING:
            if brackets:
                brackets.pop()
        elif kind is TokenType.ALIAS:
            if in_type or not _names_a_cast_type(tokens, opener, index):
                return tokens[index + 1].text if index + 1 < len(tokens) else ""
        elif kind is TokenType.INTERVAL:
            in_interval = True
        elif not in_type and _follows_an_operand(tokens, index):
            if not (in_interval and token.text.lower().removesuffix("s") in _INTERVAL_UNITS):
                return token.text
            in_interval = False
    return None


def _follows_an_operand(tokens: Sequence[Token], index: int) -> bool:
    """Whether the token at ``index`` is a name straight after an operand, not an operator."""
    token, before = tokens[index], tokens[index - 1]
    return (
        index > 0
        and token.token_type is not TokenType.DOT
        and names_a_table(token)
        and before.token_type in _OPERAND_ENDS
        and not _is_word(token, _FOLLOW_AN_OPERAND)
        # A path's last part, as in _json.zone, is a name whatever it spells.
        and (
            tokens[index - 2].token_type is TokenType.DOT
            or not _is_word(before, _BEFORE_AN_OPERAND)
        )
    )


def _is_word(token: Token, words: frozenset[str]) -> bool:
    return token.token_type is not TokenType.IDENTIFIER and token.text.lower() in words


def _names_a_cast_type(tokens: Sequence[Token], opener: int, index: int) -> bool:
    """Whether the AS at ``index`` gives the type of a CAST whose bracket is at ``opener``."""
    if not opener or tokens[opener].token_type is not TokenType.L_PAREN:
        return False
    if tokens[opener - 1].text.lower() != "cast":
        return False
    depth = 0
    for at in range(index + 1, len(tokens)):
        kind = tokens[at].token_type
        depth += (kind in _OPENING) - (kind in _CLOSING)
        if depth < 0:
            return kind is TokenType.R_PAREN
        # CAST(x AS y AS String) and CAST(x AS y, 'String') give x an alias.
        if depth == 0 and kind in (TokenType.ALIAS, TokenType.COMMA):
            return False
    return False


def refuse_more_than_a_value(sql: str, *, subject: str, a_list: bool = False) -> None:
    """Raise unless ``sql`` is one expression over the row, or a list of them.

    Args:
        sql: SQL spliced into a longer statement as written.
        subject: What the caller supplied, named in the message.
        a_list: Whether commas separate its parts, as in an enum's values.

    Raises:
        CallNotPermittedError: It ends the expression it stands for, leaves a bracket
            open, holds a SELECT, or names a table after IN.
    """
    depth = 0
    tokens = tokenize(sql, subject=subject)
    for index, token in enumerate(tokens):
        kind = token.token_type
        depth += (kind in _OPENING) - (kind in _CLOSING)
        if depth < 0:
            break
        if kind is TokenType.SEMICOLON or (kind is TokenType.COMMA and depth == 0 and not a_list):
            raise CallNotPermittedError(f"{subject} must be one expression, with no {token.text}")
        if kind is TokenType.SELECT or (kind is TokenType.IN and in_takes_a_table(tokens, index)):
            raise CallNotPermittedError(f"{subject} may not read another table")
    if depth:
        raise CallNotPermittedError(f"{subject} has a bracket with no partner")


def refuse_calls_outside_the_row(
    sql: str, *, subject: str, tokens: list[Token] | None = None
) -> None:
    """Raise for the first call in ``sql`` that reads outside the row or calls out.

    Args:
        sql: The SQL that will run, not a form it was rewritten from.
        subject: What the caller supplied, named in the message ("filter",
            "a rule's detection condition", ...).
        tokens: ``sql``'s tokens where the caller already has them.

    Raises:
        CallNotPermittedError: Naming the call and which refusal it fell to.
    """
    if tokens is None:
        tokens = tokenize(sql, subject=subject)
    for index, token in enumerate(tokens):
        if _passed_as_a_function(tokens, index):
            raise CallNotPermittedError(
                f"{subject} may not pass {token.text} where ClickHouse calls it as a function"
            )
    for index, (name, following) in enumerate(itertools.pairwise(tokens)):
        if following.token_type is not TokenType.L_PAREN:
            continue
        before = _before_in(tokens, index) if name.token_type is TokenType.IN else None
        if (
            before is not None
            and before.token_type in _OPERAND_ENDS
            and not _leads_an_expression(before)
        ):
            continue
        if IN_FUNCTION.fullmatch(name.text):
            raise CallNotPermittedError(_in_call_refusal(subject, name.text, before))
        if reads_outside_the_row(name.text):
            raise CallNotPermittedError(
                f"{subject} may not call {name.text}(), which reads outside the table"
            )
        if calls_another_service(name.text):
            raise CallNotPermittedError(
                f"{subject} may not call {name.text}(), which sends data to another service"
            )


def _passed_as_a_function(tokens: Sequence[Token], index: int) -> bool:
    """Whether ClickHouse calls a refused function named at ``index``, with no bracket after it.

    It does for the name after APPLY, and for the first of several arguments of an
    ``array*`` or ``map*`` call, in extra brackets or with an alias too.
    """
    name = tokens[index]
    if name.token_type in _LITERAL_TOKENS or not (
        _REFUSED_BY_NAME.fullmatch(name.text) or IN_FUNCTION.fullmatch(name.text)
    ):
        return False
    before = index - 1
    while before >= 0 and tokens[before].token_type is TokenType.L_PAREN:
        before -= 1
    if before < 0:
        return False
    if tokens[before].text.lower() == "apply":
        return True
    brackets = index - 1 - before
    if not brackets or not _HIGHER_ORDER.fullmatch(tokens[before].text):
        return False
    after = index + 1
    while after < len(tokens) and tokens[after].token_type is TokenType.R_PAREN:
        after += 1
    if after - index > brackets or after == len(tokens):
        return False
    return tokens[after].token_type is TokenType.COMMA or names_a_table(tokens[after])


def _before_in(tokens: list[Token], index: int) -> Token | None:
    """The token before the IN keyword at ``index``, past NOT and GLOBAL. None when it is first.

    The keyword is the operator when an operand ends there: ``x IN (...)``,
    ``x NOT IN (...)``, ``x GLOBAL IN (...)``. ``in(x, t)`` stands where an operand
    starts -- first, or after ``(``, ``,``, an operator or a keyword such as
    ``WHERE`` or ``AND`` -- and is the call.
    """
    before = index - 1
    while before >= 0 and tokens[before].token_type in _IN_MODIFIERS:
        before -= 1
    return tokens[before] if before >= 0 else None


def _in_call_refusal(subject: str, call: str, before: Token | None) -> str:
    """The refusal of an ``in()`` call, telling a column named as a keyword how to pass."""
    refusal = f"{subject} may not call {call}(), which can read a table"
    if before is not None and _leads_an_expression(before):
        word = before.text
        return (
            f"{refusal}: IN straight after {word} reads as that call, "
            f"so a column named {word} must be backtick-quoted, as `{word}` IN (...)"
        )
    return f"{refusal}: use the IN operator with a list of values"
