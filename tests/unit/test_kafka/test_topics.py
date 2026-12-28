"""Tests for explicit Kafka topic admin (dfe_engine.kafka.topics)."""

from types import SimpleNamespace

import pytest
from confluent_kafka import KafkaError, KafkaException
from dfe_schemas.loader import SchemaError

from dfe_engine.kafka.contract import KafkaContractError
from dfe_engine.kafka.topics import (
    BACKLOG_UNKNOWN,
    BROKER_REFUSED,
    BROKER_UNREACHABLE,
    WRITER_UNDESCRIBED,
    WRITER_UNKNOWN,
    TopicAdmin,
    TopicSpec,
    admin_config,
    clear_stranded_topics,
    ensure_all_source_topics,
    ensure_topics,
    ensure_wec_bookmarks,
    remove_topics,
    source_replication_factor,
    source_topic_names,
    source_topic_specs,
    specs_for_sources,
    stranded_source_topics,
    topic_status,
    topics_managed,
    topics_managed_at_startup,
    update_topics,
)
from dfe_engine.orgs.ingest_credentials import IngestCredential
from dfe_engine.orgs.wec import WEC_BOOKMARK_TOPIC
from dfe_engine.settings import (
    DFESettings,
    IngestSettings,
    KafkaSettings,
    TlsExceptionSettings,
    TransportSettings,
    WecSettings,
)
from dfe_engine.source.models import Source, SourceFetcher, SourceMatch, SourceTransform


def _settings(**kafka) -> DFESettings:
    # model_construct skips the production-posture checks, which no topic test reaches.
    return DFESettings.model_construct(kafka=KafkaSettings(**kafka))


def _deployment(*, bus=True, **kafka) -> DFESettings:
    """Settings with both dials the topic hooks read."""
    return DFESettings.model_construct(
        kafka=KafkaSettings(**kafka),
        transport=TransportSettings(default="bus" if bus else "direct", bus_present=bus),
    )


class _FakeAdmin(TopicAdmin):
    """Stands in for TopicAdmin so no test needs a broker. Never opens a client."""

    def __init__(self, present=(), fail_on=(), shapes=None, configs=None, brokers=1):
        self.present = set(present)
        self.brokers = brokers
        self.fail_on = set(fail_on)
        # name -> (partitions, replication_factor) for a topic the broker holds.
        self.shapes: dict[str, tuple[int, int]] = dict(shapes or {})
        self.configs: dict[str, dict[str, str]] = dict(configs or {})
        self.created: list[tuple[str, int, int]] = []
        self.created_config: dict[str, dict[str, str]] = {}
        self.deleted: list[str] = []
        self.altered: dict[str, dict[str, str]] = {}
        self.widened: dict[str, int] = {}

    def list_topic_names(self, *, timeout: float = 10.0) -> set[str]:
        return set(self.present)

    def node_count(self, *, timeout: float = 10.0) -> int:
        return self.brokers

    def create(
        self, name, *, partitions, replication_factor, config=None, timeout: float = 30.0
    ) -> None:
        if name in self.fail_on:
            raise RuntimeError("broker said no")
        self.created.append((name, partitions, replication_factor))
        self.created_config[name] = dict(config or {})
        self.shapes[name] = (partitions, replication_factor)
        self.configs[name] = dict(config or {})
        self.present.add(name)

    def delete(self, name, *, timeout: float = 30.0) -> None:
        if name in self.fail_on:
            raise RuntimeError("broker said no")
        self.deleted.append(name)
        self.present.discard(name)

    def describe_shape(self, name, *, timeout: float = 10.0) -> tuple[int, int]:
        if name in self.fail_on:
            raise RuntimeError("broker said no")
        return self.shapes.get(name, (3, 1))

    def describe_config(self, name, *, timeout: float = 30.0) -> dict[str, str]:
        if name in self.fail_on:
            raise RuntimeError("broker said no")
        return dict(self.configs.get(name, {}))

    def alter_config(self, name, changes, *, timeout: float = 30.0) -> None:
        if name in self.fail_on:
            raise RuntimeError("broker said no")
        self.altered[name] = dict(changes)
        self.configs.setdefault(name, {}).update(changes)

    def widen_partitions(self, name, *, total, timeout: float = 30.0) -> None:
        if name in self.fail_on:
            raise RuntimeError("broker said no")
        self.widened[name] = total
        partitions, rf = self.shapes.get(name, (3, 1))
        self.shapes[name] = (total, rf)


class _RefusesCompression(_FakeAdmin):
    """A broker that answers INVALID_CONFIG to any request naming a refused config."""

    def __init__(self, refused=("compression.type",), **kwargs):
        super().__init__(**kwargs)
        self.refused = set(refused)

    def _check(self, config) -> None:
        if self.refused & set(config or {}):
            raise KafkaException(
                KafkaError(KafkaError.INVALID_CONFIG, 'cannot set "compression.type"')
            )

    def create(self, name, *, partitions, replication_factor, config=None, timeout=30.0) -> None:
        self._check(config)
        super().create(
            name, partitions=partitions, replication_factor=replication_factor, config=config
        )

    def alter_config(self, name, changes, *, timeout=30.0) -> None:
        self._check(changes)
        super().alter_config(name, changes)


class _UnreachableAdmin(TopicAdmin):
    def __init__(self) -> None:
        """Opens no client: every call fails the way an unreachable broker does."""

    def list_topic_names(self, *, timeout: float = 10.0) -> set[str]:
        raise RuntimeError("connection refused")

    def node_count(self, *, timeout: float = 10.0) -> int:
        raise RuntimeError("connection refused")


class _SizeCounter(TopicAdmin):
    """Counts every size read, because the read swallows anything a fake raises."""

    def __init__(self, brokers: int = 6) -> None:
        self.brokers = brokers
        self.asked = 0

    def node_count(self, *, timeout: float = 10.0) -> int:
        self.asked += 1
        return self.brokers


def _main_lander(name="aws-cloudtrail", *, transform=False) -> Source:
    """A fetcher source whose records land on the shared topic it does not own."""
    return Source(  # ty: ignore[pydantic-discarded-extra-argument]  # Source lifts its flat fields into the version tree in a before-validator
        source=name,
        fetcher=SourceFetcher(source_type="aws", topic="main"),
        transform=SourceTransform(engine="vector") if transform else None,
    )


def _source(name="filebeat", *, transform=True) -> Source:
    return Source(  # ty: ignore[pydantic-discarded-extra-argument]  # Source lifts its flat fields into the version tree in a before-validator
        source=name,
        match=SourceMatch(field="f", value="v"),
        transform=SourceTransform(engine="vector") if transform else None,
    )


