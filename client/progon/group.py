"""Split mutation runs: one group of background runs, each its own grant.

`progon <project> <kind> --split N` asks the adapter for the units of the
selection (`split_units`), divides them into N parts (`partition`), prepares
one run per part and starts each in the background. The group lives in
`<home>/groups/<group-id>/group.json`; part runs are ordinary runs named
`<group-id>-p<n>`, with `plan.json` naming their group.

A group's result is the parts' results side by side: one exit code, the worst
part by the verdict's precedence (infrastructure, then timeout, then not green),
and the mutants of all parts together.
"""

import time
from pathlib import Path

from . import diagnostics, model, store
from .errors import EXIT_GREEN, EXIT_INFRASTRUCTURE, EXIT_TESTS_FAILED, EXIT_TIMEOUT, EXIT_USAGE, UsageError
from .live import status_text
from .summary import (SUMMARY_TAIL_LINES, mutation_line, none_ran, on_disk, plan_snapshot, report_snapshot, source_line,
                      source_state, stage_tail, unmeasured_reason, verdict)

GROUP_FILE = "group.json"
SELECTION_TEXT_MAX = 80
# The verdict's precedence: a failed stage first, then a timeout, then any other non-green result.
RANK = {EXIT_GREEN: 0, EXIT_TESTS_FAILED: 1, EXIT_TIMEOUT: 2, EXIT_INFRASTRUCTURE: 3, EXIT_USAGE: 4}


def partition(units, parts):
    """Divide [(target, weight)] into `parts` lists of targets, deterministically.

    The heaviest unit goes first to the lightest part (ties: the earlier unit, the
    lower part), so the parts' weights end as even as the units allow; within a
    part the units keep their given order.
    """
    if parts < 2:
        raise UsageError("--split needs at least 2 parts")
    if len(units) < parts:
        raise UsageError("--split %d: the selection has only %d unit(s) to divide (%s)"
                         % (parts, len(units), " ".join(t for t, _ in units) or "none"))
    loads = [0] * parts
    members = [[] for _ in range(parts)]
    for index in sorted(range(len(units)), key=lambda i: (-units[i][1], i)):
        part = min(range(parts), key=lambda p: (loads[p], p))
        members[part].append(index)
        loads[part] += units[index][1]
    return [[units[i][0] for i in sorted(indexes)] for indexes in members]


def worst(codes):
    return max(codes, key=lambda code: RANK.get(code, RANK[EXIT_INFRASTRUCTURE]))


def create(config, profile, adapter, selections, run_options, works=None, stopped=None, emit=None):
    """Prepare one run per part selection, ask the room all of them need (retention.ensure_room: its refusal removes
    them and the group), then start them all. Returns the group directory. `stopped`: true once a stop of the group
    was asked for; a part not started by then ends cancelled here, without starting. `emit`: the cleanup's line."""
    from . import orchestrate, retention
    group_id, group_dir = store.create_new_dir(config.groups_dir, config.runs_dir, profile.project, profile.kind)
    prepared = []
    sizes = []

    def room(size, run_dir):
        sizes.append(size)
    try:
        parts = []
        for number, selection in enumerate(selections, 1):
            run_id = "%s-p%d" % (group_id, number)
            info = {"id": group_id, "part": number, "parts": len(selections)}
            prepared.append(orchestrate.prepare(config, profile, adapter, selection,
                                                dict(run_options, background=True, work=works[number - 1] if works else None),
                                                run_id=run_id, group=info, room=room))
            parts.append({"part": number, "run_id": run_id, "selection_text": adapter.describe_selection(selection)})
        retention.ensure_room(config, profile.project, profile.kind, sum(sizes), emit or (lambda line: None),
                              parts=len(selections), own=[group_dir, *prepared])
        store.write_json(group_dir / GROUP_FILE, {
            "group_id": group_id, "project": profile.project, "kind": profile.kind, "adapter": adapter.name,
            "parts": parts, "created": time.time(),
        })
    except BaseException:
        for run_dir in prepared:
            store.remove_tree(run_dir)
        store.remove_tree(group_dir)
        raise
    pending = iter(prepared)
    try:
        for run_dir in pending:
            if stopped is not None and stopped():
                orchestrate.supervise(config, run_dir, lambda line, final=False: None, cancelled=True)
            else:
                orchestrate.start_background(config, run_dir)
    except BaseException:
        for run_dir in pending:
            store.fail_launch(run_dir, "the group launch stopped before this part started")
        raise
    return group_dir


