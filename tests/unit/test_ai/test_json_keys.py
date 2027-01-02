"""The keys listed from sampled ``_json`` rows."""

from dfe_engine.ai.sampling import discover_json_keys


def test_discover_keys_unions_the_rows_and_skips_what_does_not_parse():
    rows = ['{"a":1,"b":"x"}', "not json", "", '["d"]', '{"a":2,"c":true}']

    assert discover_json_keys(rows) == ["a", "b", "c"]
