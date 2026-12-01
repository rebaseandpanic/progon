"""Runs inside the runner, with the python that has Cosmic Ray installed: the steps around `cosmic-ray`.

Usage:
  python3 cosmic_ray_run.py config <project config> <out> [--module-path P]... [--git-branch REF] [--channel FILE]
  python3 cosmic_ray_run.py baseline-check <baseline dump>
  python3 cosmic_ray_run.py fingerprint <repository> <settings> <prepare env> <out>
  python3 cosmic_ray_run.py carry <kept session> <session> <kept fingerprint> <fingerprint> <note file>
  python3 cosmic_ray_run.py progress <session> <progress dir> <workdir prefix>

`config` writes the configuration of the run: the project's own, read with Cosmic Ray's loader, with
`module-path` replaced by the targets, the distributor set to `local` (the run has no HTTP workers) and,
for `--since`, `filters.git-filter.branch` set to the base of the change, which `cr-filter-git` reads. With
`--channel`, it writes progon's decision on reading the run on the way (`enabled`, or `disabled: <reason>`): the
installed Cosmic Ray must be a version progon knows (SUPPORTED_VERSIONS); the session itself is Cosmic Ray's and is
written whatever the decision.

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
import sqlite3
import sys
import time

POLL_SECONDS = 2
# The Cosmic Ray versions whose session and test runs progon reads on the way (their schema and distributor checked).
SUPPORTED_VERSIONS = ("8.9.0",)
KEY_COLUMNS = ("module_path", "operator_name", "operator_args", "occurrence", "start_pos_row", "start_pos_col",
               "end_pos_row", "end_pos_col")


def write_config(source, out, module_paths, branch):
    from cosmic_ray.config import load_config, serialize_config
    config = load_config(source)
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


def write_channel(path):
    """progon's decision on the channel of results on the way, by the installed Cosmic Ray's version."""
    import importlib.metadata
    try:
        version = importlib.metadata.version("cosmic-ray")
    except importlib.metadata.PackageNotFoundError:
        version = None
    if version in SUPPORTED_VERSIONS:
        line = "enabled"
    else:
        line = "disabled: cosmic-ray %s is not a version progon reads on the way (%s)" % (
            version or "of an unknown version", ", ".join(SUPPORTED_VERSIONS))
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(line + "\n")


def _connect(path):
    connection = sqlite3.connect(path, timeout=30)
    connection.execute("pragma foreign_keys=ON")
    return connection


def _keyed(connection, where):
    rows = connection.execute(
        "select s.job_id, %s, r.worker_outcome, r.output, r.test_outcome, r.diff from mutation_specs s "
        "left join work_results r on r.job_id = s.job_id %s" % (", ".join("s." + c for c in KEY_COLUMNS), where))
    return [(row[0], tuple(row[1:1 + len(KEY_COLUMNS)]), row[1 + len(KEY_COLUMNS):]) for row in rows]


def _load(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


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


def carry(kept_path, session_path, kept_files_path, files_path, note_path):
    kept_files, files = _load(kept_files_path), _load(files_path)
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
    killed = {key: result for _, key, result in old
              if str(result[0]).upper() == "NORMAL" and str(result[2]).upper() == "KILLED"}
    survivors = sum(1 for _, _, result in old
                    if str(result[0]).upper() == "NORMAL" and str(result[2]).upper() == "SURVIVED")
    session = _connect(session_path)
    new = _keyed(session, "where r.job_id is null")
    reused = 0
    with session:
        for job_id, key, _ in new:
            if key in killed:
                worker, output, test, diff = killed[key]
                session.execute("insert into work_results (worker_outcome, output, test_outcome, diff, job_id) "
                                "values (?, ?, ?, ?, ?)", (worker, output, test, diff, job_id))
                reused += 1
    session.close()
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
        module_paths, branch, channel = [], None, None
        rest = argv[3:]
        while rest:
            flag, value, rest = rest[0], rest[1], rest[2:]
            if flag == "--module-path":
                module_paths.append(value)
            elif flag == "--git-branch":
                branch = value
            elif flag == "--channel":
                channel = value
            else:
                raise SystemExit("unknown argument %s" % flag)
        if channel:
            write_channel(channel)
        write_config(source, out, module_paths, branch)
    elif command == "baseline-check":
        sys.exit(baseline_check(argv[1]))
    elif command == "fingerprint":
        fingerprint(*argv[1:5])
    elif command == "carry":
        carry(*argv[1:6])
    elif command == "progress":
        progress(*argv[1:4])
    else:
        raise SystemExit("unknown command %s" % command)


if __name__ == "__main__":
    main(sys.argv[1:])
