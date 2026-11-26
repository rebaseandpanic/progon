# Progress counter over a Stryker.NET trace log (`--log-to-file`).
#
# Reads the whole log and prints one line `done<TAB>total<TAB>` (survivors are
# not known before the report, so the third field is empty):
#   total — from `<N> total mutants will be tested`;
#   done  — mutant ids in finished test runs, from
#           `Test run for "1: Equality mutation, 10: Equality mutation" is "failed"`;
#           each mutant id counts once: the log repeats a mutant that is tested again
#           (a restarted worker, a retried run).

/ total mutants will be tested/ {
	line = $0
	sub(/.*\] /, "", line)
	total = line + 0
}

/Test run for "/ {
	line = $0
	sub(/.*Test run for "/, "", line)
	sub(/" is ".*/, "", line)
	n = split(line, ids, ", ")
	for (i = 1; i <= n; i++) {
		id = ids[i]
		sub(/:.*/, "", id)
		if (!(id in seen)) {
			seen[id] = 1
			done++
		}
	}
}

END {
	printf "%d\t%s\t\n", done, (total == "" ? "" : total)
}
