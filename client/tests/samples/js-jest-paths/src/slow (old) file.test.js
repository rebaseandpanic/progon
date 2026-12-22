// Slower than slowTestThreshold (package.json): jest writes the file's time after its path.
test("waits", async () => {
  await new Promise((resolve) => setTimeout(resolve, 1500));
});
