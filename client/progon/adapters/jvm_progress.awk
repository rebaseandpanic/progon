# Live progress of the jvm adapter: copies every line to stdout unchanged (flushed per line) and keeps counts.tsv and
# failures.tsv under P (with SUFFIX before ".tsv").
#
# Gradle: progon's init script prints one line per finished execution of a test,
#   PROGON-TEST <SUCCESS|FAILURE|SKIPPED> <task path> <class> > <test name>
# The suite is the class with its task (one class name in two modules stays two suites). A retried test's last
# execution is its outcome: a test that failed and then passed on the retry is counted passed and leaves failures.tsv,
# which is therefore rewritten.
# Maven: Surefire and Failsafe print, for each finished test class, one line per failed test and a summary,
#   [ERROR] sample.CalcTest.addFails -- Time elapsed: 0.01 s <<< FAILURE!
#   [INFO] Tests run: 4, Failures: 1, Errors: 0, Skipped: 1, Time elapsed: 0.07 s -- in sample.CalcTest
# under the header of their execution, `--- surefire:<version>:test (<id>) @ <module> ---`. The suite is the class
# with its module. A class summed up again in one execution is the rerun of its failed tests: the failures it no
# longer has move to passed, and its failed tests are the ones listed again. So Maven's counts move per class (a nested
# class counts in its outer one) and its failures per test; with a parallel reactor (-T) the lines of two modules
# interleave and a class may be counted under the other one.

function suite(s) {
	if (!(s in seen)) {
		seen[s] = 1
		order[++ns] = s
		pass[s] = 0
		fail[s] = 0
		skip[s] = 0
	}
}

function writecounts(    i, s) {
	for (i = 1; i <= ns; i++) {
		s = order[i]
		printf "%s\t%d\t%d\t%d\t%s\n", s, pass[s], fail[s], skip[s], (s in done) ? 1 : "-" > cf
	}
	close(cf)
}

function writefailures(    i, k) {
	printf "" > ff
	for (i = 1; i <= nf; i++) {
		k = forder[i]
		if (state[k] == "fail")
			printf "%s\n", fname[k] > ff
	}
	close(ff)
}

# One finished execution of a Gradle test. The files are rewritten whole, so with many suites the counts are written
# every few tests (one more per hundred suites) and at the end; a change of the failures is written at once.
function outcome(s, name, kind,    k, was) {
	suite(s)
	k = s SUBSEP name
	was = ""
	if (k in state) {
		was = state[k]
		if (was == "pass") pass[s]--
		else if (was == "skip") skip[s]--
		else fail[s]--
	}
	state[k] = kind
	if (kind == "pass") pass[s]++
	else if (kind == "skip") skip[s]++
	else {
		fail[s]++
		if (!(k in fname)) {
			forder[++nf] = k
			fname[k] = s "\t" name
		}
	}
	events++
	if (kind == "fail" || was == "fail" || events % (1 + int(ns / 100)) == 0)
		writecounts()
	if (kind == "fail" || was == "fail")
		writefailures()
}

function count(text, label) {
	if (!match(text, label ": [0-9]+"))
		return 0
	return substr(text, RSTART + length(label) + 2, RLENGTH - length(label) - 2) + 0
}

BEGIN {
	cf = P "/counts" SUFFIX ".tsv"
	ff = P "/failures" SUFFIX ".tsv"
	ns = 0
	nf = 0
	printf "" > cf
	close(cf)
}

{
	print
	fflush()
	line = $0
	if (line ~ /^PROGON-TEST (SUCCESS|FAILURE|SKIPPED) [^ ]+ .* > /) {
		kind = line ~ /^PROGON-TEST SUCCESS / ? "pass" : (line ~ /^PROGON-TEST SKIPPED / ? "skip" : "fail")
		sub(/^PROGON-TEST [A-Z]+ /, "", line)
		task = line
		sub(/ .*$/, "", task)
		line = substr(line, length(task) + 2)
		i = index(line, " > ")
		outcome(substr(line, 1, i - 1) " (" task ")", substr(line, i + 3), kind)
		next
	}
	if (line ~ /^\[INFO\] --- (surefire|failsafe):[^ ]+ \([^)]*\) @ [^ ]+ ---$/) {
		module = line
		sub(/ ---$/, "", module)
		sub(/.* @ /, "", module)
		execution++
		next
	}
	sub(/^\[[A-Z]+\] /, "", line)
	if (line ~ /^Tests run: [0-9]+, Failures: [0-9]+, Errors: [0-9]+, Skipped: [0-9]+.* -- in /) {
		cls = line
		sub(/.* -- in /, "", cls)
		s = module == "" ? cls : cls " (" module ")"
		suite(s)
		bad = count(line, "Failures") + count(line, "Errors")
		ran = count(line, "Tests run")
		if (summed[s] == execution) {
			# the rerun of the class's failed tests (Spock's data-driven feature runs again with its iterations):
			# the failures it no longer has are passed now
			if (fail[s] > bad) {
				pass[s] += fail[s] - bad
				fail[s] = bad
			}
		} else {
			skip[s] += count(line, "Skipped")
			fail[s] += bad
			pass[s] += ran - bad - count(line, "Skipped")
		}
		summed[s] = execution
		done[s] = 1
		# the failed tests listed after this summary are the class's failures now
		for (i = 1; i <= nf; i++)
			if (fsuite[forder[i]] == s)
				state[forder[i]] = "gone"
		current = s
		writecounts()
		writefailures()
		next
	}
	if (line ~ / -- Time elapsed: .* <<< (FAILURE|ERROR)!$/ && current != "") {
		name = line
		sub(/ -- Time elapsed: .*$/, "", name)
		# the method is what comes after the class name the summary gave (a Spock feature name has spaces)
		cls = current
		sub(/ \([^)]*\)$/, "", cls)
		if (index(name, cls ".") == 1)
			name = substr(name, length(cls) + 2)
		k = current SUBSEP name
		if (!(k in fname)) {
			forder[++nf] = k
			fname[k] = current "\t" name
			fsuite[k] = current
		}
		state[k] = "fail"
		writefailures()
	}
}

END {
	writecounts()
}
