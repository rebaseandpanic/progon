# Live progress filter for a Robot Framework run with progon's listener (robot_listener.py).
#
# Copies every input line to stdout unchanged (flushed per line) and keeps
# counts.tsv / failures.tsv under P (with SUFFIX before ".tsv"). The listener
# writes, tab-separated, `PROGON-ROBOT-TEST <status> <suite> <test>` per test
# (PASS, FAIL, SKIP, NOT RUN) and `PROGON-ROBOT-SUITE <suite>` when a suite ends.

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

BEGIN {
	FS = "\t"
	cf = P "/counts" SUFFIX ".tsv"
	ff = P "/failures" SUFFIX ".tsv"
	ns = 0
	printf "" > cf
	close(cf)
}

{
	print
	fflush()
}

$1 == "PROGON-ROBOT-TEST" && NF >= 4 {
	s = $3
	suite(s)
	if ($2 == "PASS") pass[s]++
	else if ($2 == "FAIL") {
		fail[s]++
		printf "%s\t%s\n", s, $4 >> ff
		close(ff)
	} else skip[s]++
	writecounts()
}

$1 == "PROGON-ROBOT-SUITE" && NF >= 2 {
	suite($2)
	done[$2] = 1
	writecounts()
}
