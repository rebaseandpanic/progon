"""The syntactic graph of a project image's Dockerfile: its stages and every image reference, classified as BuildKit's
Dockerfile frontend classifies them.

`parse` reads a Dockerfile as the frontend does: parser directives (`# syntax=`, `# escape=`), line continuations,
heredocs, global `ARG`s with their defaults. Each reference becomes a `Ref`:

  syntax   `# syntax=<ref>`: the frontend, an external image; without the directive the builder's own frontend is used
           and nothing is listed
  from     `FROM <ref>`: a stage named `AS` before it, else an external image; `scratch` is no reference
  copy     `COPY --from=<ref>`: a non-negative number is the index of an earlier stage, else a stage named `AS`, else
           an external image (`COPY --from=nginx` without such a stage is `docker.io/library/nginx:latest`)
  mount    `RUN --mount=...,from=<ref>`: a stage named `AS`, else an external image

Only FROM expands variables (the global `ARG`s with their defaults, the platform arguments); the frontend takes
COPY --from and a mount's `from` as written and refuses a variable in them. COPY and ADD need at least a source and a
destination after their flags.

An external reference `progon.local/<name>` names a neighbour folder: only as a literal, without tag or digest. Every
other external reference is normalized (`docker.io/library/`, an implicit `:latest`). A reference keeps where it was
written (line and columns of its text) so that the builder's copy of the Dockerfile can be rewritten in place.

`parse_trigger` reads one ONBUILD trigger of a base image the same way, against the stages of the Dockerfile that
inherits it. Whether a reference is reachable from the last stage is not decided here.

Anything the frontend would refuse, and what a build here must not do (`RUN --network=host`, `--security=insecure`,
a platform other than linux/amd64), is `image_build_invalid` with `details{rule, line}`.
"""

import json
import re

from .errors import ProgonError

INVALID = "image_build_invalid"
PLATFORM = "linux/amd64"
LOCAL_DOMAIN = "progon.local"
FOLDER_PATTERN = re.compile(r"[a-z0-9]+(?:[._-][a-z0-9]+)*")  # a folder under .progon/images/, also a reference path
FOLDER_LIMIT = 64

SCRATCH = "scratch"
STAGE = "stage"
EXTERNAL = "external"
LOCAL = "local"

# The values a build here gives the platform arguments: the target and the builder are linux/amd64.
PLATFORM_ARGS = {"TARGETPLATFORM": PLATFORM, "TARGETOS": "linux", "TARGETARCH": "amd64", "TARGETVARIANT": "",
                 "BUILDPLATFORM": PLATFORM, "BUILDOS": "linux", "BUILDARCH": "amd64", "BUILDVARIANT": ""}

INSTRUCTIONS = frozenset({"ADD", "ARG", "CMD", "COPY", "ENTRYPOINT", "ENV", "EXPOSE", "FROM", "HEALTHCHECK", "LABEL",
                          "MAINTAINER", "ONBUILD", "RUN", "SHELL", "STOPSIGNAL", "USER", "VOLUME", "WORKDIR"})
HEREDOC_INSTRUCTIONS = frozenset({"RUN", "COPY", "ADD"})

_DIRECTIVE = re.compile(r"#\s*([A-Za-z][A-Za-z0-9_-]*)\s*=\s*(.*?)\s*$")
_HEREDOC = re.compile(r"[0-9]*<<(-?)\s*([^<]*)")
_SHELL_PARAMETER = re.compile(r"\d+|[@*#?$!\-]|[^\W\d]\w*")
_VARIABLE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)(?:(:?[-+])([^}]*))?\}|([A-Za-z_][A-Za-z0-9_]*))")
_STAGE_NAME = re.compile(r"[a-z][a-z0-9_.-]*")

_DOMAIN_COMPONENT = r"(?:[a-zA-Z0-9]|[a-zA-Z0-9][a-zA-Z0-9-]*[a-zA-Z0-9])"
_DOMAIN = re.compile(r"%s(?:\.%s)*(?::[0-9]+)?" % (_DOMAIN_COMPONENT, _DOMAIN_COMPONENT))
_PATH_COMPONENT = re.compile(r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*")
_TAG = re.compile(r"[\w][\w.-]{0,127}")
_DIGEST = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[-_+.][A-Za-z][A-Za-z0-9]*)*:[0-9a-fA-F]{32,}")
NAME_LIMIT = 255


