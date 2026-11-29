#!/bin/sh
# Rolling update of a pool of VMs (docs/install.md §7): one VM at a time is drained, emptied, installed, checked and
# undrained, so clients keep the other VMs meanwhile.
#
# Usage: scripts/rollout.sh [--wait SECONDS] [--poll SECONDS] [--resume TOKEN] [--client-pyz FILE] \
#            [--server-pyz FILE] ROOT HOST SERVER_TOML [HOST SERVER_TOML]...
#   ROOT          the root on every VM (one path for the pool, as `vm.root` of the clients)
#   HOST          ssh destination of a VM, as for install.sh
#   SERVER_TOML   local server.toml of that VM
#   --wait        the longest wait for a VM to have no run under way or about to start; default 3600
#   --poll        seconds between two `drain --status` of a VM; default 30
#   --resume      the owner token a stopped walk printed: the walk takes over that walk's drain of the first VM
#   --client-pyz  default: client/dist/progon.pyz of this checkout
#   --server-pyz  default: progon-server.pyz next to this script, else dist/ of this checkout (as install.sh)
#
# Each walk drains with an owner token of its own (`drain --owner`, docs/install.md §7): only that token lifts the
# drain (`undrain --owner`), so the walk never lifts or takes over a drain it did not set. Before anything changes,
# every VM must answer `drain --status` with drain owners (a server older than this script does not: install it
# once with install.sh) and must not be drained, except the first VM drained by the walk that --resume names.
# For each VM in the order given: a VM with a running grant whose lease (by the VM's clock) ends after --wait is
# skipped at once, not drained; else `drain --owner` (reason "rolling update"; another drain that appeared meanwhile
# stops the walk, nothing changed); `drain --status` every --poll seconds until no grant has a run under way or about
# to start (`running`, `offered`; a finished one, `exited` with its results not fetched yet, keeps only files under
# runs/ and is not waited for), printing those grants on the first poll and again only when their ids or states
# change; an empty answer counts only when it arrives within --wait (with --wait 0: the first answer after the
# drain, the check of a VM already empty; no poll is made in the last second of --wait). Then install.sh with the VM's SERVER_TOML and both pyz; `hello` must name
# the versions of these pyz and `status` must answer; then `undrain --owner`. At most one VM is drained by a walk at
# a time. Past --wait the walk lifts its drain, the VM is skipped and the walk goes on; INT or TERM while it waits
# lifts its drain too and ends the walk (neither a second signal nor Ctrl+C to the process group cuts the undrain
# short; a script started in the background without job control may ignore INT: send TERM). INT or TERM from the
# install on lets the step under way end, then stops the walk with that VM drained. On any other failure after the
# drain the walk stops, that VM stays drained by the walk, and the script prints its token for --resume and the
# undrain command. Needs ssh, scp and python3 3.11+ locally; the ssh environment (agent socket) is the caller's.
#
# While a walk runs, do not lift its drain with `undrain --force` and do not start a second walk with its
# --resume token: the walk checks that its VM is empty and then installs, and between that check and the end of the
# install nothing on the VM holds the install back from new grants but the drain itself. A lifted drain, or a second
# walk that finishes and undrains first, admits new grants while files are replaced. A server-side lock of the
# install, taken with the drain's owner and held to its checks, is planned to close that window.
# Exit: 0 every VM updated, 1 a VM skipped, or stopped (a VM may stay drained by the walk), 2 usage.
set -eu

usage() {
    echo "usage: $0 [--wait SECONDS] [--poll SECONDS] [--resume TOKEN] [--client-pyz FILE] [--server-pyz FILE]" \
        "ROOT HOST SERVER_TOML [HOST SERVER_TOML]..." >&2
    exit 2
}

scripts=$(cd "$(dirname "$0")" && pwd)
here=$(cd "$scripts/.." && pwd)
wait_seconds=3600
poll_seconds=30
resume=
client_pyz=$here/../client/dist/progon.pyz
if [ -f "$scripts/progon-server.pyz" ]; then
    server_pyz=$scripts/progon-server.pyz
else
    server_pyz=$here/dist/progon-server.pyz
fi

while [ $# -gt 0 ]; do
    case "$1" in
        --wait|--poll|--resume|--client-pyz|--server-pyz)
            [ $# -ge 2 ] || usage
            case "$1" in
                --wait) wait_seconds=$2 ;;
                --poll) poll_seconds=$2 ;;
                --resume) resume=$2 ;;
                --client-pyz) client_pyz=$2 ;;
                --server-pyz) server_pyz=$2 ;;
            esac
            shift 2 ;;
        --) shift; break ;;
        -*) usage ;;
        *) break ;;
    esac
