# Live progress filter for vitest `--reporter=verbose`, jest `--verbose`, and the Node test runner and Playwright
# through progon's reporters (js_node_progress.mjs, js_playwright_progress.cjs).
#
# Copies every input line to stdout unchanged (flushed per line) and keeps
# counts.tsv / failures.tsv under P (with SUFFIX before ".tsv"). No runner
# reports when a file finishes, so the finished column is "-".
# vitest: ` ✓|×|↓ <file> > <describe> > <test> <duration>` — the suite is <file>.
# jest:   `PASS|FAIL <file>[ (<time>, <N> MB heap size)]` starts a file, then `✓|✕|○ <test> (<duration>)` lines.
# node:   progon's reporter (js_node_progress.mjs), in the order tests finish: `PROGON-NODE pass|fail|skip|todo
#         <file>\t<name>[\t<hook>\t<line>]`; the suite is <file>; a todo counts as passed, as in the report;
#         `PROGON-NODE file-fail <file>` is a file that did not load (`file-pass`, a file whose entry ran: no test).
# playwright: progon's reporter (js_playwright_progress.cjs): `PROGON-PW pass|fail|skip\t<test id>\t<file>
#         [<project>]\t<name>`, one line per attempt, pass or fail against what the test expects (test.fail());
#         a later attempt of an id replaces the earlier one (a test that passed on its retry leaves the failures).
#         Playwright's own `list` lines are not read.
# PROGON_JS_RUNNER (the fragment sets it) names the runner: only its lines are read, so a test's name or output
# that looks like another runner's line counts nothing.

function writecounts(    i, s, command) {
	if (!counts_dirty)
		return
	command = publish_command(cf)
	printf "" | command
	for (i = 1; i <= ns; i++) {
		s = order[i]
		printf "%s\t%d\t%d\t%d\t-\n", s, pass[s], fail[s], skip[s] | command
	}
	counts_dirty = !published(command, cf)
}

function sh_quoted(s,    out, i) {
	out = "'"
	while ((i = index(s, "'")) > 0) {
		out = out substr(s, 1, i - 1) "'\"'\"'"
		s = substr(s, i + 1)
	}
	return out s "'"
}

# Keep the previous complete file until the new one is written and moved into place. The shell
# drains the pipe on a failed write, so awk can still consume the runner's output.
function publish_command(file,    temporary, target, move, acknowledge) {
	temporary = sh_quoted(file ".tmp")
	target = sh_quoted(file)
	move = "[ ! -d " target " ] && mv -f " temporary " " target
	acknowledge = "printf '%s\\n' " ++revision " > " sh_quoted(file ".published")
	return "{ if cat > " temporary "; then " move " && " acknowledge "; else cat >/dev/null; fi; } 2>/dev/null"
}

# Some awk implementations do not return the subprocess exit status from close().
function published(command, file,    ack, value, ok) {
	ack = file ".published"
	close(command)
	ok = (getline value < ack) > 0 && value == revision
	close(ack)
	return ok
}

function last_revision(file,    ack, value) {
	ack = file ".published"
	getline value < ack
	close(ack)
	return value + 0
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
		fname[++nf] = s "\t" name
		failures_dirty = 1
	}
	counts_dirty = 1
	publish_progress()
}

function writefailures(    i, command) {
	if (!failures_dirty)
		return
	command = publish_command(ff)
	printf "" | command
	for (i = 1; i <= nf; i++)
		if (!(i in failure_id) || state[failure_id[i]] == "fail")
			printf "%s\n", fname[i] | command
	failures_dirty = !published(command, ff)
}

