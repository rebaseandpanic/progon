"""server.toml (protocol §2): required keys refuse with config_invalid, three keys have documented defaults."""

import os
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from progon_server import config, sourcestore
from progon_server.errors import ProgonError
from tests.support import SERVER_TOML


def document_without(*keys):
    document = tomllib.loads(SERVER_TOML)
    for key in keys:
        table, _, name = key.rpartition(".")
        target = document[table] if table else document
        del target[name]
    return document


class ConfigTest(unittest.TestCase):
    def test_every_required_key_is_refused_when_missing(self):
        required = ["reserve.cpu", "reserve.memory_mib", "reserve.disk_mib", "reclaim_image",
                    "runner_uid", "runner_gid", "logs_max_bytes"]
        for key in required:
            with self.subTest(key=key):
                with self.assertRaises(ProgonError) as caught:
                    config.parse(document_without(key))
                self.assertEqual(caught.exception.code, "config_invalid")
                self.assertEqual(caught.exception.details["key"], key)

    def test_documented_defaults_apply_when_keys_are_absent(self):
        parsed = config.parse(document_without("activation_seconds", "lease_grace_seconds", "retention_days"))
        self.assertEqual(parsed.activation_seconds, 900)
        self.assertEqual(parsed.lease_grace_seconds, 600)
        self.assertEqual(parsed.retention_days, 7)

    def test_wrong_types_are_refused(self):
        cases = {"runner_uid": "4321", "logs_max_bytes": 10, "reclaim_image": ""}
        for key, value in cases.items():
            with self.subTest(key=key):
                document = tomllib.loads(SERVER_TOML)
                document[key] = value
                with self.assertRaises(ProgonError) as caught:
                    config.parse(document)
                self.assertEqual(caught.exception.code, "config_invalid")

    def test_cpu_floor_is_a_share_from_0_to_1_and_half_by_default(self):
        self.assertEqual(config.parse(tomllib.loads(SERVER_TOML)).cpu_floor, 0.5)
        for value in (0, 0.25, 1):
            with self.subTest(value=value):
                document = tomllib.loads(SERVER_TOML)
                document["cpu_floor"] = value
                self.assertEqual(config.parse(document).cpu_floor, value)
        for value in (-0.1, 1.5, "0.5", True, float("nan"), float("inf")):
            with self.subTest(value=value):
                document = tomllib.loads(SERVER_TOML)
                document["cpu_floor"] = value
                with self.assertRaises(ProgonError) as caught:
                    config.parse(document)
                self.assertEqual((caught.exception.code, caught.exception.details["key"]),
                                 ("config_invalid", "cpu_floor"))

    def test_history_months_is_a_whole_number_of_at_least_one_and_six_by_default(self):
        self.assertEqual(config.parse(tomllib.loads(SERVER_TOML)).history_months, 6)
        for value in (1, 12):
            with self.subTest(value=value):
                document = tomllib.loads(SERVER_TOML)
                document["history_months"] = value
                self.assertEqual(config.parse(document).history_months, value)
        for value in (0, -1, 1.5, "6", True):
            with self.subTest(value=value):
                document = tomllib.loads(SERVER_TOML)
                document["history_months"] = value
                with self.assertRaises(ProgonError) as caught:
                    config.parse(document)
                self.assertEqual((caught.exception.code, caught.exception.details["key"]),
                                 ("config_invalid", "history_months"))

    def test_buildkit_image_is_optional_and_a_string_when_set(self):
        self.assertIsNone(config.parse(tomllib.loads(SERVER_TOML)).buildkit_image)
        document = tomllib.loads(SERVER_TOML)
        document["buildkit_image"] = "moby/buildkit:v0.35.1-rootless"
        self.assertEqual(config.parse(document).buildkit_image, "moby/buildkit:v0.35.1-rootless")
        document["buildkit_image"] = ""
        with self.assertRaises(ProgonError) as caught:
            config.parse(document)
        self.assertEqual((caught.exception.code, caught.exception.details["key"]), ("config_invalid", "buildkit_image"))

    def test_source_store_keys_default_off_with_the_documented_values(self):
        parsed = config.parse(tomllib.loads(SERVER_TOML))
        self.assertIs(parsed.source_store_enabled, False)
        self.assertEqual((parsed.source_fallback_bytes, parsed.source_keep_seconds, parsed.source_store_max_bytes),
                         (33554432, 86400, 21474836480))
        with mock.patch.dict(os.environ, {"HOME": "/home/progon-test"}):
            self.assertEqual(sourcestore.configured_path(parsed),
                             Path("/home/progon-test/.local/state/progon-source-store"))

    def test_source_store_keys_take_valid_values(self):
        document = tomllib.loads(SERVER_TOML)
        document.update(source_store_enabled=True, source_store="/srv/progon-source-store", source_fallback_bytes=0,
                        source_keep_seconds=0, source_store_max_bytes=0)
        parsed = config.parse(document)
        self.assertIs(parsed.source_store_enabled, True)
        self.assertEqual(sourcestore.configured_path(parsed), Path("/srv/progon-source-store"))
        self.assertEqual((parsed.source_fallback_bytes, parsed.source_keep_seconds, parsed.source_store_max_bytes),
                         (0, 0, 0))

    def test_source_store_keys_refuse_wrong_values(self):
        cases = [("source_store_enabled", "true"), ("source_store_enabled", 1),
                 ("source_store", "relative/store"), ("source_store", ""),
                 ("source_fallback_bytes", -1), ("source_keep_seconds", -1), ("source_store_max_bytes", -1),
                 ("source_fallback_bytes", 1.5), ("source_keep_seconds", True), ("source_store_max_bytes", "20")]
        for key, value in cases:
            with self.subTest(key=key, value=value):
                document = tomllib.loads(SERVER_TOML)
                document[key] = value
                with self.assertRaises(ProgonError) as caught:
                    config.parse(document, "/srv/root/server.toml")
                self.assertEqual((caught.exception.code, caught.exception.details),
                                 ("config_invalid", {"path": "/srv/root/server.toml", "key": key}))

    def test_missing_reserve_table_is_refused(self):
        document = tomllib.loads(SERVER_TOML)
        del document["reserve"]
        with self.assertRaises(ProgonError) as caught:
            config.parse(document)
        self.assertEqual(caught.exception.code, "config_invalid")


if __name__ == "__main__":
    unittest.main()
