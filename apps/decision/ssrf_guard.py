"""Fail-closed SSRF validation for outbound HTTP(S) requests.

This module provides a single source of truth for validating that an outbound
URL points to a public, global internet address. It is used by:

- ``apps.decision.sources`` — RSS feed fetching (urllib)
- ``apps.decision.provider_probe`` — LLM provider connectivity probes (requests)

Security properties (fail-closed):

1. Only ``http`` and ``https`` schemes are allowed.
2. The hostname must be present and non-empty.
3. Localhost and loopback variants are rejected (including trailing-dot forms
   like ``localhost.`` and case variants like ``LOCALHOST``).
4. Literal IP addresses (IPv4 and IPv6) are validated directly: private,
   loopback, link-local, reserved, multicast, unspecified, and any other
   non-global special-purpose address (e.g. shared/CGNAT ``100.64.0.0/10``)
   are rejected. This covers cloud metadata endpoints such as
   ``169.254.169.254``.
5. Domain names are resolved with ``socket.getaddrinfo`` which returns **all**
   A and AAAA records. **Every** resolved address must be global; if any single
   record is non-public the URL is rejected. This defeats round-robin DNS
   poisoning where one record is internal.
6. DNS resolution failure rejects the URL (fail closed). The previous
   implementation used ``except Exception: pass`` which failed open.
7. Alternative/ambiguous IP representations (hex ``0x7f000001``, octal,
   decimal integers) are not parsed by ``ipaddress`` and will fail DNS
   resolution, causing rejection. If the resolver does map them to an
   internal address, step 5 catches it.

Residual limitation — DNS rebinding (TOCTOU):

Validation and connection are separate steps. An attacker who controls DNS
for a validated domain could rebind it to a private address between the
validation call and the actual connection. Full address pinning (connecting
to the validated IP while preserving TLS SNI/Host headers) is not feasible
within this bounded package without a custom HTTP transport. Mitigations
applied instead:

- Redirects are disabled at the transport layer (see ``sources.py`` no-redirect
  opener and ``provider_probe.py`` ``allow_redirects=False``), so a redirect
  to a private address is never followed.
- Every outbound URL is validated immediately before the connection attempt.

For high-assurance deployments, consider a custom ``HTTPAdapter`` that pins
the validated address at connection time.
"""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlparse

__all__ = ['is_safe_public_http_url', 'NoRedirectHandler', 'build_no_redirect_opener']

# Hostnames that always denote the local machine, including trailing-dot and
# case variants (normalised before comparison).
_LOCALHOST_NAMES = frozenset({
    'localhost',
    'localhost.localdomain',
    'localhost4',
    'localhost6',
    'ip6-localhost',
    'ip6-loopback',
})

# Well-known metadata / internal service IPv4 literals that some resolvers
# might map from alternative names. Checked explicitly for defence in depth.
_NON_PUBLIC_LITERALS = frozenset({
    '0.0.0.0',
    '127.0.0.1',
    '169.254.169.254',
})


def _normalize_host(host: str) -> str:
    """Lowercase and strip a single trailing dot (FQDN root label)."""
    return host.strip().lower().rstrip('.')


def _is_global_ip_str(ip_str: str) -> bool:
    """True only if the IP string is a global unicast address.

    Rejects private, loopback, link-local, reserved, multicast, and
    unspecified addresses for both IPv4 and IPv6, and additionally requires
    ``ipaddress``'s ``is_global`` so that non-global special-purpose ranges
    such as shared/CGNAT space (``100.64.0.0/10``) are rejected even when
    none of the individual flags match. Also rejects IPv4-mapped IPv6
    addresses that point to non-public IPv4 space (``::ffff:127.0.0.1``).
    """
    # Strip a possible IPv6 scope id (e.g. ``fe80::1%eth0``).
    ip_str = ip_str.split('%', 1)[0]
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if ip.is_private or ip.is_loopback or ip.is_link_local:
        return False
    if ip.is_reserved or ip.is_multicast or ip.is_unspecified:
        return False
    # IPv4-mapped IPv6: ::ffff:a.b.c.d — validate the embedded IPv4 address.
    if ip.version == 6:
        mapped = ip.ipv4_mapped
        if mapped is not None:
            return _is_global_ip_str(str(mapped))
        # 6to4 (2002::/16) and Teredo (2001::/32) embed IPv4 addresses that
        # could be internal; reject them outright for fail-closed behaviour.
        if ip in ipaddress.ip_network('2002::/16'):
            return False
        if ip in ipaddress.ip_network('2001::/32'):
            return False
    # Fail-closed: require global scope. The explicit flag checks above
    # still matter because some non-global ranges (e.g. multicast
    # ``224.0.0.0/4`` and ``ff00::/8``) report is_global=True.
    return ip.is_global


def _resolve_all_addresses(host: str) -> list[str]:
    """Resolve ALL A and AAAA records for ``host``.

    Raises ``socket.gaierror`` (or ``OSError``) on DNS failure — callers must
    treat that as a rejection (fail closed).
    """
    infos = socket.getaddrinfo(host, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
    addresses: list[str] = []
    seen: set[str] = set()
    for info in infos:
        # info = (family, type, proto, canonname, sockaddr)
        sockaddr = info[4]
        addr = sockaddr[0]
        if addr not in seen:
            seen.add(addr)
            addresses.append(addr)
    return addresses


def is_safe_public_http_url(url: str) -> bool:
    """Fail-closed validation of an outbound HTTP(S) URL.

    Returns ``True`` only when every check passes:

    - scheme is ``http`` or ``https``
    - hostname is present
    - hostname is not a localhost/loopback variant
    - if the hostname is a literal IP, it is global
    - if the hostname is a domain, DNS resolution succeeds AND **all**
      resolved A/AAAA records are global

    Returns ``False`` on any parse error, DNS error, or non-public address.
    """
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    if parsed.scheme not in ('http', 'https'):
        return False
    host = parsed.hostname
    if not host:
        return False

    host = _normalize_host(host)
    if not host:
        return False

    # Localhost and loopback name variants.
    if host in _LOCALHOST_NAMES:
        return False

    # Literal IP address? Validate directly without DNS.
    try:
        ipaddress.ip_address(host.split('%', 1)[0])
        # It parsed as an IP literal — enforce global scope.
        return _is_global_ip_str(host)
    except ValueError:
        pass  # Not a literal IP; treat as a domain name below.

    # Defence in depth: well-known non-public literals that might reach us
    # in non-standard forms.
    if host in _NON_PUBLIC_LITERALS:
        return False

    # Domain name: resolve ALL A and AAAA records. Fail closed on DNS error.
    try:
        addresses = _resolve_all_addresses(host)
    except (socket.gaierror, OSError):
        return False
    if not addresses:
        return False
    for addr in addresses:
        if not _is_global_ip_str(addr):
            return False
    return True


class NoRedirectHandler:
    """urllib ``HTTPRedirectHandler`` subclass that refuses all redirects.

    Usage::

        import urllib.request
        from apps.decision.ssrf_guard import build_no_redirect_opener

        opener = build_no_redirect_opener()
        with opener.open(request, timeout=8) as resp:
            ...

    A 3xx response raises ``urllib.error.HTTPError`` instead of being followed,
    so a redirect to a private address (e.g. ``169.254.169.254``) is never
    requested.
    """

    @staticmethod
    def _redirect_request(req, fp, code, msg, headers, newurl):
        return None


def build_no_redirect_opener():
    """Build a ``urllib.request.OpenerDirector`` that never follows redirects."""
    import urllib.request

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    return urllib.request.build_opener(_NoRedirect)