class Ref:
    """One image reference. `kind` is STAGE (`target`: the stage's index), EXTERNAL (`name`: the normalized
    reference) or LOCAL (`name`: the neighbour folder). `stage` is the index of the stage it is written in (None for
    `syntax`); `line`, `start`, `end` place its text (1-based line, 0-based columns, end excluded; None for a
    trigger). For a split reference these describe its first piece, and the optional `spans` lists every piece."""

    __slots__ = ("instruction", "kind", "name", "target", "stage", "text", "line", "start", "end", "spans")

    def __init__(self, instruction, kind, name=None, target=None, stage=None, text="", line=None, start=None,
                 end=None, spans=None):
        self.instruction, self.kind, self.name, self.target, self.stage = instruction, kind, name, target, stage
        self.text, self.line, self.start, self.end = text, line, start, end
        self.spans = spans

    def document(self):
        document = {"instruction": self.instruction, "kind": self.kind, "name": self.name, "target": self.target,
                    "stage": self.stage, "text": self.text, "line": self.line, "start": self.start, "end": self.end}
        if self.spans is not None:
            document["spans"] = self.spans
        return document

    @classmethod
    def from_document(cls, document):
        return cls(**{key: document.get(key) for key in cls.__slots__})

    def __repr__(self):
        return "Ref(%s %s %r)" % (self.instruction, self.kind, self.target if self.kind == STAGE else self.name)


class Stage:
    """One `FROM`: its index, its `AS` name (lower case, or None), the index of its base in `Graph.refs` (None for
    `scratch`) and its ONBUILD triggers as written: what a stage built on it runs first."""

    __slots__ = ("index", "name", "base", "line", "onbuild")

    def __init__(self, index, name, base, line, onbuild=None):
        self.index, self.name, self.base, self.line = index, name, base, line
        self.onbuild = list(onbuild or [])

    def document(self):
        return {"index": self.index, "name": self.name, "base": self.base, "line": self.line, "onbuild": self.onbuild}


class Graph:
    """The stages of a Dockerfile and its references in the order they are written (`syntax` first)."""

    def __init__(self, stages, refs):
        self.stages, self.refs = stages, refs

    def stage_names(self):
        return [stage.name for stage in self.stages]

    def stage_refs(self, index):
        """The references written in stage `index`, its base first."""
        return [ref for ref in self.refs if ref.stage == index]

    def document(self):
        return {"stages": [stage.document() for stage in self.stages], "refs": [ref.document() for ref in self.refs]}

    @classmethod
    def from_document(cls, document):
        stages = [Stage(item["index"], item["name"], item["base"], item["line"], item.get("onbuild"))
                  for item in document["stages"]]
        return cls(stages, [Ref.from_document(item) for item in document["refs"]])


def invalid(rule, line, message, **details):
    return ProgonError(INVALID, message, dict(details, rule=rule, line=line))


# ---- the Dockerfile ----

def parse(text):
    """The Graph of a Dockerfile's text, else ProgonError `image_build_invalid`."""
    lines = [line.rstrip("\r") for line in text.split("\n")]
    directives, first = _directives(lines)
    escape = directives.get("escape", "\\")
    if escape not in ("\\", "`"):
        raise invalid("dockerfile_syntax", directives["escape_line"], "the escape directive must be \\ or `")
    instructions = list(_instructions(lines, first, escape))
    parser = _Parser(escape, names=_stage_names(instructions))
    if "syntax" in directives:
        line, start, value = directives["syntax"]
        parser.refs.append(parser.external("syntax", value, line, start, start + len(value), None, literal=True,
                                           local_allowed=False))
    for instruction in instructions:
        parser.instruction(instruction)
    if not parser.stages:
        raise invalid("dockerfile_syntax", None, "the Dockerfile has no FROM")
    _check_cycles(parser.stages, parser.refs)
    return Graph(parser.stages, parser.refs)


