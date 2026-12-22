"""Profile loading: validation names the file and the key; overrides respect [limits]."""

import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from progon import cli
from progon.config import Config
from progon.errors import EXIT_USAGE, ProgonError
from progon.orchestrate import build_spec
from progon.profile import apply_overrides, find_profile, load_profile

BASE = """
schema = 1

[defaults]
adapter = "go"
image = "golang:1.27"
cpu = 2
memory_mib = 2048
timeout_seconds = 900
test_timeout_seconds = 300

[limits]
max_cpu = 4
max_memory_mib = 4096
max_timeout_seconds = 1800

[kind.unit]

[kind.integ]
cpu = 1
memory_mib = 1024
env = { TEST_DATABASE_URL = "postgres://postgres:test@pg:5432/postgres" }
[[kind.integ.fixture]]
name = "pg"
image = "postgres:17-alpine"
cpu = 1
memory_mib = 512
ready = ["pg_isready", "-U", "postgres"]
"""


STUB_PROFILE = """
schema = 1
[defaults]
adapter = "go"
image = "golang:1.27"
cpu = 2
memory_mib = 2048
timeout_seconds = 900
test_timeout_seconds = 300
%s
[kind.unit]
[[kind.unit.fixture]]
name = "tg"
image = "stub:1"
cpu = 0.5
memory_mib = 128
%s
"""


class StubFixtureTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)

    def load(self, kind_keys, fixture_keys):
        path = self.directory / "demo.toml"
        path.write_text(STUB_PROFILE % (kind_keys, fixture_keys))
        return load_profile(path, "unit")

    def test_aliases_and_the_networks_of_a_stub_are_read(self):
        profile = self.load("internal_network = true", 'aliases = ["api.telegram.org"]\nnetwork = "both"')
        self.assertTrue(profile.internal_network)
        self.assertEqual((profile.fixture[0].aliases, profile.fixture[0].network), (["api.telegram.org"], "both"))

    def test_an_internal_fixture_needs_internal_network_and_the_values_are_checked(self):
        for keys, text in (('network = "internal"', "needs internal_network = true"),
                           ('network = "lan"', "must be one of"),
                           ('aliases = ["Not A Name"]', "must be a DNS name")):
            with self.subTest(keys):
                with self.assertRaises(ProgonError) as caught:
                    self.load("", keys)
                self.assertIn(text, caught.exception.reason)


class ProfileTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)

    def write(self, text, name="demo.toml"):
        path = self.directory / name
        path.write_text(textwrap.dedent(text))
        return path

    def assertProfileError(self, text, key_fragment, kind="unit"):
        path = self.write(text)
        with self.assertRaises(ProgonError) as caught:
            load_profile(path, kind)
        self.assertEqual(caught.exception.stage, "profile")
        self.assertEqual(caught.exception.exit_code, EXIT_USAGE)
        self.assertIn(str(path), caught.exception.reason)
        self.assertIn(key_fragment, caught.exception.reason)

    def test_kind_inherits_defaults_and_merges_env(self):
        profile = load_profile(self.write(BASE), "integ")
        self.assertEqual((profile.adapter, profile.image, profile.cpu, profile.timeout_seconds), ("go", "golang:1.27", 1, 900))
        self.assertEqual(profile.env["TEST_DATABASE_URL"], "postgres://postgres:test@pg:5432/postgres")
        self.assertEqual([f.name for f in profile.fixture], ["pg"])
        self.assertTrue(profile.uses_broker)

    def test_unknown_key_is_named(self):
        self.assertProfileError(BASE.replace("[kind.unit]", "[kind.unit]\ncpus = 2"), "kind.unit.cpus")

    def test_wrong_type_is_named(self):
        self.assertProfileError(BASE.replace("[kind.unit]", "[kind.unit]\nmemory_mib = \"big\""), "kind.unit.memory_mib")

    def test_source_destinations_must_be_distinct_after_normalization(self):
        for first, second in ((".", "./"), ("./", "."), ("app//db", "app/db")):
            with self.subTest(first=first, second=second):
                sources = '[[source]]\nrepo = "a"\ndest = "%s"\n[[source]]\nrepo = "b"\ndest = "%s"\n'
                self.assertProfileError(BASE.replace("[defaults]", sources % (first, second) + "[defaults]"),
                                        "source[1].dest")

    def test_fixture_key_is_named(self):
        self.assertProfileError(BASE.replace('ready = ["pg_isready"', 'ready = "pg_isready"\n#'), "kind.integ.fixture[0].ready",
                                kind="integ")

    def test_adapter_option_is_named(self):
        self.assertProfileError(BASE.replace("[kind.unit]", "[kind.unit]\n[kind.unit.options]\nparallel = 0"),
                                "kind.unit.options.parallel")

    def test_test_timeout_must_be_below_run_timeout(self):
        self.assertProfileError(BASE.replace("test_timeout_seconds = 300", "test_timeout_seconds = 900"),
                                "test_timeout_seconds")

    def test_stall_timeout_is_off_or_at_least_a_minute(self):
        self.assertEqual(load_profile(self.write(BASE), "unit").stall_timeout_seconds, 0)
        profile = load_profile(self.write(BASE.replace("[kind.unit]", "[kind.unit]\nstall_timeout_seconds = 1800")),
                               "unit")
        self.assertEqual(profile.stall_timeout_seconds, 1800)
        self.assertProfileError(BASE.replace("[kind.unit]", "[kind.unit]\nstall_timeout_seconds = 30"),
                                "kind.unit.stall_timeout_seconds")

    def test_fixtures_count_against_limits(self):
        self.assertProfileError(BASE.replace("[kind.integ]\ncpu = 1", "[kind.integ]\ncpu = 3.5"), "limits.max_cpu", kind="integ")

    def test_broker_room_is_part_of_the_grant_budget_and_of_the_limits(self):
        # A run that builds images or starts containers itself asks for room beyond the runner and its fixtures.
        text = BASE.replace("[kind.unit]", "[kind.unit]\ncpu = 1\nbroker = true\nbroker_cpu = 1.5\nbroker_memory_mib = 1024")
        profile = load_profile(self.write(text), "unit")
        self.assertTrue(profile.uses_broker)
        spec = build_spec(SimpleNamespace(owner="agent"), profile, "demo-unit-1")
        self.assertEqual((spec["budget"]["cpu"], spec["budget"]["memory_mib"]), (2.5, 3072))
        self.assertEqual((spec["runner"]["cpu"], spec["runner"]["memory_mib"], spec["runner"]["broker"]), (1, 2048, True))
        integ = load_profile(self.write(BASE.replace("[kind.integ]", "[kind.integ]\nbroker_cpu = 1")), "integ")
        self.assertEqual(build_spec(SimpleNamespace(owner="agent"), integ, "demo-integ-1")["budget"]["cpu"], 3)
        self.assertProfileError(text.replace("broker_cpu = 1.5", "broker_cpu = 3.5"), "limits.max_cpu")
        with self.assertRaises(ProgonError) as caught:
            apply_overrides(load_profile(self.write(text), "unit"), memory_mib=3100)  # 3100 + 1024 > 4096
        self.assertIn("--memory-mib", caught.exception.reason)

    def test_broker_room_needs_the_broker(self):
        self.assertProfileError(BASE.replace("[kind.unit]", "[kind.unit]\nbroker_memory_mib = 512"), "kind.unit.broker_cpu")

    def test_buildkit_asks_for_the_daemon_with_its_room_in_the_grant_budget(self):
        def unit(extra=""):
            return BASE.replace("[kind.unit]", "[kind.unit]\ncpu = 1\nbroker = true\nbuildkit = true\n" + extra)

        text = unit()
        spec = build_spec(SimpleNamespace(owner="agent"), load_profile(self.write(text), "unit"), "demo-unit-1")
        self.assertEqual(spec["runner"]["buildkit"], {"cpu": 1, "memory_mib": 1024})
        self.assertEqual((spec["budget"]["cpu"], spec["budget"]["memory_mib"]), (2, 3072))
        sized = unit("buildkit_cpu = 0.5\nbuildkit_memory_mib = 512")
        spec = build_spec(SimpleNamespace(owner="agent"), load_profile(self.write(sized), "unit"), "demo-unit-1")
        self.assertEqual(spec["runner"]["buildkit"], {"cpu": 0.5, "memory_mib": 512})
        self.assertEqual((spec["budget"]["cpu"], spec["budget"]["memory_mib"]), (1.5, 2560))
        self.assertProfileError(unit("buildkit_cpu = 3.5"), "limits.max_cpu")
        self.assertProfileError(unit("buildkit_memory_mib = 128"), "kind.unit.buildkit_memory_mib")

    def test_buildkit_needs_the_broker_and_its_room_needs_buildkit(self):
        self.assertProfileError(BASE.replace("[kind.unit]", "[kind.unit]\nbuildkit = true"), "kind.unit.buildkit")
        self.assertProfileError(BASE.replace("[kind.unit]", "[kind.unit]\nbroker = true\nbuildkit_cpu = 2"),
                                "kind.unit.buildkit_cpu")
        fixture = load_profile(self.write(BASE.replace("[kind.integ]", "[kind.integ]\nbuildkit = true")), "integ")
        self.assertIn("buildkit", build_spec(SimpleNamespace(owner="agent"), fixture, "demo-integ-1")["runner"])
        self.assertProfileError(BASE.replace("[kind.unit]", "[kind.unit]\nbroker = true\nbuildkit = true\n"
                                                            "env = { BUILDX_BUILDER = \"default\" }"),
                                "kind.unit.env.BUILDX_BUILDER")
        plain = load_profile(self.write(BASE.replace("[kind.unit]", "[kind.unit]\nbroker = true")), "unit")
        self.assertNotIn("buildkit", build_spec(SimpleNamespace(owner="agent"), plain, "demo-unit-1")["runner"])

    def test_broker_refusal_reports_by_default_and_fail_needs_the_broker(self):
        self.assertEqual(load_profile(self.write(BASE), "unit").broker_refusal, "report")
        failing = load_profile(self.write(BASE.replace("[kind.unit]", "[kind.unit]\nbroker = true\n"
                                                                      "broker_refusal = \"fail\"")), "unit")
        self.assertEqual(failing.broker_refusal, "fail")
        fixture = load_profile(self.write(BASE.replace("[kind.integ]", "[kind.integ]\nbroker_refusal = \"fail\"")),
                               "integ")
        self.assertEqual(fixture.broker_refusal, "fail")  # a fixture gives the runner the broker too
        self.assertProfileError(BASE.replace("[kind.unit]", "[kind.unit]\nbroker = true\nbroker_refusal = \"stop\""),
                                "kind.unit.broker_refusal")
        self.assertProfileError(BASE.replace("[kind.unit]", "[kind.unit]\nbroker_refusal = \"fail\""),
                                "kind.unit.broker_refusal")
        self.assertProfileError(BASE.replace("[defaults]", "[defaults]\nbroker_refusal = \"report\""),
                                "kind.unit.broker_refusal")

    def test_the_vm_prepares_the_runner_image_unless_the_profile_opts_out(self):
        plain = load_profile(self.write(BASE), "unit")
        self.assertTrue(build_spec(SimpleNamespace(owner="agent"), plain, "demo-unit-1")["prepare_image"])
        opted_out = load_profile(self.write(BASE.replace("[kind.unit]", "[kind.unit]\nprepare_image = false")), "unit")
        self.assertFalse(build_spec(SimpleNamespace(owner="agent"), opted_out, "demo-unit-1")["prepare_image"])

    def test_a_run_without_fixtures_or_broker_has_no_broker(self):
        profile = load_profile(self.write(BASE), "unit")
        self.assertFalse(profile.uses_broker)
        self.assertEqual(build_spec(SimpleNamespace(owner="agent"), profile, "demo-unit-1")["budget"]["cpu"], 2)

    def test_a_broker_run_gets_the_grant_network_like_a_fixture_run(self):
        broker = load_profile(self.write(BASE.replace("[kind.unit]", "[kind.unit]\nbroker = true")), "unit")
        self.assertEqual(build_spec(SimpleNamespace(owner="agent"), broker, "demo-unit-1")["runner"]["network"], "grant")
        plain = load_profile(self.write(BASE), "unit")
        self.assertEqual(build_spec(SimpleNamespace(owner="agent"), plain, "demo-unit-1")["runner"]["network"], "none")

    def test_a_netrc_kind_records_only_the_path_of_the_configured_file(self):
        profile = load_profile(self.write(BASE.replace("[kind.unit]", "[kind.unit]\nnetrc = true")), "unit")
        self.assertTrue(profile.netrc)
        netrc = self.directory / "netrc"
        netrc.write_text("machine git.example login bot password NETRC-SECRET-2\n")
        spec = build_spec(Config([], None, None, "agent", self.directory, [], None, "environment", str(netrc)),
                          profile, "demo-unit-1")
        self.assertEqual(spec["netrc_file"], str(netrc))
        self.assertNotIn("NETRC-SECRET-2", json.dumps(spec))
        self.assertNotIn("netrc_file", spec["runner"])

    def test_a_netrc_kind_without_a_configured_file_is_a_configuration_error(self):
        profile = load_profile(self.write(BASE.replace("[kind.unit]", "[kind.unit]\nnetrc = true")), "unit")
        for netrc_file, reason in ((None, "run.netrc_file (or PROGON_NETRC_FILE) is not set"),
                                   (str(self.directory / "absent"), "cannot be read"),
                                   (str(self.write("  \n", "empty")), "is empty")):
            with self.subTest(netrc_file=netrc_file):
                config = Config([], None, None, "agent", self.directory, [], None, "environment", netrc_file)
                with self.assertRaises(ProgonError) as caught:
                    build_spec(config, profile, "demo-unit-1")
                self.assertEqual((caught.exception.stage, caught.exception.exit_code), ("config", EXIT_USAGE))
                self.assertIn(reason, caught.exception.reason)

    def test_netrc_must_be_a_boolean_and_keeps_the_runner_home(self):
        self.assertProfileError(BASE.replace("[kind.unit]", "[kind.unit]\nnetrc = \"yes\""), "kind.unit.netrc")
        self.assertProfileError(BASE.replace("[kind.unit]", "[kind.unit]\nnetrc = true\nenv = { HOME = \"/tmp\" }"),
                                "kind.unit.env.HOME")

    def test_undeclared_kind_lists_available(self):
        path = self.write(BASE)
        with self.assertRaises(ProgonError) as caught:
            load_profile(path, "e2e")
        self.assertIn("available: integ, unit", caught.exception.reason)

    def test_overrides_within_limits(self):
        profile = apply_overrides(load_profile(self.write(BASE), "unit"), cpu=4, timeout_seconds=1800)
        self.assertEqual((profile.cpu, profile.timeout_seconds), (4, 1800))

    def test_override_above_limit_is_refused(self):
        profile = load_profile(self.write(BASE), "unit")
        with self.assertRaises(ProgonError) as caught:
            apply_overrides(profile, timeout_seconds=3600)
        self.assertIn("--timeout", caught.exception.reason)
        with self.assertRaises(ProgonError):
            apply_overrides(load_profile(self.write(BASE), "integ"), memory_mib=4000)

    def test_quota_wait_override(self):
        profile = apply_overrides(load_profile(self.write(BASE), "unit"), quota_wait_seconds=600)
        self.assertEqual(profile.quota_wait_seconds, 600)
        with self.assertRaises(ProgonError) as caught:
            apply_overrides(load_profile(self.write(BASE), "unit"), quota_wait_seconds=90000)
        self.assertIn("--quota-wait", caught.exception.reason)

    def test_find_profile_searches_in_order(self):
        first = self.directory / "a"
        second = self.directory / "b"
        first.mkdir()
        second.mkdir()
        (second / "demo.toml").write_text(BASE)
        self.assertEqual(find_profile("demo", [first, second]), second / "demo.toml")
        with self.assertRaises(ProgonError):
            find_profile("other", [first, second])



