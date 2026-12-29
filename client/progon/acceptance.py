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

And the matching of the registry's entries with a run's mutants (`match`): the class of each survivor in the view of
survivors (to review, accepted, ambiguous), the state of each entry (matched, ambiguous, stale, not in the run), the
counters of the view (`tally`) and the lines that end it (`tail_lines`). What later runs measured of an entry's
mutant and which entries are stale are given to `match`: `history` reads the first from the local history of runs,
`stale` decides the second.
"""

import calendar
import hashlib
import json
import math
import os
import stat
import time
from collections import Counter, namedtuple
from pathlib import Path, PurePosixPath

from . import group as group_module
from . import model, snapshot, store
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
        if not info or info.get("independent"):
            return Decision("run", directory.name, directory, [(None, directory)], asked)
        directory = Path(config.groups_dir) / info["id"]
        if not (directory / group_module.GROUP_FILE).is_file():
            raise UsageError("the run %s is part %s of the group %s, which is no longer there"
                             % (asked.name, info.get("part"), info["id"]))
    group = group_module.load(directory)
    if group.get("independent"):
        raise UsageError("mutation decisions use a part run id (progon status %s lists the ids)" % group["group_id"])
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


def readiness(decision, finishing=None, observed=None):
    """(finished, why not): finished only when the run, or every part of the group, has the status `finished`; else
    the text naming each part that is not. `finishing`: the directory of the run whose own supervisor asks, its report
    written and its state about to say `finished`: finished. `observed` (observe): the statuses come from it, not read
    again, and a finished part without a readable report there is not finished either."""
    waiting = []
    for number, run_dir in decision.parts:
        name = run_dir.name if number is None else "part %s (%s)" % (number, run_dir.name)
        if observed is not None:
            status, report = observed.get(run_dir, ("unknown", None))
            if status == "finished" and report is None:
                waiting.append("%s has no readable report" % name)
                continue
        else:
            status = "finished" if run_dir == finishing else run_status(run_dir)
        if status != "finished":
            waiting.append("%s is %s" % (name, status))
    if not waiting:
        return True, None
    return False, "; ".join(waiting)


def observe(decision, finishing=None, report=None):
    """{run directory: (status, report or None)} of the run, or of every part of the group: each one's status is read
    first, then its report, only when it is finished. The view of survivors decides its filter and takes its reports
    from one such observation: a part that finishes meanwhile is seen as not finished, never as finished without its
    report. `finishing` and `report`: the run whose own supervisor ends it, finished with that report."""
    seen = {}
    for _, run_dir in decision.parts:
        if run_dir == finishing:
            seen[run_dir] = ("finished", report if report is not None else _read_report(run_dir))
            continue
        status = run_status(run_dir)
        seen[run_dir] = (status, _read_report(run_dir) if status == "finished" else None)
    return seen


def observed_parts(parts):
    """The observation (observe) that a group's parts (group.Part, each read state first) already are."""
    return {part.run_dir: (part.status, part.report) for part in parts}


def contexts(decision):
    """{run directory: its plan's context, or None for a run without one (it is never matched nor accepted)}.

    A run made with a profile outside the repository it snapshotted is read as a run of that repository's profile
    (registry.owned): its registry is the repository's, and its mutants match the entries of the repository's runs."""
    from . import registry  # local import: registry reads this module
    found, seen, memo = {}, {}, {}
    for _, run_dir in decision.parts:
        plan_path = run_dir / "plan.json"
        plan = store.read_json(plan_path) if plan_path.is_file() else {}
        context = plan.get("context")
        if not isinstance(context, dict):
            found[run_dir] = None
            continue
        key = json.dumps(context, sort_keys=True)  # the parts of a group share one: its owner is asked once
        if key not in seen:
            seen[key] = registry.owned(context, memo)
        found[run_dir] = seen[key]
    return found


def full_run(decision):
    """Whether the run, or every part of the group, was a full run (`--full`, its context's mode `full`)."""
    found = contexts(decision)
    return bool(found) and all(c is not None and c.get("mode") == "full" for c in found.values())


def origins_of(run_dir):
    """The run's snapshot-files.json, or None when it has none."""
    path = Path(run_dir) / SNAPSHOT_FILES
    return store.read_json(path) if path.is_file() else None


# The class of a Survived mutant in the view of survivors: each is in exactly one.
REVIEW = "review"  # to review: no entry, no full fingerprint, or an entry a later run disproved or cannot confirm
ACCEPTED = "accepted"  # the one mutant of the run an entry matched: hidden
AMBIGUOUS = "ambiguous"  # an entry matched more than one mutant of the run: each shown, whatever else is known
# The state of a registry entry in a run.
MATCHED = "matched"  # exactly one mutant of the run has its fingerprint
ENTRY_AMBIGUOUS = "ambiguous"  # more than one mutant of the run has its fingerprint
STALE = "stale"  # its file is gone from a full run that would have mutated it (decided elsewhere)
NOT_IN_RUN = "not in run"  # anything else: it hides nothing
# What later runs measured of an entry's mutant (`match`'s `history`): (KILLED or TIMEOUT, the id of that run), or
# UNVERIFIABLE (a later run has mutants of the file without fingerprints: whether it measured it is not known).
KILLED = "killed"
TIMEOUT = "timeout"
UNVERIFIABLE = "history unverifiable"

SURVIVED = "Survived"
NO_COVERAGE = "NoCoverage"

# A Survived mutant's place in the view: its class, the id of the entry it matched (None: none), and the history's
# mark of that entry (None: nothing against it).
Verdict = namedtuple("Verdict", "cls entry mark")
# `mutants`: {key: Verdict} of every Survived mutant; `entries`: {entry id: state} of every entry.
Matching = namedtuple("Matching", "mutants entries")
# The counters of a view of survivors: N, K, A, U, C and S.
Counts = namedtuple("Counts", "survived review accepted ambiguous no_coverage stale")


