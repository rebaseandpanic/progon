# Live progress filter for unittest (verbose) and pytest (-v) output.
#
# Copies every input line to stdout unchanged (flushed per line) and keeps
# counts.tsv / failures.tsv under P (with SUFFIX before ".tsv"). The suite is
# the current file: `PROGON-FILE <path>` lines (written by the runner loop) for
# unittest, the part before `::` for pytest (also run by pytest-xdist). `PROGON-EXIT <code>` finishes a file.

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

# Reads `rest`, a pytest -v line after the first `::`: `<name> <WORD>[ (<reason>)][<progress>]`. The name is a
# test id, whose parameters may hold spaces, `::`, brackets and status words, so the status is the first status word
# that the rest of the line can follow; failing that (-vv wraps a long reason) the first skip or xfail word that
# opens a reason. Sets `name` and `result`; returns whether the line is a test's result.
# Lines are pytest 9.2's (_pytest/terminal.py: pytest_runtest_logreport, _locationline, wrap_write).
function pytest_result(rest,    off, at, len, word, wname, wword) {
	off = 0
	wword = ""
	while (match(substr(rest, off + 1), / (PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)/)) {
		at = off + RSTART
		len = RLENGTH
		word = substr(rest, at + 1, len - 1)
		if (at > 1 && pytest_tail(word, substr(rest, at + len))) {
			name = substr(rest, 1, at - 1)
			result = word
			return 1
		}
		if (at > 1 && wword == "" && word ~ /^(SKIPPED|XFAIL|XPASS)$/ && substr(rest, at + len, 2) == " (") {
			wname = substr(rest, 1, at - 1)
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
	# pytest's sections after the tests (failures, warnings, the short summary) repeat test ids next to any text
	if ($0 ~ /^=+ .+ =+$/ && index($0, " test session starts ") == 0)
		summary = 1
	if (summary)
		next
	if (match($0, /^\[gw[0-9]+\]( +(\[ *[0-9]+%\]|\[ *[0-9]+\/[0-9]+\]|[0-9.]+(us|ms|s)|[0-9]+m [0-9]+s|[0-9]+h [0-9]+m))? +(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS) /)) {
		# pytest-xdist: `[gwN][ <progress>] <WORD> <nodeid> `, the id after the status
		result = substr($0, 1, RLENGTH - 1)
		sub(/.* /, "", result)
		line = substr($0, RLENGTH + 1)
		sub(/ +$/, "", line)
		if ((k = index(line, "::")) <= 1)
			next
		name = substr(line, k + 2)
	} else if ((k = index($0, "::")) > 1 && pytest_result(substr($0, k + 2)))
		line = $0
	else
		next
	s = substr(line, 1, k - 1)
	suite(s)
	# as pytest's JUnit report has them, and so the run's report: an xpass passed (a strict one is FAILED),
	# an xfail skipped
	if (result == "PASSED" || result == "XPASS")
		pass[s]++
	else if (result == "SKIPPED" || result == "XFAIL")
		skip[s]++
	else
		failure(s, name)
	writecounts()
}

END {
	writecounts()
}
