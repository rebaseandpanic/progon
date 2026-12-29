"""The runner entry script, generated per run.

The script is plain POSIX sh with `set -u` and no bash, zsh or GNU-only
features. It records each stage in `progon/stages.tsv` under /work/results:
`stage<TAB>start|ok|fail|done|stopped|skipped<TAB>detail<TAB>epoch-seconds`.
The detail is the exit code for a finished stage or a reason for a skipped one.
The current stage is in `progon/phase.txt`. `progon/activity.txt` holds one line on what the
current stage is doing (the last line of its log while a step runs, or the
state of a fixture's readiness wait); it is emptied when a stage begins. `progon/memory.tsv` is the journal of the
runner's cgroup memory (MEMORY_LINES), `progon/cpu.tsv` the journal of its CPU (CPU_LINES). Fixtures are started
through the grant's Docker broker and removed on exit, failure and interruption.
"""

import shlex
from pathlib import Path

from . import errors, since, state
from .adapters.base import LOOP_LINES, TestContext, loop_log, loop_output
from .profile import BUILDKIT_ENV, RUNNER_PREFIXES, RUNNER_VARIABLES

RESULTS = "/work/results"
PROGON_RESULTS = RESULTS + "/progon"
SCRATCH = "/work/.progon"
REPO = "/work/repo"
# The broker's tools (its docker CLI, the compose plugin, the build transport): the server puts them first on the
# run container's PATH (protocol §3).
TOOLS = "/work/.progon-tools"
SCRIPT_DIR = ".progon-run"  # inside the snapshot, i.e. /work/repo/.progon-run
SCRIPT_NAME = "run.sh"
SINCE_PATCH = "since.patch"  # in SCRIPT_DIR, with --since for a tool that sets needs_patch
STAGE_FAILED_EXIT = 90
PHASE_DONE = "done"  # the last line of progon/phase.txt once the script reached its end, after every stage
# The status of the stages.tsv row the runner writes when a TERM or INT stops it, with the exit it ends with.
STAGE_STOPPED = "stopped"
BASELINE_DIAGNOSTIC = "baseline-diagnostic"
COMPARISON_DIAGNOSTIC = "baseline-comparison-diagnostic"
# The runner's cgroup v2 (cgroupns: its own cgroup is the root of the mount) and the journal of its memory.
CGROUP = "/sys/fs/cgroup"
# The runner's cgroup as /proc names it: `0::/` when the mount above is its own cgroup (a private cgroup namespace).
PROC_CGROUP = "/proc/self/cgroup"
MEMORY_FILE = "memory.tsv"  # in progon/
MEMORY_PERIOD_SECONDS = 2  # the monitor's period (docs/research T002 (d): a reading costs about 1 ms)
CPU_FILE = "cpu.tsv"  # in progon/
# The host's CPU pressure (PSI): /proc/pressure is not namespaced, so a container reads the whole VM's there.
HOST_PSI = "/proc/pressure/cpu"

# `progon_tool STATUS PHASE CMD...`: CMD as the process progon starts for a tool, returning what `$?` would (its exit
# code, or 128+N when signal N ended it), and appending to the file STATUS the line `PHASE<TAB>KIND<TAB>VALUE<TAB>epoch`:
# `exit <code>` or `signal <N>` from its raw wait status, or `unknown -` when that cannot be read (no /proc). The raw
# status is the exit_code field (52) of /proc/<pid>/stat while the process is a zombie: CMD runs as the child of a
# holder that never reaps it (a subshell that execs `sleep`). The child waits at a gate before it execs CMD and the gate
# opens only once the holder is `sleep`, so no shell reaps it before it is read (a shell that waits for any other
# command would). The holder is then killed and the zombie goes to PID 1, the runner, which reaps it. 128+N alone never
# says "signal": `exit 137` stays `exit 137` (docs/research T002 (a)).
#
# The gate is the file STATUS.go holding the holder's pid; the child waits for it while its parent is that holder and
# exits as soon as it is not (the holder died, or was killed because the start did not come through). So a child that
# never got through the gate ends by itself, whoever ends the holder: no process of a failed start keeps the
# descriptors of a pipeline it was started in.
#
# Through the gate the tool's process sets its oom_score_adj to TOOL_OOM_SCORE_ADJ, which every process it starts
# inherits (raising it needs no privilege): when the run's memory is exhausted the kernel kills one of the tool's
# processes, the largest (a mutant that grows), never the runner, its watchers or its collection, so the run goes on
# and its results are taken. Where it cannot be written the tool starts all the same.
PROGON_TOOL_START_POLLS = 600  # looks, 0.05 s apart, for the tool's process to be ready: about 30 s at most
TOOL_OOM_SCORE_ADJ = 1000  # the most: the tool's processes go before any other process of the run
PROGON_TOOL_GATE = (
    'f=$1; h=$2; shift 2; while :; do'
    ' { read -r s < /proc/$$/stat; } 2>/dev/null || exit 125; s=${s##*) }; s=${s#* };'
    ' [ "${s%% *}" = "$h" ] || exit 125;'
    ' if { read -r g < "$f.go"; } 2>/dev/null && [ "$g" = "$h" ]; then'
    ' { echo ' + str(TOOL_OOM_SCORE_ADJ) + ' > /proc/self/oom_score_adj; } 2>/dev/null; exec "$@"; fi;'
    ' sleep 0.05; done'
)
PROGON_TOOL = [
    "progon_state() {",
    "  progon_s=",
    '  { read -r progon_st < "/proc/$1/stat"; } 2>/dev/null || return 1',
    "  set -- ${progon_st##*) }",
    "  progon_s=$1",
    "}",
    "progon_tool() {",
    "  progon_tool_sf=$1; progon_tool_phase=$2; shift 2",
    "  if ! [ -r /proc/self/stat ]; then",
    '    "$@"; progon_tool_rc=$?',
    "    printf '%s\\tunknown\\t-\\t%s\\n' \"$progon_tool_phase\" \"$(date +%s)\" >> \"$progon_tool_sf\"",
    '    return "$progon_tool_rc"',
    "  fi",
    '  rm -f "$progon_tool_sf.pid" "$progon_tool_sf.go"',
    # the holder: its own pid (the gate's key), the child, the child's pid handed over, then `sleep`; a pid it cannot
    # hand over ends the child and the holder
    "  ( { read -r progon_hs < /proc/self/stat; } 2>/dev/null || exit 1",
    "    sh -c '" + PROGON_TOOL_GATE + "' sh \"$progon_tool_sf\" \"${progon_hs%% *}\" \"$@\" &",
    '    printf \'%s\\n\' "$!" > "$progon_tool_sf.pid" || { kill -KILL "$!"; exit 1; }',
    "    exec sleep 2147483647 ) &",
    "  progon_tool_holder=$!",
    "  progon_tool_pid=",
    "  progon_tool_started=",
    "  progon_tool_n=0",
    # the holder is `sleep` (so its pid file is complete) and the child alive: open the gate; at most
    # PROGON_TOOL_START_POLLS looks
    '  while [ "$progon_tool_n" -lt %d ]; do' % PROGON_TOOL_START_POLLS,
    "    progon_tool_n=$((progon_tool_n + 1))",
    # a holder that ended (a zombie until the runner reaps it) never gets there
    '    progon_state "$progon_tool_holder" && [ "$progon_s" != Z ] || break',
    '    { read -r progon_tool_comm < "/proc/$progon_tool_holder/comm"; } 2>/dev/null || break',
    '    if [ "$progon_tool_comm" = sleep ]; then',
    '      { read -r progon_tool_pid < "$progon_tool_sf.pid"; } 2>/dev/null',
    '      if [ -n "$progon_tool_pid" ] && progon_state "$progon_tool_pid" && [ "$progon_s" != Z ]; then',
    # the memory reading as the tool starts (it runs only once the gate opens): with the one at its end, the interval
    # of its own process in the journal (memory.kills_outside_tool)
    '        if [ "${progon_mem_on:-0}" = 1 ] && progon_mem_read; then progon_mem_write tool "$progon_tool_phase" begin; fi',
    '        printf \'%s\\n\' "$progon_tool_holder" > "$progon_tool_sf.go" && progon_tool_started=1',
    "      fi",
    "      break",
    "    fi",
    "    sleep 0.05",
    "  done",
    '  if [ -z "$progon_tool_started" ]; then',
    # The start did not come through: nothing of the tool ran, as its process execs it only through the gate. The
    # holder goes first (no child can be started after it), then the child is ended and waited for until it is gone or
    # a zombie, holding no descriptor; one whose pid was never handed over ends by itself at its first look, its parent
    # being gone. Then the tool runs as a plain child, its status unknown.
    '    kill -KILL "$progon_tool_holder" 2>/dev/null',
    '    wait "$progon_tool_holder" 2>/dev/null',
    '    if [ -z "$progon_tool_pid" ]; then { read -r progon_tool_pid < "$progon_tool_sf.pid"; } 2>/dev/null; fi',
    '    if [ -n "$progon_tool_pid" ]; then',
    '      kill -KILL "$progon_tool_pid" 2>/dev/null',
    "      progon_tool_n=0",
    '      while [ "$progon_tool_n" -lt %d ] && progon_state "$progon_tool_pid" && [ "$progon_s" != Z ]; do'
    % PROGON_TOOL_START_POLLS,
    "        progon_tool_n=$((progon_tool_n + 1)); sleep 0.05",
    "      done",
    "    fi",
    '    rm -f "$progon_tool_sf.pid" "$progon_tool_sf.go" 2>/dev/null',
    '    "$@"; progon_tool_rc=$?',
    "    printf '%s\\tunknown\\t-\\t%s\\n' \"$progon_tool_phase\" \"$(date +%s)\" >> \"$progon_tool_sf\"",
    '    return "$progon_tool_rc"',
    "  fi",
    "  progon_tool_raw=",
    "  while :; do",
    '    { read -r progon_st < "/proc/$progon_tool_pid/stat"; } 2>/dev/null || break',
    "    set -- ${progon_st##*) }",
    '    if [ "$1" = Z ]; then shift 49; progon_tool_raw=$1; break; fi',
    "    sleep 0.5",
    "  done",
    # the memory reading when the tool's process has ended: a kill after it (collection, a helper) is no kill of the
    # tool's (memory.kills_outside_tool). Written beside the monitor, not through progon_mem_line: progon_tool may run in
    # a subshell (a pipeline), where the monitor is no child to stop and wait for; each line is one append.
    '  if [ "${progon_mem_on:-0}" = 1 ] && progon_mem_read; then progon_mem_write tool "$progon_tool_phase" end; fi',
    '  kill "$progon_tool_holder" 2>/dev/null',
    '  wait "$progon_tool_holder" 2>/dev/null',
    '  rm -f "$progon_tool_sf.pid" "$progon_tool_sf.go"',
    '  case "$progon_tool_raw" in',
    "    ''|*[!0-9]*)",
    "      printf '%s\\tunknown\\t-\\t%s\\n' \"$progon_tool_phase\" \"$(date +%s)\" >> \"$progon_tool_sf\"",
    "      return 125 ;;",
    "  esac",
    "  progon_tool_sig=$((progon_tool_raw & 127))",
    '  if [ "$progon_tool_sig" -ne 0 ]; then',
    "    printf '%s\\tsignal\\t%s\\t%s\\n' \"$progon_tool_phase\" \"$progon_tool_sig\" \"$(date +%s)\" >> \"$progon_tool_sf\"",
    "    return $((128 + progon_tool_sig))",
    "  fi",
    "  progon_tool_code=$(( (progon_tool_raw >> 8) & 255 ))",
    "  printf '%s\\texit\\t%s\\t%s\\n' \"$progon_tool_phase\" \"$progon_tool_code\" \"$(date +%s)\" >> \"$progon_tool_sf\"",
    '  return "$progon_tool_code"',
    "}",
]

