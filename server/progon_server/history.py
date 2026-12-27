"""The run history of a root: monthly JSON Lines files that outlive the grant records (protocol §2).

Layout:
  state/history/                0700
  state/history/meta.json       {enabled_at, months}: when the history was enabled on this root, and every month a line
                                was ever written to (atomic write, `store.write_json`)
  state/history/lock            flock of every write of the history: the last lock of the order global, cleanup,
                                grant, history
  state/history/YYYY-MM.jsonl   the lines of one UTC month, 0600

A line is one compact JSON object ending in a newline, never cut (its text fields may be long). A writer appends under
the lock with O_APPEND; when the file does not end in a newline (a write cut short by a full disk or a crash), it adds
one first, so a torn line never joins the next. A line goes out in one `os.write`, repeated for what a short write
left. The month is registered in `meta.months` before its first line, so a month the history wrote and whose file is
gone later is known to be missing rather than quiet.

A reader takes only lines that end in a newline: a line still being written is not seen. It does not bound the length
of a line. It skips and counts exactly three kinds of line: a torn one (followed by a newline another writer added),
one of a version it does not know, and one that is not a JSON object.

Durability (`make_durable`): the month files named and the history directory are fsynced; gc does it before it deletes
a grant record whose facts the lines carry. Every other write of the history may be lost with the machine: the grant
record still holds the facts then.

The history is enabled by the first command that reads the config (`enable`, from `cli.main`); until `meta.json`
exists nothing is written, and gc keeps every grant record (`history_disabled`).

Lines of a grant (`sync`): once its terminal state is on record, a `grant` line carries its facts (`facts`, the
closed list FACT_KEYS); a later change of them (a cleanup that finished, an OOM counted by a later cleanup) is an
`update` line with every changed fact; a client outcome taken into the record is an `outcome` line. The record keeps
`history_mark` = {fseq, facts, outcome_oseq, files}: what the history holds of it, moved line by line, never ahead of
the lines written. A repeated `sync` writes only what the mark lacks.
"""

import contextlib
import datetime
import errno
import fcntl
import json
import os
from pathlib import Path

from . import preparation, store

VERSION = 1
META_NAME = "meta.json"
LOCK_NAME = "lock"
SUFFIX = ".jsonl"
READ_CHUNK = 1 << 20


BUSY = "history_busy"  # the history lock is held by another writer


class HistoryUnavailable(Exception):
    """A write of the history that did not happen. `code`: `history_disabled` (no `meta.json`), `history_busy` (the
    lock is held and the caller does not wait), `history_write_failed` (an I/O error), `history_fsync_failed` (a
    durability point failed)."""

    def __init__(self, code, cause=None):
        super().__init__(code if cause is None else "%s: %s" % (code, cause))
        self.code = code


# ---- paths ----------------------------------------------------------------

def history_dir(root):
    return store.state_dir(root) / "history"


def meta_path(root):
    return history_dir(root) / META_NAME


def lock_path(root):
    return history_dir(root) / LOCK_NAME


def month_path(root, month):
    return history_dir(root) / (month + SUFFIX)


def month_of(moment):
    """`YYYY-MM` of epoch seconds, in UTC."""
    return datetime.datetime.fromtimestamp(moment, tz=datetime.timezone.utc).date().isoformat()[:7]


def _month_number(month):
    year, number = month.split("-")
    return int(year) * 12 + int(number) - 1


def month_start(index):
    """Epoch seconds of the first moment of month `index` (year * 12 + month - 1), UTC."""
    year, month = divmod(index, 12)
    return datetime.datetime(year, month + 1, 1, tzinfo=datetime.timezone.utc).timestamp()


def month_name(index):
    """`YYYY-MM` of month `index` (year * 12 + month - 1)."""
    year, month = divmod(index, 12)
    return "%04d-%02d" % (year, month + 1)


def month_names(first, last):
    """The UTC month names from `first` through `last`, inclusive."""
    for index in range(_month_number(first), _month_number(last) + 1):
        yield month_name(index)


def retention_start(now, months):
    """The first moment the history still keeps at `now`: the start of the oldest month gc has not removed."""
    return month_start(_month_number(month_of(now)) - months)


