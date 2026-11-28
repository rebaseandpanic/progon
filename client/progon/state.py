"""Incremental state of a tool, kept between runs per (project, kind).

Each run starts in a fresh container, so a tool's own incremental file (the
StrykerJS incremental report, the gomutants cache) would be lost. An adapter
declares the files that hold that state (`Adapter.state_files`); progon keeps
them in `<home>/state/<project>/<kind>/`, puts them into the snapshot of the
next run, and the runner script copies them into `/work/results/progon/state/`
before the test stage, where the adapter points the tool at them. The tool
updates them in place; they are exported with the results and kept again after
a run that produced a report.

The core never reads these files; it only copies them.
"""

import hashlib
import json
import shutil
from pathlib import Path

from .store import atomic_file

SNAPSHOT_DIR = "state"  # under the snapshot's .progon-run/
RESULTS_DIR = "progon/state"  # under /work/results, and under the exported results


def files(adapter, profile):
    """The state files of this run: none when the adapter has none or the profile sets `incremental = false`."""
    names = list(adapter.state_files(profile))
    if not names or not profile.incremental:
        return []
    for name in names:
        if not name or "/" in name or name in (".", ".."):
            raise ValueError("adapter %s: state file %r must be a plain file name" % (adapter.name, name))
    return names


def directory(home, project, kind):
    return Path(home) / "state" / project / kind


def part_directory(base, selection):
    """Where a split part keeps its state: one directory per part selection.

    Parts of a split overwrite each other's files if they share one directory,
    so each part keeps its own, keyed by its selection. The same split of the
    same targets gives the same parts, so a repeated split finds its state.
    """
    key = hashlib.sha256(json.dumps(selection, sort_keys=True).encode()).hexdigest()[:16]
    return Path(base) / "parts" / key


def restore_first(sources, names, target, secret=None):
    """Restore from the first source directory that holds any of the files; returns (names, source)."""
    for source in sources:
        if any((Path(source) / name).is_file() for name in names):
            return restore(source, names, target, secret), source
    return [], None


def restore(source, names, target, secret=None):
    """Copy the kept files that exist from `source` to `target`; returns the names copied.

    They go into the snapshot, so each is copied through `snapshot.copy_checked`: never the `secret` file.
    """
    from .snapshot import copy_checked
    copied = []
    for name in names:
        path = Path(source) / name
        if path.is_file():
            Path(target).mkdir(parents=True, exist_ok=True)
            copy_checked(path, Path(target) / name, secret, "is the kept state file %s" % path,
                         "keep it out of progon's state directory", follow=True)
            copied.append(name)
    return copied


def save(source, names, target):
    """Keep the files a run exported: each replaces the kept one atomically. Returns the names kept."""
    saved = []
    for name in names:
        path = Path(source) / name
        if not path.is_file():
            continue
        Path(target).mkdir(parents=True, exist_ok=True)
        # Runs of one project and kind can end together and keep into the same directory.
        with atomic_file(Path(target) / name) as tmp:
            shutil.copyfile(path, tmp)
        saved.append(name)
    return saved
