"""The run cache's retention: what of `<home>/runs/` and `<home>/groups/` is removed, and when.

Two tiers (client/docs/configuration.md, "Run cache"):
- the raw files of an ended run (RAW), including image archives and build logs, go once it ended more than
  `keep_results_days` ago; so do an ended group's shared image archives. The project's files the profile names
  stay, as after a green run;
- the whole directory of a run, or of a split run's group with every part, goes once it ended more than `keep_days`
  ago, but for the KEEP_NEWEST newest ended runs or groups of each project and kind, which stay whatever their age:
  `show --new` and the time estimate read them.

A group and its parts are one unit: it ended when its last part did, and nothing of it is removed before. What the
history marks of accepted mutants read of a run or group (acceptance.history) is kept before it is removed whole
(acceptance.keep_evidence, <home>/evidence/); one whose evidence cannot be kept stays, but for its raw files.
Nothing is removed while it may still be going: a run whose supervisor is alive, or whose pid runs a process that
cannot be told apart from it. A run directory still being made (no plan.json yet) counts from its own last change.

`automatic` runs before a run starts, at most once an hour (STAMP), never two at once (LOCK), and within
AUTO_BUDGET_SECONDS; `clean` is `progon clean`; `ensure_room` refuses a run when the disk is too full for it, once
its snapshot is made (client/docs/configuration.md, "Free space").
"""

import contextlib
import errno
import fcntl
import os
import shutil
import stat
import tempfile
import time
from collections import namedtuple
from pathlib import Path

from . import estimate, files, images, store
from .errors import ProgonError

DAY = 86400
KEEP_NEWEST = 5  # ended runs or groups of each project and kind kept whatever their age: estimate.HISTORY, show --new
RAW = ("results", "server", "run.json", "src", images.STORE, "image", "mutation-resume")
COMPARISON_RAW = RAW + ("progress.log", "snapshot-files.json", "live-state.json", files.ASIDE)
KEPT_ASIDE = "files.kept"  # where an earlier cleanup moved the project's files while it removed results/: put back
TRASH = "trash"  # <home>/trash: a run or group is moved here whole, then deleted (_retire)
RETIREMENT = "group-retirement.json"
STAMP = "clean.stamp"  # its change time: when the last automatic pass went through everything
LOCK = "clean.lock"
LIVE_FILES = ("state.json", "progress.log", "live-state.json")  # what a run's supervisor writes while it runs
AUTO_INTERVAL_SECONDS = 3600
AUTO_BUDGET_SECONDS = 10
ROOM_MARGIN_BYTES = 64 * 1024 ** 2  # what a run needs beyond its archives and results: its state, its reports
RESULTS_DEFAULT_BYTES = 256 * 1024 ** 2  # a run's results when no finished run of its project and kind recorded them
ROOM_PASS_SECONDS = 30  # the most the cleanup a refused free-space check makes may take, the wait for its lock included
LARGEST_SHOWN = 3  # the largest runs or groups of the cache a refusal names
PATH_SHOWN = 100  # the most of a path a full disk's line shows: with its prefix it fits a stage's reason
CLEAN_ADVICE = "progon clean --days N (keeps runs younger than N days, not their raw results)"

# A run or a group: `paths` are the run directories it holds (one for a run, every part for a group), `ended` the
# time its last run ended (None while one may still be going), `key` its (project, kind) when known, `part_keys`
# the independent group's project and kind pairs for retention.
Unit = namedtuple("Unit", "kind path paths ended key part_keys", defaults=((),))


class Result:
    """What a pass removed (or, dry, would remove): counts and the bytes they held."""

    def __init__(self):
        self.runs = self.groups = self.raw = self.bytes = 0
        self.raw_groups = 0  # groups whose shared image archives were removed
        self.trash = 0  # bytes of what an earlier pass left in the trash that this one deleted (also in `bytes`)
        self.failed = 0  # runs or groups due that could not be removed (all or part of them)
        self.complete = True  # False when the time budget ended the pass before it went through everything due

    def __bool__(self):
        return bool(self.runs or self.groups or self.raw or self.raw_groups or self.bytes or self.failed)

    def text(self):
        """`3 runs, 1 group and the raw results of 56 runs: 5.6 GiB`."""
        items = []
        if self.runs:
            items.append("%d run%s" % (self.runs, "" if self.runs == 1 else "s"))
        if self.groups:
            items.append("%d group%s" % (self.groups, "" if self.groups == 1 else "s"))
        if self.raw:
            items.append("the raw results of %d run%s" % (self.raw, "" if self.raw == 1 else "s"))
        if self.raw_groups:
            items.append("the image archives of %d group%s" % (self.raw_groups, "" if self.raw_groups == 1 else "s"))
        if self.trash:
            items.append("what an earlier cleanup left in its trash")
        if self.bytes and not items:
            items.append("part of a run's raw files")
        text = "nothing"
        if items:
            listed = items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]
            text = "%s: %s" % (listed, size_text(self.bytes))
        if self.failed:
            text += "; %d could not be removed" % self.failed
        return text


