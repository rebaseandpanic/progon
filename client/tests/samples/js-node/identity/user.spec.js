import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";

// os.userInfo() reads the user's passwd entry: it throws (uv_os_get_passwd ENOENT) when the run's uid has none
test("the run's user has a passwd entry", () => {
  const user = os.userInfo();
  assert.equal(user.uid, process.getuid());
  assert.ok(user.username.length > 0);
});

// `id -gn` names the group from /etc/group; without an entry it prints the number and fails
test("the run's group has a group entry", () => {
  const name = execFileSync("id", ["-gn"], { encoding: "utf8" }).trim();
  assert.match(name, /^[^0-9]/);
});

// the files added to stay root's and the run's user cannot write them
test("the account files are root's and not the run's to write", () => {
  for (const file of ["/etc/passwd", "/etc/group"]) {
    assert.equal(fs.statSync(file).uid, 0, file);
    assert.throws(() => fs.accessSync(file, fs.constants.W_OK), file);
  }
});
