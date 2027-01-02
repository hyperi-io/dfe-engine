#  Project:      dfe-engine
#  File:         tests/unit/test_feeds/test_sigma_feed_type.py
#  Purpose:      The sigma feed type reads rule files and binds a rule to a source
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Sigma rules as feed items, over the shipped field maps."""

from dataclasses import replace
from pathlib import Path
from typing import Any, override

import pytest
import yaml
from pydantic import ValidationError
from sigma.filters import SigmaFilter
from sigma.rule import SigmaRule

from dfe_engine.feeds.models import RuleTuning
from dfe_engine.feeds.types import (
    Bound,
    Item,
    Rejected,
    SourceView,
    Tuning,
    UnreadableFileError,
    Waiting,
)
from dfe_engine.fieldmap.models import LogSources, Renames, Values
from dfe_engine.fieldmap.registry import FieldMapRegistry
from dfe_engine.sigma import condition, convert, feed_type
from dfe_engine.sigma.feed_type import SigmaFeedType
from dfe_engine.source.models import SourceWriteRequest, source_from_write

_RULE = """title: A hit
id: 0a1b2c3d-0000-4000-8000-000000000001
status: {status}
level: {level}
logsource:
    product: windows
detection:
    selection:
        EventKind: hit
    condition: selection
"""


def _rule(status: str = "test", level: str = "high") -> str:
    return _RULE.format(status=status, level=level)


@pytest.fixture(scope="module")
def sigma() -> SigmaFeedType:
    maps = FieldMapRegistry(field_maps_directory="")
    return SigmaFeedType(field_maps=lambda: maps, default_standard=lambda: "ecs")


def _view(taxonomy: str | None, columns: str = "_json _org_id", name: str = "events") -> SourceView:
    write = SourceWriteRequest.model_validate(
        {
            "display_name": "Events",
            "match": {"field": "tags.collector.type", "value": "events"},
            "header": {"type": "timeseries", "version": "1.0.0"},
            "views": [{"standard": "sigma", "taxonomy": taxonomy}] if taxonomy else [],
        }
    )
    types = {name: "JSON" if name == "_json" else "String" for name in columns.split()}
    definition = source_from_write(write, source_name=name).to_yaml_dict()
    return SourceView(name, "db", name, frozenset(types), definition, types)


@pytest.mark.parametrize(
    ("text", "ids"),
    [
        pytest.param(_rule(), ["0a1b2c3d-0000-4000-8000-000000000001"], id="one"),
        pytest.param(
            f"{_rule()}---\n{_rule().replace('000000000001', '000000000002')}",
            [
                "0a1b2c3d-0000-4000-8000-000000000001",
                "0a1b2c3d-0000-4000-8000-000000000002",
            ],
            id="two_documents",
        ),
        pytest.param(
            "action: global\nlogsource:\n    product: windows\n---\n"
            "title: a\nid: 0a1b2c3d-0000-4000-8000-000000000003\n"
            "detection:\n    s:\n        a: b\n    condition: s\n",
            ["0a1b2c3d-0000-4000-8000-000000000003"],
            id="a_collection",
        ),
        pytest.param(
            _rule().replace(
                "0a1b2c3d-0000-4000-8000-000000000001", "0A1B2C3D000040008000000000000001"
            ),
            ["0a1b2c3d-0000-4000-8000-000000000001"],
            id="an_id_spelled_another_way",
        ),
        pytest.param("id: my-workflow\ndetection: {}\n", ["my-workflow"], id="an_id_of_its_own"),
        pytest.param("on: push\njobs: {}\n", [], id="not_a_rule"),
        pytest.param("title: Bug report\nabout: Say what broke\n", [], id="a_title_alone"),
        pytest.param("id: my-workflow\non: push\n", [], id="an_id_alone"),
        pytest.param("- a\n- b\n", [], id="a_list"),
        pytest.param("a: &a {b: 1, <<: *a}\n", [], id="a_mapping_merging_itself"),
        pytest.param(
            "a: &a {b: 1, <<: &c {<<: *a}}\nd: *c\n", [], id="mappings_merging_each_other"
        ),
        pytest.param(
            "title: a\ndetection:\n    s:\n        a: b\n    condition: s\n",
            [""],
            id="no_id_is_reported_by_the_catalogue",
        ),
    ],
)
def test_a_file_gives_its_rules(sigma, text: str, ids: list[str]):
    assert [item.id for item in sigma.parse("a.yml", text)] == ids


def _aliases(levels: int) -> str:
    """Lists of ten, each naming the one before it ten times."""
    rows = ["l0: &l0 [1,1,1,1,1,1,1,1,1,1]"]
    rows += [f"l{at}: &l{at} [{','.join([f'*l{at - 1}'] * 10)}]" for at in range(1, levels)]
    return "\n".join(rows) + "\n"


_ALIASES = _aliases(7)
# Each document is under the bound, and the file as a whole is over it.
_FEWER_ALIASES = _aliases(5)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("a: [", id="not_yaml"),
        pytest.param("a: 1\na: 2", id="repeated_key"),
        pytest.param("a: " + "[" * 100 + "]" * 100, id="too_deep"),
        pytest.param(_ALIASES, id="aliases_that_expand_to_millions"),
        pytest.param("---\n".join([_FEWER_ALIASES] * 4), id="aliases_across_documents"),
        pytest.param("a: {<<: {b: 1, b: 2}}", id="repeated_key_in_a_merge"),
        pytest.param("a: {<<: [{b: 1}, {c: 1, c: 2}]}", id="repeated_key_in_a_merged_list"),
        pytest.param("a: !!map [x]", id="a_list_tagged_as_a_mapping"),
        pytest.param("title: a cut file\nlogsource:\n    product: windows\n", id="cut_short"),
        pytest.param(f"{_rule()}---\ntitle: the next\nid: two\n", id="one_of_two_cut_short"),
        pytest.param(
            "action: global\nlevel: low\n---\ntitle: a\nlogsource:\n    product: windows\n",
            id="a_collection_cut_short",
        ),
        pytest.param(
            f"action: global\nauthor: B\n---\n{_rule().replace('level: high', 'level: nope')}",
            id="a_collection_pysigma_faults",
        ),
        pytest.param("action: global\n---\nnot a mapping\n", id="a_collection_of_text"),
        pytest.param(
            "title: a\nlogsource:\n    product: windows\nfilter:\n    rules: [a]\n",
            id="a_filter",
        ),
        pytest.param(
            f"a: &a {'x' * 100_000}\nb: [{','.join(['*a'] * 50)}]", id="one_long_text_repeated"
        ),
        pytest.param(
            f"a: &a {{{'k' * 1000}: 1}}\nb: [{','.join(['*a'] * 5000)}]", id="one_long_key_repeated"
        ),
    ],
)
def test_a_file_that_cannot_be_read_says_so(sigma, text: str):
    with pytest.raises(UnreadableFileError):
        sigma.parse("a.yml", text)


@pytest.mark.parametrize(
    "merges",
    [
        pytest.param("- {<<: *b}\n" * 250, id="in_many_mappings"),
        pytest.param(f"- {{<<: [{', '.join(['*b'] * 250)}]}}\n", id="many_times_in_one"),
    ],
)
def test_merge_keys_are_measured_before_they_are_merged(sigma, merges: str):
    keys = ", ".join(f"k{n}: 1" for n in range(1000))

    with pytest.raises(UnreadableFileError, match="merge keys"):
        sigma.parse("a.yml", f"b: &b {{{keys}}}\nm:\n{merges}")


def test_a_condition_changed_by_hand_is_told_from_one_bind_wrote(sigma):
    bound = sigma.bind(_rule(), (), _view("windows"))

    assert sigma.is_edited(bound.block, bound.where_clause) is False
    assert sigma.is_edited(bound.block, f"{bound.where_clause} AND 1") is True
    assert sigma.is_edited(bound.block | {"fields": []}, bound.where_clause) is True


def test_other_yaml_with_a_filter_key_holds_no_rule(sigma):
    assert sigma.parse("settings.yaml", "filter: enabled\n") == []


@pytest.mark.parametrize("text", ["- a\n", "a: " + "[" * 5000 + "]" * 5000, _ALIASES])
def test_an_edit_that_is_no_rule_is_refused(sigma, text: str):
    with pytest.raises(ValueError, match=r"rule|values|nest"):
        sigma.describe(text)
    assert isinstance(sigma.bind(text, (), _view("windows")), Rejected)


def test_a_selection_named_over_and_over_is_refused_before_it_is_written_out(
    sigma, monkeypatch: pytest.MonkeyPatch
):
    def convert(*_args):
        raise AssertionError("written out")

    monkeypatch.setattr(condition.TreeBackend, "convert", convert)
    values = ", ".join(["x"] * 3000)
    named = " or ".join(["s", "1 of s*", "all of them"] * 30)

    bound = sigma.bind(
        f"title: a\nlogsource: {{category: process_creation, product: windows}}\n"
        f"detection: {{s: {{Image: [{values}]}}, condition: {named}}}\n",
        (),
        _view("windows"),
    )

    assert isinstance(bound, Rejected)
    assert "tests" in bound.reason


def test_a_collection_is_measured_as_it_is_merged(sigma, monkeypatch: pytest.MonkeyPatch):
    made = []
    merge = feed_type._merged

    def counted(docs):
        for doc in merge(docs):
            made.append(doc)
            yield doc

    def read_too_soon(*_: object, **__: object) -> None:
        raise AssertionError("pySigma read the collection before it was measured")

    monkeypatch.setattr(feed_type, "_merged", counted)
    monkeypatch.setattr(feed_type.SigmaCollection, "from_dicts", read_too_soon)
    shared = f"action: global\nfalsepositives: [{', '.join(['a'] * 50_000)}]\n"
    text = "---\n".join([shared, *(_rule() for _ in range(20))])

    with pytest.raises(UnreadableFileError, match="values"):
        sigma.parse("a.yml", text)

    assert len(made) < 5


def test_a_collection_s_rules_keep_what_their_author_wrote(sigma):
    head = "title: a\nid: 0a1b2c3d-0000-4000-8000-00000000000{n}\n"
    detection = "detection:\n    s:\n        a: b\n    condition: s\n"
    text = (
        'action: global\nauthor: "A\\nteam"\nlogsource:\n    product: windows\n---\n'
        f"{head.format(n=1)}tags: ['attack.{{x}}']\n{detection}---\n"
        "action: repeat\nid: 0a1b2c3d-0000-4000-8000-000000000002\nauthor: B\n---\n"
        f"action: reset\n---\n{head.format(n=3)}logsource:\n    product: linux\n{detection}"
    )

    items = sigma.parse("a.yml", text)

    assert [(item.author, item.labels["product"]) for item in items] == [
        ("A\nteam", "windows"),
        ("B", "windows"),
        ("", "linux"),
    ]
    assert items[0].tags == ("attack.{x}",)
    assert [sigma.describe(item.body) for item in items] == items


def test_a_rule_may_override_a_key_it_merges_in(sigma):
    merged = "x: &x {product: linux}\nz: &z {<<: *x, product: windows}\n"
    text = _rule().replace("logsource:\n    product: windows\n", "logsource: *z\n")

    [item] = sigma.parse("a.yml", merged + text)

    assert item.labels["product"] == "windows"


@pytest.mark.parametrize(
    ("status", "level", "severity", "retired"),
    [
        pytest.param("stable", "informational", "low", False, id="informational"),
        pytest.param("deprecated", "Critical", "critical", True, id="deprecated"),
        pytest.param("unsupported", "odd", "", True, id="unsupported"),
    ],
)
def test_a_rule_s_labels_and_severity(sigma, status: str, level: str, severity: str, retired: bool):
    [item] = sigma.parse("a.yml", _rule(status, level))

    assert (item.level, item.retired) == (severity, retired)
    assert item.labels == {"product": "windows", "level": level.lower(), "status": status}
    assert item.body == _rule(status, level)
    assert sigma.describe(item.body) == item


def test_a_rule_binds_to_a_source_of_its_log_source(sigma):
    bound = sigma.bind(_rule(), (), _view("windows"))

    assert isinstance(bound, Bound), bound
    assert bound.columns == {"_json"}
    assert bound.block["form"] == 1
    assert "EventKind" in bound.where_clause


@pytest.mark.parametrize(
    ("kind", "value", "columns", "reads"),
    [
        pytest.param("EventKind", "a `legacy` value", "_json legacy", {"_json"}, id="in_a_value"),
        pytest.param(
            "EventKind",
            "hit",
            "_json winlog_event_data_EventKind",
            {"winlog_event_data_EventKind"},
            id="its_own_column",
        ),
        pytest.param("winlog.event_data.EventKind", "hit", "_json winlog", {"_json"}, id="a_path"),
    ],
)
def test_a_rule_reads_the_columns_its_fields_are_in(
    sigma, kind: str, value: str, columns: str, reads: set[str]
):
    rule = _rule().replace("EventKind: hit", f"{kind}: '{value}'")

    bound = sigma.bind(rule, (), _view("windows", columns))

    assert isinstance(bound, Bound), bound
    assert bound.columns == reads


def test_a_rule_bound_without_a_field_names_it(sigma):
    rule = _rule().replace(
        "    condition: selection\n",
        "    other:\n        Absent: x\n    condition: selection or other\n",
    )

    bound = sigma.bind(rule, (), _view("windows", "winlog_event_data_EventKind"))

    assert isinstance(bound, Bound), bound
    assert bound.missing == ("winlog.event_data.Absent",)
    assert sigma.bind(_rule(), (), _view("windows")).missing == ()


@pytest.mark.parametrize(
    ("body", "view", "outcome", "says"),
    [
        pytest.param("a: [", _view("windows"), Rejected, "parse", id="not_yaml"),
        pytest.param("- a", _view("windows"), Rejected, "isn't a Sigma", id="a_list"),
        pytest.param(
            "title: a\nlogsource:\n    product: windows\n",
            _view("windows"),
            Rejected,
            "parse",
            id="no_detection",
        ),
        pytest.param(
            f"correlation:\n    type: event_count\n{_rule()}",
            _view("windows"),
            Rejected,
            "correlations aren't supported",
            id="a_correlation_with_a_detection",
        ),
        pytest.param(_rule(), _view(None), Waiting, "sigma view", id="no_sigma_view"),
        pytest.param(_rule(), _view("linux"), Waiting, "sigma view", id="other_product"),
        pytest.param(_rule(), _view("windows", "_org_id"), Waiting, "EventKind", id="no_field"),
        pytest.param(
            _rule().replace(
                "product: windows\n", "product: windows\n    definition: Audit  Policy\n"
            ),
            _view("windows", "_org_id"),
            Waiting,
            "the rule says it needs: Audit Policy",
            id="no_field_names_the_requirement",
        ),
        pytest.param(
            f"author: {'a' * 4097}\n{_rule()}",
            _view("windows"),
            Rejected,
            "its author is 4097 bytes",
            id="author_too_long",
        ),
        pytest.param(
            f"tags: [attack.t1, 'attack.{{window}}']\n{_rule()}",
            _view("windows"),
            Rejected,
            "its tag holds {window}",
            id="tag_holds_a_token",
        ),
    ],
)
def test_a_rule_a_source_cannot_run_says_why(
    sigma, body: str, view: SourceView, outcome: type, says: str
):
    binding = sigma.bind(body, (), view)

    assert isinstance(binding, outcome), binding
    assert says in binding.reason


class _Counted(FieldMapRegistry):
    """The shipped maps, counting each time a source's fields are resolved."""

    resolved = 0

    @override
    def rule_steps(self, standard: str) -> dict[str, list[str | Renames | Values | LogSources]]:
        self.resolved += 1
        return super().rule_steps(standard)