def _check_cycles(stages, refs):
    """A stage may name a later one, but no stage may depend on itself through others."""
    edges = {stage.index: [] for stage in stages}
    for ref in refs:
        if ref.kind == STAGE:
            edges[ref.stage].append(ref)
    state = {}

    def visit(index):
        state[index] = "open"
        for ref in edges[index]:
            if state.get(ref.target) == "open":
                raise invalid("stage_cycle", ref.line, "stage %d depends on itself" % ref.target)
            if ref.target not in state:
                visit(ref.target)
        state[index] = "done"

    for stage in stages:
        if stage.index not in state:
            visit(stage.index)


def parse_trigger(text, graph, stage):
    """The references of one ONBUILD trigger of a base image, run at the start of stage `stage` of `graph`: classified
    against that Dockerfile's stages. Its references are taken as written, like those of COPY --from and a mount's
    `from` in a Dockerfile."""
    parser = _Parser("\\", names=graph.stage_names(), stages=graph.stages, current=stage, trigger=text)
    logical = _Logical("\\")
    logical.add(None, text.lstrip().partition("\n")[0].rstrip(), 0)
    parser.trigger_instruction(logical)
    return parser.refs


def label_keys(text):
    """The keys the `LABEL` instructions of a Dockerfile write out, those of ONBUILD triggers too, without their quotes
    and escapes and with a variable as written; [] for a text that cannot be read (the builder refuses it itself)."""
    lines = [line.rstrip("\r") for line in text.split("\n")]
    keys = []
    try:
        directives, first = _directives(lines)
        escape = directives.get("escape", "\\")
        for logical in _instructions(lines, first, escape):
            words = _quoted_words(logical.text, escape)
            if words and words[0].upper() == "ONBUILD":
                words = words[1:]
            if not words or words[0].upper() != "LABEL":
                continue
            pairs = words[1:]
            if pairs and "=" not in pairs[0]:
                pairs = pairs[:1]  # `LABEL key value ...`: one key, the rest is its value
            keys.extend(re.sub("[\"'%s]" % re.escape(escape), "", pair.partition("=")[0]) for pair in pairs)
    except ProgonError:
        return []
    return keys


def _quoted_words(text, escape):
    """The words of an instruction: separated by whitespace outside quotes, an escaped character kept as it is."""
    words, word, quote, index = [], "", None, 0
    while index < len(text):
        char = text[index]
        if char == escape and quote != "'" and index + 1 < len(text):
            word += text[index:index + 2]
            index += 2
            continue
        if quote is None and char.isspace():
            if word:
                words.append(word)
            word = ""
        else:
            if char == quote:
                quote = None
            elif quote is None and char in "\"'":
                quote = char
            word += char
        index += 1
    return words + [word] if word else words


def _stage_names(instructions):
    """The `AS` name (lower case, or None) of every FROM, in order: `COPY --from` and `--mount from` may name any."""
    names = []
    for logical in instructions:
        tokens = [token for token, _ in _tokens(logical.text)]
        if tokens and tokens[0].upper() == "FROM":
            names.append(tokens[-1].lower() if len(tokens) >= 4 and tokens[-2].lower() == "as" else None)
    return names


def _directives(lines):
    """({name: value}, index of the first line after the directives): `syntax` as (line, column, value)."""
    found = {}
    for index, line in enumerate(lines):
        match = _DIRECTIVE.match(line)
        if match is None:
            return found, index
        name = match.group(1).lower()
        if name not in ("syntax", "escape", "check"):
            return found, index  # an ordinary comment ends the directives
        if name in found:
            raise invalid("dockerfile_syntax", index + 1, "the directive %s is given twice" % name)
        value = match.group(2)
        if name == "syntax":
            found[name] = (index + 1, match.start(2), value)
        else:
            found[name] = value
            found[name + "_line"] = index + 1
    return found, len(lines)