class TestSourceTopicSpecs:
    def test_transforming_source_needs_land_and_load(self):
        specs = source_topic_specs(_source(), partitions=6, replication_factor=3)
        assert [s.name for s in specs] == ["filebeat_land", "filebeat_load"]
        assert all(s.partitions == 6 and s.replication_factor == 3 for s in specs)

    def test_source_without_transform_needs_only_land(self):
        specs = source_topic_specs(
            _source("syslog", transform=False), partitions=3, replication_factor=1
        )
        assert [s.name for s in specs] == ["syslog_land"]

    def test_a_main_landing_source_claims_no_landing_topic(self):
        # The landing source owns main_land. Claiming it here would render it
        # with this source's partition count instead.
        specs = source_topic_specs(_main_lander(), partitions=3, replication_factor=1)
        assert specs == []

    def test_a_main_landing_source_still_gets_its_own_load_topic(self):
        specs = source_topic_specs(_main_lander(transform=True), partitions=3, replication_factor=1)
        assert [s.name for s in specs] == ["aws-cloudtrail_load"]

    def test_the_version_being_deployed_decides_the_load_topic(self):
        """A release that ADDS a transform must get its _load topic.

        ``Source.transform`` reads the version already DEPLOYED, so without the
        version_id the new transform is judged against the old snapshot and
        produces to a topic nobody created.
        """
        dt = "2026-01-01T00:00:00Z"
        source = Source.model_validate(
            {
                "source": "syslog",
                "deployed_version": "1.0.0",
                "current": "2.0.0",
                "versions": {
                    "1.0.0": {"date_time": dt, "match": {"field": "f", "value": "v"}},
                    "2.0.0": {
                        "date_time": dt,
                        "match": {"field": "f", "value": "v"},
                        "transform": {"engine": "vector"},
                    },
                },
            }
        )
        deployed = source_topic_specs(source, partitions=3, replication_factor=1)
        assert [s.name for s in deployed] == ["syslog_land"]

        deploying = source_topic_specs(
            source, partitions=3, replication_factor=1, version_id="2.0.0"
        )
        assert [s.name for s in deploying] == ["syslog_land", "syslog_load"]


class TestEnsureTopics:
    def test_creates_only_what_is_missing(self):
        admin = _FakeAdmin(present=["filebeat_land"])
        result = ensure_topics(
            source_topic_specs(_source(), partitions=3, replication_factor=1),
            admin=admin,
        )
        assert result.created == ["filebeat_load"]
        assert result.existing == ["filebeat_land"]
        assert result.ok

    def test_is_idempotent(self):
        admin = _FakeAdmin()
        specs = source_topic_specs(_source(), partitions=3, replication_factor=1)
        first = ensure_topics(specs, admin=admin)
        second = ensure_topics(specs, admin=admin)
        assert first.created == ["filebeat_land", "filebeat_load"]
        assert second.created == []
        assert second.existing == ["filebeat_land", "filebeat_load"]

    def test_an_existing_topic_is_never_recreated(self):
        """Partition width of a live topic is not a deploy side effect."""
        admin = _FakeAdmin(present=["filebeat_land", "filebeat_load"])
        ensure_topics(
            source_topic_specs(_source(), partitions=64, replication_factor=9),
            admin=admin,
        )
        assert admin.created == []

    def test_a_failed_topic_does_not_stop_the_others(self):
        admin = _FakeAdmin(fail_on=["filebeat_land"])
        result = ensure_topics(
            source_topic_specs(_source(), partitions=3, replication_factor=1),
            admin=admin,
        )
        assert result.created == ["filebeat_load"]
        assert [name for name, _ in result.failed] == ["filebeat_land"]
        assert not result.ok

    def test_an_unreachable_broker_fails_every_spec_without_raising(self):
        result = ensure_topics(
            source_topic_specs(_source(), partitions=3, replication_factor=1),
            admin=_UnreachableAdmin(),
        )
        assert [name for name, _ in result.failed] == ["filebeat_land", "filebeat_load"]
        assert result.failed[0][1] == BROKER_UNREACHABLE

    def test_a_refusal_names_the_brokers_error_code_and_none_of_its_text(self):
        class _Refusing(_FakeAdmin):
            def create(self, name, **_kwargs) -> None:
                error = KafkaError(
                    KafkaError.POLICY_VIOLATION, "replication factor below 3 at acme"
                )
                raise KafkaException(error)

        result = ensure_topics([TopicSpec("t", 3, 1)], admin=_Refusing())

        assert result.failed == [
            ("t", "the broker refused it (POLICY_VIOLATION); the engine log has the reason")
        ]

    def test_a_broker_refusing_compression_type_still_gets_the_topic(self):
        """Redpanda Cloud answers INVALID_CONFIG to a topic-level compression.type."""
        admin = _RefusesCompression()
        spec = TopicSpec(
            "t", 3, 1, {"max.message.bytes": "2097152", "compression.type": "producer"}
        )

        result = ensure_topics([spec], admin=admin)

        assert result.created == ["t"]
        assert result.failed == []
        assert admin.created_config["t"] == {"max.message.bytes": "2097152"}

    def test_a_refused_required_config_still_fails_the_topic(self):
        """Only the optional keys are dropped. A refused max.message.bytes is a real failure."""
        admin = _RefusesCompression(refused={"max.message.bytes"})
        spec = TopicSpec(
            "t", 3, 1, {"max.message.bytes": "2097152", "compression.type": "producer"}
        )

        result = ensure_topics([spec], admin=admin)

        assert result.created == []
        assert result.failed == [
            ("t", "the broker refused it (INVALID_CONFIG); the engine log has the reason")
        ]

    def test_dry_run_creates_nothing(self):
        admin = _FakeAdmin()
        result = ensure_topics([TopicSpec("t", 3, 1)], admin=admin, dry_run=True)
        assert result.created == ["t"]
        assert admin.created == []

    def test_no_specs_is_a_no_op(self):
        assert ensure_topics([]).created == []

    def test_the_spec_config_reaches_the_new_topic(self):
        """Retention set on the deployment has to land AT creation.

        Creating the topic bare and altering it afterwards leaves a window where
        the broker default applies to whatever already arrived.
        """
        admin = _FakeAdmin()
        ensure_topics([TopicSpec("t", 3, 1, {"retention.ms": "86400000"})], admin=admin)
        assert admin.created_config["t"] == {"retention.ms": "86400000"}


class TestTopicsManaged:
    """One reader for "does this deployment manage its topics", four callers."""

    def test_a_bus_deployment_manages_them(self):
        assert topics_managed(_deployment())

    def test_a_brokerless_deployment_does_not(self):
        assert not topics_managed(_deployment(bus=False))

    def test_the_operator_override_wins_either_way(self):
        assert not topics_managed(_deployment(ensure_topics=False))
        assert topics_managed(_deployment(bus=False, ensure_topics=True))

    def test_the_startup_pass_needs_the_dial_set_explicitly(self):
        assert not topics_managed_at_startup(_deployment())
        assert not topics_managed_at_startup(_deployment(ensure_topics=False))
        assert topics_managed_at_startup(_deployment(ensure_topics=True))


