"""The state file: the list of nodes (and networks) labctl created in a lab.

labctl changes or removes only nodes listed here. Nodes built by hand
are never in it, so labctl can't touch them.

Format (labctl/state/<lab-slug>.yaml):
    lab: /Team Labs/NetLab/demo.unl
    created_by_labctl: true          # only then may `labctl lab delete` remove the lab
    nodes:
      ISP3: {eve_id: 2, kind: iol-router, role: isp-pe, links: {e0/1: ISP3:e0/1--FGT01:port4}, vars: {...}}
    networks:
      ISP3:e0/1--FGT01:port4: {eve_id: 1, p2p: true}   # a link labctl drew
      ISP1-BR1: {eve_id: 7, owned: false}               # an existing network a labctl node joined
"""
import re
import threading
from pathlib import Path

import yaml

from labctl.config import STATE_DIR


def lab_slug(lab_path: str) -> str:
    """'/Team Labs/NetLab/Core Lab .unl' -> 'core-lab'."""
    name = lab_path.rstrip("/").rsplit("/", 1)[-1].removesuffix(".unl")
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def state_path(lab_path: str, state_dir: Path = STATE_DIR) -> Path:
    return state_dir / f"{lab_slug(lab_path)}.yaml"


def load_state(lab_path: str, state_dir: Path = STATE_DIR) -> dict:
    path = state_path(lab_path, state_dir)
    data = (yaml.safe_load(path.read_text()) or {}) if path.exists() else {}
    data.setdefault("lab", lab_path)
    data["nodes"] = data.get("nodes") or {}
    data["networks"] = data.get("networks") or {}
    return data


def save_state(state: dict, state_dir: Path = STATE_DIR) -> None:
    path = state_path(state["lab"], state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(state, sort_keys=False))


def managed_node_ids(lab_path: str, state_dir: Path = STATE_DIR) -> set[int]:
    return {int(n["eve_id"]) for n in load_state(lab_path, state_dir)["nodes"].values()}


def managed_network_ids(lab_path: str, state_dir: Path = STATE_DIR, owned_only: bool = False) -> set[int]:
    """Networks in the state file. owned_only: just those labctl created (owned: false = joined, not created)."""
    nets = load_state(lab_path, state_dir)["networks"].values()
    return {int(n["eve_id"]) for n in nets if not owned_only or n.get("owned", True)}


def record(lab_path: str, kind: str, name: str, entry: dict, state_dir: Path = STATE_DIR) -> None:
    """Add a node or network (kind = 'nodes' or 'networks') the moment EVE creates it."""
    state = load_state(lab_path, state_dir)
    if name in state[kind]:
        raise ValueError(f"{kind[:-1]} {name!r} is already in the state file")
    state[kind][name] = entry
    save_state(state, state_dir)


def forget(lab_path: str, kind: str, name: str, state_dir: Path = STATE_DIR) -> None:
    """Remove an entry once EVE has deleted it."""
    state = load_state(lab_path, state_dir)
    state[kind].pop(name, None)
    save_state(state, state_dir)


_LOCK = threading.Lock()


def update(lab_path: str, kind: str, name: str, fields: dict, state_dir: Path = STATE_DIR) -> None:
    """Merge fields into an entry. Safe from several threads at once (scenario configure phase)."""
    with _LOCK:
        state = load_state(lab_path, state_dir)
        state[kind][name].update(fields)
        save_state(state, state_dir)
