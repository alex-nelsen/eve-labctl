"""Create, link and remove nodes: the building blocks for `labctl node ...` and scenarios.

Every node and link labctl creates goes into the state file the moment EVE
returns its ID, so a crash halfway leaves a record of what to clean up.

Link targets (`--link [MYIF=]TARGET`):
    NODE:PORT  a labctl node: labctl draws a point-to-point link (its own network).
               A node labctl didn't build: labctl joins the network that port is already on.
               If that port isn't connected, labctl refuses: it never changes nodes it didn't create.
    @NETWORK   an existing network in the lab, by name (e.g. @ISP1-BR1).
    @NETWORK:VLAN  the same, on a smart bridge, with this port in that VLAN
               (e.g. port7=@MGMT:100).

Kinds:
    iol-router  Cisco IOL L3          interfaces e0/0..e0/3 per port group
    iol-switch  Cisco IOL L2          same naming
    ubuntu      Ubuntu 24.04 server   eth0.. (EVE interface 0..); configured at first boot by cloud-init
    fortigate   FortiGate-VM          port1..port8 (EVE interface 0..7)
"""
import re
import time
import urllib.parse

from labctl.config import IMAGES, load_eve_settings
from labctl.eve import EveClient, GuardrailError
from labctl.state import forget, load_state, record, save_state, state_path

# Image names come from the site file (config.IMAGES).
KINDS = {
    "iol-router": {"type": "iol", "template": "iol", "image": IMAGES["iol-router"], "icon": "Router-2D-Gen-White-S.svg",
                   "ram": 1024, "nvram": 1024, "ethernet": 1, "serial": 0},
    "iol-switch": {"type": "iol", "template": "iol", "image": IMAGES["iol-switch"], "icon": "Switch-3D-L2-S.svg",
                   "ram": 1024, "nvram": 1024, "ethernet": 1, "serial": 0},
    # Ubuntu 24.04 cloud image + a per-node cloud-init ISO (linux.py); serial console on telnet.
    "ubuntu":     {"type": "qemu", "template": "linux", "image": IMAGES["ubuntu"],
                   "icon": "Server-2D-Linux-S.svg", "cpu": 1, "ram": 2048, "ethernet": 2, "console": "telnet"},
    "fortigate":  {"type": "qemu", "template": "fortinet", "image": IMAGES["fortigate"],
                   "icon": "Forti_FGT.png", "cpu": 1, "ram": 2048, "ethernet": 8, "console": "telnet"},
}


def interface_id(kind: str, name: str) -> int:
    """Interface name -> EVE interface ID.

    IOL: e<slot>/<port> -> slot + 16 * port (proven: e0/0=0, e0/1=16, e0/2=32, e0/3=48).
    FortiGate: portN -> N - 1. Ubuntu: ethN -> N.
    """
    name = name.lower()
    if kind.startswith("iol"):
        m = re.fullmatch(r"(?:e|ethernet)(\d+)/(\d+)", name)
        if not m or int(m.group(2)) > 3:
            raise ValueError(f"IOL interface must look like e0/0..e0/3: {name!r}")
        return int(m.group(1)) + 16 * int(m.group(2))
    if kind == "fortigate":
        m = re.fullmatch(r"port(\d+)", name)
        if not m or int(m.group(1)) < 1:
            raise ValueError(f"FortiGate interface must look like port1: {name!r}")
        return int(m.group(1)) - 1
    if kind == "ubuntu":
        m = re.fullmatch(r"eth(\d+)", name)
        if not m:
            raise ValueError(f"Ubuntu interface must look like eth0: {name!r}")
        return int(m.group(1))
    raise ValueError(f"unknown kind {kind!r}")


IFACE_NAMES = {
    "iol-router": [f"e0/{i}" for i in range(4)],
    "iol-switch": [f"e0/{i}" for i in range(4)],
    "ubuntu": ["eth0", "eth1"],
    "fortigate": [f"port{i}" for i in range(1, 9)],
}


def free_iface(kind: str, used) -> str:
    for name in IFACE_NAMES[kind]:
        if name not in used:
            return name
    raise ValueError(f"no free interface left on a {kind}")


def split_vlan(target: str) -> tuple[str, int | None]:
    """'@SB1:10' -> ('@SB1', 10); anything else -> (target, None). VLANs go with @NETWORK only."""
    if target.startswith("@"):
        name, sep, vlan = target.rpartition(":")
        if sep and vlan.isdigit() and len(name) > 1:
            return name, int(vlan)
    return target, None


