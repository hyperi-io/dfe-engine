"""Tests for yaml_utils -- deep_merge and YAML operations."""

import os
import subprocess
import sys
import threading
import traceback
from enum import StrEnum
from pathlib import Path

import pytest
import yaml
from prometheus_client.parser import text_string_to_metric_families
from ruamel.yaml import YAML, YAMLError
from ruamel.yaml.scalarstring import LiteralScalarString
from scalo.metrics import create_metrics

from dfe_engine.feeds.types import StrictLoader
from dfe_engine.yaml_health import WRITE_FAILURES, YamlWriteMetrics, write_health
from dfe_engine.yaml_utils import (
    STORED_YAML_ERRORS,
    YamlLimitError,
    YamlValueError,
    YamlWriteError,
    check_yaml_keeps,
    deep_merge,
    literal_block,
    yaml_dump,
    yaml_dump_string,
    yaml_fault,
    yaml_load,
    yaml_load_bytes,
    yaml_load_cached,
    yaml_load_kept,
    yaml_load_scoped,
    yaml_load_stored,
    yaml_load_string,
    yaml_parse_scope,
)

# A grok line past ruamel's 80-column default, shaped like the bundled filebeat
# pipeline. The repeated chunk carries the escape pair a fold splits.
_CHUNK = r"%{DATA:source.address}\(%{DATA:source.port}\) "
_LONG_LINE = (
    "    value, err = parse_groks(value: .message, patterns: [s'" + (_CHUNK * 2) + ".*?$'])"
)
_BODY = "# a transform file\n" + _LONG_LINE + "\n"


_LAUGHS = "a: &a [x,x,x,x,x,x,x,x,x,x]\n" + "".join(
    f"{chr(98 + i)}: &{chr(98 + i)} [{','.join(['*' + chr(97 + i)] * 10)}]\n" for i in range(8)
)


def _merges(levels: int) -> str:
    return "a0: &a0 {k: 1}\n" + "".join(
        f"a{i + 1}: &a{i + 1} {{<<: [{', '.join([f'*a{i}'] * 10)}]}}\n" for i in range(levels)
    )


_MERGES = _merges(9)
_ALIAS_CHAIN = "a0: &a0 [1]\n" + "".join(
    f"a{i + 1}: &a{i + 1} {'[' * 60}*a{i}{']' * 60}\n" for i in range(2)
)


class TestHostileDocumentsAreBounded:
    """Aliases and nesting can make a few KiB cost without bound, so every load caps both."""

    @pytest.mark.parametrize(
        "text",
        [
            _LAUGHS,
            "a: &a [1, *a]\n",
            "a: &a {k: *a}\n",
            _MERGES,
            _ALIAS_CHAIN,
        ],
        ids=["billion-laughs", "list-loop", "map-loop", "merges", "alias-chain"],
    )
    def test_hostile_documents_are_refused(self, text, tmp_path):
        path = tmp_path / "bomb.yaml"
        path.write_text(text, encoding="utf-8")
        for load in (yaml_load, yaml_load_cached):
            with pytest.raises(YamlLimitError):
                load(path)
        with pytest.raises(YamlLimitError):
            yaml_load_string(text)

    @pytest.mark.parametrize(
        "nested",
        [
            lambda depth: "[" * depth + "]" * depth,
            lambda depth: "{a: " * depth + "1" + "}" * depth,
            lambda depth: "- " * depth + "a\n",
            lambda depth: "".join(f"{' ' * n}a:\n" for n in range(depth)),
            lambda depth: (
                "".join(f"{' ' * n}a:\n{' ' * n}-\n" for n in range(depth // 2))
                + (f"{' ' * depth}a:\n" if depth % 2 else "")
            ),
            lambda depth: "%YAML 1.2\n---\n" + "[" * depth + "]" * depth,
            lambda depth: "[" * depth,
        ],
        ids=[
            "flow-list",
            "flow-map",
            "dashes",
            "block-map",
            "list-in-map",
            "directive",
            "unclosed",
        ],
    )
    def test_nesting_is_refused_before_a_loader_recurses(self, nested, monkeypatch):
        monkeypatch.setattr(YAML, "load", lambda _self, _stream: "loaded")

        for depth in (101, 50_000) if "[" in nested(1) else (101, 400):
            with pytest.raises(YamlLimitError, match="100 levels"):
                yaml_load_string(nested(depth))
        assert yaml_load_string(nested(100)) == "loaded"

    def test_a_wide_flat_document_loads(self):
        assert yaml_load_string("a: [1]\n" + "b:\n" + "- [1]\n" * 5000)["b"] == [[1]] * 5000

    def test_merges_are_counted_for_each_document(self):
        text = f"a: &a {{{', '.join(f'k{n}: 1' for n in range(600))}}}\n" + "".join(
            f"b{n}: {{<<: *a}}\n" for n in range(100)
        )
        for _ in range(3):
            assert len(yaml_load_string(text)) == 101

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("d: &d {x: 1}\ne: *d\n", {"d": {"x": 1}, "e": {"x": 1}}),
            ("d: &d {x: 1}\ne: {<<: *d, y: 2}\n", {"d": {"x": 1}, "e": {"x": 1, "y": 2}}),
            ("k: &k 1\nv: [" + ", ".join(["*k"] * 1000) + "]\n", {"k": 1, "v": [1] * 1000}),
            ("a: b & c\n", {"a": "b & c"}),
            ("a: &a {<<: *a, b: 1}\n", {"a": {"b": 1}}),
            (
                # CPython shares a one-character str, which a merge must not dedupe keys by.
                "a: &a {k: 1}\nb: &b {<<: *a, k: 2}\nc: {<<: *b}\n",
                {"a": {"k": 1}, "b": {"k": 2}, "c": {"k": 2}},
            ),
        ],
        ids=[
            "shared-map",
            "merge-key",
            "scalar-alias",
            "ampersand-in-a-string",
            "merges-itself",
            "merge-of-a-merge",
        ],
    )
    def test_ordinary_anchors_load(self, text, expected, tmp_path):
        path = tmp_path / "anchors.yaml"
        path.write_text(text, encoding="utf-8")
        assert yaml_load_string(text) == expected
        assert yaml_load(path) == expected
        assert yaml.load(text, Loader=StrictLoader) == expected  # noqa: S506, RUF100 - a SafeLoader

    def test_a_large_document_with_one_anchor_loads(self):
        text = "k: &k 1\nv:\n" + "".join(f"  - {i}\n" for i in range(20_000))
        assert len(yaml_load_string(text)["v"]) == 20_000