def read_months(root, first, last):
    """The lines of the months `first`..`last` (`YYYY-MM`): (lines, skipped, missing, unreadable), the last two the
    months whose file is not there and those whose file cannot be read. A file removed while it is read is missing."""
    lines, skipped, missing, unreadable = [], 0, [], []
    for month in month_names(first, last):
        try:
            found, dropped = read_file(month_path(root, month))
        except FileNotFoundError:
            missing.append(month)
            continue
        except OSError:
            unreadable.append(month)
            continue
        lines.extend(found)
        skipped += dropped
    return lines, skipped, missing, unreadable


def month_expired(month, now, months):
    """Whether month `month` (`YYYY-MM`) is past its retention at `now`: `months` months have passed since its last
    moment, so it goes from the first moment of month M + months + 1 (UTC)."""
    return now >= month_start(_month_number(month) + months + 1)


def is_month_name(name):
    """Whether `name` is the file of a month: `YYYY-MM.jsonl`."""
    if not name.endswith(SUFFIX):
        return False
    stem = name[:-len(SUFFIX)]
    if len(stem) != 7 or stem[4] != "-" or not (stem[:4].isdigit() and stem[5:].isdigit()):
        return False
    return 1 <= int(stem[5:]) <= 12


# ---- lines ----------------------------------------------------------------

def encode(document):
    """One line: compact JSON, non-ASCII characters as they are (a line is never cut), and the newline."""
    return (json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
            + "\n").encode("utf-8")


def _decode(raw):
    """The line as a dict, or None for a line the reader skips: torn, unreadable JSON, or of another version."""
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(document, dict) or document.get("v") != VERSION or isinstance(document.get("v"), bool):
        return None
    return document


