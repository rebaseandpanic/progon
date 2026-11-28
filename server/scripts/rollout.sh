#!/bin/sh
# Rolling update of a pool of VMs (docs/install.md §7): one VM at a time is drained, emptied, installed, checked and
# undrained, so clients keep the other VMs meanwhile.
#
# Usage: scripts/rollout.sh [--wait SECONDS] [--poll SECONDS] [--client-pyz FILE] [--server-pyz FILE] \
#            ROOT HOST SERVER_TOML [HOST SERVER_TOML]...
#   ROOT          the root on every VM (one path for the pool, as `vm.root` of the clients)
#   HOST          ssh destination of a VM, as for install.sh
#   SERVER_TOML   local server.toml of that VM
#   --wait        the longest wait for a VM to have no run under way or about to start; default 3600
#   --poll        seconds between two `drain --status` of a VM; default 30
#   --client-pyz  default: client/dist/progon.pyz of this checkout
#   --server-pyz  default: progon-server.pyz next to this script, else dist/ of this checkout (as install.sh)
#
# For each VM in the order given: a VM with a running grant whose lease ends after --wait from now is skipped at once,
# not drained; else `drain` (reason "rolling update"); `drain --status` every --poll seconds until no
# grant has a run under way or about to start (state `running` or `offered`; a finished one, `exited` with its results
# not fetched yet, keeps only files under runs/ and is not waited for), printing the grants it waits for on the first
# poll and again only when their ids or states change; install.sh with the VM's SERVER_TOML and both pyz; `hello` must name the versions of these pyz and `status`
# must answer; then `undrain`. At most one VM is drained at a time. When the grants remain past --wait, or INT or TERM
# comes while the script waits for them, it lifts its own drain (still reason "rolling update"; another drain is left
# as it is): past --wait the VM is skipped and the walk goes on, a signal ends the walk. On any other failure the walk
# stops and that VM stays drained (the script prints how to undrain it); the VMs after it are not touched. A VM drained before the walk is
# accepted only first in the list (to resume a stopped walk): another one stops the script before it changes
# anything. One operator updates a pool at a time: before the install and before the undrain the script checks that
# the drain it set (reason "rolling update") still holds, and stops when it was lifted or replaced. Needs ssh, scp and python3 3.11+ locally; the ssh environment (agent socket) is the caller's.
# Exit: 0 every VM updated, 1 a VM skipped, or stopped (a VM may stay drained), 2 usage.
set -eu

usage() {
    echo "usage: $0 [--wait SECONDS] [--poll SECONDS] [--client-pyz FILE] [--server-pyz FILE]" \
        "ROOT HOST SERVER_TOML [HOST SERVER_TOML]..." >&2
    exit 2
}

scripts=$(cd "$(dirname "$0")" && pwd)
here=$(cd "$scripts/.." && pwd)
wait_seconds=3600
poll_seconds=30
client_pyz=$here/../client/dist/progon.pyz
if [ -f "$scripts/progon-server.pyz" ]; then
    server_pyz=$scripts/progon-server.pyz
else
    server_pyz=$here/dist/progon-server.pyz
fi

while [ $# -gt 0 ]; do
    case "$1" in
        --wait|--poll|--client-pyz|--server-pyz)
            [ $# -ge 2 ] || usage
            case "$1" in
                --wait) wait_seconds=$2 ;;
                --poll) poll_seconds=$2 ;;
                --client-pyz) client_pyz=$2 ;;
                --server-pyz) server_pyz=$2 ;;
            esac
            shift 2 ;;
        --) shift; break ;;
        -*) usage ;;
        *) break ;;
    esac
done
for number in "$wait_seconds" "$poll_seconds"; do
    case "$number" in
        ''|*[!0-9]*) echo "--wait and --poll take whole seconds: $number" >&2; exit 2 ;;
    esac
