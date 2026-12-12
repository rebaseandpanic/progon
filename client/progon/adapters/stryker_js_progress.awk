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
		put_counter(sprintf("%d\t%d\t%d", done, total, survived))
	}
}

# P/mutants.tsv is replaced whole, never rewritten in place: on a full disk (ENOSPC) the copy's write fails, it does not
# read back as written, and the counter written before stays. The shell writes it, not awk: awk stops on a write that
# fails (mawk), and the filter stopped would take the tool's output pipe with it.
function put_counter(text,    tmp) {
	if (text == counter_written)
		return  # unchanged: no shell started for a line that changes nothing
	tmp = sh_quoted(P "/mutants.tsv.tmp")
	# a copy that failed is removed: on a full disk it holds blocks the next write needs
	if (system("(printf '%s\\n' " sh_quoted(text) " > " tmp ") 2>/dev/null && [ \"$(cat " tmp " 2>/dev/null)\" = " \
		sh_quoted(text) " ] && mv -f " tmp " " sh_quoted(P "/mutants.tsv") " || { rm -f " tmp "; exit 1; }") == 0)
		counter_written = text  # a write that failed is tried again with the next line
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