def read_file(path):
    """(lines, skipped) of one month file: every line that ends in a newline and is of this version, in file order,
    and the number of lines skipped. A tail without its newline is being written: neither read nor counted. An I/O
    error (a missing or unreadable file) is the caller's."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        chunks = []
        while True:
            chunk = os.read(fd, READ_CHUNK)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        os.close(fd)
    data = b"".join(chunks)
    complete = data[:data.rfind(b"\n") + 1]
    lines, skipped = [], 0
    for raw in complete.split(b"\n")[:-1]:
        document = _decode(raw)
        if document is None:
            skipped += 1
        else:
            lines.append(document)
    return lines, skipped


# ---- meta -----------------------------------------------------------------

def read_meta(root):
    """`meta.json` as {enabled_at, months}, or None while the history is not enabled. An unreadable file is an
    OSError or ValueError of the caller."""
    try:
        with open(meta_path(root), "rb") as handle:
            document = json.loads(handle.read())
    except FileNotFoundError:
        return None
    if not isinstance(document, dict) or not isinstance(document.get("enabled_at"), str) \
            or not isinstance(document.get("months"), list) \
            or not all(isinstance(month, str) for month in document["months"]):
        raise ValueError("meta.json is not a history meta document")
    return document


def _make_dir(root):
    for directory in (store.state_dir(root), history_dir(root)):
        store.make_private_dir(directory, exist_ok=True)
        if directory.is_symlink():
            raise OSError(errno.ELOOP, "a symlink in place of a state directory", str(directory))


def enable(root, now):
    """Enable the history of the root at `now`, once: create `state/history/` and `meta.json` with `enabled_at`.

    Called by every command that reads the config, before it runs. It never waits for the history lock and never
    fails the command: while the lock is held or the file cannot be made (a full disk), nothing is done and the next
    command tries again. A `meta.json` that exists is never rewritten."""
    if os.path.lexists(meta_path(root)):
        return
    try:
        _make_dir(root)
        with _locked(root, wait=False) as held:
            if held and not os.path.lexists(meta_path(root)):
                store.write_json(meta_path(root), {"enabled_at": store.iso(now), "months": []})
    except OSError:
        pass


# ---- lock -----------------------------------------------------------------

@contextlib.contextmanager
def _locked(root, wait):
    """Hold the history flock; yields False when it is held elsewhere and `wait` is false (tried once, LOCK_NB)."""
    fd = os.open(lock_path(root), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextlib.contextmanager
def writer(root, wait):
    """A Writer under the history lock. Raises HistoryUnavailable: `history_disabled` before `meta.json` exists,
    `history_busy` when the lock is held and `wait` is false, `history_write_failed` on an I/O error."""
    if not os.path.lexists(meta_path(root)):
        raise HistoryUnavailable("history_disabled")
    stack = contextlib.ExitStack()
    try:
        held = stack.enter_context(_locked(root, wait))
    except OSError as exc:
        raise HistoryUnavailable("history_write_failed", exc) from None
    with stack:
        if not held:
            raise HistoryUnavailable(BUSY)
        try:
            meta = read_meta(root)
        except (OSError, ValueError) as exc:
            raise HistoryUnavailable("history_write_failed", exc) from None
        if meta is None:
            raise HistoryUnavailable("history_disabled")
        yield Writer(root, meta)


class Writer:
    """Appends lines while its `writer` holds the history lock."""

    def __init__(self, root, meta):
        self.root = Path(root)
        self.meta = meta

    def register(self, month):
        """Record `month` in `meta.months` (once): the month is then one the history wrote to."""
        if month in self.meta["months"]:
            return
        meta = dict(self.meta, months=sorted(self.meta["months"] + [month]))
        try:
            store.write_json(meta_path(self.root), meta)
        except OSError as exc:
            raise HistoryUnavailable("history_write_failed", exc) from None
        self.meta = meta

    def append(self, document, moment):
        """Append `document` as one line to the file of the month of `moment`; returns that month. The month is
        registered first: a failure there writes no line."""
        month = month_of(moment)
        self.register(month)
        try:
            _append(month_path(self.root, month), encode(document))
        except OSError as exc:
            raise HistoryUnavailable("history_write_failed", exc) from None
        return month


def _append(path, data):
    # read and write: the last byte is read to see whether the file ends a line
    fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        size = os.fstat(fd).st_size
        if size and os.pread(fd, 1, size - 1) != b"\n":
            _write_all(fd, b"\n")  # a torn line ends here, so it never joins this one
        _write_all(fd, data)
    finally:
        os.close(fd)


def _write_all(fd, data):
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


# ---- durability -------------------------------------------------------------

def make_durable(root, months):
    """fsync the files of `months` and the history directory: the lines written to them survive a crash from now
    on. Raises HistoryUnavailable(`history_fsync_failed`) when any of it fails, including a missing file."""
    try:
        for month in sorted(set(months)):
            fd = os.open(month_path(root, month), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        store.sync_directory(history_dir(root))
    except OSError as exc:
        raise HistoryUnavailable("history_fsync_failed", exc) from None


class DurabilityCheck:
    """Verify grant rows in retained months before making them durable. Reuse an unchanged month's scan within gc."""

    def __init__(self, root, now, retention_months):
        self.root, self.now, self.retention_months = root, now, retention_months
        self.indexes = {}

    def _index(self, month):
        path = month_path(self.root, month)
        try:
            info = os.stat(path, follow_symlinks=False)
            version = (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            cached = self.indexes.get(month)
            if cached is not None and cached[0] == version:
                return cached[1]
            rows, _ = read_file(path)
        except OSError as exc:
            raise HistoryUnavailable("history_fsync_failed", exc) from None
        by_grant = {}
        for row in rows:
            gid = row.get("grant_id")
            if isinstance(gid, str) and row.get("kind") in ("grant", "update", "outcome"):
                by_grant.setdefault(gid, []).append(row)
        self.indexes[month] = version, by_grant
        return by_grant

    def _unmarked_months(self, months):
        on_disk = {name[:-len(SUFFIX)] for name in os.listdir(history_dir(self.root)) if is_month_name(name)}
        return sorted(month for month in on_disk.difference(months)
                      if not month_expired(month, self.now, self.retention_months))

    def verify(self, grant):
        gid = grant["grant_id"]
        mark = grant["history_mark"]
        months = mark["files"]
        retained = [month for month in months if not month_expired(month, self.now, self.retention_months)]
        rows = []
        for month in retained:
            found = self._index(month).get(gid)
            if not found:
                raise HistoryUnavailable("history_fsync_failed", "no history row for %s in %s" % (gid, month))
            rows.extend(found)
        if not _marked_rows_complete(mark, rows):
            # Older writers could recover a sequence after a failed mark write without recording its month.
            has_expired_month = len(retained) != len(months)
            for month in self._unmarked_months(months):
                found = self._index(month).get(gid)
                if found:
                    rows.extend(found)
                    retained.append(month)
            if not _marked_rows_complete(mark, rows):
                can_expire = has_expired_month or self._complete_with_expired_base(grant, mark, rows)
                if not can_expire or self._retained_month_missing():
                    raise HistoryUnavailable("history_fsync_failed", "incomplete marked history for %s" % gid)
        make_durable(self.root, retained)

    def _retained_month_missing(self):
        """A missing file within retention could hold a row whose month an older writer omitted from its mark."""
        meta = read_meta(self.root)
        if meta is None:
            return True
        for month in meta["months"]:
            if is_month_name(month + SUFFIX) and not month_expired(month, self.now, self.retention_months):
                try:
                    month_path(self.root, month).stat()
                except FileNotFoundError:
                    return True
        return False

    def _complete_with_expired_base(self, grant, mark, rows):
        """The known terminal month can account for the omitted initial row after its retention has passed."""
        ended = _terminal_moment(grant)
        if not month_expired(month_of(ended), self.now, self.retention_months):
            return False
        outcome = grant.get("client_outcome")
        embedded_outcome = False
        if isinstance(outcome, dict) and outcome.get("oseq") == mark["outcome_oseq"]:
            if "after_end" in outcome:
                embedded_outcome = outcome["after_end"] is False
            else:
                at = store.epoch(outcome.get("at"))
                embedded_outcome = at is not None and at < ended  # equal-second legacy reports are ambiguous
        return _marked_rows_complete(mark, rows, expired_base=True, expired_outcome=embedded_outcome)


def _marked_rows_complete(mark, rows, *, expired_base=False, expired_outcome=False):
    first = 2 if expired_base else 1
    sequences = {row["fseq"] for row in rows
                 if row["kind"] in ("grant", "update") and _whole(row.get("fseq")) and first <= row["fseq"] <= mark["fseq"]}
    outcomes = [row.get("outcome") if row["kind"] == "grant" else row
                for row in rows if row["kind"] in ("grant", "outcome")]
    return ((expired_base or any(row["kind"] == "grant" for row in rows))
            and len(sequences) == mark["fseq"] - first + 1
            and (expired_outcome or mark["outcome_oseq"] is None or any(
                isinstance(outcome, dict) and outcome.get("oseq") == mark["outcome_oseq"] for outcome in outcomes)))


# ---- facts of a grant -------------------------------------------------------

# The facts a `grant` line carries, in the closed list of protocol §2; an `update` line carries those that changed.
FACT_KEYS = ("owner", "project", "run_kind", "cpu", "memory_mib", "disk_mib", "acquired_at", "started", "started_at",
             "finished_at", "ended_at", "end", "exit_code", "oom", "oom_total", "cleanup_pending", "broker_refusals",
             "broker_refusals_incomplete", "preparation_seconds", "repository")
# Docker states of a recorded run container that do not prove it ever ran.
NOT_STARTED_STATES = ("created", "unknown")
EXPIRED_REASONS = ("activation", "lease")


def run_kind(task):
    """The kind of the run from the grant's task: `progon <kind> <run id>` as the client writes it; None for any
    other task text."""
    words = task.split() if isinstance(task, str) else []
    if len(words) == 3 and words[0] == "progon":
        return words[1]
    return None


def started(grant):
    """Whether the server saw the grant's run start: `started_at` is recorded, or the recorded state of its run
    container is one Docker gives only a container that ran (not `created`, not `unknown`). A run container id alone
    is no start: the start may have been refused."""
    if grant.get("started_at"):
        return True
    cid = grant.get("run_container")
    if not cid:
        return False
    record = (grant.get("container_states") or {}).get(str(cid)[:12])
    return isinstance(record, dict) and record.get("state") not in NOT_STARTED_STATES + (None,)


def end(grant):
    """How the grant ended: `released`, `expired:activation` (before its start), `expired:lease`, or `unknown` (a
    record of an older server, which kept no reason); None while it is not over."""
    state = grant.get("state")
    if state == "released":
        return "released"
    if state == "expired":
        reason = grant.get("expired_reason")
        return "expired:" + reason if reason in EXPIRED_REASONS else "unknown"
    return None


def preparation_seconds(root, gid, jobs=None):
    """Seconds the grant's finished image preparations took, by kind (`pull`, `build`, `commit`, `load`). `jobs`: the
    jobs of the root by grant id, read once by a caller that needs them for many grants."""
    totals = {}
    for job in (preparation.grant_jobs(root, gid) if jobs is None else jobs.get(gid, [])):
        begun, ended = store.epoch(job.get("started_at")), store.epoch(job.get("finished_at"))
        if begun is None or ended is None or not isinstance(job.get("kind"), str):
            continue
        totals[job["kind"]] = totals.get(job["kind"], 0) + max(0, int(round(ended - begun)))
    return totals


def facts(root, grant, jobs=None):
    """The server's facts of a grant (protocol §2, FACT_KEYS): metadata only, never its spec, environment, secret,
    events, paths or output. `jobs`: as for `preparation_seconds`. `repository` only for a grant whose record has
    one: a grant of an older server or client is not given a fact it never had (no `update` line for it)."""
    oom_total = store.oom_counters(grant)[1]
    marked = (grant.get("history_mark") or {}).get("facts") or {}
    preparation_totals = marked.get("preparation_seconds")
    # Successful cleanup has fenced preparation. A mark from before that point can still miss a job's end.
    if (grant.get("state") not in store.TERMINAL_STATES or grant.get("cleanup_pending")
            or marked.get("cleanup_pending") is not False or not isinstance(preparation_totals, dict)):
        preparation_totals = preparation_seconds(root, grant["grant_id"], jobs)
    result = {
        "owner": grant.get("owner"),
        "project": grant.get("project"),
        "run_kind": run_kind(grant.get("task")),
        "cpu": grant.get("cpu"),
        "memory_mib": grant.get("memory_mib"),
        "disk_mib": grant.get("disk_mib"),
        "acquired_at": grant.get("created_at"),
        "started": started(grant),
        "started_at": grant.get("started_at"),
        "finished_at": grant.get("finished_at"),
        "ended_at": grant.get("released_at"),
        "end": end(grant),
        "exit_code": grant.get("exit_code"),
        "oom": bool(grant.get("oom_killed")) or oom_total > 0,
        "oom_total": oom_total,
        "cleanup_pending": bool(grant.get("cleanup_pending")),
        "broker_refusals": sum(1 for event in grant.get("events") or [] if store.counted_refusal(event)),
        "broker_refusals_incomplete": bool(grant.get("events_dropped")),
        "preparation_seconds": preparation_totals,
    }
    if isinstance(grant.get("repository"), str):
        result["repository"] = grant["repository"]
    return result


def outcome_fields(grant, outcome):
    """The client outcome `outcome` of the record as a line carries it: `at`, `oseq`, the verdict, the seconds waited
    and the counters as they are, and the base as its difference with the grant's owner: `base_cut`, the number of
    characters cut from the end of the owner, when the owner starts with it, else `base` itself."""
    fields = {key: value for key, value in outcome.items() if key not in ("base", "after_end")}
    owner, base = grant.get("owner"), outcome.get("base")
    if isinstance(owner, str) and isinstance(base, str) and owner.startswith(base):
        fields["base_cut"] = len(owner) - len(base)
    else:
        fields["base"] = base
    return fields


def base_of(owner, fields):
    """The base an outcome's `fields` name for a grant of `owner` (the inverse of `outcome_fields`); None when it
    cannot be told."""
    if isinstance(fields.get("base"), str):
        return fields["base"]
    cut = fields.get("base_cut")
    if isinstance(owner, str) and isinstance(cut, int) and not isinstance(cut, bool) and 0 <= cut <= len(owner):
        return owner[:len(owner) - cut]
    return None


def outcome_line(grant, outcome, moment):
    """The `outcome` line of the client outcome `outcome` the record holds: its `at` is the outcome's moment,
    `written_at` the line's."""
    line = outcome_fields(grant, outcome)
    line.update(v=VERSION, kind="outcome", grant_id=grant["grant_id"], written_at=store.iso(moment))
    return line


def _outcome_after_end(outcome, ended):
    if "after_end" in outcome:
        return outcome["after_end"]
    return store.epoch(outcome.get("at")) > ended  # older records have only second-resolution timestamps


# ---- sync of a grant's lines ------------------------------------------------

def _terminal_moment(grant):
    return store.epoch(grant.get("released_at") or grant.get("finished_at") or grant["created_at"])


def sync(ctx, gid, wait, jobs=None):
    """Write what the history lacks of the terminal grant `gid`, under its grant lock, from the record read again:
    the `grant` line when there is none, else an `update` line with every changed fact, and an `outcome` line when
    the record's client outcome is not written yet. The mark moves with each line written; the record is stored with
    it at the end, so it never claims a line that is not there.

    Raises HistoryUnavailable when a line or the record with the mark cannot be written; the lines before it are in
    the mark. `wait`: wait for the history lock; no caller under a grant lock does (gc and `sync_quietly`)."""
    with store.grant_lock(ctx.root, gid):
        grant = store.read_grant(ctx.root, gid)
        if grant is None or grant.get("state") not in store.TERMINAL_STATES:
            return
        mark = grant.get("history_mark") or {}
        mark = {"fseq": mark.get("fseq") or 0, "facts": mark.get("facts"), "outcome_oseq": mark.get("outcome_oseq"),
                "files": list(mark.get("files") or [])}
        current = facts(ctx.root, grant, jobs)
        outcome = grant.get("client_outcome")
        need_facts = mark["facts"] != current
        need_outcome = isinstance(outcome, dict) and outcome.get("oseq") != mark["outcome_oseq"]
        if not need_facts and not need_outcome:
            return
        moment = ctx.now()
        ended = _terminal_moment(grant)
        failure = None
        moved = False
        try:
            with writer(ctx.root, wait) as history:
                # A line written by an earlier sync whose record could not be stored with its mark is not in the
                # mark: go on from the lines that are there, never write a second line of the same fseq.
                written_fseq, has_grant, written_oseq, written_months = written(
                    ctx.root, gid, _first_month(grant), month_of(max(moment, ended)))
                mark["files"] = sorted(set(mark["files"]) | written_months)
                if written_fseq > mark["fseq"]:
                    mark["fseq"] = written_fseq
                if has_grant and mark["facts"] is None:
                    mark["facts"] = {}  # its facts are not known here: the update carries every fact
                    need_facts = True
                if need_outcome and written_oseq is not None and written_oseq >= outcome.get("oseq"):
                    mark["outcome_oseq"] = written_oseq
                    need_outcome = False
                    moved = True
                if need_facts:
                    fseq = mark["fseq"] + 1
                    embedded = None
                    if mark["facts"] is None:
                        line_moment = ended
                        line = dict(current, v=VERSION, kind="grant", grant_id=gid, at=store.iso(ended), fseq=fseq)
                        if need_outcome and not _outcome_after_end(outcome, ended):
                            embedded = outcome.get("oseq")
                            line["outcome"] = outcome_fields(grant, outcome)
                    else:
                        line_moment = moment
                        changed = {key: value for key, value in current.items()
                                   if key not in mark["facts"] or mark["facts"][key] != value}
                        line = dict(changed, v=VERSION, kind="update", grant_id=gid, at=store.iso(moment), fseq=fseq)
                    month = history.append(line, line_moment)
                    mark.update(fseq=fseq, facts=current, files=sorted(set(mark["files"]) | {month}))
                    if embedded is not None:
                        mark["outcome_oseq"] = embedded
                        need_outcome = False
                    moved = True
                if need_outcome:
                    month = history.append(outcome_line(grant, outcome, moment), moment)
                    mark.update(outcome_oseq=outcome.get("oseq"), files=sorted(set(mark["files"]) | {month}))
                    moved = True
        except HistoryUnavailable as exc:
            failure = exc
        if moved:
            grant["history_mark"] = mark
            try:
                store.write_grant(ctx.root, grant)
            except OSError as exc:
                raise HistoryUnavailable("history_write_failed", exc) from None
        if failure is not None:
            raise failure


def _first_month(grant):
    """The first month a line of the grant can be in: that of its creation (its lines come at its end, or later)."""
    created = grant.get("created_at")
    try:
        return month_of(store.epoch(created))
    except (TypeError, ValueError):
        return month_of(0)


def written(root, gid, first, last):
    """(highest fseq, whether a `grant` line is there, highest outcome oseq or None, months with rows) for `gid`.
    Only the lines that name the grant are decoded; a month without its file holds none.
    Raises HistoryUnavailable when a file cannot be read: what is written is then not known."""
    needle = gid.encode()
    fseq, has_grant, oseq, months = 0, False, None, set()
    for index in range(_month_number(first), _month_number(last) + 1):
        month = month_name(index)
        try:
            with open(month_path(root, month), "rb") as handle:
                data = handle.read()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise HistoryUnavailable("history_write_failed", exc) from None
        for raw in data[:data.rfind(b"\n") + 1].split(b"\n"):
            if needle not in raw:
                continue
            line = _decode(raw)
            if line is None or line.get("grant_id") != gid:
                continue
            if line.get("kind") in ("grant", "update") and _whole(line.get("fseq")):
                fseq = max(fseq, line["fseq"])
                has_grant = has_grant or line["kind"] == "grant"
                months.add(month)
            outcome = line.get("outcome") if line.get("kind") == "grant" else line if line.get("kind") == "outcome" \
                else None
            if isinstance(outcome, dict) and _whole(outcome.get("oseq")):
                oseq = outcome["oseq"] if oseq is None else max(oseq, outcome["oseq"])
                months.add(month)
    return fseq, has_grant, oseq, months


def _whole(value):
    return isinstance(value, int) and not isinstance(value, bool)


def sync_quietly(ctx, gid):
    """`sync` on a path that must not wait for the history or fail through it (release, cleanup, diagnostics): the
    lock is tried once; when it is held, the history is not enabled or anything fails, nothing is written and nothing
    is said. The terminal record stays the source gc writes the lines from."""
    try:
        sync(ctx, gid, wait=False)
    except (HistoryUnavailable, OSError, ValueError):
        pass


# ---- gc: moving records into the history, retention of months ----------------

def require_enabled(root):
    """Raise HistoryUnavailable(`history_disabled`) while `meta.json` does not exist."""
    if not os.path.lexists(meta_path(root)):
        raise HistoryUnavailable("history_disabled")


def settled(root, grant, jobs=None):
    """Whether the history holds every fact and the client outcome of the terminal record `grant`: its mark matches
    what the record says now."""
    mark = grant.get("history_mark") or {}
    if mark.get("facts") != facts(root, grant, jobs):
        return False
    outcome = grant.get("client_outcome")
    return not isinstance(outcome, dict) or outcome.get("oseq") == mark.get("outcome_oseq")


def prepare_month(root, moment):
    """Register the month of `moment` and create its file ahead of time, under the history lock, so a release in it
    does not pay for the write of `meta.json`. The lock is not waited for. Raises HistoryUnavailable."""
    month = month_of(moment)
    with writer(root, wait=False) as history:
        history.register(month)
        try:
            os.close(os.open(month_path(root, month), os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW
                             | os.O_CLOEXEC, 0o600))
        except OSError as exc:
            raise HistoryUnavailable("history_write_failed", exc) from None


def prune(root, now, months):
    """Remove every month past its retention at `now` (`month_expired`): from `meta.months` first, then its file.
    A month only in `meta.months` or only on disk goes as well; a file already gone is no error, so a repeated or a
    parallel pass finds nothing to do. Returns the months removed. The lock is not waited for. Raises
    HistoryUnavailable (`history_busy` while another writer holds it: the next pass does it)."""
    with writer(root, wait=False) as history:
        try:
            on_disk = {name[:-len(SUFFIX)] for name in os.listdir(history_dir(root)) if is_month_name(name)}
        except OSError as exc:
            raise HistoryUnavailable("history_write_failed", exc) from None
        listed = {month for month in history.meta["months"] if is_month_name(month + SUFFIX)}
        expired = sorted(month for month in listed | on_disk if month_expired(month, now, months))
        if not expired:
            return []
        kept = [month for month in history.meta["months"] if month not in expired]
        if kept != history.meta["months"]:
            meta = dict(history.meta, months=kept)
            try:
                store.write_json(meta_path(root), meta)
            except OSError as exc:
                raise HistoryUnavailable("history_write_failed", exc) from None
            history.meta = meta
        try:
            for month in expired:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(month_path(root, month))
        except OSError as exc:
            raise HistoryUnavailable("history_write_failed", exc) from None
        return expired
