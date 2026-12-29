"""Command line of progon-server (protocol §3).

Control commands print one JSON object on stdout. The stream commands (`upload`
and `source-put` read stdin, `results` writes stdout) print errors as the same JSON on stderr.
Exit codes: 0 ok, 2 usage, 3 credential, 4 state, 10 retryable, 12 infrastructure.
"""

import argparse
import ast
import importlib
import json
import pkgutil
import sys
import traceback
import zipfile
from pathlib import Path

from . import (PROTOCOL, config, drain, grants, history, imagestage, release, runs, server_version, sourceops, stats,
               store, waits)
from .errors import EXIT_CREDENTIAL, ProgonError, from_component

CLIENT_PATH = Path("dist") / "progon.pyz"
STREAM_COMMANDS = ("upload", "source-put", "results")
CREDENTIALED = ("image", "upload", "source-ask", "source-put", "secret", "start", "wait", "live", "stop", "results",
                "diagnostics", "release")
# Commands that take and ignore arguments they do not know (protocol §3): a newer client may send more.
TOLERANT = ("report", "stats")


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ProgonError("invalid_arguments", message)


def build_parser():
    common = _Parser(add_help=False)
    common.add_argument("--protocol", type=int, required=True)
    common.add_argument("--root", help="site root (default: parent of the directory holding the server)")
    credential = _Parser(add_help=False)
    credential.add_argument("--grant", required=True)
    credential.add_argument("--token")
    credential.add_argument("--token-stdin", action="store_true",
                            help="the token is the first line of stdin, before the command's own input")

    parser = _Parser(prog="progon-server")
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    commands.add_parser("hello", parents=[common])
    gc_command = commands.add_parser("gc", parents=[common])
    gc_mode = gc_command.add_mutually_exclusive_group()
    gc_mode.add_argument("--detached", action="store_true",
                         help="the pass acquire starts: skip when the root's GC lock is held")
    gc_mode.add_argument("--scheduled", action="store_true",
                         help="the timer's pass: wait up to 120 seconds for the root's GC lock")
    gc_command.add_argument("--lock-fd", type=int, default=None,
                            help="with --detached: the gc lock, already held, as acquire hands it over")
    gc_command.add_argument("--dry-run", action="store_true", help="report image candidates without changing state")
    drain_command = commands.add_parser("drain", parents=[common],
                                        help="operator: refuse new grants until undrain; live grants run to their end")
    drain_command.add_argument("--reason", help="why, shown to clients that are refused (1..%d characters)"
                               % drain.REASON_LIMIT)
    drain_command.add_argument("--status", action="store_true",
                               help="only report the drain state and the grants still on the VM")
    drain_command.add_argument("--no-wait", action="store_true",
                               help="acknowledge the drain without waiting for garbage collection")
    drain_command.add_argument("--owner", help="an opaque token: only an undrain with the same owner lifts this drain "
                               "(1..%d characters)" % drain.OWNER_LIMIT)
    undrain_command = commands.add_parser("undrain", parents=[common], help="operator: let new grants in again")
    undrain_command.add_argument("--owner", help="lift the drain only when it has this owner")
    undrain_command.add_argument("--force", action="store_true", help="lift the drain whatever its owner")
    clear = commands.add_parser("preparation-clear", parents=[common])
    clear.add_argument("--job", required=True)
    status = commands.add_parser("status", parents=[common])
    status.add_argument("--owner", required=True)
    for name in waits.ARGUMENTS:  # an announcement of the caller's wait for quota, or its withdrawal (protocol §3)
        status.add_argument("--wait-" + name.replace("_", "-"), dest="wait_" + name)
    acquire = commands.add_parser("acquire", parents=[common])
    for name in ("--owner", "--request-key", "--project", "--task"):
        acquire.add_argument(name, required=True)
    acquire.add_argument("--cpu", type=float, required=True)
    acquire.add_argument("--memory-mib", type=int, required=True)
    acquire.add_argument("--disk-mib", type=int, required=True)
    acquire.add_argument("--image-build", action="store_true",
                         help="the grant builds project images: refused unless this VM can (protocol §3)")
    acquire.add_argument("--repository", help="where the run's sources come from, kept in the grant's record "
                         "(%s)" % grants.REPOSITORY_NAME_RULE)
    image = commands.add_parser("image", parents=[common, credential])
    image.add_argument("--image", required=True)
    image.add_argument("--setup", action="store_true",
                       help="also build the runner image: --image plus the shell commands of the JSON on stdin")
    image.add_argument("--network", choices=("none", "grant"), default="none",
                       help="the build's network with --setup (grant: it can reach the network)")
    stage = commands.add_parser("image-build", parents=[common, credential], allow_abbrev=False,
                                help="the grant's project image stage (protocol §3 `image-build`)")
    actions = stage.add_mutually_exclusive_group(required=True)
    for name in ("--begin", "--context", "--poll", "--log", "--cancel"):
        actions.add_argument(name, action="store_true")
    stage.add_argument("--tree", help="with --context: the folder's tree")
    stage.add_argument("--seconds", type=int, default=0, help="with --poll: how long to wait for a change")
    stage.add_argument("--log-offset", type=int, default=0, help="with --poll: the stage log's offset")
    stage.add_argument("--folder", help="with --log: the folder")
    stage.add_argument("--offset", type=int, default=0, help="with --log: the offset in its log")
    stage.add_argument("--max-bytes", type=int, help="with --log: how many bytes")
    executor = commands.add_parser("image-stage", parents=[common],
                                   help="internal: the executor of a grant's image stage, started by image-build")
    executor.add_argument("--grant", required=True)
    secret = commands.add_parser("secret", parents=[common, credential])
    secret.add_argument("--kind", required=True)
    wait = commands.add_parser("wait", parents=[common, credential])
    wait.add_argument("--seconds", type=int, required=True)
    live = commands.add_parser("live", parents=[common, credential])
    live.add_argument("--file", action="append", default=[])
    live.add_argument("--max-bytes", type=int, required=True)
    for name in ("upload", "source-put", "start", "stop", "results", "diagnostics"):
        commands.add_parser(name, parents=[common, credential])
    ask = commands.add_parser("source-ask", parents=[common, credential])
    ask.add_argument("--publish", action="store_true",
                     help="build and publish the tree at once when the store holds every content")
    report = commands.add_parser("report", parents=[common, credential], allow_abbrev=False,
                                 help="the client's outcome of the grant's run (unknown arguments are ignored)")
    report.add_argument("--verdict", required=True)
    report.add_argument("--waited-seconds", required=True)
    report.add_argument("--base", required=True)
    for name in grants.COUNTERS:
        report.add_argument("--" + name)
    stats_command = commands.add_parser("stats", parents=[common], allow_abbrev=False,
                                        help="what this VM did in a window (unknown arguments are ignored)")
    stats_command.add_argument("--since", help="the window's start, YYYY-MM-DDTHH:MM:SSZ (default: 7 days ago)")
    stats_command.add_argument("--base", help="the caller's base, for the grants that are yours")
    stats_command.add_argument("--full", action="store_true", help="add the grants and the aggregates by name")
    stats_command.add_argument("--week", help="the week from this UTC day, YYYY-MM-DD: 8 days and the last 7 x 24 h")
    release_command = commands.add_parser("release", parents=[common],
                                          help="release a grant: with its --token, or as the operator --force --reason")
    release_command.add_argument("--grant", required=True)
    release_command.add_argument("--token")
    release_command.add_argument("--token-stdin", action="store_true",
                                 help="the token is the first line of stdin")
    release_command.add_argument("--force", action="store_true",
                                 help="operator: release the grant without its token (its event log keeps --reason)")
    release_command.add_argument("--reason", help="with --force: why (1..%d characters)" % release.REASON_LIMIT)
    return parser


