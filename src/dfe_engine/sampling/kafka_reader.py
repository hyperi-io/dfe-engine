#  Project:      dfe-engine
#  File:         sampling/kafka_reader.py
#  Purpose:      Read sample messages from Kafka for the sampler
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Kafka reads for the sampler (confluent-kafka).

Two entry points:

- ``read_recent`` - a bounded TAIL: seek each partition to
  ``high_watermark - per_partition`` and read forward. Gating is on the
  partition high-watermark (the broker's own "end of topic" signal), never a
  blind sleep, so a caught-up read returns deterministically.
- ``build_source`` - hand logreducer a bounded ``KafkaSource`` (reads from the
  earliest offset, capped by ``max_messages``, never commits).

The engine has no long-lived Kafka consumer. These use throwaway,
non-committing consumer groups so sampling never disturbs real offsets.
"""

from collections import deque
from typing import Any

from scalo.crypto import TlsException
from scalo.kafka.config import merge_config
from scalo.kafka.openssl_floor import apply as apply_tls_floor
from scalo.kafka.openssl_floor import build_client

from dfe_engine.outbound_tls import kafka_tls_section

from .models import SamplerError


def librdkafka_config(
    kafka_settings: Any, tls_exception: TlsException | None = None
) -> dict[str, Any]:
    """Base librdkafka config from KafkaSettings (bootstrap, optional SASL and TLS exception)."""
    conf: dict[str, Any] = {"bootstrap.servers": kafka_settings.bootstrap_servers}
    protocol = (kafka_settings.security_protocol or "").strip()
    if protocol and protocol.upper() != "PLAINTEXT":
        conf["security.protocol"] = protocol
    if kafka_settings.sasl_mechanism:
        conf["sasl.mechanism"] = kafka_settings.sasl_mechanism
        conf["sasl.username"] = kafka_settings.sasl_username
        conf["sasl.password"] = kafka_settings.sasl_password
        # A SASL mechanism with a PLAINTEXT protocol is almost always a
        # misconfig. Default to SASL_PLAINTEXT so a dev SCRAM broker still works.
        conf.setdefault("security.protocol", "SASL_PLAINTEXT")
    if tls := kafka_tls_section(tls_exception):
        conf["tls"] = tls
    return conf


def read_recent(
    conf: dict[str, Any],
    topic: str,
    *,
    limit: int,
    group_suffix: str,
    poll_timeout: float = 1.0,
    metadata_timeout: float = 10.0,
    idle_polls: int = 5,
    max_bytes: int,
) -> tuple[list[str], bool]:
    """Read up to ``limit`` newest messages across all partitions of ``topic``.

    Returns:
        The messages, and whether any were dropped to keep their payloads within
        *max_bytes*. The newest that fit are kept.
    """
    try:
        from confluent_kafka import Consumer, KafkaError, TopicPartition
    except ImportError as exc:  # pragma: no cover - confluent-kafka is a hard dep here
        raise SamplerError(
            "Kafka sampling needs confluent-kafka (already a dfe-engine dependency)."
        ) from exc

    consumer_conf = {
        **conf,
        "group.id": f"dfe-sampler-{group_suffix}",
        "enable.auto.commit": False,
        "enable.partition.eof": True,
        "auto.offset.reset": "latest",
    }
    # build_client sets librdkafka's TLS floor before the process's first TLS client.
    consumer = build_client(Consumer, merge_config(consumer_conf, {}))
    try:
        meta = consumer.list_topics(topic, timeout=metadata_timeout)
        tmeta = meta.topics.get(topic)
        if tmeta is None or tmeta.error is not None:
            raise SamplerError(f"Kafka topic not found or in error: {topic!r}")
        partitions = list(tmeta.partitions.keys())
        if not partitions:
            return [], False

        # Ceiling divide so the tail window covers `limit` across all partitions.
        per_partition = max(1, -(-limit // len(partitions)))
        assignments: list[Any] = []
        ends: dict[int, int] = {}
        for p in partitions:
            lo, hi = consumer.get_watermark_offsets(
                TopicPartition(topic, p), timeout=metadata_timeout, cached=False
            )
            ends[p] = hi
            assignments.append(TopicPartition(topic, p, max(lo, hi - per_partition)))
        consumer.assign(assignments)

        lines = _NewestWithin(max_bytes)
        # A partition whose start is already at its end contributes nothing.
        done: set[int] = {
            p for p, hi in ends.items() if assignments_start_at_end(assignments, p, hi)
        }
        idle = 0
        while len(lines) < limit and len(done) < len(partitions):
            msg = consumer.poll(poll_timeout)
            if msg is None:
                idle += 1
                if idle >= idle_polls:
                    break
                continue
            idle = 0
            partition = msg.partition()
            # A polled message always names its partition, and only a hand-built one has None.
            if partition is None:
                continue
            err = msg.error()
            if err is not None:
                if err.code() == KafkaError._PARTITION_EOF:
                    done.add(partition)
                continue
            offset = msg.offset()
            if offset is not None and offset >= ends.get(partition, 0) - 1:
                done.add(partition)
            value = msg.value()
            if value is not None:
                lines.add(value.decode("utf-8", errors="replace"), len(value))
        kept = lines.lines()
        # Keep the newest `limit` if we overshot on the last poll batch.
        return (kept[-limit:] if len(kept) > limit else kept), lines.dropped
    finally:
        consumer.close()


class _NewestWithin:
    """The newest lines whose payloads fit a byte budget, the oldest dropped first."""

    def __init__(self, max_bytes: int) -> None:
        self._max_bytes = max_bytes
        self._held: deque[tuple[str, int]] = deque()
        self._bytes = 0
        self.dropped = False

    def __len__(self) -> int:
        return len(self._held)

    def add(self, line: str, size: int) -> None:
        """Keep *line*, a payload of *size* bytes, dropping the oldest past the budget."""
        self._held.append((line, size))
        self._bytes += size
        while self._bytes > self._max_bytes:
            _, oldest = self._held.popleft()
            self._bytes -= oldest
            self.dropped = True

    def lines(self) -> list[str]:
        """The kept lines, oldest first."""
        return [line for line, _ in self._held]


def assignments_start_at_end(assignments: list[Any], partition: int, hi: int) -> bool:
    """True when partition ``partition`` was assigned starting at its high-watermark."""
    for tp in assignments:
        if tp.partition == partition:
            return tp.offset >= hi
    return False


def build_source(conf: dict[str, Any], topic: str, *, max_messages: int, group_suffix: str) -> Any:
    """A bounded logreducer ``KafkaSource`` over ``topic`` (earliest, no commit)."""
    from logreducer.kafka import KafkaSource

    merged = merge_config(conf, {})
    # KafkaSource builds its own consumer, so the TLS floor is set before it does.
    if merged.tls_floor is not None:
        apply_tls_floor(merged.tls_floor)
    return KafkaSource(
        merged,
        group_id=f"dfe-sampler-{group_suffix}",
        topics=topic,
        max_messages=max_messages,
    )
