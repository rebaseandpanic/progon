"""Resume an interrupted mutation run from its verified, tool-native results."""

import hashlib
import json
import os
import shutil
import stat
import tempfile
from contextlib import closing
from pathlib import Path

from . import state, store
from .adapters.base import STATE_OK

DIRECTORY = "progon/resume"
MEASURED = frozenset(("Killed", "Survived", "Timeout", "NoCoverage"))


def _encoded(value):
    return json.dumps(value, sort_keys=True, default=str).encode()


def source_keys(src, profile, selection, narrowing, scope):
    """Hash the snapshot being sent, including dirty files, modes and generated selection inputs."""
    settings = {
        "adapter": profile.adapter, "workdir": profile.workdir, "options": profile.options, "prepare": profile.prepare,
        "env": profile.env, "narrowing": narrowing, "image": profile.image,
        "fixtures": [vars(fixture) for fixture in profile.fixture], "network": profile.network,
    }
    digest = hashlib.sha256(_encoded([2, settings]))
    for root, dirs, files in os.walk(src):
        dirs.sort()
        for name in sorted(files + [name for name in dirs if (Path(root) / name).is_symlink()]):
            path = Path(root) / name
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                content = hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest()
            else:
                with path.open("rb") as handle:
                    content = hashlib.file_digest(handle, "sha256").hexdigest()
            digest.update(_encoded([path.relative_to(src).as_posix(), mode, content]))
    def key(chosen):
        chosen = {name: value for name, value in chosen.items() if name in ("mode", "targets", "lines", "since")}
        match = digest.copy()
        match.update(_encoded(chosen))
        return match.hexdigest()

    return key(selection), key(scope) if scope is not None else None


def restore(run_dir, plan, image, target, secret=None, max_bytes=None, adapter=None):
    """Find a retained partial whose source, command, selection and actual image all match."""
    retry = plan["resume"]
    if retry["fresh"] or not image:
        return []
    key = [retry["source"], image]
    scope = [retry["scope"], image] if retry.get("scope") else None
    candidates = []
    for path in run_dir.parent.iterdir():
        if path == run_dir or not (path / "results" / DIRECTORY).is_dir():
            continue
        try:
            kept = store.read_json(path / "report.json")["meta"]["resume"]
            exact = kept["key"] == key
            if type(kept["measured"]) is int and (exact or (scope is not None and kept.get("scope") == scope)):
                candidates.append((exact, kept["measured"], path))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    candidates.sort(reverse=True)
    if scope is not None and any(not exact for exact, _, _ in candidates):
        def copies():
            for _, _, path in candidates:
                try:
                    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
                        if state.restore(path / "results" / DIRECTORY, retry["files"], tmp, secret, max_bytes):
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
            names = state.restore(path / "results" / DIRECTORY, retry["files"], target, secret, max_bytes)
        except FileNotFoundError:
            continue
        if names:
            return names
    return []


def keep(report, run_dir, plan, adapter, outcome):
    """Save only verified measured outcomes from a fetched, stopped test stage."""
    retry = plan.get("resume")
    image = outcome.get("resume_image")
    if not retry or not image or not outcome.get("results_whole"):
        return
    if not any(stage["name"] == "test" and (stage.get("timeout") or stage.get("cancelled"))
               for stage in report["stages"]):
        return
    mutation = report.get("mutation") or {}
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
        if state.save(tmp, names, results / DIRECTORY):
            report["meta"]["resume"] = {"key": [retry["source"], image], "measured": len(mutants)}
            if retry.get("scope"):
                report["meta"]["resume"]["scope"] = [retry["scope"], image]
