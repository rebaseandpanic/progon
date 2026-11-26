# Live progress filter for `gomutants -v`.
#
# Copies every input line to stdout unchanged (flushed per line). For each
# `  [N/M] STATUS ...` line it rewrites P/mutants.tsv as `N<TAB>M<TAB>survived`,
# where survived counts LIVED results, and appends each LIVED result to
# P/survivors.tsv (`file<TAB>line<TAB><TAB>change`; gomutants prints the file's base name).

{
	print
	fflush()
	if (match($0, /^[ \t]*\[[0-9]+\/[0-9]+\] [A-Z]/)) {
		line = $0
		sub(/^[ \t]*\[/, "", line)
		done = substr(line, 1, index(line, "/") - 1)
		rest = substr(line, index(line, "/") + 1)
		total = substr(rest, 1, index(rest, "]") - 1)
		status = substr(rest, index(rest, "]") + 2)
		if (index(status, "LIVED") == 1) {
			lived++
			# `LIVED calc.go:5:7 < → <= (276ms)`: location, then the change; multi-line changes keep their first line.
			rest = substr(status, 7)
			loc = substr(rest, 1, index(rest, " ") - 1)
			change = substr(rest, index(rest, " ") + 1)
			sub(/ \([^()]*\)$/, "", change)
			n = split(loc, parts, ":")
			printf "%s\t%s\t\t%s\n", parts[1], parts[2], change >> (P "/survivors.tsv")
			close(P "/survivors.tsv")
		}
		printf "%d\t%d\t%d\n", done, total, lived > (P "/mutants.tsv")
		close(P "/mutants.tsv")
	}
}
