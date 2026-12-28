"""The acceptance set (e2e/README.md): run the projects of e2e/ through progon on the VMs, compare with expectations.

    python3 client/scripts/e2e_check.py [name...]        the whole set over the pool, or the named projects
    python3 client/scripts/e2e_check.py --each-vm        the whole set on each configured VM alone
    --parallel N                                         at most N runs at once (PARALLEL by default)
    python3 client/scripts/e2e_check.py --also-root ROOT2 'project kind [args]'
                                                         one row whose key is new, run again from a second root of
                                                         the same VM while the first builds its image
    python3 client/scripts/e2e_check.py --top-root ROOT 'project kind [args]'
                                                         one row waiting for quota on the dedicated root ROOT held
                                                         in drain, seen by `progon top`, then granted
    (e2e/run.sh is the entry point)

The set is the rows `e2e/matrix.toml` lists (`project kind [args]`); each project has `e2e/expect/<name>.toml` with
its rows and what its tests are designed to give, and `e2e/.progon/<name>.toml`. Before anything runs, the set
must be whole: every listed row has its expectation and no expectation is unlisted, every adapter of progon runs in
at least one row, and every image with a tag is resolved to the digest the registry serves now (profiles with the
digest go to e2e/.work/profiles/). Every row is started with `--profile <that file> --background --keep`, the runs
of each step (the rows that follow another, `same_vm_as`, are later steps) are waited for with one `progon wait`,
and each run is compared with its row: its identity (run id, project, kind,
adapter, selection, pinned commit), that its runner started, the verdict and counters of its summary and progon's
exit, the counted tests, failures and skips of report.json, its failed stages, the versions its preparation
printed, and for a mutation run every mutant against the tool's own report of the same run. A mismatch a row's
`known` names exactly (a defect of progon already filed) is printed apart and fails nothing; a known mismatch that
is not seen any more fails, as any other mismatch does. The whole set must also have run on every configured VM.

With `--also-root ROOT2` one row runs from two roots of one VM, the two progon-servers sharing its Docker daemon:
the row as always, and, once that run's live state shows it building a folder of the row's image, the same row
from ROOT2 on the same VM. The two must share one build: the folder `built` by the first and `waited` for by the
second, every folder of the chain with one image id in both reports. The first run shows no build within
BUILDING_DEADLINE_SECONDS, or ends first: the row is a mismatch with the reason and the second root never starts.
The harness does not remove images. The server may evict unprotected images under disk pressure.

With `--top-root ROOT` one row runs on ROOT, a dedicated (staging) root of every VM, at least 2 of them, while the
mode holds ROOT in drain with its own owner: the row waits for quota with `--cpu` TOP_ROOT_CPU, its announcement
must reach the raw `status` of every VM and show as one item of `progon top --json` (the request as it is, seen on
every VM, a good LOAD of each, its wait growing) and of `--plain`; then the drain is lifted, the run gets its grant,
the announcement must be withdrawn on every VM (not expired) and gone from the first `progon top` after, and the run
is compared with its row. ROOT's real path must differ from the TOML root, the effective root and the source store's
root on every VM, and its status must answer with `pool_status` and `wait_announce` and no drain. The drain is recorded in
drain.json before it begins and lifted in every case, its own owner only, never forced; a VM where that is not
confirmed makes the exit 2 with the procedure on stderr. Every command of the mode has its own new PROGON_HOME.

Rows of a project with a scenario tree can make a sequence on one VM: a row with `same_vm_as` starts once the row it
follows has ended (released its grant), alone on that row's VM, and may itself be followed, step after step. Before
a step starts, its `edit` (files of the tree written whole) is committed in the tree, so the step's key is the one
those edits make. A step expects each image folder's result (`images`) and may expect the image ids of the run it
follows (`same_image_ids`). A `pair` row runs twice at once from one root: the builder, alone on a VM whose status
shows room for both runs (at most QUOTA_WAIT seconds asked, then as any row), and once its live state shows it
building, the waiter alone on its VM; a waiter that did not wait for that build (it came to it late) has the pair
run once more on a new key (`rearranged`), and one that again did not is `pair not arranged`; `build_log` checks
`progon show <run> --build-log` of every run of a row, `build_log_lines` its whole lines, `build_log_sequence` whole
lines it must have in that order, with any other lines between them, `summary_absent_lines` whole lines no summary of
the row may have,
`summary_tail_max` how many lines of a failed build's output its summary may show at most.
`stage_reason_patterns` are regular expressions one failed stage's reason must each match, so a code, a name and a
hint are checked apart from the prose between them.
`image_reference` and `no_image_build` check the image a run used and that it built none (meta of report.json).
`attempt_token` reads the token of a failed build's attempt from each run's build log and summary: one in both runs of
a pair (the waiter joined the builder's attempt), and, with `new_attempt`, another than the run the row follows (the
key was built again).

What it prints is short: a line as the set starts, every PROGRESS_SECONDS the rows done and the mismatches so far (a
row is compared as soon as its run has finished; a pair row once its step has ended, and --also-root's row once both
its runs have), then only the rows that do not match (expected and got, each mismatch, the run id and VM) and the
count `N of M row(s) match`, with the VMs no row ran on. The whole table, each run started with its row, the
results as JUnit XML and the summaries of `progon wait` go to e2e/.work/ (table.txt, runs.txt, junit.xml, wait.log;
`-vm<N>` in each name with --each-vm, `-also-root` with --also-root; --top-root keeps them, its drain.json, home,
the raw `status` answers and the `progon top` frames in e2e/.work/<time>-top-root/).

Exit 0: every row matches, known mismatches aside; 1: a mismatch; 2: the set cannot run (not whole, not understood,
an image not resolved, a row progon refused to start, no VM configured), or --top-root's drain is not known to be
lifted on some VM.
"""

import fnmatch
import hashlib
import json
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import tomllib
import uuid
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree

CLIENT = Path(__file__).resolve().parent.parent
REPO = CLIENT.parent
E2E = REPO / "e2e"
sys.path.insert(0, str(CLIENT))

from progon import acceptance, cli, model, store  # noqa: E402  (the checkout's client, the one the runs use)
from progon.adapters import stryker_net  # noqa: E402
from progon.summary import MAX_FAILURE_LINES, SPECIAL_RAW_STATUSES  # noqa: E402
NOT_RUN_LINE = "mutation: not run, tests failed in the tool's initial test run"

PROGON = CLIENT / "bin" / "progon"
QUOTA_WAIT = 3600
GROUP_ROWS = ("python-unittest unit", "python-files calc", "shell exit scripts/pass.sh")
# Runs going at once, and the pause between two starts: every run that waits for a grant asks each VM's status every
# few seconds over ssh, and a set that starts all its rows together exceeds sshd's MaxStartups (connections reset).
PARALLEL = 12
START_GAP_SECONDS = 1
ENDED_POLL_SECONDS = 5
# How often the set prints its progress while it goes (rows done, mismatches so far): a few lines over a whole set.
PROGRESS_SECONDS = 600
# --also-root: how long the first run may take to show its image being built (a grant awaited, its folders sent,
# its stage begun), and how often its live state is read meanwhile (a local file). The line is the status of the
# image stage, `building image <folder> (step <i>/<n>, <elapsed>)` while the run itself builds that folder (the line
# `progon status` shows, client/docs/profiles.md, kept as `activity` of the run's live-state.json in phase `image`);
# a folder's name is `[a-z0-9]+([._-][a-z0-9]+)*`.
BUILDING_DEADLINE_SECONDS = 1800
BUILDING_POLL_SECONDS = 1
BUILDING_RE = re.compile(r"^building image (\S+) \(")
# A pair (`pair`): its builder starts once a VM's status shows room for the grants of both its runs, asked every
# ROOM_POLL_SECONDS until QUOTA_WAIT seconds have passed (then it starts as any row does). Its waiter waited for the
# builder's build when its report has a folder `waited`, or its build log the line progon-server's image stage writes
# in a folder's log when it begins to wait for another run's build of the key; a waiter that did not (it reached the
# image after that build ended) leaves the pair not arranged, and a pair that otherwise matches its row runs once
# more on a new key (REARRANGED). When its report and build log cannot tell (no image stage, a log that did not
# arrive whole), that is a mismatch: UNTOLD.
ROOM_POLL_SECONDS = 15
WAITED_LINE = "waiting for the build of this image by another run"
NONCE_FILE = "e2e-nonce.txt"  # in the folder `nonce` of a scenario tree: its value makes the key of the image new
LOG_NOT_ARRIVED = "the full build log did not arrive"  # progon show --build-log (summary.build_log_lines)
REARRANGED = "rearranged"
NOT_ARRANGED = ("pair not arranged: the waiter did not wait for the builder's build (it reached the image after that "
                "build ended: its grant or its image stage came late)")
UNTOLD = ("pair: whether the waiter waited for the builder's build cannot be told: its report has no image stage, or "
          "its build log cannot be read or did not arrive whole")
VERSION_MARK = "e2e-version:"
# A whole version as tools print it: `1.2`, `v26.13.1`, `go1.27.4`, `0.5.12-2`, `1.0.0-beta.1+abc`.
# A pre-release (a milestone, a release candidate, an early access build, a snapshot): not what a row with `stable`
# (a tool raised to its latest stable release) may print.
PRE_RELEASE_RE = re.compile(r"[-.](?:M\d+|RC\d*|alpha|beta|ea|SNAPSHOT)(?:[-.+]|\d|$)", re.IGNORECASE)
VERSION_RE = re.compile(r"^(?:v|go)?\d+(?:\.\d+)+(?:[-+~][0-9A-Za-z.+~-]*)?$")
STARTED = re.compile(r"^started (\S+) in the background$")
SUMMARY_HEAD = re.compile(r"^progon \S+ \S+: (.+)$")
TOTAL_RE = re.compile(r"^total: (\d+) passed, (\d+) failed(?:, (\d+) skipped)?")
RUNNER_STAGES = {"since", "fixture", "preparation", "since-repo", "test", "finalize", "baseline"}
STATUSES = ("Killed", "Survived", "NoCoverage", "CompileError", "RuntimeError", "Timeout", "Ignored", "Pending")

TOP_KEYS = {"project", "source", "workspace", "row"}
SOURCE_KEYS = {"url", "commit"}
WORKSPACE_KEYS = {"copy", "file", "line", "text", "nonce", "modes", "unique", "unique_files"}
ROW_KEYS = {"kind", "args", "verdict", "exit", "passed", "failed", "skipped", "min_passed", "failure", "skip",
            "failed_stages", "stage_reason", "versions", "statuses", "killed_lines", "timeout_lines",
            "survived_lines", "survived_allowed", "absent_lines", "absent_files", "known", "note", "selection",
            "scope", "scope_names", "killed_names", "stages", "functions", "suite_min_passed", "test", "baseline", "console",
            "stable", "cause", "completeness", "measured", "plan_size", "pending_reasons", "reclassified", "unbound",
            "plan_native", "summary_lines", "fingerprinted", "same_vm_as", "edit", "images", "same_image_ids", "pair",
            "build_log", "attempt_token", "new_attempt", "summary_absent_lines", "build_log_lines", "image_reference",
            "no_image_build", "summary_tail_max", "build_log_sequence", "stage_reason_patterns", "env", "root", "step",
            "upload"}
# The keys that expect an image stage, which `no_image_build` says the run has none of.
IMAGE_STAGE_KEYS = ("images", "same_image_ids", "pair", "build_log", "build_log_lines", "build_log_sequence",
                    "attempt_token", "summary_tail_max")
# The token of a build attempt (`attempt_token`): the word right after the row's text on a line, letters and digits
# first, then also `.`, `_`, `:` and `-` (a uuid, a number); the step's command, where the text is followed by the
# shell that makes the token (`$(...)`, a quote), gives none.
TOKEN_RE = r"\s*([0-9A-Za-z][0-9A-Za-z._:-]*)(?=\s|$)"
# A step's edit of its scenario tree, of a path `file` of the tree: written whole with `text`, `remove = true`,
# renamed `to` another path, made `executable` (true) or not (false), or made a symbolic link to `target`.
EDIT_KEYS = {"file", "text", "remove", "to", "executable", "target"}
EDIT_KINDS = ("text", "remove", "to", "executable", "target")
# `root = "source"`: the row runs on the VM root this variable names, one whose server.toml enables the source store.
SOURCE_ROOT_VARIABLE = "PROGON_SOURCE_ROOT"
ROOTS = ("source",)
# `upload`: the way the run's sources went up, as its state.json records it (client/docs/configuration.md, "The
# source store"); `sent_files` and `sent_bytes` a count or { min, max }.
UPLOAD_KEYS = {"via", "reason", "code", "manifest_files", "sent_files", "sent_bytes"}
UPLOAD_WAYS = ("source_store", "archive", "unknown")
UNIQUE_BYTES = 1 << 20  # the size of a workspace's `unique` file
UNIQUE_FILE_BYTES = 256  # the size of each of a workspace's `unique_files`
UNIQUE_FILES_LIMIT = 10000  # the most `unique_files` a workspace may ask for
# In an edit's `text`, the nonce of this run of the set (32 hex digits): contents new each time, of a known length.
NONCE_MARK = "{nonce}"
SET_NONCE = uuid.uuid4().hex
# A folder's result in meta.image_build.images (client/docs/model.md), or `absent`: no result of that folder.
IMAGE_RESULTS = ("built", "present", "waited", "absent")
# An access mode a workspace gives a file of its tree, in octal: `0600`, `644`, `4755`.
MODE_RE = re.compile(r"[0-7]{3,4}")
# A row on a run that dies (client/docs/model.md, "Cause of death", "Partial results"): the values it expects.
COMPLETENESS = ("complete", "partial", "counter", "none")
PENDING_REASONS = ("not reached", "result lost", "memory", "signal")
# Kills during the mutations no evidence binds to an attempt (client/docs/model.md): the run's own flags.
UNBOUND = ("oom", "signal")
# A mutant the report has Pending for memory or a signal, with the adapter's evidence, is one the tool itself reported
# with one of these statuses (SC-004): the reclassified, compared by this rule.
RECLASSIFIED_FROM = ("Killed", "Timeout", "RuntimeError")
BASELINE_KEYS = {"holds", "fail_to_pass", "failed_without"}
STAGE_STATES = ("ok", "fail", "absent")
FAILURE_KEYS = {"name", "suite", "file", "line", "message", "detail"}
SKIP_KEYS = {"name", "suite", "reason"}
TEST_KEYS = {"name", "suite", "status", "attempts", "flaky"}
BOUND_KEYS = {"min", "max"}
KNOWN_KEYS = {"reason", "mismatches", "evidence"}
# Which mutants carry a whole fingerprint (client/docs/model.md, "Accepting survivors"): bounds of the survivors with
# one (at least one when not given) and the places where a Killed mutant must have one.
FINGERPRINTED_KEYS = {"survived", "killed_lines"}


class SetError(Exception):
    """The set cannot run as written (exit 2)."""


# -- expectations ---------------------------------------------------------------------------------------------------

def _check_keys(table, allowed, where):
    if not isinstance(table, dict):
        raise SetError("%s: expected a table" % where)
    unknown = sorted(set(table) - allowed)
    if unknown:
        raise SetError("%s: unknown key(s) %s (known: %s)" % (where, ", ".join(unknown), ", ".join(sorted(allowed))))


def _strings(table, key, here):
    value = table.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise SetError("%s: `%s` is a list of strings" % (here, key))


def _count(value):
    """Whether `value` is a count: a whole number of zero or more, not a boolean."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _check_fingerprinted(wanted, here):
    """`fingerprinted`: `survived` a count or a table {min, max} of counts with min <= max, not empty; `killed_lines`
    places `file:line` with a file and a line of 1 or more."""
    if "survived" in wanted:
        bound = wanted["survived"]
        if isinstance(bound, dict):
            _check_keys(bound, BOUND_KEYS, here + ".survived")
            if not bound or not all(_count(v) for v in bound.values()):
                raise SetError("%s.survived: {min, max} of whole numbers of zero or more, not empty" % here)
            if "min" in bound and "max" in bound and bound["min"] > bound["max"]:
                raise SetError("%s.survived: min %d is more than max %d" % (here, bound["min"], bound["max"]))
        elif not _count(bound):
            raise SetError("%s.survived: a whole number of zero or more, or {min, max}" % here)
    _strings(wanted, "killed_lines", here)
    for place in wanted.get("killed_lines", []):
        path, _, line = place.rpartition(":")
        if not path or not (line.isascii() and line.isdigit()) or int(line) < 1:
            raise SetError("%s.killed_lines: %r is not `file:line` (a file, a line of 1 or more)" % (here, place))


def _check_unique_files(value, where):
    """`unique_files` is { dir, count }: `dir` a path in the tree, `count` 1..UNIQUE_FILES_LIMIT."""
    if not isinstance(value, dict) or set(value) != {"dir", "count"} or not _tree_path(value["dir"]) \
            or type(value["count"]) is not int or not 1 <= value["count"] <= UNIQUE_FILES_LIMIT:
        raise SetError("%s: workspace.unique_files is { dir = <a folder of the tree>, count = 1..%d }"
                       % (where, UNIQUE_FILES_LIMIT))


def _tree_path(value):
    """Whether `value` is a path inside a scenario tree: relative, not empty, without `..`."""
    if not isinstance(value, str) or not value or value.startswith("/"):
        return False
    parts = value.split("/")
    return ".." not in parts and posixpath.normpath(value) != "."


def _check_modes(modes, here):
    """`modes`: { "<path in the tree>" = "<octal mode>" }, not empty."""
    if not isinstance(modes, dict) or not modes:
        raise SetError('%s: workspace.modes is a table { "<path in the tree>" = "0600" }' % here)
    for path, mode in modes.items():
        if not _tree_path(path):
            raise SetError("%s: workspace.modes: %r is not a path inside the tree" % (here, path))
        if not isinstance(mode, str) or not MODE_RE.fullmatch(mode):
            raise SetError("%s: workspace.modes.%s: %r is not an octal mode such as \"0600\"" % (here, path, mode))


def _check_steps(row, workspace, here):
    """The keys of a row in a sequence: `edit` and `same_image_ids` on a row that follows another (`same_vm_as`),
    `edit` in a project with a scenario tree; `images` a table of folder results; `pair` true, in a project with a
    workspace `nonce`; `build_log`,
    `build_log_lines` and `build_log_sequence` texts;
    `attempt_token` a text and `summary_tail_max` a count of 1 or more, each on a row whose image stage fails;
    `new_attempt` true, with `attempt_token` and `same_vm_as`; `image_reference` a text; `no_image_build` true,
    without a key that expects an image stage, `stages.image` other than `absent` or `failed_stages` naming `image`."""
    if "edit" in row:
        edits = row["edit"]
        if not isinstance(edits, list) or not edits:
            raise SetError("%s: `edit` is a list of [[row.edit]] { file, and one of %s }"
                           % (here, ", ".join(EDIT_KINDS)))
        for edit in edits:
            _check_keys(edit, EDIT_KEYS, here + ": edit")
            kinds = [kind for kind in EDIT_KINDS if kind in edit]
            if not _tree_path(edit.get("file")) or len(kinds) != 1:
                raise SetError("%s: an edit needs `file` (a path inside the tree) and one of `text` (its whole "
                               "content), `remove = true`, `to` (a new path), `executable` (true or false) or "
                               "`target` (the text of a link)" % here)
            kind = kinds[0]
            value = edit[kind]
            if (kind == "text" and not isinstance(value, str)) or (kind == "remove" and value is not True) \
                    or (kind == "to" and not _tree_path(value)) or (kind == "executable" and not isinstance(value, bool)) \
                    or (kind == "target" and not (isinstance(value, str) and value)):
                raise SetError("%s: the edit of %s: `%s` is %s" % (here, edit["file"], kind, {
                    "text": "the file's whole content", "remove": "true", "to": "a path inside the tree",
                    "executable": "true or false", "target": "the link's text"}[kind]))
        if "same_vm_as" not in row:
            raise SetError("%s: `edit` is a step after another row: it needs `same_vm_as`" % here)
        if workspace is None:
            raise SetError("%s: `edit` changes the project's scenario tree: the project needs a [workspace]" % here)
    images = row.get("images", {})
    if not isinstance(images, dict) or any(result not in IMAGE_RESULTS for result in images.values()):
        raise SetError("%s: `images` is { <folder> = %s }" % (here, " | ".join('"%s"' % r for r in IMAGE_RESULTS)))
    for key in ("same_image_ids", "pair", "new_attempt"):
        if key in row and row[key] is not True:
            raise SetError("%s: `%s` is true or absent" % (here, key))
    if "same_image_ids" in row and "same_vm_as" not in row:
        raise SetError("%s: `same_image_ids` compares with the run the row follows: it needs `same_vm_as`" % here)
    for key in ("build_log", "build_log_lines", "build_log_sequence"):
        texts = row.get(key, [])
        if not isinstance(texts, list) or not all(isinstance(text, str) and text.strip() for text in texts):
            raise SetError("%s: `%s` is a list of texts" % (here, key))
    if "attempt_token" in row:
        prefix = row["attempt_token"]
        if not isinstance(prefix, str) or not prefix.strip():
            raise SetError("%s: `attempt_token` is the text before a build attempt's token on its line" % here)
        if "image" not in row.get("failed_stages", []):
            raise SetError("%s: `attempt_token` is read from a failed build's summary tail and build log: the row's "
                           "`failed_stages` must name `image`" % here)
    if "summary_tail_max" in row:
        if not _count(row["summary_tail_max"]) or row["summary_tail_max"] < 1:
            raise SetError("%s: `summary_tail_max` is the most lines of a failed build's output its summary shows, "
                           "a whole number of 1 or more" % here)
        if "image" not in row.get("failed_stages", []):
            raise SetError("%s: `summary_tail_max` counts the lines of a failed build in the summary: the row's "
                           "`failed_stages` must name `image`" % here)
    if "new_attempt" in row and not ("same_vm_as" in row and "attempt_token" in row):
        raise SetError("%s: `new_attempt` compares the row's attempt token with the run it follows: it needs "
                       "`same_vm_as` and `attempt_token`" % here)
    if "image_reference" in row and not (isinstance(row["image_reference"], str) and row["image_reference"].strip()):
        raise SetError("%s: `image_reference` is the reference of the image the run used, as its profile writes it"
                       % here)
    if "no_image_build" in row:
        if row["no_image_build"] is not True:
            raise SetError("%s: `no_image_build` is true or absent" % here)
        expecting = [key for key in IMAGE_STAGE_KEYS if key in row]
        if expecting:
            raise SetError("%s: `no_image_build` says the run has no image stage, which %s expect%s" % (
                here, ", ".join("`%s`" % key for key in expecting), "s" if len(expecting) == 1 else ""))
        stages = row.get("stages")
        image = stages.get("image", "absent") if isinstance(stages, dict) else "absent"
        if image != "absent":
            raise SetError('%s: `no_image_build` says the run has no image stage, which `stages.image = "%s"` '
                           'expects (only "absent" goes with it)' % (here, image))
        if "image" in row.get("failed_stages", []):
            raise SetError("%s: `no_image_build` says the run has no image stage, which `failed_stages` naming "
                           "`image` expects" % here)
    if row.get("pair") and "nonce" not in (workspace or {}):
        raise SetError("%s: `pair` builds a key no VM has, and a new one when the pair runs again: the project needs "
                       "a [workspace] with `nonce`" % here)


def _check_source_store(row, here):
    """`env` a table of texts; `root` one of ROOTS; `step` a word; `upload` { via, reason, code, manifest_files,
    sent_files, sent_bytes } with `via` one of UPLOAD_WAYS."""
    environment = row.get("env", {})
    if not isinstance(environment, dict) or not all(isinstance(name, str) and re.fullmatch(r"[A-Z_][A-Z0-9_]*", name)
                                                    and isinstance(value, str) for name, value in environment.items()):
        raise SetError("%s: `env` is { NAME = \"value\" }, the environment of this row alone" % here)
    if "root" in row and row["root"] not in ROOTS:
        raise SetError('%s: `root` is "source" (the root %s names) or absent' % (here, SOURCE_ROOT_VARIABLE))
    if "step" in row and not (isinstance(row["step"], str) and re.fullmatch(r"[a-z][a-z0-9-]*", row["step"])):
        raise SetError("%s: `step` is a word (lower case letters, digits, -) that tells rows of one kind apart"
                       % here)
    if "upload" not in row:
        return
    upload = row["upload"]
    if not isinstance(upload, dict):
        raise SetError("%s: `upload` is { via, reason, code, manifest_files, sent_files, sent_bytes }" % here)
    _check_keys(upload, UPLOAD_KEYS, here + ": upload")
    if upload.get("via") not in UPLOAD_WAYS:
        raise SetError("%s: upload.via is one of %s" % (here, ", ".join(UPLOAD_WAYS)))
    for key in ("reason", "code"):
        if key in upload and not (isinstance(upload[key], str) and upload[key]):
            raise SetError("%s: upload.%s is a text" % (here, key))
    if "manifest_files" in upload and not _count(upload["manifest_files"]):
        raise SetError("%s: upload.manifest_files is a count" % here)
    for key in ("sent_files", "sent_bytes"):
        bound = upload.get(key)
        if bound is None:
            continue
        if isinstance(bound, dict):
            _check_keys(bound, BOUND_KEYS, "%s: upload.%s" % (here, key))
            if not bound or not all(_count(v) for v in bound.values()):
                raise SetError("%s: upload.%s is a count or { min, max } of counts" % (here, key))
            if bound.get("min", 0) > bound.get("max", bound.get("min", 0)):
                raise SetError("%s: upload.%s has min over max" % (here, key))
        elif not _count(bound):
            raise SetError("%s: upload.%s is a count or { min, max } of counts" % (here, key))


def row_key(project, row):
    """The row's place in the matrix: `project kind args...`, and `#<step>` for a row with a `step`."""
    return " ".join([project, row["kind"], *row.get("args", [])] + (["#" + row["step"]] if "step" in row else []))


