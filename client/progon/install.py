"""How this progon runs, and so how it is updated (docs/configuration.md "Updating progon").

- `pyz`: one `progon.pyz` file; `progon update` and the auto-update replace it by the one the VMs serve.
- `package`: installed from PyPI (`uv tool install progon`, `pipx install progon`, `pip install progon`); its files
  belong to the tool that installed it, so progon never replaces them: `progon update` runs that tool's upgrade.
- `checkout`: the sources in a git work tree (`client/bin/progon`); updated with git.
- `sources`: the sources outside any git work tree (a copy); progon cannot update them.
"""

import shlex
import site
import subprocess
import sys
from importlib import metadata
from pathlib import Path

PYZ = "pyz"
PACKAGE = "package"
CHECKOUT = "checkout"
SOURCES = "sources"

DISTRIBUTION = "progon"
# Files the installing tool leaves at the root of the environment it made for progon (`sys.prefix`).
UV_TOOL_RECEIPT = "uv-receipt.toml"
PIPX_METADATA = "pipx_metadata.json"
GIT_TIMEOUT = 10


class Installation:
    """`kind` (above), `path` (the pyz, the package directory, the work tree or the sources), and for a package the
    tool that installed it (`installer`: "uv tool", "pipx", "pip", "uv", another name, or None) and its upgrade argv
    (`upgrade`, None when progon does not know how that tool upgrades)."""

    def __init__(self, kind, path, installer=None, upgrade=None):
        self.kind = kind
        self.path = Path(path)
        self.installer = installer
        self.upgrade = upgrade

    def describe(self):
        """`pyz <path>`, `package <path>, uv tool`, `checkout <path>`, `sources <path>`."""
        if self.kind == PACKAGE:
            return "package %s, %s" % (self.path, self.installer or "installer unknown")
        return "%s %s" % (self.kind, self.path)

    def upgrade_text(self):
        """The upgrade command as a person types it, or how to upgrade when progon has no command for the tool."""
        if self.upgrade:
            return shlex.join(self.upgrade)
        return "upgrade progon with %s" % (self.installer or "the tool that installed it")


def package_directory():
    return Path(__file__).resolve().parent


def detect(pyz):
    """How progon runs: `pyz` is the progon.pyz it runs from (None when it runs from files)."""
    if pyz is not None:
        return Installation(PYZ, pyz)
    directory = package_directory()
    distribution = installed_distribution(directory)
    if distribution is not None:
        installer, upgrade = installer_of(distribution, Path(sys.prefix))
        return Installation(PACKAGE, directory, installer, upgrade)
    sources = directory.parent
    tree = work_tree(sources)
    return Installation(CHECKOUT, tree) if tree is not None else Installation(SOURCES, sources)


def installed_distribution(directory):
    """The installed distribution `progon` whose files are the package in `directory`, else None.

    A checkout next to an installed progon, or an editable install (its files are not in site-packages), is not one.
    """
    try:
        distribution = metadata.distribution(DISTRIBUTION)
        located = Path(str(distribution.locate_file("progon/__init__.py"))).resolve()
    except (metadata.PackageNotFoundError, OSError):
        return None
    return distribution if located == directory / "__init__.py" else None


def installer_of(distribution, prefix):
    """(installer, upgrade argv) of an installed package: the tool by the files it leaves in the environment it made
    (`prefix`), else by the INSTALLER record of the distribution (PEP 376)."""
    if (prefix / UV_TOOL_RECEIPT).is_file():
        return "uv tool", ["uv", "tool", "upgrade", DISTRIBUTION]
    if (prefix / PIPX_METADATA).is_file():
        return "pipx", ["pipx", "upgrade", DISTRIBUTION]
    try:
        recorded = (distribution.read_text("INSTALLER") or "").strip()
    except OSError:
        recorded = ""
    if recorded == "pip":
        # `pip install --user` put it in the user site: the upgrade goes there too, or it would install a second copy
        # that the user site shadows.
        user = ["--user"] if in_user_site(distribution) else []
        return "pip", [sys.executable, "-m", "pip", "install", *user, "--upgrade", DISTRIBUTION]
    if recorded == "uv":
        return "uv", ["uv", "pip", "install", "--python", sys.executable, "--upgrade", DISTRIBUTION]
    return recorded or None, None


def in_user_site(distribution):
    """Whether the distribution is installed in the user site (`pip install --user`)."""
    try:
        base = Path(str(distribution.locate_file(""))).resolve()
        user = Path(site.getusersitepackages()).resolve()
    except (AttributeError, OSError, TypeError):
        return False
    return base == user


def work_tree(directory):
    """The top of the git work tree that holds `directory`, else None (also without git)."""
    try:
        result = subprocess.run(["git", "-C", str(directory), "rev-parse", "--show-toplevel"], capture_output=True,
                                stdin=subprocess.DEVNULL, timeout=GIT_TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    top = result.stdout.decode(errors="replace").strip()
    return Path(top) if result.returncode == 0 and top else None