def parse_link(text: str, default_iface: str = "") -> tuple[str, str]:
    """'e0/1=FGT01:port4' -> ('e0/1', 'FGT01:port4'); 'FGT01:port4' -> (default_iface, 'FGT01:port4')."""
    mine, _, target = text.rpartition("=")
    target = target.strip()
    if not (target.startswith("@") and len(target) > 1) and not re.fullmatch(r"[^:\s]+:[^:\s]+", target):
        raise ValueError(f"link target must be NODE:PORT or @NETWORK: {text!r}")
    return (mine.strip() or default_iface), target


class Lab:
    """One EVE lab as labctl sees it: the API session plus the state file."""

    def __init__(self, lab_path: str, eve: EveClient):
        self.path = lab_path
        self.eve = eve
        self.host = urllib.parse.urlparse(eve._settings.url).hostname

    # ---- nodes ----
    def add_node(self, name: str, kind: str, *, role: str = "", left: int | None = None, top: int | None = None,
                 vars: dict | None = None, **overrides) -> int:
        if kind not in KINDS:
            raise ValueError(f"unknown kind {kind!r}; choose from {sorted(KINDS)}")
        if kind == "ubuntu" and "qemu_options" not in overrides:
            raise ValueError("an Ubuntu node needs its first-boot ISO: use add_ubuntu()")
        if not re.fullmatch(r"[A-Za-z][\w-]{0,30}", name):
            raise ValueError(f"node name must be letters, digits, - or _: {name!r}")
        state = load_state(self.path)
        if name in state["nodes"]:
            raise ValueError(f"{name} is already in the state file")
        existing = self.eve.lab_nodes(self.path)
        if any(n.name == name for n in existing):
            raise GuardrailError(f"a node called {name} already exists in the lab and isn't labctl's")
        if left is None or top is None:      # a simple grid to the right of whatever is there
            i = len(state["nodes"])
            left = max([n.left for n in existing] + [0]) + 150 + 150 * (i % 6) if existing else 150 + 150 * (i % 6)
            top = 150 + 150 * (i // 6)
        spec = {**self.eve.template_defaults(KINDS[kind]["template"]), **KINDS[kind], **overrides}
        spec.update({"name": name, "config": "0", "delay": 0, "sat": "-1", "left": left, "top": top})
        node_id = self.eve.create_node(self.path, spec)
        entry = {"eve_id": node_id, "kind": kind, "role": role or kind, "links": {}}
        if vars:
            entry["vars"] = vars
        record(self.path, "nodes", name, entry)
        return node_id

    def add_ubuntu(self, spec, **kw) -> int:
        """An Ubuntu node configured at first boot: hostname, `lab` user, addresses (linux.py)."""
        from labctl import linux
        mac = linux.first_mac(self.path, spec.name)
        files = linux.seed_files(spec, self.path, mac, linux.password_hash(), linux.LAB_PUBKEY.read_text().strip())
        iso = linux.put_seed(self.host, self.path, spec.name, files)
        options = self.eve.template_defaults("linux")["qemu_options"] + f" -cdrom {iso}"
        return self.add_node(spec.name, "ubuntu", role="ubuntu", ethernet=spec.ethernet, firstmac=mac,
                             qemu_options=options, vars=spec.model_dump(mode="json"), **kw)

    def node_id(self, name: str) -> int:
        entry = load_state(self.path)["nodes"].get(name)
        if not entry:
            raise GuardrailError(f"{name} isn't in labctl's state file")
        return int(entry["eve_id"])

    def kind(self, name: str) -> str:
        return load_state(self.path)["nodes"][name]["kind"]

    def start(self, name: str, timeout: int = 120) -> int:
        """Start a node; returns its console port."""
        node_id = self.node_id(name)
        self.eve.start_node(self.path, node_id)
        end = time.time() + timeout
        while time.time() < end:
            node = self.eve.lab_node(self.path, node_id)
            if node.status_text == "running":
                return int(node.url.rsplit(":", 1)[1])
            time.sleep(3)
        raise TimeoutError(f"{name} didn't start in {timeout}s")

    def stop(self, name: str, timeout: int = 120) -> None:
        node_id = self.node_id(name)
        if self.eve.lab_node(self.path, node_id).status_text == "stopped":
            return
        self.eve.stop_node(self.path, node_id)
        end = time.time() + timeout
        while time.time() < end:
            if self.eve.lab_node(self.path, node_id).status_text == "stopped":
                return
            time.sleep(3)
        raise TimeoutError(f"{name} didn't stop in {timeout}s")

    def console_port(self, name: str) -> int:
        node = self.eve.lab_node(self.path, self.node_id(name))
        if node.status_text != "running":
            raise ValueError(f"{name} isn't running")
        return int(node.url.rsplit(":", 1)[1])

    def remove_node(self, name: str) -> None:
        """Stop, wipe and delete a labctl node. A point-to-point link it had is removed too
        (the other end is disconnected); shared networks are deleted only once nothing uses them."""
        node_id = self.node_id(name)
        entry = load_state(self.path)["nodes"][name]
        links = entry.get("links", {})
        self.stop(name)
        self.eve.wipe_node(self.path, node_id)
        self.eve.delete_node(self.path, node_id)
        forget(self.path, "nodes", name)
        if entry.get("kind") == "ubuntu":
            from labctl import linux
            linux.delete_seed(self.host, self.path, name)
        if entry.get("vars", {}).get("mgmt_ip"):
            from labctl import mgmt
            mgmt.release(self.path, name)
        for net in set(links.values()):
            state = load_state(self.path)
            if state["networks"].get(net, {}).get("p2p"):
                for other, entry in state["nodes"].items():
                    for oif, onet in list(entry.get("links", {}).items()):
                        if onet == net:
                            self.detach(other, oif, restart=False)
            self._drop_network_if_unused(net)

    # ---- links ----
    def link(self, a: str, a_if: str, b: str, b_if: str) -> str:
        """Point-to-point link between two labctl nodes (a bridge network of its own)."""
        net = f"{a}:{a_if}--{b}:{b_if}"
        net_id = self.eve.create_network(self.path, net, left=0, top=0)
        record(self.path, "networks", net, {"eve_id": net_id, "p2p": True})
        self.attach(a, a_if, net)
        self.attach(b, b_if, net)
        return net

    def resolve(self, target: str, me: str = "") -> tuple:
        """Work out what a link target means, reading only (no writes). Used to check every link
        before a node is created, and again by connect(). Returns one of:
            ("p2p", peer, peer_if)        a free port on a labctl node: draw a new link
            ("join", net_name, net_id)    an existing network (by name, or the one a port is on)
        """
        state = load_state(self.path)
        target, vlan = split_vlan(target)
        if target.startswith("@"):
            name = target[1:]
            if name in state["networks"]:
                net_id = int(state["networks"][name]["eve_id"])
            else:
                found = [int(k) for k, v in self.eve.lab_networks(self.path).items() if v["name"] == name]
                if len(found) != 1:
                    raise ValueError(f"no single network called {name!r} in the lab")
                net_id = found[0]
            from labctl.eve import check_vlans
            detail = self.eve.network_detail(self.path, net_id)
            if vlan is not None:
                if not int(detail.get("smart", 0)):
                    raise ValueError(f"{name} isn't a smart bridge, so it has no VLANs")
                check_vlans(detail.get("pnet_out") or "", int(detail.get("native_vlan", 1)), [vlan])
            elif detail.get("pnet_out"):
                # Without a VLAN the port sits in the native VLAN, which leaves the uplink untagged.
                raise GuardrailError(f"{name} has a physical uplink ({detail['pnet_out']}): give the VLAN, "
                                     f"e.g. @{name}:100")
            return ("join", name, net_id)
        if vlan is not None:
            raise ValueError("a VLAN goes with @NETWORK:VLAN, not with NODE:PORT")
        peer, peer_if = target.split(":", 1)
        if peer == me:
            raise ValueError("a node can't link to itself")
        if peer in state["nodes"]:                                 # a labctl node
            interface_id(state["nodes"][peer]["kind"], peer_if)   # checks the name
            existing = state["nodes"][peer].get("links", {}).get(peer_if)
            if existing:
                return ("join", existing, int(state["networks"][existing]["eve_id"]))
            return ("p2p", peer, peer_if)
        # A node labctl didn't create: read it, never change it.
        matches = [n for n in self.eve.lab_nodes(self.path) if n.name == peer]
        if len(matches) != 1:
            raise ValueError(f"no single node called {peer!r} in the lab")
        ifs = self.eve.node_interfaces(self.path, matches[0].id).get("ethernet", {})
        items = ifs.values() if isinstance(ifs, dict) else ifs
        port = next((f for f in items if str(f.get("name", "")).lower() == peer_if.lower()), None)
        if port is None:
            raise ValueError(f"{peer} has no interface {peer_if!r}")
        net_id = str(port.get("network_id") or "0")
        if net_id == "0":
            raise GuardrailError(
                f"{peer} {peer_if} isn't connected to anything, and {peer} isn't labctl's, so labctl "
                f"won't change it. Connect {peer_if} to a network in the EVE UI yourself, then link "
                f"to that network with @NAME.")
        return ("join", self.eve.lab_networks(self.path)[net_id]["name"], int(net_id))

    def connect(self, node: str, iface: str, target: str) -> str:
        """Connect a labctl node's interface to NODE:PORT or @NETWORK (see the module docstring).
        Returns the network name. Never changes a node labctl didn't create."""
        interface_id(self.kind(node), iface)                       # checks the name
        if iface in load_state(self.path)["nodes"][node].get("links", {}):
            raise ValueError(f"{node} {iface} is already linked; unlink it first")
        how = self.resolve(target, me=node)
        if how[0] == "p2p":
            return self.link(node, iface, how[1], how[2])
        net = self._join(node, iface, how[1], net_id=how[2])
        vlan = split_vlan(target)[1]
        if vlan is not None:
            self.set_vlan(node, iface, vlan)
        return net

    def _join(self, node: str, iface: str, net_name: str, net_id: int | None = None) -> str:
        """Attach to an existing network by name. One labctl didn't create is recorded as owned: false,
        so labctl may connect its own nodes to it but will never delete it."""
        state = load_state(self.path)
        if net_name not in state["networks"]:
            if net_id is None:
                found = [int(k) for k, v in self.eve.lab_networks(self.path).items() if v["name"] == net_name]
                if len(found) != 1:
                    raise ValueError(f"no single network called {net_name!r} in the lab")
                net_id = found[0]
            record(self.path, "networks", net_name, {"eve_id": net_id, "owned": False})
        self.attach(node, iface, net_name)
        return net_name

    def add_network(self, name: str, left: int = 100, top: int = 100, *, smart: bool = False,
                    native_vlan: int = 1, pnet: str = "", keep: bool = False) -> str:
        """A visible shared segment (several nodes on one bridge). smart=True makes it a smart bridge:
        each port gets its own VLAN (set when a node links with @NAME:VLAN). pnet='pnetN' adds the
        physical uplink (smart bridges only; see config.UPLINK_VLANS). keep=True: stays when its
        last node goes (a network asked for by name); `network remove` or `lab delete` removes it."""
        from labctl.eve import check_vlans
        if not re.fullmatch(r"[A-Za-z][\w.-]{0,40}", name):
            raise ValueError(f"network name must be letters, digits, '.', '-' or '_': {name!r}")
        if name in load_state(self.path)["networks"] or any(
                v["name"] == name for v in self.eve.lab_networks(self.path).values()):
            raise ValueError(f"a network called {name} already exists in the lab")
        if pnet and not smart:
            raise GuardrailError("a physical uplink needs a smart bridge (so every port has a tagged VLAN)")
        check_vlans(pnet, native_vlan, [])
        net_id = self.eve.create_network(self.path, name, left=left, top=top)
        entry = {"eve_id": net_id}
        if smart:
            entry.update({"smart": True, "native_vlan": native_vlan, "pnet": pnet})
        if keep:
            entry["keep"] = True
        record(self.path, "networks", name, entry)
        if smart or pnet:
            self.eve.manage_network(self.path, net_id, smart=1 if smart else 0, native_vlan=native_vlan,
                                    pnet_out=pnet, port_vlans={})
        return name

    def set_vlan(self, node: str, iface: str, vlan: int, restart: bool = True) -> None:
        """Put a labctl node's port, already on a smart bridge, into a VLAN. EVE records the change
        at once, but a running node only follows after a restart (proven), so a running
        node is restarted (IOL keeps its saved config)."""
        state = load_state(self.path)
        net = state["nodes"][node].get("links", {}).get(iface)
        if not net:
            raise ValueError(f"{node} {iface} isn't linked to anything")
        net_id = int(state["networks"][net]["eve_id"])
        detail = self.eve.network_detail(self.path, net_id)
        if not int(detail.get("smart", 0)):
            raise ValueError(f"{net} isn't a smart bridge, so its ports have no VLANs "
                             f"(make one with: labctl network add NAME --smart)")
        self.eve.manage_network(self.path, net_id, smart=1, native_vlan=int(detail.get("native_vlan", 1)),
                                pnet_out=detail.get("pnet_out") or "", vlan8021ad=int(detail.get("vlan8021ad", 0)),
                                port_vlans={(self.node_id(node), interface_id(self.kind(node), iface)): int(vlan)})
        state = load_state(self.path)
        state["nodes"][node].setdefault("vlans", {})[iface] = int(vlan)
        save_state(state)
        if restart:
            self._restart_if_running(node)

    def remove_network(self, name: str) -> None:
        """Delete a network labctl created, after disconnecting labctl's nodes from it.
        Refused if a node labctl didn't create is still attached."""
        state = load_state(self.path)
        entry = state["networks"].get(name)
        if not entry or not entry.get("owned", True):
            raise GuardrailError(f"network {name!r} wasn't created by labctl")
        if str(entry["eve_id"]) in self.eve.lab_networks(self.path):
            ports = self.eve.network_detail(self.path, int(entry["eve_id"])).get("interfaces") or []
            mine = {int(n["eve_id"]) for n in state["nodes"].values()}
            others = sorted({p["NodeName"] for p in ports if int(p["NodeId"]) not in mine})
            if others:
                raise GuardrailError(f"{name} still has nodes labctl didn't create: {others}")
        for node, n in state["nodes"].items():
            for iface, net in list(n.get("links", {}).items()):
                if net == name:
                    self.detach(node, iface, restart=False, drop=False)
        self._drop_network_if_unused(name, even_kept=True)

    def _restart_if_running(self, node: str) -> None:
        """EVE records a link change on a running node at once, but the data plane only follows
        after a restart (proven on IOL: a hot move kept the old link working)."""
        if self.eve.lab_node(self.path, self.node_id(node)).status_text == "running":
            self.stop(node)
            self.start(node)

    def attach(self, node: str, iface: str, net: str, restart: bool = True) -> None:
        """Connect (or move) a node interface to a labctl network. A running node is restarted
        so the change takes effect; IOL keeps its saved config across the restart."""
        state = load_state(self.path)
        net_id = int(state["networks"][net]["eve_id"])
        old = state["nodes"][node]["links"].get(iface)
        self.eve.connect(self.path, self.node_id(node), interface_id(self.kind(node), iface), net_id)
        self._set_link(node, iface, net)
        if old and old != net:
            self._drop_network_if_unused(old)
        if restart and old:
            self._restart_if_running(node)

    def detach(self, node: str, iface: str, restart: bool = True, drop: bool = True) -> None:
        old = load_state(self.path)["nodes"][node]["links"].get(iface)
        self.eve.disconnect(self.path, self.node_id(node), interface_id(self.kind(node), iface))
        self._set_link(node, iface, None)
        if old and drop:
            self._drop_network_if_unused(old)
        if restart:
            self._restart_if_running(node)

    def _set_link(self, node: str, iface: str, net) -> None:
        state = load_state(self.path)
        links = state["nodes"][node].setdefault("links", {})
        if net is None:
            links.pop(iface, None)
            state["nodes"][node].get("vlans", {}).pop(iface, None)
        else:
            links[iface] = net
        save_state(state)

    def _drop_network_if_unused(self, net: str, even_kept: bool = False) -> None:
        state = load_state(self.path)
        if net not in state["networks"]:
            return
        if any(net in n.get("links", {}).values() for n in state["nodes"].values()):
            return
        entry = state["networks"][net]
        if entry.get("keep") and not even_kept:
            return
        if entry.get("owned", True) and str(entry["eve_id"]) in self.eve.lab_networks(self.path):
            self.eve.delete_network(self.path, int(entry["eve_id"]))   # (EVE may already have removed it)
        forget(self.path, "networks", net)                          # a joined network is only forgotten

    def remove_all(self) -> None:
        """Remove every labctl node and network in this lab (and nothing else)."""
        for name in list(load_state(self.path)["nodes"]):
            self.remove_node(name)
        for net in list(load_state(self.path)["networks"]):
            self._drop_network_if_unused(net, even_kept=True)


def create_lab(eve: EveClient, lab_path: str, description: str = "") -> None:
    """A new lab for a session. Marked created_by_labctl, so `labctl lab delete` may remove it later."""
    eve.create_lab(lab_path, description or "Created by labctl")
    state = load_state(lab_path)
    state["created_by_labctl"] = True
    save_state(state)


def delete_lab(eve: EveClient, lab_path: str) -> None:
    """Remove labctl's nodes, then the lab itself (only a lab labctl created, and only if nothing else is in it)."""
    Lab(lab_path, eve).remove_all()
    eve.delete_lab(lab_path)
    state_path(lab_path).unlink(missing_ok=True)


def open_lab(lab_path: str) -> tuple[EveClient, Lab]:
    eve = EveClient(load_eve_settings())
    eve.login()
    return eve, Lab(lab_path, eve)
