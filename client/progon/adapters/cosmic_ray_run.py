"""Runs inside the runner, with the python that has Cosmic Ray installed: the steps around `cosmic-ray`.

Usage:
  python3 cosmic_ray_run.py config <project config> <out> [--module-path P]... [--git-branch REF] [--channel FILE]
                                   [--attempts FILE]
  python3 cosmic_ray_run.py cosmic-ray <cosmic-ray arguments>...
  python3 cosmic_ray_run.py attempt <attempts file> <test command>...
  python3 cosmic_ray_run.py baseline-check <baseline dump>
  python3 cosmic_ray_run.py fingerprint <repository> <settings> <prepare env> <out>
  python3 cosmic_ray_run.py carry <kept session> <session> <kept fingerprint> <fingerprint> <note file>
  python3 cosmic_ray_run.py progress <session> <progress dir> <workdir prefix>

`config` writes the configuration of the run: the project's own, read with Cosmic Ray's loader, with
`module-path` replaced by the targets, the distributor set to `local` (the run has no HTTP workers) and,
for `--since`, `filters.git-filter.branch` set to the base of the change, which `cr-filter-git` reads. With
`--channel`, it writes progon's decision on reading the run on the way (`enabled`, or `disabled: <reason>`): the
installed Cosmic Ray must be a version progon knows (SUPPORTED_VERSIONS); the session itself is Cosmic Ray's and is
written whatever the decision. With `--attempts` too, and an `enabled` decision, the test command (a string, as
Cosmic Ray splits it) runs through `attempt`; a test command of another type keeps the run as before
(`disabled: ...`).

`cosmic-ray` is Cosmic Ray's own command line with its local distributor (8.9.0's `LocalDistributor.__call__`)
putting the job id of each work item into the environment ($PROGON_CR_JOB) while that item's test command runs:
Cosmic Ray copies the environment into the test command and gives it nothing else that names the item.

`attempt` runs the test command as its child and appends to the attempts file a whole JSON line before it
(`{"event": "start", "job": ...}`) and after it ended (`{"event": "end", "job": ..., "returncode": ...}`, a negative
code the signal), each written and synced before it goes on; it exits as the child did (128+N for signal N). Cosmic
Ray's own timeout kills the wrapper's whole process group: then there is no `end` line, and the result's output
says `timeout`. A test run without a job id (the baseline's) is written with `"job": null`.

`baseline-check` exits 0 only when the dump of `cosmic-ray baseline` holds exactly one result, normal and
survived (the tests passed without a mutation). `cosmic-ray baseline` itself fails only on a killed
baseline: a test command that cannot start (incompetent) or an exception exits 0.

`fingerprint` writes {path: "sha256 mode"} of every file of the repository as `prepare` left it (without
`.progon-run/` and `.git/`), the text of every link (one that leads out of the tree makes the run's results
not reusable), and digests of the run's settings (the file progon wrote) and of what `prepare` exported
through $PROGON_ENV, the Cosmic Ray version and the Python version. Only digests: the file is kept.

`carry` copies results of the kept session (the last run's) into the new one, for the pending mutants
that are the same mutation (module, operator, its arguments, occurrence, position), only when the
fingerprint of that run equals this one: no file, mode or setting changed. A change anywhere (another
module the mutated one imports, a test, data) can change what kills a mutant, so then nothing is reused.
Only Killed results (a timeout included) are copied; survivors and every other outcome are tested again.

`progress` rewrites <progress dir>/mutants.tsv (done, total, survived) from the session while
`cosmic-ray exec` runs, and appends each new survivor to survivors.tsv; it ends when its parent does.

Only the standard library besides Cosmic Ray itself (`config` uses `cosmic_ray.config`).
"""

import json
import os
import platform
import shlex
import sqlite3
import sys
import time

POLL_SECONDS = 2
# The Cosmic Ray versions whose session and test runs progon reads on the way (their schema and distributor checked).
SUPPORTED_VERSIONS = ("8.9.0",)
VERSION_FILE = "cosmic-ray-version.txt"  # next to the channel decision: the installed version, empty when unknown
KEY_COLUMNS = ("module_path", "operator_name", "operator_args", "occurrence", "start_pos_row", "start_pos_col",
               "end_pos_row", "end_pos_col")