def parse_expectations(document, where):
    """The rows of one expectation document: [(project, row, source, workspace)]; SetError when not understood."""
    _check_keys(document, TOP_KEYS, where)
    project = document.get("project")
    if not isinstance(project, str) or not project:
        raise SetError("%s: `project` (the profile's name) is required" % where)
    source = document.get("source")
    if source is not None:
        _check_keys(source, SOURCE_KEYS, where + ": source")
        if not re.fullmatch(r"[0-9a-f]{40}", str(source.get("commit"))):
            raise SetError("%s: source.commit must be a whole commit id (40 hex digits)" % where)
    workspace = document.get("workspace")
    if workspace is not None:
        _check_keys(workspace, WORKSPACE_KEYS, where + ": workspace")
        if "nonce" in workspace and not (isinstance(workspace["nonce"], str) and workspace["nonce"]):
            raise SetError("%s: workspace.nonce is the image folder that gets a new file each set" % where)
        if not {"nonce", "unique", "unique_files"} & set(workspace) and not {"file", "line", "text"} <= set(workspace):
            raise SetError("%s: a workspace needs `file`, `line` and `text`, `nonce`, `unique` or `unique_files`"
                           % where)
        if {"file", "line", "text"} & set(workspace) and not {"file", "line", "text"} <= set(workspace):
            raise SetError("%s: a workspace's edit needs `file`, `line` and `text` together" % where)
        if "unique" in workspace and not _tree_path(workspace["unique"]):
            raise SetError("%s: workspace.unique is the path in the tree of a file new each time the set runs"
                           % where)
        if "unique_files" in workspace:
            _check_unique_files(workspace["unique_files"], where)
        if "modes" in workspace:
            _check_modes(workspace["modes"], where)
    if source is not None and workspace is not None:
        raise SetError("%s: a project has a source or a workspace, not both" % where)
    rows = document.get("row")
    if not isinstance(rows, list) or not rows:
        raise SetError("%s: at least one [[row]] is required" % where)
    result = []
    for number, row in enumerate(rows, 1):
        here = "%s: row %d" % (where, number)
        _check_keys(row, ROW_KEYS, here)
        for key in ("kind", "verdict"):
            if not isinstance(row.get(key), str):
                raise SetError("%s: `%s` is required" % (here, key))
        if not isinstance(row.get("exit"), int):
            raise SetError("%s: `exit` is required" % here)
        for key in ("args", "versions", "killed_lines", "timeout_lines", "survived_lines", "survived_allowed",
                    "absent_lines", "absent_files", "failed_stages", "scope", "scope_names", "killed_names", "console",
                    "reclassified"):
            _strings(row, key, here)
        if "baseline" in row:
            _check_keys(row["baseline"], BASELINE_KEYS, here + ": baseline")
        if "stable" in row and not isinstance(row["stable"], bool):
            raise SetError("%s: `stable` must be true or false" % here)
        if "selection" in row and not isinstance(row["selection"], str):
            raise SetError("%s: `selection` must be a string" % here)
        if "same_vm_as" in row and not isinstance(row["same_vm_as"], str):
            raise SetError("%s: `same_vm_as` is the `project kind [args]` of the row it follows" % here)
        _check_steps(row, workspace, here)
        _check_source_store(row, here)
        for function, where in row.get("functions", {}).items():
            if not isinstance(where, str) or not re.fullmatch(r".+:\d+-\d+", where):
                raise SetError("%s: functions.%s must be `file:first-last`" % (here, function))
        for name, state in row.get("stages", {}).items():
            if state not in STAGE_STATES:
                raise SetError("%s: stage %s: expected one of %s, got %r" % (here, name, ", ".join(STAGE_STATES), state))
        if not row.get("versions") and not row.get("failed_stages"):
            raise SetError("%s: `versions` (the tools whose version the run must print) is required" % here)
        for failure in row.get("failure", []):
            _check_keys(failure, FAILURE_KEYS, here + ": failure")
            if "name" not in failure:
                raise SetError("%s: a failure needs `name`" % here)
        for skip in row.get("skip", []):
            _check_keys(skip, SKIP_KEYS, here + ": skip")
            if "name" not in skip:
                raise SetError("%s: a skip needs `name`" % here)
        for wanted in row.get("test", []):
            _check_keys(wanted, TEST_KEYS, here + ": test")
            if "name" not in wanted or wanted.get("status") not in (model.PASSED, model.FAILED, model.SKIPPED):
                raise SetError("%s: a test needs `name` and `status` (passed, failed or skipped)" % here)
        for suite, bound in row.get("suite_min_passed", {}).items():
            if not isinstance(bound, int):
                raise SetError("%s: suite_min_passed.%s must be a number" % (here, suite))
        for status, bound in row.get("statuses", {}).items():
            if status not in STATUSES:
                raise SetError("%s: unknown mutant status %r (known: %s)" % (here, status, ", ".join(STATUSES)))
            _check_keys(bound, BOUND_KEYS, "%s: statuses.%s" % (here, status))
        if "cause" in row and not isinstance(row["cause"], str):
            raise SetError("%s: `cause` must be a string (a cause of death)" % here)
        if "completeness" in row and row["completeness"] not in COMPLETENESS:
            raise SetError("%s: `completeness` must be one of %s" % (here, ", ".join(COMPLETENESS)))
        for key in ("measured", "plan_size"):
            if key in row and not isinstance(row[key], int):
                if not isinstance(row[key], dict):
                    raise SetError("%s: `%s` is a number or {min, max}" % (here, key))
                _check_keys(row[key], BOUND_KEYS, "%s: %s" % (here, key))
        if "fingerprinted" in row:
            wanted = row["fingerprinted"]
            if not isinstance(wanted, dict):
                raise SetError("%s: `fingerprinted` is a table {survived, killed_lines}" % here)
            _check_keys(wanted, FINGERPRINTED_KEYS, here + ": fingerprinted")
            _check_fingerprinted(wanted, here + ": fingerprinted")
        lines = row.get("summary_lines", [])
        if not isinstance(lines, list) or not all(isinstance(line, str) and line for line in lines):
            raise SetError("%s: `summary_lines` is a list of texts" % here)
        lines = row.get("summary_absent_lines", [])
        if not isinstance(lines, list) or not all(isinstance(line, str) and line.strip() for line in lines):
            raise SetError("%s: `summary_absent_lines` is a list of texts, each a whole line" % here)
        patterns = row.get("stage_reason_patterns", [])
        if not isinstance(patterns, list) or not all(isinstance(p, str) and p for p in patterns):
            raise SetError("%s: `stage_reason_patterns` is a list of regular expressions" % here)
        for pattern in patterns:
            try:
                re.compile(pattern)
            except re.error as exc:
                raise SetError("%s: `stage_reason_patterns`: %r is not a regular expression (%s)"
                               % (here, pattern, exc)) from None
        if patterns and not row.get("failed_stages"):
            raise SetError("%s: `stage_reason_patterns` reads a failed stage: the row's `failed_stages` names none"
                           % here)
        if "plan_native" in row and row["plan_native"] is not True:
            raise SetError("%s: `plan_native` is true or absent" % here)
        unbound = row.get("unbound", [])
        if not isinstance(unbound, list) or any(kind not in UNBOUND for kind in unbound):
            raise SetError("%s: `unbound` is a list of %s" % (here, ", ".join(UNBOUND)))
        for reason, bound in row.get("pending_reasons", {}).items():
            if reason not in PENDING_REASONS:
                raise SetError("%s: unknown pending reason %r (known: %s)" % (here, reason, ", ".join(PENDING_REASONS)))
            if not isinstance(bound, int):
                if not isinstance(bound, dict):
                    raise SetError("%s: pending_reasons.%s is a number or {min, max}" % (here, reason))
                _check_keys(bound, BOUND_KEYS, "%s: pending_reasons.%s" % (here, reason))
        if "known" in row:
            known = row["known"]
            _check_keys(known, KNOWN_KEYS, here + ": known")
            if not isinstance(known.get("reason"), str) or not known["reason"]:
                raise SetError("%s: known needs `reason`" % here)
            _strings(known, "mismatches", here + ": known")
            if not known.get("mismatches"):
                raise SetError("%s: known needs `mismatches`, each mismatch it explains, word for word" % here)
        result.append((project, row, source, workspace))
    return result


def step_of(row, rows_by_key):
    """The step of a row in its sequence: 0 for a row that follows none, else one more than the row it follows
    (`same_vm_as`); None when the sequence names no row or comes back to a row it passed."""
    step, seen = 0, set()
    while row.get("same_vm_as") is not None:
        after = row["same_vm_as"]
        if after in seen or after not in rows_by_key:
            return None
        seen.add(after)
        row, step = rows_by_key[after], step + 1
    return step


def _sequence_problems(all_rows, keys):
    """Why the rows' sequences cannot run: a `same_vm_as` that names no other row of the project, or a loop of them;
    a row with `new_attempt` whose row followed reads no token with the same `attempt_token`; a row of a project with
    a pair that does not follow the pair (a pair that runs again commits a new key in the tree it runs on); a row with
    `edit` whose project has another row at its step (that row would run on the tree the edit changes)."""
    by_key = {row_key(r[0], r[1]): r[1] for r in all_rows}
    problems, steps = [], {}
    for project, row, *_ in all_rows:
        after = row.get("same_vm_as")
        step = step_of(row, by_key)
        if after is not None and (after not in keys or after == row_key(project, row)
                                  or not after.startswith(project + " ") or step is None):
            problems.append("%s: same_vm_as %r names no other row of the project that runs first"
                            % (row_key(project, row), after))
            continue
        if row.get("new_attempt") and by_key[after].get("attempt_token") != row["attempt_token"]:
            problems.append("%s: new_attempt compares its attempt token with that of %s, which needs the same "
                            "`attempt_token` (%r)" % (row_key(project, row), after, row["attempt_token"]))
        steps.setdefault((project, step), []).append(row)
    for project, pair in ((p, r) for p, r, *_ in all_rows if r.get("pair")):
        pair_key = row_key(project, pair)
        for other_project, row, *_ in all_rows:
            if other_project == project and row is not pair and not _follows(row, pair_key, by_key):
                problems.append("%s: runs on the scenario tree of the project, which pair %s gives a new key when it "
                                "runs again: a project with a pair has only the pair and the rows that follow it"
                                % (row_key(project, row), pair_key))
    for (project, step), rows in sorted(steps.items(), key=lambda item: item[0]):
        edited = next((r for r in rows if "edit" in r), None)
        if edited is not None and len(rows) > 1:
            problems.append("%s: its edit is at step %d of the project, which %s run at too, on the tree it changes"
                            % (row_key(project, edited), step,
                               ", ".join(row_key(project, r) for r in rows if r is not edited)))
    return problems


def _follows(row, key, rows_by_key):
    """Whether the row follows the row `key` names, directly or through the rows it follows (`same_vm_as`)."""
    seen = set()
    while row.get("same_vm_as") is not None and row["same_vm_as"] not in seen:
        if row["same_vm_as"] == key:
            return True
        seen.add(row["same_vm_as"])
        row = rows_by_key.get(row["same_vm_as"]) or {}
    return False


def _effective_adapter(profile, kind):
    return ((profile.get("kind") or {}).get(kind) or {}).get("adapter") or (profile.get("defaults") or {}).get("adapter")


def load(names, directory=None, profiles=None, matrix=None, adapters=None):
    """[(project, row, source, workspace, profile path)] of the whole set, or of the named projects. SetError when the
    set is not whole: an expectation without a profile or the reverse, a row of the matrix without an expectation
    or the reverse (or twice), an adapter of progon that no row of the matrix runs."""
    directory = Path(directory or E2E / "expect")
    profiles = Path(profiles or E2E / ".progon")
    matrix = Path(matrix or E2E / "matrix.toml")
    files = {f.stem: f for f in sorted(directory.glob("*.toml"))}
    profile_files = {f.stem: f for f in sorted(profiles.glob("*.toml"))}
    unpaired = sorted(set(files) ^ set(profile_files))
    if unpaired:
        raise SetError("each project needs both an expectation file and a profile; one is missing for: %s"
                       % ", ".join(unpaired))
    all_rows = []
    for path in files.values():
        with path.open("rb") as handle:
            try:
                document = tomllib.load(handle)
            except tomllib.TOMLDecodeError as exc:
                raise SetError("%s: %s" % (path.name, exc)) from None
        found = parse_expectations(document, path.name)
        if found[0][0] != path.stem:
            raise SetError("%s: `project` must be %r, the name of its file" % (path.name, path.stem))
        all_rows += [(project, row, source, workspace, profile_files[path.stem])
                     for project, row, source, workspace in found]
    with matrix.open("rb") as handle:
        listed = tomllib.load(handle).get("rows")
    if not isinstance(listed, list) or not all(isinstance(r, str) for r in listed):
        raise SetError("%s: `rows` is the list of `project kind [args]` of the set" % matrix.name)
    keys = Counter(row_key(r[0], r[1]) for r in all_rows)
    problems = ["listed twice in %s: %s" % (matrix.name, k) for k, n in Counter(listed).items() if n > 1]
    problems += ["an expectation row twice: %s" % k for k, n in keys.items() if n > 1]
    problems += ["in %s, no expectation row: %s" % (matrix.name, k) for k in listed if k not in keys]
    problems += ["an expectation row not in %s: %s" % (matrix.name, k) for k in keys if k not in listed]
    problems += _sequence_problems(all_rows, keys)
    if problems:
        raise SetError("the set is not whole:\n  " + "\n  ".join(problems))
    if adapters is None:
        from progon.adapters import adapter_names
        adapters = set(adapter_names())
    used = set()
    for project, row, _, _, profile in all_rows:
        with profile.open("rb") as handle:
            used.add(_effective_adapter(tomllib.load(handle), row["kind"]))
    missing = sorted(set(adapters) - used)
    if missing:
        raise SetError("adapter(s) that no row of the set runs: %s" % ", ".join(missing))
    if names:
        unknown = [n for n in names if n not in files]
        if unknown:
            raise SetError("no project named: %s (known: %s)" % (", ".join(unknown), ", ".join(sorted(files))))
        return [r for r in all_rows if r[0] in names]
    return all_rows


# -- comparison -----------------------------------------------------------------------------------------------------

def counted(report):
    """The tests that count in totals (client/docs/model.md, "Counting")."""
    return [t for t in report["results"]["tests"] if model.is_counted(t)]


def counts(report):
    tests = counted(report)
    return {status: sum(1 for t in tests if t["status"] == status)
            for status in (model.PASSED, model.FAILED, model.SKIPPED)}


def first_line(text):
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


def summary_label(summary):
    """The verdict on the summary's first line, `progon <project> <kind>: <LABEL> (...)`; None when not there."""
    match = SUMMARY_HEAD.match(first_line(summary))
    if not match:
        return None
    rest = match.group(1)  # `<LABEL> (<selection>, <vm>, <seconds>)`; the selection may hold parentheses itself
    if rest.startswith("NOT GREEN (") and ")" in rest:
        return rest[:rest.index(")") + 1]  # the one label with parentheses of its own
    return rest.split(" (", 1)[0]


def same_path(wanted, found):
    """Whether `found` is `wanted` or ends with it, compared by whole path components (`src/a.js` is not
    `other_src/a.js`)."""
    if not found:
        return False
    want = [p for p in posixpath.normpath(wanted).split("/") if p not in ("", ".")]
    got = [p for p in posixpath.normpath(found).split("/") if p not in ("", ".")]
    return len(got) >= len(want) and got[len(got) - len(want):] == want


def _matches(test, wanted):
    """`name` exactly, or as a pattern where it has `*` (any text: a parameterized test the frameworks name each
    their way, `DivideTheory*4*2*3*`); `suite`, when given, is a part of the suite."""
    name = wanted["name"]
    named = bool(_pattern(name).fullmatch(test["name"])) if "*" in name else test["name"] == name
    return named and ("suite" not in wanted or wanted["suite"] in model.suite_key(test))


def _pattern(text):
    """A name pattern whose only wildcard is `*` (names hold `[`, `(` and `?` of their own); a number in it is a whole
    number of the name: `*4*` is not the 4 of 14."""
    parts = []
    for part in text.split("*"):
        piece = re.escape(part)
        if part[:1].isdigit():
            piece = r"(?<![\d.+-])" + piece  # not the 4 of 14, -4 or 1.4
        if part[-1:].isdigit():
            piece += r"(?![\d.])"  # not the 4 of 40 or 4.5
        parts.append(piece)
    return re.compile(".*".join(parts), re.S)


def _assign(wanted_list, tests):
    """Each expected entry to a test of its own, in order: [(wanted, test or None)], and the tests left over."""
    left = list(tests)
    pairs = []
    for wanted in wanted_list:
        found = next((t for t in left if _matches(t, wanted)), None)
        if found is not None:
            left.remove(found)
        pairs.append((wanted, found))
    return pairs, left


def _mutants(report):
    return (report.get("mutation") or {}).get("mutants") or []


def _place(mutant):
    return "%s:%s" % (mutant.get("file"), (mutant.get("location") or {}).get("start", {}).get("line"))


def _on(wanted, place):
    """Whether `place` (`file:line`) is `wanted`, whose file is compared by whole path components."""
    path, _, line = wanted.rpartition(":")
    found_path, _, found_line = place.rpartition(":")
    return found_line == line and same_path(path, found_path)


def _has_version(tool, found):
    """Whether the run printed `tool` with a whole version, not a diagnostic that holds a number. `tool VERSION` (a
    pinned project's own version of a tool) wants that version exactly."""
    tool, _, exact = tool.partition(" ")
    for value in found:
        name, _, version = value.partition(" ")
        if name == tool and VERSION_RE.match(version.strip()) and (not exact or version.strip() == exact.strip()):
            return True
    return False


def _pre_releases(found):
    return ["versions: %s is a pre-release" % value for value in found
            if PRE_RELEASE_RE.search(value.partition(" ")[2])]


def compare(row, report, exit_code, summary, found_versions):
    """The mismatches of a finished run against its row, one line each; [] when it matches."""
    if report is None:
        return ["no report: the run left no report.json (exit %s)" % exit_code]
    problems = []
    for wanted in row.get("summary_lines", []):
        # what the summary must say (a part of one of its lines): the reading and the warnings a person sees
        if not any(wanted in line for line in (summary or "").splitlines()):
            problems.append("summary: no line says %r" % wanted)
    for unwanted in row.get("summary_absent_lines", []):
        # a whole line the summary must not have: one of a build's output it must leave out, as its tail ends earlier
        said = next((line for line in (summary or "").splitlines() if unwanted in line_forms(line, tail=True)), None)
        if said is not None:
            problems.append("summary: a line is %r, which the row expects absent: %r" % (unwanted, said.strip()))
    if "summary_tail_max" in row:
        problems += compare_summary_tail(row["summary_tail_max"], summary)
    label = summary_label(summary)
    if label != row["verdict"]:
        problems.append("verdict: expected %s, got %s" % (row["verdict"], label))
    if exit_code != row["exit"]:
        problems.append("exit: expected %d, got %s" % (row["exit"], exit_code))
    failed_stages = [s["name"] for s in report.get("stages", []) if s.get("status") == "fail"]
    expected_stages = row.get("failed_stages", [])
    if sorted(failed_stages) != sorted(expected_stages):
        problems.append("failed stages: expected %s, got %s" % (", ".join(expected_stages) or "none",
                                                                ", ".join(failed_stages) or "none"))
    present = {s["name"]: s.get("status") for s in report.get("stages", [])}
    for name, state in row.get("stages", {}).items():
        got_state = present.get(name, "absent")
        if got_state != state:
            problems.append("stage %s: expected %s, got %s" % (name, state, got_state))
    texts = [" ".join([s.get("reason") or "", *(s.get("tail") or [])]) for s in report.get("stages", [])
             if s.get("status") == "fail"]
    if "stage_reason" in row:
        if not any(row["stage_reason"] in text for text in texts):
            problems.append("stage reason: no failed stage says %r" % row["stage_reason"])
    problems += _compare_reason_patterns(row.get("stage_reason_patterns") or [], texts)
    got = counts(report)
    for key, status in (("passed", model.PASSED), ("failed", model.FAILED), ("skipped", model.SKIPPED)):
        if key in row and got[status] != row[key]:
            problems.append("%s: expected %d, got %d" % (key, row[key], got[status]))
    if "min_passed" in row and got[model.PASSED] < row["min_passed"]:
        problems.append("passed: expected at least %d, got %d" % (row["min_passed"], got[model.PASSED]))
    problems += _compare_summary(row, report, summary)
    problems += _compare_death(row, report)
    tests = counted(report)
    for suite, bound in row.get("suite_min_passed", {}).items():
        passed = sum(1 for t in tests if model.suite_key(t) == suite and t["status"] == model.PASSED)
        if passed < bound:
            problems.append("suite %s: expected at least %d passed, got %d" % (suite, bound, passed))
    for wanted in row.get("test", []):
        found = [t for t in tests if t["name"] == wanted["name"]
                 and ("suite" not in wanted or model.suite_key(t) == wanted["suite"])]
        if len(found) != 1:
            problems.append("test %s: expected one, got %d" % (wanted["name"], len(found)))
            continue
        extra = found[0].get("extra") or {}
        got = {"status": found[0]["status"], "attempts": extra.get("attempts"), "flaky": bool(extra.get("flaky"))}
        for key in ("status", "attempts", "flaky"):
            if key in wanted and got[key] != wanted[key]:
                problems.append("test %s: %s expected %s, got %s" % (wanted["name"], key, wanted[key], got[key]))
    failures = [t for t in tests if t["status"] == model.FAILED]
    if "failure" in row:
        pairs, extra = _assign(row["failure"], failures)
        for wanted, test in pairs:
            if test is None:
                problems.append("failure %s: not among the failed tests" % wanted["name"])
                continue
            if "file" in wanted and posixpath.normpath(wanted["file"]) != test.get("filePath"):  # from the root
                problems.append("failure %s: file expected %s, got %s" % (wanted["name"], wanted["file"],
                                                                           test.get("filePath")))
            if "line" in wanted and test.get("line") != wanted["line"]:
                problems.append("failure %s: line expected %d, got %s" % (wanted["name"], wanted["line"],
                                                                           test.get("line")))
            if "message" in wanted and wanted["message"] not in first_line(test.get("message")):
                problems.append("failure %s: first message line expected to contain %r, got %r"
                                % (wanted["name"], wanted["message"], first_line(test.get("message"))))
            if "detail" in wanted and wanted["detail"] not in (test.get("message") or ""):
                problems.append("failure %s: message expected to contain %r, got %r"
                                % (wanted["name"], wanted["detail"], (test.get("message") or "")[:200]))
        if extra:
            problems.append("failures not expected: %s" % ", ".join("%s (%s)" % (t["name"], model.suite_key(t))
                                                                      for t in extra))
    skipped = [t for t in tests if t["status"] == model.SKIPPED]
    pairs, _ = _assign(row.get("skip", []), skipped)
    for wanted, test in pairs:
        if test is None:
            problems.append("skip %s: not among the skipped tests" % wanted["name"])
        elif "reason" in wanted and wanted["reason"] not in (test.get("message") or ""):
            problems.append("skip %s: reason expected to contain %r, got %r"
                            % (wanted["name"], wanted["reason"], first_line(test.get("message"))))
    problems += _compare_mutants(row, report)
    problems += _compare_baseline(row, report)
    for tool in row.get("versions", []):
        if not _has_version(tool, found_versions):
            problems.append("versions: the run printed no version of %s" % tool)
    if row.get("stable"):
        problems += _pre_releases(found_versions)
    return problems


def _compare_reason_patterns(patterns, texts):
    """`stage_reason_patterns`: one failed stage (`texts`, the reason and log tail of each) in which every pattern is
    found (re.search); [] when one is. Else each pattern no failed stage has, or, when each is in some stage, that no
    one stage has them all."""
    if not patterns or any(all(re.search(p, text) for p in patterns) for text in texts):
        return []
    missing = [p for p in patterns if not any(re.search(p, text) for text in texts)]
    if missing:
        return ["stage reason: no failed stage matches %r" % p for p in missing]
    return ["stage reason: no one failed stage matches all of %s" % ", ".join(map(repr, patterns))]


def _compare_baseline(row, report):
    """The baseline (--baseline-without) a row wants: whether it holds, its FAIL_TO_PASS set exactly (`suite name`),
    how many tests failed without the patch."""
    wanted = row.get("baseline")
    if not wanted:
        return []
    got = report.get("baseline")
    if not got:
        return ["baseline: the report has none"]
    problems = []
    if "holds" in wanted and bool(got.get("holds")) != wanted["holds"]:
        problems.append("baseline: expected holds = %s, got %s (%s)" % (wanted["holds"], got.get("holds"), got.get("line")))
    if "fail_to_pass" in wanted and sorted(got.get("fail_to_pass") or []) != sorted(wanted["fail_to_pass"]):
        problems.append("baseline: fail_to_pass expected %s, got %s" % (sorted(wanted["fail_to_pass"]),
                                                                       sorted(got.get("fail_to_pass") or [])))
    if "failed_without" in wanted and (got.get("without") or {}).get("failed") != wanted["failed_without"]:
        problems.append("baseline: expected %d failed without the patch, got %s" % (
            wanted["failed_without"], (got.get("without") or {}).get("failed")))
    return problems