class TestSourceReplicationFactor:
    """What a source's topics are created at: the setting, else the bus's own size.

    Confluent Cloud and Redpanda Cloud refuse a topic below 3 replicas, and an
    in-cluster broker set loses a one-replica topic with the broker that holds it.
    """

    def test_unset_asks_a_big_bus_for_three(self):
        assert source_replication_factor(_settings(), admin=_FakeAdmin(brokers=6)) == 3

    @pytest.mark.parametrize("brokers", [1, 2, 3])
    def test_unset_never_asks_for_more_replicas_than_brokers(self, brokers):
        # More replicas than brokers is a topic the broker accepts and never places.
        factor = source_replication_factor(_settings(), admin=_FakeAdmin(brokers=brokers))
        assert factor == brokers

    def test_an_unreadable_bus_falls_back_to_one(self):
        assert source_replication_factor(_settings(), admin=_UnreachableAdmin()) == 1

    @pytest.mark.parametrize("configured", [1, 2, 5])
    def test_a_configured_factor_is_used_as_given(self, configured):
        bus = _SizeCounter(brokers=6)
        settings = _settings(topic_replication_factor=configured)

        assert source_replication_factor(settings, admin=bus) == configured
        assert bus.asked == 0


class TestSpecsForSources:
    def test_an_unset_factor_follows_the_bus(self):
        specs, _ = specs_for_sources([_source()], _deployment(), admin=_FakeAdmin(brokers=6))

        assert [(s.name, s.replication_factor) for s in specs] == [
            ("filebeat_land", 3),
            ("filebeat_load", 3),
        ]

    def test_the_bus_is_asked_once_for_every_source(self):
        bus = _SizeCounter(brokers=6)

        specs_for_sources([_source(), _source("syslog")], _deployment(), admin=bus)

        assert bus.asked == 1

    def test_no_sources_never_asks_the_bus(self):
        bus = _SizeCounter()

        assert specs_for_sources([], _deployment(), admin=bus) == ([], {})
        assert bus.asked == 0

    def test_it_names_the_owner_of_every_topic(self):
        specs, owners = specs_for_sources(
            [_source(), _source("syslog", transform=False)], _deployment()
        )

        assert [s.name for s in specs] == ["filebeat_land", "filebeat_load", "syslog_land"]
        assert owners == {
            "filebeat_land": "filebeat",
            "filebeat_load": "filebeat",
            "syslog_land": "syslog",
        }

    def test_the_deployment_topic_config_rides_every_spec(self):
        specs, _ = specs_for_sources(
            [_source()],
            _deployment(topic_cleanup_policy="compact", topic_max_message_bytes=8388608),
        )

        expected = {
            "cleanup.policy": "compact",
            "compression.type": "producer",
            "max.message.bytes": "8388608",
        }
        assert all(s.config == expected for s in specs)

    @pytest.mark.parametrize(
        ("dials", "partitions", "expected"),
        [
            ({}, 12, {"retention.ms": "86400000"}),
            ({"tiered_storage": True}, 12, {"remote.storage.enable": "true"}),
            ({"topic_partitions": 24}, 24, {}),
            ({"topic_retention_ms": 3600000}, 12, {"retention.ms": "3600000"}),
            ({"topic_max_message_bytes": 8388608}, 12, {"max.message.bytes": "8388608"}),
        ],
    )
    def test_the_landing_topic_takes_the_manifests_shape_under_the_dials(
        self, dials, partitions, expected
    ):
        specs, _ = specs_for_sources(
            [_source("main", transform=False), _source("syslog", transform=False)],
            _deployment(**dials),
        )

        landing, other = specs
        assert (landing.name, landing.partitions) == ("main_land", partitions)
        assert landing.config.items() >= expected.items()
        assert ("remote.storage.enable" in landing.config) == ("tiered_storage" in dials)
        assert (other.name, other.partitions) == ("syslog_land", dials.get("topic_partitions", 3))


class TestEnsureAllSourceTopics:
    """The startup pass: every source's topics, not only the ones redeployed."""

    def test_it_covers_every_source(self):
        admin = _FakeAdmin()

        result = ensure_all_source_topics(
            [_source(), _source("syslog", transform=False)],
            _deployment(ensure_topics=True),
            admin=admin,
        )

        assert result.created == ["filebeat_land", "filebeat_load", "syslog_land"]

    def test_a_managed_broker_gets_the_replicas_it_requires(self):
        admin = _FakeAdmin(brokers=6)

        ensure_all_source_topics([_source()], _deployment(ensure_topics=True), admin=admin)

        assert [(name, rf) for name, _, rf in admin.created] == [
            ("filebeat_land", 3),
            ("filebeat_load", 3),
        ]

    def test_an_unset_dial_reaches_no_broker(self):
        """Boot-time, so it runs only where an operator turned it on.

        Following ``transport.bus_present`` here would make every boot of a
        deployment that was never told its broker address spend the admin
        timeout before giving up.
        """
        admin = _FakeAdmin()

        result = ensure_all_source_topics([_source()], _deployment(), admin=admin)

        assert (result.created, admin.created) == ([], [])

    def test_the_off_switch_reaches_no_broker_either(self):
        admin = _FakeAdmin()

        result = ensure_all_source_topics(
            [_source()], _deployment(ensure_topics=False), admin=admin
        )

        assert (result.created, admin.created) == ([], [])

    def test_no_sources_is_a_no_op(self):
        assert ensure_all_source_topics([], _deployment(ensure_topics=True)).created == []


_WINDOWS = IngestCredential.model_validate(
    {
        "name": "hosts",
        "org": "acme",
        "orgs": ["acme"],
        "default_org": "acme",
        "wec": {"ca_files": ["/ca.pem"], "names": ["*.acme.example"]},
    }
)
_TOKEN = IngestCredential(
    name="feed", org="acme", orgs=["acme"], default_org="acme", listeners=["http"]
)


