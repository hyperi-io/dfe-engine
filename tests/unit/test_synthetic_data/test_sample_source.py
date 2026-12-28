#  Project:      dfe-engine
#  File:         tests/unit/test_synthetic_data/test_sample_source.py
#  Purpose:      Lookalike generation: shape kept, identities never replayed
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

import json
from datetime import UTC, datetime

import pytest

from dfe_engine.source import catalogue as source_catalogue_module
from dfe_engine.synthetic_data.models import SyntheticDataError
from dfe_engine.synthetic_data.sample_source import SampleEventFactory
from tests.unit.test_source.factories import make_source_catalogue

FIXED_END = datetime(2026, 8, 18, 12, 0, 0, tzinfo=UTC)

SAMPLE_USERS = ("derek.real", "kaz.real", "damien.real")
SAMPLE_PRIVATE_IPS = ("192.168.7.10", "192.168.7.11", "192.168.7.12")
SAMPLE_PUBLIC_IPS = ("203.0.113.5", "203.0.113.9")
SAMPLE_UUIDS = (
    "11111111-2222-3333-4444-555555555555",
    "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
)


def sample_rows(n: int = 60) -> list[dict]:
    rows = []
    for i in range(n):
        rows.append(
            {
                "timestamp": f"2026-08-18T09:{i % 60:02d}:00.000Z",
                "user": SAMPLE_USERS[i % 3],
                "action": "login" if i % 4 else "logout",
                "bytes": 100 + i * 7,
                "session_id": SAMPLE_UUIDS[i % 2],
                "source": {"ip": SAMPLE_PRIVATE_IPS[i % 3]},
                "message": (
                    f"Failed password for {SAMPLE_USERS[i % 3]} "
                    f"from {SAMPLE_PUBLIC_IPS[i % 2]} port {2000 + i} ssh2"
                ),
            }
        )
    return rows


@pytest.fixture
def events() -> list[dict]:
    factory = SampleEventFactory(rows=sample_rows(), seed=42)
    return factory.events(80, end=FIXED_END)


class TestLookalikeShape:
    def test_events_keep_the_sample_shape(self, events):
        for event in events:
            json.dumps(event)
            assert set(event) >= {
                "timestamp",
                "user",
                "action",
                "bytes",
                "session_id",
                "source",
                "message",
                "tags",
            }
            assert event["tags"]["synthetic"] is True
            assert event["timestamp"].endswith("Z")

    def test_enum_vocabulary_replayed(self, events):
        actions = {e["action"] for e in events}
        assert actions == {"login", "logout"}

    def test_numeric_range_fitted(self, events):
        values = [e["bytes"] for e in events]
        assert min(values) >= 100
        assert max(values) <= 100 + 59 * 7

    def test_message_structure_kept(self, events):
        for event in events:
            assert event["message"].startswith("Failed password for ")
            assert event["message"].endswith("ssh2")


class TestIdentityScrub:
    def test_ips_never_replayed(self, events):
        sample_ips = set(SAMPLE_PRIVATE_IPS) | set(SAMPLE_PUBLIC_IPS)
        for event in events:
            assert event["source"]["ip"] not in sample_ips

    def test_usernames_never_replayed(self, events):
        for event in events:
            assert event["user"] not in SAMPLE_USERS

    def test_uuids_never_replayed(self, events):
        for event in events:
            assert event["session_id"] not in SAMPLE_UUIDS

    def test_free_text_scrubbed(self, events):
        for event in events:
            message = event["message"]
            for ip in (*SAMPLE_PRIVATE_IPS, *SAMPLE_PUBLIC_IPS):
                assert ip not in message
            for user in SAMPLE_USERS:
                assert user not in message

    def test_hostnameish_key_synthesised_not_replayed(self):
        # "workstation" has no validating regex - the key NAME must force
        # synthesis so the real machine names never replay as enum vocab.
        rows = [
            {"workstation": name, "action": "login"}
            for name in ("CORP-DC01", "LT-DEREK", "CORP-DC02") * 20
        ]
        events = SampleEventFactory(rows=rows, seed=4).events(60, end=FIXED_END)
        for event in events:
            assert event["workstation"] not in ("CORP-DC01", "LT-DEREK", "CORP-DC02")

    @pytest.mark.parametrize(
        "macs",
        [
            pytest.param(("aa:bb:cc:00:11:22", "aa:bb:cc:00:11:23"), id="colon"),
            pytest.param(("AA-BB-CC-00-11-22", "AA-BB-CC-00-11-23"), id="dash"),
            pytest.param(("aabb.cc00.1122", "aabb.cc00.1123"), id="cisco-dotted"),
        ],
    )
    def test_macs_never_replayed_in_any_form(self, macs):
        # "link" names no identity, so only the values can mark it as MACs.
        rows = [
            {"link": mac, "message": f"carrier up on {mac} after {i} retries"}
            for i, mac in enumerate(macs * 20)
        ]
        events = SampleEventFactory(rows=rows, seed=6).events(30, end=FIXED_END)
        for event in events:
            assert event["link"] not in macs
            for mac in macs:
                assert mac not in event["message"]

    @pytest.mark.parametrize(
        "local",
        [
            pytest.param("o'brienzq", id="apostrophe"),
            pytest.param("first.lastzq+tag", id="plus-tag"),
            pytest.param("zq", id="short"),
        ],
    )
    def test_emails_in_free_text_scrubbed_whole(self, local):
        # "zq" appears in no synthetic name, and a partial scrub leaves the apostrophe.
        lines = [f"mail from {local}.{i}@example.ie accepted" for i in range(20)]
        events = SampleEventFactory(lines=lines, seed=8).events(20, end=FIXED_END)
        for event in events:
            assert "zq" not in event["message"]
            assert "'" not in event["message"]
            assert "example.ie" not in event["message"]

    def test_snowflake_ids_stay_numeric(self):
        rows = [{"message_id": 113343747278665136 + i, "level": "info"} for i in range(30)]
        events = SampleEventFactory(rows=rows, seed=4).events(20, end=FIXED_END)
        low, high = 113343747278665136, 113343747278665136 + 29
        for event in events:
            assert low <= event["message_id"] <= high


