"""Run orchestration: profile + snapshot + overrides → progon-server grant → report.

`prepare` does everything that needs no VM (validation, snapshot, generated
script and request) and writes `plan.json`. `supervise` acquires a grant,
prepares the image, uploads the snapshot, starts the runner, streams
progress, collects the results and releases the grant (progon.server). A
background run is `supervise` in a detached process.
"""

import base64
import errno
import fcntl
import json
import math
import re
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from . import (VERSION, acceptance, archive, cpu, death, debts, diagnostics, files, images, memory, model, policy,
              reach, registry, resume, retention, script, server, sources, state, store)
from . import since as since_module
from .adapters import get_adapter, place
from .adapters.base import STATE_OK, Export
from .config import read_netrc
from . import errors
from .errors import EXIT_GREEN, ProgonError
from .adapters.base import MUTANTS_FILE
from .adapters.mutation import INITIAL_RUN
from .live import (QUIET_SHOWN_SECONDS, STAGES_FILE, ProgressPrinter, Quiet, broker_snapshot, live_state, parse_mutants,
                   parse_stages, quiet_text, snapshot)
from .snapshot import HISTORY_BUNDLE, build_snapshot, copy_checked, history_bundle, repository_name, secret_of
from .summary import KILLED_TESTS, image_line, summary_lines, verdict

SERVER_DIR = "server"
CALLS_LOG = "server/calls.log"
LIVE_ERRORS = "server/live-errors.txt"
DIAGNOSTICS_FILE = "server/diagnostics.json"
LIVE_STATE = "live-state.json"
KEPT_FILES = retention.KEPT_ASIDE  # where an earlier client's cleanup held results/<adapter>/files (put back now)
# The broker diagnostics are read at most this often: each read is one more SSH call.
DIAGNOSTICS_INTERVAL = 30
# Consecutive failed `wait` calls (no reply, or retryable) after which the run is given up.
WAIT_FAILURES_MAX = 5
REASON_MAX = 300
VM_REASON_MAX = 300  # one VM's part of a refusal line: the line keeps every VM, so it is bounded by VM, not as a whole
TAIL_LINES = 50  # kept per failed stage; the summary shows the last few
TAIL_WIDTH = 300
DROPPED_WARNING = ("older container records were dropped; an OOM kill among them is not visible: "
                   "update progon-server")
RUNNER_CONTAINER = "run"  # the runner's name in the grant diagnostics (progon-server's run container)
# How long the end of a run waits for the reclaim of a grant a silent VM may hold, after the run's own release.
RECLAIM_WAIT_SECONDS = 30
# Results that found the client's disk full stay on the VM while the grant is held (_collect_results): the free space
# is looked at this often, and they are fetched again once it has grown by this much since the failed attempt, while
# the grant's lease has this much left.
RESULTS_ROOM_PAUSE = 30
RESULTS_ROOM_GROWTH = 1024 * 1024
RESULTS_ROOM_RETRY = 300  # results waiting for room are fetched again at least this often, grown or not
RESULTS_LAST_FETCH = 120  # the last fetch of results waiting for room starts this long before the lease's end
RESULTS_SAVE_WAIT = 60  # how long final publication can wait for room after the grant is released
RESULTS_SAVE_RETRY = 5
LEASE_MARGIN_SECONDS = 60
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def prepare(config, profile, adapter, selection, run_options, run_id=None, group=None, room=None):
    """Validate, snapshot and write the plan. No VM is contacted. Returns the run directory.

    `group` ({"id", "part", "parts"}) marks a part of a split run (progon.group). `room(bytes, run_dir)` is given what
    the finished snapshot takes on disk, before the plan is written: its refusal (retention.ensure_room) removes the
    run.
    """
    # The netrc file goes to the VM only as a secret (`build_spec`), never with the sources: every file copied into
    # the snapshot (sources, baseline patch, kept state) is checked on the descriptor it is copied from, the history
    # bundle by its objects, the `--since` patch where it is made.
    secret = secret_of(config.netrc_file, "run.netrc_file")
    if run_id is None:
        run_id, run_dir = store.create_new_run_dir(config.runs_dir, config.groups_dir, profile.project,
                                                   profile.kind)
    else:
        run_dir = store.create_run_dir(config.runs_dir, run_id)
    split = group if group and not group.get("independent") else None
    try:
        src = run_dir / "src"
        snapshot_files = {} if adapter.kind == "mutation" else None
        snapshot_meta = build_snapshot(profile.sources, src, profile.max_snapshot_mib, secret, origins=snapshot_files)
        tooling = src / script.SCRIPT_DIR
        try:
            tooling.mkdir()
        except FileExistsError:
            raise ProgonError("snapshot", "the snapshot already contains %s; the generated runner needs that path"
                              % script.SCRIPT_DIR) from None
        baseline_patch = None
        if run_options.get("baseline_without"):
            patch = Path(run_options["baseline_without"])
            if not patch.is_file():
                raise ProgonError("baseline", "patch %s does not exist" % patch)
            copy_checked(patch, tooling / "baseline.patch", secret, "is the --baseline-without patch",
                         "name the patch file instead", follow=True)
            baseline_patch = "/work/repo/%s/baseline.patch" % script.SCRIPT_DIR
        if selection.get("lines"):
            # A line selection: a synthetic base that differs from the snapshot on the selected lines only.
            patch, table = since_module.lines_base(src, selection["lines"])
            (tooling / script.SINCE_PATCH).write_bytes(patch)
            (tooling / since_module.LINES_FILE).write_bytes(table)
        elif run_options.get("since_patch") is not None and since_module.sends_patch(selection):
            (tooling / script.SINCE_PATCH).write_bytes(run_options["since_patch"])
        if profile.git_history:
            history_bundle(Path(profile.sources[0]["repo"]), tooling / HISTORY_BUNDLE, secret)
        retry_files = adapter.resume_files(profile) if getattr(profile, "incremental", True) and not baseline_patch else []
        if retry_files:
            selection["resume"] = True
        if run_options.get("no_split"):
            selection["budget_disabled"] = True
        for name, data in adapter.snapshot_extras(profile, selection, src).items():
            (tooling / name).write_bytes(data)
        image_folders = None
        if profile.image_build:
            # the folders fixed when the profile was resolved, written once: a group's parts share the group's copy
            description = profile.image_description or images.describe(
                profile.file, profile.image_build, profile.image_build_timeout_seconds, secret)
            stored = images.write(description, Path(config.groups_dir) / split["id"] if split else run_dir)
            image_folders = dict(description.document(), dir=str(stored))
        retry = None
        if retry_files:
            resume_scope = run_options.get("resume_scope")
            exact, scope, planning = resume.source_keys(
                src, profile, selection, run_options.get("narrowing", ()), resume_scope, image_folders)
            retry = {"source": exact, "scope": scope if adapter.resume_across_parts else None, "planning": planning,
                     "files": retry_files, "fresh": bool(run_options.get("fresh")),
                     "room": profile.max_snapshot_mib * 1024 * 1024 - retention.dir_bytes(src)}
        state_files = state.files(adapter, profile, selection)
        state_dir = state.directory(config.home, profile.project, profile.kind)
        sources = [state_dir]
        if split is not None:
            # A part keeps its own state; its first run may start from the project's unsplit state.
            sources = [state.part_directory(state_dir, selection), state_dir]
            state_dir = sources[0]
        restored = []
        restored_from = None
        dropped = 0
        if state_files and not run_options.get("fresh"):
            # The kept state is uploaded with the sources, under the same limit; the copy stops once it is exceeded.
            state_room = max(profile.max_snapshot_mib * 1024 * 1024 - snapshot_meta["bytes"], 0)
            try:
                restored, origins = state.restore_first(sources, state_files, tooling / state.SNAPSHOT_DIR, secret,
                                                        max_bytes=state_room)
            except state.TooLarge as exc:
                raise ProgonError("snapshot", "the sources (%d bytes) and the kept state (over %d bytes, in %s) exceed "
                                              "snapshot.max_mib=%d; raise snapshot.max_mib, or run with --fresh"
                                  % (snapshot_meta["bytes"], exc.args[0], ", ".join(str(s) for s in sources),
                                     profile.max_snapshot_mib)) from None
            restored_from = state.describe_origins(origins) if origins else None
            for name in restored:
                # Only Killed and Timeout results are reused: a survivor is tested again, as a strengthened test must
                # be able to kill it.
                dropped += adapter.prune_state(name, tooling / state.SNAPSHOT_DIR / name.rstrip("/"))
            # A kept file the adapter could not read is not sent (prune_state removed it): it was not restored.
            restored = [n for n in restored if (tooling / state.SNAPSHOT_DIR / n.rstrip("/")).exists()]
        text = script.generate(profile, adapter, selection, run_id, adapter.name, baseline_patch=baseline_patch,
                               narrowing=run_options.get("narrowing", ()))
        entry = tooling / script.SCRIPT_NAME
        entry.write_text(text, encoding="utf-8")  # whatever the client's locale: $PROGON_NARROWING is UTF-8
        os.chmod(entry, 0o755)
        spec = build_spec(config, profile, run_id)
        # The owner's base the run's outcome goes to its VM with (protocol §3 `report`); a run.json prepared before
        # it has none and sends no outcome.
        spec["owner_base"] = config.owner_base
        # Where the run's sources come from, named in its grant (protocol §3 `acquire --repository`): the first
        # source's repository, the project's own (snapshot.repository_name); sent only to a server that takes it.
        repository = repository_name(profile.sources[0]["repo"])
        if repository is not None:
            spec["repository"] = repository
        # The files under repo/ the adapter declares for the results archive (server/docs/protocol.md, "Declared
        # exports"): asked here, where the profile and the selection are known, and sent only to a server that takes
        # them (_run_grant).
        spec["export_paths"] = list(adapter.export_paths(
            profile, selection, script.test_context(profile, adapter.name, script.Paths())))
        if profile.files:
            # The project's files the profile names go with them (progon.files), into results/<adapter>/files/.
            spec["files"] = {"patterns": list(profile.files), "workdir": profile.workdir}
            sent = files.export_patterns(spec["export_paths"], profile.files, profile.workdir)
            if len(sent) > files.EXPORT_PATTERNS_MAX:
                raise ProgonError("profile", "%s: kind.%s.files: with the adapter's own %d pattern(s) the run would "
                                             "declare %d, the server takes at most %d"
                                  % (profile.file, profile.kind, len(spec["export_paths"]), len(sent),
                                     files.EXPORT_PATTERNS_MAX))
        store.write_json(run_dir / "run.json", spec)
        plan = {
            "run_id": run_id,
            "progon_version": VERSION,
            "project": profile.project,
            "kind": profile.kind,
            "profile": str(profile.file),
            "adapter": adapter.name,
            "options": profile.options,
            "selection": selection,
            "selection_text": adapter.describe_selection(selection),
            "interval": profile.progress_interval_seconds,
            "timeout_seconds": profile.timeout_seconds,
            "stall_timeout_seconds": profile.stall_timeout_seconds,
            "broker_refusal": profile.broker_refusal,
            "keep": bool(run_options.get("keep")),
            "tests_policy": {"ignore": list(profile.ignore_tests), "skipped": profile.skipped,
                             "skipped_allow": list(profile.skipped_allow)},
            "background": bool(run_options.get("background")),
            "baseline": bool(baseline_patch),
            "state": {"files": state_files, "dir": str(state_dir), "restored": restored,
                      "restored_from": restored_from, "dropped": dropped, "fresh": bool(run_options.get("fresh"))},
            "snapshot": snapshot_meta,
            "launcher": {"pid": os.getpid(), "identity": store.process_identity(os.getpid())},
            "created": time.time(),
        }
        if group:
            plan["group"] = group
        if retry:
            plan["resume"] = retry
        if image_folders is not None:
            plan["images"] = image_folders
        if run_options.get("work"):
            plan["work"] = run_options["work"]  # the weight of the units: the next run's time estimate (progon.estimate)
        if snapshot_files is not None:
            plan["context"] = run_context(profile, adapter, selection, split)
            store.write_json(run_dir / SNAPSHOT_FILES, snapshot_files)
        if room is not None:
            # the snapshot as sent: sources, history bundle, kept state, the runner script
            room(retention.dir_bytes(src), run_dir)
        store.write_json(run_dir / "plan.json", plan)
        # the owner the run asks with, kept in the state the cleanup leaves: `status --json` shows it after the run
        store.update_state(run_dir, status="prepared", owner=spec["owner"])
        return run_dir
    except BaseException:
        store.remove_tree(run_dir / "src")
        if not (run_dir / "plan.json").exists():
            store.remove_tree(run_dir)
        raise


CONTEXT_FORMAT = 1  # the form of a plan's `context`
SNAPSHOT_FILES = "snapshot-files.json"  # which source put each entry of the snapshot (build_snapshot's origins)


def run_context(profile, adapter, selection, group=None):
    """What a mutation run's mutants are matched in (`plan["context"]`, client/docs/model.md "Run context"): the
    project, kind, owner profile's absolute path, working directory, run mode, tool and sources. Repositories
    are relative to the owner's profile directory, including for readers that ignore `registry_profile`."""
    profile_file = Path(profile.file).resolve()
    sources = [{"index": index, "dest": source["dest"],
                "repo": Path(os.path.relpath(source["repo"], profile_file.parent)).as_posix(),
                "exclude": list(source["exclude"])}
               for index, source in enumerate(profile.sources)]
    context = {"format": CONTEXT_FORMAT, "project": profile.project, "kind": profile.kind, "profile": str(profile_file),
               "workdir": profile.workdir_as_written, "mode": selection.get("mode"), "tool": adapter.name,
               "sources": sources, "group": group["id"] if group else None,
               "registry_profile": str(getattr(profile, "registry_profile", None) or profile_file)}
    return registry.owned(context)


def build_spec(config, profile, run_id):
    """The request (`acquire`) and the runner spec (`start`, protocol §3) of a run."""
    runner = {
        "image": profile.image,
        "command": ["sh", "/work/repo/%s/%s" % (script.SCRIPT_DIR, script.SCRIPT_NAME)],
        "cpu": profile.cpu,
        "memory_mib": profile.memory_mib,
        "environment": {},
        # The broker's containers are reached over the grant network, so the broker implies it, as fixtures do.
        "network": "grant" if (profile.uses_broker or profile.network == "grant") else "none",
        "broker": profile.uses_broker,
        "gateway": bool(profile.host_gateway),
        "relay": bool(profile.port_relay),
        "nuget_cache": bool(profile.nuget_cache),
        "timeout_seconds": profile.timeout_seconds,
    }
    if profile.pids_limit is not None:
        runner["pids_limit"] = profile.pids_limit
    if profile.runner_alias:
        runner["network_alias"] = profile.runner_alias
    if profile.buildkit:
        # The request's own BuildKit daemon for `docker buildx` (progon-server 0.5.0), within the budget below.
        runner["buildkit"] = {"cpu": profile.buildkit_cpu, "memory_mib": profile.buildkit_memory_mib}
    spec = {
        "owner": config.owner,
        "project": profile.project,
        "task": "progon %s %s" % (profile.kind, run_id),
        "request_key": run_id,
        # The grant holds the runner, every fixture and the room for what the run starts through the broker.
        "budget": {"cpu": round(profile.budget_cpu(), 3), "memory_mib": math.ceil(profile.budget_memory_mib()),
                   "disk_mib": profile.disk_gib * 1024},
        "quota_wait_seconds": profile.quota_wait_seconds or 0,
        "prepare_image": bool(profile.prepare_image),
        "runner": runner,
    }
    if profile.image_setup:
        spec["image_setup"] = list(profile.image_setup)
    if getattr(profile, "netrc", False):
        # Only the path: the content is read when the run sends it and is never written under the run directory.
        spec["netrc_file"] = config.require_netrc()
    return spec