class TestLongScalarsAreNotFolded:
    """A stored file body must come back exactly as written.

    A scalar folded at ruamel's 80-column default returns with each fold turned
    into a space, which splits an escape pair like ``\\)`` into ``\\ )``.
    """

    def test_a_plain_string_is_never_folded(self):
        # literal_block returns content unchanged when the block form is unsafe,
        # so the emitter's quoted fallback has to be lossless as well.
        body = _LONG_LINE + "   \n"  # trailing space rules out the block form
        back = yaml_load_string(yaml_dump_string({"content": body}))
        assert back["content"] == body

    def test_a_file_set_entry_survives_a_second_write(self):
        # A file body is stored once and re-serialised by every later commit to
        # the same overlay, so one lossless write is not enough.
        body = _LONG_LINE + "   \n"
        doc = {"transformFiles": [{"name": "t.vrl", "content": literal_block(body)}]}
        once = yaml_load_string(yaml_dump_string(doc))
        once["replicaCount"] = 2
        twice = yaml_load_string(yaml_dump_string(once))
        assert twice["transformFiles"][0]["content"] == body

    def test_the_block_form_still_round_trips(self):
        doc = {"transformFiles": [{"name": "t.vrl", "content": literal_block(_BODY)}]}
        back = yaml_load_string(yaml_dump_string(doc))
        assert back["transformFiles"][0]["content"].rstrip("\n") == _BODY.rstrip("\n")


class TestConcurrentYaml:
    """YAML dump/load must be resilient under multi-thread concurrency.

    Regression for the ComposerError ('expected a single document ... but found
    another') that a shared non-thread-safe ruamel instance + non-atomic writes
    produced when the API worker-thread pool and a background task dumped/loaded
    at once. Root cause: yaml_utils.py.
    """

    def test_concurrent_dump_load_same_path_never_corrupts(self, tmp_path):
        path = tmp_path / "shared.yaml"
        # Seed so a reader always has a complete file to read.
        yaml_dump({"members": ["seed"], "n": 0}, path)
        errors: list[BaseException] = []
        stop = threading.Event()

        def writer(worker: int) -> None:
            try:
                for i in range(60):
                    # Varying-length payloads make a truncation-tail race
                    # (a stale second document) more likely if writes are not atomic.
                    yaml_dump({"members": [f"u{worker}-{j}" for j in range(i % 12)], "n": i}, path)
            except BaseException as exc:
                errors.append(exc)
            finally:
                stop.set()

        def reader() -> None:
            try:
                while not stop.is_set():
                    data = yaml_load(path)
                    # A corrupt/doubled file would raise. A partial write would
                    # yield a non-dict. Either is a failure.
                    assert isinstance(data, dict)
                    assert "n" in data
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(w,)) for w in range(4)]
        threads += [threading.Thread(target=reader) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        assert not errors, f"concurrent YAML ops corrupted: {errors[0]!r}"

    def test_concurrent_dump_string_is_isolated(self):
        """Parallel yaml_dump_string calls must not bleed state across threads."""
        results: list[str] = []
        errors: list[BaseException] = []

        def dump(worker: int) -> None:
            try:
                for _ in range(200):
                    out = yaml_dump_string({"worker": worker, "items": list(range(worker + 3))})
                    # Each call must produce exactly ONE document for ITS data.
                    assert out.count("worker:") == 1
                    assert f"worker: {worker}" in out
                    results.append(out)
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=dump, args=(w,)) for w in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        assert not errors, f"concurrent yaml_dump_string corrupted: {errors[0]!r}"

    def test_dump_is_atomic_no_temp_left(self, tmp_path):
        path = tmp_path / "sub" / "out.yaml"
        yaml_dump({"a": 1}, path)
        assert yaml_load(path) == {"a": 1}
        # No stray temp file left beside the target.
        leftovers = [p.name for p in (tmp_path / "sub").iterdir() if p.name != "out.yaml"]
        assert leftovers == []


