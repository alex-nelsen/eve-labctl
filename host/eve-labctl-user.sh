#!/usr/bin/env bash
# Run ONCE on the EVE-NG host as root, after reading it. Only needed for Ubuntu nodes.
#
#   bash eve-labctl-user.sh 'ssh-ed25519 AAAA... comment' IMAGE_FOLDER
#
# IMAGE_FOLDER is images.ubuntu from the site file (default linux-ubuntu-24.04-cloud).
#
# Creates `labctl`, a low-privilege account for labctl's host-side work: the Ubuntu
# image and each node's first-boot ISO, in one folder it owns under
# /opt/unetlab/addons/qemu. Nothing else.
#
#   - no sudo, and no password (login is locked; SSH key only)
#   - the key is limited with `restrict`: no port forwarding, no agent or X11
#     forwarding, no terminal; commands, scp and sftp still work
#   - other admins' labs and images stay root's
#
# The private key stays on the machine that runs labctl (host_ssh.key in the site file).
# Undo: userdel -r labctl; rm -r /opt/unetlab/addons/qemu/IMAGE_FOLDER
# Note: `unl_wrapper -a fixpermissions` (run by any admin) hands the folder back to
# root; rerun this script if labctl can no longer write to it.
set -euo pipefail

PUBKEY=${1:-}
IMAGE_DIR=${2:-linux-ubuntu-24.04-cloud}

[[ $PUBKEY =~ ^ssh-ed25519\ [A-Za-z0-9+/=]+(\ [^[:cntrl:]]*)?$ ]] || { echo "first argument must be an ssh-ed25519 public key" >&2; exit 1; }
[[ $IMAGE_DIR =~ ^linux-[A-Za-z0-9._-]+$ ]] || { echo "image folder must look like linux-NAME" >&2; exit 1; }
[[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }

id labctl >/dev/null 2>&1 || useradd --create-home --shell /bin/bash --comment "labctl automation" labctl
passwd -l labctl >/dev/null

install -d -m 700 -o labctl -g labctl /home/labctl/.ssh
printf 'restrict %s\n' "$PUBKEY" > /home/labctl/.ssh/authorized_keys
chown labctl:labctl /home/labctl/.ssh/authorized_keys
chmod 600 /home/labctl/.ssh/authorized_keys

install -d -m 755 -o labctl -g labctl "/opt/unetlab/addons/qemu/$IMAGE_DIR" "/opt/unetlab/addons/qemu/$IMAGE_DIR/seeds"

id labctl
ls -ld /home/labctl/.ssh "/opt/unetlab/addons/qemu/$IMAGE_DIR"
echo "labctl account ready"