def compare_console(row, results):
    """The lines a row wants in the test console (`console`) that it lacks: what the test step itself did (the
    build tool it ran), not what the preparation printed. The consoles (`<adapter>/stream.log` under the run's
    results) are read once, line by line, and only for a row that wants lines."""
    wanted = set(row.get("console", []))
    if not wanted:
        return []
    for path in sorted(Path(results).glob("*/stream.log")):
        try:
            with open(path, errors="replace") as handle:
                for line in handle:
                    wanted.discard(line.strip())
                    if not wanted:
                        return []
        except OSError:
            continue
    return ["console: no line %r in the test console" % line for line in row["console"] if line in wanted]


def compare_images(row, report):
    """`images`: each named folder's result in meta.image_build.images of the report, once (`built`, `present`,
    `waited`), or no result of it (`absent`: a failed stage reports none of its folders)."""
    wanted = row.get("images") or {}
    if not wanted:
        return []
    chain = _chain(report) or []
    problems = []
    for folder, result in sorted(wanted.items()):
        got = [str(r) for name, r, _ in chain if name == folder]
        if got != ([] if result == "absent" else [result]):
            problems.append("images: image %s expected %s, got %s" % (folder, result, ", ".join(got) or "absent"))
    return problems


def compare_run_image(row, report):
    """`image_reference`: the image the run used is the one named, `reference` of meta.image in the report (the
    profile's, client/docs/model.md); `no_image_build`: the report has no meta.image_build (the run's kind builds
    no image). [] for no report (`compare` says so)."""
    if report is None:
        return []
    meta = report.get("meta") or {}
    problems = []
    if "image_reference" in row:
        image = meta.get("image")
        got = image.get("reference") if isinstance(image, dict) else None
        if got != row["image_reference"]:
            problems.append("image: expected the run's image %s, got %s" % (row["image_reference"], got or "none"))
    if row.get("no_image_build") and meta.get("image_build") is not None:
        build = meta["image_build"]
        problems.append("image_build: expected none, the run has an image stage (final %s)"
                        % (build.get("final") if isinstance(build, dict) else build))
    return problems


def compare_image_ids(row, report, followed):
    """`same_image_ids`: the same final key and image IDs as the predecessor. A final cache hit may omit ancestors."""
    if not row.get("same_image_ids"):
        return []
    mine, theirs = _chain(report), _chain(followed)
    if mine is None or theirs is None:
        return ["same_image_ids: %s has no images of an image stage"
                % ("the run's report" if mine is None else "the report of the run it follows")]
    build = report["meta"]["image_build"]
    previous = followed["meta"]["image_build"]
    final = build.get("final")
    key = build["images"][-1].get("key")
    if (not final or final != previous.get("final") or final != mine[-1][0] or final != theirs[-1][0]
            or not key or key != previous["images"][-1].get("key")):
        return ["same_image_ids: the final image key is not that of the run it follows"]
    if len(mine) == 1 and mine[0][1] == "present":
        theirs = theirs[-1:]
    mine = [(folder, image_id) for folder, _, image_id in mine]
    theirs = [(folder, image_id) for folder, _, image_id in theirs]
    if mine != theirs or not all(image_id for _, image_id in mine):
        return ["same_image_ids: the image ids are not those of the run it follows: %s; it follows %s" % (
            ", ".join("%s %s" % pair for pair in mine), ", ".join("%s %s" % pair for pair in theirs))]
    return []


BUILD_LOG_KEYS = ("build_log", "build_log_lines", "build_log_sequence", "attempt_token")
# What comes before a line of a build's output: the summary's `| ` (a line of the tail it shows of a failed build), and
# the number of the build's step whose line it is (`#<n> `, protocol §5: a step's output in the folder's log).
TAIL_MARK = "| "
STEP_NUMBER = re.compile(r"#\d+ ")


def line_forms(line, tail=False):
    """The forms of a line a row's whole-line text (`build_log_lines`, `summary_absent_lines`) is compared with: the
    line without the whitespace around it, and that without a step number `#<n> ` it starts with; `tail`, for a
    summary's line, first without the `| ` of a build's tail."""
    text = line.strip()
    if tail and text.startswith(TAIL_MARK):
        text = text[len(TAIL_MARK):]
    numbered = STEP_NUMBER.match(text)
    return {text, text[numbered.end():]} if numbered else {text}


# A failed build in the summary (client/progon/summary.py, image_failure_lines): the line `image <folder>: <code> ...,
# the last lines of its build:`, then each of those lines after `  | `; the block ends at the first line without it.
TAIL_HEAD = ", the last lines of its build:"
TAIL_LINE = re.compile(r"\s*\| ")


def build_tails(summary):
    """The lines of each failed build's output the summary shows, a list per block (an empty one for a heading with no
    line after it), in the order of the summary."""
    tails, current = [], None
    for line in (summary or "").splitlines():
        if current is not None and TAIL_LINE.match(line):
            current.append(line)
            continue
        current = None
        if line.startswith("image ") and line.rstrip().endswith(TAIL_HEAD):
            current = []
            tails.append(current)
    return tails


def compare_summary_tail(most, summary):
    """`summary_tail_max`: the summary shows the last lines of a failed build, and no more of them than `most`."""
    tails = build_tails(summary)
    if not tails:
        return ["summary_tail_max: the summary shows no lines of a failed build (no line ends with %r)" % TAIL_HEAD]
    return ["summary_tail_max: the summary shows %d lines of a failed build, at most %d expected" % (len(tail), most)
            for tail in tails if len(tail) > most]


def shown_build_log(row, run_id, show):
    """(exit code, output) of `progon show <run> --build-log`, run once by `show(run_id)` for a row whose keys read it
    (BUILD_LOG_KEYS); None for another row, or when there is no `show`."""
    if show is None or not any(row.get(key) for key in BUILD_LOG_KEYS):
        return None
    return show(run_id)


def compare_build_log(row, shown):
    """`build_log`, `build_log_lines`, `build_log_sequence`: `progon show <run> --build-log` succeeded, each text of
    `build_log` is a part of one of its lines, each of `build_log_lines` one of its lines whole (line_forms: `line 1`
    is not `line 15`), and the texts of `build_log_sequence` are lines of it whole in that order, any other lines
    between them. `shown`: its (exit code, output), or None when it was not run."""
    parts, whole = row.get("build_log") or [], row.get("build_log_lines") or []
    sequence = row.get("build_log_sequence") or []
    key = next((key for key in ("build_log", "build_log_lines", "build_log_sequence") if row.get(key)), None)
    if key is None:
        return []
    if shown is None:
        return ["%s: `progon show --build-log` was not run for this run" % key]
    code, text = shown
    if code != 0:
        return ["%s: `progon show --build-log` exited %s: %s" % (key, code, first_line(text))]
    lines = text.splitlines()
    forms = [line_forms(line) for line in lines]
    return (["build_log: no line says %r" % part for part in parts if not any(part in line for line in lines)]
            + ["build_log_lines: no line is %r" % line for line in whole if not any(line in f for f in forms)]
            + _sequence_mismatch(sequence, forms))


def _sequence_mismatch(sequence, forms):
    """`build_log_sequence`: [] when each text is a line of the log whole (`forms`, line_forms of its lines) after the
    line the text before it is, else the first text the log has not at its place."""
    found = 0
    for line in forms:
        if found < len(sequence) and sequence[found] in line:
            found += 1
    if found == len(sequence):
        return []
    after = " after the line %r" % sequence[found - 1] if found else ""
    return ["build_log_sequence: no line is %r%s" % (sequence[found], after)]


def attempt_tokens(prefix, text):
    """The distinct tokens of the build attempts `text` shows, in the order they first come: the word right after
    `prefix` on a line (TOKEN_RE)."""
    pattern = re.compile(re.escape(prefix) + TOKEN_RE)
    found = []
    for line in (text or "").splitlines():
        for match in pattern.finditer(line):
            if match.group(1) not in found:
                found.append(match.group(1))
    return found


def compare_attempt_token(row, summary, shown):
    """`attempt_token`: (the token of the run's build attempt or None, mismatches). Its build log (`shown`, the
    (exit code, output) of `progon show <run> --build-log`) and its summary each show one token after the row's text,
    the same in both. The token is the build log's when it shows one, so a pair or a step compares what the run kept
    even where its summary differs."""
    prefix = row.get("attempt_token")
    if not prefix:
        return None, []
    if shown is None or shown[0] != 0:
        why = "it was not run" if shown is None else "it exited %s" % shown[0]
        return None, ["attempt_token: no build log to read it from (`progon show --build-log`: %s)" % why]
    problems, tokens = [], {}
    for name, text in (("build log", shown[1]), ("summary", summary)):
        found = attempt_tokens(prefix, text)
        if not found:
            problems.append("attempt_token: no line of the %s says %r with a token after it" % (name, prefix))
        elif len(found) > 1:
            problems.append("attempt_token: the %s shows more than one attempt: %s" % (name, ", ".join(found)))
        else:
            tokens[name] = found[0]
    if len(tokens) == 2 and tokens["build log"] != tokens["summary"]:
        problems.append("attempt_token: the summary shows attempt %s, the build log %s"
                        % (tokens["summary"], tokens["build log"]))
    return tokens.get("build log"), problems


def compare_new_attempt(row, token, followed_token):
    """`new_attempt`: the run's build attempt is not the one of the run it follows: its key was built again, not the
    failure that run left replayed. `token`: the run's (None when it shows none: compare_attempt_token tells why)."""
    if not row.get("new_attempt") or token is None:
        return []
    if followed_token is None:
        return ["new_attempt: the run it follows shows no attempt token to compare with"]
    if token == followed_token:
        return ["new_attempt: its build attempt %s is the one of the run it follows: the key was not built again"
                % token]
    return []


PLACE_PREFIX = re.compile(r"^(.+?):(\d+)((?::\d+)?): ?")


def _same_file(said, path):
    """Whether a message's leading path names the report's file: the same path, its tail at a directory's edge (a
    tool's short name), or, absolute, that path under the snapshot's root /work/repo; a file of the same name
    elsewhere, or the same tail under another root, is another file."""
    said, path = (p.replace("\\", "/") for p in (said, path))
    said, path = (p[2:] if p.startswith("./") else p for p in (said, path))
    if said.startswith("/"):
        return said == "/work/repo/" + path
    return said == path or path.endswith("/" + said)


def _failed_test_text(test):
    """A failed test as the summary names it (client/docs/model.md, "Tests"): name, a special status, `at <file>:<line>`
    when the report has both, the first line of its message without a place it starts with (the same file and line;
    its column goes to the place)."""
    reason = first_line(test.get("message"))
    tag = " [%s]" % test["rawStatus"] if test.get("rawStatus") in SPECIAL_RAW_STATUSES else ""
    place = ""
    if test.get("filePath") and test.get("line"):
        place = " at %s:%s" % (test["filePath"], test["line"])
        match = PLACE_PREFIX.match(reason)
        if match and match.group(2) == str(test["line"]) and _same_file(match.group(1), test["filePath"]):
            place += match.group(3)
            rest = reason[match.end():].strip()
            reason = rest or first_line(test["message"].split(reason, 1)[1])
    return "%s%s%s%s" % (test["name"], tag, place, ": " + reason if reason else "")


def _fail_lines(failures):
    """The summary's FAIL lines of the failed tests: one per test, the failed subtests of one test (a Python subTest's
    `extra.subtestOf`, a Node subtest's test by its id `extra.parentTestId`, named `extra.parentTest`, a Go subtest's
    top-level test) in one line at the place of the first."""
    lines, groups, order = [], {}, []
    for test in failures:
        extra = test.get("extra") or {}
        parent = extra.get("subtestOf") or extra.get("parentTest") or \
            (test["name"].split("/", 1)[0] if extra.get("parent") else None)
        identity = ("id", str(extra["parentTestId"])) if extra.get("parentTestId") is not None else ("name", parent)
        key = (model.suite_key(test), identity) if parent else id(test)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(test)
    for key in order:
        group = groups[key]
        if len(group) == 1:
            lines.append("FAIL %s %s" % (model.suite_key(group[0]), _failed_test_text(group[0])))
        else:
            extra = group[0].get("extra") or {}
            parent = extra.get("subtestOf") or extra.get("parentTest") or group[0]["name"].split("/", 1)[0]
            lines.append("FAIL %s %s: %d subtests failed, first: %s" % (
                key[0], parent, len(group), _failed_test_text(group[0])))
    return lines


def _compare_summary(row, report, summary):
    """What the agent reads: the summary's totals, FAIL lines and mutation line, each required where the report has
    what it shows, and equal to the report: the counts, each failed test's line one for one, in order, as many as the
    summary shows."""
    problems = []
    lines = (summary or "").splitlines()
    tests = counted(report)
    if tests:
        total = next((TOTAL_RE.match(l) for l in lines if TOTAL_RE.match(l)), None)
        got = counts(report)
        wanted = (got[model.PASSED], got[model.FAILED], got[model.SKIPPED])
        if total is None:
            problems.append("summary: no total line, the report counts %d passed, %d failed, %d skipped" % wanted)
        else:
            shown = (int(total.group(1)), int(total.group(2)), int(total.group(3) or 0))
            if shown != wanted:
                problems.append("summary total: %d passed, %d failed, %d skipped, the report counts %d, %d, %d"
                                % (shown + wanted))
    failures = [t for t in tests if t["status"] == model.FAILED]
    expected = _fail_lines(failures)[:MAX_FAILURE_LINES]
    shown_fails = [l for l in lines if l.startswith("FAIL ")]
    if shown_fails != expected:
        missing = [l for l in expected if l not in shown_fails]
        extra = [l for l in shown_fails if l not in expected]
        problems.append("summary FAIL lines differ from the report's failures: %s" % "; ".join(
            ["missing %r" % l for l in missing] + ["not in the report %r" % l for l in extra]
            or ["another order"]))
    mutants = _mutants(report)
    # the one form the report calls for: "not run" when the tool's initial test run failed and no mutant was measured
    # (with or without a mutation section), else the counts and score of the report's mutants, else none
    initial = any(t.get("rawStatus") == "initial-run" for t in failures)
    measured = any(m.get("status") in MEASURED for m in mutants)
    shown = [l for l in lines if l.startswith("mutation:")]
    mutation = (report or {}).get("mutation")
    if initial and not measured:
        expected = [NOT_RUN_LINE]
    elif mutation is not None and data_completeness(mutation) != "complete":
        expected = [expected_partial_line(report)]
    elif mutation is not None:
        expected = [expected_mutation_line(mutants)]
    else:
        expected = []
    if shown != expected:
        problems.append("summary mutation: expected %s, got %s" % (" | ".join(map(repr, expected)) or "none",
                                                                    " | ".join(map(repr, shown)) or "none"))
    # the cause of death, where the report has one, and only there
    death = ((report or {}).get("meta") or {}).get("death")
    causes = [l for l in lines if l.startswith("cause of death:")]
    wanted = ["cause of death: %s" % death["cause"]] if death else []
    if [l.split(";")[0] for l in causes] != wanted:
        problems.append("summary cause of death: expected %s, got %s" % (" | ".join(map(repr, wanted)) or "none",
                                                                         " | ".join(map(repr, causes)) or "none"))
    return problems


def data_completeness(mutation):
    """The completeness of a mutation part: its field, else (a report of an earlier progon) `partial` with a Pending
    mutant and `complete` without one (client/docs/model.md, "Partial results")."""
    if mutation.get("completeness"):
        return mutation["completeness"]
    return "partial" if any(m.get("status") == "Pending" for m in mutation.get("mutants") or []) else "complete"


def plan_outcomes(mutation):
    """The mutants of the plan, one result each: of several records of an id, the last that is not Pending, else
    the last; Ignored ones are no part of the plan."""
    chosen = {}
    for mutant in mutation.get("mutants") or []:
        held = chosen.get(mutant.get("id"))
        if held is None or mutant.get("status") != "Pending" or held.get("status") == "Pending":
            chosen[mutant.get("id")] = mutant
    return [m for m in chosen.values() if m.get("status") != "Ignored"]


def partial_counts(mutation):
    """N, the four measured statuses, errors and not measured of the plan, and M; as model.md defines them, written
    here, not by the code the set checks. A counter gives done K of M only."""
    if data_completeness(mutation) == "counter":
        return {"done": mutation.get("done"), "plan_size": mutation.get("plan_size")}
    if data_completeness(mutation) == "none":
        return {"plan_size": mutation.get("plan_size")}
    plan = plan_outcomes(mutation)
    by = Counter(m.get("status") for m in plan)
    unlisted = int(mutation.get("unlisted") or 0)
    return {"measured": sum(by[s] for s in MEASURED), "killed": by["Killed"], "survived": by["Survived"],
            "timeout": by["Timeout"], "no coverage": by["NoCoverage"],
            "errors": by["CompileError"] + by["RuntimeError"], "not measured": by["Pending"] + unlisted,
            "plan_size": mutation["plan_size"] if "plan_size" in mutation else len(plan) + unlisted,
            "reasons": Counter(m.get("pendingReason") for m in plan if m.get("status") == "Pending")}


def expected_partial_line(report):
    """The summary's line of mutation data that is not complete, as client/docs/model.md writes it."""
    mutation = report["mutation"]
    counts = partial_counts(mutation)
    known = lambda value: "?" if value is None else str(value)
    completeness = data_completeness(mutation)
    if completeness == "counter":
        text = "mutation: done %s of %s" % (known(counts["done"]), known(counts["plan_size"]))
    else:
        text = "mutation: measured %s of %s" % (known(counts.get("measured")), known(counts["plan_size"]))
        if mutation.get("reused") is not None:
            text += " (reused %d)" % mutation["reused"]
        text += ": %s killed, %s survived, %s timeout, %s no coverage, errors %s, not measured %s" % tuple(
            known(counts.get(key)) for key in ("killed", "survived", "timeout", "no coverage", "errors",
                                               "not measured"))
    text += "; data %s" % completeness
    if mutation.get("incomplete_reason"):
        text += " (%s)" % mutation["incomplete_reason"]
    return text + "; survivors: progon show %s --survived" % report["meta"]["run_id"]


def _bounded(value, bound):
    """Whether `value`, a count (never true, false or a text), is `bound` or within its { min, max }."""
    if not _count(value):
        return False
    if isinstance(bound, int):
        return value == bound
    return bound.get("min", value) <= value <= bound.get("max", value)


def _compare_death(row, report):
    """A row on a run that dies: its cause, the completeness of the data, N, M and the Pending reasons."""
    problems = []
    meta = report.get("meta") or {}
    mutation = report.get("mutation")
    if "cause" in row:
        got = (meta.get("death") or {}).get("cause")
        if got != row["cause"]:
            problems.append("cause: expected %s, got %s" % (row["cause"], got or "none"))
    counts = partial_counts(mutation) if mutation is not None else {}
    if "completeness" in row:
        got = data_completeness(mutation) if mutation is not None else "none"
        if got != row["completeness"]:
            problems.append("completeness: expected %s, got %s" % (row["completeness"], got))
    for key, label in (("measured", "measured"), ("plan_size", "plan_size")):
        if key in row and not _bounded(counts.get(label), row[key]):
            problems.append("%s: expected %s, got %s" % (key, row[key], counts.get(label)))
    for kind in row.get("unbound", []):
        # the run must say its Killed and Timeout results may not be the tests' (the summary's warning)
        flag = "unbound_" + kind
        if not ((mutation or {}).get(flag) or (kind == "oom" and meta.get(flag))):
            problems.append("unbound %s: expected, the report does not say so" % kind)
    for reason, bound in sorted(row.get("pending_reasons", {}).items()):
        if "reasons" not in counts:
            # a counter or no data lists no mutant: how many are Pending for a reason is not known, never 0
            problems.append("pending %s: expected %s, not known (data %s)" % (
                reason, bound, data_completeness(mutation) if mutation is not None else "none"))
            continue
        got = counts["reasons"].get(reason, 0)
        if not _bounded(got, bound):
            problems.append("pending %s: expected %s, got %d" % (reason, bound, got))
    return problems


MEASURED = ("Killed", "Survived", "Timeout", "NoCoverage")


def expected_mutation_line(mutants):
    """The summary's mutation line as client/docs/model.md defines its counts and score, written here, not by the
    renderer it checks: score = 100 × (Killed + Timeout) / (Killed + Timeout + Survived + NoCoverage), `n/a`
    without a measured mutant; the mutants not measured (Pending, CompileError, RuntimeError) counted after."""
    counts = Counter(m.get("status") for m in mutants)
    detected, undetected = counts["Killed"] + counts["Timeout"], counts["Survived"] + counts["NoCoverage"]
    score = "%.1f%%" % (100.0 * detected / (detected + undetected)) if detected + undetected else "n/a"
    text = ("mutation: score %s, %d killed, %d survived, %d timeout, %d no coverage"
            % (score, counts["Killed"], counts["Survived"], counts["Timeout"], counts["NoCoverage"]))
    unmeasured = counts["Pending"] + counts["CompileError"] + counts["RuntimeError"]
    if unmeasured:
        text += ", %d not measured" % unmeasured
        if counts["CompileError"] + counts["RuntimeError"]:
            text += " (the tool's errors: progon show <run> --errors)"
    return text


def _compare_mutants(row, report):
    problems = []
    mutants = _mutants(report)
    by_status = {status: [m for m in mutants if m.get("status") == status] for status in STATUSES}
    for status, bound in row.get("statuses", {}).items():
        number = len(by_status[status])
        if "min" in bound and number < bound["min"]:
            problems.append("mutants %s: expected at least %d, got %d" % (status, bound["min"], number))
        if "max" in bound and number > bound["max"]:
            problems.append("mutants %s: expected at most %d, got %d (%s)" % (
                status, bound["max"], number, ", ".join(sorted(_place(m) for m in by_status[status]))))
    places = {status: [_place(m) for m in found] for status, found in by_status.items()}
    undetected = places["Survived"] + places["NoCoverage"]
    tried = [_place(m) for m in mutants if m.get("status") != "Ignored"]  # Ignored: the tool left it out, not run
    for key, status in (("killed_lines", "Killed"), ("timeout_lines", "Timeout"), ("survived_lines", "Survived")):
        for wanted in row.get(key, []):
            if not any(_on(wanted, p) for p in places[status]):
                problems.append("%s: no %s mutant on %s" % (key, status, wanted))
    if "survived_allowed" in row:
        outside = sorted({p for p in undetected if not any(_on(w, p) for w in row["survived_allowed"])})
        if outside:
            problems.append("survived_allowed: undetected mutants where the tests should kill: %s" % ", ".join(outside))
    for wanted in row.get("absent_lines", []):
        if any(_on(wanted, p) for p in tried):
            problems.append("absent_lines: a mutant on %s, outside what the run selects" % wanted)
    for wanted in row.get("absent_files", []):
        if any(same_path(wanted, p.rpartition(":")[0]) for p in tried):
            problems.append("absent_files: a mutant in %s, outside what the run selects" % wanted)
    for function, where in sorted(row.get("functions", {}).items()):
        # a mutmut mutant of a function (`<function>__mutmut_<n>`) is inside it, from the function's lines in the
        # design, not from the places the run gives; one at line 0 of the file its name makes is the known defect's
        # (the known defect of killed mutmut mutants without a place, told apart by the mutmut places check)
        wrong = Counter("%s at %s" % (m.get("status"), _place(m)) for m in mutants
                        if (m.get("id") or "").startswith(function + "__mutmut_") and not _in_scope(where, m)
                        and (m.get("file"), (m.get("location") or {}).get("start", {}).get("line"))
                        != (_name_file(m.get("id") or ""), 0))
        if wrong:
            problems.append("functions: mutants of %s outside %s: %s" % (function, where, _listed(wrong)))
    if "fingerprinted" in row:
        problems += _compare_fingerprinted(row["fingerprinted"], mutants)
    ran = [m for m in mutants if m.get("status") not in NOT_RUN]
    if "scope" in row:  # every mutant that ran is inside what the row selects, as the row's design says
        outside = Counter("%s %s" % (_place(m), m.get("status")) for m in ran
                          if not any(_in_scope(entry, m) for entry in row["scope"]))
        if outside:
            problems.append("scope: mutants outside %s: %s" % (", ".join(row["scope"]), _listed(outside)))
    if "scope_names" in row:
        outside = Counter("%s %s" % (m.get("id"), m.get("status")) for m in ran
                          if not any(_pattern(p).fullmatch(m.get("id") or "") for p in row["scope_names"]))
        if outside:
            problems.append("scope: mutants outside %s: %s" % (", ".join(row["scope_names"]), _listed(outside)))
    return problems