class TestEnsureWecBookmarks:
    """The compacted topic of Windows hosts' positions, only where the receiver would use it."""

    @pytest.mark.parametrize(
        ("credentials", "bus", "store", "created"),
        [
            ([_TOKEN, _WINDOWS], True, "", True),
            ([_WINDOWS], True, "kafka", True),
            ([_TOKEN], True, "", False),
            ([_WINDOWS], False, "", False),
            ([_WINDOWS], True, "file", False),
        ],
    )
    def test_it_is_created_with_a_windows_credential_and_the_kafka_store(
        self, credentials, bus, store, created
    ):
        settings = _deployment(bus=bus)
        settings.ingest = IngestSettings(wec=WecSettings(store=store))
        admin = _FakeAdmin(brokers=3)

        result = ensure_wec_bookmarks(credentials, settings, admin=admin)

        assert result.ok
        assert admin.created == ([(WEC_BOOKMARK_TOPIC, 1, 3)] if created else [])
        if created:
            config = admin.created_config[WEC_BOOKMARK_TOPIC]
            assert config["cleanup.policy"] == "compact"
            assert config["segment.bytes"] == "67108864"
            assert not [key for key in config if key.startswith("retention")]

    def test_a_refusal_is_reported(self):
        settings = _deployment()
        settings.ingest = IngestSettings()
        admin = _FakeAdmin(fail_on=[WEC_BOOKMARK_TOPIC])

        assert ensure_wec_bookmarks([_WINDOWS], settings, admin=admin).failed

    def test_with_topics_unmanaged_it_is_left_to_the_operator(self):
        settings = _deployment(ensure_topics=False)
        settings.ingest = IngestSettings()
        admin = _FakeAdmin(brokers=3)

        assert ensure_wec_bookmarks([_WINDOWS], settings, admin=admin).ok
        assert admin.created == []

    def test_a_configured_factor_needs_no_broker_count(self, monkeypatch):
        monkeypatch.setattr("dfe_engine.kafka.topics.read_broker_count", lambda **_: None)
        settings = _deployment(topic_replication_factor=2)
        settings.ingest = IngestSettings()
        admin = _FakeAdmin(brokers=3)

        assert ensure_wec_bookmarks([_WINDOWS], settings, admin=admin).ok
        assert admin.created == [(WEC_BOOKMARK_TOPIC, 1, 2)]

    def test_one_that_is_there_is_left_as_it_is(self):
        settings = _deployment()
        settings.ingest = IngestSettings()
        admin = _FakeAdmin(brokers=3, present=[WEC_BOOKMARK_TOPIC])

        result = ensure_wec_bookmarks([_WINDOWS], settings, admin=admin)

        assert (result.ok, result.existing) == (True, [WEC_BOOKMARK_TOPIC])
        assert (admin.created, admin.altered, admin.deleted) == ([], {}, [])

    def test_a_schema_the_wheel_does_not_hold_is_reported(self, monkeypatch):
        def missing(*_, **__):
            raise SchemaError("no state topic")

        monkeypatch.setattr("dfe_engine.kafka.topics.manifest_state_topic", missing)
        settings = _deployment()
        settings.ingest = IngestSettings()

        assert ensure_wec_bookmarks([_WINDOWS], settings, admin=_FakeAdmin(brokers=3)).failed

    def test_an_unreadable_broker_count_fails_and_creates_nothing(self, monkeypatch):
        monkeypatch.setattr("dfe_engine.kafka.topics.read_broker_count", lambda **_: None)
        settings = _deployment()
        settings.ingest = IngestSettings()
        admin = _FakeAdmin(brokers=3)

        assert ensure_wec_bookmarks([_WINDOWS], settings, admin=admin).failed
        assert admin.created == []


class TestSourceTopicNames:
    """What a delete removes: everything the source's deploys ever created."""

    def test_a_transforming_source_owns_both(self):
        assert source_topic_names(_source()) == ["filebeat_land", "filebeat_load"]

    def test_a_source_that_never_transformed_owns_only_its_landing_topic(self):
        assert source_topic_names(_source("syslog", transform=False)) == ["syslog_land"]

    def test_removing_a_main_landing_source_leaves_the_shared_topic(self):
        # Deleting main_land here would take the receiver's default flow and
        # every other source landing on it down with this one source.
        assert source_topic_names(_main_lander()) == []

    def test_removing_a_main_landing_source_still_removes_its_load_topic(self):
        assert source_topic_names(_main_lander(transform=True)) == ["aws-cloudtrail_load"]

    def test_a_version_that_dropped_its_transform_still_owns_the_load_topic(self):
        # The _load topic was created when the transform was deployed, and the
        # version that removed it did not take the topic with it.
        dt = "2026-01-01T00:00:00Z"
        source = Source.model_validate(
            {
                "source": "syslog",
                "deployed_version": "2.0.0",
                "current": "2.0.0",
                "versions": {
                    "1.0.0": {
                        "date_time": dt,
                        "match": {"field": "f", "value": "v"},
                        "transform": {"engine": "vector"},
                    },
                    "2.0.0": {"date_time": dt, "match": {"field": "f", "value": "v"}},
                },
            }
        )

        assert source_topic_names(source) == ["syslog_land", "syslog_load"]


class TestRemoveTopics:
    def test_it_deletes_what_the_broker_lists(self):
        admin = _FakeAdmin(present=["filebeat_land", "filebeat_load", "other_land"])

        result = remove_topics(source_topic_names(_source()), admin=admin)

        assert result.removed == ["filebeat_land", "filebeat_load"]
        assert admin.present == {"other_land"}
        assert result.ok

    def test_a_topic_the_broker_does_not_list_is_absent_not_an_error(self):
        admin = _FakeAdmin(present=["filebeat_land"])

        result = remove_topics(source_topic_names(_source()), admin=admin)

        assert (result.removed, result.absent) == (["filebeat_land"], ["filebeat_load"])
        assert result.ok

    def test_it_is_idempotent(self):
        admin = _FakeAdmin(present=["filebeat_land", "filebeat_load"])
        names = source_topic_names(_source())

        remove_topics(names, admin=admin)
        second = remove_topics(names, admin=admin)

        assert second.removed == []
        assert second.absent == ["filebeat_land", "filebeat_load"]

    def test_a_failed_delete_does_not_stop_the_others(self):
        admin = _FakeAdmin(present=["filebeat_land", "filebeat_load"], fail_on=["filebeat_land"])

        result = remove_topics(source_topic_names(_source()), admin=admin)

        assert result.removed == ["filebeat_load"]
        assert [name for name, _ in result.failed] == ["filebeat_land"]
        assert not result.ok

    def test_an_unreachable_broker_fails_every_name_without_raising(self):
        result = remove_topics(["filebeat_land"], admin=_UnreachableAdmin())

        assert [name for name, _ in result.failed] == ["filebeat_land"]
        assert result.failed[0][1] == BROKER_UNREACHABLE

    def test_dry_run_deletes_nothing(self):
        admin = _FakeAdmin(present=["t"])

        result = remove_topics(["t"], admin=admin, dry_run=True)

        assert result.removed == ["t"]
        assert admin.deleted == []

    def test_no_names_is_a_no_op(self):
        assert remove_topics([]).removed == []