class _Logical:
    """One instruction joined from its physical lines, with the place of each character."""

    def __init__(self, escape):
        self.escape, self.chars, self.places = escape, [], []
        self.heredocs = []  # the bodies of its heredocs, each with its terminator line

    def add(self, line, text, column):
        for offset, char in enumerate(text):
            self.chars.append(char)
            self.places.append((line, column + offset))

    @property
    def text(self):
        return "".join(self.chars)

    @property
    def line(self):
        return self.places[0][0] if self.places else None

    def spans(self, start, end):
        """[line, start column, end column] for each physical piece of a logical span."""
        first, last = self.places[start], self.places[end - 1]
        if first[0] == last[0]:
            return [[first[0], first[1], last[1] + 1]]
        spans = [[first[0], first[1], first[1] + 1]]
        for line, column in self.places[start + 1:end]:
            if line == spans[-1][0]:
                spans[-1][2] = column + 1
            else:
                spans.append([line, column, column + 1])
        return spans


def _instructions(lines, index, escape):
    """The logical instructions after the directives."""
    count = len(lines)
    while index < count:
        line = lines[index]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            index += 1
            continue
        logical = _Logical(escape)
        start_line = index
        while True:
            body = lines[index]
            trimmed = body.rstrip(" \t")
            continued = trimmed.endswith(escape)
            logical.add(index + 1, trimmed[:-1] if continued else body, 0)
            index += 1
            if not continued:
                break
            while index < count and (not lines[index].strip() or lines[index].lstrip().startswith("#")):
                index += 1  # comments and empty lines inside a continuation are dropped
            if index >= count:
                break
        header = logical.text
        if "<<" in header and _carries_heredocs(header):
            for terminator, strip_tabs in _heredoc_markers(header):
                index, body = _skip_heredoc(lines, index, terminator, strip_tabs, start_line + 1)
                logical.heredocs.append(body)
        yield logical


def _heredoc_words_valid(text):
    """Check parameter substitutions as BuildKit's quote-preserving word lexer does with an empty environment."""
    position = 0
    quote = None
    substitutions = []  # (outer quote, current closing character)
    while position < len(text):
        char = text[position]
        position += 1
        if char == quote:
            quote = None
        elif quote == "'":
            continue
        elif char == "\\" and position < len(text) and (quote is None or text[position] in ('"', "\\", "$")):
            position += 1
        elif quote is None and char in ("'", '"'):
            quote = char
        elif quote is None and substitutions and char == substitutions[-1][1]:
            outer_quote, closing = substitutions.pop()
            if closing == "/":
                substitutions.append((outer_quote, "}"))
            else:
                quote = outer_quote
        elif char == "$":
            braced = text.startswith("{", position)
            position += braced
            name = _SHELL_PARAMETER.match(text, position)
            if name is not None:
                position = name.end()
            if not braced:
                continue
            modifier = text[position:position + 1]
            position += 1
            if modifier == "}" and name is not None:
                continue
            if modifier == ":" and name is not None:
                modifier = text[position:position + 1]
                position += 1
                if modifier not in ("+", "-", "?"):
                    return False
            elif modifier not in ("+", "-", "?", "#", "%", "/"):
                return False
            if modifier == "/" and text.startswith("/", position):
                position += 1
            substitutions.append((quote, "/" if modifier == "/" else "}"))
            quote = None
    return quote is None and not substitutions


def _heredoc_markers(text):
    """BuildKit matches a heredoc at the start of a quote-preserving shell word.

    Keep the raw word to recognize the operator, and remove quoting and escapes for its delimiter.
    """
    if "${" in text and not _heredoc_words_valid(text):
        return []  # BuildKit gets no words after a lexer error; still parse and validate the instruction itself.
    markers = []
    start = position = 0
    quote = None
    word = []

    def finish(end):
        match = _HEREDOC.fullmatch(text[start:end])
        if match:
            delimiter = "".join(word)[match.start(2):]
            if delimiter:
                markers.append((delimiter, match.group(1) == "-"))

    while position < len(text):
        char = text[position]
        position += 1
        if quote is None and char.isspace():
            finish(position - 1)
            word.clear()
            start = position
        elif char == quote:
            quote = None
        elif quote is None and char in ("'", '"'):
            quote = char
        elif char == "\\" and quote != "'" and position < len(text) and (
                quote is None or text[position] in ('"', "\\", "$")):
            word.append(text[position])
            position += 1
        elif char == "<" and quote is None and text.startswith("<", position):
            operator_start = position - 1
            position += 1
            while position < len(text) and text[position] in " \t":
                position += 1
            word.append(text[operator_start:position])
        else:
            word.append(char)
    if quote is not None:
        return []  # the frontend does not take heredoc words from an unclosed shell quote
    finish(position)
    return markers


