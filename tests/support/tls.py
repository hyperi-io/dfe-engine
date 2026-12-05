#  Project:      dfe-engine
#  File:         tests/support/tls.py
#  Purpose:      A throwaway PKI and a one-connection TLS handshake for tests
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A throwaway CA with a server and a client certificate, and a loopback handshake.

The server certificate names ``localhost`` and ``127.0.0.1``, so a client context with
hostname checking on accepts it once it trusts the CA.
"""

import datetime
import ipaddress
import socket
import ssl
import threading
from dataclasses import dataclass
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


@dataclass(frozen=True, slots=True)
class ThrowawayPki:
    """PEM files of one throwaway CA and the two leaves it signed.

    Attributes:
        ca_file: The CA certificate.
        server_cert: The server certificate, for localhost and 127.0.0.1.
        server_key: The server's private key.
        client_cert: A client certificate.
        client_key: The client's private key.
    """

    ca_file: Path
    server_cert: Path
    server_key: Path
    client_cert: Path
    client_key: Path


def mint_pki(directory: Path, *, p256: bool = False) -> ThrowawayPki:
    """Write a CA, a server and a client certificate under ``directory``.

    Args:
        directory: Where the PEM files go.
        p256: Use P-256 keys and SHA-256 signatures, where the default is P-384 and SHA-384.

    Returns:
        The file paths.
    """
    curve: ec.EllipticCurve = ec.SECP256R1() if p256 else ec.SECP384R1()
    digest: hashes.HashAlgorithm = hashes.SHA256() if p256 else hashes.SHA384()
    ca_key = ec.generate_private_key(curve)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "dfe-engine test CA")])
    # X.509 strict verification wants key identifiers and key usage on every certificate.
    ca = (
        _builder(ca_name, ca_name, ca_key.public_key())
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(_key_usage(cert_sign=True), critical=True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False
        )
        .sign(ca_key, digest)
    )
    authority = x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key())
    files = ThrowawayPki(
        ca_file=directory / "ca.crt",
        server_cert=directory / "server.crt",
        server_key=directory / "server.key",
        client_cert=directory / "client.crt",
        client_key=directory / "client.key",
    )
    files.ca_file.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    names = x509.SubjectAlternativeName(
        [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
    )
    leaves = (
        (files.server_cert, files.server_key, "localhost", ExtendedKeyUsageOID.SERVER_AUTH),
        (files.client_cert, files.client_key, "client", ExtendedKeyUsageOID.CLIENT_AUTH),
    )
    for cert_file, key_file, common_name, usage in leaves:
        key = ec.generate_private_key(curve)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
        cert = (
            _builder(subject, ca_name, key.public_key())
            .add_extension(names, critical=False)
            .add_extension(x509.ExtendedKeyUsage([usage]), critical=False)
            .add_extension(_key_usage(cert_sign=False), critical=True)
            .add_extension(authority, critical=False)
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
            )
            .sign(ca_key, digest)
        )
        cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_file.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
    return files


def _key_usage(*, cert_sign: bool) -> x509.KeyUsage:
    return x509.KeyUsage(
        digital_signature=not cert_sign,
        content_commitment=False,
        key_encipherment=False,
        data_encipherment=False,
        key_agreement=False,
        key_cert_sign=cert_sign,
        crl_sign=cert_sign,
        encipher_only=False,
        decipher_only=False,
    )


def _builder(
    subject: x509.Name, issuer: x509.Name, public_key: ec.EllipticCurvePublicKey
) -> x509.CertificateBuilder:
    now = datetime.datetime.now(datetime.UTC)
    return (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(public_key)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
    )


def handshake(client: ssl.SSLContext, server: ssl.SSLContext) -> str:
    """Complete one TLS handshake over loopback between two contexts.

    Args:
        client: The client context. It checks the server as ``localhost``.
        server: The server context.

    Returns:
        The TLS version the two agreed, such as ``TLSv1.3``.

    Raises:
        ssl.SSLError: Either side refused the handshake.
    """
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]

        def serve_one() -> None:
            conn, _ = listener.accept()
            try:
                with server.wrap_socket(conn, server_side=True):
                    pass
            except OSError:
                conn.close()

        thread = threading.Thread(target=serve_one, daemon=True)
        thread.start()
        try:
            with (
                socket.create_connection(("127.0.0.1", port), timeout=10.0) as raw,
                client.wrap_socket(raw, server_hostname="localhost") as tls,
            ):
                return str(tls.version())
        finally:
            thread.join(10.0)
