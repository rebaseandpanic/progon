#!/bin/sh
# Install progon-server and the progon client into a root on a VM (protocol §2, docs/install.md).
#
# Usage: scripts/install.sh HOST ROOT SERVER_TOML [CLIENT_PYZ [SERVER_PYZ]]
#   HOST         ssh destination, e.g. tester@vm1.example or tester@2001:db8::10
#   ROOT         absolute path of the root on the VM, e.g. /srv/progon
#   SERVER_TOML  local server.toml for that VM (site data: keep it out of git)
#   CLIENT_PYZ   local progon.pyz; default: client/dist/progon.pyz of this checkout
#   SERVER_PYZ   local progon-server.pyz; default: progon-server.pyz next to this script
#                (the files of a server release in one folder), else dist/ of this checkout
#
# Installs <ROOT>/bin/progon-server.pyz (SERVER_PYZ, see above; scripts/build-pyz.sh builds dist/),
# <ROOT>/dist/progon.pyz and <ROOT>/server.toml. SERVER_TOML is checked by the server about
# to be installed before anything is copied. Each file is copied under a temporary name and
# renamed into place, so a command starting during the install sees either the old or the new
# file (a running one has every module of its own pyz loaded already); the temporary files of
# a failed or interrupted install are removed. A ROOT that exists and is not empty must
# already be a progon-server root (holds bin/progon-server.pyz): the script never
# writes into another tool's directory. It ends with `hello` and `status`, which also
# validates server.toml; on a root without grants `status` does not call Docker, so Docker
# access is proven by the first run. That closing `status` is the first command of a new root
# that reads the config: it tries to enable the run history (`state/history/meta.json` with
# `enabled_at`), on an updated root as well; while the history lock is held or the file cannot
# be made, the next command that reads server.toml enables it. A root that has one keeps it.
# runner_uid/runner_gid of SERVER_TOML must be the uid/gid of the ssh user on HOST (the server owns the
# runs; a runner with another id cannot write /work): the script refuses a mismatch, so a server.toml of
# another VM is not installed by mistake. PROGON_INSTALL_OTHER_RUNNER=1 allows a deliberate other id.
# Enables a systemd user timer for this root when the user manager is available. Set PROGON_INSTALL_GC_TIMER=0
# to skip timer setup. A timer setup failure is reported separately from the server installation.
# The ssh environment (agent socket) is the caller's.
set -eu

