"""The labctl command line.

    labctl doctor                                  (is this machine set up for the site?)
    labctl lab list
    labctl lab create NAME
    labctl lab delete NAME --yes
    labctl node list   [--lab NAME]
    labctl node add ROLE --name NAME --lab NAME [--link [MYIF=]NODE:PORT | [MYIF=]@NETWORK ...] [role options]
    labctl node remove NAME --lab NAME
    labctl node start|stop NAME --lab NAME
    labctl node link NAME MYIF TARGET --lab NAME
    labctl node unlink NAME MYIF --lab NAME
    labctl node push NAME FILE --lab NAME          (IOL: paste a config and write memory)
    labctl node vlan NAME MYIF VLAN --lab NAME     (a port on a smart bridge)
    labctl network list|add|remove ...             (bridges and smart bridges)
    labctl scenario plan|apply|destroy FILE        (a whole lab from one YAML file)

Link targets: NODE:PORT, @NETWORK, or @NETWORK:VLAN on a smart bridge.

ROLE is isp-pe (configured from a template), or a bare kind: iol-router,
iol-switch, fortigate, ubuntu. IOL kinds get a base config (hostname, no DNS
lookups, a quiet console). --lab takes a name in the site's EVE folder
(l15 means "<eve.folder>/l15.unl"), or LABCTL_LAB.

Settings come from a site file (LABCTL_SITE); see config.py.
"""
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Optional

import pydantic
import typer

from labctl.config import ALLOWED_FOLDER, DEFAULT_PEER_ASN, SiteError, load_eve_settings, resolve_lab
from labctl import provision
from labctl.console import ConfigError, ios_push_config, ios_show, ios_wait_ready
from labctl.eve import EveClient, EveError, GuardrailError, check_lab_path
from labctl.nodes import KINDS, Lab, create_lab, delete_lab, free_iface, parse_link
from labctl.roles import DEFAULT_HANDOFF, INET_CORE_ASN, IspPe, iol_base
from labctl.state import load_state, managed_node_ids

app = typer.Typer(help="Builds network labs on EVE-NG from the command line or a YAML scenario file.", no_args_is_help=True)
node_app = typer.Typer(help="Lab nodes.", no_args_is_help=True)
lab_app = typer.Typer(help="Labs in the site's EVE folder.", no_args_is_help=True)
net_app = typer.Typer(help="Networks: bridges and smart bridges (a VLAN per port).", no_args_is_help=True)
scen_app = typer.Typer(help="Scenario files: a whole lab from one YAML file (labctl/scenarios/).",
                       no_args_is_help=True)
app.add_typer(node_app, name="node")
app.add_typer(lab_app, name="lab")
app.add_typer(net_app, name="network")
app.add_typer(scen_app, name="scenario")

ROLES = ["isp-pe", *KINDS]
# Errors labctl reports cleanly (exit 1), and refusals by a guardrail (exit 2).
ERRORS = (EveError, ConfigError, ValueError, TimeoutError, KeyError, SiteError)

LabOption = Annotated[Optional[str], typer.Option(
    "--lab", envvar="LABCTL_LAB", help="Lab name in the site's EVE folder (or set LABCTL_LAB).")]


def _fail(msg: str, code: int = 1):
    typer.echo(f"refused: {msg}" if code == 2 else f"error: {msg}", err=True)
    raise typer.Exit(code=code)


def _lab_path(lab: Optional[str], default: Optional[str] = None) -> str:
    """Resolve and check the lab before logging in, not after."""
    if not lab and not default:
        _fail("say which lab: --lab NAME (or set LABCTL_LAB)", 2)
    try:
        return check_lab_path(resolve_lab(lab) if lab else default)
    except GuardrailError as err:
        _fail(str(err), 2)


@contextmanager
def _session(lab_path: str):
    """Log in, check the lab exists, and turn labctl's errors into clean messages.
    Use as: with _session(path) as labobj: ..."""
    with EveClient(load_eve_settings()) as eve:
        if lab_path.rsplit("/", 1)[0] == ALLOWED_FOLDER and not eve.lab_exists(lab_path):
            _fail(f"no lab {lab_path!r}; create it with: labctl lab create NAME")
        try:
            yield Lab(lab_path, eve)
        except GuardrailError as err:
            _fail(str(err), 2)
        except ERRORS as err:
            _fail(str(err))


