# Live progress of the jvm adapter: copies every line to stdout unchanged (flushed per line) and keeps counts.tsv and
# failures.tsv under P (with SUFFIX before ".tsv").
#
# Gradle: progon's init script prints one line per finished execution of a test,
#   PROGON-TEST <SUCCESS|FAILURE|SKIPPED> <task path> <round> <class> > <test name>
# The suite is the class with its task (one class name in two modules stays two suites); the name is Gradle's own
# (a method, or a method and its index). A test is its name's n-th execution in a round (two tests may share a name);
# its executions in later rounds (retries) are its attempts, and the last one is its outcome, except that only a pass
# takes back a failure (a retry skipped by an assumption leaves it): a test that failed and then passed on the retry
# is counted passed and leaves failures.tsv, which is therefore rewritten.
# Maven: Surefire and Failsafe print, for each finished test class, one line per failed test and a summary,
#   [ERROR] sample.CalcTest.addFails -- Time elapsed: 0.01 s <<< FAILURE!
#   [INFO] Tests run: 4, Failures: 1, Errors: 0, Skipped: 1, Time elapsed: 0.07 s -- in sample.CalcTest
# under the header of their execution, `--- surefire:<version>:test (<id>) @ <module> ---`. The suite is the class
# with its module; each execution counts apart and the suite shows their sum. A class summed up again in one execution
# is the rerun of its failed tests: the failures of that execution it no longer has move to passed, and its failed
# tests are the ones listed again. So Maven's counts move per class (a nested class counts in its outer one) and its
# failures per test. With a parallel reactor (-T) the lines of two modules interleave and a class may be counted under
# the other one; two modules of one artifactId (in different groups) are one suite.
#
# Counts and changes to the failure list are published every few events (one more per hundred suites or failures)
# and at the end. The failure list is replaced whole for readers polling the live files.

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

function sh_quoted(s,    out, i) {
	out = "'"
	while ((i = index(s, "'")) > 0) {
		out = out substr(s, 1, i - 1) "'\"'\"'"
		s = substr(s, i + 1)
	}
	return out s "'"
}

function writefailures(    i, k, shown) {
	if (!failures_dirty)
		return
	printf "" > ft
	for (i = 1; i <= nf; i++) {
		k = forder[i]
		if (state[k] == "fail" && !(fname[k] in shown)) {
			shown[fname[k]] = 1  # one test failing in two executions is one line
			printf "%s\n", fname[k] > ft
		}
	}
	if (close(ft) == 0 && system(publish_failures) == 0)
		failures_dirty = 0
}

# Writes the files on every few events: each rewrite costs as much as the suites and failures it holds.
function publish(changed) {
	if (changed)
		failures_dirty = 1
	events++
	if (events % (1 + int((ns + nf) / 100)) == 0 || (changed && ns + nf < 100)) {
		writecounts()
		writefailures()
	}
}

# One finished execution of a Gradle test.
function outcome(s, name, kind, occurrence,    k, was) {
	suite(s)
	k = s SUBSEP name SUBSEP occurrence
	was = ""
	if (k in state) {
		was = state[k]
		if (was == "fail" && kind == "skip")
			return  # only a pass takes back a failure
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
	publish(kind == "fail" || was == "fail")
}

function count(text, label) {
	if (!match(text, label ": [0-9]+"))
		return 0
	return substr(text, RSTART + length(label) + 2, RLENGTH - length(label) - 2) + 0
}

BEGIN {
	cf = P "/counts" SUFFIX ".tsv"
	ff = P "/failures" SUFFIX ".tsv"
	ft = ff ".tmp"
	publish_failures = "mv -f " sh_quoted(ft) " " sh_quoted(ff) " 2>/dev/null"
	failures_dirty = 1
	ns = 0
	nf = 0
	execution = 0
	printf "" > cf
	close(cf)
}

{
	print
	fflush()
	line = $0
	if (line ~ /^PROGON-TEST (SUCCESS|FAILURE|SKIPPED) [^ ]+ [^ ]+ .* > /) {
		kind = line ~ /^PROGON-TEST SUCCESS / ? "pass" : (line ~ /^PROGON-TEST SKIPPED / ? "skip" : "fail")
		sub(/^PROGON-TEST [A-Z]+ /, "", line)
		task = line
		sub(/ .*$/, "", task)
		line = substr(line, length(task) + 2)
		round = line
		sub(/ .*$/, "", round)
		sub(/^[^ ]+ /, "", line)
		i = index(line, " > ")
		s = substr(line, 1, i - 1) " (" task ")"
		name = substr(line, i + 3)
		occurrence = ++inround[s SUBSEP name SUBSEP round]  # the n-th test of this name in this round
		outcome(s, name, kind, occurrence)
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
		e = execution SUBSEP s
		bad = count(line, "Failures") + count(line, "Errors")
		ran = count(line, "Tests run")
		if (e in efail) {
			# the rerun of the class's failed tests in this execution (Spock's data-driven feature runs again with
			# its iterations): the failures of this execution it no longer has are passed now
			if (efail[e] > bad) {
				pass[s] += efail[e] - bad
				fail[s] -= efail[e] - bad
				efail[e] = bad
			}
		} else {
			skip[s] += count(line, "Skipped")
			fail[s] += bad
			pass[s] += ran - bad - count(line, "Skipped")
			efail[e] = bad
		}
		done[s] = 1
		# the failed tests listed after this summary are this execution's failures of the class now
		for (i = 1; i <= ecount[e]; i++)
			state[ekey[e, i]] = "gone"
		current = s
		currente = e
		publish(ecount[e] > 0)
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
		k = currente SUBSEP name
		if (!(k in fname)) {
			forder[++nf] = k
			fname[k] = current "\t" name
			ekey[currente, ++ecount[currente]] = k
		}
		state[k] = "fail"
		publish(1)
	}
}

END {
	writecounts()
	writefailures()
}
