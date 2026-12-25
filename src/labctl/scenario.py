"""Scenario files: a whole lab in one YAML file, built or torn down with one command.

    labctl scenario plan FILE            check the file (and the lab, read-only); change nothing
    labctl scenario apply FILE           build it; run it again and it adds only what's missing
    labctl scenario destroy FILE --yes   remove what it built (the whole lab, if labctl created it)

This is how a plain-language request ("two FortiGates, two IOL routers, a switch
and two Linux boxes ...") becomes a lab: the agent writes a file in
labctl/scenarios/, runs plan, then apply. The format (scenarios/demo.yaml is a
full example):

    lab: demo                          # a lab in the site's EVE folder; created if it doesn't exist
    description: what the lab is for
    networks:                          # shared segments (a point-to-point link needs none)
      LAN2: {smart: true}              # smart bridge: each port in its own VLAN
    nodes:
      FGT01:
        kind: fortigate                # fortigate | iol-router | iol-switch | ubuntu
        interfaces: {port1: 198.18.64.10/29, port2: 10.1.10.1/24}   # or dhcp
        gw: 198.18.64.9                # default route (in the interface's subnet)
        mgmt: auto                     # the site's management port, VLAN and VRF, with a free
                                       #   address (mgmt.py), a default route, ping/https/ssh
        config: |                      # more CLI: FortiOS lines here, IOS on an IOL node
          config system dns
          ...
      ISP1:
        role: isp-pe                   # an IOL router from the isp-pe template (roles.py)
        isp: {asn: 64499, handoff: 198.18.64.8/29}
      U1:
        kind: ubuntu                   # configured at first boot by cloud-init (linux.py)
        interfaces: {eth0: 10.1.10.10/24}
        gw: 10.1.10.1
        dns: [203.0.113.53]
    links:
      - FGT01:port1 ISP1:e0/1          # point to point
      - FGT01:port2 SW1:e0/0
      - U1:eth0 @LAN2:20               # onto a network; :20 = VLAN on a smart bridge

A link's first end must be a node in the file. The second end may also be a node
or network that already exists in the lab and isn't labctl's: labctl joins the
network it is on and never changes it.

What labctl configures is plumbing: hostnames, addresses, default routes, the
management port, and whatever `config:` says.
"""
import ipaddress
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable, Literal, Optional, Union

import yaml
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator

from labctl import mgmt, provision
from labctl.config import MGMT, UPLINK_VLANS, fgt_password, load_eve_settings, resolve_lab
from labctl.console import ConfigError
from labctl.eve import EveClient, GuardrailError, check_lab_path, check_vlans
from labctl.nodes import KINDS, Lab, create_lab, delete_lab, interface_id, split_vlan
from labctl.roles import IspPe, iol_base, long_if
from labctl.state import load_state, update

NAME = r"[A-Za-z][\w-]{0,30}"
NET_NAME = r"[A-Za-z][\w.-]{0,40}"
# From the site file's mgmt: section. Without one, `mgmt:` on a node is refused.
MGMT_NET = MGMT.network if MGMT else None        # the smart bridge every `mgmt:` FortiGate joins
MGMT_IFACE = MGMT.iface if MGMT else None
MGMT_UPLINK = MGMT.uplink if MGMT else None

Address = Union[Literal["dhcp"], ipaddress.IPv4Interface]


class NetworkSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    smart: bool = False
    pnet: str = ""
    native_vlan: int = 1

    @model_validator(mode="after")
    def _check(self):
        if self.pnet and not self.smart:
            raise ValueError("a physical uplink (pnet) needs smart: true, so every port has a tagged VLAN")
        check_vlans(self.pnet, self.native_vlan, [])
        return self


class NodeSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Optional[str] = None
    role: Optional[Literal["isp-pe"]] = None
    interfaces: dict[str, Address] = {}
    gw: Optional[ipaddress.IPv4Address] = None
    dns: list[ipaddress.IPv4Address] = []
    mgmt: Optional[str] = None
    mgmt_vrf: int = Field(default=MGMT.vrf if MGMT else 0, ge=0, le=511)
    isp: dict = {}
    config: Union[str, list[str]] = ""
    start: bool = True

    @model_validator(mode="after")
    def _check(self):
        if self.role == "isp-pe":
            self.kind = self.kind or "iol-router"
            if self.kind != "iol-router":
                raise ValueError("an isp-pe is an iol-router")
            if not self.isp.get("asn"):
                raise ValueError("isp-pe needs isp: {asn: ...} (and usually handoff:)")
            if self.interfaces or self.gw:
                raise ValueError("an isp-pe gets its addresses from isp: (handoff, upstream_net)")
            reserved = {"name", "customer_name", "upstream_name"} & set(self.isp)
            if reserved:
                raise ValueError(f"isp: {sorted(reserved)} come from the node and its links; leave them out")
        elif self.isp:
            raise ValueError("isp: only goes with role: isp-pe")
        if self.kind not in KINDS:
            raise ValueError(f"kind must be one of {sorted(KINDS)}, not {self.kind!r}")
        self.interfaces = {i.lower(): a for i, a in self.interfaces.items()}
        for iface in self.interfaces:
            interface_id(self.kind, iface)
        if self.kind == "iol-switch" and (self.interfaces or self.gw):
            raise ValueError("an iol-switch is layer 2: put VLANs and SVIs in config:")
        if self.dns and self.kind != "ubuntu":
            raise ValueError("dns: is for ubuntu nodes (put name servers in config:)")
        if self.kind == "ubuntu" and self.config:
            raise ValueError("an ubuntu node is configured by cloud-init: use interfaces, gw and dns")
        if self.mgmt is not None:
            if self.kind != "fortigate":
                raise ValueError("mgmt: is for FortiGates")
            if not MGMT:
                raise ValueError("this site file has no mgmt: section, so mgmt: can't be used")
            if self.mgmt != "auto" and ipaddress.IPv4Address(self.mgmt) not in mgmt.SUBNET:
                raise ValueError(f"mgmt: must be auto or an address in {mgmt.SUBNET}")
            if MGMT_IFACE in self.interfaces:
                raise ValueError(f"{MGMT_IFACE} is the management port when mgmt: is set")
        if self.gw is not None and not self.gw_iface():
            raise ValueError(f"gw {self.gw} isn't in any static interface's subnet")
        return self

    def gw_iface(self) -> Optional[str]:
        return next((i for i, a in self.interfaces.items() if a != "dhcp" and self.gw in a.network), None)

    def extra_lines(self) -> list[str]:
        text = "\n".join(self.config) if isinstance(self.config, list) else self.config
        return [line.rstrip() for line in text.splitlines() if line.strip()]


class Link(BaseModel):
    text: str
    node: str
    iface: str
    target: str            # PEER:IF, @NET or @NET:VLAN

    @property
    def vlan(self) -> Optional[int]:
        return split_vlan(self.target)[1]

    @property
    def network(self) -> Optional[str]:
        name = split_vlan(self.target)[0]
        return name[1:] if name.startswith("@") else None

    @property
    def peer(self) -> tuple[str, str]:
        p, _, i = self.target.partition(":")
        return p, i.lower()