def client_version(root):
    """VERSION of the client pyz shipped in `<root>/dist/progon.pyz`, or None."""
    try:
        with zipfile.ZipFile(Path(root) / CLIENT_PATH) as archive:
            source = archive.read("progon/__init__.py").decode()
    except (OSError, KeyError, zipfile.BadZipFile, UnicodeDecodeError):
        return None
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "VERSION" for t in node.targets):
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                return node.value.value + _client_build(root)
    return None


def _client_build(root):
    """`+<commit>` of the shipped client pyz (progon/_build.py written by its build script), else an empty string."""
    try:
        with zipfile.ZipFile(Path(root) / CLIENT_PATH) as archive:
            tree = ast.parse(archive.read("progon/_build.py").decode())
    except (OSError, KeyError, zipfile.BadZipFile, UnicodeDecodeError, SyntaxError):
        return ""
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "BUILD" for t in node.targets):
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                return "+" + node.value.value
    return ""


def default_context(root, site_config):
    from .context import Context

    return Context(root=root, config=site_config)


TOKEN_LINE_LIMIT = 256  # bytes of the first line of stdin that `--token-stdin` reads, its newline included


def _token(args, stdin):
    """The grant token: `--token T`, or with `--token-stdin` the first line of stdin (the command's own input
    follows it), so it is never on a command line other users of the VM can read. None only for `release --force`."""
    if not getattr(args, "token_stdin", False):
        if args.token is None and not getattr(args, "force", False):
            raise ProgonError("invalid_arguments", "the command needs --token or --token-stdin", {"field": "token"})
        return args.token
    if args.token is not None:
        raise ProgonError("invalid_arguments", "--token and --token-stdin exclude each other", {"field": "token"})
    line = stdin.readline(TOKEN_LINE_LIMIT)
    if not line.endswith(b"\n") or not line.strip():
        raise ProgonError("invalid_arguments", "--token-stdin needs the token on the first line of stdin",
                          {"field": "token"})
    try:
        return line[:-1].decode("ascii")
    except UnicodeDecodeError:
        raise ProgonError("invalid_arguments", "the token is not ASCII", {"field": "token"}) from None


