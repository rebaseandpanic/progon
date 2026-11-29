package sample.deep;

import static org.junit.jupiter.api.Assertions.assertEquals;

import org.junit.jupiter.api.Test;

// A module two directories down (libs/deep): its report is collected and its failure placed in its file.
class DeepTest {
    @Test
    void deepPasses() {
        assertEquals(2, 1 + 1);
    }

    @Test
    void deepFails() {
        assertEquals(3, 1 + 1, "e2e-deep");
    }
}
