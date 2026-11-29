package sample;

import org.junit.jupiter.api.Test;

// Takes a while, so that a run's live status can be read while it goes on.
class SlowTest {
    @Test
    void slow() throws InterruptedException {
        Thread.sleep(20000);
    }
}
