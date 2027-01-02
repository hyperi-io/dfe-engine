#  Project:      dfe-engine
#  File:         hunts/where_text.py
#  Purpose:      A detection WHERE its checks tokenise and parse once between them
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""One detection WHERE, read once however many checks a request runs on it.

Reading a condition of a thousand terms costs a large share of a second, and a save
runs five checks on it. Each check takes a :class:`WhereText` or a plain string, so a
request that runs several builds one and hands it to each.
"""

from functools import cached_property

from sqlglot import exp
from sqlglot.dialects.dialect import Dialect
from sqlglot.errors import SqlglotError
from sqlglot.tokens import Token

from ..clickhouse.function_guard import CallNotPermittedError, tokenize

_CLICKHOUSE = Dialect.get_or_raise("clickhouse")


class WhereText:
    """A detection WHERE with its tokens and parse tree, each read on first use.

    Attributes:
        text: The condition as it will run, without the WHERE keyword.
    """

    def __init__(self, text: str) -> None:
        self.text = text
        self._tokens: list[Token] | None = None

    @classmethod
    def of(cls, where: str | WhereText) -> WhereText:
        """``where`` itself when it is already one, else a new one over the string."""
        return where if isinstance(where, cls) else cls(str(where))

    def __str__(self) -> str:
        """The condition's text."""
        return self.text

    def tokens(self, subject: str) -> list[Token]:
        """The condition's ClickHouse tokens.

        Args:
            subject: What the refusal names the SQL as.

        Raises:
            CallNotPermittedError: The text can't be tokenised.
        """
        if self._tokens is None:
            self._tokens = tokenize(self.text, subject=subject)
        return self._tokens

    @cached_property
    def tree(self) -> exp.Expr | None:
        """The parsed condition, or None when sqlglot can't read it.

        Every check shares this tree, so one that rewrites it works on a copy.
        """
        try:
            tokens = self.tokens("The condition")
            return _CLICKHOUSE.parser().parse_into(exp.Expr, tokens, self.text)[0]
        # sqlglot raises the last three on some input it can't read.
        except CallNotPermittedError, SqlglotError, AttributeError, IndexError, RecursionError:
            return None
