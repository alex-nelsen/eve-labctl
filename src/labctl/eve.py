"""EVE-NG API client.

Only calls proven on a live host are used (docs/eve-api-notes.md); the
request formats come from EVE Pro 7.2's own web UI code.

Guardrails, so a mistake can't reach other admins' labs or hand-built nodes:

1. Every lab path must sit inside ALLOWED_FOLDER.
2. Reads may be made anywhere in that folder. Note that EVE starts, stops
   and wipes nodes with GET requests, so those are treated as writes.
3. Writes are allowed in any lab in that folder.
4. Writes to an existing node need its EVE ID in labctl's state file,
   which lists only what labctl created itself. A labctl node may join a
   network labctl didn't create (recorded as owned: false), but only
   networks labctl created can be deleted.
5. A lab can be deleted only if labctl created it and it is empty.
"""
import re
import urllib.parse

import httpx

from labctl.config import ALLOWED_FOLDER, ALLOWED_PNETS, FORBIDDEN_VLANS, UPLINK_VLANS, EveSettings
from labctl.models import EveNode
from labctl.state import load_state, managed_network_ids, managed_node_ids


class GuardrailError(RuntimeError):
    """labctl refused to make a call because it would break a safety rule."""


class EveError(RuntimeError):
    """EVE answered with an error."""


def check_lab_path(lab_path: str) -> str:
    """Return the lab path if it's inside ALLOWED_FOLDER, else refuse."""
    parts = lab_path.strip("/").split("/")
    if ".." in parts or "." in parts:
        raise GuardrailError(f"lab path may not contain '.' or '..': {lab_path!r}")
    if not ALLOWED_FOLDER:
        raise GuardrailError("no site file, so no lab folder is allowed: set LABCTL_SITE (see `labctl doctor`)")
    if not lab_path.startswith(ALLOWED_FOLDER + "/") or not lab_path.endswith(".unl"):
        raise GuardrailError(f"lab {lab_path!r} is outside {ALLOWED_FOLDER!r} or isn't a .unl file")
    return lab_path


def check_writable(lab_path: str) -> str:
    """Any lab inside ALLOWED_FOLDER may be changed; node and network writes are checked separately."""
    return check_lab_path(lab_path)


def check_vlans(pnet_out: str, native_vlan: int, port_vlans) -> None:
    """Refuse VLAN settings that could put lab traffic where it doesn't belong (config.py)."""
    vlans = set(port_vlans) | {native_vlan}
    bad = [v for v in vlans if not 1 <= int(v) <= 4094]
    if bad:
        raise GuardrailError(f"VLAN out of range 1-4094: {bad}")
    if vlans & FORBIDDEN_VLANS:
        raise GuardrailError(f"VLAN {sorted(vlans & FORBIDDEN_VLANS)} is never used for lab traffic")
    if pnet_out:
        if pnet_out not in ALLOWED_PNETS:
            raise GuardrailError(f"physical uplink {pnet_out!r} isn't allowed (allowed: {sorted(ALLOWED_PNETS)})")
        if native_vlan in UPLINK_VLANS:
            raise GuardrailError(f"native VLAN {native_vlan} would leave the uplink untagged into {native_vlan}")
        outside = set(port_vlans) - UPLINK_VLANS
        if outside:
            raise GuardrailError(f"on an uplink only VLANs {sorted(UPLINK_VLANS)} are allowed, not {sorted(outside)}")


def quote_path(path: str) -> str:
    """Quote each path segment for a URL. Spaces matter: a lab file can be called 'Core Lab .unl'."""
    return "/".join(urllib.parse.quote(seg, safe="") for seg in path.strip("/").split("/"))


# GET requests that change things in EVE. A plain read must never match these.
_ACTION_GET = re.compile(r"/(start|stop|wipe|export)(/|$)|^/api/wipe/|^/api/stopcluster/")


