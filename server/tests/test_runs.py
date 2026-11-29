"""The run: upload safety, secret, hardened start, wait, live, stop and results (protocol §3)."""

import base64
import io
import json
import os
import resource
import stat
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from progon_server import runs, store
from tests.support import IMAGE_PATH, SERVER_TOML, Site, force_remove, make_tar

MIB = 1024 * 1024


def option_values(arguments, flag):
    return [arguments[i + 1] for i, value in enumerate(arguments[:-1]) if value == flag]


class UploadTest(unittest.TestCase):
    def setUp(self):
        self.site = Site(self)
        self.grant = self.site.grant(disk="1")
        self.workdir = self.site.root / "runs" / self.grant["grant_id"]

    def upload(self, archive):
        return self.site.call("upload", *self.site.cred(self.grant), stdin=archive)

    def test_sources_land_in_repo_with_run_directories_created(self):
        archive = make_tar([("src", "dir", None), ("src/main.py", "file", b"print(1)\n"),
                            ("run.sh", "exec", b"#!/bin/sh\n"), ("src/link.py", "symlink", "main.py")])
        code, document, _ = self.upload(archive)
        self.assertEqual(code, 0)
        self.assertEqual(document, {"ok": True, "files": 2, "bytes": 19})
        self.assertEqual((self.workdir / "repo" / "src" / "main.py").read_bytes(), b"print(1)\n")
        self.assertTrue(os.access(self.workdir / "repo" / "run.sh", os.X_OK))
        self.assertEqual(os.readlink(self.workdir / "repo" / "src" / "link.py"), "main.py")
        for name in ("results", "home"):
            self.assertTrue((self.workdir / name).is_dir())

    def test_second_upload_replaces_the_sources(self):
        self.upload(make_tar([("old.txt", "file", b"old")]))
        self.upload(make_tar([("new.txt", "file", b"new")]))
        self.assertEqual(sorted(os.listdir(self.workdir / "repo")), ["new.txt"])

    def test_unsafe_archives_are_refused_and_leave_nothing_behind(self):
        cases = {
            "parent": [("../escape.txt", "file", b"x")],
            "absolute": [("/etc/escape.txt", "file", b"x")],
            "symlink out": [("out", "symlink", "../../outside")],
            "absolute symlink": [("out", "symlink", "/etc/passwd")],
            "hard link": [("a.txt", "file", b"a"), ("b.txt", "hardlink", "a.txt")],
            "fifo": [("pipe", "fifo", None)],
            "through a symlink": [("dir", "symlink", "."), ("dir/file.txt", "file", b"x")],
        }
        for name, entries in cases.items():
            with self.subTest(case=name):
                code, document, _ = self.upload(make_tar(entries))
                self.assertEqual((code, document["error"]["code"]), (2, "unsafe_archive"))
                leftovers = [n for n in os.listdir(self.workdir) if n.startswith(".upload-")]
                self.assertEqual(leftovers, [])
                self.assertEqual(os.listdir(store.uploads_dir(self.site.root, self.grant["grant_id"])), [])
                self.assertFalse((self.workdir / "repo").exists())
        self.assertFalse((self.site.root / "runs" / "escape.txt").exists())

    def test_a_chain_of_links_out_of_the_sources_is_refused_in_either_order_and_not_published(self):
        # sub/b -> .. and sub/a -> b/../../outside.txt: each inside by its text, sub/a outside through sub/b
        chain = [("sub", "dir", None), ("sub/b", "symlink", ".."), ("sub/a", "symlink", "b/../../outside.txt")]
        self.upload(make_tar([("kept.txt", "file", b"the sources before")]))
        for entries in (chain, [chain[0], chain[2], chain[1]]):
            with self.subTest(first=entries[1][0]):
                code, document, _ = self.upload(make_tar(entries))
                self.assertEqual((code, document["error"]["code"]), (2, "unsafe_archive"))
                self.assertEqual(document["error"]["details"]["entry"], "sub/a")
                self.assertEqual(sorted(os.listdir(self.workdir / "repo")), ["kept.txt"])  # the earlier ones stay
                self.assertEqual(os.listdir(store.uploads_dir(self.site.root, self.grant["grant_id"])), [])
        # a chain that stays inside is taken
        code, _, _ = self.upload(make_tar([("sub", "dir", None), ("sub/b", "symlink", ".."),
                                           ("sub/x.txt", "file", b"x"), ("sub/a", "symlink", "b/sub/x.txt")]))
        self.assertEqual(code, 0)
        self.assertEqual((self.workdir / "repo" / "sub" / "a").read_bytes(), b"x")

    def test_a_link_met_again_after_a_missing_component_and_dotdot_is_followed(self):
        for via in ("missing", "file"):
            with self.subTest(via=via):
                entries = [("sub", "dir", None), ("sub/file", "file", b"f"), ("sub/up", "symlink", ".."),
                           ("escape", "symlink", "sub/%s/../up/../outside.txt" % via)]
                code, document, _ = self.upload(make_tar(entries))
                self.assertEqual((code, document["error"]["code"]), (2, "unsafe_archive"))
                self.assertEqual(document["error"]["details"]["entry"], "escape")
                self.assertFalse((self.workdir / "repo").exists())

    def test_the_links_of_a_tree_deeper_than_the_recursion_limit_and_path_max_are_checked(self):
        # the check walks without recursion and reads by descriptors: a depth Python's limit and PATH_MAX allow not
        from progon_server.errors import ProgonError
        from tests.test_release import DEEP, make_deep_tree, remove_deep_tree
        top = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: remove_deep_tree(top))
        make_deep_tree(top)
        fd = os.open(top, os.O_RDONLY | os.O_DIRECTORY)
        for _ in range(DEEP):
            child = os.open("dd", os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        try:
            os.symlink("leaf", "inside", dir_fd=fd)
            os.symlink("../" * 1000, "up", dir_fd=fd)  # inside: 1000 of the 1500 levels up
            runs._check_links(top)  # no RecursionError, no ENAMETOOLONG
            # out through up: its 501 more `..` climb above the top (each text under PATH_MAX)
            os.symlink("up/" + "../" * (DEEP - 1000 + 1) + "x", "out", dir_fd=fd)
        finally:
            os.close(fd)
        with self.assertRaises(ProgonError) as caught:
            runs._check_links(top)
        self.assertEqual(caught.exception.code, "unsafe_archive")

    def test_sources_over_the_disk_budget_are_refused(self):
        code, document, _ = self.upload(make_tar([("big.bin", "file", b"\0" * (2 * MIB))]))
        self.assertEqual((code, document["error"]["code"]), (4, "upload_too_large"))

    def test_garbage_input_is_refused(self):
        code, document, _ = self.upload(b"not a tar archive")
        self.assertEqual((code, document["error"]["code"]), (2, "unsafe_archive"))

    def test_upload_after_start_is_refused(self):
        self.assertEqual(self.site.start(self.grant)[0], 0)
        code, document, _ = self.upload(make_tar([("a", "file", b"a")]))
        self.assertEqual((code, document["error"]["code"]), (4, "grant_started"))

    def assert_sources_kept(self, inode):
        repo = self.workdir / "repo"
        self.assertEqual((sorted(os.listdir(repo)), os.stat(repo).st_ino), (["kept.txt"], inode))
        self.assertEqual([n for n in os.listdir(self.workdir) if n.startswith((".upload-", ".repo-old-"))], [])
        self.assertEqual(os.listdir(store.uploads_dir(self.site.root, self.grant["grant_id"])), [])

    def test_a_publish_that_fails_after_moving_the_sources_aside_puts_them_back(self):
        self.assertEqual(self.upload(make_tar([("kept.txt", "file", b"kept")]))[0], 0)
        inode = os.stat(self.workdir / "repo").st_ino
        rename = os.rename

        def failing(source, target, *arguments, **keywords):
            if os.path.basename(str(source)).startswith(".upload-") and str(target) == str(self.workdir / "repo"):
                raise OSError(5, "Input/output error")  # the new tree cannot take repo/'s place
            return rename(source, target, *arguments, **keywords)

        with mock.patch.object(runs.os, "rename", failing):
            code, _, _ = self.upload(make_tar([("new.txt", "file", b"new")]))
        self.assertNotEqual(code, 0)
        self.assert_sources_kept(inode)

    def test_a_start_during_the_unpacking_finds_nothing_of_it_in_the_workdir(self):
        # The run container mounts the whole workdir; the tree being written must not be in it (the runner may
        # have the server's uid and could reshape it under the server's writes).
        self.assertEqual(self.upload(make_tar([("kept.txt", "file", b"kept")]))[0], 0)
        inode = os.stat(self.workdir / "repo").st_ino
        write = runs._write_file
        seen = {}

        def write_during_start(target, *arguments):
            if not seen:
                self.assertEqual(self.site.start(self.grant)[0], 0)
                seen["workdir"] = sorted(os.listdir(self.workdir))
                seen["target"] = target
            return write(target, *arguments)

        with mock.patch.object(runs, "_write_file", write_during_start):
            code, document, _ = self.upload(make_tar([("new.txt", "file", b"new")]))
        self.assertEqual((code, document["error"]["code"]), (4, "grant_started"))
        self.assertEqual([n for n in seen["workdir"] if n.startswith((".upload-", ".repo-old-"))], [])
        self.assertFalse(str(seen["target"]).startswith(str(self.workdir) + os.sep), seen["target"])
        self.assertTrue(str(seen["target"]).startswith(str(store.uploads_dir(self.site.root, self.grant["grant_id"]))))
        self.assert_sources_kept(inode)

    def test_an_upload_that_start_overtakes_is_refused_and_leaves_the_mounted_sources(self):
        # start runs while the upload unpacks (outside the grant lock) and mounts repo/ into the run container;
        # the upload must then neither rename nor replace repo/ (that would detach the mount, protocol §6).
        self.assertEqual(self.upload(make_tar([("kept.txt", "file", b"kept")]))[0], 0)
        inode = os.stat(self.workdir / "repo").st_ino
        extract = runs._extract_repo

        def overtaken(*arguments, **keywords):
            staged = extract(*arguments, **keywords)
            self.assertEqual(self.site.start(self.grant)[0], 0)
            return staged

        with mock.patch.object(runs, "_extract_repo", overtaken):
            code, document, _ = self.upload(make_tar([("new.txt", "file", b"new")]))
        self.assertEqual((code, document["error"]["code"]), (4, "grant_started"))
        self.assert_sources_kept(inode)

    def test_an_upload_after_an_interrupted_start_is_refused(self):
        # The run container is recorded before `docker start`: a start interrupted there leaves the grant offered,
        # and a retried start reuses that container with repo/ as its mount point.
        self.assertEqual(self.upload(make_tar([("kept.txt", "file", b"kept")]))[0], 0)
        inode = os.stat(self.workdir / "repo").st_ino
        stored = store.read_grant(self.site.root, self.grant["grant_id"])
        stored["run_container"] = "f" * 64
        store.write_grant(self.site.root, stored)
        code, document, _ = self.upload(make_tar([("new.txt", "file", b"new")]))
        self.assertEqual((code, document["error"]["code"]), (4, "grant_started"))
        self.assert_sources_kept(inode)


class SecretTest(unittest.TestCase):
    def setUp(self):
        self.site = Site(self)
        self.grant = self.site.grant()

    def test_netrc_is_readable_by_the_runner_only_and_mounted_read_only(self):
        # The runner (uid 4321 here) is not the server: it reads the file through a group of the run container.
        code, document, _ = self.site.call("secret", *self.site.cred(self.grant), "--kind", "netrc",
                                           stdin=b"machine example login a password b\n")
        self.assertEqual((code, document["kind"]), (0, "netrc"))
        netrc = self.site.root / "runs" / self.grant["grant_id"] / "home" / ".netrc"
        self.assertEqual(self.site.start(self.grant)[0], 0)
        created = self.site.docker.created[0]
        mounts = option_values(created, "--mount")
        self.assertIn("type=bind,src=%s,dst=/work/home/.netrc,readonly" % netrc, mounts)
        groups = {int(option_values(created, "--user")[0].split(":")[1])}
        groups |= {int(value) for value in option_values(created, "--group-add")}
        info = netrc.stat()
        self.assertIn(info.st_gid, groups)
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o640)

    def test_netrc_of_a_runner_with_the_servers_uid_is_its_own(self):
        site = Site(self, SERVER_TOML.replace("runner_uid = 4321", "runner_uid = %d" % os.getuid()))
        grant = site.grant()
        site.ok(site.call("secret", *site.cred(grant), "--kind", "netrc", stdin=b"machine example\n"))
        netrc = site.root / "runs" / grant["grant_id"] / "home" / ".netrc"
        self.assertEqual(stat.S_IMODE(netrc.stat().st_mode), 0o600)

    def test_secret_over_64_kib_is_refused(self):
        code, document, _ = self.site.call("secret", *self.site.cred(self.grant), "--kind", "netrc",
                                           stdin=b"x" * (64 * 1024 + 1))
        self.assertEqual((code, document["error"]["code"]), (2, "secret_too_large"))

    def test_secret_after_start_is_refused(self):
        self.site.ok(self.site.start(self.grant))
        code, document, _ = self.site.call("secret", *self.site.cred(self.grant), "--kind", "netrc", stdin=b"m")
        self.assertEqual((code, document["error"]["code"]), (4, "grant_started"))


