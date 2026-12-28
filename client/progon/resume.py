"""Resume an interrupted mutation run from its verified, tool-native results."""

import glob
import hashlib
import json
import os
import shutil
import stat
import tempfile
from contextlib import closing
from pathlib import Path

from . import model, state, store
from .adapters.base import STATE_OK

DIRECTORY = "progon/resume"
COMPLETED_PART = "mutation-resume"
MEASURED = frozenset(("Killed", "Survived", "Timeout", "NoCoverage"))


def _encoded(value):
    return json.dumps(value, sort_keys=True, default=str).encode()


def _settings(profile, narrowing):
    return {
        "adapter": profile.adapter, "workdir": profile.workdir, "options": profile.options, "prepare": profile.prepare,
        "env": profile.env, "narrowing": narrowing, "image": profile.image,
        "fixtures": [vars(fixture) for fixture in profile.fixture], "network": profile.network,
    }


def _selection(chosen):
    return {name: value for name, value in chosen.items() if name in ("mode", "targets", "lines", "since")}


def _entry(name, path):
    mode = path.lstat().st_mode
    if stat.S_ISLNK(mode):
        content = hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest()
    else:
        with path.open("rb") as handle:
            content = hashlib.file_digest(handle, "sha256").hexdigest()
    return _encoded([name, mode, content])


def _planning_key(profile, selection, narrowing, records):
    digest = hashlib.sha256(_encoded([_settings(profile, narrowing), _selection(selection)]))
    for path in sorted(records):
        digest.update(records[path])
    return digest.hexdigest()


def source_keys(src, profile, selection, narrowing, scope):
    """Hash the snapshot being sent, including dirty files, modes and generated selection inputs."""
    digest = hashlib.sha256(_encoded([2, _settings(profile, narrowing)]))
    project_paths = {}
    for root, dirs, files in os.walk(src):
        dirs.sort()
        for name in sorted(files + [name for name in dirs if (Path(root) / name).is_symlink()]):
            path = Path(root) / name
            relative = path.relative_to(src).as_posix()
            entry = _entry(relative, path)
            digest.update(entry)
            if not relative.startswith(".progon-run/"):
                project_paths[relative] = entry

    def key(chosen):
        match = digest.copy()
        match.update(_encoded(_selection(chosen)))
        return match.hexdigest()

    planning = _planning_key(profile, scope if scope is not None else selection, narrowing, project_paths)
    return key(selection), key(scope) if scope is not None else None, planning


def previous_partition(config, profile, selection, files, narrowing):
    """Keep the original partition when an adapter cannot move checkpoints between parts.

    The VM's image identity and generated selection inputs are still checked before restoring the file.
    """
    from .snapshot import snapshot_links
    runs = Path(config.runs_dir)
    partitions = {}
    if not runs.is_dir():
        return None
    for path in sorted(runs.iterdir(), reverse=True):
        if not (path / "results" / DIRECTORY).is_dir():
            continue
        try:
            meta = store.read_json(path / "report.json")["meta"]
            if (meta["project"], meta["kind"]) == (profile.project, profile.kind):
                kept = meta["resume"]
                if isinstance(kept.get("planning"), str):
                    partitions.setdefault(kept["planning"], kept.get("parts", 1))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    if not partitions:
        return None
    try:
        paths = {**files, **snapshot_links(profile.sources)}
        records = {name: _entry(name, Path(path)) for name, path in paths.items()}
        parts = partitions.get(_planning_key(profile, selection, narrowing, records))
        return parts if type(parts) is int and parts > 0 else None
    except OSError:
        return None  # a source changed during planning; normal snapshot validation still runs