class EveClient:
    """Use as: with EveClient(settings) as eve: eve.lab_nodes(lab)"""

    def __init__(self, settings: EveSettings, timeout: float = 30.0, state_dir=None):
        self._settings = settings
        self._state_kw = {"state_dir": state_dir} if state_dir else {}
        # EVE uses a self-signed certificate, so TLS verification is off.
        # The session cookie from login is kept by the client for later calls.
        self._http = httpx.Client(base_url=settings.url, verify=False, timeout=timeout)

    def __enter__(self) -> "EveClient":
        self.login()
        return self

    def __exit__(self, *exc) -> None:
        try:
            self._http.get("/api/auth/logout")
        except httpx.HTTPError:
            pass
        self._http.close()

    # ---- plumbing ----
    def _request(self, method: str, path: str, *, write: bool = False, **kwargs) -> dict:
        """Every call goes through here. write=True only from the guarded write methods below."""
        if not write:
            is_auth = (method, path) in {("POST", "/api/auth/login"), ("GET", "/api/auth/logout")}
            if not is_auth and (method != "GET" or _ACTION_GET.search(path)):
                raise GuardrailError(f"{method} {path} changes EVE; use a guarded write method")
        resp = self._http.request(method, path, **kwargs)
        if resp.status_code == 412 and not path.startswith("/api/auth/"):
            # 412 = session gone (timed out, or the same account logged in elsewhere). Log in once, retry once.
            self.login()
            resp = self._http.request(method, path, **kwargs)
        try:
            body = resp.json()
        except ValueError:
            body = {"message": resp.text[:200]}
        if resp.status_code not in (200, 201):
            raise EveError(f"EVE {method} {path} -> {resp.status_code}: {body.get('message', '')}")
        return body

    def _lab_url(self, lab_path: str, suffix: str = "") -> str:
        return f"/api/labs/{quote_path(lab_path)}{suffix}"

    def _write(self, method: str, lab_path: str, suffix: str = "", **kwargs) -> dict:
        check_writable(lab_path)
        return self._request(method, self._lab_url(lab_path, suffix), write=True, **kwargs)

    def _check_node(self, lab_path: str, node_id: int) -> None:
        if int(node_id) not in managed_node_ids(lab_path, **self._state_kw):
            raise GuardrailError(f"node {node_id} in {lab_path!r} isn't in labctl's state file")

    def _check_network(self, lab_path: str, net_id: int, owned: bool = False) -> None:
        """owned=True: labctl must have created the network (to delete it). Otherwise a network
        a labctl node joined is enough (to connect a labctl node to it)."""
        if int(net_id) not in managed_network_ids(lab_path, owned_only=owned, **self._state_kw):
            what = "created by labctl" if owned else "in labctl's state file"
            raise GuardrailError(f"network {net_id} in {lab_path!r} isn't {what}")

    def login(self) -> None:
        s = self._settings
        self._request("POST", "/api/auth/login",
                      json={"username": s.user, "password": s.password, "html5": "-1"})

    # ---- reads ----
    def status(self) -> dict:
        return self._request("GET", "/api/status")["data"]

    def folder(self, path: str = ALLOWED_FOLDER) -> dict:
        if path != ALLOWED_FOLDER:
            raise GuardrailError(f"only {ALLOWED_FOLDER!r} may be listed")
        return self._request("GET", f"/api/folders/{quote_path(path)}")["data"]

    def lab_exists(self, lab_path: str) -> bool:
        check_lab_path(lab_path)
        folder, name = lab_path.rsplit("/", 1)
        if folder != ALLOWED_FOLDER:
            raise GuardrailError(f"lab_exists only looks in {ALLOWED_FOLDER!r}")
        return any(lab.get("file") == name for lab in self.folder()["labs"])

    def labs(self) -> list[str]:
        """Lab files directly in ALLOWED_FOLDER."""
        return sorted(lab["file"] for lab in self.folder()["labs"])

    def lab_nodes(self, lab_path: str) -> list[EveNode]:
        data = self._request("GET", self._lab_url(check_lab_path(lab_path), "/nodes"))["data"]
        items = data.values() if isinstance(data, dict) else data   # {} or [] when empty
        return sorted((EveNode.model_validate(n) for n in items), key=lambda n: n.id)

    def lab_node(self, lab_path: str, node_id: int) -> EveNode:
        data = self._request("GET", self._lab_url(check_lab_path(lab_path), f"/nodes/{int(node_id)}"))["data"]
        return EveNode.model_validate({"id": int(node_id), **data})  # the single-node GET has no "id" field

    def lab_networks(self, lab_path: str) -> dict:
        data = self._request("GET", self._lab_url(check_lab_path(lab_path), "/networks"))["data"]
        return data if isinstance(data, dict) else {}

    def network_detail(self, lab_path: str, net_id: int) -> dict:
        """One network, with smart-bridge settings and its ports:
        interfaces: [{NodeId, NodeName, IfId, IfName, VlanId}] (proven)."""
        return self._request("GET", self._lab_url(check_lab_path(lab_path), f"/networks/{int(net_id)}"))["data"]

    def node_interfaces(self, lab_path: str, node_id: int) -> dict:
        return self._request("GET", self._lab_url(check_lab_path(lab_path), f"/nodes/{int(node_id)}/interfaces"))["data"]

    def config_sets(self, lab_path: str) -> dict:
        return self._request("GET", self._lab_url(check_lab_path(lab_path), "/configsets"))["data"]

    # ---- writes (labs in ALLOWED_FOLDER; nodes and networks from the state file) ----
    def create_lab(self, lab_path: str, description: str = "") -> None:
        check_writable(lab_path)
        if self.lab_exists(lab_path):
            raise GuardrailError(f"{lab_path!r} already exists")
        folder, name = lab_path.rsplit("/", 1)
        self._request("POST", "/api/labs", write=True, json={
            "path": folder, "name": name.removesuffix(".unl"), "author": "labctl", "body": "",
            "countdown": 0, "description": description, "grid": 1, "linkwidth": 1, "sat": "-1",
            "scripttimeout": 600, "shared": [], "version": 0,
        })

    def create_network(self, lab_path: str, name: str, left: int = 100, top: int = 100) -> int:
        body = self._write("POST", lab_path, "/networks", json={
            "count": 1, "name": name, "type": "bridge", "visibility": 1, "postfix": 0,
            "left": left, "top": top,
        })
        return int(body["data"]["id"])

    def create_node(self, lab_path: str, spec: dict) -> int:
        """spec: type, template, image, name and template options (ram, ethernet, config, ...)."""
        payload = {"count": 1, "postfix": 0, "left": 300, "top": 100, **spec}
        body = self._write("POST", lab_path, "/nodes", json=payload)
        return int(body["data"]["id"])

    def set_startup_config(self, lab_path: str, node_id: int, text: str, cfsid="0") -> None:
        """cfsid is required: without it EVE 7.2 crashes (500) and leaves the lab file locked."""
        self._check_node(lab_path, node_id)
        self._write("PUT", lab_path, f"/configs/{int(node_id)}",
                    json={"id": str(node_id), "data": text, "cfsid": cfsid})

    def startup_configs(self, lab_path: str, cfsid="0") -> dict:
        """Stored startup configs, keyed by node ID: {config, name, len, configdata}.
        EVE reads these with a POST (GET /configs/<id> answers 400), so it counts as a write call."""
        return self._write("POST", lab_path, "/configs", json={"cfsid": cfsid})["data"] or {}

    def connect(self, lab_path: str, node_id: int, interface_id: int, net_id: int) -> None:
        self._check_node(lab_path, node_id)
        self._check_network(lab_path, net_id)
        self._write("PUT", lab_path, f"/nodes/{int(node_id)}/interfaces", json={str(interface_id): int(net_id)})

    def disconnect(self, lab_path: str, node_id: int, interface_id: int) -> None:
        self._check_node(lab_path, node_id)
        self._write("PUT", lab_path, f"/nodes/{int(node_id)}/interfaces", json={str(interface_id): ""})

    def template_defaults(self, template: str) -> dict:
        """Default value of every option in an EVE node template (what the UI pre-fills)."""
        if not re.fullmatch(r"[\w.-]+", template):
            raise GuardrailError(f"bad template name {template!r}")
        opts = self._request("GET", f"/api/list/templates/{template}")["data"]["options"]
        return {k: v.get("value") for k, v in opts.items()}

    def template_images(self, template: str) -> list[str]:
        """Images installed on the host for an EVE node template."""
        if not re.fullmatch(r"[\w.-]+", template):
            raise GuardrailError(f"bad template name {template!r}")
        opts = self._request("GET", f"/api/list/templates/{template}")["data"]["options"]
        return sorted(opts.get("image", {}).get("list") or [])

    def start_node(self, lab_path: str, node_id: int) -> None:
        self._check_node(lab_path, node_id)
        self._write("GET", lab_path, f"/nodes/{int(node_id)}/start")

    def stop_node(self, lab_path: str, node_id: int, stopmode: int = 3) -> None:
        self._check_node(lab_path, node_id)
        self._write("GET", lab_path, f"/nodes/{int(node_id)}/stop/stopmode={int(stopmode)}")

    def wipe_node(self, lab_path: str, node_id: int) -> None:
        self._check_node(lab_path, node_id)
        self._write("GET", lab_path, f"/nodes/{int(node_id)}/wipe")

    def delete_node(self, lab_path: str, node_id: int) -> None:
        self._check_node(lab_path, node_id)
        self._write("DELETE", lab_path, f"/nodes/{int(node_id)}")

    def delete_network(self, lab_path: str, net_id: int) -> None:
        self._check_network(lab_path, net_id, owned=True)
        self._write("DELETE", lab_path, f"/networks/{int(net_id)}")

    def manage_network(self, lab_path: str, net_id: int, *, smart: int, native_vlan: int, pnet_out: str,
                       port_vlans: dict[tuple[int, int], int], vlan8021ad: int = 0,
                       l2filters: dict | None = None) -> None:
        """PUT <lab>/network/manage, as EVE 7.2's network dialog does: smart bridge on/off, native VLAN,
        physical uplink and the VLAN of each port. port_vlans: {(node_id, interface_id): vlan} for
        labctl's own ports; every other port is sent back exactly as EVE has it.
        A network labctl only joined may not have its own settings changed."""
        self._check_network(lab_path, net_id)
        current = self.network_detail(lab_path, net_id)
        managed = managed_node_ids(lab_path, **self._state_kw)
        for node_id, _ in port_vlans:
            if int(node_id) not in managed:
                raise GuardrailError(f"node {node_id} isn't labctl's; its VLAN stays as it is")
        owned = int(net_id) in managed_network_ids(lab_path, owned_only=True, **self._state_kw)
        if not owned and (int(smart), int(native_vlan), pnet_out or "", int(vlan8021ad)) != (
                int(current.get("smart", 0)), int(current.get("native_vlan", 1)),
                current.get("pnet_out") or "", int(current.get("vlan8021ad", 0))):
            raise GuardrailError(f"network {current.get('name')!r} isn't labctl's; only its own ports' VLANs may change")
        ports = {}
        for i, port in enumerate(current.get("interfaces") or []):
            vlan = port_vlans.get((int(port["NodeId"]), int(port["IfId"])), int(port["VlanId"]))
            ports[str(i)] = {"NodeId": str(port["NodeId"]), "NodeName": port["NodeName"], "IfId": str(port["IfId"]),
                             "IfName": port["IfName"], "Vlan": str(vlan)}
        missing = set(port_vlans) - {(int(p["NodeId"]), int(p["IfId"])) for p in current.get("interfaces") or []}
        if missing:
            raise ValueError(f"not attached to network {current.get('name')!r}: {sorted(missing)}")
        check_vlans(pnet_out, int(native_vlan),
                    [int(p["Vlan"]) for p in ports.values()] if int(smart) else [])
        if pnet_out and not int(smart):
            raise GuardrailError("a physical uplink needs a smart bridge (so every port has a tagged VLAN)")
        filters = l2filters or {k: current.get(k, 0) for k in
                                ("l2filter_lldp", "l2filter_stp", "l2filter_cisco", "l2filter_lacp")}
        body = {"network": str(int(net_id)), "smart": str(int(smart)), "vlan8021ad": str(int(vlan8021ad)),
                "native_vlan": str(int(native_vlan)), "port": ports, "pnet_out": pnet_out or "",
                **{k: str(int(v)) for k, v in filters.items()}}
        self._write("PUT", lab_path, "/network/manage", json=body)

    def delete_lab(self, lab_path: str) -> None:
        """DELETE /api/labs/<path> (the call EVE 7.2's UI makes). Only a lab labctl created, and only empty."""
        check_writable(lab_path)
        if not load_state(lab_path, **self._state_kw).get("created_by_labctl"):
            raise GuardrailError(f"{lab_path!r} wasn't created by labctl, so labctl won't delete it")
        if self.lab_nodes(lab_path) or self.lab_networks(lab_path):
            raise GuardrailError(f"{lab_path!r} still has nodes or networks; remove them first")
        self._request("DELETE", self._lab_url(lab_path), write=True)