done
if [ $# -lt 3 ] || [ $(( ($# - 1) % 2 )) -ne 0 ]; then
    usage
fi
root=${1%/}
shift
case "$root" in
    /*) ;;
    *) echo "ROOT must be an absolute path: $root" >&2; exit 2 ;;
esac
case "$root" in
    *[!A-Za-z0-9._/-]*) echo "ROOT may hold only letters, digits and ._/-: $root" >&2; exit 2 ;;
esac
for file in "$client_pyz" "$server_pyz"; do
    if [ ! -f "$file" ]; then
        echo "missing file: $file (build the pyz with client/scripts/build-pyz.sh and server/scripts/build-pyz.sh," \
            "or pass it)" >&2
        exit 2
    fi
done
index=0
for argument in "$@"; do
    index=$((index + 1))
    if [ $((index % 2)) -eq 1 ]; then
        case "$argument" in
            -*|'') echo "HOST must not be empty or start with -: $argument" >&2; exit 2 ;;
        esac
    elif [ ! -f "$argument" ]; then
        echo "missing file: $argument" >&2
        exit 2
    fi
done

server="python3 $root/bin/progon-server.pyz"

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
if [ ! -r "$scripts/install.sh" ]; then
    echo "missing $scripts/install.sh: rollout.sh runs the install.sh next to it" >&2
    exit 2
fi
# The versions `hello` must report once the pyz are installed.
expected=$(check_pyz "$server_pyz" "$client_pyz") || exit 2
# Every server.toml, checked as the server about to be installed reads it, before the first VM is drained.
index=0
for argument in "$@"; do
    index=$((index + 1))
    [ $((index % 2)) -eq 0 ] || continue
    PYTHONPATH=$server_pyz python3 -P - "$argument" <<'EOF' || exit 2
import sys, tomllib
from progon_server import config
from progon_server.errors import ProgonError
try:
    with open(sys.argv[1], "rb") as handle:
        config.parse(tomllib.load(handle), sys.argv[1])
except (OSError, tomllib.TOMLDecodeError) as exc:
    sys.exit("%s is not valid TOML: %s" % (sys.argv[1], exc))
except ProgonError as exc:
    sys.exit(exc.message)
EOF
done

# field NAME: one field of the JSON document on stdin (null and false as such, a list as its length).
field() {
    python3 -c 'import json, sys
try:
    value = json.loads(sys.stdin.read().strip().splitlines()[-1]).get(sys.argv[1])
except (ValueError, IndexError, AttributeError):
    value = "unreadable"
print("null" if value is None else str(value).lower() if isinstance(value, bool) else
      len(value) if isinstance(value, list) else value)' "$1"
}

# busy: the grants of a `drain --status` document on stdin that the install waits for, one per line (none: no
# line), followed by a line `other N` with the count of grants it does not wait for and a line `set ...`: the
# (grant id, state) pairs of the awaited grants, sorted, so that two answers with the same grants in the same
# states give the same line whatever their order and deadlines. It waits for a grant whose run is under way or may
# still start (`running`, `offered`); a finished run (`exited`: its results not fetched yet; or released or expired
# with a cleanup pending) has no running container and keeps only files under runs/, which an install does not touch.
busy() {
    python3 -c 'import json, sys
document = json.loads(sys.stdin.read().strip().splitlines()[-1])
other = 0
awaited = []
for grant in document.get("grants") or []:
    if grant.get("state") in ("running", "offered"):
        print("  %s task=%s state=%s deadline=%s" % (grant.get("grant_id"), grant.get("task"), grant.get("state"),
              grant.get("deadline")))
        awaited.append("%s:%s" % (grant.get("grant_id"), grant.get("state")))
    else:
        other += 1
print("other %d" % other)
print("set %s" % " ".join(sorted(awaited)))'
}

# outlasting SECONDS: the running grants of a `drain --status` document on stdin whose lease ends more than SECONDS
# from now (this machine's clock), one per line; none: no line. A lease ends at the latest at the run's
# timeout_seconds plus the server's lease grace, so such a run may still be going when the wait would end.
outlasting() {
    python3 -c 'import datetime, json, sys
document = json.loads(sys.stdin.read().strip().splitlines()[-1])
limit = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=int(sys.argv[1]))
for grant in document.get("grants") or []:
    if grant.get("state") != "running" or not isinstance(grant.get("deadline"), str):
        continue
    try:
        deadline = datetime.datetime.fromisoformat(grant["deadline"].replace("Z", "+00:00"))
    except ValueError:
        continue
    if deadline > limit:
        print("  %s task=%s state=running deadline=%s" % (grant.get("grant_id"), grant.get("task"), grant["deadline"]))' "$1"
}

now() {
    python3 -c 'import time; print(int(time.monotonic()))'  # one clock for the host, unaffected by clock changes
}

# ssh_host HOST: HOST as ssh takes it: an IPv6 address bare (`user@[2001:db8::10]` -> `user@2001:db8::10`);
# install.sh gets HOST as given and makes the scp form itself.
ssh_host() {
    user_part=
    address=$1
    case "$1" in
        *@*) user_part="${1%@*}@"; address=${1##*@} ;;
    esac
    case "$address" in
        \[*\]) address=${address#[}; address=${address%]} ;;
    esac
    printf '%s\n' "$user_part$address"
}

remote() {
    target=$(ssh_host "$1")
    shift
    ssh -o BatchMode=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=4 "$target" "$server $* --protocol 1"
}

# ours ANSWER: whether a `drain --status` answer shows the drain this rollout set (not lifted, not replaced).
ours() {
    [ "$(printf '%s\n' "$1" | field draining)" = true ] && [ "$(printf '%s\n' "$1" | field reason)" = "rolling update" ]
}

stop() {
    echo "rollout stopped at $1: $2" >&2
    echo "$1 stays drained; undrain it with: ssh $(ssh_host "$1") $server undrain --protocol 1" >&2
    exit 1
}

# lifted HOST WHY: the drain of this rollout is gone; the script stops and leaves the drain state to whoever changed it.
lifted() {
    echo "rollout stopped at $1: $2; its drain state is left as it is" >&2
    exit 1
}

# release HOST: lift the drain of this rollout on HOST when it still holds (reason "rolling update"); another drain,
# or none, is left as it is. Prints what it did; returns 0 undrained, 1 the undrain failed (HOST stays drained), 2 the
# drain is not this rollout's any more.
release() {
    released=$(remote "$1" drain --status) || { echo "$1: drain --status failed, it may stay drained: $released" >&2
                                              return 1; }
    if ! ours "$released"; then
        echo "$1: its drain is not this rollout's any more; left as it is" >&2
        return 2
    fi
    released=$(remote "$1" undrain) && [ "$(printf '%s\n' "$released" | field draining)" = false ] || {
        echo "$1: undrain failed, it stays drained; undrain it with: ssh $(ssh_host "$1") $server undrain --protocol 1" >&2
        return 1
    }
    echo "$1: undrained, nothing installed" >&2
}

# interrupted: INT or TERM while the script waits for a drained VM's grants: its drain is lifted, the walk ends.
interrupted() {
    trap - INT TERM
    if [ -n "$sleeper" ]; then
        kill "$sleeper" 2>/dev/null || :
    fi
    echo "rollout interrupted at $host while it waited for its grants" >&2
    release "$host" || :
    exit 1
}

# Before anything changes: only the first VM may be drained already.
first=1
resumed=0  # the first VM was drained before the walk: it is taken as it is, without the check of its leases
index=0
for argument in "$@"; do
    index=$((index + 1))
    [ $((index % 2)) -eq 1 ] || continue
    answer=$(remote "$argument" status --owner progon-rollout) \
        || { echo "status of $argument failed: $answer" >&2; exit 1; }
    if [ "$(printf '%s\n' "$answer" | field ok)" != true ]; then
        echo "status of $argument failed: $answer" >&2
        exit 1
    fi
    if [ "$first" = 0 ] && [ "$(printf '%s\n' "$answer" | field draining)" != null ]; then
        echo "$argument is drained already: undrain it, or list it first to resume with it" >&2
        exit 1
    fi
    if [ "$first" = 1 ] && [ "$(printf '%s\n' "$answer" | field draining)" != null ]; then
        resumed=1
    fi
    first=0
done

skipped=
sleeper=
while [ $# -gt 0 ]; do
    host=$1
    server_toml=$2
    shift 2

    if [ "$resumed" = 0 ]; then
        answer=$(remote "$host" drain --status) || stop "$host" "drain --status failed: $answer"
        long=$(printf '%s\n' "$answer" | outlasting "$wait_seconds") || stop "$host" "drain --status failed: $answer"
        if [ -n "$long" ]; then
            echo "$host: skipped, not drained: running grant(s) whose lease ends after the --wait of ${wait_seconds} s:" >&2
            printf '%s\n' "$long" >&2
            skipped="$skipped $host"
            continue
        fi
    fi
    resumed=0

    deadline=$(( $(now) + wait_seconds ))  # the drain's own gc pass counts too
    trap interrupted INT TERM
    answer=$(remote "$host" drain --reason "'rolling update'") || stop "$host" "drain failed: $answer"
    [ "$(printf '%s\n' "$answer" | field draining)" = true ] || stop "$host" "drain failed: $answer"
    echo "$host: drained"

    shown=  # the `set` line of the grants last printed for this VM: the list is printed again only when it changes
    expired=0
    while :; do
        answer=$(remote "$host" drain --status) || stop "$host" "drain --status failed: $answer"
        ours "$answer" || lifted "$host" "the drain of this rollout is gone (undrained or replaced); nothing installed"
        grants=$(printf '%s\n' "$answer" | busy) || stop "$host" "drain --status failed: $answer"
        waiting=$(printf '%s\n' "$grants" | grep -c '^  ' || :)
        other=$(printf '%s\n' "$grants" | sed -n 's/^other //p')
        [ "$waiting" -eq 0 ] && break
        awaited=$(printf '%s\n' "$grants" | sed -n 's/^set //p')
        if [ "$awaited" != "$shown" ]; then
            echo "$host: waiting for $waiting grant(s) with a run under way or about to start:"
            printf '%s\n' "$grants" | grep '^  '
            shown=$awaited
        fi
        left=$(( deadline - $(now) ))
        if [ "$left" -le 0 ]; then
            expired=1
            break
        fi
        # in the background, so that INT or TERM ends the wait at once; off the output, which it must not hold open
        sleep "$(( left < poll_seconds ? left : poll_seconds ))" </dev/null >/dev/null 2>&1 &
        sleeper=$!
        wait "$sleeper" || :
        sleeper=
    done
    if [ "$expired" = 1 ]; then
        trap - INT TERM
        echo "$host: skipped: grants with a run remain after ${wait_seconds} s (listed above)" >&2
        lifted_code=0
        release "$host" || lifted_code=$?
        case "$lifted_code" in
            0) skipped="$skipped $host"; continue ;;
            2) lifted "$host" "the drain of this rollout was lifted or replaced while it waited" ;;
            *) exit 1 ;;  # release printed the undrain command
        esac
    fi
    trap - INT TERM
    if [ "$other" -gt 0 ]; then
        echo "$host: no run under way ($other finished grant(s) not waited for: their files stay)"
    else
        echo "$host: no live grant"
    fi

    sh "$scripts/install.sh" "$host" "$root" "$server_toml" "$client_pyz" "$server_pyz" \
        || stop "$host" "install.sh failed"

    answer=$(remote "$host" hello) || stop "$host" "hello failed: $answer"
    found="$(printf '%s\n' "$answer" | field server_version) $(printf '%s\n' "$answer" | field client_version)"
    [ "$found" = "$expected" ] || stop "$host" "hello names $found, expected $expected"
    answer=$(remote "$host" status --owner progon-rollout) || stop "$host" "status failed: $answer"
    [ "$(printf '%s\n' "$answer" | field ok)" = true ] || stop "$host" "status failed: $answer"

    answer=$(remote "$host" drain --status) || stop "$host" "drain --status failed: $answer"
    ours "$answer" || lifted "$host" "the drain of this rollout is gone after the install (undrained or replaced)"
    answer=$(remote "$host" undrain) || stop "$host" "undrain failed: $answer"
    [ "$(printf '%s\n' "$answer" | field draining)" = false ] || stop "$host" "undrain failed: $answer"
    echo "$host: updated to $expected, undrained"
done
if [ -n "$skipped" ]; then
    echo "rollout done except the skipped VM(s):$skipped (not updated; none of them is drained by this rollout)" >&2
    exit 1
fi
echo "rollout done"
