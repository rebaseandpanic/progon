"""Exit codes and the error type that carries a failure stage."""

EXIT_GREEN = 0
EXIT_TESTS_FAILED = 1
EXIT_INFRASTRUCTURE = 2
EXIT_TIMEOUT = 3
EXIT_USAGE = 64

# Every stage a run can fail in. The order is the order of a run.
STAGES = (
    "config",
    "profile",
    "snapshot",
    "server",
    "quota",
    "image",
    "fixture",
    "preparation",
    "test",
    "baseline",
    "collection",
)

# Failures found before any VM contact: the caller's setup, not the infrastructure.
CONFIGURATION_STAGES = ("config", "profile")

# An image built from a folder of .progon/images/ lacks a utility progon's runner runs: the runner stopped before any
# stage (the server's own refusal of such an image at start is `image_unusable`).
IMAGE_TOOLS_MISSING = "image_tools_missing"
IMAGE_TOOLS_HINT = ("install them in the image's PATH: progon's runner needs a POSIX sh and its utilities "
                    "(\"Building the runner image\" in progon help profiles)")


class ProgonError(Exception):
    """A failure that ends a run with a one-line reason naming its stage."""

    def __init__(self, stage, reason, exit_code=None, log=None):
        if stage not in STAGES:
            raise ValueError("unknown stage: " + stage)
        super().__init__(reason)
        self.stage = stage
        self.reason = reason
        if exit_code is None:
            exit_code = EXIT_USAGE if stage in CONFIGURATION_STAGES else EXIT_INFRASTRUCTURE
        self.exit_code = exit_code
        self.log = log

    def line(self):
        kind = "configuration error" if self.stage in CONFIGURATION_STAGES else "infrastructure failure"
        text = "%s: stage=%s reason=%s" % (kind, self.stage, self.reason)
        if self.log:
            text += " log=%s" % self.log
        return text


class UsageError(Exception):
    """A wrong command line, reported before any work starts."""


class NothingToMutate(Exception):
    """A mutation run aimed at a change that holds nothing the tool mutates: its verdict, before any VM is asked.

    The message says why (no changed line since the fork point, none in the tool's source files); the command line
    prints it under `NOT GREEN (nothing to mutate)` with the hint `--full`, and exits 1: never a green run of 0
    mutants, and not a usage error.
    """
