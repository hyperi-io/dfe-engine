#  Project:      dfe-engine
#  File:         orgs/wec.py
#  Purpose:      Which Windows hosts an ingest credential signs in, and the listeners they need
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The Windows event rows of dfe-receiver's ``wec`` section.

A Windows host presents no bearer token. It signs in with Kerberos or with a machine
certificate, and an ingest credential with a ``wec`` block is the receiver's row for the
hosts of one domain or one CA. A listener takes one sign-in method, so each method with a
row has a listener of its own on a fixed port, and ``wec.enabled`` follows from having a row.

A row names files in the receiver's container, a secret in the deployment's store and a realm
or CA that belongs to somebody, so only an operator writes one.
"""

import posixpath
import re
from collections.abc import Iterable
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator
from scalo.logger import logger

if TYPE_CHECKING:
    from dfe_engine.orgs.ingest_credentials import IngestCredential
    from dfe_engine.settings import WecSettings

WEC_BOOKMARK_TOPIC = "dfe_receiver_wec_bookmarks"
"""dfe-receiver's own default for ``wec.bookmarks.kafka.topic``, declared in dfe-schemas."""

WecMethod = Literal["kerberos", "certificate"]
"""How the hosts of one row sign in."""

WecStore = Literal["kafka", "file"]
"""Where dfe-receiver keeps each host's place in its logs."""

# The specs scalo-rs's secret providers take.
_SECRET_REFERENCE = re.compile(
    r"(?:vault|bao|openbao):[^:]+:.+|aws:[^:]+(?::[^:]+)?|env:.+|file:/.+"
)
_VAULT_ALIAS = re.compile(r"(?:bao|openbao):")
_NAME = re.compile(r"[a-z0-9._*-]+")
_FINGERPRINT = re.compile(r"[0-9a-fA-F]{64}")

_OLDER_WINDOWS = {
    "name": "older-windows",
    "reason": "Windows 10 and Server 2019 or older have no TLS 1.3",
    "versions": "tls12",
}

_NAMES = "host name in lower case with one '*' at most"
_MOST_ENTRIES = 1000


# No message here repeats the value, which may be a password or a key pasted into the wrong field.


def _printable(value: str) -> str:
    # What YAML can't keep is never printable, so what passes can be stored.
    if not value.isprintable() or value != value.strip():
        raise ValueError("not printable characters alone, with no space at either end")
    return value


def _reference(value: str) -> str:
    if _SECRET_REFERENCE.fullmatch(value) is None:
        raise ValueError(
            "not a secret reference. Use vault:mount/path:key, file:/path, env:NAME or "
            "aws:secret. The value is not repeated here because it may be the password"
        )
    return value


def _normal_path(value: str) -> str:
    # normpath keeps a leading '//', which POSIX lets mean something else.
    if value[:1] != "/" or value[:2] in ("/", "//") or posixpath.normpath(value) != value:
        raise ValueError("not an absolute path without '//', '/./', '/../' or a trailing '/'")
    return value


def _is_name(value: str) -> bool:
    return (
        _NAME.fullmatch(value) is not None
        and value.count("*") <= 1
        and any(char.isalnum() or char == "*" for char in value)
    )


def _name(value: str) -> str:
    if not _is_name(value):
        raise ValueError(f"not a {_NAMES}")
    return value


def _name_or_fingerprint(value: str) -> str:
    if _FINGERPRINT.fullmatch(value) is None and not _is_name(value):
        raise ValueError(f"not a {_NAMES}, or a certificate's SHA-256 in hex")
    return value


_Text = Annotated[str, Field(min_length=1, max_length=512), AfterValidator(_printable)]
_Reference = Annotated[
    str, Field(max_length=1024), AfterValidator(_reference), AfterValidator(_printable)
]
_Path = Annotated[
    str, Field(max_length=1024), AfterValidator(_normal_path), AfterValidator(_printable)
]
_HostName = Annotated[str, Field(max_length=253), AfterValidator(_name)]
_Denied = Annotated[str, Field(max_length=253), AfterValidator(_name_or_fingerprint)]


class WecKerberosRow(BaseModel):
    """The service account of one Active Directory domain."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    realm: _Text = Field(description="The domain's DNS name, such as `CORP.ACME.EXAMPLE`")
    account: _Text = Field(description="The service account's name, as Active Directory spells it")
    passwords_secret: _Reference = Field(
        description="Where dfe-receiver reads the account's passwords, such as "
        "`vault:secret/wec:passwords`. A reference, never the password. The secret holds one "
        "password a line, the current one first"
    )
    salt: _Text | None = Field(
        default=None,
        description="The account's salt, only where it isn't the realm in upper case followed "
        "by the account",
    )

    def key_source(self) -> tuple[str, str]:
        """The salt and the secret reference its keys come from, each spelt one way."""
        reference = _VAULT_ALIAS.sub("vault:", self.passwords_secret, count=1)
        if reference.startswith("file:"):
            reference = posixpath.normpath(reference)
        return self.salt or f"{self.realm.upper()}{self.account}", reference


class WecIdentity(BaseModel):
    """The Windows hosts a credential signs in: one domain's, or those one site's CAs sign for."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    kerberos: WecKerberosRow | None = Field(
        default=None, description="Sign hosts in with Kerberos. Set this or ca_files"
    )
    ca_files: list[_Path] = Field(
        default_factory=list,
        max_length=_MOST_ENTRIES,
        description="Sign hosts in with a certificate from one of these CAs: absolute paths of "
        "PEM files in dfe-receiver's container",
    )
    names: list[_HostName] = Field(
        min_length=1,
        max_length=_MOST_ENTRIES,
        description="The hosts it takes, by full name in lower case with one `*` at most. "
        "`*.corp.acme.example` is every host in that domain",
    )
    denied: list[_Denied] = Field(
        default_factory=list,
        max_length=_MOST_ENTRIES,
        description="The hosts it refuses all the same, by name or by the SHA-256 of a "
        "certificate in hex",
    )

    @model_validator(mode="after")
    def _has_one_method(self) -> WecIdentity:
        if (self.kerberos is None) != bool(self.ca_files):
            raise ValueError("set one of kerberos and ca_files")
        return self

    @property
    def method(self) -> WecMethod:
        """How its hosts sign in."""
        return "certificate" if self.kerberos is None else "kerberos"


