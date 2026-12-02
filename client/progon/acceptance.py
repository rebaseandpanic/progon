"""Accepted survivors: the identity of a mutant and the predicates every decision about one stands on.

A mutant's full fingerprint is decided here only, from three things the run kept: the adapter's part (the mutant's
`fingerprint` in report.json: where in the snapshot, what it changes, its binding area), the run's context
(`plan.json` `context`: kind, tool, working directory, sources) and the source that put the mutant's file into the
snapshot (`snapshot-files.json`). Its canonical JSON form is folded into a sha256 `digest`; two mutants are the same
exactly when their digests are equal. The current profile is never read: a run is matched in its own context.

The core reads no tool report and no source of the project: what is compared comes from those fields alone.

Also here: how many mutants of a run or a group share a digest (`multiplicity`), the short `handle` a mutant is
named by, the id of a registry entry (`entry_id`, never a handle), what a run id is decided in (`resolve`: a part
of a split run is decided in its group), whether that is finished (`readiness`) and whether it was a full run.
"""

import hashlib
import json
from collections import Counter, namedtuple
from pathlib import Path

from . import group as group_module
from . import store
from .errors import UsageError

FORMAT = 1  # the form of the canonical fingerprint; another form never matches
HANDLE_MIN = 6  # a handle has at least this many hex digits
ENTRY_PREFIX = "r"  # an entry id is `r` and hex digits: never a handle, which is hex alone
SNAPSHOT_FILES = "snapshot-files.json"


