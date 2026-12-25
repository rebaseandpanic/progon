"""What the builder of one folder is given (protocol §5 "Image folders"): the Dockerfile rewritten, its named contexts
in the image store's OCI layout, the source policy.

The builder never reaches a registry: every source policy denies `docker-image://*`, and each external image and each
neighbour's image is a named context `oci-layout://store@sha256:<manifest>` of `oci/` (mounted as the layout `store`).
A context named as an image the Dockerfile names would also replace a stage of that name (`FROM alpine AS alpine`), so
the Dockerfile's own references are rewritten in place, keeping continuations, to synthetic names
`progon.invalid/x<n>`, which no stage name can be (a stage name has no `/`): `FROM`, `COPY --from`, a mount's `from`
and `# syntax=`. References to stages are left as they are. The references of a base's ONBUILD triggers cannot be
rewritten (they are in the base's config): their contexts are named as the trigger writes them, which is how the
frontend looks them up, and only when the Dockerfile has no stage of that name (then the trigger names that stage).

The project's Dockerfile is never changed: the rewritten copy is written to `attempts/<key>/<attempt>/df/`. What the
builder prints is given back with the original references (`restore`), so no synthetic name reaches a log, a tail or
`--log`.
"""

import re
import shutil
from pathlib import Path

from . import dockerfile, imagecontext, imageoci, store

LAYOUT = "store"  # the name of the image store's layout in `--oci-layout`
SYNTHETIC = "progon.invalid/x%d"
SYNTHETIC_PATTERN = re.compile(r"progon\.invalid/x(\d+)")
POLICY = {"rules": [{"action": "DENY", "selector": {"identifier": "docker-image://*", "matchType": "WILDCARD"}}]}


class Inputs:
    """`dockerfile` (the rewritten text), `contexts` {context name: manifest digest in `oci/`} and `originals`
    {synthetic name: the reference as written}."""

    def __init__(self, text, contexts, originals):
        self.dockerfile, self.contexts, self.originals = text, contexts, originals

    def options(self):
        """The `buildctl build` arguments of the contexts, in a stable order."""
        arguments = []
        for name, digest in sorted(self.contexts.items()):
            arguments += ["--opt", "context:%s=oci-layout://%s@%s" % (name, LAYOUT, digest)]
        return arguments

    def restore(self, text):
        """`text` (str or bytes) with every synthetic name given back as the reference it stands for."""
        if isinstance(text, bytes):
            return self.restore(text.decode("utf-8", errors="replace")).encode("utf-8")

        def original(match):
            return self.originals.get(match.group(0), match.group(0))
        return SYNTHETIC_PATTERN.sub(original, text)


def prepare(text, graph, reach, digests):
    """The Inputs of a Dockerfile `text` whose Graph is `graph` and whose reachable part is `reach`
    (imagegraph.Reach). `digests` {reference name: manifest digest in `oci/`} gives the image of each external
    reference (its normalized name) and each neighbour (its folder name) the build reaches."""
    names, originals, contexts = {}, {}, {}
    edits = {}  # line number → [(start, end, synthetic)]
    for ref in graph.refs:
        if ref.kind == dockerfile.STAGE or ref.line is None:
            continue
        synthetic = names.get(ref.name)
        if synthetic is None:
            synthetic = names[ref.name] = SYNTHETIC % len(names)
            originals[synthetic] = _written(ref)
        if ref.spans is None:
            edits.setdefault(ref.line, []).append((ref.start, ref.end, synthetic))
        else:
            # Keep a character on the last line so it still ends the instruction when the name is its only text.
            pieces = [synthetic[:-1]] + [""] * (len(ref.spans) - 2) + [synthetic[-1:]]
            for (line, start, end), piece in zip(ref.spans, pieces):
                edits.setdefault(line, []).append((start, end, piece))
        if ref.name in digests:
            contexts[synthetic] = digests[ref.name]
    stages = {name for name in graph.stage_names() if name}
    for _, _, found in reach.triggers:
        for ref in found:
            if ref.kind == dockerfile.STAGE or ref.text.lower() in stages:
                continue
            if ref.name in digests:
                contexts[ref.text] = digests[ref.name]
    return Inputs(_rewrite(text, edits), contexts, originals)


def digests_of(image_store, resolved, neighbours):
    """{reference name: manifest digest in `oci/`}: an external reference's linux/amd64 image (`Resolved.image_digest`),
    a neighbour's root `key:<key>`."""
    found = {name: item.image_digest for name, item in resolved.items() if item.image_digest is not None}
    roots = imageoci.roots(image_store)
    for folder, key in neighbours.items():
        descriptor = roots.get(imageoci.root_name("key", key))
        if descriptor is not None:
            found[folder] = descriptor["digest"]
    return found


def write(image_store, key, attempt, inputs, context_dir):
    """Write the rewritten Dockerfile, its optional ignore file, and the policy of one attempt."""
    directory = Path(image_store.path) / "attempts" / key / attempt
    dockerfile_dir = directory / "df"
    store.make_private_dirs(dockerfile_dir)
    (dockerfile_dir / "Dockerfile").write_text(inputs.dockerfile, encoding="utf-8")
    ignore = context_dir / imagecontext.DOCKERFILE_IGNORE
    if ignore.is_file():
        shutil.copyfile(ignore, dockerfile_dir / ignore.name)
    policy = directory / "policy.json"
    store.write_json(policy, POLICY)
    return {"dockerfile_dir": dockerfile_dir, "policy": policy}


def _written(ref):
    """How a reference is given back: its text after variables, as the frontend would print it."""
    return ref.text or ref.name


def _rewrite(text, edits):
    lines = text.split("\n")
    for number, changes in edits.items():
        line = lines[number - 1]
        for start, end, synthetic in sorted(changes, reverse=True):
            line = line[:start] + synthetic + line[end:]
        lines[number - 1] = line
    return "\n".join(lines)