def supervise(config, run_dir, emit, transport=None, clock=time, cancelled=False):
    """Execute a prepared run to its end. Returns the exit code; never raises ProgonError.

    `cancelled`: the run was cancelled before it started; it ends cancelled, without a VM. `transport` and `clock`
    replace SSH and time (tests).
    """
    run_dir = Path(run_dir)
    plan = store.read_json(run_dir / "plan.json")
    adapter = get_adapter(plan["adapter"])
    started = clock.monotonic()
    store.update_state(run_dir, status="running", pid=os.getpid(), pid_identity=store.process_identity(os.getpid()),
                       started=time.time())
    report = model.new_report({
        "run_id": plan["run_id"], "project": plan["project"], "kind": plan["kind"], "adapter": plan["adapter"],
        "selection": plan["selection_text"], "snapshot": plan["snapshot"], "progon_version": VERSION,
    })
    if (plan.get("selection") or {}).get("targets"):
        report["meta"]["targets"] = list(plan["selection"]["targets"])
    since_files = ((plan.get("selection") or {}).get("since") or {}).get("files")
    if since_files:
        report["meta"]["since_files"] = list(since_files)
    outcome = None
    activity = None
    live_broker = None
    delivery = None
    terminate = {"requested": cancelled}
    kept = plan.get("state") or {}
    if kept.get("restored"):
        emit("incremental state: reusing %s (--fresh ignores it)%s"
             % (kept.get("restored_from") or "%s from %s" % (", ".join(kept["restored"]), kept["dir"]),
                "; %d kept result(s) other than Killed and Timeout dropped, they are tested again" % kept["dropped"]
                if kept.get("dropped") else ""))

    def on_signal(signum, frame):
        terminate["requested"] = True

    previous = {sig: signal.signal(sig, on_signal) for sig in (signal.SIGINT, signal.SIGTERM)}
    ended = {}  # the moment the remote part of the run ended, before its announcement's withdrawals are awaited
    try:
        try:
            # grants earlier runs here could not release, freed before this run asks for one (progon.debts); a cancel
            # meanwhile stops it, and the run ends as cancelled
            if not cancelled:
                debts.settle(config, transport, interrupted=lambda: terminate["requested"])
                config.require_vm()
            if transport is None and not cancelled:
                transport = server.SshTransport(server.load_environment(config.env_script))
            outcome, activity, live_broker, delivery = _run_remote(config, transport, run_dir, plan, emit, terminate,
                                                                   started, clock, ended)
        except ProgonError as exc:
            report["stages"].append(model.new_stage(exc.stage, "fail", exc.reason, exc.log))
        except Exception as exc:  # noqa: BLE001 - a defect of progon still ends the run with a report and a state
            # A grant it holds is released by _run_remote on the way out.
            report["stages"].append(model.new_stage("collection", "fail", "during the run: %s"
                                                    % retention.no_space_text(run_dir)) if retention.no_space(exc)
                                    else model.new_stage("server", "fail", _internal_text("during the run", exc)))
        report["meta"]["seconds"] = int(ended.get("at", clock.monotonic()) - started)
        try:
            _finalize(report, run_dir, plan, adapter, outcome, terminate["requested"], activity, live_broker)
            resume.keep(report, run_dir, plan, adapter, outcome or {})
            _keep_state(report, run_dir, plan, adapter, bool(outcome and outcome.get("results_whole")))
        except Exception as exc:  # noqa: BLE001 - the run still ends: a report, a summary, the state `finished`
            report["stages"].append(model.new_stage("collection", "fail", "while finishing the run: %s"
                                                    % retention.no_space_text(run_dir)) if retention.no_space(exc)
                                    else model.new_stage("collection", "fail",
                                                         _internal_text("while finishing the run", exc)))
        # A late cancel must not kill the process while the completed report exists only in memory.
        lines, code = summary_lines(report)
        # Record the space an intact result took before _cleanup so the next run can budget for it.
        recorded = {}
        if outcome and outcome.get("results_whole"):
            recorded["results_disk_bytes"] = retention.dir_bytes(run_dir / "results") + retention.dir_bytes(
                run_dir / files.ASIDE) + retention.dir_bytes(run_dir / resume.COMPLETED_PART)
        # Collection and mutant fingerprinting are done. Free the snapshot before trying the final writes.
        try:
            store.remove_tree(run_dir / "src")
        except OSError:
            pass
        if not _publish_result(config, run_dir, report, lines, code, recorded, emit, clock):
            return errors.EXIT_INFRASTRUCTURE  # preserve any raw results at the client
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    try:
        for line in lines:
            emit(line, final=True)
    except OSError:
        pass  # a background run's progress.log on a full disk: the summary is in summary.txt
    printed = clock.monotonic()  # the budget counts from the summary's last line
    # Only now, the summary printed: the outcome goes to the VM beside the rest, within REPORT_BUDGET_SECONDS of it.
    sender = _send_outcome(delivery, report, printed + REPORT_BUDGET_SECONDS, clock)
    try:
        _cleanup(run_dir, plan, code, report["meta"].get("files"))
    except OSError:
        pass  # temporary files left behind are not the result
    _notify(config, run_dir, plan, code)
    if sender is not None:
        # the process waits for it no longer than the budget's rest; past it, a hung ssh is left to end with it
        sender.join(max(0.0, printed + REPORT_BUDGET_SECONDS - clock.monotonic()))
    return code


def _publish_result(config, run_dir, report, lines, code, recorded, emit, clock):
    """Keep the completed report in memory and give its local records one shared retry budget on ENOSPC."""
    deadline = None

    def save(write, *args, **kwargs):
        nonlocal deadline
        while True:
            try:
                write(*args, **kwargs)
                return
            except OSError as exc:
                if not retention.no_space(exc):
                    raise
                now = clock.monotonic()
                if deadline is None:
                    deadline = now + RESULTS_SAVE_WAIT
                    LocalWrites().spare(emit, "results: waiting for room to save the run report; %s"
                                        % retention.no_space_text(run_dir))
                if now >= deadline:
                    raise
                clock.sleep(min(RESULTS_SAVE_RETRY, deadline - now))

    def write_summary():
        with store.atomic_file(run_dir / "summary.txt") as temporary:
            temporary.write_text("\n".join(lines) + "\n")

    try:
        save(model.write_report, run_dir / "report.json", report)
        # The lines of accepting as they stand at the end; `show`, `wait` and `status` count them again.
        lines.extend(acceptance.tail_or_warning(config, run_dir.name, report, finishing=run_dir) or [])
        save(write_summary)
        save(lambda: store.update_state(run_dir, status="finished", exit=code, finished=time.time(), **recorded))
    except OSError as exc:
        if not retention.no_space(exc):
            raise
        try:
            print("progon: cannot finish saving %s: %s" % (run_dir.name, retention.no_space_text(run_dir)),
                  file=sys.stderr, flush=True)
        except OSError:
            pass  # stderr can be redirected to a file on the same full disk
        return False
    return True


# How long after the summary's last line the client's outcome may hold the process (its `report` call included):
# below the 10 s the run promises, so that the end of the interpreter after it still fits in them.
REPORT_BUDGET_SECONDS = 9.5


def _send_outcome(delivery, report, deadline, clock):
    """Start telling the grant's VM the run's outcome (protocol §3 `report`) in a daemon thread: the verdict label
    as the summary printed it, the test counters, the seconds waited for quota and the owner's base. The call gets
    what is left of the budget until `deadline`; a failure is written to the run's calls.log only. None when there
    is nothing to send (no grant, a VM without `report`, a run.json without `owner_base`)."""
    if delivery is None:
        return None
    _, overall = model.totals(report["results"]["tests"])
    counts = {name: overall[name] for name in server.COUNTERS}
    label = verdict(report)[1]

    def send():
        left = deadline - clock.monotonic()
        try:
            if left <= 0:
                raise server.ServerError(delivery["grant"].server.label, "report", server.CALL_TIMEOUT,
                                         "no time left of the %g s after the summary" % REPORT_BUDGET_SECONDS)
            delivery["grant"].report(label, delivery["waited"], delivery["base"], counts, timeout=left)
        except Exception as exc:  # noqa: BLE001 - the outcome is a record for `stats`; the run is over and shown
            delivery["log"]("report not sent: %s: %s" % (type(exc).__name__, " ".join(str(exc).split())[:200]))

    thread = threading.Thread(target=send, name="progon-report", daemon=True)
    try:
        thread.start()
    except Exception as exc:  # noqa: BLE001 - e.g. no thread can be made: the outcome is not delivered, nothing else
        delivery["log"]("report not sent: %s: %s" % (type(exc).__name__, " ".join(str(exc).split())[:200]))
        return None
    return thread


_IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")


def image_meta(reference, reply):
    """`report.json`'s meta.image of an `image` reply (protocol §3): the reference, the image the run uses (`id`; a
    setup build's base), its registry digest, when the server last checked the tag with its registry, whether that
    check found a newer image (`refreshed`), and `check_failed` (why the registry could not be asked: the run used
    the image the VM had). A server before these fields answers only the id."""
    meta = {"reference": reference, "id": reply.get("image_id"), "digest": reply.get("repo_digest"),
            "checked_at": reply.get("checked_at"), "refreshed": bool(reply.get("refreshed"))}
    if reply.get("check_failed"):
        meta["check_failed"] = reply["check_failed"]
    return meta


def new_outcome():
    """What the server side of a run came to; `_finalize` turns it into stages."""
    return {"vm": None, "grant_id": None, "cleanup": None, "run_state": None, "error": None, "refusal": None,
            "container_exit": None, "oom_killed": False, "notes": [], "image": None,
            # OOM-killed containers any diagnostics read saw, {name: exit code}: a later read may no longer list them.
            "oom_containers": {}, "broker": False, "diagnostics_error": None,
            # A diagnostics read said the server dropped container records: an OOM kill may be among them.
            "containers_dropped": False,
            # The server's own count of OOM-killed containers of the grant and the latest one's name; None from a
            # server without them (progon-server older than the fields).
            "oom_total": None, "last_oom": None,
            # The client's stop: confirmed by the server; when the container ended, as a wait after it said.
            "stop_confirmed": False, "finished_at": None}


class LocalWrites:
    """The records a run writes on the client's disk while it holds a grant: its progress lines, its live state and
    live errors, the VM and grant in its state. A full disk drops such a write, counted in `dropped`, and the run goes
    on: the run on the VM and its results do not depend on them. Any other failure is raised."""

    def __init__(self):
        self.dropped = 0

    def spare(self, write, *args, **kwargs):
        """`write(*args, **kwargs)`; whether it was written."""
        try:
            write(*args, **kwargs)
        except OSError as exc:
            if not retention.no_space(exc):
                raise
            self.dropped += 1
            return False
        return True

    def emitter(self, emit):
        """`emit` whose line a full disk drops (a background run's progress.log)."""
        return lambda line, final=False: self.spare(emit, line, final=final)


def _error(stage, reason):
    return {"stage": stage, "reason": reason}


def _server_error(stage, exc):
    """A failed call as an outcome error. `client_outdated` is stage `config` (exit 64), with the same advice as the
    check before the run (cli.outdated_advice): this client's update, or for an older server, the VM's.

    A code progon has advice for (REFUSAL_ADVICE) carries it after the call's line.
    """
    if isinstance(exc, server.ClientOutdated):
        from .cli import outdated_advice
        return _error("config", outdated_advice(exc.label, exc.details))
    advice = REFUSAL_ADVICE.get(exc.code)
    return _error(stage, exc.line() + ("; " + advice if advice else ""))


def _run_remote(config, transport, run_dir, plan, emit, terminate, started, clock=time, ended=None):
    """Acquire, run and release one grant. Returns (outcome, last activity line, last live broker digest, delivery):
    delivery the grant, the seconds waited for quota and the owner's base for its outcome after the summary, or
    None.

    An image stage that fails for a resource of its VM (server.VM_RESOURCE_CODES: the builder, the disk after
    eviction) moves the run on: its grant is released, that VM is left out, and the same call acquires on the rest of
    the pool, within what is left of the quota wait. A failure of the description or a closed grant ends the run as
    before, and so does a grant whose release failed (it still holds that VM). With no VM left, the run ends with the
    last such failure, naming every VM it was tried on with the numbers each gave and why the rest took no grant."""
    if terminate["requested"]:
        # cancelled before any grant was asked for (while earlier debts were settled): none is
        outcome = new_outcome()
        outcome["run_state"] = "interrupted"
        return outcome, None, None, None
    spec = store.read_json(run_dir / "run.json")
    # Read before any VM contact, so a file gone since the run was prepared fails as configuration.
    netrc = read_netrc(spec["netrc_file"]) if spec.get("netrc_file") else None
    (run_dir / SERVER_DIR).mkdir(exist_ok=True)
    calls = run_dir / CALLS_LOG
    writes = LocalWrites()
    emit = writes.emitter(emit)

    def log(line):
        # A record only: a failed write (a full disk) must not end the run between an acquire and its release.
        try:
            with open(calls, "a", encoding="utf-8") as handle:
                handle.write("%s %s\n" % (time.strftime("%H:%M:%S", time.gmtime()), line))
        except OSError:
            pass

    # the run's wall clock, when it keeps one, is the one a grant's activation deadline counts in (progon.sources)
    servers = server.servers_from(config, transport, log, reach.HostMemory(config.home),
                                  clock=getattr(clock, "time", time.time))
    printer = ProgressPrinter(emit, plan["interval"])
    interrupted = lambda: terminate["requested"]  # noqa: E731
    quota_wait = spec["quota_wait_seconds"]
    if quota_wait:
        printer.activity = "waiting for a grant, up to %d s for VM capacity" % quota_wait

    def on_wait(line):
        printer.activity = line
        printer.heartbeat(int(clock.monotonic() - started))

    def hold(srv, grant):
        # the grant's release debt, from its acquire until its release (progon.debts)
        return debts.Hold.open(config.home, srv, grant, plan["run_id"], spec["owner"])

    budget = spec["budget"]
    request = {"owner": spec["owner"], "request_key": spec["request_key"], "project": spec["project"],
               "task": spec["task"], "cpu": budget["cpu"], "memory_mib": budget["memory_mib"],
               "disk_mib": budget["disk_mib"]}
    if plan.get("images"):
        request["image_build"] = True  # only a VM that can build project images (server.acquire)
    if spec.get("repository"):
        request["repository"] = spec["repository"]  # only to a VM whose status names the feature (server.acquire)
    asked = clock.monotonic()
    # One wait for quota per run, announced to the VMs that take it (server.WaitAnnouncer): its kind is the second word
    # of the task, which this module writes as `progon <kind> <run id>`.
    announcer = server.WaitAnnouncer(spec["owner"], spec["project"], spec["task"].split()[1], spec["request_key"],
                                     budget["cpu"], budget["memory_mib"], budget["disk_mib"], asked, clock)

    def attempt(pool, wait, choice):
        """Acquire on `pool`, run and release: ((outcome, activity, broker digest, delivery), the VM or None when
        no grant was made)."""
        outcome = new_outcome()
        # The wait ends with the acquire's return: the announcement is withdrawn at once, in parallel with the rest.
        try:
            chosen, grant = server.acquire(pool, request, wait, on_wait, interrupted, clock, choice, announcer)
        except server.Refused as exc:
            announcer.withdraw()
            if exc.capacity_line:
                log("refused: " + exc.capacity_line)
            outcome["refusal"] = exc.refusal
            outcome["notes"] = _reclaimed_notes(choice, request, None, log, hold)
            return (outcome, printer.activity, None, None), None
        except server.Interrupted:
            announcer.withdraw()
            outcome["run_state"] = "interrupted"
            outcome["notes"] = _reclaimed_notes(choice, request, None, log, hold)
            return (outcome, printer.activity, None, None), None
        except server.ServerError as exc:
            announcer.withdraw()
            outcome["error"] = _server_error("quota", exc)
            outcome["notes"] = _reclaimed_notes(choice, request, None, log, hold)
            return (outcome, printer.activity, None, None), None
        # The wait for quota: from the search's start to the reply of the grant the run takes, every attempt and VM.
        # The grant (with the token of its latest reply) outlives its release and debt for the outcome after the
        # summary; a reclaimed or a debt's grant never gets one.
        delivery = None
        if grant.takes_report and spec.get("owner_base"):
            delivery = {"grant": grant, "waited": int(round(max(0.0, clock.monotonic() - asked))),
                        "base": spec["owner_base"], "log": log}
        # From here the grant is released whatever happens, an error of progon included; until then it is a debt.
        debt = hold(chosen, grant)
        reclaims = {}
        try:
            announcer.withdraw()
            reclaims = _start_reclaims(choice, request, log, hold)
            outcome["vm"], outcome["grant_id"] = chosen.label, grant.grant_id
            outcome["vm_host"] = chosen.hostname
            emit("run %s: on %s, grant %s" % (plan["run_id"], chosen.display_label, grant.grant_id))
            writes.spare(store.update_state, run_dir, vm=chosen.label, vm_host=chosen.hostname, grant_id=grant.grant_id)
            printer.activity = "grant ready; preparing the runner (image, sources)"
            outcome["broker"] = bool(spec["runner"].get("broker"))
            _run_grant(grant, spec, run_dir, plan, emit, interrupted, printer, outcome, started, clock, log, netrc,
                       writes, resume_secret=config.netrc_file)
        finally:
            outcome["local_writes_dropped"] = writes.dropped
            outcome["cleanup"] = _release(grant, emit, clock)
            if outcome["cleanup"].startswith(RELEASE_FAILED):
                record = debt.owe() if debt is not None else None
                outcome["release_debt"] = {"grant_id": grant.grant_id, "vm": chosen.label,
                                           "kept": record is not None,
                                           "expires": debts.latest_end(record) if record is not None else None,
                                           "lease_known": bool(record and record.get("lease"))}
            elif debt is not None:
                debt.settle()
            try:
                # After the release: it records the last state of every container it removes, OOM kills included,
                # so this read is the whole request, also after a failed start (protocol §diagnostics allows it after
                # release).
                _final_diagnostics(grant, run_dir, outcome, log)
            except Exception as exc:  # noqa: BLE001 - the release is done and recorded; a lost read is no verdict
                outcome["diagnostics_error"] = type(exc).__name__
                log("diagnostics not kept: %s: %s" % (type(exc).__name__, " ".join(str(exc).split())[:200]))
            for thread, _ in reclaims.values():
                thread.join(RECLAIM_WAIT_SECONDS)
            outcome["notes"] = vm_notes(choice, chosen.label,
                                        {label: result for label, (_, result) in reclaims.items()}, log)
        return (outcome, printer.activity, printer.broker, delivery), chosen

    # VMs short of disk during acquisition or whose image stage lacked a host resource, in the order met.
    # A fallback acquires on the rest; `last` is the outcome of the last grant whose stage failed there.
    left_out = {}
    last = None
    try:
        while True:
            pool = [srv for srv in servers if srv.label not in left_out]
            if last is not None and not pool:
                return _left_out(last, left_out, None)
            wait = quota_wait if last is None else max(0, quota_wait - int(clock.monotonic() - asked))
            choice = server.Choice()
            result, chosen = attempt(pool, wait, choice)
            outcome = result[0]
            failure = outcome.get("image_failure")
            retry = (chosen is not None and server.vm_resource(failure) and not terminate["requested"]
                     and outcome["run_state"] != "interrupted" and not outcome["cleanup"].startswith(RELEASE_FAILED))
            if last is not None or retry:
                left_out.update(choice.disk_refusals)
            if last is not None and chosen is None:
                if outcome["run_state"] == "interrupted":  # cancelled before another grant: nothing more is asked
                    outcome["notes"] = list(left_out.values()) + outcome["notes"]
                    return result
                other = _refusal_stage(outcome["refusal"], None)["reason"] if outcome["refusal"] else \
                    outcome["error"]["reason"]
                return _left_out(last, left_out, other, outcome["notes"])
            if retry:
                line = server.resource_text(chosen.label, failure)
                left_out[chosen.label] = line
                log("%s; its grant is released, the run goes to the next VM" % line)
                emit("run %s: %s; trying the next VM" % (plan["run_id"], line))
                last = result
                continue
            if left_out:
                outcome["notes"] = ["%s; ran on %s" % (line, chosen.label) for line in left_out.values()] + \
                    outcome["notes"]
            return result
    finally:
        if ended is not None:  # the run's duration ends here: the wait for the withdrawals below is not the run's
            ended["at"] = clock.monotonic()
        announcer.join(server.WITHDRAW_SECONDS)  # the withdrawals ran beside the run; the summary waits no longer