def match(mutants, entries, history=None, stale=()):
    """The Matching of the registry's `entries` with `mutants`, (key, status, digest or None) of every mutant of the
    run, or of every part of the group, whatever its status. An entry matches the mutants whose digest is its
    `digest`, nothing else: not by order, line or the run's selection. Only a Survived mutant that is the one match of
    its entry, with no mark of `history` ({entry id: mark}) against it, is accepted; when more mutants match, each
    Survived one is ambiguous (its mark kept). `stale`: ids of entries found stale, used only for an entry no mutant
    matched. One pass over each, by a dictionary of digests."""
    history = history or {}
    stale = set(stale)
    mutants = list(mutants)
    by_digest = {}
    for entry in entries:
        by_digest.setdefault(entry["digest"], entry)
    count = multiplicity(found for _, _, found in mutants)
    verdicts = {}
    for key, status, found in mutants:
        if status != SURVIVED:
            continue
        entry = by_digest.get(found) if found is not None else None
        if entry is None:
            verdicts[key] = Verdict(REVIEW, None, None)
            continue
        mark = history.get(entry["id"])
        if count[found] > 1:
            verdicts[key] = Verdict(AMBIGUOUS, entry["id"], mark)
        else:
            verdicts[key] = Verdict(REVIEW if mark is not None else ACCEPTED, entry["id"], mark)
    states = {}
    for entry in entries:
        matched = count.get(entry["digest"], 0)
        states[entry["id"]] = (ENTRY_AMBIGUOUS if matched > 1 else MATCHED if matched == 1
                               else STALE if entry["id"] in stale else NOT_IN_RUN)
    return Matching(verdicts, states)


def in_view(file, file_filter):
    """Whether a mutant or entry of `file` is in the view `show --survived [FILE]` narrows to: its file contains it."""
    return not file_filter or file_filter in file


def tally(matching, mutants, entries, file_filter=None):
    """The Counts of the view: `mutants` are (key, status, file) of every mutant, `entries` the registry's entries;
    the file filter narrows both. N counts the Survived mutants, each in one of K, A, U; C the NoCoverage ones (never
    in N); S the stale entries."""
    survived = review = accepted = ambiguous = no_coverage = 0
    for key, status, file in mutants:
        if not in_view(file, file_filter):
            continue
        if status == NO_COVERAGE:
            no_coverage += 1
        elif status == SURVIVED:
            survived += 1
            cls = matching.mutants[key].cls
            review += cls == REVIEW
            accepted += cls == ACCEPTED
            ambiguous += cls == AMBIGUOUS
    stale_count = sum(1 for entry in entries if matching.entries.get(entry["id"]) == STALE
                      and in_view((entry.get("readable") or {}).get("file") or "", file_filter))
    return Counts(survived, review, accepted, ambiguous, no_coverage, stale_count)


def mark_text(mark):
    """The mark of a survivor's line: `killed <run>`, `timeout <run>` or `history unverifiable`; "" for none."""
    if mark is None:
        return ""
    return mark if mark == UNVERIFIABLE else "%s %s" % mark


def counts_line(counts):
    """`survived N: to review K · accepted A · ambiguous U`, then `no coverage C` when C > 0, and when K, U and C are
    0 that the queue of review is empty."""
    text = "survived %d: to review %d · accepted %d · ambiguous %d" % (
        counts.survived, counts.review, counts.accepted, counts.ambiguous)
    if counts.no_coverage:
        text += " · no coverage %d" % counts.no_coverage
    if not (counts.review or counts.ambiguous or counts.no_coverage):
        text += " · nothing to review"
    return text


HIDDEN_WHEN_FINISHED = "accepted survivors are hidden once the run is finished"
NO_NAMED_DATA = "survived: no data per mutant in this run (data %s): nothing can be told accepted or to review"


def tail_lines(run, counts=None, completeness=None, warnings=(), unfinished=None):
    """The lines that end a view of survivors and a finished run's summary, in this order: each warning about the
    registry; then, for a run (or group) not finished, the one line that accepted survivors are hidden once it is
    (`unfinished`: what is not finished, naming the part); for data with no mutant by name (`completeness` counter or
    none), that line instead of the counters; else the counters, `S stale — progon show <run> --accepted` when S > 0,
    and the two hints: the reasons of the accepted ones and how to accept a survivor."""
    lines = list(warnings)
    if unfinished is not None:
        return lines + ["%s (%s)" % (HIDDEN_WHEN_FINISHED, unfinished)]
    if completeness in (model.COUNTER, model.NONE):
        return lines + [NO_NAMED_DATA % completeness]
    lines.append(counts_line(counts))
    if counts.stale:
        lines.append("%d stale — progon show %s --accepted" % (counts.stale, run))
    lines.append("%d accepted — reasons: progon show %s --accepted" % (counts.accepted, run))
    lines.append('to accept a survivor: progon accept %s <handle>... --reason "..."' % run)
    return lines


ENTRY_DATE = "%Y-%m-%dT%H:%M:%SZ"  # an entry's `date`, UTC, as `accept` writes it


def entry_time(entry):
    """The time (seconds since the epoch) of an entry's `date`, or None when it is not of its form."""
    try:
        return calendar.timegm(time.strptime(entry.get("date") or "", ENTRY_DATE))
    except ValueError:
        return None


def _finished_second(finished):
    """The whole second a run finished in: an entry's date has no finer time, so a run is later than an entry only
    when it finished in a later second (a kill within the second the entry was accepted in is not later). None (a time
    not known) is later than every entry."""
    return math.inf if finished is None else int(finished)


BROKEN = "broken"  # a run of the history whose state.json is missing, not JSON, not an object, or without a time


def _json_object(path):
    """The JSON object at `path`, or None: missing, unreadable, not JSON, or not an object."""
    try:
        found = store.read_json(path)
    except (OSError, ValueError):
        return None
    return found if isinstance(found, dict) else None


