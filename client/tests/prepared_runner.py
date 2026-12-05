"""The runner script of a run prepared through the command line, executed by the real sh in a temporary layout: what
its prepare steps see. No test of its own."""

import os
import shutil
import subprocess
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from progon import script

# A prepare step that copies the file $PROGON_NARROWING names to $NARROWING_SEEN/<run id> (TOML literal string).
OBSERVE_STEP = "'cp \"$PROGON_NARROWING\" \"$NARROWING_SEEN/$PROGON_RUN_ID\"'"
HANG_GUARD_SECONDS = 600

# Stands in for `go` (the Go adapters' preparation runs `go mod download`, gomutants' install `go install`), so the
# preparation reaches the profile's own steps without a toolchain.
GO_STUB = "#!/bin/sh\nexit 0\n"


def layout(root):
    return script.Paths(repo=str(root / "repo"), results=str(root / "results"), scratch=str(root / "scratch"))


@contextmanager
def runner_in(root):
    """Runs prepared meanwhile write a runner for the layout under `root` instead of the server's /work."""
    real = script.Paths
    with mock.patch("progon.script.Paths", side_effect=lambda *a, **k: real(*a, **k) if a or k else layout(root)):
        yield


def seen_in_prepare(run_dir, root, env=None):
    """Execute the runner of the prepared `run_dir` (prepared under `runner_in(root)`) with its snapshot as the repo;
    returns the bytes the OBSERVE_STEP prepare step copied."""
    for name in ("repo", "results", "scratch", "seen", "bin"):
        shutil.rmtree(root / name, ignore_errors=True)
    shutil.copytree(Path(run_dir) / "src", root / "repo")
    (root / "seen").mkdir()
    (root / "bin").mkdir()
    (root / "bin" / "go").write_text(GO_STUB)
    (root / "bin" / "go").chmod(0o755)
    environment = dict(env if env is not None else os.environ)
    environment.update(PATH="%s:%s" % (root / "bin", environment.get("PATH", os.defpath)),
                       NARROWING_SEEN=str(root / "seen"))
    subprocess.run(["sh", str(root / "repo" / script.SCRIPT_DIR / script.SCRIPT_NAME)], env=environment,
                   capture_output=True, timeout=HANG_GUARD_SECONDS)
    seen = list((root / "seen").iterdir())
    if len(seen) != 1:
        raise AssertionError("the prepare step ran %d time(s); preparation.log: %s" % (
            len(seen), _text(root / "results" / "progon" / "preparation.log")))
    return seen[0].read_bytes()


def _text(path):
    return path.read_text(errors="replace") if path.is_file() else "(none)"
