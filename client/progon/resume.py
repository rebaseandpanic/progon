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
from .errors import EXIT_INFRASTRUCTURE, EXIT_TIMEOUT, ProgonError

DIRECTORY = "progon/resume"
COMPLETED_PART = "mutation-resume"
MEASURED = frozenset(("Killed", "Survived", "Timeout", "NoCoverage"))


class UnreadableCheckpoint(ProgonError):
    """A matching checkpoint could not be read and no fallback supplied usable results."""

    def __init__(self):
        super().__init__("snapshot", "matching checkpoints could not be read")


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


def snapshot_inputs_key(paths, settings):
    """Identity of the settings, paths, modes, contents and links that can affect a run's tests."""
    digest = hashlib.sha256(_encoded(settings))
    for name in sorted(paths):
        digest.update(_entry(name, Path(paths[name])))
    return digest.hexdigest()


def _planning_key(profile, selection, narrowing, records, image, history):
    digest = hashlib.sha256(_encoded([_settings(profile, narrowing), _selection(selection)]))
    if image or profile.image_setup or history:
        build = None if image is None else [image["final"], sorted((f["name"], f["tree"]) for f in image["folders"])]
        digest.update(_encoded([build, profile.image_setup, history]))
    for path in sorted(records):
        digest.update(records[path])
    return digest.hexdigest()


def _history_key(profile, bundle=None):
    if not profile.git_history:
        return None
    from .snapshot import history_graph
    return hashlib.sha256(history_graph(profile.sources[0]["repo"], bundle)).hexdigest()


def source_keys(src, profile, selection, narrowing, scope, image=None):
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

    from .snapshot import HISTORY_BUNDLE
    history = _history_key(profile, src / ".progon-run" / HISTORY_BUNDLE)
    planning = _planning_key(profile, scope if scope is not None else selection, narrowing, project_paths, image, history)
    return key(selection), key(scope) if scope is not None else None, planning


def _checkpoint(path):
    error = None
    for candidate in (path / "results" / DIRECTORY, path / COMPLETED_PART):
        try:
            if stat.S_ISDIR(candidate.stat().st_mode):
                return candidate
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as exc:
            error = exc
    if error is not None:
        raise error
    return None


def previous_partition(config, profile, selection, files, narrowing):
    """Keep the original partition when an adapter cannot move checkpoints between parts.

    The VM's image identity and generated selection inputs are still checked before restoring the file.
    """
    from .snapshot import snapshot_links
    runs = Path(config.runs_dir)
    candidates = []
    if not runs.is_dir():
        return None
    for path in sorted(runs.iterdir(), reverse=True):
        try:
            if _checkpoint(path) is None:
                continue
            meta = store.read_json(path / "report.json")["meta"]
            if (meta["project"], meta["kind"]) == (profile.project, profile.kind):
                kept = meta["resume"]
                if isinstance(kept.get("planning"), str):
                    candidates.append(kept)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            continue
    if not candidates or (profile.image_build and profile.image_description is None):
        return None
    try:
        paths = {**files, **snapshot_links(profile.sources)}
        records = {name: _entry(name, Path(path)) for name, path in paths.items()}
        image = profile.image_description.document() if profile.image_description is not None else None
        key = _planning_key(profile, selection, narrowing, records, image, _history_key(profile))
    except (OSError, ProgonError):
        return None  # a source changed during planning; normal snapshot validation still runs
    for kept in candidates:
        parts = kept.get("parts", 1)
        if kept["planning"] != key or type(parts) is not int or parts <= 0:
            continue
        group = kept.get("group")
        if not kept.get("complete") or (isinstance(group, str) and Path(group).name == group
                                        and group_interrupted(runs, group)):
            return parts
    return None


def restore(run_dir, plan, image, target, secret=None, max_bytes=None, adapter=None):
    """Find a retained partial whose source, command, selection and actual image all match."""
    retry = plan["resume"]
    if retry["fresh"] or not image:
        return []
    key = [retry["source"], image]
    scope = [retry["scope"], image] if retry.get("scope") else None
    candidates, interrupted_groups = [], set()
    for path in run_dir.parent.iterdir():
        if path == run_dir:
            continue
        try:
            unreadable_path = False
            try:
                checkpoint = _checkpoint(path)
            except OSError:
                # The report can still identify a checkpoint whose directory cannot be searched.
                checkpoint, unreadable_path = path, True
            if checkpoint is None:
                continue
            kept = store.read_json(path / "report.json")["meta"]["resume"]
            group = kept.get("group")
            if group is not None and not isinstance(group, str):
                continue
            if group and not kept.get("complete"):
                interrupted_groups.add(group)
            exact = kept["key"] == key
            if type(kept["measured"]) is int and (exact or (scope is not None and kept.get("scope") == scope)):
                candidates.append((exact, kept["measured"], checkpoint, unreadable_path, kept))
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            continue
    closed_groups = {kept.get("group") for _, _, _, _, kept in candidates if kept.get("complete")}
    interrupted_groups.update(group for group in closed_groups - interrupted_groups
                              if isinstance(group, str) and Path(group).name == group
                              and group_interrupted(run_dir.parent, group))
    candidates = sorted((exact, measured, checkpoint, blocked)
                        for exact, measured, checkpoint, blocked, kept in candidates
                        if not kept.get("complete") or kept.get("group") in interrupted_groups)
    candidates.reverse()

    unreadable = False

    def stage(path, staged, blocked):
        nonlocal unreadable
        if blocked:
            unreadable = True
            return []
        try:
            return state.restore(path, retry["files"], staged, secret, max_bytes)
        except ProgonError as exc:
            if exc.stage != "snapshot":
                raise  # a configuration error, including a configured secret found in the checkpoint
            unreadable = True
            return []

    too_large = None
    if scope is not None and any(not exact for exact, _, _, _ in candidates):
        def copies():
            nonlocal too_large
            for _, _, path, blocked in candidates:
                try:
                    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
                        staged = Path(tmp) / "checkpoint"
                        if stage(path, staged, blocked):
                            yield staged
                except state.TooLarge as exc:
                    too_large = exc
        with closing(copies()) as inputs:
            try:
                if names := adapter.combine_resume(inputs, target, plan["selection"], max_bytes):
                    return names
            except state.TooLarge as exc:
                too_large = exc
    for exact, _, path, blocked in candidates:
        if not exact:
            continue
        # If copying stops partway through a candidate, the next starts with an empty directory.
        with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
            staged = Path(tmp) / "checkpoint"
            try:
                names = stage(path, staged, blocked)
            except state.TooLarge as exc:
                too_large = exc
                continue
            if names:
                staged.rename(target)
                return names
    if too_large is not None:
        raise too_large
    if unreadable:
        raise UnreadableCheckpoint()
    return []


def group_interrupted(runs, group):
    """A sibling can stop or fail before producing its own checkpoint."""
    from .summary import verdict
    for path in runs.glob(glob.escape(group) + "-p*"):
        try:
            report = model.read_report(path / "report.json")
            if verdict(report)[0] in (EXIT_INFRASTRUCTURE, EXIT_TIMEOUT):
                return True
        except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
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