done
# decimal NUMBER: NUMBER of whole seconds without leading zeros (shell arithmetic would read `010` as octal 8, and
# `08` not at all); exit 2 for anything else or more than 9 digits.
decimal() {
    case "$1" in
        ''|*[!0-9]*) echo "--wait and --poll take whole seconds: $1" >&2; exit 2 ;;
    esac
    digits=$(printf '%s\n' "$1" | sed 's/^0*//')
    [ ${#digits} -le 9 ] || { echo "--wait and --poll take at most 999999999 seconds: $1" >&2; exit 2; }
    printf '%s\n' "${digits:-0}"
}
wait_seconds=$(decimal "$wait_seconds") || exit 2
poll_seconds=$(decimal "$poll_seconds") || exit 2
case "$resume" in
    '') ;;
    *[!A-Za-z0-9._-]*) echo "--resume takes the token a stopped walk printed: $resume" >&2; exit 2 ;;
esac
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

# field NAME: one field of the JSON document on stdin (null and false as such, a list as its length, `missing`
# when the document has no such field).
field() {
    python3 -c 'import json, sys
try:
    document = json.loads(sys.stdin.read().strip().splitlines()[-1])
    value = document.get(sys.argv[1], "missing")
except (ValueError, IndexError, AttributeError):
    value = "unreadable"
print("null" if value is None else str(value).lower() if isinstance(value, bool) else
      len(value) if isinstance(value, list) else value)' "$1"
}

# code: the error code of a refused command's JSON document on stdin (`drain_owned`, ...); empty for anything else.
code() {
    python3 -c 'import json, sys
try:
    error = json.loads(sys.stdin.read().strip().splitlines()[-1]).get("error") or {}
except (ValueError, IndexError, AttributeError):
    error = {}
print(error.get("code") or "" if isinstance(error, dict) else "")'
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
# from now, by the VM's own clock (`lease_remaining_seconds`), one per line; none: no line. A lease ends at the
# latest at the run's timeout_seconds plus the server's lease grace, so such a run may still be going when the wait
# would end. A grant without a lease (not started) is not one.
outlasting() {
    python3 -c 'import json, sys
document = json.loads(sys.stdin.read().strip().splitlines()[-1])
for grant in document.get("grants") or []:
    left = grant.get("lease_remaining_seconds")
    if grant.get("state") == "running" and isinstance(left, int) and not isinstance(left, bool) \
            and left > int(sys.argv[1]):
        print("  %s task=%s state=running lease ends in %d s" % (grant.get("grant_id"), grant.get("task"), left))' "$1"
}

now() {
    python3 -c 'import time; print(int(time.monotonic() * 1000))'  # milliseconds, one clock unaffected by clock changes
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

# The owner token of this walk: the one --resume names, else a new one.
token=${resume:-rollout-$(python3 -c 'import secrets; print(secrets.token_hex(8))')}

# ours ANSWER: whether a `drain --status` answer shows the drain of this walk (its owner token).
ours() {
    [ "$(printf '%s\n' "$1" | field draining)" = true ] && [ "$(printf '%s\n' "$1" | field owner)" = "$token" ]
}

# before HOST WHY: a stop before this walk drained HOST: nothing changed on it, the VMs after it are not touched.
before() {
    echo "rollout stopped at $1 before draining it: $2; nothing changed on it, the VMs after it are not touched" >&2
    exit 1
}

# stop HOST WHY: a stop while HOST is (or may be) drained by this walk: it stays so, with how to go on.
stop() {
    echo "rollout stopped at $1: $2" >&2
    echo "$1 stays drained by this walk (owner $token): resume with --resume $token (listing $1 first), or lift it:" \
        "ssh $(ssh_host "$1") $server undrain --owner $token --protocol 1" >&2
    exit 1
}

# unsure HOST WHY: the drain request failed with no answer: whether the server wrote it is not known.
unsure() {
    echo "rollout stopped at $1: $2" >&2
    echo "the drain may or may not have been written: when \`drain --status\` on $1 names owner $token, resume with" \
        "--resume $token (listing $1 first) or lift it: ssh $(ssh_host "$1") $server undrain --owner $token --protocol 1;" \
        "otherwise nothing changed on it" >&2
    exit 1
}

# lifted HOST WHY: the drain of this walk is gone or not its own; the walk stops and leaves the drain state as it is.
lifted() {
    echo "rollout stopped at $1: $2; its drain state is left as it is" >&2
    exit 1
}

# release HOST: lift the drain of this walk on HOST (`undrain --owner`, checked by the server under its lock).
# Returns 0 lifted, 1 the undrain failed (HOST may stay drained by this walk), 2 the drain is not this walk's (another
# owner's: refused and left; or none any more: someone lifted it).
release() {
    # INT and TERM ignored in the ssh of the undrain (an ignored signal stays ignored across exec): Ctrl+C reaches the
    # whole process group, and must not stop the undrain half way; the walk notes the signal itself.
    if released=$(trap '' INT TERM; remote "$1" undrain --owner "$token"); then
        [ "$(printf '%s\n' "$released" | field was_draining)" = true ] || return 2
        return 0
    fi
    [ "$(printf '%s\n' "$released" | code)" = drain_owned ] && return 2
    echo "$1: undrain failed: $released" >&2
    return 1
}

# interrupted: INT or TERM while the walk waits for a drained VM's grants: its drain is lifted, the walk ends. Further
# signals are ignored meanwhile, so that they do not cut the undrain short.
interrupted() {
    trap '' INT TERM
    if [ -n "$sleeper" ]; then
        kill "$sleeper" 2>/dev/null || :
    fi
    echo "rollout interrupted at $host while it waited for its grants" >&2
    outcome=0
    release "$host" || outcome=$?
    case "$outcome" in
        0) echo "$host: its drain is lifted, nothing installed" >&2; exit 1 ;;
        2) lifted "$host" "interrupted; its drain was not this walk's any more" ;;
        *) stop "$host" "interrupted; the undrain failed" ;;
    esac
}

