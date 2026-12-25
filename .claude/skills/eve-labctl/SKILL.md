---
name: eve-labctl
description: Build, check, change or tear down network labs on an EVE-NG host with labctl (FortiGate, Cisco IOL, Ubuntu). Use when asked to spin up a lab or topology on EVE-NG, write or plan a scenario file, list lab nodes, set labctl up on a new machine or EVE host, or test labctl itself.
---

# eve-labctl

Paths are relative to the repo root. `L=~/.venvs/labctl/bin/labctl`. The rules in `AGENTS.md` apply: anything that changes EVE needs the user's request.

## 1. Is this machine ready?

```bash
$L doctor          # read-only; --offline checks local files only
```

- `ready`: go on. A `WARN` matters only if the lab needs that node kind.
- Command not found, or `FAIL`: follow `docs/new-host.md`. Ask the user for the EVE URL, the lab folder, and any uplink and management VLANs. Have the user set the login themselves, so no password goes through the chat.
- If the user has a site file in a private repo, link to it or set `LABCTL_SITE`. Don't copy it: a relative `state_dir` follows the file.
- EVE not reachable from here (a cloud session, for example): write the scenario and use `plan --offline`, then tell the user which command to run on a machine that can reach it.

## 2. From a request to a lab

1. Write `scenarios/NAME.yaml`. Start from `scenarios/demo.yaml`; the format is at the top of `src/labctl/scenario.py`. Ask only for what changes the build: addressing, routing, VLANs. If it holds real addresses, keep it outside this repo.
2. `$L scenario plan scenarios/NAME.yaml --show-config`, fix what it refuses, and show the user the plan.
3. `$L scenario apply scenarios/NAME.yaml`. Seven nodes took about 4.5 minutes; a FortiGate's first boot is the slow part. After a failure, fix the cause and run it again: it does only what's missing.
4. Give the user the table apply prints: node, console, management address.
5. Teardown, only when asked: `$L scenario destroy scenarios/NAME.yaml --yes`.

## 3. Checking labctl itself

```bash
bash .claude/skills/eve-labctl/smoke.sh               # tests and offline plans, no network
bash .claude/skills/eve-labctl/smoke.sh --live [LAB]  # adds read-only EVE calls, and node/network lists for LAB
```

The last line is `SMOKE OK` or `SMOKE FAILED`.

## Gotchas

- One live command at a time: two logins at once on the same account can give a 500.
- A console takes one session at a time. A check can hang because someone has it open.
- Never leave an IOL console in config mode.
- Unlicensed FortiGate-VMs accept DES only for IPsec and pass no traffic through firewall policies. That is the licence, not labctl.
- Moving a port or changing its VLAN on a running node needs a restart, which labctl does. Linking a free port doesn't.
