export default {
  testRunner: "vitest",
  mutate: ["src/**/*.js", "!src/**/*.test.js"],
  coverageAnalysis: "perTest",
  jsonReporter: { fileName: "reports/mutation/mutation.json" },
};
