"""Fill ``{name}`` placeholders in operator-written templates.

``str.format`` is not safe on content an operator or the deploy repo supplies:
its format specs allocate any width asked for (``{x:>9999999999}``) and its field
syntax reads attributes and items (``{x.__class__}``, ``{x[0]}``). This renderer
substitutes bare identifiers only and leaves every other brace form as written.
"""

import re
from collections.abc import Mapping
from typing import Any

# `{{`, `}}`, or a bare `{name}`. Anything else in braces stays literal.
_TOKEN = re.compile(r"\{\{|\}\}|\{([A-Za-z_][A-Za-z0-9_]*)\}")


def render_template(template: str, context: Mapping[str, Any], *, strict: bool = False) -> str:
    """Replace each bare ``{name}`` in *template* with ``str(context[name])``.

    ``{{`` and ``}}`` render as single braces. A name missing from *context* is
    left as written, or raises KeyError when *strict* is set.

    Args:
        template: The template text.
        context: Placeholder values.
        strict: Raise on a placeholder *context* does not hold.

    Returns:
        The rendered text.

    Raises:
        KeyError: With *strict*, the first placeholder *context* does not hold.
    """

    def substitute(match: re.Match[str]) -> str:
        name = match.group(1)
        if name is None:
            return match.group(0)[0]
        if name in context:
            return str(context[name])
        if strict:
            raise KeyError(name)
        return match.group(0)

    return _TOKEN.sub(substitute, template)