def _left_out(last, left_out, other, notes=()):
    """What a run comes to when no VM is left to try after the VM resource of its image stage was short on each it
    ran on: the outcome of the last such grant, its error naming every VM it was tried on with the numbers each gave
    (`tried`), and, when the rest of the pool took no grant, why (`others`)."""
    outcome = last[0]
    error = dict(outcome["error"] or _error("image", "the image stage failed"))
    error["tried"] = list(left_out.values())
    if other:
        error["others"] = other
    outcome["error"] = error
    outcome["notes"] = list(outcome["notes"]) + list(notes)
    return last


def _reclaimed_notes(choice, request, ran_on, log, hold=None):
    """When no grant was made here: reclaim what the silent VMs may hold (waiting a bounded time), then the notes."""
    reclaims = _start_reclaims(choice, request, log, hold)
    for thread, _ in reclaims.values():
        thread.join(RECLAIM_WAIT_SECONDS)
    return vm_notes(choice, ran_on, {label: result for label, (_, result) in reclaims.items()}, log)


def _start_reclaims(choice, request, log, hold=None):
    """In the background, reclaim the grant each silent VM may hold: {label: (thread, result dict)}.

    The threads are not daemons: a release that has begun is not cut off when the run ends first.
    """
    started = {}
    for label, (srv, _) in sorted(choice.silent.items()):
        result = {}

        def work(srv=srv, result=result):
            result.update(server.reclaim(srv, request, hold=(lambda grant: hold(srv, grant)) if hold else None))
            log("%s reclaim: %s" % (srv.label, _reclaim_text(srv.label, result, None)))
        thread = threading.Thread(target=work, name="progon-reclaim-%s" % label)
        thread.start()
        started[label] = (thread, result)
    return started


def _reclaim_text(label, result, expires):
    """What became of the grant a silent VM may hold."""
    until = " by %s UTC" % reach.clock_text(expires) if expires is not None else ""
    outcome = result.get("outcome")
    if outcome == server.RECLAIM_RELEASED:
        return ("the grant it made on %s is released" % label if result.get("replayed")
                else "%s had made no grant" % label)
    if outcome == server.RECLAIM_NONE:
        return "%s holds no grant of the run (%s)" % (label, result.get("code"))
    if outcome == server.RECLAIM_FAILED:
        return "a grant on %s could not be released (%s); it expires%s%s" % (
            label, result.get("code"), until, "; the next progon command here releases it" if result.get("debt")
            else "")
    if outcome == server.RECLAIM_SILENT:
        return "%s still did not answer; a possible grant there expires%s" % (label, until)
    return "a possible grant on %s is released or expires%s" % (label, until)


def vm_notes(choice, ran_on, reclaims, log=None):
    """The summary's lines about the VMs the choice skipped or that gave no reply to acquire.

    `vm2 skipped: unreachable since 10:12, next probe 10:27 UTC`;
    `vm1 did not answer acquire; ran on vm2 (a possible grant on vm1 is released or expires by 10:40 UTC)`.
    """
    notes = [reach.skipped_text(label, record) for label, record in sorted(choice.skipped.items())]
    for label, (_, sent) in sorted(choice.silent.items()):
        text = _reclaim_text(label, reclaims.get(label) or {}, sent + server.ACTIVATION_SECONDS)
        if ran_on:
            notes.append("%s did not answer acquire; ran on %s (%s)" % (label, ran_on, text))
        else:
            notes.append("%s did not answer acquire (%s)" % (label, text))
    if log:
        for note in notes:
            if " did not answer acquire" in note:
                log(note)
    return notes


EXPORT_FEATURE = "export_paths"  # the feature of a server's acquire reply that takes declared exports
EXPORT_DIR = ".progon-export"  # under results/: the server's declared exports, `repo/...` and the marker
EXPORT_MARKER = "export.json"


def _export(run_dir, outcome):
    """The Export of the declared files for a mutation adapter's collect, and meta.export (None when the adapter
    declared nothing). Without the server's feature nothing under results/.progon-export is read: there it could only
    be the run's own."""
    spec_path = run_dir / "run.json"
    declared = (store.read_json(spec_path).get("export_paths") or []) if spec_path.is_file() else []
    sent = bool(outcome.get("export_sent"))
    root = None
    marker = _export_marker(run_dir) if sent else None
    if sent:
        root = run_dir / "results" / EXPORT_DIR / "repo"
        if marker is not None and (store.read_json(spec_path).get("files") if spec_path.is_file() else None):
            marker = files.restrict(marker, declared)  # the profile's own files are not the adapter's (_files)
    meta = model.new_export(declared, server_unsupported=not sent, marker=marker) if declared else None
    return Export(sent=sent, root=root if sent and root.is_dir() else None, marker=marker), meta


def _export_marker(run_dir):
    """The server's export.json in the results, None when it is not there or is no object."""
    try:
        marker = store.read_json(run_dir / "results" / EXPORT_DIR / EXPORT_MARKER)
    except (OSError, ValueError):
        return None
    return marker if isinstance(marker, dict) else None


def _files(report, run_dir, outcome, adapter):
    """meta.files: the project's files the profile names (progon.files), placed in results/<adapter>/files/ from the
    declared exports of a server that takes them."""
    spec_path = run_dir / "run.json"
    declared = (store.read_json(spec_path).get("files") or {}) if spec_path.is_file() else {}
    if not declared.get("patterns"):
        return
    sent = bool(outcome.get("export_sent"))
    meta = files.new_meta(declared["patterns"], server_unsupported=not sent)
    report["meta"]["files"] = meta
    if not sent or not (run_dir / "results").is_dir():
        return
    workdir = declared.get("workdir") or "."
    marker = _export_marker(run_dir)
    patterns = [files.export_pattern(p, workdir) for p in declared["patterns"]]
    view = files.restrict(marker, patterns) if marker is not None else None
    incomplete = Export(sent=True, marker=view).incomplete_reason()
    if not outcome.get("results_whole"):
        incomplete = "the results did not arrive whole" + ("; %s" % incomplete if incomplete else "")
    files.collect(meta, run_dir / "results", adapter.name, workdir, view, incomplete, run_dir / "src")


def _recover_mutation_counter(report, run_dir, adapter, outcome):
    """Keep the progress counter when a mutation run died or its results could not be collected."""
    mutation = report.get("mutation")
    results_lost = outcome.get("results_whole") is False
    if adapter.kind != "mutation" or not (results_lost or report["meta"].get("death") is not None):
        return
    if mutation is not None and (mutation["mutants"] or model.completeness(mutation) != model.NONE):
        return
    path = run_dir / "results" / MUTANTS_FILE
    try:
        counted = parse_mutants(path.read_text(errors="replace"))
    except OSError:
        counted = None
    previous = mutation or {}
    reason = previous.get("incomplete_reason")
    if counted is None and results_lost:
        saved = outcome.get("live_mutants")
        if isinstance(saved, dict):
            done, total = saved.get("done"), saved.get("total")
            if type(done) is int and done >= 0 and (total is None or type(total) is int and total >= 0):
                counted = (done, total)
                reason = "the results did not arrive whole; counts are from the last live read"
    if counted is not None:
        # A recovered counter has its own measurement basis. Keep the adapter's diagnostic evidence separately.
        counter = model.new_mutation(
            adapter.name, [], model.COUNTER, "counter", plan_size=counted[1], done=counted[0],
            incomplete_reason=reason, notes=previous.get("notes"),
            bound_kernel_oom=previous.get("bound_kernel_oom") or 0, unbound_signal=previous.get("unbound_signal"),
            unreadable=previous.get("unreadable") or 0)
        report["mutation"] = previous | counter
    elif mutation is None:
        report["mutation"] = model.new_mutation(adapter.name, [], model.NONE, "final",
                                                incomplete_reason="no result of the tool arrived")


def _runner_oom_seen(outcome, results):
    """Whether the kernel killed for memory in the runner's own scope: its journal counted a kill (over its life, or
    during the tests when it died before its final reading), or Docker marked the runner container OOM-killed. The
    grant's other containers (fixtures) are another scope: their OOM kills stay in the infrastructure diagnostics."""
    runner_memory = memory.read(results) or {}
    return bool(outcome.get("early_oom") or outcome["oom_killed"] or (runner_memory.get("oom_kills") or 0) > 0
                or (runner_memory.get("oom_kills_test") or 0) > 0)


def _collect_mutation(report, results, plan, adapter, export, run_dir):
    """The mutation adapter's collect, after the results came: its part of the report, or a failed collection. The
    adapter's fingerprints are made here, from the snapshot `run_dir/src` before it is removed."""
    try:
        tests, extra_stages, mutation = adapter.collect(results / adapter.name, plan["options"], plan["selection"],
                                                        export=export)
    except Exception as exc:  # noqa: BLE001 - a report of a shape the adapter does not expect is no verdict
        report["stages"].append(model.new_stage("collection", "fail", _parse_failure("reports", exc)))
        return None
    if mutation is not None:
        _fingerprint(mutation, adapter, run_dir, plan)
    report["results"]["tests"] = tests
    report["mutation"] = mutation
    report["stages"].extend(extra_stages)
    return tests


def _fingerprint(mutation, adapter, run_dir, plan):
    """The adapter's fingerprints of `mutation`'s mutants, from the run's snapshot; `_place`, what `collect` left for
    them, is removed from every mutant whatever happens. A failing hook leaves no mutant a fingerprint, and a note."""
    mutants = mutation.get("mutants") or []
    workdir = (plan.get("context") or {}).get("workdir") or ""
    try:
        adapter.fingerprint(mutation, place.Snapshot(str(run_dir / "src"), workdir))
    except Exception as exc:  # noqa: BLE001 - a fingerprint is never worth the run's result
        for mutant in mutants:
            mutant.pop("fingerprint", None)
        mutation["notes"] = list(mutation.get("notes") or []) + [
            _internal_text("while fingerprinting the mutants (no mutant has a fingerprint)", exc)]
    finally:
        for mutant in mutants:
            mutant.pop("_place", None)


IMAGE_LOG_DIR = "image"  # in the run directory: `<folder>.log`, the full build log of each folder of the stage
IMAGE_STAGE_LOG = "server/image-stage.log"  # the stage's own log, as `image-build --poll` gives it
IMAGE_STAGE_SLACK = 120  # past the stage's own limit, the seconds the client waits for its outcome before cancelling
# The stage's session (protocol §3): the server stops a stage 60 s after its last heartbeat. A poll that fails for want
# of a connection is tried again every IMAGE_RETRY_SECONDS, and ordinary polls stop IMAGE_SESSION_SECONDS from the last
# answer: then the client gives the stage up and releases the grant, before the server's own boundary.
IMAGE_RETRY_SECONDS = 5
IMAGE_SESSION_SECONDS = 50
# After an interrupt: the stage cancelled, its outcome awaited at most this long, each call at most IMAGE_CALL_SECONDS.
IMAGE_STOP_SECONDS = 30
IMAGE_CALL_SECONDS = 30