def load(group_dir):
    return store.read_json(Path(group_dir) / GROUP_FILE)


class Part:
    """One part as it stands: status `finished`, `running`, `starting` or `lost`, and its report once finished."""

    def __init__(self, info, run_dir):
        self.number = info["part"]
        self.run_id = info["run_id"]
        self.selection_text = info["selection_text"]
        self.run_dir = run_dir
        self.state = store.settled_state(run_dir)
        status = self.state.get("status", "unknown")
        self.start_failure = store.abandoned_start(run_dir, self.state)
        if status == "prepared" and not self.start_failure:
            status = "starting"
        elif status != "finished" and not store.run_alive(self.state):
            # `unknown`: its pid runs a process that cannot be proven to be its supervisor; not followed either.
            status = "unknown" if store.unidentified(self.state) else "lost"
        self.status = status
        report = run_dir / "report.json"
        self.report = None
        if status == "finished" and report.is_file():
            try:
                self.report = model.read_report(report)
            except (OSError, ValueError):  # not JSON, or no report of this form: as a part without one
                self.report = None
        if self.report is not None:
            if not isinstance(self.report.get("meta"), dict):
                self.report["meta"] = {}  # display the available results without the damaged metadata
            self.code, self.label = verdict(self.report)
        elif status == "lost":
            self.code, self.label = EXIT_INFRASTRUCTURE, "INFRASTRUCTURE FAILURE"
        # `unknown` has no result yet and is not done: a supervisor may still run it (cli says so, never a verdict).
        else:
            self.code, self.label = None, None

    @property
    def done(self):
        return self.code is not None

    def failed_stages(self):
        if self.report is not None:
            return [s for s in self.report["stages"] if s["status"] == "fail"]
        if self.status == "lost":
            return [model.new_stage("collection", "fail", self.start_failure or "the supervisor is gone without a result",
                                    self.run_dir / "progress.log")]
        if self.status == "unknown":
            return [model.new_stage("collection", "fail", "the supervisor (pid %s) cannot be told apart from another "
                                    "process with that pid; progon does not follow it" % self.state.get("pid"),
                                    self.run_dir / "progress.log")]
        return []

    def live(self):
        return store.read_live(self.run_dir / "live-state.json")

    def snapshot(self):
        """The part's snapshot meta: its report's when that records a source state, else its plan's (both from when it
        was prepared; the plan's stands in for a report meta that is missing or damaged); None unread."""
        snapshot = report_snapshot(self.report) if self.report is not None else None
        return snapshot if source_state(snapshot) else plan_snapshot(self.run_dir)


def source_lines(parts):
    """The group's `source:` line when every part names the same commits (full HEAD) with the same uncommitted-changes
    mark (the common case: the parts are snapshotted one after another when the command starts), else one line per
    part that has one. The mark says that a tree had changes, not which: two dirty parts may hold different edits."""
    snapshots = [(part.number, part.snapshot()) for part in parts]
    known = [(number, snapshot) for number, snapshot in snapshots if source_state(snapshot)]
    if known and len(known) == len(parts) and len({tuple(source_state(s)) for _, s in known}) == 1:
        return [source_line(known[0][1])]
    return ["part %d: %s" % (number, source_line(snapshot)) for number, snapshot in known]


def parts_of(config, group, checkpoint=None):
    parts = []
    for info in group["parts"]:
        if checkpoint is not None:
            checkpoint()
        parts.append(Part(info, Path(config.runs_dir) / info["run_id"]))
    return parts


