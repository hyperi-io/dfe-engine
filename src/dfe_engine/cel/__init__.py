#  Project:      dfe-engine
#  File:         src/dfe_engine/cel/__init__.py
#  Purpose:      CEL expression utilities (classifier, validator, syntax checker)
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""CEL expression utilities for dfe-engine.

Generic CEL handling used by:

- **Transport filters** -- classify expressions into performance tiers,
  validate against tier gates
- **CEL field-mapping rules** -- pre-validate before pushing to runtime
- **UI live validation** -- TS UI POSTs CEL strings, gets back syntax errors
  and tier classification in real-time (~milliseconds, no Rust roundtrip)
- **Sigma/hunt rule transformation** -- when CEL is used as a transformation
  predicate inside hunts/sigma, validate before deploying

The classifier applies the rule of ``scalo::transport::filter::classify``
on the same grippo lowering, so the UI validates with the rules the runtime
enforces.

## Tier Classification

CEL expressions are classified into three performance tiers:

| Tier | Description | Cost | Examples |
|------|-------------|------|----------|
| 1    | grippo's checks over the raw record (no CEL engine) | ~50-200 ns | `has(field)`, `f == "x"`, `severity > 3 && source != "internal"` |
| 2    | Standard CEL | ~500ns-1us | `user.role == admin_role` |
| 3    | Complex CEL (regex, iteration, time) | ~5-50us | `f.matches("^p.*")`, `tags.exists(t, t == "x")` |

## Example

```python
from dfe_engine.cel import classify_expression, FilterTier

result = classify_expression('has(_table)')
assert result.tier == FilterTier.TIER1

result = classify_expression('user.role == admin_role')
assert result.tier == FilterTier.TIER2
assert result.fields == ('user.role', 'admin_role')
```
"""

from dfe_engine.cel.classify import (
    ClassifyResult,
    FilterTier,
    classify_expression,
)
from dfe_engine.cel.syntax import (
    SyntaxCheckResult,
    check_syntax,
)

__all__ = [
    "ClassifyResult",
    "FilterTier",
    "SyntaxCheckResult",
    "check_syntax",
    "classify_expression",
]
