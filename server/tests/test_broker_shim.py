"""The `docker` shim of the run container (broker.SHIM), executed by the real sh with stand-in tools.

The tools directory holds the shim, the host CLI (`docker-cli/docker`), the compose plugin and the build
transport; PATH holds that directory first, then the image's own directories. The stand-ins record
how they were called, so each test reads which program the shim chose and with what.
"""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from progon_server.broker import SHIM

RECORDER = '#!/bin/sh\nprintf "%s|%s|%s\\n" "{name}" "${{DOCKER_BUILDKIT:-unset}}" "$*" >> "$SHIM_LOG"\n'


class ShimTest(unittest.TestCase):
    def setUp(self):
        if shutil.which("sh") is None or shutil.which("dirname") is None:
            self.skipTest("sh and dirname are needed to run the shim")
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.tools = self.root / "tools"
        self.image_bin = self.root / "image-bin"
        for directory in (self.tools, self.image_bin):
            directory.mkdir()
        self.write(self.tools / "docker", SHIM)
        (self.tools / "docker-cli").mkdir()
        self.host_cli = self.tools / "docker-cli" / "docker"
        self.write(self.host_cli, RECORDER.format(name="host-cli"))
        self.write(self.tools / "docker-compose", RECORDER.format(name="docker-compose"))
        self.write(self.tools / "docker-transport.py", "not run directly\n")
        # The image's directory has what the shim itself needs, and no python3 unless a test adds it.
        os.symlink(shutil.which("dirname"), self.image_bin / "dirname")
        self.log = self.root / "calls.log"

    def write(self, path, text):
        path.write_text(text)
        path.chmod(0o755)

    def with_python3(self):
        self.write(self.image_bin / "python3", RECORDER.format(name="python3"))

    def docker(self, *args):
        env = {"PATH": "%s:%s" % (self.tools, self.image_bin), "SHIM_LOG": str(self.log)}
        result = subprocess.run([shutil.which("sh"), str(self.tools / "docker"), *args], env=env,
                                capture_output=True, text=True, timeout=30)
        calls = self.log.read_text().splitlines() if self.log.exists() else []
        # The shim first checks that the host CLI runs here (`--version`); the calls that matter follow.
        return result.returncode, [c for c in calls if not c.endswith("|--version")], result.stderr

    def test_build_goes_through_the_transport_when_the_image_has_python3(self):
        self.with_python3()
        code, calls, _ = self.docker("build", "-t", "app", ".")
        transport = str(self.tools / "docker-transport.py")
        self.assertEqual((code, calls), (0, ["python3|unset|%s build -t app ." % transport]))

    def test_build_without_python3_uses_the_real_cli_with_the_classic_builder(self):
        code, calls, _ = self.docker("build", "-t", "app", ".")
        self.assertEqual((code, calls), (0, ["host-cli|0|build -t app ."]))

    def test_buildx_build_without_python3_is_a_classic_build_of_the_real_cli(self):
        code, calls, _ = self.docker("buildx", "build", "-t", "app", ".")
        self.assertEqual((code, calls), (0, ["host-cli|0|build -t app ."]))

    def test_other_commands_use_the_real_cli_as_they_are(self):
        code, calls, _ = self.docker("buildx", "ls")
        self.assertEqual((code, calls), (0, ["host-cli|unset|buildx ls"]))
        self.log.unlink()
        code, calls, _ = self.docker("compose", "up", "-d")
        self.assertEqual((code, calls), (0, ["docker-compose|0|up -d"]))

    def test_the_host_cli_runs_as_a_program_named_docker(self):
        # A process is named after the file it runs (comm, the first word of its cmdline): a probe that looks
        # for the `docker` processes of the run finds the CLI only under that name.
        self.write(self.host_cli, '#!/bin/sh\nprintf "%s|%s\\n" "${0##*/}" "$*" >> "$SHIM_LOG"\n')
        code, calls, _ = self.docker("logs", "-f", "web")
        self.assertEqual((code, calls), (0, ["docker|logs -f web"]))

    def test_a_host_cli_that_cannot_run_here_gives_way_to_the_image_cli(self):
        # A host CLI built for another C library fails to start like a script whose interpreter is missing.
        self.write(self.host_cli, "#!/nonexistent/ld-linux-x86-64.so.2\n")
        self.write(self.image_bin / "docker", RECORDER.format(name="image-docker"))
        code, calls, _ = self.docker("build", "-t", "app", ".")
        self.assertEqual((code, calls), (0, ["image-docker|0|build -t app ."]))
        self.log.unlink()
        code, calls, _ = self.docker("ps", "-a")
        self.assertEqual((code, calls), (0, ["image-docker|unset|ps -a"]))

    # A stand-in buildx: `create` makes the builder, `inspect` succeeds once it exists, `version` checks it runs.
    BUILDX = ('#!/bin/sh\nprintf "%s|%s|%s\\n" "{name}" "${{BUILDX_BUILDER:-unset}}" "$*" >> "$SHIM_LOG"\n'
              '[ "$1" = buildx ] && shift\n'
              'case "$1" in\n'
              '  inspect) [ -f "$SHIM_LOG.builder" ] ;;\n'
              '  create) : > "$SHIM_LOG.builder" ;;\n'
              'esac\n')

    def with_buildkit(self, buildx="docker-buildx"):
        self.write(self.tools / "docker-buildx", self.BUILDX.format(name=buildx))
        return {"PROGON_BUILDKIT_HOST": "tcp://10.211.0.3:1234", "BUILDX_BUILDER": "progon"}

    def buildkit_docker(self, environment, *args):
        env = {"PATH": "%s:%s" % (self.tools, self.image_bin), "SHIM_LOG": str(self.log), **environment}
        result = subprocess.run([shutil.which("sh"), str(self.tools / "docker"), *args], env=env,
                                capture_output=True, text=True, timeout=30)
        calls = self.log.read_text().splitlines() if self.log.exists() else []
        return result.returncode, [c for c in calls if not c.endswith("|version") and not c.endswith("|--version")]

    def test_buildx_with_buildkit_runs_the_hosts_buildx_against_the_daemon_and_creates_the_builder_once(self):
        environment = self.with_buildkit()
        self.with_python3()
        code, calls = self.buildkit_docker(environment, "buildx", "build", "--output", "type=oci,dest=x.tar", ".")
        self.assertEqual((code, calls), (0, [
            "docker-buildx|progon|inspect progon",
            "docker-buildx|progon|create --name progon --driver remote tcp://10.211.0.3:1234",
            "docker-buildx|progon|build --output type=oci,dest=x.tar ."]))
        self.log.unlink()
        code, calls = self.buildkit_docker(environment, "buildx", "ls")
        self.assertEqual((code, calls), (0, ["docker-buildx|progon|inspect progon", "docker-buildx|progon|ls"]))

    def test_buildx_per_step_resources_are_refused_saying_why(self):
        # Measured on the VMs with moby/buildkit:v0.35.1-rootless: `--resource memory=64m` did not stop a RUN step
        # from holding 300 MB, as the daemon has no cgroup per step.
        environment = self.with_buildkit()
        for flag in (["--resource", "memory=3g"], ["--resource=cpu-quota=200000"]):
            with self.subTest(flag):
                code, calls = self.buildkit_docker(environment, "buildx", "build", *flag, "--load", ".")
                self.assertEqual((code, calls), (2, []))

    def test_docker_build_stays_a_classic_build_with_buildkit(self):
        environment = self.with_buildkit()
        code, calls = self.buildkit_docker(environment, "build", "-t", "app", ".")
        self.assertEqual((code, calls), (0, ["host-cli|0|build -t app ."]))

    def test_buildx_that_cannot_run_here_gives_way_to_the_image_docker_buildx(self):
        environment = self.with_buildkit()
        self.write(self.tools / "docker-buildx", "#!/nonexistent/ld-linux-x86-64.so.2\n")
        self.write(self.image_bin / "docker", self.BUILDX.format(name="image-docker"))
        code, calls = self.buildkit_docker(environment, "buildx", "build", ".")
        self.assertEqual((code, calls[-1]), (0, "image-docker|progon|buildx build ."))
        self.assertIn("image-docker|progon|buildx create --name progon --driver remote tcp://10.211.0.3:1234", calls)

    def test_buildx_without_any_runnable_buildx_says_why(self):
        environment = self.with_buildkit()
        self.write(self.tools / "docker-buildx", "#!/nonexistent/ld-linux-x86-64.so.2\n")
        code, calls = self.buildkit_docker(environment, "buildx", "build", ".")
        self.assertEqual((code, calls), (127, []))

    def test_without_any_runnable_cli_the_shim_says_why(self):
        self.write(self.host_cli, "#!/nonexistent/ld-linux-x86-64.so.2\n")
        code, calls, stderr = self.docker("ps")
        self.assertEqual((code, calls), (127, []))
        self.assertIn("the VM's Docker CLI cannot run in this image", stderr)


if __name__ == "__main__":
    unittest.main()