# The memory journal, `progon/memory.tsv` (client/docs/model.md): appended only, one complete line per write. Its first
# line is `cgroup<TAB>v2`, or `cgroup<TAB>none` and nothing more when the cgroup's memory.peak, memory.max or
# memory.events cannot be read. Then lines `<label...><TAB>epoch<TAB>peak<TAB>max<TAB>oom_kill<TAB>oom`: `periodic`
# from the monitor, only when a value changed since its last line; `phase<TAB><stage><TAB>begin|end` at the stage
# boundaries; `tool<TAB><phase><TAB>begin|end` as the mutation tool's process of that phase starts and once it
# has ended (progon_tool);
# `final`, once every other process of the runner was stopped (the monitor killed and waited for first), after which
# nothing is written.
MEMORY_LINES = [
    "progon_mem_on=0",
    "progon_mem_pid=",
    "progon_mem=",
    "# `progon_mem_read`: progon_mem = `peak max oom_kill oom` of the cgroup; false when a file cannot be read.",
    "progon_mem_read() {",
    '  { read -r progon_mem_peak < "$progon_cg/memory.peak"; } 2>/dev/null || return 1',
    '  { read -r progon_mem_max < "$progon_cg/memory.max"; } 2>/dev/null || return 1',
    "  progon_mem_kill=; progon_mem_oom=",
    "  { while read -r progon_mem_k progon_mem_v; do",
    '      case "$progon_mem_k" in oom_kill) progon_mem_kill=$progon_mem_v ;; oom) progon_mem_oom=$progon_mem_v ;; esac',
    '    done < "$progon_cg/memory.events"; } 2>/dev/null || return 1',
    '  [ -n "$progon_mem_peak" ] && [ -n "$progon_mem_max" ] && [ -n "$progon_mem_kill" ] && [ -n "$progon_mem_oom" ]'
    " || return 1",
    '  progon_mem="$progon_mem_peak $progon_mem_max $progon_mem_kill $progon_mem_oom"',
    "}",
    "# `progon_mem_write LABEL...`: one line of LABEL fields, the time and $progon_mem, in one append.",
    "progon_mem_write() {",
    "  progon_mem_out=",
    '  for progon_mem_f in "$@" "$(date +%s)" $progon_mem; do',
    '    progon_mem_out="$progon_mem_out${progon_mem_out:+\t}$progon_mem_f"',
    "  done",
    "  printf '%s\\n' \"$progon_mem_out\" >> \"$P/" + MEMORY_FILE + "\"",
    "}",
    # KILL, not TERM: dash forks the monitor with the runner's TERM trap still set, and a TERM that comes before the
    # child clears it is dropped (the child records it, then finds no trap for it), so a stop right after a restart
    # would leave the monitor running and this wait, the EXIT trap's too, without an end. KILL is never lost; the
    # monitor appends each line in one write, so none is cut.
    "progon_mem_stop_monitor() {",
    '  if [ -n "$progon_mem_pid" ]; then',
    '    kill -KILL "$progon_mem_pid" 2>/dev/null',
    '    progon_wait "$progon_mem_pid"',
    "    progon_mem_pid=",
    "  fi",
    "}",
    "# The monitor from the reading in $progon_mem (off the runner's output: an orphaned `sleep` of it holds no pipe).",
    "progon_mem_start_monitor() {",
    "  progon_mem_monitor %s &" % loop_output("memory"),
    "  progon_mem_pid=$!",
    "}",
    "# `progon_mem_line LABEL...`: a line of the reading now, while the journal is open. One writer at a time: the",
    "# monitor is stopped (and waited for) while it is read and written, then goes on from that reading.",
    "progon_mem_line() {",
    '  [ "$progon_mem_on" = 1 ] || return 0',
    "  progon_mem_stop_monitor",
    '  progon_mem_read && progon_mem_write "$@"',
    "  progon_mem_start_monitor",
    "}",
    "progon_mem_monitor() {",
    "  progon_mem_last=$progon_mem",
    "  while :; do",
    "    progon_loop_bound %s" % loop_log("memory"),
    "    sleep %d" % MEMORY_PERIOD_SECONDS,
    "    progon_mem_read || continue",
    '    [ "$progon_mem" = "$progon_mem_last" ] && continue',
    "    progon_mem_last=$progon_mem",
    "    progon_mem_write periodic",
    "  done",
    "}",
    "# The header, and the monitor. Only when the cgroup mount is the runner's own cgroup (a private cgroup",
    "# namespace: /proc names its cgroup `0::/`): with the host's namespace the mount's root is another cgroup.",
    "progon_mem_start() {",
    '  { read -r progon_mem_self < "$progon_cg_self"; } 2>/dev/null || progon_mem_self=',
    '  if [ "$progon_mem_self" = "0::/" ] && progon_mem_read; then',
    "    printf 'cgroup\\tv2\\n' > \"$P/" + MEMORY_FILE + "\"",
    "    progon_mem_on=1",
    "    progon_mem_start_monitor",
    "  else",
    "    printf 'cgroup\\tnone\\n' > \"$P/" + MEMORY_FILE + "\"",
    "  fi",
    "}",
    "# `progon_mem_final`: the journal closed, the monitor stopped and waited for, then the `final` line. Called once, by",
    "# the EXIT trap (progon_on_exit).",
    "progon_mem_final() {",
    '  [ "$progon_mem_on" = 1 ] || return 0',
    "  progon_mem_on=0",
    "  progon_mem_stop_monitor",
    "  progon_mem_read && progon_mem_write final",
    "}",
    "# The EXIT trap, on every end of the script (its end, a failed stage, a stop): the fixtures removed, then the",
    "# journal's final line, so the reading is the one after every other process of the runner; a TERM or INT now",
    "# changes nothing (the runner is ending), so neither step is cut short. Caught, not ignored: what the steps start",
    "# gets TERM and INT at their defaults (an ignored one would be inherited, and a bound's TERM could not end it), and",
    "# their waits (progon_wait) go on when the trap interrupts them.",
    "progon_on_exit() {",
    "  trap : TERM INT",
    "  if command -v fixture_cleanup > /dev/null 2>&1; then fixture_cleanup; fi",
    "  progon_mem_final",
    "  progon_cpu_final",
    "}",
]

