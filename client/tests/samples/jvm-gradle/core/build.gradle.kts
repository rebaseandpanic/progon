plugins {
    java
    id("org.gradle.test-retry") version "1.6.6"
}

repositories { mavenCentral() }

dependencies {
    testImplementation(platform("org.junit:junit-bom:6.1.3"))
    testImplementation("org.junit.jupiter:junit-jupiter")
    testImplementation("org.junit.jupiter:junit-jupiter-params")
    testRuntimeOnly("org.junit.platform:junit-platform-launcher")
}

tasks.test {
    useJUnitPlatform()
    retry { maxRetries.set(1) }
    // The project's own test configuration, which progon's init script must leave as it is.
    filter { excludeTestsMatching("*ExcludedTest") }
    systemProperty("sample.mode", "e2e")
}
