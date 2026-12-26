"""Render optional exact local host records independently of the Box target."""

import json
import re
import sys
from ipaddress import IPv4Address
from pathlib import Path

_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_RESERVED = (
    "oigpower.cz", "oigservis.cz", "in-addr.arpa", "ip6.arpa", "local", "localhost", "localdomain",
)


def _hostname(value: object, target_server: str) -> str:
    """Canonicalize one ASCII name, excluding service and reverse zones."""
    if not isinstance(value, str) or not value.isascii():
        raise ValueError("Expected an ASCII hostname")
    name = value.lower().removesuffix(".")
    labels = name.split(".")
    if len(name) > 253 or len(labels) < 2 or labels[-1].isdigit():
        raise ValueError("Expected a complete DNS name")
    if not all(_LABEL.fullmatch(label) for label in labels):
        raise ValueError("Invalid DNS label")
    reserved = (*_RESERVED, target_server.lower().rstrip("."))
    if any(name == zone or name.endswith("." + zone) for zone in reserved):
        raise ValueError("Reserved DNS name")
    return name


def _address(value: object) -> IPv4Address:
    """Accept only addresses in the three private LAN ranges."""
    if not isinstance(value, str):
        raise ValueError("Expected an IPv4 string")
    address = IPv4Address(value)
    # RFC 1918 only. IPv4Address.is_private also permits loopback and link-local.
    first, second = address.packed[:2]
    if first == 10 or (first == 172 and 16 <= second <= 31) or (first == 192 and second == 168):
        return address
    raise ValueError("Not a private LAN address")


def render_records(records: object, target_server: str) -> str:
    """Validate all enabled records before returning any dnsmasq configuration."""
    if not isinstance(records, list):
        raise ValueError("Expected a list")
    hosts = {}
    for record in records:
        if not isinstance(record, dict) or not isinstance(record.get("enabled"), bool):
            raise ValueError("Expected a record with an explicit switch")
        if not record["enabled"]:
            continue
        name = _hostname(record.get("hostname"), target_server)
        if name in hosts:
            raise ValueError("Duplicate DNS name")
        hosts[name] = _address(record.get("ipv4"))
    return "".join(f"host-record={name},{ip},60\n" for name, ip in hosts.items())


def main(path: Path, target_server: str) -> int:
    """Read Supervisor options without logging their potentially sensitive contents."""
    try:
        options = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(options, dict):
            return 1
        config = render_records(options.get("dns_local_records", []), target_server)
        sys.stdout.write(config)
    except (ValueError, OSError):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(Path("/data/options.json"), sys.argv[1]))
