"""Command line.

    progon <project> <kind> [options] [narrowing...]
    progon <project> <kind> --split N|auto [options] [targets...]   # mutation kinds: N runs, one group
    progon --group [--background] [--quota-wait S] --part <project> <kind> [options] [narrowing...] --part ...
    progon show <run> [<test> | --failed | --infra | --skipped [<suite>] | --survived [<file>] [--new] |
                      --timeouts [<file>] | --errors [<file>]] [--json] [-- <value>]
    progon show <group> [--failed | --survived [<file>] [--new] | --timeouts [<file>] | --errors [<file>] | --infra] [--json]
                        [-- <value>]
    progon status <run|group> [--json]
    progon wait <run|group>... | --all
    progon cancel <run|group>
    progon accept <run|group> <handle>... --reason TEXT   # accept survivors no test can or should kill
    progon accept <run|group> --drop <handle|entry id>...  # drop those decisions
    progon list [--limit N]
    progon clean [--dry-run] [--days N]   # remove old runs from this machine's run cache
    progon stats [--full] [--json] [--since P]   # what the pool of VMs did in a window (default 7d)
    progon top [--plain] [--json] [--watch [N]]  # the pool now: load, who holds it, who waits, the week
    progon check <project> <kind> [options] [narrowing...]
    progon update                 # a pyz: replace it with the one on the VMs; a package: run its upgrade command
    progon version
    progon help [start | setup | profiles | configuration | adapters]   # the documentation; `progon help start` first
    progon <command> --help | -h, progon help <command>                 # one command's arguments

<run> is a run id, a unique prefix of one, or `last` (a split run's group when the last run is one of its parts);
<group> is the id of a split run or of a --group run, or a unique prefix.
Several independent runs: `progon --group --help`.
"""

import contextlib
import errno
import json
import os
import re
import shlex
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

from . import VERSION, build_version, model, short_version, store
from .config import OWNER_ENV_NAME, load_config
from .errors import EXIT_INFRASTRUCTURE, EXIT_TESTS_FAILED, EXIT_USAGE, NothingToMutate, ProgonError, UsageError

SPLIT_QUOTA_WAIT = 900

COMMANDS = ("show", "status", "wait", "cancel", "accept", "list", "clean", "stats", "top", "check", "update",
            "version", "help", "_supervise")

RUN_OPTIONS = {
    # option: (destination, takes value, converter)
    "--background": ("background", False, None),
    "--keep": ("keep", False, None),
    "--fresh": ("fresh", False, None),
    "--full": ("full", False, None),
    "--baseline": ("baseline", False, None),
    "--baseline-without": ("baseline_without", True, str),
    "--cpu": ("cpu", True, float),
    "--memory-mib": ("memory_mib", True, int),
    "--timeout": ("timeout_seconds", True, int),
    "--test-timeout": ("test_timeout_seconds", True, int),
    "--profile": ("profile", True, str),
    "--since": ("since", True, str),
    "--split": ("split", True, lambda value: value if value == "auto" else int(value)),
    "--no-split": ("no_split", False, None),
    "--quota-wait": ("quota_wait_seconds", True, int),
}

USAGE = __doc__.strip() + """

Run options (before the narrowing arguments; `--` ends options):
  --background             return at once with the run id; see `progon status` and `progon wait`
  --keep                   keep raw reports and logs of a green run
  --full                   mutation runs: mutate everything (the profile's targets), not the diff to the main branch
  --baseline               with --full: reuse the tool's kept results of earlier full runs (only Killed and Timeout)
  --fresh                  with --baseline: do not reuse the kept results (this run's are still kept)
  --baseline-without PATCH also run the selection with PATCH reverted
  --cpu N, --memory-mib N  runner budget, within the profile's [limits]
  --timeout S              whole-run timeout in seconds, within [limits]
  --test-timeout S         per-test-binary timeout in seconds, within [limits]
  --profile FILE           use this profile file instead of searching for <project>.toml
  --quota-wait S           wait up to S seconds for VM capacity instead of failing at once (0..86400);
                           parts of --split and --group wait %(split_quota_wait)d s unless this or the profile sets a wait
  --since REF              mutation runs: the lines changed since the fork point of REF (without targets, --since
                           and --full a mutation run is the diff to the main branch: options.since, origin/HEAD,
                           main or master)
  --split N|auto           mutation runs: divide the targets into N runs, each its own request, as one group;
                           auto picks N from the speed of the earlier runs and timeout_seconds; without
                           --split, a run estimated beyond timeout_seconds is split as with auto
  --no-split               mutation runs: one run, also when the estimate exceeds timeout_seconds

Exit codes: 0 green, 1 tests failed or none executed, 2 infrastructure failed, 3 timeout, 64 usage.
""" % {"split_quota_wait": SPLIT_QUOTA_WAIT}


def _emit(line, final=False):
    try:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()
    except BrokenPipeError:
        # The reader went away (e.g. `| head`): the run goes on to its end and its state; output is dropped.
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        os.close(devnull)


def _parse_run_args(args):
    options = {}
    narrowing = []
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            narrowing += args[index + 1:]
            break
        name, _, inline = token.partition("=")
        if name in RUN_OPTIONS:
            dest, takes_value, convert = RUN_OPTIONS[name]
            if takes_value:
                if inline:
                    value = inline
                else:
                    index += 1
                    if index >= len(args):
                        raise UsageError("%s needs a value" % name)
                    value = args[index]
                try:
                    options[dest] = convert(value)
                except ValueError:
                    raise UsageError("%s: invalid value %r" % (name, value)) from None
            else:
                if inline:
                    raise UsageError("%s takes no value" % name)
                options[dest] = True
        elif token.startswith("--"):
            raise UsageError("unknown option %s (narrowing arguments for the test tool come after `--`)" % token)
        else:
            narrowing.append(token)
        index += 1
    return options, narrowing


def _group_args(args):
    segments = [[]]
    for arg in args:
        if arg == "--part":
            segments.append([])
        else:
            segments[-1].append(arg[1:] if arg.startswith("\\") and arg.lstrip("\\") == "--part" else arg)
    header, *parts = segments
    common, extra = _parse_run_args(header)
    if extra or set(common) - {"background", "quota_wait_seconds"}:
        raise UsageError("before the first --part, --group takes only --background and --quota-wait S")
    if not 0 <= common.get("quota_wait_seconds", 0) <= 86400:
        raise UsageError("--quota-wait must be between 0 and 86400")
    if not parts:
        raise UsageError("--group needs at least one --part PROJECT KIND (see progon --group --help)")
    return common, parts


def cmd_group(config, args):
    from . import group
    from .server import local_transport

    common, segments = _group_args(args)
    specs = []
    notes = []
    for number, segment in enumerate(segments, 1):
        if len(segment) < 2 or any(word.startswith("-") for word in segment[:2]):
            raise UsageError("--part %d needs PROJECT KIND" % number)
        project, kind, *part_args = segment
        try:
            options, narrowing = _parse_run_args(part_args)
            if "background" in options or "split" in options:
                raise UsageError("use --background before the first --part. A --part is one run and cannot take --split")
            if "quota_wait_seconds" in common:
                options.setdefault("quota_wait_seconds", common["quota_wait_seconds"])
            profile, adapter, selection, since = _resolve(config, project, kind, options, narrowing)
            _parts_wait(profile, options)
            if profile.netrc:
                config.require_netrc()
            # Each entry is one ordinary run. Keep the work estimate without auto-splitting the entry.
            if adapter.kind == "mutation":
                options["no_split"] = True
            plan = _plan(config, profile, adapter, selection, options, narrowing, since)
            notes.extend((number, line) for line in [_mode_line(since), *plan.lines] if line)
            if adapter.kind == "mutation":
                options["resume_scope"] = dict(selection)
            specs.append(group.RunSpec(profile, adapter, selection, dict(options, work=plan.works[0])))
        except NothingToMutate as exc:
            specs.append(group.EmptyMutation(project, kind, str(exc)))
        except UsageError as exc:
            raise UsageError("part %d (%s %s): %s" % (number, project, kind, exc)) from exc
        except ProgonError as exc:
            raise ProgonError(exc.stage, "part %d (%s %s): %s" % (number, project, kind, exc.reason),
                              exit_code=exc.exit_code, log=exc.log) from exc

    if any(isinstance(spec, group.RunSpec) for spec in specs):
        config.require_vm()
        warned = _warn_owner(config)
        transport = local_transport(config)
        auto_update(config, ["--group", *args], transport=transport, warned=warned)
    for number, line in notes:
        _emit("part %d: %s" % (number, line))
    _clean_cache(config)
    directory = group.create_independent(config, specs, emit=_warn)
    _emit("started group %s: %d parts" % (directory.name, len(specs)))
    if common.get("background"):
        _emit("progress: progon status %s; result: progon wait %s" % (directory.name, directory.name))
        return 0
    return _wait_group(config, directory)


def _resolve(config, project, kind, options, narrowing):
    from .adapters import get_adapter
    from .profile import apply_overrides, find_profile, load_profile
    search = list(config.profile_path) + [store.Path.cwd() / ".progon"]
    file = options.get("profile") or find_profile(project, search)
    profile = load_profile(file, kind)
    if profile.project != project:
        raise UsageError("profile %s is for project %r, not %r" % (file, profile.project, project))
    apply_overrides(profile, cpu=options.get("cpu"), memory_mib=options.get("memory_mib"),
                    timeout_seconds=options.get("timeout_seconds"),
                    test_timeout_seconds=options.get("test_timeout_seconds"),
                    quota_wait_seconds=options.get("quota_wait_seconds"))
    if options.get("split") is not None:
        _parts_wait(profile, options)
    adapter = get_adapter(profile.adapter, profile.file)
    if options.get("baseline_without") and not Path(options["baseline_without"]).is_file():
        raise ProgonError("baseline", "patch %s does not exist" % options["baseline_without"], exit_code=EXIT_USAGE)
    from .snapshot import refuse_secret, secret_of
    secret = secret_of(config.netrc_file, "run.netrc_file")
    refuse_secret(profile.sources, secret)  # early, for `check` too; the snapshot checks each file it copies
    if profile.image_build:
        # The image's folders, read once here, before any VM: `check`, the run and every part of a group take them
        from . import images
        profile.image_description = images.describe(profile.file, profile.image_build,
                                                     profile.image_build_timeout_seconds, secret)
    # The runner gives prepare steps the narrowing as a UTF-8 file of one argument per line (PROGON_NARROWING). A
    # refused argument is named by its place, never shown: it may be a value that should not reach a log.
    for number, token in enumerate(narrowing, 1):
        if "\n" in token or "\r" in token:
            raise UsageError("narrowing argument %d of %d holds a line break; progon passes narrowing arguments to "
                             "prepare steps one per line" % (number, len(narrowing)))
        try:
            token.encode("utf-8")
        except UnicodeEncodeError:  # bytes of argv the locale could not decode
            raise UsageError("narrowing argument %d of %d is not valid UTF-8; progon passes narrowing arguments to "
                             "prepare steps as UTF-8" % (number, len(narrowing))) from None
    selection = adapter.parse_narrowing(narrowing, profile)
    options["narrowing"] = list(narrowing)  # as the adapter took them: the runner writes them to $PROGON_NARROWING
    if adapter.kind == "mutation":
        # What decides the run's mutants, for an adapter that must keep a tool's own config and options from changing
        # it, and tell the profile's targets from named ones.
        selection["mode"] = "targets" if narrowing else "full" if options.get("full") else "diff"
        adapter.check_mode(selection, profile)  # before the diff: a conflict is never "nothing to do"
    if adapter.kind == "mutation" and selection.get("targets"):
        selection = _check_targets(profile, adapter, selection)
    _check_mode_flags(profile, adapter, options, narrowing)  # before the diff: a wrong flag is never "nothing to do"
    since = _since(profile, adapter, options, narrowing, secret)
    if since is not None:
        selection = adapter.apply_since(selection, since, profile)
        from .since import refuse_secret_in_patch, sends_patch
        if sends_patch(selection):
            refuse_secret_in_patch(profile, since, secret)  # exactly the patch that goes into the snapshot
        options["since_patch"] = since["patch"]
    if _baseline(profile, adapter, options, narrowing):
        selection["baseline"] = True  # the tool's kept state is reused and kept (progon.state)
    return profile, adapter, selection, since


def _parts_wait(profile, options):
    """Parts start together; a moment when every VM is busy should not end half of the group: without a wait of the
    command line or the profile, the parts wait SPLIT_QUOTA_WAIT."""
    if options.get("quota_wait_seconds") is None and not profile.quota_wait_seconds:
        profile.quota_wait_seconds = SPLIT_QUOTA_WAIT


def _since(profile, adapter, options, narrowing, secret):
    """The change set a mutation run is aimed at, or None for a run of the targets or of everything.

    Without targets, `--since` and `--full`, a mutation run is the diff to the main branch (`since.default_ref`).
    A change with nothing to mutate raises NothingToMutate.
    """
    from . import since as since_module
    ref = options.get("since")
    implicit = adapter.kind == "mutation" and not ref and not narrowing and not options.get("full")
    if implicit:
        ref = since_module.default_ref(profile)
    if not ref:
        return None
    since = since_module.compute(profile, ref, secret)
    since["implicit"] = implicit
    paths = profile.options.get("since_paths")
    if paths:
        from .targets import filter_changes
        kept = set(filter_changes(since["changes"], profile, paths)) | set(
            filter_changes(since.get("deletions", {}), profile, paths))
        if not kept:
            raise NothingToMutate("no changed lines since the fork point %s of %s under since_paths (%s)"
                                  % (since["base"][:12], ref, ", ".join(paths)))
        # Every product of the change set from the same files: the patch a tool asks git for (gomutants
        # --changed-since), the removed lines (mutmut), the line ranges; a moved file keeps its old path.
        moved = {since["renames"][name] for name in kept if name in since.get("renames", {})}
        since = since_module.compute(profile, ref, secret, only=kept | moved)
        since["implicit"] = implicit
    if not since["changes"] and not since.get("deletions"):
        raise NothingToMutate("no changed lines since the fork point %s of %s in the files of the snapshot"
                              % (since["base"][:12], ref))
    return since


