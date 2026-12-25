"""Where labctl finds its settings and credentials.

Everything that differs between EVE-NG hosts lives in one site file (YAML), so
the same code works against any host:

    LABCTL_SITE=/path/to/site.yaml      (or ~/.config/labctl/site.yaml)

The site file holds no secrets. The EVE login comes from the environment:

    LABCTL_EVE_URL, LABCTL_EVE_USER, and LABCTL_EVE_PASSWORD or LABCTL_EVE_PASSWORD_FILE

Anything not set there falls back to the site file's `eve:` section, then to the
older ~/.config/labctl/secrets.env, which only points at the files holding the
login. Passwords are kept in memory and never printed.

With no site file every lab is refused: the lab folder is what keeps labctl out
of other people's labs, so it is never guessed. A site file alone, with no login,
is enough for `scenario plan --offline`. `labctl doctor` reports what is missing.
Example: sites/example.yaml.
"""
import ipaddress
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import yaml

from labctl.errors import SiteError

CONF_DIR = Path.home() / ".config" / "labctl"
SECRETS_ENV = CONF_DIR / "secrets.env"          # legacy: KEY=path pointers to the EVE login files


def site_file() -> Optional[Path]:
    """The site file in use: $LABCTL_SITE, else ~/.config/labctl/site.yaml, else None."""
    env = os.environ.get("LABCTL_SITE")
    if env:
        return Path(env).expanduser()
    default = CONF_DIR / "site.yaml"
    return default if default.exists() else None


def _load_site() -> tuple[Optional[Path], dict]:
    path = site_file()
    if path is None:
        return None, {}
    if not path.exists():
        raise SiteError(f"LABCTL_SITE points at {path}, which doesn't exist")
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as err:
        raise SiteError(f"{path} isn't valid YAML: {err}") from None
    if not isinstance(data, dict):
        raise SiteError(f"{path} must be a YAML mapping")
    return path.resolve(), data


SITE_PATH, SITE = _load_site()
_eve = SITE.get("eve") or {}
_guard = SITE.get("guardrails") or {}


def _rel(value: str) -> Path:
    """A path from the site file: ~ expanded, relative paths taken from the site file's folder."""
    p = Path(value).expanduser()
    return p if p.is_absolute() or SITE_PATH is None else (SITE_PATH.parent / p).resolve()


# The only EVE-NG folder labctl may work in. Every lab path is checked against it
# before any call is made, so labctl never reaches another user's labs. Empty = no
# site file, and every EVE call is refused (eve.check_lab_path).
ALLOWED_FOLDER: str = (_eve.get("folder") or "").rstrip("/")
TEST_LAB = f"{ALLOWED_FOLDER}/{_eve.get('test_lab', 'labctl-test')}.unl" if ALLOWED_FOLDER else ""

# Smart bridges (VLAN-aware EVE networks). A physical uplink (pnet_out) puts lab
# traffic on real switches, so it is fenced in: only the pnets listed, only as a
# smart bridge, only with these port VLANs, and the native VLAN may not be one of
# them. FORBIDDEN_VLANS are refused on every network. Empty lists = no uplinks.
ALLOWED_PNETS: set[str] = set(_guard.get("uplink_pnets") or [])
UPLINK_VLANS: set[int] = {int(v) for v in _guard.get("uplink_vlans") or []}
FORBIDDEN_VLANS: set[int] = {int(v) for v in _guard.get("forbidden_vlans") or []}

# Where labctl records the nodes it created (one YAML file per lab). Keep it with
# the site file (in git) if more than one machine or agent drives the same host.
STATE_DIR: Path = _rel(SITE["state_dir"]) if SITE.get("state_dir") else CONF_DIR / "state"

# Node images, by labctl kind. Must exist on the EVE host (`labctl doctor` checks).
IMAGES: dict[str, str] = {
    "iol-router": "i86bi_LinuxL3-AdvEnterpriseK9-M2_157_3_May_2018.bin",
    "iol-switch": "i86bi_LinuxL2-AdvEnterpriseK9-M_152_May_2018.bin",
    "ubuntu": "linux-ubuntu-24.04-cloud",
    "fortigate": "fortinet-FGT-7.6.7",
    **(SITE.get("images") or {}),
}

# FortiGate admin password, set at first login. Env first, then the site's file. Never printed.
_fgt = SITE.get("fortigate") or {}
FGT_PASSWORD_FILE: Optional[Path] = _rel(_fgt["admin_password_file"]) if _fgt.get("admin_password_file") else None


def fgt_password() -> str:
    if os.environ.get("LABCTL_FGT_PASSWORD"):
        return os.environ["LABCTL_FGT_PASSWORD"]
    if FGT_PASSWORD_FILE and FGT_PASSWORD_FILE.exists():
        return FGT_PASSWORD_FILE.read_text().strip()
    raise SiteError("no FortiGate admin password: set LABCTL_FGT_PASSWORD or fortigate.admin_password_file")


# Ubuntu nodes get a per-node cloud-init ISO built on the EVE host over SSH, as a
# low-privilege account that owns only the Ubuntu image folder (host/eve-labctl-user.sh).
_host = SITE.get("host_ssh") or {}
HOST_USER: str = _host.get("user", "labctl")
HOST_KEY: Path = _rel(_host["key"]) if _host.get("key") else CONF_DIR / "eve_host_ed25519"

# Default AS for the customer side of an isp-pe router (a documentation ASN).
DEFAULT_PEER_ASN: int = int(SITE.get("default_peer_asn", 64511))