def _a_time(value):
    """`value` when it is a finite number of seconds, else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return value


def _history_status(run_dir):
    """(status, when) of a run of the history: (`finished`, its finished time) from a state.json of its form;
    (BROKEN, the mtime of state.json, or None when even that cannot be read) when the state is missing, not an object
    or says finished without a finite time; another status (the run is not counted) with None."""
    path = Path(run_dir) / "state.json"
    state = _json_object(path)
    if state is not None:
        try:
            status = run_status(run_dir)
        except (OSError, ValueError, AttributeError):  # changed under us into something else: as broken
            status = BROKEN
        if status == "finished":
            finished = _a_time(state.get("finished"))
            if finished is not None:
                return "finished", finished
        elif status != BROKEN:
            return status, None
    try:
        return BROKEN, _a_time(path.stat().st_mtime)
    except OSError:
        return BROKEN, None


def _report_state(run_dir, *, retiring=False):
    """Report state and decoded document. Malformed mutation records can still have readable metadata, but raise
    during retirement so the cache entry is kept."""
    path = Path(run_dir) / "report.json"
    try:
        if not path.is_file():
            return "missing", None
        report = model.read_report(path)
    except model.LegacyCompletenessError as exc:
        # Keep the unreadable mark on retirement, even when only the report names the project and kind.
        return "unreadable", exc.report
    except (OSError, ValueError):
        return "unreadable", None
    try:
        model.validate_mutation_records(report.get("mutation"), path)
    except ValueError:
        if retiring:
            raise
        return "unreadable", report
    return "ok", report


def _files_of(report):
    """The files the report has mutants of."""
    mutants = (report.get("mutation") or {}).get("mutants") or []
    return {m.get("file") for m in mutants if isinstance(m, dict)}


# What one run or group of the history says: `id` the run's or group's, `finished` when (None: not known), `measured`
# (mutant, its digest or None) of what could be read in its runs' contexts, `files` those whose mutants cannot be told
# (no plan to read a fingerprint in), `unreadable` whether something it measured cannot be read at all.
Evidence = namedtuple("Evidence", "id finished measured files unreadable")


def _part_evidence(run_dir, status, memo=None, *, retiring=False):
    """(measured, files, unreadable) of one run of a counted run or group, `status` its _history_status: a finished
    one with its plan's context is read mutant by mutant; one whose state is broken, or whose plan cannot be read, only
    tells the files of its report; a report missing or unreadable tells nothing that can be read. The context is read
    as `contexts` reads it (registry.owned; `memo` its answers over many runs), so a run of a temporary profile has the
    digests the same mutants have in the runs of the repository's profile."""
    from . import registry  # local import: registry reads this module
    report_state, report = _report_state(run_dir, retiring=retiring)
    if report_state != "ok":
        return [], set(), True
    plan = _json_object(Path(run_dir) / "plan.json")
    context = (plan or {}).get("context")
    if status != "finished" or not isinstance(context, dict):
        return [], _files_of(report), False
    try:
        origins = origins_of(run_dir)
    except (OSError, ValueError):
        return [], _files_of(report), False
    mutants = model.outcomes((report.get("mutation") or {}).get("mutants") or [])
    context = registry.owned(context, memo)
    return [(mutant, digest(mutant, context, origins)) for mutant in mutants], set(), False


def _parts_of_groups(groups_dir):
    """The run ids every group.json that can be read names as its parts, whatever its project and kind."""
    found = set()
    for directory in sorted(groups_dir.iterdir()) if groups_dir.is_dir() else ():
        info = _json_object(directory / group_module.GROUP_FILE)
        if (info or {}).get("independent"):
            continue
        parts = (info or {}).get("parts")
        if isinstance(parts, list):
            found.update(p["run_id"] for p in parts if isinstance(p, dict) and isinstance(p.get("run_id"), str))
    return found


def _run_evidence(run_dir, parts_of_groups, want=None, since=None, memo=None, *, retiring=False):
    """(project, kind, Evidence) of a run that is no part of a group, or None when it is not one of the history: not
    of `want` (project, kind) when given, not finished in a second after `since` when given, or not counted at all.

    A part of a group is never one on its own. A run whose plan cannot be read counts when its report's meta names
    the project and kind (its mutants' files only), unless a group.json names it as a part (`parts_of_groups`): then
    it is that group's part, read only with it. A run whose state is broken counts by the mtime of its state.json
    (unknown without it) with its report's files only; one that never wrote a report measured nothing to read."""
    plan = _json_object(run_dir / "plan.json")
    if plan is not None:
        membership = plan.get("group")
        if membership and not (isinstance(membership, dict) and membership.get("independent")):
            return None
        project, kind = plan.get("project"), plan.get("kind")
    else:
        if run_dir.name in parts_of_groups:
            return None
        _, report = _report_state(run_dir)
        meta = (report or {}).get("meta")
        if not isinstance(meta, dict):
            return None
        project, kind = meta.get("project"), meta.get("kind")
    if not isinstance(project, str) or not isinstance(kind, str) or (want is not None and (project, kind) != want):
        return None
    status, finished = _history_status(run_dir)
    if status not in ("finished", BROKEN) or (since is not None and _finished_second(finished) <= since):
        return None
    if status == BROKEN and _report_state(run_dir)[0] == "missing":
        return None
    measured, files, unreadable = _part_evidence(run_dir, status, memo, retiring=retiring)
    return project, kind, Evidence(run_dir.name, finished, measured, files, unreadable)


