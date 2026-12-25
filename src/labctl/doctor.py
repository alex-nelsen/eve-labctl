"""`labctl doctor`: is this machine ready to drive the site's EVE host? Read-only.

FAIL = labctl can't work. WARN = one node kind or feature won't work.
Secrets are only checked for presence; nothing here prints one.
"""
import os
import shutil
import subprocess
from dataclasses import dataclass

import httpx

from labctl import config, linux, mgmt
from labctl.errors import SiteError
from labctl.eve import EveClient, EveError
from labctl.nodes import KINDS


@dataclass
class Result:
    status: str      # OK, WARN or FAIL
    name: str
    detail: str


def run(offline: bool = False) -> list[Result]:
    out = local_checks()
    try:
        settings = config.load_eve_settings()
        out.append(Result("OK", "EVE login", f"set for {settings.url} (password not shown)"))
    except (SiteError, OSError) as err:
        out.append(Result("FAIL", "EVE login", str(err)))
        return out
    if not offline and config.ALLOWED_FOLDER:
        out += eve_checks(settings) + host_checks(settings.url)
    return out


def local_checks() -> list[Result]:
    out = []
    if config.SITE_PATH and config.ALLOWED_FOLDER:
        out.append(Result("OK", "site file", f"{config.SITE_PATH}, labs in {config.ALLOWED_FOLDER!r}"))
    elif config.SITE_PATH:
        out.append(Result("FAIL", "site file", f"{config.SITE_PATH} has no eve.folder"))
    else:
        out.append(Result("FAIL", "site file", "none: copy sites/example.yaml to ~/.config/labctl/site.yaml, "
                                               "or set LABCTL_SITE"))

    # The state directory is created on first use, so check the nearest folder that exists.
    parent = next(p for p in [config.STATE_DIR, *config.STATE_DIR.parents] if p.exists())
    out.append(Result("OK" if os.access(parent, os.W_OK) else "FAIL", "state directory",
                      f"{config.STATE_DIR}{'' if config.STATE_DIR.exists() else ' (new: nothing recorded, so labctl owns no nodes yet)'}"))

    try:
        config.fgt_password()
        out.append(Result("OK", "FortiGate password", "set (not shown)"))
    except (SiteError, OSError) as err:
        out.append(Result("WARN", "FortiGate password", f"{err}; fortigate nodes can't be configured"))

    missing = [str(p) for p in (linux.LAB_PASSWORD, linux.LAB_PUBKEY, linux.HOST_KEY) if not p.exists()]
    missing += [f"the {t} command" for t in ("ssh", "openssl") if not shutil.which(t)]
    out.append(Result("WARN", "Ubuntu files", f"missing {', '.join(missing)}; ubuntu nodes can't be built")
               if missing else Result("OK", "Ubuntu files", "lab password, SSH keys and tools present"))

    out.append(mgmt_check())
    return out


def mgmt_check() -> Result:
    m = config.MGMT
    if not m:
        return Result("WARN", "management", "no mgmt: section; `mgmt:` in a scenario is refused")
    problems = []
    if m.uplink not in config.ALLOWED_PNETS or m.vlan not in config.UPLINK_VLANS:
        problems.append(f"{m.uplink} VLAN {m.vlan} isn't allowed by guardrails.uplink_pnets/uplink_vlans")
    if any(ip not in m.subnet for ip in m.pool) or m.gateway not in m.subnet:
        problems.append(f"the pool or gateway is outside {m.subnet}")
    if m.probe and not shutil.which("ping"):
        problems.append("the ping command is missing (or set mgmt.probe: false)")
    if problems:
        return Result("FAIL", "management", "; ".join(problems))
    return Result("OK", "management", f"VLAN {m.vlan}, {m.subnet}, {len(m.pool)} pool addresses, ledger {mgmt.LEDGER.name}")


def eve_checks(settings) -> list[Result]:
    out = []
    try:
        with EveClient(settings, timeout=15) as eve:
            out.append(Result("OK", "EVE API", "reached and logged in"))
            try:
                out.append(Result("OK", "EVE folder", f"{len(eve.labs())} labs in {config.ALLOWED_FOLDER!r}"))
            except EveError as err:
                out.append(Result("FAIL", "EVE folder", f"can't list {config.ALLOWED_FOLDER!r}: {err}"))
            for kind, spec in KINDS.items():
                out.append(image_check(eve, kind, spec["template"], spec["image"]))
    except (httpx.HTTPError, EveError) as err:
        out.append(Result("FAIL", "EVE API", f"{settings.url}: {err or type(err).__name__}"))
    return out


def image_check(eve: EveClient, kind: str, template: str, image: str) -> Result:
    name = f"image {kind}"
    try:
        installed = eve.template_images(template)
    except EveError as err:
        return Result("WARN", name, f"template {template!r}: {err}")
    if image in installed:
        return Result("OK", name, image)
    return Result("WARN", name, f"{image} isn't on the host; set images.{kind} to one of: {', '.join(installed) or 'none'}")


def host_checks(url: str) -> list[Result]:
    """The SSH account that writes Ubuntu seed ISOs (docs/new-host.md)."""
    if not linux.HOST_KEY.exists() or not shutil.which("ssh"):
        return []                              # already reported under "Ubuntu files"
    try:
        linux._host_ssh(linux.eve_host(url), f"command -v genisoimage >/dev/null && test -w '{linux.IMAGE_DIR}'", timeout=20)
    except (RuntimeError, subprocess.TimeoutExpired) as err:
        return [Result("WARN", "EVE host SSH", f"{linux.HOST_USER}@ can't log in, can't write {linux.IMAGE_DIR}, or "
                                               f"genisoimage is missing; ubuntu nodes can't be built ({err})")]
    return [Result("OK", "EVE host SSH", f"{linux.HOST_USER}@ works, {linux.IMAGE_DIR} is writable")]