# The CPU journal, `progon/cpu.tsv` (client/docs/model.md): appended only, one complete line per write. Its first
# line is `cgroup<TAB>v2`, or `cgroup<TAB>none` and nothing more when the runner is not in a cgroup of its own or its cpu.stat
# has no usage_usec. Then lines `<label...><TAB>epoch<TAB>usage_usec<TAB>nr_periods<TAB>nr_throttled<TAB>throttled_usec
# <TAB>pressure<TAB>host_pressure`, labels `phase<TAB><stage><TAB>begin|end` at the stage boundaries (beside the memory
# journal's) and `final`, from the EXIT trap after the fixtures were removed. The counters are cpu.stat's (nr_* and
# throttled_usec only with a CPU limit), `pressure` the `some` total (µs) of the cgroup's cpu.pressure, `host_pressure`
# the one of the host's (HOST_PSI); `-` for a value that cannot be read. No monitor: the client takes differences.
CPU_LINES = [
    "progon_cpu_on=0",
    "# `progon_psi FILE`: progon_psi = the `some` total of a PSI file, `-` when it cannot be read.",
    "progon_psi() {",
    "  progon_psi=-",
    "  { while read -r progon_psi_k progon_psi_a progon_psi_b progon_psi_c progon_psi_t; do",
    '      [ "$progon_psi_k" = some ] && progon_psi=${progon_psi_t#total=}',
    '    done < "$1"; } 2>/dev/null',
    '  case "$progon_psi" in ""|*[!0-9]*) progon_psi=- ;; esac',
    "}",
    "# `progon_cpu_read`: progon_cpu = `usage periods throttled throttled_usec pressure host_pressure`; false without",
    "# cpu.stat's usage_usec.",
    "progon_cpu_read() {",
    "  progon_cpu_usage=; progon_cpu_periods=-; progon_cpu_thr=-; progon_cpu_thr_usec=-",
    "  { while read -r progon_cpu_k progon_cpu_v; do",
    '      case "$progon_cpu_k" in',
    "        usage_usec) progon_cpu_usage=$progon_cpu_v ;;",
    "        nr_periods) progon_cpu_periods=$progon_cpu_v ;;",
    "        nr_throttled) progon_cpu_thr=$progon_cpu_v ;;",
    "        throttled_usec) progon_cpu_thr_usec=$progon_cpu_v ;;",
    "      esac",
    '    done < "$progon_cg/cpu.stat"; } 2>/dev/null || return 1',
    '  [ -n "$progon_cpu_usage" ] || return 1',
    '  progon_psi "$progon_cg/cpu.pressure"',
    "  progon_cpu_own=$progon_psi",
    '  progon_psi "$progon_psi_host"',
    '  progon_cpu="$progon_cpu_usage $progon_cpu_periods $progon_cpu_thr $progon_cpu_thr_usec"',
    '  progon_cpu="$progon_cpu $progon_cpu_own $progon_psi"',
    "}",
    "# `progon_cpu_line LABEL...`: a line of the reading now, while the journal is open.",
    "progon_cpu_line() {",
    '  [ "$progon_cpu_on" = 1 ] || return 0',
    "  progon_cpu_read || return 0",
    "  progon_cpu_out=",
    '  for progon_cpu_f in "$@" "$(date +%s)" $progon_cpu; do',
    '    progon_cpu_out="$progon_cpu_out${progon_cpu_out:+\t}$progon_cpu_f"',
    "  done",
    "  printf '%s\\n' \"$progon_cpu_out\" >> \"$P/" + CPU_FILE + "\"",
    "}",
    "# The header; only in the runner's own cgroup (as progon_mem_start decides).",
    "progon_cpu_start() {",
    '  if [ "$progon_mem_self" = "0::/" ] && progon_cpu_read; then',
    "    printf 'cgroup\\tv2\\n' > \"$P/" + CPU_FILE + "\"",
    "    progon_cpu_on=1",
    "  else",
    "    printf 'cgroup\\tnone\\n' > \"$P/" + CPU_FILE + "\"",
    "  fi",
    "}",
    "# `progon_cpu_final`: the journal's last line, once, from the EXIT trap (progon_on_exit).",
    "progon_cpu_final() {",
    '  [ "$progon_cpu_on" = 1 ] || return 0',
    "  progon_cpu_line final",
    "  progon_cpu_on=0",
    "}",
    "# `progon_journal_line LABEL...`: a line in both journals (a stage boundary).",
    "progon_journal_line() {",
    '  progon_cpu_line "$@"',
    '  progon_mem_line "$@"',
    "}",
]

# `progon_run CMD...`: CMD in the background, waited for (as run_step does, so a stop acts at once): its exit status.
PROGON_RUN = [
    "progon_run() {",
    '  "$@" &',
    "  progon_child=$!",
    '  wait "$progon_child"',
    "  progon_rc=$?",
    "  progon_child=",
    '  return "$progon_rc"',
    "}",
]
PROGON_BOUNDED = [
    # `progon_wait PID`: `wait PID`, again while a trap only interrupted it (the process still there): its exit status.
    "progon_wait() {",
    '  wait "$1" 2>/dev/null',
    "  progon_wait_rc=$?",
    '  while [ "$progon_wait_rc" -gt 128 ] && kill -0 "$1" 2>/dev/null; do',
    '    wait "$1" 2>/dev/null',
    "    progon_wait_rc=$?",
    "  done",
    '  return "$progon_wait_rc"',
    "}",
    # `progon_bounded DEADLINE CMD...`: CMD in the background, waited for as run_step does, and stopped at DEADLINE
    # (seconds since the epoch, at least one second from now): TERM, then KILL $progon_kill_after (2) s later; its exit
    # status. $W/bounded-stopped tells the caller that the deadline stopped it.
    "progon_bounded() {",
    "  progon_left=$(( $1 - $(date +%s) )); shift",
    '  if [ "$progon_left" -lt 1 ]; then progon_left=1; fi',
    '  rm -f "$W/bounded-stopped"',
    '  "$@" &',
    "  progon_child=$!",
    # The watchdog: a TERM ends it and the `sleep` it waits for, so the caller retires it before it returns. Its
    # sleep is `$!` from the moment it is started; progon_ws is the `$!` that is not one (inherited, or waited for).
    "  ( progon_ws=${!:-}; trap 'if [ \"${!:-}\" != \"$progon_ws\" ]; then kill \"$!\" 2>/dev/null; fi; exit 0' TERM",
    '    sleep "$progon_left" & wait "$!"; progon_ws=$!',
    '    : > "$W/bounded-stopped"; kill -TERM "$progon_child"',
    '    sleep "${progon_kill_after:-2}" & wait "$!"; progon_ws=$!',
    '    kill -KILL "$progon_child" ) >/dev/null 2>&1 &',
    "  progon_killer=$!",
    # Without the shell's own "Terminated" for a stopped command: it would be the last line of the log.
    '  progon_wait "$progon_child"',
    "  progon_rc=$?",
    "  progon_child=",
    # TERM until the watchdog is a zombie or gone: one sent before it set its trap (just after its fork, while the
    # trap it inherited is being cleared) is lost. Without /proc, one TERM.
    "  progon_n=0",
    '  while kill "$progon_killer" 2>/dev/null && [ "$progon_n" -lt 200 ]; do',
    '    { read -r progon_kst < "/proc/$progon_killer/stat"; } 2>/dev/null || break',
    '    case "${progon_kst##*) }" in Z*) break ;; esac',
    "    progon_n=$((progon_n + 1)); sleep 0.05",
    "  done",
    '  progon_wait "$progon_killer"',
    '  return "$progon_rc"',
    "}",
]
# Seconds the removal of a fixture may take when the runner ends.
FIXTURE_REMOVE_SECONDS = 5
# Seconds a check that a fixture without `ready` runs may take (docker inspect, logs through the broker).
FIXTURE_CHECK_SECONDS = 60
# A stop (TERM from `docker stop`, INT) has this long, from its arrival, for all it does before the runner exits: the
# grace of the tool, the collection of the stopped test stage's reports, the removal of the fixtures. docker stop
# KILLs the runner 10 s after its TERM; the last second is left for the exit itself.
STOP_BUDGET_SECONDS = 9
# Seconds of the budget the processes of a stopped runner get between TERM and KILL.
STOP_GRACE_SECONDS = 3
# Seconds of the budget the collection of a stopped test stage's reports (Adapter.stop_fragment) may take at most; it
# ends earlier when less of the budget is left (a run with fixtures keeps FIXTURE_STOP_SECONDS for their removal).
STOP_COLLECT_SECONDS = 4
# Seconds of the budget a stop keeps for the removal of the fixtures, after the collection.
FIXTURE_STOP_SECONDS = 2

# Stopped by TERM (`docker stop`) or INT: every other process of the runner's session (the step, the tool and its
# children, the watchers, and what put itself in a process group of its own: `timeout` does) gets TERM, then KILL after
# the grace, so that nothing writes the reports any more; a stop of the test stage then collects them
# (progon_stop_collect), and KILLs whatever the collection left; then the stage gets a `stopped` row naming the exit and
# the EXIT trap (progon_on_exit: fixture_cleanup, then the memory journal's final line) runs, so no tool works while its
# fixtures are removed. All of it within the stop's
# budget ($progon_stop_end). The session is read from /proc (a runner is a Linux container; without /proc only the
# direct children are signalled). A KILL of the runner itself ends it with none of this.
STOP_LINES = [
    "# `progon_signal_group SIG [SID]` (TERM, KILL, 0): signal SID, or the runner's session and any active",
    "# diagnostic session if SID is omitted. Exclude the runner itself. True when a process was found.",
    "progon_signal_group() {",
    '  progon_sig=$1; progon_sid=${2:-}; progon_other_sid=; progon_hit=1',
    '  if [ -z "$progon_sid" ]; then',
    '    { read -r progon_stat < "/proc/$$/stat"; } 2>/dev/null || return 1',
    '    set -- ${progon_stat##*) }',
    '    progon_sid=$4; progon_other_sid=${progon_diagnostic_pid:-}',
    '  fi',
    "  for progon_dir in /proc/[0-9]*; do",
    '    progon_p=${progon_dir#/proc/}',
    '    [ "$progon_p" = "$$" ] && continue',
    '    { read -r progon_stat < "$progon_dir/stat"; } 2>/dev/null || continue',
    "    set -- ${progon_stat##*) }",
    '    [ "$1" != Z ] || continue',
    '    [ "$4" = "$progon_sid" ] || [ "$4" = "$progon_other_sid" ] || continue',
    '    kill "-$progon_sig" "$progon_p" 2>/dev/null && progon_hit=0',
    "  done",
    '  return "$progon_hit"',
    "}",
    "# `progon_until SECONDS`: progon_t is SECONDS from now, or the end of a stop's budget less what progon_bounded",
    "# adds before its KILL, when that comes first.",
    "progon_until() {",
    "  progon_t=$(( $(date +%s) + $1 ))",
    '  if [ -n "${progon_stop_end:-}" ] && [ "$progon_t" -gt $(( progon_stop_end - progon_kill_after )) ]; then'
    " progon_t=$(( progon_stop_end - progon_kill_after )); fi",
    "}",
    # caught, not ignored, as in progon_on_exit: what the stop starts (the collection, the bounds' watchdogs) gets TERM
    # and INT at their defaults
    "progon_stop() {",
    "  trap : TERM INT",
    # First of all, what the stop found (death.py): when, and the tool's process: `exited` (a `main` line of its
    # status file, or its process a zombie whose line is not written yet), `running` (its process, by the pid
    # progon_tool handed over, is alive and not a zombie), else `unknown` (no evidence orders the two). A `baseline`
    # line while `main` runs is no end.
    "  progon_stop_tool=unknown",
    '  if [ -f "$P/test-exit.status.pid" ] && { read -r progon_stop_pid < "$P/test-exit.status.pid"; } 2>/dev/null'
    ' && [ -n "$progon_stop_pid" ] && { read -r progon_stop_st < "/proc/$progon_stop_pid/stat"; } 2>/dev/null; then',
    "    progon_stop_st=${progon_stop_st##*) }  # not `set --`: $1 and $2 are this function's exit code and signal",
    '    if [ "${progon_stop_st%% *}" = Z ]; then progon_stop_tool=exited; else progon_stop_tool=running; fi',
    "  fi",
    '  if [ -f "$P/test-exit.status" ]; then',
    '    while IFS=\'\t\' read -r progon_stop_phase progon_stop_rest; do',
    '      if [ "$progon_stop_phase" = main ]; then progon_stop_tool=exited; fi',
    '    done < "$P/test-exit.status"',
    "  fi",
    "  printf '%s\\t%s\\n' \"$(date +%s)\" \"$progon_stop_tool\" > \"$P/stop.txt\" 2>/dev/null",
    "  progon_stop_end=$(( $(date +%%s) + %d ))" % STOP_BUDGET_SECONDS,
    "  progon_kill_after=1  # what a stop runs bounded gets 1 s between TERM and KILL: all of it within the budget",
    "  if progon_signal_group TERM; then",
    "    progon_i=0",
    '    while [ "$progon_i" -lt %d ] && progon_signal_group 0; do sleep 1; progon_i=$((progon_i + 1)); done'
    % STOP_GRACE_SECONDS,
    "    progon_signal_group KILL",
    "  else",
    '    for progon_p in $progon_child $progon_watcher $progon_test_watcher $progon_mem_pid; do'
    ' kill "$progon_p" 2>/dev/null; done',
    "  fi",
    # the project's reports a stopped test stage wrote, into the results as its end would have put them; then
    # nothing the collection started is left (a cp or find its bound did not reach)
    '  if [ "$PROGON_STAGE" = test ]; then progon_stop_collect; progon_signal_group KILL; fi',
    '  if [ "$PROGON_STAGE" != none ]; then',
    # To runner.log: a test stage's progon/test.log would stand in for its tool's stream as the stage's log.
    "    printf 'progon: the runner was stopped (SIG%s) during stage %s\\n' \"$2\" \"$PROGON_STAGE\"",
    "    printf '%%s\\t%s\\t%%s\\t%%s\\n' \"$PROGON_STAGE\" \"$1\" \"$(date +%%s)\" >> \"$P/stages.tsv\"" % STAGE_STOPPED,
    "    printf '%s stopped\\n' \"$PROGON_STAGE\" > \"$P/phase.txt\"",
    "  fi",
    '  exit "$1"',
    "}",
    "trap 'progon_stop 143 TERM' TERM",
    "trap 'progon_stop 130 INT' INT",
]
# The commands progon's runner script runs beside the shell's builtins, by what a run uses (the use names it in
# MISSING_TOOLS). A kind with image_build checks them first, before any of them runs: its image is the project's own.
RUNNER_TOOLS = ("mkdir", "date", "cut", "mv", "rm", "cat", "tail", "wc", "sleep", "kill")  # every run
SINCE_TOOLS = ("git", "chmod", "env")  # --since with a tool that asks git for the change
SINCE_LINES_TOOLS = ("awk", "sort", "head")  # and with a selection of lines
STATE_TOOLS = ("cp",)  # a tool's state from the last run
NETRC_TOOLS = ("awk", "chmod")  # credentials for downloads
BASELINE_TOOLS = ("git", "patch")  # the baseline: either one
# In the results directory when the image lacks some: one `<use>:<tool>` per line, `baseline:git|patch` for both.
MISSING_TOOLS = "missing-tools.txt"
USES = {"runner": "", "since": " for --since", "baseline": " for the baseline", "state": " for the tool's state",
        "netrc": " for netrc credentials"}

