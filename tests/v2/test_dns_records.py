"""Contract for optional exact-name records in the OIG app."""

import json
from pathlib import Path

import pytest

from dns_records import main, render_records

ROOT = Path(__file__).resolve().parents[2]
ADDON = ROOT / "addon" / "oig-proxy"
TARGET = "bridge.oigpower.cz"
ENTRY = {"hostname": "unit.home.arpa", "ipv4": "192.168.10.8", "enabled": True}


def test_default_and_upgrade(tmp_path, capsys):
    """No records on a new install or an upgrade without the option."""
    manifest = json.loads((ADDON / "config.json").read_text(encoding="utf-8"))
    assert manifest["options"]["dns_local_records"] == []
    assert manifest["schema"]["dns_local_records"] == [
        {"hostname": "str", "ipv4": "str", "enabled": "bool"}
    ]
    assert "dns_records.py" in (ROOT / "deploy_to_haos.sh").read_text(encoding="utf-8")
    path = tmp_path / "options.json"
    path.write_text("{}", encoding="utf-8")
    assert main(path, TARGET) == 0
    assert capsys.readouterr().out == ""


def test_separate_switches_and_case(tmp_path, capsys):
    """Only explicit enables publish exact, case-insensitive host records."""
    path = tmp_path / "options.json"
    options = {"dns_local_records": [
        ENTRY, dict(ENTRY, enabled=False), dict(ENTRY, hostname="Meter.Test.", ipv4="10.1.1.1")
    ]}
    path.write_text(json.dumps(options), encoding="utf-8")
    assert main(path, TARGET) == 0
    assert capsys.readouterr().out.splitlines() == [
        "host-record=unit.home.arpa,192.168.10.8,60", "host-record=meter.test,10.1.1.1,60"
    ]
    assert render_records([dict(ENTRY, enabled=False)], TARGET) == ""


@pytest.mark.parametrize("name", [
    "", "example", "one..test", ".test", "*.test", "x-.test", "-abc.test", "abc.test..",
    "abc.test\n", "abc.test\nconf-file=x", "x.test,10.0.0.1", "x.test#foo", "a" * 64 + ".test",
    ".".join(["a" * 63] * 4), "one.000", "192.0.2.1", "á.test", "127.in-addr.arpa",
    "oigservis.cz", "Bridge.OIGPower.cz.", "sub.bridge.oigpower.cz", "a.b.oigservis.cz",
    "gateway.test", "a.gateway.test", "localhost.localdomain", "unit.local",
])
def test_invalid_or_reserved_name(name):
    """Reject ambiguous, malformed, reserved and Box-related names."""
    with pytest.raises(ValueError):
        render_records([dict(ENTRY, hostname=name)], "Gateway.Test.")


@pytest.mark.parametrize("address", [
    "127.0.0.1", "169.254.1.1", "0.0.0.0", "224.1.1.1", "8.8.8.8", "192.168.1.3\n",
    "9.255.255.255", "11.0.0.0", "192.167.255.255", "192.169.0.0",
    "172.32.0.0", "172.15.255.255", "10.1.2.3,1", "192.168.01.4", "::1", None, 123,
])
def test_invalid_address(address):
    """Targets must be RFC 1918 IPv4 addresses."""
    with pytest.raises(ValueError):
        render_records([dict(ENTRY, ipv4=address)], TARGET)


@pytest.mark.parametrize("rows", [
    True, None, "host", [None], [{}], [{"enabled": True}], [dict(ENTRY, enabled=1)],
    [dict(ENTRY, enabled="true")], [dict(ENTRY, hostname=None)], [ENTRY, dict(ENTRY, hostname="UNIT.HOME.ARPA.")],
])
def test_invalid_list(rows):
    """The renderer rejects a bad list as a whole."""
    with pytest.raises(ValueError):
        render_records(rows, TARGET)


@pytest.mark.parametrize("text", ["{", "[]", '{"dns_local_records":null}', None])
def test_read_failure(tmp_path, capsys, text):
    """The helper reports failure without printing options or a partial config."""
    path = tmp_path / "options.json"
    if text is not None:
        path.write_text(text, encoding="utf-8")
    assert main(path, TARGET) != 0
    assert capsys.readouterr().out == ""


def test_no_partial_output(tmp_path, capsys):
    """An invalid last record cannot activate an earlier one."""
    path = tmp_path / "options.json"
    path.write_text(json.dumps({"dns_local_records": [ENTRY, dict(ENTRY, ipv4="bad")]}), encoding="utf-8")
    assert main(path, TARGET) != 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("address", [
    "10.0.0.1", "10.255.255.254", "172.16.0.1", "172.31.255.254", "192.168.0.1", "192.168.255.254",
])
def test_private_lan_limits(address):
    """Allow addresses spanning the three RFC 1918 ranges."""
    assert render_records([dict(ENTRY, ipv4=address)], TARGET) == f"host-record=unit.home.arpa,{address},60\n"
