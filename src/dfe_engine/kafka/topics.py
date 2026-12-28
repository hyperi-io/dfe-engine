#  Project:      dfe-engine
#  File:         kafka/topics.py
#  Purpose:      Explicit Kafka topic admin - the topics a Source needs, created
#                by DFE rather than left to broker auto-create. dfe-engine#97.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Topic admin shared by the API, the Helm compiler and the source deploy hook.

DFE creates the topics its sources need EXPLICITLY. Relying on the broker's
``auto.create.topics.enable`` silently produces mis-partitioned, unmanaged
topics on first produce, which is the anti-pattern ``dfe kafka topics`` exists
to replace - so nothing in the engine may depend on it.

The whole contract lives here: ensure on deploy, converge (config alter and
partition widening) on update, status and drift for a read, remove on delete,
and one pass over every enabled source at startup. A partition DECREASE is
refused rather than attempted - Kafka has no such operation, and the records
already assigned to the partitions it would drop have nowhere to go.

Every source needs ``<label>_land`` (raw, receiver -> Kafka). A source with a
transform also needs ``<source>_load`` (transformed, transform -> loader). That
``_land``/``_load`` convention is shared with scalo-rs and computed by
``Source.topic_land`` / ``Source.topic_load``.

A source landing on the shared topic is the exception to both: ``Source.owns_landing_topic``
is false for it, so it neither creates nor deletes a ``_land`` topic - the landing
source owns that one.

Deleting a source removes the same pair. Left behind they cost a partition
assignment in every loader forever, and a record that still lands on one has no
table to go to. The ``_load`` topic a dropped transform left is removed once the
transform's consumer group holds no live member and no consumer group has records
left to read on it.

The admin config is built from the credential contract (``kafka.contract``), so
the provider DERIVES security.protocol and sasl.mechanism. Building it any other
way loses SASL and fails against every DFE-owned broker, which is SCRAM by
standard.

``scalo.kafka.admin.KafkaAdmin`` is the published admin primitive, but as of the
scalo pin here it exposes only config-alter operations on topics that already
exist - not create/delete/list. This module fills that gap against the same
underlying ``confluent_kafka`` AdminClient, built through scalo's ``build_client``
so the process's TLS floor holds. Collapse onto KafkaAdmin once scalo grows that
surface. scalo's
``KafkaClient.get_consumer_lag`` reads one named group, and a stranded topic is
judged on every group that reads it, so that read is here as well, beside the
consumer-group describe that says whether its transform still runs.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from confluent_kafka import ConsumerGroupTopicPartitions, KafkaError, KafkaException, TopicPartition
from confluent_kafka.admin import (
    AdminClient,
    AlterConfigOpType,
    ConfigEntry,
    ConfigResource,
    NewPartitions,
    NewTopic,
    OffsetSpec,
)
from dfe_schemas.loader import SchemaError
from scalo.kafka.config import merge_config
from scalo.kafka.openssl_floor import build_client
from scalo.logger import logger

from dfe_engine.kafka.client_config import kafka_client_config
from dfe_engine.orgs.wec import WEC_BOOKMARK_TOPIC, wec_rows, wec_store
from dfe_engine.source.models import (
    manifest_max_message_bytes,
    manifest_replication_factor,
    manifest_state_topic,
    manifest_topic_shape,
    transformed_topic,
)

if TYPE_CHECKING:
    from dfe_engine.orgs.ingest_credentials import IngestCredential
    from dfe_engine.settings import DFESettings
    from dfe_engine.source.models import Source

# A reason recorded here reaches API callers, so broker and config text goes to the log.
BROKER_UNREACHABLE = "broker unreachable; the engine log has the reason"
BROKER_REFUSED = "the broker refused it; the engine log has the reason"
KAFKA_CONFIG_REJECTED = "kafka config rejected; the engine log has the reason"
BACKLOG_UNKNOWN = "the broker did not report its backlog; the engine log has the reason"
WRITER_UNKNOWN = "no consumer group can be named for the transform that wrote it"
WRITER_UNDESCRIBED = (
    "the broker did not describe the transform's consumer group; the engine log has the reason"
)

# The only states in which a consumer group holds no live consumer.
IDLE_GROUP_STATES = frozenset({"empty", "dead"})

# Topic configs DFE prefers but a topic works without. A managed broker that refuses
# one at the topic level (Redpanda Cloud refuses compression.type) keeps its own value.
OPTIONAL_TOPIC_CONFIGS = frozenset({"compression.type"})


def _invalid_config(exc: Exception) -> bool:
    """Whether the broker refused a request for a config it does not accept."""
    error = exc.args[0] if isinstance(exc, KafkaException) and exc.args else None
    return isinstance(error, KafkaError) and error.code() == KafkaError.INVALID_CONFIG


def _required_only(config: dict[str, str]) -> dict[str, str]:
    """*config* without the keys a topic can do without."""
    return {key: value for key, value in config.items() if key not in OPTIONAL_TOPIC_CONFIGS}


def _unreachable(exc: Exception) -> str:
    """The reason recorded for a broker that could not be reached, its own text logged."""
    logger.warning("Kafka broker unreachable", error=str(exc))
    return BROKER_UNREACHABLE