class StartTest(unittest.TestCase):
    def setUp(self):
        self.site = Site(self)
        self.grant = self.site.grant(cpu="2", memory="2048")
        self.gid = self.grant["grant_id"]

    def test_run_container_is_hardened_labelled_and_limited(self):
        code, document, _ = self.site.start(self.grant, cpu=1.5, memory_mib=1024, environment={"K": "V"})
        self.assertEqual(code, 0)
        arguments = self.site.docker.created[0]
        self.assertEqual(option_values(arguments, "--name"), ["pg-%s-run" % self.gid[:12]])
        labels = option_values(arguments, "--label")
        self.assertIn("progon.grant=" + self.gid, labels)
        self.assertIn("progon.owner=alice", labels)
        self.assertEqual(option_values(arguments, "--cap-drop"), ["ALL"])
        self.assertEqual(option_values(arguments, "--security-opt"), ["no-new-privileges"])
        self.assertEqual(option_values(arguments, "--user"), ["4321:4322"])
        self.assertEqual(option_values(arguments, "--network"), ["none"])
        self.assertEqual(option_values(arguments, "--memory"), [str(1024 * MIB)])
        self.assertEqual(option_values(arguments, "--memory-swap"), [str(1024 * MIB)])
        self.assertEqual(option_values(arguments, "--cpus"), ["1.5"])
        self.assertEqual(option_values(arguments, "--pids-limit"), ["2048"])
        workdir = self.site.root / "runs" / self.gid
        mounts = option_values(arguments, "--mount")
        self.assertIn("type=bind,src=%s,dst=/work" % workdir, mounts)
        # Without the broker /work is one mount: a rename between repo/ and results/ stays within it.
        self.assertEqual([m for m in mounts if m.endswith((",dst=/work/repo", ",dst=/work/results"))], [])
        self.assertIn("K=V", option_values(arguments, "--env"))
        self.assertIn("HOME=/work/home", option_values(arguments, "--env"))
        self.assertIn("PROGON_GRANT_ID=" + self.gid, option_values(arguments, "--env"))
        self.assertEqual(arguments[-2:], ["sh", "/work/repo/.progon-run.sh"])
        self.assertEqual(document["container_id"], self.site.stored(self.grant)["run_container"])
        self.assertEqual(self.site.stored(self.grant)["state"], "running")

    def test_the_runner_has_the_shared_group_and_sees_its_number(self):
        # runner_gid (4322) is not the server's primary gid here: the runner gets it as a supplementary group.
        shared = os.getgid()
        self.assertNotEqual(shared, 4322)
        self.site.ok(self.site.start(self.grant, broker=True, network="grant"))
        arguments = self.site.docker.created[0]
        self.assertEqual(option_values(arguments, "--group-add"), [str(shared)])
        self.assertIn("PROGON_SHARED_GID=%d" % shared, option_values(arguments, "--env"))

    def test_a_runner_whose_primary_group_is_the_shared_one_gets_no_extra_group(self):
        site = Site(self, SERVER_TOML.replace("runner_gid = 4322", "runner_gid = %d" % os.getgid()))
        grant = site.grant()
        site.ok(site.start(grant))
        arguments = site.docker.created[0]
        self.assertEqual(option_values(arguments, "--group-add"), [])
        self.assertIn("PROGON_SHARED_GID=%d" % os.getgid(), option_values(arguments, "--env"))

    def test_unknown_spec_keys_are_refused(self):
        code, document, _ = self.site.start(self.grant, privileged=True)
        self.assertEqual((code, document["error"]["code"]), (2, "invalid_spec"))
        self.assertEqual(document["error"]["details"]["keys"], ["privileged"])

    def test_invalid_spec_values_are_refused(self):
        cases = {"network host": {"network": "host"}, "pids": {"pids_limit": 1}, "command": {"command": []},
                 "timeout": {"timeout_seconds": 0}, "home": {"environment": {"HOME": "/root"}},
                 "grant id": {"environment": {"PROGON_GRANT_ID": "x"}},
                 "shared gid": {"environment": {"PROGON_SHARED_GID": "0"}},
                 "env value": {"environment": {"K": 1}}}
        for name, override in cases.items():
            with self.subTest(case=name):
                code, document, _ = self.site.start(self.grant, **override)
                self.assertEqual((code, document["error"]["code"]), (2, "invalid_spec"))
        self.assertEqual(self.site.docker.created, [])

    def test_the_runner_gets_a_dns_alias_in_the_grant_network(self):
        code, _, _ = self.site.start(self.grant, network="grant", network_alias="itest-runner")
        self.assertEqual(code, 0)
        arguments = self.site.docker.created[0]
        self.assertEqual(option_values(arguments, "--network-alias"), ["itest-runner"])
        self.assertEqual(option_values(arguments, "--network"), ["pg-%s-net" % self.gid[:12]])

    def test_a_bad_alias_or_one_without_the_grant_network_is_refused(self):
        for override in ({"network": "grant", "network_alias": "Bad_Name"}, {"network": "grant", "network_alias": 3},
                         {"network": "none", "network_alias": "itest-runner"}):
            with self.subTest(override=override):
                code, document, _ = self.site.start(self.grant, **override)
                self.assertEqual((code, document["error"]["code"]), (2, "invalid_spec"))
        self.assertEqual(self.site.docker.created, [])

    def test_container_caps_must_fit_the_grant(self):
        code, document, _ = self.site.start(self.grant, memory_mib=4096)
        self.assertEqual((code, document["error"]["code"]), (10, "budget_exceeded"))

    def test_image_must_be_present(self):
        code, document, _ = self.site.start(self.grant, image="missing:1")
        self.assertEqual((code, document["error"]["code"]), (4, "image_missing"))

    def test_same_spec_again_returns_the_same_container(self):
        first = self.site.ok(self.site.start(self.grant))
        code, second, _ = self.site.start(self.grant)
        self.assertEqual(code, 0)
        self.assertEqual(second["container_id"], first["container_id"])
        self.assertEqual(len(self.site.docker.created), 1)

    def test_another_spec_after_start_is_a_conflict(self):
        self.site.ok(self.site.start(self.grant))
        code, document, _ = self.site.start(self.grant, command=["true"])
        self.assertEqual((code, document["error"]["code"]), (4, "idempotency_conflict"))

    def test_broker_socket_and_tools_are_mounted(self):
        code, _, _ = self.site.start(self.grant, broker=True, network="grant")
        self.assertEqual(code, 0)
        self.assertEqual(self.site.broker.started[0][0], self.gid)
        proxies = self.site.root / "proxies" / self.gid
        arguments = self.site.docker.created[0]
        mounts = option_values(arguments, "--mount")
        self.assertIn("type=bind,src=%s,dst=/var/run/docker.sock" % (proxies / "docker.sock"), mounts)
        self.assertIn("type=bind,src=%s,dst=/work/.progon-tools,readonly" % (proxies / "tools"), mounts)
        # repo/ and results/ are mount points of their own: the run can neither rename nor replace them, so a
        # broker bind volume of either cannot be pointed elsewhere (protocol §6).
        workdir = self.site.root / "runs" / self.gid
        for name in ("repo", "results"):
            self.assertIn("type=bind,src=%s,dst=/work/%s" % (workdir / name, name), mounts)
        self.assertIn("PATH=/work/.progon-tools:" + IMAGE_PATH, option_values(arguments, "--env"))
        self.assertEqual(option_values(arguments, "--network"), ["pg-%s-net" % self.gid[:12]])
        network = self.site.docker.inspect_network("pg-%s-net" % self.gid[:12])
        self.assertEqual(network["Labels"], {"progon.grant": self.gid, "progon.owner": "alice"})


