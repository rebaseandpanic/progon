const add = (a, b) => a + b;

describe("add", () => {
  test("adds", () => {
    expect(add(1, 2)).toBe(3);
  });

  test("is wrong on purpose", () => {
    expect(add(2, 2)).toBe(5);
  });

  test.skip("is skipped", () => {});
});