def size_text(count):
    """`5.6 GiB`, `312 MiB`, `40 KiB`."""
    if count >= 1024 ** 3:
        return "%.1f GiB" % (count / 1024 ** 3)
    if count >= 1024 ** 2:
        return "%d MiB" % (count // 1024 ** 2)
    return "%d KiB" % (count // 1024)


def _json_object(path):
    try:
        data = store.read_json(path)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _mtime(path):
    try:
        return os.lstat(path).st_mtime
    except OSError:
        return None


class _BudgetExpired(Exception):
    pass


def _no_deadline():
    return False


def _checkpoint(out_of_time):
    if out_of_time():
        raise _BudgetExpired


def _directories(parent, out_of_time=_no_deadline):
    """The real directories right under `parent` (not a link, not a file), sorted."""
    found = []
    try:
        with os.scandir(parent) as entries:
            for entry in entries:
                _checkpoint(out_of_time)
                with contextlib.suppress(OSError):
                    if entry.is_dir(follow_symlinks=False):
                        found.append(Path(entry.path))
    except OSError:
        pass
    return sorted(found)


def run_ended(run_dir):
    """When the run in `run_dir` ended, or None while it may still be going.

    Finished: its `finished` time (the state file's change without one). Running or starting: None while its supervisor
    is alive or its pid runs a process that cannot be told apart from it, else the last change of what the supervisor
    writes while it runs (it is gone). Prepared, or of no status: the plan's change (a run is started right after it
    is prepared). No plan: the directory's own last change (a run still being made, or one whose making died)."""
    if not (run_dir / "plan.json").is_file():
        return _mtime(run_dir)
    state = _json_object(run_dir / "state.json") or {}
    status = state.get("status")
    if status == "finished":
        finished = state.get("finished")
        if isinstance(finished, (int, float)) and not isinstance(finished, bool):
            return finished
        return _mtime(run_dir / "state.json") or _mtime(run_dir / "plan.json")
    if status in ("running", "starting"):
        if store.run_alive(state) or store.unidentified(state):
            return None
        # its supervisor died without a word: it last lived when it last wrote (the state is written at the start)
        times = [_mtime(run_dir / name) for name in LIVE_FILES]
        return max((t for t in times if t is not None), default=None) or _mtime(run_dir / "plan.json")
    return _mtime(run_dir / "plan.json")


def _key(info):
    project, kind = (info or {}).get("project"), (info or {}).get("kind")
    return (project, kind) if isinstance(project, str) and isinstance(kind, str) else None


def units(config, out_of_time=_no_deadline, retiring=()):
    """Every run and group of the cache as a Unit; a run that is a part of a group present is in the group's only.

    A group's parts are those its group.json names and every run whose plan names the group (a group still being
    made has parts and no group.json yet)."""
    from .group import GROUP_FILE
    runs_dir, groups_dir = Path(config.runs_dir), Path(config.groups_dir)
    runs = [path for path in _directories(runs_dir, out_of_time) if path.name not in retiring]
    plans = {}
    for path in runs:
        _checkpoint(out_of_time)
        plans[path.name] = _json_object(path / "plan.json")
    groups = _directories(groups_dir, out_of_time)
    members = {path.name: set() for path in groups}
    infos = {}
    for path in groups:
        _checkpoint(out_of_time)
        info = _json_object(path / GROUP_FILE)
        infos[path.name] = info
        parts = (info or {}).get("parts")
        for part in parts if isinstance(parts, list) else ():
            _checkpoint(out_of_time)
            # only a run directory that is there: a name the file holds is never made a path of its own
            if isinstance(part, dict) and isinstance(part.get("run_id"), str) and part["run_id"] in plans:
                members[path.name].add(part["run_id"])
    for name, plan in plans.items():
        _checkpoint(out_of_time)
        group = (plan or {}).get("group")
        if isinstance(group, dict) and isinstance(group.get("id"), str) and group["id"] in members:
            members[group["id"]].add(name)
    found = []
    claimed = set()
    for path in groups:
        _checkpoint(out_of_time)
        paths = [runs_dir / name for name in sorted(members[path.name])]
        claimed.update(members[path.name])
        times = []
        for part in paths:
            _checkpoint(out_of_time)
            times.append(run_ended(part))
        # Removing the shared image archives changes the directory's mtime. A prepared group ages by its
        # manifest, its final summary (if kept) and its parts.
        own = _mtime(path / GROUP_FILE) if infos[path.name] is not None else _mtime(path)
        summary = _mtime(path / "summary.txt")
        if own is not None and summary is not None:
            own = max(own, summary)
        ended = None if None in times or own is None else max(times + [own])
        info = infos[path.name]
        if (info or {}).get("independent"):
            keys = {_key(plans[part.name]) for part in paths
                    if not (plans[part.name] or {}).get("nothing_to_mutate")} - {None}
            found.append(Unit("group", path, paths, ended, None, tuple(sorted(keys))))
        else:
            found.append(Unit("group", path, paths, ended, _key(info)))
    for path in runs:
        _checkpoint(out_of_time)
        if path.name not in claimed:
            found.append(Unit("run", path, [path], run_ended(path), _key(plans[path.name])))
    return found


def _usage(path):
    """The bytes the files under `path` take on disk; links are not followed."""
    total = 0
    try:
        top = os.lstat(path)
    except OSError:
        return 0
    total += top.st_blocks * 512
    if not stat.S_ISDIR(top.st_mode):
        return total
    for root, dirs, names in os.walk(path):
        for name in dirs + names:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(root, name)).st_blocks * 512
    return total


def _discard(path, out_of_time, parent=None):
    """Unlink what fits in the pass, returning (bytes removed, whether the path is gone). Never follow a link."""
    freed = 0
    if out_of_time():
        return freed, False
    try:
        info = os.stat(path, dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode):
            os.unlink(path, dir_fd=parent)
            return info.st_blocks * 512 if info.st_nlink == 1 else 0, True
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            with os.scandir(fd) as entries:
                for entry in entries:
                    if out_of_time():
                        return freed, False
                    removed, _ = _discard(entry.name, out_of_time, fd)
                    freed += removed
        finally:
            os.close(fd)
        if out_of_time():
            return freed, False
        os.rmdir(path, dir_fd=parent)
        return freed + info.st_blocks * 512, True
    except FileNotFoundError:
        return freed, True
    except OSError:
        return freed, False


def _trash_holder(home):
    trash = Path(home) / TRASH
    trash.mkdir(exist_ok=True)
    return Path(tempfile.mkdtemp(dir=trash))


def _retire(home, path, out_of_time):
    """Remove a run or group directory whole: first moved out of the cache in one step (<home>/trash, the same file
    system), so a reader sees all of it or nothing, never a directory half deleted; then deleted. One that cannot be
    moved stays as it is. Returns (gone from the cache, bytes removed). An interrupted deletion resumes in trash."""
    try:
        holder = _trash_holder(home)
    except OSError:
        return False, 0
    if out_of_time():
        with contextlib.suppress(OSError):
            holder.rmdir()
        return False, 0
    try:
        os.rename(path, holder / Path(path).name)
    except FileNotFoundError:
        with contextlib.suppress(OSError):
            holder.rmdir()
        return not os.path.lexists(path), 0  # nothing there to remove (a part already gone)
    except OSError:
        with contextlib.suppress(OSError):
            holder.rmdir()
        return False, 0
    removed, gone = _discard(holder / Path(path).name, out_of_time)
    if gone and not out_of_time():
        with contextlib.suppress(OSError):
            holder.rmdir()
    return True, removed


def _read_retirement(holder):
    def safe_name(name):
        return isinstance(name, str) and name not in ("", ".", "..") and Path(name).name == name

    record = _json_object(holder / RETIREMENT)
    if (record and safe_name(record.get("group")) and isinstance(record.get("parts"), list)
            and all(safe_name(name) for name in record["parts"])):
        return record
    return None


def _retiring(config, holder, record):
    return (holder / "group").is_dir() or not os.path.lexists(Path(config.groups_dir) / record["group"])


def _finish_retirement(config, holder, record, out_of_time):
    """Move the last parts out before removing the group's trash and its retirement record."""
    freed, pending = 0, set()
    if _retiring(config, holder, record):
        for index, name in enumerate(record["parts"]):
            if out_of_time():
                pending.update(record["parts"][index:])
                return freed, pending
            path = Path(config.runs_dir) / name
            if os.path.lexists(path):
                gone, removed = _retire(config.home, path, out_of_time)
                freed += removed
                if not gone:
                    pending.add(name)
    if not pending:
        freed += _discard(holder, out_of_time)[0]
    return freed, pending


def _retire_group(config, unit, out_of_time):
    """Record members before the group rename makes them invisible to the next inventory."""
    record = {"group": unit.path.name, "parts": [part.name for part in unit.paths]}
    try:
        holder = _trash_holder(config.home)
        store.write_json(holder / RETIREMENT, record)
        if out_of_time():
            return False, 0, set()
        os.rename(unit.path, holder / "group")
    except OSError:
        return False, 0, set()
    freed, pending = _finish_retirement(config, holder, record, out_of_time)
    return True, freed, pending


def _empty_trash(config, out_of_time, dry_run):
    """Resume group retirements and deletions. Pending members never take run-retention slots."""
    trash = Path(config.home) / TRASH
    freed, pending = 0, set()
    try:
        for entry in _entries(trash, out_of_time):
            if out_of_time():
                break
            holder = trash / entry
            record = _read_retirement(holder) if holder.is_dir() and not holder.is_symlink() else None
            if record:
                if dry_run:
                    if _retiring(config, holder, record):
                        pending.update(record["parts"])
                else:
                    removed, left = _finish_retirement(config, holder, record, out_of_time)
                    freed += removed
                    pending.update(left)
            elif not dry_run and not ((holder / RETIREMENT).exists() and (holder / "group").is_dir()):
                freed += _discard(holder, out_of_time)[0]
    except _BudgetExpired:
        pass
    return freed, pending


def _entries(directory, out_of_time=_no_deadline):
    try:
        names = []
        with os.scandir(directory) as entries:
            for entry in entries:
                _checkpoint(out_of_time)
                names.append(entry.name)
        return sorted(names)
    except OSError:
        return []


def _kept_only(run_dir, adapter_name, out_of_time=_no_deadline):
    """Whether results/ holds nothing but results/<adapter>/files: what a raw cleanup leaves when it keeps the
    project's files (or files the run wrote there itself, kept too: nothing is removed that might be the former)."""
    return bool(adapter_name) and _entries(run_dir / "results", out_of_time) == [adapter_name] \
        and _entries(run_dir / "results" / adapter_name, out_of_time) == [files.DIR]


def _adapter_of(run_dir):
    plan = _json_object(run_dir / "plan.json") or {}
    return plan.get("adapter") if isinstance(plan.get("adapter"), str) else None


def raw_present(run_dir, adapter_name=None, out_of_time=_no_deadline):
    """Whether the run still has raw files to remove (a results/ that holds only the kept files has none)."""
    for name in RAW:
        if not os.path.lexists(run_dir / name):
            continue
        if name == "results" and _kept_only(run_dir, adapter_name or _adapter_of(run_dir), out_of_time):
            continue
        return True
    return False


def _aside_blocked(run_dir, adapter_name):
    """Whether project's files an earlier cleanup moved aside (KEPT_ASIDE: an earlier client, or a cleanup cut off
    between its two moves) cannot be put back where the report names them: no adapter, or something there already.
    Then results/ is left alone, and so is the copy aside."""
    if not os.path.lexists(run_dir / KEPT_ASIDE):
        return False
    return not adapter_name or os.path.lexists(run_dir / "results" / adapter_name / files.DIR)


def _restore_aside(run_dir, adapter_name):
    """Put back the project's files an earlier cleanup moved aside, unless that is blocked (_aside_blocked): True when
    they were."""
    aside = run_dir / KEPT_ASIDE
    if not os.path.lexists(aside) or _aside_blocked(run_dir, adapter_name):
        return False
    target = run_dir / "results" / adapter_name / files.DIR
    target.parent.mkdir(parents=True, exist_ok=True)
    os.replace(aside, target)
    return True


def _declared(run_dir, adapter_name, files_meta):
    """Keep the real project-files directory when the report names it or a partial collection may have left it.

    None means the destination is unknown. A completed report can explicitly name no destination or use the
    directory beside results. Compare the suffix because the cache can be reached by another spelling of its path.
    """
    if not adapter_name or adapter_name in (".", "..") or Path(adapter_name).name != adapter_name:
        return None
    results = run_dir / "results"
    target = results / adapter_name / files.DIR
    if files_meta is not None:
        placed = files_meta.get("dir")
        if not isinstance(placed, str) or Path(placed).parts[-4:] != target.parts[-4:]:
            return None
    try:
        if all(stat.S_ISDIR(os.lstat(path).st_mode) for path in (results, target.parent, target)):
            return target
    except OSError:
        pass
    return None


def _raw_paths(run_dir, adapter_name, files_meta, names, restored=False, out_of_time=_no_deadline):
    """(paths, blocked): the paths a raw cleanup of `names` removes, each that is there, but for the project's files
    (_declared: then the rest of results/ around them); `blocked` when results/ stays because files moved aside
    cannot be put back (_aside_blocked): the cleanup of the run is then not complete. `restored`: files aside were
    just put back (they stay whatever the report says)."""
    blocked = "results" in names and _aside_blocked(run_dir, adapter_name)
    if blocked:
        names = tuple(name for name in names if name != "results")
    kept = _declared(run_dir, adapter_name, files_meta) if "results" in names else None
    if kept is None and "results" in names and adapter_name and (restored or os.path.lexists(run_dir / KEPT_ASIDE)):
        kept = run_dir / "results" / adapter_name / files.DIR  # where the files aside go back (_restore_aside)
    paths = []
    for name in names:
        if name == "results" and kept is not None:
            for parent, stays in ((run_dir / "results", adapter_name), (run_dir / "results" / adapter_name, files.DIR)):
                paths += [parent / entry for entry in _entries(parent, out_of_time) if entry != stays]
        elif os.path.lexists(run_dir / name):
            paths.append(run_dir / name)
    return paths, blocked


def remove_raw(run_dir, adapter_name, files_meta, names=RAW, out_of_time=_no_deadline, preserve_files=True):
    """Remove `names` of a run's raw files; results/<adapter>/files, when the run put the project's files the profile
    names there (`files_meta`, the report's meta.files), stays in its place. Returns (bytes the removed paths held,
    whether everything due is gone)."""
    run_dir = Path(run_dir)
    if preserve_files:
        restored = "results" in names and _restore_aside(run_dir, adapter_name)
        try:
            paths, blocked = _raw_paths(run_dir, adapter_name, files_meta, names, restored, out_of_time)
        except _BudgetExpired:
            return 0, False
    else:
        paths, blocked = [run_dir / name for name in names], False
    held, gone = 0, not blocked
    for path in paths:
        if out_of_time():
            return held, False
        removed, complete = _discard(path, out_of_time)
        held += removed
        gone = gone and complete
    return held, gone


def _meta_files(run_dir):
    report = _json_object(run_dir / "report.json") or {}
    meta = report.get("meta")
    stages = report.get("stages")
    if not isinstance(meta, dict) or not isinstance(stages, list):
        return None
    files_meta = meta.get("files") if isinstance(meta.get("files"), dict) else {}
    if files_meta.get("dir") is None and any(
        isinstance(stage, dict) and stage.get("name") == "collection" and stage.get("status") == "fail"
        for stage in stages
    ):
        return None  # Older reports from interrupted collections may have lost the destination.
    return files_meta


def _raw_dry(run_dir, adapter_name):
    """(bytes, whether all of it would go) of a raw cleanup, removing nothing."""
    paths, blocked = _raw_paths(run_dir, adapter_name, _meta_files(run_dir), RAW)
    return sum(_usage(path) for path in paths), not blocked


def due(found, now, keep_days, keep_results_days):
    """(whole, raw): the units to remove whole, oldest first, and those of the rest whose raw files are due."""
    ended = [u for u in found if u.ended is not None]
    newest = set()
    by_key = {}
    for unit in ended:
        keys = (unit.key,) if unit.key is not None else unit.part_keys
        for key in keys:
            by_key.setdefault(key, []).append(unit)
    for group in by_key.values():
        newest.update(u.path for u in sorted(group, key=lambda u: u.ended, reverse=True)[:KEEP_NEWEST])
    whole = sorted((u for u in ended if now - u.ended > keep_days * DAY and u.path not in newest),
                   key=lambda u: u.ended)
    gone = {u.path for u in whole}
    raw = sorted((u for u in ended if u.path not in gone and now - u.ended > keep_results_days * DAY),
                 key=lambda u: u.ended)
    return whole, raw


def _comparison_groups(config, found, whole, out_of_time):
    """Keep useful older groups that a retained group or the next split run can compare with."""
    from .group import GROUP_FILE, comparison_parts, parts_of
    retiring = {unit.path for unit in whole if unit.kind == "group"}
    if not retiring:
        return set()
    by_kind = {}
    for unit in found:
        _checkpoint(out_of_time)
        if unit.kind != "group" or unit.key is None or unit.ended is None:
            continue
        info = _json_object(unit.path / GROUP_FILE) or {}
        if info.get("independent"):
            continue
        created = info.get("created")
        if type(created) not in (int, float):
            continue
        present = {part.name for part in unit.paths}
        try:
            if not all(part["run_id"] in present for part in info["parts"]):
                continue
            useful = comparison_parts(parts_of(config, info, checkpoint=lambda: _checkpoint(out_of_time)))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
        if useful:
            by_kind.setdefault(unit.key, []).append((created, unit.path))
    protected = set()
    for groups in by_kind.values():
        ordered = sorted(groups)
        previous, current = None, None
        for created, path in ordered:
            _checkpoint(out_of_time)
            if current is None or created > current[0]:
                previous = current
            current = (created, path)
            if previous is not None and (path not in retiring or path == ordered[-1][1]):
                protected.add(previous[1])
        protected.add(ordered[-1][1])
    return protected & retiring


def _evidence_kept(config, unit, dry_run=False, groups=None):
    """Keep what accepted mutants' history (acceptance.history) reads of a run or group about to be removed whole
    (`dry_run`: only whether it could be)."""
    from . import acceptance  # here: it brings the views (group, summary) the rest of the cleanup does not need
    try:
        return acceptance.keep_evidence(config, unit.kind, unit.path, dry_run, groups)
    except (OSError, ValueError):
        return False


def _remove_raw_units(raw, comparisons, result, dry_run, out_of_time):
    """Remove raw files due in these units and add the work done to the pass result."""
    for unit in raw:
        comparison_only = unit.path in comparisons
        if unit.kind == "group":
            archive_dir = unit.path / images.STORE
            if os.path.lexists(archive_dir):
                if out_of_time():
                    return
                held, gone = (_usage(archive_dir), True) if dry_run else _discard(archive_dir, out_of_time)
                result.bytes += held
                if not result.complete:
                    return
                if gone:
                    result.raw_groups += 1
                else:
                    result.failed += 1
        paths = unit.paths + [unit.path] if comparison_only else unit.paths
        for path in paths:
            if out_of_time():
                return
            adapter = _adapter_of(path)
            try:
                if comparison_only:
                    names = COMPARISON_RAW
                    if path == unit.path:
                        names = tuple(name for name in names if name != images.STORE)
                    if not any(os.path.lexists(path / name) for name in names):
                        continue
                elif not raw_present(path, adapter, out_of_time):
                    continue
            except _BudgetExpired:
                return
            if comparison_only:
                if dry_run:
                    held, gone = sum(_usage(path / name) for name in names), True
                else:
                    held, gone = remove_raw(path, adapter, None, names, out_of_time, preserve_files=False)
                    result.bytes += held
            elif dry_run:
                held, gone = _raw_dry(path, adapter)
            else:
                held, gone = remove_raw(path, adapter, _meta_files(path), out_of_time=out_of_time)
                result.bytes += held
            if not result.complete:
                return
            if not gone:
                result.failed += 1
                continue
            if not (comparison_only and path == unit.path):
                result.raw += 1
            if dry_run:
                result.bytes += held


def _remove_whole_units(config, whole, archive, result, dry_run, out_of_time, raw_on_failure=False):
    """Retire eligible units. If preservation fails, clean their raw data now or return them for later cleanup."""
    raw = []
    groups = {}  # acceptance.keep_evidence reads the groups' parts once for these retirements
    for unit in whole:
        if out_of_time():
            break
        try:
            archive.keep(unit.paths, lambda: _checkpoint(out_of_time), dry_run=dry_run)
        except _BudgetExpired:
            break
        except (OSError, ValueError):
            preserved = False
        else:
            preserved = _evidence_kept(config, unit, dry_run, groups)
        if not preserved:
            # what accepted mutants' history reads of it could not be kept: it stays, but for its raw files, which
            # that history does not read (and which may make the room the evidence needs)
            result.failed += 1
            if raw_on_failure:
                _remove_raw_units([unit], set(), result, dry_run, out_of_time)
            else:
                raw.append(unit)
            continue
        if out_of_time():
            break
        if dry_run:
            gone = True
            result.bytes += _usage(unit.path)
            if unit.kind == "group":
                result.bytes += sum(_usage(path) for path in unit.paths)
        elif unit.kind == "group":
            gone, removed, pending = _retire_group(config, unit, out_of_time)
            result.bytes += removed
            if result.complete:
                result.failed += len(pending)
        else:
            gone, removed = _retire(config.home, unit.path, out_of_time)
            result.bytes += removed
        if not gone:
            if result.complete:
                result.failed += 1
            continue
        if unit.kind == "group":
            result.groups += 1
        else:
            result.runs += 1
    raw.reverse()
    return raw


def run(config, now=None, keep_days=None, keep_results_days=None, dry_run=False, deadline=None, clock=time.monotonic):
    """Remove what is due (dry: only count it): a Result. `deadline` bounds inventory and removals.
    Only what is gone is counted; a run or group that could not be removed (all or part of it) is `failed`: the next
    pass tries it again."""
    now = time.time() if now is None else now
    keep_days = config.keep_days if keep_days is None else keep_days
    keep_results_days = config.keep_results_days if keep_results_days is None else keep_results_days
    result = Result()

    def out_of_time():
        if deadline is not None and clock() >= deadline:
            result.complete = False
            return True
        return False

    result.trash, retiring = _empty_trash(config, out_of_time, dry_run)
    result.bytes += result.trash
    if not dry_run and result.complete:
        result.failed += len(retiring)
    archive = estimate.Archive(config.runs_dir)
    try:
        _checkpoint(out_of_time)
        found = units(config, out_of_time, retiring)
        whole, raw = due(found, now, keep_days, keep_results_days)
        if deadline is not None:
            # Report scans may exhaust every pass's budget. Do the work that does not need the scan first.
            _remove_raw_units(raw, set(), result, dry_run, out_of_time)
            _checkpoint(out_of_time)
            raw.clear()
            with_raw, compact, grouped = [], [], []
            for unit in whole:
                _checkpoint(out_of_time)
                if unit.kind == "group":
                    grouped.append(unit)
                elif raw_present(unit.path, out_of_time=out_of_time):
                    with_raw.append(unit)
                else:
                    compact.append(unit)
            # Retry already compact runs after those that can still reclaim raw data, even if the archive stays down.
            _remove_whole_units(config, with_raw + compact, archive, result, dry_run, out_of_time, raw_on_failure=True)
            _checkpoint(out_of_time)
            whole = grouped
        comparisons = _comparison_groups(config, found, whole, out_of_time)
        _checkpoint(out_of_time)
    except _BudgetExpired:
        return result
    raw.extend(unit for unit in whole if unit.path in comparisons)
    remaining = (unit for unit in whole if unit.path not in comparisons)
    fallback = _remove_whole_units(config, remaining, archive, result, dry_run, out_of_time)
    if not result.complete:
        return result
    raw[:0] = fallback
    _remove_raw_units(raw, comparisons, result, dry_run, out_of_time)
    return result


@contextlib.contextmanager
def _locked(home, wait, until=None, clock=time.monotonic, read_only=False):
    """The cache's cleanup lock: yields True when held, False when another holds it and `wait` is false, or when it
    is still held by another at `until` (on `clock`; None: waits as long as it takes)."""
    home = Path(home)
    if read_only:
        try:
            handle = os.open(home / LOCK, os.O_RDONLY)
        except FileNotFoundError:
            yield True  # A dry run on a fresh cache can inspect it without creating the lock.
            return
    else:
        home.mkdir(parents=True, exist_ok=True)
        handle = os.open(home / LOCK, os.O_CREAT | os.O_RDWR, 0o600)
    mode = fcntl.LOCK_SH if read_only else fcntl.LOCK_EX
    try:
        while True:
            try:
                fcntl.flock(handle, mode | (0 if wait and until is None else fcntl.LOCK_NB))
                break
            except BlockingIOError:
                if not wait or clock() >= until:
                    yield False
                    return
                time.sleep(0.2)
        yield True
    finally:
        os.close(handle)


def clean(config, days=None, dry_run=False):
    """`progon clean`: everything due, `days` in place of keep_days (and of keep_results_days when shorter)."""
    raw_days = config.keep_results_days if days is None else min(days, config.keep_results_days)
    with _locked(config.home, wait=True, read_only=dry_run):
        return run(config, keep_days=days, keep_results_days=raw_days, dry_run=dry_run)


def automatic(config, now=None, clock=time.monotonic, force=False):
    """The pass before a run starts: a Result, or None when it was not this process's turn (another pass holds the
    lock, or the last complete pass is less than an hour old). `force` (a free-space check that failed): whatever the
    hour, waiting for the lock, all within ROOM_PASS_SECONDS (None when the lock is still held then)."""
    asked, now = now, time.time() if now is None else now
    stamp = Path(config.home) / STAMP
    if not force:
        last = _mtime(stamp)
        if last is not None and 0 <= now - last < AUTO_INTERVAL_SECONDS:
            return None
    until = clock() + ROOM_PASS_SECONDS if force else None
    with _locked(config.home, wait=force, until=until, clock=clock) as held:
        if not held:
            return None
        if not force:  # another pass may have gone through everything while this one waited for its turn
            now = time.time() if asked is None else now
            last = _mtime(stamp)
            if last is not None and 0 <= now - last < AUTO_INTERVAL_SECONDS:
                return None
        deadline = until if force else clock() + AUTO_BUDGET_SECONDS
        result = run(config, now=now, deadline=deadline, clock=clock)
        if result.complete:
            stamp.touch()
            os.utime(stamp, (now, now))
        return result


def removed_line(result):
    """The stderr line of an automatic pass that removed something, or None."""
    if not result:
        return None
    return "progon: run cache: removed %s (keep_days, keep_results_days: progon help configuration)" % result.text()


def free_bytes(path):
    """The bytes free on the disk of `path` (a file or a directory, made or not); raises OSError."""
    return _free_bytes(path)


def _free_bytes(path):
    path = Path(path)
    while not path.exists() and path != path.parent:
        path = path.parent
    return shutil.disk_usage(path).free


def dir_bytes(path):
    """The bytes the files under `path` take on disk (whole blocks), links not followed; what cannot be read counts 0."""
    return _usage(path)


def results_bytes(config, project, kind):
    """The last finished run of `project` and `kind` in the cache and what its results took on the disk (its state's
    `results_disk_bytes`, recorded only when they arrived whole): (bytes or None, run id or None)."""
    last = None
    for path in _directories(config.runs_dir):
        state = _json_object(path / "state.json") or {}
        finished = state.get("finished")
        if state.get("status") != "finished" or not _count(finished):
            continue
        plan = _json_object(path / "plan.json") or {}
        if (not plan.get("nothing_to_mutate") and _key(plan) == (project, kind)
                and (last is None or finished > last[0])):
            size = state.get("results_disk_bytes")
            last = (finished, size if _count(size) else None, path.name)
    return (last[1], last[2]) if last else (None, None)


def _count(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0


def no_space(error):
    """Whether `error` is a write that found its disk full."""
    return isinstance(error, OSError) and error.errno == errno.ENOSPC


def no_space_text(path):
    """The one line of a write into `path` (a file or a directory, made or not) that found its disk full."""
    try:
        have = size_text(_free_bytes(path))
    except OSError:
        have = "an unknown amount"
    shown = str(path)
    if len(shown) > PATH_SHOWN:
        shown = "..." + shown[-(PATH_SHOWN - 3):]  # its end: a stage's reason is cut at its length, the rest must stay
    return ("no space left on the disk of %s (%s free): free space, or remove older runs with %s"
            % (shown, have, CLEAN_ADVICE))


def _largest(config, own=()):
    """The LARGEST_SHOWN largest runs and groups of the cache but `own` (what the refused run made, removed with the
    refusal): "name (size)" each, the largest first."""
    own = {Path(path).name for path in own}
    sizes = [(_usage(path), path.name) for parent in (config.runs_dir, config.groups_dir)
             for path in _directories(parent) if path.name not in own]
    sizes.sort(key=lambda item: (-item[0], item[1]))
    return ["%s (%s)" % (name, size_text(size)) for size, name in sizes[:LARGEST_SHOWN] if size]


def ensure_room(config, project, kind, send_bytes, emit, parts=1, free=None, own=(), part_keys=None):
    """Once a run's snapshot is made (`parts` > 1: every part of a split): the disk of the cache must have room for
    what the run writes from then on, estimated: the larger of `send_bytes` (the archive its snapshot is sent in,
    about the snapshot's size; a split's parts together) and twice its results (their archive, then unpacked; a
    split's parts each), and ROOM_MARGIN_BYTES. The results are what the last finished run of the project and kind
    recorded, else RESULTS_DEFAULT_BYTES. Too little: the cleanup goes through what is due within ROOM_PASS_SECONDS;
    still too little is a refusal that says the estimate, its parts and the largest runs of the cache."""
    free = _free_bytes if free is None else free
    where = config.runs_dir  # where the snapshots, the archives and the results are
    estimates = {}
    keys = [(project, kind)] * parts if part_keys is None else part_keys
    for key in dict.fromkeys(keys):
        estimates[key] = results_bytes(config, *key)
    results = sum(RESULTS_DEFAULT_BYTES if estimates[key][0] is None else int(estimates[key][0]) for key in keys)
    need = max(send_bytes, 2 * results) + ROOM_MARGIN_BYTES
    if free(where) >= need:
        return
    try:
        line = removed_line(automatic(config, force=True))
    except OSError as e:  # what it freed before it failed still counts
        line = "progon: run cache: the cleanup failed: %s" % " ".join(str(e).split())[:300]
    if line:
        emit(line)
    have = free(where)
    if have >= need:
        return
    if part_keys is None:
        recorded, last = estimates[project, kind]
        source = ("as the last run of %s %s recorded (%s)" % (project, kind, last) if recorded is not None
                  else "the last run of %s %s recorded none (%s)" % (project, kind, last) if last is not None
                  else "no finished run of %s %s" % (project, kind))
        estimate = "%s%s, %s" % (size_text(results // parts), " a part" if parts > 1 else "", source)
    else:
        estimate = "%s across %d part(s) that run" % (size_text(results), len(part_keys))
    largest = _largest(config, own)
    raise ProgonError("snapshot", "estimated: only %s free on the disk of %s; the run needs %s: the larger of %s for "
                                  "the archive%s and %s for its results twice (archive and unpacked; "
                                  "%s), and %s to spare%s; free space, or remove older runs with %s"
                      % (size_text(have), where, size_text(need), size_text(send_bytes),
                         "s of its %d parts" % parts if parts > 1 else " of its snapshot", size_text(2 * results),
                         estimate,
                         size_text(ROOM_MARGIN_BYTES),
                         "; largest in the cache: " + ", ".join(largest) if largest else "", CLEAN_ADVICE))
