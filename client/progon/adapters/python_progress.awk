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

# Keep the ordinary header rules in step with the text collector. Explicit
# character ranges also work with mawk versions without POSIX character classes.
function unittest_header(desc, active,    sep, target, suffix, active_target) {
	if (desc ~ /^(setUpClass|tearDownClass|setUpModule|tearDownModule|unittest\.case\.FunctionTestCase) \([A-Za-z0-9_.]+\)$/)
		return 1
	if (desc !~ /^[A-Za-z_][A-Za-z0-9_]* \(([A-Za-z_][A-Za-z0-9_]*|<locals>)(\.([A-Za-z_][A-Za-z0-9_]*|<locals>))+\)$/)
		return 0
	sep = index(desc, " (")
	target = substr(desc, sep + 2)
	suffix = "." substr(desc, 1, sep - 1) ")"
	if (substr(target, length(target) - length(suffix) + 1) == suffix)
		return 1
	sep = index(active, " (")
	if (!sep)
		return 1
	active_target = substr(active, sep + 2)
	suffix = "." substr(active, 1, sep - 1) ")"
	sep = length(active_target) - length(suffix) + 1
	return substr(active_target, sep) != suffix || target == substr(active_target, 1, sep - 1) ")"
}

function unittest_legacy_header(desc,    sep, method, suffix) {
	sep = index(desc, " (")
	method = substr(desc, 1, sep - 1)
	if (method !~ /^[A-Za-z_][A-Za-z0-9_]*$/ || method ~ /^(setUpClass|tearDownClass|setUpModule|tearDownModule)$/)
		return 0
	suffix = "." method ")"
	return unittest_header(desc, "") && substr(desc, length(desc) - length(suffix) + 1) != suffix
}

# Whether `tail`, what follows the status word `word` on a pytest -v line, ends that line: the reason of a skip or
# an xfail in parentheses, then the progress (` [ NN%]`, ` [n/m]` or a duration, by console_output_style), each
# optional.
function pytest_tail(word, tail) {
	if (word ~ /^(SKIPPED|XFAIL|XPASS)$/ && match(tail, /^ \(.*\)/))
		tail = substr(tail, RLENGTH + 1)
	return tail ~ /^( +(\[ *[0-9]+%\]|\[ *[0-9]+\/[0-9]+\]|[0-9.]+(us|ms|s)|[0-9]+m [0-9]+s|[0-9]+h [0-9]+m))? *$/
}

# Whether `id` is a test id whose brackets pair: a name without a space, alone or with parameters in brackets that
# close only at its end.
function pytest_paired(id,    i, n, c, depth) {
	i = index(id, "[")
	if (i == 0)
		return id != "" && index(id, " ") == 0
	if (i == 1 || index(substr(id, 1, i - 1), " "))
		return 0
	n = length(id)
	depth = 0
	for (; i <= n; i++) {
		c = substr(id, i, 1)
		if (c == "[")
			depth++
		else if (c == "]" && --depth == 0)
			return i == n
	}
	return 0
}

# The test id in `shown`, what pytest shows of a test: the id alone, or (-vv, a test defined in another file) the id
# and ` <- <that file>`; "" when `shown` cannot be a whole id. Sets `paired`: whether the id's brackets pair
# (pytest_paired); a parameter's text may hold brackets that do not, and then an id is only known to end with `]`.
function pytest_id(shown,    i, off) {
	paired = 1
	if (pytest_paired(shown))
		return shown
	off = 0
	while ((i = index(substr(shown, off + 1), " <- ")) > 0) {
		off += i
		# one more arrow after it: this one is a parameter's text
		if (shown !~ /\]$/ && index(substr(shown, off + 1), " <- ") == 0 && pytest_paired(substr(shown, 1, off - 1)))
			return substr(shown, 1, off - 1)
	}
	paired = 0
	if (shown ~ /\]$/)
		return shown
	# the last `] <- `, after which the file holds no `]`
	if (match(shown, /.*\] <- /) && index(substr(shown, RLENGTH + 1), "]") == 0)
		return substr(shown, 1, RLENGTH - 4)
	return ""
}

