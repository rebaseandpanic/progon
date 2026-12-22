# Live progress filter for unittest (verbose) and pytest (-v) output.
#
# Copies every input line to stdout unchanged (flushed per line) and keeps
# counts.tsv / failures.tsv under P (with SUFFIX before ".tsv"). The suite is
# the current file: `PROGON-FILE <path>` lines (written by the runner loop) for
# unittest, the part before `::` for pytest (also run by pytest-xdist). `PROGON-EXIT <code>` finishes a file.
# PROGON_PYTHON_MODE (the fragment sets it for this filter only) is `pytest` or `unittest`: only that runner's lines are
# read, so a test's name or output that looks like the other's counts nothing.

function writecounts(    i, s) {
	for (i = 1; i <= ns; i++) {
		s = order[i]
		printf "%s\t%d\t%d\t%d\t%d\n", s, pass[s], fail[s], skip[s], (s in done) > cf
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

function failure(s, name) {
	fail[s]++
	printf "%s\t%s\n", s, name >> ff
	close(ff)
}

# Whether `tail`, what follows the status word `word` on a pytest -v line, ends that line: the reason of a skip or
# an xfail in parentheses, then the progress (` [ NN%]`, ` [n/m]` or a duration, by console_output_style), each
# optional.
function pytest_tail(word, tail) {
	if (word ~ /^(SKIPPED|XFAIL|XPASS)$/ && match(tail, /^ \(.*\)/))
		tail = substr(tail, RLENGTH + 1)
	return tail ~ /^( +(\[ *[0-9]+%\]|\[ *[0-9]+\/[0-9]+\]|[0-9.]+(us|ms|s)|[0-9]+m [0-9]+s|[0-9]+h [0-9]+m))? *$/
}

# The test id in `shown`, what pytest shows of a test: the id alone, or (-vv, a test defined in another file) the id
# and ` <- <that file>`; "" when `shown` cannot be a whole id. An id holds a space or a status word only inside the
# brackets of its parameters, so it has neither a space nor `[`, or it ends with `]`.
function pytest_id(shown,    i) {
	if (shown ~ /\]$/ || (index(shown, "[") == 0 && index(shown, " ") == 0))
		return shown
	if (index(shown, "[") == 0) {
		i = index(shown, " ")
		return substr(shown, i, 4) == " <- " ? substr(shown, 1, i - 1) : ""
	}
	# the last `] <- `, after which the file holds no `]`
	if (match(shown, /.*\] <- /) && index(substr(shown, RLENGTH + 1), "]") == 0)
		return substr(shown, 1, RLENGTH - 4)
	return ""
}

# Reads `rest`, a pytest -v line after the first `::`: `<name> <WORD>[ (<reason>)][<progress>]`. The name is a
# test id, whose parameters may hold spaces, `::`, brackets and status words, so the status is the first status word
# after a whole id (pytest_id) that the rest of the line can follow; failing that (-vv wraps a long reason) the first
# skip or xfail word after a whole id that opens a reason. Sets `name` and `result`; returns whether the line is a
# test's result. Lines are pytest 9.2's (_pytest/terminal.py: pytest_runtest_logreport, _locationline, wrap_write).
function pytest_result(rest,    off, at, len, word, id, wname, wword) {
	off = 0
	wword = ""
	while (match(substr(rest, off + 1), / (PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)/)) {
		at = off + RSTART
		len = RLENGTH
		word = substr(rest, at + 1, len - 1)
		id = at > 1 ? pytest_id(substr(rest, 1, at - 1)) : ""
		if (id != "" && pytest_tail(word, substr(rest, at + len))) {
			name = id
			result = word
			return 1
		}
		if (id != "" && wword == "" && word ~ /^(SKIPPED|XFAIL|XPASS)$/ && substr(rest, at + len, 2) == " (") {
			wname = id
			wword = word
		}
		off = at
	}
	# a line that ends with a space is a test's id alone (written when it starts, before its result); a wrapped
	# reason does not end with one
	if (wword == "" || rest ~ / $/)
		return 0
	name = wname
	result = wword
	return 1
}

