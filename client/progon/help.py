"""`progon help [topic]`: the user documentation, from a checkout or from the pyz.

docs/ in the checkout is the only copy: scripts/build-pyz.sh puts the topic files
into the pyz as `progon/docs/`, and a checkout reads them from `docs/` next to the
package directory.
"""

from importlib import resources
from pathlib import Path

from .errors import UsageError

# topic: (file under docs/, one line)
TOPICS = {
    "start": ("agent-runbook.md", "install the client, configure the VMs, first profile and run; a snippet for AGENTS.md"),
    "setup": ("project-setup.md", "set up a project: what goes into .progon/, templates per stack, what progon does"),
    "profiles": ("profiles.md", "write a project profile (<project>.toml): minimal Go, .NET, Python, JS examples, then the reference"),
    "configuration": ("configuration.md", "VM settings, config file, environment, where state is kept"),
    "adapters": ("adapters.md", "writing a stack or mutation-tool adapter"),
}

FILES = tuple(name for name, _ in TOPICS.values())

COMMANDS = """\
  progon <project> <kind> [options] [narrowing...]   run a kind of tests on the VMs (progon --help: options)
  progon check <project> <kind> [narrowing...]       validate the profile, no VM contact
  progon show <run> [<test> | --failed | --infra | --skipped | --survived] [--json]   details of a run
  progon status <run>    progon wait <run>... | --all    progon cancel <run>    progon list
  progon update          progon version"""


def overview():
    width = max(len(topic) for topic in TOPICS)
    lines = ["Commands:", COMMANDS, "", "Topics (progon help <topic>):"]
    lines += ["  %-*s  %s" % (width, topic, line) for topic, (_, line) in TOPICS.items()]
    return "\n".join(lines)


def doc_file(name):
    """The documentation file `name`: shipped inside the package (pyz), else docs/ beside the package (checkout)."""
    package = resources.files("progon")
    shipped = package.joinpath("docs", name)
    if shipped.is_file():
        return shipped
    if isinstance(package, Path):
        return package.parent / "docs" / name
    return shipped


def topic_text(topic):
    if topic not in TOPICS:
        raise UsageError("unknown help topic %r; topics: %s" % (topic, ", ".join(TOPICS)))
    return doc_file(TOPICS[topic][0]).read_text(encoding="utf-8")


def text(args):
    if not args:
        return overview()
    if len(args) > 1:
        raise UsageError("help takes at most one topic")
    return topic_text(args[0]).rstrip("\n")
