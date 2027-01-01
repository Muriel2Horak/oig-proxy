"""Cloud DNS regressions for the online path and historical table uploads."""
# pylint: disable=protected-access
from __future__ import annotations

import asyncio
import errno
import socket
import time
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from proxy.dns_resolve import is_listener_address
from proxy.server import ProxyServer
from tests.v2.test_cloud_backlog_integration import ACK, DEVICE, MEASUREMENT_TIME, measurement

HOST = "cloud.example.test"
PRIMARY = "192.168.1.1"
SELF = "192.168.1.10"
CLOUD = "192.0.2.51"
FIRST = "1.1.1.1"
SECOND = "8.8.8.8"


@pytest.fixture(name="upstream")
def upstream_factory(make_config, monkeypatch):
    """Serve DNS answers without contacting any real resolver."""
    def factory(*answers, **changes):
        config = {
            "cloud_host": HOST, "dns_upstream": PRIMARY, "proxy_host": SELF, "proxy_port": 5710,
        }
        config.update(changes)
        lookup = Mock(side_effect=answers)
        monkeypatch.setattr("proxy.server.resolve_a_record", lookup)
        return ProxyServer(make_config(**config), device_id_provider=lambda: DEVICE), lookup
    return factory


def resolvers(lookup):
    """Return DNS query destinations in observation order."""
    return [call.args[1] for call in lookup.call_args_list]


@pytest.mark.asyncio
async def test_live_replaces_self_before_dial(upstream, dummy_writer_factory, monkeypatch):
    """Reproduce the repeated self-dial without contacting a real cloud."""
    proxy, lookup = upstream(SELF, SELF, CLOUD)
    connect = AsyncMock(side_effect=ConnectionRefusedError())
    monkeypatch.setattr("proxy.server.asyncio.open_connection", connect)
    await proxy._handle_box_connection(asyncio.StreamReader(), dummy_writer_factory())
    connect.assert_awaited_once_with(CLOUD, 5710)
    assert resolvers(lookup) == [PRIMARY, FIRST, SECOND]
    assert proxy.config.dns_upstream == PRIMARY


@pytest.mark.asyncio
async def test_all_self_then_recover(upstream, dummy_writer_factory, monkeypatch):
    """Failure must not re-enter the listener or stick until a restart."""
    proxy, lookup = upstream(SELF, SELF, SELF, CLOUD)
    connect = AsyncMock(side_effect=ConnectionRefusedError())
    monkeypatch.setattr("proxy.server.asyncio.open_connection", connect)
    for _ in range(2):
        await proxy._handle_box_connection(asyncio.StreamReader(), dummy_writer_factory())
    assert resolvers(lookup) == [PRIMARY, FIRST, SECOND]
    connect.assert_not_awaited()
    proxy._cloud_dns_retry_at = 0
    await proxy._handle_box_connection(asyncio.StreamReader(), dummy_writer_factory())
    connect.assert_awaited_once_with(CLOUD, 5710)


@pytest.mark.asyncio
async def test_history_preserves_attempts_during_dns_loop(upstream, tmp_path, monkeypatch):
    """No DNS loop or accidental deletion by the two-attempt history policy."""
    proxy, lookup = upstream(
        SELF, None, SELF, SELF, CLOUD, cloud_backlog_path=str(tmp_path / "history.db"),
    )
    upload = AsyncMock(return_value=ACK)
    monkeypatch.setattr("proxy.server.upload_history", upload)
    backlog = proxy._cloud_backlog
    await backlog.open()
    try:
        table = measurement(9)
        await backlog.put(DEVICE, table)
        for _ in range(2):
            await proxy._replay_oldest_history(backlog, DEVICE)
        assert (await backlog.oldest(DEVICE)).attempts == 0
        upload.assert_not_awaited()
        proxy._cloud_dns_retry_at = 0
        await proxy._replay_oldest_history(backlog, DEVICE)
        assert await backlog.oldest(DEVICE) is None
        upload.assert_awaited_once_with(CLOUD, 5710, table, proxy.config.cloud_connect_timeout)
        assert resolvers(lookup) == [PRIMARY, FIRST, SECOND, PRIMARY, FIRST]
    finally:
        await backlog.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("primary", "expected"), [
    (FIRST, [FIRST, SECOND]),
    (SECOND, [SECOND, FIRST]),
    (PRIMARY, [PRIMARY, FIRST]),
])
async def test_live_and_replay_share_one_lookup_and_skip_duplicate_dns(upstream, primary, expected):
    """Concurrent clients trigger one lookup chain even with a public primary."""
    proxy, lookup = upstream(SELF, CLOUD, dns_upstream=primary)
    assert await asyncio.gather(*(proxy._cloud_destination() for _ in range(5))) == [CLOUD] * 5
    assert resolvers(lookup) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(("address", "port"), [("10.2.3.4", 5710), (SELF, 5711)])
