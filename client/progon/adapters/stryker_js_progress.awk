# Live progress filter for the StrykerJS `progress-append-only` reporter.
#
# Copies every input line to stdout unchanged (flushed per line). A line such as
# `Mutation testing 31% (elapsed: ~4m, remaining: ~10m) 97/134 tested (16 survived, 1 timed out)`
# rewrites P/mutants.tsv as `97<TAB>134<TAB>16`.

{
	print
	fflush()
	if (match($0, /[0-9]+\/[0-9]+ tested \([0-9]+ survived/)) {
		part = substr($0, RSTART, RLENGTH)
		done = substr(part, 1, index(part, "/") - 1)
		rest = substr(part, index(part, "/") + 1)
		total = substr(rest, 1, index(rest, " ") - 1)
		survived = substr(rest, index(rest, "(") + 1)
		sub(/ .*/, "", survived)
		printf "%d\t%d\t%d\n", done, total, survived > (P "/mutants.tsv")
		close(P "/mutants.tsv")
	}
}