def result(parts):
    """(exit code, label) of finished parts: the worst part decides."""
    code = worst([p.code for p in parts])
    return code, next(p.label for p in parts if p.code == code)


def _shorten(text):
    return text if len(text) <= SELECTION_TEXT_MAX else text[:SELECTION_TEXT_MAX - 3] + "..."


def summary_with_tail(config, group, parts):
    """summary_lines of a group that has ended, with the lines of accepting counted now (acceptance.summary_tail)
    from the same `parts`: filtered only when every part is finished, else one line naming the part that is not."""
    from . import acceptance
    lines, code = summary_lines(group, parts)
    return lines + (acceptance.tail_or_warning(config, group["group_id"],
                                               observed=acceptance.observed_parts(parts)) or []), code


def summary_lines(group, parts):
    """The combined summary of a finished group, and its exit code."""
    code, label = result(parts)
    lines = ["progon %s %s group %s: %s (%d parts)" % (group["project"], group["kind"], group["group_id"], label,
                                                      len(parts))]
    lines += source_lines(parts)
    for part in parts:
        details = [_shorten(part.selection_text)] if part.selection_text else []
        meta = (part.report or {}).get("meta", {})
        if meta.get("vm"):
            details.append(model.vm_text(meta["vm"], meta.get("vm_host")))
        if meta.get("seconds") is not None:
            details.append("%ds" % meta["seconds"])
        lines.append("  part %d %s: %s%s" % (part.number, part.run_id, part.label,
                                             " (%s)" % ", ".join(details) if details else ""))
    # the image each part ran on: one line when every part says the same, else one per part (a part on another VM may
    # have run on the image that VM had, its registry not checked)
    from .summary import image_line
    images = [(part.number, image_line(part.report["meta"]["image"])) for part in parts
              if (part.report or {}).get("meta", {}).get("image")]
    if images and len({text for _, text in images}) == 1 and len(images) == len(parts):
        lines.append(images[0][1])
    else:
        lines += ["part %d: %s" % (number, text) for number, text in images]
    # the project image's folders each part used: likewise one set of lines, or each part's own
    from .summary import image_build_lines
    built = [(part.number, image_build_lines(part.report["meta"]["image_build"])) for part in parts
             if (part.report or {}).get("meta", {}).get("image_build")]
    if built and len({tuple(texts) for _, texts in built}) == 1 and len(built) == len(parts):
        lines += built[0][1]
    else:
        lines += ["part %d: %s" % (number, text) for number, texts in built for text in texts]
    # the tool version each part ran (parts may install different releases): likewise one line or one per part
    tools = [(part.number, "tool: %s %s" % (part.report["meta"]["tool"]["name"], part.report["meta"]["tool"]["version"]))
             for part in parts if (part.report or {}).get("meta", {}).get("tool")]
    if tools and len({text for _, text in tools}) == 1 and len(tools) == len(parts):
        lines.append(tools[0][1])
    else:
        lines += ["part %d: %s" % (number, text) for number, text in tools]
    # each part's declared files (the profile's `files`): its own directory, so per part
    from .files import summary_lines as files_lines
    for part in parts:
        lines += ["part %d: %s" % (part.number, line)
                  for line in files_lines((part.report or {}).get("meta", {}).get("files"))]
    for part in parts:
        lines += ["WARNING: part %d: %s" % (part.number, warning)
                  for warning in ((part.report or {}).get("meta", {}).get("warnings") or [])]
    # each part's cause of death, its memory line (runner memory, unbound kills, advice) and its CPU line: per part,
    # never summed
    from .summary import cpu_line, death_line, memory_line
    for part in parts:
        if part.report is None:
            continue
        if part.report["meta"].get("death"):
            lines.append("part %d: %s" % (part.number, death_line(part.report["meta"]["death"])))
        for line in (memory_line(part.report), cpu_line(part.report)):
            if line:
                lines.append("part %d: %s" % (part.number, line))
    measured = [p for p in parts if p.report is not None and p.report.get("mutation")]
    if measured:
        mutants = [m for p in measured for m in p.report["mutation"]["mutants"]]
        aggregate = counts(parts)
        if aggregate["completeness"] != model.COMPLETE:
            # a part's data is not complete: the group's is not either
            from .summary import partial_text
            text = partial_text(aggregate, None, group["group_id"])
        else:
            text = mutation_line(mutants)
        if len(measured) < len(parts):
            text = text.replace("mutation:", "mutation (%d of %d parts):" % (len(measured), len(parts)), 1)
        lines.append(text)
        if none_ran(mutants) and aggregate["completeness"] == model.COMPLETE:
            lines.append(unmeasured_reason(mutants))
        for part in measured:
            lines += ["part %d: %s" % (part.number, note) for note in part.report["mutation"].get("notes") or []]
        from .summary import timeout_warning
        warning = timeout_warning(mutants)
        if warning:
            lines.append(warning + "; list: progon show %s --timeouts" % group["group_id"])
    infra = []
    for part in parts:
        stages = part.failed_stages()
        for stage in stages:
            kind = ("timeout" if stage.get("timeout") else "cancelled" if stage.get("cancelled")
                    else "infrastructure failure")
            text = "%s: part=%d stage=%s reason=%s" % (kind, part.number, stage["name"], stage.get("reason", "unknown"))
            if stage.get("log"):
                text += " log=%s" % on_disk(stage["log"])  # the raw results of a part may be gone (retention)
            lines.append(text)
            lines += ["  | " + line for line in stage_tail(stage, SUMMARY_TAIL_LINES)]
        if stages:
            meta = (part.report or {}).get("meta", {})
            broker = diagnostics.refused_line(meta.get("broker"))
            if broker:
                lines.append("  part %d: %s" % (part.number, broker))
            if part.report is not None:
                infra.append(part.run_id)
    if code != EXIT_GREEN:
        text = "details: progon show %s --failed" % group["group_id"]
        if infra:
            text += "; " + ", ".join("progon show %s --infra" % run_id for run_id in infra)
        lines.append(text)
    return lines, code