def write_config(source, out, module_paths, branch, attempts=None, channel=None):
    from cosmic_ray.config import load_config, serialize_config
    config = load_config(source)
    decision = channel_decision()
    if decision == "enabled" and attempts:
        command = config.get("test-command")
        if isinstance(command, str):
            config["test-command"] = "%s %s attempt %s %s" % (
                shlex.quote(sys.executable), shlex.quote(os.path.abspath(__file__)), shlex.quote(attempts), command)
        else:
            decision = "disabled: the test-command of %s is not a string progon can wrap" % source
    if channel:
        with open(channel, "w", encoding="utf-8") as handle:
            handle.write(decision + "\n")
        # the version itself, apart from the reason: collect reads the session only of a version it knows
        with open(os.path.join(os.path.dirname(channel), VERSION_FILE), "w", encoding="utf-8") as handle:
            handle.write((installed_version() or "") + "\n")
    if module_paths:
        config["module-path"] = list(module_paths)
    distributor = config.get("distributor") or {}
    name = distributor.get("name") if isinstance(distributor, dict) else None
    if name != "local":
        print("progon: distributor %r of %s replaced by \"local\": the run has no HTTP workers" % (name, source))
    config["distributor"] = {"name": "local"}
    if branch:
        filters = dict(config.get("filters") or {})
        filters["git-filter"] = dict(filters.get("git-filter") or {}, branch=branch)
        config["filters"] = filters
    with open(out, "w", encoding="utf-8") as handle:
        handle.write(serialize_config(config))


def installed_version():
    import importlib.metadata
    try:
        return importlib.metadata.version("cosmic-ray")
    except importlib.metadata.PackageNotFoundError:
        return None


def channel_decision():
    """`enabled`, or `disabled: <reason>`, by the installed Cosmic Ray's version."""
    version = installed_version()
    if version in SUPPORTED_VERSIONS:
        return "enabled"
    return "disabled: cosmic-ray %s is not a version progon reads on the way (%s)" % (
        version or "of an unknown version", ", ".join(SUPPORTED_VERSIONS))


def run_cosmic_ray(argv):
    """Cosmic Ray's command line, its local distributor giving each work item's job id to the test command."""
    import cosmic_ray.distribution.local as local
    from cosmic_ray.mutating import mutate_and_test

    def call(self, pending_work, test_command, timeout, _distributor_config, on_task_complete):
        for work_item in pending_work:
            os.environ["PROGON_CR_JOB"] = work_item.job_id
            try:
                result = mutate_and_test(mutations=work_item.mutations, test_command=test_command, timeout=timeout)
            finally:
                os.environ.pop("PROGON_CR_JOB", None)
            on_task_complete(work_item.job_id, result)

    local.LocalDistributor.__call__ = call
    from cosmic_ray.cli import main as cosmic_ray_main
    sys.argv = ["cosmic-ray"] + list(argv)
    sys.exit(cosmic_ray_main())


def _record(path, entry):
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def attempt(path, command):
    """One test run of a work item, its start and its end in the attempts file; exits as the test run did."""
    import subprocess
    job = os.environ.get("PROGON_CR_JOB")
    _record(path, {"event": "start", "job": job, "t": round(time.time(), 3)})
    child = subprocess.Popen(command)
    code = child.wait()
    _record(path, {"event": "end", "job": job, "returncode": code, "t": round(time.time(), 3)})
    sys.exit(128 - code if code < 0 else code)


def _connect(path):
    connection = sqlite3.connect(path, timeout=30)
    connection.execute("pragma foreign_keys=ON")
    return connection


def _keyed(connection, where):
    rows = connection.execute(
        "select s.job_id, %s, r.worker_outcome, r.output, r.test_outcome, r.diff from mutation_specs s "
        "left join work_results r on r.job_id = s.job_id %s" % (", ".join("s." + c for c in KEY_COLUMNS), where))
    return [(row[0], tuple(row[1:1 + len(KEY_COLUMNS)]), row[1 + len(KEY_COLUMNS):]) for row in rows]


def read_fingerprints(path):
    """The file fingerprint map, or None when missing or unreadable."""
    try:
        with open(path, encoding="utf-8") as handle:
            saved = json.load(handle)
    except (OSError, ValueError):
        return None
    return saved if isinstance(saved, dict) else None