def _number(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _text(value):
    return isinstance(value, str)


def source_of(tree, origins):
    """(index, name) of the one source that put the snapshot's `tree` there, or None when `origins` (the run's
    snapshot-files.json) names none or more than one, or is not of its form: then the fingerprint is not complete."""
    if not isinstance(origins, dict) or not _text(tree):
        return None
    claims = origins.get(tree)
    if not isinstance(claims, list) or len(claims) != 1:
        return None
    claim = claims[0]
    if not isinstance(claim, list) or len(claim) != 2 or not _number(claim[0]) or not _text(claim[1]):
        return None
    return claim[0], claim[1]


def complete_place(place):
    """Whether `place` is a whole adapter part of a fingerprint (`place.fingerprint`): every part there, of its type.
    A known deletion is the replacement "", an unknown one is no fingerprint."""
    if not isinstance(place, dict) or not _number(place.get("format")):
        return False
    if not _text(place.get("mutator")) or not (place.get("scope") is None or _text(place.get("scope"))):
        return False
    area = place.get("area")
    if (not isinstance(area, dict) or area.get("kind") not in ("function", "file")
            or not _text(area.get("digest")) or not area["digest"].startswith("sha256:")
            or ("path" in area and not isinstance(area["path"], list))):
        return False
    if area["kind"] == "function" and "path" not in area:
        return False  # a Python function's area has its path, [] for a function of the module
    position = place.get("position")
    if not isinstance(position, dict) or not _number(position.get("line")) or position["line"] < 0:
        return False
    if position.get("whole_lines") is not True and not (_number(position.get("start"))
                                                         and _number(position.get("end"))):
        return False
    gaps = place.get("gaps")
    if not isinstance(gaps, list) or not all(_number(gap) for gap in gaps):
        return False
    return _text(place.get("fragment")) and _text(place.get("replacement")) and bool(
        _text(place.get("tree")) and place["tree"])


def complete_form(form):
    """Whether `form` is a whole canonical fingerprint (`canonical`), as a registry entry keeps it."""
    if not isinstance(form, dict) or form.get("format") != FORMAT or not _number(form.get("format")):
        return False
    if not all(_text(form.get(key)) for key in ("kind", "tool", "workdir")):
        return False
    if not _text(form.get("file")) or not form["file"]:
        return False
    source = form.get("source")
    if not isinstance(source, dict) or not all(_text(source.get(key)) for key in ("dest", "repo", "name")):
        return False
    return complete_place(form.get("place"))


def canonical(mutant, context, origins):
    """The canonical full fingerprint of `mutant` (a report mutant) in a run with `context` (plan.json `context`) and
    `origins` (snapshot-files.json), or None when it is not complete: no whole adapter fingerprint, no context or one
    without its kind, tool, working directory or the file's source, or not exactly one source for its file."""
    place = mutant.get("fingerprint")
    if not complete_place(place) or not isinstance(context, dict):
        return None
    found = source_of(place["tree"], origins)
    if found is None:
        return None
    index, name = found
    sources = context.get("sources")
    if not isinstance(sources, list) or not 0 <= index < len(sources) or not isinstance(sources[index], dict):
        return None
    source = sources[index]
    form = {
        "format": FORMAT,
        "kind": context.get("kind"),
        "tool": context.get("tool"),
        "workdir": context.get("workdir"),
        "file": mutant.get("file"),
        "source": {"dest": source.get("dest"), "repo": source.get("repo"), "name": name},
        "place": place,
    }
    return form if complete_form(form) else None


def digest_of(form):
    """`sha256:<hex>` of a canonical fingerprint's JSON (sorted keys, no spaces)."""
    text = json.dumps(form, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def digest(mutant, context, origins):
    """The digest of `mutant`'s full fingerprint, or None when the fingerprint is not complete."""
    form = canonical(mutant, context, origins)
    return None if form is None else digest_of(form)


def entry_id(digest_text):
    """The id of a registry entry for the fingerprint `digest_text`: `r` and its hex digits."""
    return ENTRY_PREFIX + digest_text.split(":", 1)[1]


def is_entry_id(text):
    return text.startswith(ENTRY_PREFIX)


def multiplicity(digests):
    """{digest: how many mutants have it} over every mutant of a run or of every part of a group; None (no complete
    fingerprint) is not counted."""
    return Counter(d for d in digests if d is not None)


def _handle_hash(part, mutant_id):
    key = "%s\0%s" % ("" if part is None else part, mutant_id)
    return hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest()


def handles(keys):
    """{(part, mutant id): handle} for every mutant of a run (part None) or a group (part numbers): at least
    HANDLE_MIN hex digits of sha256(part \\0 id), longer where needed to tell it from every other key's."""
    hashes = {key: _handle_hash(*key) for key in keys}
    ordered = sorted(set(hashes.values()))
    length = {}
    for position, value in enumerate(ordered):
        common = 0
        for neighbour in (ordered[position - 1] if position else None,
                          ordered[position + 1] if position + 1 < len(ordered) else None):
            if neighbour is not None:
                same = 0
                while same < len(value) and value[same] == neighbour[same]:
                    same += 1
                common = max(common, same)
        length[value] = min(len(value), max(HANDLE_MIN, common + 1))
    return {key: value[:length[value]] for key, value in hashes.items()}


# What a run id is decided in: a run alone, or the group of a part. `parts` are (part number or None, run directory);
# `asked` is the directory the id named (a part stays a part for what is shown).
Decision = namedtuple("Decision", "kind id directory parts asked")


def resolve(config, ref):
    """The Decision a run id, a group id or a part id is decided in: a part's is its group's."""
    kind, directory = store.resolve(config.runs_dir, config.groups_dir, ref)
    asked = directory
    if kind == "run":
        plan = store.read_json(directory / "plan.json")
        info = plan.get("group")
        if not info:
            return Decision("run", directory.name, directory, [(None, directory)], asked)
        directory = Path(config.groups_dir) / info["id"]
        if not (directory / group_module.GROUP_FILE).is_file():
            raise UsageError("the run %s is part %s of the group %s, which is no longer there"
                             % (asked.name, info.get("part"), info["id"]))
    group = group_module.load(directory)
    parts = [(info["part"], Path(config.runs_dir) / info["run_id"]) for info in group["parts"]]
    return Decision("group", group["group_id"], directory, parts, asked)


def run_status(run_dir):
    """`finished`, `running`, `starting`, `lost` (its supervisor is gone without a result) or `unknown` (its pid runs
    a process that cannot be proven to be its supervisor), from the run's state.json."""
    state = store.settled_state(run_dir)
    status = state.get("status", "unknown")
    if status != "finished" and not store.run_alive(state):
        status = "unknown" if store.unidentified(state) else "lost"
    return status


def readiness(decision):
    """(finished, why not): finished only when the run, or every part of the group, has the status `finished`; else
    the text naming each part that is not."""
    waiting = []
    for number, run_dir in decision.parts:
        status = run_status(run_dir)
        if status != "finished":
            name = run_dir.name if number is None else "part %s (%s)" % (number, run_dir.name)
            waiting.append("%s is %s" % (name, status))
    if not waiting:
        return True, None
    return False, "; ".join(waiting)


def contexts(decision):
    """{run directory: its plan's context, or None for a run without one (it is never matched nor accepted)}."""
    found = {}
    for _, run_dir in decision.parts:
        plan_path = run_dir / "plan.json"
        plan = store.read_json(plan_path) if plan_path.is_file() else {}
        context = plan.get("context")
        found[run_dir] = context if isinstance(context, dict) else None
    return found


def full_run(decision):
    """Whether the run, or every part of the group, was a full run (`--full`, its context's mode `full`)."""
    found = contexts(decision)
    return bool(found) and all(c is not None and c.get("mode") == "full" for c in found.values())


def origins_of(run_dir):
    """The run's snapshot-files.json, or None when it has none."""
    path = Path(run_dir) / SNAPSHOT_FILES
    return store.read_json(path) if path.is_file() else None
