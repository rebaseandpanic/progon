"""`docker build` inside a run container, sent to the grant broker as a classic API build.

Copied into the grant's tools directory and started by the `docker` shim for `docker build`
and `docker buildx build`; every other command runs the real Docker CLI. BuildKit sessions
do not pass the broker, so the context is tarred here and POSTed to `/build`. Runs on the
run image's python3, so it keeps to the standard library and Python 3.8 syntax.
"""

import http.client
import json
import os
import socket
import sys
import tarfile
import tempfile
import urllib.parse

REAL_DOCKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "docker-cli", "docker")
EXCLUDED_NAMES = (".git", ".netrc", ".owner", ".mcp.json")
MAX_CONTEXT_BYTES = 128 * 1024 * 1024
MAX_CONTEXT_FILES = 10000
BUILD_TIMEOUT = 960
HELP = ("Managed build through the grant broker: docker build [-t TAG]... [-f DOCKERFILE] [--build-arg K=V]... "
        "[--label K=V]... [--target STAGE] [--network default|none] [--no-cache] [-q] [--platform linux/amd64] "
        "CONTEXT_DIR\nCPU and memory come from the grant; BuildKit features are not available.")


class TransportError(Exception):
    pass


def parse_arguments(args):
    """Return (query, context directory, quiet) for the broker's POST /build."""
    query = {"t": [], "version": ["1"]}
    buildargs, labels = {}, {}
    context, quiet = None, False
    value_flags = {"-t": "t", "--tag": "t", "-f": "dockerfile", "--file": "dockerfile", "--build-arg": "buildargs",
                   "--label": "labels", "--platform": "platform", "--target": "target", "--network": "networkmode"}
    ignored_value_flags = ("--progress",)
    ignored_switches = ("--rm", "--force-rm", "--load")
    index = 0
    while index < len(args):
        argument = args[index]
        name, separator, inline = argument.partition("=")
        if name in value_flags or name in ignored_value_flags:
            if separator:
                value = inline
            else:
                index += 1
                if index >= len(args):
                    raise TransportError("option " + name + " needs a value")
                value = args[index]
            key = value_flags.get(name)
            if key == "buildargs":
                arg_name, has_value, arg_value = value.partition("=")
                if has_value:
                    buildargs[arg_name] = arg_value
                elif arg_name in os.environ:
                    buildargs[arg_name] = os.environ[arg_name]
            elif key == "labels":
                label_name, _, label_value = value.partition("=")
                labels[label_name] = label_value
            elif key == "t":
                query["t"].append(value)
            elif key is not None:
                query[key] = [value]
        elif argument == "--no-cache":
            query["nocache"] = ["1"]
        elif argument in ("-q", "--quiet"):
            query["q"] = ["1"]
            quiet = True
        elif argument == "--pull":
            query["pull"] = ["1"]
        elif argument in ignored_switches:
            pass
        elif argument.startswith("-") and argument != "-":
            raise TransportError("unsupported build option " + name)
        elif context is None:
            context = argument
        else:
            raise TransportError("exactly one build context directory is required")
        index += 1
    if context is None or context == "-" or "://" in context:
        raise TransportError("a local build context directory is required")
    query["buildargs"] = [json.dumps(buildargs)]
    query["labels"] = [json.dumps(labels)]
    if not query["t"]:
        del query["t"]
    return query, context, quiet


def write_context(directory, output):
    """Tar the context directory into `output`; protected names are left out, links are refused."""
    root = os.path.realpath(directory)
    if not os.path.isdir(root):
        raise TransportError("build context must be a directory")
    total, count = 0, 0
    with tarfile.open(fileobj=output, mode="w") as archive:
        for current, directories, files in os.walk(root, followlinks=False):
            directories[:] = sorted(d for d in directories if d not in EXCLUDED_NAMES)
            for name in sorted(directories):
                path = os.path.join(current, name)
                if os.path.islink(path):
                    raise TransportError("build context contains a symlink: " + os.path.relpath(path, root))
                archive.add(path, arcname=os.path.relpath(path, root), recursive=False)
            for name in sorted(files):
                if name in EXCLUDED_NAMES:
                    continue
                path = os.path.join(current, name)
                if os.path.islink(path) or not os.path.isfile(path):
                    raise TransportError("build context contains a link or special file: "
                                         + os.path.relpath(path, root))
                total += os.path.getsize(path)
                count += 1
                if total > MAX_CONTEXT_BYTES or count > MAX_CONTEXT_FILES:
                    raise TransportError("build context exceeds 128 MiB or 10000 files")
                archive.add(path, arcname=os.path.relpath(path, root), recursive=False)
    return root


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path):
        http.client.HTTPConnection.__init__(self, "docker", timeout=BUILD_TIMEOUT)
        self.unix_path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.unix_path)


