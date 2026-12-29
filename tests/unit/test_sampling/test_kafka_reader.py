#  Project:      dfe-engine
#  File:         tests/unit/test_sampling/test_kafka_reader.py
#  Purpose:      The sampler's librdkafka config carries the Kafka TLS exception
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The config the sampler builds its consumer from, merged through scalo."""

import socket

import pytest
from scalo.kafka.config import merge_config

from dfe_engine.kafka.client_config import kafka_client_config
from dfe_engine.kafka.contract import KafkaContractError
from dfe_engine.sampling import Sampler, SamplerError
from dfe_engine.sampling.kafka_reader import _NewestWithin, read_recent
from dfe_engine.settings import (
    ClickHouseSettings,
    KafkaSettings,
    SamplerSettings,
    TlsExceptionSettings,
)

EXCEPTION = TlsExceptionSettings(
    name="managed-kafka", reason="RSA chain", signatures="public_pki"
).to_scalo()


def _merged(exception=None):
    settings = KafkaSettings(provider="strimzi", bootstrap_servers="b:9093")
    return merge_config(kafka_client_config(settings, exception), {})


def test_an_exception_widens_the_signature_list_the_consumer_is_built_with():
    plain = _merged()
    widened = _merged(EXCEPTION)

    assert widened["ssl.sigalgs.list"].startswith(plain["ssl.sigalgs.list"])
    assert len(widened["ssl.sigalgs.list"]) > len(plain["ssl.sigalgs.list"])


def test_no_exception_adds_no_tls_section():
    assert "tls" not in kafka_client_config(KafkaSettings(provider="strimzi"))


def test_a_mechanism_on_a_plaintext_transport_is_refused_not_upgraded():
    """The sampler once raised the protocol to SASL_PLAINTEXT. The topic admin refuses the same settings."""
    settings = KafkaSettings(
        security_protocol="PLAINTEXT", sasl_mechanism="SCRAM-SHA-512", sasl_username="u"
    )

    with pytest.raises(KafkaContractError, match="needs a SASL transport"):
        kafka_client_config(settings)
    sampler = Sampler(SamplerSettings(), settings, ClickHouseSettings())
    with pytest.raises(SamplerError, match="needs a SASL transport"):
        sampler._kafka_conf()


def test_a_broker_that_never_answers_is_a_sampler_error_that_names_no_broker():
    with socket.create_server(("127.0.0.1", 0)) as closed:
        port = closed.getsockname()[1]

    with pytest.raises(SamplerError, match="can't read 'events'") as raised:
        read_recent(
            {"bootstrap.servers": f"127.0.0.1:{port}"},
            "events",
            limit=1,
            group_suffix="test",
            metadata_timeout=1.0,
            max_bytes=1024,
        )
    assert str(port) not in str(raised.value)


@pytest.mark.parametrize(
    ("max_bytes", "sizes", "kept", "dropped"),
    [
        pytest.param(100, [10, 20, 30], [0, 1, 2], False, id="under-the-budget"),
        pytest.param(60, [10, 20, 30], [0, 1, 2], False, id="exactly-the-budget"),
        pytest.param(50, [10, 20, 30], [1, 2], True, id="oldest-dropped-first"),
        pytest.param(30, [10, 20, 30], [2], True, id="newest-alone-fits"),
        pytest.param(25, [10, 20, 30], [], True, id="newest-alone-too-big"),
        pytest.param(1, [], [], False, id="nothing-read"),
    ],
)
def test_the_tail_keeps_the_newest_lines_that_fit(max_bytes, sizes, kept, dropped):
    tail = _NewestWithin(max_bytes)
    for index, size in enumerate(sizes):
        tail.add(f"line-{index}", size)

    assert tail.lines() == [f"line-{index}" for index in kept]
    assert len(tail) == len(kept)
    assert tail.dropped is dropped
