package sample;

import static org.junit.jupiter.api.Assertions.assertEquals;

import java.nio.file.Files;
import java.nio.file.Path;
import org.junit.jupiter.api.Disabled;
import org.junit.jupiter.api.Nested;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;

class CalcTest {
    @Test
    void adds() {
        assertEquals(3, Calc.add(1, 2));
    }

    @Test
    void addFails() {
        assertEquals(4, Calc.add(1, 2), "one plus two");
    }

    @Test
    void dividesByZero() {
        Calc.divide(1, 0);
    }

    @Test
    @Disabled("not today")
    void disabled() {
    }

    @Test
    void flaky() throws Exception {
        // Fails on the first attempt only: the marker survives into the rerun.
        Path marker = Path.of(System.getProperty("java.io.tmpdir"), "junit-gradle-flaky");
        if (!Files.exists(marker)) {
            Files.createFile(marker);
            assertEquals(1, 2, "first attempt");
        }
    }

    @ParameterizedTest
    @ValueSource(ints = {1, 2})
    void positive(int value) {
        assertEquals(true, value > 1);
    }

    @Nested
    class Inner {
        @Test
        void innerPasses() {
            assertEquals(2, Calc.add(1, 1));
        }
    }
}