# ---------------- doctor ----------------
@app.command("doctor")
def doctor_cmd(offline: Annotated[bool, typer.Option(help="Check local files only; don't contact the EVE host.")] = False) -> None:
    """Check the site file, login, EVE host and images. Read-only. Exit 1 if anything needed is missing."""
    from labctl import doctor
    results = doctor.run(offline=offline)
    for r in results:
        typer.echo(f"{r.status:<4}  {r.name:<18} {r.detail}")
    failed = sum(r.status == "FAIL" for r in results)
    warned = sum(r.status == "WARN" for r in results)
    typer.echo(f"\n{'not ready' if failed else 'ready'}: {failed} failed, {warned} warnings")
    if failed:
        raise typer.Exit(code=1)


# ---------------- labs ----------------
@lab_app.command("list")
def lab_list() -> None:
    """Labs in the site's EVE folder."""
    with EveClient(load_eve_settings()) as eve:
        for name in eve.labs():
            mine = load_state(resolve_lab(name)).get("created_by_labctl")
            typer.echo(f"{name}{'   (created by labctl)' if mine else ''}")


@lab_app.command("create")
def lab_create(name: str, description: Annotated[str, typer.Option(help="Shown in the EVE UI.")] = "") -> None:
    """Create an empty lab in the site's EVE folder."""
    lab_path = _lab_path(name)
    with EveClient(load_eve_settings()) as eve:
        try:
            create_lab(eve, lab_path, description)
        except GuardrailError as err:
            _fail(str(err), 2)
        except EveError as err:
            _fail(str(err))
    typer.echo(f"created {lab_path}")


@lab_app.command("delete")
def lab_delete(name: str, yes: Annotated[bool, typer.Option("--yes", help="Really delete.")] = False) -> None:
    """Remove labctl's nodes and delete the lab. Only a lab labctl created, and only if nothing else is in it."""
    lab_path = _lab_path(name)
    if not load_state(lab_path).get("created_by_labctl"):
        _fail(f"{lab_path!r} wasn't created by labctl", 2)
    if not yes:
        _fail("this stops, wipes and deletes every node in the lab; add --yes", 2)
    with EveClient(load_eve_settings()) as eve:
        try:
            delete_lab(eve, lab_path)
        except GuardrailError as err:
            _fail(str(err), 2)
        except EveError as err:
            _fail(str(err))
    typer.echo(f"deleted {lab_path}")


# ---------------- nodes ----------------
@node_app.command("list")
def node_list(lab: LabOption = None) -> None:
    """List the nodes in a lab. MANAGED = yes means labctl created it."""
    settings = load_eve_settings()
    lab_path = _lab_path(lab, settings.default_lab)
    with EveClient(settings) as eve:
        nodes = eve.lab_nodes(lab_path)
    managed = managed_node_ids(lab_path)

    typer.echo(f"{lab_path}: {len(nodes)} nodes, "
               f"{sum(n.status_text == 'running' for n in nodes)} running, {len(managed)} managed by labctl")
    header = f"{'ID':>3}  {'NAME':<18} {'TEMPLATE':<10} {'IMAGE':<52} {'STATUS':<8} {'CONSOLE':<28} MANAGED"
    typer.echo(header)
    for n in nodes:
        console = n.url if n.status_text == "running" else "-"
        typer.echo(f"{n.id:>3}  {n.name:<18} {n.template:<10} {n.image:<52} {n.status_text:<8} {console:<28} "
                   f"{'yes' if n.id in managed else 'no'}")


def _plan_isp_pe(name, parsed, up, **opts) -> IspPe:
    if opts["asn"] is None:
        _fail("isp-pe needs --asn")
    if not parsed:
        _fail("isp-pe needs --link to the customer (NODE:PORT or @NETWORK)")
    if bool(up) != bool(opts["upstream_net"]):
        _fail("--upstream and --upstream-net go together")
    cust_if, cust_target = parsed[0]
    peer = lambda target: target.lstrip("@").split(":")[0]
    return IspPe(name=name, customer_iface=cust_if, customer_name=peer(cust_target),
                 upstream_iface=up[0] if up else "e0/0",
                 upstream_name=peer(up[1]) if up else "INET-CORE01",
                 **{k: v for k, v in opts.items() if v is not None})