def elapsed_text(seconds):
    """`42s`, `3m 05s`, `1h 02m`."""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return "%ds" % seconds
    if seconds < 3600:
        return "%dm %02ds" % divmod(seconds, 60)
    return "%dh %02dm" % divmod(seconds // 60, 60)


def image_activity(current):
    """The activity line of `progon status` while the image stage is at `current` (the `current` of `--poll`)."""
    if not isinstance(current, dict) or not current.get("folder"):
        return "preparing the project image"
    folder, mode = current["folder"], current.get("mode")
    elapsed = elapsed_text(current.get("elapsed") or 0)
    if mode == "building":
        step, steps = current.get("step"), current.get("steps")
        at = "step %s/%s, " % (step, steps) if step is not None and steps is not None else (
            "step %s, " % step if step is not None else "")
        return "building image %s (%s%s)" % (folder, at, elapsed)
    if mode == "waiting":
        return "waiting for image %s: built by another run on this VM (%s)" % (folder, elapsed)
    if mode == "evicting":
        return "freeing disk for image %s (%s)" % (folder, elapsed)
    if mode == "present":
        return "image %s: present" % folder
    return "preparing image %s: %s (%s)" % (folder, mode or "starting", elapsed)


def _append(path, data):
    """Bytes appended to a file of the run directory; a failed write (a full disk) only loses the record."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "ab") as handle:
            handle.write(data)
    except OSError:
        pass


def _image_stage(grant, run_dir, plan, emit, interrupted, printer, outcome, started, clock, log, writes):
    """The project image's stage (protocol §3 "Image stage"): begin, the folders the server needs, polls until the
    outcome, every folder's log read to the size the outcome names before the grant is released. Returns the final
    image's id, or None when the stage failed (`outcome["error"]`). A server's refusal raises ServerError.

    An interrupt (Ctrl-C, `progon cancel`) anywhere in it, in begin, a folder sent, a poll or a log read: one
    `--cancel`, the stage followed to its outcome and its logs read to it, none of that interrupted again, then
    Interrupted for the caller, which releases the grant: nothing is packed, uploaded or started."""
    follow = {"offset": 0}
    try:
        image_id = _run_image_stage(grant, run_dir, plan, emit, interrupted, printer, outcome, started, clock, log,
                                    follow, writes)
        if interrupted():
            raise server.Interrupted()  # one a call that answered hid: the same way out
        return image_id
    except server.Interrupted:
        outcome["interrupted_stage"] = "image"  # no runner stage yet: the report names the stage it happened in
        _stop_image_stage(grant, run_dir, outcome, clock, log, follow)
        raise
    except _SessionLost as exc:
        outcome["error"] = _error("image", str(exc) + ": the connection to the VM was lost; "
                                 "the stage stops on the VM and the grant is released")
        outcome["error"]["cause"] = exc.cause
        return None
    finally:
        (run_dir / LIVE_STATE).unlink(missing_ok=True)


def _stop_image_stage(grant, run_dir, outcome, clock, log, follow):
    log("image stage: interrupted; cancelling it")
    _cancel_stage(grant, log, timeout=IMAGE_CALL_SECONDS)
    end = clock.monotonic() + IMAGE_STOP_SECONDS
    while "image_stage" not in outcome:
        left = end - clock.monotonic()
        if left <= 0:
            break
        try:
            reply = grant.image_build_poll(min(5, server.IMAGE_BUILD_POLL_MAX, int(left)), follow["offset"],
                                           timeout=min(IMAGE_CALL_SECONDS, left))
        except server.ServerError as exc:
            log("image stage after its cancel: %s" % exc.line())
            if not exc.transport:
                return  # no stage to follow (an interrupted begin), or the grant is gone
            server.pause(min(IMAGE_RETRY_SECONDS, max(0, end - clock.monotonic())), None, clock)
            continue
        follow["offset"] = _append_stage_log(run_dir, reply, follow["offset"])
        if isinstance(reply.get("outcome"), dict):
            outcome["image_stage"] = dict(reply["outcome"], state=reply.get("state"))
    if "image_stage" not in outcome:
        log("image stage: no outcome within %d s of its cancel" % IMAGE_STOP_SECONDS)
        return
    _image_logs(grant, run_dir, outcome["image_stage"].get("logs"), outcome.setdefault("image_logs", []), None, log,
                timeout=IMAGE_CALL_SECONDS)


def _append_stage_log(run_dir, reply, offset):
    """The stage's own log of a poll's answer appended to IMAGE_STAGE_LOG; the offset after it."""
    chunk = reply.get("log") if isinstance(reply.get("log"), dict) else {}
    if not isinstance(chunk.get("data_b64"), str):
        return offset
    data = base64.b64decode(chunk["data_b64"])
    _append(run_dir / IMAGE_STAGE_LOG, data)
    return int(chunk.get("offset") or 0) + len(data)


class _SessionLost(Exception):
    """The stage did not answer before the session or context recovery deadline."""

    def __init__(self, *, recovering=False):
        if recovering:
            self.cause = "image_context_recovery_timeout"
            reason = "no answer while checking the image stage after a lost folder upload reply"
        else:
            self.cause = "image_session_lost"
            reason = "no answer of the image stage for %d s" % IMAGE_SESSION_SECONDS
        super().__init__(reason)


def _run_image_stage(grant, run_dir, plan, emit, interrupted, printer, outcome, started, clock, log, follow, writes):
    wanted = plan["images"]
    document = {key: wanted[key] for key in ("final", "timeout_seconds", "folders")}
    folders = {}
    for folder in wanted["folders"]:
        folders.setdefault(folder["tree"], folder["name"])
    stored = Path(wanted["dir"])
    state_path = run_dir / LIVE_STATE
    recovery_end = None
    emit("stage: image")
    printer.phase = "image"

    def publish(activity):
        printer.activity = activity
        writes.spare(store.write_json, state_path, {"updated": time.strftime("%H:%M:%S", time.gmtime()),
                                                    "phase": "image", "activity": activity,
                                                    "failures": [], "survivors": []})

    def setup_call(action, call, *, upload=False):
        """Replay a begin or context while the session is live. A streaming call sends its own heartbeats."""
        nonlocal answered, recovery_end
        while True:
            if interrupted():
                raise server.Interrupted()
            now = clock.monotonic()
            if now >= build_end:
                return None
            session_end = answered + IMAGE_SESSION_SECONDS
            if now >= session_end:
                raise _SessionLost()
            limit = build_end if upload else min(build_end, session_end)
            try:
                reply = call(limit - now)
            except server.ServerError as exc:
                ended = (exc.code == "invalid_arguments" and exc.details.get("state") in ("failed", "succeeded"))
                now = clock.monotonic()
                if upload and (ended or (exc.transport and now >= build_end)):
                    # The upload may have kept the stage alive until its deadline. Poll for the outcome.
                    answered = now
                    return None
                if not exc.transport:
                    raise
                if upload and now + IMAGE_RETRY_SECONDS >= session_end:
                    # The transfer may have renewed the server session even though its reply was lost.
                    log("image stage %s: %s; checking the stage" % (action, exc.line()))
                    recovery_end = min(build_end, now + IMAGE_SESSION_SECONDS)
                    return None
                left = min(build_end, session_end) - now
                if left > 0:
                    log("image stage %s: %s; trying again" % (action, exc.line()))
                    server.pause(min(IMAGE_RETRY_SECONDS, left), interrupted, clock)
                continue
            answered = clock.monotonic()
            return reply

    def upload_folder(tree, timeout):
        # A retry starts at the beginning of the same archive, even if SSH consumed all of it.
        with open(images.archive_path(stored, tree), "rb") as folder_archive:
            return grant.image_build_context(tree, folder_archive, interrupt=interrupted, timeout=timeout)

    def send(need):
        for tree in need or ():
            if tree not in folders:
                continue  # never one of this stage's folders: nothing of the run's to send
            publish("sending image folder %s" % folders[tree])
            emit(printer.activity)
            if setup_call("context", lambda left: upload_folder(tree, left), upload=True) is None:
                return

    timeout = int(wanted["timeout_seconds"])
    publish("preparing the project image")
    answered = clock.monotonic()  # until the first reply, the session window starts with the first begin
    build_end = answered + timeout
    deadline = build_end + IMAGE_STAGE_SLACK
    begun = setup_call("begin", lambda left: grant.image_build_begin(document, interrupt=interrupted, timeout=left))
    if begun is not None:
        log("image stage %s: %s%s" % (begun.get("stage_id"), begun.get("state"), " (replayed)" if begun.get("replayed")
                                                                                  else ""))
        send(begun.get("need"))

    def poll():
        """Follow the confirmed session, or probe a session that a long upload may have renewed."""
        call_end = recovery_end if recovery_end is not None else answered + IMAGE_SESSION_SECONDS
        limit = min(deadline, call_end)
        while True:
            now = clock.monotonic()
            if now >= deadline:
                return None
            left = limit - now
            if left <= 0:
                if recovery_end is not None:
                    raise _SessionLost(recovering=True)
                raise _SessionLost()
            if recovery_end is not None:
                seconds = 0
            else:
                seconds = max(0, min(server.IMAGE_BUILD_POLL_MAX, int(left) - server.IMAGE_BUILD_POLL_SLACK))
            try:
                return grant.image_build_poll(seconds, follow["offset"], interrupt=interrupted, timeout=left)
            except server.ServerError as exc:
                if not exc.transport:
                    raise
                left = limit - clock.monotonic()
                action = "poll after context" if recovery_end is not None else "poll"
                log("image stage %s: %s%s" % (action, exc.line(), "; trying again" if left > 0 else ""))
                if left > 0:
                    server.pause(min(IMAGE_RETRY_SECONDS, left), interrupted, clock)
    while True:
        if interrupted():
            raise server.Interrupted()
        reply = poll()
        if reply is None:
            _cancel_stage(grant, log, timeout=IMAGE_CALL_SECONDS)
            outcome["error"] = _error("image", "the image stage gave no outcome within %d s of its limit "
                                               "(image_build_timeout_seconds=%d); it was cancelled"
                                      % (IMAGE_STAGE_SLACK, timeout))
            return None
        answered = clock.monotonic()
        recovery_end = None
        follow["offset"] = _append_stage_log(run_dir, reply, follow["offset"])
        current = reply.get("current")
        if isinstance(reply.get("outcome"), dict):
            publish(image_activity(current) if current else "collecting image build logs")
            break
        publish(image_activity(current))
        printer.heartbeat(int(clock.monotonic() - started))
        send(reply.get("need"))
    result = reply["outcome"]
    outcome["image_stage"] = dict(result, state=reply.get("state"))
    _image_logs(grant, run_dir, result.get("logs"), outcome.setdefault("image_logs", []), interrupted, log)
    if reply.get("state") == "succeeded" and _IMAGE_ID.fullmatch(str(result.get("image_id") or "")):
        log("image stage: %s" % result["image_id"])
        return result["image_id"]
    error = result.get("error") if isinstance(result.get("error"), dict) else {}
    details = error.get("details") if isinstance(error.get("details"), dict) else {}
    if error:
        outcome["image_failure"] = {"code": error.get("code"), "message": error.get("message"), "details": details}
    where = ", ".join("%s %s" % (key, details[key]) for key in ("folder", "step") if details.get(key) is not None)
    if not error:
        reason = "the image stage ended %s without the final image's id" % reply.get("state")
    else:
        reason = "%s: %s%s" % (error.get("code"), server._one_line(error.get("message") or ""),
                               " (%s)" % where if where else "")
    outcome["error"] = _error("image", reason)
    return None


def _cancel_stage(grant, log, timeout=None):
    try:
        grant.image_build_cancel(timeout=timeout)
    except server.ServerError as exc:
        log("image stage cancel: %s" % exc.line())


def _image_logs(grant, run_dir, sizes, records, interrupted, log, timeout=None):
    """Each folder's full build log, read with `--log` up to the size the outcome names, into image/<folder>.log:
    records [{folder, size, kept, complete, error}] are updated as bytes are saved. A second call for the same
    stage keeps finished logs and resumes incomplete ones from their saved offsets."""
    previous = {record["folder"]: record for record in records}
    for entry in sizes if isinstance(sizes, list) else ():
        if not isinstance(entry, dict) or not isinstance(entry.get("folder"), str):
            continue
        folder, size = entry["folder"], int(entry.get("size") or 0)
        path = run_dir / IMAGE_LOG_DIR / (folder + ".log")
        record = previous.get(folder)
        if record is None:
            record = {"folder": folder, "size": size, "kept": 0, "complete": bool(entry.get("complete")), "error": None}
            records.append(record)
        elif record["kept"] == size:
            continue
        record["error"] = None
        try:
            if record["kept"] == 0:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"")
            while record["kept"] < size:
                part = grant.image_build_log(folder, record["kept"], interrupt=interrupted, timeout=timeout)
                data = base64.b64decode(part.get("data_b64") or "")
                if not data:
                    break  # the server has no more than this: the record says what came
                with open(path, "ab", buffering=0) as handle:
                    written = handle.write(data)
                    record["kept"] += written
                if written != len(data):
                    record["error"] = "short write to %s" % path
                    break
        except server.ServerError as exc:
            record["error"] = exc.line()
            log("image log %s: %d of %d bytes kept: %s" % (folder, record["kept"], size, record["error"]))
        except OSError as exc:
            record["error"] = "cannot write %s: %s" % (path, exc)
        if record["kept"] < size and record["error"] is None:
            record["error"] = "the server gave %d of %d bytes" % (record["kept"], size)


def _run_grant(grant, spec, run_dir, plan, emit, interrupted, printer, outcome, started, clock, log, netrc=None,
               writes=None, resume_secret=None):
    """image → upload → secret → start → wait loop with live reads → results → diagnostics. Errors go to `outcome`.

    The image of a kind with image_build comes from the image stage, before the sources go up; the tests' own
    timeout_seconds is the runner's as it was, whatever the stage took. `netrc` (bytes) goes to the server with
    `secret` and nowhere else: it is not logged or written locally. `writes` (LocalWrites): the run's records on the
    client's disk, which a full disk drops.
    """
    writes = writes or LocalWrites()
    stage = "image"
    try:
        runner = spec["runner"]
        if plan.get("images"):
            image_id = _image_stage(grant, run_dir, plan, emit, interrupted, printer, outcome, started, clock, log,
                                    writes)
            if image_id is None:
                return
            runner = dict(runner, image=image_id)
        elif spec["prepare_image"]:
            reply = grant.image(runner["image"], setup=spec.get("image_setup"), network=runner["network"],
                                interrupt=interrupted)
            outcome["image"] = image_meta(runner["image"], reply)
            if spec.get("image_setup"):
                runner = dict(runner, image=reply["image_tag"])
                log("image %s + %d setup command(s): built as %s" % (spec["runner"]["image"], len(spec["image_setup"]),
                                                                     reply["image_tag"]))
            else:
                if _IMAGE_ID.fullmatch(str(reply.get("image_id") or "")):
                    # the image the server answered, by its id: the tag may move before the run starts
                    runner = dict(runner, image=reply["image_id"])
                log("image %s: %s" % (spec["runner"]["image"], "pulled" if reply.get("pulled") else "present"))
            log(image_line(outcome["image"]))
        stage = "quota"
        if interrupted():
            raise server.Interrupted()  # nothing is packed, uploaded or started after an interrupt
        if plan.get("resume") and _IMAGE_ID.fullmatch(runner["image"]):
            outcome["resume_image"] = runner["image"]
            retry = plan["resume"]
            tooling = run_dir / "src" / script.SCRIPT_DIR
            left = max(0, retry["room"] - state.size(tooling / state.SNAPSHOT_DIR))
            try:
                # Stage the whole copy before adding it to the uploaded snapshot.
                with tempfile.TemporaryDirectory(dir=run_dir) as tmp:
                    restored = resume.restore(
                        run_dir, plan, runner["image"], Path(tmp) / state.RESUME_DIR,
                        secret_of(resume_secret, "run.netrc_file"), left, get_adapter(plan["adapter"]))
                    if restored:
                        (Path(tmp) / state.RESUME_DIR).rename(tooling / state.RESUME_DIR)
                        plan["selection"]["resume_restored"] = True
                        outcome["resume_restored"] = True
                        emit("resuming mutation results: %s (--fresh starts again)" % ", ".join(restored))
            except state.TooLarge:
                emit("mutation resume skipped: kept results exceed snapshot.max_mib")
            except resume.UnreadableCheckpoint as exc:
                emit("mutation resume skipped: %s" % exc.reason)
        # the manifest of the finished src/ only for the source store, the archive only when `upload` goes; the
        # runner script names the run, so no store holds it yet: a publishing ask offers it (progon.sources)
        script_path = "%s/%s" % (script.SCRIPT_DIR, script.SCRIPT_NAME)
        sources.send(grant, run_dir / "src", run_dir, interrupt=interrupted, offer=[script_path])
        if netrc is not None:
            grant.secret("netrc", netrc)
        if interrupted():
            raise server.Interrupted()
        if getattr(grant, "debt", None) is not None:
            grant.debt.starting(runner["timeout_seconds"])  # a lost answer of start may still have set a lease
        # The declared exports go only to a server whose acquire named the feature (an older one refuses an unknown
        # key); the key is set once, so a repeated start sends the same spec (protocol §3).
        outcome["export_sent"] = EXPORT_FEATURE in (getattr(grant, "reply", None) or {}).get("features", [])
        if outcome["export_sent"]:
            declared = spec.get("files") or {}
            runner = dict(runner, export_paths=files.export_patterns(spec.get("export_paths") or [],
                                                                     declared.get("patterns") or [],
                                                                     declared.get("workdir") or "."))
        asked = clock.monotonic()
        outcome["lease_end"] = _lease_end(grant.start(runner), asked, runner["timeout_seconds"])
    except server.Interrupted:
        outcome["run_state"] = "interrupted"
        return
    except server.ServerError as exc:
        if stage == "image":
            outcome["image_failure"] = {"code": exc.code, "message": exc.message, "details": exc.details}
        outcome["error"] = _server_error("image" if stage == "image" or _is_image_code(exc.code) else stage, exc)
        return
    except archive.ArchiveError as exc:
        outcome["error"] = _error("snapshot", "cannot pack the snapshot: %s" % exc)
        return
    printer.activity = "runner started; waiting for its first stage"
    try:
        _follow(grant, spec, run_dir, plan, emit, interrupted, printer, outcome, started, clock, writes)
        if get_adapter(plan["adapter"]).kind == "mutation":
            # A disk-space wait can shorten the status file; the file itself is removed before finalization.
            outcome["live_mutants"] = store.read_live(run_dir / LIVE_STATE).get("mutants")
        _collect_results(grant, run_dir, plan, emit, interrupted, printer, outcome, started, clock, writes)
    finally:
        # the live state is for `progon status` while the run goes on, its results' collection included
        state_path = run_dir / LIVE_STATE
        if state_path.exists():
            state_path.unlink()


def _lease_end(reply, asked, timeout_seconds):
    """When the grant's lease ends on this run's monotonic clock, less LEASE_MARGIN_SECONDS: the span from the run's
    start to the lease deadline as the VM's `start` answered them (asked at `asked`); without them (an older or odd
    reply), the run's own timeout."""
    reply = reply if isinstance(reply, dict) else {}
    lease, began = diagnostics.epoch(reply.get("lease_deadline")), diagnostics.epoch(reply.get("started_at"))
    span = lease - began if lease is not None and began is not None and lease > began else timeout_seconds
    return asked + span - LEASE_MARGIN_SECONDS


