#  Project:      dfe-engine
#  File:         tests/unit/test_source/test_site_writes.py
#  Purpose:      Which sources a credential file that doesn't load holds
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A credential file that doesn't load holds the sources its text may name."""

import contextlib
from types import SimpleNamespace

import pytest

from dfe_engine.gitcrud.engine import UnreadableResourceError
from dfe_engine.source.site_writes import refuse_bound_delete

pytestmark = pytest.mark.unit

_WHOLE = """org: acme
orgs: []
default_org: ''
relay:
  writes:
  - org: acme
    sources: [dns]
  forwards: []
"""


@pytest.mark.parametrize(
    ("text", "name", "held"),
    [
        (_WHOLE + "a: [\n", "dns", True),
        (_WHOLE + "a: [\n", "web", False),
        (_WHOLE + "a: [\n", "dn", False),
        (_WHOLE[: _WHOLE.index("default_org")], "web", True),
        ("a: [", "web", True),
        ("", "web", True),
        (None, "web", True),
    ],
    ids=["named", "not-named", "part-of-a-name", "cut-short", "no-binding", "emptied", "no-path"],
)
def test_a_credential_file_that_does_not_load_holds_what_it_may_name(tmp_path, text, name, held):
    file = tmp_path / "north.yaml"
    if text is not None:
        file.write_text(text, encoding="utf-8")
    tenancy = SimpleNamespace(
        credentials=(),
        unreadable_credentials=frozenset({"north"}),
        unread_files=() if text is None else (file,),
    )

    with (
        pytest.raises(UnreadableResourceError, match="north") if held else contextlib.nullcontext()
    ):
        refuse_bound_delete(name, tenancy)