ACTIVITY_MAX = 300  # characters of activity.txt
ACTIVITY_SECONDS = 5


def _baseline_diagnostic_runner(timeout_seconds):
    """Run a diagnostic inside the original run budget, reserving time for the status and the runner's cleanup."""
    return [
        "progon_diagnostic_deadline=$(( $(date +%%s) + %d - %d ))" % (timeout_seconds, STOP_BUDGET_SECONDS),
        "progon_diagnostic_attempted=no",
        "progon_baseline_diagnostic() {",
        "  progon_diagnostic_attempted=yes",
        '  progon_diag_log=$1; progon_diag_status=$2; shift 2',
        '  if [ "$PROGON_STAGE" = baseline ]; then stage_begin %s; else stage_begin %s; fi'
        % (COMPARISON_DIAGNOSTIC, BASELINE_DIAGNOSTIC),
        '  progon_diag_left=$(( progon_diagnostic_deadline - $(date +%s) ))',
        '  progon_diag_result="incomplete: the run had no time left for diagnostics"',
        '  if [ "$progon_diag_left" -gt 0 ]; then',
        '    if ! command -v timeout >/dev/null 2>&1; then',
        '      progon_diag_result="incomplete: the image does not have the timeout utility"',
        '    elif ! command -v setsid >/dev/null 2>&1; then',
        '      progon_diag_result="incomplete: the image does not have the setsid utility"',
        '    else',
        '      printf "incomplete: interrupted before it finished\\n" > "$progon_diag_status"',
        '      activity_watch "$PROGON_STAGE" "$progon_diag_log" %s &' % loop_output("activity"),
        "      progon_watcher=$!",
        # A PID-only timeout leaves compiler and test children in the diagnostic's group. The non-interactive
        # shell starts setsid outside a new process group, so setsid execs timeout with PID and PGID both $!.
        '      setsid timeout -s KILL "$progon_diag_left" "$@" > "$progon_diag_log" 2>&1 &',
        '      progon_child=$! progon_diagnostic_pid=$!',
        '      progon_wait "$progon_child"',
        '      progon_diag_exit=$?',
        '      kill -KILL "-$progon_diagnostic_pid" 2>/dev/null',
        # A diagnostic child can have a different process group in the same session. Wait until it has stopped
        # before the comparison changes the source tree, bounded by the same budget that gates the comparison.
        '      while progon_signal_group KILL "$progon_diagnostic_pid" &&',
        '          [ "$(date +%s)" -lt "$progon_diagnostic_deadline" ]; do sleep 0.05; done',
        '      progon_child= progon_diagnostic_pid=',
        '      kill -KILL "$progon_watcher" 2>/dev/null',
        '      progon_watcher=',
        '      case "$progon_diag_exit" in',
        '        124) progon_diag_result="incomplete: the remaining run time expired" ;;',
        '        137) if [ "$(date +%s)" -ge "$progon_diagnostic_deadline" ]; then',
        '               progon_diag_result="incomplete: the remaining run time expired"',
        '             else progon_diag_result="incomplete: the diagnostic process was killed"; fi ;;',
        '        125|126|127) progon_diag_result="incomplete: could not start the bounded diagnostic" ;;',
        '        *) progon_diag_result="exit $progon_diag_exit" ;;',
        '      esac',
        '    fi',
        '  fi',
        '  printf "%s\\n" "$progon_diag_result" > "$progon_diag_status"',
        '  stage_ok',
        '}',
    ]


def q(value):
    return shlex.quote(str(value))


class Paths:
    """Container paths the script uses. The defaults are the progon-server runner layout (/work, /work/repo, /work/results)."""

    def __init__(self, repo=REPO, results=RESULTS, scratch=SCRATCH, cgroup=CGROUP, proc_cgroup=PROC_CGROUP,
                 host_psi=HOST_PSI, tools=TOOLS):
        self.repo = repo
        self.tools = tools  # the broker's tools directory (a test points it at a directory of its own)
        self.results = results
        self.progon = results + "/progon"
        self.scratch = scratch
        # where the runner reads its memory, and which cgroup it is in (a test points both at files of its own)
        self.cgroup = cgroup
        self.proc_cgroup = proc_cgroup
        self.host_psi = host_psi  # the host's CPU pressure (a test points it at a file of its own)


def container_workdir(profile, paths):
    return paths.repo if profile.workdir == "." else paths.repo + "/" + profile.workdir


def test_context(profile, report_dir, paths, exit_name="test-exit", state_dir=None):
    return TestContext(workdir=container_workdir(profile, paths), report_dir=paths.results + "/" + report_dir,
                       exit_file=paths.progon + "/" + exit_name, scratch_dir=paths.scratch,
                       results_dir=paths.results, cpu=profile.cpu, repo_dir=paths.repo, state_dir=state_dir)


def fixture_container(run_id, fixture):
    return "progon-%s-%s" % (run_id[-12:], fixture.name)


def required_tools(profile, selection, state_files, baseline_patch):
    """[(use, (tool, ...))] the runner script of this run runs: each one needed, or for the baseline either one."""
    needed = [("runner", (tool,)) for tool in RUNNER_TOOLS]
    since_tools = SINCE_TOOLS + (SINCE_LINES_TOOLS if selection.get("lines") else ())
    if (selection.get("since") or {}).get("needs_patch") or selection.get("lines"):
        needed += [("since", (tool,)) for tool in since_tools]
    if state_files:
        needed += [("state", (tool,)) for tool in STATE_TOOLS]
    if getattr(profile, "netrc", False):
        needed += [("netrc", (tool,)) for tool in NETRC_TOOLS]
    if baseline_patch:
        needed.append(("baseline", BASELINE_TOOLS))
    return needed


def _tools_check_lines(needed):
    """Before anything else runs: the tools of `needed` the image's PATH lacks go to $R/MISSING_TOOLS and the runner
    stops. Only the shell's builtins run here (`command -v`, `printf`, `[`)."""
    lines = ["progon_missing="]
    for use, alternatives in needed:
        found = " || ".join("command -v %s >/dev/null 2>&1" % q(tool) for tool in alternatives)
        lines.append("{ %s; } || progon_missing=\"$progon_missing %s:%s\"" % (found, use, "|".join(alternatives)))
    lines += [
        'if [ -n "$progon_missing" ]; then',
        '  for progon_tool in $progon_missing; do printf \'%%s\\n\' "$progon_tool"; done > "$R/%s"' % MISSING_TOOLS,
        "  exit %d" % STAGE_FAILED_EXIT,
        "fi",
    ]
    return lines


def missing_tools(results_dir):
    """[(use, (tool, ...))] from the results of a runner that stopped for want of them; [] without the file."""
    path = Path(results_dir) / MISSING_TOOLS
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return []
    found = []
    for line in text.splitlines():
        use, colon, tools = line.strip().partition(":")
        if colon and use in USES and tools:
            found.append((use, tuple(tools.split("|"))))
    return found


