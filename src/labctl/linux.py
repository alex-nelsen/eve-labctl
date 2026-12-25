"""Ubuntu lab nodes: a cloud image plus a per-node first-boot ISO (cloud-init NoCloud).

The image (on the EVE host, in a folder the low-privilege host account owns;
images.ubuntu in the site file names it):
    /opt/unetlab/addons/qemu/<image>/virtioa.qcow2
        Ubuntu 24.04 server cloud image from cloud-images.ubuntu.com. Its kernel
        already sends the console to ttyS0, so EVE's telnet console reaches a
        login prompt. Setup: docs/new-host.md.

Each node gets seeds/<lab>-<node>.iso in that folder, attached with `-cdrom` in the
node's QEMU options (EVE runs nodes chrooted with only addons/qemu mounted). cloud-init reads it at first boot:
hostname, the `lab` user (sudo, password and SSH key) and each interface's address.
Interfaces are matched by MAC and renamed eth0, eth1, ... so they match labctl's names.

Secrets stay on this machine: ~/.config/labctl/ubuntu.pw (the `lab` password; only its
SHA-512 hash goes into the ISO) and ~/.config/labctl/lab_ed25519 (SSH key).
The ISO is built on the EVE host over SSH as the site's host_ssh user (genisoimage is there).
"""
import hashlib
import io
import ipaddress
import re
import subprocess
import tarfile
import urllib.parse
from pathlib import Path
from typing import Optional

import yaml
from pydantic import BaseModel, Field, field_validator

from labctl.config import CONF_DIR, HOST_KEY, HOST_USER, IMAGES
from labctl.state import lab_slug

UBUNTU_IMAGE = IMAGES["ubuntu"]
IMAGE_DIR = f"/opt/unetlab/addons/qemu/{UBUNTU_IMAGE}"
SEED_DIR = f"{IMAGE_DIR}/seeds"
LAB_PASSWORD = CONF_DIR / "ubuntu.pw"
LAB_PUBKEY = CONF_DIR / "lab_ed25519.pub"
LAB_USER = "lab"


class Iface(BaseModel):
    address: Optional[ipaddress.IPv4Interface] = None   # 192.0.2.10/24
    dhcp: bool = False


class UbuntuSpec(BaseModel):
    name: str = Field(pattern=r"^[A-Za-z][\w-]{0,30}$")
    interfaces: dict[str, Iface] = {}
    gateway: Optional[ipaddress.IPv4Address] = None
    dns: list[ipaddress.IPv4Address] = []
    ethernet: int = Field(default=2, ge=1, le=8)

    @field_validator("interfaces")
    @classmethod
    def _names(cls, v):
        for name, cfg in v.items():
            if not re.fullmatch(r"eth[0-7]", name):
                raise ValueError(f"Ubuntu interfaces are eth0..eth7: {name!r}")
            if cfg.address and cfg.dhcp:
                raise ValueError(f"{name}: a static address or DHCP, not both")
        return v

    def gateway_iface(self) -> Optional[str]:
        if not self.gateway:
            return None
        for name, cfg in self.interfaces.items():
            if cfg.address and self.gateway in cfg.address.network:
                return name
        raise ValueError(f"gateway {self.gateway} isn't in any interface's subnet")


def first_mac(lab_path: str, name: str) -> str:
    """A stable MAC for eth0 from the lab and node name (EVE gives eth1, eth2 ... the next ones)."""
    h = hashlib.sha256(f"{lab_path}|{name}".encode()).digest()
    return f"50:00:{h[0]:02x}:{h[1]:02x}:{h[2]:02x}:00"


def nth_mac(mac: str, n: int) -> str:
    """first_mac + n, as EVE numbers a node's interfaces (checked live)."""
    value = int(mac.replace(":", ""), 16) + n
    raw = f"{value:012x}"
    return ":".join(raw[i:i + 2] for i in range(0, 12, 2))


