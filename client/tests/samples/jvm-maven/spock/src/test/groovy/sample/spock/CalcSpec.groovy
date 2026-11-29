package sample.spock

import spock.lang.Ignore
import spock.lang.Specification

class CalcSpec extends Specification {
    def "adds two numbers"() {
        expect:
        2 + 2 == 4
    }

    def "add fails"() {
        expect:
        assert 2 + 2 == 5, "e2e-spock"
    }

    @Ignore("not this week")
    def "skipped"() {
        expect:
        true
    }

    def "doubles #value"() {
        expect:
        assert value * 2 == 4, "e2e-spock-where"

        where:
        value << [2, 3]
    }
}