class _Colour(StrEnum):
    RED = "red"


def _nested(depth: int) -> dict:
    """A mapping nested *depth* levels deep."""
    doc: dict = {"leaf": "x"}
    for _ in range(depth - 1):
        doc = {"k": doc}
    return doc


# Data the writer raises on: a type it cannot represent, and nesting past the recursion limit.
_UNDUMPABLE = [
    pytest.param({"v": _Colour.RED}, id="unrepresentable"),
    pytest.param(_nested(1000), id="nested-past-the-recursion-limit"),
]

# Dumps cleanly but reads back as something else: a block scalar cannot hold a CR, and NEL
# is written as a character the reader takes for a line break.
_UNREADABLE = [
    pytest.param({"v": LiteralScalarString("a\r\nb\n")}, id="carriage-return-in-a-block"),
    pytest.param({"v": "\x85"}, id="next-line-character"),
]


@pytest.fixture
def reported():
    """A real metrics backend bound to the writer. tests/unit/conftest.py unbinds it after."""
    manager = create_metrics("test", backend="prometheus", enable_auto_update=False)
    write_health().bind(YamlWriteMetrics(manager))
    return manager


def _failures(manager, reason: str) -> float:
    for family in text_string_to_metric_families(manager.metrics_text):
        for sample in family.samples:
            if sample.name == WRITE_FAILURES and sample.labels.get("reason") == reason:
                return sample.value
    return 0.0


class TestAFailedDumpDoesNotBreakLaterWrites:
    """ruamel keeps a failed dump's open document on the thread's writer.

    Every later dump on that thread then wrote nothing: a file write replaced the file
    with an empty one and reported success, and a string dump returned ''.
    """

    @pytest.mark.parametrize("bad", _UNDUMPABLE)
    def test_the_next_file_write_keeps_its_content(self, tmp_path, reported, bad):
        path = tmp_path / "groups.yaml"

        with pytest.raises(YamlWriteError) as refused:
            yaml_dump(bad, tmp_path / "bad.yaml")
        yaml_dump({"members": ["alice"]}, path)

        assert refused.value.reason == "dump"
        assert path.read_text(encoding="utf-8") == "members:\n  - alice\n"

    @pytest.mark.parametrize("bad", _UNDUMPABLE)
    def test_the_next_string_dump_returns_its_text(self, reported, bad):
        with pytest.raises(YamlWriteError):
            yaml_dump_string(bad)

        assert yaml_dump_string({"a": 1}) == "a: 1\n"


class TestAWriteIsReadBackBeforeItLands:
    @pytest.mark.parametrize("bad", _UNREADABLE)
    def test_yaml_that_reads_back_differently_is_refused_and_the_old_file_kept(
        self, tmp_path, reported, bad
    ):
        path = tmp_path / "group.yaml"
        path.write_text("old: content\n", encoding="utf-8")

        with pytest.raises(YamlWriteError) as refused:
            yaml_dump(bad, path)

        assert refused.value.reason == "verify"
        assert path.read_text(encoding="utf-8") == "old: content\n"
        assert [p.name for p in tmp_path.iterdir()] == ["group.yaml"]

    @pytest.mark.parametrize("bad", _UNREADABLE)
    def test_a_string_that_reads_back_differently_is_refused(self, reported, bad):
        with pytest.raises(YamlWriteError) as refused:
            yaml_dump_string(bad)

        assert refused.value.reason == "verify"

    def test_values_that_read_back_as_equal_data_still_write(self, tmp_path):
        """A tuple reads back as a list and NaN never equals itself. Neither is a refusal."""
        path = tmp_path / "doc.yaml"

        yaml_dump({"pair": (1, 2), "ratio": float("nan"), "tags": {"a"}}, path)

        back = yaml_load(path)
        assert back["pair"] == [1, 2]
        assert back["ratio"] != back["ratio"]
        assert back["tags"] == {"a"}


