// A multi-module Gradle build: core (JUnit Jupiter, Java), twin (a test class of the same name as core's, another
// module), libs/deep (a module two directories down), kt (Kotest, Kotlin).
rootProject.name = "jvm-gradle"
include("core", "twin", "libs:deep", "kt")