def _carries_heredocs(text):
    """Whether an instruction may carry heredocs, as the frontend reads it: a shell-form RUN, COPY or ADD, also as an
    ONBUILD trigger. An exec form (a JSON array after the flags) has none, whatever its strings hold."""
    words = text.split(None, 1)
    if words and words[0].upper() == "ONBUILD":
        words = words[1].split(None, 1) if len(words) > 1 else []
    if not words or words[0].upper() not in HEREDOC_INSTRUCTIONS:
        return False
    return _exec_form(_after_flags(words[1] if len(words) > 1 else "")) is None


def _after_flags(text):
    """The arguments of an instruction, after its leading `--` flags."""
    rest = text.lstrip()
    while rest.startswith("--"):
        parts = rest.split(None, 1)
        rest = parts[1].lstrip() if len(parts) > 1 else ""
        if parts[0] == "--":
            break
    return rest


def _exec_form(text):
    """The JSON array of an exec-form argument list, else None."""
    if not text.startswith("["):
        return None
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, list) else None


def _skip_heredoc(lines, index, terminator, strip_tabs, line):
    """(index after the heredoc, its body with the terminator line)."""
    start = index
    while index < len(lines):
        body = lines[index].lstrip("\t") if strip_tabs else lines[index]
        index += 1
        if body == terminator:
            return index, "\n".join(lines[start:index])
    raise invalid("dockerfile_syntax", line, "the heredoc %s is not terminated" % terminator)


# ---- the parser ----

class _Missing(Exception):
    pass


