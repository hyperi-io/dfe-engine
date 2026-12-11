#  Project:      dfe-engine
#  File:         tests/unit/test_sampling/test_kafka_reader.py
#  Purpose:      The sampler's librdkafka config carries the Kafka TLS exception
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The config the sampler builds its consumer from, merged through scalo."""

from scalo.kafka.config import merge_config

from dfe_engine.sampling.kafka_reader import librdkafka_config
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
