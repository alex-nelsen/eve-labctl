# eve-labctl

`labctl` builds network labs on an EVE-NG host from one YAML file: nodes, links, VLANs and base configs. It creates the nodes through the EVE API, starts them, and configures them over their consoles.

It is meant to be driven by hand or by an AI coding agent. "Two FortiGates, two IOL routers, a switch and two Linux boxes" becomes a scenario file, and one command builds it.

| Kind | What it gets |
|---|---|
| `fortigate` | FortiGate-VM: admin password, hostname, addresses, routes, optional management port, your own CLI lines |
| `iol-router`, `iol-switch` | Cisco IOL: hostname, addresses, default route, your own IOS lines |
| `isp-pe` (role) | An IOL router set up as an ISP edge with eBGP to the customer |
| `ubuntu` | Ubuntu 24.04 cloud image, configured at first boot by cloud-init |

You supply the images and licences. None are included.

**Status:** used on one EVE-NG Professional 7.2 host. Community Edition hasn't been tried.

## Start

Full setup is in [docs/new-host.md](docs/new-host.md). In short:

```bash
git clone https://github.com/alex-nelsen/eve-labctl.git && cd eve-labctl
python3 -m venv ~/.venvs/labctl && ~/.venvs/labctl/bin/pip install -e '.[test]'
mkdir -p ~/.config/labctl && cp sites/example.yaml ~/.config/labctl/site.yaml     # then edit it
export LABCTL_EVE_URL=https://eve.example.net LABCTL_EVE_USER=[user] LABCTL_EVE_PASSWORD_FILE=~/.config/labctl/eve.pw
~/.venvs/labctl/bin/labctl doctor
```

`labctl` below means `~/.venvs/labctl/bin/labctl`. What differs between hosts is in the site file. It holds no secrets, but it does hold internal addresses, so keep it out of this repo.

## Scenarios

```bash
labctl scenario plan scenarios/demo.yaml [--offline] [--show-config]   # changes nothing
labctl scenario apply scenarios/demo.yaml       # build; run it again and it adds only what's missing
labctl scenario destroy scenarios/demo.yaml --yes
```

```yaml
lab: my-lab                          # created in the site's EVE folder if it doesn't exist
networks:
  LAN: {smart: true}                 # smart bridge: each port in its own VLAN
nodes:
  FGT01:
    kind: fortigate
    interfaces: {port1: 198.18.64.10/29, port2: 10.1.10.1/24}
    gw: 198.18.64.9
    mgmt: auto                       # management port with a free address from the site's pool
  ISP1:
    role: isp-pe
    isp: {asn: 64499, handoff: 198.18.64.8/29}
  U1:
    kind: ubuntu
    interfaces: {eth0: 10.1.10.10/24}
    gw: 10.1.10.1
links:
  - FGT01:port1 ISP1:e0/1            # point to point
  - FGT01:port2 @LAN:10              # onto a network, VLAN 10
  - U1:eth0 @LAN:10
```

`config:` on a FortiGate or IOL node adds your own CLI lines. The full format is described at the top of `src/labctl/scenario.py`.

## Single commands

```bash
labctl lab list | create NAME | delete NAME --yes
labctl node list --lab NAME
labctl node add isp-pe --name ISP3 --asn 64499 --link FGT01:port4 --lab NAME
labctl node add ubuntu --name U1 --link eth0=@LAN:10 --ip eth0=192.0.2.10/24 --gw 192.0.2.1 --lab NAME
labctl node start | stop | remove NODE --lab NAME
labctl node link NODE IFACE TARGET --lab NAME       # also: unlink, vlan
labctl node push NODE FILE --lab NAME               # IOL only: paste a config and save it
labctl network list | add | remove ... --lab NAME
```

A link target is `NODE:PORT`, `@NETWORK`, or `@NETWORK:VLAN` on a smart bridge. `--help` works on every command.

## Safety limits

EVE hosts are often shared, so labctl limits itself:

- It works only inside the one EVE folder named in the site file. With no site file it refuses every lab.
- It starts, stops, changes or deletes only nodes and networks it created, which it records in its state folder. Linking to someone else's node joins the network that port is already on and changes nothing else.
- It deletes a lab only if it created it and nothing else is in it.
- Physical uplinks and their VLANs must be listed in the site file. VLANs under `forbidden_vlans` are refused everywhere.
- If IOS rejects a config line, nothing is saved.
- Passwords are read at run time and never printed. A saved EVE password is never sent to a different URL.

EVE's self-signed certificate is not verified, and consoles are plain telnet. Use it on a network you trust.

## Using it with an AI agent

`AGENTS.md` has the rules for agents, and `CLAUDE.md` points Claude Code at it. The skill in `.claude/skills/eve-labctl/` covers setup, checks and turning a request into a scenario. The agent has to run on a machine that can reach the EVE host. Without that it can still write scenarios and check them with `plan --offline`.

## Development

```bash
~/.venvs/labctl/bin/python -m pytest -q          # no EVE needed
bash .claude/skills/eve-labctl/smoke.sh          # tests and offline plans; --live adds read-only EVE calls
```

EVE API calls proven so far: [docs/eve-api-notes.md](docs/eve-api-notes.md).

## License

MIT, see [LICENSE](LICENSE). It covers this code only, not the vendor images and licenses you use with it.