def missing_tools_reason(missing):
    """`image_tools_missing: the image lacks mkdir, git for --since; <hint>`: the start refusal of such a runner."""
    named = ", ".join(" or ".join(tools) + USES[use] for use, tools in missing)
    return "%s: the image lacks %s; %s" % (errors.IMAGE_TOOLS_MISSING, named, errors.IMAGE_TOOLS_HINT)


def generate(profile, adapter, selection, run_id, report_dir, baseline_patch=None, paths=None, narrowing=()):
    """The runner script. `narrowing`: the caller's narrowing arguments as the adapter took them, written one per line
    to the file $PROGON_NARROWING names (empty without narrowing) for every stage. A kind with image_build first
    checks that its image has the tools the script runs (required_tools)."""
    paths = paths or Paths()
    state_files = state.files(adapter, profile, selection)
    if selection.get("resume"):
        state_files = list(dict.fromkeys(state_files + adapter.resume_files(profile)))
    state_dir = paths.results + "/" + state.RESULTS_DIR if state_files else None
    ctx = test_context(profile, report_dir, paths, state_dir=state_dir)
    diagnostic = adapter.baseline_diagnostic_fragment(profile, selection, ctx)
    lines = [
        "#!/bin/sh",
        "# Generated by progon for run %s. Do not edit." % run_id,
        "set -u",
        "R=%s" % q(paths.results),
        "P=%s" % q(paths.progon),
        "W=%s" % q(paths.scratch),
        "progon_cg=%s" % q(paths.cgroup),
        "progon_cg_self=%s" % q(paths.proc_cgroup),
        "progon_psi_host=%s" % q(paths.host_psi),
    ]
    if getattr(profile, "image_build", None):
        lines += _tools_check_lines(required_tools(profile, selection, state_files, baseline_patch))
    if "budget_plugins" in selection:
        lines.append("progon_run_started=$(date +%s)")
    if diagnostic:
        lines += _baseline_diagnostic_runner(profile.timeout_seconds)
    lines += [
        'mkdir -p "$P" "$W" || exit %d' % STAGE_FAILED_EXIT,
        ': > "$P/stages.tsv"',
        "PROGON_STAGE=none",
        "",
    ] + LOOP_LINES + MEMORY_LINES + CPU_LINES + [
        "stage_begin() {",
        '  PROGON_STAGE=$1',
        "  : > \"$P/activity.txt\"",
        "  printf '%s\\n' \"$1\" > \"$P/phase.txt\"",
        "  printf '%s\\tstart\\t\\t%s\\n' \"$1\" \"$(date +%s)\" >> \"$P/stages.tsv\"",
        '  progon_journal_line phase "$1" begin',
        "}",
        "stage_ok() {",
        "  printf '%s\\tok\\t0\\t%s\\n' \"$PROGON_STAGE\" \"$(date +%s)\" >> \"$P/stages.tsv\"",
        '  progon_journal_line phase "$PROGON_STAGE" end',
        "}",
        "stage_fail() {",
        "  printf '%s\\tfail\\t%s\\t%s\\n' \"$PROGON_STAGE\" \"$1\" \"$(date +%s)\" >> \"$P/stages.tsv\"",
        "  printf '%s failed\\n' \"$PROGON_STAGE\" > \"$P/phase.txt\"",
        '  progon_journal_line phase "$PROGON_STAGE" end',
        "  exit %d" % STAGE_FAILED_EXIT,
        "}",
        "activity() {",
        "  printf '%%s\\n' \"$1\" | cut -c1-%d > \"$P/activity.tmp\" && mv \"$P/activity.tmp\" \"$P/activity.txt\"" % ACTIVITY_MAX,
        "}",
        "last_log_line() {",
        "  tail -n 1 \"$P/$1.log\" 2>/dev/null",
        "}",
        "# While a step runs, a watcher puts the last line of its log ($2) into activity.txt as `$1: <line>`, and the",
        "# log's size in bytes into activity.size (a line that grows without ending changes no activity line; the",
        "# client takes either change as progress). The progress filter may pin the final activity in $3 while it",
        "# continues to copy the tool's output. The watcher is started off the runner's output (its errors to a file):",
        "# its `sleep` outlives the watcher it is stopped with, and would hold that output open for up to its period",
        "# after the runner ended.",
        "activity_watch() {",
        "  while :; do",
        "    progon_loop_bound %s" % loop_log("activity"),
        "    sleep %d" % ACTIVITY_SECONDS,
        '    if [ -s "${3:-}" ]; then',
        '      line=$(cat "$3" 2>/dev/null)',
        "    else",
        '      line=$(tail -n 1 "$2" 2>/dev/null)',
        "    fi",
        "    activity \"$1: ${line:-no output yet}\"",
        "    if size=$(wc -c < \"$2\" 2>/dev/null); then",
        "      printf '%s\\n' \"$size\" > \"$P/activity.size.tmp\" && mv \"$P/activity.size.tmp\" \"$P/activity.size\"",
        "    fi",
        "  done",
        "}",
        # A step runs in the background and the runner waits for it: a shell runs a trap only between commands,
        # and `wait` is the one a signal interrupts, so a stop (TERM from `docker stop`, INT) acts at once.
        "progon_child=",
        "progon_watcher=",
        "progon_test_watcher=",
        "run_step() {",
        '  activity_watch "$PROGON_STAGE" "$P/$PROGON_STAGE.log" %s &' % loop_output("activity"),
        "  progon_watcher=$!",
        '  "$@" >> "$P/$PROGON_STAGE.log" 2>&1 &',
        "  progon_child=$!",
        '  wait "$progon_child"',
        "  rc=$?",
        "  progon_child=",
        # KILL, as the memory monitor's (progon_mem_stop_monitor): a TERM that comes before the watcher's shell has
        # cleared the runner's trap is lost, and the watcher would go on into the later stages with this one's line,
        # and hold the runner's output, which its shell keeps aside (dash: descriptors 10 and 11), without an end.
        '  kill -KILL "$progon_watcher" 2>/dev/null',
        "  progon_watcher=",
        '  if [ "$rc" -ne 0 ]; then stage_fail "$rc"; fi',
        "}",
    ] + PROGON_RUN + PROGON_BOUNDED + PROGON_TOOL + STOP_LINES
    stop_collect = adapter.stop_fragment(profile, selection, ctx)
    if selection.get("resume"):
        stop_collect = list(stop_collect or ()) + _state_check_lines(state_files, paths, state_dir)
    lines += _stop_collect_lines(stop_collect)
    lines += _progress_function(adapter)
    uses_broker = _uses_broker(profile)
    if uses_broker:
        lines += _network_function()
    if getattr(profile, "internal_network", False):
        lines += _internal_network_function(run_id)
    lines += _fixture_functions(profile, run_id)
    lines += ["", "# The memory and CPU journals from here to the end of the runner (stop included)",
              "progon_mem_start", "progon_cpu_start",
              "trap progon_on_exit EXIT"]
    lines += ["", "# Environment"]
    env = dict(adapter.environment(profile, ctx))
    env.update(profile.env)
    for name in sorted(env):
        lines.append("export %s=%s" % (name, q(env[name])))
    lines += broker_path_lines(profile, paths)
    lines += _ipv6_lines(adapter.ipv6_options(profile, ctx))
    lines += [
        # A runtime directory of the user's own, unless the image or the profile names one (an empty one too: it
        # keeps the runner from setting it): a tool that finds its runtime directory through the user's passwd entry
        # fails without one (.NET 8's named mutexes, NuGet-Migrations at a first dotnet command), and a server before
        # 0.11.1 adds none for the runner's uid.
        # Not when the environment names a session bus: systemd's user scope then goes to $XDG_RUNTIME_DIR/systemd/
        # private when the variable is set, and only without it to DBUS_SESSION_BUS_ADDRESS. Without the directory the
        # run goes on as before.
        'if [ -z "${XDG_RUNTIME_DIR+set}" ] && [ -z "${DBUS_SESSION_BUS_ADDRESS:-}" ] \\',
        '    && mkdir -p -m 700 "$W/runtime" 2>/dev/null; then',
        '  XDG_RUNTIME_DIR="$W/runtime"; export XDG_RUNTIME_DIR',
        "fi",
    ]
    lines += ["export PROGON_RUN_ID=%s" % q(run_id)]
    lines += _narrowing_lines(narrowing)
    lines += ['cd %s || exit %d' % (q(ctx.workdir), STAGE_FAILED_EXIT)]
    if getattr(profile, "netrc", False):
        lines += _netrc_lines(getattr(adapter, "go_modules", False))
        lines += _netrc_env_lines(getattr(profile, "netrc_env", {}))

    needs_since_repo = bool((selection.get("since") or {}).get("needs_patch") or selection.get("lines"))
    if needs_since_repo:
        lines += [""] + since.stage_lines(paths.repo, "%s/%s/%s" % (paths.repo, SCRIPT_DIR, SINCE_PATCH))

    if profile.fixture:
        lines += ["", "stage_begin fixture", "grant_network"]
        if getattr(profile, "internal_network", False):
            lines.append("internal_network")
        for fixture in profile.fixture:
            lines.append("fixture_start_%s" % _ident(fixture.name))
        lines.append("stage_ok")

    preparation = adapter.preparation(profile, ctx) + list(profile.prepare)
    if preparation or (uses_broker and not profile.fixture):
        lines += ["", "stage_begin preparation"]
        if uses_broker and not profile.fixture:
            # Without fixtures the request network is found here, so preparation and tests have PROGON_NETWORK.
            lines.append("grant_network")
            if getattr(profile, "internal_network", False):
                lines.append("internal_network")
        lines += PREPARE_ENV_BEGIN
        for command in preparation:
            lines.append("run_step sh -c %s" % q("set -u; cd %s && %s" % (q(ctx.workdir), command)))
        lines += prepare_env_load(profile, paths)
        # a value $PROGON_ENV gave replaced the one with the words for IPv6: they are appended to it as well
        lines += _ipv6_lines(adapter.ipv6_options(profile, ctx))
        lines.append("stage_ok")

    if needs_since_repo:
        lines += [""] + since.repo_lines(paths.repo, "%s/%s/%s" % (paths.repo, SCRIPT_DIR, since.LINES_FILE)
                                         if selection.get("lines") else None)

    lines += ["", "stage_begin test", 'rm -f "$P/test-exit"']
    lines += _state_lines(state_files, paths, state_dir, resume=selection.get("resume"))
    if adapter.console_file:
        lines += ['activity_watch test %s "$P/activity-end.txt" %s &'
                  % (q(ctx.report_dir + "/" + adapter.console_file), loop_output("activity")),
                  "progon_test_watcher=$!"]
    lines += _waited(adapter.test_fragment(profile, selection, ctx))
    if adapter.console_file:
        lines += ['kill -KILL "$progon_test_watcher" 2>/dev/null', "progon_test_watcher="]
    lines += ['test_exit=$(cat "$P/test-exit" 2>/dev/null || printf unknown)']
    lines += _state_check_lines(state_files, paths, state_dir)
    lines += ["printf 'test\\tdone\\t%s\\t%s\\n' \"$test_exit\" \"$(date +%s)\" >> \"$P/stages.tsv\"",
              "progon_journal_line phase test end"]
    lines += diagnostic
    finalize = adapter.finalize_fragment(profile)
    if finalize:
        lines += [""] + finalize

    if baseline_patch:
        base_ctx = test_context(profile, report_dir + "-baseline", paths, "test-exit-baseline")
        lines.append("")
        if diagnostic:
            lines += [
                'if [ "$progon_diagnostic_attempted" = yes ] &&',
                '    [ "$(date +%s)" -ge "$progon_diagnostic_deadline" ]; then',
                "  printf 'baseline\\tskipped\\tdiagnostic_budget\\t%s\\n' \"$(date +%s)\" >> \"$P/stages.tsv\"",
                "else",
            ]
        lines += [
            "stage_begin baseline",
            "cd %s || stage_fail 1" % q(paths.repo),
            "if command -v git >/dev/null 2>&1; then",
            "  run_step git apply -R --whitespace=nowarn %s" % q(baseline_patch),
            "else",
            "  run_step patch -R -p1 -i %s" % q(baseline_patch),
            "fi",
            "cd %s || stage_fail 1" % q(base_ctx.workdir),
            "PROGON_COUNTS_SUFFIX=-baseline",
            'rm -f %s' % q(base_ctx.exit_file),
        ]
        # the baseline's console is its activity and its progress as the test stage's is (live.Quiet)
        if adapter.console_file:
            lines += ['activity_watch baseline %s "$P/activity-end-baseline.txt" %s &'
                      % (q(base_ctx.report_dir + "/" + adapter.console_file), loop_output("activity")),
                      "progon_test_watcher=$!"]
        lines += _waited(adapter.test_fragment(profile, selection, base_ctx))
        if adapter.console_file:
            lines += ['kill -KILL "$progon_test_watcher" 2>/dev/null', "progon_test_watcher="]
        lines += [
            'base_exit=$(cat %s 2>/dev/null || printf unknown)' % q(base_ctx.exit_file),
            "printf 'baseline\\tdone\\t%s\\t%s\\n' \"$base_exit\" \"$(date +%s)\" >> \"$P/stages.tsv\"",
            "progon_journal_line phase baseline end",
        ]
        lines += adapter.baseline_diagnostic_fragment(profile, selection, base_ctx)
        if diagnostic:
            lines.append("fi")

    lines += ["", "printf '%s\\n' > \"$P/phase.txt\"" % PHASE_DONE,
              'case "$test_exit" in 0) exit 0 ;; unknown) exit %d ;; *) exit 1 ;; esac' % STAGE_FAILED_EXIT, ""]
    return "\n".join(lines)


