# Live progress filter for `gomutants -v`.
#
# Copies every input line to stdout unchanged (flushed per line). For each
# `  [N/M] STATUS ...` line it rewrites P/mutants.tsv as `N<TAB>M<TAB>survived`,
# where survived counts LIVED results, and appends each LIVED result to
# P/survivors.tsv (`file<TAB>line<TAB><TAB>change`; gomutants prints the file's base name; a change longer than
# SHOWN is cut, the survivors being a live preview and the shell given each row as one word: see cut()).

BEGIN {
	# the rows already there, those that end (put_survivor keeps them when it rewrites the file); a last one that
	# does not, from a write that stopped half-way, is left out at the next survivor
	SHOWN = 1000
	command = "wc -l 2>/dev/null < " sh_quoted(P "/survivors.tsv")  # none yet: no error on stderr
	if ((command | getline survivors_whole) <= 0)
		survivors_whole = 0
	close(command)
	survivors_whole += 0
	while ((getline row < (P "/survivors.tsv")) > 0)
		lines++
	close(P "/survivors.tsv")
	survivors_torn = lines > survivors_whole
}

{
	print
	fflush()
	if (baseline_failed)
		next
	if ($0 ~ /^(Measuring baseline[.][.][.])?gomutants: baseline test failed(:|$)/) {
		# Keep the error as the activity while the following go test output is copied to the console log.
		baseline_failed = 1
		end = sh_quoted(P "/activity-end" SUFFIX ".txt")
		tmp = sh_quoted(P "/activity-end" SUFFIX ".tmp")
		system("(printf '%s\\n' " sh_quoted($0) " > " tmp " && mv -f " tmp " " end ") 2>/dev/null")
		next
	}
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
			if (length(change) > SHOWN)
				change = cut(change, SHOWN - 3) "..."
			n = split(loc, parts, ":")
			put_survivor(parts[1] "\t" parts[2] "\t\t" change)  # not sprintf: mawk's buffer for it is 8 KiB
		}
		put_counter((done + 0) "\t" (total + 0) "\t" (lived + 0))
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

# P/survivors.tsv gets a row appended; an append that fails may stop half-way on a full disk and leave a row without
# its end, which the next row would join. After a failed append the file is rewritten from the rows written whole
# before (`head`), then the new row, by a copy moved in (removed when it fails), until one such write succeeds: a
# survivor whose write fails is lost, not the rows before it, and a reader takes only the lines that end.
function put_survivor(row,    s, tmp, rows) {
	s = sh_quoted(P "/survivors.tsv")
	if (!survivors_torn && system("(printf '%s\\n' " sh_quoted(row) " >> " s ") 2>/dev/null") == 0) {
		survivors_whole++
		return
	}
	tmp = sh_quoted(P "/survivors.tsv.tmp")
	rows = survivors_whole > 0 ? "head -n " survivors_whole " " s " && " : ""
	if (system("( (" rows "printf '%s\\n' " sh_quoted(row) ") > " tmp " && mv -f " tmp " " s ") 2>/dev/null || " \
		"{ rm -f " tmp "; exit 1; }") == 0) {
		survivors_whole++
		survivors_torn = 0
	} else
		survivors_torn = 1
}

# The start of `s` up to `n` long, ending at an ASCII character: mawk counts bytes, and a cut inside a character
# of several (UTF-8) would leave half of it; an ASCII byte is never part of one, whether awk counts bytes or characters.
function cut(s, n) {
	while (n > 0 && substr(s, n, 1) !~ /^[\t -~]$/)
		n--
	return substr(s, 1, n)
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