def _collect_results(grant, run_dir, plan, emit, interrupted, printer, outcome, started, clock, writes):
    """Fetch and unpack results/ of the run that ended. Fetched and unpacked to the end is `results_whole`.

    A full disk of the client does not lose them: they stay on the VM while its grant is held, so the grant is kept
    and they are fetched again once the free space has grown, until the grant's lease (`lease_end`) or a cancel. The
    wait is said in the progress and in `progon status` (the live state's activity); the time it took is a warning of
    the report. Past it, they are lost as before: `results_no_space`.
    """
    outcome["results_whole"] = False
    waited, lost = None, None  # when the first attempt found the disk full, and what it lost
    until = outcome.get("lease_end")
    last = None  # the time reserved for the last transfer starts here
    while True:
        need = None
        # a fetch after a wait stops at a cancel and at the lease's end; the first is as it always was
        retry = {}
        if waited is not None:
            left = until - clock.monotonic()
            if left <= 0 or interrupted():
                outcome["results_no_space"] = lost
                outcome["error"] = outcome["error"] or _error("collection", _gave_up(lost, waited, clock))
                return
            retry = {"interrupt": interrupted, "timeout": left}
        try:
            with tempfile.TemporaryFile(dir=run_dir) as tar:  # on the cache's disk, which ensure_room asked room of
                try:
                    grant.results(tar, **retry)
                    tar.seek(0)
                    archive.unpack(tar, run_dir / "results")
                except OSError:
                    need = _file_bytes(tar)  # what the archive had reached: the results need more than that
                    raise
            outcome["results_whole"] = True  # fetched and unpacked to the end: the only results state is kept from
            if waited is not None:
                outcome["results_waited"] = int(clock.monotonic() - waited)
                emit("results: collected after %s waiting for room on the client's disk"
                     % elapsed_text(outcome["results_waited"]))
            return
        except server.Interrupted:  # a cancel during a fetch after a wait: they are given up
            outcome["results_no_space"] = lost
            outcome["error"] = outcome["error"] or _error("collection", _gave_up(lost, waited, clock))
            return
        except (server.ServerError, archive.ArchiveError) as exc:
            if waited is not None:
                # The disk warning must survive without taking space from the terminal stage's reason.
                outcome["results_no_space"] = _gave_up(lost, waited, clock)
            error = (_server_error("collection", exc) if isinstance(exc, server.ServerError)
                     else _error("collection", "results: %s" % exc))
            outcome["error"] = outcome["error"] or error
            return
        except OSError as exc:
            if not retention.no_space(exc):
                raise
            lost = "results: %s" % retention.no_space_text(run_dir)
            floor = _free(run_dir)
            now = clock.monotonic()
            if until is None or interrupted() or now >= until or (last is not None and now >= last):
                outcome["results_no_space"] = lost
                outcome["error"] = outcome["error"] or _error(
                    "collection", lost if waited is None else _gave_up(lost, waited, clock))
                return
            if waited is None:
                waited = now
                last = until - min(RESULTS_LAST_FETCH, (until - now) / 2)
            text = _room_text(run_dir, plan, floor, need, last, clock)
            emit("results: no room on the client's disk; they stay on the VM, %s; free space, or remove older runs "
                 "with %s" % (text, retention.CLEAN_ADVICE))
            if not _await_room(run_dir, plan, floor, need, last, interrupted, printer, started, clock, writes):
                outcome["results_no_space"] = lost
                outcome["error"] = outcome["error"] or _error("collection", _gave_up(lost, waited, clock))
                return


def _gave_up(lost, waited, clock):
    return "%s; waited %s for room before giving up" % (
        lost, elapsed_text(int(clock.monotonic() - waited)))


def _file_bytes(handle):
    try:
        return os.fstat(handle.fileno()).st_size
    except (OSError, ValueError):
        return None


def _free(path):
    try:
        return retention.free_bytes(path)
    except OSError:
        return None


def _room_text(run_dir, plan, free, need, until, clock):
    """The activity of results that wait for room on the client's disk."""
    left = max(0, int(until - clock.monotonic()))
    return ("waiting for room on the client's disk (%s free on %s%s), fetched again as it grows, until %s UTC; "
            "progon cancel %s gives them up"
            % (retention.size_text(free) if free is not None else "an unknown amount", run_dir,
               "; they need more than %s" % retention.size_text(need) if need else "",
               time.strftime("%H:%M", time.gmtime(time.time() + left)), plan["run_id"]))


def _await_room(run_dir, plan, floor, need, last, interrupted, printer, started, clock, writes):
    """Wait until the results are worth fetching again: the free space on the run's disk has grown by
    RESULTS_ROOM_GROWTH past `floor` (what was free when the last attempt failed; unknown: at the next look), or
    RESULTS_ROOM_RETRY has passed (room freed before `floor` was taken, or a little room that is enough), or the
    room deadline `last` has arrived: one last fetch with the rest of the lease. False on a cancel."""
    since = clock.monotonic()
    while True:
        if interrupted():
            return False
        if clock.monotonic() >= last:
            return True  # the last fetch before the lease ends; its failure gives them up
        free = _free(run_dir)
        text = _room_text(run_dir, plan, free, need, last, clock)
        printer.activity = text
        _waiting_state(run_dir, text, writes)
        printer.heartbeat(int(clock.monotonic() - started))
        try:
            server.pause(min(RESULTS_ROOM_PAUSE, last - clock.monotonic()), interrupted, clock)
        except server.Interrupted:
            return False
        free = _free(run_dir)
        if floor is None or (free is not None and free >= floor + RESULTS_ROOM_GROWTH) \
                or clock.monotonic() - since >= RESULTS_ROOM_RETRY:
            return True


def _waiting_state(run_dir, activity, writes):
    """The live state of the last live read (or none), with `activity` and the time, for `progon status`.

    On a full disk a new file cannot be made: then the text is written over the old live state in place, in the
    blocks the file already has, when it fits in them; else the write is dropped as LocalWrites drops one.
    """
    path = run_dir / LIVE_STATE
    try:
        state = store.read_json(path)
    except (OSError, ValueError):
        state = {}
    if not isinstance(state, dict):
        state = {}
    state.update({"updated": time.strftime("%H:%M:%S", time.gmtime()), "activity": activity})
    state.pop("idle_seconds", None)  # the runner has ended: no quiet to count
    try:
        store.write_json(path, state)
        return
    except OSError as exc:
        if not retention.no_space(exc):
            raise
    data = (json.dumps(state, indent=1, sort_keys=True) + "\n").encode()
    try:
        info = os.stat(path)
        if len(data) > info.st_blocks * 512:  # more than its blocks hold: the line alone, without the previews
            data = (json.dumps({key: state.get(key) for key in ("updated", "phase", "activity", "vm", "vm_host",
                                                               "grant_id")},
                               indent=1, sort_keys=True) + "\n").encode()
        if len(data) > info.st_blocks * 512:  # still more: the write would need a new block
            raise OSError(errno.ENOSPC, "no room in place")
        with open(path, "r+b") as handle:
            handle.write(data)
            handle.truncate()
    except OSError:
        writes.dropped += 1


def _follow(grant, spec, run_dir, plan, emit, interrupted, printer, outcome, started, clock, writes=None):
    """The `wait` loop: each short wait is followed by a live read; ends on exit, timeout or cancel.

    With `broker_refusal = "fail"`, the first reported broker refusal a diagnostics read sees ends it too; with
    `stall_timeout_seconds`, a run whose live files have not changed for that long (live.Quiet) too. The live state
    and live errors it writes go through `writes` (LocalWrites): a full disk of the client drops them, the run goes on.
    """
    writes = writes or LocalWrites()
    interval = plan["interval"]
    stop_on_refusal = plan.get("broker_refusal") == "fail"
    stall_limit = plan.get("stall_timeout_seconds") or 0
    adapter = get_adapter(plan["adapter"])
    mutation = adapter.kind == "mutation"
    oom_seen = 0
    oom_candidate = None
    deadline = clock.monotonic() + spec["runner"]["timeout_seconds"]
    quiet = Quiet(clock.monotonic())
    # the live state from the start: `progon status` shows it, and a disk that fills later still has its blocks for
    # the line of results that wait for room (_waiting_state)
    writes.spare(store.write_json, run_dir / LIVE_STATE, {"updated": time.strftime("%H:%M:%S", time.gmtime()),
                                                          "phase": None, "activity": printer.activity,
                                                          "failures": [], "survivors": [], "vm": outcome["vm"],
                                                          "vm_host": outcome.get("vm_host"),
                                                          "grant_id": outcome["grant_id"], "idle_seconds": 0})
    next_diagnostics = clock.monotonic()
    ask_diagnostics = True
    failures = 0
    while True:
        if interrupted():
            emit("stopping: cancelling the run, waiting for cleanup")
            outcome["run_state"] = "interrupted"
            _stop(grant, outcome)
            break
        remaining = deadline - clock.monotonic()
        if remaining <= 0:
            outcome["run_state"] = "timeout"
            _stop(grant, outcome)
            if outcome.get("stop_found_ended"):
                outcome["run_state"] = "exited"  # `stopped: false`: it had ended before the stop came, as for a stall
            break
        problems = []
        try:
            wait = min(interval, remaining)
            if oom_candidate is not None and oom_candidate["check_at"] is not None:
                until_check = oom_candidate["check_at"] - clock.monotonic()
                if until_check > 0:
                    wait = min(wait, until_check)
            reply = grant.wait(max(1, wait), interrupt=interrupted)
            failures = 0
        except server.Interrupted:
            continue
        except server.ServerError as exc:
            failures += 1
            passing = exc.transport or exc.retryable or exc.exit_code == server.EXIT_INFRASTRUCTURE
            if isinstance(exc, server.ClientOutdated) or not passing or failures >= WAIT_FAILURES_MAX:
                outcome["error"] = _server_error("collection", exc)
                break
            writes.spare(_live_errors, run_dir, [exc.line()])
            try:
                server.pause(interval, interrupted, clock)
            except server.Interrupted:
                pass
            continue
        if reply.get("state") == "exited":
            outcome["run_state"] = "exited"
            outcome["container_exit"] = reply.get("exit_code")
            outcome["oom_killed"] = bool(reply.get("oom_killed"))
            outcome["finished_at"] = reply.get("finished_at")
            break
        files, problem = snapshot(grant, mutation=mutation)
        live = None
        if files is not None:
            journal = files.pop(memory.JOURNAL, None)  # memory samples do not move the stall clock
            printer.update(files)
            printer.quiet = outcome["quiet_seconds"] = int(quiet.see(files, clock.monotonic()))
            live = live_state(files, time.strftime("%H:%M:%S", time.gmtime()))
            live.update({"vm": outcome["vm"], "vm_host": outcome.get("vm_host"), "grant_id": outcome["grant_id"],
                         "idle_seconds": printer.quiet})
            # a phase the tool logs nothing in: named where `no progress` would be, and no stall
            if live["phase"] in (script.BASELINE_DIAGNOSTIC, script.COMPARISON_DIAGNOSTIC):
                printer.quiet_phase = None
            else:
                printer.quiet_phase = adapter.quiet_phase(live["activity"], printer.quiet_phase)
            if printer.quiet_phase:
                live["quiet_phase"] = outcome["quiet_phase"] = printer.quiet_phase
            else:
                outcome.pop("quiet_phase", None)
            if mutation:
                stage = _open_stage(files)
                oom_seen, limit = memory.live_kill(journal, stage, oom_seen)
                now = clock.monotonic()
                oom_candidate = _startup_oom_candidate(oom_candidate, stage, limit, live, now)
                if oom_candidate is not None and not interrupted():
                    check_at = oom_candidate["check_at"]
                    if check_at is None or now >= check_at:
                        oom_candidate["check_at"] = None  # normal polling resumes if the activity is still unclassified
                        phase = adapter.early_oom_phase(live["phase"], live["activity"], printer.quiet_phase)
                        if phase is not None:
                            limit = oom_candidate["limit"]
                            emit("stopping: " + _early_oom_reason(phase, limit))
                            outcome["run_state"] = "mutation_oom"
                            outcome["early_oom"] = {"stage": stage, "phase": phase, "limit": limit}
                            _stop(grant, outcome)
                            break
            if printer.remaining and "mutants" in live:
                live["mutants"]["remaining"] = printer.remaining
        else:
            problems.append(problem)
        # the live read that qualifies a stall stops the run before anything else is asked: a diagnostics call may take
        # a minute, in which the runner may move on
        checking_oom = oom_candidate is not None and oom_candidate["check_at"] is not None
        stalled_now = (files is not None and stall_limit and quiet.seconds >= stall_limit
                       and not printer.quiet_phase and not checking_oom)
        if ask_diagnostics and not stalled_now and clock.monotonic() >= next_diagnostics:
            info, problem, ask_diagnostics = broker_snapshot(grant)
            if info is not None:
                printer.broker_update(info)
                _note_oom(outcome, info)
                if stop_on_refusal and info.get("first"):
                    emit("stopping: %s; broker_refusal = \"fail\" ends the run"
                         % diagnostics.refusal_text(info["first"], REASON_MAX))
                    outcome["run_state"] = "broker_refused"
                    _stop(grant, outcome)
                    break
            else:
                problems.append(problem + ("" if ask_diagnostics else "; not asked again in this run"))
            next_diagnostics = clock.monotonic() + max(interval, DIAGNOSTICS_INTERVAL)
        if live is not None:
            if printer.broker:
                live["broker"] = printer.broker
            writes.spare(store.write_json, run_dir / LIVE_STATE, live)
        writes.spare(_live_errors, run_dir, problems)
        if stalled_now:
            if interrupted() or deadline - clock.monotonic() <= 0:
                continue  # a cancel or the run's timeout that came during the reads goes first: the loop's top
            emit("stopping: %s (stall_timeout_seconds=%d)" % (quiet_text(quiet.seconds), stall_limit))
            outcome["run_state"] = "stalled"
            # the stage and the activity the stall was seen in, whatever the runner did between that read and the stop
            outcome["stall_phase"], outcome["stall_activity"] = live["phase"], live["activity"]
            outcome["stall_stage"] = _open_stage(files)
            _stop(grant, outcome)
            if outcome.get("stop_found_ended"):
                # `stopped: false`: the container had ended before the stop came, as the runner made it end
                outcome["run_state"] = "exited"
            break
        printer.heartbeat(int(clock.monotonic() - started))


def _startup_oom_candidate(candidate, stage, limit, live, now):
    """Keep a new kill across one activity-watcher period: its log can lag behind the memory sample."""
    if stage not in ("test", "baseline") or stage == "test" and (live.get("mutants") or {}).get("done", 0) > 0:
        return None
    if candidate is not None and candidate["stage"] == stage:
        return candidate
    if limit is None:
        return None
    return {"stage": stage, "limit": limit, "check_at": now + script.ACTIVITY_SECONDS}


def _final_diagnostics(grant, run_dir, outcome, log):
    """Read and keep the grant diagnostics once the grant is released; a call without reply, or a refusal for now,
    is asked once more, since the verdict depends on it."""
    for attempt in (1, 2):
        try:
            data = grant.diagnostics()
        except server.ServerError as exc:
            if attempt == 1 and (exc.transport or exc.retryable):
                continue
            outcome["diagnostics_error"] = exc.code
            log("diagnostics not kept: %s" % exc.code)
            return
        store.write_json(run_dir / DIAGNOSTICS_FILE, data)
        _note_oom(outcome, diagnostics.digest_data(data))
        return


def _note_oom(outcome, digest):
    """Keep the OOM-killed containers a diagnostics digest lists; an OOM kill once seen is never forgotten."""
    digest = digest or {}
    if digest.get("containers_dropped"):
        outcome["containers_dropped"] = True
    total = digest.get("oom_killed_total")
    if total is not None:
        outcome["oom_total"] = max(total, outcome.get("oom_total") or 0)
        outcome["last_oom"] = digest.get("last_oom_container") or outcome.get("last_oom")
    for container in (digest or {}).get("containers") or []:
        if container.get("oom_killed"):
            outcome["oom_containers"][container.get("name") or "?"] = container.get("exit_code")


def _live_errors(run_dir, problems):
    if problems:
        with open(run_dir / LIVE_ERRORS, "a", encoding="utf-8") as handle:
            for problem in problems:
                handle.write("%s %s\n" % (time.strftime("%H:%M:%S", time.gmtime()), problem))


def _stop(grant, outcome):
    """Stop the runner; whether the server confirmed it or found the run already ended (`stop_found_ended`, only on
    its explicit `stopped: false`), and the container's end as `wait --seconds 0` then says (death.py: a lost answer
    leaves them unknown)."""
    try:
        # confirmed only when the server says it stopped the container: `stopped: false` is a run already ended
        stopped = grant.stop().get("stopped")
        outcome["stop_confirmed"] = stopped is True
        outcome["stop_found_ended"] = stopped is False
    except server.ServerError as exc:
        outcome["error"] = outcome["error"] or _server_error("collection", exc)
        return
    try:
        reply = grant.wait(0)
    except server.ServerError:
        return
    if reply.get("state") == "exited":
        outcome["container_exit"] = reply.get("exit_code")
        outcome["finished_at"] = reply.get("finished_at")
        outcome["oom_killed"] = outcome["oom_killed"] or bool(reply.get("oom_killed"))


RELEASE_FAILED = "release failed:"
# A retryable refusal of `release` (exit 10: a cleanup still pending, an image preparation of the grant not finished,
# an older server's preparation_busy) is asked again with the run's own credential, this often, for this long.
# Not interruptible: the grant is the run's to clean up. Past the bound, gc on the VM finishes a pending cleanup.
RELEASE_RETRY_PAUSE = 10
RELEASE_RETRY_SECONDS = 300


def _release(grant, emit, clock=time):
    """Release the grant; a call without reply is tried once more, a retryable refusal until the bound.

    Returns the cleanup state: the grant's final state, or `release failed: <code>`.
    """
    deadline = clock.monotonic() + RELEASE_RETRY_SECONDS
    transport_retried = announced = False
    while True:
        try:
            return str(grant.release().get("state") or "released")
        except server.ServerError as exc:
            if exc.transport and not transport_retried:
                transport_retried = True
                continue
            if not exc.retryable or clock.monotonic() + RELEASE_RETRY_PAUSE > deadline:
                return "%s %s" % (RELEASE_FAILED, exc.code)
            if not announced:
                announced = True
                try:
                    emit("release: %s; retrying for up to %d s" % (exc.code, RELEASE_RETRY_SECONDS))
                except OSError:
                    pass  # a progress.log on a full disk: telling must not stop the release
            clock.sleep(RELEASE_RETRY_PAUSE)


