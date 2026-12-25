# EVE-NG API notes (proven calls only)

A call is listed here only after it worked on a real host: EVE-NG Professional 7.2.0-4. Request formats come from the web UI's own code. `<lab>` is `/api/labs/` plus the lab's path, with each path segment URL-quoted separately.

## Login and session

- `POST /api/auth/login` with `{"username", "password", "html5": "-1"}` returns 200. The session cookie authenticates later calls. `GET /api/auth/logout` ends it.
- With no session, or a lost one, calls return **412**. The same account logging in elsewhere can end a session. labctl logs in again once.
- A wrong password returns **400**.
- A correct login returned **500** in two cases: Tomcat (`tomcat10`) stopped on the host, because login also asks it for an HTML5 console token; and two logins at the same moment on one account.

## Reads

| Call | Result |
|---|---|
| `GET /api/status` | version, cpu, mem, disk |
| `GET /api/folders/<path>` | `labs`: items with `file`, `path`, `mtime`, `lock` |
| `GET <lab>/nodes` | dict keyed by node ID (`[]` when empty): `name`, `type`, `template`, `image`, `status` (0 stopped, 2 running), `url` |
| `GET <lab>/nodes/<id>` | the same fields, without `id` |
| `GET <lab>/nodes/<id>/interfaces` | `ethernet`: `{"0": {name, network_id}}` |
| `GET <lab>/networks` | dict keyed by network ID; `visibility` 0 = automatic point-to-point network |
| `GET <lab>/networks/<id>` | smart-bridge settings and `interfaces: [{NodeId, NodeName, IfId, IfName, VlanId}]` |
| `GET /api/list/templates/<name>` | `options.<field>.value` = defaults; `options.image.list` = installed images |

## Writes

Start, stop and wipe are GET requests that change things, so labctl treats them as writes.

| Call | Body or note |
|---|---|
| `POST /api/labs` | `{path, name, author, body, countdown: 0, description, grid: 1, linkwidth: 1, sat: "-1", scripttimeout: 600, shared: [], version: 0}` |
| `DELETE <lab>` | deletes the lab |
| `POST <lab>/networks` | `{count: 1, name, type: "bridge", visibility: 1, postfix: 0, left, top}`; `data.id` is the new ID |
| `PUT <lab>/network/manage` | `{network, smart, vlan8021ad, native_vlan, port: {"0": {NodeId, NodeName, IfId, IfName, Vlan}}, pnet_out, l2filter_lldp, l2filter_stp, l2filter_cisco, l2filter_lacp}`, all strings. It sets every port at once, so send back the ports you aren't changing exactly as read. |
| `POST <lab>/nodes` | `{count: 1, postfix: 0, type, template, image, name, icon, ram, ethernet, ..., left, top}`; `data.id` is the new ID |
| `PUT <lab>/nodes/<id>/interfaces` | `{"<interface id>": <network id>}`; `""` disconnects |
| `GET <lab>/nodes/<id>/start`, `/stop/stopmode=3`, `/wipe` | 3 is the UI's default stop mode |
| `DELETE <lab>/nodes/<id>`, `DELETE <lab>/networks/<id>` | |

Interface IDs: IOL e0/0 = 0, e0/1 = 16, e0/2 = 32, e0/3 = 48 (slot + 16 x port). FortiGate portN = N - 1. Linux ethN = N.

## Behaviour worth knowing

- **IOL startup configs** stored through the API were never applied at boot on this host, so labctl configures over the console. Wiping a node also clears its stored startup config.
- **Uploading a config without `cfsid`** (`PUT <lab>/configs/<id>`) returned 500 and left the lab file locked. Every later edit then failed with "Failed to lock the lab (60061)" until the lock was cleared on the host.
- **Links on running nodes:** linking a free port works at once. Moving a port, or changing its VLAN, takes effect only after the node restarts.
- **Ubuntu:** the image must send its console to ttyS0, as Ubuntu's cloud images do. An image that uses only VGA shows nothing on the telnet console.
- **Per-node ISO:** `-cdrom <path under /opt/unetlab/addons/qemu>` in the node's `qemu_options`. EVE numbers a QEMU node's MACs from `firstmac` upwards.

## Unlicensed FortiGate-VM (7.6.7)

- IPsec accepts DES proposals only; AES gives "command parse error". BGP, VXLAN over IPsec and software switches worked.
- Traffic routed through a firewall policy did not pass.
- `diagnose vpn tunnel list` prints ESP session keys. Filter it before logging.

## Timings on one host

Seven-node demo scenario: apply 269 s, second apply 8 s, destroy 38 s. An Ubuntu node is ready in about 95 s; a FortiGate reaches its first login in 100 to 180 s.
