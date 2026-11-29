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
        assertEquals(4, Calc.add(2, 2));
    }

    @Test
    void addFails() {
        assertEquals(5, Calc.add(2, 2), "e2e-add");
    }

    @Test
    @Disabled("not today")
    void skipped() {
    }

    @Test
    void flaky() throws Exception {
        // fails on its first attempt and passes on the retry: the first attempt leaves a file in the target directory
        Path attempt = Path.of("target", "flaky-attempt");
        if (Files.notExists(attempt)) {
            Files.createDirectories(attempt.getParent());
            Files.writeString(attempt, "1");
            assertEquals(1, 2, "e2e-flaky");
        }
    }

    @ParameterizedTest
    @ValueSource(ints = {1, 2})
    void positive(int value) {
        assertEquals(1, value, "e2e-param");
    }

    @Nested
    class Inner {
        @Test
        void innerFails() {
            assertEquals(3, Calc.add(1, 1), "e2e-inner");
        }
    }
}
