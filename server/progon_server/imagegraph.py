"""What a project image's build reads: the stages reachable from the last one once the ONBUILD triggers of their bases
are unfolded, and the chain of neighbour folders (protocol §5 "Image folders").

A stage's base runs its ONBUILD triggers at the start of the stage, so a trigger adds what it names: an external
image, a neighbour folder, or a stage of the Dockerfile that inherits it (`COPY --from=<stage>`), which then becomes
reachable in its turn. Reachability is therefore a fixed point: from the last stage, a reachable stage's references,
its base's triggers and the stages they name, until nothing is added. Only what is reachable then is resolved and
goes into the key; a reference of an unreachable stage never reaches a registry.

A base's triggers come from metadata, never from an image: an earlier stage's from its ONBUILD instructions; an
external image's from `externals/manifests` (imageresolve); a neighbour's from the `keymeta` of its key. A base whose
triggers are not known yet is `pending`: its bytes are fetched, or the neighbour built, before the key is computed.

The chain: a folder's neighbours (`progon.local/<name>`, its own or its triggers') are settled before the folder,
no folder of the chain may reach itself, and the chain is at most CHAIN_DEPTH folders deep.
"""

from . import dockerfile
from .errors import ProgonError

CHAIN_DEPTH = 8


class Reach:
    """The reachable part of one Dockerfile: `stages` (indexes), `refs` (the external and neighbour references to
    resolve, each Ref once, `# syntax=` included), `pending` (base Refs whose triggers are unknown) and `triggers`
    [(base Ref, trigger text, [Ref])]."""

    def __init__(self):
        self.stages, self.refs, self.pending, self.triggers = [], [], [], []
        self.origins = {}  # neighbour folder → (Ref, base Ref or None, trigger text or None) that first named it

    def externals(self):
        return list(dict.fromkeys(ref.name for ref in self.refs if ref.kind == dockerfile.EXTERNAL))

    def neighbours(self):
        return list(dict.fromkeys(ref.name for ref in self.refs if ref.kind == dockerfile.LOCAL))


def reach(graph, triggers_of):
    """The Reach of `graph` from its last stage. `triggers_of(ref)` gives the ONBUILD triggers of an external or
    neighbour base: a list of trigger texts, or None when they are not known yet."""
    result = Reach()
    reachable, queue, edges = set(), [len(graph.stages) - 1], {}
    seen_refs = set()

    def add(ref, base=None, trigger=None):
        if ref.kind == dockerfile.STAGE:
            edges.setdefault(ref.stage, []).append(ref)
            queue.append(ref.target)
            return
        identity = (ref.instruction, ref.kind, ref.name, ref.stage, ref.line, ref.start, trigger)
        if identity in seen_refs:
            return
        seen_refs.add(identity)
        result.refs.append(ref)
        if ref.kind == dockerfile.LOCAL and ref.name not in result.origins:
            result.origins[ref.name] = (ref, base, trigger)

    for ref in graph.refs:
        if ref.stage is None:  # the frontend of `# syntax=` reads every build
            add(ref)
    while queue:
        index = queue.pop()
        if index in reachable:
            continue
        reachable.add(index)
        stage = graph.stages[index]
        for ref in graph.stage_refs(index):
            add(ref)
        if stage.base is None:
            continue
        base = graph.refs[stage.base]
        if base.kind == dockerfile.STAGE:
            triggers = graph.stages[base.target].onbuild
        else:
            triggers = triggers_of(base)
            if triggers is None:
                result.pending.append(base)
                continue
        for trigger in triggers:
            try:
                found = dockerfile.parse_trigger(trigger, graph, index)
            except ProgonError as exc:
                exc.details.setdefault("base", base.name if base.kind != dockerfile.STAGE else base.text)
                exc.details.setdefault("trigger", trigger[:500])
                exc.details["stage"] = index
                raise
            result.triggers.append((base, trigger, found))
            for ref in found:
                add(ref, base, trigger)
    _check_cycles(edges)
    result.stages = sorted(reachable)
    return result


def _check_cycles(edges):
    """A stage that needs itself, through its references or its base's triggers, cannot be built."""
    state = {}

    def visit(index):
        state[index] = "open"
        for ref in edges.get(index, []):
            if state.get(ref.target) == "open":
                raise ProgonError("image_build_invalid", "stage %d depends on itself" % ref.target,
                                  {"rule": "stage_cycle", "line": ref.line})
            if ref.target not in state:
                visit(ref.target)
        state[index] = "done"

    for index in list(edges):
        if index not in state:
            visit(index)


def chain(graphs, final, triggers_of, settle):
    """Walk the folders `final` reaches, neighbours first. `graphs` {folder: dockerfile.Graph} are the folders sent;
    `triggers_of(folder, ref)` gives a base's triggers as `reach` takes them; `settle(folder, reach)` is called once a
    folder's neighbours are all settled (its key can then be computed, and its triggers become known to the folders
    built on it). Returns {folder: Reach} of the folders reached. A neighbour that was not sent, a folder that reaches
    itself or a chain deeper than CHAIN_DEPTH is `image_build_invalid`."""
    settled = {}
    below = {}  # folder: the longest chain from it down, itself first; a folder settled through a short path is
    # checked again when a longer one reaches it

    def too_deep(folders):
        return ProgonError("image_build_invalid", "the chain of image folders is deeper than %d" % CHAIN_DEPTH,
                           {"rule": "chain_depth", "folders": folders})

    def visit(folder, path):
        if len(path) >= CHAIN_DEPTH:
            raise too_deep(path + [folder])
        path = path + [folder]
        while True:
            try:
                found = reach(graphs[folder], lambda ref: triggers_of(folder, ref))
            except ProgonError as exc:
                if exc.code == "image_build_invalid":
                    exc.details.setdefault("folder", folder)  # a base's trigger refused in this folder's build
                raise
            new = [name for name in found.neighbours() if name not in settled]
            for name in new:
                if name in path:
                    raise ProgonError("image_build_invalid", "the image folder %s reaches itself" % name,
                                      {"rule": "chain_cycle", "folders": path + [name]})
                if name not in graphs:
                    raise _missing(folder, name, found.origins[name])
                visit(name, path)
            if not new:
                break  # every neighbour is settled: triggers they bring are in `found`
        longest = max((below[name] for name in found.neighbours()), key=len, default=[])
        if len(path) + len(longest) > CHAIN_DEPTH:
            raise too_deep(path + longest)
        below[folder] = [folder] + longest
        settle(folder, found)
        settled[folder] = found

    if final not in graphs:
        raise ProgonError("image_build_invalid", "the image folder %s was not sent" % final,
                          {"rule": "folder_missing", "folder": final})
    visit(final, [])
    return settled


def _missing(folder, name, origin):
    ref, base, trigger = origin
    details = {"rule": "folder_missing", "folder": name, "in": folder, "line": ref.line}
    if trigger is not None:
        details.update(base=base.name if base.kind != dockerfile.STAGE else base.text, trigger=trigger[:500])
        message = "an ONBUILD trigger of %s in %s names progon.local/%s, which was not sent" % (
            details["base"], folder, name)
    else:
        message = "%s names progon.local/%s, which was not sent" % (folder, name)
    return ProgonError("image_build_invalid", message, details)


def local_triggers(image_store, key):
    """The ONBUILD triggers of a neighbour's result from the `keymeta` of its key, or None when it has none yet: the
    image itself is never read."""
    document = image_store.read_keymeta(key)
    return None if document is None else list(document["onbuild"])
