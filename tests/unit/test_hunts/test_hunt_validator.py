"""The validator's refusals of a hunt that lacks a value the runner needs."""

from contextlib import nullcontext

import pytest

from dfe_engine.hunts.validator import HuntValidator

_HUNT = {
    "name": "test_hunt",
    "cron": ["*/1 * * * *"],
    "log_buffer": 60,
    "global_target_table_name": "target_logs",
    "global_source_table_name": "source_logs",
    "checkpoint_timestamp_field": "timestamp",
    "rules": [{"rule_name": "rule1"}],
    "customers": ["customer1"],
}
_NO_SOURCE = "Either 'global_source_table_name' or per-rule 'source_table_name'"


@pytest.mark.parametrize(
    ("field", "value", "refusal"),
    [
        ("name", "test_hunt", None),
        ("global_target_table_name", None, None),
        ("log_buffer", None, "Missing 'log_buffer'"),
        ("log_buffer", "60", "Invalid 'log_buffer' value: 60"),
        ("log_buffer", 0, "Invalid 'log_buffer' value: 0"),
        ("global_target_table_name", "", "Invalid 'global_target_table_name'"),
        ("global_source_table_name", None, _NO_SOURCE),
        ("global_source_table_name", "", _NO_SOURCE),
        ("checkpoint_timestamp_field", None, "Invalid 'checkpoint_timestamp_field'"),
        ("checkpoint_timestamp_field", "", "Invalid 'checkpoint_timestamp_field'"),
        ("customers", None, "Customers list is missing or invalid"),
        ("customers", "customer1", "Customers list is missing or invalid"),
        ("cron", "*/5 * * * *,0 */6 * * *", r"Invalid 'cron' '\*/5"),
        ("cron", "banana", "Invalid .cron. .banana"),
        ("cron", ["5m", ""], "Invalid .cron.: each entry"),
        (
            "rules",
            [{"rule_name": "rule1", "initial_checkpoint_lookback_minutes": 0}],
            "Invalid 'initial_checkpoint_lookback_minutes' value: 0",
        ),
    ],
)
def test_validate_hunt_configuration(tmp_path, field, value, refusal):
    """One field of a valid hunt changed, or taken out where *value* is None."""
    (tmp_path / "rule1.yaml").write_text(
        "display_name: Rule One\nwhere_clause: event_id = 4624\n", encoding="utf-8"
    )
    hunt = {k: v for k, v in (_HUNT | {field: value}).items() if v is not None}

    with nullcontext() if refusal is None else pytest.raises(ValueError, match=refusal):
        HuntValidator.validate_hunt_configuration(
            hunt, tmp_path, str(hunt.get("checkpoint_timestamp_field") or "")
        )