def _compare_fingerprinted(wanted, mutants):
    """`fingerprinted`: the number of Survived mutants with a whole fingerprint within `survived` (a number, or
    {min, max}; at least one when not given), and a Killed mutant with one on each of `killed_lines`; each mutant
    counted once, by its outcome (model.outcomes: the last record with a result)."""
    problems = []
    mutants = model.outcomes(mutants)
    with_one = [m for m in mutants if acceptance.complete_place(m.get("fingerprint"))]
    survived = [m for m in with_one if m.get("status") == "Survived"]
    bound = wanted.get("survived", {"min": 1})
    bound = {"min": bound, "max": bound} if isinstance(bound, int) else bound
    if "min" in bound and len(survived) < bound["min"]:
        without = sorted(_place(m) for m in mutants if m.get("status") == "Survived"
                         and not acceptance.complete_place(m.get("fingerprint")))
        problems.append("fingerprinted: expected at least %d survived with a fingerprint, got %d%s" % (
            bound["min"], len(survived), " (without one: %s)" % ", ".join(without) if without else ""))
    if "max" in bound and len(survived) > bound["max"]:
        problems.append("fingerprinted: expected at most %d survived with a fingerprint, got %d (%s)" % (
            bound["max"], len(survived), ", ".join(sorted(_place(m) for m in survived))))
    killed = [_place(m) for m in with_one if m.get("status") == "Killed"]
    for place in wanted.get("killed_lines", []):
        if not any(_on(place, p) for p in killed):
            problems.append("fingerprinted: no Killed mutant with a fingerprint on %s" % place)
    return problems


NOT_RUN = ("Ignored", "Pending")  # left out by the tool, or never run: not mutants of what the run measured


def _listed(counter):
    return ", ".join("%s%s" % (k, " x%d" % n if n > 1 else "") for k, n in sorted(counter.items()))


def _in_scope(entry, mutant):
    """Whether a mutant is inside a scope entry: `file` (the whole file), `file:n` or `file:first-last` (its start
    line), the file from the repository root."""
    file = mutant.get("file") or ""
    line = (mutant.get("location") or {}).get("start", {}).get("line") or 0
    match = re.fullmatch(r"(.+?):(\d+)(?:-(\d+))?", entry)
    if not match:
        return posixpath.normpath(entry) == file
    first, last = int(match.group(2)), int(match.group(3) or match.group(2))
    return posixpath.normpath(match.group(1)) == file and first <= line <= last


# -- the tool's own report ------------------------------------------------------------------------------------------

# As the gomutants adapter maps its statuses (adapters/gomutants.py): PENDING is a mutant it had not finished when the
# run ended, EQUIVALENT one it left out.
GOMUTANTS_STATUS = {"KILLED": "Killed", "LIVED": "Survived", "NOT COVERED": "NoCoverage", "NOT VIABLE": "CompileError",
                    "TIMED OUT": "Timeout", "SKIPPED": "Ignored", "INFRA ERROR": "RuntimeError",
                    "EQUIVALENT": "Ignored", "PENDING": "Pending"}
# As the mutmut adapter maps its statuses (adapters/mutmut.py): `suspicious` (a slow mutant, or an exit code mutmut
# has no name for) is not a timeout; a status not in the table is Pending, as the adapter takes it.
MUTMUT_STATUS = {"killed": "Killed", "survived": "Survived", "no tests": "NoCoverage", "timeout": "Timeout",
                 "suspicious": "RuntimeError", "segfault": "RuntimeError", "not checked": "Pending", "skipped": "Ignored",
                 "caught by type check": "CompileError"}


def _repo_path(path, root="/work/repo"):
    path = posixpath.normpath(path)
    return path[len(root) + 1:] if path.startswith(root + "/") else path


def _read(path):
    return Path(path).read_text(encoding="utf-8")


FOUND_RE = re.compile(r"Discovering mutants\.\.\. (\d+) found")


MUTMUT_DECLARED_RE = re.compile(r"repo/(.*mutants/)\*\*/\*\.meta")  # the adapter's export of its .meta


def mutmut_meta_dir(results):
    """Where mutmut's .meta are under repo/ (`<workdir>/mutants/`): as the runner recorded it in mutmut-meta-dir.txt;
    without that file, or with it changed while exported or not such a path, as the declared export names it in the
    server's export.json. ValueError when neither says."""
    marker_path = results / ".progon-export" / "export.json"
    try:
        marker = json.loads(_read(marker_path)) if marker_path.is_file() else {}
    except ValueError:
        marker = {}
    marker = marker if isinstance(marker, dict) else {}
    changed = {e["path"] if isinstance(e, dict) else e for e in marker.get("changed") or []}
    recorded = results / "mutmut" / "mutmut-meta-dir.txt"
    if recorded.is_file() and "results/mutmut/mutmut-meta-dir.txt" not in changed:
        value = _read(recorded)
        value = value[:-1] if value.endswith("\n") else value
        if _a_meta_dir(value):
            return value
    declared = [m.group(1) for m in (MUTMUT_DECLARED_RE.fullmatch(d) for d in marker.get("declared") or []
                                     if isinstance(d, str)) if m]
    if len(declared) == 1 and _a_meta_dir(declared[0]):
        return declared[0]
    raise ValueError("where mutmut's .meta are is not known: no whole %s, no declared export of them in %s"
                     % (recorded, marker_path))


def _a_meta_dir(value):
    parts = value.split("/")
    return ("\n" not in value and not value.startswith("/") and (value == "mutants/" or value.endswith("/mutants/"))
            and ".." not in parts and "." not in parts)


def native_plan(adapter, results):
    """M as the tool itself wrote its plan during the run, read here from its raw files, not by the adapter: Cosmic Ray's
    session (its work items but those its filters skipped), gomutants' console (`N found`), Stryker.NET's first HTML
    report (its mutants but the Ignored), mutmut's .meta in the declared exports (their keys but the skipped; of the
    files the runner recorded as mutmut's),
    StrykerJS's plan event there (its mutants but the Ignored). None when the run kept no such file; ValueError or OSError when it cannot be
    read."""
    results = Path(results)
    if adapter == "cosmic-ray":
        path = results / "cosmic-ray" / "cosmic-ray-session.sqlite"
        if not path.is_file():
            path = results / "progon" / "state" / "cosmic-ray-state" / path.name
        if not path.is_file():
            return None
        import sqlite3
        connection = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
        try:
            (count,) = connection.execute(
                "select count(*) from work_items w left join work_results r on r.job_id = w.job_id "
                "where r.worker_outcome is null or r.worker_outcome != 'SKIPPED'").fetchone()
        except sqlite3.Error as exc:
            raise ValueError(str(exc)) from None
        finally:
            connection.close()
        return count
    if adapter == "gomutants":
        path = results / "gomutants" / "stream.log"
        found = FOUND_RE.search(path.read_text(errors="replace")) if path.is_file() else None
        return int(found.group(1)) if found else None
    if adapter == "stryker-net":
        path = results / "stryker-net" / "stryker-net-start.html"
        if not path.is_file():
            return None
        text = path.read_text(errors="replace")
        index = text.find("app.report = ")
        if index < 0:
            raise ValueError("%s has no app.report" % path)
        document, _ = json.JSONDecoder().raw_decode(text, index + len("app.report = "))
        return sum(1 for info in document["files"].values() for mutant in info["mutants"]
                   if mutant.get("status") != "Ignored")
    if adapter == "stryker-js":
        # the event-recorder's plan in the declared exports: its mutants but the Ignored
        root = results / ".progon-export" / "repo"
        plans = sorted(root.rglob("*-onMutationTestingPlanReady.json")) if root.is_dir() else []
        if not plans:
            budget = results / "stryker-js" / "mutation-budget.json"
            if not budget.is_file():
                return None
            return sum(m["status"] != "Ignored" for m in json.loads(_read(budget))["mutants"])
        entries = json.loads(plans[0].read_text(encoding="utf-8"))["mutantPlans"]
        return sum(1 for entry in entries if (entry.get("mutant") or {}).get("status") != "Ignored")
    if adapter == "mutmut":
        # mutmut's per-file data in the declared exports: its keys but those it skipped (34), of the files the runner
        # recorded as mutmut's (a .meta a project's tests keep is copied into mutants/ too); every .meta without a list
        root = results / ".progon-export" / "repo"
        listed = results / "mutmut" / "mutmut-sources.json"
        if listed.is_file():
            sources = json.loads(_read(listed))
            meta_dir = mutmut_meta_dir(results)
            if not isinstance(sources, list) or not all(isinstance(s, str) for s in sources):
                raise ValueError("%s is not a list of paths" % listed)
            # each a path inside the export's tree, once: `source_paths = ["src", "src/lib"]` lists a file twice
            relative = set()
            for source in sources:
                path = posixpath.normpath(meta_dir + source + ".meta")
                if source.startswith("/") or path.startswith("/") or path == ".." or path.startswith("../"):
                    raise ValueError("%s: %r is outside the exported tree" % (listed, meta_dir + source))
                relative.add(path)
            paths = [p for p in (root / r for r in sorted(relative)) if p.is_file()]
        else:
            paths = sorted(root.rglob("*.meta")) if root.is_dir() else []
        if not paths:
            return None
        count = 0
        cut = None
        for path in paths:
            try:
                document = json.loads(path.read_text(encoding="utf-8"))
            except ValueError as exc:
                # mutmut rewrites a .meta in place: a stop during the write leaves it empty or cut; the other files
                # are still read, so one of them that is whole but wrong is not hidden behind it
                cut = cut or "%s: %s: %s" % (path.relative_to(root).as_posix(), type(exc).__name__, exc)
                continue
            codes = document["exit_code_by_key"]
            count += sum(1 for code in codes.values() if code != 34)
        if cut is not None:
            raise NotWhole(cut)
        return count
    raise ValueError("no plan of %s is read" % adapter)


class NotWhole(Exception):
    """The tool's own plan was cut by the run's end (a file it was rewriting): M is not known to the tool either."""


def compare_native_plan(adapter, report, results, row):
    """`plan_native`: the report's M against the plan the tool wrote (native_plan); unknown when that plan was cut."""
    if not row.get("plan_native"):
        return []
    mutation = (report or {}).get("mutation")
    got = partial_counts(mutation).get("plan_size") if mutation is not None else None
    try:
        native = native_plan(adapter, results)
    except NotWhole as exc:
        if mutation is not None and got is None:
            return []
        return ["plan_size: expected unknown, the tool's own plan was cut (%s), got %s"
                % (exc, got if mutation is not None else "no mutation data")]
    except (ValueError, KeyError, TypeError, AttributeError, OSError) as exc:
        return ["plan_size: the tool's own plan of the run cannot be read: %s: %s" % (type(exc).__name__, exc)]
    if native is None:
        return ["plan_size: the tool's own plan of the run is not in its results"]
    return [] if got == native else ["plan_size: expected %d, the tool's own plan, got %s" % (native, got)]


def stryker_net_report(directory):
    """The path of Stryker.NET's JSON report among its results, as the adapter picks it (`pick_json_report`, the name
    the run's config gives the reports): in reports/ of its output (`stryker/reports`), else in the reports/ of an
    older layout (a folder named after the time) that holds such a report, the last; None without one. ValueError
    when the reports cannot be told apart."""
    if not directory.is_dir():
        return None
    name = stryker_net.report_name_of_run(directory)
    folders = [directory / stryker_net.REPORTS]
    folders += sorted((p for p in directory.rglob("reports") if p.is_dir() and p != folders[0]), reverse=True)
    for folder in folders:
        if not folder.is_dir():
            continue
        found, why = stryker_net.pick_json_report(folder, name)
        if why:
            raise ValueError(why)
        if (folder / found).is_file():
            return folder / found
    return None


def native_mutants(adapter, results, targets=()):
    """[(identity, status)] of the mutants the tool's own report of the run lists, its statuses mapped as the model
    names them (client/docs/model.md, "Mutants"). The identity is the mutant's id with its place, `id file:line:column`
    (the tool's own id: StrykerJS and Stryker.NET's, gomutants', Cosmic Ray's job id; the column 1-based), or the
    mutant's name for mutmut, whose report has no place. A mutant the tool lists without having been asked for it is
    left out, as the model leaves it out: mutmut's "not checked" outside the run's targets, Cosmic Ray's mutant
    skipped by its git filter (--since). None when the run kept no such report; ValueError or OSError when it cannot
    be read."""
    results = Path(results)
    if adapter in ("stryker-js", "stryker-net"):
        if adapter == "stryker-js":
            path = results / "stryker-js" / "mutation.json"
            budget = path.with_name("mutation-budget.json")
            if not path.is_file() and budget.is_file():
                return [("%s %s:%d:%d" % (m["id"], _repo_path(m["fileName"]), m["location"]["start"]["line"] + 1,
                                          m["location"]["start"]["column"] + 1), m["status"])
                        for m in json.loads(_read(budget))["mutants"]]
        else:
            # Stryker.NET writes it as reports/<name>.json under its output directory (in a folder named after the
            # time in older layouts), chosen as the adapter chooses it: the name the run's config gave the reports
            # (report-file-name), as the runner recorded it, else the one report of the schema there
            path = stryker_net_report(results / "stryker-net")
        if path is None or not path.is_file():
            return None
        document = json.loads(_read(path))
        return [("%s %s:%s:%s" % (m["id"], _repo_path(name), m["location"]["start"]["line"],
                                  m["location"]["start"]["column"]), m["status"])
                for name, entry in document["files"].items() for m in entry.get("mutants", [])]
    if adapter == "gomutants":
        path = results / "gomutants" / "gomutants.json"
        if not path.is_file():
            return None
        document = json.loads(_read(path))
        return [("%s %s:%s:%s" % (m["id"], m["id"].split(":", 1)[0], m["line"], m["column"]),
                 GOMUTANTS_STATUS.get(m["status"].replace("_", " "), m["status"]))
                for entry in document.get("files") or [] for m in entry.get("mutations") or []]
    if adapter == "mutmut":
        path = results / "mutmut" / "results.txt"
        if not path.is_file():
            return None
        found = []
        for number, line in enumerate(_read(path).splitlines(), 1):
            if not line.strip():
                continue
            name, sep, status = line.strip().rpartition(": ")
            status = status.strip()
            if not sep or not name:
                raise ValueError("%s:%d: not `name: status`: %r" % (path, number, line.strip()))
            if status == "not checked" and targets and not _named(name, targets):
                continue  # outside the run's names: not selected, rather than not measured
            found.append((name, MUTMUT_STATUS.get(status, "Pending")))
        return found
    if adapter == "cosmic-ray":
        path = results / "cosmic-ray" / "dump.jsonl"
        if not path.is_file():
            return None
        found = []
        for line in _read(path).splitlines():
            if not line.strip():
                continue
            item, result = json.loads(line)
            result = result or {}
            worker, test, output = result.get("worker_outcome"), result.get("test_outcome"), result.get("output")
            if worker == "skipped" and (output or "").startswith("Filtered git"):
                continue  # cr-filter-git for --since: outside the change
            if worker is None:
                status = "Pending"
            elif worker == "normal" and test in ("killed", "survived"):
                # Cosmic Ray records a timed-out test run as killed with the output `timeout`
                status = "Survived" if test == "survived" else "Timeout" if output == "timeout" else "Killed"
            elif worker in ("skipped", "no-test"):
                status = "Ignored"
            else:
                status = "RuntimeError"
            for mutation in item.get("mutations") or []:
                row, column = mutation["start_pos"][:2]
                found.append(("%s %s:%s:%s" % (item["job_id"], mutation["module_path"], row, column + 1), status))
        return found
    return None


def _named(name, targets):
    """Whether `mutmut run <targets>` picks the mutant `name`: by equality or fnmatch, as mutmut filters."""
    return name in targets or any(fnmatch.fnmatch(name, pattern) for pattern in targets)


def _identity(mutant, by_name):
    if by_name:
        return mutant.get("id")
    start = (mutant.get("location") or {}).get("start") or {}
    return "%s %s:%s:%s" % (mutant.get("id"), mutant.get("file"), start.get("line"), start.get("column"))


def _name_file(name):
    """The file the mutmut adapter makes of a mutant's name when mutmut's data names none: the components before the
    last one that starts with `x_` or `xǁ`."""
    parts = name.split(".")
    last = max((i for i, part in enumerate(parts) if part.startswith(("x_", "xǁ"))), default=len(parts))
    return "/".join(parts[:last]) + ".py"


def _mutmut_places(report, located_path):
    """Each mutmut mutant's place against the place the tool gives it (`mutmut show`, kept as located.json, or where
    its final lookup failed, the same mutant's place in the same file taken while it ran, located-live.json): the
    same file and line, one by one. A mutant the tool gives no place is told by its function, status and where the
    report puts it: line 0 of the file its name makes (the adapter's way), or another place, so a known misplacement
    stays one text whatever the mutants' numbers, and any other place is another one."""
    if not Path(located_path).is_file():
        return ["mutmut places: the tool's own places (located.json) are not in the run's results"]
    located = json.loads(_read(located_path))
    # the tool's places taken while it ran (`mutmut show` then, located-live.json): a final lookup that failed (no
    # diff) is filled from the same mutant's place there when it is of the same file, as the adapter does
    live_path = Path(located_path).with_name("located-live.json")
    live = json.loads(_read(live_path)) if live_path.is_file() else {}
    lines, placeless = [], Counter()
    for mutant in _mutants(report):
        name = mutant.get("id") or ""
        file = mutant.get("file")
        line = (mutant.get("location") or {}).get("start", {}).get("line") or 0
        if name in located:
            final, earlier = located[name], live.get(name) if isinstance(live, dict) else None
            if isinstance(final, dict) and "diff" not in final and isinstance(earlier, dict) \
                    and "diff" in earlier and earlier.get("file") == final.get("file") and not final.get("line"):
                final = dict(final, line=earlier.get("line"))
            want = (final.get("file"), final.get("line"))
            if (file, line) != want:
                lines.append("mutmut places: %s %s at %s:%s, the tool places it at %s:%s"
                             % (name, mutant.get("status"), file, line, want[0], want[1]))
            continue
        where = ("line 0 of the file its name makes" if (file, line) == (_name_file(name), 0)
                 else "%s:%s" % (file, line))
        placeless[(name.rsplit("__mutmut_", 1)[0], mutant.get("status"), where)] += 1
    for (function, status, where), _ in sorted(placeless.items()):
        lines.append("mutmut places: %s %s mutants the tool gives no place, reported at %s" % (function, status, where))
    return lines


def compare_native(adapter, report, results, row=None):
    """The mutants of the report against the tool's own report of the same run, one for one: each mutant's id,
    place and status, so that a mutant lost, doubled, moved or given another status is a mismatch, also when another
    mutant of the same place and status takes its count, whatever the tool's version and operators. `killed_names`
    of the row: a mutant of each pattern the tool itself reports Killed. [] when they agree; a mismatch when the
    tool's report is missing or cannot be read."""
    died = "cause" in (row or {})  # a row on a run that dies: the tool may have had no time for its own report
    if not _mutants(report) and not died:
        return []  # (a row on a run that dies is compared also without a mutant: the tool's report may have them)
    targets = ((report or {}).get("meta") or {}).get("targets") or []
    try:
        native = native_mutants(adapter, results, targets)
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, OSError) as exc:
        return ["mutants: the tool's own report of the run cannot be read: %s: %s" % (type(exc).__name__, exc)]
    if native is None:
        return [] if died else ["mutants: the tool's own report of the run is not in its results"]
    by_name = adapter == "mutmut"
    lines = []
    if by_name and targets:  # a run that mutated beyond its names: mutmut gives no place, so the name tells
        outside = sorted({name for name, status in native if status != "Pending" and not _named(name, targets)})
        if outside:
            lines.append("mutants: run outside the run's targets %s: %s" % (" ".join(targets), ", ".join(outside)))
    if by_name:
        try:
            lines += _mutmut_places(report, Path(results) / "mutmut" / "located.json")
        except (OSError, ValueError, AttributeError, TypeError) as exc:
            lines.append("mutants: mutmut's places of the run cannot be read: %s: %s" % (type(exc).__name__, exc))
    for pattern in (row or {}).get("killed_names", []):
        if not any(status == "Killed" and _pattern(pattern).fullmatch(name.split(" ", 1)[0])
                   for name, status in native):
            lines.append("killed_names: the tool reports no Killed mutant %s" % pattern)
    ours = Counter((_identity(m, by_name), m.get("status")) for m in _mutants(report))
    theirs = Counter(native)
    if died:
        # what the tool's report measured is compared; what it left Pending the run may have measured on the way
        theirs = Counter({key: n for key, n in theirs.items() if key[1] != "Pending"})
        measured = {identity for identity, _ in theirs}
        ours = Counter({key: n for key, n in ours.items() if key[0] in measured})
    # the reclassified (SC-004): Pending for memory or a signal, where the tool says Killed, Timeout or RuntimeError of
    # the same mutant, and only a mutant the row's design names in `reclassified` (the one its sample's fault hits)
    for mutant in _mutants(report):
        if mutant.get("status") != "Pending" or mutant.get("pendingReason") not in ("memory", "signal"):
            continue
        if not any(_pattern(wanted).fullmatch(mutant.get("id") or "") or _on(wanted, _place(mutant))
                   for wanted in (row or {}).get("reclassified", [])):
            continue
        identity = _identity(mutant, by_name)
        native_status = next((status for status in RECLASSIFIED_FROM if theirs[(identity, status)] > 0), None)
        if native_status is not None and ours[(identity, "Pending")] > 0:
            ours[(identity, "Pending")] -= 1
            theirs[(identity, native_status)] -= 1
    ours, theirs = +ours, +theirs
    if ours == theirs:
        return lines
    missing = theirs - ours
    extra = ours - theirs
    if missing:
        lines.append("mutants not in the report as the tool reported them: %s" % ", ".join(
            "%s %s%s" % (place, status, " x%d" % n if n > 1 else "") for (place, status), n in sorted(missing.items())))
    if extra:
        lines.append("mutants in the report the tool did not report so: %s" % ", ".join(
            "%s %s%s" % (place, status, " x%d" % n if n > 1 else "") for (place, status), n in sorted(extra.items())))
    return lines


# -- identity, the runner, versions ---------------------------------------------------------------------------------

def versions(text):
    """The `e2e-version: <tool> <version>` lines of a preparation log, in order, without repeats."""
    seen = []
    for line in (text or "").splitlines():
        if line.startswith(VERSION_MARK):
            value = line[len(VERSION_MARK):].strip()
            if value and value not in seen:
                seen.append(value)
    return seen


def split_known(row, problems):
    """(known, new): the mismatches the row's `known` names word for word (a defect of progon already filed), and
    the others; a named mismatch that did not happen is a new one: the defect is gone or changed, and the
    expectation must say so."""
    named = (row.get("known") or {}).get("mismatches", [])
    known = [p for p in problems if p in named]
    new = [p for p in problems if p not in named]
    new += ["known mismatch not seen (%s): %s" % (row["known"]["reason"], p) for p in named if p not in problems]
    return known, new


def known_evidence(row, report):
    """A mismatch when the row's known defect names evidence that no failed stage of the run shows."""
    evidence = (row.get("known") or {}).get("evidence")
    if not evidence or report is None:
        return []
    texts = [" ".join([s.get("reason") or "", *(s.get("tail") or [])]) for s in report.get("stages", [])
             if s.get("status") == "fail"]
    if any(evidence in text for text in texts):
        return []
    return ["known defect's evidence %r is not in the run's failed stages: another failure" % evidence]


def identity(row, project, run_id, report, state, adapter, source, hosts=None):
    """Mismatches when the run is not the row's, or its runner never started: another run id, project, kind,
    adapter, selection or pinned commit, a state that did not finish, no grant or no stage of the runner."""
    if report is None:
        return []
    meta = report.get("meta") or {}
    problems = []
    if meta.get("run_id") != run_id:
        problems.append("run: the report is of run %s, not %s" % (meta.get("run_id"), run_id))
    if (meta.get("project"), meta.get("kind")) != (project, row["kind"]):
        problems.append("run: expected %s %s, got %s %s" % (project, row["kind"], meta.get("project"), meta.get("kind")))
    if meta.get("adapter") != adapter:
        problems.append("run: expected adapter %s, got %s" % (adapter, meta.get("adapter")))
    if "selection" in row:  # what the adapter made of the row's arguments, written from the design
        if meta.get("selection") != row["selection"]:
            problems.append("run: its selection is %r, not %r" % (meta.get("selection"), row["selection"]))
    else:
        selection = " ".join([meta.get("selection") or "", *(meta.get("targets") or [])]).split()
        try:
            _, narrowing = cli._parse_run_args(row.get("args", []))
        except cli.UsageError as exc:
            problems.append("run: invalid row arguments: %s" % exc)
        else:
            for arg in narrowing:
                if not arg.startswith("-") and arg not in selection:
                    problems.append("run: its selection %r does not name %s" % (meta.get("selection"), arg))
    if source is not None:  # the pinned commit, whole, of the source at the repository root
        head = next((r.get("head") for r in (meta.get("snapshot") or {}).get("repositories", [])
                     if r.get("dest") == "."), None)
        if head != source["commit"]:
            problems.append("run: the snapshot is of %s, not the pinned %s" % (head, source["commit"]))
    if hosts is not None:
        labels = ["vm%d" % n for n in range(1, len(hosts) + 1)]
        if meta.get("vm") not in labels or state.get("vm") != meta.get("vm"):
            problems.append("run: on VM %s (state %s), not one of %s" % (meta.get("vm"), state.get("vm"),
                                                                       ", ".join(labels)))
    if state.get("status") != "finished":
        problems.append("run: its state is %s, not finished" % state.get("status"))
    if not started(report) and not image_refused(row, report):
        problems.append("runner: no grant or no stage of the runner: the run did not reach a VM's runner")
    return problems