def _tagged(dataset: str) -> dict:
    return {"_tags": {"hyperi": {"dataset": dataset}}}


def _routing(event: dict) -> tuple[str | None, str | None]:
    """The tag and MSGID an agent source matches on."""
    tags = event.get("_tags") or {}
    return tags.get("hyperi", {}).get("dataset"), event.get("msgid")


_DATASET_PLACES = [
    ("data_stream", "dataset"),
    ("event", "dataset"),
    ("attributes", "hyperi_dataset"),
    ("LogAttributes", "hyperi_dataset"),
]


class TestDatasetReplay:
    """A source matches on the dataset, so a lookalike has one its sample had."""

    @pytest.fixture(autouse=True)
    def _catalogue(self, monkeypatch):
        held = make_source_catalogue()
        monkeypatch.setattr(source_catalogue_module, "source_catalogue", lambda: held)

    @staticmethod
    def _events(*samples: dict, count: int = 60) -> list[dict]:
        rows = [{"message": f"line {i}", **row} for i in range(10) for row in samples]
        return SampleEventFactory(rows=rows, seed=5).events(count, end=FIXED_END)

    @pytest.mark.parametrize(("field", "key"), _DATASET_PLACES)
    def test_a_beats_or_otlp_dataset(self, field, key):
        for event in self._events({field: {key: "okta.system"}}):
            assert event[field] == {key: "okta.system"}

    @pytest.mark.parametrize(
        "samples",
        [
            [{"msgid": "macos.audit"}],
            [{**_tagged("macos.audit"), "msgid": "macos.audit"}],
            [_tagged("macos.audit"), {"msgid": "macos.audit"}],
            [
                {**_tagged("macos.audit"), "msgid": "macos.audit"},
                {**_tagged("macos.log"), "msgid": "macos.log"},
            ],
            [{**_tagged("macos.log"), "msgid": "macos.audit"}],
            [_tagged("macos.log"), {"appname": "sshd"}],
        ],
    )
    def test_the_tag_and_msgid_are_replayed_together(self, samples):
        events = self._events(*samples)
        assert {_routing(event) for event in events} == {_routing(row) for row in samples}

    def test_a_dataset_msgid_leaves_the_text_alone(self):
        for event in self._events({"msgid": "macos.audit", "message": "macos.audit started"}):
            assert event["message"] == "macos.audit started"

    @pytest.mark.parametrize("msgid", ["web01.corp.example", "derek@example.com", "192.168.7.10"])
    def test_a_msgid_that_is_no_dataset_is_scrubbed(self, msgid):
        events = self._events({"msgid": msgid}, {"msgid": "macos.audit"})
        assert msgid not in {event["msgid"] for event in events}
        assert "macos.audit" in {event["msgid"] for event in events}

    @pytest.mark.parametrize(
        "value",
        [
            "derek@example.com",
            "192.168.7.10",
            "WEB-01.corp.example",
            "web01.corp.example",
            "aabb.cc00.1122",
        ],
    )
    @pytest.mark.parametrize(("field", "key"), _DATASET_PLACES)
    def test_an_identity_in_a_dataset_field_is_scrubbed(self, field, key, value):
        for event in self._events({field: {key: value}}):
            assert event[field][key] != value

    def test_tokens_are_scrubbed_beside_a_value_with_a_space(self):
        tokens = [f"{n:032x}" for n in range(1, 25)]
        rows = [{"session": value} for value in [*tokens, "not available"]]
        events = SampleEventFactory(rows=rows, seed=5).events(60, end=FIXED_END)
        assert not set(tokens) & {event["session"] for event in events}

    def test_a_literal_dotted_key_is_scrubbed(self):
        # The receiver walks nested objects, so no source matches on this key.
        for event in self._events({"data_stream.dataset": "okta.system"}):
            assert event["data_stream.dataset"] != "okta.system"

    def test_a_missing_catalogue_scrubs_the_msgid(self, monkeypatch):
        def missing() -> None:
            raise source_catalogue_module.SourceCatalogueError("no catalogue")

        monkeypatch.setattr(source_catalogue_module, "source_catalogue", missing)
        for event in self._events({"msgid": "macos.audit"}):
            assert event["msgid"] != "macos.audit"

    def test_a_sample_of_only_a_dataset(self):
        factory = SampleEventFactory(rows=[_tagged("macos.audit")], seed=5)
        assert _routing(factory.event(when=FIXED_END)) == ("macos.audit", None)


