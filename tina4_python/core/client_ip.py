# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The client address and the trusted-proxy allow-list (ADR-0019, ADR-0049).

One resolver for ``request.ip`` and the rate limiter's bucket key: forwarding
headers count only from a peer in ``TINA4_TRUSTED_PROXIES``, a malformed chain
is ignored as a whole, and every address is canonical.
"""
import ipaddress
import json
import os

# Parsed TINA4_TRUSTED_PROXIES, cached on the raw env string so a change is
# picked up but the parse does not run per request. (raw_value, networks)
_trusted_proxy_cache: tuple = (None, ())


def _normalise_ip(value: str) -> str:
    """Strip the decorations a SOCKET PEER address can arrive with.

    Handles ``[::1]`` bracket form and an IPv6 zone id (``fe80::1%eth0``). Only
    the transport's own peer address is read this leniently; configuration and
    forwarded headers go through :func:`_strict_ip`, which refuses both.
    """
    value = value.strip()
    if value.startswith("[") and "]" in value:
        value = value[1:value.index("]")]
    if "%" in value:
        value = value.split("%", 1)[0]
    return value


def _unmapped(address):
    """An IPv4-mapped IPv6 address as its IPv4 form, so one client has one key."""
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return address.ipv4_mapped
    return address


def _parse_ip(value: str):
    """Parse a socket peer, unmapping IPv4-in-IPv6. Returns None if unparseable.

    A peer arriving as ``::ffff:10.0.0.1`` must match an allow-list entry of
    ``10.0.0.0/8`` - dual-stack listeners hand out the mapped form routinely.
    """
    try:
        return _unmapped(ipaddress.ip_address(_normalise_ip(value or "")))
    except ValueError:
        return None


def _strict_ip(value: str):
    """Exactly one IP address, or None (ADR-0049).

    For configuration and forwarded headers: no brackets, ports, zone ids,
    hostnames or zero-padded octets. IPv4-mapped IPv6 is unmapped.
    """
    if not value or "%" in value or value != value.strip():
        return None
    try:
        return _unmapped(ipaddress.ip_address(value))
    except ValueError:
        return None


def canonical_ip(value: str) -> str:
    """The canonical text of a socket peer address, or "" when it is not one.

    IPv6 is compressed lower case and IPv4-mapped IPv6 is its IPv4 form, so
    ``2001:DB8:0:0:0:0:0:1`` and ``2001:db8::1`` are the same client.
    """
    parsed = _parse_ip(value)
    return str(parsed) if parsed is not None else ""


class TrustedProxyConfigError(ValueError):
    """TINA4_TRUSTED_PROXIES holds an entry that cannot work (ADR-0049)."""


def _proxy_entry(entry: str):
    """One trusted-proxy entry as a network, or None when it is malformed."""
    if not entry or "%" in entry:
        return None
    if "/" not in entry:
        address = _strict_ip(entry)
        if address is None:
            return None
        return ipaddress.ip_network(f"{address}/{address.max_prefixlen}")
    head, _, prefix = entry.partition("/")
    if _strict_ip(head) is None or not prefix.isascii() or not prefix.isdigit():
        return None
    try:
        # A CIDR with host bits set names its network: 10.0.0.5/8 is 10.0.0.0/8.
        return ipaddress.ip_network(entry, strict=False)
    except ValueError:
        return None


def _proxy_entries(raw: str) -> list:
    """The entries of TINA4_TRUSTED_PROXIES: a comma list or a JSON array of strings."""
    text = (raw or "").strip()
    if not text:
        return []
    if not text.startswith("["):
        return [entry.strip() for entry in text.split(",")]
    try:
        entries = json.loads(text)
    except ValueError:
        entries = None
    if isinstance(entries, list) and all(isinstance(e, str) for e in entries):
        return entries
    raise TrustedProxyConfigError(
        f"TINA4_TRUSTED_PROXIES={raw!r} is not valid: a list must be a JSON array of "
        'address or CIDR strings, e.g. ["10.0.0.0/8", "fd00::/8"].'
    )


def parse_trusted_proxies(raw: str) -> tuple:
    """Parse ``TINA4_TRUSTED_PROXIES``. Raises :class:`TrustedProxyConfigError`.

    A comma list (``10.0.0.0/8, 192.168.1.5, ::1, fd00::/8``) or a JSON array of
    strings. Empty or unset means trust NOTHING, the secure default. Every
    entry must be an exact address or a CIDR range: an empty member, a port,
    brackets, a zone id, a hostname, a zero-padded octet, an out-of-range
    prefix or a value mixing the two forms stops startup (ADR-0049 supersedes
    ADR-0019's skip-and-log), because a silently skipped entry leaves a real
    proxy untrusted and looks like the whole site over-limiting.
    """
    networks = []
    for entry in _proxy_entries(raw):
        network = _proxy_entry(entry)
        if network is None:
            raise TrustedProxyConfigError(
                f"TINA4_TRUSTED_PROXIES={raw!r} is not valid: {entry!r} is not an IP address or "
                "CIDR range. Use exact addresses or networks, e.g. 10.0.0.0/8, 192.168.1.5, fd00::/8 "
                "(no ports, brackets, zone ids or empty entries)."
            )
        networks.append(network)
    return tuple(networks)


def trusted_proxy_networks() -> tuple:
    """The configured trusted-proxy networks, from ``TINA4_TRUSTED_PROXIES``.

    Startup validates the setting (an invalid one stops the boot); this is the
    per-request read, cached on the raw string. Should the environment be
    changed to an invalid value after startup, nothing is trusted - the safe
    reading - and that is logged once.
    """
    global _trusted_proxy_cache
    raw = os.environ.get("TINA4_TRUSTED_PROXIES", "")
    cached_raw, cached_networks = _trusted_proxy_cache
    if raw == cached_raw:
        return cached_networks
    try:
        networks = parse_trusted_proxies(raw)
    except TrustedProxyConfigError as exc:
        from tina4_python.debug import Log
        Log.error(f"{exc} Trusting no proxy.")
        networks = ()
    _trusted_proxy_cache = (raw, networks)
    return networks


def _covered(address, networks) -> bool:
    return any(address in network for network in networks)


def is_trusted_proxy(address: str) -> bool:
    """Is this address a configured trusted proxy?"""
    networks = trusted_proxy_networks()
    if not networks or not address:
        return False
    parsed = _parse_ip(address)
    return parsed is not None and _covered(parsed, networks)


def _extract_ip(scope: dict, headers: dict, peer: str = "") -> str:
    """Resolve the canonical client IP (ADR-0049), or "" when the peer is unknown.

    ``X-Forwarded-For`` is set by whoever sends it, so it is consulted only
    when the raw socket peer is listed in ``TINA4_TRUSTED_PROXIES``; otherwise
    the peer IS the client.

    From a trusted peer every comma member must be exactly one IP address. One
    malformed member (empty, a port, brackets, a zone id, a hostname) voids the
    whole chain and the peer is used, so a malformed value can never choose a
    rate-limit bucket. For a valid chain the RIGHTMOST hop that is not itself a
    trusted proxy wins (a client can prepend; the proxy appends); when every hop
    is trusted, the leftmost. With no X-Forwarded-For, one valid X-Real-IP is
    used. Every result is canonical: IPv6 compressed lower case, IPv4-mapped
    unmapped.
    """
    peer_ip = _parse_ip(peer)
    if peer_ip is None:
        return ""
    networks = trusted_proxy_networks()
    if not networks or not _covered(peer_ip, networks):
        return str(peer_ip)

    forwarded = headers.get("x-forwarded-for", "")
    if forwarded.strip():
        return _forwarded_client(forwarded, networks) or str(peer_ip)
    real_ip = _strict_ip(headers.get("x-real-ip", "").strip())
    return str(real_ip) if real_ip is not None else str(peer_ip)


def _forwarded_client(forwarded: str, networks) -> str:
    """The client an X-Forwarded-For chain names, or "" when any member is malformed."""
    hops = [_strict_ip(member.strip()) for member in forwarded.split(",")]
    if any(hop is None for hop in hops):
        return ""
    for hop in reversed(hops):
        if not _covered(hop, networks):
            return str(hop)
    return str(hops[0])
