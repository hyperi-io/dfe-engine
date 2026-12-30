#  Project:      dfe-engine
#  File:         outbound_url.py
#  Purpose:      Check an alert channel's URL with scalo's outbound rule
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Check an Apprise URL with scalo's outbound rule before the hunt runner sends to it."""

from urllib.parse import unquote, urlsplit

from scalo.outbound import BlockedUrlError, confine_outbound_url, refuse_blocked_host

# Apprise schemes that POST to whatever host the URL names, with the plain HTTP scheme each maps to.
_WEBHOOK_SCHEMES = {
    "apprise": "http",
    "apprises": "https",
    "form": "http",
    "forms": "https",
    "json": "http",
    "jsons": "https",
    "xml": "http",
    "xmls": "https",
}


def confine_apprise_url(url: str, field: str) -> None:
    """Refuse an Apprise URL with no service behind it, or one the hunt runner would send to its own pod.

    A webhook scheme's host is checked as an outbound URL is, resolved included. Any
    other scheme's host is checked as written, never resolved, because for most
    services it is part of the credential.

    Args:
        url: The Apprise URL.
        field: The field it came from, named in the refusal.

    Raises:
        BlockedUrlError: ``unsupported_url_scheme``, ``host_blocked`` or ``bad_url``.
    """
    from apprise.manager_plugins import NotificationManager

    try:
        parsed = urlsplit(url.strip())
    except ValueError:
        raise BlockedUrlError(f"{field} is not a URL", "bad_url") from None
    scheme = parsed.scheme.lower()
    if scheme not in NotificationManager().schemas():
        webhook = {"http": "json", "https": "jsons"}.get(scheme)
        hint = f". Write a webhook as {webhook}://" if webhook else ""
        raise BlockedUrlError(
            f"{field} scheme {scheme!r} is not an Apprise service{hint}", "unsupported_url_scheme"
        )
    webhook = _WEBHOOK_SCHEMES.get(scheme)
    if webhook is not None:
        confine_outbound_url(f"{webhook}{url.strip()[len(scheme) :]}", field)
    elif parsed.hostname:
        refuse_blocked_host(unquote(parsed.hostname), field)