class WaitLiveStopTest(unittest.TestCase):
    def setUp(self):
        self.site = Site(self)
        self.grant = self.site.grant()
        self.cred = self.site.cred(self.grant)

    def test_wait_before_start_is_refused(self):
        code, document, _ = self.site.call("wait", *self.cred, "--seconds", "1")
        self.assertEqual((code, document["error"]["code"]), (4, "not_started"))

    def test_wait_reports_running_then_the_exit(self):
        cid = self.site.ok(self.site.start(self.grant))["container_id"]
        code, document, _ = self.site.call("wait", *self.cred, "--seconds", "5")
        self.assertEqual((code, document["state"], document["exit_code"]), (0, "running", None))
        self.site.docker.exit_codes[cid] = 3
        code, document, _ = self.site.call("wait", *self.cred, "--seconds", "5")
        self.assertEqual((document["state"], document["exit_code"], document["oom_killed"]), ("exited", 3, False))
        self.assertEqual(self.site.stored(self.grant)["state"], "exited")

    def test_wait_longer_than_300_seconds_is_a_usage_error(self):
        self.site.ok(self.site.start(self.grant))
        code, document, _ = self.site.call("wait", *self.cred, "--seconds", "301")
        self.assertEqual((code, document["error"]["code"]), (2, "invalid_arguments"))

    def test_live_returns_file_tails_below_results(self):
        self.site.ok(self.site.start(self.grant))
        results = self.site.root / "runs" / self.grant["grant_id"] / "results"
        (results / "out.txt").write_bytes(b"abcdef")
        code, document, _ = self.site.call("live", *self.cred, "--file", "out.txt", "--file", "absent.txt",
                                           "--max-bytes", "3")
        self.assertEqual(code, 0)
        self.assertEqual(document["state"]["status"], "running")
        self.assertEqual(document["files"]["out.txt"]["size"], 6)
        self.assertEqual(base64.b64decode(document["files"]["out.txt"]["tail_b64"]), b"def")
        self.assertIsNone(document["files"]["absent.txt"]["size"])

    def test_live_reads_a_deep_file_with_few_descriptors_to_spare(self):
        # The way down keeps one directory open at a time: a file 200 levels deep is read with 64 descriptors free.
        self.site.ok(self.site.start(self.grant))
        results = self.site.root / "runs" / self.grant["grant_id"] / "results"
        relative = "/".join(["d"] * 200) + "/log.txt"
        (results / relative).parent.mkdir(parents=True)
        (results / relative).write_bytes(b"deep tail")
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        resource.setrlimit(resource.RLIMIT_NOFILE, (len(os.listdir("/proc/self/fd")) + 64, hard))
        try:
            code, document, _ = self.site.call("live", *self.cred, "--file", relative, "--max-bytes", "4")
        finally:
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
        self.assertEqual(code, 0, document)
        self.assertEqual((document["files"][relative]["size"], base64.b64decode(document["files"][relative]["tail_b64"])),
                         (9, b"tail"))

    def test_live_refuses_paths_outside_results(self):
        code, document, _ = self.site.call("live", *self.cred, "--file", "../.owner", "--max-bytes", "10")
        self.assertEqual((code, document["error"]["code"]), (2, "invalid_arguments"))

    def test_live_does_not_follow_symlinks_out_of_results(self):
        self.site.ok(self.site.start(self.grant))
        results = self.site.root / "runs" / self.grant["grant_id"] / "results"
        os.symlink("../.owner", results / "owner-link")
        code, document, _ = self.site.call("live", *self.cred, "--file", "owner-link", "--max-bytes", "100")
        self.assertEqual(code, 0)
        self.assertIsNone(document["files"]["owner-link"]["size"])

    def test_stop_ends_the_run(self):
        self.site.ok(self.site.start(self.grant))
        code, document, _ = self.site.call("stop", *self.cred)
        self.assertEqual((code, document["stopped"], document["state"]), (0, True, "exited"))