class _Parser:
    def __init__(self, escape, names, stages=None, current=None, trigger=None):
        self.escape = escape
        self.names = names  # every stage's AS name, for COPY --from and --mount from
        self.stages = list(stages or [])
        self.refs = []
        self.global_args = {}
        self.stage_args = None
        self.current = current
        self.trigger = trigger

    # -- instructions --

    def instruction(self, logical):
        text = logical.text
        words = text.split(None, 1)
        keyword = words[0].upper()
        if keyword not in INSTRUCTIONS:
            raise invalid("dockerfile_syntax", logical.line, "unknown instruction %s" % words[0][:40])
        if keyword == "FROM":
            self.from_(logical)
        elif not self.stages and keyword != "ARG":
            raise invalid("dockerfile_syntax", logical.line, "%s comes before the first FROM" % keyword)
        elif keyword == "ARG":
            self.arg(logical)
        elif keyword in ("COPY", "ADD"):
            self.copy(logical, keyword)
        elif keyword == "RUN":
            self.run(logical)
        elif keyword == "ONBUILD":
            self.onbuild(logical)

    def onbuild(self, logical):
        """Keep the trigger, with the bodies of its heredocs, for the stages built on this one; it is read when one is
        (parse_trigger)."""
        trigger = logical.text.strip()[len("ONBUILD"):].strip()
        words = trigger.split(None, 1)
        if not words or words[0].upper() not in INSTRUCTIONS or words[0].upper() in ("FROM", "ONBUILD", "MAINTAINER"):
            raise invalid("dockerfile_syntax", logical.line, "ONBUILD needs an instruction other than FROM, ONBUILD "
                          "and MAINTAINER")
        self.stages[-1].onbuild.append("\n".join([trigger] + logical.heredocs))

    def trigger_instruction(self, logical):
        words = logical.text.split(None, 1)
        keyword = words[0].upper() if words else ""
        self.stage_args = {}
        if keyword in ("COPY", "ADD"):
            self.copy(logical, keyword)
        elif keyword == "RUN":
            self.run(logical)
        elif keyword not in INSTRUCTIONS or keyword in ("FROM", "ONBUILD", "MAINTAINER"):
            raise self.refusal("dockerfile_syntax", None, "%s is not an ONBUILD trigger" % keyword[:40])

    def from_(self, logical):
        tokens = _tokens(logical.text)[1:]
        platform = None
        while tokens and tokens[0][0].startswith("--"):
            flag, _ = tokens.pop(0)
            name, _, value = flag[2:].partition("=")
            if name.lower() != "platform":
                raise invalid("dockerfile_syntax", logical.line, "FROM takes no flag %s" % flag[:40])
            platform = value
        if len(tokens) not in (1, 3) or (len(tokens) == 3 and tokens[1][0].lower() != "as"):
            raise invalid("dockerfile_syntax", logical.line, "FROM takes an image and an optional AS name")
        scope = dict(PLATFORM_ARGS, **self.global_args)
        if platform is not None:
            value = self.expand(platform, scope, logical.line)[0]
            if value != PLATFORM:
                raise invalid("platform", logical.line, "the platform is %s, not %s" % (value[:40], PLATFORM))
        name = None
        if len(tokens) == 3:
            name = tokens[2][0].lower()
            if _STAGE_NAME.fullmatch(name) is None:
                raise invalid("dockerfile_syntax", logical.line, "invalid stage name %s" % name[:40])
            if name in self.stage_names():
                raise invalid("dockerfile_syntax", logical.line, "the stage name %s is used twice" % name)
        index = len(self.stages)
        raw, offset = tokens[0]
        value, used = self.expand(raw, scope, logical.line)
        base = None
        if value != SCRATCH:
            base = len(self.refs)
            self.refs.append(self.classify("from", value, used, logical, offset, raw, index, self.stage_names(),
                                           numeric=False))
        self.stages.append(Stage(index, name, base, logical.line))
        self.stage_args = {}

    def arg(self, logical):
        for raw, _ in _tokens(logical.text)[1:]:
            name, has_value, value = raw.partition("=")
            if not name:
                raise invalid("dockerfile_syntax", logical.line, "ARG without a name")
            if has_value:
                scope = self.global_args if self.stage_args is None else self.stage_args
                value = self.expand(_unquote(value), dict(PLATFORM_ARGS, **scope), logical.line, strict=False)[0]
            elif self.stage_args is None:  # the platform arguments have their values in the global scope
                value = PLATFORM_ARGS.get(name)
            else:  # a stage inherits a global default by declaring the name; platform arguments are given
                value = self.global_args.get(name, PLATFORM_ARGS.get(name))
            (self.global_args if self.stage_args is None else self.stage_args)[name] = value

    def copy(self, logical, keyword):
        """COPY or ADD: the reference of COPY --from, and at least a source and a destination after the flags."""
        tokens = _tokens(logical.text)[1:]
        position = 0
        while position < len(tokens) and tokens[position][0].startswith("--"):
            flag, offset = tokens[position]
            position += 1
            if flag == "--":
                break
            name, _, value = flag[2:].partition("=")
            if keyword == "COPY" and name.lower() == "from":
                start = offset + len("--from=")
                self.refs.append(self.flag_ref("copy", value, logical, start, numeric=True))
        rest = logical.text[tokens[position][1]:] if position < len(tokens) else ""
        arguments = _exec_form(rest)
        if arguments is not None and not all(isinstance(item, str) for item in arguments):
            raise self.refusal("copy_arguments", logical.line, "%s JSON arguments must be strings" % keyword)
        if (len(arguments) if arguments is not None else len(tokens) - position) < 2:
            raise self.refusal("copy_arguments", logical.line, "%s needs a source and a destination" % keyword)

    def run(self, logical):
        """RUN: the references of its mounts and the network/security flags, whose values require `=`."""
        tokens = _tokens(logical.text)[1:]
        position = 0
        while position < len(tokens) and tokens[position][0].startswith("--"):
            flag, offset = tokens[position]
            position += 1
            name, has_value, value = flag[2:].partition("=")
            name = name.lower()
            if name in ("network", "security"):
                if not has_value and position < len(tokens):
                    value = tokens[position][0]
                value = _unquote(value).lower()
            if name == "network" and value == "host":
                raise self.refusal("network_host", logical.line, "RUN --network=host is not allowed")
            if name == "security" and value == "insecure":
                raise self.refusal("security_insecure", logical.line, "RUN --security=insecure is not allowed")
            if name in ("network", "security") and not has_value:
                raise self.refusal("run_flag_value", logical.line, "RUN --%s requires --%s=<value>" % (name, name))
            if name == "mount":
                column = offset + len("--mount=")  # where each field of the value starts in the instruction
                if _unquote(value) != value:
                    value, column = value[1:-1], column + 1
                for field in value.split(","):
                    key, has_value, item = field.partition("=")
                    if has_value and key.strip().lower() == "from":
                        start = column + len(key) + 1
                        self.refs.append(self.flag_ref("mount", item, logical, start, numeric=False))
                    column += len(field) + 1

    # -- references --

    def flag_ref(self, instruction, raw, logical, offset, numeric):
        """The reference of COPY --from or of a mount's `from`, which the frontend takes as written: a variable that
        COPY --from would expand, or a `$` of `from` anywhere but at its end, is refused."""
        if _unquote(raw) != raw:
            raw, offset = raw[1:-1], offset + 1
        if instruction == "copy":
            value, used = self.expand(raw, {}, logical.line, strict=False)
            if used:
                raise self.refusal("copy_from_variable", logical.line,
                                   "COPY --from does not expand variables: %s" % raw[:200])
        elif "$" in raw[:-1]:
            raise self.refusal("mount_from_variable", logical.line,
                               "the from of RUN --mount does not expand variables: %s" % raw[:200])
        else:
            value = raw
        index = self.current if self.current is not None else len(self.stages) - 1
        return self.classify(instruction, value, False, logical, offset, raw, index, self.names, numeric)

    def classify(self, instruction, value, used, logical, offset, raw, index, names, numeric):
        """A stage when the value names one of `names` (by index for COPY --from, else by AS name), else an external or
        neighbour image. FROM sees the stages before it (`FROM alpine AS alpine` builds on the image); COPY --from and
        --mount from see every stage of the file."""
        if numeric and value.isdigit():
            target = int(value)
            if target >= len(self.names):
                raise self.refusal("stage_index", logical.line,
                                   "COPY --from=%s: the Dockerfile has %d stages" % (value[:20], len(self.names)))
            return self.stage_ref(instruction, target, index, value, logical)
        lowered = value.lower()
        if lowered in names:
            return self.stage_ref(instruction, names.index(lowered), index, value, logical)
        if self.trigger is not None:
            return self.external(instruction, value, None, None, None, index, literal=not used, line=logical.line)
        spans = logical.spans(offset, offset + len(raw))
        line, start, end = spans[0]
        ref = self.external(instruction, value, line, start, end, index, literal=not used, line=logical.line)
        if len(spans) > 1:
            ref.spans = spans
        return ref

    def stage_ref(self, instruction, target, index, value, logical):
        if target == index:
            raise self.refusal("stage_cycle", logical.line, "stage %d refers to itself" % index)
        line = None if self.trigger is not None else logical.line
        return Ref(instruction, STAGE, target=target, stage=index, text=value, line=line)

    def external(self, instruction, value, line_no, start, end, stage, literal, local_allowed=True, line=None):
        line = line_no if line is None else line
        try:
            domain, path, tag, digest = split_reference(value)
        except ValueError as exc:
            raise self.refusal("image_reference", line, "not an image reference: %s (%s)" % (value[:200], exc))
        common = {"stage": stage, "text": value, "line": line_no, "start": start, "end": end}
        if domain == LOCAL_DOMAIN:
            if not local_allowed:
                raise self.refusal("local_reference", line, "%s cannot name a neighbour folder" % instruction)
            if not literal:
                raise self.refusal("local_reference_variable", line,
                                   "a progon.local reference must be written as a literal")
            folder = "/".join(path)
            if tag is not None or digest is not None or len(path) != 1 or len(folder) > FOLDER_LIMIT \
                    or FOLDER_PATTERN.fullmatch(folder) is None:
                raise self.refusal("local_reference", line,
                                   "progon.local/<folder> takes one folder name, no tag or digest: %s" % value[:200])
            return Ref(instruction, LOCAL, name=folder, **common)
        return Ref(instruction, EXTERNAL, name=_normalized(domain, path, tag, digest), **common)

    def expand(self, text, scope, line, strict=True):
        try:
            return _expand(text, scope, self.escape, strict)
        except _Missing as exc:
            raise self.refusal("arg_without_default", line,
                               "the variable %s of an image reference has no default value" % exc)
        except ValueError as exc:
            raise self.refusal("dockerfile_syntax", line, str(exc))

    def stage_names(self):
        return [stage.name for stage in self.stages]

    def refusal(self, rule, line, message):
        if self.trigger is not None:
            return ProgonError(INVALID, message, {"rule": rule, "line": None, "trigger": self.trigger[:500]})
        return invalid(rule, line, message)