class TestTopicStatus:
    """A read that changes nothing and says what differs."""

    def test_a_missing_topic_reads_as_drift_not_an_error(self):
        result = topic_status([TopicSpec("filebeat_land", 3, 1)], admin=_FakeAdmin())

        assert result.reachable
        state = result.topics[0]
        assert (state.exists, state.drift) == (False, ["topic does not exist"])

    def test_a_matching_topic_has_no_drift(self):
        admin = _FakeAdmin(present=["filebeat_land"], shapes={"filebeat_land": (3, 1)})

        result = topic_status([TopicSpec("filebeat_land", 3, 1)], admin=admin)

        assert result.topics[0].drift == []
        assert (result.topics[0].partitions, result.topics[0].replication_factor) == (3, 1)

    def test_it_names_every_kind_of_drift(self):
        admin = _FakeAdmin(
            present=["filebeat_land"],
            shapes={"filebeat_land": (3, 1)},
            configs={"filebeat_land": {"retention.ms": "604800000"}},
        )

        result = topic_status(
            [TopicSpec("filebeat_land", 6, 3, {"retention.ms": "86400000"})], admin=admin
        )

        drift = result.topics[0].drift
        assert any("partitions 3, wanted 6" in line for line in drift)
        assert any("replication factor 1, wanted 3" in line for line in drift)
        assert any("retention.ms 604800000, wanted 86400000" in line for line in drift)

    def test_a_config_the_spec_says_nothing_about_is_not_drift(self):
        # An operator's own tuning must not read as something to converge away.
        admin = _FakeAdmin(
            present=["filebeat_land"],
            shapes={"filebeat_land": (3, 1)},
            configs={"filebeat_land": {"max.message.bytes": "2097152"}},
        )

        result = topic_status([TopicSpec("filebeat_land", 3, 1)], admin=admin)

        assert result.topics[0].drift == []

    def test_an_unreachable_broker_is_not_reported_as_missing_topics(self):
        """ "Absent" and "could not look" are different answers to different problems."""
        result = topic_status([TopicSpec("filebeat_land", 3, 1)], admin=_UnreachableAdmin())

        assert not result.reachable
        assert result.error == BROKER_UNREACHABLE
        assert result.topics == []

    def test_it_carries_the_owning_source(self):
        specs, owners = specs_for_sources([_source()], _deployment())

        result = topic_status(specs, sources=owners, admin=_FakeAdmin())

        assert {state.source for state in result.topics} == {"filebeat"}

    def test_no_specs_is_a_no_op(self):
        assert topic_status([]).topics == []


class TestUpdateTopics:
    """Converge: alter the configs the spec names, widen partitions, refuse the rest."""

    def test_a_refused_compression_type_still_converges_the_rest(self):
        admin = _RefusesCompression(
            present=["t"],
            shapes={"t": (3, 1)},
            configs={"t": {"retention.ms": "604800000", "compression.type": "zstd"}},
        )
        spec = TopicSpec("t", 3, 1, {"retention.ms": "86400000", "compression.type": "producer"})

        result = update_topics([spec], admin=admin)

        assert result.failed == []
        assert result.altered == ["t"]
        assert admin.altered["t"] == {"retention.ms": "86400000"}

    def test_only_a_refused_compression_type_drifting_changes_nothing(self):
        admin = _RefusesCompression(
            present=["t"], shapes={"t": (3, 1)}, configs={"t": {"compression.type": "zstd"}}
        )

        result = update_topics(
            [TopicSpec("t", 3, 1, {"compression.type": "producer"})], admin=admin
        )

        assert result.failed == []
        assert result.altered == []
        assert result.unchanged == ["t"]
        assert "t" not in admin.altered

    def test_a_drifted_config_is_altered(self):
        admin = _FakeAdmin(
            present=["t"], shapes={"t": (3, 1)}, configs={"t": {"retention.ms": "604800000"}}
        )

        result = update_topics([TopicSpec("t", 3, 1, {"retention.ms": "86400000"})], admin=admin)

        assert result.altered == ["t"]
        assert admin.altered == {"t": {"retention.ms": "86400000"}}

    def test_only_the_drifted_keys_are_sent(self):
        admin = _FakeAdmin(
            present=["t"],
            shapes={"t": (3, 1)},
            configs={"t": {"retention.ms": "86400000", "cleanup.policy": "delete"}},
        )

        update_topics(
            [TopicSpec("t", 3, 1, {"retention.ms": "86400000", "cleanup.policy": "compact"})],
            admin=admin,
        )

        assert admin.altered == {"t": {"cleanup.policy": "compact"}}

    def test_a_partition_increase_is_applied(self):
        admin = _FakeAdmin(present=["t"], shapes={"t": (3, 1)})

        result = update_topics([TopicSpec("t", 6, 1)], admin=admin)

        assert result.widened == ["t"]
        assert admin.widened == {"t": 6}

    def test_a_partition_decrease_is_refused_not_attempted(self):
        # Kafka has no shrink, and the records on the partitions it would drop
        # have nowhere to go.
        admin = _FakeAdmin(present=["t"], shapes={"t": (6, 1)})

        result = update_topics([TopicSpec("t", 3, 1)], admin=admin)

        assert [name for name, _ in result.refused] == ["t"]
        assert "cannot drop a partition" in result.refused[0][1]
        assert admin.widened == {}

    def test_a_replication_factor_change_is_refused(self):
        admin = _FakeAdmin(present=["t"], shapes={"t": (3, 1)})

        result = update_topics([TopicSpec("t", 3, 3)], admin=admin)

        assert "partition reassignment" in result.refused[0][1]

    def test_a_topic_that_does_not_exist_is_absent_not_created(self):
        admin = _FakeAdmin()

        result = update_topics([TopicSpec("t", 3, 1)], admin=admin)

        assert (result.absent, admin.created) == (["t"], [])

    def test_a_matching_topic_is_unchanged(self):
        admin = _FakeAdmin(present=["t"], shapes={"t": (3, 1)})

        result = update_topics([TopicSpec("t", 3, 1)], admin=admin)

        assert result.unchanged == ["t"]
        assert (admin.altered, admin.widened) == ({}, {})

    def test_it_is_idempotent(self):
        admin = _FakeAdmin(
            present=["t"], shapes={"t": (3, 1)}, configs={"t": {"retention.ms": "1"}}
        )
        spec = TopicSpec("t", 6, 1, {"retention.ms": "86400000"})

        update_topics([spec], admin=admin)
        second = update_topics([spec], admin=admin)

        assert second.unchanged == ["t"]

    def test_dry_run_reports_without_touching_the_broker(self):
        admin = _FakeAdmin(
            present=["t"], shapes={"t": (3, 1)}, configs={"t": {"retention.ms": "1"}}
        )

        result = update_topics(
            [TopicSpec("t", 6, 1, {"retention.ms": "86400000"})], admin=admin, dry_run=True
        )

        assert (result.altered, result.widened) == (["t"], ["t"])
        assert (admin.altered, admin.widened) == ({}, {})

    def test_an_unreachable_broker_fails_every_spec_without_raising(self):
        result = update_topics([TopicSpec("t", 3, 1)], admin=_UnreachableAdmin())

        assert [name for name, _ in result.failed] == ["t"]
        assert "broker unreachable" in result.failed[0][1]

    def test_no_specs_is_a_no_op(self):
        assert update_topics([]).unchanged == []