BEGIN {
	mode = ENVIRON["PROGON_PYTHON_MODE"]
	summary = 0
	cf = P "/counts" SUFFIX ".tsv"
	ff = P "/failures" SUFFIX ".tsv"
	ns = 0
	current = ""
	printf "" > cf
	close(cf)
}

{
	print
	fflush()
	# forced colour (--color=yes, FORCE_COLOR) stands between the words of a result: read the line without it
	if (index($0, "\033["))
		gsub(/\033\[[0-9;]*m/, "")
}

mode == "unittest" {
	if (index($0, "PROGON-FILE ") == 1) {
		current = substr($0, 13)
		sub(/^\.\//, "", current)
		suite(current)
		writecounts()
		next
	}
	if (index($0, "PROGON-EXIT ") == 1) {
		if (current != "") {
			done[current] = 1
			writecounts()
		}
		current = ""
		next
	}
	isbare = (opened && $0 ~ /^(ok|FAIL|ERROR|skipped.*|expected failure|unexpected success)$/)
	if (isbare || match($0, / \.\.\. (ok|FAIL|ERROR|skipped.*|expected failure|unexpected success)$/)) {
		s = current == "" ? "tests" : current
		suite(s)
		if (isbare) {
			result = $0
			name = opened_name
		} else {
			result = substr($0, RSTART + 5)
			name = substr($0, 1, RSTART - 1)
		}
		opened = 0
		sub(/^[ \t]+/, "", name)
		if (result == "ok" || result == "expected failure")
			pass[s]++
		else if (index(result, "skipped") == 1)
			skip[s]++
		else
			failure(s, name)
		writecounts()
		next
	}
	if (match($0, /^[^ ].* \.\.\. /)) {
		# the test body wrote on the line of its name: its result comes alone on a later line
		opened = 1
		opened_name = substr($0, 1, RLENGTH - 5)
	}
}

mode == "pytest" {
	# pytest's sections after the tests repeat test ids next to any text (_pytest/terminal.py, runner.py)
	if ($0 ~ /^=+ (ERRORS|FAILURES|XFAILURES|PASSES|XPASSES|warnings summary( \(final\))?|short test summary info|slowest( [0-9]+)? durations) =+$/)
		summary = 1
	if (summary)
		next
	if (match($0, /^\[gw[0-9]+\]( +(\[ *[0-9]+%\]|\[ *[0-9]+\/[0-9]+\]|[0-9.]+(us|ms|s)|[0-9]+m [0-9]+s|[0-9]+h [0-9]+m))? +(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS) /)) {
		# pytest-xdist: `[gwN][ <progress>] <WORD> <nodeid> `, the id after the status
		result = substr($0, 1, RLENGTH - 1)
		sub(/.* /, "", result)
		worker = substr($0, 1, index($0, "]"))
		line = substr($0, RLENGTH + 1)
		sub(/ +$/, "", line)
		if ((k = index(line, "::")) <= 1)
			next
		name = pytest_id(substr(line, k + 2))
		if (name == "")
			name = substr(line, k + 2)
	} else if ((k = index($0, "::")) > 1 && pytest_result(substr($0, k + 2))) {
		line = $0
		worker = ""
	} else
		next
	s = substr(line, 1, k - 1)
	suite(s)
	# as pytest's JUnit report has them, and so the run's report: an xpass passed (a strict one is FAILED),
	# an xfail skipped. A test has a second line when its teardown skips or errs: that is the same test, except an
	# error after a failed body, which is a test of its own (junitxml.py). Each xdist worker's test is its own
	# (--dist each). `last` is what the test is counted as: passed, skipped, failed (its body) or error.
	key = worker SUBSEP s SUBSEP name
	was = (key in last) ? last[key] : ""
	if (result == "PASSED" || result == "XPASS") {
		pass[s]++
		last[key] = "passed"
	} else if (result == "FAILED") {
		failure(s, name)
		last[key] = "failed"
	} else if (result == "ERROR") {
		if (was == "passed")
			pass[s]--
		else if (was == "skipped")
			skip[s]--
		if (was != "error")
			failure(s, name)
		last[key] = "error"
	} else if (was == "" || was == "passed") {
		if (was == "passed")
			pass[s]--
		skip[s]++
		last[key] = "skipped"
	}
	writecounts()
}

END {
	writecounts()
}
