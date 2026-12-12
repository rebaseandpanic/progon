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
			put_survivor(sprintf("%s\t%s\t\t%s", parts[1], parts[2], change))
		}
		put_counter(sprintf("%d\t%d\t%d", done, total, lived))
	}
}

# P/mutants.tsv is replaced whole, never rewritten in place: on a full disk (ENOSPC) the copy's write fails, it does not
# read back as written, and the counter written before stays. The shell writes it, not awk: awk stops on a write that
# fails (mawk), and the filter stopped would take the tool's output pipe with it.
function put_counter(text,    tmp) {
	if (text == counter_written)
		return  # unchanged: no shell started for a line that changes nothing
	tmp = sh_quoted(P "/mutants.tsv.tmp")
	if (system("(printf '%s\\n' " sh_quoted(text) " > " tmp ") 2>/dev/null && [ \"$(cat " tmp " 2>/dev/null)\" = " \
		sh_quoted(text) " ] && mv -f " tmp " " sh_quoted(P "/mutants.tsv")) == 0)
		counter_written = text  # a write that failed is tried again with the next line
}

# P/survivors.tsv is replaced whole too (its rows and the new one, written to a copy, then moved in): an append that
# fails half-way on a full disk would leave a row without its end, and the next row would join it. A survivor whose
# write fails is lost, not the rows before it.
function put_survivor(row,    s, tmp) {
	s = sh_quoted(P "/survivors.tsv")
	tmp = sh_quoted(P "/survivors.tsv.tmp")
	system("(if [ -e " s " ]; then cat " s "; fi && printf '%s\\n' " sh_quoted(row) ") > " tmp " 2>/dev/null && mv -f " \
		tmp " " s)
}

# `s` as one word of sh, in single quotes (a quote inside as '"'"').
function sh_quoted(s,    out, i) {
	out = "'"
	while ((i = index(s, "'")) > 0) {
		out = out substr(s, 1, i - 1) "'\"'\"'"
		s = substr(s, i + 1)
	}
	return out s "'"
}