def _is_image_code(code):
    return code in IMAGE_REFUSALS or "image" in code


def _tail(path, lines=TAIL_LINES, noise=()):
    """The last non-empty lines of a log, each cut to TAIL_WIDTH characters; lines that start with one of `noise` (the
    adapter's `tail_noise`) are not among them (the log keeps them)."""
    if path is None or not Path(path).is_file():
        return []
    result = []
    text = Path(path).read_bytes().decode(errors="replace")  # not read_text: it would turn each \r into a line
    for line in ANSI_RE.sub("", text).split("\n"):
        drawings = [piece.rstrip() for piece in line.split("\r") if piece.strip()]  # a redrawn line: the last
        if drawings and not drawings[-1].startswith(tuple(noise)):
            result.append(drawings[-1][:TAIL_WIDTH])
    return result[-lines:]


def _quiet_activity(activity, results, adapter):
    """An activity line as `<stage>: <last line of its log>` whose line is the adapter's `tail_noise` (a note the tool
    always prints, such as the JVM's `Picked up JAVA_TOOL_OPTIONS`) names the last line of that log that is not noise
    instead, as the stage's tail does; the log keeps the note."""
    noise = tuple(getattr(adapter, "tail_noise", ()))
    stage, sep, said = (activity or "").partition(": ")
    if not noise or not sep or not said.startswith(noise) or not re.fullmatch(r"[a-z][a-z0-9_]*", stage):
        return activity
    tail = _tail(_stage_log(results, stage, adapter), 1, noise)
    return "%s: %s" % (stage, tail[0] if tail else "no output yet")


def _stage_log(results, name, adapter):
    """The log of a runner stage: progon/<stage>.log, the test stream for the test stage, else runner.log. The
    baseline's progon/baseline.log is its patch reversal; once its test command wrote its console (in
    `<adapter>-baseline/`), that console."""
    if name == "baseline":
        console = results / (adapter.name + "-baseline") / (getattr(adapter, "console_file", None) or "stream.log")
        if console.is_file() and console.stat().st_size:
            return console
    diagnostic_log = adapter.baseline_diagnostic_log
    if diagnostic_log and name in (script.BASELINE_DIAGNOSTIC, script.COMPARISON_DIAGNOSTIC):
        directory = adapter.name if name == script.BASELINE_DIAGNOSTIC else adapter.name + "-baseline"
        log = results / directory / diagnostic_log
        if log.is_file():
            return log
    log = results / "progon" / ("%s.log" % name)
    if log.is_file():
        return log
    stream = results / adapter.name / "stream.log"
    if name == "test" and stream.is_file():  # the main run's stream is never the baseline's
        return stream
    return results / "runner.log"


def _read_stages(results):
    """stages.tsv → ordered {stage: {status, exit}}."""
    path = results / "progon" / "stages.tsv"
    stages = {}
    if not path.is_file():
        return stages
    for line in path.read_text(errors="replace").splitlines():
        parts = line.split("\t")
        if len(parts) != 4:
            continue
        name, status, exit_code, epoch = parts
        stages.setdefault(name, {})
        stages[name]["status"] = status
        stages[name]["exit"] = exit_code
        if epoch.isdigit():
            stages[name]["started" if status == "start" else "ended"] = int(epoch)
    return stages


def _last_line(path):
    if not path.is_file():
        return None
    lines = [l.strip() for l in ANSI_RE.sub("", path.read_text(errors="replace")).splitlines() if l.strip()]
    return lines[-1][:REASON_MAX] if lines else None


ERROR_LINE_RE = re.compile(r"\b(error|fatal|panic)\b", re.IGNORECASE)


def _error_line(path):
    """The last line of a tool's output that reports an error, else its last line."""
    for line in reversed(_tail(path)):
        if ERROR_LINE_RE.search(line):
            return line.strip()[:REASON_MAX]
    return _last_line(path)


def _finalize(report, run_dir, plan, adapter, outcome, cancelled, activity=None, live_broker=None):
    """Stages, tests and mutants of a finished run; failed stages get their log tail, meta the broker digest.

    The digest comes from the diagnostics read after the release; without that file
    (the read failed or the run never got that far), from the last live read, marked `live`.
    """
    if outcome and outcome.get("notes"):
        report["meta"]["vm_notes"] = list(outcome["notes"])
    if outcome and outcome.get("resume_restored"):
        report["meta"]["resume_restored"] = True
    if outcome and outcome.get("image"):
        report["meta"]["image"] = dict(outcome["image"])
    if outcome and outcome.get("image_stage") is not None:
        report["meta"]["image_build"] = model.new_image_build((plan.get("images") or {}).get("final"),
                                                              outcome["image_stage"], outcome.get("image_logs"))
    _finalize_results(report, run_dir, plan, adapter, outcome, cancelled, activity)
    lost = (outcome or {}).get("results_no_space")
    if lost and not any(lost in stage["reason"] for stage in report["stages"] if stage["status"] == "fail"):
        # a timeout, a cancel or an earlier error is the run's cause: the full disk is said beside it
        report["meta"].setdefault("warnings", []).append(lost)
    if (outcome or {}).get("results_waited") is not None:
        report["meta"].setdefault("warnings", []).append(
            "the client's disk was full when the results came: they stayed on the VM and were collected after %s"
            % elapsed_text(outcome["results_waited"]))
    if (outcome or {}).get("local_writes_dropped"):
        report["meta"].setdefault("warnings", []).append(
            "the client's disk was full during the run: %d of its progress lines and live records were not written "
            "(the run went on)" % outcome["local_writes_dropped"])
    _recover_mutation_counter(report, run_dir, adapter, outcome or {})
    # the runner's memory journal, and the OOM kills of the mutations no evidence explains: before the verdict and
    # before the state is kept (a run with such kills keeps no state)
    memory.apply(report, run_dir / "results")
    cpu.apply(report, run_dir / "results")
    # the adapter's line of advice for a run whose processes were killed for memory (the summary has no profile), from
    # what the runner recorded after the preparation
    report_dir = run_dir / "results" / adapter.name
    if plan.get("baseline"):
        stage = memory.oom_stage(run_dir / "results")
        if stage == "baseline":
            report_dir = report_dir.with_name(adapter.name + "-baseline")
        elif stage != memory.TEST_STAGE:
            report_dir = None
    advice = adapter.memory_advice(plan.get("options") or {}, report_dir if report_dir and report_dir.is_dir() else None)
    if advice:
        report["meta"]["memory_advice"] = advice
    cleanup = report["meta"].get("cleanup") or ""
    if cleanup.startswith(RELEASE_FAILED):
        # The grant may still hold containers, images or disk on the VM: not a verdict the tests can make green.
        debt = report["meta"].get("release_debt") or {}
        gid, vm = report["meta"].get("grant_id") or "?", report["meta"].get("vm") or "?"
        if debt.get("expires"):
            expires = " until it expires %s %s" % (("by", debts.when(debt["expires"])) if debt.get("lease_known") else
                                                   ("about", debts.when(debt["expires"]) + " (an estimate)"))
        else:
            expires = ""
        if debt.get("kept", True):
            then = "the next progon command here (a run, status, list, wait) asks the VM to release it"
        else:
            then = "no release debt could be kept here: the VM's operator releases it (release --grant ID --force)"
        report["stages"].append(model.new_stage(
            "release", "fail", ("the grant %s on %s was not released (%s): its resources may remain on the VM%s; %s; "
                                "the run directory is kept" % (gid, vm, cleanup[len(RELEASE_FAILED):].strip(), expires,
                                                               then))[:REASON_MAX],
            run_dir / CALLS_LOG if (run_dir / CALLS_LOG).is_file() else None))
    broker = diagnostics.digest(Path(run_dir) / DIAGNOSTICS_FILE)
    if broker is None and live_broker:
        broker = dict(live_broker, live=True)
    if broker is not None:
        report["meta"]["broker"] = broker
        if plan.get("broker_refusal") == "fail" and broker.get("first"):
            _broker_refusal_failure(report, run_dir, adapter, broker["first"])
    _container_oom_failure(report, run_dir, adapter, broker, outcome)
    for stage in report["stages"]:
        if stage["status"] == "fail" and stage.get("log") and "tail" not in stage:
            stage["tail"] = _tail(stage["log"], noise=getattr(adapter, "tail_noise", ()))


def _broker_refusal_failure(report, run_dir, adapter, refusal):
    """`broker_refusal = "fail"`: the first reported refusal fails the run as an infrastructure failure.

    It goes before any other failed stage, so it is the verdict's cause (a run it stopped, or one that ended
    green, red or by timeout after it). The stage is the runner stage that had started when the broker refused,
    else the last one that started, else `test`. Its log is that stage's log, where the code that met the refusal
    wrote what it did about it; the refusals themselves are in the summary's broker line and `show --infra`.
    """
    run_dir = Path(run_dir)
    path = run_dir / "results" / "progon" / "stages.tsv"
    rows = parse_stages(path.read_text(errors="replace")) if path.is_file() else []
    started = [(name, epoch) for name, status, epoch in rows if status == "start"]
    moment = diagnostics.epoch(refusal.get("at"))
    before = [name for name, epoch in started if moment is not None and epoch is not None and epoch <= moment]
    name = before[-1] if before else started[-1][0] if started else "test"
    log = _stage_log(run_dir / "results", name, adapter)
    if not log.is_file():
        log = run_dir / DIAGNOSTICS_FILE
    stage = model.new_stage(name, "fail", diagnostics.refusal_text(refusal, REASON_MAX),
                            log if log.is_file() else None)
    stage["broker_refusal"] = True
    stages = report["stages"]
    index = next((i for i, s in enumerate(stages) if s["status"] == "fail"), len(stages))
    stages.insert(index, stage)