def _tokens(text):
    """[(token, offset)] of the whitespace-separated words of an instruction."""
    return [(match.group(0), match.start()) for match in re.finditer(r"\S+", text)]


def _unquote(value):
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _expand(text, scope, escape, strict):
    """(text with its variables replaced, whether it had any). In strict mode a variable that has no value (declared
    without a default, or not declared) raises _Missing."""
    out, used, index = [], False, 0
    while index < len(text):
        char = text[index]
        if char == escape and text.startswith("$", index + 1):
            out.append("$")
            index += 2
            continue
        if char != "$":
            out.append(char)
            index += 1
            continue
        match = _VARIABLE.match(text, index)
        if match is None:
            if text.startswith("${", index):
                raise ValueError("unsupported variable form in %s" % text[:200])
            out.append(char)
            index += 1
            continue
        used = True
        name = match.group(1) or match.group(4)
        operator, word = match.group(2), match.group(3) or ""
        value = scope.get(name)
        if operator is None:
            if value is None:
                if strict:
                    raise _Missing(name)
                value = ""
            out.append(value)
        elif operator == ":-":
            out.append(value if value else _expand(word, scope, escape, strict)[0])
        elif operator == "-":
            out.append(value if value is not None else _expand(word, scope, escape, strict)[0])
        elif operator == ":+":
            out.append(_expand(word, scope, escape, strict)[0] if value else "")
        else:  # "+"
            out.append(_expand(word, scope, escape, strict)[0] if value is not None else "")
        index = match.end()
    return "".join(out), used