def _overlap(one: str, other: str) -> bool:
    """Whether a host name can match both patterns, each with one ``*`` at most."""
    if "*" not in one:
        one, other = other, one
    if "*" not in one:
        return one == other
    prefix, suffix = one.split("*")
    if "*" not in other:
        return (
            len(other) >= len(prefix) + len(suffix)
            and other.startswith(prefix)
            and other.endswith(suffix)
        )
    head, tail = other.split("*")
    return (prefix.startswith(head) or head.startswith(prefix)) and (
        suffix.endswith(tail) or tail.endswith(suffix)
    )


def clash(row: WecIdentity, other: WecIdentity) -> tuple[str, str] | None:
    """The field of *row* that stops dfe-receiver telling its hosts from *other*'s, and why."""
    if row.kerberos is not None and other.kerberos is not None:
        ours, theirs = row.kerberos, other.kerberos
        if (ours.realm.lower(), ours.account.lower()) == (
            theirs.realm.lower(),
            theirs.account.lower(),
        ):
            return "wec.kerberos.account", "it signs hosts in with this account"
        if ours.key_source() == theirs.key_source():
            return "wec.kerberos.salt", "its salt and passwords_secret give the same keys"
        shared = "in the same realm" if ours.realm.lower() == theirs.realm.lower() else ""
    else:
        shared = "on the same CA" if set(row.ca_files) & set(other.ca_files) else ""
    if shared:
        for name in row.names:
            if any(_overlap(name, taken) for taken in other.names):
                return "wec.names", f"it is {shared} and takes hosts {name!r} matches"
    return None


def wec_store(settings: WecSettings, *, bus: bool) -> WecStore:
    """Where the receiver keeps each host's place in its logs. *bus* is whether there is a Kafka."""
    return settings.store or ("kafka" if bus else "file")


def wec_rows(credentials: Iterable[IngestCredential]) -> list[tuple[str, WecIdentity]]:
    """Each credential that signs Windows hosts in, as its id and its row, sorted by id."""
    return sorted(
        ((c.name, c.wec) for c in credentials if c.wec is not None), key=lambda row: row[0]
    )


def _listener(
    method: WecMethod, rows: list[tuple[str, WecIdentity]], settings: WecSettings
) -> dict[str, Any]:
    """One ``wec.listeners`` entry. The weaker TLS it allows is written out in the site's config."""
    port = settings.kerberos_port if method == "kerberos" else settings.certificate_port
    exception = dict(_OLDER_WINDOWS)
    if method == "certificate":
        exception["signatures"] = "public_pki"
    return {
        "bind_address": f"0.0.0.0:{port}",
        "tls": {
            "enabled": True,
            "cert_file": settings.cert_file,
            "key_file": settings.key_file,
            "exception": exception,
        },
        "identities": [
            {"credential": name, **row.model_dump(mode="json", exclude_defaults=True)}
            for name, row in rows
        ],
    }


def compile_wec(
    credentials: Iterable[IngestCredential], settings: WecSettings, *, bus: bool, deployment: str
) -> dict[str, Any]:
    """dfe-receiver's ``wec`` blocks by name, empty while no credential signs Windows hosts in.

    A row whose org is disabled stays, with no binding, so the receiver refuses its hosts.
    With no server certificate named there are no blocks: the receiver would not load them.

    Args:
        credentials: Every ingest credential.
        settings: The ports, the store and the server certificate the deployer named.
        bus: Whether there is a Kafka, which decides a store left unset.
        deployment: What keeps this deployment's bookmarks apart on a shared cluster.
    """
    rows = wec_rows(credentials)
    if not rows:
        return {}
    if not settings.certificate_named:
        logger.error(
            "Windows event listeners left out: no server certificate is named",
            ingest_ids=[name for name, _ in rows],
        )
        return {}
    methods: tuple[WecMethod, ...] = ("kerberos", "certificate")
    listeners = [
        _listener(method, taken, settings)
        for method in methods
        if (taken := [(name, row) for name, row in rows if row.method == method])
    ]
    blocks: dict[str, Any] = {
        "wec_enabled": True,
        "wec_listeners": listeners,
        "wec_store": wec_store(settings, bus=bus),
    }
    if deployment:
        blocks["wec_deployment"] = deployment
    return blocks
