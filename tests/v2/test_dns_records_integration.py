"""Resolve generated records in a disposable dnsmasq with a loopback-only upstream."""
from __future__ import annotations

from collections.abc import Iterator
from select import select
import shutil
import socket
import struct
import subprocess
import time

import pytest

from dns_records import render_records
from proxy.dns_resolve import _skip_dns_name

pytestmark = pytest.mark.enable_socket
LOOPBACK = "127.0.0.1"
BRIDGE = "bridge.oigpower.cz"
PROXY_IP = "10.1.1.10"
LOCAL_IP = "10.1.1.20"
UPSTREAM_IP = "10.1.1.30"


def _free_port() -> int:
    """Check both DNS transports before releasing an unprivileged ephemeral port."""
    with socket.socket() as tcp, socket.socket(type=socket.SOCK_DGRAM) as udp:
        tcp.bind((LOOPBACK, 0))
        port = tcp.getsockname()[1]
        assert port > 1023
        udp.bind((LOOPBACK, port))
        return port


def _wait_for_start(process: subprocess.Popen, port: int) -> None:
    """Wait for the local TCP listener rather than racing the first DNS query."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if process.poll() is not None:
            assert process.stderr is not None
            pytest.fail(f"dnsmasq exited on startup: {process.stderr.read()}")
        with socket.socket() as probe:
            probe.settimeout(0.1)
            if probe.connect_ex((LOOPBACK, port)) == 0:
                return
        time.sleep(0.02)
    pytest.fail("dnsmasq did not start on loopback")


@pytest.fixture(scope="module", name="resolver")
def _resolver(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[int, socket.socket]]:
    """Load the same two config directories as production, isolated from host defaults."""
    binary = shutil.which("dnsmasq")
    if not binary:
        pytest.skip("local dnsmasq is unavailable")
    records = render_records([
        {"hostname": "unit.test", "ipv4": LOCAL_IP, "enabled": True},
        {"hostname": "disabled.test", "ipv4": LOCAL_IP, "enabled": False},
    ], BRIDGE)
    with socket.socket(type=socket.SOCK_DGRAM) as upstream:
        upstream.bind((LOOPBACK, 0))
        upstream.settimeout(2)
        port = _free_port()
        config = (
            f"server={LOOPBACK}#{upstream.getsockname()[1]}\n"
            f"address=/{BRIDGE}/{PROXY_IP}\n"
            f"address=/oigservis.cz/{PROXY_IP}\n"
        )
        base = tmp_path_factory.mktemp("base")
        extra = tmp_path_factory.mktemp("extra")
        (base / "oig.conf").write_text(config, encoding="utf-8")
        (extra / "hosts.conf").write_text(records, encoding="utf-8")
        args = [binary, "--no-daemon", "--conf-file=", "--no-resolv", "--no-hosts",
                f"--conf-dir={base}", f"--conf-dir={extra}",
                "--bind-interfaces", f"--listen-address={LOOPBACK}", f"--port={port}",
                "--log-facility=-"]
        with subprocess.Popen(args, stderr=subprocess.PIPE, text=True) as process:
            try:
                _wait_for_start(process, port)
                yield port, upstream
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()


def _answer_upstream(upstream: socket.socket, question: bytes) -> None:
    """Echo the original question, including dnsmasq's randomized case, without EDNS."""
    packet, peer = upstream.recvfrom(4096)
    assert peer[0] == LOOPBACK
    forwarded = packet[12:_skip_dns_name(packet, 12) + 4]
    assert forwarded.lower() == question.lower()
    header = packet[:2] + struct.pack("!5H", 0x8180, 1, 1, 0, 0)
    answer = struct.pack("!HHHIH4s", 0xC00C, 1, 1, 180, 4, socket.inet_aton(UPSTREAM_IP))
    upstream.sendto(header + forwarded + answer, peer)


def _lookup(resolver, hostname: str) -> tuple[str, int, bool]:
    """Return A data, TTL and whether the mock received this exact query."""
    port, upstream = resolver
    labels = b"".join(bytes([len(label)]) + label.encode("ascii") for label in hostname.split("."))
    question = labels + b"\x00" + struct.pack("!HH", 1, 1)
    query = struct.pack("!6H", 123, 0x0100, 1, 0, 0, 0) + question
    with socket.socket(type=socket.SOCK_DGRAM) as client:
        client.settimeout(2)
        client.connect((LOOPBACK, port))
        client.send(query)
        ready, _, _ = select([client, upstream], [], [], 2)
        assert ready, f"No loopback reply for {hostname}"
        if upstream in ready:
            _answer_upstream(upstream, question)
        reply = client.recv(4096)
    address, ttl = _parse_answer(reply)
    return address, ttl, upstream in ready


def _parse_answer(reply: bytes) -> tuple[str, int]:
    """Require one successful A answer to the original question."""
    ident, flags, questions, answers = struct.unpack_from("!4H", reply)
    assert (ident, flags & 0x800F, questions, answers) == (123, 0x8000, 1, 1)
    offset = _skip_dns_name(reply, _skip_dns_name(reply, 12) + 4)
    kind, family, ttl, length, address = struct.unpack_from("!HHIH4s", reply, offset)
    assert (kind, family, length) == (1, 1, 4)
    return socket.inet_ntoa(address), ttl


def test_exact_host_has_short_ttl(resolver):
    """The enabled A record answers locally for 60 seconds."""
    assert _lookup(resolver, "unit.test") == (LOCAL_IP, 60, False)


@pytest.mark.parametrize("hostname", ["disabled.test", "child.unit.test", "unrelated.test"])
def test_other_names_reach_mock_upstream(resolver, hostname):
    """Neither disabled names nor children of an exact record may be intercepted."""
    assert _lookup(resolver, hostname) == (UPSTREAM_IP, 180, True)


@pytest.mark.parametrize("hostname", [BRIDGE, "oigservis.cz"])
def test_stock_oig_names_still_point_to_proxy(resolver, hostname):
    """Keep both stock OIG mappings and their default TTL unchanged."""
    assert _lookup(resolver, hostname) == (PROXY_IP, 0, False)