# Reads `rest`, a pytest -v line after the first `::`: `<name> <WORD>[ (<reason>)][<progress>]`. The name is a
# test id, whose parameters may hold spaces, `::`, brackets and status words, and so may the reason, which -vv wraps
# when it is long: the line then ends inside it, without a progress. Of the status words after a whole id (pytest_id)
# the status is the first of the best kind:
#   4  the id's brackets pair and the rest of the line can follow the status
#   3  they do not pair, and the rest can follow and has a progress, so the line is not a wrapped one
#   2  they pair, and the word opens a reason that is wrapped
#   1  they do not pair, and the rest can follow (console_output_style=classic has no progress)
#   0  they do not pair, and the word opens a reason that is wrapped
# Sets `name` and `result`; returns whether the line is a test's result. Lines are pytest 9.2's
# (_pytest/terminal.py: pytest_runtest_logreport, _locationline, wrap_write).
function pytest_result(rest,    off, at, len, word, id, tail, kind, best) {
	off = 0
	best = -1
	while (best < 4 && match(substr(rest, off + 1), / (PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)/)) {
		at = off + RSTART
		len = RLENGTH
		off = at
		word = substr(rest, at + 1, len - 1)
		tail = substr(rest, at + len)
		id = at > 1 ? pytest_id(substr(rest, 1, at - 1)) : ""
		if (id == "")
			continue
		if (pytest_tail(word, tail))
			kind = paired ? 4 : (tail ~ /[^ )] *$/ ? 3 : 1)
		else if (word ~ /^(SKIPPED|XFAIL|XPASS)$/ && substr(tail, 1, 2) == " (" && rest !~ / $/)
			# a line that ends with a space is a test's id alone (written when it starts, before its result); a
			# wrapped reason does not end with one
			kind = paired ? 2 : 0
		else
			continue
		if (kind > best) {
			best = kind
			name = id
			result = word
		}
	}
	return best >= 0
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
		opened = 0
		header = ""
		joined_header = 0
		writecounts()
		next
	}
	if (index($0, "PROGON-EXIT ") == 1) {
		if (current != "") {
			done[current] = 1
			writecounts()
		}
		current = ""
		opened = 0
		header = ""
		joined_header = 0
		next
	}
	# A legacy subtest can leave its header on the same line as the next test.
	while (match($0, / \.\.\.( |$)/)) {
		desc = substr($0, 1, RSTART - 1)
		tail = substr($0, RSTART + RLENGTH)
		if (!unittest_header(desc, "") && header != "")
			desc = header
		if (!unittest_legacy_header(desc) || !match(tail, / \.\.\.( |$)/) ||
		    !unittest_header(substr(tail, 1, RSTART - 1), ""))
			break
		$0 = tail
		opened = 0
		header = ""
		joined_header = 0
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
			if (joined_header && !unittest_header(name, ""))
				name = header
		}
		opened = 0
		header = ""
		joined_header = 0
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
	active = opened ? opened_name : ""
	if (unittest_header($0, active)) {
		header = $0
		joined_header = 0
		next
	}
	if ($0 ~ /^[^ \t]/ && match($0, / \.\.\.( |$)/)) {
		# the test body wrote on the line of its name: its result comes alone on a later line
		desc = substr($0, 1, RSTART - 1)
		tail = substr($0, RSTART + RLENGTH)
		if (!unittest_header(desc, active)) {
			if (header != "")
				desc = header
			else if (opened && unittest_header(opened_name, ""))
				next
		}
		if (unittest_legacy_header(desc) && unittest_header(tail, "")) {
			opened = 0
			header = tail
			joined_header = 1
			next
		}
		opened = 1
		opened_name = desc
		header = ""
		joined_header = 0
		next
	}
	if (joined_header) {
		header = ""
		joined_header = 0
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