class TestTopicAdminAdapter:
    """The one place our code meets confluent_kafka.

    Every other test substitutes at the TopicAdmin level, so nothing else here
    would notice the adapter calling the library with a keyword it does not take.
    """

    class _RecordingClient:
        def __init__(self, config):
            self.config = config
            self.calls: list[tuple[str, tuple, dict]] = []

        def list_topics(self, **kw):
            self.calls.append(("list_topics", (), kw))
            topic = kw.get("topic")
            if topic is not None:
                partitions = {
                    0: SimpleNamespace(replicas=[1, 2]),
                    1: SimpleNamespace(replicas=[2, 1]),
                }
                return SimpleNamespace(topics={topic: SimpleNamespace(partitions=partitions)})
            return SimpleNamespace(topics={"a": object(), "b": object()})

        def create_topics(self, new_topics, **kw):
            self.calls.append(("create_topics", tuple(new_topics), kw))
            return {t.topic: _DoneFuture() for t in new_topics}

        def delete_topics(self, topics, **kw):
            self.calls.append(("delete_topics", tuple(topics), kw))
            return {name: _DoneFuture() for name in topics}

        def describe_configs(self, resources, **kw):
            self.calls.append(("describe_configs", tuple(resources), kw))
            from confluent_kafka.admin import ConfigEntry

            entries = {
                "retention.ms": ConfigEntry("retention.ms", "604800000"),
                "compression.type": ConfigEntry("compression.type", None),
            }
            return {resources[0]: _DoneFuture(entries)}

        def incremental_alter_configs(self, resources, **kw):
            self.calls.append(("incremental_alter_configs", tuple(resources), kw))
            return {resources[0]: _DoneFuture()}

        def create_partitions(self, new_partitions, **kw):
            self.calls.append(("create_partitions", tuple(new_partitions), kw))
            return {p.topic: _DoneFuture() for p in new_partitions}

    def _admin(self, monkeypatch):
        created = {}

        def _factory(config):
            created["client"] = self._RecordingClient(config)
            return created["client"]

        monkeypatch.setattr("dfe_engine.kafka.topics.AdminClient", _factory)
        return TopicAdmin({"bootstrap.servers": "b:9092"}), created

    def test_list_uses_the_timeout_keyword(self, monkeypatch):
        admin, created = self._admin(monkeypatch)
        assert admin.list_topic_names() == {"a", "b"}
        assert created["client"].calls[0] == ("list_topics", (), {"timeout": 10.0})

    def test_create_uses_request_timeout_not_timeout(self, monkeypatch):
        """`timeout=` is a TypeError on the real AdminClient.create_topics."""
        admin, created = self._admin(monkeypatch)
        admin.create("t", partitions=6, replication_factor=3)
        name, topics, kwargs = created["client"].calls[0]
        assert name == "create_topics"
        assert kwargs == {"request_timeout": 30.0}
        assert (topics[0].topic, topics[0].num_partitions, topics[0].replication_factor) == (
            "t",
            6,
            3,
        )

    def test_delete_uses_request_timeout(self, monkeypatch):
        admin, created = self._admin(monkeypatch)
        admin.delete("t")
        assert created["client"].calls[0] == ("delete_topics", ("t",), {"request_timeout": 30.0})

    def test_the_real_newtopic_takes_the_keywords_we_pass(self):
        """Pure constructor, no broker. Catches a NewTopic signature change."""
        from confluent_kafka.admin import NewTopic

        topic = NewTopic("t", num_partitions=6, replication_factor=3)
        assert (topic.topic, topic.num_partitions, topic.replication_factor) == ("t", 6, 3)
        with pytest.raises(TypeError):
            NewTopic("t", partitions=6)  # ty: ignore[unknown-argument]  # the refused keyword is the point of the test

    def test_create_passes_the_config_through(self, monkeypatch):
        admin, created = self._admin(monkeypatch)
        admin.create("t", partitions=3, replication_factor=1, config={"retention.ms": "1"})
        _, topics, _ = created["client"].calls[0]
        assert topics[0].config == {"retention.ms": "1"}

    def test_describe_shape_counts_partitions_and_replicas(self, monkeypatch):
        admin, created = self._admin(monkeypatch)
        assert admin.describe_shape("t") == (2, 2)
        assert created["client"].calls[0] == ("list_topics", (), {"topic": "t", "timeout": 10.0})

    def test_describe_config_renders_a_null_value_as_empty(self, monkeypatch):
        """librdkafka reports an unset config with value None. str(None) is a lie."""
        admin, _ = self._admin(monkeypatch)
        assert admin.describe_config("t") == {
            "retention.ms": "604800000",
            "compression.type": "",
        }

    def test_alter_config_uses_the_incremental_call(self, monkeypatch):
        """A whole-resource alter resets every config it is not given."""
        admin, created = self._admin(monkeypatch)
        admin.alter_config("t", {"retention.ms": "1"})
        name, resources, kwargs = created["client"].calls[0]
        assert name == "incremental_alter_configs"
        assert kwargs == {"request_timeout": 30.0}
        assert resources[0].name == "t"

    def test_widen_partitions_sends_the_new_total(self, monkeypatch):
        admin, created = self._admin(monkeypatch)
        admin.widen_partitions("t", total=6)
        name, partitions, kwargs = created["client"].calls[0]
        assert name == "create_partitions"
        assert kwargs == {"request_timeout": 30.0}
        assert partitions[0].topic == "t"

    def test_the_real_newpartitions_takes_the_total(self):
        """Pure constructor, no broker. Catches a NewPartitions signature change."""
        from confluent_kafka.admin import NewPartitions

        assert NewPartitions("t", 6).topic == "t"


class _DoneFuture:
    def __init__(self, value=None):
        self._value = value

    def result(self, *_a, **_kw):
        return self._value