class _Parsing(SigmaFeedType):
    """The Sigma type, noting each rule text that it or a copy of it parses."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.loaded: list[str] = []

    @override
    def _load(self, body: str) -> Any:
        self.loaded.append(body)
        return super()._load(body)


def test_a_copy_for_one_pass_parses_each_rule_and_resolves_each_source_once(sigma):
    maps = _Counted(field_maps_directory="")
    held = _Parsing(field_maps=lambda: maps, default_standard=lambda: "ecs")
    view = _view("windows")
    other = _view("windows", "_org_id winlog.event_data.EventKind", name="audit")
    asks = [(_rule(), (), view), (_rule(level="low"), (), view), (_rule(), (), other)]

    one_pass = held.for_pass()
    bound = [one_pass.bind(*ask) for ask in asks]

    assert (maps.resolved, len(held.loaded)) == (2, 2)
    assert bound == [sigma.bind(*ask) for ask in asks]
    assert bound[0] != bound[2]
    assert one_pass.describe(_rule()) == sigma.describe(_rule())
    assert len(held.loaded) == 2
    held.for_pass().bind(_rule(), (), view)
    held.bind(_rule(), (), view)
    assert (maps.resolved, len(held.loaded)) == (4, 4)


_ID = "5af54681-df95-4c26-854f-2565e13cfab0"
_NAMED = f'name: "hit\\x5fseen"\n{_rule()}'


def _tuning(rules: Any, product: str = "windows", on: str = "EventKind") -> Tuning:
    doc = {
        "title": "Not the backup account",
        "logsource": {"product": product},
        "filter": {"rules": rules, "selection": {on: "backup"}, "condition": "not selection"},
    }
    return RuleTuning.model_validate(doc).named("backup")


@pytest.mark.parametrize(
    ("tuning", "touches"),
    [
        pytest.param(_tuning([_ID]), True, id="its_id"),
        pytest.param(_tuning(_ID.upper()), True, id="its_id_alone_in_another_case"),
        pytest.param(_tuning(["another", _ID]), True, id="among_several"),
        pytest.param(_tuning(["hit_seen"]), True, id="its_name"),
        pytest.param(_tuning(["hit"]), False, id="part_of_its_name"),
        pytest.param(_tuning(["A hit"]), True, id="its_title"),
        pytest.param(_tuning(["EventKind"]), False, id="another_word_of_its_text"),
        pytest.param(_tuning("Any"), True, id="any"),
        pytest.param(_tuning("any", "linux"), False, id="any_of_another_log_source"),
        pytest.param(_tuning([_ID], "linux"), False, id="its_id_with_another_log_source"),
        pytest.param(_tuning(["another"]), False, id="no_known_rule"),
    ],
)
def test_a_tuning_touches_the_rules_its_filter_names(sigma, tuning: Tuning, touches: bool):
    [read] = sigma.parse("hit.yml", _NAMED)
    item = replace(read, id=_ID)

    assert sigma.touches(tuning, item) is touches


@pytest.mark.parametrize(
    ("changes", "says"),
    [
        pytest.param({"rules": []}, "filter.rules is empty", id="no_rules"),
        pytest.param({"rules": [0]}, "as text", id="a_rule_by_position"),
        pytest.param({"rules": " "}, "as text", id="a_blank_rule"),
        pytest.param({"rules": ["one", ""]}, "as text", id="a_blank_rule_among_others"),
        pytest.param({"condition": "not " * 120 + "selection"}, "nests deeper", id="deep"),
        pytest.param({"condition": "not " * 9000 + "selection"}, "nests deeper", id="very_deep"),
        pytest.param({"selection": {"User": "x" * 70_000}}, "65536 characters", id="long"),
        pytest.param(
            {"selection": {"User": "x" * 9000}, "condition": "selection" + " or selection" * 40},
            "tests over",
            id="a_long_value_named_often",
        ),
        pytest.param({"selection": {"User|re": "(?!a)b"}}, "Regular expression", id="regex"),
        pytest.param({"rules": None}, "rules", id="rules_not_said"),
        pytest.param({"condition": "not other"}, "other", id="no_such_selection"),
        pytest.param({"condition": ["selection"]}, "condition", id="two_conditions"),
        pytest.param({"selection": {"User|expand": "%admins%"}}, "placeholder", id="placeholder"),
    ],
)
def test_what_is_no_sigma_filter_is_refused(changes: dict[str, Any], says: str):
    held = {"rules": "any", "selection": {"User": None}, "condition": "not selection"}
    doc = {"title": "t", "logsource": {"product": "windows"}, "filter": held}

    assert RuleTuning.model_validate(doc).to_doc() == doc
    with pytest.raises(ValidationError, match=says):
        RuleTuning.model_validate(doc | {"filter": held | changes})


@pytest.mark.parametrize(
    "log_source", [{"product": " "}, {"product": "windows", "service": ""}, {"definition": "x"}, {}]
)
def test_a_tuning_whose_log_source_names_nothing_is_refused(log_source: dict[str, str]):
    held = {"rules": "any", "selection": {"User": None}, "condition": "not selection"}

    with pytest.raises(ValidationError, match="logsource must name"):
        RuleTuning.model_validate({"title": "t", "logsource": log_source, "filter": held})


def test_a_pass_reads_a_tuning_once_for_all_the_rules_it_touches(sigma, monkeypatch):
    reads: list[str] = []
    parse, work_out = SigmaFilter.from_dict, convert.rule_condition

    def parsed(doc: dict[str, Any]) -> SigmaFilter:
        reads.append("parsed")
        return parse(doc)

    def worked_out(rule: SigmaRule, *args: Any) -> Any:
        reads.append(rule.title)
        return work_out(rule, *args)

    monkeypatch.setattr(SigmaFilter, "from_dict", parsed)
    monkeypatch.setattr(convert, "rule_condition", worked_out)
    tuning, view = _tuning([_ID, *(f"other{n}" for n in range(500))]), _view("windows")
    held = sigma.for_pass()

    for n in range(50):
        body = _rule().replace("A hit", f"Hit {n}")
        assert held.touches(tuning, Item(id=_ID, body=body, labels={"product": "windows"}))
        assert isinstance(held.bind(body, (tuning,), view), Bound)

    assert reads.count("parsed") == 1
    assert reads.count("Not the backup account") == 1


def test_a_tuning_is_part_of_the_condition_and_a_field_the_source_lacks_is_named(sigma):
    view = _view("windows", "_org_id winlog.event_data.EventKind")
    plain = sigma.bind(_rule(), (), view)
    tuned = sigma.bind(_rule(), (_tuning("any"),), view)
    lacking = sigma.bind(_rule(), (_tuning("any", on="TargetUserName"),), view)

    assert f"{plain.where_clause} AND NOT" in tuned.where_clause.replace("(NOT", "NOT")
    assert "backup" in tuned.where_clause
    assert plain.block != tuned.block
    wide = _view("windows", "_org_id winlog.event_data.EventKind process.executable")
    on_another = sigma.bind(_rule(), (_tuning("any", on="Image"),), wide)
    assert on_another.columns - plain.columns == {"process.executable"}
    assert isinstance(lacking, Waiting)
    assert "the rule tuning 'backup' tests" in lacking.reason
    assert "TargetUserName" in lacking.reason


def test_the_example_in_the_docs_binds(sigma):
    page = Path(__file__).parents[3] / "docs/data-plane/sigma.md"
    section = page.read_text().split("## Leave events out of a rule", 1)[1]

    tuning = RuleTuning.model_validate(
        yaml.safe_load(section.split("```yaml", 1)[1].split("```")[0])
    )

    rule = _rule().replace("product: windows", "{product: windows, category: process_creation}")
    rule = rule.replace("logsource:\n    {", "logsource: {").replace("EventKind", "Image")
    [named] = tuning.filter["rules"]
    [other] = sigma.parse("other.yml", rule)
    [item] = sigma.parse("hit.yml", rule.replace(other.id, named))
    held = tuning.named("backup")
    assert (sigma.touches(held, item), sigma.touches(held, other)) == (True, False)
    bound = sigma.bind(item.body, (held,), _view("windows"))

    assert isinstance(bound, Bound), bound
    assert "= 'corp'" in bound.where_clause
    assert "= 'svc_backup'" in bound.where_clause
