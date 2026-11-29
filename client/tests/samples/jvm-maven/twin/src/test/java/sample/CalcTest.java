package sample;

import static org.junit.jupiter.api.Assertions.assertTrue;

import org.junit.jupiter.api.Test;

// The same class name as core's CalcTest, in another module: its failures are placed in this module's file, and
// its adds() fails, so a run narrowed to core's adds() that ran this one too would not be green.
class CalcTest {
    @Test
    void adds() {
        assertTrue(false, "e2e-twin-adds");
    }

    @Test
    void twinFails() {
        assertTrue(false, "e2e-twin");
    }
}