def baseline_check(path):
    try:
        with open(path, encoding="utf-8") as handle:
            lines = [json.loads(line) for line in handle if line.strip()]
    except (OSError, ValueError) as exc:
        print("progon: the baseline dump cannot be read (%s): no mutant is run" % exc)
        return 1
    results = [line[1] for line in lines if isinstance(line, list) and len(line) == 2]
    if len(lines) != 1 or len(results) != 1 or not isinstance(results[0], dict):
        print("progon: the baseline dump holds %d line(s), not one result: no mutant is run" % len(lines))
        return 1
    result = results[0]
    if result.get("worker_outcome") != "normal" or result.get("test_outcome") != "survived":
        print("progon: the baseline did not pass (worker %s, tests %s): no mutant is run"
              % (result.get("worker_outcome"), result.get("test_outcome")))
        return 1
    return 0


SKIPPED_DIRS = (".progon-run", ".git")


def _digest(data):
    import hashlib
    return hashlib.sha256(data).hexdigest()


def fingerprint(root, settings_path, env_path, out):
    """Digests only: the file is kept and exported, so no setting or environment value is written into it."""
    from importlib import metadata
    digests = {}
    root = os.path.realpath(root)
    for directory, names, files in os.walk(root):
        relative = os.path.relpath(directory, root)
        if relative == ".":
            names[:] = [n for n in names if n not in SKIPPED_DIRS]
        for name in sorted(files) + sorted(n for n in names if os.path.islink(os.path.join(directory, n))):
            path = os.path.join(directory, name)
            key = name if relative == "." else relative + "/" + name
            if os.path.islink(path):
                # A link is its text; one that leads out of the tree (or nowhere) cannot be compared.
                target = os.path.realpath(path)
                if not (target + os.sep).startswith(root + os.sep) or not os.path.exists(target):
                    digests["\0uncomparable"] = key
                digests[key] = "link " + os.readlink(path)
                continue
            if not os.path.isfile(path):
                continue
            with open(path, "rb") as handle:
                digests[key] = "%s %o" % (_digest(handle.read()), os.stat(path).st_mode & 0o7777)
    with open(settings_path, "rb") as handle:
        digests["\0settings"] = _digest(handle.read())
    # What `prepare` handed to the tests through $PROGON_ENV (NAME=value lines); none is an empty file.
    try:
        with open(env_path, "rb") as handle:
            digests["\0prepare-env"] = _digest(handle.read())
    except OSError:
        digests["\0prepare-env"] = "none"
    try:
        digests["\0cosmic-ray"] = metadata.version("cosmic-ray")
    except metadata.PackageNotFoundError:
        digests["\0cosmic-ray"] = "unknown"
    # The interpreter's version, not sys.version: builds of one image tag differ in their build date between VMs.
    digests["\0python"] = "%s %s" % (platform.python_implementation(), platform.python_version())
    with open(out, "w", encoding="utf-8") as handle:
        json.dump(digests, handle, sort_keys=True)


