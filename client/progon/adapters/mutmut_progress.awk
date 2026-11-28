# Live progress filter for `mutmut run` (carriage returns already turned into newlines).
#
# Copies every input line to stdout unchanged (flushed per line). A counter
# line such as `⠸ 7/10  🎉 3 🫥 0  ⏰ 0  🤔 0  🙁 4  🔇 0  🧙 0` rewrites
# P/mutants.tsv as `7<TAB>10<TAB>4`: done/total, and 🙁 survived.

{
	print
	fflush()
	if (match($0, /[0-9]+\/[0-9]+  /)) {
		part = substr($0, RSTART, RLENGTH)
		done = substr(part, 1, index(part, "/") - 1)
		total = substr(part, index(part, "/") + 1)
		sub(/ .*/, "", total)
		survived = ""
		mark = "\360\237\231\201 "   # the survived emoji and a space
		i = index($0, mark)
		if (i > 0) {
			# length(mark), not a byte count: in a UTF-8 locale awk counts characters
			survived = substr($0, i + length(mark))
			sub(/ .*/, "", survived)
		}
		if (survived != "") {
			printf "%d\t%d\t%d\n", done, total, survived > (P "/mutants.tsv")
			close(P "/mutants.tsv")
		}
	}
}
