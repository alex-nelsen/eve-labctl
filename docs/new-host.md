# Point labctl at an EVE-NG host

Do this once per machine. The machine must reach the EVE host over HTTPS and its console ports (telnet, high TCP ports).

## 1. Install

Python 3.12 or later, on Linux or macOS. On macOS, Ubuntu nodes also need Homebrew's `openssl@3` first in `PATH`, because Apple's can't make the password hash.

```bash
git clone https://github.com/alex-nelsen/eve-labctl.git && cd eve-labctl
python3 -m venv ~/.venvs/labctl
~/.venvs/labctl/bin/pip install -e '.[test]'
~/.venvs/labctl/bin/python -m pytest -q        # no EVE needed; everything passes
```

`labctl` below means `~/.venvs/labctl/bin/labctl`.

## 2. Site file

```bash
mkdir -p ~/.config/labctl && chmod 700 ~/.config/labctl
cp sites/example.yaml ~/.config/labctl/site.yaml
```

Edit it. The parts that matter most:

- `eve.folder`: the only EVE folder labctl may touch. Create it in the EVE UI first.
- `guardrails`: physical uplinks and VLANs. Empty lists refuse every uplink, which is the safe start.
- `mgmt`: delete the section if FortiGates don't need a management address on a real VLAN.

To keep several sites, keep several files and set `LABCTL_SITE=/path/to/one.yaml`. A site file holds no secrets, so it can live in a private git repo.

## 3. Login

```bash
export LABCTL_EVE_URL=https://eve.example.net
export LABCTL_EVE_USER=[user]
export LABCTL_EVE_PASSWORD_FILE=~/.config/labctl/eve.pw    # chmod 600; or LABCTL_EVE_PASSWORD
```

`eve.url`, `eve.user` and `eve.password_file` in the site file do the same job. The environment wins. If the environment names a different URL than the site file, the site file's login is ignored, so a saved password never goes to another host.

FortiGate nodes also need an admin password to set at first login: `LABCTL_FGT_PASSWORD`, or the file named in `fortigate.admin_password_file`.

## 4. Check

```bash
labctl doctor              # --offline checks local files only
```

`FAIL` stops labctl from working. `WARN` means one node kind or feature won't work. If an image name is wrong, doctor lists what is installed. Fix `images:` and run it again. The last line should be `ready: 0 failed, ...`.

## 5. First lab

```bash
labctl scenario plan scenarios/demo.yaml       # changes nothing
labctl scenario apply scenarios/demo.yaml      # builds it
labctl scenario destroy scenarios/demo.yaml --yes
```

The demo needs all four images and a `mgmt:` section. Without `mgmt:`, remove the `mgmt: auto` lines.

## Ubuntu nodes (optional)

Ubuntu nodes boot from a cloud image and read a small per-node ISO that labctl builds on the EVE host over SSH.

1. On your machine, make the keys and the password for the `lab` user:

   ```bash
   ssh-keygen -t ed25519 -N '' -f ~/.config/labctl/eve_host_ed25519     # EVE host account
   ssh-keygen -t ed25519 -N '' -f ~/.config/labctl/lab_ed25519          # `lab` user on the nodes
   (umask 077; openssl rand -base64 18 > ~/.config/labctl/ubuntu.pw)
   ```

2. On the EVE host, as root, read and then run `host/eve-labctl-user.sh 'PUBLIC KEY' IMAGE_FOLDER`. The key is the contents of `eve_host_ed25519.pub`, and the folder is `images.ubuntu` from the site file.

3. SSH to the host once by hand, so its host key is in `known_hosts`. labctl never accepts an unknown host key by itself.

   ```bash
   ssh -i ~/.config/labctl/eve_host_ed25519 labctl@EVE_HOST id
   ```

4. On the EVE host, put the image in the folder (needs internet, `qemu-img` and `genisoimage` there):

   ```bash
   cd /opt/unetlab/addons/qemu/IMAGE_FOLDER
   curl -fLO https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img
   curl -fLO https://cloud-images.ubuntu.com/noble/current/SHA256SUMS
   sha256sum --check --ignore-missing SHA256SUMS      # must say OK
   mv noble-server-cloudimg-amd64.img virtioa.qcow2
   qemu-img resize virtioa.qcow2 10G
   ```

5. `labctl doctor` now shows `OK` for `Ubuntu files`, `image ubuntu` and `EVE host SSH`.

## Moving to another machine

Copy the site file and the state folder (`state_dir`). The state files list the nodes labctl created. Without them it treats its own nodes as someone else's and won't change them. Copy the files in `~/.config/labctl/` by a secure route, never through git.

## Known limits

- Proven on EVE-NG Professional 7.2 only. Community Edition hasn't been tried, and smart bridges may not exist there.
- EVE's certificate isn't verified, because EVE ships a self-signed one. Use it only on a network you trust.
- One labctl command at a time per EVE login. Two logins at the same moment can make EVE answer with a 500 error, so run it again.
- Labs are managed by one state folder. Two machines need to share it (a private git repo works).
