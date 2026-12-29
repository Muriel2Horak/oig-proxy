#!/usr/bin/env python3
"""Resolve the upstream separately from DNS overrides served to the BOX."""

from __future__ import annotations

import errno
import logging
import os
import socket
import struct
from collections.abc import Callable
from ipaddress import IPv4Address, ip_address

logger = logging.getLogger(__name__)

DEFAULT_DNS_SERVER = socket.inet_ntoa(bytes((8, 8, 8, 8)))
BACKUP_DNS_SERVERS = (socket.inet_ntoa(bytes((1, 1, 1, 1))), DEFAULT_DNS_SERVER)


def _ipv4(value: str) -> str | None:
    """Canonicalize even the abbreviated numeric forms accepted by connect()."""
    try:
        return socket.inet_ntoa(socket.inet_aton(value))
    except (OSError, ValueError):
        return None


def is_listener_address(address: str, listen_host: str) -> bool:
    """Check a same-port target against the bound IPv4 listener, including HA aliases."""
    ip = IPv4Address(address)
    if ip.is_unspecified:
        return True
    if listen_host and not ip_address(listen_host).is_unspecified:
        return address == listen_host
    if ip.is_loopback or address in (os.getenv("HA_IP"), os.getenv("DNS_OVERRIDE_IP")):
        return True
    # A wildcard listener includes every local interface. Let the OS check
    # ownership without making a connection or sending a packet.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.bind((address, 0))
        except OSError as exc:
            if exc.errno == errno.EADDRNOTAVAIL:
                return False
            raise
    return True


def _system_ipv4(hostname: str) -> str | None:
    """Keep the original OS fallback, but check the result before opening TCP."""
    try:
        records = socket.getaddrinfo(hostname, None, socket.AF_INET, socket.SOCK_STREAM)
    except OSError:
        return None
    return str(records[0][4][0]) if records else None


def resolve_cloud_ipv4(
    hostname: str, upstream: str, points_to_self: Callable[[str], bool],
    lookup: Callable[[str, str, float], str | None],
) -> str | None:
    """Use independent DNS only if the primary path points back at this listener."""
    literal = _ipv4(hostname)
    if literal is not None:
        return None if points_to_self(literal) else literal

    source = upstream
    address = lookup(hostname, upstream, 5.0)
    if not address:
        source = "system"
        address = _system_ipv4(hostname)
    if not address:
        return None
    if not points_to_self(address):
        logger.info("Cloud host %s resolved to %s via %s", hostname, address, source)
        return address

    logger.warning("Cloud DNS loop: %s via %s points to proxy at %s", hostname, source, address)
    for backup in BACKUP_DNS_SERVERS:
        if backup == upstream:
            continue
        alternative = lookup(hostname, backup, 2.0)
        if alternative and not points_to_self(alternative):
            logger.info(
                "Cloud host %s resolved to %s via %s (DNS fallback)", hostname, alternative, backup,
            )
            return alternative
    return None


def _skip_dns_name(data: bytes, offset: int) -> int:
    """Skip over a DNS name field, handling compression pointers."""
    while offset < len(data):
        length = data[offset]
        if length == 0:
            return offset + 1
        if (length & 0xC0) == 0xC0:
            # Compression pointer — always 2 bytes, terminates the name
            return offset + 2
        offset += length + 1
    return offset


def resolve_a_record(
    hostname: str,
    dns_server: str = DEFAULT_DNS_SERVER,
    timeout: float = 5.0,
) -> str | None:
    """Resolve *hostname* to an IPv4 address using *dns_server* directly.

    Sends a raw UDP DNS A-record query to *dns_server*:53 without going
    through the OS resolver (/etc/resolv.conf).

    If *hostname* is already a dotted-quad IP address it is returned
    unchanged (no query is sent).

    Returns the first A record as a dotted-quad string, or ``None`` if
    resolution fails for any reason.
    """
    try:
        socket.inet_aton(hostname)
        return hostname
    except OSError:
        pass

    query_id = struct.unpack(">H", os.urandom(2))[0]

    # DNS header: ID | flags(RD=1) | QDCOUNT=1 | ANCOUNT=0 | NSCOUNT=0 | ARCOUNT=0
    header = struct.pack(">HHHHHH", query_id, 0x0100, 1, 0, 0, 0)

    # Encode question: labels + null terminator + QTYPE=A + QCLASS=IN
    question = b""
    for label in hostname.rstrip(".").split("."):
        encoded = label.encode("ascii")
        question += bytes([len(encoded)]) + encoded
    question += b"\x00"
    question += struct.pack(">HH", 1, 1)  # QTYPE=A(1), QCLASS=IN(1)

    packet = header + question

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(timeout)
            sock.sendto(packet, (dns_server, 53))
            response, _ = sock.recvfrom(512)
    except OSError as exc:
        logger.warning("DNS query for %s via %s failed: %s", hostname, dns_server, exc)
        return None

    if len(response) < 12:
        logger.warning("DNS response for %s too short (%d bytes)", hostname, len(response))
        return None

    resp_id, _flags, qdcount, ancount = struct.unpack(">HHHH", response[0:8])
    if resp_id != query_id:
        logger.warning("DNS response ID mismatch for %s", hostname)
        return None
    if ancount == 0:
        logger.warning("DNS response for %s has no answers", hostname)
        return None

    try:
        offset = 12
        for _ in range(qdcount):
            offset = _skip_dns_name(response, offset)
            offset += 4  # QTYPE + QCLASS

        for _ in range(ancount):
            offset = _skip_dns_name(response, offset)
            if offset + 10 > len(response):
                break
            rtype, _rclass, _ttl, rdlen = struct.unpack(">HHIH", response[offset:offset + 10])
            offset += 10
            if rtype == 1 and rdlen == 4 and offset + 4 <= len(response):
                ip = socket.inet_ntoa(response[offset:offset + 4])
                return ip
            offset += rdlen

    except (IndexError, struct.error) as exc:
        logger.warning("DNS response parse error for %s: %s", hostname, exc)
        return None

    return None
