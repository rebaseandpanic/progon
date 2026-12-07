import { test } from "node:test";
import assert from "node:assert/strict";
import os from "node:os";

// os.userInfo() reads the user's passwd entry: it throws (uv_os_get_passwd ENOENT) when the run's uid has none
test("the run's user has a passwd entry", () => {
  const user = os.userInfo();
  assert.equal(user.uid, process.getuid());
  assert.ok(user.username.length > 0);
});