def _config_rejected(exc: Exception) -> str:
    """The reason recorded for a kafka config the credential contract refused, its own text logged."""
    logger.warning("Kafka config rejected", error=str(exc))
    return KAFKA_CONFIG_REJECTED


def _refused(exc: Exception) -> str:
    """The reason recorded for a request the broker refused, naming its error code where it gave one.

    The code is librdkafka's name for the error, such as ``POLICY_VIOLATION``, and
    carries none of the broker's own text.
    """
    error = exc.args[0] if isinstance(exc, KafkaException) and exc.args else None
    if not isinstance(error, KafkaError):
        return BROKER_REFUSED
    return f"the broker refused it ({error.name()}); the engine log has the reason"


@dataclass
class TopicSpec:
    """One topic DFE intends to exist."""

    name: str
    partitions: int
    replication_factor: int
    # Alterable topic configs (retention.ms, cleanup.policy). Empty means "leave
    # the broker default alone", which is what every topic created before these
    # dials existed already carries.
    config: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """The topic spec as a plain dict."""
        return {
            "name": self.name,
            "partitions": self.partitions,
            "replication_factor": self.replication_factor,
            "config": dict(self.config),
        }


@dataclass
class TopicEnsureResult:
    """Outcome of an ensure pass: every requested topic lands in exactly one list."""

    created: list[str] = field(default_factory=list)
    existing: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """Whether no topic failed."""
        return not self.failed


@dataclass
class TopicRemoveResult:
    """Outcome of a remove pass: every requested topic lands in exactly one list."""

    removed: list[str] = field(default_factory=list)
    absent: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """Whether no topic failed."""
        return not self.failed


@dataclass
class HeldTopic:
    """A stranded topic left in place, with why.

    ``unread`` is None where the broker did not report the backlog, which is not
    the same answer as an empty one.
    """

    name: str
    unread: int | None
    reason: str


@dataclass
class StrandedTopicResult:
    """Outcome of a pass over stranded topics: each one removed, or held."""

    removed: list[str] = field(default_factory=list)
    held: list[HeldTopic] = field(default_factory=list)


