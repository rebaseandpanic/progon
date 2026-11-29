package sample.app;

import static org.junit.jupiter.api.Assertions.assertEquals;

import org.junit.jupiter.api.Test;
import sample.Calc;

// A module that needs core's main code: passes.
class AppTest {
    @Test
    void usesCore() {
        assertEquals(3, Calc.add(1, 2));
    }
}
