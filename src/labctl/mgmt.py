"""Management addresses for the FortiGates labctl builds with `mgmt:`.

The subnet, gateway, VLAN, pool, reserved addresses and excluded ranges (a DHCP
scope, for example) come from the site file's `mgmt:` section (config.MGMT).
A site without one can't use `mgmt:`.

Any free address in the pool may be used, but it is checked first. A probe alone
can't prove an address is free (a running appliance may not answer ARP from the
machine labctl runs on), so an address is taken only if all of these hold:

1. it isn't in KNOWN: the site's reserved addresses and its gateway;
2. it isn't in an excluded range (e.g. the DHCP server's scope);
3. it isn't in labctl's ledger (state/mgmt-<vlan>.yaml: address -> lab and node);
4. if the site enables the probe: the gateway says nobody is there. A ping and
   TCP 22/443 get no answer of any kind, and at least one TCP attempt comes back
   "host unreachable", which the gateway sends when nothing answers its ARP
   request. A host that drops everything only ever times out, so timeouts alone
   don't count as free. macOS reports that error too late and under another name,
   so there the gateway's answer is read from ping's output instead. Turn the
   probe off (probe: false) on a machine that can't route to the management subnet.

What this can't see: a statically addressed host that is switched off now and
comes back later. Nothing here sends traffic to a lab node.
"""
import errno
import ipaddress
import socket
import subprocess
import sys
from pathlib import Path

import yaml

from labctl.config import MGMT, STATE_DIR

if MGMT:
    SUBNET, GATEWAY, VLAN, PREFIX = MGMT.subnet, MGMT.gateway, MGMT.vlan, MGMT.subnet.prefixlen
    KNOWN = MGMT.reserved                     # kept out even when they don't answer
    EXCLUDED = MGMT.excluded                  # [(addresses, why)]
    POOL = MGMT.pool                          # tried in this order
    LEDGER = STATE_DIR / f"mgmt-{VLAN}.yaml"
else:
    SUBNET = GATEWAY = VLAN = PREFIX = None
    KNOWN, EXCLUDED, POOL = set(), [], []
    LEDGER = STATE_DIR / "mgmt.yaml"


def _need_mgmt() -> None:
    if not MGMT:
        raise ValueError("this site has no mgmt: section, so `mgmt:` can't be used (see sites/example.yaml)")

def ledger(path: Path = LEDGER) -> dict[str, dict]:
    return (yaml.safe_load(path.read_text()) or {}) if path.exists() else {}


def _save(data: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(dict(sorted(data.items(), key=lambda kv: ipaddress.IPv4Address(kv[0]))),
                                   sort_keys=False))


def _ping(ip: str) -> tuple[bool, bool]:
    """(answered, unreachable). unreachable: the gateway said nobody is there (only read on macOS)."""
    if sys.platform != "darwin":
        return subprocess.run(["ping", "-c", "1", "-W", "1", ip], capture_output=True).returncode == 0, False
    # -W is in milliseconds here. -o stops at the first reply. The gateway needs about 3 s to give up
    # on its ARP request, so one ping would end before its answer arrives.
    p = subprocess.run(["ping", "-o", "-c", "5", "-W", "1000", ip], capture_output=True, text=True)
    return p.returncode == 0, "Destination Host Unreachable" in p.stdout


def probe(ip: ipaddress.IPv4Address, timeout: float = 3.0) -> tuple[bool, str]:
    """(in_use, why). A ping and TCP 22/443 from this machine; see the module docstring."""
    ip = str(ip)
    answered, unreachable = _ping(ip)
    if answered:
        return True, "answers ping"
    for port in (22, 443):
        s = socket.socket()
        s.settimeout(timeout)
        try:
            s.connect((ip, port))
            return True, f"TCP {port} open"
        except ConnectionRefusedError:
            return True, f"TCP {port} refused (a host is there)"
        except socket.timeout:
            continue
        except OSError as err:
            if err.errno == errno.EHOSTUNREACH:
                unreachable = True
                continue
            if err.errno == errno.ENETUNREACH and unreachable:
                continue                     # macOS's name for it, and ping already saw the gateway's answer
            return True, f"TCP {port}: {errno.errorcode.get(err.errno, err)} (treated as in use)"
        finally:
            s.close()
    if unreachable:
        return False, "the gateway found nothing there (host unreachable)"
    return True, "no reply, but no 'host unreachable' either: something may be there, silently"


def why_not(ip, path: Path = LEDGER) -> str:
    """Empty if the address may be used, else the reason it may not."""
    _need_mgmt()
    ip = ipaddress.IPv4Address(str(ip))
    if ip not in SUBNET or ip in (SUBNET.network_address, SUBNET.broadcast_address):
        return f"{ip} isn't a host address in {SUBNET}"
    if ip in KNOWN:
        return f"{ip} belongs to an existing lab device (reserved in the site file)"
    for addresses, why in EXCLUDED:
        if ip in addresses:
            return f"{ip} is {why}"
    owner = ledger(path).get(str(ip))
    if owner:
        return f"{ip} is already labctl's, for {owner['node']} in {owner['lab']}"
    if not MGMT.probe:
        return ""
    in_use, why = probe(ip)
    return f"{ip} is in use: {why}" if in_use else ""


def allocate(lab_path: str, node: str, want: str = "auto", path: Path = LEDGER) -> ipaddress.IPv4Address:
    """Reserve an address for a node: a given one (checked) or the first free one in POOL.
    An address the ledger already holds for this node is handed back (apply can run again)."""
    _need_mgmt()
    held = [ip for ip, v in ledger(path).items() if v == {"lab": lab_path, "node": node}]
    if held and want in ("auto", held[0]):
        return ipaddress.IPv4Address(held[0])
    if want != "auto":
        reason = why_not(want, path)
        if reason:
            raise ValueError(reason)
        ip = ipaddress.IPv4Address(want)
    else:
        ip = next((c for c in POOL if not why_not(c, path)), None)
        if ip is None:
            raise ValueError("no free management address left in the pool")
    data = ledger(path)
    data[str(ip)] = {"lab": lab_path, "node": node}
    _save(data, path)
    return ip


def release(lab_path: str, node: str, path: Path = LEDGER) -> list[str]:
    data = ledger(path)
    gone = [ip for ip, v in data.items() if v["lab"] == lab_path and v["node"] == node]
    for ip in gone:
        data.pop(ip)
    if gone:
        _save(data, path)
    return gone
