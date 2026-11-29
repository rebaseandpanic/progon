package sample.kt

import io.kotest.assertions.withClue
import io.kotest.core.spec.style.FunSpec
import io.kotest.matchers.shouldBe

class CalcSpec : FunSpec({
    test("adds") {
        (2 + 2) shouldBe 4
    }

    test("add fails") {
        withClue("e2e-kotest") {
            (2 + 2) shouldBe 5
        }
    }

    xtest("skipped") {
    }

    context("nested") {
        test("nested fails") {
            withClue("e2e-kotest-nested") {
                (1 + 1) shouldBe 3
            }
        }
    }
})