def image_refused(row, report):
    """A run its row expects to be refused at stage `image` (`failed_stages` names it) that was: a failed `image`
    stage and no stage of the runner. Its run is the row's; it covers no VM (`started`)."""
    if "image" not in row.get("failed_stages", []):
        return False
    stages = (report or {}).get("stages", [])
    return (any(s.get("name") == "image" and s.get("status") == "fail" for s in stages)
            and not any(s.get("name") in RUNNER_STAGES for s in stages))


def started(report):
    """Whether the run reached a runner on a VM: a grant and a stage the runner writes."""
    meta = (report or {}).get("meta") or {}
    return bool(meta.get("grant_id")) and any(s.get("name") in RUNNER_STAGES for s in (report or {}).get("stages", []))


def reached_vm(report):
    """Whether the run reached a VM, so that a row may follow it there: its runner started, or its image stage ran on
    the grant's VM (a build that failed ends the run before the runner)."""
    meta = (report or {}).get("meta") or {}
    return started(report) or (bool(meta.get("grant_id"))
                               and any(s.get("name") == "image" for s in (report or {}).get("stages", [])))


def vm_coverage(results, hosts):
    """A mismatch per configured VM (vm1, vm2, ...) on which no row's runner started."""
    # a linked row, the waiter of a pair and a builder pinned to the VM with room for its pair ran alone on one VM
    # (`host`): its `vm` is of that one host, never of the pool
    ran = {((r["report"] or {}).get("meta") or {}).get("vm") for r in results
           if started(r["report"]) and not r.get("linked") and not r.get("waiter") and not r.get("host")}
    return ["vm%d (%s): no row of the set ran on it" % (number, host)
            for number, host in enumerate(hosts, 1) if "vm%d" % number not in ran]


# -- images ---------------------------------------------------------------------------------------------------------

def _registry(reference):
    """(registry, repository, tag) of an image reference with a tag; None when it has a digest already."""
    if "@sha256:" in reference:
        return None
    name, _, tag = reference.rpartition(":") if ":" in reference.rsplit("/", 1)[-1] else (reference, None, "latest")
    first = name.split("/", 1)[0]
    if "." in first or ":" in first or first == "localhost":
        registry, repository = first, name.split("/", 1)[1]
    else:
        registry, repository = "registry-1.docker.io", name if "/" in name else "library/" + name
    return registry, repository, tag


MANIFEST_TYPES = ", ".join(["application/vnd.oci.image.index.v1+json",
                            "application/vnd.docker.distribution.manifest.list.v2+json",
                            "application/vnd.oci.image.manifest.v1+json",
                            "application/vnd.docker.distribution.manifest.v2+json"])


def resolve_digest(reference, opener=urllib.request.urlopen):
    """The digest the registry serves now for `reference` (`name:tag`), asked the way the registry API v2 says
    (an anonymous token when the registry asks for one). SetError when it cannot be told."""
    parts = _registry(reference)
    if parts is None:
        return reference.split("@", 1)[1]
    registry, repository, tag = parts
    url = "https://%s/v2/%s/manifests/%s" % (registry, repository, tag)
    headers = {"Accept": MANIFEST_TYPES}
    for _ in range(2):
        request = urllib.request.Request(url, method="HEAD", headers=headers)
        try:
            with opener(request, timeout=30) as response:
                digest = response.headers.get("Docker-Content-Digest")
                if digest:
                    return digest
                raise SetError("%s: the registry named no digest" % reference)
        except urllib.error.HTTPError as exc:
            challenge = exc.headers.get("WWW-Authenticate", "") if exc.code == 401 else ""
            fields = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
            if not fields.get("realm") or "Authorization" in headers:
                raise SetError("%s: the registry answered %d" % (reference, exc.code)) from None
            token_url = "%s?service=%s&scope=%s" % (fields["realm"], fields.get("service", ""),
                                                    fields.get("scope", "repository:%s:pull" % repository))
            with opener(urllib.request.Request(token_url), timeout=30) as response:
                token = json.loads(response.read().decode()).get("token")
            headers = dict(headers, Authorization="Bearer %s" % token)
        except (urllib.error.URLError, OSError) as exc:
            raise SetError("%s: cannot ask its registry for the current digest: %s" % (reference, exc)) from None
    raise SetError("%s: the registry refused the token" % reference)


IMAGE_LINE = re.compile(r'^(\s*image\s*=\s*)"([^"]+)"', re.M)
ROOT_LINE = re.compile(r'^(\s*root\s*=\s*)"([^"]+)"', re.M)


def pin_images(profile, target, resolve=resolve_digest):
    """A copy of `profile` in `target` whose images are pinned to the digest their tags have now, and whose `root`
    is absolute (so the copy works from elsewhere); [(image, digest)] it pinned. A cached `:latest` on a VM is thus
    never what a run uses after a newer one is out."""
    text = Path(profile).read_text()
    pinned = []

    def image(match):
        reference = match.group(2)
        digest = resolve(reference)
        pinned.append((reference, digest))
        name = reference.split("@", 1)[0]
        name = name.rsplit(":", 1)[0] if ":" in name.rsplit("/", 1)[-1] else name
        return '%s"%s@%s"' % (match.group(1), name, digest)

    def root(match):
        return '%s"%s"' % (match.group(1), (Path(profile).parent / match.group(2)).resolve())

    text = IMAGE_LINE.sub(image, text)
    text = ROOT_LINE.sub(root, text) if ROOT_LINE.search(text) else text
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    return pinned


# -- output ---------------------------------------------------------------------------------------------------------

def expected_text(row):
    parts = [row["verdict"]]
    parts += ["%s %d" % (k, row[k]) for k in ("passed", "failed", "skipped") if k in row]
    if "min_passed" in row:
        parts.append("passed >= %d" % row["min_passed"])
    return ", ".join(parts)


def got_text(report, label):
    if report is None:
        return "no report"
    got = counts(report)
    text = "%s, passed %d, failed %d, skipped %d" % (label, got["passed"], got["failed"], got["skipped"])
    mutants = _mutants(report)
    if mutants:
        numbers = Counter(m.get("status") for m in mutants)
        text += ", mutants " + ", ".join("%d %s" % (numbers[s], s) for s in STATUSES if numbers[s])
    return text


def row_lines(r):
    """One row of the table: `project · kind · expected · got · versions`, its mismatches, its known ones, its run
    (id, VM, images)."""
    row = r["row"]
    meta = (r["report"] or {}).get("meta") or {}
    known = r.get("known") or []
    lines = ["%s %s%s · expected %s · got %s · versions %s" % (
        "FAIL" if r["problems"] else "KNOWN" if known else "ok  ", result_name(r),
        " " + r["label"] if r.get("label") else "", expected_text(row),
        got_text(r["report"], summary_label(r["summary"])), "; ".join(r["versions"]) or "none")]
    lines += ["       %s" % p for p in r["problems"]]
    if known:
        lines.append("       known (%s):" % row["known"]["reason"])
        lines += ["         %s" % p for p in known]
    vm = r.get("vm") or meta.get("vm")
    lines.append("       run %s%s%s" % (r["run_id"], " on %s" % vm if vm else "",
                                       "; images " + ", ".join("%s@%s" % i for i in r.get("images", []))
                                       if r.get("images") else ""))
    return lines


def result_name(r):
    """`project · kind args[ #step]`: the row a result is of, as the table and the JUnit names say it."""
    row = r["row"]
    return "%s · %s%s%s" % (r["project"], row["kind"], (" " + " ".join(row["args"])) if row.get("args") else "",
                            " #" + row["step"] if row.get("step") else "")


def table(results):
    """Every row of the table (row_lines)."""
    return [line for r in results for line in row_lines(r)]


XML_UNFIT_RE = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def xml_text(text):
    """`text` with each character XML 1.0 cannot hold (a terminal's escape in a tool's output) shown as `\\xNN`
    (`\\uNNNN`), so the JUnit XML stays well-formed."""
    return XML_UNFIT_RE.sub(lambda m: "\\x%02x" % ord(m.group()) if ord(m.group()) < 0x100
                            else "\\u%04x" % ord(m.group()), text)


def junit(results, set_problems):
    """The results as JUnit XML: one testcase per result (named by its run id too when another is named alike), a
    failure with its mismatches; the known mismatches of a row that matches otherwise in its system-out; the set's
    own problems (a VM no row ran on) one testcase more."""
    suite = ElementTree.Element("testsuite", name="e2e", tests=str(len(results) + (1 if set_problems else 0)),
                                failures=str(sum(1 for r in results if r["problems"]) + (1 if set_problems else 0)),
                                errors="0", skipped="0")
    names = [(r["project"], result_name(r).split(" · ", 1)[1] + (" " + r["label"] if r.get("label") else ""))
             for r in results]
    for r, (project, name) in zip(results, names):
        if names.count((project, name)) > 1 and r["run_id"]:  # two rows alike (a selection may hold them): the run
            name += " [%s]" % r["run_id"]                     # tells them apart
        case = ElementTree.SubElement(suite, "testcase", classname=xml_text(project), name=xml_text(name))
        lines = xml_text("\n".join(row_lines(r)))
        if r["problems"]:
            ElementTree.SubElement(case, "failure", message=xml_text(r["problems"][0])).text = lines
        else:
            ElementTree.SubElement(case, "system-out").text = lines
    if set_problems:
        case = ElementTree.SubElement(suite, "testcase", classname="e2e", name="vm coverage")
        failure = ElementTree.SubElement(case, "failure", message=xml_text(set_problems[0]))
        failure.text = xml_text("\n".join(set_problems))
    return ElementTree.tostring(suite, encoding="unicode", xml_declaration=True) + "\n"


def shown_path(path):
    """`path` from the current directory when it is under it (`e2e/.work/table.txt` from the repository root), else
    whole."""
    try:
        return str(Path(path).resolve().relative_to(Path.cwd().resolve()))
    except ValueError:
        return str(path)


class _Files:
    """The files of one set in e2e/.work/ (`tag`: `-vm<N>` with --each-vm, `-also-root`): the summaries of `progon
    wait` (wait.log), the whole table (table.txt), each run started with its row (runs.txt), the results as JUnit XML
    (junit.xml)."""

    def __init__(self, work, tag=""):
        self.work = Path(work)
        self.log, self.table, self.runs, self.junit = (self.work / ("%s%s.%s" % (name, tag, ext)) for name, ext in
                                                       (("wait", "log"), ("table", "txt"), ("runs", "txt"),
                                                        ("junit", "xml")))
        self.unwritten = {}  # a file that could not be written: why
        try:
            self.work.mkdir(parents=True, exist_ok=True)
            self.runs.write_text("", encoding="utf-8")
        except OSError as error:
            self.unwritten[self.runs] = str(error)
        for path in (self.table, self.junit, self.log):  # an earlier set's: a set that stops early leaves none
            try:
                path.unlink(missing_ok=True)
            except OSError as error:
                self.unwritten[path] = str(error)

    def write(self, path, text, append=False):
        """`path` written whole (`append`: after what it holds); one that cannot be (a full disk) is kept with the
        reason for the final lines."""
        try:
            with path.open("a" if append else "w", encoding="utf-8") as handle:
                handle.write(text)
        except OSError as error:
            self.unwritten[path] = str(error)

    def started(self, run_id, project, row, label=""):
        """A run started: `<run id> <project kind args>[ <label>]` on its own line of runs.txt, as it starts. A write
        that fails (a full disk) does not stop the set, whose runs are going and are cancelled or awaited as ever:
        the reason is kept for the final line, and the table names every run."""
        if self.runs in self.unwritten:
            return
        try:
            with self.runs.open("a", encoding="utf-8") as handle:
                handle.write("%s %s%s\n" % (run_id, row_key(project, row), " " + label if label else ""))
        except OSError as error:
            self.unwritten[self.runs] = str(error)


# -- running --------------------------------------------------------------------------------------------------------

def _git(*argv):
    subprocess.run(["git", *argv], check=True, capture_output=True, text=True)


def prepare_source(project, source):
    """An external repository at its pinned commit in e2e/.work/<project>, its profile's root."""
    target = E2E / ".work" / project
    if not (target / ".git").is_dir():
        target.parent.mkdir(parents=True, exist_ok=True)
        _git("clone", "--quiet", source["url"], str(target))
    subprocess.run(["git", "-C", str(target), "fetch", "--quiet", "origin", source["commit"]], capture_output=True)
    _git("-C", str(target), "checkout", "--quiet", "--force", "--detach", source["commit"])
    _git("-C", str(target), "clean", "-qfdx")