def _check_mode_flags(profile, adapter, options, narrowing):
    """Refuse the mode flags that do not fit the run: `--since`, `--full`, `--baseline` and `--split` are for mutation
    kinds, `--split` takes at least 2 parts;
    `--full` and `--since` exclude each other; `--baseline` needs `--full`, no targets, an adapter that keeps state
    and a kind without `incremental = false`."""
    for flag in ("since", "full", "baseline"):
        if options.get(flag) and adapter.kind != "mutation":
            raise UsageError("--%s applies to mutation adapters; %s is a test adapter" % (flag, adapter.name))
    split = options.get("split")
    if split is not None and adapter.kind != "mutation":
        raise UsageError("--split applies to mutation adapters; %s is a test adapter" % adapter.name)
    if options.get("no_split") and adapter.kind != "mutation":
        raise UsageError("--no-split applies to mutation adapters; %s is a test adapter" % adapter.name)
    if split is not None and options.get("no_split"):
        raise UsageError("--split N|auto divides the run and --no-split keeps it whole: give one of them")
    if split is not None and split != "auto" and split < 2:
        raise UsageError("--split needs at least 2 parts")
    if options.get("full") and options.get("since"):
        raise UsageError("--full mutates everything and --since REF the lines changed since REF: give one of them")
    if options.get("baseline"):
        if not options.get("full") or narrowing:
            raise UsageError("--baseline reuses the kept results of earlier full runs: give it with --full and no "
                             "targets")
        if not adapter.state_files(profile):
            raise UsageError("--baseline: %s keeps no results between runs" % adapter.name)
        if not profile.incremental:
            raise UsageError("--baseline: the profile sets incremental = false for kind %s" % profile.kind)


def _baseline(profile, adapter, options, narrowing):
    """Whether this run reuses and keeps the tool's state: a full run (`--full`, no targets) with `--baseline` or
    `options.baseline = true`, of an adapter that keeps state, in a kind without `incremental = false`."""
    if options.get("baseline"):
        return True  # _check_mode_flags let it through
    full = bool(options.get("full")) and not narrowing
    return bool(full and profile.options.get("baseline") and adapter.state_files(profile) and profile.incremental)


def _mode_line(since):
    """What a run without targets, --since and --full mutates, said before it starts; None for any other run."""
    if since is None or not since.get("implicit"):
        return None
    return ("mutation: the diff since the fork point %s of %s (the default; --full mutates everything)"
            % (since["base"][:12], since["ref"]))


def _nothing_lines(project, kind, exc):
    return ["progon %s %s: NOT GREEN (nothing to mutate)" % (project, kind), "  %s" % exc,
            "hint: progon %s %s --full mutates everything" % (project, kind)]


def _check_targets(profile, adapter, selection):
    """Refuse a target that matches nothing in the snapshot, before any VM is asked; no VM is contacted."""
    from .snapshot import excluded_files, snapshot_files
    selection, notes = adapter.check_targets(selection, profile, snapshot_files(profile.sources),
                                             excluded_files(profile.sources))
    for note in notes:
        _emit("note: " + note)
    return selection


class _Plan:
    """What `progon <project> <kind>` is going to start: one run, or the parts of a group."""

    def __init__(self, selections, works, grouped, lines, auto=False):
        self.selections = selections
        self.works = works
        self.grouped = grouped
        self.lines = lines  # what to tell before starting: the split decision, the time warnings
        self.auto = auto  # split by its estimate, not by --split: stopped, it stops as the one run it was asked as


def _plan(config, profile, adapter, selection, options, narrowing, since):
    """The run or the parts, with the work of each and what to say about it. No VM is contacted."""
    from . import estimate
    from .snapshot import snapshot_files
    if adapter.kind != "mutation":
        if options.get("split") is not None:
            raise UsageError("--split applies to mutation adapters; %s is a test adapter" % adapter.name)
        return _Plan([selection], [None], False, [])
    wanted = options.get("split")
    if wanted is not None:
        if wanted != "auto" and wanted < 2:
            raise UsageError("--split needs at least 2 parts")
        if options.get("baseline_without"):
            raise UsageError("--split cannot be combined with --baseline-without")
    files = snapshot_files(profile.sources)
    explicit = bool(narrowing)
    basis = adapter.work_basis(selection, profile, explicit, since, files)
    try:
        units, unknown, covers = estimate.known(adapter.split_units(selection, profile, explicit, since, files))
    except UsageError:
        if wanted is not None:
            raise
        # what the tool mutates by default is not known: no weight, no estimate
        units, unknown, covers = None, set(), {}
    rate, runs = estimate.speed(config.runs_dir, profile.project, profile.kind, basis)
    overhead = 0
    single_mutant_rate = rate
    planning_units = units
    max_parts = estimate.AUTO_MAX_PARTS
    refine = getattr(adapter, "refine_split", None)
    if units and refine is not None and not options.get("baseline_without"):
        refined = refine(profile, selection, files, config.runs_dir, wanted, rate, runs)
        if refined:
            units, rate, runs, refined_basis, overhead, single_mutant_rate, planning_units = refined
            basis = refined_basis or basis
            unknown, covers = set(), {}
            if wanted is not None:
                max_parts = len(units)
    if (basis == "mutants" and wanted in (None, "auto") and not options.get("no_split")
            and estimate.setup_leaves_no_room_for_one_mutant(profile.timeout_seconds, overhead, single_mutant_rate)):
        selection.pop("split_sources_expected", None)
        work = estimate.work_of(units, basis, unknown, covers)
        line = ("warning: running as one: setup takes about %s and leaves too little time for one mutant "
                "at timeout_seconds=%d; raise --timeout"
                % (estimate.duration(overhead), profile.timeout_seconds))
        return _Plan([selection], [work], False, [line])
    if wanted is None:
        works = [estimate.work_of(units, basis, unknown, covers) if units else None]
        can_split = units and len(units) > 1 and not options.get("no_split") and not options.get("baseline_without")
        over_budget = can_split and rate is not None and rate * works[0]["weight"] + overhead > profile.timeout_seconds
        if can_split and not options.get("fresh") and getattr(profile, "incremental", True) \
                and not adapter.resume_across_parts:
            from . import resume
            previous = resume.previous_partition(config, profile, selection, files, narrowing)
            if previous is not None and previous <= len(units) and (previous > 1 or over_budget) \
                    and adapter.resume_files(profile):
                line = "keeping the original partition to use saved mutation results; --split auto replans the work"
                if previous == 1:
                    return _Plan([selection], works, False, [line] +
                                 estimate.warnings(works, rate, runs, profile, ["the whole selection before reuse"],
                                                   overhead))
                _parts_wait(profile, options)
                plan = _parts_plan(adapter, profile, selection, units, unknown, covers, previous, basis,
                                   rate, runs, [line], overhead)
                plan.auto = True
                return plan
        if over_budget:
            # it will not fit: divided as `--split auto` would, said in one line
            count, text = estimate.parts_for(planning_units, rate, profile.timeout_seconds, covers, max_parts=max_parts,
                                             overhead=overhead)
            _parts_wait(profile, options)
            line = "split into %d parts: the estimate exceeds the timeout (%s); --no-split runs it as one" % (count, text)
            plan = _parts_plan(adapter, profile, selection, units, unknown, covers, count, basis, rate, runs,
                               [line], overhead, planning_units=planning_units)
            plan.auto = True
            return plan
        selection.pop("split_sources_expected", None)
        return _Plan([selection], works, False, estimate.warnings(works, rate, runs, profile, ["the run"], overhead))
    lines = []
    count = wanted
    if wanted == "auto":
        count, text = estimate.parts_for(planning_units, rate, profile.timeout_seconds, covers, max_parts=max_parts,
                                         overhead=overhead)
        lines.append("split auto: %s" % (("%d part(s), " % count if count > 1 else "one run, ") + text
                                         if rate is not None else text))
        if count == 1:
            selection.pop("split_sources_expected", None)
            works = [estimate.work_of(units, basis, unknown, covers)]
            return _Plan([selection], works, False,
                         lines + estimate.warnings(works, rate, runs, profile, ["the run"], overhead))
    return _parts_plan(adapter, profile, selection, units, unknown, covers, count, basis, rate, runs, lines, overhead,
                       planning_units=planning_units)


def _parts_plan(adapter, profile, selection, units, unknown, covers, count, basis, rate, runs, lines, overhead=0,
                planning_units=None):
    """The parts of a group: the units in `count` parts, each with its work, and what to say before they start."""
    from . import estimate
    from .group import partition
    weights = dict(units)
    parts = partition(planning_units if planning_units is not None else units, count)
    works = [estimate.work_of([(t, weights[t]) for t in part], basis, unknown, covers) for part in parts]
    selections = [adapter.part_selection(selection, part) for part in parts]
    labels = ["part %d" % n for n in range(1, len(parts) + 1)]
    estimated_works = works
    if planning_units is not None and planning_units is not units:
        planning_weights = dict(planning_units)
        estimated_works = [dict(work, weight=sum(planning_weights[target] for target in part))
                           for work, part in zip(works, parts)]
    lines = lines + estimate.warnings(estimated_works, rate, runs, profile, labels, overhead)
    return _Plan(selections, works, True, lines)


def cmd_run(config, project, kind, args):
    from . import orchestrate
    options, narrowing = _parse_run_args(args)
    try:
        profile, adapter, selection, since = _resolve(config, project, kind, options, narrowing)
    except NothingToMutate as exc:
        for line in _nothing_lines(project, kind, exc):
            _emit(line)
        return EXIT_TESTS_FAILED
    plan = _plan(config, profile, adapter, selection, options, narrowing, since)
    config.require_vm()
    warned = _warn_owner(config)  # its configuration error before any VM is asked; its lines before any failure
    if getattr(profile, "netrc", False):
        config.require_netrc()
    from .server import local_transport
    transport = local_transport(config)  # the env script and ssh: for every way progon is installed
    # Only a run whose local checks passed asks the VMs; a pyz replaced here checks its arguments again.
    auto_update(config, [project, kind, *args], transport=transport, warned=warned)
    mode = _mode_line(since)
    for line in ([mode] if mode else []) + plan.lines:
        _emit(line)
    _clean_cache(config)
    if adapter.kind == "mutation":
        options["resume_scope"] = dict(selection)
    if plan.grouped:
        return _run_split(config, profile, adapter, plan.selections, plan.works, options, stop_cancels=plan.auto)
    selection = plan.selections[0]
    from . import retention
    run_dir = orchestrate.prepare(config, profile, adapter, selection, dict(options, work=plan.works[0]),
                                  room=lambda size, made: retention.ensure_room(config, project, kind, size, _warn,
                                                                                own=[made]))
    run_id = run_dir.name
    if options.get("background"):
        orchestrate.start_background(config, run_dir)
        _emit("started %s in the background" % run_id)
        _emit("progress: progon status %s; result: progon wait %s" % (run_id, run_id))
        return 0
    _emit("run %s: %s %s %s" % (run_id, project, kind, adapter.describe_selection(selection)))
    return orchestrate.supervise(config, run_dir, _emit, transport=transport)


def _warn(line):
    sys.stderr.write(line + "\n")


def _clean_cache(config):
    """Before a run: the automatic pass over the run cache (at most hourly, progon.retention). A pass that fails says
    so on stderr and the run goes on. The room the run needs is asked once its snapshot is made (prepare)."""
    from . import retention
    try:
        line = retention.removed_line(retention.automatic(config))
    except OSError as exc:
        line = "progon: run cache: the cleanup failed: %s" % " ".join(str(exc).split())[:300]
    if line:
        _warn(line)


def cmd_clean(config, args):
    """`progon clean [--dry-run] [--days N]`: one line, what was removed (or would be)."""
    from . import retention
    dry_run, days = False, None
    index = 0
    while index < len(args):
        name, _, inline = args[index].partition("=")
        if args[index] == "--dry-run":
            dry_run = True
        elif name == "--days":
            if not inline:
                index += 1
                if index >= len(args):
                    raise UsageError("--days needs a value")
                inline = args[index]
            # 1 at least: a run still being prepared, or one that just ended, is never this old
            if not re.fullmatch(r"0*[1-9][0-9]{0,5}", inline):
                raise UsageError("--days takes a whole number of days, 1 or more, not %r" % inline[:40])
            days = int(inline)
        else:
            raise UsageError("clean takes only --dry-run and --days N, not %r" % args[index][:40])
        index += 1
    result = retention.clean(config, days=days, dry_run=dry_run)
    if result:
        _emit("%s %s" % ("would remove" if dry_run else "removed", result.text()))
    else:
        _emit("nothing to remove: runs stay %d days, their raw results %d, and the %d newest of each project and kind "
              "stay" % (config.keep_days if days is None else days,
                        config.keep_results_days if days is None else min(days, config.keep_results_days),
                        retention.KEEP_NEWEST))
    return 0


def _warn_owner(config):
    """Work out the run's owner, once for the whole command, and say on stderr which identity variables it left out:
    one line each, with the reason and never the value. A client an auto-update re-executed skips the names the one
    before it already said (OWNER_WARNED). Returns every name said for this command, for that re-execution."""
    incoming = os.environ.pop(OWNER_WARNED, "")  # never inherited by a background run or the notify command
    said = [name for name in incoming.split(",") if OWNER_ENV_NAME.fullmatch(name)]
    config.owner  # noqa: B018 - a configuration error ends the command here, with no line about the identity
    for name, reason in config.owner_warnings:
        if name not in said:
            sys.stderr.write("progon: %s is left out of the run owner: %s\n" % (name, reason))
            said.append(name)
    return said