class TestAdminConfig:
    def test_a_scram_provider_carries_credentials(self):
        conf = admin_config(bootstrap="b:9092", provider="strimzi", username="u", password="p")
        assert conf["security.protocol"] == "SASL_SSL"
        assert conf["sasl.mechanisms"] == "SCRAM-SHA-512"
        assert conf["sasl.username"] == "u"
        assert conf["sasl.password"] == "p"

    def test_plaintext_carries_no_sasl_keys(self):
        conf = admin_config(bootstrap="b:9092", provider="plaintext", username="", password="")
        assert conf == {"bootstrap.servers": "b:9092", "security.protocol": "PLAINTEXT"}

    def test_the_in_cluster_listener_keeps_scram_and_drops_the_tls(self):
        """dfe-engine#332: the :9092 listener the deploy charts stand up."""
        conf = admin_config(
            bootstrap="b:9092", provider="strimzi-no-tls", username="u", password="p"
        )
        assert conf["security.protocol"] == "SASL_PLAINTEXT"
        assert conf["sasl.mechanisms"] == "SCRAM-SHA-512"
        assert conf["sasl.password"] == "p"

    def test_a_mechanism_without_a_sasl_transport_is_refused(self):
        """librdkafka would warn and connect UNAUTHENTICATED. That must not pass silently."""
        settings = _settings(
            bootstrap_servers="b:9092",
            security_protocol="PLAINTEXT",
            sasl_mechanism="SCRAM-SHA-512",
            sasl_username="u",
            sasl_password="p",
        )
        with pytest.raises(KafkaContractError, match="needs a SASL transport"):
            admin_config(settings=settings)


class TestTlsException:
    """The exception widens the lists librdkafka is built with, through scalo's own merge."""

    EXCEPTION = {"name": "managed-kafka", "reason": "RSA chain", "signatures": "public_pki"}

    @staticmethod
    def _settings(exception=None):
        settings = _settings(provider="strimzi", bootstrap_servers="b:9093")
        if exception is not None:
            settings.tls_exceptions = {"kafka": TlsExceptionSettings(**exception)}
        return settings

    def _built(self, exception=None):
        from scalo.kafka.config import merge_config

        return merge_config(admin_config(settings=self._settings(exception)), {})

    def test_an_exception_widens_the_signature_list_the_client_is_built_with(self):
        plain = self._built()
        widened = self._built(self.EXCEPTION)

        assert widened["ssl.sigalgs.list"].startswith(plain["ssl.sigalgs.list"])
        assert len(widened["ssl.sigalgs.list"]) > len(plain["ssl.sigalgs.list"])
        assert widened["ssl.curves.list"] == plain["ssl.curves.list"]

    def test_no_exception_leaves_the_profile_lists_and_adds_no_tls_section(self):
        assert "tls" not in admin_config(settings=self._settings())

    def test_a_tls_12_exception_lowers_the_floor_the_client_is_built_under(self):
        widened = self._built(
            {"name": "tls12-broker", "reason": "TLS 1.2 only", "versions": "tls12"}
        )

        assert self._built().tls_floor.tls12 is None
        assert widened.tls_floor is not None
        assert widened.tls_floor.tls12 == "tls12-broker"

    def test_an_exception_scalo_refuses_fails_the_client_config(self):
        with pytest.raises(ValueError, match=r"TLS 1\.3 suite"):
            self._built({"name": "x", "reason": "y", "ciphers": "TLS_AES_128_GCM_SHA256"})


class TestCredentialsFollowTheirBroker:
    """A password issued for one broker must not travel to a different address."""

    def _configured(self):
        return _settings(
            provider="strimzi",
            bootstrap_servers="configured:9092",
            sasl_username="u",
            sasl_password="p",
        )

    def test_the_configured_broker_still_gets_its_credentials(self):
        conf = admin_config(bootstrap="configured:9092", settings=self._configured())
        assert conf["sasl.password"] == "p"

    def test_no_override_at_all_still_gets_its_credentials(self):
        conf = admin_config(settings=self._configured())
        assert conf["bootstrap.servers"] == "configured:9092"
        assert conf["sasl.password"] == "p"

    def test_a_redirected_bootstrap_gets_no_inherited_secret(self):
        conf = admin_config(bootstrap="somewhere-else:9092", settings=self._configured())
        assert conf == {"bootstrap.servers": "somewhere-else:9092"}
        assert "sasl.password" not in conf

    def test_an_empty_override_falls_back_and_is_not_a_redirect(self):
        """`",".join([])` from an environment with no brokers must not look like one."""
        conf = admin_config(bootstrap="", settings=self._configured())
        assert conf["bootstrap.servers"] == "configured:9092"
        assert conf["sasl.password"] == "p"

    def test_a_redirect_that_brings_its_own_credentials_keeps_them(self):
        conf = admin_config(
            bootstrap="somewhere-else:9092",
            provider="strimzi",
            username="other-user",
            password="other-pass",
            settings=self._configured(),
        )
        assert conf["sasl.username"] == "other-user"
        assert conf["sasl.password"] == "other-pass"


class TestStrandedSourceTopics:
    """A `_load` topic left behind by a version that dropped its transform.

    scalo's resolver suppresses a `_land` topic whenever the matching `_load` one
    exists, so the leftover stops the loader reading the topic the receiver is
    still producing to. The deploy reports it. Deleting it is a separate call.
    """

    class _Admin:
        def __init__(self, present):
            self._present = present

        def list_topic_names(self):
            return self._present

    def test_a_leftover_load_topic_is_reported(self):
        assert stranded_source_topics(
            _source("syslog", transform=False),
            admin=self._Admin(["syslog_land", "syslog_load"]),  # ty: ignore[invalid-argument-type]  # a stand-in admin carrying only the calls this path makes
        ) == ["syslog_load"]

    def test_nothing_is_stranded_when_the_version_still_transforms(self):
        assert (
            stranded_source_topics(_source(), admin=self._Admin(["filebeat_land", "filebeat_load"]))  # ty: ignore[invalid-argument-type]  # a stand-in admin carrying only the calls this path makes
            == []
        )

    def test_nothing_is_stranded_when_the_broker_never_had_one(self):
        assert (
            stranded_source_topics(
                _source("syslog", transform=False),
                admin=self._Admin(["syslog_land"]),  # ty: ignore[invalid-argument-type]  # a stand-in admin carrying only the calls this path makes
            )
            == []
        )

    def test_an_unreachable_broker_answers_none_not_clean(self):
        """ "Could not look" and "nothing stranded" call for opposite reactions."""

        class _Broken:
            def list_topic_names(self):
                raise RuntimeError("no broker")

        assert stranded_source_topics(_source("syslog", transform=False), admin=_Broken()) is None  # ty: ignore[invalid-argument-type]  # a stand-in admin carrying only the calls this path makes

    def test_a_main_landing_source_is_judged_on_the_shared_base(self):
        """scalo suppresses ``<base>_land``, and for this source the base is ``main``.

        Keyed on the source name instead, this misses the strand that actually stops
        it loading -- and every other source landing on ``main`` with it.
        """
        assert stranded_source_topics(
            _main_lander(),
            admin=self._Admin(["main_land", "main_load"]),  # ty: ignore[invalid-argument-type]  # a stand-in admin carrying only the calls this path makes
        ) == ["main_load"]

    def test_a_main_landing_source_is_not_stranded_by_its_own_load_topic(self):
        """``aws-cloudtrail_load`` suppresses nothing: no topic is named for it.

        Reporting it would send an operator after ``main_land``, which the receiver's
        default flow and every other main-landing source depend on.
        """
        assert (
            stranded_source_topics(
                _main_lander(),
                admin=self._Admin(["main_land", "aws-cloudtrail_load"]),  # ty: ignore[invalid-argument-type]  # a stand-in admin carrying only the calls this path makes
            )
            == []
        )


