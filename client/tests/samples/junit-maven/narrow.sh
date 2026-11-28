# The same tests narrowed to four methods of CalcTest (no nested class): reruns are written as flakyFailure/rerunFailure.
mvn -B -ntp test -Dtest='CalcTest#adds+addFails+flaky+disabled'