@node_app.command("add")
def node_add(
    role: Annotated[str, typer.Argument(help=f"One of: {', '.join(ROLES)}")],
    name: Annotated[str, typer.Option("--name", help="Node name (also the hostname).")],
    lab: LabOption = None,
    link: Annotated[Optional[list[str]], typer.Option(
        help="[MYIF=]NODE:PORT, [MYIF=]@NETWORK or [MYIF=]@NETWORK:VLAN. Repeat for more links. "
             "isp-pe: the first is the customer.")] = None,
    start: Annotated[bool, typer.Option(help="Start it (and configure it) after creating it.")] = True,
    # isp-pe options
    asn: Annotated[Optional[int], typer.Option(help="isp-pe: this ISP's AS.")] = None,
    peer_asn: Annotated[int, typer.Option(help="isp-pe: the customer's AS (default from the site file).")] = DEFAULT_PEER_ASN,
    handoff: Annotated[str, typer.Option(help="isp-pe: customer handoff; ISP = first host, customer = second.")] = DEFAULT_HANDOFF,
    accept: Annotated[Optional[list[str]], typer.Option(help="isp-pe: prefix accepted from the customer (repeat).")] = None,
    originate: Annotated[Optional[list[str]], typer.Option(help="isp-pe: aggregate to announce, anchored to Null0 (repeat).")] = None,
    loopback: Annotated[Optional[str], typer.Option(help="isp-pe: Loopback0 and router-id.")] = None,
    bfd: Annotated[bool, typer.Option(help="isp-pe: BFD on the customer session.")] = False,
    upstream: Annotated[Optional[str], typer.Option(help="isp-pe: [MYIF=]NODE:PORT or @NETWORK of the internet core.")] = None,
    upstream_net: Annotated[Optional[str], typer.Option(help="isp-pe: core link /31; core = lower, ISP = upper.")] = None,
    upstream_asn: Annotated[int, typer.Option(help="isp-pe: the core's AS.")] = INET_CORE_ASN,
    ntp: Annotated[Optional[str], typer.Option(help="isp-pe: NTP server.")] = None,
    # ubuntu options
    ip: Annotated[Optional[list[str]], typer.Option(help="ubuntu: IFACE=ADDRESS/LEN, e.g. eth0=192.0.2.10/24 (repeat).")] = None,
    dhcp: Annotated[Optional[list[str]], typer.Option(help="ubuntu: an interface that uses DHCP (repeat).")] = None,
    gw: Annotated[Optional[str], typer.Option(help="ubuntu: default gateway.")] = None,
    dns: Annotated[Optional[list[str]], typer.Option(help="ubuntu: DNS server (repeat).")] = None,
) -> None:
    """Create a node, link it, start it and give it its config. No console work is left to do."""
    if role not in ROLES:
        _fail(f"unknown role {role!r}; choose from {', '.join(ROLES)}")
    kind = "iol-router" if role == "isp-pe" else role
    lab_path = _lab_path(lab)

    # Check every input and render the config before anything is created in EVE.
    spec = vars_ = ubuntu = None
    if role != "ubuntu" and any((ip, dhcp, gw, dns)):
        _fail(f"--ip/--dhcp/--gw/--dns only apply to ubuntu, not {role}")
    try:
        parsed = [parse_link(s, "e0/1" if role == "isp-pe" else "") for s in (link or [])]
        up = parse_link(upstream, "e0/0") if upstream else None
        if role == "isp-pe":
            spec = _plan_isp_pe(name, parsed, up, asn=asn, peer_asn=peer_asn, handoff=handoff,
                                accept=accept, originate=originate, loopback=loopback, bfd=bfd,
                                upstream_net=upstream_net, upstream_asn=upstream_asn, ntp=ntp)
            config, vars_ = spec.render(), spec.model_dump(mode="json")
            if up:
                parsed.append(up)
        elif any(o is not None for o in (asn, loopback, upstream, upstream_net, ntp, accept, originate)) or bfd:
            _fail(f"ISP options only apply to isp-pe, not {role}")
        else:
            config = iol_base(name, kind) if kind.startswith("iol") else None
        if role == "ubuntu":
            from labctl.linux import UbuntuSpec
            ifaces = {}
            for item in ip or []:
                iface, sep, addr = item.partition("=")
                if not sep:
                    _fail(f"--ip wants IFACE=ADDRESS/LEN: {item!r}")
                ifaces[iface] = {"address": addr}
            for iface in dhcp or []:
                ifaces[iface] = {"dhcp": True}
            ubuntu = UbuntuSpec(name=name, interfaces=ifaces, gateway=gw, dns=dns or [])
            ubuntu.gateway_iface()
        used = set()
        for i, (myif, target) in enumerate(parsed):
            myif = myif or free_iface(kind, used)
            if myif in used:
                _fail(f"interface {myif} used twice")
            parsed[i] = (myif, target)
            used.add(myif)
    except (ValueError, pydantic.ValidationError) as err:
        _fail(str(err))

    with _session(lab_path) as labobj:
        for _, target in parsed:                 # every link must make sense before anything is created
            labobj.resolve(target, me=name)
        if ubuntu:
            labobj.add_ubuntu(ubuntu)
        else:
            labobj.add_node(name, kind, role=role, vars=vars_)
        typer.echo(f"created {name} ({role}, {KINDS[kind]['image']})")
        try:
            for myif, target in parsed:
                net = labobj.connect(name, myif, target)
                typer.echo(f"linked {name} {myif} -> {target}  (network {net})")
            if not start:
                typer.echo("not started (--no-start)")
                return
            port = labobj.start(name)
            typer.echo(f"started {name}: telnet {labobj.host} {port}")
            notes = []
            if config:
                notes = provision.iol(labobj.host, port, name, config)
            if ubuntu:
                notes = provision.ubuntu(labobj.host, port, name)
                notes[0] += " (password in ~/.config/labctl/ubuntu.pw)"
            for i, line in enumerate(notes):
                typer.echo(f"{name} {line}" if i == 0 else f"  {line}")
        except GuardrailError:
            typer.echo(f"{name} is half built; `labctl node remove {name} --lab {lab}` cleans it up", err=True)
            raise
        except ERRORS:
            typer.echo(f"{name} is half built; `labctl node remove {name} --lab {lab}` cleans it up", err=True)
            raise
    if spec:
        typer.echo("\n".join(["", "ready to peer:"] + [f"  {line}" for line in spec.summary()]))