if [ $# -lt 3 ] || [ $# -gt 5 ]; then
    echo "usage: $0 HOST ROOT SERVER_TOML [CLIENT_PYZ [SERVER_PYZ]]" >&2
    exit 2
fi
host=$1
root=${2%/}
server_toml=$3
scripts=$(cd "$(dirname "$0")" && pwd)
here=$(cd "$scripts/.." && pwd)
if [ $# -ge 5 ]; then
    server_pyz=$5
elif [ -f "$scripts/progon-server.pyz" ]; then
    server_pyz=$scripts/progon-server.pyz
else
    server_pyz=$here/dist/progon-server.pyz
fi
client_pyz=${4:-$here/../client/dist/progon.pyz}

case "$root" in
    /*) ;;
    *) echo "ROOT must be an absolute path: $root" >&2; exit 2 ;;
esac
case "$root" in
    *[!A-Za-z0-9._/-]*) echo "ROOT may hold only letters, digits and ._/-: $root" >&2; exit 2 ;;
esac
for file in "$server_toml" "$server_pyz" "$client_pyz"; do
    if [ ! -f "$file" ]; then
        echo "missing file: $file (build the pyz with scripts/build-pyz.sh, or pass it)" >&2
        exit 2
    fi
done
# Both pyz must start before anything changes: the server answers `hello` and names the client it would ship,
# the client answers `version` with that version. Prints "<server version> <client version>".
check_pyz() {
    python3 -I - "$1" "$2" <<'EOF'
import json, os, subprocess, sys, tempfile
server, client = (os.path.abspath(path) for path in sys.argv[1:3])
with tempfile.TemporaryDirectory() as root:
    os.mkdir(os.path.join(root, "dist"))
    os.symlink(client, os.path.join(root, "dist", "progon.pyz"))
    hello = subprocess.run([sys.executable, "-I", server, "hello", "--protocol", "1", "--root", root],
                           capture_output=True, text=True, timeout=120)
try:
    answer = json.loads(hello.stdout.strip().splitlines()[-1])
except (ValueError, IndexError):
    answer = {}
if hello.returncode != 0 or not isinstance(answer, dict) or answer.get("ok") is not True:
    sys.exit("%s does not start as progon-server: %s" % (server, (hello.stderr or hello.stdout).strip()[-300:]))
expected = answer.get("client_version")
if not expected:
    sys.exit("%s is not a progon client pyz: it names no version" % client)
version = subprocess.run([sys.executable, "-I", client, "version"], capture_output=True, text=True, timeout=120)
words = version.stdout.split()
if version.returncode != 0 or words[:2] != ["progon", expected]:
    sys.exit("%s does not start as progon %s: %s" % (client, expected, (version.stderr or version.stdout).strip()[-300:]))
print(answer["server_version"], expected)
EOF
}
check_pyz "$server_pyz" "$client_pyz" >/dev/null || exit 2

# The whole check of server.toml, by the server about to be installed: nothing on the VM changes for a bad file.
wanted=$(PYTHONPATH=$server_pyz python3 -P - "$server_toml" <<'EOF'
import sys, tomllib
from progon_server import config
from progon_server.errors import ProgonError
try:
    with open(sys.argv[1], "rb") as handle:
        settings = config.parse(tomllib.load(handle), sys.argv[1])
except (OSError, tomllib.TOMLDecodeError) as exc:
    sys.exit("%s is not valid TOML: %s" % (sys.argv[1], exc))
except ProgonError as exc:
    sys.exit(exc.message)
print(settings.runner_uid, settings.runner_gid)
EOF
) || exit 2

# scp needs brackets around an IPv6 address; ssh takes it bare.
user_part=
address=$host
case "$host" in
    *@*) user_part="${host%@*}@"; address=${host##*@} ;;
esac
case "$address" in
    \[*) scp_host=$host; address=${address#[}; address=${address%]}; host=$user_part$address ;;
    *:*) scp_host="$user_part[$address]" ;;
    *) scp_host=$host ;;
esac

actual=$(ssh -o BatchMode=yes "$host" 'echo $(id -u) $(id -g)')
if [ "$wanted" != "$actual" ] && [ "${PROGON_INSTALL_OTHER_RUNNER:-}" != 1 ]; then
    echo "$server_toml has runner_uid/runner_gid $wanted, but the ssh user on $host is $actual:" \
        "wrong server.toml for this VM? (PROGON_INSTALL_OTHER_RUNNER=1 installs it anyway)" >&2
    exit 2
fi

# Unique across machines, not only processes: installs from two workstations never share temporary files.
suffix=".install-$(python3 -c 'import secrets; print(secrets.token_hex(8))')"
# On any exit before the renames, the temporary files go (an interrupted scp leaves one too).
uploaded=
remove_temporary() {
    [ -n "$uploaded" ] || return 0
    ssh -o BatchMode=yes "$host" sh -s -- "$root" "$suffix" <<'EOF' && return 0
rm -f "$1/bin/progon-server.pyz$2" "$1/dist/progon.pyz$2" "$1/server.toml$2"
EOF
    echo "temporary files may remain on $host: $root/bin/progon-server.pyz$suffix $root/dist/progon.pyz$suffix" \
        "$root/server.toml$suffix" >&2
}
trap remove_temporary EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

ssh -o BatchMode=yes "$host" sh -s -- "$root" <<'EOF'
set -eu
root=$1
if [ -e "$root" ] && [ -n "$(ls -A "$root")" ] && [ ! -f "$root/bin/progon-server.pyz" ]; then
    echo "$root exists, is not empty and holds no bin/progon-server.pyz: not a progon-server root" >&2
    exit 3
fi
mkdir -p "$root/bin" "$root/dist"
EOF

uploaded=1
scp -q -o BatchMode=yes "$server_pyz" "$scp_host:$root/bin/progon-server.pyz$suffix"
scp -q -o BatchMode=yes "$client_pyz" "$scp_host:$root/dist/progon.pyz$suffix"
scp -q -o BatchMode=yes "$server_toml" "$scp_host:$root/server.toml$suffix"

ssh -o BatchMode=yes "$host" sh -s -- "$root" "$suffix" <<'EOF'
set -eu
root=$1
suffix=$2
chmod 644 "$root/bin/progon-server.pyz$suffix" "$root/dist/progon.pyz$suffix"
chmod 600 "$root/server.toml$suffix"
replaced=
for name in server.toml dist/progon.pyz bin/progon-server.pyz; do
    if ! mv -f "$root/$name$suffix" "$root/$name"; then
        echo "install stopped at $root/$name; already replaced: ${replaced:-nothing}" >&2
        exit 1
    fi
    replaced="$replaced $name"
done
python3 "$root/bin/progon-server.pyz" hello --protocol 1
python3 "$root/bin/progon-server.pyz" status --protocol 1 --owner progon-install
EOF
uploaded=

# An unattended timer uses the same server user and GC lock as acquire.
if [ "${PROGON_INSTALL_GC_TIMER:-1}" = 1 ]; then
    ssh -o BatchMode=yes "$host" sh -s -- "$root" <<'EOF' || \
        echo "could not enable the user GC timer for $root; see server/docs/install.md" >&2
set -eu
root=$1
systemctl --user show --property=Version --value >/dev/null
name=$(python3 -c 'import hashlib, os, sys; print("progon-gc-" + hashlib.sha256(os.fsencode(os.path.realpath(sys.argv[1]))).hexdigest()[:16])' "$root")
units=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user
mkdir -p "$units"
gc_mode=--detached
if python3 "$root/bin/progon-server.pyz" gc --help | grep -Fq -e '--scheduled'; then
    gc_mode=--scheduled
fi
cat > "$units/$name.service" <<UNIT
[Unit]
Description=Progon garbage collection for $root

[Service]
Type=oneshot
ExecStart=/usr/bin/env python3 $root/bin/progon-server.pyz gc --protocol 1 --root $root $gc_mode
UNIT
cat > "$units/$name.timer" <<UNIT
[Unit]
Description=Periodic Progon garbage collection for $root

[Timer]
OnCalendar=*:0/10
RandomizedDelaySec=30s

[Install]
WantedBy=timers.target
UNIT
systemctl --user daemon-reload
systemctl --user enable --now "$name.timer"
if [ "$(loginctl show-user "$(id -u)" --property=Linger --value 2>/dev/null)" != yes ]; then
    echo "enable user lingering for the GC timer to run after logout: sudo loginctl enable-linger $(id -un)" >&2
fi
EOF
fi
