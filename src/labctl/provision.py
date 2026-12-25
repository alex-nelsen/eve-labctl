"""Configure a running node over its console: one function per kind.

Used by `labctl node add` and `labctl scenario apply`. Each function only uses the
node's own telnet console (no EVE API calls), so scenario apply runs them in
parallel threads. Each returns lines for the report; the first says what happened.
"""
import re

from labctl.config import MGMT, fgt_password
from labctl.console import (ConfigError, RawConsole, fortios_login, fortios_run, ios_push_config, ios_show,
                            ios_wait_ready, linux_login, linux_run)


def iol(host: str, port: int, name: str, config: str) -> list[str]:
    """Paste the config, save it, and check the saved config has the hostname."""
    ios_wait_ready(host, port)
    ios_push_config(host, port, config)
    saved = ios_show(host, port, ["show startup-config | include ^hostname"])
    if name not in "".join(saved.values()):
        raise ConfigError(f"{name}: config pushed but its hostname isn't in startup-config")
    return ["configured over the console and saved (write memory)"]


def ubuntu(host: str, port: int, name: str) -> list[str]:
    """Wait for cloud-init to finish (it configures the node from its ISO), then report the addresses."""
    from labctl import linux
    with RawConsole(host, port) as con:
        linux_login(con, linux.LAB_USER, linux.LAB_PASSWORD.read_text().strip())
        status = linux_run(con, "cloud-init status --wait", timeout=300)
        addrs = linux_run(con, "ip -br -4 addr show | grep -v '^lo'")
        con.send("exit")
    if "status: done" not in status:
        raise ConfigError(f"{name}: cloud-init didn't finish cleanly: {status[-200:]}")
    return [f"booted and configured itself (cloud-init done); console login as {linux.LAB_USER} works"] + \
        [" ".join(line.split()) for line in addrs.splitlines()]


def fortigate(host: str, port: int, name: str, lines: list[str], mgmt_ip: str | None = None,
              mgmt_gw: str | None = None) -> list[str]:
    """First admin login (sets the password from config.fgt_password), the CLI lines, then checks:
    the hostname took, and (with a management address) whether the management port reaches its gateway."""
    with RawConsole(host, port) as con:
        fortios_login(con, fgt_password())
        if lines:
            fortios_run(con, lines)
        status = fortios_run(con, ["get system status"])
        if not re.search(rf"Hostname: {re.escape(name)}\s", status):
            raise ConfigError(f"{name}: config sent but get system status shows another hostname")
        notes = ["configured over the console (admin password from the site's setting)"]
        if mgmt_ip and mgmt_gw:
            out = fortios_run(con, [f"execute ping-options source {mgmt_ip}",
                                    "execute ping-options repeat-count 3",
                                    f"execute ping {mgmt_gw}",
                                    "execute ping-options reset"], timeout=30, check=False)
            got = re.search(r"(\d+) packets received", out)
            notes.append(f"{MGMT.iface if MGMT else 'mgmt'} {mgmt_ip} -> {mgmt_gw}: {got.group(1) if got else 0}/3 ping replies")
        con.send("exit")
    return notes
