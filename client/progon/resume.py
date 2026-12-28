"""Resume an interrupted mutation run from its verified, tool-native results."""

import hashlib
import json
import os
import shutil
import stat
import tempfile
from pathlib import Path

from . import state, store
from .adapters.base import STATE_OK

DIRECTORY = "progon/resume"
MEASURED = frozenset(("Killed", "Survived", "Timeout", "NoCoverage"))


def _encoded(value):
    return json.dumps(value, sort_keys=True, default=str).encode()


def source_key(src, profile, selection, narrowing):
    """Hash the snapshot being sent, including dirty files, modes and generated selection inputs."""
    settings = {
        "adapter": profile.adapter, "workdir": profile.workdir, "options": profile.options, "prepare": profile.prepare,
        "env": profile.env, "narrowing": narrowing, "image": profile.image,
        "fixtures": [vars(fixture) for fixture in profile.fixture], "network": profile.network,
    }
    digest = hashlib.sha256(_encoded([1, settings, selection]))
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
    return digest.hexdigest()


def restore(run_dir, plan, image, target, secret=None, max_bytes=None):
    """Find a retained partial whose source, command, selection and actual image all match."""
    retry = plan["resume"]
    if retry["fresh"] or not image:
        return []
    key = [retry["source"], image]
    candidates = []
    for path in run_dir.parent.iterdir():
        if path == run_dir or not (path / "results" / DIRECTORY).is_dir():
            continue
        try:
            kept = store.read_json(path / "report.json")["meta"]["resume"]
            if kept["key"] == key:
                candidates.append((kept["measured"], path))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    for _, path in sorted(candidates, reverse=True):
        names = state.restore(path / "results" / DIRECTORY, retry["files"], target, secret, max_bytes)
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