def build(args, out=sys.stdout, err=sys.stderr):
    if args in (["--help"], ["-h"]):
        out.write(HELP + "\n")
        return 0
    query, context, quiet = parse_arguments(args)
    host = os.environ.get("DOCKER_HOST", "")
    if not host.startswith("unix://"):
        raise TransportError("DOCKER_HOST must name the grant broker socket (unix://...)")
    with tempfile.TemporaryFile() as archive:
        root = write_context(context, archive)
        if "dockerfile" in query:
            dockerfile = os.path.realpath(query["dockerfile"][0])
            if os.path.commonpath([root, dockerfile]) != root:
                raise TransportError("the Dockerfile must be inside the build context")
            query["dockerfile"] = [os.path.relpath(dockerfile, root)]
        length = archive.tell()
        archive.seek(0)
        connection = _UnixConnection(host[len("unix://"):])
        try:
            connection.request("POST", "/build?" + urllib.parse.urlencode(query, doseq=True), body=archive,
                               headers={"Content-Type": "application/x-tar", "Content-Length": str(length)})
            response = connection.getresponse()
            if response.status >= 400:
                raw = response.read(65536)
                try:
                    message = json.loads(raw).get("message", "build refused")
                except ValueError:
                    message = raw.decode("utf-8", "replace") or "build refused"
                err.write("docker build: " + message + "\n")
                return 1
            image_id, failed = None, False
            held = []  # what a quiet build prints only when it fails: the broker sends no more than its end
            for line in response:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                if message.get("error"):
                    err.write("".join(held))
                    held = []
                    err.write("docker build: " + str(message["error"]) + "\n")
                    failed = True
                elif message.get("stream") or message.get("status"):
                    text = message.get("stream") or message["status"] + "\n"
                    if quiet:
                        held.append(text)
                    else:
                        out.write(text)
                aux = message.get("aux")
                if isinstance(aux, dict) and aux.get("ID"):
                    image_id = aux["ID"]
            if failed or image_id is None:
                if not failed:
                    err.write("docker build: the broker reported no image id\n")
                return 1
            out.write(image_id + "\n")
            return 0
        finally:
            connection.close()


QUIESCE_HELP = ("progon-quiesce close | wait [--timeout SECONDS] | verified | status\n"
                "close: atomic, final; after its ACK the broker refuses requests that create effects.\n"
                "wait: until no request or job of the grant is in flight. verified: the final attestation.\n"
                "Exit 0 and a JSON line on success; 1 with the refusal code on stderr.")


def quiesce(args, out=sys.stdout, err=sys.stderr):
    if not args or args[0] in ("-h", "--help"):
        out.write(QUIESCE_HELP + "\n")
        return 0 if args else 2
    action, rest = args[0], args[1:]
    if action not in ("close", "wait", "verified", "status"):
        err.write("progon-quiesce: unknown command %s\n" % action)
        return 2
    query = ""
    timeout = None
    if action == "wait" and rest:
        if len(rest) == 2 and rest[0] == "--timeout" and rest[1].isdigit():
            timeout = int(rest[1])
            query = "?timeout=" + rest[1]
        else:
            err.write("progon-quiesce: wait takes only --timeout SECONDS\n")
            return 2
    elif rest:
        err.write("progon-quiesce: %s takes no arguments\n" % action)
        return 2
    host = os.environ.get("DOCKER_HOST", "")
    if not host.startswith("unix://"):
        err.write("progon-quiesce: DOCKER_HOST must name the grant broker socket (unix://...)\n")
        return 1
    connection = _UnixConnection(host[len("unix://"):])
    connection.timeout = (timeout or 300) + 30
    try:
        connection.request("GET" if action == "status" else "POST", "/progon/quiesce/" + action + query)
        response = connection.getresponse()
        raw = response.read(1024 * 1024)
        try:
            document = json.loads(raw)
        except ValueError:
            document = {"message": raw.decode("utf-8", "replace")}
        if response.status >= 400:
            err.write("progon-quiesce %s: %s\n" % (action, document.get("code") or document.get("message")))
            err.write(json.dumps(document, sort_keys=True) + "\n")
            return 1
        out.write(json.dumps(document, sort_keys=True) + "\n")
        return 0
    except (OSError, http.client.HTTPException) as error:
        # No answer: the outcome is unknown, which is a failure.
        err.write("progon-quiesce %s: no answer from the broker (%s)\n" % (action, type(error).__name__))
        return 1
    finally:
        connection.close()


def main(args):
    if args[:1] == ["quiesce"]:
        return quiesce(args[1:])
    if args[:2] == ["buildx", "build"]:
        args = args[2:]
    elif args[:1] == ["build"]:
        args = args[1:]
    else:
        os.execv(REAL_DOCKER, ["docker"] + args)
    try:
        return build(args)
    except (TransportError, OSError, http.client.HTTPException) as error:
        sys.stderr.write("docker build: " + str(error) + "\n")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