def prepare_workspace(project, workspace, profile=None):
    """A git repository in e2e/.work/<project>: the files of `copy` committed as its base on `main`, then line `line`
    of `file` replaced by `text` in the working tree: the one change a `--since HEAD` row and a row without arguments
    (the diff since the fork point of main, the base) select.

    With `nonce` the repository is the row's scenario tree: the profile and the image folders beside it
    (`.progon/<project>.toml`, `.progon/images/`) are committed in it too, the folder `nonce` names with a file of
    its own, new each time, so the image's key is one no VM has. Returns the profile in the tree (the row runs it in
    place: image folders are read beside the profile, from git), else None.

    `modes` gives files of the tree their access mode before the commit: git keeps only whether a file is
    executable, and the client takes a folder's modes from the working tree.

    `unique` is a file of UNIQUE_BYTES the tree gets, made from a new nonce each time: contents no VM has seen, so a
    run of the set starts cold on a VM's source store whatever earlier sets left there. `unique_files` ({dir, count})
    is `count` files of UNIQUE_FILE_BYTES each in `dir` (`f00000.bin`, ...), each its own new content the same way:
    a tree of many contents no VM's store holds."""
    target = E2E / ".work" / project
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(REPO / workspace["copy"], target, ignore=shutil.ignore_patterns("__pycache__", "node_modules",
                                                                                     "bin", "obj"))
    scenario = None
    if "nonce" in workspace:
        scenario = target / ".progon" / Path(profile).name
        scenario.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(profile, scenario)
        shutil.copytree(Path(profile).parent / "images", scenario.parent / "images")
        folder = scenario.parent / "images" / workspace["nonce"]
        if not folder.is_dir():
            raise SetError("%s: workspace.nonce names no image folder %s" % (project, folder))
        (folder / NONCE_FILE).write_text(uuid.uuid4().hex + "\n")
    if "unique" in workspace:
        unique = target / workspace["unique"]
        unique.parent.mkdir(parents=True, exist_ok=True)
        seed, blocks = uuid.uuid4().hex.encode(), []
        while len(blocks) * 32 < UNIQUE_BYTES:
            blocks.append(hashlib.sha256(seed + b"%d" % len(blocks)).digest())
        unique.write_bytes(b"".join(blocks)[:UNIQUE_BYTES])
    if "unique_files" in workspace:
        folder = target / workspace["unique_files"]["dir"]
        folder.mkdir(parents=True, exist_ok=True)
        seed = uuid.uuid4().hex.encode()
        for number in range(workspace["unique_files"]["count"]):
            blocks = [hashlib.sha256(seed + b"%d.%d" % (number, block)).digest()
                      for block in range(-(-UNIQUE_FILE_BYTES // 32))]
            (folder / ("f%05d.bin" % number)).write_bytes(b"".join(blocks)[:UNIQUE_FILE_BYTES])
    for path, mode in sorted((workspace.get("modes") or {}).items()):
        if not (target / path).is_file() or (target / path).is_symlink():
            raise SetError("%s: workspace.modes names no file %s of the tree" % (project, path))
        os.chmod(target / path, int(mode, 8))
    _git("-C", str(target), "init", "--quiet", "--initial-branch=main")  # the base of a row's default diff
    _git("-C", str(target), "add", "-A")
    _git("-C", str(target), "-c", "user.name=e2e", "-c", "user.email=e2e@example.com", "commit", "--quiet", "-m",
         "base")
    if "file" not in workspace:
        return scenario
    path = target / workspace["file"]
    lines = path.read_text().splitlines(keepends=True)
    if not 1 <= workspace["line"] <= len(lines):
        raise SetError("%s: workspace line %d is not in %s" % (project, workspace["line"], workspace["file"]))
    lines[workspace["line"] - 1] = workspace["text"] + "\n"
    path.write_text("".join(lines))
    return scenario


def apply_edits(project, row):
    """A step's `edit` in the project's scenario tree (e2e/.work/<project>), in order: a file written whole, removed,
    renamed, made executable or not, or made a link; then all committed, so the step runs on the tree those edits
    make. SetError for an edit that changes nothing (the step would build what the one before it did) or that names
    a path the tree does not have (or, for `to`, has already)."""
    target = E2E / ".work" / project
    for edit in row["edit"]:
        path = target / edit["file"]

        def refuse(why):
            raise SetError("%s: its edit of %s %s" % (row_key(project, row), edit["file"], why))
        if "text" in edit:
            text = edit["text"].replace(NONCE_MARK, SET_NONCE)
            if path.is_file() and not path.is_symlink() and path.read_text() == text:
                refuse("changes nothing")
            if path.is_symlink():
                path.unlink()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        elif "remove" in edit:
            if not path.is_symlink() and not path.is_file():
                refuse("removes a file the tree does not have")
            path.unlink()
        elif "to" in edit:
            renamed = target / edit["to"]
            if not os.path.lexists(path):
                refuse("renames a path the tree does not have")
            if os.path.lexists(renamed):
                refuse("renames it to %s, which the tree has" % edit["to"])
            renamed.parent.mkdir(parents=True, exist_ok=True)
            path.rename(renamed)
        elif "executable" in edit:
            if not path.is_file() or path.is_symlink():
                refuse("changes the mode of a file the tree does not have")
            mode = path.stat().st_mode & 0o7777
            changed = mode | 0o111 if edit["executable"] else mode & ~0o111
            if changed == mode:
                refuse("changes nothing")
            os.chmod(path, changed)
        else:
            if path.is_symlink() and os.readlink(path) == edit["target"]:
                refuse("changes nothing")
            if os.path.lexists(path):
                path.unlink()
            path.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(edit["target"], path)
    _git("-C", str(target), "add", "-A")
    _git("-C", str(target), "-c", "user.name=e2e", "-c", "user.email=e2e@example.com", "commit", "--quiet", "-m",
         "step: %s" % row_key(project, row))


def refusal(row, env):
    """Why the row cannot run in `env`, or None: a row on `root = "source"` needs the root SOURCE_ROOT_VARIABLE names."""
    if row.get("root") == "source" and not (env or {}).get(SOURCE_ROOT_VARIABLE):
        return ('refused: root = "source" runs on the VM root %s names (a root whose server.toml enables the source '
                'store), and it is not set' % SOURCE_ROOT_VARIABLE)
    return None


def row_environment(row, env):
    """`env` with the row's own: its `env` table, and PROGON_VM_ROOT for `root = "source"`."""
    env = dict(env, **row.get("env", {}))
    if row.get("root") == "source":
        env["PROGON_VM_ROOT"] = env[SOURCE_ROOT_VARIABLE]
    return env


def _run_options_end(args):
    return args.index("--") if "--" in args else len(args)


def start(project, row, profile, env, run=subprocess.run, quota_wait=QUOTA_WAIT, extra=()):
    """Start one row in the background (its own profile file, never a search) in its environment (row_environment);
    its run id. `extra`: run options added after the row's own, before any argument separator (`--top-root`'s
    `--cpu`). SetError when progon does not start it, or the row cannot run here (refusal)."""
    why = refusal(row, env)
    if why is not None:
        raise SetError("%s: %s" % (row_key(project, row), why))
    env = row_environment(row, env)
    args = row.get("args", [])
    end = _run_options_end(args)
    argv = [sys.executable, str(PROGON), project, row["kind"], "--profile", str(profile), "--background", "--keep",
            "--quota-wait", str(quota_wait), "--fresh", *args[:end], *extra, *args[end:]]
    # --fresh: no row reuses a tool's incremental state of an earlier run (of the set, or of rows started with it)
    result = run(argv, env=env, cwd=str(REPO), capture_output=True, text=True)
    for line in (result.stdout or "").splitlines():
        match = STARTED.match(line.strip())
        if match:
            return match.group(1)
    raise SetError("%s %s did not start (exit %d): %s\n%s" % (
        project, row["kind"], result.returncode, " ".join(shlex.quote(a) for a in argv[1:]),
        ((result.stdout or "") + (result.stderr or "")).strip()))


def _read_report(path):
    """report.json of the shape the comparison reads (client/docs/model.md); ValueError, naming the field, for
    another."""
    report = model.read_report(path)

    def need(condition, what):
        if not condition:
            raise ValueError("not a report of the shape client/docs/model.md gives: %s" % what)

    need(isinstance(report, dict) and isinstance(report.get("meta"), dict), "meta")
    need(isinstance(report.get("stages"), list), "stages")
    for index, stage in enumerate(report["stages"]):
        need(isinstance(stage, dict) and isinstance(stage.get("name"), str) and isinstance(stage.get("status"), str),
             "stages[%d]: name, status" % index)
    need(isinstance(report.get("results"), dict) and isinstance(report["results"].get("tests"), list), "results.tests")
    for index, test in enumerate(report["results"]["tests"]):
        need(isinstance(test, dict) and isinstance(test.get("name"), str) and isinstance(test.get("status"), str)
             and isinstance(test.get("suite"), list), "results.tests[%d]: name, status, suite" % index)
    if report.get("mutation") is not None:
        need(isinstance(report["mutation"], dict) and isinstance(report["mutation"].get("mutants"), list),
             "mutation.mutants")
        for index, mutant in enumerate(report["mutation"]["mutants"]):
            start = ((mutant.get("location") or {}).get("start") or {}) if isinstance(mutant, dict) else {}
            line = start.get("line") if isinstance(start, dict) else None
            need(isinstance(mutant, dict) and isinstance(mutant.get("status"), str) and isinstance(mutant.get("file"), str)
                 and isinstance(line, int) and not isinstance(line, bool),
                 "mutation.mutants[%d]: status, file, location.start.line (a whole number)" % index)
    return report


def _run_files(run_dir):
    """(report, summary, versions, state, unreadable) of a run directory: report.json of the shape the comparison
    reads or None, summary.txt, the versions its preparation printed, state.json or {}, and a mismatch line per file
    that cannot be read."""
    unreadable = []

    def read(name, reader, default):
        try:
            return reader(run_dir / name) if (run_dir / name).is_file() else default
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            unreadable.append("run: %s cannot be read: %s: %s" % (run_dir / name, type(exc).__name__, exc))
            return default

    report = read("report.json", _read_report, None)
    summary = read("summary.txt", _read, "")
    found = versions(read("results/progon/preparation.log", lambda p: p.read_text(errors="replace"), ""))
    try:
        state = store.read_state(run_dir)
        if not isinstance(state, dict):
            raise ValueError("not an object but %s" % type(state).__name__)
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        unreadable.append("run: %s cannot be read: %s: %s" % (run_dir / "state.json", type(exc).__name__, exc))
        state = {}
    return report, summary, found, state, unreadable


def collect(runs_dir, project, row, run_id, adapter, source=None, hosts=None, show=None, followed=None,
            followed_token=None):
    """The row's result; a file of the run that cannot be read is a mismatch of this row, not of the set. `show`
    runs `progon show <run> --build-log` (shown_build_log); `followed` is the report of the run the row follows,
    `followed_token` that run's build attempt (its result's `attempt_token`)."""
    run_dir = Path(runs_dir) / run_id
    report, summary, found, state, unreadable = _run_files(run_dir)
    shown = shown_build_log(row, run_id, show)
    token, token_problems = compare_attempt_token(row, summary, shown)
    problems = (unreadable + identity(row, project, run_id, report, state, adapter, source, hosts)
                + compare(row, report, state.get("exit"), summary, found)
                + compare_console(row, run_dir / "results")
                + (compare_native(adapter, report, run_dir / "results", row) if report is not None else [])
                + compare_native_plan(adapter, report, run_dir / "results", row)
                + compare_images(row, report) + compare_run_image(row, report)
                + compare_image_ids(row, report, followed)
                + compare_build_log(row, shown) + token_problems + compare_new_attempt(row, token, followed_token)
                + compare_upload(row, state))
    known, problems = split_known(row, problems)
    problems += known_evidence(row, report) if known else []
    return {"project": project, "row": row, "run_id": run_id, "report": report, "summary": summary,
            "versions": found, "problems": problems, "known": known, "attempt_token": token,
            "vm": vm_shown(report, state, hosts), "shown": shown}


def compare_upload(row, state):
    """The row's `upload` against the `upload` of the run's state.json: `via`, `reason`, `code` and `manifest_files`
    as written, `sent_files` and `sent_bytes` as a count or within { min, max }. On `root = "source"` a run that found
    no source store says so first: the root is not one that enables it."""
    wanted = row.get("upload")
    if wanted is None:
        return []
    got = state.get("upload")
    if not isinstance(got, dict):
        return ["upload: expected %s, the run recorded none" % json.dumps(wanted, sort_keys=True)]
    problems = []
    if row.get("root") == "source" and got.get("reason") == "no_feature":
        problems.append('upload: the root %s names offered no source store: enable it in that root\'s server.toml '
                        '(e2e/README.md, "The source store rows")' % SOURCE_ROOT_VARIABLE)
    for key in ("via", "reason", "code"):
        if key in wanted and got.get(key) != wanted[key]:
            problems.append("upload.%s: expected %s, got %s" % (key, json.dumps(wanted[key]), json.dumps(got.get(key))))
    for key in ("manifest_files", "sent_files", "sent_bytes"):
        if key not in wanted:
            continue
        value = got.get(key)
        # a count only: true is not 1, and a text is no count at all
        if not _count(value) or not _bounded(value, wanted[key]):
            problems.append("upload.%s: expected %s, got %s" % (key, json.dumps(wanted[key], sort_keys=True),
                                                                json.dumps(value)))
    return problems


def vm_shown(report, state, hosts):
    """The VM a run ran on as a line shows it: its label (`vm2`, of its state, else of its report) and the host the
    label names among those the run was started with (`vm1 (u@h2)` for a run started on one VM alone); None when
    neither says."""
    label = (state.get("vm") if isinstance(state, dict) else None) or ((report or {}).get("meta") or {}).get("vm")
    if not isinstance(label, str) or not label:
        return None
    number = int(label[2:]) if re.fullmatch(r"vm\d+", label) else 0
    return "%s (%s)" % (label, hosts[number - 1]) if hosts and 1 <= number <= len(hosts) else label


def _ended(runs_dir, run_id):
    """Whether the run no longer holds a place among the rows going: finished, its supervisor gone, or its state
    unreadable (`collect` makes that the row's mismatch)."""
    try:
        state = store.settled_state(Path(runs_dir) / run_id)
    except (OSError, ValueError, AttributeError, TypeError):
        return True
    if not isinstance(state, dict):
        return True
    return state.get("status") == "finished" or not store.run_alive(state)


def _finished(runs_dir, run_id):
    """Whether the run has finished (its state says so): its files are final, so its row can be compared now."""
    try:
        state = store.settled_state(Path(runs_dir) / run_id)
    except (OSError, ValueError, AttributeError, TypeError):
        return False
    return isinstance(state, dict) and state.get("status") == "finished"


class _Progress:
    """What the set prints while it goes: every PROGRESS_SECONDS one line, the rows done of the set's and the
    mismatches among them. A row is compared once its run has finished (`watch`, read every ENDED_POLL_SECONDS at
    most), and that result is the one the table takes (`take`); a pair row, a row whose run ended without finishing
    and a linked row that did not start are counted as their step is collected (`count`)."""

    def __init__(self, total, out, runs_dir, clock=time.monotonic, finished=_finished, every=PROGRESS_SECONDS):
        self.total, self.out, self.runs_dir, self.clock, self.finished, self.every = (total, out, runs_dir, clock,
                                                                                      finished, every)
        self.begun = self.printed = clock()
        self.polled = None
        self.pending, self.cache = {}, {}
        self.done = self.mismatched = 0

    def watch(self, run_id, compare_row):
        """A started row whose run is compared by `compare_row()` once it has finished."""
        self.pending[run_id] = compare_row

    def count(self, results):
        """One row done, of these results (a pair's builder and waiter are one row)."""
        self.done += 1
        self.mismatched += 1 if any(r["problems"] for r in results) else 0

    def take(self, run_id):
        """The result of a run compared on the way, or None; either way the run is no longer watched: the step that
        collects it now owns it, and a later poll must not compare or count it again."""
        self.pending.pop(run_id, None)
        return self.cache.pop(run_id, None)

    def poll(self, compare=True):
        """Compare the runs now finished and print the line when it is time. `compare` false while rows start or a
        pair's builder is watched: a comparison (a build log shown, a mutation report read) must delay neither the
        step's `progon wait`, which runs beside the comparisons, nor a waiter's start."""
        now = self.clock()
        if compare and (self.polled is None or now - self.polled >= ENDED_POLL_SECONDS):
            self.polled = now
            for run_id in [r for r in self.pending if self.finished(self.runs_dir, r)]:
                result = self.pending.pop(run_id)()
                self.cache[run_id] = result
                self.count([result])
        if now - self.printed >= self.every:
            self.printed = now
            self.out("e2e: %d of %d row(s) done, %d mismatch so far (%d min)"
                     % (self.done, self.total, self.mismatched, (now - self.begun) // 60))


def say(line):
    """One line to stdout at once: a progress line must reach a pipe or a file while the set runs, not at its end."""
    print(line, flush=True)


def run_set(rows, config, env, run=subprocess.run, out=say, whole=True, work=None, tag="",
            resolve=resolve_digest, parallel=PARALLEL, sleep=time.sleep, ended=_ended, clock=time.monotonic,
            room=None):
    """Start every row, at most `parallel` runs at once, one `progon wait` for all (and one more for a pair that
    runs again), compare; the exit code of the set. The whole set must also have run on every configured VM; a
    selection need not. What it prints: a line as it starts, a progress line now and then (_Progress), a line for
    a pair that runs again, the rows that do not match and the count; the whole table, the runs and the summaries go
    to the files of e2e/.work/ (_Files, `tag` in their names). `room(prepared, hosts, left)`: the VM with room for
    both runs of a pair (pair_room), None for no such VM now."""
    if parallel < 2 and any(row.get("pair") for _, row, *_ in rows):
        raise SetError("a pair row needs --parallel 2 or more")
    work = Path(work or E2E / ".work")
    prepared = _prepare(rows, work, resolve)
    first = [p for p in prepared if "same_vm_as" not in p[1]]
    linked = [p for p in prepared if "same_vm_as" in p[1]]
    files = _Files(work, tag)
    out("e2e: %d row(s), VM root %s, VMs %s, at most %d going at once; runs in %s"
        % (len(prepared), config.root, " ".join(config.hosts), parallel, shown_path(files.runs)))
    show = _build_log_shower(run, env)
    progress = _Progress(len(prepared), out, config.runs_dir, clock)
    nonces = {project: workspace["nonce"] for project, _, _, workspace, _ in rows
              if workspace is not None and "nonce" in workspace}
    step = _Step(config, env, run, out, files, parallel, sleep, ended, clock, show, progress, room, nonces)
    refused = [_refused(p, refusal(p[1], env)) for p in first if refusal(p[1], env)]
    results = step.run([(p, env, config.hosts) for p in first if not refusal(p[1], env)], {}, False) if any(
        not refusal(p[1], env) for p in first) else []
    for result in refused:
        progress.count([result])
    results += refused
    if linked:
        results += _run_linked(linked, results, config, step)
    return _report_set(results, config, out, whole, files)


def run_group(rows, config, env, run=subprocess.run, out=say, work=None, resolve=resolve_digest):
    """Run the three group acceptance rows with one foreground command and check each ordinary run."""
    by_key = {row_key(project, row): (project, row, source, workspace, profile)
              for project, row, source, workspace, profile in rows}
    work = Path(work or E2E / ".work")
    prepared = _prepare([by_key[key] for key in GROUP_ROWS], work, resolve)
    files = _Files(work, "-group")
    argv = [sys.executable, str(PROGON), "--group", "--quota-wait", str(QUOTA_WAIT)]
    for project, row, _, _, (profile, _) in prepared:
        argv.extend(["--part", project, row["kind"], "--profile", str(profile), "--keep", *row.get("args", [])])
    out("e2e: one group of %d rows on VM root %s" % (len(prepared), config.root))
    finished = run(argv, env=env, cwd=str(REPO), capture_output=True, text=True)
    log = finished.stdout + finished.stderr
    files.write(files.log, log)
    match = re.search(r"^started group (\S+):", finished.stdout, re.MULTILINE)
    if not match:
        raise SetError("the group did not start (exit %d): %s" % (finished.returncode, log.strip()))
    group_id = match[1]
    status = run([sys.executable, str(PROGON), "status", group_id, "--json"], env=env, cwd=str(REPO),
                 capture_output=True, text=True)
    if status.returncode:
        raise SetError("status of %s: %s" % (group_id, status.stdout + status.stderr))
    parts = json.loads(status.stdout)["parts"]
    actual = [(part["project"], part["kind"]) for part in parts]
    expected = [(project, row["kind"]) for project, row, *_ in prepared]
    if actual != expected or len({part["run_id"] for part in parts}) != len(expected):
        raise SetError("%s: expected one run for each of %s, got %s" % (group_id, expected, actual))
    show = _build_log_shower(run, env)
    results = [_collect_row((project, row, part["run_id"], adapter, source, images), config.hosts, config, show, {})
               for part, (project, row, adapter, source, (_, images)) in zip(parts, prepared)]
    files.write(files.runs, "\n".join("%s %s" % (part["run_id"], key) for part, key in zip(parts, GROUP_ROWS)) + "\n")
    if finished.returncode != 1:
        results[0]["problems"].append("group: expected exit 1, got %d" % finished.returncode)
    for part, result in zip(parts, results):
        if not any(part["run_id"] in line and " passed, " in line and " failed" in line for line in log.splitlines()):
            result["problems"].append("group: no counter line for %s" % part["run_id"])
    return _report_set(results, config, out, False, files)


def _progon_wait(ids, env, run, files, append, sleep, progress, runs_dir, ended):
    """`progon wait` for the runs of `ids` as soon as they have started: besides waiting, it releases a grant a run
    left unreleased, which another run's quota wait may need. It runs in a thread, started before anything else,
    while this one reads the progress every ENDED_POLL_SECONDS until the runs have ended (`ended`) or the wait has
    returned. Its summaries are kept and then go to wait.log (`append`: after an earlier step's), which, like any
    file of the set, may fail to be written without stopping anything; what the wait raised is raised here."""
    outcome = []

    def wait():
        try:
            outcome.append(run([sys.executable, str(PROGON), "wait", *ids], env=env, cwd=str(REPO),
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace"))
        except BaseException as error:  # noqa: B036  (handed to the thread that waits for it)
            outcome.append(error)
    waiter = threading.Thread(target=wait, name="progon-wait", daemon=True)
    waiter.start()
    try:
        progress.poll()
        while waiter.is_alive() and not all(ended(runs_dir, run_id) for run_id in ids):
            sleep(ENDED_POLL_SECONDS)
            progress.poll()
    except (KeyboardInterrupt, SystemExit):
        # stopped by hand: at once; the runs go on in the background, and so does the wait (a thread of its own
        # with its own process), which still releases what a run leaves unreleased
        raise
    except BaseException:
        waiter.join()  # a comparison that raised still lets the wait end: its runs are not left behind
        raise
    waiter.join()
    if isinstance(outcome[0], BaseException):
        raise outcome[0]
    files.write(files.log, outcome[0].stdout or "", append)


def _collect_row(started, hosts, config, show, by_key):
    """The result of one started row (`collect`), with the images it ran; `by_key` the results of the earlier steps,
    by row, of which the row's `same_vm_as` is the run it follows."""
    project, row, run_id, adapter, source, images = started[:6]
    followed = by_key.get(row.get("same_vm_as")) or {}
    result = collect(config.runs_dir, project, row, run_id, adapter, source, hosts, show, followed.get("report"),
                     followed.get("attempt_token"))
    result["images"] = images
    return result


def _build_log_shower(run, env):
    """show(run_id) -> (exit code, output) of `progon show <run> --build-log`, for shown_build_log."""
    def show(run_id):
        result = run([sys.executable, str(PROGON), "show", run_id, "--build-log"], env=env, cwd=str(REPO),
                     capture_output=True, text=True)
        return result.returncode, (result.stdout or "") + (result.stderr or "")
    return show


def _collect_started(started_rows, waiters, config, show, by_key, alone=False, progress=None):
    """The results of the started rows of one step (each with the VMs it was started on), a pair's waiter after its
    builder; `by_key` the results of the earlier steps, by row, of which each row's `same_vm_as` is the run it
    follows. `alone`: each row was started alone on its one VM, which its result keeps (`host`), as does a pair's
    builder pinned to the VM with room for its pair. A row `progress` compared on the way is not compared again; the
    others are counted there now, but for a pair, which _Step.rearrange counts once it is settled."""
    results = []
    for started in started_rows:
        project, row, run_id, adapter, source, images, hosts, pinned = started
        result = progress.take(run_id) if progress else None
        on_the_way = result is not None
        if result is None:
            result = _collect_row(started, hosts, config, show, by_key)
        if alone or pinned is not None:  # started alone on a VM: a run that follows it goes there
            result["host"] = hosts[0]
        mine = [result]
        if row.get("pair"):
            followed = by_key.get(row.get("same_vm_as")) or {}
            mine += _pair_result(result, waiters.outcome[run_id], adapter, source, config, show, followed)
        if progress and not on_the_way and not row.get("pair"):
            progress.count(mine)
        results += mine
    return results


def _pair_result(builder, outcome, adapter, source, config, show, followed):
    """[the waiter's result] of a pair row, or [] with the builder's mismatch when the waiter never started. The
    waiter is compared with the row (its `images` and `same_image_ids` are the builder's), and with the builder:
    unless the row expects the image stage to fail, the folder seen building `built` there and `waited` here, one
    image id per folder; with `attempt_token`, the build attempt of the builder (the waiter joined it). A waiter that
    did not wait for the builder's build (`waited`) is compared with the row alone: the pair was not arranged
    (NOT_ARRANGED), which says nothing of joining a build (the result's `waited` False); one whose report and build
    log cannot tell is a mismatch (UNTOLD, `waited` None) and is still compared with the builder. `followed`: the
    result of the run the row follows, or {}."""
    folder, where, waiter_id = outcome
    if waiter_id is None:
        builder["problems"].append("pair: the run never was seen building its image: %s; its waiter was not started"
                                   % where)
        return []
    project, row = builder["project"], builder["row"]
    as_waiter = {k: v for k, v in row.items() if k not in ("images", "same_image_ids")}
    waiter = collect(config.runs_dir, project, as_waiter, waiter_id, adapter, source, [where], show,
                     followed.get("report"), followed.get("attempt_token"))
    waiter.update(row=row, images=builder["images"], waiter=True, same_row=True, label="(waiter)",
                  waited=waited(waiter["report"], lambda: waiter["shown"] if waiter["shown"] is not None or show is None
                                else show(waiter_id), Path(config.runs_dir) / waiter_id))
    if waiter["waited"] is False:
        waiter["problems"].append(NOT_ARRANGED)
        return [waiter]
    if waiter["waited"] is None:
        waiter["problems"].append(UNTOLD)
    if "image" not in row.get("failed_stages", []):
        waiter["problems"] += compare_two_roots(folder, builder["report"], waiter["report"], "pair")
    mine, theirs = waiter["attempt_token"], builder["attempt_token"]
    if mine is not None and theirs is not None and mine != theirs:
        waiter["problems"].append("pair: the waiter's build attempt %s is not the builder's %s: it did not join the "
                                  "builder's build" % (mine, theirs))
    return [waiter]


def waited(report, shown_log, run_dir=None):
    """Whether a pair's waiter waited for another run's build of a key: a folder of its image stage `waited`
    (meta.image_build.images), or else a line of its build log (`shown_log()`: the (exit code, output) of `progon show
    <run> --build-log`, or None) that is WAITED_LINE, as the log has it or as a failure's last lines quote it
    (`  | `). False only when that log is all there and lacks the line; None when nothing tells: the report has no
    image stage (it never began), the log cannot be read, or a folder's log did not arrive whole (log_incomplete, the
    renderer's LOG_NOT_ARRIVED, or a file in `run_dir`/image shorter than the size its record names)."""
    if any(result == "waited" for _, result, _ in _chain(report) or []):
        return True
    build = ((report or {}).get("meta") or {}).get("image_build")
    if not isinstance(build, dict) or not build:
        return None
    shown = shown_log()
    if shown is None or shown[0] != 0:
        return None
    if any(line.strip().removeprefix("|").strip() == WAITED_LINE for line in shown[1].splitlines()):
        return True
    arrived = (not build.get("log_incomplete") and LOG_NOT_ARRIVED not in shown[1]
               and (run_dir is None or _logs_whole(build, Path(run_dir))))
    return False if arrived else None


def _logs_whole(build, run_dir):
    """Whether every build log the image stage names (meta.image_build.logs: folder, size) is in the run directory
    (`image/<folder>.log`, as orchestrate keeps it) with at least that many bytes."""
    for log in build.get("logs") or []:
        if not isinstance(log, dict) or not isinstance(log.get("folder"), str):
            return False
        try:
            size = int(log.get("size") or 0)
            kept = (run_dir / "image" / (log["folder"] + ".log")).stat().st_size
        except (OSError, TypeError, ValueError):
            return False
        if kept < size:
            return False
    return True


class _Waiters:
    """The waiters of the pair rows of one step: each builder's live state is read until it shows the run building a
    folder of its image, then the same row starts alone on the builder's VM (the waiter). `outcome[builder]`:
    (folder, host, waiter's run id), or (None, why, None) when it was never seen building (the run ended first,
    BUILDING_DEADLINE_SECONDS passed, or its VM is not one it was started on)."""

    def __init__(self, runs_dir, run, ended, clock, before_start, deadline=BUILDING_DEADLINE_SECONDS, files=None):
        self.runs_dir, self.run, self.ended, self.clock, self.deadline = runs_dir, run, ended, clock, deadline
        self.before_start = before_start
        self.files = files
        self.pending, self.outcome = {}, {}

    def add(self, builder_id, prepared, env, hosts):
        self.pending[builder_id] = (prepared, env, hosts, self.clock() + self.deadline)

    def ids(self):
        return [waiter for _, _, waiter in self.outcome.values() if waiter is not None]

    def slots(self):
        return len(self.pending) + sum(1 for waiter in self.ids() if not self.ended(self.runs_dir, waiter))

    def poll(self):
        """Start the waiter of each builder now seen building; settle those that never will be."""
        for builder_id in list(self.pending):
            prepared, env, hosts, end = self.pending[builder_id]
            seen = _build_observation(self.runs_dir, builder_id, hosts, self.ended, self.clock, end, self.deadline)
            if seen is not None and seen[0] is not None:
                self.before_start()
                seen = _build_observation(self.runs_dir, builder_id, hosts, self.ended, self.clock, end, self.deadline)
            if seen is None:
                continue
            del self.pending[builder_id]
            folder, where = seen
            waiter = None
            if folder is not None:
                project, row, _, _, (target, _) = prepared
                waiter = start(project, row, target, dict(env, PROGON_VM_HOSTS=where), self.run)
                if self.files:
                    self.files.started(waiter, project, row, "(waiter)")
            self.outcome[builder_id] = (folder, where, waiter)

    def finish(self, sleep, progress=None):
        while self.pending:
            self.poll()
            if progress:
                progress.poll(compare=False)
            if self.pending:
                sleep(BUILDING_POLL_SECONDS)


class _Step:
    """How the rows of one step run: started (`_start_rows`), waited for with one `progon wait` beside the
    comparisons (`_progon_wait`), compared (`_collect_started`), and a pair whose waiter did not wait for the
    builder's build run once more on a new key (`rearrange`). `progress` counts each row once, a pair once it is
    settled."""

    def __init__(self, config, env, run, out, files, parallel, sleep, ended, clock, show, progress, room, nonces):
        self.config, self.env, self.runner, self.out, self.files = config, env, run, out, files
        self.parallel, self.sleep, self.ended, self.clock, self.show = parallel, sleep, ended, clock, show
        self.progress, self.room = progress, room
        self.nonces = nonces  # {project: its workspace.nonce}
        self.waited_before = False  # a `progon wait` ran: the next one appends to wait.log
        self.started_before = False

    def before_start(self):
        if self.started_before:
            self.sleep(START_GAP_SECONDS)
        self.started_before = True

    def started(self, entries, by_key, alone):
        """The results of `entries` (prepared row, environment, VMs) started together and waited for."""
        config = self.config
        waiters = _Waiters(config.runs_dir, self.runner, self.ended, self.clock, self.before_start, files=self.files)
        step_key = dict(by_key)  # the runs this step follows
        started_rows = _start_rows(
            entries, config, self.runner, self.parallel, self.sleep, self.ended, waiters, self.files, self.progress,
            lambda started, hosts: _collect_row(started, hosts, config, self.show, step_key), self.room, self.clock)
        ids = [r[2] for r in started_rows] + waiters.ids()
        _progon_wait(ids, self.env, self.runner, self.files, self.waited_before, self.sleep, self.progress,
                     config.runs_dir, self.ended)
        self.waited_before = True
        return _collect_started(started_rows, waiters, config, self.show, step_key, alone, self.progress)

    def run(self, entries, by_key, alone):
        return self.rearrange(self.started(entries, by_key, alone), entries, by_key, alone)

    def rearrange(self, results, entries, by_key, alone):
        """`results` with each pair whose waiter did not wait for the builder's build (no test of joining a build)
        replaced by the same pair run once more, on a new key of its project (renew_nonce), its two results labelled
        REARRANGED; a waiter that again did not wait is NOT_ARRANGED, said twice. Only a pair that matches its row
        but for that runs again: a mismatch of either run of its own stays, with the runs that showed it. Each pair
        is counted in `progress` as it is settled."""
        found = []
        for index, builder in enumerate(results):
            if builder.get("waiter"):
                continue  # settled with its builder, the result before it
            following = results[index + 1] if index + 1 < len(results) else {}
            waiter = following if following.get("waiter") else None
            if waiter is None:
                found.append(builder)
                if builder["row"].get("pair"):
                    self.progress.count([builder])  # its waiter never started
                continue
            if waiter.get("waited") is False and waiter["problems"] == [NOT_ARRANGED] and not builder["problems"]:
                entry = next(e for e in entries if e[0][1] is builder["row"])
                self.out("e2e: %s %s: pair not arranged (runs %s, %s), runs again on a new key"
                         % (result_name(builder), REARRANGED, builder["run_id"], waiter["run_id"]))
                renew_nonce(builder["project"], builder["row"], self.nonces.get(builder["project"]))
                again = self.started([entry], by_key, alone)
                for other in again:
                    other["label"] = ("%s %s" % (other["label"], REARRANGED)) if other.get("label") else REARRANGED
                    if other.get("waited") is False:
                        other["problems"] = [NOT_ARRANGED + ", and again on a new key" if p == NOT_ARRANGED else p
                                             for p in other["problems"]]
                self.progress.count(again)
                found += again
                continue
            self.progress.count([builder, waiter])
            found += [builder, waiter]
        return found


def await_room(room, prepared, hosts, waiters, sleep, clock, wait=QUOTA_WAIT, progress=None):
    """The VM `room(prepared, hosts, left)` names, asked every ROOM_POLL_SECONDS (the waiters of the step polled and
    the progress line printed meanwhile) while `wait` seconds have not passed; `left`, the seconds of the wait still
    left, bounds the round of `status` calls, and a reply that comes after the wait is not used. None when none had
    room in that time."""
    end = clock() + wait
    while True:
        host = room(prepared, hosts, max(end - clock(), 0))
        left = end - clock()
        if host is not None and left >= 0:
            return host
        if left <= 0:
            return None
        if waiters:
            waiters.poll()
        if progress:
            progress.poll(compare=False)
        sleep(min(ROOM_POLL_SECONDS, max(end - clock(), 0)))
        if clock() >= end:
            return None


def room_for_pair(statuses, request, build=False):
    """The VM with room now for two grants of `request` ({cpu, memory_mib, disk_mib}), the most free memory (then
    CPU) first, as acquire chooses (client/progon/server.py), or None. `statuses`: [(host, the `status` reply of its
    progon-server, or None when it gave none)]; a drained VM has no room, and with `build` (the row builds an image)
    neither has one whose status does not say it can build images now (server.builder_reason), which acquire
    would not ask."""
    from progon.server import builder_reason
    fits = []
    for host, status in statuses:
        free = (status or {}).get("room") if isinstance(status, dict) else None
        if not isinstance(free, dict) or status.get("draining"):
            continue
        if build and builder_reason(status) is not None:
            continue
        try:
            free = {name: float(free[name]) for name in ("cpu", "memory_mib", "disk_mib")}
        except (KeyError, TypeError, ValueError):
            continue
        if all(free[name] >= 2 * request[name] for name in free):
            fits.append((free["memory_mib"], free["cpu"], -len(fits), host))
    return max(fits)[3] if fits else None


def pair_room(config, nonces, clock=time.monotonic):
    """room(prepared, hosts, left) for run_set: the VM among `hosts` whose progon-server's `status` shows room for both
    runs of the prepared pair row, each the grant it asks for: its profile's budget with the row's `--cpu` and
    `--memory-mib`, as `progon` computes it. The VMs are asked in turn within `left` seconds (each call's timeout at
    most what is left; none once nothing is); a VM chosen whose reply is older than ROOM_POLL_SECONDS by then (a later
    VM was slow) is asked once more and kept only if that reply still shows room, else the next VM with room is
    taken the same way. `nonces`: {project: its workspace.nonce}. A VM whose call
    fails for now (no reply, a retryable refusal) has no room now; one whose ssh fails in a way that lasts (the key,
    the host key, server._lasting) or whose reply names no room that can be read is not asked again, as acquire
    does. SetError when the configuration, the profile, the row's arguments or the local ssh cannot be used, the
    row's kind builds no image or its image does not send the project's nonce file (NONCE_FILE in the folder
    `nonce`, a folder of the image's chain, and a file git collects: the pair runs on that key, and again on a new
    one), a VM refuses the call for good (e.g. client_outdated), or every VM
    has failed in a way that lasts."""
    from progon import cli, images, orchestrate, profile, server
    from progon.errors import ProgonError, UsageError
    transport, requests, lasting = [], {}, {}

    def status(where, host, end):
        left = end - clock()
        if left <= 0 or host in lasting:
            return None
        try:
            reply = server.Server(transport[0], host, config.root, host).status(
                config.owner, timeout=min(server.TIMEOUTS["status"], left))
        except server.ServerError as exc:
            if exc.transport and server._lasting(exc):
                lasting[host] = exc.line()
                return None
            if exc.transport or exc.retryable:
                return None
            raise SetError("%s: the room for its pair cannot be asked: %s" % (where, exc.line())) from None
        if server._room(reply) is None:
            lasting[host] = "%s: status: %s: its reply names no room that can be read" % (host, server.BAD_REPLY)
            return None
        return reply

    def request(where, project, target, row):
        options, _ = cli._parse_run_args(list(row.get("args", [])))
        loaded = profile.load_profile(target, row["kind"])
        profile.apply_overrides(loaded, cpu=options.get("cpu"), memory_mib=options.get("memory_mib"))
        if not loaded.image_build:
            raise SetError("%s: a pair runs on a key of an image, and its kind builds none (no image_build)" % where)
        reached = images.describe(target, loaded.image_build, loaded.image_build_timeout_seconds).folders
        nonce = nonces.get(project)
        if nonce not in reached or NONCE_FILE not in reached[nonce].files:
            raise SetError("%s: a pair runs on a new key of its image, and the image of %s (folders %s) does not send "
                           "%s of the project's nonce folder %s" % (where, loaded.image_build, ", ".join(reached),
                                                                   NONCE_FILE, nonce))
        return orchestrate.build_spec(config, loaded, "e2e")["budget"]

    def room(prepared, hosts, left):
        project, row, _, _, (target, _) = prepared
        where, key = row_key(project, row), (str(target), row["kind"], tuple(row.get("args", [])))
        end = clock() + left
        try:
            if not config.root:
                raise SetError("%s: the room for its pair cannot be asked: no vm.root configured" % where)
            if key not in requests:
                requests[key] = request(where, project, target, row)
            if not transport:
                transport.append(server.local_transport(config))
            statuses, asked = [], {}
            for host in hosts:
                statuses.append((host, status(where, host, end)))
                asked[host] = clock()
            while True:
                chosen = room_for_pair(statuses, requests[key], build=True)
                if chosen is None or clock() - asked[chosen] <= ROOM_POLL_SECONDS:
                    break
                fresh = status(where, chosen, end)
                if room_for_pair([(chosen, fresh)], requests[key], build=True) == chosen:
                    break
                statuses = [(host, reply) for host, reply in statuses if host != chosen]
        except (ProgonError, UsageError) as exc:
            raise SetError("%s: the room for its pair cannot be asked: %s" % (where, exc)) from None
        if hosts and all(host in lasting for host in hosts):
            raise SetError("%s: the room for its pair cannot be asked: %s" % (
                where, "; ".join(lasting[host] for host in hosts)))
        return chosen
    return room


def renew_nonce(project, row, nonce):
    """A new key for the image of the project's scenario tree (e2e/.work/<project>): the file prepare_workspace wrote
    in the folder `nonce` (its workspace.nonce) gets a new value, and that file alone is committed; SetError when
    the project has no such file."""
    tree = E2E / ".work" / project
    path = Path(".progon") / "images" / (nonce or "") / NONCE_FILE
    if not nonce or not (tree / path).is_file():
        raise SetError("%s: a pair runs again on a new key: the scenario tree has no nonce file %s"
                       % (row_key(project, row), path))
    (tree / path).write_text(uuid.uuid4().hex + "\n")
    _git("-C", str(tree), "add", "--", str(path))
    _git("-C", str(tree), "-c", "user.name=e2e", "-c", "user.email=e2e@example.com", "commit", "--quiet", "-m",
         "pair: %s arranged again" % row_key(project, row), "--", str(path))


def _report_set(results, config, out, whole, files):
    """The rows that do not match, the VMs no row ran on when the whole set ran, the count and where the rest is;
    the whole table and the JUnit XML to their files. The exit code."""
    set_problems = vm_coverage(results, config.hosts) if whole else []
    set_lines = ["FAIL " + problem for problem in set_problems]
    files.write(files.table, "".join(line + "\n" for line in table(results) + set_lines))
    files.write(files.junit, junit(results, set_problems))
    for r in results:
        if r["problems"]:
            for line in row_lines(r):
                out(line)
    for line in set_lines:
        out(line)
    rows = []  # each row's results: a result `same_row` (a pair's waiter, --also-root's second root) is the row's
    for r in results:  # before it
        if r.get("same_row") and rows:
            rows[-1].append(r)
        else:
            rows.append([r])
    bad = sum(1 for mine in rows if any(r["problems"] for r in mine))
    known = sum(1 for mine in rows if not any(r["problems"] for r in mine) and any(r.get("known") for r in mine))
    for path, why in files.unwritten.items():
        out("e2e: %s could not be written (%s)%s" % (shown_path(path), why, "; the run ids are in the table"
                                                     if path == files.runs else ""))
    out("e2e: %d of %d row(s) match%s%s%s; table in %s, runs in %s, JUnit XML in %s, summaries in %s" % (
        len(rows) - bad - known, len(rows), ", %d known" % known if known else "",
        ", %d mismatch" % bad if bad else "", ", %d VM(s) no row ran on" % len(set_problems) if set_problems else "",
        shown_path(files.table), shown_path(files.runs), shown_path(files.junit), shown_path(files.log)))
    return 1 if bad or set_problems else 0


def _prepare(rows, work, resolve):
    """[(project, row, adapter, source, (profile to run, pinned images))]. Everything a row needs is made before the
    first row starts: a source, a copy or an image that fails stops the set with nothing on the VMs."""
    prepared, pinned, scenarios, sources, workspaces = [], {}, {}, set(), set()
    for project, row, source, workspace, profile in rows:
        if source is not None and project not in sources:
            prepare_source(project, source)
            sources.add(project)
        if workspace is not None and project not in workspaces:
            scenario = prepare_workspace(project, workspace, profile)
            workspaces.add(project)
            if scenario is not None:
                scenarios[profile] = scenario
        with Path(profile).open("rb") as handle:
            data = tomllib.load(handle)
        kind = (data.get("kind") or {}).get(row["kind"]) or {}
        defaults = data.get("defaults") or {}
        builds_image = kind.get("image_build") or ("image" not in kind and defaults.get("image_build"))
        if profile in scenarios or builds_image:
            # The client reads built image folders from the git tree next to the profile.
            target = scenarios.get(profile, profile), []
        else:
            if profile not in pinned:
                copy = work / "profiles" / Path(profile).name
                pinned[profile] = (copy, pin_images(profile, copy, resolve))
            target = pinned[profile]
        prepared.append((project, row, _effective_adapter(data, row["kind"]), source, target))
    return prepared


def _start_rows(entries, config, run, parallel, sleep, ended, waiters, files=None, progress=None, compare=None,
                room=None, clock=time.monotonic):
    """Start each (prepared row, environment, the VMs it may run on), at most `parallel` runs at once; the started
    rows, each with the VMs it was started on and the one VM it was pinned to (or None). A pair row's builder starts
    once `room(prepared, hosts, left)` names a VM with room for both runs of the pair, pinned to it
    (PROGON_VM_HOSTS), or as any row after QUOTA_WAIT seconds without one; its waiter starts once the builder is
    seen building (`waiters`, read between starts, while a pair waits for room and after them). Pending waiters
    reserve a slot from the moment their builders start. Each run started
    goes to runs.txt (`files`), and but for a pair row to `progress`, which compares it by `compare(started row, its
    VMs)` once it has finished, beside the step's `progon wait`; while rows start it only prints its line. On a
    SetError the runs already started are cancelled (they would hold their grants until their timeouts)."""
    started_rows = []
    try:
        for index, ((project, row, adapter, source, (target, images)), env, hosts) in enumerate(entries):
            needed = 2 if row.get("pair") else 1
            while (sum(1 for r in started_rows if not ended(config.runs_dir, r[2]))
                   + waiters.slots() + needed > parallel):
                waiters.poll()
                if progress:
                    progress.poll(compare=False)
                sleep(ENDED_POLL_SECONDS)
            if index:
                waiters.poll()
                if progress:  # starts may take long: the line comes now and then here too
                    progress.poll(compare=False)
            pinned = None
            if row.get("pair") and room is not None:
                pinned = await_room(room, entries[index][0], hosts, waiters, sleep, clock, progress=progress)
                if pinned is not None:
                    env, hosts = dict(env, PROGON_VM_HOSTS=pinned), [pinned]
            waiters.before_start()
            run_id = start(project, row, target, env, run)
            started_rows.append((project, row, run_id, adapter, source, images, hosts, pinned))
            if files:
                files.started(run_id, project, row)
            if progress and not row.get("pair"):  # a pair's waiter is compared with it, at the end of its step
                progress.watch(run_id, lambda started=started_rows[-1], hosts=hosts: compare(started, hosts))
            if row.get("pair"):
                waiters.add(run_id, entries[index][0], env, hosts)
        waiters.finish(sleep, progress)
        ids = [r[2] for r in started_rows] + waiters.ids()
        if len(set(ids)) != len(ids):
            raise SetError("progon gave one run id to two rows: %s" % " ".join(ids))
    except SetError:
        for run_id in dict.fromkeys([r[2] for r in started_rows] + waiters.ids()):
            run([sys.executable, str(PROGON), "cancel", run_id], env=dict(entries[0][1]) if entries else None,
                cwd=str(REPO), capture_output=True, text=True)
        raise
    return started_rows


def _host_of(result, hosts):
    """The VM a result's run ran on: the one it was started alone on, else the configured VM its report names;
    None when it reached none."""
    if result.get("host"):
        return result["host"]
    label = ((result.get("report") or {}).get("meta") or {}).get("vm") or ""
    number = int(label[2:]) if re.fullmatch(r"vm\d+", label) else 0
    return hosts[number - 1] if 1 <= number <= len(hosts) else None


def _refused(prepared, why):
    """The result of a row not started: `why` is its one mismatch."""
    return {"project": prepared[0], "row": prepared[1], "run_id": None, "report": None, "summary": "", "versions": [],
            "known": [], "images": prepared[4][1], "problems": [why]}


def _run_linked(linked, results, config, stepper):
    """The rows that follow another row (`same_vm_as`), step by step: a step starts once every run of the step before
    it has ended, each row alone on the VM the row it follows ran on (PROGON_VM_HOSTS), so what that run left there
    (an image, a cache) is what it finds; a row's `edit` is committed in its project's tree before its step starts. A
    row whose predecessor did not reach a VM or has an unconfirmed cleanup of either grant of a pair is a mismatch; it and its
    successors do not start."""
    progress = stepper.progress
    by_key = {row_key(r["project"], r["row"]): r for r in results if not r.get("waiter")}
    waiters = {row_key(r["project"], r["row"]): r for r in results if r.get("waiter")}
    keys = {row_key(p[0], p[1]): p[1] for p in linked}
    keys.update((k, r["row"]) for k, r in by_key.items())
    steps = {}
    for prepared in linked:
        steps.setdefault(step_of(prepared[1], keys), []).append(prepared)
    found = []
    for step in sorted(steps):
        entries, missed = [], []
        for prepared in steps[step]:
            project, row = prepared[0], prepared[1]
            first = by_key.get(row["same_vm_as"]) or {}
            host = _host_of(first, config.hosts)
            if refusal(row, stepper.env):
                missed.append(dict(_refused(prepared, refusal(row, stepper.env)), linked=True))
                continue
            report = first.get("report")
            if not reached_vm(report) or host is None:
                why = "linked: %s did not run on a VM; this row follows it there" % row["same_vm_as"]
                missed.append(dict(_refused(prepared, why), linked=True))
                continue
            cleanup = report["meta"].get("cleanup")
            if cleanup not in ("released", "expired"):
                why = "linked: %s has no confirmed grant cleanup (%s)" % (row["same_vm_as"], cleanup or "no state")
                missed.append(dict(_refused(prepared, why), linked=True))
                continue
            if first["row"].get("pair"):
                waiter = waiters.get(row["same_vm_as"], {})
                waiter_cleanup = ((waiter.get("report") or {}).get("meta") or {}).get("cleanup")
                if waiter_cleanup not in ("released", "expired"):
                    why = "linked: %s waiter has no confirmed grant cleanup (%s)" % (
                        row["same_vm_as"], waiter_cleanup or "no state")
                    missed.append(dict(_refused(prepared, why), linked=True))
                    continue
            entries.append((prepared, dict(stepper.env, PROGON_VM_HOSTS=host), [host]))
        step_found = []
        if entries:
            for (project, row, *_), _, _ in entries:
                if "edit" in row:
                    apply_edits(project, row)
            step_found = stepper.run(entries, by_key, True)
            for result in step_found:
                result["linked"] = True
        for result in missed:
            progress.count([result])
        found += step_found + missed
        by_key.update((row_key(r["project"], r["row"]), r) for r in step_found + missed if not r.get("waiter"))
        waiters.update((row_key(r["project"], r["row"]), r) for r in step_found if r.get("waiter"))
    return found


# -- two roots of one VM (--also-root) ------------------------------------------------------------------------------

def building_folder(runs_dir, run_id):
    """The folder of its image the run is building now, as its live state shows it (phase `image`, its activity
    `building image <folder> (...)`); None while it shows anything else, has no live state (before the stage or
    after it) or one that cannot be read."""
    try:
        live = json.loads((Path(runs_dir) / run_id / "live-state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(live, dict) or live.get("phase") != "image" or not isinstance(live.get("activity"), str):
        return None
    match = BUILDING_RE.match(live["activity"])
    return match.group(1) if match else None


def await_building(runs_dir, run_id, hosts, ended=_ended, sleep=time.sleep, clock=time.monotonic,
                   deadline=BUILDING_DEADLINE_SECONDS, *, end=None):
    """(folder, host): the folder the run is seen building and the configured VM its state names, read every
    BUILDING_POLL_SECONDS; (None, why) when the run ends first, nothing is seen within `deadline` seconds, or the
    VM is not one of `hosts`."""
    if end is None:
        end = clock() + deadline
    while True:
        seen = _build_observation(runs_dir, run_id, hosts, ended, clock, end, deadline)
        if seen is not None:
            return seen
        sleep(BUILDING_POLL_SECONDS)


NOT_BUILDING_ENDED = "it ended without showing `building image <folder>` in its live state"
NOT_BUILDING_IN_TIME = "its live state showed no `building image <folder>` within %d s"


def _build_observation(runs_dir, run_id, hosts, ended, clock, end, deadline):
    seen = _building_seen(runs_dir, run_id, hosts)
    if ended(runs_dir, run_id):
        return None, NOT_BUILDING_ENDED
    if clock() >= end:
        return None, NOT_BUILDING_IN_TIME % deadline
    return seen


def _building_seen(runs_dir, run_id, hosts):
    """(folder, host) when the run's live state shows it building a folder on one of `hosts` (the VM its state
    names), (None, why) when it builds on another VM, None while it shows no build."""
    folder = building_folder(runs_dir, run_id)
    if folder is None:
        return None
    try:
        state = store.read_state(Path(runs_dir) / run_id)
    except (OSError, ValueError, AttributeError, TypeError):
        state = {}
    label = state.get("vm") if isinstance(state, dict) else None
    number = int(label[2:]) if isinstance(label, str) and re.fullmatch(r"vm\d+", label) else 0
    if 1 <= number <= len(hosts):
        return folder, hosts[number - 1]
    return None, "it builds image %s on VM %s, not one of the %d configured" % (folder, label, len(hosts))


def _chain(report):
    """[(folder, result, image_id)] of the image stage in a report (meta.image_build.images); None without one."""
    build = ((report or {}).get("meta") or {}).get("image_build")
    images = build.get("images") if isinstance(build, dict) else None
    if not isinstance(images, list) or not images or not all(isinstance(i, dict) for i in images):
        return None
    return [(i.get("folder"), i.get("result"), i.get("image_id")) for i in images]


def compare_two_roots(folder, first, second, mode="also-root"):
    """Mismatches of one row's two runs on one VM (two roots, or a pair from one root; `mode` begins each line): the
    folder the first was seen building is `built` in the first's report and `waited` in the second's, once each, and
    every folder of the chain has an image id, the same in both reports. [] when the two shared one build."""
    chains = {"first": _chain(first), "second": _chain(second)}
    problems = ["%s: the %s run's report has no images of an image stage" % (mode, name)
                for name, chain in chains.items() if chain is None]
    if problems:
        return problems
    for name, wanted in (("first", "built"), ("second", "waited")):
        got = [result for name_of, result, _ in chains[name] if name_of == folder]
        if got != [wanted]:
            problems.append("%s: image %s of the %s run: expected %s, got %s"
                            % (mode, folder, name, wanted, ", ".join(str(r) for r in got) or "no such folder"))
    ids = {name: [(f, i) for f, _, i in chain] for name, chain in chains.items()}
    if ids["first"] != ids["second"] or not all(i for _, i in ids["first"]):
        shown = {name: ", ".join("%s %s" % pair for pair in pairs) for name, pairs in ids.items()}
        problems.append("%s: the image ids are not one per folder in both runs: first %s; second %s"
                        % (mode, shown["first"], shown["second"]))
    return problems


def run_two_roots(entry, root2, config, env, run=subprocess.run, out=say, work=None, resolve=resolve_digest,
                  sleep=time.sleep, clock=time.monotonic, ended=_ended, deadline=BUILDING_DEADLINE_SECONDS):
    """One row from two roots of one VM: the row from the configured root, and once its live state shows it building
    a folder of its image, the row again from `root2` on that VM alone; the exit code. The first is compared with
    the row as in the set; the second by its identity, the row's verdict and exit, and with the first: one build
    of that folder (`built`, `waited`), one image id per folder. A first run that shows no build is a mismatch
    with the reason, and the second root does not start. The harness does not remove images."""
    work = Path(work or E2E / ".work")
    (project, row, adapter, source, (target, images)), = _prepare([entry], work, resolve)
    files = _Files(work, "-also-root")
    first_id = start(project, row, target, dict(env, PROGON_VM_ROOT=config.root), run)
    files.started(first_id, project, row)
    out("e2e: %s started, VM root %s, VMs %s; root %s starts once it builds its image; runs in %s"
        % (first_id, config.root, " ".join(config.hosts), root2, shown_path(files.runs)))
    progress = _Progress(1, out, config.runs_dir, clock)  # the row is compared once both runs have ended

    def waiting(seconds):
        progress.poll()
        sleep(seconds)
    end = clock() + deadline
    folder, where = await_building(config.runs_dir, first_id, config.hosts, ended, waiting, clock, deadline, end=end)
    if folder is not None:
        folder, where = (_build_observation(config.runs_dir, first_id, config.hosts, ended, clock, end, deadline)
                         or (None, "its live state stopped showing a build before dispatch"))
    second_id = None
    if folder is not None:
        try:
            second_id = start(project, row, target, dict(env, PROGON_VM_ROOT=root2, PROGON_VM_HOSTS=where), run)
        except SetError:
            run([sys.executable, str(PROGON), "cancel", first_id], env=env, cwd=str(REPO), capture_output=True,
                text=True)
            raise
        files.started(second_id, project, row, "(root %s)" % root2)
        out("e2e: %s builds image %s on %s; %s started from root %s there" % (first_id, folder, where, second_id,
                                                                            root2))
    _progon_wait([first_id, *([second_id] if second_id else [])], env, run, files, False, sleep, progress,
                 config.runs_dir, ended)
    first = collect(config.runs_dir, project, row, first_id, adapter, source, config.hosts,
                    _build_log_shower(run, env))
    first["images"] = images
    results = [first]
    if second_id is None:
        first["problems"].append("also-root: the first run never was seen building its image: %s; root %s was not "
                                 "started" % (where, root2))
    else:
        report, summary, found, state, unreadable = _run_files(Path(config.runs_dir) / second_id)
        problems = unreadable + identity(row, project, second_id, report, state, adapter, source, [where])
        label = summary_label(summary)
        if label != row["verdict"]:
            problems.append("verdict: expected %s, got %s" % (row["verdict"], label))
        if state.get("exit") != row["exit"]:
            problems.append("exit: expected %d, got %s" % (row["exit"], state.get("exit")))
        problems += compare_two_roots(folder, first["report"], report)
        results.append({"project": project, "row": row, "run_id": second_id, "report": report, "summary": summary,
                        "versions": found, "problems": problems, "known": [], "images": images,
                        "vm": vm_shown(report, state, [where]), "same_row": True, "label": "(root %s)" % root2})
    return _report_set(results, config, out, False, files)


def _also_root_entry(key, load_rows=None):
    """The row `project kind [args]` the two-roots mode runs, from the set as `load` reads it. SetError for a row
    not in the set, one whose image key is not new on every run (no workspace `nonce`), or a linked row."""
    words = key.split()
    if len(words) < 2:
        raise SetError("--also-root runs one row, named `project kind [args]` as in e2e/matrix.toml")
    rows = (load_rows or load)([words[0]])
    entry = next((r for r in rows if row_key(r[0], r[1]) == " ".join(words)), None)
    if entry is None:
        raise SetError("--also-root: no row %r (the rows of %s: %s)" % (" ".join(words), words[0], ", ".join(
            row_key(r[0], r[1]) for r in rows)))
    if "nonce" not in (entry[3] or {}):
        raise SetError("--also-root: %s builds no image of a new key (its project has no workspace `nonce`): "
                       "another root would find the image present" % " ".join(words))
    if "same_vm_as" in entry[1]:
        raise SetError("--also-root: %s follows another row (`same_vm_as`)" % " ".join(words))
    if entry[1].get("pair"):
        raise SetError("--also-root: %s runs as a pair from one root (`pair`)" % " ".join(words))
    return entry


# -- --top-root: a waiting run seen by progon top on a root held in drain ------------------------------------------

TOP_ROOT_TAG = "-top-root"
TOP_ROOT_CPU = 1.5  # fractional on purpose: the announcement and `top` must carry it as it is
TOP_ROOT_QUOTA_WAIT = 900
TOP_ROOT_POLL_SECONDS = 5
TOP_ROOT_SEEN_SECONDS = 180  # how long the wait may take to show on every VM and in `progon top`
TOP_ROOT_GONE_SECONDS = 30  # how long after the grant the withdrawal may take to show on every VM
TOP_ROOT_GRANT_SECONDS = 300  # how long after the undrain the run may take to get its grant
TOP_ROOT_CALL_SECONDS = 60  # `drain` and `undrain`, which have no entry in server.TIMEOUTS
TOP_ROOT_CANCEL_SECONDS = 300  # how long a cancelled run of the mode may take to end
TOP_ROOT_REASON = "e2e top"
REALPATHS = "import json, os, sys; print(json.dumps([os.path.realpath(p, strict=True) for p in sys.argv[1:]]))"
SERVER_PYZ = "bin/progon-server.pyz"


def _top_root(names):
    """(the names without `--top-root ROOT`, ROOT): the dedicated root the mode holds in drain, an absolute path;
    None without the option."""
    if "--top-root" not in names:
        return names, None
    at = names.index("--top-root")
    value = names[at + 1] if at + 1 < len(names) else ""
    if not value.startswith("/"):
        raise SetError("--top-root needs the absolute path of a dedicated (staging) root on the VMs")
    return names[:at] + names[at + 2:], value


def _top_root_entry(key, load_rows=None):
    """The row `project kind [args]` --top-root runs, from the set as `load` reads it. SetError for a row not in the
    set, a linked or paired row, a row of the source store's root, or one that sets its own environment or budget."""
    words = key.split()
    if len(words) < 2:
        raise SetError("--top-root runs one row, named `project kind [args]` as in e2e/matrix.toml")
    rows = (load_rows or load)([words[0]])
    entry = next((r for r in rows if row_key(r[0], r[1]) == " ".join(words)), None)
    if entry is None:
        raise SetError("--top-root: no row %r (the rows of %s: %s)" % (" ".join(words), words[0], ", ".join(
            row_key(r[0], r[1]) for r in rows)))
    row = entry[1]
    for key_name, why in (("same_vm_as", "follows another row (`same_vm_as`)"),
                          ("pair", "runs as a pair from one root (`pair`)")):
        if row.get(key_name):
            raise SetError("--top-root: %s %s" % (" ".join(words), why))
    if row.get("root") == "source":
        raise SetError("--top-root: %s runs on the source store's root (`root = \"source\"`)" % " ".join(words))
    if row.get("env"):
        raise SetError("--top-root: %s sets a row environment, but all commands must share the mode's environment"
                       % " ".join(words))
    args = row.get("args", [])
    if any(arg.split("=")[0] in ("--cpu", "--quota-wait") for arg in args[:_run_options_end(args)]):
        raise SetError("--top-root: %s sets --cpu or --quota-wait, which the mode sets" % " ".join(words))
    return entry


def expected_request(profile_file, kind):
    """What the row's run asks for, as `orchestrate.build_spec` makes its budget with `--cpu TOP_ROOT_CPU`: project,
    kind, cpu (to 3 decimals), memory_mib and disk_mib, read by the client's own profile loader."""
    import math
    from progon import profile as profiles
    from progon.errors import ProgonError
    try:
        loaded = profiles.load_profile(profile_file, kind)
        profiles.apply_overrides(loaded, cpu=TOP_ROOT_CPU)
    except ProgonError as exc:
        raise SetError("--top-root: the request of %s %s cannot be told: %s" % (profile_file, kind, exc)) from None
    return {"project": loaded.project, "kind": kind, "cpu": round(loaded.budget_cpu(), 3),
            "memory_mib": math.ceil(loaded.budget_memory_mib()), "disk_mib": loaded.disk_gib * 1024}


def key_hash(owner, request_key):
    """`request_key_hash` of a request, as the server keeps it (protocol §3 `own`)."""
    return hashlib.sha256(("%s\0%s" % (owner, request_key)).encode("utf-8")).hexdigest()


def actual_roots(transport, host, paths):
    """The real paths of `paths` on `host`, links resolved (one `python3 -c` over SSH); SetError when they cannot be
    read."""
    try:
        code, out, err = transport.run(host, ["python3", "-c", REALPATHS, *paths], timeout=TOP_ROOT_CALL_SECONDS)
        resolved = json.loads(out.decode()) if code == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise SetError("--top-root: the roots of %s cannot be resolved: %s" % (host, exc)) from None
    if (not isinstance(resolved, list) or len(resolved) != len(paths)
            or not all(isinstance(path, str) and posixpath.isabs(path) for path in resolved)):
        raise SetError("--top-root: the roots of %s cannot be resolved (exit %d): %s"
                       % (host, code, err.decode(errors="replace").strip()))
    return [posixpath.dirname(posixpath.dirname(path)) for path in resolved]


def check_top_target(servers, transport, root, others, owner):
    """Before anything is touched: on every VM the root ROOT really is (its pyz's real parent) is none of `others`
    (the configured, effective and source-store roots), and ROOT's `status` answers with `pool_status` and `wait_announce`
    and no drain. [(host, real root)]; SetError otherwise."""
    from progon import server as servers_module
    if not all(isinstance(path, str) and posixpath.isabs(path) for path in (root, *others)):
        raise SetError("--top-root: the roots to compare must be absolute paths on the VMs")
    targets = []
    for srv in servers:
        pyz = [posixpath.join(path, SERVER_PYZ) for path in [root, *others]]
        real, *taken = actual_roots(transport, srv.host, pyz)
        if real in taken:
            raise SetError("--top-root %s is the root %s on %s (the configured or the source store's root): the "
                           "mode drains a dedicated root only" % (root, real, srv.host))
        try:
            answer = srv.status(owner, timeout=TOP_ROOT_CALL_SECONDS)
        except servers_module.ServerError as exc:
            raise SetError("--top-root: status of %s on %s: %s" % (root, srv.host, exc.line())) from None
        missing = [name for name in ("pool_status", "wait_announce") if name not in (answer.get("features") or ())]
        if missing:
            raise SetError("--top-root: the server of %s on %s lacks %s" % (root, srv.host, ", ".join(missing)))
        if "draining" not in answer or answer["draining"] is not None:
            raise SetError("--top-root: %s on %s has no confirmed empty drain state (%s)" %
                           (root, srv.host, answer.get("draining", "missing")))
        targets.append((srv.host, real))
    return targets


def _raw_statuses(servers, owner):
    """{host: the `status` answer of ROOT, or the error's line} of every VM."""
    from progon import server as servers_module
    raw = {}
    for srv in servers:
        try:
            raw[srv.host] = srv.status(owner, timeout=TOP_ROOT_CALL_SECONDS)
        except servers_module.ServerError as exc:
            raw[srv.host] = exc.line()
    return raw


def _announced(answer, owner, wanted_hash):
    """The entries of the run's pair in a `status` answer's `waiting`; None when the answer has no such part."""
    if not isinstance(answer, dict) or "wait_announce" not in (answer.get("features") or ()):
        return None
    waiting = answer.get("waiting")
    if not isinstance(waiting, list):
        return None
    return _wait_pair(waiting, owner, wanted_hash)


def _wait_pair(items, owner, wanted_hash):
    return [item for item in items if isinstance(item, dict) and item.get("owner") == owner
            and item.get("request_key_hash") == wanted_hash]


def _top(env, run, plain=False):
    """`progon top --json` (a document) or `--plain` (its text); None and the reason when it fails."""
    argv = [sys.executable, str(PROGON), "top", "--plain" if plain else "--json"]
    result = run(argv, env=env, cwd=str(REPO), capture_output=True, text=True)
    if result.returncode != 0:
        return None, "progon top exited %d: %s" % (result.returncode, (result.stderr or "").strip())
    if plain:
        return result.stdout, None
    try:
        document = json.loads(result.stdout)
        if isinstance(document, dict):
            return document, None
        return None, "progon top --json did not return an object"
    except ValueError as exc:
        return None, "progon top --json is not one JSON object: %s" % exc


def top_waiting_problems(document, owner, wanted_hash, expected, labels):
    """Why a `progon top --json` frame does not show the run's wait as one item seen on every VM with the request
    as it is and a good LOAD of every VM; [] when it does. The item's `waited_seconds` is the caller's."""
    items = (document.get("waiting") or {}).get("items")
    if not isinstance(items, list):
        return ["top: waiting.items is %r" % items]
    mine = _wait_pair(items, owner, wanted_hash)
    problems = []
    if len(mine) != 1:
        problems.append("top: %d items of the run's wait in WAITING, expected 1" % len(mine))
    else:
        item = mine[0]
        if item.get("vms") != labels:
            problems.append("top: the run's wait is seen on %s, expected %s" % (item.get("vms"), labels))
        for name in ("cpu", "memory_mib", "disk_mib", "project", "kind"):
            if item.get(name) != expected[name]:
                problems.append("top: the run's wait has %s %r, expected %r" % (name, item.get(name), expected[name]))
    vms = document.get("vms")
    if not isinstance(vms, list) or not all(isinstance(vm, dict) for vm in vms):
        return problems + ["top: no VM list"]
    if [vm.get("vm") for vm in vms] != labels:
        problems.append("top: VM list differs from %s" % labels)
    for vm in vms:
        load = vm.get("load")
        if (vm.get("parts") or {}).get("load", {}).get("state") != "ok" or not isinstance(load, dict) or not all(
                isinstance(load.get(name), (int, float)) for name in ("load1", "cores", "memory_total_mib",
                                                                      "disk_total_mib", "disk_available_mib")):
            problems.append("top: no good LOAD of %s: %s" % (vm.get("vm"), (vm.get("parts") or {}).get("load")))
    return problems


def top_plain_problems(text, expected, labels):
    """Why `progon top --plain` does not show the wait with its fractional request and a LOAD line with numbers for
    every VM, or holds an escape sequence; [] when it does."""
    lines = text.splitlines()
    problems = ["top --plain: an escape sequence"] if "\x1b" in text else []
    cpu = ("%.3f" % expected["cpu"]).rstrip("0").rstrip(".")  # the announced budget has at most three decimals
    needs = "needs %s CPU" % cpu
    waiting = text.partition("WAITING FOR QUOTA\n")[2].split("\n\n", 1)[0].splitlines()
    if not any(expected["project"] in line and needs in line for line in waiting):
        problems.append("top --plain: no WAITING line of %s with %r" % (expected["project"], needs))
    for label in labels:
        numbers = re.compile(r"^%s\s.*\d+%%\s+\d+ of \d+\s+\d+ of \d+ GB\s" % re.escape(label))
        if not any(numbers.match(line + " ") for line in lines):
            problems.append("top --plain: no LOAD line with numbers for %s" % label)
    return problems


def _seen(servers, labels, run_env, run, owner, wanted_hash, expected, files, base, sleep, clock, ended_run):
    """Phase 3: every TOP_ROOT_POLL_SECONDS, at most TOP_ROOT_SEEN_SECONDS: the run's announcement in the raw
    `status` of every VM with its request, then one item in two `progon top --json` frames whose wait grows, and
    the same in `--plain`. ([problems], {host: the last copy seen}): no problem once all hold."""
    deadline = clock() + TOP_ROOT_SEEN_SECONDS
    last_copies, waited, why, frame = {}, None, ["nothing polled"], 0
    while True:
        frame += 1
        raw = _raw_statuses(servers, owner)
        files.write(base / ("status-%d.json" % frame), json.dumps(raw, indent=1, default=str))
        why = []
        for srv in servers:
            copies = _announced(raw[srv.host], owner, wanted_hash)
            if not copies:
                why.append("raw status of %s: no announcement of the run (%s)" % (
                    srv.host, "no waiting part" if copies is None else "not in waiting"))
                continue
            copy = copies[-1]
            last_copies[srv.host] = copy
            wrong = [name for name in ("cpu", "memory_mib", "disk_mib", "project", "kind")
                     if copy.get(name) != expected[name]]
            if wrong:
                why.append("raw status of %s: the announcement has %s" % (srv.host, ", ".join(
                    "%s %r, expected %r" % (name, copy.get(name), expected[name]) for name in wrong)))
        if not why:
            document, failed = _top(run_env, run)
            files.write(base / ("top-%d.json" % frame), json.dumps(document, indent=1) if document else str(failed))
            why = [failed] if document is None else top_waiting_problems(document, owner, wanted_hash, expected,
                                                                         labels)
            if not why:
                [item] = _wait_pair(document["waiting"]["items"], owner, wanted_hash)
                seconds = item.get("waited_seconds")
                if not _count(seconds):
                    why = ["top: invalid waited_seconds %r" % seconds]
                elif waited is None or seconds <= waited:
                    why = ["top: waited_seconds %s, not yet grown since %s" % (seconds, waited)]
                    if waited is None:
                        waited = seconds
        if not why:
            text, failed = _top(run_env, run, plain=True)
            files.write(base / ("top-%d.txt" % frame), text or str(failed))
            why = [failed] if text is None else top_plain_problems(text, expected, labels)
            if not why and clock() <= deadline:
                return [], last_copies
            if not why:
                why = ["the frame arrived after the deadline"]
        if ended_run():
            return ["top-root: the run ended before its wait was seen: %s" % "; ".join(why)], last_copies
        left = deadline - clock()
        if left <= 0:
            return ["top-root: the wait was not seen within %d s: %s" % (TOP_ROOT_SEEN_SECONDS, "; ".join(why))], \
                last_copies
        sleep(min(TOP_ROOT_POLL_SECONDS, left))


def _granted(run_id, run_env, run):
    """The VM `progon status <run> --json` names, or None."""
    result = run([sys.executable, str(PROGON), "status", run_id, "--json"], env=run_env, cwd=str(REPO),
                 capture_output=True, text=True)
    try:
        value = json.loads(result.stdout).get("vm") if result.returncode == 0 else None
        return value if isinstance(value, str) and value else None
    except (ValueError, AttributeError):
        return None


def _await_grant(run_id, run_env, run, ended_run, sleep, clock):
    deadline = clock() + TOP_ROOT_GRANT_SECONDS
    while True:
        vm = _granted(run_id, run_env, run)
        left = deadline - clock()
        if vm is not None and left >= 0:
            return []
        if left <= 0:
            return ["top-root: the run got no grant within %d s of the undrain" % TOP_ROOT_GRANT_SECONDS]
        if ended_run():
            return ["top-root: the run ended before its grant was seen"]
        sleep(min(1, left))


def _gone(servers, owner, wanted_hash, last_copies, run_env, run, files, base, sleep, clock):
    """Phase 5, once the run has its grant: within TOP_ROOT_GONE_SECONDS every VM's raw `status` answers with
    `wait_announce` and without the pair, while the last copy seen there had not expired by that answer's `now`
    (withdrawn, not expired); then the first `progon top --json` frame has no item of the pair. [problems]."""
    from progon.top import moment
    deadline = clock() + TOP_ROOT_GONE_SECONDS
    while True:
        raw = _raw_statuses(servers, owner)
        files.write(base / "status-gone.json", json.dumps(raw, indent=1, default=str))
        why = []
        for srv in servers:
            copies = _announced(raw[srv.host], owner, wanted_hash)
            if copies is None:
                why.append("withdrawal not confirmed on %s: no good answer with waiting (%s)" % (
                    srv.host, raw[srv.host] if isinstance(raw[srv.host], str) else "no waiting part"))
            elif copies:
                why.append("withdrawal not confirmed on %s: the announcement is still there" % srv.host)
            else:
                expires = (last_copies.get(srv.host) or {}).get("expires_at")
                vm_now = raw[srv.host].get("now")
                expiry, observed = moment(expires), moment(vm_now)
                if expiry is None or observed is None or observed >= expiry:
                    why.append("withdrawal not confirmed on %s: the last copy seen (expires %s) may have expired by "
                               "%s" % (srv.host, expires, raw[srv.host].get("now")))
        left = deadline - clock()
        if not why and left >= 0:
            break
        if left <= 0:
            return ["top-root: %s" % "; ".join(why or ["the withdrawal was confirmed after the deadline"])]
        sleep(min(TOP_ROOT_POLL_SECONDS, left))
    document, failed = _top(run_env, run)
    files.write(base / "top-gone.json", json.dumps(document, indent=1) if document else str(failed))
    if document is None:
        return ["top-root: after the withdrawal: %s" % failed]
    items = (document.get("waiting") or {}).get("items")
    if not isinstance(items, list):
        return ["top-root: after the withdrawal top's waiting.items is %r" % items]
    if _wait_pair(items, owner, wanted_hash):
        return ["top-root: the first top frame after the withdrawal still shows the run's wait"]
    return []


def _drain_all(servers, token):
    from progon import server as servers_module
    for srv in servers:
        args = ["--owner", token, "--reason", TOP_ROOT_REASON]
        if "drain_no_wait" in srv.features:
            args.append("--no-wait")
        try:
            srv.call("drain", args, timeout=TOP_ROOT_CALL_SECONDS)
        except servers_module.ServerError as exc:
            if exc.code == servers_module.CALL_TIMEOUT:
                remote = shlex.join(["python3", posixpath.join(srv.root, SERVER_PYZ), "status", "--protocol",
                                     str(servers_module.PROTOCOL), "--owner", token])
                check = shlex.join(["ssh", srv.host, remote])
                raise SetError("--top-root: %s did not answer drain within %d s; the drain state is unknown. "
                               "Check the draining field with: %s" % (srv.label, TOP_ROOT_CALL_SECONDS, check)) from None
            raise SetError("--top-root: drain: %s" % exc.line()) from None


def lift_drain(servers, token, record, files, err=None):
    """Undrain every VM of `record` with the mode's owner, each on its own, then its `status`: `lifted` (undrain ok
    and `draining` is null) or `unknown`. SIGINT is ignored meanwhile, so a second Ctrl-C cannot cut it short. For
    each VM whose outcome is unknown, the procedure to check and lift it by hand on stderr (never --force). True
    when every VM is lifted; `record` is then marked lifted."""
    import signal
    from progon import server as servers_module
    if err is None:
        err = sys.stderr
    by_host = {srv.host: srv for srv in servers}
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    unknown = []
    try:
        for vm in record["vms"]:
            srv = by_host[vm["host"]]
            try:
                srv.call("undrain", ["--owner", token], timeout=TOP_ROOT_CALL_SECONDS)
                answer = srv.status(token, timeout=TOP_ROOT_CALL_SECONDS)
                if "draining" not in answer or answer["draining"] is not None:
                    unknown.append((srv, "draining is %r, expected null" % answer.get("draining", "missing")))
            except servers_module.ServerError as exc:
                unknown.append((srv, exc.line()))
            except Exception as exc:  # noqa: BLE001 - every VM is lifted on its own, whatever its neighbour did
                unknown.append((srv, "%s: %s" % (type(exc).__name__, exc)))
    finally:
        signal.signal(signal.SIGINT, previous)
    for srv, why in unknown:
        pyz = posixpath.join(record["root"], SERVER_PYZ)
        err.write("e2e: --top-root: the drain of %s on %s is not known to be lifted (%s); check it with\n"
                  "  ssh %s python3 %s status --protocol 1 --owner %s   (draining must be null)\n"
                  "and lift it with\n"
                  "  ssh %s python3 %s undrain --protocol 1 --owner %s\n"
                  "(never --force; the record is %s)\n"
                  % (record["root"], srv.host, why, srv.host, pyz, token, srv.host, pyz, token,
                     shown_path(files.drain)))
    if not unknown:
        record["lifted"] = True
        files.write(files.drain, json.dumps(record, indent=1))
    return not unknown


def _cancel(run_id, run_env, run, runs_dir, ended, sleep, clock, err=sys.stderr):
    """Cancel the mode's own run and wait at most TOP_ROOT_CANCEL_SECONDS for its end; its id on stderr if not."""
    run([sys.executable, str(PROGON), "cancel", run_id], env=run_env, cwd=str(REPO), capture_output=True, text=True)
    deadline = clock() + TOP_ROOT_CANCEL_SECONDS
    while not ended(runs_dir, run_id):
        if clock() >= deadline:
            err.write("e2e: --top-root: run %s did not end after its cancel: cancel it with `progon cancel %s` "
                      "(PROGON_HOME=%s)\n" % (run_id, run_id, run_env.get("PROGON_HOME")))
            return
        sleep(ENDED_POLL_SECONDS)


def run_top_root(entry, root, config, env, run=subprocess.run, out=say, work=None, resolve=resolve_digest,
                 sleep=time.sleep, clock=time.monotonic, ended=_ended, transport=None):
    """One row run on the dedicated root `root` of every VM while the mode holds it in drain: the run waits for
    quota, its announcement is seen in the raw `status` of every VM and as one item of `progon top` (with the
    fractional CPU as it is), the drain is lifted, the run gets its grant, the announcement is withdrawn on every
    VM and gone from the first `progon top` frame after, and the run is compared with its row; the exit code (2 when
    the drain is not known to be lifted on some VM). Every command of the mode has its own new PROGON_HOME."""
    import types
    from progon import server as servers_module
    if len(config.hosts) < 2:
        raise SetError("--top-root needs at least 2 VMs: the withdrawal is checked on the neighbours of the grant")
    work = Path(work or E2E / ".work")
    (project, row, adapter, source, (target, images)), = _prepare([entry], work, resolve)
    base = work / ("%s%s" % (time.strftime("%Y%m%d-%H%M%S", time.gmtime()), TOP_ROOT_TAG))
    home = base / "home"
    try:
        home.mkdir(parents=True)
    except OSError as exc:
        raise SetError("--top-root: %s cannot be made: %s" % (home, exc)) from None
    files = _Files(base, TOP_ROOT_TAG)
    files.drain = base / "drain.json"
    run_env = dict(env, PROGON_HOME=str(home), PROGON_VM_ROOT=root)
    mode = types.SimpleNamespace(root=root, runs_dir=home / "runs", hosts=list(config.hosts))
    expected = expected_request(target, row["kind"])
    owner = config.owner
    token = "e2e-top-%s" % SET_NONCE[:16]
    transport = transport or servers_module.local_transport(config)
    servers = [servers_module.Server(transport, host, root, "vm%d" % index)
               for index, host in enumerate(config.hosts, 1)]
    labels = [srv.label for srv in servers]
    others = [config.root]
    others.extend(path for path in (config.configured_root, env.get(SOURCE_ROOT_VARIABLE) or None)
                  if path is not None and path not in others)
    targets = check_top_target(servers, transport, root, others, token)
    record = {"owner": token, "root": root, "vms": [{"host": host, "root": real} for host, real in targets],
              "lifted": False}
    try:
        base.mkdir(parents=True, exist_ok=True)
        files.drain.write_text(json.dumps(record, indent=1), encoding="utf-8")
    except OSError as exc:
        raise SetError("--top-root: %s cannot be written, so no drain begins: %s" % (files.drain, exc)) from None
    out("e2e: --top-root %s on %s: drained by %s while %s waits; files in %s"
        % (root, " ".join(config.hosts), token, row_key(project, row), shown_path(base)))
    run_id, problems, lifted, finished = None, [], None, False
    failure = None
    try:
        _drain_all(servers, token)
        run_id = start(project, row, target, run_env, run, TOP_ROOT_QUOTA_WAIT, ["--cpu", "%g" % TOP_ROOT_CPU])
        files.started(run_id, project, row, "(root %s, drained)" % root)
        wanted_hash = key_hash(owner, run_id)
        problems, last_copies = _seen(servers, labels, run_env, run, owner, wanted_hash, expected, files, base, sleep,
                                      clock, lambda: ended(mode.runs_dir, run_id))
        lifted = lift_drain(servers, token, record, files)
        if not lifted:
            problems.append("top-root: drain removal not confirmed on every VM")
        if not problems:
            problems += _await_grant(run_id, run_env, run, lambda: ended(mode.runs_dir, run_id), sleep, clock)
        if not problems:
            problems += _gone(servers, owner, wanted_hash, last_copies, run_env, run, files, base, sleep, clock)
        if not problems:
            progress = _Progress(1, out, mode.runs_dir, clock)
            _progon_wait([run_id], run_env, run, files, False, sleep, progress, mode.runs_dir, ended)
            finished = True
    except BaseException as exc:  # also lift the drain after an interrupt
        failure = exc
    finally:
        if lifted is None:  # the drain is lifted once, whatever ended the mode
            lifted = lift_drain(servers, token, record, files)
    if run_id is not None and not finished:
        try:
            _cancel(run_id, run_env, run, mode.runs_dir, ended, sleep, clock)
        except (Exception, KeyboardInterrupt) as exc:
            if lifted:
                raise
            sys.stderr.write("e2e: --top-root: cancel %s: %s: %s\n" % (run_id, type(exc).__name__, exc))
    if failure is not None:
        if lifted:
            raise failure
        sys.stderr.write("e2e: --top-root: %s: %s\n" % (type(failure).__name__, failure))
        return 2
    if not finished:
        result = {"project": project, "row": row, "run_id": run_id, "report": None, "summary": "", "versions": [],
                  "problems": problems, "known": [], "images": images, "vm": None}
    else:
        result = collect(mode.runs_dir, project, row, run_id, adapter, source, mode.hosts,
                         _build_log_shower(run, run_env))
        result["images"] = images
        result["problems"] = problems + result["problems"]
    code = _report_set([result], mode, out, False, files)
    return code if lifted else max(code, 2)


def each_vm(rows, config, env, run=subprocess.run, out=say, work=None, resolve=resolve_digest, parallel=PARALLEL,
            room=None):
    """The whole set on every configured VM in turn, each run alone in `PROGON_VM_HOSTS`; the worst exit. `room`: as
    run_set's, asked of that VM alone."""
    import types
    if not config.hosts:
        raise SetError("--each-vm: no VM is configured (vm.hosts, PROGON_VM_HOSTS)")
    code = 0
    for number, host in enumerate(config.hosts, 1):
        out("e2e: VM %d of %d, %s" % (number, len(config.hosts), host))
        one = types.SimpleNamespace(root=config.root, runs_dir=config.runs_dir, hosts=[host])
        code = max(code, run_set(rows, one, dict(env, PROGON_VM_HOSTS=host), run, out, True, work,
                                 "-vm%d" % number, resolve, parallel, room=room))
    return code


def main(argv=None, run=subprocess.run, out=say):
    names = list(sys.argv[1:] if argv is None else argv)
    grouped = names == ["--group"]
    if grouped:
        names = ["python-unittest", "python-files", "shell"]
    every = "--each-vm" in names
    names = [n for n in names if n != "--each-vm"]
    try:
        names, root2 = _also_root(names)
        names, top_root = _top_root(names)
        names, parallel = _parallel(names)
        if top_root is not None:
            if every or root2 is not None or len(names) != 1:
                raise SetError("--top-root runs one row, named `project kind [args]` in one argument, alone: not "
                               "with --each-vm or --also-root")
            entry = _top_root_entry(names[0])
        elif root2 is not None:
            if every or len(names) != 1:
                raise SetError("--also-root runs one row, named `project kind [args]` in one argument, and not "
                               "with --each-vm")
            entry = _also_root_entry(names[0])
        else:
            if every and names:
                raise SetError("--each-vm runs the whole set; it takes no project names")
            rows = load(names)
        os.chdir(REPO)  # the configuration as the runs see it: they start in the repository root
        from progon.config import load_config
        config = load_config()
        if not config.hosts:
            raise SetError("no VM is configured (vm.hosts, PROGON_VM_HOSTS)")
        env = config.child_environment(dict(os.environ))  # absolute settings: every progon of the set, one context
        if grouped:
            return run_group(rows, config, env, run, out)
        if top_root is not None:
            return run_top_root(entry, top_root, config, env, run, out)
        if root2 is not None:
            if posixpath.normpath(root2) == posixpath.normpath(config.root):
                raise SetError("--also-root %s is the configured root itself: the second root is another one" % root2)
            return run_two_roots(entry, root2, config, env, run, out)
        room = pair_room(config, {project: workspace["nonce"] for project, _, _, workspace, _ in rows
                                  if workspace is not None and "nonce" in workspace})
        if every:
            return each_vm(rows, config, env, run, out, parallel=parallel, room=room)
        return run_set(rows, config, env, run, out, whole=not names, parallel=parallel, room=room)
    except (SetError, subprocess.CalledProcessError) as exc:
        sys.stderr.write("e2e: %s\n" % exc)
        return 2


def _also_root(names):
    """(the names without `--also-root ROOT2`, ROOT2): the second root of the VMs, an absolute path; None without
    the option."""
    if "--also-root" not in names:
        return names, None
    at = names.index("--also-root")
    value = names[at + 1] if at + 1 < len(names) else ""
    if not value.startswith("/"):
        raise SetError("--also-root needs the absolute path of a second root on the VMs")
    return names[:at] + names[at + 2:], value


def _parallel(names):
    """(the names without `--parallel N`, N): the run limit, PARALLEL without the option."""
    if "--parallel" not in names:
        return names, PARALLEL
    at = names.index("--parallel")
    value = names[at + 1] if at + 1 < len(names) else ""
    if not (value.isascii() and value.isdigit()) or int(value) < 1:
        raise SetError("--parallel needs a whole number of runs of 1 or more")
    return names[:at] + names[at + 2:], int(value)


if __name__ == "__main__":
    sys.exit(main())
