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
# <ROOT>/dist/progon.pyz and <ROOT>/server.toml. Each file is copied under a
# temporary name and renamed into place, so a command running during the install
# sees either the old or the new file. A ROOT that exists and is not empty must
# already be a progon-server root (holds bin/progon-server.pyz): the script never
# writes into another tool's directory. It ends with `hello` and a read-only
# `status`, which also validates server.toml; on a root without grants `status` does not
# call Docker, so Docker access is proven by the first run.
# runner_uid/runner_gid of SERVER_TOML must be the uid/gid of the ssh user on HOST (the server owns the
# runs; a runner with another id cannot write /work): the script refuses a mismatch, so a server.toml of
# another VM is not installed by mistake. PROGON_INSTALL_OTHER_RUNNER=1 allows a deliberate other id.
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
python3 -c 'import sys, tomllib; tomllib.load(open(sys.argv[1], "rb"))' "$server_toml" \
    || { echo "$server_toml is not valid TOML" >&2; exit 2; }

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

wanted=$(python3 -c 'import sys, tomllib
d = tomllib.load(open(sys.argv[1], "rb"))
print(d.get("runner_uid", ""), d.get("runner_gid", ""))' "$server_toml")
actual=$(ssh -o BatchMode=yes "$host" 'echo $(id -u) $(id -g)')
if [ "$wanted" != "$actual" ] && [ "${PROGON_INSTALL_OTHER_RUNNER:-}" != 1 ]; then
    echo "$server_toml has runner_uid/runner_gid $wanted, but the ssh user on $host is $actual:" \
        "wrong server.toml for this VM? (PROGON_INSTALL_OTHER_RUNNER=1 installs it anyway)" >&2
    exit 2
fi

suffix=".install-$$"
ssh -o BatchMode=yes "$host" sh -s -- "$root" <<'EOF'
set -eu
root=$1
if [ -e "$root" ] && [ -n "$(ls -A "$root")" ] && [ ! -f "$root/bin/progon-server.pyz" ]; then
    echo "$root exists, is not empty and holds no bin/progon-server.pyz: not a progon-server root" >&2
    exit 3
fi
mkdir -p "$root/bin" "$root/dist"
EOF

scp -q -o BatchMode=yes "$server_pyz" "$scp_host:$root/bin/progon-server.pyz$suffix"
scp -q -o BatchMode=yes "$client_pyz" "$scp_host:$root/dist/progon.pyz$suffix"
scp -q -o BatchMode=yes "$server_toml" "$scp_host:$root/server.toml$suffix"

ssh -o BatchMode=yes "$host" sh -s -- "$root" "$suffix" <<'EOF'
set -eu
root=$1
suffix=$2
chmod 644 "$root/bin/progon-server.pyz$suffix" "$root/dist/progon.pyz$suffix"
chmod 600 "$root/server.toml$suffix"
mv -f "$root/server.toml$suffix" "$root/server.toml"
mv -f "$root/dist/progon.pyz$suffix" "$root/dist/progon.pyz"
mv -f "$root/bin/progon-server.pyz$suffix" "$root/bin/progon-server.pyz"
python3 "$root/bin/progon-server.pyz" hello --protocol 1
python3 "$root/bin/progon-server.pyz" status --protocol 1 --owner progon-install
EOF