class TestModesAndEdges:
    def test_lines_mode_scrubs_messages(self):
        lines = [
            f"Accepted password for {user} from {ip} port 22 ssh2"
            for user in SAMPLE_USERS
            for ip in SAMPLE_PUBLIC_IPS
        ]
        factory = SampleEventFactory(lines=lines, seed=7)
        events = factory.events(30, end=FIXED_END)
        for event in events:
            assert event["tags"]["synthetic"] is True
            assert event["message"].startswith("Accepted password for ")
            for ip in SAMPLE_PUBLIC_IPS:
                assert ip not in event["message"]

    def test_string_tags_become_a_list_carrying_the_marker(self):
        rows = [{"message": f"line {i}", "tags": "forwarded"} for i in range(20)]
        events = SampleEventFactory(rows=rows, seed=5).events(10, end=FIXED_END)
        for event in events:
            assert event["tags"] == ["forwarded", "synthetic"]

    def test_list_tags_in_the_sample_still_yield_a_list_with_the_marker(self):
        rows = [{"message": f"line {i}", "tags": ["a", "b"]} for i in range(20)]
        events = SampleEventFactory(rows=rows, seed=5).events(10, end=FIXED_END)
        for event in events:
            assert event["tags"] == ["synthetic"]

    def test_object_tags_in_the_sample_take_the_marker_key(self):
        rows = [{"message": f"line {i}", "tags": {"env": "prod"}} for i in range(20)]
        events = SampleEventFactory(rows=rows, seed=5).events(10, end=FIXED_END)
        for event in events:
            assert event["tags"] == {"env": "prod", "synthetic": True}

    @pytest.mark.parametrize(
        ("sampled", "marked"),
        [
            ({"_tags": {"site": "syd"}}, {"_tags": {"site": "syd", "synthetic": True}}),
            ({"_tags": "forwarded"}, {"_tags": ["forwarded", "synthetic"]}),
            ({"_tags": ["a"]}, {"_tags": ["synthetic"]}),
            ({"_tags": {"synthetic": False}}, {"_tags": {"synthetic": True}}),
            ({"_tags": {"synthetic": None}}, {"tags": {"synthetic": True}}),
            ({"_tags": {"synthetic": {"by": "lab"}}}, {"_tags": {"synthetic": True}}),
            ({"tags": {"synthetic": False}}, {"tags": {"synthetic": True}}),
            (
                {"_tags": {"site": "syd"}, "tags": "forwarded"},
                {"_tags": {"site": "syd", "synthetic": True}, "tags": ["forwarded", "synthetic"]},
            ),
            (
                {"_tags": "forwarded", "tags": {"synthetic": False}},
                {"_tags": ["forwarded", "synthetic"], "tags": {"synthetic": True}},
            ),
            (
                {"_tags": ["a"], "tags": ["b"]},
                {"_tags": ["synthetic"], "tags": ["synthetic"]},
            ),
            (
                {"_tags": {"site": "syd"}, "tags": 5},
                {"_tags": {"site": "syd", "synthetic": True}, "tags": 5},
            ),
        ],
    )
    def test_the_marker_is_in_each_field_the_header_may_read_first(self, sampled, marked):
        rows = [{"message": f"line {i}", **sampled} for i in range(20)]
        for event in SampleEventFactory(rows=rows, seed=5).events(10, end=FIXED_END):
            assert {key: event[key] for key in ("_tags", "tags") if key in event} == marked

    def test_a_caller_tag_never_unsets_the_marker(self):
        factory = SampleEventFactory(rows=sample_rows(), seed=5, tags={"synthetic": False})
        assert factory.event(when=FIXED_END)["tags"] == {"synthetic": True}

    def test_extra_tags_go_in_the_field_the_header_reads_first(self):
        rows = [{"message": f"line {i}", "_tags": {"site": "syd"}, "tags": "x"} for i in range(20)]
        factory = SampleEventFactory(rows=rows, seed=5, tags={"scenario": "demo-1"})
        event = factory.event(when=FIXED_END)
        assert event["_tags"] == {"site": "syd", "scenario": "demo-1", "synthetic": True}
        assert event["tags"] == ["x", "synthetic"]

    def test_no_marker_leaves_the_tags_as_sampled(self):
        rows = [{"message": f"line {i}", "_tags": {"a": "b"}, "tags": "x"} for i in range(20)]
        factory = SampleEventFactory(
            rows=rows, seed=5, tags={"scenario": "demo-1"}, mark_synthetic=False
        )
        event = factory.event(when=FIXED_END)
        assert (event["_tags"], event["tags"]) == ({"a": "b", "scenario": "demo-1"}, "x")

    @pytest.mark.parametrize(
        "samples",
        [
            [{"_tags": "forwarded"}, {"_tags": {"hyperi": {"dataset": "macos.audit"}}}],
            [{"_tags": {"hyperi": "x"}}, {"_tags": {"hyperi": {"dataset": "macos.audit"}}}],
            [{"_tags": ["a"]}, {"_tags": {"site": "syd"}}, {"_tags": "forwarded"}],
            [{"event": "login"}, {"event": {"dataset": "okta.system"}}],
            [{"host": "lab-7"}, {"host": {"os": {"type": "linux"}}}, {"host": {"os": "linux"}}],
            [{"msgid": {"text": "a"}}, {"msgid": "ID47"}],
        ],
    )
    @pytest.mark.parametrize("step", [1, -1])
    def test_a_key_that_is_a_scalar_here_and_an_object_there(self, samples, step):
        rows = [{"message": "line", **row} for row in samples[::step]] * 10
        for event in SampleEventFactory(rows=rows, seed=5).events(40, end=FIXED_END):
            fields = [event[key] for key in ("_tags", "tags") if key in event]
            assert fields
            assert all("synthetic" in field for field in fields)

    def test_a_dropped_scalar_is_still_scrubbed_from_text(self):
        users = ["derek.real", {"tier": "gold"}]
        rows = [{"message": "login by derek.real", "user": user} for user in users * 10]
        for event in SampleEventFactory(rows=rows, seed=5).events(20, end=FIXED_END):
            assert "derek.real" not in event["message"]
            assert event["user"] == {"tier": "gold"}

    def test_extra_tags_are_refused_beside_string_tags(self):
        rows = [{"message": f"line {i}", "tags": "forwarded"} for i in range(20)]
        factory = SampleEventFactory(rows=rows, seed=5, tags={"scenario": "demo-1"})
        with pytest.raises(SyntheticDataError, match="scenario"):
            factory.event(when=FIXED_END)

    def test_epoch_ms_timestamps_detected(self):
        rows = [{"ts": 1755500000000 + i * 1000, "level": "info"} for i in range(30)]
        factory = SampleEventFactory(rows=rows, seed=3)
        event = factory.event(when=FIXED_END)
        assert isinstance(event["ts"], int)
        assert event["ts"] == int(FIXED_END.timestamp() * 1000)

    def test_deterministic(self):
        a = SampleEventFactory(rows=sample_rows(), seed=9).events(20, end=FIXED_END)
        b = SampleEventFactory(rows=sample_rows(), seed=9).events(20, end=FIXED_END)
        assert a == b

    def test_empty_input_rejected(self):
        with pytest.raises(SyntheticDataError, match=r"(?i)sample"):
            SampleEventFactory(rows=[], lines=[])

    def test_count_below_one_rejected(self):
        factory = SampleEventFactory(rows=sample_rows(10), seed=1)
        with pytest.raises(SyntheticDataError, match="count"):
            factory.events(0)
