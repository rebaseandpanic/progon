"""progon-server: the VM side of progon (grants, admission, runs, cleanup)."""

SERVER_VERSION = "0.12.0"
PROTOCOL = 1

# scripts/build-pyz.sh writes progon_server/_build.py into the pyz: the short commit and the build date.
try:
    from ._build import BUILD, BUILT
except ImportError:
    BUILD = BUILT = None


def server_version():
    """`0.1.0+<commit>` for a pyz, plain SERVER_VERSION for a checkout."""
    return "%s+%s" % (SERVER_VERSION, BUILD) if BUILD else SERVER_VERSION
