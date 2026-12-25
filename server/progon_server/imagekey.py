"""The key of a project image: the hash of what its build reads (protocol §5 "Image folders").

    key = hex sha256 of the compact JSON (sorted keys, no spaces, ASCII) of
          {format, builder, platform, tree, refs: {normalized reference: manifest digest}, neighbours: {folder: key}}

`builder` is the id of the builder image (`buildkit.runner_image`), `tree` the folder's canonical tree, `refs` every
external image the build reaches (its frontend and the references of its bases' triggers included), `neighbours`
the key of every neighbour folder it reaches. Nothing else is an input: neither times nor owners (the tree has
none), nor what is unreachable. The format is 2 for a folder with a Dockerfile-specific ignore file, otherwise 1.
Keys are computed bottom-up along the chain from the trees and their formats, the registry's metadata and `keymeta`.
"""

import hashlib
import json

from . import dockerfile, imagegraph
from .errors import ProgonError

FORMAT = 1
PLATFORM = "linux/amd64"


def key_of(tree, builder, refs, neighbours, format=FORMAT, platform=PLATFORM):
    document = {"format": format, "builder": builder, "platform": platform, "tree": tree, "refs": dict(refs),
                "neighbours": dict(neighbours)}
    text = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode("ascii")).hexdigest()


class Keyed:
    """A folder of the chain: its `key` (None while something it reaches is `pending`), the `refs` and `neighbours`
    that went into it, and its `reach` (imagegraph.Reach)."""

    def __init__(self, folder, key, refs, neighbours, pending, reach):
        self.folder, self.key, self.refs, self.neighbours = folder, key, refs, neighbours
        self.pending, self.reach = pending, reach


def chain_keys(graphs, trees, final, builder, resolve_refs, image_store, *, dockerfile_ignores=()):
    """{folder: Keyed} for `final` and every folder it reaches, neighbours first.

    `graphs` {folder: dockerfile.Graph}, `trees` {folder: tree} and `dockerfile_ignores` (folders with that file)
    describe the folders sent. `resolve_refs(names)`
    gives {name: imageresolve.Resolved} for normalized external references (it may refuse: image_base_not_found,
    image_registry_unavailable) and is asked only for what is reached. A base's triggers: an external image's from
    its resolution (`onbuild`, None until its config was read), a neighbour's from the keymeta of its key, else from
    the ONBUILD instructions of its last stage, which are what its image will carry. A folder whose reach has a base
    with unknown triggers, or a neighbour without a key, has no key yet: `pending` names them.
    """
    resolved, keyed, errors = {}, {}, []

    def resolution(name):
        if name not in resolved:
            try:
                resolved[name] = resolve_refs([name])[name]
            except ProgonError as exc:
                if exc.code not in ("image_base_not_found", "image_registry_unavailable"):
                    raise
                resolved[name] = None
                errors.append(exc)
        return resolved[name]

    def triggers_of(_folder, ref):
        if ref.kind == dockerfile.LOCAL:
            neighbour = keyed.get(ref.name)
            if neighbour is None or neighbour.key is None:
                return None
            known = imagegraph.local_triggers(image_store, neighbour.key)
            return known if known is not None else list(graphs[ref.name].stages[-1].onbuild)
        external = resolution(ref.name)
        return external.onbuild if external is not None else None

    def settle(folder, reach):
        outcomes = {name: resolution(name) for name in reach.externals()}
        refs = {name: item.manifest_digest for name, item in outcomes.items() if item is not None}
        neighbours = {name: keyed[name].key for name in reach.neighbours()}
        pending = [ref.name for ref in reach.pending] + [name for name, key in neighbours.items() if key is None]
        pending.extend(name for name, item in outcomes.items() if item is None)
        format = 2 if folder in dockerfile_ignores else FORMAT
        key = None if pending else key_of(trees[folder], builder, refs, neighbours, format=format)
        keyed[folder] = Keyed(folder, key, refs, neighbours, list(dict.fromkeys(pending)), reach)

    imagegraph.chain(graphs, final, triggers_of, settle)
    if errors:
        raise min(errors, key=lambda error: error.code != "image_base_not_found")
    return keyed