def restore(run_dir, plan, image, target, secret=None, max_bytes=None, adapter=None):
    """Find a retained partial whose source, command, selection and actual image all match."""
    retry = plan["resume"]
    if retry["fresh"] or not image:
        return []
    key = [retry["source"], image]
    scope = [retry["scope"], image] if retry.get("scope") else None
    candidates, interrupted_groups = [], set()
    for path in run_dir.parent.iterdir():
        checkpoint = path / "results" / DIRECTORY
        if not checkpoint.is_dir():
            checkpoint = path / COMPLETED_PART
        if path == run_dir or not checkpoint.is_dir():
            continue
        try:
            kept = store.read_json(path / "report.json")["meta"]["resume"]
            group = kept.get("group")
            if group is not None and not isinstance(group, str):
                continue
            if group and not kept.get("complete"):
                interrupted_groups.add(group)
            exact = kept["key"] == key
            if type(kept["measured"]) is int and (exact or (scope is not None and kept.get("scope") == scope)):
                candidates.append((exact, kept["measured"], checkpoint, kept))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    closed_groups = {kept.get("group") for _, _, _, kept in candidates if kept.get("complete")}
    interrupted_groups.update(group for group in closed_groups - interrupted_groups
                              if isinstance(group, str) and Path(group).name == group
                              and group_interrupted(run_dir.parent, group))
    candidates = sorted((exact, measured, checkpoint) for exact, measured, checkpoint, kept in candidates
                        if not kept.get("complete") or kept.get("group") in interrupted_groups)
    candidates.reverse()
    if scope is not None and any(not exact for exact, _, _ in candidates):
        def copies():
            for _, _, path in candidates:
                try:
                    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
                        if state.restore(path, retry["files"], tmp, secret, max_bytes):
                            yield Path(tmp)
                except (FileNotFoundError, state.TooLarge):
                    continue
        with closing(copies()) as inputs:
            if names := adapter.combine_resume(inputs, target, plan["selection"], max_bytes):
                return names
    for exact, _, path in candidates:
        if not exact:
            continue
        try:
            names = state.restore(path, retry["files"], target, secret, max_bytes)
        except FileNotFoundError:
            continue
        if names:
            return names
    return []


def group_interrupted(runs, group):
    """A sibling can time out before producing its own checkpoint."""
    for path in runs.glob(glob.escape(group) + "-p*"):
        try:
            report = store.read_json(path / "report.json")
            if any(stage.get("timeout") or stage.get("cancelled") or stage.get("cause") == "mutation_budget_exceeded"
                   for stage in report["stages"]):
                return True
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return False


def keep(report, run_dir, plan, adapter, outcome):
    """Save verified results from a stopped run or a completed part whose siblings may time out."""
    retry = plan.get("resume")
    image = outcome.get("resume_image")
    if not retry or not image or not outcome.get("results_whole"):
        return
    mutation = report.get("mutation") or {}
    group_info = plan.get("group") or {}
    group = None if group_info.get("independent") else group_info.get("id")
    stopped = any(stage["name"] == "test" and (stage.get("timeout") or stage.get("cancelled"))
                  for stage in report["stages"])
    complete_part = (group and model.completeness(mutation) == model.COMPLETE
                     and not any(stage["status"] == "fail" for stage in report["stages"]))
    if not stopped and not complete_part:
        return
    if (report["meta"].get("unbound_oom") or mutation.get("unbound_oom") or mutation.get("unbound_signal")
            or mutation.get("unreadable")):
        return
    mutants = [mutant for mutant in mutation.get("mutants", []) if mutant["status"] in MEASURED]
    if not mutants:
        return
    results = run_dir / "results"
    with tempfile.TemporaryDirectory(dir=results) as tmp:
        names = []
        for name in retry["files"]:
            entry = results / state.RESULTS_DIR / name.rstrip("/")
            if not entry.exists() or state.export_problem(results, name):
                continue
            copy = Path(tmp) / entry.name
            if state.is_directory(name):
                shutil.copytree(entry, copy, symlinks=True)
            else:
                shutil.copyfile(entry, copy)
            if adapter.filter_resume(name, copy, mutants) == STATE_OK:
                names.append(name)
        destination = results / DIRECTORY if stopped else Path(run_dir) / COMPLETED_PART
        if state.save(tmp, names, destination):
            report["meta"]["resume"] = {"key": [retry["source"], image], "measured": len(mutants)}
            if retry.get("planning"):
                report["meta"]["resume"]["planning"] = retry["planning"]
            if group:
                report["meta"]["resume"].update(group=group, complete=not stopped)
                report["meta"]["resume"]["parts"] = plan["group"].get("parts", 1)
            if retry.get("scope"):
                report["meta"]["resume"]["scope"] = [retry["scope"], image]