def status_lines(group, parts):
    """One line for the group and one per part, for `progon status` while parts are going."""
    finished = sum(1 for p in parts if p.done)
    unknown = sum(1 for p in parts if p.status == "unknown")
    lines = ["group %s: %d parts, %d finished, %d running%s" % (
        group["group_id"], len(parts), finished, len(parts) - finished - unknown,
        ", %d unknown" % unknown if unknown else "")]
    lines += source_lines(parts)
    for part in parts:
        if part.done:
            text = "%s exit=%d %s" % (part.status, part.code, part.label)
            failed = part.failed_stages()
            if failed:
                text += "; stage %s: %s" % (failed[0]["name"], failed[0].get("reason", "unknown"))
        elif part.status == "unknown":
            text = "unknown: " + part.failed_stages()[0]["reason"]
        else:
            text = part.status
            live = status_text(part.live())
            if live:
                text += "; " + live
        vm = model.vm_text(part.state.get("vm"), part.state.get("vm_host"))
        if vm:
            text += " on " + vm
        lines.append("  part %d %s: %s" % (part.number, part.run_id, text))
    return lines


COUNT_KEYS = ("measured", "killed", "survived", "timeout", "no_coverage", "errors", "not_measured")


def counts(parts):
    """The group's counts, as model.measured_counts of one run: the completeness is complete only when every part is
    (all counter, all none, else partial); N and the other counts are the sums over the parts that know them, unknown
    when a part has only a counter; `done` the sum of the counters' done; M the sum when every part knows its M."""
    per = [model.measured_counts(p.report["mutation"]) if (p.report or {}).get("mutation") else None for p in parts]
    kinds = [c["completeness"] if c else model.NONE for c in per]
    if all(kind == model.COMPLETE for kind in kinds):
        completeness = model.COMPLETE
    elif len(set(kinds)) == 1:
        completeness = kinds[0]
    else:
        completeness = model.PARTIAL
    known = [c for c in per if c is not None]
    result = {"completeness": completeness, "source": None, "unlisted": None, "pending_reasons": None,
              "consistent": None}
    counter = any(c["completeness"] == model.COUNTER for c in known)
    for key in COUNT_KEYS:
        values = [c[key] for c in known if c[key] is not None]
        result[key] = None if counter or not values else sum(values)
    done = [c["done"] for c in known if c["done"] is not None]
    result["done"] = sum(done) if done else None
    result["plan_size"] = (sum(c["plan_size"] for c in per) if per and all(c and c["plan_size"] is not None for c in per)
                           else None)
    result["reused"] = (sum(c["reused"] for c in per) if per and all(c and c["reused"] is not None for c in per)
                        else None)
    return result


