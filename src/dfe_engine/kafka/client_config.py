#  Project:      dfe-engine
#  File:         kafka/client_config.py
#  Purpose:      One librdkafka client config for every Kafka client the engine builds
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The librdkafka config behind the engine's topic admin and the sampler's consumers."""

from typing import Any

from scalo.crypto import TlsException
from scalo.kafka.providers import KafkaProviderError, provider_config
from scalo.logger import logger

from dfe_engine.kafka.contract import KafkaContractError
from dfe_engine.outbound_tls import kafka_tls_section
from dfe_engine.settings import KafkaSettings


def kafka_client_config(
    kafka: KafkaSettings,
    tls_exception: TlsException | None = None,
    *,
    bootstrap: str | None = None,
    provider: str | None = None,
    username: str | None = None,
    password: str | None = None,
) -> dict[str, Any]:
    """Build the librdkafka config for the configured broker, or the one the arguments name.

    A provider derives the protocol and mechanism through scalo's credential table. With
    no provider the settings' protocol and mechanism stand. A credential belongs to the
    broker it was issued for: a ``bootstrap`` other than the configured one, given with no
    provider or credentials, connects with none rather than sending the configured
    broker's.

    Args:
        kafka: The configured broker and credentials.
        tls_exception: The exception set for the ``kafka`` connection, if any.
        bootstrap: Brokers to use in place of ``kafka.bootstrap_servers``. Empty falls back.
        provider: A provider to derive protocol and mechanism from, in place of the configured one.
        username: SASL username in place of the configured one.
        password: SASL password in place of the configured one.

    Returns:
        A config dict for ``confluent_kafka``, with a ``tls`` section when an exception is set.

    Raises:
        KafkaContractError: The provider is unknown, or the settings name a SASL mechanism
            on a transport that is not SASL.
    """
    bootstrap = bootstrap or kafka.bootstrap_servers
    redirected = bootstrap != kafka.bootstrap_servers
    unaccompanied = provider is None and username is None and password is None

    conf: dict[str, Any]
    if redirected and unaccompanied:
        logger.warning(
            "Kafka client: bootstrap overridden to a broker that is not the configured one; "
            "connecting with no credentials rather than sending the configured broker's. "
            "Pass a provider and username/password for this address to authenticate.",
            bootstrap=bootstrap,
        )
        conf = {"bootstrap.servers": bootstrap}
    else:
        provider = provider if provider is not None else kafka.provider
        username = username if username is not None else kafka.sasl_username
        password = password if password is not None else kafka.sasl_password
        if provider:
            try:
                conf = provider_config(provider, bootstrap, username, password)
            except KafkaProviderError as exc:
                raise KafkaContractError(str(exc)) from None
        else:
            conf = _hand_set_config(kafka, bootstrap, username, password)
    if tls := kafka_tls_section(tls_exception):
        conf["tls"] = tls
    return conf


def _hand_set_config(
    kafka: KafkaSettings, bootstrap: str, username: str, password: str
) -> dict[str, Any]:
    """The config for settings that name a protocol and mechanism instead of a provider."""
    protocol = (kafka.security_protocol or "").strip()
    mechanism = kafka.sasl_mechanism
    conf: dict[str, Any] = {"bootstrap.servers": bootstrap}
    if protocol and protocol.upper() != "PLAINTEXT":
        conf["security.protocol"] = protocol
    if mechanism:
        # librdkafka accepts a mechanism on a non-SASL transport, warns to its own
        # stderr, and then connects UNAUTHENTICATED, so it is refused here.
        if not protocol.upper().startswith("SASL"):
            raise KafkaContractError(
                f"sasl.mechanism={mechanism!r} needs a SASL transport, got "
                f"security_protocol={protocol!r}; credentials would be silently dropped"
            )
        conf["sasl.mechanisms"] = mechanism
        conf["sasl.username"] = username
        conf["sasl.password"] = password
    return conf
