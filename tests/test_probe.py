"""The free-address check, with ping and TCP faked. No network."""
import errno
import socket
import subprocess

import pytest

from labctl import mgmt

GATEWAY_SAYS_NO = "92 bytes from 192.0.2.1: Destination Host Unreachable\n"
FILTERED = "92 bytes from 192.0.2.77: Communication prohibited by filter\n"


def check(monkeypatch, platform, *, rc=2, ping_out="", tcp=None):
    """Run probe() with a faked ping result and TCP outcome (None = connected). Returns (in_use, ping args)."""
    seen = []

    def run(args, **kw):
        seen.append(args)
        return subprocess.CompletedProcess(args, rc, stdout=ping_out if kw.get("text") else ping_out.encode())

    class Sock:
        def settimeout(self, t): pass
        def close(self): pass
        def connect(self, addr):
            if tcp is not None:
                raise tcp

    monkeypatch.setattr(mgmt.sys, "platform", platform)
    monkeypatch.setattr(mgmt.subprocess, "run", run)
    monkeypatch.setattr(mgmt.socket, "socket", Sock)
    return mgmt.probe("192.0.2.77")[0], seen[0]


TIMEOUT = socket.timeout("timed out")
HOST_UNREACH = OSError(errno.EHOSTUNREACH, "no route to host")
NET_UNREACH = OSError(errno.ENETUNREACH, "network is unreachable")
REFUSED = ConnectionRefusedError(errno.ECONNREFUSED, "refused")


@pytest.mark.parametrize("platform, kw, in_use", [
    ("linux", {"rc": 0}, True),
    ("linux", {"tcp": HOST_UNREACH}, False),
    ("linux", {"tcp": TIMEOUT}, True),                                    # silence isn't proof
    ("linux", {"tcp": NET_UNREACH}, True),                                # this machine has no route
    ("linux", {"ping_out": GATEWAY_SAYS_NO, "tcp": TIMEOUT}, True),       # Linux goes by TCP, as before
    ("darwin", {"rc": 0}, True),
    ("darwin", {"ping_out": GATEWAY_SAYS_NO, "tcp": TIMEOUT}, False),     # what a free address looks like
    ("darwin", {"ping_out": GATEWAY_SAYS_NO, "tcp": NET_UNREACH}, False),
    ("darwin", {"tcp": TIMEOUT}, True),
    ("darwin", {"tcp": NET_UNREACH}, True),                               # no route, e.g. the VPN is down
    ("darwin", {"ping_out": FILTERED, "tcp": TIMEOUT}, True),             # a firewall answered, so a host is there
    ("darwin", {"ping_out": GATEWAY_SAYS_NO, "tcp": REFUSED}, True),      # any TCP answer beats ping
    ("darwin", {"ping_out": GATEWAY_SAYS_NO}, True),
])
def test_probe(monkeypatch, platform, kw, in_use):
    assert check(monkeypatch, platform, **kw)[0] is in_use


def test_ping_waits_in_each_systems_own_unit(monkeypatch):
    assert check(monkeypatch, "linux")[1] == ["ping", "-c", "1", "-W", "1", "192.0.2.77"]
    args = check(monkeypatch, "darwin")[1]
    assert args[args.index("-W") + 1] == "1000"