NARROWING_FILE = "narrowing.txt"  # in $P, named by PROGON_NARROWING


def _narrowing_lines(narrowing):
    """Write the narrowing arguments one per line to $P/narrowing.txt (an empty file without them) and export its path
    as PROGON_NARROWING. An argument never holds a line break (the CLI refuses one)."""
    target = '"$P/%s"' % NARROWING_FILE
    if narrowing:
        write = "printf '%%s\\n' %s > %s" % (" ".join(q(token) for token in narrowing), target)
    else:
        write = ": > %s" % target
    return [write + " || exit %d" % STAGE_FAILED_EXIT, 'PROGON_NARROWING=%s; export PROGON_NARROWING' % target]


def _stop_collect_lines(fragment):
    """`progon_stop_collect`, which `progon_stop` calls when a stop ends the test stage: the adapter's stop fragment
    in the background, bounded by STOP_COLLECT_SECONDS (progon_bounded), with TERM and INT at their defaults (`progon_stop` catches
    them; the collection says so itself as well, so the bound's TERM ends it whatever it inherited). Its output goes
    to runner.log, as `progon_stop`'s own lines do."""
    if not fragment:
        return ["progon_stop_collect() { :; }"]
    return (["progon_collect_stopped() {", "  trap - TERM INT"] + ["  " + line for line in fragment] + ["}",
             "progon_stop_collect() {",
             # at most STOP_COLLECT_SECONDS, less when the budget left (less the fixtures' share) is shorter
             "  progon_until %d" % STOP_COLLECT_SECONDS,
             '  if [ -n "${PROGON_FIXTURES:-}" ] && [ "$progon_t" -gt $(( progon_stop_end - progon_kill_after - %d )) ];'
             " then progon_t=$(( progon_stop_end - progon_kill_after - %d )); fi"
             % (FIXTURE_STOP_SECONDS, FIXTURE_STOP_SECONDS),
             '  progon_bounded "$progon_t" progon_collect_stopped',
             '  if [ -f "$W/bounded-stopped" ]; then printf %s; fi'
             % q("progon: the collection of the stopped test stage's reports was stopped at the end of its time; "
                 "the reports it had copied are kept\\n"),
             "}"])


def _waited(fragment):
    """An adapter's test fragment in a subshell the runner waits for, as run_step does with a step: a stop ends it at
    once. What it leaves for the runner is files (its exit file, reports), never shell variables."""
    return ["(", fragment, ") &", "progon_child=$!", 'wait "$progon_child"', "progon_child="]


def _uses_broker(profile):
    return bool(profile.fixture) or bool(getattr(profile, "broker", False))


def broker_path_lines(profile, paths=None):
    """In a kind with image_build and the broker: the broker's tools directory back in front of PATH when what was
    just exported (the profile's `env`, a prepare step's $PROGON_ENV) put another directory there, so the broker's
    docker is the one found at every step and the directories that PATH names follow it. Other kinds keep PATH as it
    is set."""
    if not (getattr(profile, "image_build", None) and _uses_broker(profile)):
        return []
    tools = q((paths or Paths()).tools)
    return ['case "${PATH-}" in %s|%s:*) ;; "") PATH=%s; export PATH ;; *) PATH=%s:$PATH; export PATH ;; esac'
            % (tools, tools, tools, tools)]


# A `prepare` command runs in its own shell, so what it exports is lost. It can instead append `NAME=value`
# lines to the file $PROGON_ENV; when the stage ends, the runner exports them for the tests (and the baseline).
PREPARE_ENV_BEGIN = ['PROGON_ENV="$P/prepare.env"; : > "$PROGON_ENV"; export PROGON_ENV']
def prepare_env_load(profile, paths=None):
    """Export the `NAME=value` lines a prepare step appended to $PROGON_ENV, but the names the profile may not set
    either (profile.runner_variable, and the BuildKit variables of a buildkit run), which are logged and skipped; then
    put the broker's tools first in PATH again where broker_path_lines applies."""
    reserved = list(RUNNER_VARIABLES) + [prefix + "*" for prefix in RUNNER_PREFIXES]
    if getattr(profile, "buildkit", False):
        reserved += [name for name in BUILDKIT_ENV if not name.startswith(RUNNER_PREFIXES)]
    return [
        'while IFS= read -r progon_line || [ -n "$progon_line" ]; do',
        '  progon_name=${progon_line%%=*}',
        '  case "$progon_line" in *=*) ;; *) continue ;; esac',
        '  case "$progon_name" in ""|[0-9]*|*[!A-Za-z0-9_]*) continue ;; esac',
        '  case "$progon_name" in %s) printf %s "$progon_name" >> "$P/$PROGON_STAGE.log"; continue ;; esac'
        % ("|".join(reserved), shlex.quote("progon: $PROGON_ENV sets %s, which progon sets itself; not exported\\n")),
        '  export "$progon_line"',
        'done < "$PROGON_ENV"',
    ] + broker_path_lines(profile, paths)


def _state_lines(names, paths, state_dir, resume=False):
    """Copy the state files the snapshot carries (from the last run) to where the tool reads and updates them."""
    if not names:
        return []
    kept = "%s/%s/%s" % (paths.repo, SCRIPT_DIR, state.SNAPSHOT_DIR)
    lines = ["mkdir -p %s || stage_fail 1" % q(state_dir)]
    for name in names:
        plain = name.rstrip("/")
        source, target = q(kept + "/" + plain), q(state_dir + "/" + plain)
        kind, copy = ("-d", "cp -R") if state.is_directory(name) else ("-f", "cp")
        if resume:
            retry = q("%s/%s/%s/%s" % (paths.repo, SCRIPT_DIR, state.RESUME_DIR, plain))
            lines.append("if [ %s %s ]; then %s %s %s || stage_fail 1; "
                         "elif [ %s %s ]; then %s %s %s || stage_fail 1; fi" %
                         (kind, retry, copy, retry, target, kind, source, copy, source, target))
        else:
            lines.append("if [ %s %s ]; then %s %s %s || stage_fail 1; fi" % (kind, source, copy, source, target))
    return lines