class ResultsTest(unittest.TestCase):
    def test_results_archive_holds_results_and_a_capped_runner_log(self):
        site = Site(self)
        grant = site.grant()
        cid = site.ok(site.start(grant))["container_id"]
        results = site.root / "runs" / grant["grant_id"] / "results"
        (results / "sub").mkdir()
        (results / "sub" / "report.xml").write_bytes(b"<testsuite/>")
        os.symlink("../.owner", results / "owner-link")
        log = bytes(range(256)) * 40  # 10240 bytes, over logs_max_bytes = 4096
        site.docker.logs_data[cid] = log
        code, _, raw = site.call("results", *site.cred(grant))
        self.assertEqual(code, 0)
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
            members = {m.name: m for m in archive.getmembers()}
            self.assertEqual(archive.extractfile(members["sub/report.xml"]).read(), b"<testsuite/>")
            runner_log = archive.extractfile(members["runner.log"]).read()
        self.assertNotIn("owner-link", members)
        self.assertEqual(len(runner_log), 4096)
        self.assertEqual(runner_log[-1000:], log[-1000:])

    def test_results_are_collected_while_another_run_directory_is_unreadable(self):
        site = Site(self)
        grant = site.grant()
        site.ok(site.start(grant))
        workdir = site.root / "runs" / grant["grant_id"]
        (workdir / "results" / "report.xml").write_bytes(b"<testsuite/>")
        os.chmod(workdir / "repo", 0)
        self.addCleanup(os.chmod, workdir / "repo", 0o700)
        code, _, raw = site.call("results", *site.cred(grant))
        self.assertEqual(code, 0)
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
            self.assertIn("report.xml", archive.getnames())

    def test_a_results_directory_swapped_for_a_symlink_never_changes_a_path_elsewhere(self):
        # results/ is made again while the run may still run: the run removed it, and swaps the new one for a link.
        site = Site(self)
        grant = site.grant()
        site.ok(site.start(grant))
        workdir = site.root / "runs" / grant["grant_id"]
        os.rmdir(workdir / "results")
        outside = Path(tempfile.mkdtemp(prefix="progon-outside-"))
        self.addCleanup(force_remove, outside)
        os.chmod(outside, 0o700)
        real_mkdir = os.mkdir

        def mkdir(path, mode=0o777, *, dir_fd=None):
            real_mkdir(path, mode, dir_fd=dir_fd)
            if os.path.basename(os.fspath(path)) == "results":  # the run's swap, right after the mkdir
                os.rmdir(path, dir_fd=dir_fd)
                os.symlink(outside, path, dir_fd=dir_fd)

        with mock.patch("os.mkdir", mkdir):
            code, document, _ = site.call("results", *site.cred(grant))
        self.assertEqual((code, document["error"]["code"]), (3, "unsafe_path"))
        self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o700)


if __name__ == "__main__":
    unittest.main()
