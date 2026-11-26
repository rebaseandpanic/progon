# Live progress filter for `dotnet test --logger "console;verbosity=normal"` (VSTest)
# and for `dotnet test --output Detailed` on Microsoft.Testing.Platform.
#
# Copies every input line to stdout unchanged (flushed per line) and keeps
# counts.tsv / failures.tsv under P (with SUFFIX before ".tsv"), like the Go
# filter. A VSTest result line is `  Passed|Failed|Skipped <full test name> [<duration>]`;
# an MTP one is `passed|failed <full test name> (<duration>)` or `skipped <full test name>`
# at the start of the line. The suite is the name without its arguments and its
# last dotted part (namespace and class). Test runs are marked finished at the end of input.

function writecounts(finished,    i, s) {
	for (i = 1; i <= ns; i++) {
		s = order[i]
		printf "%s\t%d\t%d\t%d\t%s\n", s, pass[s], fail[s], skip[s], finished > cf
	}
	close(cf)
}

function suiteof(name,    base, i, j) {
	base = name
	i = index(base, "(")
	if (i > 0)
		base = substr(base, 1, i - 1)
	j = 0
	while ((i = index(substr(base, j + 1), ".")) > 0)
		j += i
	if (j > 1)
		return substr(base, 1, j - 1)
	return "tests"
}

BEGIN {
	cf = P "/counts" SUFFIX ".tsv"
	ff = P "/failures" SUFFIX ".tsv"
	ns = 0
	printf "" > cf
	close(cf)
}

{
	print
	fflush()
	if (match($0, /^[ \t]+(Passed|Failed|Skipped) .* \[[^]]*\][ \t]*$/)) {
		line = $0
		sub(/^[ \t]+/, "", line)
		result = substr(line, 1, index(line, " ") - 1)
		name = substr(line, index(line, " ") + 1)
		sub(/ \[[^]]*\][ \t]*$/, "", name)
	} else if (match($0, /^(passed|failed) .* \(([0-9]+[a-z]+ ?)+\)$/) || match($0, /^skipped [^ ]/)) {
		result = substr($0, 1, index($0, " ") - 1)
		result = toupper(substr(result, 1, 1)) substr(result, 2)
		name = substr($0, index($0, " ") + 1)
		sub(/ \(([0-9]+[a-z]+ ?)+\)$/, "", name)
	} else
		next
	s = suiteof(name)
	if (!(s in seen)) {
		seen[s] = 1
		order[++ns] = s
		pass[s] = 0
		fail[s] = 0
		skip[s] = 0
	}
	if (result == "Passed")
		pass[s]++
	else if (result == "Skipped")
		skip[s]++
	else {
		fail[s]++
		short = name
		if (index(short, s ".") == 1)
			short = substr(short, length(s) + 2)
		printf "%s\t%s\n", s, short >> ff
		close(ff)
	}
	writecounts("-")
}

END {
	writecounts(1)
}
