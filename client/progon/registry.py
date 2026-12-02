"""The registry of accepted mutants: one file per project, `<the profile's directory>/accepted/<project>.json`.

The registry and its own files (the lock, temporary files) never reach a tool: they are not in the snapshot of any
source nor among the inputs of a diff (`--since`). A source whose tree holds the profile's directory gets the literal
path of `accepted/` in that tree when the profile is loaded (`reserved`); the snapshot and `--since` leave out what
lies at that path (`snapshot.source_excluded`). The path is compared part by part, never as a pattern: `[` or `*` in
a directory name are characters. The git history bundle (`git_history`) carries the committed history as it is, the
registry's commits included.
"""

import os
from pathlib import PurePosixPath

DIRECTORY = "accepted"  # the registry's directory, next to the profile


def path(profile_file, project):
    """The registry file of `project` for the profile `profile_file`."""
    return os.path.join(os.path.dirname(os.fspath(profile_file)), DIRECTORY, project + ".json")


def reserved(profile_dir, repo):
    """The literal path of the registry's directory in the tree of the source `repo` (POSIX, relative to the tree), or
    None when the profile's directory is not in that tree. The profile's directory and the tree are compared by their
    real paths; the name `accepted` itself is not resolved, so a link in its place is what is left out."""
    directory = os.path.realpath(os.fspath(profile_dir))
    tree = os.path.realpath(os.fspath(repo))
    if os.path.commonpath([directory, tree]) != tree:
        return None
    relative = os.path.relpath(directory, tree)
    return DIRECTORY if relative == "." else str(PurePosixPath(*relative.split(os.sep), DIRECTORY))
