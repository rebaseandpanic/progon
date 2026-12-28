"""Bounded collection of explicitly owned images. The legacy grant recovery runs separately."""

import contextlib
import os
import re
from pathlib import Path

from . import diskledger, dockerfile, grants, imagedisk, imageownership, imagestage, imagestore, store
from .errors import ProgonError

INTERVAL = 480
MIB = 1024 ** 2
DERIVED_TAG = re.compile(r"docker\.io/library/progon-buildkit:[a-f0-9]{16}")


def collect(ctx, *, dry_run=False):
    """Use recorded pull provenance and the labels of verified managed build outputs."""
    report = {"eligible": 0, "removed": 0}
    if not ctx.config.image_gc_budget_seconds:
        return dict(report, skipped="disabled")
    deadline = ctx.monotonic() + ctx.config.image_gc_budget_seconds
    now = ctx.now()
    marker = None
    preview = dry_run or ctx.config.image_gc_mode == "dry-run"
    position = []

    def stop():
        return "budget" if ctx.monotonic() >= deadline else None

    try:
        path = imagestore.check_files(ctx.config)
        anchor = imagestore.read_json(path / "anchor.json")
        roots = imagestore.registered_roots(path)
        root = Path(ctx.root).resolve()
        # A registered store supplies a peer set against which the collection can be fenced.
        if root not in roots or (anchor is None and (path / "anchor.json").exists()):
            return dict(report, skipped="image_store_unavailable")
        marker = store.state_dir(root) / "image-gc.json"
        last = imagestore.read_json(marker)
        if not dry_run and isinstance(last, dict) and type(last.get("time")) in (int, float) \
                and 0 <= now - last["time"] < INTERVAL:
            return dict(report, skipped="recent")
        roots = set(roots) | {Path(item["root"]) for item in diskledger.reserves(path) if "root" in item}
        with contextlib.ExitStack() as locks:
            if not preview:
                if not locks.enter_context(imagestore.attempt(path / "builds.lock", shared=False)):
                    return dict(report, skipped="busy")
                for peer in sorted(roots):
                    imagestore.check_stop(stop)
                    state = store.state_dir(peer)
                    if state.is_dir() and not locks.enter_context(imagestore.attempt(state / "lock", shared=False)):
                        return dict(report, skipped="busy")
            if _has_live_grants(roots, stop):
                return dict(report, skipped="live_grants")
            info = ctx.docker.daemon_info(stop=stop)
            daemon_id = info.get("ID")
            if not isinstance(daemon_id, str) or not daemon_id or (anchor is not None and daemon_id != anchor["daemon_id"]):
                return dict(report, skipped="image_store_unavailable")
            bound = imagestore.Store(path, daemon_id)
            if not preview and not locks.enter_context(imagestore.attempt(path / "evict.lock", shared=False)):
                return dict(report, skipped="busy")
            previous = last.get("after") if not dry_run and isinstance(last, dict) else None
            _collect(ctx, root, bound, info, now, report, stop, preview, previous, position)
    except imagestore.Unusable:
        report["skipped"] = "image_store_unavailable"
    except imagestore.Stopped:
        report["partial"] = True
    except (OSError, ValueError, ProgonError) as exc:
        report["error"] = exc.code if isinstance(exc, ProgonError) else "image_gc_unavailable"
    if marker is not None and not dry_run:
        with contextlib.suppress(OSError):
            store.write_json(marker, {"time": now, "after": position[-1] if report.get("partial") and position else None})
    return report


def _has_live_grants(roots, stop):
    for root in sorted(roots):
        imagestore.check_stop(stop)
        try:
            with os.scandir(store.grants_dir(root)) as entries:
                for entry in entries:
                    imagestore.check_stop(stop)
                    if entry.name.endswith(".open") and store.valid_grant_id(entry.name[:-len(".open")]):
                        return True
        except FileNotFoundError:
            continue
        for gid in store.list_grant_ids(root):
            imagestore.check_stop(stop)
            grant = store.read_grant(root, gid)
            if grant is not None and (not grants.is_terminal(grant) or grant.get("cleanup_pending")):
                return True
    return False