IMAGE_BUILD_PROFILE = """
schema = 1

[defaults]
adapter = "go"
cpu = 2
memory_mib = 2048
timeout_seconds = 900
test_timeout_seconds = 300
{defaults}

[kind.unit]
{unit}

[kind.lint]
{lint}
"""


class ImageBuildTest(unittest.TestCase):
    """The keys of a kind built from a folder of .progon/images/."""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)

    def write(self, defaults="", unit="", lint=""):
        path = self.directory / "demo.toml"
        path.write_text(IMAGE_BUILD_PROFILE.format(defaults=defaults, unit=unit, lint=lint))
        return path

    def refused(self, path, kind="unit"):
        with self.assertRaises(ProgonError) as caught:
            load_profile(path, kind)
        self.assertEqual((caught.exception.stage, caught.exception.exit_code), ("profile", EXIT_USAGE))
        self.assertIn(str(path), caught.exception.reason)
        return caught.exception.reason

    def resolved(self, path, kind, *args):
        """The profile as `check`, a run in front or in the background and the parts of a group take it: in a git
        tree with the folder `ci` beside it, which they collect."""
        if not shutil.which("git"):
            self.skipTest("git is not installed in this environment")
        if not (self.directory / ".git").exists():
            subprocess.run(["git", "init", "-q", str(self.directory)], check=True)
        (self.directory / "images" / "ci").mkdir(parents=True, exist_ok=True)
        (self.directory / "images" / "ci" / "Dockerfile").write_text("FROM scratch\n")
        options, narrowing = cli._parse_run_args(["--profile", str(path), *args])
        config = Config([], None, None, "agent", self.directory, [], None, "environment")
        with contextlib.redirect_stdout(io.StringIO()):
            return cli._resolve(config, "demo", kind, options, narrowing)[0]

    def test_a_folder_name_is_one_path_component_and_one_docker_reference_component(self):
        """The name: `[a-z0-9]+([._-][a-z0-9]+)*`, 1..64 characters."""
        for name in ("a", "x" * 64, "go-1.27", "a_b.c-d", "0"):
            with self.subTest(name=name):
                profile = load_profile(self.write(unit='image_build = "%s"' % name), "unit")
                self.assertEqual((profile.image_build, profile.image), (name, None))
        for name in ("", "x" * 65, "Go", "a..b", "a/b", "../a", ".a", "a.", "-a", "a-", "a__b", "a b", "a\\n"):
            with self.subTest(name=name):
                self.assertIn("kind.unit.image_build", self.refused(self.write(unit='image_build = "%s"' % name)))

    def test_the_build_time_limit_has_its_bounds_and_its_default(self):
        """The time limit: an integer 60..86400, 5400 by default, only with image_build."""
        self.assertEqual(load_profile(self.write(unit='image_build = "ci"'), "unit").image_build_timeout_seconds, 5400)
        for value in (60, 86400):
            with self.subTest(value=value):
                profile = load_profile(self.write(unit='image_build = "ci"\nimage_build_timeout_seconds = %d' % value),
                                       "unit")
                self.assertEqual(profile.image_build_timeout_seconds, value)
        for value in ("59", "86401", "600.5", '"600"', "true"):
            with self.subTest(value=value):
                reason = self.refused(self.write(unit='image_build = "ci"\nimage_build_timeout_seconds = %s' % value))
                self.assertIn("kind.unit.image_build_timeout_seconds", reason)
        reason = self.refused(self.write(defaults='image = "golang:1.27"', unit="image_build_timeout_seconds = 600"))
        self.assertIn("kind.unit.image_build_timeout_seconds", reason)
        self.assertIn("set image_build", reason)
        # one in [defaults] with no image_build to go with is named by its own table
        reason = self.refused(self.write(defaults='image = "golang:1.27"\nimage_build_timeout_seconds = 600'))
        self.assertIn("defaults.image_build_timeout_seconds", reason)

    def test_neither_image_nor_image_build_is_refused(self):
        self.assertIn("kind.unit.image", self.refused(self.write()))

    def test_a_kind_s_image_build_replaces_the_inherited_image(self):
        """The kind builds, the others take the image of [defaults]."""
        path = self.write(defaults='image = "golang:1.27"', unit='image_build = "ci"')
        for args in ((), ("--background",)):  # the parts of a group take this one resolution (test_images)
            with self.subTest(args=args):
                unit, lint = self.resolved(path, "unit", *args), self.resolved(path, "lint", *args)
                self.assertEqual((unit.image_build, unit.image), ("ci", None))
                self.assertEqual((lint.image_build, lint.image), (None, "golang:1.27"))
        self.assertEqual(load_profile(path, "unit").image_build, "ci")
        self.assertEqual(load_profile(path, "lint").image, "golang:1.27")

    def test_a_kind_s_image_replaces_the_inherited_image_build_and_its_time_limit(self):
        """The inherited time limit goes with the image_build it came with, and is no refusal."""
        path = self.write(defaults='image_build = "ci"\nimage_build_timeout_seconds = 600',
                          unit='image = "golang:1.27"')
        for args in ((), ("--background",)):  # the parts of a group take this one resolution (test_images)
            with self.subTest(args=args):
                unit, lint = self.resolved(path, "unit", *args), self.resolved(path, "lint", *args)
                self.assertEqual((unit.image, unit.image_build, unit.image_build_timeout_seconds),
                                 ("golang:1.27", None, 5400))
                self.assertEqual((lint.image, lint.image_build, lint.image_build_timeout_seconds), (None, "ci", 600))

    def test_both_in_one_table_conflict(self):
        """A conflict is both keys in one table, never one inherited."""
        self.assertIn("kind.unit.image_build", self.refused(self.write(unit='image = "a:1"\nimage_build = "ci"')))
        self.assertIn("defaults.image_build", self.refused(self.write(defaults='image = "a:1"\nimage_build = "ci"')))

    def test_an_image_setup_or_prepare_image_off_with_image_build_is_refused_where_it_comes_from(self):
        """The refusal names the table the key came from and the table of image_build."""
        cases = (
            (dict(defaults='image_setup = ["apt-get install -y make"]', unit='image_build = "ci"'),
             "defaults.image_setup", "image_build of kind.unit"),
            (dict(defaults='image_build = "ci"', unit='image_setup = ["apt-get install -y make"]'),
             "kind.unit.image_setup", "image_build of [defaults]"),
            (dict(defaults="prepare_image = false", unit='image_build = "ci"'),
             "defaults.prepare_image", "image_build of kind.unit"),
            (dict(defaults='image_build = "ci"', unit="prepare_image = false"),
             "kind.unit.prepare_image", "image_build of [defaults]"),
        )
        for tables, key, source in cases:
            with self.subTest(key=key, source=source):
                reason = self.refused(self.write(**tables))
                self.assertIn(key, reason)
                self.assertIn(source, reason)
        # with the kind's own image the inherited image_build and its rule are gone
        profile = load_profile(self.write(defaults='image_build = "ci"\nprepare_image = false',
                                          unit='image = "golang:1.27"'), "unit")
        self.assertEqual((profile.image, profile.prepare_image), ("golang:1.27", False))

class ReservedNamesTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)

    def refused(self, text, name="demo.toml"):
        path = self.directory / name
        path.write_text(text)
        with self.assertRaises(ProgonError) as caught:
            load_profile(path, "unit")
        self.assertEqual((caught.exception.stage, caught.exception.exit_code), ("profile", EXIT_USAGE))
        return caught.exception.reason

    def test_a_project_named_after_a_command_is_refused(self):
        # `progon list unit` runs `list`: such a project could never be run.
        for command in ("show", "status", "wait", "cancel", "accept", "list", "stats", "top", "check", "update",
                        "version", "help"):
            with self.subTest(command=command):
                self.assertIn("%r" % command, self.refused(BASE, "%s.toml" % command))
        load_profile(self.write_named(BASE, "lister.toml"), "unit")  # a name that only starts like one is fine
        load_profile(self.write_named(BASE, "acceptor.toml"), "unit")
        load_profile(self.write_named(BASE, "statsd.toml"), "unit")
        load_profile(self.write_named(BASE, "topaz.toml"), "unit")

    def test_check_and_an_explicit_profile_refuse_a_profile_named_stats(self):
        path = self.write_named(BASE, "stats.toml")
        environment = {"PROGON_CONFIG": str(self.directory / "none.toml"), "PROGON_HOME": str(self.directory / "home"),
                       "PROGON_OWNER": "agent", "PROGON_PROFILE_PATH": str(self.directory)}
        with mock.patch.dict(os.environ, environment):
            for argv in (["check", "stats", "unit"], ["check", "demo", "unit", "--profile", str(path)]):
                with self.subTest(argv=argv), contextlib.redirect_stdout(io.StringIO()) as out, \
                        contextlib.redirect_stderr(io.StringIO()) as err:
                    code = cli.main(argv)
                self.assertEqual(code, EXIT_USAGE)
                self.assertIn("the project name 'stats' is a progon command", out.getvalue() + err.getvalue())

    def test_check_and_an_explicit_profile_refuse_a_profile_named_top(self):
        path = self.write_named(BASE, "top.toml")
        home = self.directory / "home"
        environment = {"PROGON_CONFIG": str(self.directory / "none.toml"), "PROGON_HOME": str(home),
                       "PROGON_OWNER": "agent", "PROGON_PROFILE_PATH": str(self.directory)}
        with self.assertRaises(ProgonError) as raised:
            load_profile(path, "unit")
        self.assertEqual((raised.exception.stage, raised.exception.exit_code), ("profile", EXIT_USAGE))
        with mock.patch.dict(os.environ, environment):
            for argv in (["check", "top", "unit"], ["check", "demo", "unit", "--profile", str(path)]):
                with self.subTest(argv=argv), contextlib.redirect_stdout(io.StringIO()), \
                        contextlib.redirect_stderr(io.StringIO()):
                    code = cli.main(argv)
                    self.assertEqual(code, EXIT_USAGE)
                    self.assertEqual(list((home / "runs").glob("*")), [])

    def write_named(self, text, name):
        path = self.directory / name
        path.write_text(text)
        return path

    def test_a_variable_of_the_runner_script_cannot_be_set_by_the_profile(self):
        # The runner keeps its directories in R, P and W and inspects its container by HOSTNAME (progon.script).
        for table, name in (("env", "P"), ("env", "R"), ("env", "W"), ("env", "HOSTNAME"), ("env", "PROGON_STAGE"),
                            ("netrc_env", "PROGON_TOKEN")):
            with self.subTest(table=table, name=name):
                value = '"x"' if table == "env" else '"git.example"'
                text = BASE.replace("[kind.unit]\n", "[kind.unit]\nnetrc = true\n%s = { %s = %s }\n"
                                    % (table, name, value))
                self.assertIn("unit.%s.%s" % (table, name), self.refused(text))
        text = BASE.replace("[kind.unit]\n", '[kind.unit]\nenv = { PATH_EXTRA = "x", PROGRESS = "1" }\n')
        self.assertEqual(load_profile(self.write_named(text, "demo.toml"), "unit").env,
                         {"PATH_EXTRA": "x", "PROGRESS": "1"})


if __name__ == "__main__":
    unittest.main()
