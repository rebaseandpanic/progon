# Live progress filter for unittest (verbose) and pytest (-v) output.
#
# Copies every input line to stdout unchanged (flushed per line) and keeps
# counts.tsv / failures.tsv under P (with SUFFIX before ".tsv"). The suite is
# the current file: `PROGON-FILE <path>` lines (written by the runner loop) for
# unittest, the part before `::` for pytest. `PROGON-EXIT <code>` finishes a file.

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

BEGIN {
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
	if (match($0, /::[^ ]* (PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)( |$)/)) {
		line = $0
		s = substr(line, 1, index(line, "::") - 1)
		suite(s)
		rest = substr(line, index(line, "::") + 2)
		name = substr(rest, 1, index(rest, " ") - 1)
		result = substr(rest, index(rest, " ") + 1)
		sub(/ .*/, "", result)
		if (result == "PASSED" || result == "XFAIL")
			pass[s]++
		else if (result == "SKIPPED")
			skip[s]++
		else
			failure(s, name)
		writecounts()
	}
}

END {
	writecounts()
}