def _state_check_lines(names, paths, state_dir):
    """After the tool: list every path of each state directory and note what each state file is
    (state.MANIFEST_DIR), so that the client keeps an entry only when all of it arrived with the results.

    The results tree is the tool's to write: the manifest's directory is made by a `mkdir` of its own (never one
    that follows a link put at its name), below a `progon/` that is no link; when anything is in the way there is no
    manifest, and the client keeps nothing of this run."""
    directories = [name.rstrip("/") for name in names if state.is_directory(name)]
    files = [name for name in names if not state.is_directory(name)]
    if not directories and not files:
        return []
    progon = paths.results + "/progon"
    manifest = paths.results + "/" + state.MANIFEST_DIR
    lines = ["if [ -d %s ] && [ ! -L %s ] && mkdir %s 2>/dev/null; then" % (q(progon), q(progon), q(manifest))]
    for name in files:
        # what the run left at the state file (state.FILE_TYPES), so a link the export leaves out is told, not lost
        path, note = q(state_dir + "/" + name), q(manifest + "/" + name + ".txt")
        lines.append("  if [ -L %s ]; then echo link; elif [ -f %s ]; then echo file; elif [ -e %s ]; then echo "
                     "other; fi > %s" % (path, path, path, note))
    for plain in directories:
        listing, errors = q(manifest + "/" + plain + ".txt"), q(manifest + "/" + plain + ".err")
        lines += [
            "  if [ -d %s ]; then" % q(state_dir + "/" + plain),
            "    if command -v find >/dev/null 2>&1; then",
            # NUL after each path (POSIX printf `\\0`): a name may hold a line break.
            "      (cd %s && find %s -exec printf '%%s\\0' {} +) > %s 2> %s || printf '%%s\\n' 'find failed' >> %s"
            % (q(state_dir), q(plain), listing, errors, errors),
            "    else",
            "      : > %s; printf '%%s\\n' 'the image has no find' > %s" % (listing, errors),
            "    fi",
            "  fi",
        ]
    lines.append("fi")
    return lines


def _progress_function(adapter):
    program = adapter.progress_awk()
    if program is None:
        return ["progon_progress() { cat; }"]
    # The awk program is written once to the scratch directory, then used as a filter.
    lines = [
        "cat > \"$W/progress.awk\" <<'PROGON_AWK_EOF'",
        program.rstrip("\n"),
        "PROGON_AWK_EOF",
        "# mawk block-buffers input read from a pipe unless -W interactive is given.",
        "PROGON_AWK_FLAGS=",
        "case \"$(awk -W version 2>&1 | head -n 1)\" in *mawk*) PROGON_AWK_FLAGS='-W interactive' ;; esac",
    ]
    progress_input = getattr(adapter, "progress_input", None)
    if progress_input is not None:
        filename, content = progress_input()
        source = '"$W"/' + q(filename)
        lines += [
            "cat > %s <<'PROGON_PROGRESS_INPUT_EOF'" % source,
            content.rstrip("\n"),
            "PROGON_PROGRESS_INPUT_EOF",
        ]
    lines += [
        "progon_progress() {",
        "  if command -v awk >/dev/null 2>&1; then",
    ]
    command = 'awk $PROGON_AWK_FLAGS -v P="$P" -v SUFFIX="${PROGON_COUNTS_SUFFIX:-}" -f "$W/progress.awk"'
    if progress_input is not None:
        lines += [
            "    if command -v node >/dev/null 2>&1; then",
            "      NODE_OPTIONS= node %s | %s -v FRAMED=1" % (source, command),
            "    else",
            "      " + command,
            "    fi",
        ]
    else:
        lines.append("    " + command)
    return lines + [
        "  else",
        "    cat",
        "  fi",
        "}",
    ]


def fixture_env_name(fixture):
    """The variable that names a fixture's container for preparation steps, e.g. PROGON_FIXTURE_PG."""
    return "PROGON_FIXTURE_" + _ident(fixture.name).upper()


def _ident(name):
    return "".join(c if c.isalnum() else "_" for c in name)


def _internal_network_function(run_id):
    """`internal_network`: creates the request's Internal network (no route out) and exports PROGON_NETWORK_INTERNAL."""
    return [
        "",
        "internal_network() {",
        "  PROGON_NETWORK_INTERNAL=%s" % q("progon-%s-internal" % run_id[-12:]),
        "  run_step docker network create --internal \"$PROGON_NETWORK_INTERNAL\"",
        "  export PROGON_NETWORK_INTERNAL",
        "}",
    ]


def _network_function():
    """`grant_network`: finds the request network and exports it as PROGON_NETWORK; errors go to the stage's log.

    The runner is attached to one network, the grant's. The broker shows it under its own name (progon-server
    before 0.4.1 also listed it as `bridge`, the default network of the broker); any name but `bridge` is the grant network.
    """
    return [
        "",
        "grant_network() {",
        # Bounded and through a file, as fixture_alive: a stop acts at once, a hung broker ends the stage.
        "  progon_bounded \"$(( $(date +%%s) + %d ))\" docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}"
        "{{$k}} {{end}}' \"$HOSTNAME\" > \"$W/grant-networks\" 2>> \"$P/$PROGON_STAGE.log\" || stage_fail 1" % FIXTURE_CHECK_SECONDS,
        '  nets=$(cat "$W/grant-networks")',
        "  PROGON_NETWORK=",
        "  for n in $nets; do",
        "    case \"$n\" in",
        "      bridge|host|none) ;;",
        "      *) if [ -n \"$PROGON_NETWORK\" ]; then printf 'more than one grant network among: %s\\n' \"$nets\""
        " >> \"$P/$PROGON_STAGE.log\"; stage_fail 1; fi; PROGON_NETWORK=$n ;;",
        "    esac",
        "  done",
        "  if [ -z \"$PROGON_NETWORK\" ]; then printf 'no grant network among: %s\\n' \"$nets\""
        " >> \"$P/$PROGON_STAGE.log\"; stage_fail 1; fi",
        "  export PROGON_NETWORK",
        "}",
    ]


# npm does not read netrc: each `machine` with a login and a password becomes the registry credentials of that
# host in $HOME/.npmrc (npm looks credentials up by the registry URL and its parent paths, so the host covers them).
NPMRC_FROM_NETRC = r"""
const fs = require("fs"), path = require("path");
const home = process.env.HOME, words = fs.readFileSync(path.join(home, ".netrc"), "utf8").split(/\s+/).filter(Boolean);
const lines = []; let host = null, login = null, password = null;
const flush = () => { if (host && login !== null && password !== null) {
  lines.push("//" + host + "/:username=" + login, "//" + host + "/:_password=" + Buffer.from(password).toString("base64")); } };
for (let i = 0; i < words.length; i++) {
  const w = words[i];
  if (w === "machine" || w === "default") { flush(); host = w === "machine" ? words[++i] : null; login = password = null; }
  else if (w === "login") login = words[++i];
  else if (w === "password") password = words[++i];
  else if (w === "account") i++;
  else if (w === "macdef") break;
}
flush();
if (lines.length) fs.writeFileSync(path.join(home, ".npmrc"), lines.join("\n") + "\n", {mode: 0o600, flag: "wx"});
"""


# A git credential helper (`credential.helper` is an absolute path: git runs it with `get`, the request on stdin)
# that answers from the run's netrc, read from the absolute path in N (first line, written by the runner). git over
# https reads $HOME/.netrc through curl only while HOME is the runner's; a child process with another HOME keeps
# this helper through GIT_CONFIG_*. The helper holds no secret: it reads the read-only mount when git asks.
GIT_CREDENTIAL_NETRC = r"""
[ "${1:-}" = get ] || exit 0
host=
while IFS= read -r line && [ -n "$line" ]; do
  case "$line" in host=*) host=${line#host=} ;; esac
done
[ -n "$host" ] && [ -r "$N" ] || exit 0
exec awk -v want="$host" -v bare="${host%%:*}" '
function close_entry() {
  if (open && !isdefault && !found && (name == want || name == bare)) { found = 1; fl = login; fp = password }
  if (open && isdefault && !hasdefault) { hasdefault = 1; dl = login; dp = password }
  open = 0
}
{ for (i = 1; i <= NF; i++) word[n++] = $i }
END {
  for (i = 0; i < n; i++) {
    w = word[i]
    if (w == "machine") { close_entry(); open = 1; isdefault = 0; name = word[++i]; login = password = "" }
    else if (w == "default") { close_entry(); open = 1; isdefault = 1; name = ""; login = password = "" }
    else if (w == "login") login = word[++i]
    else if (w == "password") password = word[++i]
    else if (w == "account") i++
    else if (w == "macdef") break
  }
  close_entry()
  if (!found && hasdefault) { found = 1; fl = dl; fp = dp }
  if (found && fp != "") { if (fl != "") print "username=" fl; print "password=" fp }
}' "$N"
"""

# The netrc's `machine` names, comma-separated: the GONOSUMDB of a Go kind that sets neither it nor GOPRIVATE.
NETRC_HOSTS_AWK = (r"""{ for (i = 1; i <= NF; i++) { if (prev == "machine" && $i !~ /[^A-Za-z0-9.-]/)"""
                   r""" s = s (s == "" ? "" : ",") $i; prev = $i } } END { print s }""")


IPV6_ENV = "PROGON_NETWORK_IPV6"  # set by the server when the grant network has IPv6 egress (protocol §3)


def _ipv6_lines(options):
    """The adapter's words for a network with IPv6, appended to each variable's value (the profile's kept), unless
    the value already ends with them (the lines run again after a prepare step's $PROGON_ENV is loaded)."""
    if not options:
        return []
    lines = ['if [ "${%s:-}" = 1 ]; then' % IPV6_ENV]
    for name in sorted(options):
        words = q(options[name])
        lines.append('  case "${%s-}" in %s|*" "%s) ;; *) %s="${%s:+$%s }"%s; export %s ;; esac'
                     % (name, words, words, name, name, name, words, name))
    return lines + ["fi"]