class TestTextIsCheckedBeforeAWrite:
    @pytest.mark.parametrize(
        "text", ["", "a", "a: b # c", " a\n\tb ", "a\x00b", "a\u2028b", "\ufeffa"]
    )
    def test_text_a_file_keeps_comes_back(self, text):
        assert check_yaml_keeps(text) == text

    @pytest.mark.parametrize("text", ["a\x85b", "\x85", "a\ud800b"], ids=ascii)
    def test_other_text_is_refused_and_counts_as_no_failed_write(self, reported, text):
        with pytest.raises(ValueError, match="can't be stored"):
            check_yaml_keeps(text)

        assert _failures(reported, "dump") == _failures(reported, "verify") == 0
        assert yaml_dump_string({"a": 1}) == "a: 1\n"


@pytest.mark.parametrize(
    ("content", "fault"),
    [
        ("a: 1\nb: 2020-99-99\n", "the value of b is not valid"),
        ("a:\n  b:\n    c: !!int SECRET\n", "the value of c is not valid"),
        ("a: 1\na: SECRET\n", "line 2 is not valid"),
        ("a: 1\n<<<<<<< SECRET\n", "line 3 is not valid"),
        ("a: SECRET\x01\n", "its content is not valid"),
        ("- 2020-99-99\n", "its content is not valid"),
        ("a: &a {self: *a, b: 2020-99-99}\n", "the value of b is not valid"),
        ("a: &a {k: {up: *a, b: 2020-99-99}}\n", "the value of b is not valid"),
        ("? {p: SECRET}\n: 2020-99-99\n", "line 1 is not valid"),
        ("$2b$12$SECRET: 2020-99-99\n", "the value of a key is not valid"),
        (_LAUGHS, "it nests too deep, or its aliases loop or expand too far"),
        (
            f"m: {{b: [{{{_merges(5)[:-1].replace(chr(10), ', ')}}}]}}\nx: 2020-99-99\n",
            "the value of m is not valid",
        ),
    ],
)
def test_a_fault_names_the_key_or_line_and_no_value(content, fault):
    with pytest.raises(STORED_YAML_ERRORS):
        yaml_load_string(content)

    assert yaml_fault(content) == fault


@pytest.mark.parametrize(
    ("content", "says"),
    [
        pytest.param("a: 1\nb: ['SECRET\n", "ScannerError|line 3", id="unclosed_quote"),
        pytest.param("a: [SECRET\nb: 1\n", "ParserError|line 2", id="unclosed_list"),
        pytest.param("a: *SECRET\n", "ComposerError|line 1", id="unknown_alias"),
        pytest.param("a: 1\nSECRET: 1\nSECRET: 2\n", "DuplicateKeyError|line 3", id="key_twice"),
        pytest.param("a: 1\na: SECRET\n", "DuplicateKeyError|line 2", id="value_twice"),
        pytest.param("a: !SECRET x\n", "ConstructorError|line 1", id="unknown_tag"),
        pytest.param("a: !!int SECRET\n", "hunt.yaml: ValueError", id="not_a_number"),
        pytest.param("a: !!bool SECRET\n", "hunt.yaml: a value", id="not_a_bool"),
        pytest.param("a: !!omap [{SECRET: 1}, {SECRET: 2}]\n", "hunt.yaml: a value", id="omap"),
        pytest.param("a: 9999-12-31T23:59:59.9999999Z\n", "hunt.yaml: a value", id="past_9999"),
        pytest.param("a: SECRET\x07\n", "", id="control_character"),
    ],
)
def test_a_load_error_says_its_kind_and_line_and_no_content(tmp_path, content, says):
    path = tmp_path / "hunt.yaml"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(STORED_YAML_ERRORS) as raised:
        yaml_load(path)

    assert "SECRET" not in "".join(traceback.format_exception(raised.value))
    for part in says.split("|"):
        assert part in str(raised.value)


def test_content_that_loads_has_no_fault():
    assert yaml_fault("a: 1\n") == ""


class TestARefusedWriteIsReported:
    def test_each_refusal_is_counted_by_reason(self, tmp_path, reported):
        for bad in ({"v": _Colour.RED}, {"v": "\x85"}, {"v": LiteralScalarString("a\r\n")}):
            with pytest.raises(YamlWriteError):
                yaml_dump(bad, tmp_path / "doc.yaml")

        assert _failures(reported, "dump") == 1.0
        assert _failures(reported, "verify") == 2.0

    def test_a_refused_file_is_degraded_until_it_next_writes(self, tmp_path, reported):
        path = tmp_path / "doc.yaml"

        with pytest.raises(YamlWriteError):
            yaml_dump({"v": "\x85"}, path)
        refused = write_health().degraded()
        yaml_dump({"v": "fine"}, path)

        assert [(e.target, e.reason) for e in refused] == [(str(path), "verify")]
        assert write_health().degraded() == []

    def test_a_string_dump_with_no_target_is_counted_but_degrades_nothing(self, reported):
        with pytest.raises(YamlWriteError):
            yaml_dump_string({"v": "\x85"})

        assert _failures(reported, "verify") == 1.0
        assert write_health().degraded() == []


