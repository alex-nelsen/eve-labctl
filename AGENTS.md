# Rules for AI agents

Read README.md first. For setup and day-to-day use, follow `.claude/skills/eve-labctl/SKILL.md`.

## Before changing anything on EVE

- The EVE host may be shared. `scenario apply`, `scenario destroy`, `lab create/delete`, `node add/remove/start/stop/link/unlink/vlan/push` and `network add/remove` change it. Run them only when the user asks for that build, change or teardown.
- Read-only, fine at any time: `doctor`, `scenario plan`, `lab list`, `node list`, `network list`, and the tests.
- Run `scenario plan` before every `apply`, and show the user what it will build.
- Never widen `eve.folder` or `guardrails` in a site file, or edit state files, to get past a refusal. Tell the user what was refused.
- Don't guess the site: folder, VLANs, uplinks, addresses. Ask.

## Secrets and private details

- Never print, log or commit a password, key or licence. Check that a secret file exists with `test -f`, not `cat`.
- This repo is public. Site files, real addresses, hostnames, serials and customer names stay out of it, commit messages included. Use documentation ranges (192.0.2.0/24, 198.51.100.0/24, 203.0.113.0/24) in examples.
- `diagnose vpn tunnel list` on a FortiGate prints ESP keys. Don't log its raw output.

## Working on the code

- Run one live labctl command at a time per EVE login.
- Every EVE call goes through `EveClient._request`. Writes go through the guarded methods, which check the folder and the state file. Don't add a way round them.
- A call goes in `docs/eve-api-notes.md` only after it has worked on a real host.
- Tests need no EVE host and run against `sites/example.yaml`. Keep it that way.