def _group_evidence(directory, runs_dir, want=None, since=None, memo=None, *, retiring=False):
    """(project, kind, Evidence) of a group whose parts are all finished (when its last part finished), or None: not
    of `want`, not finished after `since` (each when given), a group.json that cannot be read (not known to be of
    any project and kind), or a part not finished. A part without a readable report leaves the rest read."""
    if not (directory / group_module.GROUP_FILE).is_file():
        return None
    info = _json_object(directory / group_module.GROUP_FILE)
    if info is None or info.get("independent"):
        return None
    project, kind = info.get("project"), info.get("kind")
    if not isinstance(project, str) or not isinstance(kind, str) or (want is not None and (project, kind) != want):
        return None
    parts = info.get("parts")
    if not isinstance(parts, list) or not parts or not all(isinstance(p, dict) and isinstance(p.get("run_id"), str)
                                                            for p in parts):
        return None
    statuses = [(runs_dir / part["run_id"],) + _history_status(runs_dir / part["run_id"]) for part in parts]
    if any(status not in ("finished", BROKEN) for _, status, _ in statuses):
        return None
    times = [finished for _, _, finished in statuses]
    finished = None if None in times else max(times)
    if since is not None and _finished_second(finished) <= since:
        return None
    measured, files, unreadable = [], set(), False
    for run_dir, status, _ in statuses:
        found, its_files, its_unreadable = _part_evidence(run_dir, status, memo, retiring=retiring)
        measured += found
        files |= its_files
        unreadable = unreadable or its_unreadable
    return project, kind, Evidence(info.get("group_id", directory.name), finished, measured, files, unreadable)


def _evidence(config, project, kind, since, skip):
    """The Evidence of every run of `project` and `kind` in the cache that is no part of a group, and of every group of
    them whose parts are all finished, that finished in a second after `since`; not those whose directory is in
    `skip` (_run_evidence, _group_evidence: read errors are each candidate's own). One the run cache's cleanup removed
    while it was read is left out: the cleanup kept its evidence before (kept_evidence, read after this)."""
    runs_dir, groups_dir = Path(config.runs_dir), Path(config.groups_dir)
    parts_of_groups = _parts_of_groups(groups_dir)
    memo = {}  # registry.owned's working trees, asked once for all the runs
    for run_dir in sorted(runs_dir.iterdir()) if runs_dir.is_dir() else ():
        if run_dir in skip or not run_dir.is_dir():
            continue
        found = _run_evidence(run_dir, parts_of_groups, (project, kind), since, memo)
        if found is not None and run_dir.is_dir():
            yield found[2]
    for directory in sorted(groups_dir.iterdir()) if groups_dir.is_dir() else ():
        if directory in skip:
            continue
        found = _group_evidence(directory, runs_dir, (project, kind), since, memo)
        if found is not None and (directory / group_module.GROUP_FILE).is_file():
            yield found[2]


# The evidence of runs and groups the run cache's cleanup removed (progon.retention): what `history` would have read
# in them, kept per project and kind in <home>/evidence/<project>/<kind>.json (out of <home>/state/, whose directories
# are projects' own), format 1: {"format": 1, "project", "kind", "kills": [[digest, "Killed" or "Timeout", run id,
# finished]...], "unknown": [[file, run id, finished]...], "unreadable": [run id, finished] or null}. Each fingerprint,
# each file and the unreadable mark keep only their latest run (finished null: a time not known, later than every
# other): `history` reads no more of them, so the file does not grow with runs that measured the same again. Only the
# cleanup writes it, under its lock; a file that cannot be read is never written over.
EVIDENCE_DIR = "evidence"
EVIDENCE_FORMAT = 1
MEASURED_KILLS = ("Killed", "Timeout")


def evidence_path(home, project, kind):
    return Path(home) / EVIDENCE_DIR / project / ("%s.json" % kind)


def _can_create_evidence(path):
    """Check permissions on the existing ancestor that must accept a new directory or temporary file."""
    for parent in path.parents:
        try:
            mode = parent.stat().st_mode
        except FileNotFoundError:
            if parent.is_symlink():  # mkdir cannot replace a dangling link
                return False
            continue
        except OSError:
            return False
        return stat.S_ISDIR(mode) and os.access(parent, os.W_OK | os.X_OK,
                                               effective_ids=os.access in os.supports_effective_ids)
    return False


def _compact(evidence):
    """The record of one Evidence: what `history` reads of it."""
    statuses = {}  # one per fingerprint, as `history` reads a run: Killed before Timeout
    for mutant, found in evidence.measured:
        if found is not None and mutant.get("status") in MEASURED_KILLS:
            statuses[found] = min(statuses.get(found, mutant["status"]), mutant["status"])
    kills = sorted(statuses.items())
    unknown = {mutant.get("file") for mutant, found in evidence.measured if found is None} | set(evidence.files)
    return {"id": evidence.id, "finished": evidence.finished, "kills": [list(kill) for kill in kills],
            "unknown": sorted(unknown, key=lambda file: (file is None, str(file))),
            "unreadable": bool(evidence.unreadable)}


def _later(finished, than):
    """Whether a run that finished at `finished` is later than one at `than` (None: a time not known, the latest)."""
    return than is not None and (finished is None or finished > than)


def _empty_store(project, kind):
    return {"format": EVIDENCE_FORMAT, "project": project, "kind": kind, "kills": [], "unknown": [],
            "unreadable": None}


def _a_finished(value):
    """(of its form, the time): a stored `finished`, a finite number or null."""
    if value is None:
        return True, None
    found = _a_time(value)
    return found is not None, found


def _store_of(found, project, kind):
    """The evidence store `found` as it is, or None when it is not of its form (or of another project or kind)."""
    if not isinstance(found, dict) or found.get("format") != EVIDENCE_FORMAT or found.get("project") != project \
            or found.get("kind") != kind:
        return None
    kills, unknown, unreadable = found.get("kills"), found.get("unknown"), found.get("unreadable")
    if not isinstance(kills, list) or not isinstance(unknown, list):
        return None
    for kill in kills:
        if not (isinstance(kill, list) and len(kill) == 4 and isinstance(kill[0], str) and kill[1] in MEASURED_KILLS
                and isinstance(kill[2], str) and _a_finished(kill[3])[0]):
            return None
    for item in unknown:
        if not (isinstance(item, list) and len(item) == 3 and (item[0] is None or isinstance(item[0], str))
                and isinstance(item[1], str) and _a_finished(item[2])[0]):
            return None
    if unreadable is not None and not (isinstance(unreadable, list) and len(unreadable) == 2
                                       and isinstance(unreadable[0], str) and _a_finished(unreadable[1])[0]):
        return None
    return found