def _setup_commands(stdin):
    """The `run` list of the JSON document on stdin (`{"run": ["cmd", ...]}`) of `image --setup`."""
    try:
        document = json.loads(stdin.read(128 * 1024).decode("utf-8"))
        commands = document["run"]
    except (ValueError, KeyError, TypeError):
        raise ProgonError("invalid_arguments", "--setup takes {\"run\": [shell commands]} on stdin") from None
    return commands


def _image_build(ctx, args, gid, token, stdin):
    if args.begin:
        return imagestage.begin(ctx, gid, token, stdin)
    if args.context:
        if args.tree is None:
            raise ProgonError("invalid_arguments", "--context needs --tree", {"field": "tree"})
        return imagestage.context(ctx, gid, token, args.tree, stdin)
    if args.poll:
        return imagestage.poll(ctx, gid, token, args.seconds, args.log_offset)
    if args.log:
        if args.folder is None or args.max_bytes is None:
            raise ProgonError("invalid_arguments", "--log needs --folder and --max-bytes", {"field": "folder"})
        return imagestage.log(ctx, gid, token, args.folder, args.offset, args.max_bytes)
    return imagestage.cancel(ctx, gid, token)


def dispatch(ctx, args, stdin, stdout):
    command = args.command
    if command == "gc":
        if args.lock_fd is not None and not args.detached:
            raise ProgonError("invalid_arguments", "--lock-fd needs --detached", {"field": "lock_fd"})
        if args.dry_run:
            if args.detached or args.scheduled:
                raise ProgonError("invalid_arguments", "--dry-run needs a plain gc", {"field": "dry_run"})
            return release.gc_dry_run(ctx)
        if args.detached or args.scheduled:
            return release.gc_detached(ctx, args.lock_fd, scheduled=args.scheduled)
        return release.gc(ctx)
    if command == "drain":
        if args.status:
            for field in ("reason", "owner"):
                if getattr(args, field) is not None:
                    raise ProgonError("invalid_arguments", "drain --status takes no --%s" % field, {"field": field})
            if args.no_wait:
                raise ProgonError("invalid_arguments", "drain --status takes no --no-wait", {"field": "no_wait"})
            return drain.report(ctx)
        return drain.drain(ctx, args.reason, args.owner, no_wait=args.no_wait)
    if command == "undrain":
        return drain.undrain(ctx, args.owner, args.force)
    if command == "preparation-clear":
        return ctx.preparation.clear(ctx.root, args.job)
    if command == "status":
        return grants.status(ctx, args.owner, {name: getattr(args, "wait_" + name) for name in waits.ARGUMENTS})
    if command == "stats":
        return stats.command(ctx, args.since, args.base, args.full, args.week)
    if command == "acquire":
        return grants.acquire(ctx, args.owner, args.request_key, args.project, args.task,
                              args.cpu, args.memory_mib, args.disk_mib, image_build=args.image_build,
                              repository=args.repository)
    if command == "image-stage":
        if not store.valid_grant_id(args.grant):
            raise ProgonError("invalid_arguments", "malformed grant id", {"field": "grant"})
        return imagestage.execute(ctx, args.grant)
    gid, token = args.grant, _token(args, stdin)
    args.parsed_token = token  # for _record_refusal: stdin is read once
    if command == "image":
        if args.setup:
            return runs.image(ctx, gid, token, args.image, setup=_setup_commands(stdin), network=args.network)
        return runs.image(ctx, gid, token, args.image)
    if command == "image-build":
        return _image_build(ctx, args, gid, token, stdin)
    if command == "upload":
        return runs.upload(ctx, gid, token, stdin)
    if command == "source-ask":
        return sourceops.source_ask(ctx, gid, token, stdin, publish=args.publish)
    if command == "source-put":
        return sourceops.source_put(ctx, gid, token, stdin)
    if command == "secret":
        return runs.secret(ctx, gid, token, args.kind, stdin)
    if command == "start":
        return runs.start(ctx, gid, token, stdin.read(1024 * 1024).decode("utf-8", errors="replace"))
    if command == "wait":
        return runs.wait(ctx, gid, token, args.seconds)
    if command == "live":
        return runs.live(ctx, gid, token, args.file, args.max_bytes)
    if command == "stop":
        return runs.stop(ctx, gid, token)
    if command == "results":
        runs.results(ctx, gid, token, stdout)
        return None
    if command == "diagnostics":
        return grants.diagnostics(ctx, gid, token)
    if command == "report":
        return grants.report(ctx, gid, token, args.verdict, args.waited_seconds, args.base,
                             {name: getattr(args, name) for name in grants.COUNTERS})
    if command == "release":
        if args.force:
            if token is not None:
                raise ProgonError("invalid_arguments", "release takes --token or --force, not both")
            if args.reason is None:
                raise ProgonError("invalid_arguments", "release --force needs --reason", {"field": "reason"})
            return release.operator_release(ctx, gid, args.reason)
        if token is None or args.reason is not None:
            raise ProgonError("invalid_arguments", "release needs --token (or, as the operator, --force --reason)")
        return release.release(ctx, gid, token)
    raise ProgonError("invalid_arguments", "unknown command", {"command": command})