async def test_private_relay_or_separate_local_port_is_permitted(upstream, address, port):
    """Neither an unrelated LAN destination nor a different port is a loop."""
    proxy, lookup = upstream(address, cloud_port=port)
    assert await proxy._cloud_destination() == address
    assert resolvers(lookup) == [PRIMARY]


@pytest.mark.asyncio
@pytest.mark.parametrize("env_name", ["HA_IP", "DNS_OVERRIDE_IP"])
async def test_wildcard_listener_checks_ha_addresses(upstream, monkeypatch, env_name):
    """A known ingress address can differ from the default interface."""
    monkeypatch.setenv(env_name, SELF)
    proxy, lookup = upstream(SELF, CLOUD, proxy_host="0.0.0.0")
    assert await proxy._cloud_destination() == CLOUD
    assert resolvers(lookup) == [PRIMARY, FIRST]


@pytest.mark.asyncio
@pytest.mark.parametrize("literal", ["127.1", "127.0.0.2", "0.0.0.0"])
async def test_self_literal_never_leaves_host(upstream, literal):
    """Numeric targets have no alternate DNS answer."""
    proxy, lookup = upstream(proxy_host="0.0.0.0", cloud_host=literal)
    assert await proxy._cloud_destination() is None
    lookup.assert_not_called()


@pytest.mark.asyncio
async def test_system_resolver_also_checked_before_use(upstream, monkeypatch):
    """An upstream timeout previously routed hostnames back through the HA override."""
    proxy, lookup = upstream(None, CLOUD)
    system = Mock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", (SELF, 0))])
    monkeypatch.setattr(socket, "getaddrinfo", system)
    assert await proxy._cloud_destination() == CLOUD
    assert resolvers(lookup) == [PRIMARY, FIRST]
    system.assert_called_once()


@pytest.mark.asyncio
async def test_unresolved_host_is_never_passed_to_tcp(upstream, monkeypatch):
    """Do not leak an unresolved local name to public resolvers or dial it unchecked."""
    proxy, lookup = upstream(None)
    monkeypatch.setattr(socket, "getaddrinfo", Mock(side_effect=socket.gaierror()))
    assert await proxy._cloud_destination() is None
    assert resolvers(lookup) == [PRIMARY]


@pytest.mark.asyncio
async def test_cached_ip_becomes_local(upstream, monkeypatch):
    """A change of the active local interface cannot create a loop on a cache hit."""
    proxy, lookup = upstream(CLOUD, CLOUD, "192.0.2.62", proxy_host="0.0.0.0")
    assert await proxy._cloud_destination() == CLOUD
    monkeypatch.setenv("HA_IP", CLOUD)
    assert await proxy._cloud_destination() == "192.0.2.62"
    assert resolvers(lookup) == [PRIMARY, PRIMARY, FIRST]


@pytest.mark.asyncio
async def test_loop_gives_hybrid_box_local_service(upstream, monkeypatch, dummy_writer_factory):
    """A failed resolution follows the normal hybrid fallback path."""
    proxy, _ = upstream(SELF, SELF, SELF, proxy_mode="hybrid")
    reader = asyncio.StreamReader()
    reader.feed_eof()
    connect = AsyncMock()
    offline = AsyncMock()
    monkeypatch.setattr("proxy.server.asyncio.open_connection", connect)
    monkeypatch.setattr(proxy, "_pipe_box_offline", offline)
    await proxy._handle_box_connection(reader, dummy_writer_factory())
    assert proxy.mode_manager.is_offline()
    connect.assert_not_awaited()
    offline.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.enable_socket