def _load_store(path, project, kind):
    """(store, readable): the evidence store at `path`; an empty one when nothing is there; (None, False) when what
    is there cannot be read or is not of its form."""
    if not os.path.lexists(path):
        return _empty_store(project, kind), True
    store_found = _store_of(_json_object(path), project, kind) if path.is_file() else None
    return (store_found, True) if store_found is not None else (None, False)


def _add(evidence_store, record):
    """Put `record` (_compact) into the store: each fingerprint, file and the unreadable mark keep their latest run."""
    finished, run_id = record["finished"], record["id"]
    kills = {kill[0]: kill for kill in evidence_store["kills"]}
    for digest, status in record["kills"]:
        held = kills.get(digest)
        if held is None or _later(finished, held[3]) or held[2] == run_id:
            kills[digest] = [digest, status, run_id, finished]
    unknown = {(item[0],): item for item in evidence_store["unknown"]}
    for file in record["unknown"]:
        held = unknown.get((file,))
        if held is None or _later(finished, held[2]) or held[1] == run_id:
            unknown[(file,)] = [file, run_id, finished]
    unreadable = evidence_store["unreadable"]
    if record["unreadable"] and (unreadable is None or _later(finished, unreadable[1]) or unreadable[0] == run_id):
        unreadable = [run_id, finished]
    return dict(evidence_store, kills=sorted(kills.values()),
                unknown=sorted(unknown.values(), key=lambda item: (item[0] is None, str(item[0]))),
                unreadable=unreadable)


UNREADABLE_RECORD = {"id": None, "finished": None, "kills": [], "unknown": [], "unreadable": True}


def kept_evidence(config, project, kind):
    """The records the cleanup kept of `project` and `kind`, one per kept kill, file and unreadable mark; one
    unreadable record of no known time (later than every entry) when the file cannot be read."""
    evidence_store, readable = _load_store(evidence_path(config.home, project, kind), project, kind)
    if not readable:
        return [UNREADABLE_RECORD]
    records = [{"id": run_id, "finished": finished, "kills": [[digest, status]], "unknown": [], "unreadable": False}
               for digest, status, run_id, finished in evidence_store["kills"]]
    records += [{"id": run_id, "finished": finished, "kills": [], "unknown": [file], "unreadable": False}
                for file, run_id, finished in evidence_store["unknown"]]
    if evidence_store["unreadable"] is not None:
        run_id, finished = evidence_store["unreadable"]
        records.append(dict(UNREADABLE_RECORD, id=run_id, finished=finished))
    return records


def keep_evidence(config, unit_kind, path, dry_run=False, groups=None):
    """Before the cleanup removes a run or a group (`unit_kind` "run" or "group") whole: add what `history` would read
    of it to the evidence file of its project and kind. True when it is kept or there is nothing to keep (not a run
    or group of the history, a project or kind no profile can have, or nothing a mark is made of); False when the file
    cannot be read (it is not written over, and the run or group is not removed whole). A report whose mutants are
    not of their form is an error of the read (ValueError), not a crash of the cleanup. `dry_run`: the same answer,
    nothing written. `groups`: a dict a pass keeps between calls, which then reads the groups' parts once."""
    path = Path(path)
    try:
        if unit_kind == "group":
            info = _json_object(path / group_module.GROUP_FILE) or {}
            if info.get("independent"):
                found = [_run_evidence(Path(config.runs_dir) / part["run_id"], (), retiring=True)
                         for part in info["parts"]]
            else:
                found = [_group_evidence(path, Path(config.runs_dir), retiring=True)]
        else:
            groups = {} if groups is None else groups
            if "parts" not in groups:
                groups["parts"] = _parts_of_groups(Path(config.groups_dir))
            found = [_run_evidence(path, groups["parts"], retiring=True)]
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("%s: a report not of its form: %s" % (path, exc)) from exc
    return all(_keep_record(config, value, path, dry_run) for value in found if value is not None)