class Scenario(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lab: str
    description: str = ""
    networks: dict[str, NetworkSpec] = {}
    nodes: dict[str, NodeSpec]
    links: list[str] = []
    _links: list[Link] = PrivateAttr(default_factory=list)
    _nets: dict[str, NetworkSpec] = PrivateAttr(default_factory=dict)

    @model_validator(mode="after")
    def _check(self):
        import re
        check_lab_path(self.lab_path)
        for n in self.nodes:
            if not re.fullmatch(NAME, n):
                raise ValueError(f"node name must be letters, digits, - or _ (max 31): {n!r}")
        for n in self.networks:
            if not re.fullmatch(NET_NAME, n):
                raise ValueError(f"network name must be letters, digits, '.', '-' or '_': {n!r}")
        self._nets = dict(self.networks)
        used: set[tuple[str, str]] = set()
        for text in self.links:
            link = self._parse(text)
            for end in [(link.node, link.iface)] + ([link.peer] if link.peer[0] in self.nodes else []):
                if end in used:
                    raise ValueError(f"link {text!r}: {end[0]} {end[1]} is already used by another link")
                used.add(end)
            self._links.append(link)
        for name, spec in self.nodes.items():                  # the management port, for mgmt: nodes
            if spec.mgmt is not None:
                if (name, MGMT_IFACE) in used:
                    raise ValueError(f"{name}: {MGMT_IFACE} is the management port (mgmt: is set); don't link it")
                if MGMT_NET not in self._nets:
                    self._nets[MGMT_NET] = NetworkSpec(smart=True, pnet=MGMT_UPLINK)
                self._links.append(Link(text=f"{name}:{MGMT_IFACE} @{MGMT_NET}:{mgmt.VLAN} (mgmt)",
                                        node=name, iface=MGMT_IFACE, target=f"@{MGMT_NET}:{mgmt.VLAN}"))
        if MGMT and MGMT_NET in self._nets and self._nets[MGMT_NET].pnet != MGMT_UPLINK:
            raise ValueError(f"{MGMT_NET} is the management network: smart: true, pnet: {MGMT_UPLINK}")
        for name in self.nodes:                                # every config renders before anything is built
            self.render(name)
        return self

    def _parse(self, text: str) -> Link:
        ends = [t for t in text.split() if t != "--"]
        if len(ends) != 2:
            raise ValueError(f"link {text!r}: write it as 'NODE:IF NODE:IF' or 'NODE:IF @NETWORK[:VLAN]'")
        a, b = ends
        if a.split(":")[0] not in self.nodes and b.split(":")[0] in self.nodes:
            a, b = b, a                                        # the node from this file goes first
        node, sep, iface = a.partition(":")
        if node not in self.nodes or not sep:
            raise ValueError(f"link {text!r}: one end must be NODE:IF for a node in this file")
        iface = iface.lower()
        interface_id(self.nodes[node].kind, iface)
        link = Link(text=text, node=node, iface=iface, target=b)
        if link.network is not None:
            spec = self._nets.get(link.network)
            if spec:                                           # (a network already in the lab is checked at apply)
                if link.vlan is not None and not spec.smart:
                    raise ValueError(f"link {text!r}: {link.network} isn't a smart bridge, so it has no VLANs")
                if spec.pnet and link.vlan is None:
                    raise GuardrailError(f"link {text!r}: {link.network} has a physical uplink; give the VLAN "
                                         f"(@{link.network}:VLAN)")
                check_vlans(spec.pnet, spec.native_vlan, [link.vlan] if link.vlan else [])
        else:
            if link.vlan is not None or ":" not in b:
                raise ValueError(f"link {text!r}: the other end must be NODE:IF or @NETWORK[:VLAN]")
            peer, peer_if = link.peer
            if peer == node:
                raise ValueError(f"link {text!r}: a node can't link to itself")
            if peer in self.nodes:
                interface_id(self.nodes[peer].kind, peer_if)
        return link

    # ---- what gets built ----
    @property
    def lab_path(self) -> str:
        return resolve_lab(self.lab)

    @property
    def all_networks(self) -> dict[str, NetworkSpec]:
        return self._nets

    @property
    def parsed_links(self) -> list[Link]:
        return self._links

    def _peer_on(self, node: str, iface: str) -> Optional[str]:
        for link in self._links:
            if (link.node, link.iface) == (node, iface):
                return link.network or link.peer[0]
            if link.peer == (node, iface):
                return link.node
        return None

    def isp(self, name: str) -> IspPe:
        spec = self.nodes[name]
        cust, up = spec.isp.get("customer_iface", "e0/1").lower(), spec.isp.get("upstream_iface", "e0/0").lower()
        return IspPe(name=name, customer_name=self._peer_on(name, cust) or "customer",
                     upstream_name=self._peer_on(name, up) or "INET-CORE01", **spec.isp)

    def render(self, name: str, mgmt_ip: Optional[str] = None):
        """IOS text (IOL), FortiOS lines (FortiGate) or a UbuntuSpec (Ubuntu) for one node."""
        spec = self.nodes[name]
        if spec.kind == "ubuntu":
            from labctl.linux import UbuntuSpec
            ifaces = {i: ({"dhcp": True} if a == "dhcp" else {"address": a}) for i, a in spec.interfaces.items()}
            eths = [int(i[3:]) for i in spec.interfaces] + [int(l.iface[3:]) for l in self._links if l.node == name]
            return UbuntuSpec(name=name, interfaces=ifaces, gateway=spec.gw, dns=spec.dns,
                              ethernet=max([2] + [e + 1 for e in eths]))
        if spec.kind == "fortigate":
            return fortigate_lines(name, spec, mgmt_ip)
        text = self.isp(name).render() if spec.role == "isp-pe" else iol_base(name, spec.kind)
        return text + ios_lines(spec)

    def positions(self, x0: int = 150) -> tuple[dict, dict]:
        """A tidy EVE canvas: ISPs on top, then FortiGates, routers, switches, hosts; networks to the right."""
        rows: dict[int, list[str]] = {}
        order = {"isp-pe": 0, "fortigate": 1, "iol-router": 2, "iol-switch": 3, "ubuntu": 4}
        for name, spec in self.nodes.items():
            rows.setdefault(order["isp-pe" if spec.role == "isp-pe" else spec.kind], []).append(name)
        nodes = {n: (x0 + 220 * i, 80 + 170 * r) for r, names in rows.items() for i, n in enumerate(names)}
        right = max([x for x, _ in nodes.values()] + [x0]) + 260
        nets = {n: (right, 80 + 130 * i) for i, n in enumerate(self._nets)}
        return nodes, nets


def ios_lines(spec: NodeSpec) -> str:
    out = []
    for iface, addr in spec.interfaces.items():
        out += [f"interface {long_if(iface)}",
                " ip address dhcp" if addr == "dhcp" else f" ip address {addr.ip} {addr.netmask}",
                " no shutdown", "!"]
    if spec.gw:
        out.append(f"ip route 0.0.0.0 0.0.0.0 {spec.gw}")
    out += spec.extra_lines()
    return ("\n".join(out) + "\n") if out else ""


def fortigate_lines(name: str, spec: NodeSpec, mgmt_ip: Optional[str]) -> list[str]:
    """Hostname, interface addresses (allowaccess ping), default route(s), management port, extra lines."""
    lines = ["config system global", f'set hostname "{name}"', "end"]
    ifs = []
    for iface, addr in spec.interfaces.items():
        ifs += [f'edit "{iface}"'] + (["set mode dhcp"] if addr == "dhcp" else
                                      ["set mode static", f"set ip {addr.ip} {addr.netmask}"])
        ifs += ["set allowaccess ping", "next"]
    if spec.mgmt is not None:
        ifs += [f'edit "{MGMT_IFACE}"', 'set alias "MGMT"']
        ifs += [f"set vrf {spec.mgmt_vrf}"] if spec.mgmt_vrf else []
        ifs += ["set mode static", f"set ip {mgmt_ip or '<auto>'} {mgmt.SUBNET.netmask}",
                "set allowaccess ping https ssh", "next"]
    if ifs:
        lines += ["config system interface", *ifs, "end"]
    routes = []
    if spec.gw:
        routes += ["edit 0", "set dst 0.0.0.0 0.0.0.0", f"set gateway {spec.gw}",
                   f'set device "{spec.gw_iface()}"', "next"]
    if spec.mgmt is not None and spec.mgmt_vrf:      # in its own VRF, so it can't fight the data default route
        routes += ["edit 0", "set dst 0.0.0.0 0.0.0.0", f"set gateway {mgmt.GATEWAY}",
                   f'set device "{MGMT_IFACE}"', "next"]
    if routes:
        lines += ["config router static", *routes, "end"]
    return lines + spec.extra_lines()


def load(path: Path) -> Scenario:
    data = yaml.safe_load(Path(path).read_text())
    if not isinstance(data, dict):
        raise ValueError(f"{path}: not a scenario (expected lab:, nodes:, links:)")
    return Scenario.model_validate(data)


# ---------------- plan ----------------
def describe(sc: Scenario, show_config: bool = False) -> list[str]:
    out = [f"lab: {sc.lab_path}"]
    for net, spec in sc.all_networks.items():
        what = "smart bridge" if spec.smart else "bridge"
        out.append(f"network {net}: {what}" + (f", uplink {spec.pnet} (VLANs {sorted(UPLINK_VLANS)})" if spec.pnet else ""))
    for name, spec in sc.nodes.items():
        bits = [spec.role or spec.kind]
        bits += [f"{i} {a}" for i, a in spec.interfaces.items()]
        bits += [f"gw {spec.gw}"] if spec.gw else []
        bits += [f"mgmt {MGMT_IFACE} {spec.mgmt} (VLAN {mgmt.VLAN}, vrf {spec.mgmt_vrf})"] if spec.mgmt else []
        bits += [f"+{len(spec.extra_lines())} config lines"] if spec.extra_lines() else []
        if spec.role == "isp-pe":
            bits += sc.isp(name).summary()[:1]
        out.append(f"node {name}: " + ", ".join(bits))
    out += [f"link {link.node}:{link.iface} -> {link.target}" for link in sc.parsed_links]
    if show_config:
        for name in sc.nodes:
            body = sc.render(name)
            if hasattr(body, "model_dump"):
                body = yaml.safe_dump(body.model_dump(mode="json"), sort_keys=False)
            elif isinstance(body, list):
                body = "\n".join(body)
            out += ["", f"--- {name} ---", body.rstrip()]
    return out


def preflight(sc: Scenario, lab: Lab, exists: bool) -> list[str]:
    """Read-only checks against the lab. Returns notes; raises on anything that would fail half way."""
    notes = []
    if not exists:
        outside = [l.text for l in sc.parsed_links
                   if (l.network and l.network not in sc.all_networks) or (not l.network and l.peer[0] not in sc.nodes)]
        if outside:
            raise ValueError(f"{sc.lab_path} doesn't exist yet, so these links have nothing to join: {outside}")
        return [f"{sc.lab_path} doesn't exist yet: apply creates it"]
    state = load_state(sc.lab_path)
    lab_nodes = {n.name for n in lab.eve.lab_nodes(sc.lab_path)}
    lab_nets = {v["name"] for v in lab.eve.lab_networks(sc.lab_path).values()}
    for name, spec in sc.nodes.items():
        mine = state["nodes"].get(name)
        if mine and mine["kind"] != spec.kind:
            raise ValueError(f"{name} is already a {mine['kind']} in this lab, not a {spec.kind}")
        if not mine and name in lab_nodes:
            raise GuardrailError(f"a node called {name} is already in the lab and isn't labctl's")
        if mine:
            notes.append(f"{name} is already there (labctl's); apply leaves it as it is")
    for net in sc.all_networks:
        if net not in state["networks"] and net in lab_nets:
            raise GuardrailError(f"network {net} is already in the lab and isn't labctl's: leave it out of "
                                 f"networks: and link to it as @{net}")
    for link in sc.parsed_links:
        if link.network and link.network not in sc.all_networks:
            if link.network not in lab_nets:
                raise ValueError(f"link {link.text!r}: no network {link.network} in the file or the lab")
            lab.resolve(link.target, me=link.node)
            notes.append(f"{link.node} {link.iface} joins {link.network}, which is in the lab already")
        elif not link.network and link.peer[0] not in sc.nodes:
            lab.resolve(link.target, me=link.node)
            notes.append(f"{link.node} {link.iface} joins the network {link.target} is on")
    return notes


# ---------------- apply ----------------
def _link_present(state: dict, link: Link) -> bool:
    """True if the link is already there; refuses if the port is linked somewhere else."""
    node = state["nodes"].get(link.node, {})
    net = node.get("links", {}).get(link.iface)
    if not net:
        return False
    if link.network:
        same = net == link.network and (link.vlan is None or node.get("vlans", {}).get(link.iface) == link.vlan)
    else:
        peer, peer_if = link.peer
        same = net == state["nodes"].get(peer, {}).get("links", {}).get(peer_if) or \
            net in (f"{link.node}:{link.iface}--{peer}:{peer_if}", f"{peer}:{peer_if}--{link.node}:{link.iface}")
    if not same:
        raise ValueError(f"{link.node} {link.iface} is already linked to {net}, not {link.target}; "
                         f"unlink it first (labctl node unlink)")
    return True


def _configure(sc: Scenario, name: str, host: str, port: int, mgmt_ip: Optional[str]) -> list[str]:
    spec = sc.nodes[name]
    if spec.kind == "ubuntu":
        return provision.ubuntu(host, port, name)
    if spec.kind == "fortigate":
        return provision.fortigate(host, port, name, sc.render(name, mgmt_ip), mgmt_ip,
                                   str(mgmt.GATEWAY) if mgmt_ip else None)
    return provision.iol(host, port, name, sc.render(name))


def apply(sc: Scenario, say: Callable[[str], None] = print, workers: int = 8) -> dict:
    """Build what's missing, start it, configure what isn't configured yet. Returns a report per node."""
    path = sc.lab_path
    if any(n.kind == "fortigate" and n.start for n in sc.nodes.values()):
        fgt_password()                   # fail before anything is built, not at the first login
    with EveClient(load_eve_settings()) as eve:
        lab = Lab(path, eve)
        exists = eve.lab_exists(path)
        for note in preflight(sc, lab, exists):
            say(note)
        if not exists:
            create_lab(eve, path, sc.description)
            say(f"created lab {path}")
        state = load_state(path)
        others = [n for n in eve.lab_nodes(path) if n.name not in state["nodes"]]
        node_pos, net_pos = sc.positions(max([n.left for n in others] + [-100]) + 250 if others else 150)

        mgmt_ips = {}
        for name, spec in sc.nodes.items():
            if spec.mgmt is not None:
                held = state["nodes"].get(name, {}).get("vars", {}).get("mgmt_ip")
                mgmt_ips[name] = held or str(mgmt.allocate(path, name, spec.mgmt))
                if not held:
                    say(f"{name}: management address {mgmt_ips[name]} (checked free; "
                        f"recorded in {mgmt.LEDGER.name})")

        for net, spec in sc.all_networks.items():
            if net not in load_state(path)["networks"]:
                lab.add_network(net, *net_pos[net], smart=spec.smart, native_vlan=spec.native_vlan,
                                pnet=spec.pnet, keep=True)
                say(f"network {net}: {'smart bridge' if spec.smart else 'bridge'}"
                    + (f", uplink {spec.pnet}" if spec.pnet else ""))

        for name, spec in sc.nodes.items():
            if name in load_state(path)["nodes"]:
                continue
            left, top = node_pos[name]
            if spec.kind == "ubuntu":
                lab.add_ubuntu(sc.render(name), left=left, top=top)
            else:
                vars_ = {"mgmt_ip": mgmt_ips[name]} if name in mgmt_ips else None
                lab.add_node(name, spec.kind, role=spec.role or spec.kind, left=left, top=top, vars=vars_)
            say(f"node {name}: {spec.role or spec.kind} created")

        for link in sc.parsed_links:
            if not _link_present(load_state(path), link):
                net = lab.connect(link.node, link.iface, link.target)
                say(f"link {link.node} {link.iface} -> {link.target}  (network {net})")

        ports, started = {}, []
        for name, spec in sc.nodes.items():
            if spec.start:
                if eve.lab_node(path, lab.node_id(name)).status_text == "running":
                    ports[name] = lab.console_port(name)
                else:
                    ports[name] = lab.start(name)
                    started.append(name)
        say(f"started: {', '.join(started) or 'nothing (all running)'}; configuring over the consoles, in parallel")

        todo = [n for n in ports if not load_state(path)["nodes"][n].get("configured")]
        report, failed = {}, {}
        with ThreadPoolExecutor(max_workers=workers) as pool:
            jobs = {pool.submit(_configure, sc, n, lab.host, ports[n], mgmt_ips.get(n)): n for n in todo}
            for job in as_completed(jobs):
                name = jobs[job]
                try:
                    report[name] = job.result()
                    update(path, "nodes", name, {"configured": True})
                    say(f"{name}: " + "\n    ".join(report[name]))
                except Exception as err:                      # report every node, then fail once
                    failed[name] = err
                    say(f"{name}: FAILED: {err}")
        for name in ports:
            if name not in todo:
                say(f"{name}: already configured; left as it is")
        if failed:
            raise ConfigError(f"not configured: {', '.join(sorted(failed))}. Fix the cause and run apply "
                              f"again: it redoes only those.")
        say("")
        say(f"{'NODE':<10} {'KIND':<11} {'CONSOLE':<24} MGMT")
        for name, spec in sc.nodes.items():
            console = f"telnet {lab.host} {ports[name]}" if name in ports else "(not started)"
            say(f"{name:<10} {spec.role or spec.kind:<11} {console:<24} {mgmt_ips.get(name, '')}")
        return report


# ---------------- destroy ----------------
def destroy(sc: Scenario, say: Callable[[str], None] = print) -> None:
    """A lab labctl created goes completely. In any other lab, only this file's nodes and networks go."""
    path = sc.lab_path
    with EveClient(load_eve_settings()) as eve:
        if not eve.lab_exists(path):
            say(f"{path} doesn't exist; nothing to remove")
            return
        if load_state(path).get("created_by_labctl"):
            delete_lab(eve, path)
            say(f"deleted {path} (labctl created it) with all its nodes and networks")
            return
        lab = Lab(path, eve)
        for name in sc.nodes:
            if name in load_state(path)["nodes"]:
                lab.remove_node(name)
                say(f"removed node {name}")
        for net in sc.all_networks:
            entry = load_state(path)["networks"].get(net)
            if entry and entry.get("owned", True):
                lab.remove_network(net)
                say(f"removed network {net}")