def _finalize_results(report, run_dir, plan, adapter, outcome, cancelled, activity):
    results = run_dir / "results"
    stages = report["stages"]
    if any(s["status"] == "fail" for s in stages):
        return  # failed before any VM contact
    report["meta"]["vm"] = outcome["vm"]
    if outcome.get("vm_host"):
        report["meta"]["vm_host"] = outcome["vm_host"]
    report["meta"]["grant_id"] = outcome["grant_id"]
    report["meta"]["cleanup"] = outcome["cleanup"]
    if outcome.get("release_debt"):
        report["meta"]["release_debt"] = outcome["release_debt"]
    runner_stages = _read_stages(results)
    if outcome["run_state"] in ("stalled", "timeout") and outcome.get("results_whole") \
            and outcome.get("stop_confirmed") \
            and outcome.get("container_exit") is not None and death.read_stop(results / "progon") is None \
            and _ended_by_itself(runner_stages, outcome, results, adapter):
        # the runner ended on its own between the last live read and the stall's stop: the stop was answered and the
        # container's end seen, its stop trap never ran (no stop.txt), and its end is one the script makes itself; a
        # container the stop killed (exit 137 after the last stage closed or failed) is the stall's
        outcome["run_state"] = "exited"
    phase = None
    for name, info in runner_stages.items():
        phase = name
        status = "ok" if info["status"] in ("ok", "done") else "fail" if info["status"] == "fail" else "started"
        if info["status"] == "fail":
            log = results / "progon" / ("%s.log" % name)
            reason = "exit %s: %s" % (info["exit"], _last_line(log) or "no output")
            stages.append(model.new_stage(name, "fail", reason, log if log.is_file() else None))
        elif status == "ok":
            stages.append(model.new_stage(name, "ok"))

    calls = run_dir / CALLS_LOG
    export, export_meta = _export(run_dir, outcome)
    if export_meta is not None:
        report["meta"]["export"] = export_meta
    _files(report, run_dir, outcome, adapter)
    # the version of the tool the run used, as the runner recorded it (Adapter.tool_version)
    version = adapter.tool_version(results / adapter.name) if (results / adapter.name).is_dir() else None
    if version:
        report["meta"]["tool"] = {"name": adapter.name, "version": version}
    if adapter.kind == "mutation":
        progon_dir = results / "progon"
        test = runner_stages.get("test")
        if test and test.get("started") and test.get("ended", 0) > test["started"]:
            report["meta"]["mutation_test_seconds"] = test["ended"] - test["started"]
        died = death.decide(outcome["run_state"], outcome.get("stop_confirmed"), death.read_stop(progon_dir),
                            death.read_tool_status(progon_dir), death.read_tool_exit(progon_dir),
                            outcome["container_exit"], None if test is None else test["status"] == "done",
                            _runner_oom_seen(outcome, results),
                            outcome.get("finished_at"),
                            open_stage=any(info["status"] == "start" for info in runner_stages.values()))
        if died is not None:
            report["meta"]["death"] = died
    # A mutation tool's results are read whenever the results came, whatever stage the runner reached: what the tool
    # wrote on the way is the partial result of a run that died.
    mutation_results = adapter.kind == "mutation" and outcome.get("results_whole")
    if outcome["refusal"]:
        stages.append(_refusal_stage(outcome["refusal"], calls))
        if mutation_results:
            _collect_mutation(report, results, plan, adapter, export, run_dir)
        return
    run_state = outcome["run_state"]
    error = outcome["error"]
    # The runner's own last word, exported with the results, else the last one a live read saw.
    exported = _tail(results / "progon" / "activity.txt", 1)
    # the phase the tool logs nothing in, at the stop: from the same last activity line the reason names
    stopped_in = adapter.quiet_phase(exported[0] if exported else activity, outcome.get("quiet_phase"))
    activity = _quiet_activity(exported[0] if exported else activity, results, adapter)
    last = "; last activity: %s" % activity if activity else ""
    quiet = outcome.get("quiet_seconds") or 0
    timeout_stage = None
    if run_state == "timeout":
        # how long the run had made no progress when it was stopped: a run still going, or one stuck
        still = "; %s before it" % quiet_text(quiet) if quiet >= QUIET_SHOWN_SECONDS else ""
        if stopped_in:
            # stopped in a phase the tool logs nothing in: what it was doing, and what to change
            still = "; stopped during %s; give the run a larger --timeout or narrow it" % stopped_in
        stage = model.new_stage(phase or "test", "fail",
                                ("run exceeded timeout_seconds=%d" % plan["timeout_seconds"] + still + last)[:REASON_MAX],
                                _stage_log(results, phase or "test", adapter))
        stage["timeout"] = True
        # ahead of a stage the runner failed on its way out after the stop, as a stall's
        failed = next((i for i, kept in enumerate(stages) if kept["status"] == "fail"), len(stages))
        stages.insert(failed, stage)
        timeout_stage = stage
    elif run_state == "stalled":
        # the stage the read that saw the stall was in, whatever the results say (they may be missing): its phase
        # line names it, alone or with what it does (`test: locating the mutants`)
        # (the stage the journal of that read has open; else the phase line's own, whose words an adapter may write
        # in another stage, as `test: locating the mutants` in the baseline)
        label = (outcome.get("stall_phase") or "").partition(":")[0].strip()
        seen = outcome.get("stall_stage") or (
            label if re.fullmatch(r"[a-z][a-z0-9_]*", label) and label != script.PHASE_DONE else phase)
        if "stall_activity" in outcome:
            # that read's activity as it was, none included: the logs the results bring may have lines written after
            # it, so a tool's note (`tail_noise`) is not replaced by one of them
            said = outcome["stall_activity"]
            last = "; last activity: %s" % said if said else ""
        stage = model.new_stage(seen or "test", "fail",
                                ("stopped: %s in stage %s (stall_timeout_seconds=%d)"
                                 % (quiet_text(quiet), seen or "test", plan["stall_timeout_seconds"]) + last)[:REASON_MAX],
                                _stage_log(results, seen or "test", adapter))
        stage["timeout"] = True
        stage["stalled"] = True
        # ahead of a stage the runner failed on its way out after the stop: the verdict is the first failed stage's
        failed = next((i for i, kept in enumerate(stages) if kept["status"] == "fail"), len(stages))
        stages.insert(failed, stage)
        timeout_stage = stage
    elif run_state == "interrupted" or cancelled:
        reason = "cancelled" if cancelled else "interrupted"
        where = phase or outcome.get("interrupted_stage")
        if runner_stages.get("test", {}).get("status") == "done":
            reason += " after the tests had completed (stage %s, %ds)" % (phase, report["meta"].get("seconds") or 0)
        elif where:
            reason += " during stage %s after %ds" % (where, report["meta"].get("seconds") or 0)
        image_log = run_dir / IMAGE_STAGE_LOG
        log = _stage_log(results, phase, adapter) if phase \
            else image_log if where == "image" and image_log.is_file() else calls
        stage = model.new_stage(where or "quota", "fail", (reason + last)[:REASON_MAX], log)
        stage["cancelled"] = True
        stages.append(stage)
    elif error:
        stage = model.new_stage(error["stage"], "fail", _error_reason(error), calls)
        if "cause" in error:
            stage["cause"] = error["cause"]
        stages.append(stage)
    elif not runner_stages and script.missing_tools(results):
        # an image built from the project's folder without a utility the runner runs: it stopped before any stage
        stages.append(model.new_stage("image", "fail", script.missing_tools_reason(script.missing_tools(results)),
                                      results / script.MISSING_TOOLS))
    elif not runner_stages:
        reason = "the runner script did not start (%s)" % _container_text(outcome)
        stages.append(model.new_stage("image", "fail", reason, results / "runner.log"))
    elif run_state == "exited":
        stage = _runner_exit_failure(runner_stages, outcome, results, adapter, last)
        if stage is not None:
            stages.append(stage)

    if adapter.kind == "mutation" and (mutation_results or "test" in runner_stages):
        tests = _collect_mutation(report, results, plan, adapter, export, run_dir)
        if tests is None or "test" not in runner_stages:
            return
        if timeout_stage and not cancelled and _diagnostic_stop(timeout_stage, runner_stages, results, adapter, tests):
            stages.remove(timeout_stage)
            report["meta"].pop("death", None)
            if timeout_stage["name"] == "baseline":
                report["baseline"] = {
                    "holds": False, "undecided": True, "timeout": True, "fail_to_pass": [],
                    "line": "baseline: comparison incomplete (%s)" % timeout_stage["reason"],
                    "log": timeout_stage["log"],
                }
            else:
                report["meta"].setdefault("warnings", []).append(
                    "baseline diagnostic incomplete: " + timeout_stage["reason"])
        mutation = report["mutation"]
        if run_state == "exited" and not report["meta"].get("death"):
            # the stage ended, its tool not: a non-zero exit with mutants of the plan not run (SC-001)
            initial_failed = any(t.get("rawStatus") == INITIAL_RUN for t in tests or ())
            short = death.ended_short(death.read_tool_status(results / "progon"),
                                      death.read_tool_exit(results / "progon"), outcome["container_exit"], mutation,
                                      _runner_oom_seen(outcome, results), outcome.get("finished_at"),
                                      initial_failed=initial_failed)
            if short is not None:
                report["meta"]["death"] = short
    elif "test" in runner_stages:
        try:
            tests, extra_stages, mutation = adapter.collect(results / adapter.name, plan["options"], plan["selection"])
        except Exception as exc:  # noqa: BLE001 - a report of a shape the adapter does not expect is no verdict
            stages.append(model.new_stage("collection", "fail", _parse_failure("reports", exc)))
            return
        if plan.get("tests_policy"):
            tests, ignored = policy.apply(tests, plan["tests_policy"])
            if ignored:
                report["meta"][policy.IGNORED_KEY] = ignored
        report["results"]["tests"] = tests
        report["mutation"] = mutation
        stages.extend(extra_stages)
    if "test" in runner_stages:
        test_exit = runner_stages["test"].get("exit")
        stream = results / adapter.name / "stream.log"
        log = stream if stream.is_file() else results / "runner.log"
        if adapter.kind == "mutation":
            initial = [t for t in tests if t.get("rawStatus") == "initial-run"]
            finished = runner_stages["test"]["status"] == "done"
            counted = [t for t in tests if model.is_counted(t) and t["status"] == model.FAILED]
            # A tool a signal ended (its status says so, or a wrapper passed on a signal's code; without a status of
            # its process, the stage's exit above 128, as the shell gives a child a signal ended) did not finish,
            # whatever its report holds: no mutant, no failed test of its initial run, explains it.
            tool_status = death.read_tool_status(results / "progon")
            exited = _tool_exited(tool_status)
            if tool_status is None or tool_status[0] == "unknown":
                code = _exit_code(test_exit)
                signalled = code is not None and code > 128
            else:
                signalled = not exited
            unusable = {"unknown": "no exit file", "": "an empty exit file"}
            if finished and signalled and not _failed(stages):
                # first: the status of the tool's process is evidence of its own, whatever the stage's exit file
                why = ("ended by signal %s" % tool_status[1] if tool_status and tool_status[0] == "signal"
                       else "with a signal's code")
                exited_as = ("exited %s" % test_exit if test_exit not in unusable
                             else "exit is unknown (%s)," % unusable[test_exit])
                stages.append(model.new_stage(
                    "test", "fail", ("the tool %s %s: %s"
                                     % (exited_as, why, _error_line(log) or "no output"))[:REASON_MAX], log))
            elif finished and test_exit in unusable and not counted and not _failed(stages):
                # No usable exit of the tool (its exit file missing or empty): whatever report it left is not known
                # to be complete, so it is no verdict, whatever its mutants say.
                stages.append(model.new_stage("test", "fail", ("the tool's exit is unknown (%s): %s" % (
                    unusable[test_exit], _error_line(log) or "no output"))[:REASON_MAX], log))
            elif mutation is None and not initial and finished:
                stages.append(model.new_stage("test", "fail", "exit %s, no mutation report: %s"
                                              % (test_exit, _error_line(log) or "no output"), log))
            elif mutation is not None and finished and test_exit != "0" and not _failed(stages) and not counted:
                # The tool stopped with mutants it never ran and no failed test says why (its initial test run
                # failing is a test failure, exit 1): the run is cut short, not measured (an OOM, a crash). A
                # mutant whose tests the adapter's evidence shows died (Pending, `signal` or `memory`) was run: a
                # result whole but for those, of a tool that exited by itself, is the tool's own (StrykerJS exits 1
                # for its break threshold).
                pending = [m for m in mutation["mutants"] if m["status"] == "Pending"]
                if pending and not (exited and _complete_but_killed_tests(mutation)):
                    not_run = sum(1 for m in pending if m.get("pendingReason") not in KILLED_TESTS)
                    why = ("with %d mutant(s) not run" % not_run if not_run else
                           "with its data not whole (%s)" % mutation["incomplete_reason"]
                           if mutation.get("incomplete_reason") else
                           "with its data not whole (a mutant unlisted, a record unreadable or the plan short)"
                           if exited else
                           "with %d mutant(s) whose tests died and no status of its own exit" % len(pending))
                    stages.append(model.new_stage(
                        "test", "fail", ("the tool exited %s %s: %s"
                                         % (test_exit, why, _error_line(log) or "no output"))[:REASON_MAX], log))
        else:
            counted_failures = [t for t in tests if model.is_counted(t) and t["status"] == model.FAILED]
            explained = any(s["status"] == "fail" and s["name"] == "test" for s in extra_stages)
            if (test_exit not in ("0", None) and not counted_failures and runner_stages["test"]["status"] == "done"
                    and not explained):
                # An empty exit file is no usable exit either: the report alone does not make the run green. A failed
                # test stage the adapter found in the tool's output (a web server that did not start) says why
                # already; a failed stage of another step does not.
                stages.append(model.new_stage("test", "fail", "test command exited %s without a failing test in its "
                                              "report" % (test_exit or "with no code (an empty exit file)"), log))
        if plan.get("baseline") and report.get("baseline") is None:
            from .baseline import compare
            try:
                report["baseline"] = compare(adapter, results, plan, runner_stages, tests)
            except Exception as exc:  # noqa: BLE001 - as the main reports: an unreadable baseline is no verdict
                stages.append(model.new_stage("collection", "fail", _parse_failure("the baseline's reports", exc)))


def _diagnostic_stop(stage, runner_stages, results, adapter, tests):
    """Keep the confirmed failure of a legacy baseline through its diagnostic or a comparison deadline."""
    diagnostic = script.BASELINE_DIAGNOSTIC
    if not adapter.baseline_diagnostic_log or diagnostic not in runner_stages:
        return False
    if stage["name"] == "baseline":
        if (stage.get("stalled") or runner_stages[diagnostic]["status"] != "ok"
                or runner_stages["baseline"]["status"] not in ("start", script.STAGE_STOPPED)):
            return False
    elif stage["name"] != diagnostic or (
            not stage.get("stalled") and runner_stages[diagnostic]["status"] not in ("start", script.STAGE_STOPPED)):
        return False
    test = runner_stages["test"]
    code = _exit_code(test["exit"])
    if test["status"] != "done" or code is None or not 1 <= code <= 128:
        return False
    status = death.read_tool_status(results / "progon")
    return ((status is None or status[0] == "unknown" or status == ("exit", str(code)))
            and any(t.get("rawStatus") == INITIAL_RUN and t["status"] == model.FAILED and model.is_counted(t)
                    for t in tests))


def _internal_text(when, exc):
    text = " ".join(str(exc).split())
    return ("progon internal error %s: %s%s" % (when, type(exc).__name__, ": " + text if text else ""))[:REASON_MAX]


def _parse_failure(what, exc):
    text = " ".join(str(exc).split())
    kind = "" if isinstance(exc, (OSError, ValueError)) else type(exc).__name__ + ": "
    return ("cannot parse %s: %s%s" % (what, kind, text))[:REASON_MAX]


def _failed(stages):
    return any(s["status"] == "fail" for s in stages)


def _container_text(outcome):
    """`container exit 137, OOM-killed`: how the runner container ended."""
    return "container exit %s%s" % (outcome["container_exit"], ", OOM-killed" if outcome["oom_killed"] else "")


def _open_stage(read):
    """The stage a live read's journal (stages.tsv) has begun and not ended, the last such one; None without one."""
    status = {}
    for stage, state, _ in parse_stages(read.get(STAGES_FILE)):
        status.pop(stage, None)
        status[stage] = state
    opened = [stage for stage, state in status.items() if state == "start"]
    return opened[-1] if opened else None


def _ended_by_itself(runner_stages, outcome, results, adapter):
    """Whether the runner's own end is what the container's exit shows: a failed stage and the exit the script gives
    after one (STAGE_FAILED_EXIT), or every stage closed, its end mark and the exit it gives (_runner_exit_failure).
    No stage row, or any other exit (137: a kill), is not."""
    if not runner_stages:
        return False
    if any(info["status"] == "fail" for info in runner_stages.values()):
        return _exit_code(outcome["container_exit"]) == script.STAGE_FAILED_EXIT
    return _runner_exit_failure(runner_stages, outcome, results, adapter, "") is None


def _runner_exit_failure(runner_stages, outcome, results, adapter, last):
    """The failed stage of a runner that exited on its own as a finished runner script never does, else None.

    A stage the runner began and never closed (no `ok`, `fail` or `done` row) means the runner died in it. With
    every stage closed and none failed, the script's own end is the only way out (script.py): after the test stage
    and every stage after it (a wrapper's `finalize`, the baseline) it writes PHASE_DONE to phase.txt and exits 0
    when the tests exited 0, STAGE_FAILED_EXIT when their exit is unknown, else 1. A runner without that mark, or
    with another container exit (killed between two stages, e.g. after `test done` and before `finalize`, or before
    the test stage began), did not finish: what its stages left behind is not a verdict.
    """
    opened = [name for name, info in runner_stages.items() if info["status"] in ("start", script.STAGE_STOPPED)]
    last_stage = list(runner_stages)[-1]
    if opened:
        name = opened[-1]
        if runner_stages[name]["status"] == script.STAGE_STOPPED:
            # Its TERM or INT trap ran (script.STOP_LINES): something on the VM stopped the container.
            reason = "the runner was stopped by a signal during stage %s (it exited %s; %s)%s" % (
                name, runner_stages[name]["exit"], _container_text(outcome), last)
        else:
            reason = "the runner exited during stage %s (%s)%s" % (name, _container_text(outcome), last)
    elif any(info["status"] == "fail" for info in runner_stages.values()):
        return None
    elif "test" not in runner_stages:
        name = last_stage
        reason = "the runner exited after stage %s, before the test stage began (%s)%s" % (
            name, _container_text(outcome), last)
    else:
        test_exit = runner_stages["test"].get("exit")
        # As the script's own `case` does: only `unknown` (no exit file) is STAGE_FAILED_EXIT, anything else non-zero 1.
        expected = 0 if test_exit == "0" else script.STAGE_FAILED_EXIT if test_exit == "unknown" else 1
        finished = _tail(results / "progon" / "phase.txt", 1) == [script.PHASE_DONE]
        if finished and _exit_code(outcome["container_exit"]) == expected:
            return None
        name = last_stage
        if finished:
            reason = ("the runner exited after stage %s ended without finishing (%s; a runner that finishes exits %d)%s"
                      % (name, _container_text(outcome), expected, last))
        else:
            # Its last stage ended, but the script did not reach its end (e.g. killed before a wrapper's `finalize`).
            reason = ("the runner exited after stage %s ended, before the end of its script (%s; no `%s` in "
                      "progon/phase.txt)%s" % (name, _container_text(outcome), script.PHASE_DONE, last))
    return model.new_stage(name, "fail", reason[:REASON_MAX], _stage_log(results, name, adapter))