@dataclass(frozen=True)
class MgmtSettings:
    """Out-of-band management addresses for FortiGates built with `mgmt:` (see mgmt.py)."""
    network: str                       # smart bridge every mgmt FortiGate's port joins
    uplink: str                        # its physical uplink (a pnet in ALLOWED_PNETS)
    vlan: int
    subnet: ipaddress.IPv4Network
    gateway: ipaddress.IPv4Address
    vrf: int
    iface: str
    pool: list                         # addresses tried, in order
    reserved: set                      # never offered or accepted
    excluded: list                     # [(set of addresses, why)], e.g. a DHCP scope
    probe: bool                        # ping/TCP-probe an address before taking it


def ip_range(text: str) -> list[ipaddress.IPv4Address]:
    """'10.0.0.5' or '10.0.0.5-10.0.0.9' -> the addresses, in order."""
    lo, _, hi = str(text).partition("-")
    a = ipaddress.IPv4Address(lo.strip())
    b = ipaddress.IPv4Address(hi.strip()) if hi else a
    if b < a:
        raise SiteError(f"range {text!r} runs backwards")
    return [ipaddress.IPv4Address(n) for n in range(int(a), int(b) + 1)]


def _ranges(value) -> set:
    return {ip for r in (value if isinstance(value, list) else [value]) for ip in ip_range(r)}


def _mgmt(raw: Optional[dict]) -> Optional[MgmtSettings]:
    if not raw:
        return None
    try:
        gateway = ipaddress.IPv4Address(raw["gateway"])
        return MgmtSettings(
            network=raw.get("network", f"MGMT-{raw['vlan']}"), uplink=raw["uplink"], vlan=int(raw["vlan"]),
            subnet=ipaddress.IPv4Network(raw["subnet"]), gateway=gateway,
            vrf=int(raw.get("vrf", 0)), iface=raw.get("iface", "port7"),
            pool=[ip for r in raw["pool"] for ip in ip_range(r)],
            reserved=_ranges(raw.get("reserved") or []) | {gateway},
            excluded=[(_ranges(e["ranges"]), e.get("why", "excluded by the site file"))
                      for e in raw.get("excluded") or []],
            probe=bool(raw.get("probe", True)))
    except KeyError as e:
        raise SiteError(f"{SITE_PATH}: mgmt needs {e.args[0]!r}") from None
    except ValueError as e:
        raise SiteError(f"{SITE_PATH}: mgmt: {e}") from None


MGMT: Optional[MgmtSettings] = _mgmt(SITE.get("mgmt"))


def resolve_lab(name: str) -> str:
    """'l15' or 'l15.unl' -> '<folder>/l15.unl'. A full path is kept as is."""
    if name.startswith("/"):
        return name
    if not ALLOWED_FOLDER:
        raise SiteError("no site file: set LABCTL_SITE (see sites/example.yaml), or give a full lab path")
    return f"{ALLOWED_FOLDER}/{name if name.endswith('.unl') else name + '.unl'}"


def _read_env_file(path: Path) -> dict[str, str]:
    """Read KEY=value lines, skipping blanks and # comments."""
    values = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip()
    return values


@dataclass(frozen=True)
class EveSettings:
    url: str
    user: str
    default_lab: str
    password: str = field(repr=False)  # repr=False keeps it out of error messages and logs


def _legacy_login(secrets_env: Path) -> dict:
    """The login that ~/.config/labctl/secrets.env points at, as {url, user, password_file, lab}."""
    if not secrets_env.exists():
        return {}
    pointers = _read_env_file(secrets_env)
    conf = pointers.get("EVE_CONF_FILE")
    values = _read_env_file(Path(conf)) if conf and Path(conf).exists() else {}
    return {"url": values.get("EVE_URL"), "user": values.get("EVE_USER"), "lab": values.get("EVE_LAB"),
            "password_file": pointers.get("EVE_PASS_FILE")}


def load_eve_settings(secrets_env: Path = SECRETS_ENV) -> EveSettings:
    """The EVE login: environment first, then the site file, then the legacy secrets.env pointers.

    A source that names a different EVE URL than the one in use is ignored completely,
    so one host's saved password is never sent to another host.
    """
    env = os.environ
    sources = [
        {"url": env.get("LABCTL_EVE_URL"), "user": env.get("LABCTL_EVE_USER"),
         "password": env.get("LABCTL_EVE_PASSWORD"), "password_file": env.get("LABCTL_EVE_PASSWORD_FILE"),
         "lab": env.get("LABCTL_LAB")},
        {"url": _eve.get("url"), "user": _eve.get("user"), "password_file": _eve.get("password_file")},
        _legacy_login(secrets_env),
    ]
    url = next((s["url"].rstrip("/") for s in sources if s.get("url")), None)
    sources = [s for s in sources if not s.get("url") or s["url"].rstrip("/") == url]

    def first(key):
        return next((s[key] for s in sources if s.get(key)), None)

    password = None
    for s in sources:
        if s.get("password"):
            password = s["password"]
        elif s.get("password_file") and _rel(s["password_file"]).exists():
            password = _rel(s["password_file"]).read_text().strip()
        if password:
            break
    user = first("user")
    missing = [n for n, v in [("LABCTL_EVE_URL", url), ("LABCTL_EVE_USER", user),
                              ("LABCTL_EVE_PASSWORD or LABCTL_EVE_PASSWORD_FILE", password)] if not v]
    if missing:
        raise SiteError(f"EVE login incomplete, missing: {', '.join(missing)}")
    lab = first("lab") or TEST_LAB
    return EveSettings(url=url, user=user, default_lab=resolve_lab(lab) if lab else "", password=password)
