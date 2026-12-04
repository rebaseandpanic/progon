"""progon: one-command test runs on shared test VMs through progon-server."""

VERSION = "0.16.0"

# scripts/build-pyz.sh writes progon/_build.py into the pyz: the short commit and the build date.
try:
    from ._build import BUILD, BUILT
except ImportError:
    BUILD = BUILT = None


def build_version():
    """`0.2.0+<commit> built <date>` for a pyz, plain VERSION for a checkout."""
    return "%s+%s built %s" % (VERSION, BUILD, BUILT) if BUILD else VERSION


def short_version():
    """`0.2.0+<commit>` for a pyz, plain VERSION for a checkout: what `progon update` compares."""
    return "%s+%s" % (VERSION, BUILD) if BUILD else VERSION
