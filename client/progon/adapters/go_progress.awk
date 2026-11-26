# Live progress filter for `go test -json`.
#
# Copies every input line to stdout unchanged (flushed per line) and keeps two
# files up to date under directory P (set with -v P=...; -v SUFFIX=... is
# inserted before ".tsv", e.g. "-baseline"):
#   counts.tsv    rewritten on every finished test: package, passed, failed, skipped, finished(0/1)
#   failures.tsv  appended at once when a test fails: package, test
# Counting matches progon's model: a test with subtests counts only when it
# failed while none of its subtests failed. Field extraction is deliberately
# simple; the final result is parsed from the full JSON stream, not from here.

function field(name,    re, s) {
	re = "\"" name "\":\"[^\"]*\""
	if (match($0, re)) {
		s = substr($0, RSTART + length(name) + 4, RLENGTH - length(name) - 5)
		return s
	}
	return ""
}

function lastslash(s,    i, j) {
	j = 0
	while ((i = index(substr(s, j + 1), "/")) > 0)
		j += i
	return j
}

function writecounts(    i, p) {
	for (i = 1; i <= np; i++) {
		p = order[i]
		printf "%s\t%d\t%d\t%d\t%d\n", p, pass[p], fail[p], skip[p], (p in done) > cf
	}
	close(cf)
}

function failure(pkg, test) {
	printf "%s\t%s\n", pkg, test >> ff
	close(ff)
}

BEGIN {
	cf = P "/counts" SUFFIX ".tsv"
	ff = P "/failures" SUFFIX ".tsv"
	np = 0
	printf "" > cf
	close(cf)
}

{
	print
	fflush()
	action = field("Action")
	if (action != "pass" && action != "fail" && action != "skip")
		next
	pkg = field("Package")
	test = field("Test")
	if (!(pkg in seen)) {
		seen[pkg] = 1
		order[++np] = pkg
		pass[pkg] = 0
		fail[pkg] = 0
		skip[pkg] = 0
	}
	if (test == "") {
		done[pkg] = 1
		if (action == "fail" && !(pkg in pkgfailed)) {
			fail[pkg]++
			failure(pkg, "(package)")
		}
		writecounts()
		next
	}
	t = test
	while ((i = lastslash(t)) > 0) {
		t = substr(t, 1, i - 1)
		haschild[pkg SUBSEP t] = 1
		if (action == "fail")
			childfail[pkg SUBSEP t] = 1
	}
	key = pkg SUBSEP test
	counted = 1
	if (key in haschild)
		counted = (action == "fail" && !(key in childfail))
	if (counted) {
		if (action == "pass")
			pass[pkg]++
		else if (action == "skip")
			skip[pkg]++
		else {
			fail[pkg]++
			pkgfailed[pkg] = 1
			failure(pkg, test)
		}
	}
	writecounts()
}
