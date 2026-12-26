"""Run the app's DNS startup function with a stub daemon and disposable files."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

APP = Path(__file__).resolve().parents[2] / "addon" / "oig-proxy"
RECORD = {"hostname": "unit.test", "ipv4": "10.1.1.20", "enabled": True}


def _prepare_script(work: Path) -> Path:
    """Replace fixed image paths with test paths before executing the startup function."""
    source = (APP / "run").read_text(encoding="utf-8")
    start = source.index("start_dns() {")
    end = source.index("\nstart_dns &", start)
    body = source[start:end].replace("/usr/sbin/dnsmasq", "./stub")
    assert "/usr/sbin" not in body
    body = body.replace("/run/oig-local-dns", "extra").replace("/etc/dnsmasq.d", "base")
    body = body.replace("python3 /app/dns_records.py", '"$PYTHON" dns_records.py')
    helper = (APP / "dns_records.py").read_text(encoding="utf-8")
    (work / "dns_records.py").write_text(helper.replace("/data/options.json", "options.json"), encoding="utf-8")
    stub = work / "stub"
    stub.write_text(
        '#!/bin/sh\necho "$*" >> calls\n'
        'if [ "$2" != "--conf-dir=base" ]; then exit 90; fi\n'
        'if [ "$#" = 3 ] && [ "$1" = "$FAIL_ON" ]; then exit 1; fi\n'
        'exit 0\n', encoding="utf-8",
    )
    stub.chmod(0o700)
    script = work / "launch"
    script.write_text("set -eu\nTARGET_SERVER_RAW=bridge.oigpower.cz\n" + body + "\nstart_dns\n", encoding="utf-8")
    return script


@pytest.mark.parametrize(("records", "failure", "expected"), [
    ([], "", ["base"]),
    ([dict(RECORD, enabled=False)], "", ["base"]),
    ([RECORD, dict(RECORD, ipv4="bad")], "", ["base"]),
    ([RECORD], "--test", ["check", "base"]),
    ([RECORD], "-k", ["check", "extra", "base"]),
    ([RECORD], "", ["check", "extra"]),
])
def test_dns_startup(tmp_path, records, failure, expected):
    """No stale extras on disable, invalid data, failed preflight or daemon error."""
    script = _prepare_script(tmp_path)
    (tmp_path / "extra").mkdir()
    (tmp_path / "extra/hosts.conf").write_text("stale", encoding="utf-8")
    (tmp_path / "options.json").write_text(json.dumps({"dns_local_records": records}), encoding="utf-8")
    subprocess.run(
        ["/bin/bash", str(script)], cwd=tmp_path, check=True, timeout=10,
        env={**os.environ, "PYTHON": sys.executable, "FAIL_ON": failure},
    )
    calls = (tmp_path / "calls").read_text(encoding="utf-8").splitlines()
    args = {
        "base": "-k --conf-dir=base",
        "check": "--test --conf-dir=base --conf-dir=extra",
        "extra": "-k --conf-dir=base --conf-dir=extra",
    }
    assert calls == [args[k] for k in expected]
    assert "stale" not in (tmp_path / "extra/hosts.conf").read_text(encoding="utf-8")