# The outcome of a test that may run again (Playwright's retries, by test id): the last one counts.
function outcome(s, id, name, kind,    k, was) {
	suite(s)
	k = id
	was = ""
	if (k in state) {
		was = state[k]
		if (was == "pass") pass[s]--
		else if (was == "skip") skip[s]--
		else fail[s]--
	}
	if (kind == "skip" && was == "fail")
		kind = "fail"  # skipped on its retry: no attempt passed, its failure stays
	state[k] = kind
	if (kind == "pass") pass[s]++
	else if (kind == "skip") skip[s]++
	else {
		fail[s]++
		if (!(k in failed_before)) {
			failed_before[k] = 1
			failure_id[++nf] = k
			fname[nf] = s "\t" name
		}
	}
	counts_dirty = 1
	if (kind == "fail" || was == "fail")
		failures_dirty = 1
	publish_progress()
}

function flush_progress() {
	writecounts()
	writefailures()
	pending_events = 0
	publication_failed = counts_dirty || failures_dirty
}

# Make small runs visible immediately, then amortize each full snapshot across a
# batch of outcomes or until the next clock tick. Retry on the next outcome if
# either publication failed.
function publish_progress() {
	events_seen++
	pending_events++
	if (events_seen <= 4 || pending_events >= 32 || publication_failed)
		flush_progress()
}

BEGIN {
	cf = P "/counts" SUFFIX ".tsv"
	ff = P "/failures" SUFFIX ".tsv"
	revision = last_revision(cf)
	failure_revision = last_revision(ff)
	if (failure_revision > revision)
		revision = failure_revision
	ns = 0
	jestfile = "tests"
	runner = ENVIRON["PROGON_JS_RUNNER"]  # the runner whose lines are read; any, when unset
	counts_dirty = 1
	writecounts()
	publication_failed = counts_dirty
}

{
	if (FRAMED) {
		if ($0 == "T") {
			flush_progress()
			next
		}
		$0 = substr($0, 2)
	}
	print
	fflush()
	if (runner != "" && runner != "node" && runner != "playwright") {
		# vitest or jest: their own lines only
		if ($0 ~ /^PROGON-(NODE|PW) /)
			next
	} else if (runner == "playwright" && $0 !~ /^PROGON-PW /)
		next
	else if (runner == "node" && $0 !~ /^PROGON-NODE /)
		next
	if ($0 ~ /^PROGON-NODE file-(pass|fail) /) {
		# a file Node ran as an entry of its own: a test only when it failed (the file did not load)
		if ($0 ~ /^PROGON-NODE file-fail /)
			record(substr($0, length("PROGON-NODE file-fail ") + 1), "fail", "(file)")
		next
	}
	if ($0 ~ /^PROGON-NODE (pass|fail|skip|todo) /) {
		# the Node test runner, through progon's reporter: a todo counts as passed, as in the report; a describe that
		# failed by itself carries its hook and line after its name
		kind = substr($0, 13)
		sub(/ .*/, "", kind)
		rest = substr($0, 13 + length(kind) + 1)
		i = index(rest, "\t")
		file = substr(rest, 1, i - 1)
		name = substr(rest, i + 1)
		i = index(name, "\t")
		if (i > 0)
			name = substr(name, 1, i - 1)
		record(file, kind == "todo" ? "pass" : kind, name)
		next
	}
	if ($0 ~ /^PROGON-PW (pass|fail|skip)\t/) {
		# Playwright, through progon's reporter: one line per attempt, by test id (a later attempt replaces it)
		n = split(substr($0, 11), f, "\t")
		if (n >= 4)
			outcome(f[3], f[2], f[4], f[1])
		next
	}
	if (runner == "node" || runner == "playwright")
		next
	line = $0
	sub(/^[ \t]+/, "", line)
	if (line ~ /^(PASS|FAIL) /) {
		# the path may hold spaces; jest writes a slow file's time and --logHeapUsage's memory after it
		# (@jest/reporters, getResultHeader)
		jestfile = substr(line, 6)
		sub(/ \(([0-9.]+ m?s|[0-9]+ MB heap size|[0-9.]+ m?s, [0-9]+ MB heap size)\)$/, "", jestfile)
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

END {
	writecounts()
	writefailures()
}