def carry(kept_path, session_path, kept_files_path, files_path, note_path, mode=""):
    kept_files, files = read_fingerprints(kept_files_path), read_fingerprints(files_path)
    if not os.path.isfile(kept_path) or kept_files is None or files is None:
        print("progon: no complete kept state, every mutant is tested")
        return
    if "\0uncomparable" in files:
        print("progon: kept state not reused: %s is a link that leads out of the tree, which cannot be compared"
              % files["\0uncomparable"])
        return
    if kept_files != files:
        changed = sorted(p for p in set(kept_files) | set(files) if kept_files.get(p) != files.get(p))
        shown = ", ".join(p.replace("\0", "") for p in changed[:5])
        shown += " (+%d more)" % (len(changed) - 5) if len(changed) > 5 else ""
        print("progon: kept state not reused: files or settings changed since it was measured: %s" % shown)
        return
    try:
        kept = _connect(kept_path)
        old = _keyed(kept, "")
        kept.close()
    except sqlite3.Error as exc:
        print("progon: the kept session cannot be read (%s), every mutant is tested" % exc)
        return
    statuses = ("KILLED", "SURVIVED") if mode == "exact" else ("KILLED",)
    measured = {key: result for _, key, result in old
                if str(result[0]).upper() == "NORMAL" and str(result[2]).upper() in statuses}
    survivors = sum(1 for _, _, result in old
                    if str(result[0]).upper() == "NORMAL" and str(result[2]).upper() == "SURVIVED")
    session = _connect(session_path)
    new = _keyed(session, "where r.job_id is null")
    reused = 0
    with session:
        for job_id, key, _ in new:
            if key in measured:
                worker, output, test, diff = measured[key]
                session.execute("insert into work_results (worker_outcome, output, test_outcome, diff, job_id) "
                                "values (?, ?, ?, ?, ?)", (worker, output, test, diff, job_id))
                reused += 1
    session.close()
    if mode == "exact":
        print("progon: %d measured mutant result(s) of the interrupted run reused" % reused)
    else:
        print("progon: %d killed mutant result(s) of the kept state reused (no file or setting changed); "
              "%d survivor(s) of the kept state are tested again" % (reused, survivors))
    with open(note_path, "w", encoding="utf-8") as handle:
        handle.write("%d\n" % reused)


def _replacement(diff):
    for line in (diff or "").splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            return line[1:].strip()
    return ""


def progress_once(session_path, directory, prefix, seen):
    """One look at the session: rewrite mutants.tsv, append the survivors not in `seen`. False when it cannot be read."""
    try:
        connection = sqlite3.connect("file:%s?mode=ro" % session_path, uri=True, timeout=5)
        try:
            total = connection.execute("select count(*) from work_items").fetchone()[0]
            rows = connection.execute(
                "select r.job_id, r.worker_outcome, r.test_outcome, r.diff, s.module_path, s.start_pos_row, "
                "s.operator_name from work_results r join mutation_specs s on s.job_id = r.job_id").fetchall()
        finally:
            connection.close()
    except sqlite3.Error:
        return False
    skipped = sum(1 for row in rows if str(row[1]).upper() == "SKIPPED")
    survived = [row for row in rows if str(row[1]).upper() == "NORMAL" and str(row[2]).upper() == "SURVIVED"]
    with open(directory + "/mutants.tsv.tmp", "w", encoding="utf-8") as handle:
        handle.write("%d\t%d\t%d\n" % (len(rows) - skipped, total - skipped, len(survived)))
    os.replace(directory + "/mutants.tsv.tmp", directory + "/mutants.tsv")
    fresh = [row for row in survived if row[0] not in seen]
    if fresh:
        with open(directory + "/survivors.tsv", "a", encoding="utf-8") as handle:
            for row in fresh:
                seen.add(row[0])
                handle.write("%s\t%s\t%s\t%s\n" % (prefix + row[4], row[5], row[6],
                                                   _replacement(row[3]).replace("\t", " ")))
    return True


def progress(session_path, directory, prefix):
    parent = os.getppid()
    seen = set()
    while os.getppid() == parent:
        progress_once(session_path, directory, prefix, seen)
        time.sleep(POLL_SECONDS)


def main(argv):
    command = argv[0]
    if command == "config":
        source, out = argv[1], argv[2]
        module_paths, branch, channel, attempts = [], None, None, None
        rest = argv[3:]
        while rest:
            flag, value, rest = rest[0], rest[1], rest[2:]
            if flag == "--module-path":
                module_paths.append(value)
            elif flag == "--git-branch":
                branch = value
            elif flag == "--channel":
                channel = value
            elif flag == "--attempts":
                attempts = value
            else:
                raise SystemExit("unknown argument %s" % flag)
        write_config(source, out, module_paths, branch, attempts, channel)
    elif command == "cosmic-ray":
        run_cosmic_ray(argv[1:])
    elif command == "attempt":
        attempt(argv[1], argv[2:])
    elif command == "baseline-check":
        sys.exit(baseline_check(argv[1]))
    elif command == "fingerprint":
        fingerprint(*argv[1:5])
    elif command == "carry":
        carry(*argv[1:7])
    elif command == "progress":
        progress(*argv[1:4])
    else:
        raise SystemExit("unknown command %s" % command)


if __name__ == "__main__":
    main(sys.argv[1:])
