package sample;

import static org.junit.jupiter.api.Assertions.assertEquals;

import org.junit.jupiter.api.Test;

// An integration test: Failsafe runs it (a goal that reaches verify), Surefire does not.
class CalcIT {
    @Test
    void integrates() {
        assertEquals(4, Calc.add(2, 2));
    }

    @Test
    void integrationFails() {
        assertEquals(5, Calc.add(2, 2), "e2e-it");
    }
}
