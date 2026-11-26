"""The docker CLI wrapper: what counts as an absent object."""

import subprocess
import unittest
from unittest import mock

from progon_server.docker import Docker
from progon_server.errors import ProgonError


def completed(returncode, stderr=b"", stdout=b""):
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)


class AbsentObjectTest(unittest.TestCase):
    def inspect(self, method, stderr):
        with mock.patch("subprocess.run", return_value=completed(1, stderr)):
            return getattr(Docker(), method)("x")

    def test_every_kind_the_daemon_words_as_absent_is_none(self):
        # Wordings of docker 29 / 26: the volume one is lower case (that left a release cleanup_pending, progon-13).
        for method, stderr in (("inspect_volume", b"Error response from daemon: get x: no such volume"),
                               ("inspect_container", b"Error response from daemon: No such container: x"),
                               ("inspect_network", b"Error response from daemon: network x not found"),
                               ("image_inspect", b"Error response from daemon: No such image: x")):
            with self.subTest(method):
                self.assertIsNone(self.inspect(method, stderr))

    def test_any_other_failure_is_still_a_docker_error(self):
        with self.assertRaises(ProgonError) as caught:
            self.inspect("inspect_volume", b"Error response from daemon: permission denied")
        self.assertEqual(caught.exception.code, "docker_error")


if __name__ == "__main__":
    unittest.main()
