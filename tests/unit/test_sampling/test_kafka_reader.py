#  Project:      dfe-engine
#  File:         tests/unit/test_sampling/test_kafka_reader.py
#  Purpose:      The sampler's librdkafka config carries the Kafka TLS exception
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The config the sampler builds its consumer from, merged through scalo."""

import pytest
from scalo.kafka.config import merge_config

from dfe_engine.sampling.kafka_reader import _NewestWithin, librdkafka_config
from dfe_engine.settings import KafkaSettings, TlsExceptionSettings

EXCEPTION = TlsExceptionSettings(
    name="managed-kafka", reason="RSA chain", signatures="public_pki"
).to_scalo()


def _merged(exception=None):
    settings = KafkaSettings(provider="strimzi", bootstrap_servers="b:9093")
    return merge_config(librdkafka_config(settings, exception), {})


def test_an_exception_widens_the_signature_list_the_consumer_is_built_with():
    plain = _merged()
    widened = _merged(EXCEPTION)

    assert widened["ssl.sigalgs.list"].startswith(plain["ssl.sigalgs.list"])
    assert len(widened["ssl.sigalgs.list"]) > len(plain["ssl.sigalgs.list"])


def test_no_exception_adds_no_tls_section():
    assert "tls" not in librdkafka_config(KafkaSettings(provider="strimzi"))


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