def test_files_are_read_and_written_as_utf8_whatever_the_locale(tmp_path):
    """Under a C locale with UTF-8 mode off, the default text encoding is ASCII."""
    path = tmp_path / "doc.yaml"
    script = (
        "import sys; from dfe_engine.yaml_utils import yaml_dump, yaml_load; "
        "city = 'Li\\u00e8ge'; yaml_dump({'city': city}, sys.argv[1]); "
        "print(yaml_load(sys.argv[1])['city'] == city)"
    )
    env = {**os.environ, "LC_ALL": "C", "PYTHONUTF8": "0"}

    result = subprocess.run(
        [sys.executable, "-X", "utf8=0", "-c", script, str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "True"
    assert path.read_bytes() == b"city: Li\xc3\xa8ge\n"


class TestDeepMerge:
    def test_simple_override(self):
        base = {"a": 1}
        result = deep_merge(base, {"a": 2})
        assert result["a"] == 2

    def test_add_new_key(self):
        base = {"a": 1}
        deep_merge(base, {"b": 2})
        assert base == {"a": 1, "b": 2}

    def test_nested_dict_merge(self):
        base = {"a": {"x": 1}}
        deep_merge(base, {"a": {"y": 2}})
        assert base == {"a": {"x": 1, "y": 2}}

    def test_an_override_list_replaces_the_base_list(self):
        base = {"items": [1, 2]}
        deep_merge(base, {"items": [3, 4]})
        assert base["items"] == [3, 4]

    def test_a_nested_override_list_replaces_the_base_list(self):
        base = {"kafka": {"brokers": ["localhost:9092"], "acks": "all"}}
        deep_merge(base, {"kafka": {"brokers": ["kafka.dfe:9092"]}})
        assert base == {"kafka": {"brokers": ["kafka.dfe:9092"], "acks": "all"}}

    def test_an_empty_override_list_empties_the_base_list(self):
        base = {"items": [1, 2]}
        deep_merge(base, {"items": []})
        assert base["items"] == []

    def test_set_union(self):
        base = {"tags": {1, 2}}
        deep_merge(base, {"tags": {2, 3}})
        assert base["tags"] == {1, 2, 3}

    def test_type_mismatch_override(self):
        base = {"a": [1, 2]}
        deep_merge(base, {"a": "replaced"})
        assert base["a"] == "replaced"

    def test_returns_base(self):
        base = {"a": 1}
        result = deep_merge(base, {"b": 2})
        assert result is base

    def test_deeply_nested(self):
        base = {"a": {"b": {"c": 1}}}
        deep_merge(base, {"a": {"b": {"d": 2}}})
        assert base == {"a": {"b": {"c": 1, "d": 2}}}

    def test_empty_override(self):
        base = {"a": 1}
        deep_merge(base, {})
        assert base == {"a": 1}

    def test_empty_base(self):
        base = {}
        deep_merge(base, {"a": 1})
        assert base == {"a": 1}


def _count_parses(monkeypatch) -> list[str]:
    """The name of each stream ruamel parses from here on."""
    from ruamel.yaml import YAML

    parsed = []
    load = YAML.load

    def counting_load(self, stream):
        parsed.append(stream.name)
        return load(self, stream)

    monkeypatch.setattr(YAML, "load", counting_load)
    return parsed


class TestYamlLoadCached:
    """A cached parse is reused only while the file is demonstrably the one parsed."""

    def test_an_unchanged_file_is_parsed_once(self, tmp_path, monkeypatch):
        path = tmp_path / "a.yaml"
        path.write_text("k: v\n", encoding="utf-8")
        parsed = _count_parses(monkeypatch)

        assert [yaml_load_cached(path) for _ in range(3)] == [{"k": "v"}] * 3
        assert parsed == [str(path)]

    def test_a_replaced_file_of_the_same_size_is_read_again(self, tmp_path):
        path = tmp_path / "a.yaml"
        path.write_text("k: one\n", encoding="utf-8")
        assert yaml_load_cached(path) == {"k": "one"}

        yaml_dump({"k": "two"}, path)

        assert yaml_load_cached(path) == {"k": "two"}

    @pytest.mark.parametrize("restore_mtime", [False, True], ids=["new mtime", "old mtime"])
    def test_an_in_place_rewrite_of_the_same_size_is_read_again(self, tmp_path, restore_mtime):
        path = tmp_path / "a.yaml"
        path.write_text("k: one\n", encoding="utf-8")
        before = path.stat()
        assert yaml_load_cached(path) == {"k": "one"}

        path.write_text("k: two\n", encoding="utf-8")
        if restore_mtime:
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
            after = path.stat()
            assert (after.st_ino, after.st_mtime_ns, after.st_size) == (
                before.st_ino,
                before.st_mtime_ns,
                before.st_size,
            )

        assert yaml_load_cached(path) == {"k": "two"}

    def test_a_large_file_is_never_kept(self, tmp_path, monkeypatch):
        import dfe_engine.yaml_utils as yaml_utils

        path = tmp_path / "a.yaml"
        path.write_text("k: " + "x" * yaml_utils._PARSED_MAX_FILE_BYTES + "\n", encoding="utf-8")
        parsed = _count_parses(monkeypatch)

        yaml_load_cached(path)
        yaml_load_cached(path)

        assert parsed == [str(path)] * 2

    def test_a_file_that_grows_past_the_limit_after_the_size_check_is_not_kept(
        self, tmp_path, monkeypatch
    ):
        import dfe_engine.yaml_utils as yaml_utils

        path = tmp_path / "a.yaml"
        path.write_text("k: small\n", encoding="utf-8")
        big = "k: " + "x" * yaml_utils._PARSED_MAX_FILE_BYTES + "\n"
        read_bytes = Path.read_bytes

        def grow_then_read(self):
            self.write_text(big, encoding="utf-8")
            return read_bytes(self)

        monkeypatch.setattr(Path, "read_bytes", grow_then_read)
        assert yaml_load_cached(path) == {"k": "x" * yaml_utils._PARSED_MAX_FILE_BYTES}

        assert str(path) not in yaml_utils._parsed._held

    def test_a_file_with_anchors_is_never_kept(self, tmp_path, monkeypatch):
        path = tmp_path / "a.yaml"
        path.write_text(
            "base: &b {a: 1, b: 2}\n" + "".join(f"m{n}: {{<<: *b}}\n" for n in range(50)),
            encoding="utf-8",
        )
        parsed = _count_parses(monkeypatch)

        first = yaml_load_cached(path)
        yaml_load_cached(path)

        assert first["m49"] == {"a": 1, "b": 2}
        assert parsed == [str(path)] * 2

    def test_a_caller_cannot_change_what_the_next_caller_gets(self, tmp_path):
        path = tmp_path / "a.yaml"
        path.write_text("k: [1, 2]\n", encoding="utf-8")

        first = yaml_load_cached(path)
        first["k"].append(3)
        first["extra"] = True

        assert yaml_load_cached(path) == {"k": [1, 2]}

    def test_a_missing_file_raises(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            yaml_load_cached(tmp_path / "gone.yaml")

    def test_a_removed_file_is_not_served_from_the_cache(self, tmp_path):
        path = tmp_path / "a.yaml"
        path.write_text("k: v\n", encoding="utf-8")
        yaml_load_cached(path)

        path.rename(tmp_path / "moved.yaml")

        with pytest.raises(FileNotFoundError):
            yaml_load_cached(path)

    def test_invalid_yaml_raises_every_time(self, tmp_path):
        path = tmp_path / "a.yaml"
        path.write_text("k: [unclosed\n", encoding="utf-8")

        for _ in range(2):
            with pytest.raises(YAMLError, match=str(path)):
                yaml_load_cached(path)


@pytest.mark.parametrize(
    ("kept", "load"), [("_parsed", yaml_load_cached), ("_schemas", yaml_load_kept)]
)
class TestTheByteLimit:
    """Kept parses go, the least recently used first, past a limit in bytes of source."""

    def _limit(self, monkeypatch, kept: str, files: int):
        import dfe_engine.yaml_utils as yaml_utils

        cache = yaml_utils._KeptParses(files * yaml_utils._PARSED_MIN_CHARGE)
        monkeypatch.setattr(yaml_utils, kept, cache)
        return cache

    def test_the_least_recently_used_file_goes_first(self, tmp_path, monkeypatch, kept, load):
        cache = self._limit(monkeypatch, kept, 2)
        a, b, c = (tmp_path / f"{name}.yaml" for name in "abc")
        for path in (a, b, c):
            path.write_text(f"k: {path.stem}\n", encoding="utf-8")
        for path in (a, b, a, c):
            load(path)
        parsed = _count_parses(monkeypatch)

        assert [load(path)["k"] for path in (c, a, b)] == ["c", "a", "b"]

        assert parsed == [str(b)]
        assert cache._bytes <= cache._max_bytes

    def test_an_edited_file_counts_once(self, tmp_path, monkeypatch, kept, load):
        cache = self._limit(monkeypatch, kept, 4)
        path = tmp_path / "a.yaml"
        for n in range(20):
            path.write_text(f"k: {n}\n", encoding="utf-8")
            assert load(path) == {"k": n}

        assert (cache.cache_info().currsize, cache._bytes) == (1, cache._max_bytes // 4)

    def test_empty_files_still_count(self, tmp_path, monkeypatch, kept, load):
        cache = self._limit(monkeypatch, kept, 4)
        for n in range(20):
            path = tmp_path / f"{n}.yaml"
            path.write_text("", encoding="utf-8")
            load(path)

        assert cache.cache_info().currsize == 4

    def test_a_file_over_the_limit_leaves_the_others_kept(self, tmp_path, monkeypatch, kept, load):
        cache = self._limit(monkeypatch, kept, 2)
        small, large = tmp_path / "small.yaml", tmp_path / "large.yaml"
        small.write_text("k: 1\n", encoding="utf-8")
        large.write_text(f"k: {'x' * cache._max_bytes}\n", encoding="utf-8")

        load(small)
        load(large)

        assert list(cache._held) == [str(small)]


class TestYamlLoadKept:
    """A parse is reused for as long as the file holds the same bytes."""

    def test_a_file_is_parsed_once_until_it_is_edited(self, tmp_path, monkeypatch):
        path = tmp_path / "a.yaml"
        path.write_text("k: one\n", encoding="utf-8")
        parsed = _count_parses(monkeypatch)

        assert [yaml_load_kept(path), yaml_load_kept(path)] == [{"k": "one"}] * 2
        path.write_text("k: two\n", encoding="utf-8")
        assert yaml_load_kept(path) == {"k": "two"}

        assert parsed == [str(path)] * 2

    def test_a_caller_cannot_change_what_the_next_caller_gets(self, tmp_path):
        path = tmp_path / "a.yaml"
        path.write_text("k: [1, 2]\n", encoding="utf-8")
        yaml_load_kept(path)["k"].append(3)
        yaml_load_kept(path)["k"].append(4)
        assert yaml_load_kept(path) == {"k": [1, 2]}


@pytest.mark.parametrize(
    "refused",
    [
        "k0:\n  in: {0o17: [ ],\n    : [{010: {},\n    null: []}],\n"
        "    ?: {a: {2024-01-01: <<},: 1.5}}\nk1:\n  in: {null: 'q'}\n",
        'k0:\n  - [[[[]],\n    [{"k": []}],\n    []],\n    [{},\n    x y,\n    {}]]\n'
        "k1:\n  in: [[ ],\n    {<<: yes},\n    [ ]]\nk2: =\n",
    ],
    ids=["duplicate_key", "bad_merge"],
)
@pytest.mark.parametrize(
    "load",
    [
        yaml_load_string,
        lambda text: yaml_load_bytes(text.encode(), "f.yaml"),
        lambda text: yaml_load_stored(text.encode(), "f.yaml"),
    ],
    ids=["string", "bytes", "stored"],
)
def test_a_good_document_is_read_after_a_refused_one(load, refused):
    with pytest.raises(YAMLError):
        load(refused)

    assert yaml_load_string("k0:\n  in: {}\nk1:\n  - []\n") == {"k0": {"in": {}}, "k1": [[]]}
    assert yaml_dump_string({"k": []}) == "k: []\n"


def _outcome(load, raw: bytes) -> str:
    """What *load* makes of *raw*, types and key order included, or how it refuses it."""
    try:
        return repr(load(raw, "f.yaml"))
    except STORED_YAML_ERRORS as exc:
        return f"{type(exc).__name__}: {exc}"


class TestYamlLoadStored:
    """It reads through libyaml only what libyaml and ruamel read the same way."""

    @pytest.mark.parametrize(
        "text",
        [
            "k: yes\nl: on\nm: No\n",
            "k: 010\nl: 0o17\nm: 0x1A\nn: 1_000\no: 1:30\np: 1.5\nq: .inf\n",
            "k: 2024-01-01\n",
            "k: 1\nk: 2\n",
            "1: a\ntrue: b\n",
            "a: &a [1]\nb: *a\n",
            "a: &a {x: 1}\nb: {<<: *a}\n",
            "a: !!int '7'\n",
            "a: !custom x\n",
            "a: {b:1}\n",
            "a: [b?, c]\n",
            "a: [?:]\n",
            'a: ["*":]\n',
            "{a: {}, b: [], c: 0o17}\n",
            "a: {b:1, c: {}}\n",
            "a: {x: [], y: z:}\n",
            "a: [b?, []]\n",
            "a: [[], b:, c]\n",
            'a: ["k":[]]\n',
            "a: [[[]], {}]\nb: []\n",
            "a: []\nb: [{}, c:]\n",
            "? [1]\n: x\n",
            "a: 1\n---\nb: 2\n",
            "- a\n",
            "just words\n",
            "",
            "a: |\n  \n   b\n",
            "a: >#c\n  b\n",
            "a: |-\n...\n",
            "a:\tb\n",
            "a: x\x85y\n",
            "%YAML 1.1\n---\na: yes\n",
            "a: [1\n",
            "a: \x01\n",
            "[" * 5000 + "]" * 5000,
            "k:\n" + "".join(f"{' ' * n}- \n" for n in range(1, 2000)),
            "- " * 5000 + "x",
            "k:\n  " + "- " * 600 + "x",
            _LAUGHS,
        ],
    )
    def test_it_gives_what_ruamel_gives(self, text):
        raw = text.encode()
        assert _outcome(yaml_load_stored, raw) == _outcome(yaml_load_bytes, raw)

    def test_a_version_directive_holds_for_its_own_document_alone(self):
        assert yaml_load_stored(b"%YAML 1.1\n---\nk: yes\n", "f.yaml") == {"k": True}

        assert yaml_load_string("k: yes\n") == {"k": "yes"}
        assert yaml_dump_string({"k": "no more"}) == "k: no more\n"

    @pytest.mark.parametrize("word", ["on", "No", "1:30", "0o17", "~", "", "2026-01-01", "1_000"])
    def test_a_string_reads_back_as_one_in_either_yaml_version(self, word):
        text = yaml_dump_string({"k": word, word: ["plain"]})

        assert yaml_load_string(text) == {"k": word, word: ["plain"]}
        assert yaml.safe_load(text) == {"k": word, word: ["plain"]}
        assert "- plain\n" in text

    def test_what_is_not_utf8_is_refused(self, tmp_path):
        with pytest.raises(UnicodeDecodeError):
            yaml_load_stored(b"k: \xff\n", "f.yaml")
        (tmp_path / "f.yaml").write_bytes(b"k: \xff\n")
        with pytest.raises(YamlValueError, match="not UTF-8"):
            yaml_load(tmp_path / "f.yaml")

    def test_what_the_engine_writes_is_read_without_ruamel(self, monkeypatch):
        doc = {
            "id": "one",
            "title": "a: b # c",
            "on": True,
            "count": -3,
            "none": None,
            "day": "2024-01-01",
            "body": "detection:\n    cmd: ' -x '\n\n# why\n",
            "tags": ["attack.t1059.001", "yes"],
            "empty": [],
            "nested": {"rules": [{"rule_name": "wef_core_one", "orgs": "a"}]},
        }
        raw = yaml_dump_string(doc).encode()
        parsed = _count_parses(monkeypatch)

        assert yaml_load_stored(raw, "f.yaml") == doc
        assert parsed == []


class TestYamlLoadScoped:
    """A parse is reused inside a scope, and never once the outermost scope exits."""

    def test_a_file_is_parsed_once_a_scope_and_again_after_it(self, tmp_path, monkeypatch):
        path = tmp_path / "a.yaml"
        path.write_text("k: [v]\n", encoding="utf-8")
        parsed = _count_parses(monkeypatch)

        with yaml_parse_scope():
            with yaml_parse_scope():
                assert yaml_load_scoped(path) == {"k": ["v"]}
            assert yaml_load_scoped(path) == {"k": ["v"]}
        assert yaml_load_scoped(path) == {"k": ["v"]}

        assert parsed == [str(path)] * 2

    def test_plain_yaml_is_left_to_the_fast_parser(self, tmp_path, monkeypatch):
        path = tmp_path / "a.yaml"
        path.write_text("k: v\n", encoding="utf-8")
        parsed = _count_parses(monkeypatch)

        with yaml_parse_scope():
            assert yaml_load_scoped(path) == {"k": "v"}

        assert parsed == []

    def test_a_file_rewritten_inside_a_scope_is_read_again(self, tmp_path):
        path = tmp_path / "a.yaml"
        path.write_text("k: one\n", encoding="utf-8")
        with yaml_parse_scope():
            assert yaml_load_scoped(path) == {"k": "one"}
            path.write_text("k: two\n", encoding="utf-8")
            assert yaml_load_scoped(path) == {"k": "two"}

    @pytest.mark.parametrize("kept_by", ["a read", "a write"])
    def test_a_caller_cannot_change_what_the_next_caller_gets(self, tmp_path, kept_by):
        path = tmp_path / "a.yaml"
        path.write_text("k: [1, 2]\n", encoding="utf-8")
        with yaml_parse_scope():
            if kept_by == "a write":
                written = {"k": [1, 2]}
                yaml_dump(written, path)
                written["k"].append(9)
            yaml_load_scoped(path)["k"].append(3)
            first = yaml_load_scoped(path)
            first["k"].append(4)
            assert yaml_load_scoped(path) == {"k": [1, 2]}

    def test_a_file_written_in_a_scope_is_not_parsed_again(self, tmp_path, monkeypatch):
        path = tmp_path / "a.yaml"
        parsed = _count_parses(monkeypatch)
        with yaml_parse_scope():
            yaml_dump({"k": "one"}, path)
            assert yaml_load_scoped(path) == {"k": "one"}
            assert parsed == ["<string>"], "the read-back that guards the write, and no other"

            path.write_text("k: [two]\n", encoding="utf-8")
            assert yaml_load_scoped(path) == {"k": ["two"]}

        assert parsed == ["<string>", str(path)]

    @pytest.mark.parametrize(
        ("body", "error"),
        [(None, FileNotFoundError), ("k: [unclosed\n", YAMLError)],
        ids=["missing", "invalid"],
    )
    def test_a_bad_file_raises_every_time(self, tmp_path, body, error):
        path = tmp_path / "a.yaml"
        if body is not None:
            path.write_text(body, encoding="utf-8")
        with yaml_parse_scope():
            for _ in range(2):
                with pytest.raises(error, match=str(path)):
                    yaml_load_scoped(path)