# Before anything changes: every VM speaks drain owners and is not drained, except the first one when it is drained
# by the walk --resume names.
first=1
resumed=0  # the first VM is drained by the walk resumed: taken as it is, without the lease check
index=0
for argument in "$@"; do
    index=$((index + 1))
    [ $((index % 2)) -eq 1 ] || continue
    answer=$(remote "$argument" drain --status) \
        || { echo "drain --status of $argument failed: $answer" >&2; exit 1; }
    if [ "$(printf '%s\n' "$answer" | field owner)" = missing ]; then
        echo "$argument runs a progon-server without drain owners: update it once with install.sh, then run the walk" >&2
        exit 1
    fi
    if [ "$(printf '%s\n' "$answer" | field draining)" = true ]; then
        if [ "$first" = 1 ] && [ -n "$resume" ] && ours "$answer"; then
            resumed=1
        else
            echo "$argument is drained already (owner $(printf '%s\n' "$answer" | field owner), reason" \
                "$(printf '%s\n' "$answer" | field reason)): nothing changed; a walk resumes only with the --resume" \
                "token it printed, listing that VM first" >&2
            exit 1
        fi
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
        answer=$(remote "$host" drain --status) || before "$host" "drain --status failed: $answer"
        [ "$(printf '%s\n' "$answer" | field draining)" = false ] \
            || before "$host" "it was drained meanwhile (owner $(printf '%s\n' "$answer" | field owner))"
        long=$(printf '%s\n' "$answer" | outlasting "$wait_seconds") || before "$host" "drain --status failed: $answer"
        if [ -n "$long" ]; then
            echo "$host: skipped, not drained: running grant(s) whose lease ends after the --wait of ${wait_seconds} s:" >&2
            printf '%s\n' "$long" >&2
            skipped="$skipped $host"
            continue
        fi
    fi
    resumed=0

    deadline=$(( $(now) + wait_seconds * 1000 ))  # in ms; the drain's own gc pass counts too
    trap interrupted INT TERM
    if ! answer=$(remote "$host" drain --reason "'rolling update'" --owner "$token"); then
        [ "$(printf '%s\n' "$answer" | code)" = drain_owned ] \
            && before "$host" "another drain holds it since the check: $answer"
        unsure "$host" "drain failed: $answer"
    fi
    ours "$answer" || stop "$host" "drain failed: $answer"
    echo "$host: drained"

    shown=  # the `set` line of the grants last printed for this VM: the list is printed again only when it changes
    expired=0
    polls=0
    while :; do
        # the time the answer arrived, taken as the ssh ends, before the answer is read: its first line
        polled=$(answer=$(remote "$host" drain --status) || { printf '%s\n' "$answer"; exit 1; }
                 now; printf '%s\n' "$answer") || stop "$host" "drain --status failed: $polled"
        arrived=$(printf '%s\n' "$polled" | sed -n 1p)
        answer=$(printf '%s\n' "$polled" | sed 1d)
        polls=$((polls + 1))
        ours "$answer" || lifted "$host" "the drain of this walk is gone (lifted with --force); nothing installed"
        grants=$(printf '%s\n' "$answer" | busy) || stop "$host" "drain --status failed: $answer"
        waiting=$(printf '%s\n' "$grants" | grep -c '^  ' || :)
        other=$(printf '%s\n' "$grants" | sed -n 's/^other //p')
        left=$(( deadline - arrived ))  # ms
        if [ "$waiting" -eq 0 ]; then
            # an empty VM counts when the answer came within --wait; with --wait 0, the first answer after the drain
            # is the check of a VM that is already empty
            if [ "$left" -ge 0 ] || { [ "$wait_seconds" -eq 0 ] && [ "$polls" -eq 1 ]; }; then
                break
            fi
            expired=1
            why="no answer within ${wait_seconds} s showed it empty (it was empty $(( -left )) ms after)"
            break
        fi
        awaited=$(printf '%s\n' "$grants" | sed -n 's/^set //p')
        if [ "$awaited" != "$shown" ]; then
            echo "$host: waiting for $waiting grant(s) with a run under way or about to start:"
            printf '%s\n' "$grants" | grep '^  '
            shown=$awaited
        fi
        if [ "$left" -lt 1000 ]; then
            # no poll in the last second of --wait: its answer would come too late to count
            expired=1
            why="grants with a run remain after ${wait_seconds} s (listed above)"
            break
        fi
        # whole seconds, never past the deadline and a second left for the next poll's answer; in the background, so
        # that INT or TERM ends the wait at once; off the output, which it must not hold open
        nap=$(( left / 1000 - 1 ))
        sleep "$(( nap < poll_seconds ? nap : poll_seconds ))" </dev/null >/dev/null 2>&1 &
        sleeper=$!
        wait "$sleeper" || :
        sleeper=
    done
    if [ "$expired" = 1 ]; then
        signalled=0
        trap 'signalled=1' INT TERM  # a signal now ends the walk after the undrain, never in the middle of it
        echo "$host: skipped: $why" >&2
        outcome=0
        release "$host" || outcome=$?
        trap - INT TERM
        case "$outcome" in
            0) echo "$host: its drain is lifted, nothing installed" >&2 ;;
            2) lifted "$host" "its drain was not this walk's any more when it was to be lifted" ;;
            *) stop "$host" "its drain could not be lifted" ;;
        esac
        [ "$signalled" = 0 ] || { echo "rollout interrupted after $host" >&2; exit 1; }
        skipped="$skipped $host"
        continue
    fi
    # From here the VM stays drained by the walk on any stop: INT or TERM lets the step under way end (install.sh
    # is not cut short when only this script gets the signal), then the walk stops with how to go on.
    signalled=0
    trap 'signalled=1' INT TERM
    if [ "$other" -gt 0 ]; then
        echo "$host: no run under way ($other finished grant(s) not waited for: their files stay)"
    else
        echo "$host: no live grant"
    fi

    [ "$signalled" = 0 ] || stop "$host" "interrupted before the install; nothing installed"
    installed=0
    sh "$scripts/install.sh" "$host" "$root" "$server_toml" "$client_pyz" "$server_pyz" && installed=1
    [ "$signalled" = 0 ] || stop "$host" "interrupted during the install (install.sh $(
        [ "$installed" = 1 ] && echo "ended: the new files may be in place" || echo "failed or was stopped");
        nothing checked)"
    [ "$installed" = 1 ] || stop "$host" "install.sh failed"

    answer=$(remote "$host" hello) || stop "$host" "hello failed: $answer"
    found="$(printf '%s\n' "$answer" | field server_version) $(printf '%s\n' "$answer" | field client_version)"
    [ "$found" = "$expected" ] || stop "$host" "hello names $found, expected $expected"
    [ "$signalled" = 0 ] || stop "$host" "interrupted after the install and hello; status not checked, not undrained"
    answer=$(remote "$host" status --owner progon-rollout) || stop "$host" "status failed: $answer"
    [ "$(printf '%s\n' "$answer" | field ok)" = true ] || stop "$host" "status failed: $answer"
    [ "$signalled" = 0 ] || stop "$host" "interrupted after the install; the checks passed, it is not undrained"

    outcome=0
    release "$host" || outcome=$?
    trap - INT TERM
    case "$outcome" in
        0) echo "$host: updated to $expected, undrained" ;;
        2) lifted "$host" "installed, but its drain was not this walk's any more when it was to be lifted" ;;
        *) stop "$host" "installed, but the undrain failed" ;;
    esac
    [ "$signalled" = 0 ] || { echo "rollout interrupted after $host was updated and undrained" >&2; exit 1; }
done
if [ -n "$skipped" ]; then
    echo "rollout done except the skipped VM(s):$skipped (not updated; none of them is drained by this walk)" >&2
    exit 1
fi
echo "rollout done"
