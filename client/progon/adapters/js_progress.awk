# Live progress filter for vitest `--reporter=verbose`, jest `--verbose`, the Node test runner's TAP and
# Playwright's `list` reporter.
#
# Copies every input line to stdout unchanged (flushed per line) and keeps
# counts.tsv / failures.tsv under P (with SUFFIX before ".tsv"). No runner
# reports when a file finishes, so the finished column is "-".
# vitest: ` ✓|×|↓ <file> > <describe> > <test> <duration>` — the suite is <file>.
# jest:   `PASS|FAIL <file>` starts a file, then `✓|✕|○ <test> (<duration>)` lines.
# node:   progon's reporter (js_node_progress.mjs): `PROGON-NODE pass|fail|skip|todo <file>\t<name>`; the suite is
#         <file>; a todo counts as passed, as in the report; an entry named for its file is the file that did not
#         load.
# playwright: `✓|✘|-  N [<project>] › <file>:L:C › <describe> › <test>[ (retry #N)] (<duration>)`; the suite is
#         `<file> [<project>]`; a retry's outcome replaces the earlier one (a test that passed on its retry leaves
#         the failures).

function writecounts(    i, s) {
	for (i = 1; i <= ns; i++) {
		s = order[i]
		printf "%s\t%d\t%d\t%d\t-\n", s, pass[s], fail[s], skip[s] > cf
	}
	close(cf)
}

function suite(s) {
	if (!(s in seen)) {
		seen[s] = 1
		order[++ns] = s
		pass[s] = 0
		fail[s] = 0
		skip[s] = 0
	}
}

function record(s, mark, name) {
	suite(s)
	if (mark == "pass")
		pass[s]++
	else if (mark == "skip")
		skip[s]++
	else {
		fail[s]++
		printf "%s\t%s\n", s, name >> ff
		close(ff)
	}
	writecounts()
}

# The outcome of a test that may run again (Playwright's retries): the last one counts.
function outcome(s, name, kind,    k, was, i) {
	suite(s)
	k = s SUBSEP name
	was = ""
	if (k in state) {
		was = state[k]
		if (was == "pass") pass[s]--
		else if (was == "skip") skip[s]--
		else fail[s]--
	}
	state[k] = kind
	if (kind == "pass") pass[s]++
	else if (kind == "skip") skip[s]++
	else {
		fail[s]++
		if (!(k in fname)) {
			forder[++nf] = k
			fname[k] = s "\t" name
		}
	}
	writecounts()
	if (kind == "fail" || was == "fail") {
		printf "" > ff
		for (i = 1; i <= nf; i++)
			if (state[forder[i]] == "fail")
				printf "%s\n", fname[forder[i]] > ff
		close(ff)
	}
}

BEGIN {
	cf = P "/counts" SUFFIX ".tsv"
	ff = P "/failures" SUFFIX ".tsv"
	ns = 0
	jestfile = "tests"
	printf "" > cf
	close(cf)
}

{
	print
	fflush()
	if ($0 ~ /^PROGON-NODE (pass|fail|skip|todo) /) {
		# the Node test runner, through progon's reporter: a todo counts as passed, as in the report; a file's own
		# entry is the file that did not load
		kind = substr($0, 13)
		sub(/ .*/, "", kind)
		rest = substr($0, 13 + length(kind) + 1)
		i = index(rest, "\t")
		file = substr(rest, 1, i - 1)
		name = substr(rest, i + 1)
		record(file, kind == "todo" ? "pass" : kind, name == file ? "(file)" : name)
		next
	}
	line = $0
	sub(/^[ \t]+/, "", line)
	mark = ""
	if (index(line, " \342\200\272 ") > 0) {
		# Playwright's list line: ✓, ✘ or - , the test's number, then its path
		if (index(line, "\342\234\223 ") == 1)
			mark = "pass"
		else if (index(line, "\342\234\230 ") == 1)
			mark = "fail"
		else if (line ~ /^- +[0-9]+ /)
			mark = "skip"
	}
	if (mark != "") {
		# offsets from index() and length(), never byte counts: gawk in a UTF-8 locale counts characters
		sep = " \342\200\272 "
		rest = substr(line, index(line, " ") + 1)
		sub(/^ *[0-9]+ +/, "", rest)
		project = ""
		if (substr(rest, 1, 1) == "[" && index(rest, "]" sep) > 0) {
			project = substr(rest, 1, index(rest, "]" sep))
			rest = substr(rest, length(project) + length(sep) + 1)
		}
		i = index(rest, sep)
		file = substr(rest, 1, i - 1)
		sub(/:[0-9]+:[0-9]+$/, "", file)
		name = substr(rest, i + length(sep))
		sub(/ \([0-9.]+m?s\)$/, "", name)
		sub(/ \(retry #[0-9]+\)$/, "", name)
		while ((i = index(name, sep)) > 0)
			name = substr(name, 1, i - 1) " > " substr(name, i + length(sep))
		outcome(project == "" ? file : file " " project, name, mark)
		next
	}
	if (line ~ /^(PASS|FAIL) /) {
		jestfile = substr(line, 6)
		sub(/ .*/, "", jestfile)
		next
	}
	mark = ""
	if (index(line, "\342\234\223 ") == 1)          # ✓
		mark = "pass"
	else if (index(line, "\303\227 ") == 1 || index(line, "\342\234\225 ") == 1)   # × ✕
		mark = "fail"
	else if (index(line, "\342\206\223 ") == 1 || index(line, "\342\227\213 ") == 1)   # ↓ ○
		mark = "skip"
	if (mark == "")
		next
	rest = substr(line, index(line, " ") + 1)
	i = index(rest, " > ")
	if (i > 0) {
		s = substr(rest, 1, i - 1)
		name = substr(rest, i + 3)
	} else {
		s = jestfile
		name = rest
	}
	sub(/ [0-9.]+ ?m?s$/, "", name)
	sub(/ \([0-9.]+ ?m?s\)$/, "", name)
	record(s, mark, name)
}