def _exit_code(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _only_the_runner_oom_killed(killed, outcome):
    """Whether the runner is the only container of the grant known to be OOM-killed: no other one listed, and the
    server's count over the grant, which also has the containers no listing shows (removed, dropped), has none
    besides it. A run with the broker read from a server without the count, or whose last diagnostics failed, cannot
    rule another one out; a run without the broker has no other container, unless a count read says so."""
    if set(killed) != {RUNNER_CONTAINER}:
        return False
    total = outcome.get("oom_total")
    others = total is not None and not (total == 0 or (total == 1 and outcome.get("last_oom") == RUNNER_CONTAINER))
    if not outcome.get("broker"):
        return not others
    return total is not None and not outcome.get("diagnostics_error") and not others


def _tool_oom_only(report, results, runner_stages, outcome):
    """Whether the runner container's OOM kills were all of processes the mutation tool started and outlived: the
    runner wrote its final memory reading (it was not killed: a killed runner writes none), every kill fell in the
    test stage, which ended, while the stage's tool process ran (memory.kills_outside_tool); the tool's own process
    exited (no signal ended it), the results came whole and the
    mutation result is complete but for the mutants whose tests the adapter's evidence shows died (Pending, `memory` or
    `signal`: their own result, not measured): no other mutant Pending, none unlisted, no record unreadable."""
    runner_memory = memory.read(results) or {}
    kills = runner_memory.get("oom_kills") or 0
    tool_status = death.read_tool_status(results / "progon")
    mutation = report.get("mutation")
    if mutation is None:
        return False
    # every kill while the tool ran: one before it killed a helper, one after it the collection (mutmut results)
    return (runner_memory.get("state") == "final" and kills > 0 and kills == (runner_memory.get("oom_kills_test") or 0)
            and memory.kills_outside_tool(results) == 0
            and runner_stages.get("test", {}).get("status") == "done" and bool(outcome.get("results_whole"))
            and _tool_exited(tool_status) and _complete_but_killed_tests(mutation))


def _tool_exited(tool_status):
    """The tool's own process exited (no signal ended it). An exit code above 128 is a signal's, as a shell or a
    wrapper that runs the tool passes it on (137: SIGKILL): the tool did not outlive the kill."""
    if tool_status is None or tool_status[0] != "exit":
        return False
    code = _exit_code(tool_status[1])
    return code is not None and 0 <= code <= 128


def _complete_but_killed_tests(mutation):
    """The mutation result is complete once the mutants whose tests the adapter's evidence shows died (Pending,
    `memory` or `signal`) count as measured: no other mutant Pending, none unlisted, no record unreadable, the plan
    whole. An adapter that marks its data partial for a cause none of those fields shows says why (`incomplete_reason`,
    docs/adapters.md); one that gives no reason marked it for what the fields show, which this check reads itself."""
    measured = dict(mutation, mutants=[
        dict(m, status="RuntimeError") if m.get("status") == "Pending" and m.get("pendingReason") in KILLED_TESTS else m
        for m in mutation.get("mutants") or ()])
    if measured.get("incomplete_reason"):
        return False
    if measured.get("completeness") == model.PARTIAL:
        measured["completeness"] = model.COMPLETE
    return model.completeness(measured) == model.COMPLETE


def _container_oom_failure(report, run_dir, adapter, broker, outcome):
    """An OOM-killed container of the request fails the run as an infrastructure failure (exit 2).

    The containers are the runner (its `wait` reply), every container any diagnostics read listed during the
    run or after the release (a fixture, one the tests started, BuildKit), and, from a server that counts them,
    `oom_killed_total` over the whole grant, also containers whose records were dropped. What such a container did is
    lost, so no
    other verdict holds: the stage goes before any other failed stage (the tool's exit or a failed preparation are
    its consequences, a timeout may be), except a cancel, which stays the verdict. The diagnostics do not say when a
    container was created, so the stage is `test` when it began, else the last runner stage that began. A non-zero
    exit without an OOM kill fails nothing: tests may stop their own containers.

    A broker run whose diagnostics could not be read after the release cannot rule an OOM kill out: it fails as
    `collection`, so it is not green and keeps its results. Dropped container records from a server without the
    count fail nothing (a large suite would never be green): the summary warns that an OOM kill there is not visible.
    """
    outcome = dict(outcome or {})  # a copy: the final digest is noted here without changing the caller's outcome
    outcome["oom_containers"] = dict(outcome.get("oom_containers") or {})
    _note_oom(outcome, broker)
    killed = dict(outcome.get("oom_containers") or {})
    if outcome.get("oom_killed"):
        killed.setdefault(RUNNER_CONTAINER, outcome.get("container_exit"))
    if outcome.get("oom_total") and not killed:
        # Counted by the server over the whole grant: also a container whose record was dropped or never listed.
        killed[outcome.get("last_oom") or "of the request"] = None
    stages = report["stages"]
    results = Path(run_dir) / "results"
    if early := outcome.get("early_oom"):
        name, phase, limit = early["stage"], early["phase"], early["limit"]
        log = _stage_log(results, name, adapter)
        stage = model.new_stage(name, "fail", _early_oom_reason(phase, limit), log if log.is_file() else None)
        stage.update(oom_killed=True, oom_phase=phase, oom_limit=limit)
        _insert_oom_stage(stages, stage)
        return
    if not killed:
        if outcome.get("broker") and outcome.get("diagnostics_error") and verdict(report)[0] == EXIT_GREEN:
            # Only a green verdict needs the OOM ruled out; a red or failed run keeps its own cause and code.
            stages.append(model.new_stage(
                "collection", "fail", "the grant diagnostics were not read after the release (%s): an OOM kill of a "
                                      "container of the request cannot be ruled out" % outcome["diagnostics_error"],
                Path(run_dir) / CALLS_LOG if (Path(run_dir) / CALLS_LOG).is_file() else None))
        elif outcome.get("containers_dropped") and outcome.get("oom_total") is None:
            report["meta"].setdefault("warnings", []).append(DROPPED_WARNING)
        return
    runner_stages = _read_stages(results)
    if (adapter.kind == "mutation" and _only_the_runner_oom_killed(killed, outcome)
            and _tool_oom_only(report, results, runner_stages, outcome)):
        # The kernel killed a process of the tool's (the runner gives them the highest oom_score_adj): a mutant that
        # grew, whose result the tool gives; the runner lived to its end and the results came whole. The kills are in
        # the runner memory warning, and Killed/Timeout results and the kept state are judged by them (memory.apply).
        return
    name = "test" if "test" in runner_stages else list(runner_stages)[-1] if runner_stages else "image"
    names = sorted(killed, key=lambda n: (n != RUNNER_CONTAINER, n))
    reason = "container %s was OOM-killed%s" % (names[0], "" if killed[names[0]] is None else
                                                 " (exit %s)" % killed[names[0]])
    if len(names) > 1:
        reason += ", and %d more: %s" % (len(names) - 1, ", ".join(names[1:]))
    reason += "; raise the memory of that container or the profile's memory_mib"
    # The stage's log; without one (the run never started, e.g. a failed start), the diagnostics that name the
    # container, else the calls log. The containers themselves: the summary's broker line, `show --infra`.
    log = next((p for p in (_stage_log(results, name, adapter), Path(run_dir) / DIAGNOSTICS_FILE,
                            Path(run_dir) / CALLS_LOG) if p.is_file()), None)
    stage = model.new_stage(name, "fail", reason[:REASON_MAX], log)
    stage["oom_killed"] = True
    _insert_oom_stage(stages, stage)


def _insert_oom_stage(stages, stage):
    if any(s.get("cancelled") for s in stages):
        stages.append(stage)
        return
    index = next((i for i, s in enumerate(stages) if s["status"] == "fail"), len(stages))
    stages.insert(index, stage)


def _early_oom_reason(phase, limit):
    size = "unlimited" if limit == "max" else "%g MiB" % (limit / (1024 * 1024))
    return "runner OOM kill during %s (cgroup limit: %s); raise memory_mib" % (phase, size)


def _keep_state(report, run_dir, plan, adapter, results_whole=False):
    """After a run whose test stage finished with a report, keep the state files it exported for the next run.

    Only from results fetched and unpacked to the end (`results_whole`), and never after a run that timed out or was
    cancelled: a file cut off in the archive would replace the kept one. Never after a run in which the kernel killed
    for memory during the mutations without evidence bound to a mutant (`unbound_oom`): its Killed and Timeout results
    may not be the tests'; the next run starts from the state kept before. The same after a signal kill no evidence
    binds (`unbound_signal`): no adapter can name the results it made. Each file kept has first had the mutants
    this run did not measure dropped by the adapter (`drop_unmeasured_state`): one it could not clean is not kept."""
    kept = plan.get("state") or {}
    if not kept.get("files"):
        return
    report["meta"]["state"] = {"restored": kept["restored"], "dropped": kept.get("dropped", 0), "saved": []}
    results = Path(run_dir) / "results"
    finished = _read_stages(results).get("test", {}).get("status") == "done"
    # A failed unmutated baseline stops the mutation run before it has state to export.
    produced = report.get("mutation") is not None or any(
        test.get("rawStatus") != INITIAL_RUN for test in report["results"]["tests"])
    # A collection that failed (the results could not be fetched or unpacked whole) may have left any file half
    # written: nothing of it is kept.
    collected = results_whole and not any(s["name"] == "collection" and s["status"] == "fail"
                                          for s in report["stages"])
    # The run itself timed out or was cancelled (not one test's own timeout in a run that ended).
    stopped = next(("timed out" if s.get("timeout") else "was cancelled" if s.get("cancelled")
                    else "was stopped by an OOM kill during mutation startup" for s in report["stages"]
                    if s.get("timeout") or s.get("cancelled") or s.get("oom_phase")), None)
    unbound = bool(report["meta"].get("unbound_oom") or (report.get("mutation") or {}).get("unbound_oom"))
    # A signal kill no evidence binds to an attempt (`unbound_signal`): the result it made (a Killed of a test process
    # that passed, a Timeout of a test host's neighbour) is not known, so none is kept for the next run to reuse.
    signal = bool((report.get("mutation") or {}).get("unbound_signal"))
    # Mutants of the plan the report could not identify (unlisted) or records it could not read (unreadable): no
    # adapter can drop their entries, so a result the run did not establish could be kept as measured.
    unknown = (report.get("mutation") or {}).get("unlisted") or (report.get("mutation") or {}).get("unreadable")
    refused = []
    if finished and produced and stopped:
        refused = ["%s: not kept, the run %s" % (n, stopped) for n in kept["files"]]
    elif finished and produced and not collected:
        refused = ["%s: not kept, the results did not arrive whole" % n for n in kept["files"]]
    elif finished and produced and unbound:
        refused = ["%s: not kept, processes were killed for memory during the mutations without evidence bound to a "
                   "mutant" % n for n in kept["files"]]
    elif finished and produced and unknown:
        refused = ["%s: not kept, mutants of the run could not be identified or read" % n for n in kept["files"]]
    elif finished and produced and signal:
        refused = ["%s: not kept, processes were killed by a signal during the mutations without evidence bound to a "
                   "mutant" % n for n in kept["files"]]
    elif finished and produced:
        mutants = (report.get("mutation") or {}).get("mutants") or []
        names = []
        for name in kept["files"]:
            problem = state.export_problem(results, name)
            if not problem:
                try:
                    dropped = adapter.drop_unmeasured_state(name, results / state.RESULTS_DIR / name.rstrip("/"),
                                                            mutants)
                except Exception as exc:  # noqa: BLE001 - a file the adapter could not clean is not kept
                    dropped = "%s: %s" % (type(exc).__name__, exc)
                if dropped != STATE_OK:
                    problem = "its mutants not measured could not be dropped (%s)" % dropped
            if problem:
                refused.append("%s: not kept, %s" % (name, problem))
            else:
                names.append(name)
        report["meta"]["state"]["saved"] = state.save(results / state.RESULTS_DIR, names, kept["dir"], refused)
    if refused:
        report["meta"]["state"]["refused"] = refused
        report["meta"].setdefault("warnings", []).extend("incremental state " + r for r in refused)


# Refusal and error codes about the runner image that do not name it.
IMAGE_REFUSALS = ("preparation_pending", "preparation_busy", "insufficient_disk")


REFUSAL_ADVICE = {
    "insufficient_capacity": "the VMs are busy; retry later, or wait for capacity with --quota-wait S "
                             "(quota_wait_seconds in the profile)",
    "image_missing": "the image is not cached on the VM and the profile has prepare_image = false; drop that "
                     "line to let the VM pull it, or put the image on the VMs by hand",
    server.DRAINING: "the VMs are drained for maintenance; retry later, or wait for them with --quota-wait S "
                     "(quota_wait_seconds in the profile)",
    server.NO_SERVER: "no VM answered; check vm.hosts, vm.root, SSH access and vm.env_script",
    "image_unusable": errors.IMAGE_TOOLS_HINT,
    server.IMAGE_BUILDER_UNAVAILABLE: "no VM can build the project image now, for the reason named with "
                                      "each; kinds without image_build run there as before",
}


def _vm_reason(vm, info):
    """`vm1: transient_shortage`, `vm2: draining (docker upgrade)`: one VM's part of a refusal line."""
    info = info if isinstance(info, dict) else {}
    if info.get("reason") == server.DRAINING:
        return server.draining_text(vm, info)
    if info.get("reason") == server.IMAGE_BUILDER_UNAVAILABLE:
        return server.builder_text(vm, info)
    if info.get("reason") == server.UNREACHABLE and isinstance(info.get("next_probe"), (int, float)):
        return "%s: unreachable, skipped until %s UTC" % (vm, reach.clock_text(info["next_probe"]))
    if "disk_mib" in (info.get("resources") or ()):
        return server.capacity_text(vm, info)
    return "%s: %s" % (vm, info.get("kind") or info.get("reason", "?"))


def _capacities(per_vm):
    """`: vm1 cpu 14, vm2 cpu 14` from the never-fits reasons of `insufficient_capacity`."""
    shown = []
    for vm, info in sorted((per_vm or {}).items()):
        capacity = (info or {}).get("capacity")
        if isinstance(capacity, dict):
            shown += ["%s %s %s" % (vm, name, ("%g" % value) if isinstance(value, (int, float)) else value)
                      for name, value in capacity.items()]
    return (": " + ", ".join(shown)) if shown else ""


def _vm_part(vm, info):
    """One VM's part of a refusal line, at most VM_REASON_MAX characters: a long one is shortened on its own."""
    text = _vm_reason(vm, info)
    return text if len(text) <= VM_REASON_MAX else text[:VM_REASON_MAX - 3] + "..."


def _bounded(text):
    return text if len(text) <= VM_REASON_MAX else text[:VM_REASON_MAX - 3] + "..."


def _error_reason(error):
    """An error's line, at most REASON_MAX characters; then, for a run its image stage took to every VM that could
    take it, each of those VMs with its own reason, and why the rest of the pool took none, each bounded by itself:
    the line keeps every VM."""
    reason = error["reason"][:REASON_MAX]
    if error.get("tried"):
        reason += "; tried on every VM that could take it: " + ", ".join(_bounded(line) for line in error["tried"])
    if error.get("others"):
        reason += "; no other VM took it: " + error["others"]
    return reason


def _refusal_stage(refusal, log):
    """A refused request: the image stage for image refusals, else quota. One line, with progon's advice: the code,
    every VM's own reason (each bounded by itself, VM_REASON_MAX) and the advice are kept whole, never cut as one."""
    if not isinstance(refusal, dict):
        return model.new_stage("quota", "fail", "refused: %s" % str(refusal)[:REASON_MAX], log)
    code = refusal.get("code") or "unknown"
    stage = "image" if _is_image_code(code) else "quota"
    reason = "refused: %s" % code
    per_vm = refusal.get("vm_reasons")
    if isinstance(per_vm, dict) and per_vm:
        reason += " (%s)" % ", ".join(_vm_part(vm, info) for vm, info in sorted(per_vm.items()))
    advice = REFUSAL_ADVICE.get(code)
    if refusal.get("never_fits"):
        advice = "waiting cannot help, the budget is not below what the VM can ever grant (total minus reserves%s); " \
                 "lower cpu, memory_mib or disk_gib in the profile, or pass --cpu/--memory-mib" % _capacities(per_vm)
    elif refusal.get("quota_wait_expired") and code == server.NO_SERVER:
        advice = "no VM answered within the quota wait; check vm.hosts, vm.root, SSH access and vm.env_script, " \
                 "or retry later"
    elif refusal.get("quota_wait_expired"):
        advice = "no VM had capacity within the quota wait; retry later or wait longer (--quota-wait S)"
    if advice:
        reason += "; " + advice
    return model.new_stage(stage, "fail", reason, log)


def _cleanup(run_dir, plan, code, files_meta=None):
    """Keep the raw results with --keep or a non-green result. Files the profile asks to retain always stay."""
    if code == 0 and not plan.get("keep"):
        retention.remove_raw(run_dir, plan["adapter"], files_meta or {}, names=("results", SERVER_DIR, "run.json"))


GROUP_NOTIFIED = "notified"


def _notify(config, run_dir, plan, code):
    """Run notify_command after a background run; for a split, once, when the whole group has ended."""
    if not plan.get("background") or not config.notify_command:
        return
    if plan.get("group"):
        _notify_group(config, plan["group"]["id"])
        return
    _run_notify(config, plan["run_id"], code, run_dir / "summary.txt")


def _notify_group(config, group_id):
    from . import group as groups
    group_dir = Path(config.groups_dir) / group_id
    info = groups.load(group_dir)
    deadline = time.monotonic() + store.START_GRACE_SECONDS
    while True:
        parts = groups.parts_of(config, info)
        pending = [part for part in parts if not part.done]
        if not pending:
            break
        # A part with a supervisor will notify when it finishes. A prepared part may have no process
        # left to do that, so let its launch grace elapse while the last active finisher is still here.
        if any(part.status != "starting" or part.state.get("status") not in (None, "prepared") for part in pending):
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(RESULTS_SAVE_RETRY, remaining))
    summary = group_dir / "summary.txt"
    marker = group_dir / GROUP_NOTIFIED
    for retry in (True, False):
        try:
            with (group_dir / groups.GROUP_FILE).open("rb") as descriptor:
                # The last parts can end together. Publish the entire summary before claiming the notification.
                fcntl.flock(descriptor, fcntl.LOCK_EX)
                if marker.exists():
                    return
                lines, code = groups.summary_with_tail(config, info, parts)
                with store.atomic_file(summary) as temporary:
                    temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
                try:
                    os.close(os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
                except FileExistsError:
                    return
        except OSError as exc:
            if not retry or not retention.no_space(exc):
                raise
            time.sleep(RESULTS_SAVE_RETRY)
        else:
            break
    _run_notify(config, group_id, code, summary)


def _run_notify(config, run_id, code, summary):
    env = dict(os.environ, PROGON_RUN_ID=run_id, PROGON_EXIT=str(code), PROGON_SUMMARY=str(summary))
    try:
        subprocess.run(config.notify_command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        pass


def start_background(config, run_dir):
    """Detach a supervisor for a prepared run; returns its pid. From a progon.pyz it runs from this process's image
    of the archive, given on its stdin (progon.pyzimage): the build that prepared the run, whatever replaced the file
    since."""
    from . import pyzimage
    image = pyzimage.running_image()
    if image is None:
        root = str(Path(__file__).resolve().parent.parent)
        bootstrap = ("import sys; sys.path.insert(0, sys.argv[1]); from progon.cli import main; "
                     "sys.exit(main(sys.argv[2:]))")
        argv = [sys.executable, "-I", "-c", bootstrap, root, "_supervise", str(run_dir)]
    else:
        argv = [sys.executable, "-I", "-c", pyzimage.SUPERVISOR_BOOT, image[0], "_supervise", str(run_dir)]
    env = config.child_environment(os.environ)
    process = None
    try:
        with open(Path(run_dir) / "progress.log", "ab") as log:
            process = subprocess.Popen(argv, stdout=log, stderr=log,
                                       stdin=subprocess.DEVNULL if image is None else subprocess.PIPE, env=env,
                                       start_new_session=True, cwd=str(run_dir))
    except OSError as exc:
        if process is None:
            store.fail_launch(run_dir, "cannot start the supervisor: %s" % " ".join(str(exc).split())[:REASON_MAX])
        raise
    # The supervisor marks itself running as it starts; `starting` must not overwrite that, or `finished`.
    # Recorded before the image is sent: a supervisor that dies before taking it is then a lost run for `wait`.
    store.advance_state(run_dir, "starting", pid=process.pid, pid_identity=store.process_identity(process.pid))
    if image is not None:
        with process.stdin:
            process.stdin.write(image[1])
    return process.pid


def cancel(run_dir):
    """SIGTERM to the run's supervisor: "sent", "gone" (finished, or its process is gone) or "unknown" (the process
    cannot be proven to be the supervisor: nothing is sent, store.signal_run)."""
    state = store.read_state(run_dir)
    if state.get("status") == "finished":
        return "gone"
    return store.signal_run(state, signal.SIGTERM)

