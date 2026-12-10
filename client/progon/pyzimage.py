"""A progon.pyz process runs from the image of its archive taken when it started.

Python's zipimport reads the table of contents of a zip once and later opens the archive again by its path, at the
offsets it read then. `progon update` and the auto-update replace progon.pyz at that path, so a process still running
the old one (`progon wait`, a background run's supervisor) would read the new file at the old offsets: a module or
resource it loads later fails (ZipImportError, zlib error, SyntaxError) or silently comes from the other build.

So the pyz's `__main__.py` (scripts/pyz-main.py) reads the whole archive once and `install` serves the package
`progon` (its modules and its resources) from those bytes for the life of the process; the archive's path stays the
modules' location (`__file__`, the loader's `archive`), as with zipimport. A background run's supervisor gets the
same bytes through a pipe (`SUPERVISOR_BOOT`), so it runs the very build that prepared its run.

This file is executed from the image by those boot codes before the package exists, so it imports only the
standard library.
"""

import io
import sys
import zipfile
from importlib import util
from importlib.resources.abc import TraversableResources

PACKAGE = "progon"

# `python -I -c SUPERVISOR_BOOT <archive> <progon arguments>...` with the archive's bytes on its stdin: runs progon
# from that image (stdin is /dev/null afterwards, as for any supervisor).
SUPERVISOR_BOOT = """\
import io, os, sys, zipfile
image = sys.stdin.buffer.read()
devnull = os.open(os.devnull, os.O_RDONLY)
os.dup2(devnull, 0)
os.close(devnull)
archive = sys.argv[1]
boot = {"__name__": "progon.pyzimage"}
exec(compile(zipfile.ZipFile(io.BytesIO(image)).read("progon/pyzimage.py"), archive + "/progon/pyzimage.py",
             "exec"), boot)
boot["install"](archive, image)
from progon.cli import main
sys.exit(main(sys.argv[2:]))
"""


class _Resources(TraversableResources):
    def __init__(self, archive, at):
        self._archive = archive
        self._at = at

    def files(self):
        return zipfile.Path(self._archive, self._at)


class ImageLoader:
    """Finder and loader of the package `progon` from `image`, the bytes of the zip at `archive` (a path string)."""

    def __init__(self, archive, image):
        self.archive = archive
        self.image = image
        self._zip = zipfile.ZipFile(io.BytesIO(image))
        self._names = set(self._zip.namelist())

    def _entry(self, fullname):
        """(entry name, is a package) of module `fullname` in the image, or None when the image has no such module."""
        if fullname != PACKAGE and not fullname.startswith(PACKAGE + "."):
            return None
        stem = fullname.replace(".", "/")
        if stem + "/__init__.py" in self._names:
            return stem + "/__init__.py", True
        if stem + ".py" in self._names:
            return stem + ".py", False
        return None

    def _found(self, fullname):
        entry = self._entry(fullname)
        if entry is None:
            raise ModuleNotFoundError("No module named %r in %s" % (fullname, self.archive), name=fullname)
        return entry

    def find_spec(self, fullname, path=None, target=None):
        if fullname != PACKAGE and not fullname.startswith(PACKAGE + "."):
            return None
        # The image is the only source of the package: a module it lacks is missing, never looked up in the
        # archive's path, where another build may lie now.
        name, package = self._found(fullname)
        return util.spec_from_file_location(fullname, "%s/%s" % (self.archive, name), loader=self,
                                            submodule_search_locations=[] if package else None)

    def invalidate_caches(self):
        pass  # the image never changes

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        exec(self.get_code(module.__name__), module.__dict__)

    def is_package(self, fullname):
        return self._found(fullname)[1]

    def get_filename(self, fullname):
        return "%s/%s" % (self.archive, self._found(fullname)[0])

    def get_source(self, fullname):
        return util.decode_source(self._zip.read(self._found(fullname)[0]))

    def get_code(self, fullname):
        return compile(self.get_source(fullname), self.get_filename(fullname), "exec", dont_inherit=True)

    def get_data(self, path):
        """The bytes of `path`, a file of the archive named under its path (as zipimport's get_data)."""
        prefix = self.archive + "/"
        name = path[len(prefix):] if path.startswith(prefix) else None
        if name not in self._names:
            raise OSError("%s is not in %s" % (path, self.archive))
        return self._zip.read(name)

    def get_resource_reader(self, fullname):
        name, package = self._found(fullname)
        return _Resources(self._zip, name.rpartition("/")[0] + "/") if package else None


def install(archive, image):
    """Serve the package `progon` from `image` (the bytes of the zip at `archive`) before any other finder."""
    loader = ImageLoader(archive, image)
    sys.meta_path.insert(0, loader)
    return loader


def running_image():
    """(archive, image) of the image this progon runs from, or None when it does not run from one."""
    loader = getattr(sys.modules[PACKAGE], "__loader__", None)
    image = getattr(loader, "image", None)
    return (loader.archive, image) if image is not None else None
