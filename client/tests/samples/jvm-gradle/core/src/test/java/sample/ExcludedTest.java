package sample;

import static org.junit.jupiter.api.Assertions.fail;

import org.junit.jupiter.api.Test;

// Excluded by the project's own filter (core/build.gradle.kts): it fails if it runs.
class ExcludedTest {
    @Test
    void excluded() {
        fail("e2e-excluded: the project's filter was not kept");
    }
}