def seed_files(spec: UbuntuSpec, lab_path: str, mac: str, password_hash: str, pubkey: str) -> dict[str, str]:
    """The three NoCloud files: meta-data, user-data, network-config."""
    gw_if = spec.gateway_iface()
    ethernets = {}
    for i in range(spec.ethernet):
        name = f"eth{i}"
        cfg = spec.interfaces.get(name, Iface())
        eth = {"match": {"macaddress": nth_mac(mac, i)}, "set-name": name}
        if cfg.dhcp:
            eth["dhcp4"] = True
        elif cfg.address:
            eth["dhcp4"] = False
            eth["addresses"] = [str(cfg.address)]
        else:
            eth["dhcp4"] = False
            eth["optional"] = True
        if name == gw_if:
            eth["routes"] = [{"to": "default", "via": str(spec.gateway)}]
        if spec.dns and (cfg.address or cfg.dhcp):
            eth["nameservers"] = {"addresses": [str(d) for d in spec.dns]}
        ethernets[name] = eth
    user_data = {
        "hostname": spec.name,
        "manage_etc_hosts": True,
        "users": [{"name": LAB_USER, "gecos": "labctl lab user", "groups": ["sudo"], "shell": "/bin/bash",
                   "sudo": "ALL=(ALL) NOPASSWD:ALL", "lock_passwd": False, "passwd": password_hash,
                   "ssh_authorized_keys": [pubkey]}],
        "ssh_pwauth": True,
        "disable_root": True,
        "package_update": False,
        "package_upgrade": False,
        "timezone": "UTC",
    }
    return {
        "meta-data": yaml.safe_dump({"instance-id": f"labctl-{lab_slug(lab_path)}-{spec.name.lower()}",
                                     "local-hostname": spec.name}),
        "user-data": "#cloud-config\n" + yaml.safe_dump(user_data, sort_keys=False),
        "network-config": yaml.safe_dump({"version": 2, "ethernets": ethernets}, sort_keys=False),
    }


def password_hash() -> str:
    """SHA-512 crypt hash of the lab password, made by openssl from stdin (the password is never an argument)."""
    out = subprocess.run(["openssl", "passwd", "-6", "-stdin"], input=LAB_PASSWORD.read_text().strip(),
                         capture_output=True, text=True, check=True)
    return out.stdout.strip()


def seed_path(lab_path: str, name: str) -> str:
    if not re.fullmatch(r"[A-Za-z][\w-]{0,30}", name):
        raise ValueError(f"bad node name {name!r}")
    return f"{SEED_DIR}/{lab_slug(lab_path)}-{name.lower()}.iso"


def _host_ssh(host: str, command: str, stdin: bytes = b"", timeout: int = 120) -> str:
    """Run a command on the EVE host as the low-privilege host account (key only)."""
    p = subprocess.run(["ssh", "-i", str(HOST_KEY), "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                        f"{HOST_USER}@{host}", command], input=stdin, capture_output=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(f"EVE host command failed ({p.returncode}): {p.stderr.decode(errors='replace')[-300:]}")
    return p.stdout.decode(errors="replace")


def eve_host(settings_url: str) -> str:
    return urllib.parse.urlparse(settings_url).hostname


def put_seed(host: str, lab_path: str, name: str, files: dict[str, str]) -> str:
    """Build the node's seed ISO on the EVE host (volume label cidata). Returns its path."""
    iso = seed_path(lab_path, name)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for fname, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(fname)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    _host_ssh(host, f"set -e; d=$(mktemp -d); tar -x -C \"$d\"; "
                    f"genisoimage -quiet -output '{iso}' -volid cidata -joliet -rock "
                    f"\"$d/user-data\" \"$d/meta-data\" \"$d/network-config\"; rm -r \"$d\"; "
                    f"chmod 600 '{iso}'; ls -l '{iso}'",
              stdin=buf.getvalue())
    return iso


def delete_seed(host: str, lab_path: str, name: str) -> None:
    _host_ssh(host, f"rm -f '{seed_path(lab_path, name)}'")