def _keep_record(config, found, path, dry_run):
    from .profile import NAME_RE  # profile reaches the command line, which imports this module

    project, kind, evidence = found
    if not NAME_RE.match(project) or not NAME_RE.match(kind):
        return True
    try:
        record = _compact(evidence)
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("%s: a report not of its form: %s" % (path, exc)) from exc
    if not (record["kills"] or record["unknown"] or record["unreadable"]):
        return True
    target = evidence_path(config.home, project, kind)
    evidence_store, readable = _load_store(target, project, kind)
    if not readable:
        return False
    merged = _add(evidence_store, record)
    if _store_of(merged, project, kind) is None:
        # what it would write is not of the store's form (a report's field of another type): the store stays readable
        raise ValueError("%s: a report not of its form: its evidence is not of the evidence file's" % path)
    if dry_run:
        return _can_create_evidence(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    store.write_json(target, merged)
    return True


def history(config, project, kind, entries, skip=()):
    """{entry id: mark} of what later runs measured of each of `entries` (those that would hide a mutant): runs and
    whole groups of the same `project` and `kind` in the local history that finished in a second after the entry's
    own date (_evidence), and those the run cache's cleanup removed (kept_evidence). (KILLED or TIMEOUT, the id of the
    last such run that measured the entry's fingerprint so) when one did, whatever else; else UNVERIFIABLE when one
    has a mutant of the entry's file without a full fingerprint (an earlier version of an adapter, a tool that gives
    none, a run whose plan or state cannot be read), or when what one measured cannot be read at all (a report broken
    or gone, an evidence file that cannot be read: every entry before it); else nothing for it. A time not known
    counts as later than every entry. An entry whose date is not of its form counts every run. Runs in `skip` (the
    run asked about) are not read; with no entries, nothing is. Each run is read once, and each entry compared once
    with the latest second of such unknown evidence of its file."""
    if not entries:
        return {}
    times = {entry["id"]: entry_time(entry) or 0 for entry in entries}
    by_digest = {entry["digest"]: entry for entry in entries}
    files = {entry["id"]: (entry.get("fingerprint") or {}).get("file") or (entry.get("readable") or {}).get("file")
             for entry in entries}
    since = min(times.values())
    records = [_compact(evidence) for evidence in _evidence(config, project, kind, since, set(skip))]
    asked = {Path(path).name for path in skip}  # a run or group still here is read from its directory, or not at all
    records += [r for r in kept_evidence(config, project, kind)
                if _finished_second(r["finished"]) > since and r["id"] not in asked]
    kills = {}
    unknown = {}  # {file: the latest second a run measured a mutant of it that cannot be told}
    unreadable = -1  # the latest second of a run whose measurements cannot be read
    for record in records:
        second = _finished_second(record["finished"])
        if record["unreadable"]:
            unreadable = max(unreadable, second)
        for file in record["unknown"]:
            unknown[file] = max(unknown.get(file, -1), second)
        for found, status in record["kills"]:
            entry = by_digest.get(found)
            if entry is None or second <= times[entry["id"]]:
                continue
            when = math.inf if record["finished"] is None else record["finished"]
            held = kills.get(entry["id"])
            if held is None or when > held[0]:
                kills[entry["id"]] = (when, (KILLED if status == "Killed" else TIMEOUT, record["id"]))
    marks = {entry_id: UNVERIFIABLE for entry_id, file in files.items()
             if max(unknown.get(file, -1), unreadable) > times[entry_id]}
    marks.update({entry_id: mark for entry_id, (_, mark) in kills.items()})
    return marks


def _name_in(tree, dest):
    """The name inside a source after removing the normalized destination from the snapshot's path `tree`."""
    if not dest.parts:
        return tree
    prefix = dest.as_posix() + "/"
    return tree[len(prefix):] if tree.startswith(prefix) else None


def _gone_from(form, run_context, origins):
    """Whether the file of the entry's canonical fingerprint `form` is gone from a run in `run_context` with
    `origins`: the run has the entry's working directory and source (its `dest` and repository), the entry's path in
    the snapshot is not in the run's snapshot-files.json, and its name in the source (the path without `dest`) is not
    excluded by that source's `exclude`."""
    if not isinstance(run_context, dict) or not isinstance(origins, dict):
        return False
    if run_context.get("workdir") != form["workdir"]:
        return False
    dest = PurePosixPath(form["source"]["dest"])
    source = next((s for s in run_context.get("sources") or [] if isinstance(s, dict) and _text(s.get("dest"))
                   and s.get("repo") == form["source"]["repo"] and PurePosixPath(s["dest"]) == dest), None)
    if source is None:
        return False
    tree = form["place"]["tree"]
    if tree in origins:
        return False
    name = _name_in(tree, dest)
    return name is not None and not snapshot.excluded(name, source.get("exclude") or [])


def stale(decision, entries, mutant_files, complete):
    """The ids of the `entries` (none of which a mutant matched) that are stale: only when every condition holds at
    once. The run, or every part of the group, is a full run (`--full`, no targets); its data is `complete` and its
    report (each part's) carries fingerprints, at least one mutant with its place (`complete` says both); the run
    (each part) has the entry's working directory and source; the entry's file is not in the snapshot of that source
    (snapshot-files.json) and its name in the source is not excluded; and no mutant of the run is of that file
    (`mutant_files`: the `file` of every mutant). Anything else is "not in the run": a diff, targets, data that is not
    complete, a report without fingerprints, a changed or vanished place in a file that is still there, a file the
    tool gave no mutant of."""
    if not complete or not full_run(decision):
        return set()
    found = contexts(decision)
    origins = {run_dir: origins_of(run_dir) for _, run_dir in decision.parts}
    files = set(mutant_files)
    gone = set()
    for entry in entries:
        form = entry.get("fingerprint")
        if not complete_form(form) or form["file"] in files:
            continue
        if all(_gone_from(form, found[run_dir], origins[run_dir]) for _, run_dir in decision.parts):
            gone.add(entry["id"])
    return gone


# What the view of survivors of a finished run or group stands on (`survivors_view`): `rows`, (key, run directory,
# mutant, digest or None) of every mutant of the plan (Ignored left out), key (part number or None, mutant id);
# `handles` {key: handle} of every mutant (run_mutants, Ignored included); `matching` (Matching); `entries` of the
# registry; `warnings`, lines about why accepted survivors are not hidden (the filter is off), each with its path;
# `registry`, the registry's path (None without one);
# `unfinished`, what is not finished (None when it is), the filter then off; `completeness` of the data.
SurvivorsView = namedtuple("SurvivorsView", "rows handles matching entries warnings registry unfinished completeness")


def run_mutants(decision, reports, found=None):
    """(key, run directory, mutant, its canonical fingerprint or None) of every mutant of the run, or of every part of
    the group (`reports` {run directory: its report}), key (part number or None, mutant id): one outcome per mutant
    (model.outcomes), whatever its status, Ignored included. The one population that handles, the multiplicity of
    digests and the files of a run's mutants stand on, in `show` and in `accept` alike; a status is filtered only
    after them."""
    found = contexts(decision) if found is None else found
    rows = []
    for number, run_dir in decision.parts:
        mutation = (reports.get(run_dir) or {}).get("mutation") or {}
        origins = origins_of(run_dir)
        for mutant in model.outcomes(mutation.get("mutants") or []):
            rows.append(((number, mutant["id"]), run_dir, mutant, canonical(mutant, found[run_dir], origins)))
    return rows


def _registry_of(found):
    """(registry path or None, entries, warnings) of the registry of the runs' contexts: beside the profile
    registry.owner names (the run's own, or for a profile outside the repository the run snapshotted, that
    repository's)."""
    from . import registry
    missing = [run_dir.name for run_dir, context in found.items() if context is None]
    if missing:
        return None, [], ["%s has no run context (a client before accepting): accepted survivors are not hidden"
                          % ", ".join(missing)]
    first = next(iter(found.values()))
    profile, project = first.get("profile"), first.get("project")
    if any(c.get("profile") != profile or c.get("project") != project for c in found.values()):
        return None, [], ["the parts have other profiles or projects: accepted survivors are not hidden"]
    problem = registry.project_problem(project)
    if not isinstance(profile, str) or problem:
        return None, [], ["the run's context names no usable profile and project (%s): accepted survivors are not "
                          "hidden" % (problem or "no profile")]
    own, why = registry.owner(first)
    if own is None:
        return None, [], ["%s: accepted survivors are not hidden" % why]
    if "profile_used" not in first and not Path(profile).is_file():
        return None, [], ["the run's profile %s is not there: accepted survivors are not hidden" % profile]
    path = registry.path(own, project)
    status, entries = registry.load(path)
    if status not in registry.USABLE:
        return path, [], ["the registry %s is %s: accepted survivors are not hidden; repair or remove it"
                          % (path, status)]
    return path, entries, []


def survivors_view(config, decision, observed):
    """The SurvivorsView of `decision` (a run, or a group with every part) from one observation of its runs (observe):
    their statuses decide whether it is finished, their reports are the ones counted. The registry is the one beside
    the profile of the run's context (whatever the current profile); only for a finished run or group with a context
    and a usable registry are survivors matched, history and staleness read from the runs' directory, else the filter
    is off and a warning (or the line of a run not finished) says why."""
    reports = {run_dir: report for run_dir, (_, report) in observed.items() if report is not None}
    found = contexts(decision)
    complete = True
    for _, run_dir in decision.parts:
        mutation = (reports.get(run_dir) or {}).get("mutation") or {}
        complete = complete and bool(mutation) and model.completeness(mutation) == model.COMPLETE
    every = [(key, run_dir, mutant, None if form is None else digest_of(form))
             for key, run_dir, mutant, form in run_mutants(decision, reports, found)]
    # the plan's mutants are listed, Ignored left out; a part's mutant carries its part, as the group's views list it
    rows = [(key, run_dir, mutant if key[0] is None else dict(mutant, part=key[0]), found_digest)
            for key, run_dir, mutant, found_digest in every if mutant["status"] != "Ignored"]
    names = handles([key for key, _, _, _ in every])
    # as a group's: one value when the parts agree, else partial
    found_completeness = {model.completeness(r["mutation"]) if (r or {}).get("mutation") else model.NONE
                          for r in reports.values()}
    completeness = found_completeness.pop() if len(found_completeness) == 1 else model.PARTIAL
    finished, why = readiness(decision, observed=observed)
    if not finished:
        return SurvivorsView(rows, names, match([], []), [], [], None, why, completeness)
    path, entries, warnings = _registry_of(found)
    keyed = [(key, mutant["status"], found_digest) for key, _, mutant, found_digest in every]
    if not entries:
        return SurvivorsView(rows, names, match(keyed, []), [], warnings, path, None, completeness)
    first_context = next(iter(found.values()))
    unmatched = match(keyed, entries)
    hiding = {verdict.entry for verdict in unmatched.mutants.values() if verdict.cls == ACCEPTED}
    skip = {run_dir for _, run_dir in decision.parts} | {decision.directory}
    marks = history(config, first_context.get("project"), first_context.get("kind"),
                    [entry for entry in entries if entry["id"] in hiding], skip=skip)
    # a report without fingerprints tells no entry's file gone: each part's has to carry some
    carriers = {run_dir for _, run_dir, mutant, _ in every if mutant.get("fingerprint")}
    fingerprinted = all(run_dir in carriers for _, run_dir in decision.parts)
    gone = stale(decision, [entry for entry in entries if unmatched.entries[entry["id"]] == NOT_IN_RUN],
                 [mutant.get("file") for _, _, mutant, _ in every], complete and fingerprinted)
    return SurvivorsView(rows, names, match(keyed, entries, marks, gone), entries, warnings, path, None,
                         completeness)


def projection(view, run_dir):
    """The SurvivorsView of one part of a finished group: its mutants only, with the group's handles, classes,
    history and stale entries (a twin in another part makes it ambiguous)."""
    return view._replace(rows=[row for row in view.rows if row[1] == run_dir])


def unfinished_lines(decision, observed):
    """[the line that accepted survivors are hidden once it is finished, naming what is not] of a mutation run or
    group (a run of it recorded its context) not finished in `observed` (observe); [] for one finished, or of no
    mutation kind, or whose plans cannot be read."""
    try:
        if all(context is None for context in contexts(decision).values()):
            return []
    except (OSError, ValueError):
        return []
    finished, why = readiness(decision, observed=observed)
    return [] if finished else ["%s (%s)" % (HIDDEN_WHEN_FINISHED, why)]


def unfinished_line(view):
    """The one line of a view whose run or group is not finished: accepted survivors are hidden once it is."""
    return "%s (%s)" % (HIDDEN_WHEN_FINISHED, view.unfinished)


def summary_tail(config, ref, report=None, finishing=None, observed=None):
    """The lines that end the summary of a finished run or group (`ref`, its id), counted now from the registry and
    the runs' directory: None for one without mutation results, or whose runs have no context (a client before
    accepting: its summary.txt is shown as it is); only the registry's warnings and the stale entries, maybe none, for
    one whose mutations never ran (not_run). A part's are its group's narrowed to it, its own data deciding the line
    of no data per mutant. `report` and `finishing`:
    the run's report and directory while its own supervisor ends it (its state not yet `finished`); `observed`: the
    observation (observe) the caller already holds, else one is made."""
    try:
        decision = resolve(config, ref)
    except (UsageError, OSError, ValueError):
        return None
    if observed is None:
        observed = observe(decision, finishing, report)
    if not any((found or {}).get("mutation") for _, found in observed.values()):
        return None
    if all(context is None for context in contexts(decision).values()):
        return None
    view = survivors_view(config, decision, observed)
    if view.unfinished is not None:
        return tail_lines(ref, unfinished=view.unfinished)
    completeness = view.completeness
    scope = [report for _, report in observed.values() if report is not None]
    if decision.kind == "group" and decision.asked != decision.directory:
        view = projection(view, decision.asked)
        own = (observed.get(decision.asked) or (None, None))[1]
        scope = [own] if own is not None else []
        completeness = model.completeness(own["mutation"]) if (own or {}).get("mutation") else model.NONE
    counts = view_counts(view)
    if not_run(scope):
        # the tool's initial test run failed and no mutant was measured: no queue to speak of and nothing to accept;
        # only what the registry's data says
        return list(view.warnings) + (["%d stale — progon show %s --accepted" % (counts.stale, ref)]
                                      if counts.stale else [])
    return tail_lines(ref, counts, completeness, view.warnings)


def not_run(reports):
    """Whether the mutations of `reports` (a run's, or the parts' of the scope shown) never ran, as the summary says
    `mutation: not run`: a counted test failed in the tool's initial test run and no mutant was measured."""
    tests = [t for report in reports for t in report["results"]["tests"]]
    initial = any(t.get("rawStatus") == "initial-run" for t in tests
                  if model.is_counted(t) and t["status"] == model.FAILED)
    measured = any(m.get("status") in model.MEASURED_STATUSES for report in reports
                   for m in (report.get("mutation") or {}).get("mutants") or [])
    return initial and not measured


def tail_or_warning(config, ref, report=None, finishing=None, observed=None):
    """summary_tail (None: no lines of accepting at all), or one line that accepted survivors could not be counted: a
    summary is shown whatever its tail meets (the verdict never depends on the registry)."""
    try:
        return summary_tail(config, ref, report, finishing, observed)
    except Exception as exc:  # noqa: BLE001 - the summary and its verdict stand without the tail
        return ["accepted survivors not counted: %s" % (" ".join(str(exc).split()) or type(exc).__name__)]


def _read_report(run_dir):
    """The run's report, or None (none, or unreadable)."""
    status, report = _report_state(run_dir)
    return report if status == "ok" else None


def drop_command(ref, entry_id):
    """The command that takes an accepted entry back, as `show --accepted` prints it."""
    return "progon accept %s --drop %s" % (ref, entry_id)


def accepted_rows(view, ref, file_filter=None, show_all=False):
    """The entries `show <ref> --accepted [<file>] [--all]` lists, in the registry's order: {id, state, mark, file,
    line, mutator, source, replacement, reason, run, date, drop}; `state` matched, ambiguous, stale, or (with --all)
    not in run; `mark` the history's against a matched or ambiguous entry ({status, run}, or {status: "history
    unverifiable", run: null}), else null. An entry's file narrows it by `<file>`."""
    marks = {}
    for verdict in view.matching.mutants.values():
        if verdict.entry is not None and verdict.mark is not None:
            marks[verdict.entry] = verdict.mark
    rows = []
    for entry in view.entries:
        state = view.matching.entries[entry["id"]]
        readable = entry.get("readable") or {}
        if (state == NOT_IN_RUN and not show_all) or not in_view(readable.get("file") or "", file_filter):
            continue
        mark = marks.get(entry["id"])
        rows.append({"id": entry["id"], "state": state,
                     "mark": None if mark is None else ({"status": UNVERIFIABLE, "run": None} if mark == UNVERIFIABLE
                                                        else {"status": mark[0], "run": mark[1]}),
                     "file": readable.get("file"), "line": readable.get("line"), "mutator": readable.get("mutator"),
                     "source": readable.get("source"), "replacement": readable.get("replacement"),
                     "reason": entry.get("reason"), "run": entry.get("run"), "date": entry.get("date"),
                     "drop": drop_command(ref, entry["id"])})
    return rows


def accepted_lines(view, ref, rows, file_filter=None, show_all=False):
    """The text of `show --accepted`: the registry's warnings, its path, then each entry: `<id> <state>[, mark]:
    <file>:<line> <mutator>: <source> -> <replacement>` (the lines without their indentation), its reason and its
    drop command; without --all, how many entries are not in the run."""
    lines = list(view.warnings)
    if view.registry is None:
        return lines
    lines.append("registry: %s" % view.registry)
    for row in rows:
        state = row["state"]
        if row["mark"] is not None:
            state += ", " + (row["mark"]["status"] if row["mark"]["run"] is None
                             else "%s %s" % (row["mark"]["status"], row["mark"]["run"]))
        lines.append("%s %s: %s:%s %s: %s -> %s" % (row["id"], state, row["file"], row["line"], row["mutator"],
                                                   (row["source"] or "").strip(), (row["replacement"] or "").strip()))
        lines.append("  reason: %s" % row["reason"])
        lines.append("  drop: %s" % row["drop"])
    if not rows:
        lines.append("no accepted entry of this run" + (" in files matching %r" % file_filter if file_filter else ""))
    if not show_all:
        hidden = sum(1 for entry in view.entries if view.matching.entries[entry["id"]] == NOT_IN_RUN
                     and in_view((entry.get("readable") or {}).get("file") or "", file_filter))
        if hidden:
            lines.append("%d not in this run — progon show %s --accepted --all" % (hidden, ref))
    return lines


def view_counts(view, file_filter=None):
    """The Counts of a SurvivorsView, narrowed by the file filter."""
    return tally(view.matching, [(key, mutant["status"], mutant["file"]) for key, _, mutant, _ in view.rows],
                 view.entries, file_filter)