@dataclass
class TopicUpdateResult:
    """Outcome of a converge pass: what was altered, widened, refused or failed.

    ``refused`` is separate from ``failed`` on purpose: a partition decrease and a
    replication-factor change are things DFE declines to do, not things the broker
    rejected, and an operator reading a deploy response needs to tell them apart.
    """

    altered: list[str] = field(default_factory=list)
    widened: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    absent: list[str] = field(default_factory=list)
    refused: list[tuple[str, str]] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True when the broker rejected nothing. A refusal is not a failure."""
        return not self.failed


@dataclass
class TopicState:
    """What the broker holds for one topic, against what the source asks for."""

    name: str
    source: str
    exists: bool
    desired_partitions: int
    desired_replication_factor: int
    partitions: int | None = None
    replication_factor: int | None = None
    config: dict[str, str] = field(default_factory=dict)
    drift: list[str] = field(default_factory=list)


@dataclass
class TopicStatusResult:
    """Per-topic status for a status read. ``error`` is set when the broker is not reachable."""

    topics: list[TopicState] = field(default_factory=list)
    error: str | None = None

    @property
    def reachable(self) -> bool:
        """True when the broker answered. The topic list is only meaningful then."""
        return self.error is None


def admin_config(
    *,
    bootstrap: str | None = None,
    provider: str | None = None,
    username: str | None = None,
    password: str | None = None,
    settings: DFESettings | None = None,
) -> dict[str, Any]:
    """Build the librdkafka admin config, sourced from settings unless overridden.

    The provider DERIVES protocol and mechanism via the credential contract
    (dfe-engine#98). Never hand-set the mechanism. A ``bootstrap`` pointing at a
    broker other than the configured one inherits no credentials - pass them
    alongside it, or the connection is made unauthenticated.
    """
    from dfe_engine.settings import get_settings

    resolved = settings or get_settings()
    return kafka_client_config(
        resolved.kafka,
        resolved.outbound_tls("kafka").exception,
        bootstrap=bootstrap,
        provider=provider,
        username=username,
        password=password,
    )


class TopicAdmin:
    """Thin adapter over confluent_kafka's AdminClient for topic CRUD."""

    def __init__(self, config: dict[str, Any]) -> None:
        # build_client sets librdkafka's TLS floor before the process's first TLS client.
        self._admin = build_client(AdminClient, merge_config(config, {}))

    def list_topic_names(self, *, timeout: float = 10.0) -> set[str]:
        """Every topic name on the cluster."""
        metadata = self._admin.list_topics(timeout=timeout)
        return set(metadata.topics.keys())

    def node_count(self, *, timeout: float = 10.0) -> int:
        """Brokers the cluster reports, for clamping a topic's replication factor."""
        description = self._admin.describe_cluster(request_timeout=timeout).result()
        return len(description.nodes)

    def create(
        self,
        name: str,
        *,
        partitions: int,
        replication_factor: int,
        config: dict[str, str] | None = None,
        timeout: float = 30.0,
    ) -> None:
        """Create one topic, raising when the broker refuses it."""
        new_topic = NewTopic(
            name,
            num_partitions=partitions,
            replication_factor=replication_factor,
            config=dict(config or {}),
        )
        futures = self._admin.create_topics([new_topic], request_timeout=timeout)
        futures[name].result()

    def delete(self, name: str, *, timeout: float = 30.0) -> None:
        """Delete one topic, raising when the broker refuses it."""
        futures = self._admin.delete_topics([name], request_timeout=timeout)
        futures[name].result()

    def describe_shape(self, name: str, *, timeout: float = 10.0) -> tuple[int, int]:
        """``(partitions, replication_factor)`` for one existing topic.

        Read off cluster metadata rather than describe_topics so it works on every
        broker the contract covers. The replication factor is the replica count of
        the topic's first partition, which is what a uniform topic has.
        """
        metadata = self._admin.list_topics(topic=name, timeout=timeout)
        partitions = metadata.topics[name].partitions
        replicas = next(iter(partitions.values())).replicas if partitions else []
        return len(partitions), len(replicas)

    def describe_config(self, name: str, *, timeout: float = 30.0) -> dict[str, str]:
        """Every topic-level config the broker reports, as strings."""
        resource = ConfigResource(ConfigResource.Type.TOPIC, name)
        futures = self._admin.describe_configs([resource], request_timeout=timeout)
        entries = futures[resource].result()
        return {
            key: "" if entry.value is None else str(entry.value) for key, entry in entries.items()
        }

    def alter_config(self, name: str, changes: dict[str, str], *, timeout: float = 30.0) -> None:
        """Incrementally SET the named configs, leaving every other one untouched.

        Incremental, not a whole-resource alter: the non-incremental call resets
        anything it is not given back to the broker default, which would silently
        undo an operator's own tuning on a topic DFE only wanted to converge.
        """
        resource = ConfigResource(ConfigResource.Type.TOPIC, name)
        for key, value in changes.items():
            resource.add_incremental_config(
                ConfigEntry(key, value, incremental_operation=AlterConfigOpType.SET)
            )
        futures = self._admin.incremental_alter_configs([resource], request_timeout=timeout)
        futures[resource].result()

    def widen_partitions(self, name: str, *, total: int, timeout: float = 30.0) -> None:
        """Raise the topic's partition count to ``total``. Kafka cannot lower it."""
        futures = self._admin.create_partitions(
            [NewPartitions(name, total)], request_timeout=timeout
        )
        futures[name].result()

    def watermarks(self, name: str, *, timeout: float = 10.0) -> dict[int, tuple[int, int]]:
        """``(low, high)`` offsets for every partition of one existing topic."""
        metadata = self._admin.list_topics(topic=name, timeout=timeout)
        partitions = list(metadata.topics[name].partitions)
        low = self._offsets(name, partitions, OffsetSpec.earliest(), timeout)
        high = self._offsets(name, partitions, OffsetSpec.latest(), timeout)
        return {partition: (low[partition], high[partition]) for partition in partitions}

    def _offsets(
        self, name: str, partitions: list[int], spec: OffsetSpec, timeout: float
    ) -> dict[int, int]:
        request = {TopicPartition(name, partition): spec for partition in partitions}
        futures = self._admin.list_offsets(request, request_timeout=timeout)
        return {tp.partition: future.result().offset for tp, future in futures.items()}

    def committed_offsets(
        self, name: str, partitions: list[int], *, timeout: float = 10.0
    ) -> dict[str, dict[int, int]]:
        """Each consumer group's committed offsets on one topic, for the groups holding any.

        Raises when the broker cannot list every group, because a group it left
        out could be the one with records still to read.
        """
        listed = self._admin.list_consumer_groups(request_timeout=timeout).result()
        if listed.errors:
            raise listed.errors[0]
        committed: dict[str, dict[int, int]] = {}
        for group in listed.valid or []:
            offsets = self.group_offsets(group.group_id, name, partitions, timeout=timeout)
            if offsets:
                committed[group.group_id] = offsets
        return committed

    def group_offsets(
        self, group: str, name: str, partitions: list[int], *, timeout: float = 10.0
    ) -> dict[int, int]:
        """One consumer group's committed offsets on one topic, empty when it has committed none."""
        request = ConsumerGroupTopicPartitions(
            group, [TopicPartition(name, partition) for partition in partitions]
        )
        futures = self._admin.list_consumer_group_offsets([request], request_timeout=timeout)
        answer = futures[group].result()
        return {tp.partition: tp.offset for tp in answer.topic_partitions if tp.offset >= 0}

    def describe_group(self, group: str, *, timeout: float = 10.0) -> tuple[str, int]:
        """One consumer group's state, lower-cased (``stable``, ``empty``, ``dead``), and its member count.

        A group the broker never saw reads as ``dead`` with no members.
        """
        futures = self._admin.describe_consumer_groups([group], request_timeout=timeout)
        described = futures[group].result()
        return described.state.name.lower(), len(described.members)


def build_admin(
    *,
    bootstrap: str | None = None,
    provider: str | None = None,
    username: str | None = None,
    password: str | None = None,
    settings: DFESettings | None = None,
) -> TopicAdmin:
    """A TopicAdmin for the cluster the arguments or the settings name."""
    return TopicAdmin(
        admin_config(
            bootstrap=bootstrap,
            provider=provider,
            username=username,
            password=password,
            settings=settings,
        )
    )


def source_topic_specs(
    source: Source,
    *,
    partitions: int,
    replication_factor: int,
    config: dict[str, str] | None = None,
    version_id: str | None = None,
) -> list[TopicSpec]:
    """The topics one source needs: always ``_land``, plus ``_load`` if it transforms.

    ``version_id`` chooses which version answers "does it transform". A deploy MUST
    pass the version being deployed: ``Source.transform`` reads the version already
    deployed, so a release that ADDS a transform would be judged against the old
    one and its ``_load`` topic would never be created.
    """

    def _spec(name: str) -> TopicSpec:
        return TopicSpec(
            name=name,
            partitions=partitions,
            replication_factor=replication_factor,
            config=dict(config or {}),
        )

    # A source landing on the shared topic shares one the landing source already
    # owns, so it contributes no spec of its own rather than claiming that topic
    # and its partition settings.
    specs = [_spec(source.topic_land)] if source.owns_landing_topic else []
    transform = source.version(version_id).transform if version_id else source.transform
    if transform:
        # Resolved against the CHOSEN version rather than whichever one happens
        # to be deployed, which is why this is not Source.topic_load.
        specs.append(_spec(transformed_topic(source.source)))
    return specs


def topics_managed(settings: DFESettings) -> bool:
    """Whether this deployment manages its sources' topics at all.

    Whether a bus is present is the FACT. ``kafka.ensure_topics`` is the operator's
    override on top of it, and unset follows the fact. One reader so the deploy
    hook, the delete hook, the API and the startup pass cannot disagree.
    """
    override = settings.kafka.ensure_topics
    return settings.transport.bus_present if override is None else bool(override)


def topics_managed_at_startup(settings: DFESettings) -> bool:
    """Whether the boot-time pass runs. A stricter test than ``topics_managed``.

    It reaches the broker before anything has asked for a topic, so it runs only
    where an operator explicitly turned topic management on. Left unset it does
    not: a deployment that carries a bus may not have told the engine
    where the broker is, and every boot would spend the admin timeout finding
    that out. The chart sets the dial whenever a broker address is configured.
    """
    return settings.kafka.ensure_topics is True


def read_broker_count(
    *,
    settings: DFESettings | None = None,
    admin: TopicAdmin | None = None,
) -> int | None:
    """Brokers the configured bus reports, or None when it cannot be asked.

    None on any fault, including a bus that reports no brokers, so a caller can
    tell an unknown size from a real one.
    """
    from dfe_engine.kafka.contract import KafkaContractError

    try:
        admin = admin or build_admin(settings=settings)
        nodes = admin.node_count()
    except KafkaContractError as exc:
        logger.warning("kafka config rejected; the broker count is unknown", error=str(exc))
        return None
    except Exception as exc:
        logger.warning("broker unreachable; the broker count is unknown", error=str(exc))
        return None
    if nodes < 1:
        logger.warning("the bus reported no brokers; the broker count is unknown")
        return None
    return nodes


def broker_count(
    *,
    settings: DFESettings | None = None,
    admin: TopicAdmin | None = None,
) -> int:
    """Brokers the configured bus reports, or 1 when it cannot be asked.

    The replication clamp needs the bus's real size, and only the bus knows it --
    the configured factor compared against itself never reduces anything.

    1 on any fault, never the configured factor: a topic created asking for more
    replicas than the cluster can place is accepted and then never becomes Ready,
    which is a worse failure than running one replica.
    """
    nodes = read_broker_count(settings=settings, admin=admin)
    if nodes is None:
        logger.warning("clamping topic replication to one broker")
        return 1
    logger.info("kafka broker count read for the replication clamp", brokers=nodes)
    return nodes


def source_replication_factor(
    settings: DFESettings,
    *,
    admin: TopicAdmin | None = None,
) -> int:
    """The replication factor every source's ``_land`` and ``_load`` topics are created at.

    The configured factor where one is set, used as given. Unset takes the manifest's
    landing factor clamped to :func:`broker_count`, the clamp the bootstrap set gets:
    Confluent Cloud and Redpanda Cloud refuse a topic below 3 replicas, and an
    in-cluster broker set loses a one-replica topic with its broker.
    """
    configured = settings.kafka.topic_replication_factor
    if configured is not None:
        return configured
    return min(manifest_replication_factor(), broker_count(settings=settings, admin=admin))


def topic_max_message_bytes(settings: DFESettings) -> int:
    """The ``max.message.bytes`` every topic DFE creates carries, bootstrap and source alike.

    The deployment's own size where it sets one, else the dfe-schemas manifest's.
    A topic left on the broker default refuses records the rest of the chain
    accepts, and dead-letters them.
    """
    configured = settings.kafka.topic_max_message_bytes
    if configured is not None:
        return configured
    return manifest_max_message_bytes()


def deployment_topic_config(settings: DFESettings) -> dict[str, str]:
    """The alterable topic configs DFE asks for, as librdkafka string values.

    Always the message size, from :func:`topic_max_message_bytes`. Retention and
    cleanup policy only where a dial sets them: unset leaves the broker's, which is
    what every topic created before those dials existed already has. Compression
    defaults to ``producer`` so a batch the producer compressed is stored as sent.
    """
    ks = settings.kafka
    config: dict[str, str] = {"max.message.bytes": str(topic_max_message_bytes(settings))}
    if ks.topic_retention_ms is not None:
        config["retention.ms"] = str(ks.topic_retention_ms)
    if ks.topic_cleanup_policy:
        config["cleanup.policy"] = ks.topic_cleanup_policy
    if ks.topic_compression_type:
        config["compression.type"] = ks.topic_compression_type
    return config


def deployment_topic_specs(
    source: Source,
    settings: DFESettings,
    *,
    replication_factor: int,
    version_id: str | None = None,
) -> list[TopicSpec]:
    """One source's topics at this deployment's partitions and configs.

    The landing source's topic is in the manifest's bootstrap set too, and whichever pass
    reaches the broker first creates it. So it asks for at least the manifest's partitions,
    and takes the manifest's value for each config no dial sets.
    """
    specs = source_topic_specs(
        source,
        partitions=settings.kafka.topic_partitions,
        replication_factor=replication_factor,
        config=deployment_topic_config(settings),
        version_id=version_id,
    )
    shaped: list[TopicSpec] = []
    for spec in specs:
        declared = manifest_topic_shape(spec.name, tiered_storage=settings.kafka.tiered_storage)
        if declared is not None:
            partitions, config = declared
            spec = replace(
                spec,
                partitions=max(spec.partitions, partitions),
                config={**config, **spec.config},
            )
        shaped.append(spec)
    return shaped


def ensure_wec_bookmarks(
    credentials: Iterable[IngestCredential],
    settings: DFESettings,
    *,
    admin: TopicAdmin | None = None,
) -> TopicEnsureResult:
    """Create the topic dfe-receiver keeps Windows hosts' positions in, once one may sign in.

    Nothing deletes it. A host whose position is gone sends its whole log again, so a broker
    count that can't be read is a failure here, never one replica.
    """
    store = wec_store(settings.ingest.wec, bus=settings.transport.bus_present)
    if store != "kafka" or not wec_rows(credentials):
        return TopicEnsureResult()
    if not topics_managed(settings):
        logger.warning(
            "the engine manages no topics here, so create the Windows event bookmark topic by hand",
            topic=WEC_BOOKMARK_TOPIC,
            cleanup_policy="compact",
        )
        return TopicEnsureResult()
    configured = settings.kafka.topic_replication_factor
    brokers = configured or read_broker_count(settings=settings, admin=admin)
    if brokers is None:
        reason = "the broker count could not be read, so its replicas can't be chosen"
        return TopicEnsureResult(failed=[(WEC_BOOKMARK_TOPIC, reason)])
    try:
        partitions, factor, config = manifest_state_topic(WEC_BOOKMARK_TOPIC, brokers=brokers)
    except SchemaError as exc:
        return TopicEnsureResult(failed=[(WEC_BOOKMARK_TOPIC, f"dfe-schemas: {exc}")])
    spec = TopicSpec(
        name=WEC_BOOKMARK_TOPIC,
        partitions=partitions,
        replication_factor=configured or factor,
        config={**config, "max.message.bytes": str(topic_max_message_bytes(settings))},
    )
    return ensure_topics([spec], admin=admin, settings=settings)


def specs_for_sources(
    sources: list[Source],
    settings: DFESettings,
    *,
    admin: TopicAdmin | None = None,
) -> tuple[list[TopicSpec], dict[str, str]]:
    """Every source's topic specs, de-duplicated, plus the source that owns each.

    Sources share a topic only by name collision, which the registry already
    refuses, so the first owner wins and the duplicate is dropped rather than
    ensured twice.

    Blocking where the replication factor is unset, since the bus is asked its
    size, so a caller on the event loop hands it to a thread.
    """
    if not sources:
        return [], {}
    replication_factor = source_replication_factor(settings, admin=admin)
    specs: list[TopicSpec] = []
    owners: dict[str, str] = {}
    for source in sources:
        for spec in deployment_topic_specs(source, settings, replication_factor=replication_factor):
            if not spec.name or spec.name in owners:
                continue
            owners[spec.name] = source.source
            specs.append(spec)
    return specs, owners


def ensure_all_source_topics(
    sources: list[Source],
    settings: DFESettings,
    *,
    admin: TopicAdmin | None = None,
) -> TopicEnsureResult:
    """One ensure pass over every source this deployment carries.

    Runs at startup so a fresh broker holds the topics before anything produces
    into them. Without it a deployment restored from its config repo has topics
    only for the sources somebody happens to redeploy.
    """
    if not topics_managed_at_startup(settings):
        return TopicEnsureResult()
    specs, _ = specs_for_sources(sources, settings, admin=admin)
    return ensure_topics(specs, admin=admin, settings=settings)


def source_topic_names(source: Source) -> list[str]:
    """Every topic the engine ensured for this source, over all its versions.

    The inverse of ``source_topic_specs``, and it walks the versions rather than
    one of them: a version that added a transform had its ``_load`` topic created
    at its deploy, and a later version dropping the transform removes the topic
    only once it is drained.
    """
    # Never the shared landing topic: removing one source that lands on it would
    # take the topic out from under the receiver's default flow and every other
    # source landing there.
    names = [source.topic_land] if source.owns_landing_topic else []
    if any(version.transform for version in source.versions.values()):
        names.append(transformed_topic(source.source))
    return names


def stranded_source_topics(
    source: Source,
    *,
    version_id: str | None = None,
    settings: DFESettings | None = None,
    admin: TopicAdmin | None = None,
) -> list[str] | None:
    """Topics on the broker that the version being deployed still produces to.

    A version that dropped its transform leaves its ``_load`` topic behind, and
    scalo's resolver suppresses a ``_land`` topic whenever the matching ``_load``
    one exists -- so the loader stops reading the topic the receiver is still
    producing to, and the source silently stops loading.

    Keyed on the LANDING LABEL, never the source name. scalo suppresses
    ``<base>_land`` when ``<base>_load`` exists, and for a source landing on the
    shared topic that base is the landing label -- so a source named
    ``aws-cloudtrail`` with ``topic: main`` is suppressed by ``main_load``, and
    ``aws-cloudtrail_load`` suppresses nothing. The two names coincide exactly
    when ``owns_landing_topic``.

    Found here and never deleted here: :func:`clear_stranded_topics` decides,
    because records may still be in flight on it.

    Returns None where the broker could not be asked, because "nothing is
    stranded" and "I could not look" call for opposite reactions.
    """
    transform = source.version(version_id).transform if version_id else source.transform
    if transform:
        return []
    from dfe_engine.kafka.contract import KafkaContractError

    load_topic = transformed_topic(source.landing_label())
    try:
        admin = admin or build_admin(settings=settings)
        present = admin.list_topic_names()
    except KafkaContractError as exc:
        logger.warning(
            "stranded-topic check skipped; kafka config rejected",
            source=source.source,
            error=str(exc),
        )
        return None
    except Exception as exc:
        logger.warning(
            "stranded-topic check skipped; broker unreachable",
            source=source.source,
            error=str(exc),
        )
        return None
    return [load_topic] if load_topic in present else []


def unread_records(name: str, *, admin: TopicAdmin) -> int:
    """Records on one topic that a consumer group reading it has not committed past.

    The largest backlog of any group holding offsets on the topic, or every record
    the topic holds when no group has read it. A partition a group never committed
    counts from its first offset.

    Raises:
        Exception: The broker did not report the watermarks or a group's offsets.
    """
    marks = admin.watermarks(name)
    groups = admin.committed_offsets(name, list(marks))
    if not groups:
        return sum(high - low for low, high in marks.values())
    return max(_backlog(marks, offsets) for offsets in groups.values())


def consumer_group_backlog(name: str, group: str, *, admin: TopicAdmin) -> tuple[int, bool]:
    """Records on one topic that *group* has not committed past, and whether it has committed any.

    A group that never committed counts every record the topic still holds.

    Raises:
        Exception: The broker did not report the watermarks or the group's offsets.
    """
    marks = admin.watermarks(name)
    committed = admin.group_offsets(group, name, list(marks))
    return _backlog(marks, committed), bool(committed)


def _backlog(marks: dict[int, tuple[int, int]], committed: dict[int, int]) -> int:
    """Records after one group's committed offsets on a topic with these watermarks."""
    total = 0
    for partition, (low, high) in marks.items():
        # Retention may have moved the start past an old commit.
        position = max(committed.get(partition, low), low)
        total += max(high - position, 0)
    return total


def _live_writer(groups: list[str], *, admin: TopicAdmin) -> str:
    """Why a transform may still write, or "" once every one of its consumer groups is idle.

    Idle is ``empty`` or ``dead`` with no members. A transform that consumes its
    input in a group holds a member there for as long as it runs, so a group the
    broker did not describe, or no group at all, counts as a writer still live.
    """
    if not groups:
        return WRITER_UNKNOWN
    for group in groups:
        try:
            state, members = admin.describe_group(group)
        except Exception as exc:
            logger.warning("transform consumer group not described", group=group, error=str(exc))
            return WRITER_UNDESCRIBED
        if members or state not in IDLE_GROUP_STATES:
            return f"consumer group {group} is {state} with {members} members"
    return ""


def clear_stranded_topics(
    names: list[str], *, admin: TopicAdmin, writers: list[str]
) -> StrandedTopicResult:
    """Delete each stranded topic its transform no longer writes and that holds nothing unread.

    DESTRUCTIVE, but only for a topic every ``writers`` group is idle on and every
    reader has drained, so no record goes with it. ``writers`` is the consumer
    group of each transform that wrote the topics, and an empty list holds them
    all. A topic with a backlog, or whose backlog the broker did not report, is
    held for a later pass rather than drop records.
    """
    result = StrandedTopicResult()
    # Liveness first: a writer leaving its group after this read shows its last writes as backlog.
    live = _live_writer(writers, admin=admin)
    if live:
        result.held.extend(HeldTopic(name=name, unread=None, reason=live) for name in names)
        return result
    for name in names:
        try:
            unread = unread_records(name, admin=admin)
        except Exception as exc:
            logger.warning("stranded topic backlog unknown", topic=name, error=str(exc))
            result.held.append(HeldTopic(name=name, unread=None, reason=BACKLOG_UNKNOWN))
            continue
        if unread:
            result.held.append(
                HeldTopic(name=name, unread=unread, reason=f"{unread} records not yet read")
            )
            continue
        outcome = remove_topics([name], admin=admin)
        result.held.extend(HeldTopic(name=n, unread=0, reason=r) for n, r in outcome.failed)
        result.removed.extend(outcome.removed)
    return result


def ensure_topics(
    specs: list[TopicSpec],
    *,
    admin: TopicAdmin | None = None,
    settings: DFESettings | None = None,
    bootstrap: str | None = None,
    dry_run: bool = False,
) -> TopicEnsureResult:
    """Create every spec that does not already exist. Idempotent.

    A topic that is already present is reported as ``existing``, not created and
    not an error, so a re-deploy is a no-op. Creation is skipped entirely for a
    spec whose topic the broker already lists, which keeps the partition count
    of an existing topic untouched - widening partitions is a separate,
    deliberate operation, never a side effect of a deploy.
    """
    result = TopicEnsureResult()
    if not specs:
        return result

    if dry_run:
        result.created = [spec.name for spec in specs]
        return result

    from dfe_engine.kafka.contract import KafkaContractError

    try:
        admin = admin or build_admin(bootstrap=bootstrap, settings=settings)
        present = admin.list_topic_names()
    except KafkaContractError as exc:
        # A rejected credential shape is a config fault, not an unreachable broker.
        # Reporting it as the latter sends the operator to the wrong place.
        reason = _config_rejected(exc)
        result.failed = [(spec.name, reason) for spec in specs]
        return result
    except Exception as exc:
        reason = _unreachable(exc)
        result.failed = [(spec.name, reason) for spec in specs]
        return result

    for spec in specs:
        if spec.name in present:
            result.existing.append(spec.name)
            continue
        try:
            try:
                admin.create(
                    spec.name,
                    partitions=spec.partitions,
                    replication_factor=spec.replication_factor,
                    config=spec.config,
                )
            except Exception as exc:
                required = _required_only(spec.config)
                if not _invalid_config(exc) or required == spec.config:
                    raise
                admin.create(
                    spec.name,
                    partitions=spec.partitions,
                    replication_factor=spec.replication_factor,
                    config=required,
                )
                logger.warning(
                    f"Kafka topic {spec.name}: the broker refused "
                    f"{sorted(set(spec.config) - set(required))}, so it keeps its own"
                )
            result.created.append(spec.name)
            logger.info(
                f"Kafka topic created: {spec.name} "
                f"(partitions={spec.partitions}, rf={spec.replication_factor})"
            )
        except Exception as exc:
            result.failed.append((spec.name, _refused(exc)))
            logger.error(f"Kafka topic creation failed: {spec.name} - {exc}")

    return result


def remove_topics(
    names: list[str],
    *,
    admin: TopicAdmin | None = None,
    settings: DFESettings | None = None,
    bootstrap: str | None = None,
    dry_run: bool = False,
) -> TopicRemoveResult:
    """Delete every named topic that the broker still lists. Idempotent.

    DESTRUCTIVE: whatever is on the topic goes with it. Callers pass only the
    topics the engine itself created for a source it is deleting - a topic the
    broker does not list is reported as ``absent``, never as an error, so a
    re-run of a partly finished delete is a no-op.
    """
    result = TopicRemoveResult()
    if not names:
        return result

    if dry_run:
        result.removed = list(names)
        return result

    from dfe_engine.kafka.contract import KafkaContractError

    try:
        admin = admin or build_admin(bootstrap=bootstrap, settings=settings)
        present = admin.list_topic_names()
    except KafkaContractError as exc:
        reason = _config_rejected(exc)
        result.failed = [(name, reason) for name in names]
        return result
    except Exception as exc:
        reason = _unreachable(exc)
        result.failed = [(name, reason) for name in names]
        return result

    for name in names:
        if name not in present:
            result.absent.append(name)
            continue
        try:
            admin.delete(name)
            result.removed.append(name)
            logger.info(f"Kafka topic deleted: {name}")
        except Exception as exc:
            result.failed.append((name, _refused(exc)))
            logger.error(f"Kafka topic deletion failed: {name} - {exc}")

    return result


def _config_drift(spec: TopicSpec, actual: dict[str, str]) -> dict[str, str]:
    """The configs the spec asks for whose broker value differs. Only what is asked.

    Everything the operator set outside the spec is left out, so a converge never
    proposes to undo tuning the source definition says nothing about.
    """
    return {key: value for key, value in spec.config.items() if actual.get(key) != value}


def topic_status(
    specs: list[TopicSpec],
    *,
    sources: dict[str, str] | None = None,
    admin: TopicAdmin | None = None,
    settings: DFESettings | None = None,
    bootstrap: str | None = None,
) -> TopicStatusResult:
    """Report what the broker holds for each spec, and how it differs.

    Read-only: nothing here creates, alters or deletes. A broker that cannot be
    reached sets ``error`` and returns no topics, rather than reporting every
    topic as missing - "absent" and "could not look" are different answers.
    ``sources`` maps a topic name to the source that owns it, for the response.
    """
    result = TopicStatusResult()
    if not specs:
        return result

    from dfe_engine.kafka.contract import KafkaContractError

    try:
        admin = admin or build_admin(bootstrap=bootstrap, settings=settings)
        present = admin.list_topic_names()
    except KafkaContractError as exc:
        result.error = _config_rejected(exc)
        return result
    except Exception as exc:
        result.error = _unreachable(exc)
        return result

    owners = sources or {}
    for spec in specs:
        state = TopicState(
            name=spec.name,
            source=owners.get(spec.name, ""),
            exists=spec.name in present,
            desired_partitions=spec.partitions,
            desired_replication_factor=spec.replication_factor,
        )
        if not state.exists:
            state.drift.append("topic does not exist")
            result.topics.append(state)
            continue
        try:
            state.partitions, state.replication_factor = admin.describe_shape(spec.name)
            state.config = admin.describe_config(spec.name)
        except Exception as exc:
            logger.warning("Kafka topic could not be described", topic=spec.name, error=str(exc))
            state.drift.append("could not be described; the engine log has the broker's reason")
            result.topics.append(state)
            continue

        if state.partitions is not None and state.partitions != spec.partitions:
            state.drift.append(f"partitions {state.partitions}, wanted {spec.partitions}")
        if (
            state.replication_factor is not None
            and state.replication_factor != spec.replication_factor
        ):
            state.drift.append(
                f"replication factor {state.replication_factor}, wanted {spec.replication_factor}"
            )
        for key, value in _config_drift(spec, state.config).items():
            state.drift.append(f"{key} {state.config.get(key, '(unset)')}, wanted {value}")
        result.topics.append(state)

    return result


def update_topics(
    specs: list[TopicSpec],
    *,
    admin: TopicAdmin | None = None,
    settings: DFESettings | None = None,
    bootstrap: str | None = None,
    dry_run: bool = False,
) -> TopicUpdateResult:
    """Converge every existing topic onto its spec. Idempotent.

    Two changes are applied: an incremental alter of the configs the spec names,
    and a partition increase. Three are REFUSED and reported instead - a partition
    decrease (Kafka has no such operation), a replication-factor change (a
    reassignment, not a topic alter), and a topic that does not exist (that is
    ``ensure_topics``, and creating it here would hide a missed deploy).
    """
    result = TopicUpdateResult()
    if not specs:
        return result

    from dfe_engine.kafka.contract import KafkaContractError

    try:
        admin = admin or build_admin(bootstrap=bootstrap, settings=settings)
        present = admin.list_topic_names()
    except KafkaContractError as exc:
        reason = _config_rejected(exc)
        result.failed = [(spec.name, reason) for spec in specs]
        return result
    except Exception as exc:
        reason = _unreachable(exc)
        result.failed = [(spec.name, reason) for spec in specs]
        return result

    for spec in specs:
        if spec.name not in present:
            result.absent.append(spec.name)
            continue
        try:
            partitions, replication_factor = admin.describe_shape(spec.name)
            # A spec asking for no configs cannot drift on any, so the round trip
            # that would find that out is skipped.
            drifted = _config_drift(spec, admin.describe_config(spec.name)) if spec.config else {}
        except Exception as exc:
            result.failed.append((spec.name, _refused(exc)))
            logger.error(f"Kafka topic could not be described: {spec.name} - {exc}")
            continue

        if replication_factor != spec.replication_factor:
            result.refused.append(
                (
                    spec.name,
                    f"replication factor is {replication_factor}, not {spec.replication_factor}: "
                    "changing it is a partition reassignment, not a topic alter",
                )
            )
        if partitions > spec.partitions:
            result.refused.append(
                (
                    spec.name,
                    f"has {partitions} partitions, more than the {spec.partitions} asked for: "
                    "Kafka cannot drop a partition, and the records on it have nowhere to go",
                )
            )

        changed = False
        if drifted and not dry_run:
            try:
                try:
                    admin.alter_config(spec.name, drifted)
                except Exception as exc:
                    required = _required_only(drifted)
                    if not _invalid_config(exc) or required == drifted:
                        raise
                    if required:
                        admin.alter_config(spec.name, required)
                    logger.warning(
                        f"Kafka topic {spec.name}: the broker refused "
                        f"{sorted(set(drifted) - set(required))}, so it keeps its own"
                    )
                    drifted = required
            except Exception as exc:
                result.failed.append((spec.name, _refused(exc)))
                logger.error(f"Kafka topic config alter failed: {spec.name} - {exc}")
                continue
            if drifted:
                logger.info(f"Kafka topic config altered: {spec.name} ({sorted(drifted)})")
        if drifted:
            result.altered.append(spec.name)
            changed = True

        if partitions < spec.partitions:
            if not dry_run:
                try:
                    admin.widen_partitions(spec.name, total=spec.partitions)
                except Exception as exc:
                    result.failed.append((spec.name, _refused(exc)))
                    logger.error(f"Kafka topic partition widening failed: {spec.name} - {exc}")
                    continue
                logger.info(
                    f"Kafka topic widened: {spec.name} ({partitions} -> {spec.partitions} partitions)"
                )
            result.widened.append(spec.name)
            changed = True

        if not changed:
            result.unchanged.append(spec.name)

    return result