WRITER = "dfe-transform-vector-syslog"


class _BacklogBroker:
    """A broker holding ``syslog_load``: its watermarks, each group's commits and state, and the deletes asked of it."""

    def __init__(
        self,
        marks: dict[int, tuple[int, int]],
        groups: dict[str, dict[int, int]] | None = None,
        *,
        refuse_delete: bool = False,
        silent: bool = False,
        writer: tuple[str, int] | None = ("empty", 0),
    ) -> None:
        self.marks = marks
        self.groups = groups or {}
        self.refuse_delete = refuse_delete
        self.silent = silent
        self.writer = writer
        self.deleted: list[str] = []
        self.asked: list[str] = []

    def list_topic_names(self) -> set[str]:
        return {"syslog_land", "syslog_load"} - set(self.deleted)

    def describe_group(self, group: str) -> tuple[str, int]:
        self.asked.append(f"describe {group}")
        if self.writer is None:
            raise KafkaException(KafkaError(KafkaError._TIMED_OUT))
        return self.writer

    def watermarks(self, name: str) -> dict[int, tuple[int, int]]:
        self.asked.append(f"watermarks {name}")
        if self.silent:
            raise KafkaException(KafkaError(KafkaError._TIMED_OUT))
        return self.marks

    def committed_offsets(self, name: str, partitions: list[int]) -> dict[str, dict[int, int]]:
        assert partitions == list(self.marks)
        return self.groups

    def delete(self, name: str) -> None:
        if self.refuse_delete:
            raise RuntimeError("deletion refused")
        self.deleted.append(name)


class TestClearStrandedTopics:
    """A stranded ``_load`` topic goes only once its writer is idle and no reader has records left on it."""

    @staticmethod
    def _clear(broker: _BacklogBroker, writers: list[str] | None = None):
        return clear_stranded_topics(
            ["syslog_load"],
            admin=broker,  # ty: ignore[invalid-argument-type]  # a stand-in admin carrying only the calls this path makes
            writers=[WRITER] if writers is None else writers,
        )

    def test_the_writer_is_asked_before_the_backlog(self):
        broker = _BacklogBroker({0: (0, 5)}, {"dfe-loader": {0: 5}})

        self._clear(broker)

        assert broker.asked == [f"describe {WRITER}", "watermarks syslog_load"]

    @pytest.mark.parametrize(
        ("writer", "reason"),
        [
            (("stable", 1), f"consumer group {WRITER} is stable with 1 members"),
            (("empty", 1), f"consumer group {WRITER} is empty with 1 members"),
            (
                ("preparing_rebalancing", 0),
                f"consumer group {WRITER} is preparing_rebalancing with 0 members",
            ),
            (("unknown", 0), f"consumer group {WRITER} is unknown with 0 members"),
            (None, WRITER_UNDESCRIBED),
        ],
        ids=["live-member", "member-in-empty", "rebalancing", "unknown-state", "undescribed"],
    )
    def test_a_writer_not_provably_gone_keeps_even_a_drained_topic(self, writer, reason):
        broker = _BacklogBroker({0: (0, 5)}, {"dfe-loader": {0: 5}}, writer=writer)

        result = self._clear(broker)

        assert [(t.name, t.unread, t.reason) for t in result.held] == [
            ("syslog_load", None, reason)
        ]
        assert broker.deleted == []
        assert "watermarks syslog_load" not in broker.asked

    def test_a_writer_with_no_group_to_name_keeps_the_topic(self):
        broker = _BacklogBroker({0: (0, 5)}, {"dfe-loader": {0: 5}})

        result = self._clear(broker, writers=[])

        assert [t.reason for t in result.held] == [WRITER_UNKNOWN]
        assert broker.asked == []

    def test_a_dead_writer_group_lets_a_drained_topic_go(self):
        broker = _BacklogBroker({0: (0, 5)}, {"dfe-loader": {0: 5}}, writer=("dead", 0))

        assert self._clear(broker).removed == ["syslog_load"]

    def test_a_drained_topic_is_deleted(self):
        broker = _BacklogBroker({0: (0, 5), 1: (2, 4)}, {"dfe-loader": {0: 5, 1: 4}})

        result = self._clear(broker)

        assert (result.removed, result.held) == (["syslog_load"], [])
        assert broker.deleted == ["syslog_load"]

    def test_records_a_group_has_not_read_keep_the_topic(self):
        broker = _BacklogBroker({0: (0, 5), 1: (2, 4)}, {"dfe-loader": {0: 3, 1: 4}})

        result = self._clear(broker)

        assert result.removed == []
        assert [(t.name, t.unread) for t in result.held] == [("syslog_load", 2)]
        assert broker.deleted == []

    def test_the_largest_backlog_of_any_group_counts(self):
        # "other" read 1 of partition 0 and never committed partition 1, which counts from its start.
        groups = {"dfe-loader": {0: 5, 1: 4}, "other": {0: 1}}
        broker = _BacklogBroker({0: (0, 5), 1: (2, 4)}, groups)

        result = self._clear(broker)

        assert [t.unread for t in result.held] == [6]

    def test_a_topic_no_group_has_read_keeps_every_record_it_holds(self):
        broker = _BacklogBroker({0: (0, 5), 1: (2, 4)})

        result = self._clear(broker)

        assert [t.unread for t in result.held] == [7]

    def test_an_empty_topic_no_group_has_read_is_deleted(self):
        broker = _BacklogBroker({0: (3, 3)})

        assert self._clear(broker).removed == ["syslog_load"]

    def test_a_commit_behind_the_retained_records_counts_from_the_first_one(self):
        broker = _BacklogBroker({0: (10, 12)}, {"dfe-loader": {0: 4}})

        assert [t.unread for t in self._clear(broker).held] == [2]

    def test_a_backlog_the_broker_did_not_report_keeps_the_topic(self):
        """An unknown backlog is not an empty one."""
        broker = _BacklogBroker({0: (0, 5)}, silent=True)

        result = self._clear(broker)

        assert [(t.unread, t.reason) for t in result.held] == [(None, BACKLOG_UNKNOWN)]
        assert broker.deleted == []

    def test_a_refused_delete_keeps_the_topic_with_the_reason(self):
        broker = _BacklogBroker({0: (0, 5)}, {"dfe-loader": {0: 5}}, refuse_delete=True)

        result = self._clear(broker)

        assert result.removed == []
        assert [(t.unread, t.reason) for t in result.held] == [(0, BROKER_REFUSED)]