def merged_mutation(parts):
    """The parts' mutants as one mutation part with the group's completeness (counts), or None without any."""
    measured = [p for p in parts if (p.report or {}).get("mutation")]
    if not measured:
        return None
    # each part's records once each, marked with the part: the parts' ids are their own and may be the same
    return {"mutants": [dict(m, part=p.number) for p in measured
                        for m in model.outcomes(p.report["mutation"]["mutants"])],
            "completeness": counts(parts)["completeness"]}


def comparison_parts(parts):
    return all(part.done for part in parts) and any(
        ((part.report or {}).get("mutation") or {}).get("mutants") for part in parts)


def previous_group(config, group):
    """(group id, parts) of the newest group of the same project and kind created before `group` whose parts have all
    ended, or None. A group whose group.json or parts cannot be read is not one."""
    groups_dir = Path(config.groups_dir)
    found = []
    for path in groups_dir.iterdir() if groups_dir.is_dir() else ():
        if not (path / GROUP_FILE).is_file() or path.name == group["group_id"]:
            continue
        try:
            other = load(path)
        except (OSError, ValueError):
            continue  # a group.json that cannot be read is no candidate; the others keep their order
        if not isinstance(other, dict) or not isinstance(other.get("group_id"), str):
            continue
        if (other.get("project"), other.get("kind")) != (group["project"], group["kind"]):
            continue
        created = other.get("created", 0)
        if isinstance(created, bool) or not isinstance(created, (int, float)) or created >= group.get("created", 0):
            continue
        try:
            parts = parts_of(config, other)
        except (OSError, ValueError, KeyError, TypeError):
            continue  # parts this client cannot read: that group cannot be compared with
        if comparison_parts(parts):
            found.append((created, other["group_id"], parts))
    if not found:
        return None
    _, group_id, parts = max(found, key=lambda item: (item[0], item[1]))
    return group_id, parts


def part_rows(parts):
    return [{"part": p.number, "run_id": p.run_id, "selection": p.selection_text, "status": p.status,
             "exit": p.code, **{key: p.state[key] for key in ("vm", "vm_host") if key in p.state}} for p in parts]


def survivors(parts):
    """Survivors of finished parts (mutant records) and those known so far of running ones (live rows).

    Every row carries its `part`.
    """
    rows = []
    for part in parts:
        if part.report is not None:
            # one record per mutant of the part, as the views of a single run take them
            mutants = model.outcomes((part.report.get("mutation") or {}).get("mutants", []))
            rows += [dict(m, part=part.number) for m in mutants if m["status"] in ("Survived", "NoCoverage")]
        elif not part.done:
            rows += [dict(r, part=part.number, running=True) for r in part.live().get("survivors", [])]
    return rows


def failures(parts):
    """(failed tests, failed stages) of all parts, each with its `part`; running parts give live failures."""
    tests = []
    stages = []
    for part in parts:
        if part.report is not None:
            tests += [dict(t, part=part.number) for t in part.report["results"]["tests"]
                      if t["status"] == model.FAILED and model.is_counted(t)]
        elif not part.done:
            tests += [dict(r, part=part.number, running=True) for r in part.live().get("failures", [])]
        stages += [dict(s, part=part.number) for s in part.failed_stages()]
    return tests, stages
