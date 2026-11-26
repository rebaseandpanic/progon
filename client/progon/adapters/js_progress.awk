# Live progress filter for vitest `--reporter=verbose` and jest `--verbose`.
#
# Copies every input line to stdout unchanged (flushed per line) and keeps
# counts.tsv / failures.tsv under P (with SUFFIX before ".tsv"). Neither runner
# reports when a file finishes, so the finished column is "-".
# vitest: ` ✓|×|↓ <file> > <describe> > <test> <duration>` — the suite is <file>.
# jest:   `PASS|FAIL <file>` starts a file, then `✓|✕|○ <test> (<duration>)` lines.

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
	line = $0
	sub(/^[ \t]+/, "", line)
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