# ---- references ----

def split_reference(text):
    """(domain, [path components], tag or None, digest or None) of an image reference, by the grammar of Docker's
    references; ValueError when it is none."""
    if not text or len(text) > NAME_LIMIT + 200:
        raise ValueError("empty or too long")
    remainder, digest = text, None
    if "@" in remainder:
        remainder, digest = remainder.split("@", 1)
        if _DIGEST.fullmatch(digest) is None:
            raise ValueError("invalid digest")
    name, tag = remainder, None
    colon, slash = name.rfind(":"), name.rfind("/")
    if colon > slash:
        name, tag = name[:colon], name[colon + 1:]
        if _TAG.fullmatch(tag) is None:
            raise ValueError("invalid tag")
    parts = name.split("/")
    first = parts[0]
    if len(parts) > 1 and ("." in first or ":" in first or first == "localhost" or first != first.lower()):
        if _DOMAIN.fullmatch(first) is None:
            raise ValueError("invalid registry")
        domain, path = first, parts[1:]
    else:
        domain, path = "docker.io", parts
    if domain == "index.docker.io":
        domain = "docker.io"
    if domain == "docker.io" and len(path) == 1:
        path = ["library"] + path
    if not path or any(_PATH_COMPONENT.fullmatch(part) is None for part in path):
        raise ValueError("invalid repository name")
    if len(domain) + 1 + len("/".join(path)) > NAME_LIMIT:
        raise ValueError("the name is too long")
    return domain, path, tag, digest


def normalize_reference(text):
    """The reference as the builder names it: registry and `library/` made explicit, `:latest` when it has neither
    tag nor digest. ValueError when it is no reference."""
    return _normalized(*split_reference(text))


def _normalized(domain, path, tag, digest):
    if tag is None and digest is None:
        tag = "latest"
    return "%s/%s%s%s" % (domain, "/".join(path), ":" + tag if tag else "", "@" + digest if digest else "")