def _run_split(config, profile, adapter, selections, works, options, stop_cancels=False):
    """The parts of a group started in the background; without --background, waited for. `stop_cancels` (a run split
    by its estimate, not by --split, waited for): from before its first part starts to the end of the wait, SIGINT or
    SIGTERM cancels every part started, the parts not started yet end cancelled without starting, as a stop cancels a
    run of one."""
    from . import group
    stop = None
    previous = {}
    if stop_cancels and not options.get("background"):
        stop = {"requested": False, "done": False}

        def on_signal(signum, frame):
            stop["requested"] = True
        previous = {sig: signal.signal(sig, on_signal) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        group_dir = group.create(config, profile, adapter, selections, options, works,
                                 stopped=(lambda: stop["requested"]) if stop else None, emit=_warn)
        info = group.load(group_dir)
        group_id = info["group_id"]
        _emit("started group %s: %d parts in the background, each its own request" % (group_id, len(info["parts"])))
        for part in info["parts"]:
            _emit("  part %d %s: %s" % (part["part"], part["run_id"], part["selection_text"]))
        if options.get("background"):
            _emit("progress: progon status %s; result: progon wait %s" % (group_id, group_id))
            return 0
        return _wait_group(config, group_dir, stop=stop)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _image_text(profile):
    if not profile.image_build:
        return "image %s" % profile.image
    folders = profile.image_description.folders
    plural = "" if len(folders) == 1 else "s"
    return "image_build %s: %d folder%s, tree %s" % (profile.image_build, len(folders), plural,
                                                     folders[profile.image_build].tree)


def cmd_check(config, project, kind, args):
    options, narrowing = _parse_run_args(args)
    try:
        profile, adapter, selection, since = _resolve(config, project, kind, options, narrowing)
    except NothingToMutate as exc:
        # The profile is valid; a run now would have nothing to mutate.
        _emit("kind %s of %s is valid; a run now has nothing to mutate: %s; --full mutates everything"
              % (kind, project, exc))
        return 0
    plan = _plan(config, profile, adapter, selection, options, narrowing, since)
    _emit("profile %s: kind %s is valid (adapter %s, %s, selection: %s)"
          % (profile.file, kind, adapter.name, _image_text(profile),
             adapter.describe_selection(selection) or "default"))
    if _mode_line(since):
        _emit(_mode_line(since))
    for line in plan.lines:
        _emit(line)
    if plan.grouped:
        for number, part in enumerate(plan.selections, 1):
            _emit("  part %d: %s" % (number, adapter.describe_selection(part)))
    return 0


SHOW_VIEWS = ("--failed", "--infra", "--skipped", "--survived", "--new", "--all", "--accepted", "--timeouts",
              "--errors", "--build-log")
# The views that take one value after them: a filter, which may also come after `--`.
SHOW_VALUE_VIEWS = ("--skipped", "--survived", "--timeouts", "--errors")


class _Selector:
    """What follows the id in `show`: the views asked for (`--failed`, ...: only before `--`) and the values (a test
    name, a filter: the other words, and every word after `--`, also one that starts with "-")."""

    def __init__(self, views, values):
        self.views = list(views)
        self.values = list(values)

    @classmethod
    def parse(cls, words):
        head, tail = (words[:words.index("--")], words[words.index("--") + 1:]) if "--" in words else (words, [])
        unknown = [w for w in head if w.startswith("--") and w not in SHOW_VIEWS]
        if unknown:
            raise UsageError("show: unknown option %s (a value that starts with \"-\" goes after `--`)" % unknown[0])
        views = [w for w in head if w in SHOW_VIEWS]
        if "--accepted" in views and [v for v in views if v not in ("--accepted", "--all")]:
            raise UsageError("show: --accepted goes with no other view: show <run> --accepted [<file>] [--all]")
        if "--all" in views and "--survived" not in views and "--accepted" not in views:
            raise UsageError("show: --all goes only with --survived or --accepted")
        return cls(views, [w for w in head if w not in SHOW_VIEWS] + tail)

    def only(self, view):
        """Whether exactly `view` is asked for, without a value."""
        return self.views == [view] and not self.values

    def one_value(self, view, allowed=()):
        """The one value of `view` (None without one); a usage error for other views or more values."""
        if [v for v in self.views if v != view and v not in allowed] or len(self.values) > 1:
            raise UsageError("show: %s takes at most one filter%s" % (view, " and " + ", ".join(allowed) if allowed else ""))
        return self.values[0] if self.values else None

    def __bool__(self):
        return bool(self.views or self.values)


def _show_running(config, run_dir, selector, as_json):
    """`show --failed` / `--survived` while the run is going: what the last live snapshot holds."""
    from .summary import live_survivor_line
    state = store.read_live(run_dir / "live-state.json")
    if selector.only("--infra"):
        from .live import status_text
        run_state = store.read_state(run_dir)
        if as_json:
            _emit(json.dumps({"running": True, "vm": run_state.get("vm"), "vm_host": run_state.get("vm_host"),
                              "grant_id": run_state.get("grant_id"),
                              "live": state}, indent=1, ensure_ascii=False))
            return 0
        _emit("run %s is still running%s; stage logs and the grant diagnostics export come when it ends"
              % (run_dir.name, _where_text(run_state)))
        if state:
            _emit(status_text(state))
        return 0
    key = "survivors" if "--survived" in selector.views else "failures" if selector.only("--failed") else None
    if key is None:
        raise UsageError("run %s is still running: only --failed, --infra and --survived are available until it ends"
                         % run_dir.name)
    rows = state.get(key, [])
    if key == "survivors":
        file_filter, _, _ = _survived_args(selector)
        if file_filter:
            rows = [r for r in rows if file_filter in r["file"]]
    if as_json and key == "survivors":
        # the view's object: data of a run still going is partial; done of M as the progress counts them
        from .summary import view_object
        counted = state.get("mutants") or {}
        hidden = _unfinished_view_line(config, run_dir)
        _emit(json.dumps(view_object(("partial", "the run is still going", counted.get("done"), counted.get("total")),
                                     rows, running=True, as_of=state.get("updated"),
                                     warnings=[hidden] if hidden else []), indent=1))
        return 0
    if as_json:
        _emit(json.dumps({"running": True, "as_of": state.get("updated"), key: rows}, indent=1))
        return 0
    _emit("run %s is still running (as of %s UTC, stage %s): %d %s so far; details when it ends"
          % (run_dir.name, state.get("updated", "?"), state.get("phase") or "?", len(rows),
             "survivor(s)" if key == "survivors" else "failure(s)"))
    for row in rows:
        if key == "survivors":
            _emit(live_survivor_line(row))
        else:
            _emit("FAIL %s %s" % (row["suite"], row["test"]))
    if key == "survivors":
        hidden = _unfinished_view_line(config, run_dir)
        if hidden:
            _emit(hidden)
    return 0


def _survived_args(selector):
    """(file filter, --new, --all) of `--survived`; `--all` only with `--survived` and not with `--new`."""
    if "--all" in selector.views and ("--survived" not in selector.views or "--new" in selector.views):
        raise UsageError("show: --all goes only with --survived, and not with --new")
    return (selector.one_value("--survived", ("--new", "--all")), "--new" in selector.views,
            "--all" in selector.views)


def _observed_group(config, group_dir):
    """(manifest, parts) of a group, read as one observation: a group the run cache's cleanup removed before or while
    they were read is no longer in the cache (ProgonError), never one whose parts died (a part read gone is lost)."""
    from . import group
    gone = ProgonError("collection", "group %s is no longer in the run cache" % Path(group_dir).name)
    try:
        info = group.load(group_dir)
        parts = group.parts_of(config, info)
    except FileNotFoundError:
        raise gone from None
    if not _still_cached("group", Path(group_dir)):
        raise gone
    return info, parts


def _group_view(config, decision, parts=None):
    """acceptance.survivors_view of the group of `decision` from one observation of its parts: `parts` (group.Part)
    the caller shows, else read now."""
    from . import acceptance, group
    if parts is None:
        parts = _observed_group(config, decision.directory)[1]
    return acceptance.survivors_view(config, decision, acceptance.observed_parts(parts))


def _survivors_view(config, run_dir, report):
    """acceptance.survivors_view of a finished run: its own, or for a part the group's narrowed to the part (its
    `unfinished` set while a part of the group is not finished); None for a run without mutation results or a part
    whose group is gone."""
    from . import acceptance
    if not report.get("mutation"):
        return None
    try:
        decision = acceptance.resolve(config, run_dir.name)
    except UsageError:  # a part whose group is gone: shown as before
        return None
    if decision.kind == "run":
        # the report shown is the run's final one: it is written before the state says finished
        return acceptance.survivors_view(config, decision, {run_dir: (acceptance.run_status(run_dir), report)})
    view = _group_view(config, decision)
    return view if view.unfinished is not None else acceptance.projection(view, run_dir)


def _unfinished_view_line(config, run_dir):
    """The line of a run or part still going that accepted survivors are hidden once it is finished, naming what is
    not finished; None when it is (or its group is gone)."""
    from . import acceptance
    try:
        finished, why = acceptance.readiness(acceptance.resolve(config, run_dir.name))
    except UsageError:
        return None
    return None if finished else "%s (%s)" % (acceptance.HIDDEN_WHEN_FINISHED, why)


def _show_survivors(config, run_dir, report, selector, as_json):
    from .summary import (KNOWN, NEW, NOTHING_TO_COMPARE, compare_survivors, mutation_view, survivor_lines,
                          survivors_of, view_object)
    file_filter, only_new, show_all = _survived_args(selector)
    rows = survivors_of(report, file_filter)
    view = mutation_view(report.get("mutation"))
    if not only_new:
        accepted = _survivors_view(config, run_dir, report)
        if accepted is not None and accepted.unfinished is not None:
            from .acceptance import unfinished_line
            if as_json:
                _emit(json.dumps(view_object(view, rows, warnings=[unfinished_line(accepted)]), indent=1,
                                 ensure_ascii=False))
                return 0
            for line in survivor_lines(report, file_filter) + [unfinished_line(accepted)]:
                _emit(line)
            return 0
        if accepted is not None:
            from .summary import accepted_survivor_lines, accepted_view_object
            if as_json:
                _emit(json.dumps(accepted_view_object(view, accepted, file_filter), indent=1, ensure_ascii=False))
                return 0
            for line in accepted_survivor_lines(report, accepted, run_dir.name, file_filter, show_all):
                _emit(line)
            return 0
        if as_json:
            _emit(json.dumps(view_object(view, rows), indent=1, ensure_ascii=False))
            return 0
        for line in survivor_lines(report, file_filter):
            _emit(line)
        return 0
    # --new: each survivor against the previous finished run of the project and kind; without one, or without its
    # mutation results, there is nothing to compare
    plan = store.read_json(run_dir / "plan.json")
    found = store.previous_run(config.runs_dir, run_dir, lambda p: p.get("project") == plan["project"]
                               and p.get("kind") == plan["kind"] and not p.get("nothing_to_mutate"))
    previous = previous_id = unavailable = None
    if found is not None:
        previous_id = found.name
        try:
            path = found / "report.json"
            candidate = model.read_report(path)
            model.validate_comparison_records(candidate.get("mutation"), path)
            previous = candidate
        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
            # the earlier report is only what the comparison needs: the current survivors are still shown, none of
            # them compared
            unavailable = " ".join(str(exc).split()) or type(exc).__name__
    # the classes of every survivor; then, for a finished run (or a part of a finished group), the accepted ones
    # are not listed
    compared = compare_survivors(rows, previous)
    accepted = _survivors_view(config, run_dir, report)
    hidden = accepted.unfinished is not None if accepted is not None else False
    if as_json:
        if accepted is not None and not hidden:
            from .summary import accepted_new_object
            _emit(json.dumps(accepted_new_object(view, accepted, compared, file_filter, compared_with=previous_id,
                                                 comparison_unavailable=unavailable), indent=1, ensure_ascii=False))
            return 0
        more = {"warnings": [_unfinished_text(accepted)]} if hidden else {}
        _emit(json.dumps(view_object(view, compared[NEW], compared_with=previous_id, known=compared[KNOWN],
                                     nothing_to_compare=compared[NOTHING_TO_COMPARE],
                                     comparison_unavailable=unavailable, **more), indent=1, ensure_ascii=False))
        return 0
    against = "%s (its report cannot be read: %s)" % (previous_id, unavailable) if unavailable else previous_id
    if accepted is not None and not hidden:
        lines = survivor_lines(report, file_filter, compared, against, accepted, run_dir.name)
    else:
        lines = survivor_lines(report, file_filter, compared, against)
        lines += [_unfinished_text(accepted)] if hidden else []
    for line in lines:
        _emit(line)
    return 0


def _show_accepted(config, ref, directory, selector, as_json):
    """`show <run|group> --accepted [<file>] [--all]`: the registry's path and the entries the run (a part's: its
    group's) decides on, each with its id, state, reason and the command that drops it: matched, ambiguous and stale
    ones; with --all, also those not in the run. Refused while the run, or a part of the group, is not finished."""
    from . import acceptance
    file_filter = selector.one_value("--accepted", ("--all",))
    show_all = "--all" in selector.views
    decision = acceptance.resolve(config, directory.name)
    view = acceptance.survivors_view(config, decision, acceptance.observe(decision))
    if view.unfinished is not None:
        raise UsageError("show --accepted: the %s %s is not finished (%s); accepted entries are shown once it is"
                         % (decision.kind, decision.id, view.unfinished))
    rows = acceptance.accepted_rows(view, ref, file_filter, show_all)
    if as_json:
        _emit(json.dumps({"registry": view.registry, "warnings": list(view.warnings), "entries": rows}, indent=1,
                         ensure_ascii=False))
        return 0
    for line in acceptance.accepted_lines(view, ref, rows, file_filter, show_all):
        _emit(line)
    return 0


def _unfinished_text(view):
    from .acceptance import unfinished_line
    return unfinished_line(view)


def _show_timeouts(mutation, selector, as_json, view=None):
    """`--timeouts` of a run's mutation part (a group's merged one, with its `view`); None: no mutation results."""
    from .summary import incomplete_line, mutation_view, timeout_lines, timeouts_of, view_object
    file_filter = selector.one_value("--timeouts")
    group_view = view is not None
    view = view or mutation_view(mutation)
    mutants = (mutation or {}).get("mutants") or []
    if as_json:
        _emit(json.dumps(view_object(view, timeouts_of(mutants, file_filter)), indent=1, ensure_ascii=False))
        return 0
    if mutation is None:
        # a group's parts without a mutation result: its data is none, not a run without mutation results
        _emit(incomplete_line(view[0], view[1]) if group_view else "no mutation results")
        return 0
    for line in timeout_lines(mutants, file_filter, incomplete_line(view[0], view[1])):
        _emit(line)
    return 0


def _show_errors(mutation, selector, as_json, view=None):
    """`--errors`, as `--timeouts`."""
    from .summary import error_lines, errors_of, incomplete_line, mutation_view, view_object
    file_filter = selector.one_value("--errors")
    group_view = view is not None
    view = view or mutation_view(mutation)
    mutants = (mutation or {}).get("mutants") or []
    if as_json:
        _emit(json.dumps(view_object(view, errors_of(mutants, file_filter)), indent=1, ensure_ascii=False))
        return 0
    if mutation is None:
        _emit(incomplete_line(view[0], view[1]) if group_view else "no mutation results")
        return 0
    for line in error_lines(mutants, file_filter, incomplete_line(view[0], view[1])):
        _emit(line)
    return 0


def _show_skipped(report, selector, as_json):
    from .summary import skip_reason, skipped_lines, skipped_of
    if not isinstance(selector, _Selector):
        selector = _Selector.parse(selector)
    suite_filter = selector.one_value("--skipped")
    if as_json:
        tests = [dict(t, reason=skip_reason(t)) for t in skipped_of(report, suite_filter)]
        _emit(json.dumps({"tests": tests}, indent=1, ensure_ascii=False))
        return 0
    for line in skipped_lines(report, suite_filter):
        _emit(line)
    return 0


def _load_report(run_dir):
    path = run_dir / "report.json"
    if not path.is_file():
        state = store.read_state(run_dir)
        raise UsageError("run %s has no report yet (status: %s)" % (run_dir.name, state.get("status", "unknown")))
    return model.read_report(path)


def _resolve_ref(config, ref):
    """("run" | "group", directory) of a reference; one that starts with "-" is an option, never a run id."""
    if ref.startswith("-"):
        raise UsageError("%s is an option, not a run or group id (ids never start with \"-\")" % ref)
    return store.resolve(config.runs_dir, config.groups_dir, ref)


def _build_log_text_only(as_json):
    """`--build-log` prints the build logs as text: there is no JSON form of them."""
    if as_json:
        raise UsageError("show: --build-log is text only; drop --json (meta.image_build of the report has the stage "
                         "as JSON: progon show <run> --json)")


def cmd_show(config, args):
    from .summary import find_tests, on_disk, survivor_lines, test_detail_lines
    head = args[:args.index("--")] if "--" in args else args
    as_json = "--json" in head
    if "--json" in head:
        args = list(args)
        args.remove("--json")
    if not args or args[0] == "--":
        raise UsageError("show needs a run id (or `last`)")
    kind, run_dir = _resolve_ref(config, args[0])
    selector = _Selector.parse(args[1:])
    if "--accepted" in selector.views:
        return _show_accepted(config, run_dir.name, run_dir, selector, as_json)
    if kind == "group":
        return _show_group(config, run_dir, selector, as_json)
    if not (run_dir / "report.json").is_file() and store.read_state(run_dir).get("status") in ("running", "starting"):
        return _show_running(config, run_dir, selector, as_json)
    report = _load_report(run_dir)
    if "--survived" in selector.views:
        return _show_survivors(config, run_dir, report, selector, as_json)
    if "--skipped" in selector.views:
        return _show_skipped(report, selector, as_json)
    if "--timeouts" in selector.views:
        return _show_timeouts(report.get("mutation"), selector, as_json)
    if "--errors" in selector.views:
        return _show_errors(report.get("mutation"), selector, as_json)
    if selector.only("--build-log"):
        from .summary import build_log_lines
        _build_log_text_only(as_json)
        for line in build_log_lines(run_dir, report):
            _emit(line)
        return 0
    if selector.only("--infra"):
        from .summary import infra_lines
        if as_json:
            _emit(json.dumps(_infra_object(report), indent=1, ensure_ascii=False))
            return 0
        for line in infra_lines(report, run_id=run_dir.name):
            _emit(line)
        return 0
    if selector.only("--failed"):
        tests = [t for t in report["results"]["tests"] if t["status"] == model.FAILED and model.is_counted(t)]
        stages = [s for s in report["stages"] if s["status"] == "fail"]
        if as_json:
            _emit(json.dumps({"tests": tests, "stages": stages}, indent=1))
            return 0
        for stage in stages:
            _emit("stage %s failed: %s%s" % (stage["name"], stage.get("reason", ""),
                                             " (log %s)" % on_disk(stage["log"]) if stage.get("log") else ""))
        for test in tests:
            for line in test_detail_lines(test, run_dir / "results"):
                _emit(line)
            _emit("")
        if not tests and not stages:
            _emit("no failures")
        return 0
    if not selector.views and len(selector.values) == 1:
        name = selector.values[0]
        tests = find_tests(report, name)
        if not tests:
            raise UsageError("no test matches %r in run %s" % (name, run_dir.name))
        if len(tests) > 20 and not as_json:
            raise UsageError("%d tests match %r; be more specific" % (len(tests), name))
        if as_json:
            _emit(json.dumps(tests, indent=1))
            return 0
        for index, test in enumerate(tests):
            if index:
                _emit("")
            for line in test_detail_lines(test, run_dir / "results"):
                _emit(line)
        return 0
    if selector:
        raise UsageError("show: expected one of <test>, --failed, --infra, --skipped, --survived, --timeouts, --errors")
    upload = store.read_state(run_dir).get("upload")
    upload = upload if isinstance(upload, dict) else None  # a run an earlier client recorded has none
    if as_json:
        _emit(json.dumps(report if upload is None else dict(report, upload=upload), indent=1))
    else:
        _emit(_run_summary_text(config, run_dir))
        if upload is not None:
            _emit(_upload_line(upload))
    return 0


def _upload_line(upload):
    """The way the run's sources reached its VM, from the `upload` of its state.json (progon.sources):
    `upload: source store, 120 files, 3 sent (40 KiB)`, `upload: archive (fallback source_store_unavailable)` or
    `upload: unknown`. A count the record does not hold (the way was read from the VM's diagnostics after lost
    answers) is left out, never shown as 0: `upload: source store`."""
    from .retention import size_text

    def count(key):
        value = upload.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None

    via = upload.get("via")
    if via == "source_store":
        line = "upload: source store"
        files, sent, size = count("manifest_files"), count("sent_files"), count("sent_bytes")
        if files is not None:
            line += ", %d files" % files
        if sent is not None:
            line += ", %d sent" % sent
            if size is not None:
                line += " (%s)" % ("%d B" % size if size < 1024 else size_text(size))
        return line
    if via == "archive":
        why = " ".join(str(upload[key]) for key in ("reason", "code") if upload.get(key))
        return "upload: archive (%s)" % why if why else "upload: archive"
    return "upload: unknown"


def _run_summary_text(config, run_dir):
    """The summary of a finished run: its summary.txt, or, for a mutation run with its context, summary_lines of its
    report with the lines of accepting counted now (they change with the registry, never the verdict)."""
    from . import acceptance
    from .summary import summary_lines
    tail = acceptance.tail_or_warning(config, run_dir.name)
    if tail is None:
        text = (run_dir / "summary.txt").read_text().rstrip("\n")
        try:
            report = model.read_report(run_dir / "report.json")
        except (OSError, ValueError, RecursionError):  # RecursionError: nested deeper than the decoder goes
            return text
        return _with_source(report, _logs_on_disk(report, text))
    lines, _ = summary_lines(model.read_report(run_dir / "report.json"))
    return "\n".join(lines + tail)


def _with_source(report, text):
    """A summary.txt an earlier client wrote, without the `source:` line under its first line: with it, from the
    report's snapshot meta. The first line is the verdict line as that client wrote it (its verdict may differ from the
    one this client would give), which a selection with a line break spreads over several physical lines; only the
    report's snapshot and the names in that line are read, so damage elsewhere in the report changes nothing here.
    As written when it has the line, or the report gives none."""
    from .summary import report_snapshot, source_line, verdict_line_count
    line = source_line(report_snapshot(report))
    at = verdict_line_count(report)
    lines = text.split("\n")
    if (not line or at is None or not lines[0].startswith("progon ") or len(lines) < at
            or (len(lines) > at and lines[at].startswith("source: "))):
        return text
    return "\n".join(lines[:at] + [line] + lines[at:])


def _logs_on_disk(report, text):
    """A summary.txt written when the run ended, with each failed stage's ` log=<path>` the run directory no longer
    holds marked (summary.on_disk): the raw results go before the run (retention). As written when the report has
    no stages."""
    from .summary import on_disk
    stages = report.get("stages")
    if not isinstance(stages, list):
        return text
    for stage in stages:
        log = stage.get("log") if stage.get("status") == "fail" else None
        if log and not os.path.lexists(log):
            text = text.replace(" log=%s\n" % log, " log=%s\n" % on_disk(log))
            if text.endswith(" log=%s" % log):
                text = text[:-len(log)] + on_disk(log)
    return text


def _infra_object(report):
    """`show --infra --json` of a finished run."""
    from .summary import mutation_view
    meta = report["meta"]
    completeness, reason, _, _ = mutation_view(report.get("mutation"))
    return {"vm": meta.get("vm"), **({"vm_host": meta["vm_host"]} if "vm_host" in meta else {}),
            "grant_id": meta.get("grant_id"), "cleanup": meta.get("cleanup"),
            "stages": [s for s in report["stages"] if s["status"] == "fail"],
            "broker": meta.get("broker"), "death": meta.get("death"),
            "completeness": completeness, "incomplete_reason": reason,
            "unreadable": (report.get("mutation") or {}).get("unreadable"),
            "export": meta.get("export"), "runner_memory": meta.get("runner_memory"),
            "runner_cpu": meta.get("runner_cpu")}


def _show_group(config, group_dir, selector, as_json):
    from . import group
    from .summary import live_survivor_line, on_disk, survivor_line, test_detail_lines
    info, parts = _observed_group(config, group_dir)
    if info.get("independent") and {"--survived", "--timeouts", "--errors"}.intersection(selector.views):
        raise UsageError("show mutation results by part run id (progon status %s lists the ids)" % info["group_id"])
    running = [p for p in parts if not p.done]
    if "--survived" in selector.views:
        from .summary import (KNOWN, NEW, NOTHING_TO_COMPARE, compare_survivors, survivor_lines, survivors_of,
                              view_object)
        file_filter, only_new, show_all = _survived_args(selector)
        rows = group.survivors(parts)
        if file_filter:
            rows = [r for r in rows if file_filter in r["file"]]
        aggregate = group.counts(parts)
        view = (aggregate["completeness"], None, aggregate["done"], aggregate["plan_size"])
        merged = group.merged_mutation(parts)
        from . import acceptance
        accepted = _group_view(config, acceptance.resolve(config, info["group_id"]), parts)
        hidden = acceptance.unfinished_line(accepted) if accepted.unfinished is not None else None
        if not only_new:
            if accepted.unfinished is None:
                from .summary import accepted_survivor_lines, accepted_view_object
                if as_json:
                    _emit(json.dumps(accepted_view_object(view, accepted, file_filter, group_id=info["group_id"],
                                                          parts=group.part_rows(parts)), indent=1, ensure_ascii=False))
                    return 0
                for part in parts:
                    if not (part.report or {}).get("mutation"):
                        _emit("part %d %s: no mutation result (%s)" % (part.number, part.run_id, part.label))
                for line in accepted_survivor_lines(
                        {"mutation": merged or {"mutants": [], "completeness": aggregate["completeness"]}}, accepted,
                        info["group_id"], file_filter, show_all):
                    _emit(line)
                return 0
        if only_new:
            # the parts together against the previous group of the project and kind whose parts have all ended
            if running:
                raise UsageError("--new compares a finished group; %d of %d parts are still running"
                                 % (len(running), len(parts)))
            found = group.previous_group(config, info)
            previous = previous_id = None
            if found is not None:
                previous_id, previous_parts = found
                previous = {"mutation": group.merged_mutation(previous_parts)}
            rows = [r for r in rows if not r.get("running")]
            # the classes of every survivor; then, when every part is finished, the accepted ones are not listed
            compared = compare_survivors(rows, previous)
            if as_json:
                if hidden is None:
                    from .summary import accepted_new_object
                    _emit(json.dumps(accepted_new_object(view, accepted, compared, file_filter,
                                                         group_id=info["group_id"], parts=group.part_rows(parts),
                                                         compared_with=previous_id), indent=1, ensure_ascii=False))
                    return 0
                _emit(json.dumps(view_object(view, compared[NEW], group_id=info["group_id"],
                                             parts=group.part_rows(parts), compared_with=previous_id,
                                             known=compared[KNOWN], nothing_to_compare=compared[NOTHING_TO_COMPARE],
                                             warnings=[hidden]), indent=1))
                return 0
            merged_report = {"mutation": merged or {"mutants": [], "completeness": aggregate["completeness"]}}
            if hidden is None:
                lines = survivor_lines(merged_report, file_filter, compared, previous_id, accepted, info["group_id"])
            else:
                lines = survivor_lines(merged_report, file_filter, compared, previous_id) + [hidden]
            for line in lines:
                _emit(line)
            return 0
        if not running and not as_json:
            for part in parts:
                if not (part.report or {}).get("mutation"):
                    _emit("part %d %s: no mutation result (%s)" % (part.number, part.run_id, part.label))
            for line in survivor_lines({"mutation": merged or {"mutants": [], "completeness": aggregate["completeness"]}},
                                       file_filter):
                _emit(line)
            _emit(hidden)
            return 0
        if as_json:
            _emit(json.dumps(view_object(view, rows, group_id=info["group_id"], parts=group.part_rows(parts),
                                         warnings=[hidden]), indent=1))
            return 0
        if running:
            _emit("group %s: %d of %d parts still running; survivors known so far"
                  % (info["group_id"], len(running), len(parts)))
        for part in parts:
            if part.done and not (part.report or {}).get("mutation"):
                _emit("part %d %s: no mutation result (%s)" % (part.number, part.run_id, part.label))
        for row in rows:
            _emit(live_survivor_line(row) if row.get("running") else survivor_line(row))
        if not rows:
            # parts still going: the data is not complete, and an empty list is no "no survivors"
            from .summary import incomplete_line
            _emit(incomplete_line(aggregate["completeness"]) or "no survivors")
        _emit(hidden)
        return 0
    if "--timeouts" in selector.views or "--errors" in selector.views:
        aggregate = group.counts(parts)
        view = (aggregate["completeness"], None, aggregate["done"], aggregate["plan_size"])
        show = _show_timeouts if "--timeouts" in selector.views else _show_errors
        return show(group.merged_mutation(parts), selector, as_json, view)
    if selector.only("--build-log"):
        from .summary import build_log_lines
        _build_log_text_only(as_json)
        # each part built or took its own image on its own VM: per part, named
        for part in parts:
            if part.report is None:
                _emit("part %d %s: no report (%s)" % (part.number, part.run_id, part.status))
                continue
            _emit("part %d %s:" % (part.number, part.run_id))
            for line in build_log_lines(part.run_dir, part.report):
                _emit("  " + line)
        return 0
    if selector.only("--infra"):
        from .summary import infra_lines
        # each part's own: memory and exports are per part, never summed
        if as_json:
            _emit(json.dumps({"group_id": info["group_id"], "parts": [
                dict(row, infra=_infra_object(part.report) if part.report is not None else None)
                for row, part in zip(group.part_rows(parts), parts)]}, indent=1, ensure_ascii=False))
            return 0
        for part in parts:
            if part.report is None:
                _emit("part %d %s: no report (%s)" % (part.number, part.run_id, part.status))
                continue
            _emit("part %d %s:" % (part.number, part.run_id))
            for line in infra_lines(part.report, run_id=part.run_id):
                _emit("  " + line)
        return 0
    if selector.only("--failed"):
        tests, stages = group.failures(parts)
        if as_json:
            _emit(json.dumps({"group_id": info["group_id"], "parts": group.part_rows(parts), "tests": tests,
                              "stages": stages}, indent=1))
            return 0
        for part in running:
            _emit("part %d %s is still running" % (part.number, part.run_id))
        for stage in stages:
            _emit("part %d: stage %s failed: %s%s" % (stage["part"], stage["name"], stage.get("reason", ""),
                                                     " (log %s)" % on_disk(stage["log"]) if stage.get("log") else ""))
        for test in tests:
            if test.get("running"):
                _emit("part %d: FAIL %s %s" % (test["part"], test["suite"], test["test"]))
                continue
            _emit("part %d:" % test["part"])
            part_dir = next((p.run_dir for p in parts if p.number == test["part"]), None)
            for line in test_detail_lines(test, part_dir / "results" if part_dir else None):
                _emit(line)
            _emit("")
        if not tests and not stages:
            _emit("no failures")
        return 0
    if selector:
        raise UsageError("show <group>: expected --failed, --survived, --timeouts, --errors or --infra")
    if running:
        raise UsageError("group %s is still running: only --failed and --survived are available until all parts end"
                         % info["group_id"])
    lines, code = group.summary_with_tail(config, info, parts)
    if as_json:
        rows = group.part_rows(parts)
        for row, part in zip(rows, parts):
            row["report"] = part.report
        _emit(json.dumps(dict(info, exit=code, label=group.result(parts)[1], parts=rows), indent=1))
    else:
        for line in lines:
            _emit(line)
    return 0


def _group_status(config, group_dir, as_json):
    from . import group
    info, parts = _observed_group(config, group_dir)
    finished = all(p.done for p in parts)
    if as_json:
        rows = group.part_rows(parts)  # shared with `show --json`, which shows no owner
        for row, part in zip(rows, parts):
            row["live"] = None if part.done else part.live() or None
            row["owner"] = part.state.get("owner")  # each part's own state; null for an earlier client's part
        status = ("finished" if finished else "unknown" if any(p.status == "unknown" for p in parts)
                  else "running")  # as the text: a part progon cannot follow is not running as far as it knows
        _emit(json.dumps({"group_id": info["group_id"], "status": status,
                          "exit": group.result(parts)[0] if finished else None, "parts": rows}, indent=1))
        return 0
    if finished:
        lines, code = group.summary_with_tail(config, info, parts)
        _emit("group %s: finished exit=%d" % (info["group_id"], code))
        for line in lines:
            _emit(line)
        return 0
    for line in group.status_lines(info, parts):
        _emit(line)
    if any(p.status == "unknown" for p in parts):  # as a lost part: one line names it, nothing is filtered
        for line in _unknown_part_tail(config, info, parts):
            _emit(line)
    return 0


def _unknown_part_tail(config, info, parts):
    """The line of a mutation group with a part progon cannot follow: accepted survivors are hidden once it is
    finished, naming the parts that are not, whatever the other parts have written; [] for a group of no mutation
    kind (no run context)."""
    from . import acceptance
    try:
        decision = acceptance.resolve(config, info["group_id"])
    except UsageError:
        return []
    return acceptance.unfinished_lines(decision, acceptance.observed_parts(parts))


def _wait_group(config, group_dir, stop=None):
    """Block until every part has ended: a line per part as it ends, then the combined summary. A stop (Ctrl-C) leaves
    the parts running; with `stop` (_run_split's, set by its signal handlers), a stop requested cancels every part
    once and the wait goes on until they end."""
    from . import group
    gone = ProgonError("collection", "group %s is no longer in the run cache" % group_dir.name)
    try:
        info = group.load(group_dir)
    except FileNotFoundError:
        raise gone from None
    reported = set()
    stop = stop if stop is not None else {"requested": False, "done": False}
    try:
        while True:
            if stop["requested"] and not stop["done"]:
                stop["done"] = True
                _emit("stopping: every part is cancelled")
                _cancel_parts(config, info)
            parts = group.parts_of(config, info)
            if not _still_cached("group", group_dir):
                # removed by the run cache's cleanup (it had ended) while its parts were read: what was read of them
                # is not theirs, a part read gone is not a part that died
                raise gone
            unknown = [p for p in parts if p.status == "unknown"]
            if unknown:
                # As `wait` of one run: no verdict for a group with a part progon cannot follow.
                for part in unknown:
                    _emit("part %d %s: %s" % (part.number, part.run_id, _unidentified(part.run_dir)))
                for line in _unknown_part_tail(config, info, parts):
                    _emit(line)
                return EXIT_INFRASTRUCTURE
            for part in parts:
                if part.done and part.number not in reported:
                    reported.add(part.number)
                    if not info.get("independent"):
                        _emit("part %d %s ended: %s" % (part.number, part.run_id, part.label))
            if len(reported) == len(parts):
                lines, code = group.summary_with_tail(config, info, parts)
                for line in lines:
                    _emit(line)
                return code
            time.sleep(2)
    except KeyboardInterrupt:
        _emit("the parts keep running: progon wait %s, or progon cancel %s" % (info["group_id"], info["group_id"]))
        raise


def _cancel_parts(config, info):
    """`cancel` of every part of a group, a line for each; EXIT_INFRASTRUCTURE when a part's supervisor cannot be told
    apart from another process, else 0."""
    from . import orchestrate
    code = 0
    for part in info["parts"]:
        part_dir = config.runs_dir / part["run_id"]
        result = orchestrate.cancel(part_dir)
        if result == "sent":
            _emit("cancelling part %d %s; progon stops the runner and releases the grant" % (part["part"], part["run_id"]))
        elif result == "unknown":
            _emit("part %d %s: %s" % (part["part"], part["run_id"], _unidentified(part_dir)))
            code = EXIT_INFRASTRUCTURE
        else:
            _emit("part %d %s is not running" % (part["part"], part["run_id"]))
    return code


def _settle_debts(config):
    """Release the grants earlier runs here left unreleased (progon.debts), once the command's arguments are good."""
    from . import debts
    debts.settle(config)


def cmd_status(config, args):
    from .live import status_text
    as_json = "--json" in args
    rest = [a for a in args if a != "--json"]
    if len(rest) != 1:
        raise UsageError("status needs one run or group id (or `last`)")
    _settle_debts(config)
    kind, run_dir = _resolve_ref(config, rest[0])
    if kind == "group":
        return _group_status(config, run_dir, as_json)
    state = store.settled_state(run_dir)
    status = state.get("status", "unknown")
    launch_failure = store.abandoned_start(run_dir, state)
    if launch_failure:
        status = "lost (%s)" % launch_failure
    elif status in ("running", "starting") and not store.run_alive(state):
        status = ("unknown: %s" % _unidentified(run_dir) if store.unidentified(state)
                  else "lost (supervisor not running; see %s)" % (run_dir / "progress.log"))
    if as_json:
        # `owner` always: null for a run an earlier client prepared, which kept none; the way the sources went up
        # (`upload`) is `progon show <run>`'s alone
        shown = {key: value for key, value in state.items() if key != "upload"}
        _emit(json.dumps(dict(shown, status=status, run_id=run_dir.name, owner=state.get("owner")), indent=1))
        return 0
    _emit("run %s: %s%s" % (run_dir.name, status, _where_text(state)))
    if state.get("status") == "finished":
        _emit(_run_summary_text(config, run_dir))
        return 0
    line = _source_line(run_dir)
    if line:
        _emit(line)
    live = store.read_live(run_dir / "live-state.json")
    if live:
        _emit(status_text(live))
        return 0
    log = run_dir / "progress.log"
    if log.is_file():
        lines = [l for l in log.read_text(errors="replace").splitlines() if l.strip()]
        for line in lines[-10:]:
            _emit("  " + line)
    return 0


def cmd_wait(config, args):
    """`wait <id>...` or `wait --all` (every run and group still going): each summary as it ends; the worst exit."""
    from .group import worst
    if not (args == ["--all"] or (args and "--all" not in args)):
        raise UsageError("wait needs run or group ids (or `last`), or --all")
    _settle_debts(config)
    if args == ["--all"]:
        targets = _running_targets(config)
        if not targets:
            _emit("no run is going")
            return 0
    else:
        targets = [_resolve_ref(config, ref) for ref in args]
    if len(targets) == 1:
        kind, run_dir = targets[0]
        return _wait_group(config, run_dir) if kind == "group" else _wait_run(config, run_dir)
    codes = {}
    unfollowed = []
    removed = []
    pending = list(targets)
    _emit("waiting for %d: %s" % (len(pending), " ".join(path.name for _, path in pending)))
    while pending:
        for kind, path in list(pending):
            outcome = _wait_outcome(config, kind, path)
            if outcome is None:
                continue
            pending.remove((kind, path))
            _emit("")
            if outcome[0] == "removed":
                # the run cache's cleanup removed it after its id was resolved: no result to read, counted as exit 2
                removed.append(path.name)
                _emit("%s %s is no longer in the run cache" % (kind, path.name))
                continue
            if outcome[0] == "unfollowed":
                # Never followed, never a verdict: said once, counted as exit 2.
                unfollowed.append(path.name)
            else:
                codes[path.name] = outcome[1]
            for line in outcome[-1]:
                _emit(line)
        if pending:
            time.sleep(2)
    _emit("")
    ended = ", ".join("%s exit=%d" % item for item in codes.items())
    if unfollowed or removed:
        # Not ended as far as progon knows (not followed), or removed by the run cache's cleanup while waited for (no
        # result to read): they are not counted as ended, and the wait is exit 2 for them.
        notes = (["not followed (supervisor not identified): " + " ".join(unfollowed)] if unfollowed else []) \
            + (["no longer in the run cache: " + " ".join(removed)] if removed else [])
        _emit("%d ended%s; %s" % (len(codes), ": " + ended if ended else "", "; ".join(notes)))
        return worst(list(codes.values()) + [EXIT_INFRASTRUCTURE])
    _emit("all %d ended: %s" % (len(codes), ended))
    return worst(list(codes.values()))


def _wait_outcome(config, kind, path):
    """What `wait` of several sees of one target: ("removed",), ("unfollowed", lines), ("ended", exit code, lines), or
    None while it goes on. What was read of a target the run cache's cleanup removed meanwhile is not used (the cleanup
    takes it out of the cache whole, but a read that began before may have lost some of its files): one gone after
    the read is removed."""
    if not _still_cached(kind, path):
        return ("removed",)
    try:
        unknown = _unknown_lines(config, kind, path)
        code = None if unknown else _ended(config, kind, path)
        lines = _ended_lines(config, kind, path) if code is not None else None
    except (FileNotFoundError, ProgonError):
        if _still_cached(kind, path):
            raise
        return ("removed",)
    if not _still_cached(kind, path):
        return ("removed",)
    if unknown:
        return ("unfollowed", unknown)
    return None if code is None else ("ended", code, lines)


def _ended_lines(config, kind, path):
    """The summary lines of a run or group that has ended."""
    if kind == "group":
        from . import group
        info = group.load(path)
        return group.summary_with_tail(config, info, group.parts_of(config, info))[0]
    if (path / "summary.txt").is_file():
        return _run_summary_text(config, path).splitlines()
    state = store.read_state(path)
    launch_failure = store.abandoned_start(path, state)
    if launch_failure:
        return ["run %s: %s" % (path.name, launch_failure)]
    return ["run %s: %s" % (path.name, _unidentified(path)) if store.unidentified(state)
            else "run %s: supervisor is gone without a result; see %s" % (path.name, path / "progress.log")]


def _still_cached(kind, path):
    """Whether a run or group resolved earlier is still in the run cache (the cleanup may remove an ended one)."""
    from . import group
    return (path / group.GROUP_FILE).is_file() if kind == "group" else path.is_dir()


def _unknown_lines(config, kind, path):
    """The lines for a run, or the parts of a group, whose supervisor cannot be told apart from another process with
    its pid (store.unidentified): progon does not follow them. [] when there is none."""
    if kind == "group":
        from . import group
        info = group.load(path)
        parts = group.parts_of(config, info)
        lines = ["part %d %s: %s" % (p.number, p.run_id, _unidentified(p.run_dir)) for p in parts
                 if p.status == "unknown"]
        return lines + _unknown_part_tail(config, info, parts) if lines else []
    state = store.settled_state(path)  # a supervisor that just finished is not unknown
    if state.get("status") in ("running", "starting") and store.unidentified(state):
        return ["run %s: %s" % (path.name, _unidentified(path))]
    return []


def _ended(config, kind, path):
    """The exit code of a run or group that has ended, else None (also for one progon cannot follow)."""
    if kind == "group":
        from . import group
        parts = _observed_group(config, path)[1]
        return group.result(parts)[0] if all(p.done for p in parts) else None
    state = store.settled_state(path)
    if state.get("status") == "finished":
        return int(state.get("exit", EXIT_INFRASTRUCTURE))
    if store.abandoned_start(path, state):
        return EXIT_INFRASTRUCTURE
    if state.get("status") in ("running", "starting") and not store.run_alive(state) \
            and not store.unidentified(state):
        return EXIT_INFRASTRUCTURE  # the supervisor is gone without a result
    return None


def _running_targets(config):
    """Runs and groups still going; the parts of a group are waited for through their group."""
    from . import group
    targets = []
    in_groups = set()
    if config.groups_dir.is_dir():
        for path in sorted(config.groups_dir.iterdir()):
            if (path / group.GROUP_FILE).is_file():
                try:
                    info = group.load(path)
                except FileNotFoundError:
                    continue  # removed meanwhile by the run cache's cleanup: it had ended
                in_groups |= {p["run_id"] for p in info["parts"]}
                with contextlib.suppress(ProgonError):  # removed meanwhile: it had ended
                    if _ended(config, "group", path) is None:
                        targets.append(("group", path))
    if config.runs_dir.is_dir():
        for path in sorted(config.runs_dir.iterdir()):
            if (path / "plan.json").is_file() and path.name not in in_groups and _ended(config, "run", path) is None \
                    and path.is_dir():  # a run removed meanwhile reads as no state: it had ended
                targets.append(("run", path))
    return targets


def _wait_run(config, run_dir):
    while True:
        if not run_dir.is_dir():  # the run cache's cleanup removed it after its id was resolved (retention)
            raise ProgonError("collection", "run %s is no longer in the run cache" % run_dir.name)
        state = store.settled_state(run_dir)
        if state.get("status") == "finished":
            try:
                text = _run_summary_text(config, run_dir)
            except FileNotFoundError:
                if run_dir.is_dir():
                    raise
                continue  # removed while it was read: said at the top of the loop
            _emit(text)
            return int(state.get("exit", EXIT_INFRASTRUCTURE))
        launch_failure = store.abandoned_start(run_dir, state)
        if launch_failure:
            raise ProgonError("collection", "run %s: %s" % (run_dir.name, launch_failure))
        if state.get("status") in ("running", "starting") and not store.run_alive(state):
            if store.unidentified(state):
                raise ProgonError("collection", "run %s: %s" % (run_dir.name, _unidentified(run_dir)))
            raise ProgonError("collection", "run %s: supervisor is gone without a result; see %s"
                              % (run_dir.name, run_dir / "progress.log"))
        time.sleep(2)


def cmd_cancel(config, args):
    from . import orchestrate
    if len(args) != 1:
        raise UsageError("cancel needs one run or group id (or `last`)")
    kind, run_dir = _resolve_ref(config, args[0])
    if kind == "group":
        from . import group
        return _cancel_parts(config, group.load(run_dir))
    result = orchestrate.cancel(run_dir)
    if result == "unknown":
        _emit("run %s: %s" % (run_dir.name, _unidentified(run_dir)))
        return EXIT_INFRASTRUCTURE
    if result == "sent":
        from .live import status_text
        live = store.read_live(run_dir / "live-state.json")
        _emit("cancelling %s%s; progon stops the runner and releases the grant; the summary (`progon wait %s`) "
              "names the stage and its last log lines" % (run_dir.name, _where_text(store.read_state(run_dir)),
                                                          run_dir.name))
        if live:
            _emit("at cancel: " + status_text(live))
        return 0
    _emit("run %s is not running" % run_dir.name)
    return 0


# The machine codes of a refused `accept` or `accept --drop`, one per refused argument (a handle, an entry id) or per
# refused whole: what the run, its profile, its registry or the reason lacks (client/docs/model.md "Accepting
# survivors").
UNKNOWN_HANDLE = "unknown"  # no mutant of the run or group has this handle; --drop: no entry of the registry is it
REPEATED = "repeated"  # the argument is named more than once
NOT_SURVIVED = "not-survived"  # the mutant's status is not Survived (NoCoverage included)
NO_FINGERPRINT = "no-fingerprint"  # no full fingerprint: none from the adapter, no area, an unknown replacement
AMBIGUOUS = "ambiguous"  # another mutant of the run or group has the same full fingerprint
OTHER_REASON = "other-reason"  # the registry accepts it already, with another reason
NOT_FINISHED = "not-finished"  # the run, or a part of the group, is not `finished`
NO_CONTEXT = "no-context"  # a run (or part) made by a client that recorded no context
NO_REASON = "no-reason"  # --reason missing or empty
NO_PROFILE = "no-profile"  # the run's profile is not there
OUTSIDE_REPOSITORY = "outside-repository"  # the profile is not in the repository of the working directory
REGISTRY_UNUSABLE = "registry-unusable"  # the registry cannot be read, is no registry, or of an unknown format
REGISTRY_CHANGED = "registry-changed"  # the registry or its directory changed under the write, without its lock


class AcceptRefused(UsageError):
    """A refused `accept`: nothing is written. `problems` are (what: a handle, or `run`, `profile`, `registry`,
    `--reason`; machine code; why)."""

    def __init__(self, problems, registry_path=None, drop=False):
        where = "the registry %s is unchanged" % registry_path if registry_path else "no registry is written"
        lines = ["accept %s: nothing %s, %s" % ("--drop refused" if drop else "refused",
                                              "dropped" if drop else "accepted", where)]
        lines += ["  %s: %s: %s" % problem for problem in problems]
        super().__init__("\n".join(lines))
        self.problems = problems


def _registry_refusal(exc, path, arguments, drop):
    """AcceptRefused of a write `registry.apply` refused under its lock: each conflict named by the arguments that
    named its entry (`arguments`: {entry id: [argument...]}), with the same codes as before the write; any other
    refusal by what it was about."""
    from . import registry
    if exc.conflicts:
        problems = []
        for entry_id, kind, known in exc.conflicts:
            why = ("the registry accepts it as %s with the reason %r since this command checked it: drop it first to "
                   "change the reason" % (entry_id, known["reason"]) if kind == registry.OTHER_REASON
                   else "the registry no longer holds its entry %s (dropped since this command checked it)" % entry_id)
            code = OTHER_REASON if kind == registry.OTHER_REASON else UNKNOWN_HANDLE
            problems += [(argument, code, why) for argument in arguments.get(entry_id, [entry_id])]
        return AcceptRefused(problems, path, drop=drop)
    subject = "profile" if exc.code in (registry.OUTSIDE, registry.NO_PROFILE) else "registry"
    return AcceptRefused([(subject, exc.code or REGISTRY_UNUSABLE, str(exc))], path, drop=drop)


def _accept_args(args):
    """(ref, handles, reason or None, drop) of `accept` arguments, read once from the left: the run first; `--drop`
    right after it makes the rest handles or entry ids (`drop` True); else handles and `--reason TEXT` (its value is
    the next word whatever it is, `--drop` too; a `--reason` with no word after it is no reason, refused with the
    handles' refusals)."""
    if not args:
        raise UsageError("accept needs a run id, the handles of its survivors and --reason")
    ref, rest = args[0], args[1:]
    if ref.startswith("-"):
        raise UsageError("%s is an option, not a run or group id (ids never start with \"-\")" % ref)
    if rest[:1] == ["--drop"]:
        targets = rest[1:]
        if any(token.startswith("-") for token in targets):
            raise UsageError("accept --drop takes handles and entry ids only, no option (%s)"
                             % next(t for t in targets if t.startswith("-")))
        if not targets:
            raise UsageError("accept --drop needs the handles or entry ids to drop (progon help setup)")
        return ref, targets, None, True
    handles, reason, given = [], None, False
    index = 0
    while index < len(rest):
        token = rest[index]
        name, equals, inline = token.partition("=")
        if name == "--reason":
            if given:
                raise UsageError("accept takes --reason once")
            given = True
            if equals:
                reason = inline
            elif index + 1 < len(rest):
                index += 1
                reason = rest[index]
        elif token == "--drop":
            raise UsageError("accept: --drop comes right after the run: accept <run> --drop <handle|entry id>...")
        elif token.startswith("-"):
            raise UsageError("accept: unknown option %s (accept <run> <handle>... --reason TEXT)" % token)
        else:
            handles.append(token)
        index += 1
    if not handles:
        raise UsageError("accept needs the handles of the survivors to accept (progon help setup)")
    return ref, handles, reason, False


def _accept_registry(decision, cwd):
    """(profile file, project, registry path, the registry's entries, problems, owned) of the run's context: the
    registry is the one beside the profile registry.owner names (the run's own, or for a profile outside the repository
    the run snapshotted, that repository's: `owned`), written only inside the repository of `cwd`."""
    from . import acceptance, registry
    problems = []
    found = acceptance.contexts(decision)
    lacking = [run_dir.name for run_dir, context in found.items()
               if context is None or not isinstance(context.get("profile"), str)
               or not isinstance(context.get("project"), str)]
    if lacking:
        problems.append(("run", NO_CONTEXT, "%s recorded no context of its run (a client before accepting): its "
                                            "survivors cannot be accepted" % ", ".join(lacking)))
        return None, None, None, {}, problems, False
    owners = sorted({(context["profile"], context["project"]) for context in found.values()})
    if len(owners) != 1:
        problems.append(("run", NO_CONTEXT, "the parts name different profiles: %s"
                         % ", ".join("%s (%s)" % owner for owner in owners)))
        return None, None, None, {}, problems, False
    profile_file, project = owners[0]
    problem = registry.project_problem(project)
    if problem:
        problems.append(("run", NO_CONTEXT, "the run's context: %s" % problem))
        return None, None, None, {}, problems, False
    first = next(iter(found.values()))
    own, why = registry.owner(first)
    if own is None:
        problems.append(("profile", OUTSIDE_REPOSITORY, "%s: its registry cannot be told; run the kind again from the "
                                                        "repository and accept from that run" % why))
        return profile_file, project, None, {}, problems, False
    path = registry.path(own, project)
    owned = "profile_used" in first
    if not owned and not os.path.isfile(profile_file):
        # the run's own profile holds its registry; a temporary one outside the repository (acceptance.contexts read
        # the run as one of the repository's profile) may be gone
        problems.append(("profile", NO_PROFILE, "the run's profile %s is not there" % profile_file))
        return profile_file, project, path, {}, problems, owned
    profile_file = own
    try:
        path = registry.boundary(profile_file, project, cwd, owned=owned)[2]
    except registry.RegistryError as exc:
        problems.append(("profile", OUTSIDE_REPOSITORY, str(exc)))
        return profile_file, project, path, {}, problems, owned
    status, entries = registry.load(path)
    if status not in registry.USABLE:
        problems.append(("registry", REGISTRY_UNUSABLE, "%s is %s: it is not written over; repair or remove it"
                         % (path, status)))
    return profile_file, project, path, {entry["id"]: entry for entry in entries}, problems, owned


def _accept_candidates(decision, observed):
    """{handle: (run directory, mutant, its canonical fingerprint or None)} of every mutant of the run or of every
    part of the group, and {digest: how many mutants have it}: the population of `show` (acceptance.run_mutants), from
    the reports `observed` (acceptance.observe) read."""
    from . import acceptance
    rows = acceptance.run_mutants(decision, {run_dir: report for run_dir, (_, report) in observed.items()})
    names = acceptance.handles([key for key, _, _, _ in rows])
    counts = acceptance.multiplicity(acceptance.digest_of(form) if form else None for _, _, _, form in rows)
    return {names[key]: (run_dir, mutant, form) for key, run_dir, mutant, form in rows}, counts


def _accept_entry(run_dir, mutant, form, reason, date):
    from . import acceptance
    digest = acceptance.digest_of(form)
    place = form["place"]
    line = ((mutant.get("location") or {}).get("start") or {}).get("line")
    return {"id": acceptance.entry_id(digest), "digest": digest, "fingerprint": form,
            "readable": {"file": form["file"], "line": line, "source": place["fragment"],
                         "replacement": place["replacement"], "mutator": place["mutator"]},
            "reason": reason, "run": run_dir.name, "date": date}


def cmd_accept(config, args, cwd=None):
    """`progon accept <run|group> <handle>... --reason TEXT`: every argument is checked first, each refused one named
    with its code; only when none is refused are the entries written, in one `registry.apply`."""
    from . import acceptance, registry
    ref, handles, reason, drop = _accept_args(args)
    cwd = os.getcwd() if cwd is None else os.fspath(cwd)
    decision = acceptance.resolve(config, ref)
    # each part's status, then its report: a finished one whose report is missing or broken is not finished either
    observed = acceptance.observe(decision)
    finished, why = acceptance.readiness(decision, observed=observed)
    if not finished:
        raise AcceptRefused([("run", NOT_FINISHED, "%s: decisions are taken only on a finished run" % why)],
                            drop=drop)
    profile_file, project, path, held, problems, owned = _accept_registry(decision, cwd)
    if drop:
        return _accept_drop(decision, observed, handles, profile_file, project, path, held, problems, cwd, owned)
    if reason is None or not reason.strip():
        problems.append(("--reason", NO_REASON, "why the mutant cannot or need not be killed, for whoever reads "
                                                "the registry"))
    candidates, counts = _accept_candidates(decision, observed)
    date = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    entries = []
    for handle in dict.fromkeys(handles):  # each once, in the order named
        if handles.count(handle) > 1:
            problems.append((handle, REPEATED, "named %d times" % handles.count(handle)))
            continue
        if handle not in candidates:
            problems.append((handle, UNKNOWN_HANDLE, "no mutant of %s has this handle" % decision.id))
            continue
        run_dir, mutant, form = candidates[handle]
        if mutant.get("status") != "Survived":
            problems.append((handle, NOT_SURVIVED, "the mutant is %s: only a survivor is accepted"
                             % mutant.get("status")))
            continue
        if form is None:
            problems.append((handle, NO_FINGERPRINT, "the mutant has no full fingerprint (no place, no area or an "
                                                     "unknown replacement): it cannot be recognized in a later run"))
            continue
        digest = acceptance.digest_of(form)
        if counts[digest] > 1:
            problems.append((handle, AMBIGUOUS, "%d mutants of %s have the same fingerprint: none of them is told "
                                                "from the others" % (counts[digest], decision.id)))
            continue
        entry = _accept_entry(run_dir, mutant, form, (reason or "").strip() or "-", date)
        problem = registry.entry_problem(entry)  # a reason stands in when it is missing: that is its own code
        if problem:
            problems.append((handle, NO_FINGERPRINT, problem))
            continue
        known = held.get(entry["id"])
        if known is not None and reason and reason.strip() and known["reason"] != entry["reason"]:
            problems.append((handle, OTHER_REASON, "%s already accepts it as %s with the reason %r: drop it first "
                                                   "to change the reason" % (path, entry["id"], known["reason"])))
            continue
        entries.append((handle, entry))
    if problems:
        raise AcceptRefused(problems, path)
    try:
        written = registry.apply(profile_file, project, add=[entry for _, entry in entries], cwd=cwd, owned=owned)
    except registry.RegistryError as exc:
        arguments = {}
        for handle, entry in entries:
            arguments.setdefault(entry["id"], []).append(handle)
        raise _registry_refusal(exc, path, arguments, drop=False) from None
    named = " ".join(handle for handle, _ in entries)
    if written["written"]:
        _emit("accepted %d survivor(s) of %s: %s" % (len(entries), decision.id, named))
    else:
        _emit("already accepted with this reason, nothing changed: %s" % named)
    _emit("registry: %s" % written["path"])
    _emit("commit it with the change it belongs to: git add %s" % shlex.quote(written["path"]))
    return 0


def _drop_target(target, candidates, counts, held, path, decision):
    """The entry id `target` names for --drop (an entry id itself, or a handle of the run), or (code, why) when it
    names none. `held` None: the registry's entries are not known (refused on its own), so they are not checked."""
    from . import acceptance
    if acceptance.is_entry_id(target):
        if held is not None and target not in held:
            return UNKNOWN_HANDLE, "%s holds no entry %s" % (path, target)
        return target
    if target not in candidates:
        return UNKNOWN_HANDLE, "no mutant of %s has this handle" % decision.id
    form = candidates[target][2]
    if form is None:
        return NO_FINGERPRINT, "the mutant has no full fingerprint: no entry can be its"
    digest = acceptance.digest_of(form)
    if counts[digest] > 1:
        return AMBIGUOUS, "%d mutants of %s have the same fingerprint: drop its entry by id" % (counts[digest],
                                                                                              decision.id)
    entry_id = acceptance.entry_id(digest)
    if held is not None and entry_id not in held:
        return UNKNOWN_HANDLE, "%s holds no entry for this mutant" % path
    return entry_id


def _accept_drop(decision, observed, targets, profile_file, project, path, held, problems, cwd, owned=False):
    """`accept <run> --drop <handle|entry id>...`: a handle names the entry of its mutant's fingerprint (in the run, a
    part's in its group), an entry id the registry's entry; each entry is named once. Only when no argument is refused
    are the entries dropped, in one `registry.apply`, which checks again under its lock that each is there."""
    from . import registry
    candidates, counts = _accept_candidates(decision, observed)
    # whether the registry's entries are known: not when it cannot be read or found, which is refused on its own
    known = not any(code in (NO_CONTEXT, NO_PROFILE, OUTSIDE_REPOSITORY, REGISTRY_UNUSABLE) for _, code, _ in problems)
    resolved = {}  # each different argument once: its entry id, or its refusal
    for target in dict.fromkeys(targets):
        resolved[target] = _drop_target(target, candidates, counts, held if known else None, path, decision)
    named = {}  # entry id: the different arguments that name it
    for target, found in resolved.items():
        if isinstance(found, str):
            named.setdefault(found, []).append(target)
    for target, found in resolved.items():
        times = targets.count(target)
        if isinstance(found, str) and sum(targets.count(a) for a in named[found]) > 1:
            others = [a for a in named[found] if a != target]
            why = ("named %d times" % times if not others else
                   "%s names the same entry %s as %s" % (target, found, ", ".join(others)))
            problems.append((target, REPEATED, why))
        elif times > 1:
            problems.append((target, REPEATED, "named %d times" % times))
        elif not isinstance(found, str):
            problems.append((target,) + found)
    if problems:
        raise AcceptRefused(problems, path, drop=True)
    try:
        written = registry.apply(profile_file, project, drop=list(named), cwd=cwd, owned=owned)
    except registry.RegistryError as exc:
        raise _registry_refusal(exc, path, named, drop=True) from None
    _emit("dropped %d entr%s of %s: %s" % (len(named), "y" if len(named) == 1 else "ies", decision.id,
                                          " ".join(named)))
    _emit("registry: %s" % written["path"])
    _emit("commit it with the change it belongs to: git add %s" % shlex.quote(written["path"]))
    return 0


def _unidentified(run_dir):
    pid = store.read_state(run_dir).get("pid")
    return ("its supervisor (pid %s) cannot be told apart from another process with that pid (its start was not "
            "recorded or cannot be read), so progon sends no signal; if `ps -p %s` shows `progon _supervise %s` or "
            "the run's command, stop it yourself: kill %s" % (pid, pid, run_dir, pid))


def cmd_list(config, args):
    limit = 10
    if args[:1] == ["--limit"] and len(args) == 2:
        try:
            limit = int(args[1]) if re.fullmatch(r"[0-9]+", args[1]) else 0
        except ValueError:  # more digits than int() converts (sys.set_int_max_str_digits)
            limit = 0
        if limit < 1:
            raise UsageError("list --limit takes a positive integer, not %r" % args[1][:40])
    elif args:
        raise UsageError("list takes only --limit N")
    _settle_debts(config)
    from . import group
    runs = [p for p in config.runs_dir.iterdir() if (p / "plan.json").is_file()] if config.runs_dir.is_dir() else []
    groups = ([p for p in config.groups_dir.iterdir() if (p / group.GROUP_FILE).is_file()]
              if config.groups_dir.is_dir() else [])
    # a run or group the run cache's cleanup removes meanwhile (retention) is left out, not an error
    infos, entries = {}, []
    for g in groups:
        with contextlib.suppress(FileNotFoundError):
            infos[g] = group.load(g)
            entries.append(((g / group.GROUP_FILE).stat().st_mtime, "group", g))
    in_groups = {part["run_id"] for info in infos.values() for part in info["parts"]}
    for r in runs:
        if r.name not in in_groups:
            with contextlib.suppress(FileNotFoundError):
                entries.append(((r / "plan.json").stat().st_mtime, "run", r))
    for _, kind, path in sorted(entries, reverse=True)[:limit]:
        if kind == "run":
            with contextlib.suppress(FileNotFoundError):
                _emit(_run_line(path))
            continue
        try:
            parts = _observed_group(config, path)[1]
        except ProgonError:
            continue  # removed meanwhile by the run cache's cleanup
        done = sum(1 for p in parts if p.done)
        status = ("finished exit=%d" % group.result(parts)[0] if done == len(parts)
                  else "running, %d of %d parts finished" % (done, len(parts)))
        _emit("%s  group of %d: %s" % (path.name, len(parts), status))
        for part in parts:
            _emit("  %s  %s%s" % (part.run_id, part.status, "" if part.code is None else " exit=%d" % part.code))
    return 0


def _run_line(run_dir):
    """`<id>  <kind>  <verdict or state>  <seconds>  <vm>`, one run per line."""
    from .summary import verdict
    state = store.settled_state(run_dir)
    plan = store.read_json(run_dir / "plan.json")
    status = state.get("status", "unknown")
    if store.abandoned_start(run_dir, state):
        status = "lost"
    elif status in ("running", "starting") and not store.run_alive(state):
        status = "unknown" if store.unidentified(state) else "lost"
    fields = [run_dir.name, plan.get("kind", "?")]
    report_path = run_dir / "report.json"
    report_unreadable = False
    result = None
    if status == "finished":
        try:
            report = model.read_report(report_path)
            code, label = verdict(report)
            seconds = report["meta"].get("seconds")
            result = ["exit=%d %s" % (code, label), "?s" if seconds is None else "%ss" % seconds]
        except FileNotFoundError:
            run_dir.stat()  # a missing report can leave a run to list; a retired directory cannot
        except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
            report_unreadable = True
    if result is None:
        fields.append(status if state.get("exit") is None else "%s exit=%s" % (status, state["exit"]))
        if report_unreadable:
            fields.append("unreadable report")
        if state.get("started") and status in ("running", "starting"):
            fields.append("%ds" % (time.time() - state["started"]))
        live = store.read_live(run_dir / "live-state.json")
        if live:
            fields.append("stage %s" % (live.get("phase") or "starting"))
    else:
        fields.extend(result)
    if state.get("vm"):
        fields.append(state["vm"])
    return "  ".join(fields)


def _where_text(state):
    """` on vm1, grant <id>` once the run has a grant (recorded in its state), else ""."""
    if not state.get("vm"):
        return ""
    vm = model.vm_text(state["vm"], state.get("vm_host"))
    return " on %s" % vm + (", grant %s" % state["grant_id"] if state.get("grant_id") else "")


def _source_line(run_dir):
    """summary.source_line of a run from its plan (written when the run was prepared, with the snapshot), or None."""
    from .summary import plan_snapshot, source_line
    return source_line(plan_snapshot(run_dir))


def running_pyz():
    """The progon.pyz this progon runs from, or None when it runs from files (a package, a checkout)."""
    # `archive`: only zipimport and progon.pyzimage's loader (a pyz's own) have it
    archive = getattr(sys.modules[__package__].__loader__, "archive", None)
    return Path(archive) if archive else None


def installation():
    """How this progon runs: a pyz, an installed package, a checkout or a copy of the sources (progon.install)."""
    from . import install
    return install.detect(running_pyz())


def version_line():
    from .server import PROTOCOL
    return "progon %s (protocol %d, %s)" % (build_version(), PROTOCOL, installation().describe())


UPDATE_CHECK_TIMEOUT = 60


def _pyz_version(path):
    """The version a downloaded pyz reports with `version`, or None when it does not run."""
    return _reported_version([sys.executable, "-I", str(path), "version"])


def _reported_version(argv):
    """The version `argv` (a progon's `version` command) prints, or None when it does not run."""
    try:
        result = subprocess.run(argv, capture_output=True, timeout=UPDATE_CHECK_TIMEOUT, check=False,
                                stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    words = result.stdout.decode(errors="replace").split()
    return words[1] if result.returncode == 0 and len(words) > 1 and words[0] == "progon" else None


def _replace_pyz(config, transport, target, hosts, expected=None):
    """Replace `target`, atomically and keeping its mode, by `<vm.root>/dist/progon.pyz` of the first of `hosts`
    ([(vm number, host)]) whose copy runs and, with `expected`, reports that version. Returns (vm number, version);
    raises ProgonError naming every VM's problem. The download is a file next to `target`, gone afterwards."""
    from . import server
    remote = "%s/%s" % (config.root.rstrip("/"), server.CLIENT_PYZ)
    problems = []
    for index, host in hosts:
        download = target.with_name(".%s.%d.tmp" % (target.name, os.getpid()))
        try:
            problem = transport.copy_from(host, remote, download)
            if problem is None:
                version = _pyz_version(download)
                if version is None:
                    problem = "the downloaded progon.pyz does not run"
                elif expected is not None and version != expected:
                    problem = "the downloaded progon.pyz is %s, not %s" % (version, expected)
            if problem:
                problems.append("vm%d: %s" % (index, problem))
                continue
            os.chmod(download, stat.S_IMODE(target.stat().st_mode))
            os.replace(download, target)
            return index, version
        finally:
            if download.exists():
                download.unlink()
    raise ProgonError("server", "cannot update from %s: %s" % (remote, "; ".join(problems)))


UPGRADE_TIMEOUT = 900


def cmd_update(config, args, transport=None, run=subprocess.run):
    """Update this progon the way it is installed: a progon.pyz is replaced, atomically, by `<vm.root>/dist/progon.pyz`
    of the first VM that has it; an installed package is upgraded by the tool that installed it (`run` replaces
    subprocess.run in tests). A checkout or a copy of the sources is refused with how to update it."""
    from . import install, server
    if args:
        raise UsageError("update takes no arguments")
    where = installation()
    if where.kind == install.PACKAGE:
        return _upgrade_package(where, run)
    if where.kind == install.CHECKOUT:
        raise UsageError("progon update cannot update the checkout %s that this progon runs from; update it with "
                         "git: git -C %s pull" % (where.path, shlex.quote(str(where.path))))
    if where.kind == install.SOURCES:
        raise UsageError("progon update cannot update the sources %s that this progon runs from (not a git work "
                         "tree); install progon instead: uv tool install progon" % where.path)
    config.require_vm()
    if transport is None:
        transport = server.SshTransport(server.load_environment(config.env_script))
    target = where.path.resolve()
    index, version = _replace_pyz(config, transport, target, list(enumerate(config.hosts, 1)))
    _emit("updated %s from vm%d: progon %s -> %s" % (target, index, short_version(), version))
    return 0


def _upgrade_package(where, run):
    """Run the upgrade command of the tool that installed progon; one line with the versions before and after."""
    command = where.upgrade_text()
    if not where.upgrade:
        raise UsageError("progon is a package installed by %s, which progon has no upgrade command for: %s"
                         % (where.installer or "an unknown tool", command))
    try:
        result = run(where.upgrade, capture_output=True, stdin=subprocess.DEVNULL, timeout=UPGRADE_TIMEOUT,
                     check=False)
    except subprocess.TimeoutExpired:
        sys.stderr.write("progon: `%s` did not end within %d s\n" % (command, UPGRADE_TIMEOUT))
        return EXIT_INFRASTRUCTURE
    except OSError as exc:
        sys.stderr.write("progon: cannot run `%s`: %s\n" % (command, exc.strerror or exc))
        return EXIT_INFRASTRUCTURE
    if result.returncode != 0:
        output = (result.stderr or b"").decode(errors="replace").strip() or \
            (result.stdout or b"").decode(errors="replace").strip()
        last = output.splitlines()[-1] if output else "no output"
        sys.stderr.write("progon: `%s` failed (exit %d): %s\n" % (command, result.returncode, last[:300]))
        return EXIT_INFRASTRUCTURE
    # The upgraded package, as the next `progon` starts it: a new interpreter, from the same environment.
    # -P: not the current directory first on sys.path, so no local `progon` directory stands in for the package;
    # the user site stays (pip install --user).
    version = _reported_version([sys.executable, "-E", "-P", "-m", "progon", "version"])
    if version is None:
        _emit("upgraded with `%s`; `progon version` names the installed version" % command)
    elif version == short_version():
        _emit("progon %s is already the newest release `%s` finds" % (version, command))
    else:
        _emit("upgraded with `%s`: progon %s -> %s" % (command, short_version(), version))
    return 0


# Auto-update: `PROGON_NO_AUTO_UPDATE=1` turns it off (the hint line stays); the re-executed client finds
# `PROGON_AUTO_UPDATED` (the version it was updated to) and does not update again.
NO_AUTO_UPDATE = "PROGON_NO_AUTO_UPDATE"
AUTO_UPDATED = "PROGON_AUTO_UPDATED"
# The names (comma-separated, never values) of the identity variables the run command already said it left out of
# the owner, for the client it re-executes: that one says only the others.
OWNER_WARNED = "PROGON_OWNER_WARNED"
RELEASE_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:\+[\w.-]+)?")


def release(text):
    """(X, Y, Z) of `X.Y.Z` or `X.Y.Z+<build>`; None for anything else."""
    match = RELEASE_RE.fullmatch(text) if isinstance(text, str) else None
    return tuple(int(number) for number in match.groups()) if match else None


def _release_text(version):
    return "%d.%d.%d" % version


def newer_clients(config, transport):
    """([(vm number, host, version, required)] of the VMs that serve a progon newer than this one, newest first;
    [(vm number, its client version or None, its protocol)] of the VMs that refuse this client's protocol).

    One `hello` per VM, all at once. A VM that does not answer, or names no version progon can read, offers
    nothing; a `client_outdated` refusal is a refusal whatever version it names (none when its pyz is missing),
    and its client, when newer, is an offer with `required` true. A VM the host memory backs off (`progon.reach`)
    is not asked; one whose backoff has ended gets the short probe limit."""
    from . import reach, server
    own = release(VERSION)
    servers = server.servers_from(config, transport, memory=reach.HostMemory(config.home))
    numbers = {srv.label: index for index, srv in enumerate(servers, 1)}
    asked, probed, _ = server.call_all(servers, lambda srv, timeout: srv.hello(timeout))
    offers = []
    refusals = []
    for srv, future in asked + probed:
        reply = future.result()
        required = isinstance(reply, server.ClientOutdated)
        if required:
            version = reply.details.get("client_version")
            refusals.append((numbers[srv.label], version if release(version) else None,
                             reply.details.get("server_protocol")))
        elif isinstance(reply, server.ServerError):
            continue
        else:
            version = reply.get("client_version")
        found = release(version)
        if found is not None and found > own:
            offers.append((found, numbers[srv.label], srv.host, version, required))
    offers.sort(key=lambda offer: (tuple(-n for n in offer[0]), offer[1]))
    return [(index, host, version, required) for _, index, host, version, required in offers], sorted(refusals)


def auto_update(config, argv, transport=None, execv=os.execv, warned=()):
    """Before a new run, once its arguments and profile are checked: act on a newer progon the VMs serve.

    A progon.pyz is replaced by the newest one and `argv` is executed again with it, told in OWNER_WARNED the names
    `warned` of the identity variables this command already said it left out of the owner. When the update is off
    (PROGON_NO_AUTO_UPDATE=1), the pyz's directory is not writable or the update fails, one line names the newer
    version and `progon update`, and the run goes on with this client. An installed package is never replaced: one
    line names the newer version and the upgrade command, and the run goes on; when a VM refuses this client's
    protocol (`client_outdated`), the run stops with that command (ProgonError, exit 64). Nothing happens from a
    checkout or a copy of the sources, after a re-execution, or without VMs configured; any other failure is left
    to the run's first VM contact."""
    from . import install, server
    updated_to = os.environ.pop(AUTO_UPDATED, None)
    if updated_to is not None or not config.hosts or not config.root:
        return
    where = installation()
    if where.kind not in (install.PYZ, install.PACKAGE):
        return
    try:
        if transport is None:
            transport = server.SshTransport(server.load_environment(config.env_script))
        offers, refusals = newer_clients(config, transport)
    except ProgonError as exc:
        if exc.stage == "config":
            raise  # a local precondition (no ssh): the run would only meet it later, after its snapshot
        return  # the run meets the same failure at its first VM contact and reports it there
    if where.kind == install.PACKAGE:
        _package_offer(where, offers, refusals)
        return
    if not offers:
        return
    newest = offers[0][2]
    target = where.path.resolve()
    why = None
    if os.environ.get(NO_AUTO_UPDATE) == "1":
        pass
    elif not os.access(target.parent, os.W_OK):
        why = "auto-update: %s is not writable" % target.parent
    else:
        try:
            _replace_pyz(config, transport, target, [(i, h) for i, h, v, _ in offers if v == newest],
                         expected=newest)
        except (ProgonError, OSError) as exc:
            why = "auto-update failed: %s" % (exc.reason if isinstance(exc, ProgonError) else exc)
        else:
            _emit("progon updated %s -> %s" % (VERSION, _release_text(release(newest))))
            os.environ[AUTO_UPDATED] = newest
            if warned:
                os.environ[OWNER_WARNED] = ",".join(warned)
            execv(sys.executable, [sys.executable, str(target), *argv])
            return  # only a test's execv returns
    _emit("progon %s is on the VMs (you have %s): %s%s" % (_release_text(release(newest)), VERSION,
                                                          server.UPDATE_COMMAND, "; %s" % why if why else ""))


def _package_offer(where, offers, refusals):
    """A package's answer to the VMs: a stop when one refuses its protocol, else a line when one serves a newer
    progon, and the run goes on."""
    if refusals:
        index, version, protocol = refusals[0]
        raise ProgonError("config", outdated_advice("vm%d" % index, {"server_protocol": protocol,
                                                                      "client_version": version}, where))
    if offers:
        _emit("progon %s is available: %s" % (_release_text(release(offers[0][2])), where.upgrade_text()))


def outdated_advice(label, details, where=None):
    """The one line for a VM (`label`) that refuses this client's protocol (`client_outdated` details): for an older
    server, that the VM needs a newer progon-server; else what to update here, as this progon is installed."""
    from . import install
    from .server import PROTOCOL
    where = where or installation()
    protocol = details.get("server_protocol")
    if isinstance(protocol, int) and protocol < PROTOCOL:
        return ("%s speaks protocol %d, older than progon %s (protocol %d): that VM needs a newer progon-server"
                % (label, protocol, VERSION, PROTOCOL))
    version = details.get("client_version")
    served = ", serves progon %s" % _release_text(release(version)) if release(version) else ""
    if where.kind == install.PACKAGE:
        command = "upgrade: %s" % where.upgrade_text()
    elif where.kind == install.CHECKOUT:
        command = "update with: git -C %s pull" % shlex.quote(str(where.path))
    elif where.kind == install.SOURCES:
        command = "install progon: uv tool install progon"
    else:
        command = "update with: %s" % UPDATE_COMMAND_PYZ
    return "%s refuses progon %s (protocol %d; it speaks protocol %s%s); %s" % (
        label, VERSION, PROTOCOL, protocol if protocol is not None else "?", served, command)


def cmd_stats(config, args):
    """`progon stats`: every VM polled at once for the window, with this machine's base. Exit 0 while any VM gave a
    valid answer, 2 when none did (the marks of every VM on stderr), 64 for a wrong argument, before any VM."""
    from . import server, stats
    options = stats.parse_args(args, time.time())
    polls = stats.ask_pool(config, server.local_transport(config), options)
    code, out, err = stats.output(polls, options, config.owner_base)
    for line in out:
        _emit(line)
    for line in err:
        sys.stderr.write(line + "\n")
    return code


def cmd_top(config, args):
    """`progon top`: the pool now, once or every N seconds. Its arguments are checked first, before the VM settings
    and any VM (64); exit 0 while any VM's `status` answers, else that of `progon stats` without an answer."""
    from . import server, top
    options = top.parse_args(args)
    config.require_vm()
    return top.run(config, server.local_transport(config), options, sys.stdout, sys.stderr)


UPDATE_COMMAND_PYZ = "progon update"


TRACEBACK_ENV = "PROGON_TRACEBACK"


def main(argv=None):
    """The command line's exit code. An unexpected exception is one line on stderr and exit 2, never exit 1:
    1 is only the verdict "tests failed". `PROGON_TRACEBACK=1` adds the full traceback."""
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        return _main(argv)
    except OSError as exc:
        if exc.errno != errno.ENOSPC:
            return _internal(exc)
        from . import retention
        where = exc.filename if isinstance(exc.filename, str) and os.path.isabs(exc.filename) else None
        if where is None:
            try:
                where = load_config().runs_dir  # where a run's writes are: its snapshot, archives and results
            except Exception:  # noqa: BLE001 - the configuration's own error is not this one's
                where = os.getcwd()
        sys.stderr.write("progon: %s\n" % retention.no_space_text(where))
        return EXIT_INFRASTRUCTURE
    except Exception as exc:  # noqa: BLE001 - the last line of defence: no traceback, no exit 1
        return _internal(exc)


def _internal(exc):
    """An unexpected exception: one line on stderr, exit 2."""
    if os.environ.get(TRACEBACK_ENV) == "1":
        import traceback
        traceback.print_exc()
    text = " ".join(str(exc).split())[:300]
    sys.stderr.write("progon: internal error: %s%s (%s=1 prints the traceback)\n"
                     % (type(exc).__name__, ": " + text if text else "", TRACEBACK_ENV))
    return EXIT_INFRASTRUCTURE


def _command_profile_note(argv):
    """For a command's usage error: a profile named after the command (`.progon/status.toml`) is a project that
    `progon status <kind>` cannot run, since the command line takes the name as the command. The command itself
    works as ever; this only says why `progon <project> <kind>` did not run the project. "" when there is none."""
    if len(argv) < 2 or argv[0] not in COMMANDS or argv[0].startswith("_") or argv[1] == "last" \
            or argv[1].startswith("-"):
        return ""  # `progon status last`, `progon wait --all`: the command, not a project
    try:
        search = list(load_config().profile_path) + [store.Path.cwd() / ".progon"]
    except ProgonError:
        return ""
    for directory in search:
        candidate = Path(directory) / (argv[0] + ".toml")
        if candidate.is_file():
            return ("; note: profile %s is named after the command `progon %s`, so that project cannot be run: "
                    "rename the profile" % (candidate, argv[0]))
    return ""


HELP_FLAGS = ("-h", "--help")


def _asks_help(argv):
    """The help `argv` asks for, before any configuration is read: a command's (`progon wait --help`, `-h` anywhere
    among its arguments), the usage for a run (`progon <project> <kind> --help`), or None. Arguments after `--` of
    a run or `check` go to the test tool, so `--help` there is the tool's, and `-h` of a run is narrowing too."""
    from . import help as help_topics
    command, rest = argv[0], argv[1:]
    if command == "--group":
        head = rest[:rest.index("--part")] if "--part" in rest else rest
        return help_topics.COMMAND_HELP["--group"] if head[:1] == ["-h"] or _run_asks_help(head) else None
    if command in help_topics.COMMAND_HELP:
        if command == "check":
            return help_topics.COMMAND_HELP[command] if rest[:1] == ["-h"] or _run_asks_help(rest) else None
        if command == "show":
            return help_topics.COMMAND_HELP[command] if _show_asks_help(rest) else None
        if command == "accept":
            return help_topics.COMMAND_HELP[command] if _accept_asks_help(rest) else None
        return help_topics.COMMAND_HELP[command] if any(arg in HELP_FLAGS for arg in rest) else None
    if command in COMMANDS:
        return None
    return USAGE if _run_asks_help(rest) else None


def _accept_asks_help(args):
    """Whether `accept` arguments ask for help: `--help` or `-h` anywhere but as the text of `--reason`."""
    index = 0
    while index < len(args):
        if args[index] in HELP_FLAGS:
            return True
        index += 2 if args[index] == "--reason" else 1
    return False


def _show_asks_help(args):
    """Whether `show` arguments ask for help: `--help` before `--`, or `-h` before `--` in an option's place; right
    after a view that takes a value (`--skipped -h`) `-h` is that value."""
    options = args[:args.index("--")] if "--" in args else args
    options = [word for word in options if word != "--json"]  # an option of its own: it changes no other's place
    for index, word in enumerate(options):
        if word == "--help" or (word == "-h" and (index == 0 or options[index - 1] not in SHOW_VALUE_VIEWS)):
            return True
    return False


def _run_asks_help(args):
    """Whether the arguments of a run or `check` hold `--help` as an option: before `--`, and not as the value of a
    run option that takes one (`--profile --help` names a file)."""
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            return False
        if token == "--help":
            return True
        # as _parse_run_args reads it: `--profile F`, `--profile=F`; `--profile=` takes the next token too
        name, _, inline = token.partition("=")
        option = RUN_OPTIONS.get(name)
        index += 2 if option and option[1] and not inline else 1
    return False


def _main(argv):
    if not argv or argv[0] in HELP_FLAGS:
        _emit(USAGE)
        return 0 if argv else EXIT_USAGE
    asked = _asks_help(argv)
    if asked is not None:
        _emit(asked)
        return 0
    if argv[0] == "help":
        from . import help as help_topics
        try:
            _emit(help_topics.text(argv[1:]))
        except UsageError as exc:
            sys.stderr.write("progon: %s\n" % exc)
            return EXIT_USAGE
        return 0
    if argv[0] in ("--version", "version"):
        if len(argv) > 1:
            sys.stderr.write("progon: version takes no arguments\n")
            return EXIT_USAGE
        _emit(version_line())
        return 0
    try:
        config = load_config()
        command, rest = argv[0], argv[1:]
        if command == "_supervise":
            from . import orchestrate
            return orchestrate.supervise(config, store.Path(rest[0]), _emit)
        if command == "show":
            return cmd_show(config, rest)
        if command == "status":
            return cmd_status(config, rest)
        if command == "wait":
            return cmd_wait(config, rest)
        if command == "cancel":
            return cmd_cancel(config, rest)
        if command == "accept":
            return cmd_accept(config, rest)
        if command == "list":
            return cmd_list(config, rest)
        if command == "clean":
            return cmd_clean(config, rest)
        if command == "stats":
            return cmd_stats(config, rest)
        if command == "top":
            return cmd_top(config, rest)
        if command == "update":
            return cmd_update(config, rest)
        if command == "check":
            if len(rest) < 2:
                raise UsageError("check needs <project> <kind>")
            return cmd_check(config, rest[0], rest[1], rest[2:])
        if command == "--group":
            return cmd_group(config, rest)
        if len(argv) < 2:
            raise UsageError("expected <project> <kind>; see progon --help")
        return cmd_run(config, argv[0], argv[1], argv[2:])
    except UsageError as exc:
        sys.stderr.write("progon: %s%s\n" % (exc, _command_profile_note(argv)))
        return EXIT_USAGE
    except ProgonError as exc:
        _emit(exc.line())
        return exc.exit_code
    except KeyboardInterrupt:
        sys.stderr.write("progon: interrupted\n")
        return EXIT_INFRASTRUCTURE