async def test_same_port_on_actual_bound_listener_is_fenced(upstream):
    """Cover an ephemeral port assigned by the kernel without sending any traffic."""
    proxy, lookup = upstream(
        "127.0.0.1", CLOUD, proxy_host="127.0.0.1", proxy_port=0, proxy_mode="offline",
    )
    await proxy.start()
    try:
        lookup.assert_not_called()
        proxy.config.cloud_port = proxy._server.sockets[0].getsockname()[1]
        assert await proxy.apply_configured_mode("online")
        assert await proxy._cloud_destination() == CLOUD
        assert resolvers(lookup) == [PRIMARY, FIRST]
    finally:
        await proxy.stop()


def test_wildcard_listener_checks_interface_ownership(monkeypatch):
    """Only an unassigned address can be treated as remote on a wildcard listener."""
    for name in ("HA_IP", "DNS_OVERRIDE_IP"):
        monkeypatch.delenv(name, raising=False)
    probe = MagicMock()
    monkeypatch.setattr(socket, "socket", probe)
    bind = probe.return_value.__enter__.return_value.bind
    assert is_listener_address(SELF, "0.0.0.0")
    bind.assert_called_once_with((SELF, 0))
    bind.side_effect = OSError(errno.EADDRNOTAVAIL, "unassigned")
    assert not is_listener_address(SELF, "0.0.0.0")
    bind.side_effect = OSError(errno.EACCES, "unavailable")
    with pytest.raises(OSError):
        is_listener_address(SELF, "0.0.0.0")


@pytest.mark.asyncio
async def test_system_resolver_can_supply_a_safe_ip(upstream, monkeypatch):
    """Preserve system resolution when explicit DNS has no answer."""
    proxy, lookup = upstream(None)
    answers = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (CLOUD, 0))]
    monkeypatch.setattr(socket, "getaddrinfo", Mock(return_value=answers))
    assert await proxy._cloud_destination() == CLOUD
    assert resolvers(lookup) == [PRIMARY]


@pytest.mark.asyncio
async def test_offline_during_dns_cancels_dial(upstream, dummy_writer_factory, monkeypatch):
    """A slow resolution must respect a switch to local operation."""
    proxy, _ = upstream(CLOUD)
    connect, offline = AsyncMock(), AsyncMock()
    monkeypatch.setattr("proxy.server.asyncio.open_connection", connect)
    monkeypatch.setattr(proxy, "_pipe_box_offline", offline)

    async def switch_mode(func, *args):
        assert await proxy.apply_configured_mode("offline")
        return func(*args)

    monkeypatch.setattr("proxy.server.asyncio.to_thread", switch_mode)
    await proxy._handle_box_connection(asyncio.StreamReader(), dummy_writer_factory())
    connect.assert_not_awaited()
    offline.assert_awaited_once()


@pytest.mark.asyncio
async def test_history_expiring_during_dns_is_pruned(upstream, tmp_path, monkeypatch):
    """Check archive age after waiting for a usable destination."""
    proxy, lookup = upstream(cloud_backlog_path=str(tmp_path / "history.db"))
    upload = AsyncMock(return_value=ACK)
    monkeypatch.setattr("proxy.server.upload_history", upload)
    clock = Mock(wraps=time)
    monkeypatch.setattr("proxy.server.time", clock)
    expiry = MEASUREMENT_TIME.timestamp() + 3 * 3600
    clock.time.return_value = expiry - 1

    def slow_dns(*_):
        clock.time.return_value = expiry + 2
        return CLOUD

    lookup.side_effect = slow_dns
    backlog = proxy._cloud_backlog
    await backlog.open()
    try:
        await backlog.put(DEVICE, measurement(3))
        await proxy._replay_oldest_history(backlog, DEVICE)
        assert await backlog.oldest(DEVICE) is None
        upload.assert_not_awaited()
    finally:
        await backlog.close()


@pytest.mark.asyncio
async def test_dns_timeout_does_not_allow_unchecked_dial(upstream, monkeypatch):
    """Bound even a hanging system lookup and release the lock for recovery."""
    proxy, lookup = upstream(CLOUD)
    monkeypatch.setattr("proxy.server.CLOUD_DNS_TIMEOUT_S", 0)
    assert await proxy._cloud_destination() is None
    assert proxy._cloud_dns_retry_at > time.monotonic()
    lookup.assert_not_called()
    monkeypatch.setattr("proxy.server.CLOUD_DNS_TIMEOUT_S", 1)
    proxy._cloud_dns_retry_at = 0
    assert await proxy._cloud_destination() == CLOUD