def main(argv, stdin=None, stdout=None, stderr=None, make_context=default_context):
    if argv and argv[0] == "broker-serve":
        from .broker import serve

        return serve.main(argv[1:])
    stdin = stdin if stdin is not None else sys.stdin.buffer
    stdout = stdout if stdout is not None else sys.stdout.buffer
    stderr = stderr if stderr is not None else sys.stderr.buffer
    command = argv[0] if argv else None
    error_stream = stderr if command in STREAM_COMMANDS else stdout
    ctx = None
    args = None
    try:
        args, unknown = build_parser().parse_known_args(argv)
        if unknown and args.command not in TOLERANT:
            raise ProgonError("invalid_arguments", "unrecognized arguments: %s" % " ".join(unknown))
        root = Path(args.root).resolve() if args.root else config.default_root()
        if args.protocol != PROTOCOL:
            raise ProgonError("client_outdated", "the client speaks protocol %d, the server %d"
                              % (args.protocol, PROTOCOL), {
                                  "server_protocol": PROTOCOL,
                                  "client_path": str(root / CLIENT_PATH),
                                  "client_version": client_version(root),
                              })
        if args.command == "hello":
            # `features`: the optional capabilities that need no config (acquire also names the ones that do)
            result = {"server_version": server_version(), "protocol": PROTOCOL, "features": list(grants.FEATURES),
                      "client_version": client_version(root), "client_path": str(root / CLIENT_PATH)}
        else:
            ctx = make_context(root, config.load(root))
            # The first command that reads the config enables the run history of the root (never failing it).
            if not (args.command == "gc" and args.dry_run):
                history.enable(ctx.root, ctx.now())
            result = dispatch(ctx, args, stdin, stdout)
        if result is not None:
            _emit(stdout, {"ok": True, **result})
        stdout.flush()
        return 0
    except Exception as exc:  # the one place that turns any failure into the JSON contract
        known = from_component(exc)
        if known is not None:
            _record_refusal(ctx, args, known)
            _emit(error_stream, known.to_json())
            return known.exit_code
        error = ProgonError("internal_error", "%s: %s" % (type(exc).__name__, exc), {"type": type(exc).__name__})
        if error_stream is not stderr:
            stderr.write(traceback.format_exc().encode(errors="replace"))
        _emit(error_stream, error.to_json())
        return error.exit_code


def _emit(stream, document):
    stream.write(json.dumps(document, sort_keys=True).encode() + b"\n")
    stream.flush()


def _record_refusal(ctx, args, exc):
    """Keep a refusal of an authenticated grant command in the grant's event log."""
    if ctx is None or args is None or args.command not in CREDENTIALED or exc.exit_code == EXIT_CREDENTIAL:
        return
    try:
        grants.authenticate(ctx, args.grant, getattr(args, "parsed_token", args.token))
        store.append_event(ctx.root, args.grant,
                           store.make_event(ctx.now(), "refused:" + args.command, exc.code, None, exc.message))
    except Exception:
        pass  # the refusal itself is what the client must see


def run():
    """Entry point of the zipapp."""
    preload()
    sys.exit(main(sys.argv[1:]))


def preload():
    """Import every module of the package now. Python reads a module from the zipapp when it is first imported, at
    the offsets of the archive it opened at start, but by path: once an install renamed a new pyz into place, a
    later first import would read the new file at the old offsets. With every module loaded at start, a running
    command or broker never reads the archive again."""
    package = sys.modules[__package__]
    for module in pkgutil.walk_packages(package.__path__, __package__ + "."):
        if module.name != __package__ + ".__main__":
            importlib.import_module(module.name)