@node_app.command("remove")
def node_remove(name: str, lab: LabOption = None) -> None:
    """Stop, wipe and delete a node labctl created, and the links it had."""
    with _session(_lab_path(lab)) as labobj:
        labobj.remove_node(name)
    typer.echo(f"removed {name}")


@node_app.command("start")
def node_start(name: str, lab: LabOption = None) -> None:
    with _session(_lab_path(lab)) as labobj:
        port = labobj.start(name)
    typer.echo(f"started {name}: telnet {labobj.host} {port}")


@node_app.command("stop")
def node_stop(name: str, lab: LabOption = None) -> None:
    with _session(_lab_path(lab)) as labobj:
        labobj.stop(name)
    typer.echo(f"stopped {name}")


@node_app.command("link")
def node_link(name: str, iface: str,
              target: Annotated[str, typer.Argument(help="NODE:PORT, @NETWORK or @NETWORK:VLAN")],
              lab: LabOption = None,
              restart: Annotated[bool, typer.Option(help="Restart running labctl nodes anyway (not needed: see below).")] = False) -> None:
    """Connect a free port on a labctl node to another node or a network. Works on running nodes
    with no restart (proven on IOL and FortiGate); only moving a port between networks needs one."""
    with _session(_lab_path(lab)) as labobj:
        net = labobj.connect(name, iface, target)
        if restart:
            labobj._restart_if_running(name)
            peer = target.split(":")[0]
            if ":" in target and peer in load_state(labobj.path)["nodes"]:
                labobj._restart_if_running(peer)
    typer.echo(f"linked {name} {iface} -> {target}  (network {net})")


@node_app.command("unlink")
def node_unlink(name: str, iface: str, lab: LabOption = None,
                restart: Annotated[bool, typer.Option(help="Restart a running node so the change takes effect.")] = True) -> None:
    """Disconnect a labctl node's interface (a network nothing else uses goes with it)."""
    with _session(_lab_path(lab)) as labobj:
        labobj.node_id(name)
        labobj.detach(name, iface, restart=restart)
    typer.echo(f"unlinked {name} {iface}")


@node_app.command("push")
def node_push(name: str, file: Path, lab: LabOption = None) -> None:
    """Paste an IOS config file into a labctl IOL node and write memory."""
    text = file.read_text()
    with _session(_lab_path(lab)) as labobj:
        labobj.node_id(name)                     # refuses a node labctl didn't create
        if not labobj.kind(name).startswith("iol"):
            raise ValueError(f"{name} isn't an IOL node")
        port = labobj.console_port(name)
        ios_wait_ready(labobj.host, port)
        ios_push_config(labobj.host, port, text)
    typer.echo(f"pushed {file} to {name} and saved it")


@node_app.command("vlan")
def node_vlan(name: str, iface: str, vlan: int, lab: LabOption = None) -> None:
    """Put a labctl node's port, on a smart bridge, into a VLAN. A running node restarts so the change takes effect."""
    with _session(_lab_path(lab)) as labobj:
        labobj.set_vlan(name, iface, vlan)
    typer.echo(f"{name} {iface} is now in VLAN {vlan}")


