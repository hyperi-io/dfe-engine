#  Project:      dfe-engine
#  File:         tests/unit/test_outbound_properties.py
#  Purpose:      Property tests over the channel guard, sigma reader and template converter
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Generated channel URLs, rule files and templates meet their parsers as documented."""

import ipaddress
import json

from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from scalo.outbound import BlockedUrlError

from dfe_engine.feeds.types import UnreadableFileError
from dfe_engine.outbound_url import confine_apprise_url
from dfe_engine.services.schema.elastic_schema_service import (
    ElasticSchemaConversionError,
    ElasticSchemaService,
)
from dfe_engine.sigma.feed_type import SigmaFeedType

FUZZ = settings(
    max_examples=300,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)


def _refused(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Say whether scalo's rule refuses *ip*."""
    return (
        ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip.is_reserved
    )


@st.composite
def _webhook_host(draw):
    """An IP literal written the ways a resolver reads it, with no DNS lookup needed."""
    ip = draw(st.ip_addresses())
    if ip.version == 6:
        return ip, f"[{ip}]"
    form = draw(st.sampled_from(["dotted", "decimal", "hex"]))
    if form == "decimal":
        return ip, str(int(ip))
    if form == "hex":
        return ip, hex(int(ip))
    return ip, str(ip)


@FUZZ
@given(st.sampled_from(["json", "jsons", "xml", "xmls", "form", "forms"]), _webhook_host())
@example("json", (ipaddress.ip_address("127.0.0.1"), "2130706433"))
@example("jsons", (ipaddress.ip_address("127.0.0.1"), "0x7f000001"))
@example("xml", (ipaddress.ip_address("169.254.169.254"), "2852039166"))
@example("form", (ipaddress.ip_address("::1"), "[::1]"))
@example("json", (ipaddress.ip_address("::ffff:127.0.0.1"), "[::ffff:127.0.0.1]"))
@example("json", (ipaddress.ip_address(0), "0"))
def test_a_webhook_channel_to_a_refused_address_is_refused_in_any_spelling(scheme, host):
    ip, written = host
    try:
        confine_apprise_url(f"{scheme}://{written}/hook", "url")
    except BlockedUrlError as exc:
        assert exc.code == "host_blocked"
        assert _refused(ip)
    else:
        assert not _refused(ip)


@FUZZ
@given(st.text(max_size=120))
@example("json://[")
def test_any_channel_text_is_accepted_or_refused_by_scalos_rule(url):
    try:
        confine_apprise_url(url, "url")
    except BlockedUrlError:
        pass


_SIGMA = SigmaFeedType(field_maps=lambda: None, default_standard=lambda: "sigma")


@FUZZ
@given(st.text(max_size=600))
def test_any_rule_file_parses_or_says_it_cannot_be_read(text):
    try:
        items = _SIGMA.parse("rule.yml", text)
    except UnreadableFileError:
        return
    # A rule with no id has an empty one, which the catalogue turns away by name.
    assert all(isinstance(item.id, str) for item in items)


_TEMPLATE_KEYS = st.sampled_from(["template", "mappings", "properties", "type", "fields", "a"])
_TEMPLATE = st.recursive(
    st.none()
    | st.booleans()
    | st.integers()
    | st.sampled_from(["keyword", "long", "date", "object"]),
    lambda inner: st.lists(inner, max_size=3) | st.dictionaries(_TEMPLATE_KEYS, inner, max_size=4),
    max_leaves=40,
)


@FUZZ
@given(
    st.binary(max_size=600)
    | st.dictionaries(_TEMPLATE_KEYS, _TEMPLATE, max_size=4)
    | _TEMPLATE.map(json.dumps)
)
def test_any_template_converts_or_raises_a_conversion_error(template):
    try:
        ElasticSchemaService.template_json_to_columns(template)
    except ElasticSchemaConversionError:
        pass