def _collect(ctx, root, bound, info, now, report, stop, dry_run, previous, position):
    identity = imagestage.root_hash(root)
    candidates = _candidates(ctx, bound, identity, stop, report)
    if not candidates:
        return
    image_path = imagestore.image_dir(info, ctx.config.docker_image_dir)
    filesystem = ctx.statvfs(image_path)
    threshold = min(ctx.config.image_gc_min_free_mib * MIB, filesystem.f_blocks * filesystem.f_frsize // 10)
    cutoff = now - ctx.config.image_gc_keep_seconds
    busy = ctx.docker.container_image_ids(stop=stop)
    pinned, _ = imagedisk.protected(bound.path)
    fs = ctx.device(image_path)
    image_claimed = any(item["fs"] == fs for item in diskledger.claims(bound.path))
    if isinstance(previous, str):
        for index, row in enumerate(candidates, 1):
            if row[1] == previous:
                candidates = candidates[index:] + candidates[:index]
                break
    for used, image_id, names, pull_record, key in candidates:
        imagestore.check_stop(stop)
        position.append(image_id)
        if used > cutoff and imagedisk.available(ctx.statvfs, image_path) >= threshold:
            continue
        if image_id in busy or image_id in pinned or (key is not None and "key:" + key in pinned):
            continue
        lock = bound.try_key_lock(key) if key is not None and not dry_run else contextlib.nullcontext(True)
        with lock as held:
            if not held:
                continue
            if key is not None:
                record = bound.read_record(key)
                if image_claimed or record is None or record["image_id"] != image_id:
                    continue
            ownership = imageownership.read(pull_record) if pull_record is not None else None
            if pull_record is not None and ownership is None:
                continue
            image = ctx.docker.image_inspect(image_id, stop=stop)
            if image is None:
                if not dry_run and pull_record is not None:
                    pull_record.unlink(missing_ok=True)
                if not dry_run and key is not None:
                    _forget_key(bound, key, now)
                continue
            actual = imageownership.references(image)
            if (image.get("Id") != image_id or actual is None or not actual <= names
                    or not _single_name(actual, multiple_digests=ownership is not None)):
                continue
            if pull_record is None:
                labels = (image.get("Config") or {}).get("Labels") or {}
                if labels.get(imageownership.ROOT_LABEL) != identity:
                    continue
            if ownership is not None and actual:
                tag_time = ownership.get("last_tag_time")
                if tag_time is None or tag_time != imageownership.last_tag_time(image):
                    report["retained_unproven_pull"] = report.get("retained_unproven_pull", 0) + 1
                    continue  # a reused registry identity does not prove that the local name still belongs to this pull
            report["eligible"] += 1
            if dry_run or not ctx.docker.remove_image(image_id, stop=stop):
                continue
            if ctx.docker.image_inspect(image_id, stop=stop) is not None:
                continue  # a removal of a name alone does not count as an image removed
            report["removed"] += 1
            if pull_record is not None:
                pull_record.unlink(missing_ok=True)
            if key is not None:
                _forget_key(bound, key, now)
            if pull_record is None and key is None:
                stamp = bound.path / imageownership.DERIVED_USES / image_id.removeprefix("sha256:")
                stamp.unlink(missing_ok=True)


def _forget_key(bound, key, now):
    bound.record_path(key).unlink(missing_ok=True)
    imagedisk.touch(bound.keymeta_path(key), now)


def _single_name(names, *, multiple_digests=False):
    """One tag plus its repository digest, or for recorded pulls, all proven digests of the same repository."""
    if len(names) <= 1:
        return True
    tagged = [name for name in names if "@" not in name]
    if len(tagged) > 1 or (not multiple_digests and (len(names) != 2 or not tagged)):
        return False
    repositories = {name.split("@", 1)[0] if "@" in name else name.rsplit(":", 1)[0] for name in names}
    return len(repositories) == 1


def _candidates(ctx, bound, identity, stop, report):
    result = []
    for path in (bound.path / imageownership.DIRECTORY).glob("*.json"):
        imagestore.check_stop(stop)
        item = imageownership.read(path)
        if item is not None and item["root"] == identity and item.get("daemon") == bound.daemon_id:
            result.append((item["last_used"], item["image_id"], set(item["references"]), path, None))
    builders = set()
    for path in (bound.path / "keys").glob("*.json"):
        imagestore.check_stop(stop)
        key = path.stem
        record = bound.read_record(key) if imagestore.valid_key(key) else None
        if record is None:
            continue
        builder = record.get("builder") or (bound.read_keymeta(key) or {}).get("builder")
        if isinstance(builder, str):
            builders.add(builder)
        if record.get("root") != identity:
            continue
        tag = dockerfile.normalize_reference(imagestore.image_reference(key))
        image_id = record["image_id"]
        names = {tag, tag.rsplit(":", 1)[0] + "@" + image_id}
        used = imagedisk._moment(record.get("used_at"))
        result.append((used, image_id, names, None, key))
    inventory_deadline = ctx.monotonic() + 1

    def stop_inventory():
        return stop() or ("label_inventory_timeout" if ctx.monotonic() >= inventory_deadline else None)

    try:
        built = ctx.docker.labelled_image_summaries(f"{imageownership.ROOT_LABEL}={identity}", stop_inventory)
    except (OSError, ProgonError, imagestore.Stopped):
        report["partial"] = True
        built = []  # the independently known pull records can still be checked in this turn
    for item in built:
        imagestore.check_stop(stop)
        names = imageownership.references(item)
        if not names or not _single_name(names):
            continue
        name = next((name for name in names if "@" not in name), "")
        image_id = item.get("Id")
        created = item.get("Created")
        if not isinstance(image_id, str) or not imageownership.IMAGE_ID.fullmatch(image_id) or type(created) is not int:
            continue
        labels = item.get("Labels")
        if not isinstance(labels, dict) or labels.get(imageownership.ROOT_LABEL) != identity:
            continue
        if DERIVED_TAG.fullmatch(name) and labels.get("progon.buildkit.base") and image_id not in builders:
            stamp = bound.path / imageownership.DERIVED_USES / image_id.removeprefix("sha256:")
            with contextlib.suppress(FileNotFoundError):
                created = max(created, stamp.stat().st_mtime)
                result.append((created, image_id, names, None, None))
    return sorted(result, key=lambda row: (row[0], row[1]))