# ---------------- networks ----------------
@net_app.command("list")
def network_list(lab: LabOption = None) -> None:
    """Networks in a lab, with smart-bridge settings and each port's VLAN. MANAGED: labctl created it."""
    settings = load_eve_settings()
    lab_path = _lab_path(lab, settings.default_lab)
    state = load_state(lab_path)
    owned = {int(v["eve_id"]) for v in state["networks"].values() if v.get("owned", True)}
    with EveClient(settings) as eve:
        nets = eve.lab_networks(lab_path)
        typer.echo(f"{'ID':>3}  {'NAME':<28} {'SMART':<5} {'NATIVE':<6} {'UPLINK':<7} {'MANAGED':<7} PORTS (node iface:vlan)")
        for k in sorted(nets, key=int):
            d = eve.network_detail(lab_path, int(k))
            smart = int(d.get("smart", 0))
            ports = ", ".join(f"{p['NodeName']} {p['IfName']}" + (f":{p['VlanId']}" if smart else "")
                              for p in d.get("interfaces") or [])
            typer.echo(f"{k:>3}  {d['name']:<28} {'yes' if smart else 'no':<5} {d.get('native_vlan', 1) if smart else '-':<6} "
                       f"{d.get('pnet_out') or '-':<7} {'yes' if int(k) in owned else 'no':<7} {ports}")


@net_app.command("add")
def network_add(
    name: str,
    lab: LabOption = None,
    smart: Annotated[bool, typer.Option(help="Smart bridge: each port gets its own VLAN.")] = False,
    native_vlan: Annotated[int, typer.Option(help="Smart bridge: the untagged VLAN.")] = 1,
    pnet: Annotated[str, typer.Option(help="Physical uplink (smart bridge only; pnets and VLANs the site file allows).")] = "",
) -> None:
    """Add a named network (a shared segment) that stays until `network remove` or `lab delete`."""
    with _session(_lab_path(lab)) as labobj:
        labobj.add_network(name, smart=smart, native_vlan=native_vlan, pnet=pnet, keep=True)
    kind = "smart bridge" if smart else "bridge"
    typer.echo(f"added {kind} {name}" + (f" with uplink {pnet}" if pnet else ""))


@net_app.command("remove")
def network_remove(name: str, lab: LabOption = None) -> None:
    """Delete a network labctl created (its labctl ports are disconnected first)."""
    with _session(_lab_path(lab)) as labobj:
        labobj.remove_network(name)
    typer.echo(f"removed {name}")


# ---------------- scenarios ----------------
ScenarioFile = Annotated[Path, typer.Argument(help="A scenario YAML file (see labctl/scenarios/demo.yaml).",
                                              exists=True, dir_okay=False)]


def _load_scenario(file: Path):
    from labctl import scenario
    try:
        return scenario.load(file)
    except GuardrailError as err:
        _fail(str(err), 2)
    except (pydantic.ValidationError, ValueError, OSError) as err:
        _fail(f"{file}: {err}")


@contextmanager
def _scenario_errors():
    try:
        yield
    except GuardrailError as err:
        _fail(str(err), 2)
    except ERRORS as err:
        _fail(str(err))


@scen_app.command("plan")
def scenario_plan(file: ScenarioFile,
                  show_config: Annotated[bool, typer.Option(help="Print every node's config too.")] = False,
                  offline: Annotated[bool, typer.Option(help="Check the file only; don't read the lab.")] = False) -> None:
    """Check a scenario and say what apply would build. Changes nothing."""
    from labctl import scenario
    sc = _load_scenario(file)
    for line in scenario.describe(sc, show_config):
        typer.echo(line)
    if not offline:
        with _scenario_errors(), EveClient(load_eve_settings()) as eve:
            notes = scenario.preflight(sc, Lab(sc.lab_path, eve), eve.lab_exists(sc.lab_path))
        for line in notes:
            typer.echo(f"note: {line}")
    typer.echo("plan ok")


@scen_app.command("apply")
def scenario_apply(file: ScenarioFile) -> None:
    """Build the scenario: lab, networks, nodes, links; start and configure everything.
    Run it again after a failure: it adds only what's missing and configures only what isn't."""
    from labctl import scenario
    sc = _load_scenario(file)
    with _scenario_errors():
        scenario.apply(sc, say=typer.echo)


@scen_app.command("destroy")
def scenario_destroy(file: ScenarioFile,
                     yes: Annotated[bool, typer.Option("--yes", help="Really remove it.")] = False) -> None:
    """Remove what the scenario built: the whole lab if labctl created it, else only its nodes and networks."""
    from labctl import scenario
    sc = _load_scenario(file)
    if not yes:
        _fail("this stops, wipes and deletes the scenario's nodes; add --yes", 2)
    with _scenario_errors():
        scenario.destroy(sc, say=typer.echo)