def _netrc_lines(go_modules):
    """With netrc = true: make the mounted netrc reach the tools, also in child processes that set another HOME.

    NETRC names it for go's own HTTP client and curl-style tools; GIT_CONFIG_COUNT/KEY_0/VALUE_0 add a credential
    helper that reads it for git (unless the profile or image sets GIT_CONFIG_COUNT); a Go kind gets GONOSUMDB with
    the netrc's hosts (unless GOPRIVATE or GONOSUMDB is set): a private module missing from go.sum is otherwise
    checked against sum.golang.org, which cannot see it. Only paths and host names go into the environment.
    """
    lines = [
        "",
        "# Credentials for downloads (netrc = true)",
        # HOME is progon-server's absolute /work/home; a HOME with a quote is not written into the helper.
        "case \"$HOME\" in *\\'*) PROGON_NETRC= ;; /*) PROGON_NETRC=\"$HOME/.netrc\" ;; *) PROGON_NETRC= ;; esac",
        'if [ -n "$PROGON_NETRC" ] && [ -f "$PROGON_NETRC" ]; then',
        '  if [ -z "${NETRC+x}" ]; then export NETRC="$PROGON_NETRC"; fi',
        "  { printf \"#!/bin/sh\\nN='%s'\\n\" \"$PROGON_NETRC\"",
        "    cat <<'PROGON_GIT_CREDENTIAL_EOF'",
        GIT_CREDENTIAL_NETRC.strip("\n"),
        "PROGON_GIT_CREDENTIAL_EOF",
        '  } > "$W/git-credential-netrc" && chmod 755 "$W/git-credential-netrc" && if [ -z "${GIT_CONFIG_COUNT+x}" ]; then',
        '    export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=credential.helper GIT_CONFIG_VALUE_0="$W/git-credential-netrc"',
        "  fi",
    ]
    if go_modules:
        lines += [
            '  if [ -z "${GOPRIVATE+x}" ] && [ -z "${GONOSUMDB+x}" ]; then',
            '    PROGON_NETRC_HOSTS=$(awk %s "$PROGON_NETRC" 2>/dev/null)' % q(NETRC_HOSTS_AWK),
            '    if [ -n "$PROGON_NETRC_HOSTS" ]; then export GONOSUMDB="$PROGON_NETRC_HOSTS"; fi',
            "  fi",
        ]
    lines += ["fi"]
    return lines + _npm_credentials()


# The password of the first `machine` entry for the host in h: the netrc's words, entry by entry, in any layout.
NETRC_PASSWORD_AWK = (r"""{ for (i = 1; i <= NF; i++) { t = $i; if (p == "machine") { on = (t == h) }"""
                      r""" else if (t == "default") { on = 0 } else if (on && p == "password") { print t; exit } p = t } }""")


def _netrc_env_lines(netrc_env):
    """With netrc_env: NAME is exported with the password the netrc holds for the machine.

    For tools that read a token from the environment (npm's `${NAME}` in a project .npmrc). The value lives only in
    the runner's shell and the processes it starts; a machine without a password is logged and leaves NAME unset.
    """
    lines = []
    for name in sorted(netrc_env):
        host = netrc_env[name]
        lines += [
            "PROGON_NETRC_VALUE=\"\"",
            'if [ -n "$PROGON_NETRC" ] && [ -f "$PROGON_NETRC" ]; then PROGON_NETRC_VALUE=$(awk -v h=%s %s "$PROGON_NETRC" 2>/dev/null); fi'
            % (q(host), q(NETRC_PASSWORD_AWK)),
            'if [ -n "$PROGON_NETRC_VALUE" ]; then export %s="$PROGON_NETRC_VALUE"; else printf %s >> "$P/netrc.log"; fi'
            % (name, q("netrc_env: no password for machine %s in the netrc, %s is not set\n" % (host, name))),
        ]
    if lines:
        lines.append("unset PROGON_NETRC_VALUE")
    return lines


def _npm_credentials():
    """With netrc = true: give npm the netrc's credentials, when the image has node and the run has no .npmrc."""
    return [
        'if [ -f "$HOME/.netrc" ] && [ ! -e "$HOME/.npmrc" ] && command -v node >/dev/null 2>&1; then',
        "  node -e %s 2>> \"$P/netrc.log\" || printf 'npm credentials from the netrc not written\\n' >> \"$P/netrc.log\""
        % q(NPMRC_FROM_NETRC.strip()),
        "fi",
    ]


def _fixture_functions(profile, run_id):
    if not profile.fixture:
        return []
    # Container names are built from validated names: [a-z0-9_.-] only.
    names = " ".join(fixture_container(run_id, f) for f in profile.fixture)
    lines = [
        "",
        "PROGON_FIXTURES=%s" % q(names),
        "fixture_cleanup() {",
        # Bounded: a broker that does not answer must not hold the runner's end. After a stop, within what is left of
        # its budget (docker stop KILLs the runner 10 s after its TERM); with none left, the grant's release removes
        # the fixture.
        "  for c in $PROGON_FIXTURES; do",
        "    progon_until %d" % FIXTURE_REMOVE_SECONDS,
        '    if [ -n "${progon_stop_end:-}" ] && [ "$progon_t" -le "$(date +%s)" ]; then continue; fi',
        '    progon_bounded "$progon_t" docker rm -f -v "$c" >/dev/null 2>&1',
        "  done",
        "}",
        # A fixture that is not running cannot become ready: fail at once, with its exit code
        # and the tail of its log; the last line of fixture.log is the stage's one-line reason.
        # `fixture_alive CONTAINER NAME DEADLINE`: its calls to the broker end by DEADLINE too. A check cut short by it
        # returns 1 and decides nothing: the caller fails the stage with its own reason (never taken for running).
        "fixture_alive() {",
        # Through a file, not $(...): a process the stopped command leaves behind would hold a pipe open.
        "  if progon_bounded \"$3\" docker inspect -f '{{.State.Status}} {{.State.ExitCode}}' \"$1\""
        " > \"$W/fixture-state\" 2>> \"$P/fixture.log\"; then state=$(cat \"$W/fixture-state\"); else state='missing -'; fi",
        '  if [ -f "$W/bounded-stopped" ]; then return 1; fi',
        "  case \"$state\" in",
        "    running*) return 0 ;;",
        "  esac",
        "  printf 'last lines of the %s log:\\n' \"$2\" >> \"$P/fixture.log\"",
        "  progon_bounded \"$3\" docker logs --tail 30 \"$1\" >> \"$P/fixture.log\" 2>&1",
        "  printf 'fixture %s is not running: %s, exit code %s; its log is in fixture.log\\n'"
        " \"$2\" \"${state%% *}\" \"${state#* }\" >> \"$P/fixture.log\"",
        "  stage_fail 1",
        "}",
    ]
    for fixture in profile.fixture:
        container = fixture_container(run_id, fixture)
        first_network = "@INTERNAL@" if getattr(fixture, "network", "request") == "internal" else "@NETWORK@"
        argv = ["docker", "run", "-d", "--name", container, "--cpus", fixture.cpu, "--memory",
                "%dm" % fixture.memory_mib, "--network", first_network, "--network-alias", fixture.name]
        for alias in getattr(fixture, "aliases", []):
            argv += ["--network-alias", alias]
        for name in sorted(fixture.env):
            argv += ["-e", "%s=%s" % (name, fixture.env[name])]
        for path in fixture.tmpfs:
            argv += ["--tmpfs", path]
        argv.append(fixture.image)
        argv += fixture.command
        shell_network = {"@NETWORK@": '"$PROGON_NETWORK"', "@INTERNAL@": '"$PROGON_NETWORK_INTERNAL"'}
        run_line = " ".join(shell_network.get(a) or q(a) for a in argv)
        lines += ["fixture_start_%s() {" % _ident(fixture.name)]
        if fixture.pull:
            lines.append("  run_step docker pull %s" % q(fixture.image))
        lines.append("  run_step %s" % run_line)
        if getattr(fixture, "network", "request") == "both":
            # The bridge between the two networks: reachable from the runner and from the internal network.
            connect = ["docker", "network", "connect", "--alias", fixture.name]
            for alias in getattr(fixture, "aliases", []):
                connect += ["--alias", alias]
            lines.append("  run_step %s \"$PROGON_NETWORK_INTERNAL\" %s" % (" ".join(q(a) for a in connect), q(container)))
        lines.append("  export %s=%s" % (fixture_env_name(fixture), q(container)))
        if fixture.ready:
            ready = " ".join(q(a) for a in ["docker", "exec", container] + fixture.ready)
            not_ready = ("printf 'fixture %s not ready after %d s\\n' >> \"$P/fixture.log\"; stage_fail 1"
                         % (fixture.name, fixture.ready_timeout_seconds))
            # One deadline for everything of the wait: each attempt, the check that the fixture still runs, the pause;
            # no attempt begins after it (an attempt through the broker can itself take seconds, or hang).
            lines += [
                "  started=$(date +%s)",
                "  deadline=$((started + %d))" % fixture.ready_timeout_seconds,
                "  activity %s" % q("fixture %s: waiting for ready, 0/%d s" % (fixture.name, fixture.ready_timeout_seconds)),
                "  while :; do",
                # No attempt begins at or after the deadline: one that succeeded then would end the wait late.
                '    if [ "$(date +%%s)" -ge "$deadline" ]; then %s; fi' % not_ready,
                '    if progon_bounded "$deadline" %s >> "$P/fixture.log" 2>&1; then break; fi' % ready,
                "    activity \"fixture %s: waiting for ready, $(( $(date +%%s) - started ))/%d s, last: $(last_log_line"
                " fixture)\"" % (fixture.name, fixture.ready_timeout_seconds),
                '    if [ -f "$W/bounded-stopped" ]; then'
                " printf 'ready attempt stopped at the ready timeout\\n' >> \"$P/fixture.log\"; fi",
                '    if [ "$(date +%%s)" -ge "$deadline" ]; then %s; fi' % not_ready,
                '    fixture_alive %s %s "$deadline" || { %s; }' % (q(container), q(fixture.name), not_ready),
                '    if [ "$(date +%%s)" -ge "$deadline" ]; then %s; fi' % not_ready,
                "    sleep 1",
                "  done",
            ]
        else:
            lines.append('  fixture_alive %s %s "$(( $(date +%%s) + %d ))" || { printf %s >> "$P/fixture.log"; stage_fail 1; }'
                         % (q(container), q(fixture.name), FIXTURE_CHECK_SECONDS,
                            q("fixture %s: its state could not be read within %d s\n"
                              % (fixture.name, FIXTURE_CHECK_SECONDS))))
        for step in fixture.init:
            lines.append("  run_step %s" % " ".join(q(a) for a in ["docker", "exec", container] + step))
        lines.append("}")
    return lines
