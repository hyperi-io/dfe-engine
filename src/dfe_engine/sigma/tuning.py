#  Project:      dfe-engine
#  File:         sigma/tuning.py
#  Purpose:      Read a Sigma Filter, the form a rule tuning takes
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Read a Sigma Filter as the Sigma specification and pySigma define it."""

import json
from copy import deepcopy
from functools import lru_cache
from typing import Any

from sigma.exceptions import SigmaError
from sigma.filters import SigmaFilter
from sigma.rule import SigmaLogSource, SigmaRule

from dfe_engine.feeds.types import refuse_deep
from dfe_engine.sigma.condition import rule_condition


def as_rule(held: SigmaFilter, log_source: SigmaLogSource) -> SigmaRule:
    """Return a rule of *log_source* that matches what *held* lets through."""
    # A field renaming changes the detection it is given in place.
    return SigmaRule(title=held.title, logsource=log_source, detection=deepcopy(held.filter))


# Each rule a filter touches reads it again.
@lru_cache(maxsize=256)
def read_filter(text: str) -> SigmaFilter:
    """Return the Sigma Filter that *text* holds as JSON, which no caller may change.

    Raises:
        ValueError: It isn't one, or tests something no hunt condition can say.
    """
    doc: dict[str, Any] = json.loads(text)
    refuse_deep(doc)
    rules = doc["filter"].get("rules")
    if isinstance(rules, list):
        if not rules:
            raise ValueError("filter.rules is empty, so name a rule or say any")
        if not all(isinstance(rule, str) and rule.strip() for rule in rules):
            raise ValueError("filter.rules must list rule ids or names as text")
    try:
        held = SigmaFilter.from_dict(doc)
        # A condition that can't be read shows up only when it is worked out.
        rule_condition(as_rule(held, held.logsource))
    except (SigmaError, TypeError, AttributeError, KeyError) as exc:
        raise ValueError(f"not a Sigma Filter: {exc}") from exc
    return held
