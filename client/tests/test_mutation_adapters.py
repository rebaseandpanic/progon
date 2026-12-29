"""Mutation adapters: real reports and logs of the samples in tests/samples.

- gomutants 0.7.3 over go-mutation, StrykerJS 10.0 over js-stryker,
  Stryker.NET 5.1 over dotnet-mutation, mutmut 3.9.0 over python-mutation.
- stryker-js/progress-append-only.log holds the progress lines of a longer
  StrykerJS run (the sample finishes before the reporter prints any).

Each sample tests its `sign`/`Sign` function without the zero case and its
clamp boundaries without equal values, so the boundary mutants there survive.
"""

import codecs
import contextlib
import hashlib
import io
import json
import locale
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock
from pathlib import Path

from progon import live, model, resume, state, summary
from progon.adapters.gomutants import GomutantsAdapter, no_space_line
from progon.adapters.mutmut import SUPPORTED_VERSIONS, MutmutAdapter
from progon.adapters.stryker_js import INCREMENTAL, StrykerJsAdapter
from progon.adapters.stryker_net import StrykerNetAdapter
from progon.errors import NothingToMutate, UsageError
from progon.script import _progress_function


def sha256_of(text):
    """`sha256:<hex>` of a text's UTF-8: the digest a fingerprint keeps of a text, computed here on its own."""
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


FIXTURES = Path(__file__).parent / "fixtures" / "mutation"
SAMPLES = Path(__file__).parent / "samples"


def survivors(mutation):
    return {(m["file"], m["location"]["start"]["line"]) for m in mutation["mutants"] if m["status"] == "Survived"}


class GomutantsTest(unittest.TestCase):
    def test_report_paths_are_module_relative_and_boundaries_survive(self):
        _, _, mutation = GomutantsAdapter().collect(FIXTURES / "gomutants", {}, {})
        self.assertEqual({m["file"] for m in mutation["mutants"]}, {"calc/calc.go"})
        # Clamp boundaries (lines 5, 8) and Sign around zero (lines 16, 19).
        self.assertTrue({("calc/calc.go", 5), ("calc/calc.go", 8), ("calc/calc.go", 16), ("calc/calc.go", 19)}
                        <= survivors(mutation))

    def test_missing_report_is_no_mutation_result(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        self.assertIsNone(GomutantsAdapter().collect(directory, {}, {})[2])

    def test_the_steps_announced_by_an_unended_line_are_phases_that_log_nothing(self):
        # (progon-345) gomutants writes `Measuring baseline...` and ends that line when the baseline is over; the
        # progress filter passes whole lines, so the activity line is the one before. Each real console is read as the
        # live reads see it, line after line: wherever the console stops inside a step, the phase is that step.
        steps = {"Collecting coverage...": "gomutants' coverage run", "Measuring baseline...":
                 "gomutants' baseline test run", "Building per-test coverage map...": "gomutants' per-test coverage map"}
        adapter = GomutantsAdapter()
        seen = set()
        for sample in ("gomutants", "gomutants-acts", "gomutants-baseline", "initial-run/gomutants"):
            text = (FIXTURES / sample / "stream.log").read_text()
            text = text.replace("\tcoverage: 86.7% of statements\n", "\tcoverage: 86.7% of statements\n"
                                "ok  \texample.com/mgo/other\t13m1.5s\tcoverage: 10.0% of statements\n")
            current, whole = None, 0  # the phase, and the end of the whole lines read so far
            for end in range(1, len(text) + 1):
                if text[end - 1] == "\n":
                    line = text[whole:end - 1]
                    whole = end
                    current = adapter.quiet_phase("test: " + line, current)
                    continue
                unended = text[whole:end]
                if unended in steps:
                    self.assertEqual(current, steps[unended], "%s, before %r" % (sample, unended))
                    seen.add((sample, unended))
            self.assertIsNone(current, sample)  # the console's end: no step runs
        self.assertEqual(len(seen), 9, sorted(seen))  # each sample's steps up to the one it failed in
        # gomutants' error, a mutant or another stage ends a phase; no line keeps it
        for line in ("test: gomutants: baseline test failed: exit status 1", "finalize: copying the report",
                     "test:   [1/33] KILLED calc.go:5:7 < → >= (324ms)"):
            self.assertIsNone(adapter.quiet_phase(line, "gomutants' baseline test run"), line)
        self.assertEqual(adapter.quiet_phase(None, "gomutants' baseline test run"), "gomutants' baseline test run")
        # the live reads see a line every few seconds: a coverage run first seen at a package's result is one
        for line in ("Collecting coverage...ok  \texample.com/mgo/calc\t0.002s\tcoverage: 84.6% of statements",
                     "ok  \texample.com/mgo/other\t13m1.5s\tcoverage: 10.0% of statements",
                     "FAIL\texample.com/mgo/calc\t0.002s"):
            self.assertEqual(adapter.quiet_phase("test: " + line), "gomutants' coverage run", line)
        # only the stages that run gomutants: a preparation's `done (2s)` is no baseline, and another stage ends one
        self.assertIsNone(adapter.quiet_phase("prepare: done (2s)"))
        self.assertIsNone(adapter.quiet_phase("finalize: copying the report", "gomutants' coverage run"))
        self.assertEqual(adapter.quiet_phase("baseline:  done (1.3s)"), "gomutants' baseline test run")
        # a package with functions and no tests prints its coverage alone, first seen or not; then the baseline
        for current in (None, "gomutants' coverage run"):
            self.assertEqual(adapter.quiet_phase("test: \texample.com/mgo/notests\t\tcoverage: 0.0% of statements",
                                                 current), "gomutants' coverage run")
        self.assertEqual(adapter.quiet_phase("test:  done (13m2s)", "gomutants' coverage run"),
                         "gomutants' baseline test run")
        # a run with cached outcomes prints the cache's line between the discovery and the per-test map
        for current in (None, "gomutants' coverage run", "gomutants' per-test coverage map"):
            self.assertEqual(adapter.quiet_phase("test: Cache: 12 mutant outcomes reused", current),
                             "gomutants' per-test coverage map", current)
        self.assertIsNone(adapter.quiet_phase("test:   [13/33] KILLED calc.go:5:7 < → >= (324ms)",
                                              "gomutants' per-test coverage map"))
        # `progon status` names it where it would say no progress
        state = {"phase": "test", "idle_seconds": 1500, "quiet_phase": "gomutants' baseline test run",
                 "activity": "test:  done (13m2s)"}
        self.assertIn("in gomutants' baseline test run for 25m, which logs no progress", live.status_text(state))


GOMUTANTS_SIGTERM = FIXTURES / "gomutants-sigterm"  # gomutants v0.7.4, SIGTERM after 18 of 41 mutants were tested
GOMUTANTS_ACTS = FIXTURES / "gomutants-acts"  # gomutants v0.7.4: 7 go test processes killed by SIGKILL (INFRA ERROR)
# gomutants v0.7.5 over client/tests/samples/go-mutation-baseline: its baseline (the second run of the tests) failed
GOMUTANTS_BASELINE = FIXTURES / "gomutants-baseline"
# the channel decision of a run whose profile sets a --cache of its own: the only one the runner turns off
OWN_CACHE_OFF = "disabled: the profile's args set --cache=own.json: the project's cache, not one progon reads"


class GomutantsPartialCase(unittest.TestCase):
    def copy(self, fixture, without=()):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        report = directory / "results" / "gomutants"  # as in a run directory: results/, src/ next to it
        shutil.copytree(fixture, report)
        for name in without:
            (report / name).unlink()
        return report

    def collect(self, report, export=None):
        return GomutantsAdapter().collect(report, {}, {"targets": []}, export)[2]

    @staticmethod
    def counts(mutation):
        result = {}
        for mutant in mutation["mutants"]:
            key = (mutant["status"], mutant.get("pendingReason"))
            result[key] = result.get(key, 0) + 1
        return result


class GomutantsSourcesTest(GomutantsPartialCase):
    """The Stryker report, else gomutants' own report, else the run's cache, else the counter (D1)."""

    def test_the_stryker_report_goes_first(self):
        report = self.copy(GOMUTANTS_SIGTERM)
        own = json.loads((report / "gomutants.json").read_text())
        for entry in own["files"]:
            for item in entry["mutations"]:
                item["status"] = "KILLED"
        (report / "gomutants.json").write_text(json.dumps(own))
        mutation = self.collect(report)
        self.assertEqual((mutation["source"], mutation["completeness"]), ("final", "partial"))
        # a SIGTERM's unmeasured mutants: nothing shows their attempts did not start (gomutants runs several at once)
        self.assertEqual(self.counts(mutation), {("Pending", "result lost"): 23, ("Killed", None): 12,
                                                 ("Survived", None): 6, ("NoCoverage", None): 3})
        self.assertEqual(mutation["plan_size"], 44)  # `44 found`, the 44 the report lists

    def test_gomutants_own_report_with_pending_mutants_is_partial(self):
        mutation = self.collect(self.copy(GOMUTANTS_SIGTERM, without=["mutation.json"]))
        self.assertEqual((mutation["source"], mutation["completeness"]), ("final", "partial"))
        self.assertEqual(self.counts(mutation)[("Pending", "result lost")], 23)
        self.assertEqual({m["file"] for m in mutation["mutants"]}, {"calc/calc.go"})
        self.assertEqual(mutation["plan_size"], 44)  # its mutants_total

    def test_gomutants_own_report_gives_each_mutant_its_edit(self):
        report = self.copy(GOMUTANTS_SIGTERM, without=["mutation.json"])
        own = {m["id"]: m for m in json.loads((report / "gomutants.json").read_text())["files"][0]["mutations"]}
        mutation = self.collect(report)
        self.assertTrue(mutation["mutants"])
        for mutant in mutation["mutants"]:
            self.assertEqual(mutant.get("replacement"), own[mutant["id"]]["replacement"], mutant["status"])

    def test_the_plan_leaves_ignored_mutants_out(self):
        from progon.adapters.gomutants import plan_of
        mutants = [{"status": "Killed"}, {"status": "Ignored"}, {"status": "Survived"}]
        self.assertEqual(plan_of(mutants, 0, 2), (2, 0))
        self.assertEqual(plan_of(mutants, 1, None), (3, 1))

    def test_the_cache_and_the_console_give_the_edit_the_type_and_errors(self):
        report = self.copy(GOMUTANTS_SIGTERM, without=["mutation.json", "gomutants.json"])
        types = {}  # (place, edit): the types of its entries (two mutators can make one edit at one place)
        for e in json.loads((report / "gomutants-run-cache.json").read_text())["entries"]:
            types.setdefault((e["line"], e["col"], e["replacement"]), set()).add(e["type"])
        mutation = self.collect(report)
        self.assertEqual(self.counts(mutation), {("Killed", None): 12, ("Survived", None): 6})  # the cache's 18
        for mutant in mutation["mutants"]:
            start = mutant["location"]["start"]
            self.assertIn(mutant["mutatorName"], types[(start["line"], start["column"], mutant["replacement"])])
        allowed = {"id", "file", "mutatorName", "status", "location", "replacement", "statusReason", "sourceLine",
                   "pendingReason"}
        self.assertEqual({k for m in mutation["mutants"] for k in m} - allowed, set())  # no working field leaks
        # the console's INFRA ERROR results the cache did not have: RuntimeErrors, then the killed test runs' signal
        acts = self.collect(self.copy(GOMUTANTS_ACTS, without=["mutation.json", "gomutants.json"]))
        self.assertEqual(acts["source"], "per-mutant")
        self.assertTrue(any(m["status"] in ("RuntimeError", "Pending") and m.get("pendingReason") != "result lost"
                            for m in acts["mutants"]), self.counts(acts))
        self.assertEqual({k for m in acts["mutants"] for k in m} - allowed, set())

    def test_m_of_gomutants_own_report_counts_what_it_does_not_list(self):
        report = self.copy(GOMUTANTS_SIGTERM, without=["mutation.json"])
        own = json.loads((report / "gomutants.json").read_text())
        own["files"][0]["mutations"] = own["files"][0]["mutations"][:40]  # mutants_total stays 44
        (report / "gomutants.json").write_text(json.dumps(own))
        mutation = self.collect(report)
        self.assertEqual((mutation["plan_size"], mutation["unlisted"], mutation["completeness"]), (44, 4, "partial"))

    def test_an_unreadable_record_of_gomutants_own_report_is_a_known_loss(self):
        report = self.copy(GOMUTANTS_SIGTERM, without=["mutation.json"])
        own = json.loads((report / "gomutants.json").read_text())
        mutations = own["files"][0]["mutations"]
        for item in mutations:
            if item["status"] == "PENDING":
                item["status"] = "LIVED"  # a whole run: its records all measured
        mutations[0]["status"] = "NO SUCH STATUS"
        del mutations[1]["id"]
        (report / "gomutants.json").write_text(json.dumps(own))
        mutation = self.collect(report)
        self.assertEqual(mutation["completeness"], "partial")
        statuses = {m["id"]: (m["status"], m.get("pendingReason")) for m in mutation["mutants"]}
        self.assertEqual(statuses[mutations[0]["id"]], ("Pending", "result lost"))
        lost = next(m for m in mutation["mutants"] if m["id"] == mutations[0]["id"])
        self.assertIn("statusReason", lost)  # why it is lost, with the mutant
        self.assertEqual((mutation["unlisted"], mutation["unreadable"]), (1, 2))

    def test_the_cache_gives_what_was_measured_and_the_plan_from_the_console(self):
        mutation = self.collect(self.copy(GOMUTANTS_SIGTERM, without=["mutation.json", "gomutants.json"]))
        self.assertEqual((mutation["source"], mutation["completeness"]), ("per-mutant", "partial"))
        self.assertEqual(self.counts(mutation), {("Killed", None): 12, ("Survived", None): 6})
        self.assertEqual((mutation["plan_size"], mutation["unlisted"]), (44, 26))  # `44 found`
        self.assertEqual({m["file"] for m in mutation["mutants"]}, {"calc/calc.go"})

    def test_a_console_result_the_cache_had_not_written_is_lost_with_its_identity(self):
        report = self.copy(GOMUTANTS_SIGTERM, without=["mutation.json", "gomutants.json"])
        cache = json.loads((report / "gomutants-run-cache.json").read_text())
        gone = cache["entries"][-2:]
        cache["entries"] = cache["entries"][:-2]
        (report / "gomutants-run-cache.json").write_text(json.dumps(cache))
        mutation = self.collect(report)
        lost = [m for m in mutation["mutants"] if m.get("pendingReason") == "result lost"]
        self.assertEqual(sorted((m["location"]["start"]["line"], m["location"]["start"]["column"]) for m in lost),
                         sorted((e["line"], e["col"]) for e in gone))
        self.assertEqual({m["file"] for m in lost}, {"calc/calc.go"})
        self.assertEqual(mutation["unlisted"], 44 - 18)

    def test_a_lost_result_is_the_edit_the_cache_lacks_at_a_place_of_two(self):
        # calc.go:5:7 has `< → <=` (printed first) and `< → >=`; the cache lost the first one's entry
        report = self.copy(GOMUTANTS_SIGTERM, without=["mutation.json", "gomutants.json"])
        cache = json.loads((report / "gomutants-run-cache.json").read_text())
        cache["entries"] = [e for e in cache["entries"] if (e["line"], e["col"], e["replacement"]) != (5, 7, "<=")]
        (report / "gomutants-run-cache.json").write_text(json.dumps(cache))
        mutation = self.collect(report)
        lost = [m for m in mutation["mutants"] if m.get("pendingReason") == "result lost"]
        self.assertEqual([(m["location"]["start"]["line"], m.get("replacement")) for m in lost], [(5, "<=")])
        kept = [m for m in mutation["mutants"] if m["location"]["start"] == {"line": 5, "column": 7}
                and m["status"] != "Pending"]
        self.assertEqual([(m["replacement"], m["status"]) for m in kept], [(">=", "Killed")])

    def test_a_console_line_two_edits_of_its_place_fit_takes_neither(self):
        # calc.go:5:12: an edit of several lines, its console line `{` alone; a second edit of the same first line
        report = self.copy(GOMUTANTS_SIGTERM, without=["mutation.json", "gomutants.json"])
        cache = json.loads((report / "gomutants-run-cache.json").read_text())
        branch = next(e for e in cache["entries"] if (e["line"], e["col"]) == (5, 12))
        cache["entries"].append(dict(branch, replacement="{ _ = 1 }", type="BRANCH_IF_OTHER"))
        (report / "gomutants-run-cache.json").write_text(json.dumps(cache))
        mutation = self.collect(report)
        self.assertIn("could not be told from another edit", mutation["incomplete_reason"])
        self.assertNotIn("result lost", {m.get("pendingReason") for m in mutation["mutants"]})

    def test_a_run_that_died_before_its_first_mutant_measured_none_of_a_known_plan(self):
        report = self.copy(GOMUTANTS_SIGTERM, without=["mutation.json", "gomutants.json"])
        cache = json.loads((report / "gomutants-run-cache.json").read_text())
        cache["entries"] = []
        (report / "gomutants-run-cache.json").write_text(json.dumps(cache))
        stream = (report / "stream.log").read_text()
        (report / "stream.log").write_text(stream[:stream.index("  [1/41]")])
        mutation = self.collect(report)
        self.assertEqual((mutation["mutants"], mutation["plan_size"], mutation["unlisted"]), ([], 44, 44))
        self.assertEqual(mutation["completeness"], "partial")

    def test_without_reports_and_cache_the_counter_is_left(self):
        report = self.copy(GOMUTANTS_SIGTERM, without=["mutation.json", "gomutants.json", "gomutants-run-cache.json"])
        (report.parent / "progon").mkdir()
        (report.parent / "progon" / "mutants.tsv").write_text("18\t41\t6\n")
        mutation = self.collect(report)
        self.assertEqual((mutation["completeness"], mutation["done"], mutation["plan_size"]), ("counter", 18, 41))

    def test_with_nothing_kept_on_the_way_and_nothing_left_the_reason_stays(self):
        report = self.copy(GOMUTANTS_SIGTERM, without=["mutation.json", "gomutants.json", "gomutants-run-cache.json"])
        (report / "progon-channel.txt").write_text(OWN_CACHE_OFF + "\n")
        mutation = self.collect(report)
        self.assertEqual((mutation["completeness"], mutation["mutants"]), ("none", []))
        self.assertIn("own.json", mutation["incomplete_reason"])
        self.assertFalse(mutation.get("notes"))  # one line

    def test_a_cache_of_another_format_is_not_read_when_the_run_died_and_the_reason_names_the_version(self):
        # (progon-356) the runner keeps the cache on for every version; one whose fields are not those progon reads
        # gives no mutant: its results stay unread, as for a cache that was turned off, and the reason says why
        report = self.copy(GOMUTANTS_SIGTERM, without=["mutation.json", "gomutants.json"])
        (report / "progon-channel.txt").write_text("enabled\n")
        (report / "gomutants-version.txt").write_text("gomutants v9.0.0 (commit: none)\n")
        cache = json.loads((report / "gomutants-run-cache.json").read_text())
        self.assertIsNone(self.collect(report).get("notes"))  # the format it reads: its mutants, no note
        for change, named in ((lambda e: e.update(status="SKIPPED"), "'SKIPPED'"),
                              (lambda e: e.update(line="7"), "line"), (lambda e: e.pop("replacement"), "replacement")):
            entries = [dict(e) for e in cache["entries"]]
            change(entries[0])
            (report / "gomutants-run-cache.json").write_text(json.dumps(dict(cache, entries=entries)))
            with self.subTest(named=named):
                mutation = self.collect(report)
                self.assertEqual(mutation["mutants"], [])
                self.assertIn("the cache gomutants v9.0.0 wrote is not in a format progon reads",
                              mutation["incomplete_reason"])
                self.assertIn(named, mutation["incomplete_reason"])

    def test_a_full_disk_is_named_in_the_reason_beside_the_counter_it_left(self):
        # (progon-271) a run whose disk filled up: no report, no cache kept on the way; what ran out is said in the
        # words of what hit it, which name the file and so the disk
        full = "go: writing /work/home/.cache/go-build/ab/ab12-d: write /work/home/.cache/go-build/ab/ab12-d: " \
               "no space left on device"
        report = self.copy(GOMUTANTS_SIGTERM, without=["mutation.json", "gomutants.json", "gomutants-run-cache.json"])
        (report / "progon-channel.txt").write_text(OWN_CACHE_OFF + "\n")
        (report / "stream.log").write_text((report / "stream.log").read_text() + full + "\n")
        (report.parent / "progon").mkdir()
        (report.parent / "progon" / "mutants.tsv").write_text("18\t41\t6\n")
        mutation = self.collect(report)
        self.assertEqual((mutation["completeness"], mutation["done"], mutation["plan_size"]), ("counter", 18, 41))
        self.assertIn("the disk under the run filled up (%s)" % full, mutation["incomplete_reason"])
        self.assertIn("own.json", mutation["incomplete_reason"])
        # the tool's own report arrived whole: the full disk is a note, and the result stays as it is
        report = self.copy(GOMUTANTS_SIGTERM)
        (report / "stream.log").write_text((report / "stream.log").read_text() + full + "\n")
        whole = self.collect(self.copy(GOMUTANTS_SIGTERM))
        mutation = self.collect(report)
        self.assertEqual((mutation["completeness"], len(mutation["mutants"])),
                         (whole["completeness"], len(whole["mutants"])))
        self.assertIn("gomutants: the disk under the run filled up (%s)" % full, mutation["notes"])

    def test_a_full_disk_before_any_mutant_stays_the_tools_failure(self):
        # gomutants stopped before its mutants: no mutation result, as for any fatal error then (the run's stage
        # quotes the tool's error line), whatever the line says
        report = self.copy(GOMUTANTS_BASELINE)
        (report / "stream.log").write_text((report / "stream.log").read_text() +
                                           "go: write /tmp/go-build1/b001/x: no space left on device\n")
        self.assertIsNone(GomutantsAdapter().collect(report, {}, {"targets": []})[2])
        # nor after it found them, before it measured one (its coverage map, built first, writes test binaries)
        (report / "stream.log").write_text("Discovering mutants... 41 found\n" + (report / "stream.log").read_text())
        for channel in ("enabled", OWN_CACHE_OFF):
            with self.subTest(channel=channel):
                (report / "progon-channel.txt").write_text(channel + "\n")
                self.assertIsNone(GomutantsAdapter().collect(report, {}, {"targets": []})[2])

    def test_a_full_disk_before_any_mutant_of_a_baseline_run_stays_the_tools_failure(self):
        # a --baseline run starts with the kept cache in its results: when nothing of it was reused (gomutants prints
        # no `reused` line then) and the disk filled up before the first mutant, that cache holds no result of this run
        report = self.copy(GOMUTANTS_SIGTERM, without=["mutation.json", "gomutants.json", "gomutants-run-cache.json"])
        cache = (GOMUTANTS_SIGTERM / "gomutants-run-cache.json").read_text()
        for kept in (report.parent / "progon" / "state", report.parent.parent / "src" / ".progon-run" / "state"):
            kept.mkdir(parents=True)
            (kept / "gomutants-cache.json").write_text(cache)
        (report / "stream.log").write_text("Discovering mutants... 44 found\n"
                                           "go: write /tmp/go-build1/b001/x: no space left on device\n")
        (report / "progon-channel.txt").write_text("enabled\n")
        self.assertIsNone(GomutantsAdapter().collect(report, {}, {"targets": [], "baseline": True})[2])

    def test_a_full_disk_keeps_what_the_run_s_cache_recovered_and_an_infra_error_is_no_measurement(self):
        # the console's lines of the mutants lost (the disk under it full), its own cache still has one of them
        report = self.copy(GOMUTANTS_SIGTERM, without=["mutation.json", "gomutants.json", "gomutants-run-cache.json"])
        cache = json.loads((GOMUTANTS_SIGTERM / "gomutants-run-cache.json").read_text())
        killed = [e for e in cache["entries"] if e.get("status") == "KILLED"][:1]
        self.assertEqual(len(killed), 1)
        (report / "gomutants-run-cache.json").write_text(json.dumps(dict(cache, entries=killed)))
        (report / "stream.log").write_text("Discovering mutants... 44 found\n"
                                           "go: write /tmp/go-build1/b001/x: no space left on device\n")
        (report / "progon-channel.txt").write_text("enabled\n")
        mutation = GomutantsAdapter().collect(report, {}, {"targets": []})[2]
        self.assertIsNotNone(mutation)
        self.assertEqual(model.measured_counts(mutation)["killed"], 1)
        self.assertIn("the disk under the run filled up", mutation["incomplete_reason"])
        # an INFRA ERROR measured nothing: with no other trace the run is the tool's failure
        report = self.copy(GOMUTANTS_BASELINE)
        (report / "stream.log").write_text("Discovering mutants... 2 found\n"
                                           "  [1/2] INFRA ERROR calc.go:3:1 + \u2192 - (5ms)\n"
                                           "go: write /tmp/go-build1/b001/x: no space left on device\n")
        self.assertIsNone(GomutantsAdapter().collect(report, {}, {"targets": []})[2])

    def test_a_mutants_line_that_says_no_space_left_is_not_a_full_disk(self):
        # a mutant's change is the project's own text, which may handle ENOSPC
        self.assertIsNone(no_space_line('  [3/9] LIVED disk.go:7:9 "no space left on device" → "" (12ms)\n'))
        # nor the source lines a multi-line change prints below its record
        self.assertIsNone(no_space_line('  [4/9] LIVED disk.go:9:2 {\n\treturn errors.New("no space left on device")\n'
                                        '} → {} (9ms)\n'))
        # an error's shape included, up to the line its duration ends; the console's own error after it is one
        record = '  [4/9] LIVED disk.go:9:2 {\n\t// write /cache: no space left on device\n} → {} (1.003s)\n'
        # a line of the original that ends in a duration does not end the record: the arrow comes first
        self.assertIsNone(no_space_line('  [5/9] LIVED disk.go:20:2 {\n\t// wait (1s)\n'
                                        '\t// write /cache: no space left on device\n} → {} (3ms)\n'))
        self.assertIsNone(no_space_line(record))
        self.assertEqual(no_space_line(record + "go: write /tmp/x: no space left on device\n"),
                         "go: write /tmp/x: no space left on device")
        self.assertEqual(no_space_line("[3/9] KILLED a.go:1:2 x → y (1ms)\nwrite out: no space left on device\n"),
                         "write out: no space left on device")

    def test_a_fatal_error_before_any_mutant_reads_alike_whether_the_cache_is_read_or_not(self):
        # gomutants stopped before its mutants (its baseline failed): nothing could have been kept on the way, so a
        # cache progon does not read leaves no mutation result either, and the run is the tool's failure
        collected = []
        for channel in ("enabled", OWN_CACHE_OFF):
            report = self.copy(GOMUTANTS_BASELINE)
            (report / "progon-channel.txt").write_text(channel + "\n")
            collected.append(GomutantsAdapter().collect(report, {}, {"targets": []}))
        self.assertIsNone(collected[0][2])
        self.assertEqual(collected[1], collected[0])

    def test_a_kept_cache_is_no_result_of_a_run_that_stopped_before_its_mutants(self):
        # a --baseline run is given the kept cache before gomutants starts: when gomutants stops before its first
        # mutant, that cache holds the earlier run's results, not this run's, whether progon reads the cache or not
        cache = (GOMUTANTS_SIGTERM / "gomutants-run-cache.json").read_text()
        collected = []
        for channel in ("enabled", OWN_CACHE_OFF):
            report = self.copy(GOMUTANTS_BASELINE)
            (report / "progon-channel.txt").write_text(channel + "\n")
            for directory in (report.parent / "progon" / "state", report.parent.parent / "src" / ".progon-run" / "state"):
                directory.mkdir(parents=True)
                (directory / "gomutants-cache.json").write_text(cache)
            collected.append(GomutantsAdapter().collect(report, {}, {"targets": [], "baseline": True}))
        self.assertIsNone(collected[0][2])
        self.assertEqual(collected[1], collected[0])

    def test_a_cache_that_changed_while_read_is_partial_with_the_reason(self):
        from progon.adapters.base import Export
        report = self.copy(GOMUTANTS_SIGTERM, without=["mutation.json", "gomutants.json"])
        marker = {"declared": [], "exported": 0, "skipped": [], "limit_hit": None, "failed": None,
                  "changed": ["results/gomutants/gomutants-run-cache.json"]}
        mutation = self.collect(report, Export(sent=True, marker=marker))
        self.assertEqual(mutation["completeness"], "partial")
        self.assertIn("changed while it was read", mutation["incomplete_reason"])

    def test_a_final_report_that_changed_while_read_is_partial(self):
        from progon.adapters.base import Export
        report = self.copy(FIXTURES / "gomutants")
        self.assertEqual(model.completeness(self.collect(report)), "complete")
        for name in ("mutation.json", "stream.log"):
            with self.subTest(changed=name):
                marker = {"declared": [], "exported": 0, "skipped": [], "limit_hit": None, "failed": None,
                          "changed": ["results/gomutants/" + name]}
                mutation = self.collect(report, Export(sent=True, marker=marker))
                self.assertEqual(mutation["completeness"], "partial")
                self.assertIn(name, mutation["incomplete_reason"])

    def baseline_death(self, reused_line, retested=False, restored_text=None, export=None):
        """A --baseline run that died: results/progon/state/gomutants-cache.json holds five entries of the cache it
        was given (in the snapshot) and thirteen it wrote. Unless `retested`, the console shows only the thirteen;
        `reused_line`, gomutants' own count of what it reused."""
        report = self.copy(GOMUTANTS_SIGTERM, without=["mutation.json", "gomutants.json", "gomutants-run-cache.json"])
        cache = json.loads((GOMUTANTS_SIGTERM / "gomutants-run-cache.json").read_text())
        entries = cache["entries"]
        # A retest with an unchanged outcome needs a full console edit to establish its identity.
        restored = dict(cache, entries=[entries[i] for i in (0, 1, 3, 4, 5)] if retested else entries[:5])
        (report.parent / "progon" / "state").mkdir(parents=True)
        (report.parent / "progon" / "state" / "gomutants-cache.json").write_text(json.dumps(cache))
        snapshot = report.parent.parent / "src" / ".progon-run" / "state"
        snapshot.mkdir(parents=True)
        (snapshot / "gomutants-cache.json").write_text(restored_text or json.dumps(restored))
        lines = (report / "stream.log").read_text().splitlines(keepends=True)
        if not retested:
            # the console lines of the five given entries' edits (reused, so not tested)
            # (an edit of several lines shows its first line alone)
            given = [("%s:%d:%d %s \u2192 %s " % (e["rel_file"], e["line"], e["col"], e["original"], e["replacement"]))
                     if "\n" not in e["original"] else
                     "%s:%d:%d %s\n" % (e["rel_file"], e["line"], e["col"], e["original"].splitlines()[0])
                     for e in restored["entries"]]
            lines = [l for l in lines if not any(g in l for g in given)]
        if reused_line:
            lines.insert(5, reused_line + "\n")
        (report / "stream.log").write_text("".join(lines))
        (report / "progon-channel.txt").write_text("enabled\n")
        return GomutantsAdapter().collect(report, {}, {"targets": [], "baseline": True}, export)[2]

    def test_a_kept_cache_that_changed_while_read_is_named(self):
        # the kept cache is the input of a baseline run that died: its change while read is named as it is
        from progon.adapters.base import Export
        kept = "results/progon/state/gomutants-cache.json"

        def export(changed):
            return Export(sent=True, marker={"declared": [], "exported": 0, "skipped": [], "limit_hit": None,
                                             "failed": None, "changed": changed})
        line = "Cache: 5 mutant outcomes reused"
        quiet = self.baseline_death(line, export=export([]))
        changed = self.baseline_death(line, export=export([kept]))
        self.assertEqual((quiet["completeness"], changed["completeness"]), ("partial", "partial"))
        named = kept[len("results/"):]  # named relative to the results directory
        self.assertNotIn(named, quiet.get("incomplete_reason") or "")
        self.assertIn(named, changed["incomplete_reason"])
        self.assertEqual(model.measured_counts(changed), model.measured_counts(quiet))  # the same results

    def test_a_baseline_run_that_died_counts_the_results_gomutants_says_it_reused(self):
        mutation = self.baseline_death("Cache: 5 mutant outcomes reused")
        counts = model.measured_counts(mutation)
        self.assertEqual((counts["measured"], counts["plan_size"], mutation["reused"]), (18, 44, 5))
        self.assertEqual(counts["not_measured"], 26)

    def test_a_result_tested_again_and_equal_to_a_given_one_is_this_run_s(self):
        mutation = self.baseline_death("Cache: 0 mutant outcomes reused", retested=True)
        self.assertNotIn("result lost", {m.get("pendingReason") for m in mutation["mutants"]})
        self.assertEqual(model.measured_counts(mutation)["measured"], 18)

    def test_a_baseline_run_whose_reuse_cannot_be_told_gives_no_counts(self):
        for reused_line, restored_text in ((None, None), ("Cache: 3 mutant outcomes reused", None),
                                           ("Cache: 5 mutant outcomes reused", "{not json")):
            with self.subTest(reused=reused_line, restored=restored_text):
                mutation = self.baseline_death(reused_line, restored_text=restored_text)
                self.assertEqual((mutation["completeness"], mutation["mutants"]), ("none", []))
                self.assertTrue(mutation["incomplete_reason"])

    def test_an_input_not_used_that_changed_leaves_the_final_report_whole(self):
        from progon.adapters.base import Export
        report = self.copy(FIXTURES / "gomutants")
        marker = {"declared": [], "exported": 0, "skipped": [], "limit_hit": None, "failed": None,
                  "changed": ["results/gomutants/gomutants-run-cache.json", "results/gomutants/gomutants.json"]}
        self.assertEqual(model.completeness(self.collect(report, Export(sent=True, marker=marker))), "complete")

    def test_r_is_what_gomutants_took_from_its_cache(self):
        report = self.copy(GOMUTANTS_SIGTERM)
        (report / "progon-channel.txt").write_text("enabled\n")
        self.assertEqual(self.collect(report)["reused"], 0)  # the run's own cache is new
        with open(report / "stream.log", "a") as handle:
            handle.write("Cache: 7 mutant outcomes reused\n")
        self.assertEqual(self.collect(report)["reused"], 7)


class GomutantsKillTest(GomutantsPartialCase):
    """INFRA ERROR: a go test killed by a SIGKILL gomutants did not send, bound by the console line at the mutant's
    place (only bound evidence changes a status)."""

    def test_each_killed_test_process_makes_its_mutant_pending_signal(self):
        mutation = self.collect(self.copy(GOMUTANTS_ACTS))
        self.assertEqual(self.counts(mutation)[("Pending", "signal")], 7)
        self.assertNotIn(("RuntimeError", None), self.counts(mutation))
        self.assertEqual((mutation["completeness"], mutation["bound_kernel_oom"], mutation["unbound_signal"]),
                         ("partial", 0, False))

    def test_only_the_mutant_whose_run_was_killed_is_reclassified(self):
        # two of the mutants ran side by side: the console names one INFRA ERROR place; the other keeps its status
        report = self.copy(GOMUTANTS_ACTS)
        lines = (report / "stream.log").read_text().splitlines(keepends=True)
        dropped = next(line for line in lines if "INFRA ERROR" in line)
        (report / "stream.log").write_text("".join(line for line in lines if line is not dropped))
        mutation = self.collect(report)
        self.assertEqual(self.counts(mutation)[("Pending", "signal")], 6)
        self.assertEqual(self.counts(mutation)[("RuntimeError", None)], 1)
        self.assertTrue(mutation["unbound_signal"])  # a RuntimeError no line binds: the run warns

    def test_of_two_mutants_at_one_place_the_line_binds_the_one_of_its_edit(self):
        # calc.go:35:13 has `1 → 0` (INTEGER_DECREMENT) and `1 → 2` (INTEGER_INCREMENT); only the second's line is left
        report = self.copy(GOMUTANTS_ACTS)
        lines = (report / "stream.log").read_text().splitlines(keepends=True)
        (report / "stream.log").write_text("".join(l for l in lines if "calc.go:35:13 1 \u2192 0 " not in l))
        statuses = {m["id"]: (m["status"], m.get("pendingReason")) for m in self.collect(report)["mutants"]}
        self.assertEqual(statuses["calc/calc.go:Probe:INTEGER_INCREMENT#1"], ("Pending", "signal"))
        self.assertEqual(statuses["calc/calc.go:Probe:INTEGER_DECREMENT#1"], ("RuntimeError", None))

    def test_an_infra_error_line_no_mutant_takes_leaves_the_kill_unbound(self):
        report = self.copy(GOMUTANTS_ACTS)
        with open(report / "stream.log", "a") as handle:
            handle.write("  [42/41] INFRA ERROR calc.go:5:7 < \u2192 <= (200ms)\n")  # a Survived mutant's place
        mutation = self.collect(report)
        self.assertTrue(mutation["unbound_signal"])
        self.assertEqual(self.counts(mutation)[("Pending", "signal")], 7)  # the bound ones as before

    def test_without_kills_nothing_changes(self):
        mutation = self.collect(self.copy(GOMUTANTS_SIGTERM))
        self.assertEqual(self.counts(mutation)[("Pending", "result lost")], 23)
        self.assertFalse(mutation["unbound_signal"])


GM_ARROW =" → "


def gm_entry(line, col, original, replacement, status="KILLED", type_="T", rel="calc.go"):
    """One entry of gomutants' cache."""
    return {"rel_file": rel, "line": line, "col": col, "original": original, "replacement": replacement,
            "status": status, "type": type_}


def gm_line(number, total, status, place, change=""):
    """One `[N/M]` line of gomutants' console."""
    return "  [%d/%d] %s %s%s (1ms)" % (number, total, status, place, " " + change if change else "")


class GomutantsConsoleAndCacheTest(unittest.TestCase):
    """How collect ties gomutants' console lines to the entries of a cache, when the run died before its reports."""

    def collect(self, entries, console, given=None, exact_resume=False):
        """A run that left `entries` in its cache and `console` on its console: its own cache, or with `given` (the
        entries it was given) a --baseline run's kept cache."""
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        report = directory / "results" / "gomutants"
        report.mkdir(parents=True)
        (report / "progon-channel.txt").write_text("enabled\n")
        (report / "stream.log").write_text("\n".join(console) + "\n")
        if given is None:
            (report / "gomutants-run-cache.json").write_text(json.dumps({"entries": entries}))
            return GomutantsAdapter().collect(report, {}, {"targets": []})[2]
        (directory / "results" / "progon" / "state").mkdir(parents=True)
        (directory / "results" / "progon" / "state" / "gomutants-cache.json").write_text(json.dumps({"entries": entries}))
        (directory / "src" / ".progon-run" / "state").mkdir(parents=True)
        (directory / "src" / ".progon-run" / "state" / "gomutants-cache.json").write_text(json.dumps({"entries": given}))
        return GomutantsAdapter().collect(report, {}, {"targets": [], "baseline": True,
                                                       "resume_restored": exact_resume})[2]

    @staticmethod
    def lost(mutation):
        return sorted((m["location"]["start"]["line"], m.get("replacement")) for m in mutation["mutants"]
                      if m["status"] == "Pending")

    def test_a_console_line_is_the_entry_of_its_place_and_both_sides_of_its_edit(self):
        entries = [gm_entry(5, 7, ">", "<="), gm_entry(5, 7, "<", "<=")]
        fitting = self.collect(entries, [gm_line(1, 2, "KILLED", "calc.go:5:7", "<" + GM_ARROW + "<=")])
        self.assertEqual((len(fitting["mutants"]), self.lost(fitting)), (2, []))
        other = self.collect(entries, [gm_line(1, 2, "KILLED", "calc.go:5:7", "<" + GM_ARROW + ">=")])
        self.assertEqual(self.lost(other), [(5, ">=")])  # an edit the cache has not written: its result lost

    def test_an_edit_of_several_lines_is_known_by_the_first_line_of_its_original(self):
        entries = [gm_entry(5, 7, "x\ny", "z")]
        self.assertEqual(self.lost(self.collect(entries, [gm_line(1, 1, "KILLED", "calc.go:5:7", "x")])), [])
        self.assertEqual(len(self.lost(self.collect(entries, [gm_line(1, 1, "KILLED", "calc.go:5:7", "y")]))), 1)

    def test_an_arrow_in_a_multiline_original_is_part_of_its_first_line(self):
        first = 'case s == "left → right":'
        entry = gm_entry(5, 7, first + "\n  next()", "")
        console = [gm_line(1, 1, "KILLED", "calc.go:5:7", first)]
        for given in (None, [dict(entry, duration_ms=2)]):
            with self.subTest(given=given is not None):
                mutation = self.collect([entry], console, given=given)
                self.assertEqual([m["status"] for m in mutation["mutants"]], ["Killed"])

    def test_an_exact_retest_contradicting_the_given_outcome_is_pending(self):
        old = gm_entry(5, 7, "<", "<=")
        reused = gm_entry(6, 1, ">", ">=")
        console = ["Discovering mutants... 2 found", "Cache: 1 mutant outcomes reused",
                   gm_line(1, 1, "LIVED", "calc.go:5:7", "<" + GM_ARROW + "<=")]

        mutation = self.collect([old, reused], console, given=[old, reused])

        self.assertEqual([(m["replacement"], m["status"], m.get("pendingReason")) for m in mutation["mutants"]],
                         [("<=", "Pending", "result lost"), (">=", "Killed", None)])
        self.assertIn("LIVED", mutation["mutants"][0]["statusReason"])
        self.assertEqual((mutation["reused"], mutation["unlisted"]), (1, 0))

    def test_baseline_matching_distinguishes_originals_with_the_same_replacement(self):
        given = [gm_entry(5, 7, "<", "<=", type_="A"), gm_entry(5, 7, ">", "<=", type_="B")]
        console = ["Discovering mutants... 2 found", "Cache: 1 mutant outcomes reused",
                   gm_line(1, 1, "LIVED", "calc.go:5:7", ">" + GM_ARROW + "<=")]

        mutation = self.collect(given, console, given=given)

        self.assertEqual({m["mutatorName"]: (m["status"], m.get("pendingReason")) for m in mutation["mutants"]},
                         {"A": ("Killed", None), "B": ("Pending", "result lost")})
        self.assertEqual((mutation["reused"], mutation["unlisted"], mutation["ambiguous_console_results"]), (1, 0, 0))

    def test_single_cached_multiline_previews_do_not_identify_fresh_edits(self):
        first = gm_entry(5, 7, "select {\n  first()", "a")
        second = gm_entry(6, 1, "select {\n  second()", "b")
        exact = gm_entry(8, 1, ">", ">=")
        console = ["Discovering mutants... 4 found", "Cache: 0 mutant outcomes reused",
                   gm_line(1, 4, "KILLED", "calc.go:5:7", "select {"),
                   gm_line(2, 4, "LIVED", "calc.go:7:1", "<" + GM_ARROW + "<="),
                   gm_line(3, 4, "KILLED", "calc.go:6:1", "select {"),
                   gm_line(4, 4, "KILLED", "calc.go:8:1", ">" + GM_ARROW + ">=")]

        cache = [first, second, exact]
        mutation = self.collect(cache, console, given=cache)

        self.assertEqual([(m["replacement"], m["status"]) for m in mutation["mutants"]],
                         [(">=", "Killed"), ("<=", "Pending")])
        self.assertEqual((mutation["ambiguous_console_results"], mutation["unlisted"]), (2, 2))

    def test_an_ambiguous_first_line_cannot_identify_a_given_entry_as_retested(self):
        first = 'case s == "left → right":'
        entries = [gm_entry(5, 7, first + "\n  " + call, "") for call in ("next()", "other()")]
        console = [gm_line(1, 2, "KILLED", "calc.go:5:7", first)]
        self.assertEqual(self.lost(self.collect(entries, console)), [])
        mutation = self.collect(entries, ["Cache: 1 mutant outcomes reused", *console], given=entries)
        self.assertEqual(mutation["mutants"], [])

    def test_an_exact_retry_distinguishes_a_new_completion_from_a_reused_preview(self):
        kept = gm_entry(5, 7, "select {\n  first()", "a")
        console = ["Discovering mutants... 2 found", "Cache: 1 mutant outcomes reused",
                   gm_line(1, 1, "KILLED", "calc.go:5:7", "select {")]
        mutation = self.collect([kept], console, given=[kept], exact_resume=True)
        self.assertEqual([(m["status"], m.get("replacement")) for m in mutation["mutants"]],
                         [("Killed", "a"), ("Pending", None)])
        self.assertEqual(mutation["reused"], 1)

    def test_baseline_reuses_are_attributed_when_fresh_entries_explain_the_completions(self):
        other = gm_entry(6, 1, ">", ">=", status="TIMED OUT", type_="C")
        for original, replacement in (("<", "<="), ('"before"', '"left → right"')):
            kept = gm_entry(5, 7, original, replacement, status="LIVED", type_="A")
            fresh = gm_entry(5, 7, original, replacement, type_="B")
            console = ["Discovering mutants... 3 found", "Cache: 2 mutant outcomes reused",
                       gm_line(1, 1, "KILLED", "calc.go:5:7", original + GM_ARROW + replacement)]
            for entries in ([kept, fresh, other], [fresh, kept, other]):
                with self.subTest(replacement=replacement, first=entries[0]["type"]):
                    mutation = self.collect(entries, console, given=[kept, other])

                    self.assertEqual({m["mutatorName"]: m["status"] for m in mutation["mutants"]},
                                     {"A": "Survived", "B": "Killed", "C": "Timeout"})
                    self.assertEqual((mutation["reused"], mutation["unlisted"], mutation["ambiguous_console_results"]),
                                     (2, 0, 0))

    def test_a_complete_group_can_include_an_unchanged_checkpoint(self):
        old = gm_entry(5, 7, "<", "<=", type_="A")
        fresh = gm_entry(5, 7, "<", "<=", status="LIVED", type_="B")
        reused = gm_entry(6, 1, ">", ">=", type_="C")
        console = ["Discovering mutants... 3 found", "Cache: 1 mutant outcomes reused",
                   gm_line(1, 2, "KILLED", "calc.go:5:7", "<" + GM_ARROW + "<="),
                   gm_line(2, 2, "LIVED", "calc.go:5:7", "<" + GM_ARROW + "<=")]

        mutation = self.collect([old, fresh, reused], console, given=[old, reused])

        self.assertEqual([(m["mutatorName"], m["status"]) for m in mutation["mutants"]], [("B", "Survived")])
        self.assertEqual((mutation["reused"], mutation["unlisted"], mutation["ambiguous_console_results"]), (1, 2, 0))

    def test_partial_exact_edit_recovery_is_independent_of_checkpoint_order(self):
        old = gm_entry(5, 7, "<", "<=", type_="A")
        fresh = gm_entry(5, 7, "<", "<=", type_="B")
        other_old = gm_entry(5, 7, "<", "<=", status="TIMED OUT", type_="C")
        for count, given, outcome in ((None, [old], "KILLED"), (0, [old], "KILLED"),
                                      (1, [old], "LIVED"), (2, [old, other_old], "LIVED")):
            for entries in (given + [fresh], [fresh] + given):
                with self.subTest(count=count, first=entries[0]["type"]):
                    console = [f"Discovering mutants... {len(entries)} found"]
                    if count is not None:
                        console.append(f"Cache: {count} mutant outcomes reused")
                    console.append(gm_line(1, len(entries), outcome, "calc.go:5:7", "<" + GM_ARROW + "<="))

                    mutation = self.collect(entries, console, given=given)

                    self.assertEqual([(m["mutatorName"], m["status"]) for m in mutation["mutants"]], [("B", "Killed")])
                    self.assertEqual(mutation["completeness"], "partial")
                    self.assertEqual((mutation["reused"], mutation["unlisted"], mutation["ambiguous_console_results"]),
                                     (count, len(given), 1))

    def test_disjoint_exact_edit_groups_share_the_reported_reuse_count(self):
        edits = ((5, "<", "<="), (8, ">", ">="))
        for restored_lines, statuses in (((5, 8), ["Killed", "Killed"]),
                                         ((5,), ["Killed", "Survived"]),
                                         ((8,), ["Survived", "Killed"])):
            with self.subTest(restored_lines=restored_lines):
                given = [gm_entry(line, 7, original, replacement, type_="old")
                         for line, original, replacement in edits if line in restored_lines]
                fresh = [gm_entry(line, 7, original, replacement, type_="fresh",
                                  status="KILLED" if line in restored_lines else "LIVED")
                         for line, original, replacement in edits]
                console = [f"Discovering mutants... {len(given) + 2} found",
                           f"Cache: {len(given)} mutant outcomes reused"]
                console.extend(gm_line(number, 2, "LIVED", f"calc.go:{line}:7", original + GM_ARROW + replacement)
                               for number, (line, original, replacement) in enumerate(edits, 1))

                mutation = self.collect(given + fresh, console, given=given)

                self.assertEqual([(m["mutatorName"], m["status"]) for m in mutation["mutants"]],
                                 [("fresh", status) for status in statuses])
                self.assertEqual((mutation["reused"], mutation["unlisted"], mutation["ambiguous_console_results"]),
                                 (len(given), len(given), len(given)))

    def test_identical_edit_with_a_missing_checkpoint_can_explain_a_reuse(self):
        old = gm_entry(5, 7, "<", "<=", type_="A")
        fresh = gm_entry(5, 7, "<", "<=", type_="B")
        for entries in ([old, fresh], [fresh, old]):
            for outcomes in (("KILLED", "LIVED"), ("LIVED", "KILLED"), ("KILLED", "KILLED")):
                with self.subTest(first=entries[0]["type"], outcomes=outcomes):
                    console = ["Discovering mutants... 3 found", "Cache: 1 mutant outcomes reused"]
                    console.extend(gm_line(number, 2, status, "calc.go:5:7", "<" + GM_ARROW + "<=")
                                   for number, status in enumerate(outcomes, 1))

                    mutation = self.collect(entries, console, given=[old])

                    self.assertEqual([(m["mutatorName"], m["status"]) for m in mutation["mutants"]],
                                     [("B", "Killed")])
                    self.assertEqual((mutation["completeness"], mutation["reused"], mutation["unlisted"]),
                                     ("partial", 1, 2))

    def test_a_missing_checkpoint_requires_room_and_distinct_matching_completions(self):
        old = gm_entry(5, 7, "<", "<=", type_="A")
        fresh = gm_entry(5, 7, "<", "<=", type_="B")
        edit = "<" + GM_ARROW + "<="
        for found, numbers, outcomes in ((2, (1, 2), ("KILLED", "LIVED")),
                                         (3, (1, 2), ("LIVED", "LIVED")),
                                         (3, (1, 1), ("KILLED", "LIVED")),
                                         (3, (1, 3), ("KILLED", "LIVED")),
                                         (3, (0, 1), ("KILLED", "LIVED"))):
            with self.subTest(found=found, numbers=numbers, outcomes=outcomes):
                console = [f"Discovering mutants... {found} found", "Cache: 1 mutant outcomes reused"]
                console.extend(gm_line(number, 2, status, "calc.go:5:7", edit)
                               for number, status in zip(numbers, outcomes))

                mutation = self.collect([old, fresh], console, given=[old])

                self.assertEqual((mutation["completeness"], mutation["mutants"]), ("none", []))
                self.assertEqual(mutation["cache_reuse_error"], "count_mismatch")

    def test_an_unchanged_edit_with_a_missing_checkpoint_preserves_other_fresh_results(self):
        old = gm_entry(5, 7, "<", "<=", type_="A")
        fresh = gm_entry(8, 1, ">", ">=", type_="D")
        for entries in ([old, fresh], [fresh, old]):
            for reused, fresh_ordinal in ((1, 2), (2, 2), (1, 1)):
                with self.subTest(first=entries[0]["type"], reused=reused, fresh_ordinal=fresh_ordinal):
                    console = ["Discovering mutants... 3 found", f"Cache: {reused} mutant outcomes reused",
                               gm_line(1, 2, "KILLED", "calc.go:5:7", "<" + GM_ARROW + "<="),
                               gm_line(fresh_ordinal, 2, "KILLED", "calc.go:8:1", ">" + GM_ARROW + ">=")]

                    mutation = self.collect(entries, console, given=[old])

                    if reused == 1 and fresh_ordinal == 2:
                        self.assertEqual([(m["mutatorName"], m["status"]) for m in mutation["mutants"]],
                                         [("D", "Killed")])
                        self.assertEqual((mutation["completeness"], mutation["reused"], mutation["unlisted"],
                                          mutation["ambiguous_console_results"]), ("partial", 1, 2, 1))
                    else:
                        self.assertEqual((mutation["completeness"], mutation["mutants"],
                                          mutation["cache_reuse_error"]), ("none", [], "count_mismatch"))

    def test_old_only_edit_cannot_explain_more_reuses_than_its_entries(self):
        old = gm_entry(5, 7, "<", "<=", type_="A")
        fresh = gm_entry(8, 1, ">", ">=", type_="D")
        console = ["Discovering mutants... 6 found", "Cache: 2 mutant outcomes reused",
                   gm_line(1, 4, "KILLED", "calc.go:5:7", "<" + GM_ARROW + "<="),
                   gm_line(2, 4, "LIVED", "calc.go:5:7", "<" + GM_ARROW + "<="),
                   gm_line(3, 4, "KILLED", "calc.go:8:1", ">" + GM_ARROW + ">=")]

        mutation = self.collect([old, fresh], console, given=[old])

        self.assertEqual((mutation["completeness"], mutation["mutants"], mutation["cache_reuse_error"]),
                         ("none", [], "count_mismatch"))

    def test_fallback_keeps_a_provably_uncheckpointed_completion_without_assigning_reuse(self):
        old = gm_entry(5, 7, "<", "<=", type_="A")
        fresh = gm_entry(5, 7, "<", "<=", type_="B")
        other = gm_entry(9, 1, ">", ">=", type_="X")
        for outcome, expected, unlisted, ambiguous in (
                ("KILLED", {("B", "Killed", 5, None)}, 3, 3),
                ("LIVED", {("B", "Killed", 5, None), ("?", "Pending", 9, "result lost")}, 2, 2)):
            with self.subTest(outcome=outcome):
                console = ["Discovering mutants... 4 found", "Cache: 1 mutant outcomes reused",
                           gm_line(1, 3, "KILLED", "calc.go:5:7", "<" + GM_ARROW + "<="),
                           gm_line(2, 3, "KILLED", "calc.go:5:7", "<" + GM_ARROW + "<="),
                           gm_line(3, 3, outcome, "calc.go:9:1", ">" + GM_ARROW + ">=")]

                mutation = self.collect([old, fresh, other], console, given=[old, other])

                self.assertEqual({(m["mutatorName"], m["status"], m["location"]["start"]["line"],
                                   m.get("pendingReason")) for m in mutation["mutants"]}, expected)
                self.assertEqual((mutation["reused"], mutation["unlisted"], mutation["ambiguous_console_results"]),
                                 (1, unlisted, ambiguous))

    def test_a_missing_checkpoint_can_account_for_one_of_several_old_entries(self):
        old = gm_entry(5, 7, "<", "<=", type_="A")
        fresh = gm_entry(5, 7, "<", "<=", type_="B")
        other_old = gm_entry(5, 7, "<", "<=", type_="C")
        reused_elsewhere = gm_entry(8, 1, ">", ">=", type_="D")
        console = ["Discovering mutants... 5 found", "Cache: 3 mutant outcomes reused",
                   gm_line(1, 2, "KILLED", "calc.go:5:7", "<" + GM_ARROW + "<="),
                   gm_line(2, 2, "LIVED", "calc.go:5:7", "<" + GM_ARROW + "<=")]

        given = [old, other_old, reused_elsewhere]
        mutation = self.collect([fresh, *given], console, given=given)

        self.assertEqual([(m["mutatorName"], m["status"]) for m in mutation["mutants"]], [("B", "Killed")])
        self.assertEqual((mutation["completeness"], mutation["reused"], mutation["unlisted"]), ("partial", 3, 4))

    def test_distinct_edits_keep_their_own_reuse_evidence(self):
        old_a = gm_entry(5, 7, "<", "<=", type_="A")
        fresh_b = gm_entry(5, 7, "<", "<=", type_="B")
        old_c = gm_entry(8, 7, ">", ">=", type_="C")
        fresh_d = gm_entry(8, 7, ">", ">=", type_="D")
        for found, reused, first, second, ambiguous, unlisted in (
                (5, 2, ("KILLED", "LIVED"), ("KILLED",), 2, 3),
                (6, 2, ("KILLED", "LIVED"), ("KILLED", "LIVED"), 4, 4),
                (5, 1, ("LIVED",), ("KILLED", "KILLED"), 1, 3)):
            with self.subTest(reused=reused, first=first, second=second):
                console = [f"Discovering mutants... {found} found", f"Cache: {reused} mutant outcomes reused"]
                completions = [(5, "<" + GM_ARROW + "<=", status) for status in first]
                completions.extend((8, ">" + GM_ARROW + ">=", status) for status in second)
                console.extend(gm_line(number, found - reused, status, f"calc.go:{line}:7", edit)
                               for number, (line, edit, status) in enumerate(completions, 1))

                mutation = self.collect([old_a, fresh_b, old_c, fresh_d], console, given=[old_a, old_c])

                self.assertEqual([(m["mutatorName"], m["status"]) for m in mutation["mutants"]],
                                 [("B", "Killed"), ("D", "Killed")])
                self.assertEqual(mutation["reused"], reused)
                self.assertEqual(mutation["unlisted"], unlisted)
                self.assertEqual(mutation["ambiguous_console_results"], ambiguous)

    def test_a_mixed_group_cannot_explain_more_reuses_than_given_entries(self):
        old = gm_entry(5, 7, "<", "<=", status="TIMED OUT", type_="A")
        fresh = gm_entry(5, 7, "<", "<=", type_="B")
        console = ["Discovering mutants... 4 found", "Cache: 2 mutant outcomes reused",
                   gm_line(1, 2, "KILLED", "calc.go:5:7", "<" + GM_ARROW + "<="),
                   gm_line(2, 2, "LIVED", "calc.go:5:7", "<" + GM_ARROW + "<=")]

        mutation = self.collect([old, fresh], console, given=[old])

        self.assertEqual((mutation["completeness"], mutation["mutants"]), ("none", []))
        self.assertEqual(mutation["cache_reuse_error"], "count_mismatch")

    def test_a_multiline_edit_can_make_an_exact_completion_ambiguous(self):
        preview = "<" + GM_ARROW + "<="
        fresh = gm_entry(5, 7, "<", "<=", type_="B")
        console = ["Discovering mutants... 2 found", "Cache: 1 mutant outcomes reused",
                   gm_line(1, 1, "KILLED", "calc.go:5:7", preview)]
        for replacement in ("", "<="):
            with self.subTest(replacement=replacement):
                old = gm_entry(5, 7, preview + "\nnext line", replacement, type_="A")

                mutation = self.collect([old, fresh], console, given=[old])

                self.assertEqual([(m["mutatorName"], m["status"]) for m in mutation["mutants"]],
                                 [("A", "Killed"), ("B", "Killed")])
                self.assertEqual(mutation["ambiguous_console_results"], 1)

    def test_exact_retry_attributes_an_identical_edit_to_the_fresh_mutator(self):
        kept = gm_entry(5, 7, "<", "<=", status="LIVED", type_="A")
        fresh = gm_entry(5, 7, "<", "<=", type_="B")
        console = ["Discovering mutants... 2 found", "Cache: 1 mutant outcomes reused",
                   gm_line(1, 1, "KILLED", "calc.go:5:7", "<" + GM_ARROW + "<=")]

        mutation = self.collect([kept, fresh], console, given=[kept], exact_resume=True)

        self.assertEqual({m["mutatorName"]: m["status"] for m in mutation["mutants"]},
                         {"A": "Survived", "B": "Killed"})
        self.assertEqual(mutation["reused"], 1)
        self.assertEqual(mutation["ambiguous_console_results"], 0)

    def test_a_single_uncertain_preview_does_not_assign_a_reported_reuse_to_an_edit(self):
        preview = gm_entry(5, 7, "select {\n  first()", "a")
        other = gm_entry(6, 1, "<", "<=")
        checkpointed = gm_entry(8, 1, ">", ">=")
        given = [preview, other]
        # Either the preview was retested and the other edit reused, or the preview was reused and a new
        # edit sharing its first line was tested. Only the fresh checkpoint establishes an identity.
        console = ["Discovering mutants... 3 found", "Cache: 1 mutant outcomes reused",
                   gm_line(1, 2, "KILLED", "calc.go:5:7", "select {"),
                   gm_line(2, 2, "KILLED", "calc.go:8:1", ">" + GM_ARROW + ">=")]

        mutation = self.collect(given + [checkpointed], console, given=given)

        self.assertEqual([(m["replacement"], m["status"]) for m in mutation["mutants"]], [(">=", "Killed")])
        self.assertEqual((mutation["reused"], mutation["unlisted"], mutation["ambiguous_console_results"]), (1, 2, 1))

    def test_partial_cache_provenance_remains_in_the_reason_alongside_ambiguity(self):
        old = gm_entry(5, 7, "select {\n  first()", "a")
        fresh = gm_entry(8, 1, ">", ">=")
        known = gm_line(1, 2, "KILLED", "calc.go:8:1", ">" + GM_ARROW + ">=")
        preview = gm_line(2, 2, "KILLED", "calc.go:5:7", "select {")

        recovered = self.collect([fresh], [known], given=[old])
        ambiguous = self.collect([fresh, old], [known, preview], given=[old])

        self.assertEqual((recovered["completeness"], ambiguous["completeness"]), ("partial", "partial"))
        self.assertEqual((recovered["ambiguous_console_results"], ambiguous["ambiguous_console_results"]), (0, 1))
        provenance = recovered["incomplete_reason"]
        self.assertTrue(provenance)
        self.assertIn(provenance, ambiguous["incomplete_reason"])

    def test_refused_baseline_cache_distinguishes_missing_and_conflicting_reuse_counts(self):
        old = gm_entry(5, 7, "<", "<=")
        for count, error in ((None, "count_missing"), (0, "count_mismatch"), (2, "count_mismatch")):
            with self.subTest(count=count):
                console = ["Discovering mutants... 2 found"]
                if count is not None:
                    console.append(f"Cache: {count} mutant outcomes reused")

                mutation = self.collect([old], console, given=[old])

                self.assertEqual((mutation["completeness"], mutation["mutants"]), ("none", []))
                self.assertEqual((mutation.get("cache_reuse_error"), mutation["reused"]), (error, count))

    def test_a_complete_console_group_recovers_checkpointed_results(self):
        entries = [gm_entry(5, 7, "select {\n  first()", "a", "KILLED", "A"),
                   gm_entry(5, 7, "select {\n  second()", "b", "TIMED OUT", "B")]
        other = gm_entry(6, 1, "<", "<=")
        tested = gm_entry(8, 1, ">", ">=")
        killed = gm_line(1, 4, "KILLED", "calc.go:5:7", "select {")
        exact = gm_line(3, 4, "KILLED", "calc.go:8:1", ">" + GM_ARROW + ">=")
        for number, status, expected in (
                (2, "TIMED OUT", [("a", "Killed"), ("b", "Timeout"), ("<=", "Killed"), (">=", "Killed")]),
                (1, "TIMED OUT", []),
                (2, "KILLED", []),
                (0, "TIMED OUT", []),
                (5, "TIMED OUT", []),
        ):
            with self.subTest(number=number, status=status):
                second = gm_line(number, 4, status, "calc.go:5:7", "select {")
                console = ["Discovering mutants... 5 found", "Cache: 1 mutant outcomes reused", killed, second, exact]
                cache = entries + [other, tested]
                # When the group was checkpointed, its records differ from the kept ones.
                given = [dict(entry, duration_ms=2) for entry in entries] + [other, tested] if expected else cache
                mutation = self.collect(cache, console, given=given)
                self.assertEqual([(m["replacement"], m["status"]) for m in mutation["mutants"]], expected)
                if expected:
                    self.assertEqual((mutation["completeness"], mutation["reused"]), ("partial", 1))
                    self.assertEqual(mutation["unlisted"], 1)
                    self.assertEqual(mutation["ambiguous_console_results"], 0)

    def test_an_unresolved_preview_does_not_hide_a_later_fully_retested_group(self):
        first = [gm_entry(5, 7, "select {\n  first()", "a", "KILLED", "A"),
                 gm_entry(5, 7, "select {\n  second()", "b", "TIMED OUT", "B")]
        second = [gm_entry(6, 1, "select {\n  third()", "c", "KILLED", "C"),
                  gm_entry(6, 1, "select {\n  fourth()", "d", "TIMED OUT", "D")]
        complete = [gm_line(4, 5, "KILLED", "calc.go:6:1", "select {"),
                    gm_line(5, 5, "TIMED OUT", "calc.go:6:1", "select {")]
        given = [dict(entry, duration_ms=2) for entry in second]
        for reason, ambiguous in (
                ("incomplete preview", [gm_line(1, 5, "KILLED", "calc.go:5:7", "select {")]),
                ("repeated ordinal", [gm_line(1, 5, "KILLED", "calc.go:5:7", "select {"),
                                      gm_line(1, 5, "TIMED OUT", "calc.go:5:7", "select {")]),
                ("conflicting outcomes", [gm_line(1, 5, "KILLED", "calc.go:5:7", "select {"),
                                          gm_line(2, 5, "KILLED", "calc.go:5:7", "select {")]),
                ("competing previews", [gm_line(1, 5, "KILLED", "calc.go:5:7", "select {"),
                                        gm_line(2, 5, "TIMED OUT", "calc.go:5:7", "select {"),
                                        gm_line(3, 5, "KILLED", "calc.go:5:7", "  select {")]),
        ):
            with self.subTest(reason=reason):
                mutation = self.collect(first + second, ambiguous + complete, given=given)
                self.assertEqual([(m["replacement"], m["status"]) for m in mutation["mutants"]],
                                 [("a", "Killed"), ("b", "Timeout"), ("c", "Killed"), ("d", "Timeout")])
                self.assertEqual(mutation["ambiguous_console_results"], len(ambiguous))

    def test_competing_previews_do_not_hide_a_later_exact_reuse(self):
        first = gm_entry(5, 7, "select {\n  first()", "a", type_="A")
        second = gm_entry(5, 7, "select {\n  second()", "b", status="TIMED OUT", type_="B")
        old = gm_entry(8, 1, ">", ">=", status="TIMED OUT", type_="C")
        fresh = gm_entry(8, 1, ">", ">=", type_="D")
        console = ["Discovering mutants... 4 found", "Cache: 1 mutant outcomes reused",
                   gm_line(1, 3, "KILLED", "calc.go:5:7", "select {"),
                   gm_line(2, 3, "TIMED OUT", "calc.go:5:7", "  select {"),
                   gm_line(3, 3, "KILLED", "calc.go:8:1", ">" + GM_ARROW + ">=")]

        mutation = self.collect([first, second, old, fresh], console, given=[old])

        outcomes = {m["mutatorName"]: m["status"] for m in mutation["mutants"]}
        self.assertEqual((outcomes.get("C"), outcomes.get("D")), ("Timeout", "Killed"))
        self.assertEqual((mutation["completeness"], mutation["reused"], mutation["ambiguous_console_results"]),
                         ("partial", 1, 2))

    def test_a_console_completion_without_a_checkpoint_does_not_hide_a_later_exact_reuse(self):
        old = gm_entry(8, 1, ">", ">=", status="TIMED OUT", type_="C")
        fresh = gm_entry(8, 1, ">", ">=", type_="D")
        console = ["Discovering mutants... 3 found", "Cache: 1 mutant outcomes reused",
                   gm_line(1, 2, "LIVED", "calc.go:5:7", "<" + GM_ARROW + "<="),
                   gm_line(2, 2, "KILLED", "calc.go:8:1", ">" + GM_ARROW + ">=")]

        mutation = self.collect([old, fresh], console, given=[old])

        outcomes = {m["mutatorName"]: m["status"] for m in mutation["mutants"]}
        self.assertEqual((outcomes.get("C"), outcomes.get("D")), ("Timeout", "Killed"))
        self.assertEqual(self.lost(mutation), [(5, "<=")])
        self.assertEqual((mutation["reused"], mutation["unlisted"], mutation["ambiguous_console_results"]), (1, 0, 0))

    def test_a_complete_preview_cannot_explain_away_reported_reuse(self):
        entries = [gm_entry(5, 7, "select {\n  first()", "a", type_="A"),
                   gm_entry(5, 7, "select {\n  second()", "b", type_="B")]
        # A was reused. The two fresh lines are for B and a new edit that never reached the checkpoint.
        console = ["Discovering mutants... 3 found", "Cache: 1 mutant outcomes reused",
                   gm_line(1, 2, "KILLED", "calc.go:5:7", "select {"),
                   gm_line(2, 2, "KILLED", "calc.go:5:7", "select {")]
        mutation = self.collect(entries, console, given=entries)
        self.assertEqual((mutation["completeness"], mutation["reused"], mutation["mutants"]), ("none", 1, []))

    def test_an_unflushed_group_cannot_assign_mixed_outcomes_to_old_edits(self):
        given = [gm_entry(5, 7, "select {\n  first()", "a", "KILLED", "A"),
                 gm_entry(5, 7, "select {\n  second()", "b", "TIMED OUT", "B")]
        fresh = gm_entry(8, 1, ">", ">=")
        # A timed out and B was killed, but their new results never reached the checkpoint.
        console = ["Discovering mutants... 3 found", "Cache: 0 mutant outcomes reused",
                   gm_line(1, 3, "TIMED OUT", "calc.go:5:7", "select {"),
                   gm_line(2, 3, "KILLED", "calc.go:5:7", "select {"),
                   gm_line(3, 3, "KILLED", "calc.go:8:1", ">" + GM_ARROW + ">=")]
        mutation = self.collect(given + [fresh], console, given=given)
        self.assertEqual([(m["replacement"], m["status"]) for m in mutation["mutants"]], [(">=", "Killed")])
        self.assertEqual((mutation["completeness"], mutation["unlisted"]), ("partial", 2))

    def test_partial_console_results_do_not_assign_outcomes_to_mutators_of_an_identical_edit(self):
        fresh = gm_entry(8, 1, ">", ">=")
        for original, replacement, change, reused, outcomes in (
                ("<", "<=", "<" + GM_ARROW + "<=", 1, ["LIVED"]),
                ("select {\n  first()", "a", "select {", 0, ["TIMED OUT", "LIVED"]),
        ):
            with self.subTest(original=original):
                given = [gm_entry(5, 7, original, replacement, "KILLED", "A"),
                         gm_entry(5, 7, original, replacement, "TIMED OUT", "B")]
                console = ["Discovering mutants... 3 found", f"Cache: {reused} mutant outcomes reused"]
                console.extend(gm_line(number, 3 - reused, status, "calc.go:5:7", change)
                               for number, status in enumerate(outcomes, 1))
                console.append(gm_line(len(outcomes) + 1, 3 - reused, "KILLED", "calc.go:8:1", ">" + GM_ARROW + ">="))

                mutation = self.collect(given + [fresh], console, given=given)

                self.assertEqual([(m["replacement"], m["status"]) for m in mutation["mutants"]], [(">=", "Killed")])
                self.assertEqual((mutation["reused"], mutation["unlisted"]), (reused, 2))
                self.assertEqual(mutation["ambiguous_console_results"], len(outcomes))

    def test_two_identical_completions_cannot_identify_one_unchanged_entry(self):
        old = gm_entry(5, 7, "<", "<=", type_="A")
        for outcomes in (("KILLED", "LIVED"), ("LIVED", "KILLED")):
            with self.subTest(outcomes=outcomes):
                console = ["Discovering mutants... 2 found", "Cache: 0 mutant outcomes reused"]
                console.extend(gm_line(number, 2, status, "calc.go:5:7", "<" + GM_ARROW + "<=")
                               for number, status in enumerate(outcomes, 1))

                mutation = self.collect([old], console, given=[old])

                self.assertEqual(mutation["mutants"], [])
                self.assertEqual((mutation["unlisted"], mutation["ambiguous_console_results"]), (2, 2))

    def test_identical_completions_leave_the_uncheckpointed_status_in_either_order(self):
        killed = gm_entry(5, 7, "<", "<=", type_="A")
        timed_out = gm_entry(5, 7, "<", "<=", status="TIMED OUT", type_="B")
        for entries, outcomes, expected in (
                ([killed], ["LIVED", "KILLED"], {"A": "Killed"}),
                ([killed, timed_out], ["LIVED", "KILLED", "TIMED OUT"], {"A": "Killed", "B": "Timeout"}),
        ):
            for order in (outcomes, outcomes[::-1]):
                with self.subTest(order=order):
                    console = [gm_line(n, len(order), status, "calc.go:5:7", "<" + GM_ARROW + "<=")
                               for n, status in enumerate(order, 1)]

                    mutation = self.collect(entries, console)

                    self.assertEqual({m["mutatorName"]: m["status"] for m in mutation["mutants"]},
                                     expected | {"?": "Pending"})
                    pending, = [m for m in mutation["mutants"] if m["status"] == "Pending"]
                    self.assertEqual(pending["pendingReason"], "result lost")
                    self.assertIn("LIVED", pending["statusReason"])

    def test_an_unflushed_group_can_also_leave_the_reused_edit_unknown(self):
        given = [gm_entry(5, 7, "select {\n  first()", "a", "KILLED", "A"),
                 gm_entry(5, 7, "select {\n  second()", "b", "TIMED OUT", "B"),
                 gm_entry(6, 1, "<", "<=")]
        fresh = gm_entry(8, 1, ">", ">=")
        # The reuse could belong to A or to the entry at 6:1. One fresh line could be a new edit sharing the preview.
        console = ["Discovering mutants... 4 found", "Cache: 1 mutant outcomes reused",
                   gm_line(1, 3, "TIMED OUT", "calc.go:5:7", "select {"),
                   gm_line(2, 3, "KILLED", "calc.go:5:7", "select {"),
                   gm_line(3, 3, "KILLED", "calc.go:8:1", ">" + GM_ARROW + ">=")]
        mutation = self.collect(given + [fresh], console, given=given)
        self.assertEqual([(m["replacement"], m["status"]) for m in mutation["mutants"]], [(">=", "Killed")])
        self.assertEqual((mutation["completeness"], mutation["reused"], mutation["unlisted"]), ("partial", 1, 3))

    def test_an_infra_failure_with_the_same_preview_is_not_a_cached_completion(self):
        entries = [gm_entry(5, 7, "select {\n  first()", "a", "KILLED", "A"),
                   gm_entry(5, 7, "select {\n  second()", "b", "TIMED OUT", "B")]
        console = [gm_line(1, 3, "KILLED", "calc.go:5:7", "select {"),
                   gm_line(2, 3, "TIMED OUT", "calc.go:5:7", "select {"),
                   gm_line(3, 3, "INFRA ERROR", "calc.go:5:7", "select {")]

        # A is indistinguishable from the given entry. B's updated checkpoint is from this run. The two regular
        # observations account for the preview group; counting the infrastructure line would break that match.
        mutation = self.collect(entries, console, given=[entries[0], dict(entries[1], duration_ms=2)])

        self.assertEqual([(m.get("replacement"), m["status"], m.get("pendingReason")) for m in mutation["mutants"]],
                         [("b", "Timeout", None), (None, "Pending", "signal")])
        self.assertEqual((mutation["unlisted"], mutation["ambiguous_console_results"]), (1, 0))

    def test_an_infra_error_line_binds_the_mutant_of_its_own_edit(self):
        # two kills at one place, each its own edit: each binds the mutant its line made, none is left unbound
        mutation = self.collect([], [gm_line(1, 2, "INFRA ERROR", "calc.go:5:7", "a" + GM_ARROW + "b"),
                                     gm_line(2, 2, "INFRA ERROR", "calc.go:5:7", "a" + GM_ARROW + "d")])
        self.assertEqual(sorted((m["status"], m.get("pendingReason"), m["replacement"]) for m in mutation["mutants"]),
                         [("Pending", "signal", "b"), ("Pending", "signal", "d")])
        self.assertIs(mutation["unbound_signal"], False)

    def test_an_infra_error_line_shows_no_given_entry_tested(self):
        # a --baseline run: a given entry the console shows tested is this run's; an INFRA ERROR line tests none, so
        # the given entry stays one gomutants may have reused, and without its count nothing is known
        given = [gm_entry(5, 7, "<", "<=")]
        entries = given + [gm_entry(6, 1, "a", "b")]
        tested = self.collect(entries, [gm_line(1, 2, "KILLED", "calc.go:5:7", "<" + GM_ARROW + "<="),
                                        gm_line(2, 2, "KILLED", "calc.go:6:1", "a" + GM_ARROW + "b")], given=given)
        self.assertEqual((tested["completeness"], len(tested["mutants"])), ("partial", 2))
        killed = self.collect(entries, [gm_line(1, 2, "INFRA ERROR", "calc.go:5:7", "<" + GM_ARROW + "<="),
                                        gm_line(2, 2, "KILLED", "calc.go:6:1", "a" + GM_ARROW + "b")], given=given)
        self.assertEqual((killed["completeness"], killed["mutants"]), ("none", []))


class GomutantsPiecesTest(unittest.TestCase):
    """The helpers that tie gomutants' console, cache and reports together, one by one."""

    def test_a_cut_path_is_the_one_module_path_ending_with_it(self):
        from progon.adapters.gomutants import _full_path, _module_paths
        paths = _module_paths({"go_module": "m", "coverage_profile": "mode: set\nm/a/calc.go:1.1,2.2 1 1\n"
                                                                   "m/b/other.go:3.1,4.2 1 0\nmx/z.go:1.1,1.2 1 1\n"})
        self.assertEqual(paths, {"a/calc.go", "b/other.go"})
        self.assertEqual(_full_path("calc.go", paths), "a/calc.go")
        self.assertEqual(_full_path("missing.go", paths), "missing.go")
        self.assertEqual(_full_path("calc.go", {"a/calc.go", "b/calc.go"}), "calc.go")

    def test_m_of_the_console_is_its_found_count_else_the_last_n_of_m(self):
        from progon.adapters.gomutants import plan_size
        lines = [gm_line(1, 7, "KILLED", "a.go:1:1"), gm_line(2, 8, "KILLED", "a.go:1:1"),
                 gm_line(3, 9, "KILLED", "a.go:1:1")]
        self.assertEqual(plan_size("\n".join(lines)), 9)
        self.assertEqual(plan_size("Discovering mutants... 5 found\n" + "\n".join(lines)), 5)
        self.assertIsNone(plan_size("no counter\n"))

    def test_whole_mutants_are_complete_and_a_pending_one_makes_them_partial(self):
        from progon.adapters.gomutants import _whole
        killed = model.new_mutant("a", "a.go", "T", "Killed", 1)
        pending = model.new_mutant("b", "a.go", "T", "Pending", 1, pending_reason="result lost")
        self.assertEqual((_whole([killed], "final", 1)["tool"], _whole([killed], "final", 1)["completeness"],
                          _whole([killed, pending], "final", 2)["completeness"]), ("gomutants", "complete", "partial"))

    def test_a_given_cache_that_is_no_cache_cannot_be_read(self):
        from progon.adapters.gomutants import UNREADABLE, restored_entries
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        path = directory / "cache.json"
        for text in ("[1]", '{"entries": {}}', "{cut"):
            with self.subTest(text=text):
                path.write_text(text)
                self.assertEqual(restored_entries(path), UNREADABLE)
        path.write_text('{"entries": [1]}')
        self.assertEqual(restored_entries(path), [1])

    def test_a_pending_mutant_without_a_reason_lost_its_result_and_one_with_a_reason_keeps_it(self):
        from progon.adapters.gomutants import pending_lost
        bare = model.new_mutant("a", "a.go", "T", "Pending", 1)
        signal = model.new_mutant("b", "a.go", "T", "Pending", 1, pending_reason="signal")
        pending_lost([bare, signal])
        self.assertEqual((bare["pendingReason"], bool(bare.get("statusReason")), signal["pendingReason"]),
                         ("result lost", True, "signal"))

    def test_the_counter_of_two_or_three_fields_or_without_its_total_and_no_counter(self):
        from progon.adapters.gomutants import read_counter
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        counter = directory / "mutants.tsv"
        for text, total in (("3\t9\n", 9), ("3\t9\t1\n", 9), ("3\t\t1\n", None)):
            with self.subTest(text=text):
                counter.write_text(text)
                mutation = read_counter(counter, [])
                self.assertEqual((mutation["tool"], mutation["completeness"], mutation["done"], mutation["plan_size"],
                                  bool(mutation.get("incomplete_reason"))), ("gomutants", "counter", 3, total, True))
        mutation = read_counter(directory / "none.tsv", ["why"])
        self.assertEqual((mutation["tool"], mutation["completeness"], mutation["incomplete_reason"]),
                         ("gomutants", "none", "why"))
        self.assertIsNone(read_counter(directory / "none.tsv", []))


class GomutantsOwnReportRecordsTest(unittest.TestCase):
    """gomutants' own report (`-o`), record by record."""

    def read(self, document):
        from progon.adapters.gomutants import read_own_report
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        (directory / "gomutants.json").write_text(json.dumps(document))
        return read_own_report(directory / "gomutants.json")

    def test_a_document_without_its_files_is_no_report(self):
        for document in ([1], {"files": {}}):
            with self.subTest(document=document):
                with self.assertRaises(ValueError):
                    self.read(document)

    def test_each_record_its_mutant_a_record_that_cannot_be_read_pending_and_one_without_id_unlisted(self):
        mutation = self.read({"files": [{"mutations": [
            {"id": "calc.go:F:T#1", "status": "KILLED", "line": 5, "column": 7, "type": "T", "replacement": "r1"},
            {"id": "calc.go:F:T#2", "status": "WEIRD", "line": 6, "column": 3, "type": "T", "replacement": "r2"},
            {"id": "calc.go:F:T#3", "status": "KILLED", "line": "5", "column": "x"},
            {"status": "KILLED"}, "x"]}]})
        found = [(m["id"], m["file"], m["mutatorName"], m["status"], m.get("pendingReason"),
                  m["location"]["start"].get("line"), m["location"]["start"].get("column"), m.get("replacement"),
                  bool(m.get("statusReason"))) for m in mutation["mutants"]]
        self.assertEqual(found, [
            ("calc.go:F:T#1", "calc.go", "T", "Killed", None, 5, 7, "r1", False),
            ("calc.go:F:T#2", "calc.go", "T", "Pending", "result lost", 6, 3, "r2", True),
            ("calc.go:F:T#3", "calc.go", "?", "Pending", "result lost", 0, None, None, True)])
        self.assertEqual((mutation["unreadable"], mutation["unlisted"], mutation["plan_size"],
                          mutation["completeness"], bool(mutation.get("incomplete_reason"))), (4, 2, 5, "partial", True))

    def test_mutants_of_the_tool_s_total_the_report_does_not_list_make_it_partial(self):
        mutation = self.read({"mutants_total": 3, "files": [{"mutations": [
            {"id": "calc.go:F:T#1", "status": "KILLED", "line": 5, "column": 7, "type": "T"}]}]})
        self.assertEqual((mutation["plan_size"], mutation["unlisted"], mutation["completeness"]), (3, 2, "partial"))


class GomutantsCacheRecordsTest(unittest.TestCase):
    """A run's cache read with its console, entry by entry and line by line."""

    def cache_file(self, cache):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        path = directory / "cache.json"
        path.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        return path

    def read(self, cache, stream, restored=None, reused=None):
        from progon.adapters.gomutants import read_cache
        return read_cache(self.cache_file(cache), stream, restored, reused)

    def test_a_document_without_entries_is_no_cache(self):
        from progon.adapters.gomutants import read_cache
        for cache in ([1], {"entries": {}}):
            with self.subTest(cache=cache):
                path = self.cache_file(cache)
                with self.assertRaises(ValueError) as raised:
                    read_cache(path, "")
                diagnostic = str(raised.exception)
                self.assertIn(str(path), diagnostic)
                self.assertNotEqual(diagnostic, str(path))

    def test_a_utf8_cache_reads_non_ascii_edits_in_a_c_locale(self):
        from progon.adapters.gomutants import read_cache
        path = self.cache_file({"entries": [gm_entry(5, 7, '"café"', '"thé"')]})
        if not sys.flags.utf8_mode:
            self.addCleanup(locale.setlocale, locale.LC_CTYPE, locale.setlocale(locale.LC_CTYPE))
            locale.setlocale(locale.LC_CTYPE, "C")
            with path.open() as handle:
                self.assertEqual(codecs.lookup(handle.encoding).name, "ascii")
            mutation = read_cache(path, "")
            self.assertEqual([(m["replacement"], m["status"]) for m in mutation["mutants"]], [('"thé"', "Killed")])
            return

        # UTF-8 mode is set at interpreter startup. Only that mode needs a child to exercise a non-UTF-8 default.
        command = (
            "import codecs, json, locale, sys; "
            "from progon.adapters.gomutants import read_cache; "
            "assert codecs.lookup(locale.getpreferredencoding(False)).name == 'ascii'; "
            "result = read_cache(sys.argv[1], ''); "
            "print(json.dumps([(m['replacement'], m['status']) for m in result['mutants']]))"
        )
        result = subprocess.run(
            [sys.executable, "-c", command, str(path)], cwd=Path(__file__).resolve().parents[1],
            env=dict(os.environ, LC_ALL="C", PYTHONUTF8="0", PYTHONCOERCECLOCALE="0"),
            capture_output=True, timeout=600,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        self.assertEqual(json.loads(result.stdout), [['"thé"', "Killed"]])

    def test_an_entry_without_a_named_mutator_still_recovers_a_result(self):
        mutation = self.read({"entries": [gm_entry(5, 7, "<", "<=", type_="")]}, "")
        self.assertEqual([(m["mutatorName"], m["status"]) for m in mutation["mutants"]], [("?", "Killed")])

    def test_a_given_cache_not_known_or_results_the_console_does_not_account_for_are_no_data(self):
        from progon.adapters.gomutants import UNREADABLE
        entry = gm_entry(5, 7, "<", "<=")
        for restored, reused in ((UNREADABLE, None), ([entry], None), ([entry], 2)):
            with self.subTest(restored=restored, reused=reused):
                mutation = self.read({"entries": [entry]}, "", restored, reused)
                self.assertEqual((mutation["tool"], mutation["completeness"], mutation["source"], mutation["mutants"]),
                                 ("gomutants", "none", "per-mutant", []))
                counts = re.findall(r"\b\d+\b", mutation["incomplete_reason"])
                expected = [] if restored == UNREADABLE else (["1"] if reused is None else ["1", "2"])
                self.assertEqual(counts, expected)
        self.assertEqual(len(self.read({"entries": [entry]}, "", [entry], 1)["mutants"]), 1)

    def test_a_lost_result_diagnostic_keeps_the_console_outcome(self):
        stream = gm_line(1, 1, "LIVED", "calc.go:5:7", "<" + GM_ARROW + "<=")
        mutation = self.read({"entries": []}, stream)

        mutant, = mutation["mutants"]
        self.assertEqual((mutant["status"], mutant["pendingReason"]), ("Pending", "result lost"))
        self.assertIn("LIVED", mutant["statusReason"])

    def test_entries_and_console_lines_become_mutants(self):
        a, k = GM_ARROW, "calc.go"
        entries = [{"status": "WEIRD", "rel_file": k, "line": 1, "col": 1}, gm_entry(1, 1, "o", "r", rel=""),
                   gm_entry("1", 1, "o", "r"), gm_entry(1, "1", "o", "r"),
                   gm_entry(1, [], "o", "r"), gm_entry(1, 1, "o", "r", rel=[]),
                   gm_entry(5, 7, "<", "<="), gm_entry(9, 9, "a", "b"), gm_entry(5, 7, "<<", ">=", "LIVED"),
                   gm_entry(7, 1, "x\ny", "c"), gm_entry(7, 1, "x\nz", "c", "LIVED", "U")]
        stream = "\n".join([
            gm_line(1, 9, "KILLED", k + ":7:1", "x"),  # either of the two edits at 7:1: no entry taken for it
            gm_line(2, 9, "KILLED", k + ":5:7", "<" + a + "<="),  # the entry 5:7 < -> <=
            gm_line(3, 9, "LIVED", k + ":5:7", "<" + a + ">="),  # no entry of that edit (the entry's is <<)
            gm_line(4, 9, "LIVED", k + ":5:7", "<" + a + ">="),
            gm_line(5, 9, "LIVED", k + ":9:2", "x" + a + "y"),
            gm_line(6, 9, "INFRA ERROR", k + ":9:9", "a" + a + "b"),  # never cached: not the entry 9:9
            gm_line(7, 9, "LIVED", k + ":3:3", "x" + a + "y" + a + "z"),
            gm_line(8, 9, "LIVED", k + ":4:4", "q")])
        mutation = self.read({"entries": entries}, stream)
        found = {m["id"]: (m["status"], m.get("pendingReason"), m.get("replacement"), m["mutatorName"],
                           m.get("consoleChange"), bool(m.get("statusReason"))) for m in mutation["mutants"]}
        lost = ("Pending", "result lost")
        self.assertEqual(found, {
            "calc.go:5:7:T:<=": ("Killed", None, "<=", "T", None, False),
            "calc.go:9:9:T:b": ("Killed", None, "b", "T", None, False),
            "calc.go:5:7:T:>=": ("Survived", None, ">=", "T", None, False),
            "calc.go:7:1:T:c": ("Killed", None, "c", "T", None, False),
            "calc.go:7:1:U:c": ("Survived", None, "c", "U", None, False),
            "calc.go:5:7:<" + a + ">=#1": lost + (">=", "?", None, True),
            "calc.go:5:7:<" + a + ">=#2": lost + (">=", "?", None, True),
            "calc.go:9:2:x" + a + "y#1": lost + ("y", "?", None, True),
            "calc.go:9:9:a" + a + "b#1": ("RuntimeError", None, "b", "?", "a" + a + "b", False),
            "calc.go:3:3:x" + a + "y" + a + "z#1": lost + ("y" + a + "z", "?", None, True),
            "calc.go:4:4:q#1": lost + (None, "?", None, True)})
        self.assertEqual((mutation["tool"], mutation["completeness"], mutation["plan_size"], mutation["unlisted"],
                          mutation["unreadable"]), ("gomutants", "partial", 9, 0, 6))

    def test_without_a_console_counter_m_is_not_known_and_nothing_is_unlisted(self):
        mutation = self.read({"entries": [gm_entry(5, 7, "<", "<=")]}, "")
        self.assertEqual((mutation["plan_size"], mutation["unlisted"]), (None, 0))


class GomutantsDropStateTest(unittest.TestCase):
    """The kept cache loses the entries of the mutants a run did not measure."""

    def drop(self, document, mutants):
        from progon.adapters.gomutants import CACHE, GomutantsAdapter
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        path = directory / CACHE
        path.write_text(json.dumps(document))
        state = GomutantsAdapter().drop_unmeasured_state(CACHE, path, mutants)
        return state, json.loads(path.read_text())

    @staticmethod
    def pending(line, col, replacement, mutator="?"):
        return model.new_mutant("m", "calc.go", mutator, "Pending", line, col, replacement,
                                pending_reason="result lost")

    def test_each_pending_mutant_s_entry_is_dropped_and_the_others_kept(self):
        from progon.adapters.base import STATE_OK
        entries = [gm_entry(5, 7, "<", "<="), gm_entry(6, 1, "a", "b"), gm_entry(9, 9, "c", "d"),
                   gm_entry(8, 8, "<", "<=")]  # the same edit at another place: another mutant's
        state, document = self.drop({"entries": entries}, [self.pending(5, 7, "<="), self.pending(6, 1, "b")])
        self.assertEqual((state, document["entries"]), (STATE_OK, entries[2:]))
        # a mutant of no known edit, with no entry at its place: nothing of it is kept, the others stay
        state, document = self.drop({"entries": entries}, [self.pending(4, 4, None)])
        self.assertEqual((state, document["entries"]), (STATE_OK, entries))

    def test_a_mutant_that_cannot_be_told_from_another_entry_or_has_no_place_keeps_nothing(self):
        from progon.adapters.base import STATE_FAILED
        two = [gm_entry(5, 7, "<", "<=", type_="T"), gm_entry(5, 7, "<", "<=", type_="U")]
        for document, mutant in (({"entries": two}, self.pending(5, 7, "<=")),
                                 ({"entries": two[:1]}, dict(self.pending(5, 7, "<="), location={})),
                                 ([1], self.pending(5, 7, "<="))):
            with self.subTest(document=document, mutant=mutant):
                self.assertEqual(self.drop(document, [mutant])[0], STATE_FAILED)


class GomutantsFragmentTest(unittest.TestCase):
    def fragment(self, selection):
        from progon.adapters.gomutants import GomutantsAdapter
        from progon import script
        options = GomutantsAdapter().validate_options({"args": []}, lambda key, msg: self.fail(msg))
        profile = type("P", (), {"options": options, "workdir": ".", "cpu": 2, "memory_mib": 2048})()
        paths = script.Paths(repo="/work/repo", results="/work/results", scratch="/work/.progon")
        return GomutantsAdapter().test_fragment(profile, dict({"targets": ["./..."]}, **selection),
                                                script.test_context(profile, "gomutants", paths))

    def test_the_tool_writes_its_own_report_and_its_console_and_since_narrows_it(self):
        text = self.fragment({})
        self.assertIn(" -v ", text)
        self.assertIn(" -o /work/results/gomutants/gomutants.json ", text)
        self.assertIn("/work/results/gomutants/stream.log", text)
        self.assertNotIn("--changed-since", text)
        self.assertIn("--changed-since", self.fragment({"since": {"ref": "main"}}))

    @unittest.skipUnless(shutil.which("sh"), "needs sh")
    def test_the_fragment_runs_the_tool_with_its_workers_and_its_report(self):
        # the fragment run over a gomutants stand-in that records its arguments: the tool gets `-w <workers>` (the
        # grant's 2 CPUs) and `-o <its own report>`, and what it prints is the console
        from progon import script
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        for name in ("repo", "results/progon", "W", "bin"):
            (directory / name).mkdir(parents=True, exist_ok=True)
        (directory / "bin" / "gomutants").write_text(textwrap.dedent("""\
            #!/bin/sh
            [ "$1" = --version ] && exit 0
            for a in "$@"; do printf '%s\\n' "$a"; done > "$STUB_ARGS"
            echo stub-marker
            """))
        (directory / "bin" / "gomutants").chmod(0o755)
        options = GomutantsAdapter().validate_options({"args": []}, lambda key, msg: self.fail(msg))
        profile = type("P", (), {"options": options, "workdir": ".", "cpu": 2, "memory_mib": 8192})()
        paths = script.Paths(repo=str(directory / "repo"), results=str(directory / "results"),
                             scratch=str(directory / "W"))
        ctx = script.test_context(profile, "gomutants", paths)
        from progon.adapters.gomutants import BINARY  # where the run installs it: the stand-in's place here
        fragment = GomutantsAdapter().test_fragment(profile, {"targets": ["./..."]}, ctx).replace(
            BINARY, str(directory / "bin" / "gomutants"))
        text = "\n".join(["set -u", "P=%s" % paths.progon, "W=%s" % paths.scratch, "progon_progress() { cat; }"]
                         + script.PROGON_TOOL + ["cd %s" % paths.repo, fragment])
        env = dict(os.environ, PATH="%s:%s" % (directory / "bin", os.environ.get("PATH", "")),
                   STUB_ARGS=str(directory / "args"))
        subprocess.run(["sh", "-c", text], env=env, capture_output=True, timeout=60)
        args = (directory / "args").read_text().splitlines()
        pairs = {args[i]: args[i + 1] for i in range(len(args) - 1) if args[i] in ("-w", "-o")}
        self.assertEqual(pairs, {"-w": "2", "-o": str(directory / "results" / "gomutants" / "gomutants.json")})
        self.assertEqual(args[-1], "./...")
        self.assertIn("stub-marker", (directory / "results" / "gomutants" / "stream.log").read_text())
        self.assertEqual(Path(ctx.exit_file).read_text().strip(), "0")


class GomutantsCollectSourcesTest(GomutantsPartialCase):
    """What collect makes of a Stryker report, gomutants' own report and its cache when one is not whole."""

    def edit_report(self, report, edit):
        document = json.loads((report / "mutation.json").read_text())
        edit(document["files"]["calc.go"]["mutants"])
        (report / "mutation.json").write_text(json.dumps(document))

    def test_a_mutant_whose_id_names_another_file_takes_the_report_s_key(self):
        report = self.copy(FIXTURES / "gomutants")
        self.edit_report(report, lambda mutants: mutants[0].update(id="other/x.go:F:T#1"))
        files = {m["id"]: m["file"] for m in self.collect(report)["mutants"]}
        self.assertEqual((files["other/x.go:F:T#1"], set(files.values())), ("calc.go", {"calc.go", "calc/calc.go"}))

    def test_the_console_s_found_count_above_what_the_report_lists_is_m(self):
        report = self.copy(FIXTURES / "gomutants")
        listed = sum(1 for m in self.collect(report)["mutants"] if m["status"] != "Ignored")
        stream = report / "stream.log"
        stream.write_text(stream.read_text().replace("36 found", "%d found" % (listed + 4)))
        mutation = self.collect(report)
        self.assertEqual((mutation["plan_size"], mutation["unlisted"], mutation["completeness"]),
                         (listed + 4, 4, "partial"))
        # without a found count, the M of the [N/M] lines (the mutants it tests) is not taken for the plan
        stream.write_text("\n".join(line.replace("/33]", "/99]") for line in stream.read_text().splitlines()
                                    if "found" not in line))
        self.assertEqual(self.collect(report)["plan_size"], listed)

    def test_a_record_of_the_report_that_cannot_be_read_makes_it_partial(self):
        report = self.copy(FIXTURES / "gomutants")
        self.edit_report(report, lambda mutants: mutants[0].pop("status"))
        mutation = self.collect(report)
        self.assertEqual((mutation["completeness"], mutation["unreadable"]), ("partial", 1))

    def test_a_report_that_cannot_be_read_gives_way_to_the_next_source(self):
        report = self.copy(GOMUTANTS_SIGTERM)
        (report / "mutation.json").write_text("{cut")
        self.assertEqual(self.collect(report)["source"], "final")  # gomutants' own report
        (report / "gomutants.json").write_text("{cut")
        self.assertEqual(self.collect(report)["source"], "per-mutant")  # the run's cache
        (report / "gomutants-run-cache.json").write_text("{cut")
        self.assertEqual(self.collect(report)["completeness"], "none")

    def test_baseline_reads_its_kept_cache_without_a_channel_marker(self):
        for marker in (None, ""):
            with self.subTest(marker=marker):
                report = self.copy(GOMUTANTS_SIGTERM, without=("mutation.json", "gomutants.json"))
                kept = report.parent / "progon/state/gomutants-cache.json"
                kept.parent.mkdir(parents=True)
                (report / "gomutants-run-cache.json").rename(kept)
                if marker is not None:
                    (report / "progon-channel.txt").write_text(marker)
                mutation = GomutantsAdapter().collect(report, {}, {"targets": [], "baseline": True})[2]
                self.assertEqual(mutation["source"], "per-mutant")
                self.assertTrue(any(m["status"] == "Killed" for m in mutation["mutants"]))

    def test_a_truncated_cache_diagnostic_names_the_gomutants_version(self):
        report = self.copy(GOMUTANTS_SIGTERM, without=("mutation.json", "gomutants.json"))
        (report / "gomutants-version.txt").write_text("gomutants v0.7.4\n")
        (report / "gomutants-run-cache.json").write_text('{"entries": [')
        mutation = self.collect(report)
        self.assertEqual(mutation["completeness"], "none")
        self.assertIn("gomutants v0.7.4", mutation["incomplete_reason"])

    def test_an_own_report_with_malformed_file_records_gives_way_to_the_cache(self):
        for files in ([{"mutations": 3}], [True]):
            with self.subTest(files=files):
                report = self.copy(GOMUTANTS_SIGTERM, without=("mutation.json",))
                (report / "gomutants.json").write_text(json.dumps({"files": files}))
                self.assertEqual(self.collect(report)["source"], "per-mutant")

    def test_gomutants_own_report_that_changed_while_read_is_partial(self):
        from progon.adapters.base import Export
        report = self.copy(FIXTURES / "gomutants")
        document = json.loads((report / "mutation.json").read_text())
        mutations = [{"id": m["id"], "status": "KILLED", "line": m["location"]["start"]["line"],
                      "column": m["location"]["start"]["column"], "type": m["mutatorName"]}
                     for m in document["files"]["calc.go"]["mutants"]]
        (report / "gomutants.json").write_text(json.dumps({"files": [{"mutations": mutations}]}))
        (report / "mutation.json").unlink()
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)

        def export(changed):
            return Export(sent=True, root=directory, marker={"declared": [], "exported": 0, "skipped": [],
                                                             "changed": changed, "limit_hit": None, "failed": None})
        self.assertEqual(self.collect(report, export([]))["completeness"], "complete")
        changed = self.collect(report, export(["results/gomutants/gomutants.json"]))
        self.assertEqual(changed["completeness"], "partial")
        # a report with a reason of its own keeps it, the change follows it
        mutations[0]["status"] = "WEIRD"
        (report / "gomutants.json").write_text(json.dumps({"files": [{"mutations": mutations}]}))
        own = self.collect(report, export([]))
        both = self.collect(report, export(["results/gomutants/gomutants.json"]))
        self.assertEqual((own["unreadable"], both["unreadable"], both["completeness"]), (1, 1, "partial"))
        self.assertNotEqual(own["incomplete_reason"], changed["incomplete_reason"])
        self.assertTrue(both["incomplete_reason"].startswith(own["incomplete_reason"]))
        self.assertTrue(both["incomplete_reason"].endswith(changed["incomplete_reason"]))

    def test_only_the_counter_left_keeps_the_selection_s_note_and_says_why_nothing_was_kept(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        report = directory / "results" / "gomutants"
        report.mkdir(parents=True)
        (report / "progon-channel.txt").write_text("disabled: why-it-was-off\n")
        (directory / "results" / "progon").mkdir()
        (directory / "results" / "progon" / "mutants.tsv").write_text("3\t9\n")
        selection = {"targets": [], "lines": {"calc.go": [[1, 2]]}, "line_targets": [["calc.go", "calc.go"]]}
        mutation = GomutantsAdapter().collect(report, {}, selection)[2]
        self.assertEqual((mutation["completeness"], len(mutation["notes"])), ("counter", 1))
        self.assertIn("calc.go", mutation["notes"][0])
        # the channel's reason once: the counter's reason is already the problems'
        self.assertEqual(mutation["incomplete_reason"].count("why-it-was-off"), 1)

    def test_r_is_0_only_for_a_run_whose_results_were_kept_on_the_way_without_baseline(self):
        report = self.copy(FIXTURES / "gomutants")
        self.assertIsNone(self.collect(report)["reused"])  # no channel decision
        (report / "progon-channel.txt").write_text("disabled: why\n")
        self.assertIsNone(self.collect(report)["reused"])
        (report / "progon-channel.txt").write_text("enabled\n")
        self.assertEqual(self.collect(report)["reused"], 0)


@unittest.skipUnless(shutil.which("sh"), "the fragment runs in sh")
class GomutantsChannelTest(unittest.TestCase):
    """The run's own cache for every gomutants version, read by its format; a --cache of the args is left."""

    STUB = textwrap.dedent("""\
        #!/bin/sh
        if [ "$1" = --version ]; then printf '%s\\n' "$STUB_VERSION"; exit 0; fi
        printf '%s\\n' "$@" > "$STUB_ARGS"
        """)

    def run_fragment(self, version, args=(), state=None, config=None):
        from progon import script
        from progon.adapters import gomutants
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        for name in ("repo", "results/progon", "W", "bin"):
            (directory / name).mkdir(parents=True)
        if config is not None:
            (directory / "repo/.gomutants.yml").write_text(config)
        stub = directory / "bin" / "gomutants"
        stub.write_text(self.STUB)
        stub.chmod(0o755)
        options = GomutantsAdapter().validate_options({"args": list(args)}, lambda key, msg: self.fail(msg))
        profile = type("P", (), {"options": options, "workdir": ".", "cpu": 1, "memory_mib": 2048})()
        paths = script.Paths(repo=str(directory / "repo"), results=str(directory / "results"),
                             scratch=str(directory / "W"))
        ctx = script.test_context(profile, "gomutants", paths, state_dir=state and str(directory / state))
        with mock.patch.object(gomutants, "BINARY", str(stub)):
            fragment = GomutantsAdapter().test_fragment(profile, {"targets": ["./..."]}, ctx)
        text = "\n".join(["set -u", "P=%s" % paths.progon, "W=%s" % paths.scratch, "progon_progress() { cat; }"]
                         + script.PROGON_TOOL + ["cd %s" % paths.repo, fragment])
        env = dict(os.environ, STUB_VERSION=version, STUB_ARGS=str(directory / "args"))
        subprocess.run(["sh", "-c", text], env=env, capture_output=True, timeout=60, check=True)
        report = directory / "results" / "gomutants"
        argv = (directory / "args").read_text().splitlines()
        return [a for a in argv if a.startswith("--cache")], (report / "progon-channel.txt").read_text().strip(), report

    def test_every_version_writes_the_run_s_cache_into_the_results(self):
        # (progon-356) a release progon has never seen (v0.8.0 came out after the client) keeps its cache on: whether
        # progon reads it is its format's question, not its version's
        for version in ("gomutants v0.7.3 (commit: none, built: unknown)", "gomutants v0.7.5", "gomutants v0.8.0",
                        "gomutants v1.2.3", ""):
            with self.subTest(version=version):
                cache, channel, report = self.run_fragment(version)
                self.assertEqual((cache, channel), (["--cache=%s/gomutants-run-cache.json" % report], "enabled"))

    def test_the_stryker_report_goes_to_the_results_and_a_cache_of_the_args_turns_the_channel_off(self):
        _, _, report = self.run_fragment("gomutants v0.7.4")
        argv = (report.parent.parent / "args").read_text().splitlines()
        self.assertEqual(argv[argv.index("--stryker-output") + 1], "%s/mutation.json" % report)
        for args in (["--cache", "own.json"], ["--cache=own.json"]):
            with self.subTest(args=args):
                cache, channel, _ = self.run_fragment("gomutants v0.7.4", args)
                self.assertTrue(channel.startswith("disabled: the profile's args set --cache"), channel)

    def test_a_cache_of_another_format_is_not_read_and_the_run_says_so_once_with_its_version(self):
        cache, channel, report = self.run_fragment("gomutants v9.0.0")
        self.assertEqual(channel, "enabled")
        document = json.loads((GOMUTANTS_SIGTERM / "gomutants-run-cache.json").read_text())
        for entry in document["entries"]:
            entry["file"] = entry.pop("rel_file")  # a format progon does not read
        Path(cache[0].split("=", 1)[1]).write_text(json.dumps(document))
        shutil.copyfile(GOMUTANTS_SIGTERM / "mutation.json", report / "mutation.json")
        shutil.copyfile(GOMUTANTS_SIGTERM / "stream.log", report / "stream.log")
        mutation = GomutantsAdapter().collect(report, {}, {"targets": []})[2]
        self.assertEqual(len(mutation["mutants"]), 44)  # the tool's whole report as before
        notes = [n for n in mutation["notes"] if "v9.0.0" in n]
        self.assertEqual(len(notes), 1)
        self.assertIn("rel_file", notes[0])

    def test_a_baseline_run_keeps_its_cache_whatever_the_version(self):
        for version in ("gomutants v0.7.4", "gomutants v0.8.0", "gomutants v9.0.0"):
            with self.subTest(version=version):
                cache, channel, report = self.run_fragment(version, state="state")
                self.assertEqual(cache, ["--cache=%s/state/gomutants-cache.json" % report.parent.parent])
                self.assertEqual(channel, "enabled")

    def test_a_cache_of_the_args_is_the_project_s(self):
        cache, channel, _ = self.run_fragment("gomutants v0.7.4", args=["--cache=own.json"])
        self.assertEqual(cache, ["--cache=own.json"])
        self.assertIn("--cache=own.json", channel)

    def test_only_versions_with_a_ratchet_override_the_configured_baseline(self):
        for version, expected in (("gomutants v0.7.5", []), ("gomutants v0.8.0", ["--baseline="])):
            with self.subTest(version=version):
                _, _, report = self.run_fragment(version, config="baseline: missing.json\n")
                argv = (report.parent.parent / "args").read_text().splitlines()
                self.assertEqual([arg for arg in argv if arg.startswith("--baseline")], expected)

    def test_explicit_ratchet_flags_are_rejected_in_profile_args(self):
        def fail(key, message):
            raise UsageError(key, message)

        for args in (["--baseline", "a.json"], ["-baseline=a.json"], ["--baseline-update"],
                     ["-baseline-force=true"]):
            with self.subTest(args=args), self.assertRaises(UsageError):
                GomutantsAdapter().validate_options({"args": args}, fail)


needs_diagnostic_tools = unittest.skipUnless(shutil.which("timeout") and shutil.which("setsid"),
                                             "the legacy baseline diagnostic needs timeout and setsid")


class GomutantsBaselineRerunTest(unittest.TestCase):
    """A failed baseline of a gomutants before v0.8.0: the runner runs gomutants' go test again, as gomutants ran it,
    into baseline-rerun.log; from v0.8.0, which shows its output, it does not."""

    GOMUTANTS = textwrap.dedent("""\
        #!/bin/sh
        if [ "$1" = --version ]; then echo 'gomutants v0.7.5'; exit 0; fi
        echo 'Measuring baseline...gomutants: baseline test failed: exit status 1'
        exit 1
        """)
    GO = textwrap.dedent("""\
        #!/bin/sh
        pwd > "$STUB_DIR/go-cwd"
        printf '%s\\n' "$@" > "$STUB_DIR/go-args"
        echo '--- FAIL: TestSaveOnce (0.00s)'
        cp "$STUB_DIR/results/gomutants/baseline-rerun.status" "$STUB_DIR/go-diagnostic-status"
        if [ "$STUB_WATCH" = yes ]; then
            activity="$STUB_DIR/results/progon/activity.txt"
            for attempt in 1 2 3 4 5; do
                grep -q '^baseline-diagnostic: --- FAIL:' "$activity" && break
                sleep 1
            done
            cp "$activity" "$STUB_DIR/go-activity"
        fi
        exit 1
        """)

    def run_fragment(self, args=(), config=None, failed=True, version="gomutants v0.7.5",
                     tool_exit=1, timeout_seconds=60, watch=False, diagnostic_exit=None, deadline=False,
                     compare_patch=False, go_script=None, missing_tool=None, runner=None):
        """Run the generated script over ./a and ./b/..., with stand-ins for gomutants and its diagnostic go test."""
        from progon import script
        from progon.adapters import gomutants
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        for name in ("repo", "results/progon", "W", "bin"):
            (directory / name).mkdir(parents=True)
        stub = self.GOMUTANTS.replace("gomutants v0.7.5", version).replace("exit 1", "exit %d" % tool_exit)
        for name, text in (("gomutants", stub if failed else stub.replace("baseline", "other")),
                           ("go", go_script or self.GO)):
            (directory / "bin" / name).write_text(text)
            (directory / "bin" / name).chmod(0o755)
        if diagnostic_exit is not None:
            timeout = directory / "bin" / "timeout"
            timeout.write_text(textwrap.dedent("""\
                #!/bin/sh
                if [ "$STUB_DIAGNOSTIC_EXIT" -lt 125 ] || [ "$STUB_DIAGNOSTIC_EXIT" -gt 127 ]; then
                    shift 3
                    "$@" || :
                fi
                if [ "$STUB_AT_DEADLINE" = yes ]; then : > "$STUB_DIR/deadline"; fi
                exit "$STUB_DIAGNOSTIC_EXIT"
                """))
            timeout.chmod(0o755)
            date = directory / "bin" / "date"
            date.write_text('#!/bin/sh\nif [ -f "$STUB_DIR/deadline" ]; then echo 160; else echo 100; fi\n')
            date.chmod(0o755)
        if config is not None:
            (directory / "repo" / ".gomutants.yml").write_text(config)
        if watch:
            sleep = directory / "bin" / "sleep"
            sleep.write_text('#!/bin/sh\nif [ "$1" = 2 ] && [ -f "$STUB_DIR/results/gomutants/baseline-rerun.status" ]; then\n'
                             '  printf "watcher probe\\n" >&2\nfi\n'
                             'exec %s "$@"\n' % shlex.quote(shutil.which("sleep")))
            sleep.chmod(0o755)
        patch = None
        if compare_patch:
            (directory / "repo" / "patched.txt").write_text("applied\n")
            patch = directory / "baseline.patch"
            patch.write_text("diff --git a/patched.txt b/patched.txt\nnew file mode 100644\n"
                             "--- /dev/null\n+++ b/patched.txt\n@@ -0,0 +1 @@\n+applied\n")
        options = GomutantsAdapter().validate_options({"args": list(args), "install": ""}, lambda key, msg: self.fail(msg))
        profile = type("P", (), {"options": options, "workdir": ".", "cpu": 1, "memory_mib": 2048, "env": {},
                                 "fixture": [], "prepare": [], "timeout_seconds": timeout_seconds})()
        paths = script.Paths(repo=str(directory / "repo"), results=str(directory / "results"),
                             scratch=str(directory / "W"))
        with (mock.patch.object(gomutants, "BINARY", str(directory / "bin" / "gomutants")),
              mock.patch.object(script, "ACTIVITY_SECONDS", 2 if watch else 1)):
            text = script.generate(profile, GomutantsAdapter(), {"targets": ["./a", "./b/..."]},
                                   "example-mutation", "gomutants", paths=paths,
                                   baseline_patch=str(patch) if patch else None)
        runner_bin = directory / "bin"
        if missing_tool:
            for name in (*script.RUNNER_TOOLS, "awk", "cp", "grep", "setsid", "sh", "tee", "timeout"):
                if name != missing_tool and (tool := shutil.which(name)):
                    (runner_bin / name).symlink_to(tool)
            runner_path = str(runner_bin)
        else:
            runner_path = "%s:%s" % (runner_bin, os.environ.get("PATH", ""))
        env = dict(os.environ, PATH=runner_path,
                   STUB_DIR=str(directory), STUB_WATCH="yes" if watch else "no",
                   STUB_DIAGNOSTIC_EXIT=str(diagnostic_exit), STUB_AT_DEADLINE="yes" if deadline else "no")
        if runner is not None:
            return runner(text, env, directory)
        result = subprocess.run(["sh", "-c", text], env=env, capture_output=True, timeout=60)
        report = directory / "results" / "gomutants"
        ran = (directory / "go-args").is_file()
        status = report / "baseline-rerun.status"
        self.assertEqual(result.returncode, int(tool_exit != 0), result.stderr.decode(errors="replace"))
        self.assertEqual((directory / "results/progon/test-exit").read_text().strip(), str(tool_exit))
        return ((directory / "go-args").read_text().splitlines() if ran else None,
                (directory / "go-cwd").read_text().strip() if ran else None,
                status.read_text().strip() if status.is_file() else None,
                (report / "baseline-rerun.log").read_text() if ran else None, directory)

    @needs_diagnostic_tools
    def test_the_go_test_of_the_baseline_runs_again_with_its_tags_and_test_flags(self):
        argv, cwd, status, log, directory = self.run_fragment(
            ["-w", "2", "--tags", "integration,db", "--test-flags=-short -run Test", "--test-flags", "-v"], watch=True)
        self.assertEqual(argv, ["test", "-json", "-count=1", "-tags=integration,db", "./a", "./b/...", "-short", "-run", "Test",
                                "-v"])
        self.assertEqual(cwd, str((directory / "repo").resolve()))  # where gomutants ran
        self.assertEqual((status, log), ("exit 1", "--- FAIL: TestSaveOnce (0.00s)\n"))
        self.assertIn("TestSaveOnce", (directory / "go-activity").read_text())
        self.assertIn("watcher probe", (directory / "results/progon/loop-activity.log").read_text())
        self.assertTrue((directory / "go-diagnostic-status").read_text().startswith("incomplete: "))
        rows = [row.split("\t")[:3] for row in (directory / "results/progon/stages.tsv").read_text().splitlines()]
        self.assertEqual(rows[-3:], [["test", "done", "1"], ["baseline-diagnostic", "start", ""],
                                     ["baseline-diagnostic", "ok", "0"]])

    @needs_diagnostic_tools
    def test_a_gomutants_that_shows_its_baseline_s_output_is_not_run_again(self):
        # (progon-356) from v0.8.0 gomutants prints the output of its failed baseline: no second go test; an earlier
        # version, or one whose number the runner cannot read, is run again
        for version in ("gomutants v0.8.0 (commit: none, built: unknown)", "gomutants v0.8.1", "gomutants v0.10.0",
                        "gomutants v1.0.0", "gomutants v0.8.1-0.20270101000000-abcdef123456"):
            with self.subTest(version=version):
                argv, _, status, _, _ = self.run_fragment(version=version)
                self.assertEqual((argv, status), (None, "shown"))
        for version in ("gomutants v0.7.5", "gomutants v0.7.10", "gomutants v0.7.6-0.20261218000000-abcdef123456",
                        "gomutants (devel)", ""):
            with self.subTest(version=version):
                argv, _, status, _, _ = self.run_fragment(version=version)
                self.assertEqual((argv, status), (["test", "-json", "-count=1", "./a", "./b/..."], "exit 1"))
        # its scope progon does not reproduce matters only to a rerun
        argv, _, status, _, _ = self.run_fragment(["--integration"], version="gomutants v0.8.0")
        self.assertEqual((argv, status), (None, "shown"))

    def test_no_rerun_without_a_failed_baseline(self):
        for failed, tool_exit in ((False, 1), (True, 0), (True, 137)):
            with self.subTest(failed=failed, tool_exit=tool_exit):
                argv, _, status, _, _ = self.run_fragment(failed=failed, tool_exit=tool_exit)
                self.assertEqual((argv, status), (None, None))

    def test_an_expired_diagnostic_budget_skips_go_test_and_keeps_the_baseline_failure(self):
        argv, _, status, _, directory = self.run_fragment(timeout_seconds=1)
        self.assertIsNone(argv)
        self.assertTrue(status.startswith("incomplete: "), status)
        tests, _, _ = GomutantsAdapter().collect(directory / "results/gomutants", {}, {})
        self.assertEqual([(t["name"], t["rawStatus"]) for t in tests], [("baseline test run", "initial-run")])

    def test_an_image_without_a_diagnostic_tool_keeps_the_main_failure(self):
        _, _, no_budget, _, _ = self.run_fragment(timeout_seconds=1)
        for missing in ("timeout", "setsid"):
            with self.subTest(missing=missing):
                argv, _, status, _, directory = self.run_fragment(missing_tool=missing)

                self.assertIsNone(argv)
                self.assertTrue(status.startswith("incomplete: "), status)
                self.assertNotEqual(status, no_budget)
                tests, _, _ = GomutantsAdapter().collect(directory / "results/gomutants", {}, {})
                self.assertEqual([(t["name"], t["rawStatus"]) for t in tests], [("baseline test run", "initial-run")])
                self.assertFalse((directory / "results/gomutants/baseline-rerun.log").exists())

    @needs_diagnostic_tools
    def test_a_bounded_diagnostic_reports_its_stop_and_keeps_the_failures_it_captured(self):
        cases = [(124, True, True), (137, True, True), (137, False, True), (125, False, False)]
        outcomes = []
        for code, deadline, ran in cases:
            with self.subTest(code=code, deadline=deadline):
                argv, _, status, _, directory = self.run_fragment(diagnostic_exit=code, deadline=deadline)
                outcomes.append(status)
                self.assertEqual(argv is not None, ran)
                self.assertTrue(status.startswith("incomplete: "), status)
                tests, _, _ = GomutantsAdapter().collect(directory / "results/gomutants", {}, {})
                self.assertEqual([t["name"] for t in tests],
                                 ["baseline test run", "TestSaveOnce"] if ran else ["baseline test run"])
        _, _, no_budget, _, _ = self.run_fragment(timeout_seconds=1)
        term, kill_at_deadline, kill_early, could_not_start = outcomes
        self.assertEqual(term, kill_at_deadline)
        self.assertEqual(len({term, kill_early, could_not_start, no_budget}), 4)

    def test_a_scope_progon_does_not_reproduce_skips_the_rerun_and_says_why(self):
        cases = {"--integration": (["--integration"], None, "--integration"),
                 "--config": (["--config", "ci.yml"], None, "ci.yml"),
                 "a config file that sets test flags": ([], "workers: 2\ntest-flags: -short\n", ".gomutants.yml"),
                 "a config file that sets tags, quoted": ([], 'workers: 2\n"tags": db\n', ".gomutants.yml")}
        for case, (args, config, named) in cases.items():
            with self.subTest(case=case):
                argv, _, status, _, _ = self.run_fragment(args, config)
                self.assertIsNone(argv)
                self.assertTrue(status.startswith("skipped: ") and named in status, status)

    @unittest.skipUnless(shutil.which("git") or shutil.which("patch"), "comparison needs git or patch")
    @needs_diagnostic_tools
    def test_comparison_respects_the_budget_left_by_the_main_diagnostic(self):
        from progon import orchestrate

        for at_deadline in (False, True):
            with self.subTest(at_deadline=at_deadline):
                _, _, _, log, directory = self.run_fragment(
                    diagnostic_exit=137, deadline=at_deadline, compare_patch=True)
                report = model.new_report({"project": "example", "kind": "mutation", "adapter": "gomutants"})
                plan = {"options": {}, "selection": {}, "baseline": True}
                outcome = {"run_state": "exited", "container_exit": 1, "vm": "vm", "grant_id": "grant",
                           "cleanup": "released", "refusal": None, "error": None, "oom_killed": False}
                orchestrate._finalize(report, directory, plan, GomutantsAdapter(), outcome, False)

                self.assertEqual(summary.verdict(report), (1, "FAILED"))
                self.assertIn("TestSaveOnce", log)
                self.assertTrue(any(s["name"] == "baseline-diagnostic" and s["status"] == "ok"
                                    for s in report["stages"]))
                self.assertEqual((directory / "repo/patched.txt").is_file(), at_deadline)
                if at_deadline:
                    self.assertFalse(report["baseline"]["holds"])
                    self.assertEqual(report["baseline"].get("skip_reason"), "diagnostic_budget")
                    self.assertTrue(report["baseline"]["line"])
                else:
                    self.assertEqual([t["name"] for t in report["baseline"]["tests_without"]],
                                     ["baseline test run", "TestSaveOnce"])

    @unittest.skipUnless(shutil.which("git") or shutil.which("patch"), "comparison needs git or patch")
    @needs_diagnostic_tools
    def test_comparison_after_diagnostics_has_no_runner_errors(self):
        def verify_runner(text, env, directory):
            result = subprocess.run(["sh", "-c", text], env=env, capture_output=True, timeout=60)
            stages = (directory / "results/progon/stages.tsv").read_text().splitlines()
            self.assertIn(["baseline-diagnostic", "ok", "0"], [line.split("\t")[:3] for line in stages])
            self.assertIn(["baseline", "done", "1"], [line.split("\t")[:3] for line in stages])
            self.assertEqual(result.stderr, b"")

        self.run_fragment(compare_patch=True, runner=verify_runner)

    @unittest.skipUnless(shutil.which("git") or shutil.which("patch"), "comparison needs git or patch")
    def test_comparison_starts_when_the_tool_already_reported_its_baseline_failure(self):
        argv, _, status, _, directory = self.run_fragment(version="gomutants v0.8.0", compare_patch=True)

        self.assertIsNone(argv)
        self.assertEqual(status, "shown")
        self.assertFalse((directory / "repo/patched.txt").is_file())
        self.assertTrue((directory / "results/gomutants-baseline/stream.log").is_file())

    @unittest.skipUnless(Path("/proc/self/stat").is_file(), "requires Linux process state")
    @unittest.skipUnless(shutil.which("git") or shutil.which("patch"), "comparison needs git or patch")
    @needs_diagnostic_tools
    def test_comparison_does_not_inherit_a_child_of_the_killed_diagnostic(self):
        for process_group in (-1, 0):
            with self.subTest(process_group=process_group):
                go_script = f"#!{sys.executable}\n" + textwrap.dedent(f"""\
                    import os
                    import signal
                    import subprocess
                    from pathlib import Path

                    directory = Path(os.environ["STUB_DIR"])
                    child_file = directory / "diagnostic-child"
                    if Path("patched.txt").is_file():
                        child = subprocess.Popen(["sleep", "60"], process_group={process_group})
                        child_file.write_text(str(child.pid))
                        # Like a PID-only timeout, stop the diagnostic without signalling its child.
                        os.kill(os.getpid(), signal.SIGKILL)

                    child = int(child_file.read_text())
                    try:
                        stat = Path(f"/proc/{{child}}/stat").read_text()
                    except FileNotFoundError:
                        state = "ended"
                    else:
                        state = stat.rsplit(") ", 1)[1].split()[0]
                    (directory / "child-at-comparison").write_text(state)
                    raise SystemExit(1)
                    """)
                _, _, _, _, directory = self.run_fragment(compare_patch=True, go_script=go_script)
                child = int((directory / "diagnostic-child").read_text())
                self.addCleanup(self.kill_diagnostic_child, child)
                self.assertIn((directory / "child-at-comparison").read_text(), {"ended", "Z"})

    @staticmethod
    def diagnostic_child_lives(pid):
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
        except FileNotFoundError:
            return False
        return stat.rsplit(") ", 1)[1].split()[0] != "Z"

    def kill_diagnostic_child(self, pid):
        if self.diagnostic_child_lives(pid):
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)

    @unittest.skipUnless(Path("/proc/self/stat").is_file(), "requires Linux process state")
    @needs_diagnostic_tools
    def test_external_stop_ends_a_diagnostic_that_ignores_term(self):
        go_script = f"#!{sys.executable}\n" + textwrap.dedent("""\
            import os
            import signal
            from pathlib import Path

            os.setpgrp()
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            directory = Path(os.environ["STUB_DIR"])
            pid = directory / "child.pid"
            pid.write_text(str(os.getpid()))
            pid.rename(directory / "diagnostic-ready")
            while True:
                signal.pause()
            """)

        def stop_when_ready(text, env, directory):
            marker = directory / "diagnostic-ready"
            process = subprocess.Popen(["sh", "-c", text], env=env, start_new_session=True,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                deadline = time.monotonic() + 20
                while not marker.is_file():
                    self.assertIsNone(process.poll(), "runner ended before the diagnostic began")
                    self.assertLess(time.monotonic(), deadline, "diagnostic did not begin")
                    time.sleep(0.05)
                child = int(marker.read_text())
                self.assertTrue(self.diagnostic_child_lives(child))
                process.terminate()
                self.assertEqual(process.wait(timeout=20), 143)
                rows = (directory / "results/progon/stages.tsv").read_text().splitlines()
                self.assertIn(["baseline-diagnostic", "stopped", "143"], [r.split("\t")[:3] for r in rows])
                self.assertFalse(self.diagnostic_child_lives(child))
            finally:
                if process.poll() is None:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=20)
                if marker.is_file():
                    self.kill_diagnostic_child(int(marker.read_text()))

        self.run_fragment(go_script=go_script, runner=stop_when_ready)

    @needs_diagnostic_tools
    def test_a_config_file_without_those_keys_is_no_reason_to_skip(self):
        # gomutants' example config lists those keys commented out: a comment sets nothing
        argv, _, status, _, _ = self.run_fragment(config='workers: 2\n# tags: "integration,debug"\n'
                                                         '# test-flags: "-short"\n# integration: true\n')
        self.assertEqual((argv, status), (["test", "-json", "-count=1", "./a", "./b/..."], "exit 1"))


class GomutantsBaselineScopeTest(unittest.TestCase):
    """The scope of gomutants' baseline read from the profile's args as Go's flag package reads them."""

    def test_the_args_give_its_tags_test_flags_and_what_progon_does_not_reproduce(self):
        from progon.adapters.gomutants import baseline_scope
        cases = [
            ([], ("", [], False)),
            (["-tags=a", "--tags", "b"], ("b", [], False)),  # the last one wins
            (["--test-flags", "-short  -count=1", "-test-flags=-v"], ("", ["-short", "-count=1", "-v"], False)),
            (["--integration"], ("", [], True)),
            (["--integration=false"], ("", [], False)),
            (["-integration=1"], ("", [], True)),
            (["--config=x.yml"], ("", [], True)),
            (["-w", "2", "--tags", "a"], ("a", [], False)),  # another flag's value is passed over
            (["--", "--tags=a"], ("", [], False)),  # the flags end at `--`
        ]
        for args, (tags, flags, skipped) in cases:
            with self.subTest(args=args):
                got = baseline_scope(args)
                self.assertEqual((got[0], got[1], got[2] is not None), (tags, flags, skipped))


SNET = FIXTURES / "stryker-net-channel"  # dotnet-stryker 5.2.0 (VsTest unless named): the HTML report's live channel
# The top level: a whole run, 101 mutants, 53 Ignored, 48 tested (40 Killed, 8 Survived), its reader connected late.
SNET_PLAN = 48


class SnetCase(unittest.TestCase):
    ANSWERED = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n"  # what curl -D keeps of the answer

    def report(self, fixture=SNET, events="events.sse", json_report=False, log="connect 1\n", start="initial.html",
               headers=ANSWERED):
        """A results directory of a run: the first HTML report and the events as the runner keeps them."""
        from progon.adapters import stryker_net
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        report = directory / "stryker-net"
        report.mkdir()
        if start:
            shutil.copyfile(fixture / start, report / stryker_net.START_HTML)
        if events:
            shutil.copyfile(fixture / events, report / stryker_net.EVENTS)
        if log is not None:
            (report / stryker_net.CHANNEL_LOG).write_text(log)
        if headers is not None:
            (report / stryker_net.CHANNEL_HEADERS).write_text(headers)
        if json_report:
            (report / "stryker" / "reports").mkdir(parents=True)
            shutil.copyfile(fixture / "mutation-report.json", report / "stryker" / "reports" / "mutation-report.json")
        return report

    def collect(self, report, export=None):
        return StrykerNetAdapter().collect(report, {}, {"targets": []}, export)[2]

    @staticmethod
    def statuses(mutation):
        return {m["id"]: (m["status"], m.get("pendingReason")) for m in mutation["mutants"]}

    @staticmethod
    def final(fixture=SNET):
        from progon.adapters.mutation import parse_mte
        return {m["id"]: (m["status"], None) for m in parse_mte(fixture / "mutation-report.json")[0]}


class SnetLiveTest(SnetCase):
    """What a run that died before its JSON report left: the first HTML report and its events (D6)."""

    def test_the_json_report_goes_first(self):
        report = self.report(json_report=True)
        events = (report / "stryker-net-events.txt").read_text().replace('"status":"Killed"', '"status":"Survived"')
        (report / "stryker-net-events.txt").write_text(events)
        mutation = self.collect(report)
        self.assertEqual(self.statuses(mutation), self.final())

    def test_the_first_report_with_every_event_gives_the_tool_s_statuses(self):
        # the reader connected late: Stryker.NET kept the events until then
        mutation = self.collect(self.report())
        self.assertEqual(self.statuses(mutation), self.final())
        self.assertEqual((mutation["completeness"], mutation["plan_size"], mutation["source"]),
                         ("complete", SNET_PLAN, "per-mutant"))
        self.assertEqual(SNET_PLAN, len([m for m in mutation["mutants"] if m["status"] != "Ignored"]))

    def test_a_last_report_without_the_json_is_partial_with_the_reason(self):
        mutation = self.collect(self.report(start="overwritten.html", events=None))
        self.assertEqual(self.statuses(mutation), self.final())
        self.assertEqual(mutation["completeness"], "partial")
        self.assertIn("JSON report is missing", mutation["incomplete_reason"])

    def test_an_event_cut_off_loses_its_mutant_s_result_and_one_without_an_id_is_unreadable(self):
        fixture = SNET / "oom-vstest"
        report = self.report(fixture, events="events-truncated.sse")  # 12 whole events, the 13th (id 5) cut
        mutation = self.collect(report)
        statuses = self.statuses(mutation)
        self.assertEqual(statuses["5"], ("Pending", "result lost"))
        final = self.final(fixture)
        measured = {k for k, v in statuses.items() if v[0] in ("Killed", "Survived", "Timeout")}
        self.assertEqual(len(measured), 12)  # one per whole event, each as the tool's report has it
        self.assertEqual({k: statuses[k] for k in measured}, {k: final[k] for k in measured})
        with open(report / "stryker-net-events.txt", "a") as handle:
            handle.write("\n\n\r\nevent:mutant-tested\r\ndata:{\"mutatorName\":")  # cut before its id
        self.assertEqual(self.collect(report)["unreadable"], 1)

    def test_repeated_ids_in_the_first_report_leave_only_a_count(self):
        from progon.adapters import stryker_net
        report = self.report()
        text = (report / stryker_net.START_HTML).read_text()
        index = text.index("app.report = ") + len("app.report = ")
        document, end = json.JSONDecoder().raw_decode(text, index)
        first = next(iter(document["files"].values()))
        first["mutants"].append(dict(first["mutants"][0]))
        (report / stryker_net.START_HTML).write_text(text[:index] + json.dumps(document) + text[end:])
        mutation = self.collect(report)
        self.assertEqual((mutation["completeness"], mutation["mutants"]), ("counter", []))
        self.assertIn("repeat", mutation["incomplete_reason"])

    def test_a_first_report_that_changed_while_read_is_partial(self):
        from progon.adapters.base import Export
        marker = {"declared": [], "exported": 0, "skipped": [], "limit_hit": None, "failed": None,
                  "changed": ["results/stryker-net/stryker-net-start.html"]}
        mutation = self.collect(self.report(), Export(sent=True, marker=marker))
        self.assertEqual(mutation["completeness"], "partial")
        self.assertIn("changed while it was read", mutation["incomplete_reason"])

    def test_a_json_report_cut_off_gives_way_to_the_live_channel(self):
        report = self.report(json_report=True)
        path = report / "stryker" / "reports" / "mutation-report.json"
        path.write_bytes(path.read_bytes()[:5000])  # the run died while Stryker.NET wrote it
        mutation = self.collect(report)
        self.assertEqual(self.statuses(mutation), self.final())  # every event and the first report were there
        self.assertEqual((mutation["source"], mutation["completeness"]), ("per-mutant", "partial"))
        self.assertIn("JSON report cannot be read", mutation["incomplete_reason"])

    def test_r_is_zero_without_baseline_and_unknown_with_it(self):
        for json_report in (True, False):
            with self.subTest(json_report=json_report):
                report = self.report(json_report=json_report)
                self.assertEqual(self.collect(report)["reused"], 0)
                mutation = StrykerNetAdapter().collect(report, {}, {"targets": [], "baseline": True})[2]
                self.assertIsNone(mutation["reused"])
                self.assertEqual(len([n for n in mutation["notes"] if "R unknown" in n]), 1)

    def test_a_final_report_s_pending_mutant_is_result_lost_and_m_is_its_plan(self):
        report = self.report(json_report=True)
        path = report / "stryker" / "reports" / "mutation-report.json"
        document = json.loads(path.read_text())
        first = next(m for f in document["files"].values() for m in f["mutants"] if m["status"] == "Killed")
        first["status"] = "Pending"  # a report written as the run stopped
        path.write_text(json.dumps(document))
        mutation = self.collect(report)
        self.assertEqual(self.statuses(mutation)[first["id"]], ("Pending", "result lost"))
        self.assertEqual(mutation["plan_size"], SNET_PLAN)

    def test_the_final_report_or_the_events_changed_while_read_are_partial(self):
        from progon.adapters.base import Export
        for name, json_report in (("stryker/reports/mutation-report.json", True), ("stryker-net-events.txt", False)):
            with self.subTest(changed=name):
                report = self.report(json_report=json_report)
                self.assertEqual(model.completeness(self.collect(report)), "complete")
                marker = {"declared": [], "exported": 0, "skipped": [], "limit_hit": None, "failed": None,
                          "changed": ["results/stryker-net/" + name]}
                mutation = self.collect(report, Export(sent=True, marker=marker))
                self.assertEqual(model.completeness(mutation), "partial")
                self.assertIn(name, mutation["incomplete_reason"])

    def test_a_connection_log_that_changed_while_read_does_not_show_the_channel_whole(self):
        from progon.adapters.base import Export
        marker = {"declared": [], "exported": 0, "skipped": [], "limit_hit": None, "failed": None,
                  "changed": ["results/stryker-net/stryker-net-channel.log"]}
        mutation = self.collect(self.report(SNET / "channel-drop"), Export(sent=True, marker=marker))
        pending = {v for v in self.statuses(mutation).values() if v[0] == "Pending"}
        self.assertEqual(pending, {("Pending", "result lost")})

    def test_a_death_before_the_first_mutant_measured_none_of_a_known_plan(self):
        report = self.report(events=None)
        (report / "stryker-net-events.txt").write_text("")
        mutation = self.collect(report)
        counts = model.measured_counts(mutation)
        self.assertEqual((counts["measured"], counts["plan_size"]), (0, SNET_PLAN))
        self.assertEqual(counts["pending_reasons"], {"not reached": SNET_PLAN})


class SnetChannelStateTest(SnetCase):
    """Not reached only with the channel whole from its start; else result lost, partial, the reason."""

    def test_a_whole_channel_makes_a_mutant_without_its_event_not_reached(self):
        mutation = self.collect(self.report(SNET / "channel-drop"))  # the first 5 events
        pending = {v for v in self.statuses(mutation).values() if v[0] == "Pending"}
        self.assertEqual(pending, {("Pending", "not reached")})

    def test_a_broken_or_never_made_connection_loses_the_results_without_an_event(self):
        for log in ("connect 1\nexit 0 9\nconnect 19\n", None):
            with self.subTest(log=log):
                mutation = self.collect(self.report(SNET / "channel-drop", log=log))
                pending = {v for v in self.statuses(mutation).values() if v[0] == "Pending"}
                self.assertEqual(pending, {("Pending", "result lost")})
                self.assertEqual(mutation["completeness"], "partial")
                self.assertIn("late or broken", mutation["incomplete_reason"])

    def stopped(self, log, stop):
        """The channel-drop run (its first 5 events) with the reader's log `log`, stopped at `stop` (stop.txt) or not."""
        report = self.report(SNET / "channel-drop", log=log)
        if stop is not None:
            (report.parent / "progon").mkdir()
            (report.parent / "progon" / "stop.txt").write_text("%d\trunning\n" % stop)
        return {v for v in self.statuses(self.collect(report)).values() if v[0] == "Pending"}

    def test_curl_killed_by_the_run_s_stop_is_no_break(self):
        # a run stopped at its timeout: the stop signals curl with Stryker.NET, and the reader writes that curl ended,
        # maybe connecting once more before the stop's KILL
        for log in ("connect 1\nexit 143 20\n", "connect 1\nexit 143 20\nconnect 21\nexit 7 21\n"):
            with self.subTest(log=log):
                self.assertEqual(self.stopped(log, 20), {("Pending", "not reached")})

    def test_a_stopped_run_with_every_event_is_whole(self):
        # stopped after its last event, before the JSON report: no mutant left not reached, nothing to say
        report = self.report(log="connect 1\nexit 143 20\n")
        (report.parent / "progon").mkdir()
        (report.parent / "progon" / "stop.txt").write_text("20\trunning\n")
        mutation = self.collect(report)
        self.assertEqual(model.completeness(mutation), "complete")
        self.assertNotIn("stopped", mutation.get("incomplete_reason") or "")

    def test_the_per_test_coverage_capture_is_a_phase_that_logs_nothing(self):
        adapter = StrykerNetAdapter()
        self.assertEqual(adapter.quiet_phase(
            "test: [21:42:01 INF] Capturing per-test coverage for 4736 tests across 1 assemblies"),
            "Stryker.NET's per-test coverage capture of 4736 tests")
        self.assertIsNone(adapter.quiet_phase("test: [21:42:01 INF] Starting MTP initial test run"))
        self.assertIsNone(adapter.quiet_phase(None))
        phase = "Stryker.NET's per-test coverage capture of 9 tests"
        self.assertEqual(adapter.quiet_phase("test: [21:42:01 INF] Capturing per-test-in-isolation coverage for 9 "
                                             "tests"), phase)
        # a test's warning inside it keeps it, as does a read with no line
        self.assertEqual(adapter.quiet_phase("test: [22:01:13 WRN] r1: Test run timed out while capturing per-test "
                                             "coverage for T1; marking as Dubious", phase), phase)
        self.assertEqual(adapter.quiet_phase(None, phase), phase)
        # its end line, the mutants' plan or another stage ends it (the lines of the MTP sample's log)
        log = (FIXTURES / "stryker-net-xunit3" / "mtp" / "stream.log").read_text().splitlines()
        end = next(line for line in log if "coverage capture complete" in line)
        self.assertIsNone(adapter.quiet_phase("test: " + end, phase))
        self.assertIsNone(adapter.quiet_phase("test: [21:23:03 INF] 18    total mutants will be tested", phase))
        self.assertIsNone(adapter.quiet_phase("finalize: copying the report", phase))

    def test_a_stopped_run_says_some_not_reached_may_have_been_under_test(self):
        # Stryker.NET says when a mutant's test run ends, never when one starts, and may test several in one session:
        # no number is known
        report = self.report(SNET / "channel-drop", log="connect 1\nexit 143 20\n")
        (report.parent / "progon").mkdir()
        (report.parent / "progon" / "stop.txt").write_text("20\trunning\n")
        reason = self.collect(report)["incomplete_reason"]
        self.assertIn("the run was stopped: some of the mutants not reached may have been under test, or had a result "
                      "on its way, at the stop", reason)

    def test_an_exit_that_is_not_the_stop_s_is_a_break(self):
        cases = {"before the stop": ("connect 1\nexit 143 19\n", 20),
                 "curl's own end at the stop": ("connect 1\nexit 0 20\n", 20),
                 # a KILL (for memory) in the second of the stop: the stop sends TERM, nothing shows it was the stop's
                 "another signal at the stop": ("connect 1\nexit 137 20\n", 20),
                 "no stop": ("connect 1\nexit 143 20\n", None),
                 "a reconnection before the stop": ("connect 1\nexit 18 9\nconnect 10\nexit 143 20\n", 20)}
        for name, (log, stop) in cases.items():
            with self.subTest(case=name):
                self.assertEqual(self.stopped(log, stop), {("Pending", "result lost")})

    def test_a_connection_never_answered_proves_no_channel(self):
        # `connect` is written before curl starts: a run killed then leaves it with nothing answered
        mutation = self.collect(self.report(SNET / "channel-drop", headers=None))
        self.assertEqual({v for v in self.statuses(mutation).values() if v[0] == "Pending"},
                         {("Pending", "result lost")})

    def test_an_event_that_cannot_be_read_leaves_no_mutant_not_reached(self):
        report = self.report(SNET / "channel-drop")
        with open(report / "stryker-net-events.txt", "a") as handle:
            handle.write("\r\nevent:mutant-tested\r\ndata:{\"mutatorName\":\n\n")  # a whole event, no id
        mutation = self.collect(report)
        self.assertEqual({v for v in self.statuses(mutation).values() if v[0] == "Pending"},
                         {("Pending", "result lost")})

    def test_an_answer_without_a_file_of_events_rules_out_nothing(self):
        mutation = self.collect(self.report(SNET / "channel-drop", events=None))
        self.assertEqual({v for v in self.statuses(mutation).values() if v[0] == "Pending"},
                         {("Pending", "result lost")})

    def test_an_event_of_no_mutant_of_the_first_report_leaves_no_mutant_not_reached(self):
        for identity in ('""', "null", '"9999"'):
            with self.subTest(id=identity):
                report = self.report(SNET / "channel-drop")
                with open(report / "stryker-net-events.txt", "a") as handle:
                    handle.write('\r\nevent:mutant-tested\r\ndata:{"id":%s,"status":"Killed"}\r\n\n\n' % identity)
                mutation = self.collect(report)
                self.assertEqual({v for v in self.statuses(mutation).values() if v[0] == "Pending"},
                                 {("Pending", "result lost")})

    def test_a_broken_channel_of_a_run_that_ended_takes_the_json_report(self):
        mutation = self.collect(self.report(log="connect 1\nexit 0 9\nconnect 19\n", json_report=True))
        self.assertEqual(self.statuses(mutation), self.final())
        self.assertEqual(model.completeness(mutation), "complete")

    def test_without_curl_a_run_that_died_leaves_the_counter_and_one_line(self):
        report = self.report(start=None, events=None, log=None)
        (report / "progon-channel.txt").write_text("disabled: curl is not in the image\n")
        (report.parent / "progon").mkdir()
        (report.parent / "progon" / "mutants.tsv").write_text("12\t48\t\n")
        mutation = self.collect(report)
        self.assertEqual((mutation["completeness"], mutation["done"], mutation["plan_size"]), ("counter", 12, 48))
        self.assertIn("curl is not in the image", mutation["incomplete_reason"])
        self.assertFalse(mutation.get("notes"))  # the reason is the one line
        (report.parent / "progon" / "mutants.tsv").unlink()
        (report.parent / "progon" / "stop.txt").write_text("20\trunning\n")  # stopped: with no data, says why
        mutation = self.collect(report)  # nothing left but why
        self.assertEqual((mutation["completeness"], mutation["mutants"]), ("none", []))
        self.assertIn("curl is not in the image", mutation["incomplete_reason"])


class SnetChannelChoiceTest(unittest.TestCase):
    """Only a known version and no reporters of the project's own: the project's own reporters are left as they are, and the run is as before, with one line."""

    def fragment(self, command=("dotnet", "stryker"), args=(), config=None):
        from progon.script import Paths, test_context
        options = StrykerNetAdapter().validate_options({"command": list(command), "args": list(args)},
                                                       lambda key, msg: self.fail(msg))
        profile = type("P", (), {"options": options, "workdir": ".", "cpu": 1, "memory_mib": 2048})()
        selection = {"targets": []}
        if config:
            selection["config_channel"] = config
        return StrykerNetAdapter().test_fragment(profile, selection, test_context(profile, "stryker-net", Paths()))

    def test_the_project_s_reporters_turn_the_channel_off_and_stay(self):
        cases = {"--reporter in args": dict(args=["--reporter", "cleartext"]),
                 "--open-report in args": dict(args=["--open-report:html"]),
                 "-r in the command": dict(command=["dotnet", "stryker", "-r", "markdown"]),
                 "reporters in the config": dict(config={"reporters": True}),
                 "open-report in the config": dict(config={"open_report": True}),
                 "another command": dict(command=["dotnet", "tool", "run", "dotnet-stryker"])}
        for name, case in cases.items():
            with self.subTest(case=name):
                fragment = self.fragment(**case)
                self.assertIn("disabled: ", fragment)
                self.assertNotIn("--open-report:html\"", fragment)
                self.assertNotIn("curl -sN", fragment)
                for given in case.get("args", []):
                    self.assertIn(given, fragment)

    def test_a_full_report_with_the_channel_off_keeps_its_result_and_says_so_once(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        (directory / "stryker" / "reports").mkdir(parents=True)
        shutil.copyfile(SNET / "mutation-report.json", directory / "stryker" / "reports" / "mutation-report.json")
        (directory / "progon-channel.txt").write_text("disabled: the profile's command line sets --reporter\n")
        mutation = StrykerNetAdapter().collect(directory, {}, {"targets": []})[2]
        self.assertEqual(len(mutation["mutants"]), 101)
        self.assertEqual(len([n for n in mutation["notes"] if "--reporter" in n]), 1)


class SnetTesthostTest(SnetCase):
    """A crashed test host is seen, never proven a kill for memory of one mutant's attempt (the spike's
    branch "no"): the statuses stay, the run warns; a managed heap that runs out stays Killed."""

    def run_report(self, fixture, logs=()):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        (directory / "stryker" / "reports").mkdir(parents=True)
        (directory / "stryker" / "logs").mkdir()
        shutil.copyfile(fixture / "mutation-report.json", directory / "stryker" / "reports" / "mutation-report.json")
        for name in logs:
            shutil.copyfile(fixture / name, directory / "stryker" / "logs" / Path(name).name)
        return StrykerNetAdapter().collect(directory, {}, {"targets": []})[2]

    def test_a_vstest_crash_keeps_the_timeouts_and_warns(self):
        mutation = self.run_report(SNET / "oom-vstest", logs=["logs/vstest-runner-0.txt"])
        statuses = self.statuses(mutation)
        # 3 and 9 ran their test host out of memory, 97 shared a group with 3; 18 and 28 threw OutOfMemoryException
        self.assertEqual([statuses[k][0] for k in ("3", "9", "97", "18", "28")],
                         ["Timeout", "Timeout", "Timeout", "Killed", "Killed"])
        self.assertTrue(mutation["unbound_signal"])
        self.assertFalse(mutation.get("bound_kernel_oom"))
        self.assertNotIn("Pending", {v[0] for v in statuses.values()})

    def test_an_mtp_crash_keeps_its_runtime_errors_and_warns(self):
        mutation = self.run_report(SNET / "oom-mtp")
        self.assertEqual([self.statuses(mutation)[k][0] for k in ("3", "9")], ["RuntimeError", "RuntimeError"])
        self.assertTrue(mutation["unbound_signal"])

    def test_a_managed_heap_out_of_memory_stays_killed_and_the_run_says_its_kills_may_be_that(self):
        # 18 filled the GC heap up to its limit, 28 threw OutOfMemoryException itself: the report cannot tell them
        # from any other kill, only VSTest's test host log names the exception
        heap = SNET / "managed-heap"
        mutation = self.run_report(heap, logs=sorted(p.name for p in heap.glob("Runner*.txt")))
        self.assertEqual([self.statuses(mutation)[k][0] for k in ("18", "28")], ["Killed", "Killed"])
        self.assertFalse(mutation.get("unbound_signal"))
        self.assertEqual(model.completeness(mutation), "complete")
        noted = [n for n in mutation.get("notes") or [] if "OutOfMemoryException" in n]
        self.assertEqual(len(noted), 1, mutation.get("notes"))
        self.assertIn("may", noted[0])
        self.assertNotIn("during the mutations", noted[0])  # the log does not say which test run it was
        # a note, not a verdict: the run stays GREEN
        self.assertEqual(summary.verdict({"stages": [], "results": {"tests": []}, "mutation": mutation})[1], "GREEN")

    @staticmethod
    def heap_noted(mutation):
        return [n for n in mutation.get("notes") or [] if "OutOfMemoryException" in n]

    def test_without_an_out_of_memory_exception_in_the_logs_there_is_no_such_note(self):
        # a crash of the test host (oom-vstest's VSTest log) is not an exception of a test; MTP writes no such log
        for fixture, logs in ((SNET / "oom-vstest", ["logs/vstest-runner-0.txt"]), (SNET / "oom-mtp", [])):
            with self.subTest(fixture=fixture.name):
                self.assertFalse(self.heap_noted(self.run_report(fixture, logs=logs)))

    def test_the_type_named_without_a_test_that_failed_with_it_is_no_such_note(self):
        heap = SNET / "managed-heap"
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        fixture = directory / "fixture"
        fixture.mkdir()
        shutil.copyfile(heap / "mutation-report.json", fixture / "mutation-report.json")
        host = sorted(heap.glob("Runner*.txt"))[0].read_text().splitlines(keepends=True)
        failed = next(n for n, line in enumerate(host) if "[FAIL]" in line)
        cases = {
            # Stryker.NET's own log naming the type, with Killed mutants
            "log-20261201.txt": "[02:11:40 DBG] Mutator skipped System.OutOfMemoryException in Heap.Keep\n",
            # a test host log that names it in a line of no failed test
            "Runner 1-log.host.26-12-01_02-11-41_1_1.txt": "".join(host[:failed] + host[failed + 1:]),
        }
        for name, text in cases.items():
            with self.subTest(log=name):
                (fixture / name).write_text(text)
                self.assertFalse(self.heap_noted(self.run_report(fixture, logs=[name])))
                (fixture / name).unlink()

    def test_the_real_trace_without_a_killed_mutant_is_no_such_note(self):
        heap = SNET / "managed-heap"
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        document = json.loads((heap / "mutation-report.json").read_text())
        for entry in document["files"].values():
            for record in entry["mutants"]:
                if record["status"] == "Killed":
                    record["status"] = "Survived"
        (directory / "mutation-report.json").write_text(json.dumps(document))
        names = sorted(p.name for p in heap.glob("Runner*.txt"))
        for name in names:
            shutil.copyfile(heap / name, directory / name)
        self.assertFalse(self.heap_noted(self.run_report(directory, logs=names)))

    def test_the_kept_baseline_report_keeps_only_what_was_measured(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        path = directory / "stryker-net-baseline.json"
        shutil.copyfile(SNET / "mutation-report.json", path)
        mutants = [{"id": "1", "status": "Pending"}, {"id": "2", "status": "Killed"}]
        self.assertEqual(StrykerNetAdapter().drop_unmeasured_state("stryker-net-baseline.json", path, mutants), "ok")
        kept = {m["id"] for f in json.loads(path.read_text())["files"].values() for m in f["mutants"]}
        self.assertNotIn("1", kept)
        self.assertIn("2", kept)
        path.write_text('{"files": []}')
        self.assertEqual(StrykerNetAdapter().drop_unmeasured_state("stryker-net-baseline.json", path, mutants),
                         "failed")


class SnetTestRunnerChoiceTest(unittest.TestCase):
    """A run whose test projects are all on xUnit v3 gets Stryker.NET's MTP test runner, one without any as before; a
    mix is refused before the run; a test runner the profile or the config chooses overrides all of it."""

    XUNIT3 = SAMPLES / "dotnet-mutation-xunit3"  # xunit.v3 4.0.1, xunit.runner.visualstudio 4.0.0
    XUNIT2 = SAMPLES / "dotnet-mutation"  # xunit 2.9.2
    # the xUnit v2 sample's test project next to the xUnit v3 one, and a solution of all three projects
    MIX = {"Legacy.Tests/Legacy.Tests.csproj": (SAMPLES / "dotnet-mutation" / "Calc.Tests" /
                                                "Calc.Tests.csproj").read_text(),
           "All.sln": "\n".join('Project("{FAE04EC0-301F-11D3-BF4B-00C04F79EFBC}") = "%s", "%s", "{%s}"\nEndProject'
                                % (name, path, guid) for name, path, guid in (
                                    ("Calc", "Calc\\Calc.csproj", "1"), ("Calc.Tests", "Calc.Tests\\Calc.Tests.csproj", "2"),
                                    ("Legacy.Tests", "Legacy.Tests\\Legacy.Tests.csproj", "3")))}

    def choose(self, sample=XUNIT3, workdir="Calc.Tests", files=None, **options):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        shutil.copytree(sample, directory, dirs_exist_ok=True)
        for name, text in (files or {}).items():
            (directory / name).parent.mkdir(parents=True, exist_ok=True)
            (directory / name).write_text(text)
        adapter = StrykerNetAdapter()
        profile = type("P", (), {"options": adapter.validate_options(options, lambda key, msg: self.fail(msg)),
                                 "workdir": workdir})()
        selection = {"targets": [], "mode": "full"}
        adapter.snapshot_extras(profile, selection, directory)
        return selection.get("test_runner")

    def test_test_projects_all_on_xunit_v3_get_the_mtp_runner(self):
        self.assertEqual(self.choose(), "mtp")
        # named by --test-project from a workdir above it (its directory or its file), and with the package in
        # Directory.Build.props
        self.assertEqual(self.choose(workdir=".", args=["--test-project", "Calc.Tests/Calc.Tests.csproj"]), "mtp")
        self.assertEqual(self.choose(workdir=".", args=["-tp", "Calc.Tests"]), "mtp")
        props = ('<Project><ItemGroup><PackageReference Include="xunit.v3.core" Version="4.0.1" /></ItemGroup>'
                 '</Project>')
        # (next to the test project: one at the root would make the product a test project too)
        self.assertEqual(self.choose(self.XUNIT2, files={"Calc.Tests/Directory.Build.props": props}), "mtp")
        # the solution of the args, the config's, or the one of a workdir without project files: its test projects
        sln = {"V3.sln": self.MIX["All.sln"].rsplit("Project(", 1)[0]}
        self.assertEqual(self.choose(workdir=".", files=sln), "mtp")
        self.assertEqual(self.choose(workdir=".", files=dict(sln, **{"Other.sln": "", "Calc.Tests/x.txt": ""}),
                                     args=["--solution", "V3.sln"]), "mtp")
        self.assertEqual(self.choose(workdir=".", files=dict(sln, **{
            "Other.sln": "", "stryker-config.json": '{"stryker-config": {"solution": "V3.sln"}}'})), "mtp")

    def test_test_projects_without_xunit_v3_keep_stryker_net_s_default(self):
        self.assertIsNone(self.choose(self.XUNIT2))
        # the run's test project is the one --test-project names: another project on xUnit v3 is not the run's, nor
        # one of a solution the run does not take
        self.assertIsNone(self.choose(self.XUNIT2, workdir=".", args=["-tp", "Calc.Tests/Calc.Tests.csproj"],
                                      files={"Other/Other.csproj": (self.XUNIT3 / "Calc.Tests" /
                                                                    "Calc.Tests.csproj").read_text()}))
        parts = self.MIX["All.sln"].split("Project(")
        legacy = {"Legacy.Tests/Legacy.Tests.csproj": self.MIX["Legacy.Tests/Legacy.Tests.csproj"],
                  "Legacy.sln": "Project(".join([parts[0], parts[1], parts[3]]), "All.sln": self.MIX["All.sln"]}
        self.assertIsNone(self.choose(workdir=".", files=legacy, args=["--solution", "Legacy.sln"]))

    def test_test_projects_that_mix_xunit_v3_with_others_are_refused(self):
        cases = {"a solution": dict(workdir=".", files=self.MIX),
                 "test projects named": dict(workdir=".", files={
                     k: v for k, v in self.MIX.items() if not k.endswith(".sln")}, args=[
                     "-tp", "Calc.Tests/Calc.Tests.csproj", "-tp", "Legacy.Tests/Legacy.Tests.csproj"])}
        for name, case in cases.items():
            with self.subTest(case=name):
                with self.assertRaises(UsageError) as caught:
                    self.choose(**case)
                message = str(caught.exception)
                self.assertIn("xUnit v3 (Calc.Tests/Calc.Tests.csproj)", message)
                self.assertIn("others (Legacy.Tests/Legacy.Tests.csproj)", message)
                self.assertIn("separate kinds or profiles", message)

    def test_a_runner_the_profile_or_the_config_chooses_overrides_the_choice_and_the_refusal(self):
        config = {"Calc.Tests/stryker-config.json": '{"stryker-config": {"test-runner": "vstest"}}'}
        cases = {"--test-runner": dict(args=["--test-runner", "vstest"]),
                 "-t": dict(args=["-t", "vstest"]),
                 "--test-runner:value": dict(args=["--test-runner:vstest"]),
                 "4.12.0's --testrunner": dict(args=["--testrunner", "mtp"]),
                 "in the command": dict(command=["dotnet", "stryker", "--test-runner", "vstest"]),
                 "the config": dict(files=config),
                 "a mix, with the args' runner": dict(workdir=".", files=self.MIX, args=["-t", "mtp"]),
                 "a mix, with the config's runner": dict(workdir=".", files=dict(self.MIX, **{
                     "stryker-config.json": '{"stryker-config": {"test-runner": "vstest"}}'}))}
        for name, case in cases.items():
            with self.subTest(case=name):
                self.assertIsNone(self.choose(**case))

    def test_a_solution_in_workdir_is_stryker_net_s_solution_mode(self):
        # a product project next to the solution: Stryker.NET still runs the solution (it lies in workdir), whose test
        # project is on xUnit v3
        product = '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net10.0</TargetFramework>' \
                  '</PropertyGroup></Project>'
        sln = self.MIX["All.sln"].rsplit("Project(", 1)[0] + \
            'Project("{FAE04EC0-301F-11D3-BF4B-00C04F79EFBC}") = "Product", "Product.csproj", "{4}"\nEndProject'
        self.assertEqual(self.choose(workdir=".", files={"Product.csproj": product, "V3.sln": sln}), "mtp")
        # a solution elsewhere (--solution): the run is the project of workdir, Stryker.NET's target-project mode
        self.assertIsNone(self.choose(workdir="Calc", files={"V3.sln": sln}, args=["--solution", "../V3.sln"]))

    def test_a_solution_progon_cannot_read_decides_nothing(self):
        # not the dotnet adapter's refusal (it names options.runner): Stryker.NET's build says what is wrong
        self.assertIsNone(self.choose(workdir=".", files={"Bad.slnx": "<Solution><Project Path="}))

    def test_the_project_filter_keeps_the_test_projects_of_the_products_it_selects(self):
        # Legacy.Tests on xUnit v2 tests Legacy, Calc.Tests on xUnit v3 tests Calc: --project Calc leaves only the
        # latter in the run, as Stryker.NET matches test projects to the products it mutates
        product = '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net10.0</TargetFramework>' \
                  '</PropertyGroup></Project>'
        legacy_tests = self.MIX["Legacy.Tests/Legacy.Tests.csproj"].replace("../Calc/Calc.csproj",
                                                                            "../Legacy/Legacy.csproj")
        sln = self.MIX["All.sln"] + \
            '\nProject("{FAE04EC0-301F-11D3-BF4B-00C04F79EFBC}") = "Legacy", "Legacy\\Legacy.csproj", "{5}"\nEndProject'
        files = dict(self.MIX, **{"All.sln": sln, "Legacy/Legacy.csproj": product,
                                  "Legacy.Tests/Legacy.Tests.csproj": legacy_tests})
        self.assertEqual(self.choose(workdir=".", files=files, args=["--project", "calc.csproj"]), "mtp")
        self.assertEqual(self.choose(workdir=".", files=dict(files, **{
            "stryker-config.json": '{"stryker-config": {"project": "Calc.csproj"}}'})), "mtp")
        self.assertIsNone(self.choose(workdir=".", files=files, args=["-p", "Legacy.csproj"]))
        with self.assertRaises(UsageError):
            self.choose(workdir=".", files=files)
        # a test project that references no product of the solution is not known to be in the run
        self.assertEqual(self.choose(workdir=".", files=dict(files, **{
            "Legacy.Tests/Legacy.Tests.csproj": legacy_tests.replace("../Legacy/Legacy.csproj", "../Gone/Gone.csproj")
        })), "mtp")

    def legacy_split(self):
        """MIX with Legacy.Tests (xUnit v2) testing a product of its own, Legacy, and an All.sln over all four."""
        product = '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net10.0</TargetFramework>' \
                  '</PropertyGroup></Project>'
        legacy_tests = self.MIX["Legacy.Tests/Legacy.Tests.csproj"].replace("../Calc/Calc.csproj",
                                                                            "../Legacy/Legacy.csproj")
        sln = self.MIX["All.sln"] + \
            '\nProject("{FAE04EC0-301F-11D3-BF4B-00C04F79EFBC}") = "Legacy", "Legacy\\Legacy.csproj", "{5}"\nEndProject'
        return dict(self.MIX, **{"All.sln": sln, "Legacy/Legacy.csproj": product,
                                 "Legacy.Tests/Legacy.Tests.csproj": legacy_tests})

    def test_target_project_mode_keeps_the_test_projects_of_the_product_it_mutates(self):
        files = {k: v for k, v in self.legacy_split().items() if not k.endswith(".sln")}
        both = ["-tp", "Calc.Tests/Calc.Tests.csproj", "-tp", "Legacy.Tests/Legacy.Tests.csproj"]
        # --project Calc: Stryker.NET mutates Calc, with the test projects that reference it (Legacy.Tests is unused)
        self.assertEqual(self.choose(workdir=".", files=files, args=["--project", "Calc.csproj"] + both), "mtp")
        self.assertIsNone(self.choose(workdir=".", files=files, args=["--project", "Legacy.csproj"] + both))
        # no filter and two products no test project shares: Stryker.NET stops, progon decides nothing
        self.assertIsNone(self.choose(workdir=".", files=files, args=both))
        # the project of workdir is the filter when test projects are named
        self.assertEqual(self.choose(workdir="Calc", files=files, args=[
            "-tp", "../Calc.Tests/Calc.Tests.csproj", "-tp", "../Legacy.Tests/Legacy.Tests.csproj"]), "mtp")

    def test_the_project_filter_is_matched_against_the_container_path(self):
        files = self.legacy_split()
        self.assertEqual(self.choose(workdir=".", files=files, args=["--project", "/work/repo/Calc/Calc.csproj"]),
                         "mtp")
        self.assertEqual(self.choose(workdir=".", files=files, args=["-p", "repo/Calc"]), "mtp")

    def test_a_conditional_import_or_project_reference_is_not_counted(self):
        project = (SAMPLES / "dotnet-mutation" / "Calc.Tests" / "Calc.Tests.csproj").read_text().replace(
            "</Project>", '  <Import Project="V3.props" Condition="\'$(UseV3)\' == \'true\'" />\n</Project>')
        props = '<Project><ItemGroup><PackageReference Include="xunit.v3" Version="4.0.1" /></ItemGroup></Project>'
        self.assertIsNone(self.choose(self.XUNIT2, files={"Calc.Tests/Calc.Tests.csproj": project,
                                                          "Calc.Tests/V3.props": props}))
        # the same import without its Condition: every build references xUnit v3
        self.assertEqual(self.choose(self.XUNIT2, files={
            "Calc.Tests/Calc.Tests.csproj": project.replace(' Condition="\'$(UseV3)\' == \'true\'"', ""),
            "Calc.Tests/V3.props": props}), "mtp")
        # Legacy.Tests references Calc only under a Condition: --project Calc does not take it
        files = self.legacy_split()
        files["Legacy.Tests/Legacy.Tests.csproj"] = files["Legacy.Tests/Legacy.Tests.csproj"].replace(
            "</Project>", '  <ItemGroup Condition="\'$(Old)\' == \'true\'">\n'
                          '    <ProjectReference Include="../Calc/Calc.csproj" />\n  </ItemGroup>\n</Project>')
        self.assertEqual(self.choose(workdir=".", files=files, args=["--project", "Calc.csproj"]), "mtp")

    def test_a_test_package_only_under_a_condition_leaves_a_product_a_product(self):
        # a Directory.Build.props every project reads, xUnit v3 only for the test projects: Calc stays the product
        props = ('<Project><ItemGroup Condition="\'$(IsTestProject)\' == \'true\'">'
                 '<PackageReference Include="xunit.v3" Version="4.0.1" /></ItemGroup></Project>')
        sln = self.MIX["All.sln"].rsplit("Project(", 1)[0].rstrip("\n")
        self.assertEqual(self.choose(workdir=".", files={"Directory.Build.props": props, "V3.sln": sln}), "mtp")

    def test_an_mstest_sdk_project_is_a_test_project_of_the_mix(self):
        # the test SDK of the project element, no PackageReference: a VSTest test project next to the xUnit v3 one
        files = {k: v for k, v in self.legacy_split().items() if not k.endswith(".sln")}
        files["Legacy.Tests/Legacy.Tests.csproj"] = (
            '<Project Sdk="MSTest.Sdk/4.0.0"><PropertyGroup><UseVSTest>true</UseVSTest></PropertyGroup>'
            '<ItemGroup><ProjectReference Include="../Calc/Calc.csproj" /></ItemGroup></Project>')
        with self.assertRaises(UsageError):
            self.choose(workdir=".", files=files, args=["-p", "Calc.csproj", "-tp", "Calc.Tests/Calc.Tests.csproj",
                                                        "-tp", "Legacy.Tests/Legacy.Tests.csproj"])

    def test_a_project_reference_an_import_brings_counts(self):
        project = (SAMPLES / "dotnet-mutation-xunit3" / "Calc.Tests" / "Calc.Tests.csproj").read_text()
        moved = project.replace('<ProjectReference Include="../Calc/Calc.csproj" />', "").replace(
            "</Project>", '  <Import Project="Refs.props" />\n</Project>')
        refs = '<Project><ItemGroup><ProjectReference Include="../Calc/Calc.csproj" /></ItemGroup></Project>'
        self.assertEqual(self.choose(files={"Calc.Tests/Calc.Tests.csproj": moved, "Calc.Tests/Refs.props": refs}),
                         "mtp")

    def test_a_project_only_on_the_xunit_package_is_a_test_project_of_the_mix(self):
        # Stryker.NET's own test packages make a test project, with no runner package dotnet would know
        files = {k: v for k, v in self.legacy_split().items() if not k.endswith(".sln")}
        files["Legacy.Tests/Legacy.Tests.csproj"] = (
            '<Project Sdk="Microsoft.NET.Sdk"><ItemGroup><PackageReference Include="xunit" Version="2.9.2" />'
            '<ProjectReference Include="../Calc/Calc.csproj" /></ItemGroup></Project>')
        with self.assertRaises(UsageError):
            self.choose(workdir=".", files=files, args=["-p", "Calc.csproj", "-tp", "Calc.Tests/Calc.Tests.csproj",
                                                        "-tp", "Legacy.Tests/Legacy.Tests.csproj"])

    def test_a_project_reference_progon_cannot_resolve_decides_nothing(self):
        project = (SAMPLES / "dotnet-mutation-xunit3" / "Calc.Tests" / "Calc.Tests.csproj").read_text().replace(
            '<ProjectReference Include="../Calc/Calc.csproj" />',
            '<ProjectReference Include="../Calc/Calc.csproj" /><ProjectReference Include="$(Shared)/Lib.csproj" />')
        self.assertIsNone(self.choose(files={"Calc.Tests/Calc.Tests.csproj": project}))

    def test_a_project_reference_removed_or_excluded_decides_nothing(self):
        # MSBuild may take away a reference a Directory.Build file adds: progon evaluates no item operation
        props = '<Project><ItemGroup><ProjectReference Include="../Calc/Calc.csproj" /></ItemGroup></Project>'
        project = (SAMPLES / "dotnet-mutation-xunit3" / "Calc.Tests" / "Calc.Tests.csproj").read_text().replace(
            '<ProjectReference Include="../Calc/Calc.csproj" />', '<ProjectReference Remove="../Calc/Calc.csproj" />'
            '<ProjectReference Include="../Calc/Calc.csproj" />')
        self.assertIsNone(self.choose(files={"Calc.Tests/Calc.Tests.csproj": project,
                                             "Calc.Tests/Directory.Build.props": props}))

    def test_a_test_package_removed_or_excluded_decides_nothing(self):
        props = '<Project><ItemGroup><PackageReference Include="xunit.v3" Version="4.0.1" /></ItemGroup></Project>'
        project = (SAMPLES / "dotnet-mutation-xunit3" / "Calc.Tests" / "Calc.Tests.csproj").read_text().replace(
            '<PackageReference Include="xunit.v3" Version="4.0.1" />', '<PackageReference Remove="xunit.v3" />')
        self.assertIsNone(self.choose(files={"Calc.Tests/Calc.Tests.csproj": project,
                                             "Calc.Tests/Directory.Build.props": props}))

    def test_an_empty_is_test_project_is_unset(self):
        project = (SAMPLES / "dotnet-mutation-xunit3" / "Calc.Tests" / "Calc.Tests.csproj").read_text().replace(
            "</Project>", "  <PropertyGroup><IsTestProject></IsTestProject></PropertyGroup>\n</Project>")
        self.assertEqual(self.choose(files={"Calc.Tests/Calc.Tests.csproj": project}), "mtp")

    def test_a_branch_of_a_choose_is_conditional(self):
        # xunit in the When, xunit.v3 in the Otherwise: a Debug build is on xUnit v2, a Release one on v3
        project = (SAMPLES / "dotnet-mutation-xunit3" / "Calc.Tests" / "Calc.Tests.csproj").read_text().replace(
            '<PackageReference Include="xunit.v3" Version="4.0.1" />', "").replace(
            "</Project>", '  <Choose>\n    <When Condition="\'$(Configuration)\' == \'Debug\'"><ItemGroup>'
                          '<PackageReference Include="xunit" Version="2.9.2" /></ItemGroup></When>\n'
                          '    <Otherwise><ItemGroup><PackageReference Include="xunit.v3" Version="4.0.1" />'
                          '</ItemGroup></Otherwise>\n  </Choose>\n</Project>')
        self.assertIsNone(self.choose(files={"Calc.Tests/Calc.Tests.csproj": project}))

    def test_an_xunit_v3_reference_under_a_condition_is_not_counted(self):
        # an xUnit v2 project with xUnit v3 only for an opt-in build: progon evaluates no condition
        project = (SAMPLES / "dotnet-mutation" / "Calc.Tests" / "Calc.Tests.csproj").read_text().replace(
            "</Project>", '  <ItemGroup Condition="\'$(V3)\' == \'true\'">\n'
                          '    <PackageReference Include="xunit.v3" Version="4.0.1" />\n  </ItemGroup>\n</Project>')
        self.assertIsNone(self.choose(self.XUNIT2, files={"Calc.Tests/Calc.Tests.csproj": project}))
        self.assertIsNone(self.choose(self.XUNIT2, files={"Calc.Tests/Calc.Tests.csproj": project.replace(
            '<ItemGroup Condition="\'$(V3)\' == \'true\'">\n    <PackageReference Include="xunit.v3"',
            '<ItemGroup>\n    <PackageReference Condition="\'$(V3)\' == \'true\'" Include="xunit.v3"')}))

    def test_a_null_or_commented_test_runner_of_the_config_chooses_none(self):
        for text in ('{"stryker-config": {"test-runner": null}}',
                     '{"stryker-config": {\n  // "test-runner": "vstest",\n  "thresholds": {"break": 0}}}'):
            with self.subTest(config=text):
                self.assertEqual(self.choose(files={"Calc.Tests/stryker-config.json": text}), "mtp")


class SnetCoverageTest(unittest.TestCase):
    """Stryker.NET's coverage capture failed: one line, and with no kill a warning that the survivors may be false.
    The fixtures are runs of Stryker.NET 5.2.0 over samples/dotnet-mutation-xunit3 (--full): `vstest` on its default
    runner (no coverage, 18 Survived), `mtp` with --test-runner mtp (13 Killed, 5 Survived)."""

    def collect(self, fixture, logs=("stream.log", "log-20261211.txt"), document=None):
        from progon.adapters import stryker_net
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        (directory / "stryker" / "reports").mkdir(parents=True)
        (directory / "stryker" / "logs").mkdir()
        target = directory / "stryker" / "reports" / "mutation-report.json"
        if document is None:
            shutil.copyfile(fixture / "mutation-report.json", target)
        else:
            target.write_text(json.dumps(document))
        for name in logs:
            if (fixture / name).is_file():
                shutil.copyfile(fixture / name, directory / (stryker_net.STREAM if name == "stream.log"
                                                             else "stryker/logs/" + name))
        return StrykerNetAdapter().collect(directory, {}, {"targets": []})[2]

    @staticmethod
    def coverage_notes(mutation):
        return [n for n in mutation.get("notes") or [] if "coverage capture failed" in n]

    def test_a_failed_capture_without_a_kill_says_the_survivors_may_be_false(self):
        for logs in (("stream.log",), ("log-20261211.txt",)):  # the console or the log, each says it
            with self.subTest(logs=logs):
                mutation = self.collect(FIXTURES / "stryker-net-xunit3" / "vstest", logs=logs)
                self.assertEqual({m["status"] for m in mutation["mutants"]} - {"Ignored"}, {"Survived"})
                notes = self.coverage_notes(mutation)
                self.assertEqual(len(notes), 1)
                self.assertIn("against all the tests", notes[0])
                self.assertIn("the survivors may be false", notes[0])

    def test_a_failed_capture_with_a_kill_says_only_that_it_was_slow(self):
        fixture = FIXTURES / "stryker-net-xunit3" / "vstest"
        document = json.loads((fixture / "mutation-report.json").read_text())
        record = next(m for f in document["files"].values() for m in f["mutants"] if m["status"] == "Survived")
        record["status"] = "Killed"
        notes = self.coverage_notes(self.collect(fixture, document=document))
        self.assertEqual(len(notes), 1)
        self.assertIn("against all the tests", notes[0])
        self.assertNotIn("false", notes[0])

    def test_a_failed_capture_in_a_run_of_several_projects_is_said_of_one_of_them(self):
        # Stryker.NET captures each mutated project's coverage apart, its line names none: a kill in another
        # project does not clear the doubt about the survivors of the one it failed for
        fixture = FIXTURES / "stryker-net-xunit3" / "vstest"
        lines = (fixture / "log-20261211.txt").read_text().splitlines(keepends=True)
        found = next(i for i, line in enumerate(lines) if "to mutate." in line)
        lines.insert(found + 1, lines[found].replace("/work/repo/Calc/Calc.csproj", "/work/repo/Words/Words.csproj"))
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        (directory / "log-20261211.txt").write_text("".join(lines))
        shutil.copyfile(fixture / "mutation-report.json", directory / "mutation-report.json")
        document = json.loads((fixture / "mutation-report.json").read_text())
        next(m for f in document["files"].values() for m in f["mutants"] if m["status"] == "Survived")["status"] = \
            "Killed"
        notes = self.coverage_notes(self.collect(directory, logs=("log-20261211.txt",), document=document))
        self.assertEqual(len(notes), 1)
        self.assertIn("at least one of the run's 2 mutated projects", notes[0])
        self.assertIn("its survivors are false", notes[0])

    def test_the_console_names_the_mutated_projects_too(self):
        fixture = FIXTURES / "stryker-net-xunit3" / "vstest"
        lines = (fixture / "stream.log").read_text().splitlines(keepends=True)
        found = next(i for i, line in enumerate(lines) if "to mutate." in line)
        lines.insert(found + 1, lines[found].replace("/work/repo/Calc/Calc.csproj", "/work/repo/Words/Words.csproj"))
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        (directory / "stream.log").write_text("".join(lines))
        shutil.copyfile(fixture / "mutation-report.json", directory / "mutation-report.json")
        notes = self.coverage_notes(self.collect(directory, logs=("stream.log",)))
        self.assertEqual(len(notes), 1)
        self.assertIn("at least one of the run's 2 mutated projects", notes[0])
        # the log and the console name the same project once
        notes = self.coverage_notes(self.collect(fixture))
        self.assertNotIn("mutated projects", notes[0])

    def test_a_failed_capture_is_said_when_the_run_ended_before_any_report(self):
        from progon.adapters import stryker_net
        base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, base)
        directory = base / "stryker-net"  # the run's results: no live counter next to it
        directory.mkdir()
        shutil.copyfile(FIXTURES / "stryker-net-xunit3" / "vstest" / "stream.log", directory / stryker_net.STREAM)
        # a run that ended by itself: no result, so the summary gives the tool's own error line
        self.assertIsNone(StrykerNetAdapter().collect(directory, {}, {"targets": []})[2])
        # a run stopped at its timeout: why it went slow
        (base / "progon").mkdir()
        (base / "progon" / "stop.txt").write_text("20\trunning\n")
        mutation = StrykerNetAdapter().collect(directory, {}, {"targets": []})[2]
        self.assertEqual(mutation["completeness"], model.NONE)
        self.assertEqual(len(self.coverage_notes(mutation)), 1)
        # nothing said, no result made up
        (directory / stryker_net.STREAM).write_text("Stryker.NET started\n")
        self.assertIsNone(StrykerNetAdapter().collect(directory, {}, {"targets": []})[2])

    def test_a_run_without_the_channel_that_ended_by_itself_keeps_the_tool_s_error(self):
        from progon.adapters import stryker_net
        from progon.adapters.base import CHANNEL_FILE
        base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, base)
        directory = base / "stryker-net"
        directory.mkdir()
        (directory / CHANNEL_FILE).write_text("disabled: curl is not in the image\n")
        (directory / stryker_net.STREAM).write_text("error CS1002: ; expected\n")
        # no result: the summary gives the build's error line
        self.assertIsNone(StrykerNetAdapter().collect(directory, {}, {"targets": []})[2])
        (base / "progon").mkdir()
        (base / "progon" / "stop.txt").write_text("20\trunning\n")
        mutation = StrykerNetAdapter().collect(directory, {}, {"targets": []})[2]
        self.assertEqual(mutation["completeness"], model.NONE)
        self.assertIn("not kept on the way", mutation["incomplete_reason"])

    def test_a_captured_coverage_says_nothing(self):
        mutation = self.collect(FIXTURES / "stryker-net-xunit3" / "mtp")
        self.assertIn("Killed", {m["status"] for m in mutation["mutants"]})
        self.assertEqual(self.coverage_notes(mutation), [])


SJS = FIXTURES / "stryker-js-events"  # StrykerJS 10.1.1 (vitest runner), 27 mutants; 3 test runners die of SIGKILL
SJS_SELECTION = {"targets": [], "events": {"refused": None, "dir": "reports/mutation/events"}, "workdir_prefix": ""}


class StrykerJsEventsCase(unittest.TestCase):
    def run_dir(self, case="acts-1runner", report=False, version="10.1.1", marker=None, drop=(), replace=None):
        """results/stryker-js of a run and its declared exports: the event-recorder's files under repo/."""
        from progon.adapters.base import Export
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        out = directory / "results" / "stryker-js"
        out.mkdir(parents=True)
        if report:
            shutil.copyfile(SJS / case / "mutation.json", out / "mutation.json")
        (out / "stryker-js-version.txt").write_text(version + "\n")
        (out / "progon-channel.txt").write_text("enabled\n" if version == "10.1.1" else
                                                "disabled: @stryker-mutator/core %s is not a version\n" % version)
        events = directory / "results" / ".progon-export" / "repo" / "reports" / "mutation" / "events"
        shutil.copytree(SJS / case / "events", events)
        for name in drop:
            (events / name).unlink()
        for name, source in (replace or {}).items():
            shutil.copyfile(source, events / name)
        export = Export(sent=True, root=directory / "results" / ".progon-export" / "repo", marker=dict(
            {"declared": ["repo/reports/mutation/events/*.json"], "exported": 1, "skipped": [], "changed": [],
             "limit_hit": None, "failed": None}, **(marker or {})))
        return out, export

    def collect(self, out, export, selection=None):
        return StrykerJsAdapter().collect(out, {}, selection or dict(SJS_SELECTION), export)[2]

    @staticmethod
    def statuses(mutation):
        return {m["id"]: (m["status"], m.get("pendingReason")) for m in mutation["mutants"]}


class StrykerJsEventsTest(StrykerJsEventsCase):
    """A run without its JSON report: the event-recorder's events (D1, D3)."""

    def test_interrupted_plan_keeps_timing_when_the_runner_observed_the_stop(self):
        started = {"started": 1800.5}
        for timing, marker, changed, expected in (
            (started, "2000\trunning\n", [], (800, 199.5)),
            (started, "2000\trunning\n", ["results/progon/stop.txt"], (None, None)),
            (started, "2000\texited\n", [], (None, None)),
            (started, "1800\trunning\n", [], (None, None)),
            (started, None, [], (None, None)),
            ({"started": 0}, "2000\trunning\n", [], (None, None)),
            ({"started": True}, "2000\trunning\n", [], (None, None)),
            ({"started": float("inf")}, "2000\trunning\n", [], (None, None)),
            ({}, "2000\trunning\n", [], (None, None)),
            ({"execution": 199.5}, None, [], (800, 199.5)),
        ):
            with self.subTest(timing=timing, marker=marker, changed=changed):
                out, export = self.run_dir("cancel", marker={"changed": changed})
                (out / "mutation-timing.json").write_text(json.dumps({"setup": 800, **timing}))
                if marker is not None:
                    stop = out.parent / "progon" / "stop.txt"
                    stop.parent.mkdir()
                    stop.write_text(marker)
                mutation = self.collect(out, export, dict(SJS_SELECTION, budget_plugins=[]))
                self.assertEqual(mutation["plan_size"], 27)
                self.assertEqual((mutation.get("mutation_setup_seconds"), mutation.get("mutation_execution_seconds")),
                                 expected)

    def test_completed_report_does_not_time_execution_through_a_later_stop(self):
        out, export = self.run_dir(report=True)
        (out / "mutation-timing.json").write_text('{"setup": 800, "started": 1800.5}')
        stop = out.parent / "progon" / "stop.txt"
        stop.parent.mkdir()
        stop.write_text("2000\trunning\n")

        mutation = self.collect(out, export, dict(SJS_SELECTION, budget_plugins=[]))

        self.assertNotIn("mutation_setup_seconds", mutation)
        self.assertNotIn("mutation_execution_seconds", mutation)

    def test_interruption_reports_a_late_outcome_without_carrying_it_into_the_retry(self):
        out, export = self.run_dir("cancel", drop=["00025-onMutantTested.json", "00026-onMutantTested.json"])
        results, run_dir = out.parent, out.parent.parent
        native = results / state.RESULTS_DIR / INCREMENTAL
        native.parent.mkdir(parents=True)
        document = json.loads((SJS / "cancel" / "incremental.json").read_text())
        records = document["files"]["src/numbers.js"]["mutants"]
        document["files"]["src/numbers.js"]["mutants"] = [record for record in records if int(record["id"]) < 22]
        native.write_text(json.dumps(document))
        manifest = results / state.MANIFEST_DIR / (INCREMENTAL + ".txt")
        manifest.parent.mkdir(parents=True)
        manifest.write_text("file\n")
        report = model.new_report({})
        report["stages"].append(dict(model.new_stage("test", "fail"), cancelled=True))
        report["mutation"] = self.collect(out, export, dict(SJS_SELECTION, resume=True))

        self.assertEqual(self.statuses(report["mutation"])["22"], ("Killed", None))
        plan = {"resume": {"source": "same-source-and-selection", "files": [INCREMENTAL]}}
        resume.keep(report, run_dir, plan, StrykerJsAdapter(),
                    {"results_whole": True, "resume_image": "sha256:" + "a" * 64})
        checkpoint = json.loads((results / resume.DIRECTORY / INCREMENTAL).read_text())
        kept = {record["id"]: record["status"] for record in checkpoint["files"]["src/numbers.js"]["mutants"]}
        self.assertEqual(kept["21"], "Killed")
        self.assertNotIn("22", kept)

    def test_events_without_the_plan_keep_the_incremental_records(self):
        # only the dry run's event is left; the incremental file this run wrote holds 25 results: they are the data
        tested = ["%05d-onMutantTested.json" % n for n in range(2, 27)]
        out, export = self.run_dir("cancel", drop=["00001-onMutationTestingPlanReady.json"] + tested)
        state = out.parent / "progon" / "state"
        state.mkdir(parents=True)
        shutil.copyfile(SJS / "cancel" / "incremental.json", state / "stryker-incremental.json")
        from progon.adapters.mutation import mte_mutants
        written = [m for m in mte_mutants(json.loads((SJS / "cancel" / "incremental.json").read_text()), "i")[0]
                   if m["status"] != "Pending"]
        mutation = self.collect(out, export, dict(SJS_SELECTION, baseline=True))
        self.assertEqual(sorted(m["id"] for m in mutation["mutants"]), sorted(m["id"] for m in written))
        self.assertIsNone(mutation["plan_size"])
        self.assertEqual(model.completeness(mutation), "partial")
        # the file's columns are UTF-16 units: an emoji (two units, one character) before record 3 (2:7-2:13) on its
        # line moves its place by the prefix's characters
        prefix = "/*\U0001F600*/"
        document = prefixed(json.loads((SJS / "cancel" / "incremental.json").read_text()), "src/numbers.js", 2,
                            prefix, len(prefix.encode("utf-16-le")) // 2)
        (state / "stryker-incremental.json").write_text(json.dumps(document))
        mutation = self.collect(out, export, dict(SJS_SELECTION, baseline=True))
        [record] = [m for m in mutation["mutants"] if m["id"] == "3"]
        self.assertEqual((record["_place"]["start"], record["_place"]["end"]),
                         ([2, 7 + len(prefix)], [2, 13 + len(prefix)]))

    def test_an_event_and_an_incremental_record_of_one_mutant_keep_the_records_place(self):
        # mutant 3 (a survivor, src/numbers.js 2:7-2:13, `v <= lo`) has its event and its record in the incremental
        # file: the event gives the result, the record the place, with and without the plan's event
        source = json.loads((SJS / "cancel" / "incremental.json").read_text())["files"]["src/numbers.js"]["source"]
        for name, drop in (("with the plan", []), ("without the plan", ["00001-onMutationTestingPlanReady.json"])):
            with self.subTest(name):
                out, export = self.run_dir("cancel", drop=drop)
                state = out.parent / "progon" / "state"
                state.mkdir(parents=True)
                shutil.copyfile(SJS / "cancel" / "incremental.json", state / "stryker-incremental.json")
                mutation = self.collect(out, export, dict(SJS_SELECTION, baseline=True))
                [mutant] = [m for m in mutation["mutants"] if m["id"] == "3"]
                self.assertEqual(mutant["status"], "Survived")
                self.assertEqual(mutant["_place"], {"start": [2, 7], "end": [2, 13], "source": source,
                                                    "replacement": "v <= lo"})

    def test_a_missing_plan_without_a_gap_keeps_no_state(self):
        # the plan's event is gone and the rest numbered on without a gap: still nothing of the run may be kept
        out, export = self.run_dir(drop=["00001-onMutationTestingPlanReady.json"])
        events = export.root / "reports" / "mutation" / "events"
        for path in sorted(events.glob("*.json")):
            if int(path.name[:5]) > 1:
                path.rename(events / ("%05d-%s" % (int(path.name[:5]) - 1, path.name[6:])))
        mutation = self.collect(out, export)
        self.assertGreaterEqual(mutation["unreadable"], 1)
        self.assertNotIn("not numbered without a gap", mutation["incomplete_reason"])

    def test_without_the_plan_results_of_one_id_differing_in_their_reason_are_none(self):
        out, export = self.run_dir(drop=["00001-onMutationTestingPlanReady.json"])
        events = export.root / "reports" / "mutation" / "events"
        crash = next(json.loads(p.read_text()) for p in sorted(events.glob("*-onMutantTested.json"))
                     if json.loads(p.read_text())["status"] == "RuntimeError")
        (events / "00027-onMutantTested.json").write_text(json.dumps(dict(
            crash, statusReason="Test runner crashed. Last time the error message was: Error: Child process [pid 9] "
                                "exited unexpectedly with exit code 1 (no signal).")))
        mutation = self.collect(out, export)
        self.assertNotIn(crash["id"], {m["id"] for m in mutation["mutants"]})

    def test_the_report_goes_first(self):
        out, export = self.run_dir(report=True, drop=["00002-onMutantTested.json"])
        from progon.adapters.mutation import parse_mte
        final = {m["id"]: m["status"] for m in parse_mte(SJS / "acts-1runner" / "mutation.json")[0]}
        got = self.statuses(self.collect(out, export))
        self.assertEqual({k: v[0] for k, v in got.items() if v[0] != "Pending"},
                         {k: v for k, v in final.items() if v != "RuntimeError"})

    def test_the_events_give_the_tool_s_statuses_and_places(self):
        from progon.adapters.mutation import parse_mte
        mutation = self.collect(*self.run_dir())
        final = {m["id"]: (m["file"], m["location"]["start"]["line"], m["status"])
                 for m in parse_mte(SJS / "acts-1runner" / "mutation.json")[0] if m["status"] != "RuntimeError"}
        got = {m["id"]: (m["file"], m["location"]["start"]["line"], m["status"]) for m in mutation["mutants"]
               if m["status"] != "Pending"}
        self.assertEqual(got, final)
        self.assertEqual((mutation["plan_size"], mutation["reused"]), (27, 0))

    def test_m_is_the_plan_but_the_ignored(self):
        out, export = self.run_dir()
        plan_path = export.root / "reports" / "mutation" / "events" / "00001-onMutationTestingPlanReady.json"
        plan = json.loads(plan_path.read_text())
        plan["mutantPlans"][0]["plan"] = "EarlyResult"
        plan["mutantPlans"][0]["mutant"]["status"] = "Ignored"
        plan_path.write_text(json.dumps(plan))
        (export.root / "reports" / "mutation" / "events" / "00002-onMutantTested.json").unlink()
        mutation = self.collect(out, export)
        first = plan["mutantPlans"][0]["mutant"]["id"]
        self.assertEqual(self.statuses(mutation)[first], ("Ignored", None))
        self.assertEqual(mutation["plan_size"], 26)
        # the plan's place is 0-based: the mutant is where the run's final report has it
        from progon.adapters.mutation import parse_mte
        final = {m["id"]: m["location"]["start"] for m in parse_mte(SJS / "acts-1runner" / "mutation.json")[0]}
        [ignored] = [m for m in mutation["mutants"] if m["id"] == first]
        self.assertEqual(ignored["location"]["start"], final[first])

    def test_a_cut_event_loses_its_mutant_and_the_untested_are_lost(self):
        # the cancel at 25 of 27: the last event file cut while it was written
        out, export = self.run_dir("cancel", replace={"00026-onMutantTested.json":
                                                      SJS / "cancel" / "truncated-00026-onMutantTested.json"})
        mutation = self.collect(out, export)
        cut = json.loads((SJS / "cancel" / "events" / "00026-onMutantTested.json").read_text())["id"]
        self.assertEqual(self.statuses(mutation)[cut], ("Pending", "result lost"))
        self.assertEqual(len([v for v in self.statuses(mutation).values() if v == ("Pending", "result lost")]), 3)
        self.assertEqual(mutation["completeness"], "partial")

    def test_an_event_changed_while_read_is_lost(self):
        out, export = self.run_dir(marker={"changed": ["repo/reports/mutation/events/00002-onMutantTested.json"]})
        mutation = self.collect(out, export)
        self.assertEqual(mutation["completeness"], "partial")
        self.assertIn(("Pending", "result lost"), set(self.statuses(mutation).values()))

    def test_a_death_before_the_first_mutant_measured_none_of_a_known_plan(self):
        drop = ["%05d-onMutantTested.json" % n for n in range(2, 29)
                if (SJS / "acts-1runner" / "events" / ("%05d-onMutantTested.json" % n)).is_file()]
        drop += [p.name for p in (SJS / "acts-1runner" / "events").glob("*-onMutationTestReportReady.json")]
        counts = model.measured_counts(self.collect(*self.run_dir(drop=drop)))
        self.assertEqual((counts["measured"], counts["plan_size"]), (0, 27))

    def baseline_cancel(self, events=True, given=False):
        """The cancel at 25 of 27 as a --baseline run: the incremental file it wrote (25 records) in its state."""
        out, export = self.run_dir("cancel")
        if not events:
            shutil.rmtree(export.root / "reports")
        state = out.parent / "progon" / "state"
        state.mkdir(parents=True)
        shutil.copyfile(SJS / "cancel" / "incremental.json", state / "stryker-incremental.json")
        if given:
            snapshot = out.parent.parent / "src" / ".progon-run" / "state"
            snapshot.mkdir(parents=True)
            shutil.copyfile(SJS / "cancel" / "incremental.json", snapshot / "stryker-incremental.json")
        return self.collect(out, export, dict(SJS_SELECTION, baseline=True))

    def test_an_incremental_file_never_stands_for_the_plan(self):
        # 27 planned, 25 in the file StrykerJS wrote: M is the plan's, the two others are lost
        mutation = self.baseline_cancel()
        self.assertEqual((mutation["plan_size"], len(mutation["mutants"])), (27, 27))
        self.assertEqual(len([v for v in self.statuses(mutation).values() if v == ("Pending", "result lost")]), 2)
        self.assertEqual(mutation["completeness"], "partial")

    def test_an_incremental_file_alone_is_partial_with_m_unknown(self):
        mutation = self.baseline_cancel(events=False)
        self.assertEqual((mutation["plan_size"], mutation["completeness"], len(mutation["mutants"])),
                         (None, "partial", 25))

    def test_the_incremental_file_the_run_was_given_is_not_this_run_s(self):
        mutation = self.baseline_cancel(events=False, given=True)
        self.assertNotEqual(len((mutation or {}).get("mutants") or []), 25)

    def test_without_the_runner_s_decision_the_events_are_not_read(self):
        out, export = self.run_dir()
        (out / "progon-channel.txt").unlink()
        self.assertIsNone(self.collect(out, export))

    def test_another_version_leaves_the_counter_with_why(self):
        out, export = self.run_dir(version="11.0.0")
        mutation = self.collect(out, export)
        self.assertEqual((mutation["completeness"], mutation["mutants"]), ("none", []))
        self.assertIn("11.0.0", mutation["incomplete_reason"])


class StrykerJsUnknownIdentityTest(StrykerJsEventsCase):
    """A mutant of no identity is never made up: counted unreadable (and unlisted when planned), so no state is kept."""

    def test_a_plan_event_without_its_plan_or_a_planned_mutant_of_no_id(self):
        out, export = self.run_dir()
        plan_path = export.root / "reports" / "mutation" / "events" / "00001-onMutationTestingPlanReady.json"
        plan = json.loads(plan_path.read_text())
        plan["mutantPlans"][0]["mutant"].pop("id")
        plan_path.write_text(json.dumps(plan))
        mutation = self.collect(out, export)
        self.assertEqual((mutation["unlisted"], mutation["plan_size"]), (1, 27))
        self.assertGreaterEqual(mutation["unreadable"], 1)
        plan_path.write_text(json.dumps({"something": "else"}))
        mutation = self.collect(out, export)
        self.assertEqual(mutation["plan_size"], None)
        self.assertGreaterEqual(mutation["unreadable"], 1)

    def test_a_report_mutant_of_no_id_is_not_measured_and_keeps_no_state(self):
        out, export = self.run_dir(report=True)
        report = json.loads((out / "mutation.json").read_text())
        next(iter(report["files"].values()))["mutants"][0].pop("id")
        (out / "mutation.json").write_text(json.dumps(report))
        mutation = self.collect(out, export)
        self.assertEqual(mutation["unreadable"], 1)  # the core keeps no state for it
        self.assertEqual(len(mutation["mutants"]), 26)  # not counted as measured
        self.assertNotIn("None", {m["id"] for m in mutation["mutants"]})
        self.assertEqual(model.completeness(mutation), "partial")


class StrykerJsEventIdentityTest(StrykerJsEventsCase):
    """A result is its mutant's only by its id and its file; records that disagree prove nothing."""

    def add_event(self, export, document):
        events = export.root / "reports" / "mutation" / "events"
        number = max(int(p.name[:5]) for p in events.glob("*.json")) + 1
        (events / ("%05d-onMutantTested.json" % number)).write_text(json.dumps(document))

    def first_tested(self):
        return json.loads((SJS / "acts-1runner" / "events" / "00002-onMutantTested.json").read_text())

    def test_records_of_one_mutant_that_disagree_lose_its_result(self):
        out, export = self.run_dir()
        first = self.first_tested()
        self.add_event(export, dict(first, status="Survived", statusReason=None))
        mutation = self.collect(out, export)
        self.assertEqual(self.statuses(mutation)[first["id"]], ("Pending", "result lost"))

    def test_a_disagreement_naming_a_signal_is_an_unbound_kill(self):
        out, export = self.run_dir()
        first = self.first_tested()
        self.add_event(export, dict(first, status="RuntimeError", statusReason="Test runner crashed. Last time the "
                                    "error message was: Error: Child process [pid 9] exited unexpectedly with exit "
                                    "code null (SIGKILL). Last part of stdout and stderr was: x"))
        self.assertTrue(self.collect(out, export)["unbound_signal"])

    def test_a_result_of_a_shape_not_read_loses_only_its_mutant(self):
        # valid JSON whose fields are not StrykerJS's shape: counted, its mutant's result lost, its neighbours kept
        for field, value in (("statusReason", {"x": 1}), ("status", ["Killed"]), ("location", "line 3")):
            with self.subTest(field=field):
                out, export = self.run_dir()
                events = export.root / "reports" / "mutation" / "events"
                path = events / "00002-onMutantTested.json"
                first = json.loads(path.read_text())
                path.write_text(json.dumps(dict(first, **{field: value})))
                mutation = self.collect(out, export)
                self.assertEqual(self.statuses(mutation)[first["id"]], ("Pending", "result lost"))
                self.assertGreaterEqual(mutation["unreadable"], 1)
                self.assertEqual(len(mutation["mutants"]), 27)
                self.assertTrue(any(m["status"] == "Killed" for m in mutation["mutants"]))

    def test_a_planned_mutant_of_a_shape_not_read_is_unlisted(self):
        out, export = self.run_dir()
        events = export.root / "reports" / "mutation" / "events"
        path = next(events.glob("*-onMutationTestingPlanReady.json"))
        plan = json.loads(path.read_text())
        plan["mutantPlans"][0]["mutant"]["location"] = 7
        path.write_text(json.dumps(plan))
        mutation = self.collect(out, export)
        self.assertEqual(mutation["unlisted"], 1)
        self.assertEqual(model.completeness(mutation), "partial")

    def test_a_disputed_result_is_lost_even_with_an_incremental_record(self):
        # the events dispute mutant 0; the incremental file this run wrote has it Killed: the dispute stands
        out, export = self.run_dir("cancel")
        events = export.root / "reports" / "mutation" / "events"
        first = json.loads((events / "00002-onMutantTested.json").read_text())
        self.add_event(export, dict(first, status="Survived", statusReason=None))
        state = out.parent / "progon" / "state"
        state.mkdir(parents=True)
        shutil.copyfile(SJS / "cancel" / "incremental.json", state / "stryker-incremental.json")
        mutation = self.collect(out, export, dict(SJS_SELECTION, baseline=True))
        self.assertEqual(self.statuses(mutation)[first["id"]], ("Pending", "result lost"))
        self.assertEqual(model.completeness(mutation), "partial")

    def test_incremental_records_of_one_mutant_that_disagree_are_not_taken(self):
        out, export = self.run_dir("cancel", drop=["00002-onMutantTested.json"])
        incremental = json.loads((SJS / "cancel" / "incremental.json").read_text())
        entry = next(iter(incremental["files"].values()))
        first = json.loads((SJS / "cancel" / "events" / "00002-onMutantTested.json").read_text())
        record = next(m for m in entry["mutants"] if m["id"] == first["id"])
        entry["mutants"].append(dict(record, status="Survived" if record["status"] != "Survived" else "Killed"))
        state = out.parent / "progon" / "state"
        state.mkdir(parents=True)
        (state / "stryker-incremental.json").write_text(json.dumps(incremental))
        mutation = self.collect(out, export, dict(SJS_SELECTION, baseline=True))
        self.assertEqual(self.statuses(mutation)[first["id"]], ("Pending", "result lost"))

    def test_a_result_of_another_file_makes_the_data_partial(self):
        out, export = self.run_dir()
        self.add_event(export, dict(self.first_tested(), fileName="/work/repo/src/other.js", status="Survived"))
        mutation = self.collect(out, export)
        self.assertEqual(model.completeness(mutation), "partial")
        self.assertIn("another file", mutation["incomplete_reason"])

    def test_a_result_of_no_id_or_of_another_file_is_counted_not_taken(self):
        out, export = self.run_dir()
        first = self.first_tested()
        nameless = dict(first)
        nameless.pop("id")
        self.add_event(export, nameless)
        self.add_event(export, dict(first, fileName="/work/repo/src/other.js", status="Survived"))
        mutation = self.collect(out, export)
        self.assertEqual(self.statuses(mutation)[first["id"]], (first["status"], None))
        self.assertGreaterEqual(mutation["unreadable"], 2)

    def test_a_signal_only_in_the_runner_s_output_binds_nothing(self):
        out, export = self.run_dir(report=True)
        report = json.loads((out / "mutation.json").read_text())
        for entry in report["files"].values():
            for mutant in entry["mutants"]:
                if mutant["status"] == "RuntimeError":
                    mutant["statusReason"] = ("Error: the runner failed. Last part of stdout and stderr was: Child "
                                              "process [pid 3] exited unexpectedly with exit code null (SIGKILL)")
        (out / "mutation.json").write_text(json.dumps(report))
        statuses = {v for v in self.statuses(self.collect(out, export)).values() if v[0] not in ("Killed", "Survived")}
        self.assertEqual(statuses, {("RuntimeError", None)})


class ReuseCountTest(StrykerJsEventsCase):
    """R: 0 where no state is restored; unknown, and said, where StrykerJS's incremental file may have given results."""

    def test_stryker_js_r_on_every_source(self):
        for report in (True, False):
            with self.subTest(report=report):
                out, export = self.run_dir(report=report)
                self.assertEqual(self.collect(out, export)["reused"], 0)
                mutation = self.collect(out, export, dict(SJS_SELECTION, baseline=True))
                self.assertIsNone(mutation["reused"])
                self.assertEqual(len([n for n in mutation["notes"] if "R unknown" in n]), 1)
                self.assertNotIn("(reused", summary.partial_line(mutation, "r"))

    def test_stryker_js_r_is_0_when_force_tests_every_mutant_again(self):
        # StrykerJS's --force runs every mutant, its incremental file notwithstanding: nothing is reused
        for report in (True, False):
            with self.subTest(report=report):
                out, export = self.run_dir(report=report)
                mutation = StrykerJsAdapter().collect(out, {"force": True}, dict(SJS_SELECTION, baseline=True),
                                                      export)[2]
                self.assertEqual(mutation["reused"], 0)
                self.assertFalse([n for n in mutation.get("notes", []) if "R unknown" in n])
                self.assertIn("(reused 0)", summary.partial_line(dict(mutation, completeness="partial"), "r"))
                # with targets, StrykerJS takes the mutants outside them from its incremental file: R unknown
                targeted = StrykerJsAdapter().collect(out, {"force": True}, dict(
                    SJS_SELECTION, baseline=True, targets=["src/numbers.js"]), export)[2]
                self.assertIsNone(targeted["reused"])

    def test_stryker_js_an_empty_baseline_result_still_says_r_is_unknown(self):
        names = [p.name for p in (SJS / "acts-1runner" / "events").glob("*.json")]
        out, export = self.run_dir(drop=names)
        state = out.parent / "progon" / "state"
        state.mkdir(parents=True)
        (state / "stryker-incremental.json").write_text('{"files": {}}')
        mutation = self.collect(out, export, dict(SJS_SELECTION, baseline=True))
        self.assertEqual(mutation["mutants"], [])
        self.assertIsNone(mutation["reused"])
        self.assertEqual(len([n for n in mutation["notes"] if "R unknown" in n]), 1)

    def test_a_counter_has_no_r_note(self):
        names = [p.name for p in (SJS / "acts-1runner" / "events").glob("*.json")]
        out, export = self.run_dir(drop=names)
        (out.parent / "progon").mkdir(exist_ok=True)
        (out.parent / "progon" / "mutants.tsv").write_text("3\t27\n")
        mutation = self.collect(out, export, dict(SJS_SELECTION, baseline=True))
        self.assertEqual(mutation["completeness"], "counter")
        self.assertFalse([n for n in mutation.get("notes", []) if "R unknown" in n])

    def test_mutmut_r_is_0_for_the_counter_and_no_data(self):
        from progon.adapters import mutmut
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        counter = directory / "mutants.tsv"
        self.assertEqual(mutmut.read_counter(counter, "why")["reused"], 0)  # no counter: no data
        counter.write_text("3\t9\t1\n")
        self.assertEqual(mutmut.read_counter(counter, "why")["reused"], 0)


class StrykerJsEventPlacesTest(unittest.TestCase):
    def test_under_a_workdir_events_name_files_as_the_report_does(self):
        # StrykerJS keys its report relative to its working directory (src/numbers.js); its events name files
        # absolutely (/work/repo/js/src/numbers.js under workdir js): both must give the same file
        from progon.adapters.base import Export
        from progon.adapters.mutation import parse_mte
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        out = directory / "results" / "stryker-js"
        out.mkdir(parents=True)
        (out / "stryker-js-version.txt").write_text("10.1.1\n")
        (out / "progon-channel.txt").write_text("enabled\n")
        events = directory / "results" / ".progon-export" / "repo" / "js" / "reports" / "mutation" / "events"
        events.mkdir(parents=True)
        for path in sorted((SJS / "acts-1runner" / "events").glob("*.json")):
            (events / path.name).write_text(path.read_text().replace("/work/repo/src/", "/work/repo/js/src/"))
        selection = {"targets": [], "events": {"dir": "reports/mutation/events"}, "workdir_prefix": "js/"}
        export = Export(sent=True, root=directory / "results" / ".progon-export" / "repo", marker={
            "declared": StrykerJsAdapter().export_paths(None, selection, None), "exported": 1, "skipped": [],
            "changed": [], "limit_hit": None, "failed": None})
        mutation = StrykerJsAdapter().collect(out, {}, selection, export)[2]
        final = {(m["id"], m["file"], m["location"]["start"]["line"])
                 for m in parse_mte(SJS / "acts-1runner" / "mutation.json")[0]}
        self.assertEqual({(m["id"], m["file"], m["location"]["start"]["line"]) for m in mutation["mutants"]}, final)


class StrykerJsChannelChoiceTest(unittest.TestCase):
    """Only the default command, no reporters of the profile's own, and a JSON config whose events stay in workdir."""

    def decide(self, files=None, **options):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        for name, text in (files or {}).items():
            (directory / name).parent.mkdir(parents=True, exist_ok=True)
            (directory / name).write_text(text)
        adapter = StrykerJsAdapter()
        profile = type("P", (), {"options": adapter.validate_options(options, lambda key, msg: self.fail(msg)),
                                 "workdir": "."})()
        selection = {"targets": []}
        adapter.snapshot_extras(profile, selection, directory)
        return selection["events"], adapter.export_paths(profile, selection, None)

    def test_the_default_or_the_config_s_directory_is_declared(self):
        self.assertEqual(self.decide()[1], ["repo/reports/mutation/events/*.json"])
        events, paths = self.decide({"stryker.config.json": '{"eventReporter": {"baseDir": "out/events"}}'})
        self.assertEqual((events["refused"], paths), (None, ["repo/out/events/*.json"]))

    def test_what_progon_cannot_see_into_turns_the_channel_off_and_declares_nothing(self):
        cases = {"reporters": dict(args=["--reporters", "clear-text"]),
                 "command": dict(command=["node", "scripts/mutate.mjs"]),
                 "a JavaScript config": dict(files={"stryker.config.mjs": "export default {};"}),
                 "events outside workdir": dict(files={"stryker.conf.json": '{"eventReporter": {"baseDir": "../x"}}'}),
                 "an absolute directory": dict(files={"stryker.conf.json": '{"eventReporter": {"baseDir": "/tmp/e"}}'}),
                 "two configs": dict(files={"stryker.conf.json": "{}", "stryker.config.json": "{}"}),
                 "workdir itself": dict(files={"stryker.conf.json": '{"eventReporter": {"baseDir": "."}}'}),
                 "a directory of the project": dict(files={"stryker.conf.json": '{"eventReporter": {"baseDir": "s"}}',
                                                          "s/a.js": "export const a = 1;"}),
                 "an empty one the project has": dict(files={"stryker.conf.json": '{"eventReporter": {"baseDir": "e"}}',
                                                             "e/.keep": ""})}
        for name, case in cases.items():
            with self.subTest(case=name):
                events, paths = self.decide(**case)
                self.assertTrue(events["refused"])
                self.assertEqual(paths, [])

    def test_a_whole_run_with_the_channel_off_keeps_its_report_and_says_so_once(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        shutil.copyfile(SJS / "acts-1runner" / "mutation.json", directory / "mutation.json")
        (directory / "progon-channel.txt").write_text("disabled: the profile's command line sets --reporters\n")
        mutation = StrykerJsAdapter().collect(directory, {}, {"targets": []})[2]
        self.assertEqual(len(mutation["mutants"]), 27)
        self.assertEqual(len([n for n in mutation["notes"] if "--reporters" in n]), 1)

    def test_the_profile_s_config_is_the_only_one_read_and_each_config_name_is_checked_again(self):
        from progon.adapters.stryker_js import CONFIG_NAMES
        from progon.adapters.stryker_net import posix_cksum
        files = {"custom.json": '{"eventReporter": {"baseDir": "c/events"}}',
                 "stryker.conf.json": '{"eventReporter": {"baseDir": "d/events"}}'}
        events, paths = self.decide(files, config="custom.json")
        self.assertEqual((events["refused"], events["dir"], paths), (None, "c/events", ["repo/c/events/*.json"]))
        self.assertEqual(events["configs"], {"custom.json": "%d %d" % posix_cksum(files["custom.json"].encode())})
        events, _ = self.decide({"stryker.conf.json": "{}"})  # no baseDir: StrykerJS's default
        self.assertEqual((events["refused"], events["dir"]), (None, "reports/mutation/events"))
        self.assertEqual(events["configs"], {name: "%d %d" % posix_cksum(b"{}") if name == "stryker.conf.json"
                                             else "absent" for name in CONFIG_NAMES})

    def test_a_config_that_cannot_be_read_or_has_no_directory_turns_the_channel_off(self):
        for text in ("{cut", '{"eventReporter": {"baseDir": 5}}', '{"eventReporter": {"baseDir": ""}}', "[1]"):
            with self.subTest(text=text):
                events, paths = self.decide({"stryker.conf.json": text})
                self.assertTrue(events["refused"])
                self.assertEqual((events["dir"], paths), (None, []))


SJS_FILE = "/work/repo/src/a.js"
SJS_SIGNAL = "Child process [pid 7] exited unexpectedly with exit code null (SIGKILL)"


def sjs_planned(mutant_id, line=0, column=0, plan="Run", **fields):
    """An entry of StrykerJS's plan event: its places are 0-based."""
    return {"plan": plan, "mutant": dict({
        "fileName": SJS_FILE, "id": mutant_id, "mutatorName": "M", "replacement": "r",
        "location": {"start": {"line": line, "column": column}, "end": {"line": line, "column": column + 1}}},
        **fields)}


def sjs_tested(mutant_id, status, **fields):
    """StrykerJS's event of a tested mutant: its places are 1-based."""
    return dict({"fileName": SJS_FILE, "id": mutant_id, "status": status, "mutatorName": "M",
                 "location": {"start": {"line": 1, "column": 1}, "end": {"line": 1, "column": 2}}}, **fields)


def sjs_record(mutant_id, status):
    """A record of the incremental file (a mutation-testing-elements mutant)."""
    return {"id": mutant_id, "status": status, "mutatorName": "M", "replacement": "r",
            "location": {"start": {"line": 1, "column": 1}, "end": {"line": 1, "column": 2}}}


class StrykerJsEventRecordsTest(unittest.TestCase):
    """The event-recorder's files of a run, written one by one: what each makes of the run's mutants and counts."""

    def run_dir(self, events, records=None, marker=None, sent=True, root=True):
        """results/stryker-js of a run whose events are `events` ((kind, document or raw text), numbered in order;
        a kind of None is a file name of its own), and the incremental file of `records` it wrote."""
        from progon.adapters.base import Export
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        out = directory / "results" / "stryker-js"
        out.mkdir(parents=True)
        (out / "stryker-js-version.txt").write_text("10.1.1\n")
        (out / "progon-channel.txt").write_text("enabled\n")
        repo = directory / "results" / ".progon-export" / "repo"
        folder = repo / "reports" / "mutation" / "events"
        folder.mkdir(parents=True)
        number = 0
        for kind, document in events:
            if kind is None:
                name = document[0]
                document = document[1]
            else:
                name = "%05d-%s.json" % (number, kind)
                number += 1
            (folder / name).write_text(document if isinstance(document, str) else json.dumps(document))
        if records is not None:
            state = out.parent / "progon" / "state"
            state.mkdir(parents=True)
            (state / "stryker-incremental.json").write_text(json.dumps(
                {"files": {"src/a.js": {"language": "javascript", "source": "x\n", "mutants": records}}}))
        base = {"declared": ["repo/reports/mutation/events/*.json"], "exported": 1, "skipped": [], "changed": [],
                "limit_hit": None, "failed": None}
        export = Export(sent=sent, root=repo if root else None,
                        marker=None if marker is False else dict(base, **(marker or {})))
        return out, export

    def collect(self, out, export, baseline=False):
        return StrykerJsAdapter().collect(out, {}, dict(SJS_SELECTION, baseline=baseline), export)[2]

    @staticmethod
    def found(mutation):
        return {m["id"]: (m["status"], m.get("pendingReason")) for m in mutation["mutants"]}

    def test_each_planned_and_tested_record_and_its_count(self):
        plan = [sjs_planned("1"), sjs_planned("2"), sjs_planned("3", plan="EarlyResult", status="Ignored"),
                sjs_planned("4"), sjs_planned("5", line=4, column=2),
                {"plan": "Run", "mutant": {"fileName": "src/a.js", "id": "6", "location": {}}},
                sjs_planned("7"), sjs_planned("8", status="Survived"),  # its status known before its test
                {"plan": "Run", "mutant": {}}, 5, {"plan": "Run", "mutant": "x"}, sjs_planned("", status="Ignored"),
                sjs_planned(True), sjs_planned(1.5),
                {"plan": "Run", "mutant": dict(sjs_planned("10")["mutant"], location={"start": {}, "end": 5})}]
        out, export = self.run_dir([
            ("onDryRunCompleted", {}), ("onMutationTestingPlanReady", {"mutantPlans": plan}),
            ("onMutantTested", sjs_tested("1", "Killed")), ("onMutantTested", sjs_tested("1", "Killed")),
            ("onMutantTested", sjs_tested("2", "Survived")),
            ("onMutantTested", sjs_tested("2", "Killed", fileName="/work/repo/src/b.js")),  # another file's
            ("onMutantTested", "{cut"),
            ("onMutantTested", {"status": "Killed"}),  # of no mutant
            ("onMutantTested", sjs_tested("7", "Killed", replacement=5)),  # not of StrykerJS's shape
            ("onMutantTested", sjs_tested("4", "Killed")), ("onMutantTested", sjs_tested("4", "Survived")),
            ("onMutantTested", sjs_tested("x", "Killed")),  # not in the plan
            ("onMutantTested", '{"id": "5", "status": '),
            ("onMutantTested", sjs_tested("8", "Pending")),
            (None, ("00015-onAllMutantsTested.json", {}))])  # 00014 is missing
        mutation = self.collect(out, export)
        lost = ("Pending", "result lost")
        self.assertEqual(self.found(mutation), {"1": ("Killed", None), "2": ("Survived", None), "3": ("Ignored", None),
                                                "4": lost, "5": lost, "6": lost, "7": lost, "8": lost})
        # 7 planned records not read (6 of them of the plan: not Ignored), 2 results of no mutant or of a shape not
        # read, a result of another file, a disputed result, a tested mutant not planned, a gap
        self.assertEqual((mutation["unreadable"], mutation["unlisted"], mutation["plan_size"]), (14, 6, 13))
        self.assertEqual((mutation["completeness"], mutation["unbound_signal"]), ("partial", False))
        by_id = {m["id"]: m for m in mutation["mutants"]}
        self.assertEqual({k: "incomplete" in by_id[k]["statusReason"] for k in "45678"},
                         {"4": True, "5": True, "6": False, "7": True, "8": False})
        self.assertEqual((by_id["1"]["location"]["start"], by_id["5"]["location"]["start"],
                          by_id["6"]["location"]["start"]), ({"line": 1, "column": 1}, {"line": 5, "column": 3},
                                                             {"line": 0}))
        self.assertEqual({m["file"] for m in mutation["mutants"]}, {"src/a.js"})
        self.assertEqual((by_id["1"]["mutatorName"], by_id["6"]["mutatorName"]), ("M", "?"))

    def test_a_planned_mutant_of_a_column_that_is_no_number_keeps_its_line(self):
        # its start's column a string: the mutant is placed on its line without a column; its neighbour stays
        odd = sjs_planned("2", line=3)
        odd["mutant"]["location"]["start"]["column"] = "2"
        out, export = self.run_dir([("onDryRunCompleted", {}),
                                    ("onMutationTestingPlanReady", {"mutantPlans": [sjs_planned("1"), odd]}),
                                    ("onMutantTested", sjs_tested("1", "Killed"))])
        mutation = self.collect(out, export)
        self.assertEqual(self.found(mutation), {"1": ("Killed", None), "2": ("Pending", "result lost")})
        by_id = {m["id"]: m for m in mutation["mutants"]}
        self.assertEqual(by_id["2"]["location"]["start"], {"line": 4})

    def test_a_whole_plan_is_complete_unless_a_mutant_is_pending_or_a_declared_file_is_missing(self):
        def events(*ids):
            return ([(None, ("-notes.json", {})), ("onDryRunCompleted", {}),
                     ("onMutationTestingPlanReady", {"mutantPlans": [sjs_planned(i) for i in ids]})]
                    + [("onMutantTested", sjs_tested("1", "Killed"))])
        mutation = self.collect(*self.run_dir(events("1")))
        self.assertEqual((mutation["completeness"], mutation["plan_size"], mutation["unreadable"], self.found(mutation)),
                         ("complete", 1, 0, {"1": ("Killed", None)}))
        mutation = self.collect(*self.run_dir(events("1", "2")))
        self.assertEqual((mutation["completeness"], mutation["unreadable"]), ("partial", 0))
        mutation = self.collect(*self.run_dir(events("1"), marker={"skipped": ["repo/x"]}))
        self.assertEqual(mutation["completeness"], "partial")

    def test_events_are_read_only_from_a_whole_export_of_a_channel_that_did_not_change(self):
        events = [("onDryRunCompleted", {}), ("onMutationTestingPlanReady", {"mutantPlans": [sjs_planned("1")]}),
                  ("onMutantTested", sjs_tested("1", "Killed"))]
        for case in (dict(sent=False), dict(root=False), dict(marker=False),
                     dict(marker={"changed": ["results/stryker-js/progon-channel.txt"]})):
            with self.subTest(case=case):
                self.assertIsNone(self.collect(*self.run_dir(events, **case)))

    def test_a_plan_event_that_cannot_be_read_or_holds_no_plan_is_one_record(self):
        for plan in ('{"mutantPlans": [{"mutant": {"id": "1"', {"mutantPlans": 5}, []):
            with self.subTest(plan=plan):
                mutation = self.collect(*self.run_dir([("onDryRunCompleted", {}), ("onMutationTestingPlanReady", plan),
                                                       ("onMutantTested", sjs_tested("1", "Killed"))]))
                self.assertEqual((mutation["unreadable"], mutation["plan_size"], self.found(mutation)),
                                 (1, None, {"1": ("Killed", None)}))
        # after a dry run's event that cannot be read: each counts
        mutation = self.collect(*self.run_dir([("onDryRunCompleted", "{cut"),
                                               ("onMutationTestingPlanReady", {"mutantPlans": 5})]))
        self.assertEqual(mutation["unreadable"], 2)

    def test_without_the_plan_events_settle_the_incremental_records_one_mutant_at_a_time(self):
        out, export = self.run_dir([
            ("onDryRunCompleted", {}),
            ("onMutantTested", sjs_tested("3", "Killed")),  # its other event is cut: not taken
            ("onMutantTested", sjs_tested("2", "Killed")),
            ("onMutantTested", sjs_tested("2", "Killed", fileName="/work/repo/src/b.js")),
            ("onMutantTested", sjs_tested("2", "Survived", statusReason=SJS_SIGNAL)),
            ("onMutantTested", sjs_tested("4", "Killed")), ("onMutantTested", sjs_tested("4", "Survived")),
            ("onMutantTested", sjs_tested("1", "Killed")),  # its record says Survived
            ("onMutantTested", sjs_tested("5", "Killed")),
            ("onMutantTested", '{"id": "3", "status": ')],
            records=[sjs_record("2", "Killed"), sjs_record("6", "Survived"), sjs_record("1", "Survived")])
        mutation = self.collect(out, export, baseline=True)
        self.assertEqual(self.found(mutation), {"5": ("Killed", None), "6": ("Survived", None)})
        # the plan's event missing, the results of 2 and of 4 disputed, the event and the record of 1
        self.assertEqual((mutation["unreadable"], mutation["plan_size"], mutation["unbound_signal"]), (4, None, True))

    def test_with_the_plan_the_incremental_records_give_the_results_whose_events_are_missing(self):
        out, export = self.run_dir([
            ("onDryRunCompleted", {}),
            ("onMutationTestingPlanReady", {"mutantPlans": [sjs_planned(i) for i in "123"]}),
            ("onMutantTested", {"status": "Killed"}), ("onMutantTested", sjs_tested("1", "Killed"))],
            records=[sjs_record("9", "Bogus"), sjs_record("2", "Survived"), sjs_record("3", "Killed"),
                     sjs_record("3", "Survived")])
        mutation = self.collect(out, export, baseline=True)
        self.assertEqual(self.found(mutation), {"1": ("Killed", None), "2": ("Survived", None),
                                                "3": ("Pending", "result lost")})
        # an event of no mutant, the disagreeing records of 3, the record that cannot be read
        self.assertEqual((mutation["unreadable"], mutation["plan_size"]), (3, 3))
        self.assertIn("names no mutant", mutation["incomplete_reason"])
        self.assertIn("disagree", mutation["incomplete_reason"])


class StrykerJsPiecesTest(unittest.TestCase):
    def test_the_counter_of_one_two_or_three_fields_and_no_counter(self):
        from progon.adapters.stryker_js import read_counter
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        counter = directory / "mutants.tsv"
        for text, total in (("3\t9\n", 9), ("3\n", None), ("3\t\t1\n", None), ("3\t9\t1\n", 9)):
            with self.subTest(text=text):
                counter.write_text(text)
                mutation = read_counter(counter, "why")
                self.assertEqual((mutation["tool"], mutation["completeness"], mutation["done"], mutation["plan_size"],
                                  mutation["incomplete_reason"]), ("stryker-js", "counter", 3, total, "why"))
        mutation = read_counter(directory / "none.tsv", "why")
        self.assertEqual((mutation["tool"], mutation["completeness"], mutation["incomplete_reason"]),
                         ("stryker-js", "none", "why"))

    def test_a_crash_s_signal_counts_only_in_stryker_s_own_words(self):
        from progon.adapters.stryker_js import bind_signals
        tail = ". Last part of stdout and stderr was: "
        own = model.new_mutant("1", "a.js", "M", "RuntimeError", 1, status_reason=SJS_SIGNAL + tail + "x")
        output = model.new_mutant("2", "a.js", "M", "RuntimeError", 1,
                                  status_reason="boom" + tail + SJS_SIGNAL + tail + "y")
        bind_signals({"mutants": [own, output]})
        self.assertEqual([(m["status"], m.get("pendingReason")) for m in (own, output)],
                         [("Pending", "signal"), ("RuntimeError", None)])

    def test_a_signal_makes_a_complete_result_partial_and_nothing_else_does(self):
        from progon.adapters.stryker_js import bind_signals
        for status, completeness, expected in (("RuntimeError", "complete", "partial"),
                                               ("Killed", "complete", "complete"),
                                               ("RuntimeError", "counter", "counter")):
            with self.subTest(status=status, completeness=completeness):
                mutant = model.new_mutant("1", "a.js", "M", status, 1, status_reason=SJS_SIGNAL)
                self.assertEqual(bind_signals({"mutants": [mutant], "completeness": completeness})["completeness"],
                                 expected)

    def test_the_events_directory_is_declared_under_workdir(self):
        events = {"refused": None, "dir": "reports/mutation/events"}
        adapter = StrykerJsAdapter()
        self.assertEqual(adapter.export_paths(None, {"events": events, "workdir_prefix": "web/"}, None),
                         ["repo/web/reports/mutation/events/*.json"])
        self.assertEqual(adapter.export_paths(None, {"events": events}, None), ["repo/reports/mutation/events/*.json"])
        self.assertEqual(adapter.export_paths(None, None, None), [])

    def test_the_fragment_passes_the_profile_s_config_and_force(self):
        adapter = StrykerJsAdapter()
        ctx = type("C", (), {"report_dir": "/r", "exit_file": "/e", "state_dir": None, "scratch_dir": "/s"})()
        for options, present, absent in (({"config": "s.json", "force": True}, ["run s.json --concurrency", "--force"],
                                           []),
                                          ({}, ["run --concurrency"], ["--force"])):
            with self.subTest(options=options):
                validated = adapter.validate_options(dict(options, install=""), lambda key, msg: self.fail(msg))
                profile = type("P", (), {"options": validated, "workers": 2, "cpu": 2, "memory_mib": 4096})()
                text = adapter.test_fragment(profile, {"targets": []}, ctx)
                for part in present:
                    self.assertIn(part, text)
                for part in absent:
                    self.assertNotIn(part, text)


class StrykerJsDropStateTest(unittest.TestCase):
    """The kept incremental file keeps only what the run established; nothing dropped, it stays as written."""

    def drop(self, document, mutants):
        from progon.adapters.stryker_js import INCREMENTAL
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        path = directory / INCREMENTAL
        text = json.dumps(document, indent=2)
        path.write_text(text)
        state = StrykerJsAdapter().drop_unmeasured_state(INCREMENTAL, path, mutants)
        after = path.read_text()
        return state, (None if after == text else json.loads(after))

    @staticmethod
    def measured(mutant_id, status="Killed", file="a.js"):
        return {"file": file, "id": mutant_id, "status": status}

    def test_only_the_records_of_mutants_the_run_measured_are_kept(self):
        from progon.adapters.base import STATE_OK
        records = [{"id": "None", "status": "Killed"}, {"id": "1", "status": "Killed"}]
        state, after = self.drop({"files": {"a.js": {"mutants": records}, "b.js": {"mutants": [records[1]]}}},
                                 [self.measured("None"), self.measured("1"), self.measured("1", file="b.js")])
        self.assertEqual((state, after), (STATE_OK, {"files": {"a.js": {"mutants": [records[1]]},
                                                               "b.js": {"mutants": [records[1]]}}}))

    def test_a_file_whose_records_are_all_kept_stays_as_written(self):
        from progon.adapters.base import STATE_OK
        for key in ("a.js", "/work/repo/a.js"):
            with self.subTest(key=key):
                self.assertEqual(self.drop({"files": {key: {"mutants": [{"id": "1", "status": "Killed"}]}}},
                                           [self.measured("1")]), (STATE_OK, None))

    def test_a_file_not_of_the_shape_keeps_nothing(self):
        from progon.adapters.base import STATE_FAILED
        for document in ([1], {"files": {"a.js": 5}}, {"files": []}):
            with self.subTest(document=document):
                self.assertEqual(self.drop(document, [self.measured("1")])[0], STATE_FAILED)


def cut_record(out):
    """StrykerJS' report with its first mutant's status gone: a record that cannot be read."""
    document = json.loads((out / "mutation.json").read_text())
    del document["files"]["src/numbers.js"]["mutants"][0]["status"]
    (out / "mutation.json").write_text(json.dumps(document))


class StrykerJsCollectTest(StrykerJsEventsCase):
    """collect with a report that changed while read or cannot be read, and with only the incremental file left."""

    def test_a_source_change_blocks_a_planned_split_and_invalidates_other_timing(self):
        for final in (False, True):
            with self.subTest(final=final):
                out, export = self.run_dir(report=final)
                required = dict(SJS_SELECTION, split_sources_required=True)
                adapter = StrykerJsAdapter()
                _, failures, mutation = adapter.collect(out, {}, required, export)
                self.assertEqual(failures, [])
                self.assertTrue(mutation.get("work_comparable", True))

                mismatch = out / "split-source-mismatch.txt"
                mismatch.write_text("src/numbers.js\n")
                _, failures, mutation = adapter.collect(out, {}, required, export)
                self.assertIsNone(mutation)
                self.assertEqual(len(failures), 1)
                stage = failures[0]
                self.assertEqual((stage["name"], stage["status"], stage["cause"]),
                                 ("test", "fail", "mutation_split_source_changed"))
                self.assertEqual(stage["log"], str(mismatch))
                self.assertTrue(stage["reason"])

                _, failures, mutation = adapter.collect(out, {}, SJS_SELECTION, export)
                self.assertEqual(failures, [])
                self.assertTrue(mutation["mutants"])
                self.assertIs(mutation["work_comparable"], False)

    def test_reuse_count_is_read_with_final_and_event_reports(self):
        for final in (False, True):
            with self.subTest(final=final):
                out, export = self.run_dir(report=final)
                (out / "stream.log").write_text("3 of 27 mutant result(s) are reused\n")
                mutation = self.collect(out, export, dict(SJS_SELECTION, resume_restored=True))
                self.assertEqual(mutation["reused"], 3)

    def test_a_report_that_changed_while_read_is_partial_after_its_own_reason(self):
        out, export = self.run_dir(report=True, marker={"changed": ["results/stryker-js/mutation.json"]})
        changed = self.collect(out, export)
        self.assertEqual((changed["completeness"], changed.get("unreadable", 0)), ("partial", 0))
        self.assertIn("stryker-js/mutation.json", changed["incomplete_reason"])
        cut_record(out)
        both = self.collect(out, export)
        own = self.cut_record_reason()
        self.assertEqual((both["completeness"], both["unreadable"]), ("partial", 1))
        self.assertNotEqual(own, changed["incomplete_reason"])
        self.assertTrue(both["incomplete_reason"].startswith(own))
        self.assertTrue(both["incomplete_reason"].endswith(changed["incomplete_reason"]))

    def cut_record_reason(self):
        """The reason of a report with one record that cannot be read, nothing changed while it was read."""
        out, export = self.run_dir(report=True)
        cut_record(out)
        return self.collect(out, export)["incomplete_reason"]

    def test_a_record_of_the_report_that_cannot_be_read_makes_it_partial(self):
        out, export = self.run_dir(report=True)
        cut_record(out)
        mutation = self.collect(out, export)
        self.assertEqual((mutation["completeness"], mutation["unreadable"], bool(mutation["incomplete_reason"])),
                         ("partial", 1, True))

    def test_a_report_s_columns_count_utf_16_units(self):
        out, export = self.run_dir(report=True)
        before = {m["id"]: m for m in self.collect(out, export)["mutants"]}["0"]["_place"]["start"]
        prefix = "/*\U0001F600*/"
        document = prefixed(json.loads((out / "mutation.json").read_text()), "src/numbers.js", before[0], prefix,
                            len(prefix.encode("utf-16-le")) // 2)
        (out / "mutation.json").write_text(json.dumps(document))
        after = {m["id"]: m for m in self.collect(out, export)["mutants"]}["0"]["_place"]["start"]
        self.assertEqual(after, [before[0], before[1] + len(prefix)])

    def test_a_report_that_cannot_be_read_leaves_the_events_and_says_so_first(self):
        out, export = self.run_dir()
        (out / "mutation.json").write_text("{cut")
        mutation = self.collect(out, export)
        self.assertEqual(mutation["source"], "per-mutant")
        self.assertTrue(mutation["incomplete_reason"].startswith("the JSON report cannot be read"))
        self.assertIn("read from its events", mutation["incomplete_reason"])

    def test_only_the_incremental_file_left_is_a_partial_result_of_stryker_js(self):
        out, _ = self.run_dir("cancel")
        state = out.parent / "progon" / "state"
        state.mkdir(parents=True)
        shutil.copyfile(SJS / "cancel" / "incremental.json", state / "stryker-incremental.json")
        mutation = self.collect(out, None, dict(SJS_SELECTION, baseline=True))
        self.assertEqual((mutation["tool"], mutation["completeness"], mutation["source"], mutation["plan_size"]),
                         ("stryker-js", "partial", "per-mutant", None))
        self.assertTrue(mutation["mutants"])


class StrykerJsSignalTest(StrykerJsEventsCase):
    """A RuntimeError whose own reason names the signal its runner died of: only that mutant is Pending, signal."""

    def test_only_the_mutants_whose_runner_died_are_reclassified(self):
        # two runners at once: each mutant has its own record
        from progon.adapters.mutation import parse_mte
        native = {m["id"]: m["status"] for m in parse_mte(SJS / "acts-2runners" / "mutation.json")[0]}
        for source in ("report", "events"):
            with self.subTest(source=source):
                mutation = self.collect(*self.run_dir("acts-2runners", report=source == "report"))
                got = self.statuses(mutation)
                died = {k for k, v in native.items() if v == "RuntimeError"}
                self.assertEqual(len(died), 3)
                self.assertEqual({got[k] for k in died}, {("Pending", "signal")})
                self.assertEqual({k: v[0] for k, v in got.items() if k not in died},
                                 {k: v for k, v in native.items() if k not in died})
                self.assertEqual(mutation["bound_kernel_oom"], 0)

    def test_a_runtime_error_naming_no_signal_stays(self):
        out, export = self.run_dir(report=True)
        report = json.loads((out / "mutation.json").read_text())
        for entry in report["files"].values():
            for mutant in entry["mutants"]:
                if mutant["status"] == "RuntimeError":
                    mutant["statusReason"] = "Error: something else went wrong"
        (out / "mutation.json").write_text(json.dumps(report))
        self.assertEqual({v for v in self.statuses(self.collect(out, export)).values() if v[0] != "Killed"
                          and v[0] != "Survived"}, {("RuntimeError", None)})


class StrykerJsTest(unittest.TestCase):
    def test_survivors(self):
        _, _, mutation = StrykerJsAdapter().collect(FIXTURES / "stryker-js", {}, {})
        self.assertTrue({("src/numbers.js", 2), ("src/numbers.js", 5), ("src/numbers.js", 12), ("src/numbers.js", 15)}
                        <= survivors(mutation))
        line2 = [m for m in mutation["mutants"] if m["status"] == "Survived" and m["location"]["start"]["line"] == 2]
        self.assertEqual(line2[0]["sourceLine"], "if (v < lo) {")
        self.assertTrue(all(m["mutatorName"] for m in mutation["mutants"]))

    def test_since_becomes_mutate_ranges_without_test_files(self):
        class Profile:
            workdir = "."
        since = {"ref": "main", "base": "abc", "changes": {"src/a.ts": [[3, 7], [20, 20]], "src/a.test.ts": [[1, 4]],
                                                            "README.md": [[1, 2]]}}
        selection = StrykerJsAdapter().apply_since({"targets": [], "since": None}, since, Profile())
        self.assertEqual(selection["targets"], ["src/a.ts:3-7", "src/a.ts:20-20"])

    def test_since_without_source_changes_is_refused(self):
        class Profile:
            workdir = "."
        with self.assertRaises(NothingToMutate):
            StrykerJsAdapter().apply_since({"targets": []}, {"ref": "main", "base": "a", "changes": {}}, Profile())


def prefixed(document, key, line, prefix, width):
    """A copy of `document` (a mutation-testing-elements report) with `prefix` put before line `line` of the source of
    its file `key`, and the columns of that line in its mutants' locations moved by `width`, the prefix's length in
    what the tool's columns count."""
    document = json.loads(json.dumps(document))
    info = document["files"][key]
    lines = info["source"].split("\n")
    lines[line - 1] = prefix + lines[line - 1]
    info["source"] = "\n".join(lines)
    for mutant in info["mutants"]:
        for at in (mutant["location"].get("start"), mutant["location"].get("end")):
            if at and at["line"] == line:
                at["column"] += width
    return document


class StrykerJsFingerprintTest(StrykerJsEventsCase):
    """Every survivor of StrykerJS's report has a fingerprint of the snapshot's file at workdir + `file`, with the
    whole file as its area; a mutant of the events has none."""

    def snapshot(self, source_text, workdir="web", placed=None):
        """A snapshot whose `src/numbers.js` lies under `placed` (default: the run's `workdir`)."""
        from progon.adapters import place
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        directory = root / (workdir if placed is None else placed) / "src"
        directory.mkdir(parents=True)
        (directory / "numbers.js").write_text(source_text)
        return place.Snapshot(str(root), workdir)

    def test_every_survivor_of_the_report_has_a_fingerprint_with_the_file_as_its_area(self):
        sample = (Path(__file__).parent / "samples" / "js-stryker" / "src" / "numbers.js").read_text()
        _, _, mutation = StrykerJsAdapter().collect(FIXTURES / "stryker-js", {}, {})
        StrykerJsAdapter().fingerprint(mutation, self.snapshot(sample))
        survived = [m for m in mutation["mutants"] if m["status"] == "Survived"]
        self.assertEqual(len(survived), 5)
        for mutant in survived:
            with self.subTest(mutant["id"]):
                found = mutant["fingerprint"]
                self.assertEqual(found["tree"], "web/" + mutant["file"])
                self.assertEqual(found["area"], {"kind": "file", "digest": sha256_of(sample)})
                self.assertEqual(found["mutator"], mutant["mutatorName"])
        self.assertTrue(all("fingerprint" in m for m in mutation["mutants"]))  # every mutant of this report has one
        # the report's columns are UTF-16 units: an emoji (two units, one character) before survivor 3 on its line
        # leaves its fragment, and moves its start by the prefix's characters
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        prefix = "/*\U0001F600*/"
        document = prefixed(json.loads((FIXTURES / "stryker-js" / "mutation.json").read_text()), "src/numbers.js", 2,
                            prefix, len(prefix.encode("utf-16-le")) // 2)
        (directory / "mutation.json").write_text(json.dumps(document))
        _, _, moved = StrykerJsAdapter().collect(directory, {}, {})
        StrykerJsAdapter().fingerprint(moved, self.snapshot(document["files"]["src/numbers.js"]["source"]))
        [before] = [m["fingerprint"] for m in survived if m["id"] == "3"]
        [after] = [m["fingerprint"] for m in moved["mutants"] if m["id"] == "3"]
        self.assertEqual((after["fragment"], after["position"]["start"], after["position"]["end"]),
                         (before["fragment"], before["position"]["start"] + len(prefix),
                          before["position"]["end"] + len(prefix)))

    def test_another_workdir_or_another_file_text_gives_none(self):
        sample = (Path(__file__).parent / "samples" / "js-stryker" / "src" / "numbers.js").read_text()
        other = "\n".join("// " + line for line in sample.split("\n"))  # every line's text differs
        for name, snapshot in (("the file is not at workdir + file", self.snapshot(sample, "web", "elsewhere/web")),
                               ("the snapshot's text differs", self.snapshot(other))):
            with self.subTest(name):
                _, _, mutation = StrykerJsAdapter().collect(FIXTURES / "stryker-js", {}, {})
                StrykerJsAdapter().fingerprint(mutation, snapshot)
                self.assertFalse([m["id"] for m in mutation["mutants"] if "fingerprint" in m])

    def test_a_mutant_of_the_events_has_no_fingerprint_without_the_files_source(self):
        out, export = self.run_dir()
        mutation = self.collect(out, export)
        survived = [m for m in mutation["mutants"] if m["status"] == "Survived"]
        self.assertTrue(survived)
        report = json.loads((SJS / "acts-1runner" / "mutation.json").read_text())
        StrykerJsAdapter().fingerprint(mutation, self.snapshot(report["files"]["src/numbers.js"]["source"], ""))
        self.assertEqual([m["id"] for m in mutation["mutants"] if "fingerprint" in m], [])
        self.assertEqual([m["id"] for m in mutation["mutants"] if "_place" in m], [])  # the events carry no source


GOMUTANTS_IDIOMATIC = FIXTURES / "gomutants-idiomatic"  # gomutants v0.8.0 over tests/samples/go-mutation-idiomatic
# its Go-specific mutators (v0.8.0), at the places of the sample's flow/flow.go gomutants reports them (its console,
# cache and own report): the go and defer keywords, a removed select clause's first statement, the context argument of
# get(ctx), the error checks
NEW_MUTANTS = {("GOROUTINE_REMOVE", 21, 3), ("DEFER_REMOVE", 22, 4), ("SELECT_CASE_REMOVE", 34, 3),
               ("SELECT_DEFAULT_REMOVE", 36, 3), ("SELECT_CASE_REMOVE", 44, 3), ("SELECT_CASE_REMOVE", 46, 3),
               ("CONTEXT_NIL", 55, 16), ("ERROR_GUARD", 52, 5), ("ERROR_GUARD", 56, 5)}
# where the Stryker report starts a removed select clause's span: its `case` or `default`
SELECT_SPANS = {"flow/flow.go:Poll:SELECT_CASE_REMOVE#1": (33, 2), "flow/flow.go:Poll:SELECT_DEFAULT_REMOVE#1": (35, 2),
                "flow/flow.go:Wait:SELECT_CASE_REMOVE#1": (43, 2), "flow/flow.go:Wait:SELECT_CASE_REMOVE#2": (45, 2)}


class GomutantsIdiomaticTest(unittest.TestCase):
    """(progon-356) The mutators gomutants v0.8.0 added are read from each of its outputs: their names, places and
    fingerprints from the Stryker report, each at the place gomutants' own report, console and cache give it; their
    console lines, whose edit may have an empty side (`go → `), tie to their cache entries and a kill to its mutant."""

    def copy(self, without=()):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        shutil.copytree(GOMUTANTS_IDIOMATIC, directory / "results" / "gomutants")
        for name in without:
            (directory / "results" / "gomutants" / name).unlink()
        return directory / "results" / "gomutants"

    def test_the_new_mutators_have_their_names_places_and_fingerprints(self):
        from progon.adapters import place
        _, _, mutation = GomutantsAdapter().collect(self.copy(), {}, {"targets": []})
        new = [m for m in mutation["mutants"] if m["mutatorName"] in {t for t, _, _ in NEW_MUTANTS}]
        self.assertEqual(sorted((m["mutatorName"], m["location"]["start"]["line"], m["location"]["start"]["column"])
                                for m in new), sorted(NEW_MUTANTS))
        self.assertTrue(all(m["file"] == "flow/flow.go" for m in new))
        statuses = {(m["mutatorName"], m["location"]["start"]["line"]): m["status"] for m in new}
        # TestPoll and TestWait need every select clause; TestFetch's error path needs `err == nil`; no test ends the
        # context before Fetch, nor looks at the context get is given
        self.assertEqual([statuses[k] for k in (("SELECT_CASE_REMOVE", 34), ("SELECT_DEFAULT_REMOVE", 36),
                                                ("SELECT_CASE_REMOVE", 44), ("SELECT_CASE_REMOVE", 46),
                                                ("ERROR_GUARD", 56))], ["Killed"] * 5)
        self.assertEqual([statuses[k] for k in (("ERROR_GUARD", 52), ("CONTEXT_NIL", 55))], ["Survived"] * 2)
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        (root / "flow").mkdir()
        shutil.copyfile(Path(__file__).parent / "samples" / "go-mutation-idiomatic" / "flow" / "flow.go",
                        root / "flow" / "flow.go")
        own = {m["id"]: (m["line"], m["column"]) for f in json.loads((GOMUTANTS_IDIOMATIC / "gomutants.json")
                                                                      .read_text())["files"] for m in f["mutations"]}
        self.assertEqual({m["id"]: (m["location"]["start"]["line"], m["location"]["start"]["column"])
                          for m in mutation["mutants"]}, own)  # RANGE_BREAK too, which the Stryker report puts at 19:28
        text = (root / "flow" / "flow.go").read_text().splitlines()
        for mutant in mutation["mutants"]:  # the source line shown with a mutant is the one of its place
            self.assertEqual(mutant["sourceLine"], text[mutant["location"]["start"]["line"] - 1].strip(), mutant["id"])
        GomutantsAdapter().fingerprint(mutation, place.Snapshot(str(root), "."))
        for mutant in new:
            with self.subTest(mutant=mutant["id"]):
                found = mutant["fingerprint"]  # a killed mutant's too: the select clauses
                self.assertEqual((found["tree"], found["scope"]), ("flow/flow.go", mutant["id"].split(":")[1]))
                self.assertTrue(found["fragment"])
                if mutant["id"] in SELECT_SPANS:
                    # the span the Stryker report gives: the whole clause, from its keyword
                    line, column = SELECT_SPANS[mutant["id"]]
                    keyword = text[line - 1][column - 1:].split()[0].rstrip(":")
                    self.assertIn(keyword, ("case", "default"))
                    self.assertTrue(found["fragment"].startswith(keyword), found["fragment"])

    def test_a_run_that_died_ties_each_console_line_to_its_cache_entry(self):
        # no report: the cache holds every mutant the console shows measured, an empty original (RANGE_BREAK's
        # ` → break;`) or replacement (`go → `, `defer → `, a select clause's) included: none is lost
        report = self.copy(without=["mutation.json", "gomutants.json"])
        mutation = GomutantsAdapter().collect(report, {}, {"targets": []})[2]
        self.assertEqual([m["id"] for m in mutation["mutants"] if m["status"] == "Pending"], [])
        cache = json.loads((GOMUTANTS_IDIOMATIC / "gomutants-run-cache.json").read_text())
        self.assertEqual(len(mutation["mutants"]), len(cache["entries"]))
        places = {(m["mutatorName"], m["location"]["start"]["line"]) for m in mutation["mutants"]}
        # the cache's place of a select clause is where gomutants reports it: its first statement
        self.assertTrue({("GOROUTINE_REMOVE", 21), ("DEFER_REMOVE", 22), ("SELECT_CASE_REMOVE", 34),
                         ("SELECT_DEFAULT_REMOVE", 36), ("RANGE_BREAK", 19)} <= places, places)

    def test_a_baseline_run_tells_the_entries_it_tested_from_those_it_was_given(self):
        # the run was given the entries of the go and defer mutants and tested them again (their console lines): they
        # are this run's, not reused, so R = 0 holds and the results are listed
        report = self.copy(without=["mutation.json", "gomutants.json"])
        cache = json.loads((report / "gomutants-run-cache.json").read_text())
        state = report.parent / "progon" / "state"
        state.mkdir(parents=True)
        (state / "gomutants-cache.json").write_text(json.dumps(cache))
        given = report.parent.parent / "src" / ".progon-run" / "state"
        given.mkdir(parents=True)
        (given / "gomutants-cache.json").write_text(json.dumps(dict(cache, entries=[
            e for e in cache["entries"] if e["type"] in ("GOROUTINE_REMOVE", "DEFER_REMOVE", "RANGE_BREAK")])))
        mutation = GomutantsAdapter().collect(report, {}, {"targets": [], "baseline": True})[2]
        self.assertEqual(len(mutation["mutants"]), len(cache["entries"]))
        self.assertEqual(mutation["reused"], None)  # the console names none: `reused` is not known, as before

    def test_a_kill_binds_to_its_mutant_where_the_stryker_report_places_it_elsewhere(self):
        # go test killed by a signal gomutants did not send, for the select clause at 34:3 (the Stryker report places
        # it at its `case`, 33:2) and for the go statement (`go → `): each kill binds its own mutant
        report = self.copy()
        stream = (report / "stream.log").read_text()
        for line in ("[10/35] KILLED flow.go:34:3 case v := <-ch:", "[5/35] LIVED flow.go:21:3 go →  (292ms)"):
            self.assertIn(line, stream)
            stream = stream.replace(line, line.replace("KILLED", "INFRA ERROR").replace("LIVED", "INFRA ERROR"))
        (report / "stream.log").write_text(stream)
        killed = ("flow/flow.go:Poll:SELECT_CASE_REMOVE#1", "flow/flow.go:Collect:GOROUTINE_REMOVE#1")
        document = json.loads((report / "mutation.json").read_text())
        for mutant in document["files"]["flow.go"]["mutants"]:
            if mutant["id"] in killed:
                mutant["status"] = "RuntimeError"
        (report / "mutation.json").write_text(json.dumps(document))
        mutation = GomutantsAdapter().collect(report, {}, {"targets": []})[2]
        self.assertEqual(sorted((m["id"], m["status"], m.get("pendingReason")) for m in mutation["mutants"]
                                if m["id"] in killed), sorted((k, "Pending", "signal") for k in killed))
        self.assertFalse(mutation["unbound_signal"])
        # the kept cache loses the entries of exactly those two, the select clause's at 34:3 included
        cache = json.loads((report / "gomutants-run-cache.json").read_text())
        state = GomutantsAdapter().drop_unmeasured_state("gomutants-cache.json", report / "gomutants-run-cache.json",
                                                         mutation["mutants"])
        kept = json.loads((report / "gomutants-run-cache.json").read_text())["entries"]
        self.assertEqual(state, "ok")
        self.assertEqual(sorted((e["type"], e["line"], e["col"]) for e in cache["entries"] if e not in kept),
                         [("GOROUTINE_REMOVE", 21, 3), ("SELECT_CASE_REMOVE", 34, 3)])

    def test_a_cache_of_another_format_is_not_read_without_the_runner_s_decision(self):
        # a run that died before the runner wrote its decision: the cache is still read only in a format progon reads
        report = self.copy(without=["mutation.json", "gomutants.json", "progon-channel.txt"])
        self.assertEqual(len(GomutantsAdapter().collect(report, {}, {"targets": []})[2]["mutants"]), 35)  # its entries
        cache = json.loads((report / "gomutants-run-cache.json").read_text())
        cache["entries"][0]["status"] = "SKIPPED"
        (report / "gomutants-run-cache.json").write_text(json.dumps(cache))
        mutation = GomutantsAdapter().collect(report, {}, {"targets": []})[2]
        self.assertFalse([m for m in mutation["mutants"] if m["status"] != "Pending"])
        said = mutation.get("notes", []) + [mutation.get("incomplete_reason") or ""]
        self.assertTrue([n for n in said if "gomutants v0.8.0" in n and "'SKIPPED'" in n], said)

    def test_an_own_report_that_changed_while_read_makes_the_result_partial(self):
        # its places are read with the Stryker report: what changed while the server read it is not known to be whole
        from progon.adapters.base import Export
        marker = {"declared": [], "exported": 0, "skipped": [], "limit_hit": None, "failed": None,
                  "changed": ["results/gomutants/gomutants.json"]}
        mutation = GomutantsAdapter().collect(self.copy(), {}, {"targets": []}, Export(sent=True, marker=marker))[2]
        self.assertEqual(mutation["completeness"], "partial")
        self.assertIn("gomutants.json", mutation["incomplete_reason"])

    def test_an_own_report_of_another_shape_leaves_the_stryker_report_s_places(self):
        from progon.adapters.gomutants import own_places
        for files in ({"x": 1}, 7, [{"mutations": 3}], [{"mutations": [{"id": "a", "line": True, "column": 1}]}]):
            with self.subTest(files=files):
                report = self.copy()
                (report / "gomutants.json").write_text(json.dumps({"files": files}))
                self.assertEqual(own_places(report / "gomutants.json"), {})
                mutation = GomutantsAdapter().collect(report, {}, {"targets": []})[2]
                self.assertEqual(len(mutation["mutants"]), 38)
                [select] = [m for m in mutation["mutants"] if m["id"] == "flow/flow.go:Poll:SELECT_CASE_REMOVE#1"]
                self.assertEqual(select["location"]["start"], {"line": 33, "column": 2})


class GomutantsFingerprintTest(unittest.TestCase):
    """Every survivor of gomutants' Stryker report has a fingerprint of workdir + the module path its id names, the
    function of its id as its scope and the whole file as its area; a mutant of the own report or of the cache has
    none."""

    def snapshot(self, text, workdir="svc"):
        from progon.adapters import place
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        (root / workdir / "calc").mkdir(parents=True)
        (root / workdir / "calc" / "calc.go").write_text(text)
        return place.Snapshot(str(root), workdir)

    def copy(self, fixture, without=()):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        shutil.copytree(fixture, directory / "gomutants")
        for name in without:
            (directory / "gomutants" / name).unlink()
        return directory / "gomutants"

    def test_every_survivor_of_the_stryker_report_has_a_fingerprint(self):
        for fixture in ("gomutants", "gomutants-acts", "gomutants-sigterm"):
            with self.subTest(fixture):
                text = json.loads((FIXTURES / fixture / "mutation.json").read_text())["files"]["calc.go"]["source"]
                _, _, mutation = GomutantsAdapter().collect(self.copy(FIXTURES / fixture), {}, {})
                GomutantsAdapter().fingerprint(mutation, self.snapshot(text))
                survived = [m for m in mutation["mutants"] if m["status"] == "Survived"]
                self.assertTrue(survived)
                for mutant in survived:
                    found = mutant["fingerprint"]
                    self.assertEqual(found["tree"], "svc/calc/calc.go")  # workdir + the path of the id, not `calc.go`
                    self.assertEqual(found["scope"], mutant["id"].split(":")[1])
                    self.assertIn("func %s(" % found["scope"], text)  # a function of the file
                    self.assertEqual(found["area"], {"kind": "file", "digest": sha256_of(text)})
        # the report's columns are UTF-8 bytes: a non-ASCII text before a survivor on its line leaves its fragment,
        # and moves its start by the prefix's characters
        name = "calc/calc.go:Clamp:CONDITIONALS_BOUNDARY#1"  # a survivor at 5:7-5:8
        prefix = "/*é*/"
        original = json.loads((FIXTURES / "gomutants" / "mutation.json").read_text())
        document = prefixed(original, "calc.go", 5, prefix, len(prefix.encode("utf-8")))
        found = {}
        for key, report in (("before", original), ("after", document)):
            directory = self.copy(FIXTURES / "gomutants")
            (directory / "mutation.json").write_text(json.dumps(report))
            _, _, mutation = GomutantsAdapter().collect(directory, {}, {})
            GomutantsAdapter().fingerprint(mutation, self.snapshot(report["files"]["calc.go"]["source"]))
            [found[key]] = [m["fingerprint"] for m in mutation["mutants"] if m["id"] == name]
        self.assertEqual((found["after"]["fragment"], found["after"]["position"]["start"]),
                         (found["before"]["fragment"], found["before"]["position"]["start"] + len(prefix)))

    def test_the_scope_of_an_id(self):
        from progon.adapters.gomutants import scope_of_id
        self.assertEqual(scope_of_id("calc/calc.go:Clamp:CONDITIONALS_BOUNDARY#1"), "Clamp")
        self.assertEqual(scope_of_id("calc/calc.go:(*Box).Put:RETURN_ZERO#2"), "(*Box).Put")
        for other in ("calc.go", "7", "calc/calc.go::X#1", "a/b.txt:F:X#1"):
            with self.subTest(other):
                self.assertIsNone(scope_of_id(other))

    def test_the_own_report_and_the_cache_give_no_fingerprint(self):
        text = json.loads((FIXTURES / "gomutants-sigterm" / "mutation.json").read_text())["files"]["calc.go"]["source"]
        cases = {"the own report (gomutants.json)": ["mutation.json"],
                 "the cache a SIGKILL left": ["mutation.json", "gomutants.json"]}
        for reason, without in cases.items():
            with self.subTest(reason):
                _, _, mutation = GomutantsAdapter().collect(self.copy(FIXTURES / "gomutants-sigterm", without), {}, {})
                self.assertTrue([m for m in mutation["mutants"] if m["status"] == "Survived"])
                GomutantsAdapter().fingerprint(mutation, self.snapshot(text))
                self.assertEqual([m["id"] for m in mutation["mutants"] if "fingerprint" in m], [])


class GomutantsSinceFilesTest(unittest.TestCase):
    def test_the_changed_source_files_are_recorded_for_the_summary(self):
        class Profile:
            workdir = "."
            options = {"since_paths": []}
            selection = {"default": ["./..."]}
        since = {"ref": "main", "base": "abc", "changes": {
            "go.mod": [[1, 1]], "svc/a.go": [[1, 9]], "svc/b.go": [[1, 3]], "svc/b_test.go": [[1, 3]],
            "testdata/x.go": [[1, 1]], "README.md": [[1, 2]]}}
        selection = GomutantsAdapter().apply_since({"targets": ["./..."]}, since, Profile())
        self.assertEqual(selection["since"]["files"], ["svc/a.go", "svc/b.go"])


def snet_document(statuses):
    """A Stryker.NET JSON report of one file whose mutants have these statuses ({id: status}), each on its own line."""
    return {"schemaVersion": "1", "files": {"/work/repo/Calc/A.cs": {"language": "cs", "source": "a\nb\nc\n",
            "mutants": [{"id": key, "mutatorName": "Equality", "replacement": "<=", "status": status,
                         "location": {"start": {"line": n, "column": 1}, "end": {"line": n, "column": 2}}}
                        for n, (key, status) in enumerate(sorted(statuses.items()), 1)]}}}


class StrykerNetReportNameTest(SnetCase):
    """The config the run's Stryker.NET read names its reports (`report-file-name`, config only: no command-line form):
    the JSON report is `<name>.json` in the reports of progon's --output, the name read in the runner's copy of that
    config as Stryker.NET 5.2.0 reads it; without a name known, the one report of the mutation-testing-elements schema
    there. Next to the right report lies another one of other results: the one read is told by its ids and statuses."""

    THIS = {"1": "Killed", "2": "Survived"}  # the run's own report
    OTHER = {"1": "Survived", "2": "Killed", "3": "Killed"}  # another JSON file of the schema next to it

    def named(self, *names, live=False, config=None, record=None, documents=None):
        """results/stryker-net with `names` in its reports (`documents`: their text, else the channel fixture's
        report), the runner's record of the config (`record`, else `copied stryker-config.json` with a `config`, none
        without one; False: no record) and its copy."""
        from progon.adapters import stryker_net
        report = self.report(start="initial.html" if live else None, events="events.sse" if live else None,
                             log="connect 1\n" if live else None, headers=self.ANSWERED if live else None)
        (report / "stryker" / "reports").mkdir(parents=True)
        for name in names:
            if documents and name in documents:
                (report / "stryker" / "reports" / name).write_text(documents[name])
            else:
                shutil.copyfile(SNET / "mutation-report.json", report / "stryker" / "reports" / name)
        if record is None:
            record = "copied stryker-config.json\n" if config is not None else "none\n"
        if record is not False:
            (report / stryker_net.CONFIG_RECORD).write_text(record)
        if config is not None:
            (report / stryker_net.CONFIG_COPY).write_text(config, encoding="utf-8")
        return report

    def read(self, report):
        return {m["id"]: m["status"] for m in (self.collect(report) or {}).get("mutants") or []}

    def test_the_name_the_config_gives_is_read_whatever_else_is_there(self):
        this, other = json.dumps(snet_document(self.THIS)), json.dumps(snet_document(self.OTHER))
        cases = {
            "a plain name": ('{"stryker-config": {"report-file-name": "custom"}}', "custom.json", "mutation-report.json"),
            "the key written with escapes": ('{"stryker-config": {"report\\u002dfile\\u002dname": "custom"}}',
                                             "custom.json", "mutation-report.json"),
            "a name with .json, which Stryker.NET takes out": ('{"stryker-config": {"report-file-name": "custom.json"}}',
                                                               "custom.json", "custom.json.json"),
            "a name with .html": ('{"stryker-config": {"report-file-name": "custom.html"}}', "custom.json",
                                  "mutation-report.json"),
            "the key outside stryker-config": ('{"report-file-name": "other", "stryker-config": {}}',
                                               "mutation-report.json", "other.json"),
            "no key": ('{"stryker-config": {"since": false}}', "mutation-report.json", "z.json"),
            "a blank name": ('{"stryker-config": {"report-file-name": " "}}', "mutation-report.json", "z.json"),
            "comments": ('{"stryker-config": {\n  // "report-file-name": "x"\n  "report-file-name": "custom"\n}}',
                         "custom.json", "x.json"),
            "a byte order mark": ('\ufeff{"stryker-config": {"report-file-name": "custom"}}', "custom.json",
                                  "mutation-report.json"),
            "an empty name (.json)": ('{"stryker-config": {"report-file-name": ".json"}}', ".json",
                                      "mutation-report.json"),
            "an empty name (.html)": ('{"stryker-config": {"report-file-name": ".html"}}', ".json",
                                      "mutation-report.json"),
            "a name of a dot (..json)": ('{"stryker-config": {"report-file-name": "..json"}}', "..json",
                                         "mutation-report.json"),
            "a name of two dots (...json)": ('{"stryker-config": {"report-file-name": "...json"}}', "...json",
                                             "mutation-report.json"),
            "no config (the runner's none)": (None, "mutation-report.json", "z.json"),
        }
        for why, (config, right, wrong) in cases.items():
            with self.subTest(why):
                report = self.named(right, wrong, config=config, documents={right: this, wrong: other})
                self.assertEqual(self.read(report), self.THIS)

    def test_without_a_config_another_report_is_not_the_run_s(self):
        # Stryker.NET without a config names its reports mutation-report: without that one, no JSON report
        report = self.named("z.json", documents={"z.json": json.dumps(snet_document(self.OTHER))})
        self.assertEqual(self.read(report), {})

    def test_the_record_of_the_config_names_nothing(self):
        # stryker-net-config.txt is for people: the name is read in the copy alone, whatever the record says
        this, other = json.dumps(snet_document(self.THIS)), json.dumps(snet_document(self.OTHER))
        report = self.named("mutation-report.json", "custom.json", record='named "custom"\n',
                            documents={"mutation-report.json": this, "custom.json": other},
                            config='{"stryker-config": {}}')
        self.assertEqual(self.read(report), self.THIS)

    def test_a_name_that_is_no_plain_file_name_opens_no_file_outside_the_reports(self):
        from progon.adapters import stryker_net
        this, other = json.dumps(snet_document(self.THIS)), json.dumps(snet_document(self.OTHER))
        for value in ("../x", "a/b", "a\\\\b"):  # the last one a\b once the JSON is read
            with self.subTest(value=value):
                report = self.named("inside.json", documents={"inside.json": this},
                                    config='{"stryker-config": {"report-file-name": "%s"}}' % value)
                (report / "stryker" / "x.json").write_text(other)  # next to reports/, outside it
                (report / "stryker" / "reports" / "a").mkdir()
                (report / "stryker" / "reports" / "a" / "b.json").write_text(other)
                self.assertEqual(self.read(report), self.THIS)  # no name: the one report of the schema in reports/
        empty = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, empty)
        for name in ("../x", "a/b", "a\\b", "a\0b", None, 5):
            with self.subTest(name=name):
                self.assertFalse(stryker_net.report_name_ok(name))
                self.assertNotEqual(stryker_net.pick_json_report(empty, name)[0], "%s.json" % name)
        for name in ("", ".", "..", "custom", ".custom", "a.json", "a b"):
            self.assertTrue(stryker_net.report_name_ok(name), name)

    def test_the_name_without_its_report_reads_no_other_file(self):
        report = self.named("mutation-report.json", config='{"stryker-config": {"report-file-name": "custom"}}',
                            documents={"mutation-report.json": json.dumps(snet_document(self.OTHER))})
        self.assertEqual(self.read(report), {})

    def test_a_report_of_another_name_is_the_json_report(self):
        # no name known (a run with no record of its config): the one report of the schema
        for live in (False, True):
            with self.subTest(live=live):
                report = self.named("custom.json", live=live, record=False)
                if live:  # the report goes first, as under its default name
                    events = (report / "stryker-net-events.txt").read_text()
                    (report / "stryker-net-events.txt").write_text(
                        events.replace('"status":"Killed"', '"status":"Survived"'))
                mutation = self.collect(report)
                self.assertEqual(self.statuses(mutation), self.final())
                self.assertEqual((model.completeness(mutation), mutation["plan_size"]), ("complete", SNET_PLAN))

    def test_without_a_name_known_another_reporters_json_is_not_a_report(self):
        documents = {"custom.json": json.dumps(snet_document(self.THIS)),
                     "gitlab_quality.json": json.dumps([{"description": "x"}])}
        cases = {"no record": dict(record=False),
                 "a config not copied": dict(record="skipped: over 1048576 bytes\n"),
                 "a YAML config": dict(record="copied stryker-config.yml\n", config="stryker-config:\n  x: 1\n"),
                 "a config that is no JSON": dict(config='{"stryker-config": {'),
                 "a config without stryker-config": dict(config='{"report-file-name": "custom"}'),
                 "a name Stryker.NET refuses": dict(config='{"stryker-config": {"report-file-name": "a/b"}}'),
                 "a name that is no text": dict(config='{"stryker-config": {"report-file-name": 5}}')}
        for why, given in cases.items():
            with self.subTest(why):
                report = self.named("custom.json", "gitlab_quality.json", documents=documents, **given)
                self.assertEqual(self.read(report), self.THIS)

    def test_a_report_of_another_name_that_changed_while_read_is_partial(self):
        from progon.adapters.base import Export
        marker = {"declared": [], "exported": 0, "skipped": [], "limit_hit": None, "failed": None,
                  "changed": ["results/stryker-net/stryker/reports/custom.json"]}
        report = self.named("custom.json", config='{"stryker-config": {"report-file-name": "custom"}}')
        mutation = self.collect(report, Export(sent=True, marker=marker))
        self.assertEqual(model.completeness(mutation), "partial")
        self.assertIn("custom.json", mutation["incomplete_reason"])

    def test_without_a_name_known_several_reports_are_none_and_say_how_many_not_which(self):
        odd = "b\x1b[31m\nline.json"  # a name the summary must not print as it is
        mutation = self.collect(self.named("a.json", odd, record=False))
        self.assertEqual((mutation["completeness"], mutation["mutants"]), ("none", []))
        self.assertIn("2 JSON reports", mutation["incomplete_reason"])
        self.assertNotIn("a.json", mutation["incomplete_reason"])
        self.assertNotIn("\x1b", mutation["incomplete_reason"])
        self.assertNotIn("\n", mutation["incomplete_reason"])

    def test_the_name_as_stryker_net_makes_it(self):
        from progon.adapters.stryker_net import report_file_name
        for value, name in ((None, "mutation-report"), ("", "mutation-report"), ("  ", "mutation-report"),
                            ("custom", "custom"), ("custom.json", "custom"), ("custom.html", "custom"),
                            ("a.json.json", "a"), ("a.json.html", "a.json"), ("a.html.json", "a.html"),
                            ("custom.JSON", "custom.JSON"), ("custom.txt", "custom.txt"), ("a/b", None),
                            ("a\0b", None), (5, None), (["x"], None)):
            with self.subTest(value=value):
                self.assertEqual(report_file_name(value), name)


class StrykerNetTest(unittest.TestCase):
    def test_absolute_paths_become_snapshot_relative(self):
        # stryker-net-mtp: Stryker.NET 5.1.0 with `--test-runner mtp` over dotnet-mutation-mtp (the same Calc, its
        # tests in TUnit 1.88.0).
        for fixture in ("stryker-net", "stryker-net-mtp"):
            with self.subTest(fixture):
                _, _, mutation = StrykerNetAdapter().collect(FIXTURES / fixture, {}, {})
                self.assertEqual({m["file"] for m in mutation["mutants"]}, {"Calc/Numbers.cs"})
                # `v < lo` (7), `v > hi` (11), `v > 0` (20), `v < 0` (24): boundary mutants survive.
                self.assertEqual(survivors(mutation), {("Calc/Numbers.cs", 7), ("Calc/Numbers.cs", 11),
                                                       ("Calc/Numbers.cs", 20), ("Calc/Numbers.cs", 24)})


class StrykerNetFingerprintTest(SnetCase):
    """Every survivor of Stryker.NET's JSON report has a fingerprint of the snapshot's file its `/work/repo/...` key
    names, whatever the workdir, with the whole file as its area; a mutant of the HTML report and the channel has
    none."""

    def snapshot(self, document, workdir="Calc.Tests"):
        """The run's snapshot: each file of the report at its path below /work/repo/, with the report's source."""
        from progon.adapters import place
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        for key, info in document["files"].items():
            path = root / key[len("/work/repo/"):]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(info["source"])
        return place.Snapshot(str(root), workdir)

    def fingerprinted(self, fixture_dir, report_path):
        document = json.loads(report_path.read_text())
        _, _, mutation = StrykerNetAdapter().collect(fixture_dir, {}, {})
        StrykerNetAdapter().fingerprint(mutation, self.snapshot(document))
        return document, mutation

    def test_every_survivor_has_a_fingerprint_of_its_file_in_the_snapshot(self):
        for fixture in ("stryker-net", "stryker-net-mtp"):
            with self.subTest(fixture):
                document, mutation = self.fingerprinted(FIXTURES / fixture,
                                                        FIXTURES / fixture / "stryker" / "reports" /
                                                        "mutation-report.json")
                text = document["files"]["/work/repo/Calc/Numbers.cs"]["source"]
                survived = [m for m in mutation["mutants"] if m["status"] == "Survived"]
                self.assertEqual(len(survived), 4)
                for mutant in survived:
                    found = mutant["fingerprint"]
                    self.assertEqual(found["tree"], "Calc/Numbers.cs")  # not under the workdir Calc.Tests
                    self.assertEqual(found["area"], {"kind": "file", "digest": sha256_of(text)})

    def test_a_block_mutant_over_several_lines_has_its_whole_text(self):
        document, mutation = self.fingerprinted(self.report(SNET / "managed-heap", events=None, start=None,
                                                            json_report=True),
                                                SNET / "managed-heap" / "mutation-report.json")
        [raw] = [m for m in document["files"]["/work/repo/Calc/Heap.cs"]["mutants"] if m["id"] == "25"]
        start, end = raw["location"]["start"], raw["location"]["end"]
        self.assertGreater(end["line"], start["line"])
        [mutant] = [m for m in mutation["mutants"] if m["id"] == "25"]
        self.assertEqual(mutant["status"], "Survived")
        self.assertEqual(mutant["fingerprint"]["fragment"], "{\n                a[j] = 1;\n            }")
        survived = [m for m in mutation["mutants"] if m["status"] == "Survived"]
        self.assertEqual([m["id"] for m in survived if "fingerprint" not in m], [])

    def test_a_survivor_of_the_html_report_and_the_channel_has_a_fingerprint_as_from_the_json_report(self):
        from progon.adapters.stryker_net import _start_report
        mutation = self.collect(self.report())
        survived = {m["id"]: m for m in mutation["mutants"] if m["status"] == "Survived"}
        # the channel's survivors (its events), all of Calc/Numbers.cs
        self.assertEqual(sorted(survived, key=int), ["36", "40", "45", "49", "57", "67", "69", "74"])
        StrykerNetAdapter().fingerprint(mutation, self.snapshot(_start_report(SNET / "initial.html")))
        self.assertEqual([i for i, m in survived.items() if "fingerprint" not in m], [])
        found = survived["36"]["fingerprint"]  # `v < lo` at 7:13-19 of the plan
        self.assertEqual((found["tree"], found["fragment"], found["position"]["line"]),
                         ("Calc/Numbers.cs", "v < lo", 6))
        self.assertEqual(found["area"]["kind"], "file")

    def test_a_mutant_of_the_html_report_without_the_files_source_or_its_end_has_none(self):
        """The first report rewritten without `source` of Calc/Numbers.cs, and without the end of mutant 40."""
        from progon.adapters.stryker_net import _start_report
        text = (SNET / "initial.html").read_text(encoding="utf-8")
        start = text.index("app.report = ") + len("app.report = ")
        document, end = json.JSONDecoder().raw_decode(text, start)
        snapshot = self.snapshot(_start_report(SNET / "initial.html"))
        cases = {"no source of the file": lambda d: d["files"]["/work/repo/Calc/Numbers.cs"].pop("source"),
                 "no end of mutant 40": lambda d: next(m for m in d["files"]["/work/repo/Calc/Numbers.cs"]["mutants"]
                                                       if m["id"] == "40")["location"].pop("end")}
        for reason, change in cases.items():
            with self.subTest(reason):
                changed = json.loads(json.dumps(document))
                change(changed)
                report = self.report()
                from progon.adapters import stryker_net
                (report / stryker_net.START_HTML).write_text(text[:start] + json.dumps(changed) + text[end:],
                                                            encoding="utf-8")
                mutation = self.collect(report)
                StrykerNetAdapter().fingerprint(mutation, snapshot)
                fingerprinted = {m["id"] for m in mutation["mutants"] if "fingerprint" in m}
                if reason == "no source of the file":
                    self.assertEqual({m["id"] for m in mutation["mutants"] if m["file"] == "Calc/Numbers.cs"}
                                     & fingerprinted, set())
                else:
                    self.assertNotIn("40", fingerprinted)
                    self.assertIn("36", fingerprinted)  # the control: the file's other survivors keep theirs


class StrykerNetMutatePatternsTest(unittest.TestCase):
    """Stryker.NET matches `--mutate` against a file's full path or its path relative to the mutated project's
    directory (Stryker.NET 4.16: FilePatternMutantFilter, CsharpProjectComponentsBuilder), never against the
    repository or the workdir."""

    def profile(self, workdir, since_paths=(), files=()):
        """A profile whose single source is a git working tree with `files`, each of 40 lines `x;` (3 characters), a
        project file an empty MSBuild project."""
        adapter = StrykerNetAdapter()
        options = adapter.validate_options({"since_paths": list(since_paths)}, lambda key, msg: self.fail(msg))
        repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, repo)
        for name in files:
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text("<Project />\n" if name.endswith((".csproj", ".fsproj")) else "x;\n" * 40)
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        return type("P", (), {"options": options, "workdir": workdir, "cpu": 2, "memory_mib": 4096,
                              "sources": [{"repo": repo, "dest": ".", "exclude": []}]})()

    def mutate_args(self, profile, selection):
        from progon import script
        text = StrykerNetAdapter().test_fragment(profile, selection, script.test_context(profile, "stryker-net",
                                                                                         script.Paths()))
        line = next(line for line in text.splitlines() if " --concurrency " in line)  # the tool's command
        words = shlex.split(line)
        return [words[i + 1] for i, word in enumerate(words) if word == "--mutate"]

    def test_since_paths_hand_the_changed_files_over_as_full_paths(self):
        # The report: workdir ".", the project (Orchestrator.csproj) in src/, since_paths ["src/"].
        profile = self.profile(".", ["src/"], ["src/Controllers/AgentsController.cs", "src/Orchestrator.csproj"])
        since = {"ref": "main", "base": "abc", "changes": {"src/Controllers/AgentsController.cs": [[3, 9]]}}
        selection = StrykerNetAdapter().apply_since({"targets": [], "since": None}, since, profile)
        # lines 3-9 of 3-character lines: characters 6..27
        self.assertEqual(self.mutate_args(profile, selection),
                         ["/work/repo/src/Controllers/AgentsController.cs{6..27}"])

    def test_the_product_next_to_the_test_project_is_a_change_of_the_run(self):
        profile = self.profile("Calc.Tests", ["Calc/"], ["Calc/Numbers.cs", "Calc/Calc.csproj",
                                                         "Calc.Tests/Calc.Tests.csproj"])
        since = {"ref": "main", "base": "abc", "changes": {"Calc/Numbers.cs": [[31, 38]]}}
        selection = StrykerNetAdapter().apply_since({"targets": [], "since": None}, since, profile)
        self.assertEqual(self.mutate_args(profile, selection), ["/work/repo/Calc/Numbers.cs{90..114}"])

    def test_a_product_next_to_the_solution_is_a_change_of_a_solution_mode_run(self):
        # the solution in workdir: Stryker.NET's solution mode, whose product App.csproj lies in workdir too
        profile = self.profile(".", [], ["App.csproj", "Program.cs", "App.Tests/App.Tests.csproj", "App.Tests/Unit.cs",
                                         "App.sln"])
        repo = profile.sources[0]["repo"]
        (repo / "App.sln").write_text("\n".join(
            'Project("{FAE04EC0-301F-11D3-BF4B-00C04F79EFBC}") = "%s", "%s", "{%d}"\nEndProject' % (name, path, i)
            for i, (name, path) in enumerate((("App", "App.csproj"), ("App.Tests", "App.Tests\\App.Tests.csproj")))))
        (repo / "App.Tests" / "App.Tests.csproj").write_text(
            '<Project Sdk="Microsoft.NET.Sdk"><ItemGroup><PackageReference Include="Microsoft.NET.Test.Sdk" '
            'Version="18.0.0" /><ProjectReference Include="../App.csproj" /></ItemGroup></Project>')
        since = {"ref": "main", "base": "abc", "changes": {"Program.cs": [[1, 1]], "App.Tests/Unit.cs": [[1, 1]]}}
        selection = StrykerNetAdapter().apply_since({"targets": [], "since": None}, since, profile)
        self.assertEqual(self.mutate_args(profile, selection), ["/work/repo/Program.cs{0..3}"])

    def test_explicit_targets_and_exclusions_become_full_paths(self):
        profile = self.profile("Calc.Tests")
        files = {name: "/local/" + name for name in ("Calc/Numbers.cs", "Calc/Gen.cs", "Calc/Calc.csproj",
                                                     "Calc.Tests/NumbersTests.cs", "Calc.Tests/Calc.Tests.csproj")}
        selection, _ = StrykerNetAdapter().check_targets({"targets": ["Calc/*.cs", "!Calc/Gen.cs", "../Calc/Numbers.cs{1..40}"],
                                                          "since": None}, profile, files, set())
        self.assertEqual(self.mutate_args(profile, selection),
                         ["/work/repo/Calc/*.cs", "!/work/repo/Calc/Gen.cs", "/work/repo/Calc/Numbers.cs{1..40}"])


class StrykerNetUnmatchedPatternsTest(unittest.TestCase):
    """stryker-net-unmatched: Stryker.NET 4.16.0 over dotnet-mutation from the repository root (stryker-config.json
    with project Calc.csproj), handed `--mutate Calc/Numbers.cs` by progon 0.6.7: 25 mutants removed by the mutate
    filter, `0 total mutants will be tested`."""

    def test_a_selection_whose_patterns_match_no_file_is_named_as_the_cause(self):
        _, _, mutation = StrykerNetAdapter().collect(FIXTURES / "stryker-net-unmatched", {},
                                                     {"targets": ["Calc/Numbers.cs"]})
        self.assertEqual(len(mutation["notes"]), 1)
        self.assertIn("matched no source file", mutation["notes"][0])
        self.assertIn("25 of 25 mutant(s) removed by its mutate filter", mutation["notes"][0])

    def test_a_span_is_named_as_a_cause_and_a_character_span_gets_the_lines_form(self):
        written = {"targets": ["Calc/Numbers.cs{5..16}"], "character_spans": ["Calc/Numbers.cs{5..16}"]}
        _, _, mutation = StrykerNetAdapter().collect(FIXTURES / "stryker-net-unmatched", {}, written)
        note = mutation["notes"][0]
        self.assertIn("no mutant lies entirely inside a {a..b} span", note)
        self.assertIn("counts characters", note)
        self.assertIn("file.cs:first-last names lines", note)
        converted = {"targets": ["Calc/Numbers.cs{47..254}"]}  # from Calc/Numbers.cs:5-16
        _, _, mutation = StrykerNetAdapter().collect(FIXTURES / "stryker-net-unmatched", {}, converted)
        self.assertIn("no mutant lies entirely inside a {a..b} span", mutation["notes"][0])
        self.assertNotIn("counts characters", mutation["notes"][0])

    def test_no_note_without_a_selection_or_when_mutants_were_tested(self):
        self.assertNotIn("notes", StrykerNetAdapter().collect(FIXTURES / "stryker-net-unmatched", {},
                                                              {"targets": []})[2])
        self.assertNotIn("notes", StrykerNetAdapter().collect(FIXTURES / "stryker-net", {},
                                                              {"targets": ["Calc/Numbers.cs"]})[2])


# The places of the mutants of a real mutmut run over python-mutation (3.9.0 and 3.8.1 agree), read off the sample
# by hand: name → (status, line), all in calc/core.py.
MUTMUT_PLACES = {
    "calc.core.x_clamp__mutmut_1": ("Survived", 2), "calc.core.x_clamp__mutmut_2": ("Survived", 4),
    "calc.core.x_sign__mutmut_1": ("Survived", 10), "calc.core.x_sign__mutmut_2": ("Survived", 10),
    "calc.core.x_sign__mutmut_3": ("Killed", 11), "calc.core.x_sign__mutmut_4": ("Survived", 12),
    "calc.core.x_sign__mutmut_5": ("Survived", 12), "calc.core.x_sign__mutmut_6": ("Killed", 13),
    "calc.core.x_sign__mutmut_7": ("Killed", 13), "calc.core.x_sign__mutmut_8": ("Survived", 14),
    "calc.core.xǁMeterǁ__init____mutmut_1": ("Killed", 19), "calc.core.xǁMeterǁover__mutmut_1": ("Survived", 22),
    # in the nested function `times`, under a comment above `scale`; no test reaches them
    "calc.core.x_scale__mutmut_1": ("NoCoverage", 28), "calc.core.x_scale__mutmut_2": ("NoCoverage", 30),
    "calc.core.x_countdown__mutmut_1": ("Killed", 34), "calc.core.x_countdown__mutmut_2": ("Killed", 34),
    "calc.core.x_countdown__mutmut_3": ("Killed", 35), "calc.core.x_countdown__mutmut_4": ("Killed", 35),
    "calc.core.x_countdown__mutmut_5": ("Timeout", 36), "calc.core.x_countdown__mutmut_6": ("Timeout", 36),
    "calc.core.x_countdown__mutmut_7": ("Killed", 36), "calc.core.x_countdown__mutmut_8": ("Killed", 37),
    "calc.core.x_countdown__mutmut_9": ("Killed", 37), "calc.core.x_countdown__mutmut_10": ("Killed", 37),
    # two equal `if v > 10:` blocks: the second one's mutants are on line 45
    "calc.core.x_cap_twice__mutmut_1": ("Survived", 42), "calc.core.x_cap_twice__mutmut_2": ("Survived", 42),
    "calc.core.x_cap_twice__mutmut_3": ("Killed", 43), "calc.core.x_cap_twice__mutmut_4": ("Survived", 43),
    "calc.core.x_cap_twice__mutmut_5": ("Killed", 44), "calc.core.x_cap_twice__mutmut_6": ("Killed", 44),
    "calc.core.x_cap_twice__mutmut_7": ("Survived", 44), "calc.core.x_cap_twice__mutmut_8": ("Survived", 45),
    "calc.core.x_cap_twice__mutmut_9": ("Killed", 45), "calc.core.x_cap_twice__mutmut_10": ("Killed", 46),
    "calc.core.x_cap_twice__mutmut_11": ("Killed", 46),
    # the implementation of `twice`, after its two @overload declarations
    "calc.core.x_twice__mutmut_1": ("NoCoverage", 62),
}
STATUS_WORDS = {"Survived": "survived", "Killed": "killed", "Timeout": "timeout", "NoCoverage": "no tests"}


# mutmut 3.9.0 and 3.8.1 runs over calc/core.py, 36 mutants; each run's mutants/ is kept as meta/ (the repository
# ignores mutants/, mutmut's working directory)
MUTMUT_META = FIXTURES / "mutmut-meta-partial"
MUTMUT_META_SOURCES = ["calc/__init__.py", "calc/core.py"]  # the files of the sample mutmut mutated


class MutmutMetaCase(unittest.TestCase):
    """A mutmut run's results/mutmut and its declared exports, as the client has them after the run."""

    def run_dir(self, case="acts-3.9.0", results=False, version="3.9.0", marker=None, edit=None, prefix="",
                sources=None, meta_dir=True):
        """`sources`: the files the runner recorded as mutmut's (mutmut-sources.json; a str is the file's text), None
        for none recorded; `meta_dir`: the runner recorded `<prefix>/mutants/` (mutmut-meta-dir.txt), as it always
        does, or not (an older client's run)."""
        from progon.adapters.base import Export
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        report = directory / "results" / "mutmut"
        report.mkdir(parents=True)
        if sources is not None:
            (report / "mutmut-sources.json").write_text(sources if isinstance(sources, str) else json.dumps(sources))
        if meta_dir:
            (report / "mutmut-meta-dir.txt").write_text("%smutants/\n" % (prefix + "/" if prefix else ""))
        if results:
            shutil.copyfile(MUTMUT_META / case / "results.txt", report / "results.txt")
        if version is not None:
            (report / "mutmut-version.txt").write_text(version + "\n")
            supported = version in SUPPORTED_VERSIONS
            (report / "progon-channel.txt").write_text(
                "enabled\n" if supported else "disabled: mutmut %s is not a version whose .meta progon reads\n"
                % version)
        root = directory / "results" / ".progon-export" / "repo"
        shutil.copytree(MUTMUT_META / case / "meta", root / prefix / "mutants")
        if edit:
            path = root / prefix / "mutants" / "calc" / "core.py.meta"
            document = json.loads(path.read_text())
            edit(document)
            path.write_text(json.dumps(document))
        files = sorted(p.relative_to(root).as_posix() for p in root.rglob("*.meta"))
        export = Export(sent=True, root=root, marker=dict(
            {"declared": ["repo/%smutants/**/*.meta" % (prefix + "/" if prefix else "")], "exported": len(files), "skipped": [],
             "changed": [], "limit_hit": None, "failed": None}, **(marker or {})))
        return report, export

    def collect(self, report, export, targets=()):
        return MutmutAdapter().collect(report, {}, {"targets": list(targets)}, export)[2]

    @staticmethod
    def place(report, *names):
        """located.json as the final lookup writes it for every measured mutant: these names in calc/core.py."""
        (report / "located.json").write_text(json.dumps({name: {"file": "calc/core.py", "line": 4} for name in names}))

    @staticmethod
    def counts(mutation):
        found = {}
        for m in mutation["mutants"]:
            key = (m["status"], m.get("pendingReason"))
            found[key] = found.get(key, 0) + 1
        return found


class MutmutMetaTest(MutmutMetaCase):
    """A run that died before `mutmut results`: mutmut's .meta files, through the declared exports (D1, D3)."""

    def test_results_txt_goes_first(self):
        report, export = self.run_dir(results=True, edit=lambda d: d["exit_code_by_key"].update(
            {k: 1 for k in d["exit_code_by_key"]}))
        mutation = self.collect(report, export)
        self.assertIn(("Survived", None), self.counts(mutation))  # results.txt's, not the edited .meta's

    def test_a_results_txt_that_changed_while_read_is_partial(self):
        report, export = self.run_dir(results=True, marker={"changed": ["results/mutmut/results.txt"]})
        mutation = self.collect(report, export)
        self.assertEqual(mutation["completeness"], "partial")
        self.assertIn("results.txt", mutation["incomplete_reason"])

    def test_a_source_list_that_changed_during_collection_cannot_supply_a_timing_sample(self):
        source_marker = "results/mutmut/mutmut-sources.json"
        selection = {"targets": [], "weight_sources": MUTMUT_META_SOURCES}
        for changed in ([], [source_marker]):
            with self.subTest(changed=changed):
                report, export = self.run_dir(sources=MUTMUT_META_SOURCES, marker={"changed": changed})
                (report / "results.txt").write_text("calc.core.x_f__mutmut_1: killed\n")
                _, _, mutation = MutmutAdapter().collect(report, {}, selection, export)
                self.assertEqual(model.completeness(mutation), model.COMPLETE)
                self.assertEqual(mutation.get("work_comparable", True), not changed)

    def test_an_empty_or_cut_results_txt_gives_way_to_meta(self):
        text = (MUTMUT_META / "acts-3.9.0" / "results.txt").read_text()
        for cut in ("", text[:len(text) // 2]):
            with self.subTest(length=len(cut)):
                report, export = self.run_dir(results=True)
                (report / "results.txt").write_text(cut)
                mutation = self.collect(report, export)
                self.assertEqual((mutation["plan_size"], mutation["completeness"]), (36, "partial"))
                self.assertIn("empty or cut", mutation["incomplete_reason"])

    def test_a_selected_mutant_not_checked_in_results_txt_is_result_lost(self):
        report, export = self.run_dir(results=True)
        with open(report / "results.txt", "a") as handle:
            handle.write("    calc.core.x_sign__mutmut_9: not checked\n")
        mutation = self.collect(report, export)
        lost = [m for m in mutation["mutants"] if m["id"] == "calc.core.x_sign__mutmut_9"]
        self.assertEqual([(m["status"], m["pendingReason"]) for m in lost], [("Pending", "result lost")])

    def test_without_results_txt_the_exit_codes_of_meta_as_mutmut_maps_them(self):
        mutation = self.collect(*self.run_dir())
        # mutmut 3.9.0 over the sample: -11 and -9 are segfault, -24 timeout, 5 no tests (spike T005's table)
        self.assertEqual(self.counts(mutation), {("Killed", None): 18, ("Survived", None): 10, ("NoCoverage", None): 3,
                                                 ("Timeout", None): 2, ("RuntimeError", None): 2,
                                                 ("Pending", "signal"): 1})
        self.assertEqual((mutation["plan_size"], mutation["source"]), (36, "per-mutant"))
        clamp = next(m for m in mutation["mutants"] if m["id"] == "calc.core.x_clamp__mutmut_2")
        self.assertEqual((clamp["file"], clamp["location"]["start"]["line"]), ("calc/core.py", 4))

    def test_a_mutant_not_checked_is_pending_result_lost(self):
        # mutmut killed after 18 results: the 18 others are null; one in flight is null too, so none is not reached
        mutation = self.collect(*self.run_dir("sigkill"))
        self.assertEqual(self.counts(mutation)[("Pending", "result lost")], 18)
        self.assertEqual((mutation["plan_size"], mutation["completeness"]), (36, "partial"))

    def test_a_death_before_the_first_result_measured_none_of_a_known_plan(self):
        report, export = self.run_dir(edit=lambda d: d["exit_code_by_key"].update(
            {k: None for k in d["exit_code_by_key"]}))
        counts = model.measured_counts(self.collect(report, export))
        self.assertEqual((counts["measured"], counts["plan_size"]), (0, 36))

    def test_a_meta_skipped_changed_or_cut_leaves_m_unknown(self):
        for marker in ({"changed": ["repo/mutants/calc/core.py.meta"]},
                       {"skipped": [{"path": "repo/mutants/calc/core.py.meta", "reason": "symlink"}],
                        "skipped_total": 1}):
            with self.subTest(marker=marker):
                mutation = self.collect(*self.run_dir(marker=marker))
                self.assertEqual((mutation["plan_size"], mutation["completeness"]), (None, "partial"))
        # mutmut rewrites a .meta in place: a cancel left it empty
        mutation = self.collect(*self.run_dir("cancel"))
        self.assertEqual((mutation["plan_size"], mutation["completeness"]), (None, "partial"))
        self.assertIn("core.py.meta", mutation["incomplete_reason"])

    def test_m_is_the_keys_the_run_selected(self):
        mutation = self.collect(*self.run_dir(), targets=["calc.core.x_sign*"])
        self.assertTrue(mutation["mutants"])
        self.assertEqual({m["id"].split("__mutmut_")[0] for m in mutation["mutants"]}, {"calc.core.x_sign"})
        self.assertEqual(mutation["plan_size"], len([m for m in mutation["mutants"] if m["status"] != "Ignored"]))

    def test_mutmut_3_10_0_meta_are_read_as_3_9_0_s(self):
        # mutmut 3.10.0 over the e2e copy of the sample (x_probe added: two segfaults), its .meta as it left them
        mutation = self.collect(*self.run_dir("acts-3.10.0", version="3.10.0"))
        codes = json.loads((MUTMUT_META / "acts-3.10.0" / "meta" / "calc" / "core.py.meta").read_text())
        self.assertEqual(len(codes["exit_code_by_key"]), 38)
        counts = self.counts(mutation)
        # 1 killed, 0 survived, 33 no tests, -24 timeout (mutmut's own map); -11 a segfault of no proven cause
        self.assertEqual({k: v for k, v in counts.items() if k[0] in ("Killed", "Survived", "NoCoverage", "Timeout")},
                         {("Killed", None): 18, ("Survived", None): 13, ("NoCoverage", None): 3,
                          ("Timeout", None): 2})
        probes = {m["status"] for m in mutation["mutants"] if m["id"].startswith("calc.core.x_probe__")}
        self.assertTrue(probes and probes <= {"RuntimeError", "Pending"}, probes)
        self.assertEqual((mutation["plan_size"], mutation["source"]), (38, "per-mutant"))
        # 3.10.0 keeps the span of source each mutant changes: every mutant has its line
        self.assertNotIn(0, {m["location"]["start"]["line"] for m in mutation["mutants"]})
        self.assertFalse([n for n in mutation.get("notes") or [] if "is not a version" in n])

    def test_mutmut_3_8_1_keeps_no_lines_and_says_so(self):
        mutation = self.collect(*self.run_dir("acts-3.8.1", version="3.8.1"))
        self.assertEqual({m["location"]["start"]["line"] for m in mutation["mutants"]}, {0})
        self.assertEqual(len([n for n in mutation["notes"] if "without a source line" in n]), 1)

    def test_mutmut_reuses_nothing(self):
        # mutmut keeps no state: R is 0 on either source
        for results in (True, False):
            with self.subTest(results_txt=results):
                self.assertEqual(self.collect(*self.run_dir(results=results))["reused"], 0)

    def test_no_meta_at_all_is_no_plan(self):
        report, export = self.run_dir()
        shutil.rmtree(export.root / "mutants")
        mutation = self.collect(report, export)
        self.assertEqual((mutation["completeness"], mutation["plan_size"], mutation["mutants"]), ("none", None, []))
        (report.parent / "progon").mkdir()
        (report.parent / "progon" / "mutants.tsv").write_text("3\t36\t1\n")
        self.assertEqual(self.collect(report, export)["completeness"], "counter")

    def test_a_server_without_declared_exports_leaves_the_counter(self):
        from progon.adapters.base import Export
        report, _ = self.run_dir()
        (report.parent / "progon").mkdir()
        (report.parent / "progon" / "mutants.tsv").write_text("20\t36\t5\n")
        mutation = self.collect(report, Export(sent=False))
        self.assertEqual((mutation["completeness"], mutation["done"], mutation["plan_size"]), ("counter", 20, 36))
        self.assertIn("declared exports", mutation["incomplete_reason"])

    def test_export_paths_name_mutants_under_workdir(self):
        profile = type("P", (), {"workdir": "py"})()
        self.assertEqual(MutmutAdapter().export_paths(profile, {}, None), ["repo/py/mutants/**/*.meta"])
        report, export = self.run_dir(prefix="py")
        self.assertEqual(self.collect(report, export)["plan_size"], 36)


class MutmutSignalTest(MutmutMetaCase):
    """Only a code mutmut never sends binds a signal to the mutant (the spike: mutmut sends SIGKILL past its CPU
    limit, never SIGSEGV)."""

    def test_sigsegv_is_pending_signal_sigkill_stays_and_the_run_warns(self):
        for results in (False, True):
            with self.subTest(results_txt=results):
                report, export = self.run_dir(results=results)
                self.place(report, "calc.core.x_clamp__mutmut_1", "calc.core.x_sign__mutmut_1")
                mutation = self.collect(report, export)
                statuses = {m["id"]: (m["status"], m.get("pendingReason")) for m in mutation["mutants"]}
                self.assertEqual(statuses["calc.core.x_clamp__mutmut_1"], ("Pending", "signal"))  # -11
                self.assertEqual(statuses["calc.core.x_sign__mutmut_1"], ("RuntimeError", None))  # -9
                self.assertTrue(mutation["unbound_signal"])
                self.assertEqual(mutation["bound_kernel_oom"], 0)
                self.assertNotIn("memory", {m.get("pendingReason") for m in mutation["mutants"]})

    def test_a_baseline_s_signal_code_for_the_same_mutant_is_not_the_main_stage_s(self):
        # --baseline-without ran mutmut again in the same mutants/ after the main stage: the exported .meta give the
        # baseline's codes for the same name and file. The main stage's own lookup (located.json `code`) binds.
        clamp = "calc.core.x_clamp__mutmut_1"
        cases = (  # main stage's code (None: not recorded), the baseline's in the exported .meta -> clamp's result
            (-9, -11, ("RuntimeError", None)),  # SIGKILL in the main stage, SIGSEGV in the baseline: mutmut's own
            (-11, -9, ("Pending", "signal")),  # the other way round
            (None, -11, ("RuntimeError", None)))  # no code of the main stage: the baseline's .meta bind nothing
        for main, baseline, expected in cases:
            with self.subTest(main=main, baseline=baseline):
                report, export = self.run_dir(results=True, edit=lambda d, code=baseline: d["exit_code_by_key"].update(
                    {clamp: code}) if clamp in d["exit_code_by_key"] else None)
                report.with_name(report.name + "-baseline").mkdir()
                entry = {"file": "calc/core.py", "line": 4}
                if main is not None:
                    entry["code"] = main
                (report / "located.json").write_text(json.dumps({clamp: entry}))
                mutation = self.collect(report, export)
                found = next(m for m in mutation["mutants"] if m["id"] == clamp)
                self.assertEqual((found["status"], found.get("pendingReason")), expected)

    def test_the_lookup_s_code_of_a_mutmut_whose_meta_progon_does_not_read_binds_nothing(self):
        clamp = "calc.core.x_clamp__mutmut_1"
        report, export = self.run_dir(results=True, version="3.7.0")
        (report / "located.json").write_text(json.dumps({clamp: {"file": "calc/core.py", "line": 4, "code": -11}}))
        found = next(m for m in self.collect(report, export)["mutants"] if m["id"] == clamp)
        self.assertEqual((found["status"], found.get("pendingReason")), ("RuntimeError", None))

    def test_without_a_baseline_the_lookup_s_code_and_the_exported_meta_agree(self):
        report, export = self.run_dir(results=True)
        (report / "located.json").write_text(json.dumps({"calc.core.x_clamp__mutmut_1": {
            "file": "calc/core.py", "line": 4, "code": -11}}))
        found = next(m for m in self.collect(report, export)["mutants"] if m["id"] == "calc.core.x_clamp__mutmut_1")
        self.assertEqual((found["status"], found.get("pendingReason")), ("Pending", "signal"))

    def test_mutmut_s_own_timeouts_stay_timeout(self):
        report, export = self.run_dir(edit=lambda d: d["exit_code_by_key"].update(
            {"calc.core.x_sign__mutmut_2": 36, "calc.core.x_sign__mutmut_3": -24}))
        statuses = {m["id"]: m["status"] for m in self.collect(report, export)["mutants"]}
        self.assertEqual((statuses["calc.core.x_sign__mutmut_2"], statuses["calc.core.x_sign__mutmut_3"]),
                         ("Timeout", "Timeout"))

    def test_a_version_progon_does_not_know_binds_nothing_from_its_meta(self):
        report, export = self.run_dir(results=True, version="3.7.0")
        mutation = self.collect(report, export)
        clamp = next(m for m in mutation["mutants"] if m["id"] == "calc.core.x_clamp__mutmut_1")
        self.assertEqual(clamp["status"], "RuntimeError")
        self.assertTrue(mutation["unbound_signal"])
        self.assertEqual(len([n for n in mutation["notes"] if "3.7.0" in n]), 1)

    def test_records_that_disagree_bind_nothing(self):
        # a.py.meta sorts before core.py.meta: its code 0 comes first, core's -11 last
        for results in (False, True):
            with self.subTest(results_txt=results):
                report, export = self.run_dir(results=results)
                other = export.root / "mutants" / "calc" / "a.py.meta"
                other.write_text(json.dumps({"exit_code_by_key": {"calc.core.x_clamp__mutmut_1": 0}}))
                mutation = self.collect(report, export)
                clamp = next(m for m in mutation["mutants"] if m["id"] == "calc.core.x_clamp__mutmut_1")
                self.assertNotEqual(clamp.get("pendingReason"), "signal")
                self.assertTrue(mutation["unbound_signal"])

    def test_a_dispute_is_an_unbound_kill_only_with_a_signal_in_it(self):
        from progon.adapters.mutmut import Conflict, bind_signal
        mutant = model.new_mutant("k", "calc/core.py", "mutmut", "Killed", 1)
        self.assertFalse(bind_signal(dict(mutant), Conflict([0, 1])))
        self.assertTrue(bind_signal(dict(mutant), Conflict([0, -11])))
        self.assertFalse(bind_signal(dict(mutant), Conflict([[1], {"x": 1}])))  # any JSON value, never a crash

    def test_meta_records_that_disagree_are_no_result(self):
        # .meta alone: two files give mutant sign_2 0 and 1; none of them is its result, and no signal is in dispute
        report, export = self.run_dir()
        other = export.root / "mutants" / "calc" / "a.py.meta"
        other.write_text(json.dumps({"exit_code_by_key": {"calc.core.x_sign__mutmut_2": 1}}))
        mutation = self.collect(report, export)
        sign = next(m for m in mutation["mutants"] if m["id"] == "calc.core.x_sign__mutmut_2")
        self.assertEqual((sign["status"], sign["pendingReason"]), ("Pending", "result lost"))
        self.assertEqual(len([m for m in mutation["mutants"] if m["id"] == "calc.core.x_sign__mutmut_2"]), 1)
        # (clamp_1's -11 is still a bound signal and sign_1's -9 an unbound one: only the dispute is checked here)
        dispute_only = dict(mutation, mutants=[sign])
        self.assertEqual(model.completeness(dispute_only), "partial")

    def test_a_name_two_meta_give_with_the_same_code_is_no_result_and_no_place(self):
        # a copy of one the project's tests keep, sorting first, gives the survivor clamp_2 the same code 0 and another
        # span: which file's mutant it is cannot be told (no list of mutmut's own files: every .meta is read)
        report, export = self.run_dir()
        name = "calc.core.x_clamp__mutmut_2"
        other = export.root / "mutants" / "calc" / "a.py.meta"
        other.write_text(json.dumps({"exit_code_by_key": {name: 0}, "source_span_by_key": {name: [3, 0, 3, 5]}}))
        mutation = self.collect(report, export)
        clamp = [m for m in mutation["mutants"] if m["id"] == name]
        self.assertEqual(len(clamp), 1)
        self.assertEqual((clamp[0]["status"], clamp[0]["pendingReason"]), ("Pending", "result lost"))
        self.assertEqual(clamp[0]["location"]["start"]["line"], 0)
        self.assertNotIn("diff", clamp[0])
        self.assertEqual(mutation["completeness"], model.PARTIAL)
        self.assertIn("1 mutant(s) with records of two files", mutation["incomplete_reason"])

    def test_meta_mutants_say_why_they_are_lost_and_ignored_ones_are_not_the_plan(self):
        def edit(document):
            codes = document["exit_code_by_key"]
            codes["calc.core.x_sign__mutmut_4"] = None  # not checked
            codes["calc.core.x_sign__mutmut_5"] = 34  # skipped: Ignored
        report, export = self.run_dir(edit=edit)
        other = export.root / "mutants" / "calc" / "a.py.meta"
        other.write_text(json.dumps({"exit_code_by_key": {"calc.core.x_sign__mutmut_2": 1}}))
        mutation = self.collect(report, export)
        by_id = {m["id"]: m for m in mutation["mutants"]}
        for name in ("calc.core.x_sign__mutmut_4", "calc.core.x_sign__mutmut_2"):
            self.assertEqual(by_id[name]["status"], "Pending")
            self.assertIn("statusReason", by_id[name])
        self.assertEqual(by_id["calc.core.x_sign__mutmut_5"]["status"], "Ignored")

    def test_the_plan_of_whole_meta_leaves_ignored_out(self):
        def edit(document):
            codes = document["exit_code_by_key"]
            for key in codes:
                codes[key] = 1
            codes["calc.core.x_sign__mutmut_5"] = 34
        report, export = self.run_dir(edit=edit)
        mutation = self.collect(report, export)
        self.assertEqual(mutation["plan_size"], len(mutation["mutants"]) - 1)

    def test_a_cut_results_txt_over_whole_meta_is_partial_with_both_reasons(self):
        def edit(document):
            for key in document["exit_code_by_key"]:
                document["exit_code_by_key"][key] = 1
        report, export = self.run_dir(edit=edit)
        (report / "results.txt").write_text("    calc.core.x_clamp__mutmut_1: killed\n    calc.core.x_cl")
        mutation = self.collect(report, export)
        self.assertEqual(mutation["completeness"], "partial")
        self.assertIn("results.txt is empty or cut", mutation["incomplete_reason"])

    def test_a_whole_run_takes_each_mutant_s_file_and_source_from_its_place(self):
        report, export = self.run_dir(results=True)
        (report / "located.json").write_text(json.dumps({"calc.core.x_clamp__mutmut_2": {
            "file": "calc/elsewhere.py", "line": 7, "source": "return lo", "replacement": "return None"}}))
        (report / "results.txt").write_bytes((report / "results.txt").read_bytes()
                                             + b"    calc.core.x_\xffodd__mutmut_1: killed\n")
        mutation = self.collect(report, export)
        clamp = next(m for m in mutation["mutants"] if m["id"] == "calc.core.x_clamp__mutmut_2")
        self.assertEqual((clamp["file"], clamp["mutatorName"], clamp.get("sourceLine")),
                         ("calc/elsewhere.py", "mutmut", "return lo"))
        self.assertIn("calc.core.x_�odd__mutmut_1", {m["id"] for m in mutation["mutants"]})

    def test_an_undetected_mutant_carries_its_diff_and_a_killed_one_none(self):
        report, export = self.run_dir(results=True)
        diff = "--- calc/core.py\n+++ calc/core.py\n@@ -1,2 +1,2 @@\n-a\n-b\n+c\n"
        # results.txt: x_clamp__mutmut_2 survived, x_countdown__mutmut_5 timeout, x_scale__mutmut_1 no tests,
        # x_sign__mutmut_3 killed
        (report / "located.json").write_text(json.dumps({
            "calc.core.x_clamp__mutmut_2": {"file": "calc/core.py", "line": 4, "diff": diff},
            "calc.core.x_countdown__mutmut_5": {"file": "calc/core.py", "line": 36, "diff": diff},
            "calc.core.x_scale__mutmut_1": {"file": "calc/core.py", "line": 30, "diff": diff},
            "calc.core.x_sign__mutmut_3": {"file": "calc/core.py", "line": 11, "diff": diff}}))
        mutants = {m["id"]: m for m in self.collect(report, export)["mutants"]}
        self.assertEqual([(mutants[n]["status"], mutants[n].get("diff")) for n in (
            "calc.core.x_clamp__mutmut_2", "calc.core.x_countdown__mutmut_5", "calc.core.x_scale__mutmut_1",
            "calc.core.x_sign__mutmut_3")],
            [("Survived", diff), ("Timeout", diff), ("NoCoverage", diff), ("Killed", None)])

    def test_a_segfault_without_its_meta_binds_nothing(self):
        from progon.adapters.base import Export
        report, _ = self.run_dir(results=True)
        mutation = self.collect(report, Export(sent=False))
        self.assertEqual({m["status"] for m in mutation["mutants"] if m["id"] == "calc.core.x_clamp__mutmut_1"},
                         {"RuntimeError"})
        self.assertTrue(mutation["unbound_signal"])


class MutmutMetaReadTest(MutmutMetaCase):
    """What a dead run's .meta give, record by record, and when they are read at all."""

    CLAMP = "calc.core.x_clamp__mutmut_1"

    @staticmethod
    def without_signals(document):
        """The sample's .meta with its two signal codes (-11, -9) as plain kills: nothing else binds a signal."""
        codes = document["exit_code_by_key"]
        for key, code in codes.items():
            if code in (-11, -9):
                codes[key] = 1

    def other_meta(self, export, codes, name="a.py.meta"):
        """A second .meta beside core.py.meta (a.py.meta sorts first): `codes` its exit codes, or its raw text."""
        text = codes if isinstance(codes, str) else json.dumps({"exit_code_by_key": codes})
        (export.root / "mutants" / "calc" / name).write_text(text)

    def test_whole_meta_without_a_pending_mutant_are_complete(self):
        mutation = self.collect(*self.run_dir(edit=self.without_signals))
        self.assertEqual((mutation["tool"], mutation["completeness"], mutation["plan_size"],
                          mutation["unbound_signal"]), ("mutmut", "complete", 36, False))
        self.assertNotIn("incomplete_reason", mutation)
        self.assertEqual({(m["file"], m["mutatorName"], "statusReason" in m) for m in mutation["mutants"]},
                         {("calc/core.py", "mutmut", True)})

    def test_a_segfault_bound_to_its_mutant_alone_warns_of_no_unbound_kill(self):
        def edit(document):
            codes = document["exit_code_by_key"]
            for key, code in codes.items():
                if code == -9:
                    codes[key] = 1
        mutation = self.collect(*self.run_dir(edit=edit))
        clamp = next(m for m in mutation["mutants"] if m["id"] == self.CLAMP)
        self.assertEqual((clamp["status"], clamp["pendingReason"], mutation["unbound_signal"]),
                         ("Pending", "signal", False))

    def test_a_code_mutmut_does_not_map_is_a_runtime_error(self):
        def edit(document):
            self.without_signals(document)
            document["exit_code_by_key"].update({"calc.core.x_clamp__mutmut_2": 99,
                                                  "calc.core.x_sign__mutmut_2": [1],
                                                  "calc.core.x_sign__mutmut_4": "x"})
        mutation = self.collect(*self.run_dir(edit=edit))
        statuses = {m["id"]: m["status"] for m in mutation["mutants"]}
        self.assertEqual([statuses[k] for k in ("calc.core.x_clamp__mutmut_2", "calc.core.x_sign__mutmut_2",
                                                "calc.core.x_sign__mutmut_4")], ["RuntimeError"] * 3)
        self.assertEqual(mutation["completeness"], "complete")

    def test_a_signal_in_a_dispute_is_an_unbound_kill_whichever_record_has_it(self):
        for first, last, unbound in ((0, -11, True), (-11, 0, True), (0, 1, False)):
            with self.subTest(first=first, last=last):
                def edit(document, last=last):
                    self.without_signals(document)
                    document["exit_code_by_key"][self.CLAMP] = last
                report, export = self.run_dir(edit=edit)
                self.other_meta(export, {self.CLAMP: first})
                mutation = self.collect(report, export)
                clamp = next(m for m in mutation["mutants"] if m["id"] == self.CLAMP)
                # the file its name makes, not its first record's (a.py.meta sorts first)
                self.assertEqual((clamp["status"], clamp["pendingReason"], clamp["file"], clamp["mutatorName"]),
                                 ("Pending", "result lost", "calc/core.py", "mutmut"))
                self.assertEqual((mutation["unbound_signal"], mutation["plan_size"]), (unbound, None))

    def test_a_run_ended_before_its_results_has_no_diff_and_says_how_many_lack_one(self):
        # the diffs are taken after `mutmut results`, from mutants/: none of a run read from its .meta
        mutation = self.collect(*self.run_dir(edit=self.without_signals, sources=MUTMUT_META_SOURCES))
        undetected = [m for m in mutation["mutants"] if m["status"] in ("Survived", "NoCoverage", "Timeout")]
        self.assertEqual(sorted({m["status"] for m in undetected}), ["NoCoverage", "Survived", "Timeout"])
        self.assertEqual([m for m in mutation["mutants"] if "diff" in m], [])
        [note] = mutation["notes"]
        self.assertIn(str(len(undetected)), note)
        # a Pending mutant is not one of them: the clamp mutant not checked
        def edit(document):
            self.without_signals(document)
            document["exit_code_by_key"][self.CLAMP] = None
        pending = self.collect(*self.run_dir(edit=edit, sources=MUTMUT_META_SOURCES))
        undetected_now = sum(1 for m in pending["mutants"] if m["status"] in ("Survived", "NoCoverage", "Timeout"))
        [note] = pending["notes"]
        self.assertIn(str(undetected_now), note)
        self.assertNotIn(str(undetected_now + 1), note)

    def test_a_mutant_mutmut_did_not_check_is_pending_in_its_file(self):
        def edit(document):
            self.without_signals(document)
            document["exit_code_by_key"][self.CLAMP] = None
        mutation = self.collect(*self.run_dir(edit=edit))
        clamp = next(m for m in mutation["mutants"] if m["id"] == self.CLAMP)
        self.assertEqual((clamp["status"], clamp["pendingReason"], clamp["file"], clamp["mutatorName"]),
                         ("Pending", "result lost", "calc/core.py", "mutmut"))

    def test_a_declared_file_that_did_not_arrive_whole_leaves_the_plan_unknown(self):
        mutation = self.collect(*self.run_dir(edit=self.without_signals, marker={"skipped": ["repo/elsewhere.txt"]}))
        self.assertEqual((mutation["completeness"], mutation["plan_size"]), ("partial", None))
        self.assertIn("1 declared file(s) skipped", mutation["incomplete_reason"])

    def test_a_clash_of_a_name_outside_the_run_s_targets_leaves_its_selection_whole(self):
        # x_sign__mutmut_* selected and all measured; a second .meta names only x_clamp__mutmut_1 (not selected),
        # with its code and with another: the run is as complete as without it
        sign = ["calc.core.x_sign__mutmut_*"]
        control = self.collect(*self.run_dir(edit=self.without_signals), targets=sign)
        self.assertEqual(control["completeness"], model.COMPLETE)
        for code in (0, 1):
            with self.subTest(code=code):
                report, export = self.run_dir(edit=self.without_signals)
                self.other_meta(export, {self.CLAMP: code})
                mutation = self.collect(report, export, targets=sign)
                self.assertEqual((mutation["completeness"], mutation["plan_size"]),
                                 (control["completeness"], control["plan_size"]))
                self.assertNotIn(self.CLAMP, [m["id"] for m in mutation["mutants"]])

    def test_a_copy_s_record_and_a_take_of_the_file_not_read_whole_are_no_result_of_either(self):
        # core.py.meta was cut; a copy of it under tests/ (a.py.meta) names clamp_2 with code 0, and the take while
        # mutmut ran has clamp_2 of calc/core.py: which it is cannot be told, and no file's place or change is given
        name = "calc.core.x_clamp__mutmut_2"
        report, export = self.run_dir(edit=self.without_signals)
        (export.root / "mutants" / "calc" / "core.py.meta").write_text('{"exit_code_by_key": {"calc.core.x_cl')
        self.other_meta(export, {name: 0})
        (report / "located-live.json").write_text(json.dumps({name: {
            "file": "calc/core.py", "line": 4, "diff": "--- calc/core.py\n", "code": 0}}))
        mutation = self.collect(report, export)
        [clamp] = [m for m in mutation["mutants"] if m["id"] == name]
        self.assertEqual((clamp["status"], clamp["file"], clamp["location"]["start"]["line"]),
                         ("Pending", "calc/core.py", 0))  # the file its name makes, no record's
        self.assertNotIn("diff", clamp)
        self.assertEqual(mutation["completeness"], model.PARTIAL)
        self.assertIn("1 mutant(s) with records of two files", mutation["incomplete_reason"])
        # both .meta whole: the row's file is its name's too, not the copy's that sorts first
        report, export = self.run_dir(edit=self.without_signals)
        self.other_meta(export, {name: 0})
        [clamp] = [m for m in self.collect(report, export)["mutants"] if m["id"] == name]
        self.assertEqual((clamp["status"], clamp["file"]), ("Pending", "calc/core.py"))

    def test_the_same_code_in_two_files_is_still_no_record_of_either(self):
        # which file's mutant it is cannot be told: one Pending mutant, the run partial
        report, export = self.run_dir(edit=self.without_signals)
        self.other_meta(export, {"calc.core.x_clamp__mutmut_2": 0})
        mutation = self.collect(report, export)
        self.assertEqual([m["status"] for m in mutation["mutants"] if m["id"] == "calc.core.x_clamp__mutmut_2"],
                         ["Pending"])
        self.assertEqual((mutation["completeness"], mutation["plan_size"]), ("partial", None))

    def test_a_file_that_is_no_json_leaves_the_others_read(self):
        report, export = self.run_dir(edit=self.without_signals)
        self.other_meta(export, "{not json")
        mutation = self.collect(report, export)
        self.assertEqual(len(mutation["mutants"]), 36)
        self.assertEqual((mutation["completeness"], mutation["plan_size"]), ("partial", None))
        self.assertIn("calc/a.py.meta", mutation["incomplete_reason"])

    def test_a_span_that_is_empty_or_not_a_number_is_no_line(self):
        def edit(document):
            document["source_span_by_key"].update({"calc.core.x_clamp__mutmut_2": [],
                                                   "calc.core.x_sign__mutmut_2": ["x"]})
        lines = {m["id"]: m["location"]["start"]["line"] for m in self.collect(*self.run_dir(edit=edit))["mutants"]}
        self.assertEqual((lines["calc.core.x_clamp__mutmut_2"], lines["calc.core.x_sign__mutmut_2"]), (0, 0))

    def test_a_source_under_a_directory_named_mutants_keeps_its_path(self):
        report, export = self.run_dir(edit=self.without_signals)
        nested = export.root / "mutants" / "pkg" / "mutants"
        nested.mkdir(parents=True)
        (nested / "m.py.meta").write_text(json.dumps({"exit_code_by_key": {"pkg.mutants.m.x_f__mutmut_1": 1}}))
        mutation = self.collect(report, export)
        self.assertEqual([m["file"] for m in mutation["mutants"] if m["id"] == "pkg.mutants.m.x_f__mutmut_1"],
                         ["pkg/mutants/m.py"])

    def test_a_run_that_never_got_to_mutmut_says_nothing_of_its_mutants(self):
        report, export = self.run_dir(version=None)
        self.assertIsNone(self.collect(report, export))
        (report.parent / "progon").mkdir()
        (report.parent / "progon" / "mutants.tsv").write_text("3\t36\t1\n")
        self.assertEqual(self.collect(report, export)["completeness"], "counter")

    def test_meta_are_read_only_with_a_version_progon_knows_and_its_channel_enabled_and_unchanged(self):
        def run(version, channel, changed=()):
            report, export = self.run_dir(version=None, marker={"changed": list(changed)})
            if version:
                (report / "mutmut-version.txt").write_text(version + "\n")
            if channel:
                (report / "progon-channel.txt").write_text(channel + "\n")
            mutation = self.collect(report, export)
            self.assertIsNotNone(mutation)
            return mutation["completeness"], len(mutation["mutants"])
        self.assertEqual(run("3.9.0", "enabled"), ("partial", 36))
        for version, channel, changed in (("3.9.0", None, ()), (None, "enabled", ()),
                                          ("3.9.0", "disabled: why", ()), ("3.7.0", "enabled", ()),
                                          ("3.9.0", "enabled", ["results/mutmut/mutmut-version.txt"])):
            with self.subTest(version=version, channel=channel, changed=changed):
                self.assertEqual(run(version, channel, changed), ("none", 0))


class MutmutResultsTest(MutmutMetaCase):
    """mutmut's results.txt: when it is whole, what each row gives, and what a run without it says."""

    def results(self, text, version=None):
        """A run directory whose results.txt is `text`; no .meta to fall back on unless `version` names one."""
        report, export = self.run_dir(version=version)
        (report / "results.txt").write_text(text)
        return report, export

    def test_a_row_without_a_known_status_or_a_name_is_no_whole_results_txt(self):
        for row in ("    calc.core.x_sign__mutmut_9: weird\n", "killed\n"):
            with self.subTest(row=row):
                text = (MUTMUT_META / "acts-3.9.0" / "results.txt").read_text() + row
                mutation = self.collect(*self.results(text, version="3.9.0"))
                # read from the .meta instead: their 36 mutants, nothing of the odd row
                self.assertEqual((len(mutation["mutants"]), mutation["completeness"]), (36, "partial"))
                self.assertNotIn("calc.core.x_sign__mutmut_9", {m["id"] for m in mutation["mutants"]})

    def test_the_meta_read_instead_keep_the_run_s_selection(self):
        report, export = self.results("    calc.core.x_cl", version="3.9.0")
        mutation = self.collect(report, export, targets=["calc.core.x_sign*"])
        self.assertEqual({m["id"].split("__mutmut_")[0] for m in mutation["mutants"]}, {"calc.core.x_sign"})

    def test_rows_that_cannot_be_read_are_counted_and_the_others_listed(self):
        report, export = self.results("garbage\n"
                                      ": killed\n"
                                      "    calc.core.x_a__mutmut_1: killed\n"
                                      "    calc.core.x_b__mutmut_1: weird\n")
        mutation = self.collect(report, export)
        self.assertEqual((mutation["tool"], mutation["completeness"], mutation["unreadable"]), ("mutmut", "partial", 3))
        self.assertIs(mutation["unbound_signal"], False)
        found = {m["id"]: (m["status"], m.get("pendingReason"), "statusReason" in m) for m in mutation["mutants"]}
        self.assertEqual(found, {"calc.core.x_a__mutmut_1": ("Killed", None, False),
                                 "calc.core.x_b__mutmut_1": ("Pending", "result lost", True)})

    def test_a_whole_results_txt_changed_while_read_counts_no_row_unreadable(self):
        report, export = self.run_dir(results=True, marker={"changed": ["results/mutmut/results.txt"]})
        mutation = self.collect(report, export)
        self.assertEqual((mutation["completeness"], mutation["unreadable"]), ("partial", 0))

    def test_places_written_while_read_or_cut_are_not_taken(self):
        located = json.dumps({"calc.core.x_clamp__mutmut_2": {"file": "calc/core.py", "line": 4}})
        for marker, text in (({"changed": ["results/mutmut/located.json"]}, located), (None, located[:20])):
            with self.subTest(changed=bool(marker)):
                report, export = self.run_dir(results=True, marker=marker)
                (report / "located.json").write_text(text)
                mutation = self.collect(report, export)
                clamp = next(m for m in mutation["mutants"] if m["id"] == "calc.core.x_clamp__mutmut_2")
                self.assertEqual(clamp["location"]["start"]["line"], 0)

    def test_since_notes_come_after_the_channel_s_and_carry_the_selection_s_own(self):
        report, export = self.run_dir(results=True, version="3.7.0")
        selection = {"targets": ["calc.core.x_sign*"], "since": {"ref": "main", "notes": ["one", "two"]}}
        notes = MutmutAdapter().collect(report, {}, selection, export)[2]["notes"]
        self.assertTrue(notes[0].startswith("mutmut: no result of a mutant is kept on the way ("), notes)
        self.assertEqual(notes[2:4], ["mutmut: one", "mutmut: two"])

    def test_a_name_mutmut_lists_for_two_files_is_one_mutant_without_result_or_place(self):
        # src/calc/core.py and calc/core.py make one name: a row of each, `no tests` and `survived`; located.json has
        # one file's place for it (mutmut's lookup by name): neither row's status, place or change is given
        name = "calc.core.x_f__mutmut_1"
        report, export = self.results("    %s: no tests\n    %s: survived\n    calc.core.x_g__mutmut_1: killed\n"
                                      % (name, name))
        (report / "located.json").write_text(json.dumps({name: {
            "file": "calc/core.py", "line": 3, "diff": "--- calc/core.py\n"}}))
        mutation = self.collect(report, export)
        rows = [m for m in mutation["mutants"] if m["id"] == name]
        self.assertEqual([(m["status"], m["file"], m["location"]["start"]["line"]) for m in rows],
                         [("Pending", "calc/core.py", 0)])
        self.assertNotIn("diff", rows[0])
        self.assertEqual(mutation["completeness"], model.PARTIAL)
        self.assertIn("1 mutant(s) mutmut lists for two files", mutation["incomplete_reason"])

    def test_a_mutant_not_measured_needs_no_source_line(self):
        report, export = self.results("    calc.core.x_a__mutmut_1: not checked\n")
        self.assertNotIn("notes", self.collect(report, export))


class MutmutCounterTest(unittest.TestCase):
    """The live counter, `done<TAB>total<TAB>survived`, when nothing per mutant is left."""

    def read(self, text):
        from progon.adapters import mutmut
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        counter = directory / "mutants.tsv"
        if text is not None:
            counter.write_text(text)
        return mutmut.read_counter(counter, "why")

    def test_k_and_m_with_or_without_the_survived_field(self):
        for text in ("3\t9\t1\n", "3\t9\n"):
            with self.subTest(text=text):
                mutation = self.read(text)
                self.assertEqual((mutation["tool"], mutation["completeness"], mutation["done"],
                                  mutation["plan_size"]), ("mutmut", "counter", 3, 9))

    def test_a_counter_without_its_total_is_k_of_an_unknown_m(self):
        for text in ("3\n", "3\t\t1\n"):
            with self.subTest(text=text):
                mutation = self.read(text)
                self.assertEqual((mutation["completeness"], mutation["done"], mutation["plan_size"]),
                                 ("counter", 3, None))

    def test_no_counter_is_no_data_of_mutmut(self):
        mutation = self.read(None)
        self.assertEqual((mutation["tool"], mutation["completeness"], mutation["incomplete_reason"]),
                         ("mutmut", "none", "why"))


class MutmutDiffAvailabilityTest(MutmutMetaCase):
    """An undetected mutant's diff comes from a located.json written whole, whichever of results.txt and the .meta
    gave its status; without one, a note says how many lack it."""

    def show_json(self, mutation):
        """The mutants of `show --survived --json` and `show --timeouts --json` of a saved run with `mutation`."""
        from tests.test_cli import Config, mutation_run
        from progon.cli import cmd_show
        home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home)
        config = Config(home)
        mutation_run(config, "demo-mutation-1", mutation)
        shown = {}
        for view in ("--survived", "--timeouts"):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cmd_show(config, ["demo-mutation-1", view, "--json"]), 0)
            shown.update({m["id"]: m for m in json.loads(out.getvalue())["mutants"]})
        return shown

    @staticmethod
    def undetected(mutation):
        return [m["id"] for m in mutation["mutants"] if m["status"] in ("Survived", "NoCoverage", "Timeout")]

    @staticmethod
    def file_of(name):
        """The file of a mutant of the sample (MUTMUT_META_SOURCES), as the helper names it."""
        return "calc/core.py" if name.startswith("calc.core.") else "calc/__init__.py"

    @staticmethod
    def diff(name):
        return "--- calc/core.py\n+++ calc/core.py\n@@ -1,1 +1,1 @@\n-    a = 1  # %s\n+    a = 2\n" % name

    def test_a_whole_results_txt_with_a_cut_located_json_says_its_mutants_lack_their_diff(self):
        report, export = self.run_dir(results=True, edit=MutmutMetaReadTest.without_signals)
        names = [line.strip().rpartition(": ")[0] for line in (report / "results.txt").read_text().splitlines()
                 if line.strip()]
        text = json.dumps({name: {"file": self.file_of(name), "diff": self.diff(name)} for name in names})
        (report / "located.json").write_text(text)
        whole = self.collect(report, export)
        undetected = self.undetected(whole)
        self.assertTrue(undetected)
        shown = self.show_json(whole)
        self.assertEqual({name: shown[name].get("diff") for name in undetected if name in shown},
                         {name: self.diff(name) for name in undetected if name in shown})
        (report / "located.json").write_text(text[:len(text) // 2])  # the helper stopped half way
        cut = self.collect(report, export)
        self.assertEqual(self.undetected(cut), undetected)
        self.assertEqual([m for m in self.show_json(cut).values() if "diff" in m], [])
        # (the cut file names no file either: a note says those are guessed from the names)
        [note] = [n for n in set(cut.get("notes") or []) - set(whole.get("notes") or []) if "without their diff" in n]
        self.assertIn(str(len(undetected)), note)

    def test_a_cut_results_txt_takes_the_diffs_of_a_whole_located_json(self):
        report, export = self.run_dir(results=True, edit=MutmutMetaReadTest.without_signals)
        text = (report / "results.txt").read_text()
        (report / "results.txt").write_text(text[:-3])  # cut: read from the .meta
        without = self.collect(report, export)
        undetected = self.undetected(without)
        self.assertTrue(undetected)
        (report / "located.json").write_text(json.dumps({name: {"file": self.file_of(name), "diff": self.diff(name)} for name in undetected}))
        mutation = self.collect(report, export)
        shown = self.show_json(mutation)
        self.assertEqual({name: shown[name].get("diff") for name in undetected if name in shown},
                         {name: self.diff(name) for name in undetected if name in shown})
        [lost] = set(without.get("notes") or []) - set(mutation.get("notes") or [])  # without it: their diffs lost
        self.assertIn(str(len(undetected)), lost)
        # read while the helper wrote it: no diff is taken from it, and the note says so
        from progon.adapters.base import Export
        changed = Export(sent=True, root=export.root, marker=dict(export.marker,
                                                                  changed=["results/mutmut/located.json"]))
        read = self.collect(report, changed)
        self.assertEqual([m for m in read["mutants"] if "diff" in m], [])
        [note] = set(read.get("notes") or []) - set(mutation.get("notes") or [])
        self.assertIn(str(len(undetected)), note)


class MutmutStoppedRunTest(MutmutMetaCase):
    """A run stopped before `mutmut results` (its timeout, a cancel) keeps the line and the diff of the undetected
    mutants measured until then, as a finished run gives them (progon-123): the helper's --live calls while mutmut
    runs and at the stop."""

    FIXTURE = "mutmut-3.8.1"  # mutmut 3.8 keeps no spans: every line comes from the diff

    def live(self, directory, out, lib, sources=None):
        helper = Path(__file__).resolve().parent.parent / "progon" / "adapters" / "mutmut_locate.py"
        env = dict(os.environ, PYTHONPATH=str(lib), PATH="/nonexistent:" + os.environ["PATH"])
        result = subprocess.run(["python3", str(helper), "--live", str(out)] + ([str(sources)] if sources else []),
                                cwd=directory / "src",
                                capture_output=True, text=True, check=False, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(out.read_text())

    def meta(self, directory):
        path = directory / "src" / "mutants" / "calc" / "core.py.meta"
        return path, json.loads(path.read_text())

    def test_live_takes_each_undetected_mutant_measured_so_far_once(self):
        directory = MutmutTest.workspace(self, self.FIXTURE)
        lib = MutmutTest.fake_module(self, directory, self.FIXTURE)
        path, document = self.meta(directory)
        later = "calc.core.x_cap_twice__mutmut_1"  # survived, not measured yet at the first call
        document["exit_code_by_key"][later] = None
        path.write_text(json.dumps(document))
        out = directory / "located-live.json"
        first = self.live(directory, out, lib)
        # every survived, untested or timed-out mutant with a code, as the finished run's helper placed it
        undetected = {name for name, code in document["exit_code_by_key"].items() if code in (0, 5, 33, -24)}
        self.assertEqual(set(first), undetected)
        finished = json.loads((FIXTURES / self.FIXTURE / "located.json").read_text())
        for name in undetected:
            entry = dict(first[name])
            shown = (FIXTURES / self.FIXTURE / "show" / (name + ".diff")).read_text().splitlines(True)
            self.assertEqual(entry.pop("diff"), "".join(shown[1:]))
            self.assertEqual(entry.pop("code"), document["exit_code_by_key"][name])  # its status, if the .meta is lost
            self.assertEqual(entry, finished[name])
        # the next call places only the one measured since: a mutant already taken is not taken again (here its diff
        # would fail now)
        document["exit_code_by_key"][later] = 0
        path.write_text(json.dumps(document))
        lib = MutmutTest.fake_module(self, Path(tempfile.mkdtemp(dir=directory)), self.FIXTURE, failing=undetected)
        second = self.live(directory, out, lib)
        self.assertEqual(set(second), undetected | {later})
        self.assertEqual({name: second[name] for name in undetected}, first)
        self.assertEqual(second[later]["line"], finished[later]["line"])

    def test_a_stopped_run_s_survivors_have_the_line_and_the_mutation_of_a_finished_run(self):
        from progon.adapters import place
        directory = MutmutTest.workspace(self, self.FIXTURE)
        out = directory / "located-live.json"
        self.live(directory, out, MutmutTest.fake_module(self, directory, self.FIXTURE))
        report, export = self.run_dir("acts-3.8.1", version="3.8.1", sources=MUTMUT_META_SOURCES,
                                      edit=MutmutMetaReadTest.without_signals)
        shutil.copyfile(out, report / "located-live.json")
        adapter = MutmutAdapter()
        stopped = self.collect(report, export)
        _, _, finished = adapter.collect(FIXTURES / self.FIXTURE, {}, {})
        snapshot = place.Snapshot(str(SAMPLES / "python-mutation"))
        for mutation in (stopped, finished):
            adapter.fingerprint(mutation, snapshot)

        def survivors(mutation):
            return {m["id"]: (m["file"], m["location"]["start"]["line"], m.get("sourceLine"), m.get("replacement"),
                              m.get("fingerprint")) for m in mutation["mutants"] if m["status"] == "Survived"}

        self.assertTrue(survivors(stopped))
        self.assertEqual(survivors(stopped), {name: value for name, value in survivors(finished).items()
                                              if name in survivors(stopped)})
        self.assertEqual([m["id"] for m in stopped["mutants"] if m["status"] == "Survived"
                          and not m["location"]["start"]["line"]], [])
        self.assertEqual([m["id"] for m in stopped["mutants"] if m["status"] in ("Survived", "NoCoverage", "Timeout")
                          and "diff" not in m], [])
        self.assertFalse([n for n in stopped.get("notes") or [] if "without their diff" in n])

    def test_an_undetected_mutant_measured_after_the_last_take_is_said(self):
        report, export = self.run_dir("acts-3.8.1", version="3.8.1", sources=MUTMUT_META_SOURCES,
                                      edit=MutmutMetaReadTest.without_signals)
        (report / "located-live.json").write_text(json.dumps(
            {"calc.core.x_clamp__mutmut_2": {"file": "calc/core.py", "line": 4, "diff": "--- calc/core.py\n"}}))
        mutation = self.collect(report, export)
        lacking = sum(1 for m in mutation["mutants"] if m["status"] in ("Survived", "NoCoverage", "Timeout")) - 1
        [note] = [n for n in mutation["notes"] if "without their diff" in n]
        self.assertIn("mutmut: %d survived" % lacking, note)
        self.assertIn("last time progon took them", note)

    def test_a_lookup_that_failed_is_tried_again_and_a_whole_entry_is_kept(self):
        directory = MutmutTest.workspace(self, self.FIXTURE)
        out = directory / "located-live.json"
        _, document = self.meta(directory)
        undetected = {name for name, code in document["exit_code_by_key"].items() if code in (0, 5, 33, -24)}
        # no diff of any: no get_diff_for_mutant that works, no `mutmut show`
        failing = MutmutTest.fake_module(self, Path(tempfile.mkdtemp(dir=directory)), self.FIXTURE, failing=undetected)
        first = self.live(directory, out, failing)
        self.assertEqual(set(first), undetected)
        self.assertFalse([name for name in undetected if "diff" in first[name]])
        second = self.live(directory, out, MutmutTest.fake_module(self, directory, self.FIXTURE))
        finished = json.loads((FIXTURES / self.FIXTURE / "located.json").read_text())
        for name in undetected:
            entry = {k: v for k, v in second[name].items() if k not in ("diff", "code")}
            self.assertEqual(entry, finished[name])
            self.assertIn("diff", second[name])
        # a later call that fails again keeps the whole entries
        self.assertEqual(self.live(directory, out, failing), second)

    def test_a_meta_that_is_not_mutmut_s_is_one_problem_and_the_others_are_placed(self):
        # a .meta of the project's own that mutmut copied into mutants/, its exit codes a list
        directory = MutmutTest.workspace(self, self.FIXTURE)
        (directory / "src" / "mutants" / "data").mkdir()
        (directory / "src" / "mutants" / "data" / "a.json.meta").write_text('{"exit_code_by_key": [0, 1]}')
        found = self.live(directory, directory / "located-live.json", MutmutTest.fake_module(self, directory,
                                                                                               self.FIXTURE))
        self.assertIn("calc.core.x_clamp__mutmut_2", found)

    def test_the_file_is_written_after_each_mutant_so_a_cut_call_keeps_the_ones_before(self):
        # the stop's bound ending the call while a lookup hangs: the mutants placed before it are in the file
        from progon.adapters import mutmut_locate
        directory = MutmutTest.workspace(self, self.FIXTURE)
        out = directory / "located-live.json"
        calls = []

        def locate(statuses, data, problems, fallback=True):
            calls.append(sorted(statuses))
            if len(calls) == 2:
                raise KeyboardInterrupt  # the second mutant's lookup, cut
            return {name: {"file": "calc/core.py", "line": 1, "diff": "--- x\n"} for name in statuses}

        with mock.patch.object(mutmut_locate, "locate", locate), \
                mock.patch.object(mutmut_locate, "mutants_dir", lambda: directory / "src" / "mutants"):
            with self.assertRaises(KeyboardInterrupt):
                mutmut_locate.live(str(out))
        self.assertEqual([len(c) for c in calls], [1, 1])
        self.assertEqual(sorted(json.loads(out.read_text())), calls[0])

    def test_only_the_meta_of_the_files_mutmut_mutates_are_read_and_a_name_they_disagree_on_has_none(self):
        # a project's own mutmut data under tests/ that mutmut copied into mutants/: a survivor killed there
        directory = MutmutTest.workspace(self, self.FIXTURE)
        _, document = self.meta(directory)
        survivor = "calc.core.x_clamp__mutmut_2"
        self.assertEqual(document["exit_code_by_key"][survivor], 0)
        (directory / "src" / "mutants" / "tests").mkdir()
        (directory / "src" / "mutants" / "tests" / "fixture.py.meta").write_text(
            json.dumps({"exit_code_by_key": {survivor: 1}, "source_span_by_key": {}}))
        lib = MutmutTest.fake_module(self, directory, self.FIXTURE)
        sources = directory / "mutmut-sources.json"
        sources.write_text(json.dumps(MUTMUT_META_SOURCES))
        self.assertIn(survivor, self.live(directory, directory / "own.json", lib, sources))
        # without the list every .meta is read: the two disagree, so the name is none of the take's
        self.assertNotIn(survivor, self.live(directory, directory / "all.json", lib))
        # the same status in a file of another source: which file's mutant it is cannot be told either
        (directory / "src" / "mutants" / "tests" / "fixture.py.meta").write_text(
            json.dumps({"exit_code_by_key": {survivor: 0}, "source_span_by_key": {}}))
        self.assertNotIn(survivor, self.live(directory, directory / "same.json", lib))

    def test_the_final_lookup_reads_only_the_meta_of_the_files_mutmut_mutates_as_the_live_one(self):
        from progon.adapters import mutmut_locate
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        (directory / "sources.json").write_text(json.dumps(["calc/core.py"]))
        (directory / "results.txt").write_text("")
        seen = []

        def data(path, own=None):
            seen.append(own)
            return {}, {}, [], set()
        with mock.patch.object(mutmut_locate, "mutant_data", data), \
                mock.patch.object(mutmut_locate, "locate", lambda *a, **k: {}), \
                mock.patch("sys.stdout", io.StringIO()):
            mutmut_locate.main(str(directory / "results.txt"), str(directory / "sources.json"))
            mutmut_locate.main(str(directory / "results.txt"), str(directory / "missing.json"))
        self.assertEqual(seen, [{"calc/core.py"}, None])  # a list not recorded: every .meta, as before

    def test_the_final_lookup_does_not_look_up_a_name_two_files_give(self):
        # src/calc/core.py and calc/core.py both make calc.core.x_f__mutmut_1: results.txt has a row of each, or the
        # two .meta name it; mutmut's lookup by name takes the first file, so neither is looked up
        from progon.adapters import mutmut_locate
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        (directory / "results.txt").write_text("    calc.core.x_f__mutmut_1: no tests\n    calc.core.x_f__mutmut_1: survived\n"
                                               "    calc.core.x_g__mutmut_1: survived\n    calc.core.x_h__mutmut_1: survived\n")
        looked = []

        def locate(statuses, data, problems, fallback=True):
            looked.append(sorted(statuses))
            return {}
        with mock.patch.object(mutmut_locate, "mutant_data", lambda *a: ({}, {}, [], {"calc.core.x_h__mutmut_1"})), \
                mock.patch.object(mutmut_locate, "locate", locate), mock.patch("sys.stdout", io.StringIO()):
            mutmut_locate.main(str(directory / "results.txt"))
        self.assertEqual(looked, [["calc.core.x_g__mutmut_1"]])

    def test_the_final_lookup_records_each_mutant_s_exit_code_with_its_place(self):
        # the main stage's own evidence, taken before a --baseline-without stage rewrites the .meta
        from progon.adapters import mutmut_locate
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        (directory / "results.txt").write_text("    calc.core.x_f__mutmut_1: segfault\n"
                                               "    calc.core.x_g__mutmut_1: survived\n")
        data = {"calc.core.x_f__mutmut_1": ("calc/core.py", None), "calc.core.x_g__mutmut_1": ("calc/core.py", None)}
        codes = {"calc.core.x_f__mutmut_1": -11, "calc.core.x_g__mutmut_1": 0}
        out = io.StringIO()
        with mock.patch.object(mutmut_locate, "mutant_data", lambda *a: (data, codes, [], set())), \
                mock.patch.object(mutmut_locate, "locate", lambda s, d, p, fallback=True: {n: {"file": d[n][0]}
                                                                                         for n in s}), \
                mock.patch("sys.stdout", out):
            mutmut_locate.main(str(directory / "results.txt"))
        self.assertEqual(json.loads(out.getvalue()), {
            "calc.core.x_f__mutmut_1": {"file": "calc/core.py", "code": -11},
            "calc.core.x_g__mutmut_1": {"file": "calc/core.py", "code": 0}})

    def test_the_runner_s_final_lookup_is_given_the_recorded_sources(self):
        # the generated command, as the live take's: results.txt and mutmut-sources.json of the report
        from progon import script
        from progon.adapters import mutmut as adapter
        options = MutmutAdapter().validate_options({}, lambda key, msg: self.fail(msg))
        profile = type("P", (), {"options": options, "workdir": ".", "cpu": 1, "memory_mib": 2048})()
        paths = script.Paths(repo="/r", results="/res", scratch="/w")
        fragment = MutmutAdapter().test_fragment(profile, {"targets": []}, script.test_context(profile, "mutmut", paths))
        final = [line for line in fragment.splitlines() if "mutmut_locate.py" in line and "--live" not in line
                 and adapter.LOCATED in line]
        self.assertEqual(len(final), 1, fragment)
        report = "/res/mutmut"
        self.assertIn('"%s/%s" "%s/%s" > "%s/%s"' % (report, adapter.RESULTS, report, adapter.SOURCES_FILE, report,
                                                     adapter.LOCATED), final[0])

    def test_a_place_or_a_diff_of_another_file_is_not_the_mutant_s(self):
        from progon.adapters import mutmut as adapter
        mutant = {"id": "calc.core.x_clamp__mutmut_2", "file": "calc/core.py", "status": "Survived",
                  "location": {"start": {"line": 4, "column": 0}}}
        other = {"file": "tests/fixture.py", "line": 4, "source": "fixture", "replacement": "fixture's",
                 "diff": "--- tests/fixture.py\n"}
        adapter.apply_place(mutant, other)
        adapter.attach_diffs([mutant], {mutant["id"]: other})
        self.assertNotIn("replacement", mutant)
        self.assertNotIn("sourceLine", mutant)
        self.assertNotIn("diff", mutant)
        own = dict(other, file="calc/core.py", diff="--- calc/core.py\n")
        adapter.apply_place(mutant, own)
        adapter.attach_diffs([mutant], {mutant["id"]: own})
        self.assertEqual((mutant["replacement"], mutant["diff"]), ("fixture's", "--- calc/core.py\n"))

    def test_a_survivor_whose_meta_the_export_left_out_comes_from_the_live_file(self):
        directory = MutmutTest.workspace(self, self.FIXTURE)
        out = directory / "located-live.json"
        taken = self.live(directory, out, MutmutTest.fake_module(self, directory, self.FIXTURE))
        expected = {name for name, entry in taken.items() if entry["code"] == 0}
        for keep_init in (True, False):
            with self.subTest(keep_init=keep_init):
                report, export = self.run_dir("acts-3.8.1", version="3.8.1", sources=MUTMUT_META_SOURCES,
                                              edit=MutmutMetaReadTest.without_signals,
                                              marker={"limit_hit": "files"})
                shutil.copyfile(out, report / "located-live.json")
                root = Path(export.root)
                # the export's file limit came before core.py.meta (and, the second time, before any .meta)
                (root / "mutants" / "calc" / "core.py.meta").unlink()
                if not keep_init:
                    for meta in root.rglob("*.meta"):
                        meta.unlink()
                mutation = self.collect(report, export)
                survived = {m["id"]: m for m in mutation["mutants"] if m["status"] == "Survived"}
                self.assertEqual(set(survived), expected)
                for name in expected:
                    self.assertEqual(survived[name]["diff"], taken[name]["diff"])
                self.assertEqual(mutation["completeness"], model.PARTIAL)
                self.assertIsNone(mutation["plan_size"])

    def test_a_survivor_whose_meta_was_cut_at_the_stop_comes_from_the_live_file(self):
        directory = MutmutTest.workspace(self, self.FIXTURE)
        out = directory / "located-live.json"
        taken = self.live(directory, out, MutmutTest.fake_module(self, directory, self.FIXTURE))
        report, export = self.run_dir("acts-3.8.1", version="3.8.1", sources=MUTMUT_META_SOURCES,
                                      edit=MutmutMetaReadTest.without_signals)
        shutil.copyfile(out, report / "located-live.json")
        # mutmut was rewriting core.py.meta when the stop came: the export has it cut
        (Path(export.root) / "mutants" / "calc" / "core.py.meta").write_text('{"exit_code_by_key": {"calc.co')
        mutation = self.collect(report, export)
        survived = {m["id"]: m for m in mutation["mutants"] if m["status"] == "Survived"}
        expected = {name for name, entry in taken.items() if entry["code"] == 0}
        self.assertTrue(expected)
        self.assertEqual(set(survived), expected)
        for name in expected:
            self.assertEqual(survived[name]["diff"], taken[name]["diff"])
            self.assertEqual(survived[name]["location"]["start"]["line"], taken[name]["line"])
            self.assertIn("taken while mutmut ran", survived[name]["statusReason"])
        self.assertEqual(mutation["completeness"], model.PARTIAL)

    def test_an_export_that_took_none_of_the_meta_keeps_the_survivors_of_the_live_file(self):
        # the first .meta past the export's byte limit: no repo/ tree at all, only the marker
        from progon.adapters.base import Export
        directory = MutmutTest.workspace(self, self.FIXTURE)
        out = directory / "located-live.json"
        taken = self.live(directory, out, MutmutTest.fake_module(self, directory, self.FIXTURE))
        report, _ = self.run_dir("acts-3.8.1", version="3.8.1", sources=MUTMUT_META_SOURCES)
        shutil.copyfile(out, report / "located-live.json")
        export = Export(sent=True, root=None, marker={"declared": ["repo/mutants/**/*.meta"], "exported": 0,
                                                      "skipped": [], "changed": [], "limit_hit": "bytes",
                                                      "failed": None})
        mutation = self.collect(report, export)
        survived = {m["id"] for m in mutation["mutants"] if m["status"] == "Survived"}
        self.assertEqual(survived, {name for name, entry in taken.items() if entry["code"] == 0})
        self.assertEqual(mutation["completeness"], model.PARTIAL)
        self.assertIsNone(mutation["plan_size"])

    def test_a_lookup_without_a_diff_is_said_in_the_errors_as_it_happens(self):
        directory = MutmutTest.workspace(self, self.FIXTURE)
        _, document = self.meta(directory)
        undetected = {name for name, code in document["exit_code_by_key"].items() if code in (0, 5, 33, -24)}
        failing = MutmutTest.fake_module(self, Path(tempfile.mkdtemp(dir=directory)), self.FIXTURE, failing=undetected)
        helper = Path(__file__).resolve().parent.parent / "progon" / "adapters" / "mutmut_locate.py"
        env = dict(os.environ, PYTHONPATH=str(failing), PATH="/nonexistent:" + os.environ["PATH"])
        result = subprocess.run(["python3", str(helper), "--live", str(directory / "out.json")],
                                cwd=directory / "src", capture_output=True, text=True, check=False, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        said = {line.split(":", 1)[0] for line in result.stderr.splitlines() if ": no diff: " in line}
        self.assertEqual(said, undetected)

    def test_without_the_list_of_mutated_files_a_survivor_of_a_meta_left_out_comes_from_the_live_file(self):
        from progon.adapters.base import Export
        directory = MutmutTest.workspace(self, self.FIXTURE)
        out = directory / "located-live.json"
        taken = self.live(directory, out, MutmutTest.fake_module(self, directory, self.FIXTURE))
        expected = {name for name, entry in taken.items() if entry["code"] == 0}
        for keep_root in (True, False):
            with self.subTest(keep_root=keep_root):
                report, export = self.run_dir("acts-3.8.1", version="3.8.1", sources=None,
                                              edit=MutmutMetaReadTest.without_signals,
                                              marker={"limit_hit": "bytes"})
                shutil.copyfile(out, report / "located-live.json")
                if keep_root:
                    (Path(export.root) / "mutants" / "calc" / "core.py.meta").unlink()
                else:
                    export = Export(sent=True, root=None, marker=dict(export.marker, exported=0))
                mutation = self.collect(report, export)
                survived = {m["id"]: m for m in mutation["mutants"] if m["status"] == "Survived"}
                self.assertEqual(set(survived), expected)
                for name in expected:
                    self.assertEqual(survived[name]["diff"], taken[name]["diff"])
                self.assertEqual(mutation["completeness"], model.PARTIAL)
                self.assertIsNone(mutation["plan_size"])

    def test_mutmut_show_is_bounded_and_says_so(self):
        import sys
        from progon.adapters import mutmut_locate
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        (directory / "mutmut").write_text("#!/bin/sh\nexec sleep 60\n")
        (directory / "mutmut").chmod(0o755)
        with mock.patch.object(mutmut_locate, "SHOW_TIMEOUT", 1), \
                mock.patch.dict(sys.modules, {"mutmut.mutation.diff_apply": None}), \
                mock.patch.dict(os.environ, {"PATH": "%s:%s" % (directory, os.environ["PATH"])}):
            started = time.monotonic()
            found, failed = mutmut_locate.diffs(["m"], {})
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual((found, failed), ({}, {"m": "mutmut show: no answer in 1 s"}))

    def test_a_take_tries_a_mutant_no_take_tried_before_one_whose_lookup_failed(self):
        from progon.adapters import mutmut_locate
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        out = directory / "live.json"
        out.write_text(json.dumps({"a_failed": {"file": "f.py", "unhunked": "no diff", "code": 0}}))
        seen_at_the_retry = []

        def locate(statuses, data, problems, fallback=True):
            # the mutant whose lookup failed before is tried again: what the take has written by then
            if "a_failed" in statuses:
                seen_at_the_retry.append(json.loads(out.read_text()).get("b_new"))
            return {name: {"file": "f.py", "line": 3, "diff": "-x\n+y\n"} if name == "b_new"
                    else {"file": "f.py", "unhunked": "no diff"} for name in statuses}

        data = {"a_failed": ("f.py", None), "b_new": ("f.py", None)}
        with mock.patch.object(mutmut_locate, "locate", locate), \
                mock.patch.object(mutmut_locate, "mutant_data", lambda *a: (data, {"a_failed": 0, "b_new": 0}, [], set())):
            mutmut_locate.live(str(out))
        # the new mutant's place is in the file before the failed one is looked up again
        self.assertTrue(seen_at_the_retry)
        self.assertEqual(seen_at_the_retry[0]["line"], 3)
        self.assertEqual(json.loads(out.read_text())["b_new"]["line"], 3)

    def test_a_finished_run_s_lookup_that_failed_takes_the_diff_a_take_while_mutmut_ran_had(self):
        report = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, report)
        report = report / "mutmut"
        shutil.copytree(FIXTURES / "mutmut", report)
        name = "calc.core.x_clamp__mutmut_2"
        diff = "--- calc/core.py\n+++ calc/core.py\n@@ -4 +4 @@\n-    if v > hi:\n+    if v >= hi:\n"
        (report / "located-live.json").write_text(json.dumps({
            name: {"file": "calc/core.py", "line": 4, "diff": diff, "code": 0},
            "calc.core.x_clamp__mutmut_1": {"file": "calc/other.py", "line": 9, "diff": "--- other\n", "code": 0}}))
        _, _, mutation = MutmutAdapter().collect(report, {}, {})
        mutants = {m["id"]: m for m in mutation["mutants"]}
        self.assertEqual(mutants[name]["diff"], diff)
        self.assertEqual(mutants[name]["status"], "Survived")  # the final status
        self.assertNotIn("diff", mutants["calc.core.x_clamp__mutmut_1"])  # another file: not the same mutant

    @unittest.skipUnless(shutil.which("sh"), "the fake mutmut is a sh script")
    def test_a_stop_s_take_places_the_quick_ones_before_a_mutmut_show_that_hangs(self):
        directory = MutmutTest.workspace(self, self.FIXTURE)
        _, document = self.meta(directory)
        undetected = sorted(name for name, code in document["exit_code_by_key"].items() if code in (0, 5, 33, -24))
        hanging, quick_failure = undetected[1], undetected[0]
        lib = MutmutTest.fake_module(self, directory, self.FIXTURE, failing={hanging, quick_failure})
        bin_dir = directory / "bin"
        bin_dir.mkdir()
        (bin_dir / "mutmut").write_text('#!/bin/sh\n[ "$2" = %s ] && exec sleep 60\nexit 2\n' % hanging)
        (bin_dir / "mutmut").chmod(0o755)
        helper = Path(__file__).resolve().parent.parent / "progon" / "adapters" / "mutmut_locate.py"
        out, errors = directory / "out.json", directory / "errors.txt"
        env = dict(os.environ, PYTHONPATH=str(lib), PATH="%s:/usr/bin:/bin" % bin_dir)
        with errors.open("w") as stderr:
            process = subprocess.Popen(["python3", str(helper), "--live", str(out)], cwd=directory / "src",
                                       stdout=subprocess.DEVNULL, stderr=stderr, env=env, start_new_session=True)
            self.addCleanup(lambda: process.poll() is None and os.killpg(process.pid, signal.SIGKILL))
            deadline = time.monotonic() + 30
            # the quick failure's `mutmut show` comes before the hanging one: its error is written then
            while ": no diff: " not in errors.read_text() and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertIsNone(process.poll(), "the take ended: the hanging lookup did not hang")
            os.killpg(process.pid, signal.SIGKILL)  # the stop's bound
            process.wait()
        taken = json.loads(out.read_text())
        # every mutant mutmut's own lookup places is in the file, whole, though a `mutmut show` hung
        for name in undetected:
            if name not in (hanging, quick_failure):
                self.assertIn("diff", taken[name], name)
        self.assertNotIn("diff", taken.get(hanging, {}))
        self.assertIn("%s: no diff: mutmut show: exit 2" % quick_failure, errors.read_text())

    def test_with_mutmut_3_9_s_spans_the_source_line_is_the_helper_s_as_in_a_finished_run(self):
        directory = MutmutTest.workspace(self, "mutmut")
        out = directory / "located-live.json"
        self.live(directory, out, MutmutTest.fake_module(self, directory, "mutmut"))
        report, export = self.run_dir("acts-3.9.0", sources=MUTMUT_META_SOURCES,
                                      edit=MutmutMetaReadTest.without_signals)
        shutil.copyfile(out, report / "located-live.json")
        stopped = self.collect(report, export)
        _, _, finished = MutmutAdapter().collect(FIXTURES / "mutmut", {}, {})
        lines = {m["id"]: m.get("sourceLine") for m in finished["mutants"] if m["status"] == "Survived"}
        with_line = {m["id"]: m.get("sourceLine") for m in stopped["mutants"] if m["status"] == "Survived"
                     and m["id"] in lines}
        self.assertTrue(with_line)
        self.assertEqual(with_line, {name: lines[name] for name in with_line})
        self.assertNotIn(None, with_line.values())

    @unittest.skipUnless(shutil.which("sh") and shutil.which("python3"), "the fragment runs in sh, with python3")
    def test_the_runner_takes_them_while_mutmut_runs_and_at_a_stop(self):
        from progon import script
        from progon.adapters.base import LOOP_LINES
        from progon.adapters import mutmut as mutmut_module
        directory = MutmutTest.workspace(self, self.FIXTURE)
        lib = MutmutTest.fake_module(self, directory, self.FIXTURE)
        (lib / "mutmut-3.8.1.dist-info").mkdir()
        (lib / "mutmut-3.8.1.dist-info" / "METADATA").write_text("Metadata-Version: 2.1\nName: mutmut\nVersion: 3.8.1\n")
        for name in ("results/progon", "W", "bin"):
            (directory / name).mkdir(parents=True)
        python = directory / "bin" / "py"
        python.write_text('#!/bin/sh\nif [ "${2:-}" = --live ]; then echo helper-diagnostic >&2; fi\n'
                          'PYTHONPATH="%s" exec python3 "$@"\n' % lib)
        # `mutmut run` lasts a few of the helper's periods; `mutmut results` fails: no located.json is written
        (directory / "bin" / "mutmut").write_text("#!%s\nimport sys, time\nif sys.argv[1:2] == ['run']:\n"
                                                  "    time.sleep(4)\nsys.exit(0 if sys.argv[1:2] == ['run'] else 1)\n"
                                                  % python)
        for path in (python, directory / "bin" / "mutmut"):
            path.chmod(0o755)
        options = MutmutAdapter().validate_options({"python": str(python)}, lambda key, msg: self.fail(msg))
        profile = type("P", (), {"options": options, "workdir": ".", "cpu": 1, "memory_mib": 2048})()
        paths = script.Paths(repo=str(directory / "src"), results=str(directory / "results"),
                             scratch=str(directory / "W"))
        ctx = script.test_context(profile, "mutmut", paths)
        with mock.patch.object(mutmut_module, "LIVE_SECONDS", 1):
            fragment = MutmutAdapter().test_fragment(profile, {"targets": []}, ctx)
        base = ["set -u", "P=%s" % paths.progon, "W=%s" % paths.scratch]
        env = dict(os.environ, PATH="%s:%s" % (directory / "bin", os.environ.get("PATH", "")), HOME=str(directory))
        subprocess.run(["sh", "-c", "\n".join(base + LOOP_LINES + ["progon_progress() { cat; }"] + script.PROGON_TOOL
                                              + ["cd %s" % paths.repo, fragment])],
                       env=env, capture_output=True, timeout=60)
        report = directory / "results" / "mutmut"
        self.assertFalse((report / "located.json").stat().st_size)
        during = json.loads((report / "located-live.json").read_text())
        self.assertIn("calc.core.x_clamp__mutmut_2", during)
        self.assertIn("helper-diagnostic", (directory / "results/progon/loop-mutants.log").read_text().splitlines())
        self.assertFalse((report / "locate-live-errors.txt").exists())
        # the stop's own call, from the runner's directory, after the run's file is gone
        (report / "located-live.json").unlink()
        stop = MutmutAdapter().stop_fragment(profile, {"targets": []}, ctx)
        subprocess.run(["sh", "-c", "\n".join(base + ["cd %s" % directory] + stop)], env=env, capture_output=True,
                       timeout=60)
        self.assertEqual(json.loads((report / "located-live.json").read_text()), during)
        self.assertIn("helper-diagnostic", (report / "locate-live-errors.txt").read_text().splitlines())
        # the stop's call finds a python as the test fragment does, in $HOME/.local/bin too
        (report / "located-live.json").unlink()
        (directory / ".local" / "bin").mkdir(parents=True)
        shutil.copyfile(python, directory / ".local" / "bin" / "py-home")
        (directory / ".local" / "bin" / "py-home").chmod(0o755)
        profile.options = MutmutAdapter().validate_options({"python": "py-home"}, lambda key, msg: self.fail(msg))
        stop = MutmutAdapter().stop_fragment(profile, {"targets": []}, ctx)
        subprocess.run(["sh", "-c", "\n".join(base + ["cd %s" % directory] + stop)], env=env, capture_output=True,
                       timeout=60)
        self.assertEqual(json.loads((report / "located-live.json").read_text()), during)
        # with a wrapper neither: mutmut may run in another directory
        wrapped = MutmutAdapter().validate_options({"wrapper": ["env"]}, lambda key, msg: self.fail(msg))
        profile.options = wrapped
        self.assertEqual(MutmutAdapter().stop_fragment(profile, {"targets": []}, ctx), [])
        self.assertNotIn("progon_mm_live=$!", MutmutAdapter().test_fragment(profile, {"targets": []}, ctx))


class MutmutMetaCodesTest(MutmutMetaCase):
    """The exit codes of whole .meta that bind a segfault of results.txt to its signal."""

    def codes(self, report, export):
        from progon.adapters import mutmut
        return mutmut.meta_codes(report, export)[0]

    def test_a_signal_in_any_record_of_a_disputed_segfault_is_an_unbound_kill(self):
        # results.txt has x_clamp__mutmut_1 as its one segfault (the sample's other two are kills here, their .meta
        # codes too: nothing else binds a signal); three .meta disagree on its code: a signal in any one of them is a
        # kill bound to no attempt, and the mutant keeps the status results.txt gives; three that agree on SIGSEGV
        # are one record, which binds it to the mutant: Pending, signal, and no kill left unbound
        clamp = MutmutMetaReadTest.CLAMP
        for codes, expected in (((0, 1, -11), ("RuntimeError", None, True)), ((-11, 1, 0), ("RuntimeError", None, True)),
                                ((1, -9, 0), ("RuntimeError", None, True)),
                                ((-11, -11, -11), ("Pending", "signal", False))):
            with self.subTest(codes=codes):
                def edit(document, last=codes[2]):
                    MutmutMetaReadTest.without_signals(document)
                    document["exit_code_by_key"][clamp] = last
                report, export = self.run_dir(results=True, edit=edit)
                lines = (report / "results.txt").read_text().splitlines(keepends=True)
                (report / "results.txt").write_text("".join(
                    line.replace(": segfault", ": killed") if clamp not in line else line for line in lines))
                for name, code in zip(("a.py.meta", "b.py.meta"), codes):
                    (export.root / "mutants" / "calc" / name).write_text(json.dumps({"exit_code_by_key": {clamp: code}}))
                self.place(report, clamp)
                mutation = self.collect(report, export)
                found = next(m for m in mutation["mutants"] if m["id"] == clamp)
                self.assertEqual((found["status"], found.get("pendingReason"), mutation["unbound_signal"]), expected)

    def test_a_copy_s_signal_is_not_the_mutant_s_whose_own_meta_was_not_read(self):
        # results.txt whole, its segfault x_clamp__mutmut_1 of calc/core.py; core.py.meta changed while read, a copy
        # (a.py.meta) gives the name SIGSEGV: no evidence of this mutant's run, the status results.txt gives, a kill
        # bound to nothing; the copy and its own file agreeing bind it
        clamp = MutmutMetaReadTest.CLAMP
        for marker, expected in (({"changed": ["repo/mutants/calc/core.py.meta"]}, ("RuntimeError", None, True)),
                                 (None, ("Pending", "signal", False))):
            with self.subTest(cut=bool(marker)):
                def edit(document):
                    MutmutMetaReadTest.without_signals(document)
                    document["exit_code_by_key"][clamp] = -11
                report, export = self.run_dir(results=True, edit=edit, marker=marker)
                lines = (report / "results.txt").read_text().splitlines(keepends=True)
                (report / "results.txt").write_text("".join(
                    line.replace(": segfault", ": killed") if clamp not in line else line for line in lines))
                (export.root / "mutants" / "calc" / "a.py.meta").write_text(json.dumps({"exit_code_by_key": {clamp: -11}}))
                self.place(report, clamp)
                mutation = self.collect(report, export)
                found = next(m for m in mutation["mutants"] if m["id"] == clamp)
                self.assertEqual(found["file"], "calc/core.py")
                self.assertEqual((found["status"], found.get("pendingReason"), mutation["unbound_signal"]), expected)

    def test_without_the_lookup_s_file_only_records_of_the_listed_files_bind_a_signal(self):
        # located.json cut: the name alone does not tell src/calc/core.py from calc/core.py (or a copy there). With
        # the list of mutmut's files their records are its own: a SIGSEGV binds; without it, nothing binds
        clamp = MutmutMetaReadTest.CLAMP
        for sources, expected in ((MUTMUT_META_SOURCES, ("Pending", "signal", False)),
                                  (None, ("RuntimeError", None, True))):
            with self.subTest(listed=sources is not None):
                def edit(document):
                    MutmutMetaReadTest.without_signals(document)
                    document["exit_code_by_key"][clamp] = -11
                report, export = self.run_dir(results=True, edit=edit, sources=sources)
                lines = (report / "results.txt").read_text().splitlines(keepends=True)
                (report / "results.txt").write_text("".join(
                    line.replace(": segfault", ": killed") if clamp not in line else line for line in lines))
                (report / "located.json").write_text('{"calc.core.x_cl')
                mutation = self.collect(report, export)
                found = next(m for m in mutation["mutants"] if m["id"] == clamp)
                self.assertEqual((found["status"], found.get("pendingReason"), mutation["unbound_signal"]), expected)

    def test_a_file_not_whole_or_not_a_record_of_codes_gives_nothing(self):
        report, export = self.run_dir(results=True, marker={"changed": ["repo/mutants/calc/core.py.meta"]})
        for name, text in (("a.py.meta", "[1, 2]"), ("b.py.meta", json.dumps({"exit_code_by_key": [1]}))):
            (export.root / "mutants" / "calc" / name).write_text(text)
        self.assertEqual(self.codes(report, export), {})

    def test_no_code_is_read_when_the_version_changed_while_read(self):
        report, export = self.run_dir(results=True, marker={"changed": ["results/mutmut/mutmut-version.txt"]})
        self.assertEqual(self.codes(report, export), {})
        self.assertTrue(self.codes(*self.run_dir(results=True)))


class MutmutOwnMetaTest(MutmutMetaCase):
    """Only the .meta of the files mutmut mutates are its data: mutmut copies a project's tests into mutants/, with the
    .meta fixtures they keep (this repository's tests/fixtures/mutation/mutmut-meta-partial/)."""

    SOURCES = MUTMUT_META_SOURCES
    COPIED = "mutants/tests/fixtures/mutation/mutmut-meta-partial/%s/meta/calc/core.py.meta"
    # workdirs whose path holds `mutants` as a component or a part of one: meta_dir is all of `<workdir>/mutants/`
    WORKDIRS = ("", "py", "py-mutants", "mutants/py")
    COUNTS = {("Killed", None): 18, ("Survived", None): 10, ("NoCoverage", None): 3, ("Timeout", None): 2,
              ("RuntimeError", None): 2, ("Pending", "signal"): 1}  # the run's own .meta alone (MutmutMetaTest)

    def copied(self, case, prefix=""):
        return "%s%s" % (prefix + "/" if prefix else "", self.COPIED % case)

    def with_copied_fixtures(self, report, export, prefix=""):
        """The run's export with the fixtures a test keeps, as mutmut copied them: a cancel's cut .meta, no JSON, and
        a SIGKILL's, whose codes differ from the run's."""
        for case in ("cancel", "sigkill"):
            target = export.root / self.copied(case, prefix)
            target.parent.mkdir(parents=True)
            shutil.copyfile(MUTMUT_META / case / "meta" / "calc" / "core.py.meta", target)
        return report, export

    def not_known(self, mutation):
        return [n for n in mutation.get("notes", []) if "mutmut's own is not known" in n]

    def test_a_meta_the_tests_keep_under_mutants_is_not_read_as_mutmut_s(self):
        for prefix in self.WORKDIRS:
            with self.subTest(workdir=prefix or "."):
                mutation = self.collect(*self.with_copied_fixtures(
                    *self.run_dir(sources=self.SOURCES, prefix=prefix), prefix=prefix))
                self.assertEqual(self.counts(mutation), self.COUNTS)
                self.assertEqual(mutation["plan_size"], 36)
                clamp = next(m for m in mutation["mutants"] if m["id"] == MutmutMetaReadTest.CLAMP)
                self.assertEqual(clamp["file"], "calc/core.py")
                self.assertNotIn("disagree", mutation["incomplete_reason"])
                self.assertNotIn("cancel", mutation["incomplete_reason"])
                self.assertEqual(self.not_known(mutation), [])

    def test_a_segfault_is_bound_by_the_run_s_own_code_only(self):
        # results.txt's segfault x_clamp__mutmut_1 is SIGSEGV in the run's .meta; a copied fixture's other code for it
        # is no record of the run: the mutant stays bound to its signal
        clamp = MutmutMetaReadTest.CLAMP

        def edit(document):
            MutmutMetaReadTest.without_signals(document)
            document["exit_code_by_key"][clamp] = -11

        for prefix in self.WORKDIRS:
            with self.subTest(workdir=prefix or "."):
                report, export = self.run_dir(results=True, edit=edit, sources=self.SOURCES, prefix=prefix)
                copied = export.root / self.copied("sigkill", prefix)
                copied.parent.mkdir(parents=True)
                copied.write_text(json.dumps({"exit_code_by_key": {clamp: -9}}))
                found = next(m for m in self.collect(report, export)["mutants"] if m["id"] == clamp)
                self.assertEqual((found["status"], found.get("pendingReason")), ("Pending", "signal"))

    def test_a_copy_skipped_or_changed_leaves_the_plan_known_and_an_own_meta_does_not(self):
        own = "repo/mutants/calc/core.py.meta"
        copy = "repo/" + self.COPIED % "cancel"
        for path, plan in ((copy, 36), (own, None)):
            for marker in ({"changed": [path]}, {"skipped": [{"path": path, "reason": "symlink"}], "skipped_total": 1}):
                with self.subTest(path=path, marker=sorted(marker)):
                    report, export = self.with_copied_fixtures(*self.run_dir(sources=self.SOURCES, marker=marker))
                    self.assertEqual(self.collect(report, export)["plan_size"], plan)
        # a marker that counts more skipped files than it names, or a failed export, may have lost any of them
        for marker in ({"skipped": [{"path": copy, "reason": "symlink"}], "skipped_total": 2}, {"failed": "disk"}):
            with self.subTest(marker=sorted(marker)):
                report, export = self.with_copied_fixtures(*self.run_dir(sources=self.SOURCES, marker=marker))
                self.assertIsNone(self.collect(report, export)["plan_size"])

    def test_without_the_list_every_meta_under_mutants_is_read_and_the_run_says_so(self):
        traceback = ('Traceback (most recent call last):\n  File "/w/mutmut_sources.py", line 18, in main\n'
                     "ModuleNotFoundError: No module named 'mutmut.utils'\n\n")
        for sources, errors, why in (
                (None, None, "(the runner recorded no mutmut-sources.json)"),
                (None, traceback, "(the walk of the files mutmut mutates failed (its errors in "
                                  "mutmut-sources-errors.txt))"),
                ({"calc/core.py": 1}, None, "(mutmut-sources.json is not a list of paths)"),
                (["calc/core.py", 1], None, "(mutmut-sources.json is not a list of paths)"),
                ('["calc/__init__.py", "calc/co', None, "(mutmut-sources.json is not whole JSON)")):
            with self.subTest(why=why):
                report, export = self.run_dir(sources=sources)
                if errors:
                    (report / "mutmut-sources-errors.txt").write_text(errors)
                mutation = self.collect(*self.with_copied_fixtures(report, export))
                self.assertIsNone(mutation["plan_size"])
                self.assertIn("cancel/meta/calc/core.py.meta", mutation["incomplete_reason"])
                notes = self.not_known(mutation)
                self.assertEqual(len(notes), 1)
                self.assertIn(why, notes[0])
                self.assertNotIn("Traceback", notes[0])

    def test_the_walk_s_errors_stay_in_their_file(self):
        # the walk's stderr is the project's output: the note names the file, never its text
        report, export = self.run_dir()
        (report / "mutmut-sources-errors.txt").write_text("Traceback ...\nValueError: \x1b[31msecret-ish\n")
        mutation = self.collect(report, export)
        [note] = self.not_known(mutation)
        self.assertIn("(the walk of the files mutmut mutates failed (its errors in mutmut-sources-errors.txt))", note)
        for text in [note, mutation["incomplete_reason"]] + mutation.get("notes", []):
            self.assertNotIn("ValueError", text)
            self.assertNotIn("\x1b", text)

    def test_a_directory_not_read_that_holds_a_meta_of_mutmut_s_leaves_the_plan_unknown(self):
        # format 2 of the export's marker names a directory it did not read with a final `/`
        sources = self.SOURCES + ["other/lib.py"]
        for directory, plan in (("repo/mutants/other/", None), ("repo/mutants/", None),
                                ("repo/mutants/tests/", 36), ("repo/mutants/oth/", 36)):
            with self.subTest(directory=directory):
                marker = {"skipped": [{"path": directory, "reason": "unreadable: Permission denied"}],
                          "skipped_total": 1}
                mutation = self.collect(*self.with_copied_fixtures(*self.run_dir(sources=sources, marker=marker)))
                self.assertEqual(mutation["plan_size"], plan)
                if plan is None:
                    self.assertIn("1 declared file(s) skipped", mutation["incomplete_reason"])

    def test_an_unreadable_entry_of_a_marker_before_format_2_may_be_a_directory(self):
        # a server before format 2 named a directory it could not open as `unreadable`, without the final `/`; any
        # other entry, and an unreadable one of format 2, is a file
        sources = self.SOURCES + ["other/lib.py"]
        for path, reason, form, plan in (("repo/mutants/other", "unreadable: Permission denied", None, None),
                                         ("repo/mutants/other", "unreadable: Permission denied", 1, None),
                                         ("repo/mutants", "unreadable: Permission denied", None, None),
                                         ("repo/mutants/other", "symlink", None, 36),
                                         ("repo/mutants/oth", "unreadable: Permission denied", None, 36),
                                         ("repo/mutants/other", "unreadable: Permission denied", 2, 36)):
            with self.subTest(path=path, reason=reason, format=form):
                marker = {"skipped": [{"path": path, "reason": reason}], "skipped_total": 1}
                if form is not None:
                    marker["format"] = form
                mutation = self.collect(*self.with_copied_fixtures(*self.run_dir(sources=sources, marker=marker)))
                self.assertEqual(mutation["plan_size"], plan)
                if plan is None:
                    self.assertIn("1 declared file(s) skipped", mutation["incomplete_reason"])

    def test_without_the_recorded_meta_dir_it_is_the_declared_export_s(self):
        for prefix in ("py-mutants", "mutants/py"):
            for marker in (None, {"changed": ["results/mutmut/mutmut-meta-dir.txt"]}):
                with self.subTest(workdir=prefix, marker=marker):
                    report, export = self.run_dir(sources=self.SOURCES, prefix=prefix, marker=marker,
                                                  meta_dir=marker is not None)
                    if marker is not None:
                        (report / "mutmut-meta-dir.txt").write_text("elsewhere/mutants/\n")
                    mutation = self.collect(*self.with_copied_fixtures(report, export, prefix=prefix))
                    self.assertEqual(self.counts(mutation), self.COUNTS)
                    self.assertEqual(mutation["plan_size"], 36)
                    self.assertEqual(self.not_known(mutation), [])

    def test_with_no_meta_dir_known_every_meta_is_read_and_the_run_says_so(self):
        report, export = self.run_dir(sources=self.SOURCES, prefix="py-mutants", meta_dir=False)
        export.marker["declared"] = ["repo/**/*.meta"]
        mutation = self.collect(*self.with_copied_fixtures(report, export, prefix="py-mutants"))
        self.assertIsNone(mutation["plan_size"])
        [note] = self.not_known(mutation)
        self.assertIn("where its .meta are under repo/ is not known", note)

    def test_a_list_that_changed_while_read_is_not_known(self):
        report, export = self.run_dir(sources=self.SOURCES, marker={"changed": ["results/mutmut/mutmut-sources.json"]})
        mutation = self.collect(*self.with_copied_fixtures(report, export))
        self.assertIsNone(mutation["plan_size"])
        self.assertTrue([n for n in mutation["notes"] if "mutmut-sources.json changed while it was read" in n])

    def test_an_empty_list_restores_no_mutant_from_the_copies(self):
        report, export = self.run_dir(sources=[])
        for path in sorted((export.root / "mutants" / "calc").iterdir()):
            path.unlink()  # mutmut's own data is gone: only the copies are left
        mutation = self.collect(*self.with_copied_fixtures(report, export))
        self.assertEqual(mutation["mutants"], [])
        self.assertEqual(self.not_known(mutation), [])

    def fragment_run(self, case, version="3.9.0", wrapper=None, isolation=None):
        """The fragment in sh over a `mutmut` launcher whose interpreter imports a fake mutmut `version` from lib/
        (its walk notes in walked.txt that it was imported; with `isolation`, its config gives that process isolation,
        an enum as mutmut's); the launcher's `run` writes what mutmut-sources.json holds when it starts to
        observed.txt. Returns the report directory and the run's directory."""
        from progon import script
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        for name in ("repo", "results/progon", "W", "bin", "lib/mutmut/utils", "lib/mutmut-%s.dist-info" % version):
            (directory / name).mkdir(parents=True)
        (directory / "lib" / ("mutmut-%s.dist-info" % version) / "METADATA").write_text(
            "Metadata-Version: 2.1\nName: mutmut\nVersion: %s\n" % version)
        (directory / "lib" / "mutmut" / "__init__.py").write_text("")
        (directory / "lib" / "mutmut" / "utils" / "__init__.py").write_text("")
        if case != "no walk":
            (directory / "lib" / "mutmut" / "utils" / "file_utils.py").write_text(
                "from pathlib import Path\n"
                "open(%r, 'a').write('walked\\n')\n"
                "def walk_mutatable_files():\n"
                "    yield Path('calc') / 'core.py'\n"
                "    yield Path('calc') / '__init__.py'\n" % str(directory / "walked.txt"))
        if isolation is not None:
            (directory / "lib" / "mutmut" / "configuration.py").write_text(
                "import enum, os\n"
                "class ProcessIsolation(str, enum.Enum):\n"
                "    FORK = 'fork'\n"
                "    FORKSERVER = 'forkserver'\n"
                "class Config:\n"
                "    process_isolation = ProcessIsolation(%r)\n"
                "def config():\n"
                "    if os.path.exists('isolation.cfg'):\n"  # what `prepare` wrote in mutmut's working directory
                "        Config.process_isolation = ProcessIsolation(open('isolation.cfg').read().strip())\n"
                "    return Config\n" % isolation)
        if case == "prepared forkserver":
            (directory / "repo" / "isolation.cfg").write_text("forkserver\n")
        if case == "project module":
            # a module of the project named mutmut, in the working directory: the walk must not import it
            (directory / "repo" / "mutmut.py").write_text("raise SystemExit('the project module was imported')\n")
        folder = directory / ("a dir" if case == "spaced" else "bin")
        folder.mkdir(exist_ok=True)
        python = folder / "py"
        python.write_text('#!/bin/sh\nPYTHONPATH="%s" exec python3 "$@"\n' % (directory / "lib"))
        sources = directory / "results" / "mutmut" / "mutmut-sources.json"
        launcher = ("import os, sys\n"
                    "if sys.argv[1:2] == ['run']:\n"
                    "    found = open(%r).read() if os.path.exists(%r) else 'none'\n"
                    "    open(%r, 'w').write(found)\n" % (str(sources), str(sources), str(directory / "observed.txt")))
        if case == "spaced":
            # distlib's sh trampoline for an interpreter path with a space (as in the version probe's test)
            head = "#!/bin/sh\n" + "'''exec' \"%s\" \"$0\" \"$@\"\n' '''\n" % python
        else:
            head = "#!%s\n" % python
        (directory / "bin" / "mutmut").write_text(head + launcher)
        for path in (python, directory / "bin" / "mutmut"):
            path.chmod(0o755)
        given = {"wrapper": wrapper} if wrapper else {}
        options = MutmutAdapter().validate_options(given, lambda key, msg: self.fail(msg))
        profile = type("P", (), {"options": options, "workdir": ".", "cpu": 1, "memory_mib": 2048})()
        paths = script.Paths(repo=str(directory / "repo"), results=str(directory / "results"),
                             scratch=str(directory / "W"))
        fragment = MutmutAdapter().test_fragment(profile, {"targets": []}, script.test_context(profile, "mutmut", paths))
        text = "\n".join(["set -u", "P=%s" % paths.progon, "W=%s" % paths.scratch,
                          "progon_progress() { cat; }"] + script.PROGON_TOOL + ["cd %s" % paths.repo, fragment])
        env = dict(os.environ, PATH="%s:%s" % (directory / "bin", os.environ.get("PATH", "")), HOME=str(directory))
        subprocess.run(["sh", "-c", text], env=env, capture_output=True, timeout=60)
        return directory / "results" / "mutmut", directory

    @unittest.skipUnless(shutil.which("sh") and shutil.which("python3"), "the fragment runs in sh, with python3")
    def test_the_runner_records_the_files_mutmut_mutates_before_mutmut_runs(self):
        # mutmut run, at its start, finds the list the walk of the launcher's interpreter wrote, also through distlib's
        # trampoline, and with a module of the project named mutmut in the working directory
        for case in ("walk", "spaced", "project module"):
            with self.subTest(case=case):
                report, directory = self.fragment_run(case)
                self.assertEqual(json.loads((directory / "observed.txt").read_text()),
                                 ["calc/__init__.py", "calc/core.py"])
                self.assertEqual((report / "mutmut-meta-dir.txt").read_text(), "mutants/\n")

    @unittest.skipUnless(shutil.which("sh") and shutil.which("python3"), "the fragment runs in sh, with python3")
    def test_no_list_without_a_walk_a_known_version_or_with_a_wrapper(self):
        for case, version, wrapper in (("no walk", "3.9.0", None), ("walk", "3.7.0", None), ("walk", "3.9.0", ["env"])):
            with self.subTest(case=case, version=version, wrapper=wrapper):
                report, directory = self.fragment_run(case, version=version, wrapper=wrapper)
                self.assertFalse((report / "mutmut-sources.json").exists())
                self.assertFalse((report / "mutmut-sources.json.part").exists())
                self.assertFalse((directory / "walked.txt").exists())
                self.assertEqual((report / "mutmut-meta-dir.txt").read_text(), "mutants/\n")
                if case == "no walk":
                    self.assertIn("ModuleNotFoundError", (report / "mutmut-sources-errors.txt").read_text())
                else:
                    self.assertFalse((report / "mutmut-sources-errors.txt").exists())

    @unittest.skipUnless(shutil.which("sh") and shutil.which("python3"), "the fragment runs in sh, with python3")
    def test_the_runner_records_the_process_isolation_mutmut_s_config_gives_after_the_preparation(self):
        # mutmut's own config() in its working directory, after `prepare` (here: the file it wrote), through the
        # launcher's interpreter; a module of the project named mutmut does not take its place
        from progon.adapters.mutmut import ISOLATION_FILE, ISOLATION_ERRORS, run_isolation
        for case, isolation, expected in (("walk", "fork", "fork"), ("prepared forkserver", "fork", "forkserver"),
                                          ("spaced", "forkserver", "forkserver"),
                                          ("project module", "forkserver", "forkserver")):
            with self.subTest(case=case):
                report, _ = self.fragment_run(case, isolation=isolation)
                self.assertEqual((report / ISOLATION_FILE).read_text(), expected + "\n")
                self.assertEqual(run_isolation(report), expected)
        # mutmut without the config (another version) or under a wrapper: not known, and nothing half-written
        for isolation, wrapper in ((None, None), ("forkserver", ["env"])):
            with self.subTest(isolation=isolation, wrapper=wrapper):
                report, _ = self.fragment_run("walk", isolation=isolation, wrapper=wrapper)
                self.assertFalse((report / ISOLATION_FILE).exists())
                self.assertFalse((report / (ISOLATION_FILE + ".part")).exists())
                self.assertIsNone(run_isolation(report))
                self.assertEqual("ModuleNotFoundError" in (report / ISOLATION_ERRORS).read_text() if wrapper is None
                                 else (report / ISOLATION_ERRORS).exists(), wrapper is None)


class MutmutChannelTest(MutmutMetaCase):
    """Only a version progon knows: its .meta are read; another runs as before, with one line."""

    def test_a_whole_run_without_the_channel_says_so_in_one_line(self):
        report, export = self.run_dir(results=True, version="3.7.0")
        channel = "mutmut: no result of a mutant is kept on the way ("  # (the run has no places: their line too)
        notes = [n for n in self.collect(report, export)["notes"] if n.startswith(channel)]
        self.assertEqual(len(notes), 1)
        self.assertTrue(notes[0].startswith(channel + "mutmut 3.7.0 is not a version"))
        enabled, export = self.run_dir(results=True)
        self.assertFalse([n for n in self.collect(enabled, export).get("notes", []) if n.startswith(channel)])

    def test_another_version_leaves_the_counter_and_says_why(self):
        report, export = self.run_dir(version="3.7.0")
        mutation = self.collect(report, export)
        self.assertEqual((mutation["completeness"], mutation["mutants"]), ("none", []))
        self.assertIn("3.7.0", mutation["incomplete_reason"])

    @unittest.skipUnless(shutil.which("sh"), "the fragment runs in sh")
    def test_the_runner_records_the_version_and_its_decision(self):
        from progon import script
        for version, decision in (("3.10.0", "enabled"), ("3.9.0", "enabled"), ("3.8.1", "enabled"),
                                  ("3.7.0", "disabled: mutmut 3.7.0 ")):
            # (the launcher's interpreter answers `version`; options.python would say 3.9.0 every time)
            with self.subTest(version=version):
                directory = Path(tempfile.mkdtemp())
                self.addCleanup(shutil.rmtree, directory)
                for name in ("repo", "results/progon", "W", "bin"):
                    (directory / name).mkdir(parents=True)
                # mutmut's launcher names its interpreter, whose mutmut is the one run; options.python is another
                (directory / "bin" / "py").write_text("#!/bin/sh\nprintf '%s\\n' \"$STUB_VERSION\"\n")
                (directory / "bin" / "other-py").write_text("#!/bin/sh\nprintf '3.9.0\\n'\n")
                (directory / "bin" / "mutmut").write_text("#!%s\nexit 0\n" % (directory / "bin" / "py"))
                for name in ("py", "other-py", "mutmut"):
                    (directory / "bin" / name).chmod(0o755)
                options = MutmutAdapter().validate_options({"python": str(directory / "bin" / "other-py")},
                                                           lambda key, msg: self.fail(msg))
                profile = type("P", (), {"options": options, "workdir": ".", "cpu": 1, "memory_mib": 2048})()
                paths = script.Paths(repo=str(directory / "repo"), results=str(directory / "results"),
                                     scratch=str(directory / "W"))
                fragment = MutmutAdapter().test_fragment(profile, {"targets": []},
                                                         script.test_context(profile, "mutmut", paths))
                text = "\n".join(["set -u", "P=%s" % paths.progon, "W=%s" % paths.scratch,
                                  "progon_progress() { cat; }"] + script.PROGON_TOOL + ["cd %s" % paths.repo, fragment])
                env = dict(os.environ, PATH="%s:%s" % (directory / "bin", os.environ.get("PATH", "")),
                           HOME=str(directory), STUB_VERSION=version)
                subprocess.run(["sh", "-c", text], env=env, capture_output=True, timeout=60)
                report = directory / "results" / "mutmut"
                self.assertEqual((report / "mutmut-version.txt").read_text().strip(), version)
                self.assertTrue((report / "progon-channel.txt").read_text().startswith(decision))

    @unittest.skipUnless(shutil.which("sh") and Path("/usr/bin/env").is_file(), "the fragment runs in sh")
    def test_the_version_is_read_through_distlib_s_sh_trampoline(self):
        # distlib writes `#!/bin/sh` and `'''exec' <python> "$0" "$@"` for a python path with spaces or too long a line
        # (distlib scripts.py, _build_shebang); the interpreter here answers only `-c <probe>`, as a python would
        from progon import script
        forms = {"quoted": "'''exec' \"{py}\" \"$0\" \"$@\"",
                 "env": "'''exec' /usr/bin/env \"{py}\" \"$0\" \"$@\"",
                 "long": "'''exec' {long} \"$0\" \"$@\"",
                 "another": "exec \"{py}\" -m mutmut \"$@\""}
        for form, line in forms.items():
            with self.subTest(form=form):
                directory = Path(tempfile.mkdtemp())
                self.addCleanup(shutil.rmtree, directory)
                for name in ("repo", "results/progon", "W", "bin", "a dir"):
                    (directory / name).mkdir(parents=True)
                python = directory / "a dir" / "py"
                python.write_text('#!/bin/sh\n[ "$1" = -c ] && [ $# -eq 2 ] && case "$2" in *importlib.metadata*) '
                                  "printf '3.9.0\\n' ;; *) exit 1 ;; esac\n")
                long = directory / "bin" / ("p" * 120)
                long.write_text(python.read_text())
                (directory / "bin" / "mutmut").write_text("#!/bin/sh\n%s\n' '''\nexit 0\n" % line.format(
                    py=python, long=long))
                for path in (python, long, directory / "bin" / "mutmut"):
                    path.chmod(0o755)
                options = MutmutAdapter().validate_options({}, lambda key, msg: self.fail(msg))
                profile = type("P", (), {"options": options, "workdir": ".", "cpu": 1, "memory_mib": 2048})()
                paths = script.Paths(repo=str(directory / "repo"), results=str(directory / "results"),
                                     scratch=str(directory / "W"))
                fragment = MutmutAdapter().test_fragment(profile, {"targets": []},
                                                         script.test_context(profile, "mutmut", paths))
                text = "\n".join(["set -u", "P=%s" % paths.progon, "W=%s" % paths.scratch,
                                  "progon_progress() { cat; }"] + script.PROGON_TOOL + ["cd %s" % paths.repo, fragment])
                env = dict(os.environ, PATH="%s:%s" % (directory / "bin", os.environ.get("PATH", "")),
                           HOME=str(directory))
                subprocess.run(["sh", "-c", text], env=env, capture_output=True, timeout=60)
                report = directory / "results" / "mutmut"
                expected = "" if form == "another" else "3.9.0"
                self.assertEqual((report / "mutmut-version.txt").read_text().strip(), expected)
                self.assertEqual((report / "progon-channel.txt").read_text().startswith("enabled"), bool(expected))


@unittest.skipUnless(shutil.which("sh"), "the fragment runs in sh")
class MutmutResultsCommandTest(unittest.TestCase):
    """results.txt is mutmut's only when `mutmut results` succeeded: it prints row by row, with no end mark."""

    RUN = "printf '1/2\\r2/2\\n'"

    def run_fragment(self, results_exit, where="bin", run=RUN):
        """The fragment over a mutmut stand-in in `where` (bin, on the PATH; or .local/bin, pip's --user place, which
        only the fragment puts there); its run (`run`, sh) prints a counter redrawn with a carriage return."""
        from progon import script
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        for name in ("repo", "results/progon", "W", "bin", where):
            (directory / name).mkdir(parents=True, exist_ok=True)
        (directory / where / "mutmut").write_text(textwrap.dedent("""\
            #!/bin/sh
            if [ "$1" = results ]; then
              printf '    calc.core.x_sign__mutmut_1: killed\\n'
              exit "$STUB_RESULTS_EXIT"
            fi
            [ "$1" = run ] || exit 0
            """) + run + "\nexit 0\n")
        (directory / where / "mutmut").chmod(0o755)
        options = MutmutAdapter().validate_options({}, lambda key, msg: self.fail(msg))
        profile = type("P", (), {"options": options, "workdir": ".", "cpu": 1, "memory_mib": 2048})()
        paths = script.Paths(repo=str(directory / "repo"), results=str(directory / "results"),
                             scratch=str(directory / "W"))
        fragment = MutmutAdapter().test_fragment(profile, {"targets": []}, script.test_context(profile, "mutmut", paths))
        text = "\n".join(["set -u", "P=%s" % paths.progon, "W=%s" % paths.scratch, "progon_progress() { cat; }"]
                         + script.PROGON_TOOL + ["cd %s" % paths.repo, fragment])
        env = dict(os.environ, PATH="%s:%s" % (directory / "bin", os.environ.get("PATH", "")), HOME=str(directory),
                   STUB_RESULTS_EXIT=str(results_exit))
        subprocess.run(["sh", "-c", text], env=env, capture_output=True, timeout=60)
        return directory / "results" / "mutmut" / "results.txt"

    def test_a_failed_results_command_leaves_no_results_txt(self):
        self.assertFalse(self.run_fragment(1).exists())
        self.assertEqual(self.run_fragment(0).read_text(), "    calc.core.x_sign__mutmut_1: killed\n")

    def test_a_mutmut_installed_for_the_user_is_found(self):
        self.assertEqual(self.run_fragment(0, where=".local/bin").read_text(),
                         "    calc.core.x_sign__mutmut_1: killed\n")

    def test_each_redraw_of_the_counter_is_a_line_of_the_stream(self):
        stream = self.run_fragment(0).parent / "stream.log"
        self.assertEqual(stream.read_bytes().split(b"\n"), [b"1/2", b"2/2", b""])  # splitlines() would split at \r

    def test_a_redraw_reaches_the_stream_while_mutmut_still_runs(self):
        # one worker: mutmut redraws its counter once per mutant, minutes apart; a redraw held in a buffer (tr's, to a
        # pipe) left the live counter hours behind. The stand-in waits for its own redraw in the stream.
        run = textwrap.dedent("""\
            printf '1/2\\r'
            seen=no
            for i in 1 2 3 4 5 6 7 8 9 10; do
              if grep -q '^1/2$' "$PWD/../results/mutmut/stream.log" 2>/dev/null; then seen=yes; break; fi
              sleep 1
            done
            printf '%s\\n' "$seen" > "$PWD/../seen.txt"
            printf '2/2\\n'
            """)
        report = self.run_fragment(0, run=run).parent
        self.assertEqual((report.parent.parent / "seen.txt").read_text(), "yes\n")


class MutmutTest(unittest.TestCase):
    def test_every_measured_mutant_has_its_file_and_line(self):
        _, _, mutation = MutmutAdapter().collect(FIXTURES / "mutmut", {}, {})
        places = {m["id"]: (m["status"], m["file"], m["location"]["start"]["line"]) for m in mutation["mutants"]}
        self.assertEqual(places, {name: (status, "calc/core.py", line) for name, (status, line) in MUTMUT_PLACES.items()})
        self.assertNotIn("notes", mutation)
        survivor = next(m for m in mutation["mutants"] if m["id"] == "calc.core.x_clamp__mutmut_2")
        self.assertEqual(survivor["replacement"], "if v >= hi:")

    def test_a_mutant_without_a_place_is_said_and_points_at_its_module_file(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        (directory / "results.txt").write_text("    calc.core.x_clamp__mutmut_1: killed\n"
                                               "    calc.core.xǁMeterǁ__init____mutmut_1: killed\n"
                                               "    pkg.x_tools.x_run__mutmut_2: survived\n"
                                               "    pkg.x_tools.xǁCǁm__mutmut_1: timeout\n")
        (directory / "located.json").write_text('{"calc.core.x_clamp__mutmut_1": {"file": "calc/core.py", "line": 2},'
                                                ' "pkg.x_tools.x_run__mutmut_2": {"file": "pkg/x_tools.py", '
                                                '"unlocated": "no diff"}}')
        _, _, mutation = MutmutAdapter().collect(directory, {}, {})
        self.assertEqual([(m["file"], m["location"]["start"]["line"]) for m in mutation["mutants"]],
                         [("calc/core.py", 2), ("calc/core.py", 0), ("pkg/x_tools.py", 0), ("pkg/x_tools.py", 0)])
        self.assertEqual(len(mutation["notes"]), 1)
        self.assertIn("3 measured mutant(s) without a source line", mutation["notes"][0])
        # The helper wrote nothing at all: every measured mutant is said.
        (directory / "located.json").write_text("")
        (directory / "locate-errors.txt").write_text("Traceback (most recent call last):\n")
        _, _, mutation = MutmutAdapter().collect(directory, {}, {})
        self.assertIn("4 measured mutant(s) without a source line", mutation["notes"][0])

    def test_mutants_a_narrowed_run_did_not_select_are_left_out(self):
        # `mutmut run 'calc.core.x_*'` lists the method mutants it did not select as `not checked`.
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        (directory / "results.txt").write_text("    calc.core.x_clamp__mutmut_1: killed\n"
                                               "    calc.core.x_sign__mutmut_1: not checked\n"
                                               "    calc.core.xǁMeterǁover__mutmut_1: not checked\n")
        _, _, narrowed = MutmutAdapter().collect(directory, {}, {"targets": ["calc.core.x_*"]})
        self.assertEqual({m["id"]: m["status"] for m in narrowed["mutants"]},
                         {"calc.core.x_clamp__mutmut_1": "Killed", "calc.core.x_sign__mutmut_1": "Pending"})
        _, _, whole = MutmutAdapter().collect(directory, {}, {"targets": []})
        self.assertEqual(len(whole["mutants"]), 3)

    def workspace(self, fixture="mutmut"):
        """A copy of the sample with mutmut's per-file data of the real run, as mutmut leaves it in `mutants/`."""
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        shutil.copytree(SAMPLES / "python-mutation", directory / "src")
        shutil.copytree(FIXTURES / fixture / "meta", directory / "src" / "mutants")  # `mutants/` is ignored by git
        return directory

    def fake_cli(self, directory, fixture="mutmut"):
        """A `mutmut` command whose `show` prints the real run's diffs and records what it was asked."""
        bin_dir = directory / "bin"
        bin_dir.mkdir()
        (bin_dir / "mutmut").write_text('#!/bin/sh\n[ "$1" = show ] || exit 2\nprintf "%%s\\n" "$2" >> %s\n'
                                        'cat "%s/$2.diff"\n' % (directory / "shown", FIXTURES / fixture / "show"))
        (bin_dir / "mutmut").chmod(0o755)
        return bin_dir

    def fake_module(self, directory, fixture, failing=()):
        """A `mutmut` package with `get_diff_for_mutant` (mutmut 3.8 and 3.9) serving the real run's diffs by
        (path, name); `failing` names raise."""
        package = directory / "lib" / "mutmut" / "mutation"
        package.mkdir(parents=True)
        (directory / "lib" / "mutmut" / "__init__.py").write_text("")
        (package / "__init__.py").write_text("")
        (package / "diff_apply.py").write_text(textwrap.dedent("""\
            import os
            FAILING = %r
            def get_diff_for_mutant(name, source=None, path=None):
                if name in FAILING:
                    raise AssertionError("meta has keys this mutmut does not know")
                file = os.path.join(%r, name + ".diff")
                if str(path) != "calc/core.py" or not os.path.exists(file):
                    raise FileNotFoundError(name)
                with open(file, encoding="utf-8") as handle:
                    return "".join(handle.read().splitlines(True)[1:])  # without `mutmut show`'s heading line
            """ % (tuple(failing), str(FIXTURES / fixture / "show"))))
        return directory / "lib"

    def run_helper(self, directory, results, lib=None, bin_dir=None):
        import json
        helper = Path(__file__).resolve().parent.parent / "progon" / "adapters" / "mutmut_locate.py"
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        if lib:
            env["PYTHONPATH"] = str(lib)
        env["PATH"] = "%s:%s" % (bin_dir, env["PATH"]) if bin_dir else "/nonexistent:" + env["PATH"]
        result = subprocess.run(["python3", str(helper), str(results)], cwd=directory / "src", capture_output=True,
                                text=True, check=False, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout), result.stderr

    def assert_places(self, located, places=None):
        places = places or MUTMUT_PLACES
        self.assertEqual({n: (e.get("file"), e.get("line")) for n, e in located.items()},
                         {n: ("calc/core.py", line) for n, (_, line) in places.items()})

    def test_mutmut_39_places_come_from_its_own_data(self):
        # Lines from the spans mutmut 3.9 keeps; the diff (from `mutmut show`) of every measured mutant gives its
        # hunk, killed ones included, and a survivor's replacement.
        directory = self.workspace()
        located, errors = self.run_helper(directory, FIXTURES / "mutmut" / "results.txt",
                                          bin_dir=self.fake_cli(directory))
        self.assert_places(located)
        self.assertEqual(errors, "")
        self.assertEqual([n for n in MUTMUT_PLACES if "hunk" not in located[n]], [])
        self.assertEqual(located["calc.core.x_sign__mutmut_3"]["hunk"],  # killed
                         {"first": 11, "lines": ["        return 1"], "changed": [True], "new": ["        return 2"]})
        self.assertEqual(located["calc.core.xǁMeterǁover__mutmut_1"]["hunk"],  # a method: the file's indentation
                         {"first": 22, "lines": ["        return value > self.limit"], "changed": [True],
                          "new": ["        return value >= self.limit"]})
        self.assertEqual(located["calc.core.xǁMeterǁover__mutmut_1"]["replacement"], "return value >= self.limit")
        self.assertEqual(located["calc.core.x_scale__mutmut_1"]["replacement"], "return x / factor")
        self.assertEqual(located["calc.core.x_countdown__mutmut_5"]["replacement"], "n = 1")
        # killed: a hunk and no replacement (3.9 has its span; the summary field stays as it was)
        self.assertNotIn("replacement", located["calc.core.x_sign__mutmut_3"])
        self.assertEqual(located["calc.core.x_scale__mutmut_1"]["source"], "return x * factor")

    def test_an_undetected_or_timed_out_mutant_keeps_its_whole_diff_from_both_sources(self):
        # mutants/ does not outlive the run: the diff mutmut gives (its `mutmut show`, its own function in 3.8) is
        # kept from its `--- ` line for a survived, untested or timed-out mutant; a killed one keeps none
        for fixture, kwargs in (("mutmut", {"bin_dir": True}), ("mutmut-3.8.1", {"lib": True})):
            with self.subTest(fixture):
                directory = self.workspace(fixture)
                located, _ = self.run_helper(
                    directory, FIXTURES / fixture / "results.txt",
                    lib=self.fake_module(directory, fixture) if kwargs.get("lib") else None,
                    bin_dir=self.fake_cli(directory) if kwargs.get("bin_dir") else None)
                for name in ("calc.core.x_scale__mutmut_1", "calc.core.x_clamp__mutmut_1",
                             "calc.core.x_countdown__mutmut_5"):  # no tests, survived, timeout
                    shown = (FIXTURES / fixture / "show" / (name + ".diff")).read_text().splitlines(True)
                    self.assertEqual(located[name]["diff"], "".join(shown[1:]))  # without `# <name>: <status>`
                self.assertNotIn("diff", located["calc.core.x_sign__mutmut_3"])  # killed

    def test_a_long_diff_is_kept_whole_up_to_show_json(self):
        # a diff of 1000 lines whose one edit of its own is past them: the run on the VM, its collect, the saved
        # run, `progon show <run> --survived --json` and --timeouts --json all have it
        from tests.test_cli import Config, mutation_run
        from progon.cli import cmd_show
        directory = self.workspace()
        survivor, timeout = "calc.core.x_clamp__mutmut_2", "calc.core.x_countdown__mutmut_5"
        long = "--- calc/core.py\n+++ calc/core.py\n@@ -1,501 +1,501 @@\n" + "".join(
            "-    v%d = %d\n+    v%d = %d\n" % (i, i, i, i + 1) for i in range(500)) + "-    tail\u2028x\n+    TAIL EDIT\n"
        (directory / "long.diff").write_text("# heading: survived\n" + long, encoding="utf-8")  # U+2028 in a line
        bin_dir = self.fake_cli(directory)
        (bin_dir / "mutmut").write_text(
            '#!/bin/sh\n[ "$1" = show ] || exit 2\n'
            'case "$2" in %s|%s) cat "%s" ;; *) cat "%s/$2.diff" ;; esac\n'
            % (survivor, timeout, directory / "long.diff", FIXTURES / "mutmut" / "show"))
        from progon.summary import diff_changes
        self.assertEqual(diff_changes(long)[-2:], ["-    tail\u2028x", "+    TAIL EDIT"])  # a hunk's own lines
        located, _ = self.run_helper(directory, FIXTURES / "mutmut" / "results.txt", bin_dir=bin_dir)
        self.assertEqual(located[survivor]["diff"], long)
        report = directory / "results" / "mutmut"
        report.mkdir(parents=True)
        shutil.copyfile(FIXTURES / "mutmut" / "results.txt", report / "results.txt")
        (report / "located.json").write_text(json.dumps(located))
        _, _, mutation = MutmutAdapter().collect(report, {}, {})
        (directory / "home").mkdir()
        config = Config(directory / "home")
        mutation_run(config, "demo-mutation-1", mutation)
        for view, name in (("--survived", survivor), ("--timeouts", timeout)):
            with self.subTest(view):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(cmd_show(config, ["demo-mutation-1", view, "--json"]), 0)
                [shown] = [m for m in json.loads(out.getvalue())["mutants"] if m["id"] == name]
                self.assertEqual(shown["diff"], long)
                self.assertNotIn("diffLinesCut", shown)

    def test_every_survivor_and_killed_of_38_and_39_has_a_fingerprint_with_its_function(self):
        # SC-006: the re-shot located.json of each version, over the sample the runs mutated
        from progon.adapters import place
        meter = [{"kind": "class", "header": ["Meter"], "branch": "body"}]
        for fixture in ("mutmut", "mutmut-3.8.1"):
            with self.subTest(fixture):
                adapter = MutmutAdapter()
                _, _, mutation = adapter.collect(FIXTURES / fixture, {}, {})
                adapter.fingerprint(mutation, place.Snapshot(str(SAMPLES / "python-mutation")))
                measured = [m for m in mutation["mutants"] if m["status"] in ("Survived", "Killed")]
                self.assertEqual(len(measured), 31)
                self.assertEqual([m["id"] for m in measured if "fingerprint" not in m], [])
                self.assertEqual({m["fingerprint"]["area"]["kind"] for m in measured}, {"function"})
                by_id = {m["id"]: m["fingerprint"] for m in measured}
                over = by_id["calc.core.xǁMeterǁover__mutmut_1"]
                self.assertEqual((over["area"]["path"], over["fragment"], over["replacement"]),
                                 (meter, "        return value > self.limit", "        return value >= self.limit"))
                self.assertEqual(by_id["calc.core.xǁMeterǁ__init____mutmut_1"]["area"]["path"], meter)
                clamp = by_id["calc.core.x_clamp__mutmut_2"]
                self.assertEqual((clamp["area"]["path"], clamp["fragment"], clamp["position"]),
                                 ([], "    if v > hi:", {"line": 3, "whole_lines": True}))
                # the tool's scope: mutmut's own name of the function
                self.assertEqual((over["scope"], clamp["scope"]), ("calc.core.xǁMeterǁover", "calc.core.x_clamp"))

    def test_mutmut_38_places_come_from_its_diffs(self):
        # mutmut 3.8 keeps no spans: every line from the diff, through its own function in one process.
        directory = self.workspace("mutmut-3.8.1")
        located, errors = self.run_helper(directory, FIXTURES / "mutmut-3.8.1" / "results.txt",
                                          lib=self.fake_module(directory, "mutmut-3.8.1"))
        self.assert_places(located)
        self.assertEqual(errors, "")

    def test_the_summarys_replacement_stays_where_it_was(self):
        # INV-8: mutmut 3.8.1 keeps no spans, so every measured mutant had its replacement from its diff, a killed one
        # too, and keeps it; with 3.9.0's spans only the statuses the summary shows have one, as before.
        directory = self.workspace("mutmut-3.8.1")
        located, _ = self.run_helper(directory, FIXTURES / "mutmut-3.8.1" / "results.txt",
                                     lib=self.fake_module(directory, "mutmut-3.8.1"))
        self.assertEqual(located["calc.core.x_sign__mutmut_3"]["replacement"], "return 2")
        for fixture, name, replacement in (("mutmut-3.8.1", "calc.core.x_sign__mutmut_3", "return 2"),
                                           ("mutmut", "calc.core.x_sign__mutmut_3", None),
                                           ("mutmut", "calc.core.xǁMeterǁover__mutmut_1",
                                            "return value >= self.limit")):
            with self.subTest(fixture=fixture, name=name):
                _, _, mutation = MutmutAdapter().collect(FIXTURES / fixture, {}, {})
                [mutant] = [m for m in mutation["mutants"] if m["id"] == name]
                self.assertEqual(mutant.get("replacement"), replacement)

    def test_a_diff_mutmuts_function_cannot_give_comes_from_mutmut_show(self):
        directory = self.workspace("mutmut-3.8.1")
        failing = ("calc.core.x_scale__mutmut_1", "calc.core.x_cap_twice__mutmut_8")
        located, errors = self.run_helper(directory, FIXTURES / "mutmut-3.8.1" / "results.txt",
                                          lib=self.fake_module(directory, "mutmut-3.8.1", failing),
                                          bin_dir=self.fake_cli(directory, "mutmut-3.8.1"))
        self.assert_places(located)
        self.assertEqual(sorted((directory / "shown").read_text().split()), sorted(failing))
        # Without `mutmut show` either, those two say why and keep their file; the others keep their lines.
        directory = self.workspace("mutmut-3.8.1")
        located, errors = self.run_helper(directory, FIXTURES / "mutmut-3.8.1" / "results.txt",
                                          lib=self.fake_module(directory, "mutmut-3.8.1", failing))
        for name in failing:
            self.assertEqual(located[name]["file"], "calc/core.py")
            self.assertNotIn("line", located[name])
            self.assertIn(name, errors)
        self.assert_places({n: e for n, e in located.items() if n not in failing},
                           {n: p for n, p in MUTMUT_PLACES.items() if n not in failing})

    def hunk_from(self, name, diff):
        """What the helper makes of `diff`, the one diff of the killed mutant `name` (mutmut 3.8.1's data, no span),
        and the fingerprint the adapter's hook makes of that over the sample."""
        from progon.adapters import place
        directory = self.workspace("mutmut-3.8.1")
        show = directory / "show"
        show.mkdir()
        (show / (name + ".diff")).write_text(diff)
        bin_dir = directory / "bin"
        bin_dir.mkdir()
        (bin_dir / "mutmut").write_text('#!/bin/sh\n[ "$1" = show ] || exit 2\ncat "%s/$2.diff"\n' % show)
        (bin_dir / "mutmut").chmod(0o755)
        (directory / "results.txt").write_text("    %s: killed\n" % name)
        located, _ = self.run_helper(directory, directory / "results.txt", bin_dir=bin_dir)
        report = directory / "report"
        report.mkdir()
        (report / "results.txt").write_text("    %s: killed\n" % name)
        (report / "located.json").write_text(json.dumps(located))
        adapter = MutmutAdapter()
        _, _, mutation = adapter.collect(report, {}, {})
        adapter.fingerprint(mutation, place.Snapshot(str(directory / "src")))
        return located[name], mutation["mutants"][0].get("fingerprint")

    def test_mutmut_edges_of_a_hunk(self):
        name = "calc.core.x_cap_twice__mutmut_5"  # cap_twice starts at line 41: hunk line 1 is the file's 41
        with self.subTest("a removed line: an empty replacement"):
            entry, found = self.hunk_from(name, "--- calc/core.py\n+++ calc/core.py\n@@ -3,3 +3,2 @@\n"
                                                "         v = 10\n-    v = v + 1\n     if v > 10:\n")
            self.assertEqual(entry["hunk"], {"first": 44, "lines": ["    v = v + 1"], "changed": [True], "new": []})
            self.assertEqual((found["fragment"], found["replacement"], found["gaps"]), ("    v = v + 1", "", []))
        with self.subTest("two changed lines with an unchanged one between: the whole stretch, its gap marked"):
            entry, found = self.hunk_from(name, "--- calc/core.py\n+++ calc/core.py\n@@ -2,3 +2,3 @@\n"
                                                "-    if v > 10:\n+    if v >= 10:\n         v = 10\n"
                                                "-    v = v + 1\n+    v = v + 2\n")
            self.assertEqual(entry["hunk"]["changed"], [True, False, True])
            self.assertEqual(found["fragment"], "    if v > 10:\n        v = 10\n    v = v + 1")
            self.assertEqual(found["replacement"], "    if v >= 10:\n        v = 10\n    v = v + 2")
            self.assertEqual((found["gaps"], found["position"]), ([1], {"line": 1, "whole_lines": True}))
        with self.subTest("an empty line in place of a line: not told from its removal, no fingerprint"):
            entry, found = self.hunk_from(name, "--- calc/core.py\n+++ calc/core.py\n@@ -3,3 +3,3 @@\n"
                                                "         v = 10\n-    v = v + 1\n+\n     if v > 10:\n")
            self.assertEqual(entry["hunk"]["new"], [""])
            self.assertIsNone(found)
        with self.subTest("two hunks: no hunk, no fingerprint"):
            entry, found = self.hunk_from(name, "--- calc/core.py\n+++ calc/core.py\n@@ -2,1 +2,1 @@\n"
                                                "-    if v > 10:\n+    if v >= 10:\n@@ -4,1 +4,1 @@\n"
                                                "-    v = v + 1\n+    v = v + 2\n")
            self.assertEqual((entry.get("hunk"), entry["unhunked"], found), (None, "the diff has 2 hunks", None))
        with self.subTest("lines added apart from the removed ones: no hunk, no fingerprint"):
            entry, found = self.hunk_from(name, "--- calc/core.py\n+++ calc/core.py\n@@ -2,3 +2,4 @@\n"
                                                "+    w = 0\n     if v > 10:\n-        v = 10\n+        v = 11\n"
                                                "     v = v + 1\n")
            self.assertIsNone(entry.get("hunk"))
            self.assertIsNone(found)

    def test_a_hunk_in_another_definition_than_the_name_means_has_no_fingerprint(self):
        from progon.adapters import place
        over = {"first": 22, "lines": ["        return value > self.limit"], "changed": [True],
                "new": ["        return value >= self.limit"]}
        sign = {"first": 11, "lines": ["        return 1"], "changed": [True], "new": ["        return 2"]}
        cases = [("calc.core.xǁMeterǁover__mutmut_1", over, True), ("calc.core.xǁOtherǁover__mutmut_1", over, False),
                 ("calc.core.x_over__mutmut_1", over, False), ("calc.core.xǁMeterǁunder__mutmut_1", over, False),
                 ("calc.core.x_sign__mutmut_3", sign, True), ("calc.core.x_clamp__mutmut_3", sign, False),
                 ("calc.core.xǁMeterǁsign__mutmut_1", sign, False)]
        for name, hunk, fingerprinted in cases:
            with self.subTest(name):
                mutation = {"mutants": [{"id": name, "file": "calc/core.py", "mutatorName": "mutmut",
                                         "_place": {"hunk": hunk}}]}
                MutmutAdapter().fingerprint(mutation, place.Snapshot(str(SAMPLES / "python-mutation")))
                self.assertEqual("fingerprint" in mutation["mutants"][0], fingerprinted)
        # in one mutation each mutant without a fingerprint leaves the ones after it as they are (no hunk, lines that
        # are not the snapshot's, another definition, an empty line in place of one); the mutator is the mutant's
        mutants = [("calc.core.x_sign__mutmut_1", {}),
                   ("calc.core.x_sign__mutmut_2", {"hunk": dict(sign, lines=["        return 9"])}),
                   ("calc.core.x_clamp__mutmut_3", {"hunk": sign}),
                   ("calc.core.x_sign__mutmut_4", {"hunk": dict(sign, new=[""])}),
                   # hunks not of the helper's form (mutmut_locate.py): no lines, lines or new not text, changed
                   # empty, of another length, not bools or not changed at an end, no new
                   ("calc.core.x_sign__mutmut_5", {"hunk": dict(sign, lines=[])}),
                   ("calc.core.x_sign__mutmut_6", {"hunk": dict(sign, lines=[1])}),
                   ("calc.core.x_sign__mutmut_7", {"hunk": dict(sign, changed=[])}),
                   ("calc.core.x_sign__mutmut_8", {"hunk": dict(sign, changed=[True, True])}),
                   ("calc.core.x_sign__mutmut_9", {"hunk": dict(sign, changed=[1])}),
                   ("calc.core.x_sign__mutmut_10", {"hunk": dict(sign, changed=[False])}),
                   ("calc.core.x_sign__mutmut_11", {"hunk": dict(sign, new=[2])}),
                   ("calc.core.x_sign__mutmut_12", {"hunk": {k: v for k, v in sign.items() if k != "new"}}),
                   ("calc.core.x_sign__mutmut_3", {"hunk": sign})]
        mutation = {"mutants": [{"id": name, "file": "calc/core.py", "mutatorName": "mutmut", "_place": found}
                                for name, found in mutants]}
        MutmutAdapter().fingerprint(mutation, place.Snapshot(str(SAMPLES / "python-mutation")))
        self.assertEqual([m["id"] for m in mutation["mutants"] if "fingerprint" in m], ["calc.core.x_sign__mutmut_3"])
        self.assertEqual(mutation["mutants"][-1]["fingerprint"]["mutator"], "mutmut")
        # a hunk of the file's first line; a method of a class with a base; a hunk outside every function: none
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        (root / "calc").mkdir()
        (root / "calc" / "core.py").write_text("def f(x=1):\n    return x\n\n\nclass Box(Base):\n    def put(self, v):\n"
                                               "        return v + 1\n\n\nLIMIT = 3\n")
        for name, first, line, new, fingerprinted in (
                ("calc.core.x_f__mutmut_1", 1, "def f(x=1):", "def f(x=2):", True),
                ("calc.core.xǁBoxǁput__mutmut_1", 7, "        return v + 1", "        return v - 1", True),
                ("calc.core.x_f__mutmut_2", 10, "LIMIT = 3", "LIMIT = 4", False),
                ("calc.core.x_f__mutmut_3", True, "def f(x=1):", "def f(x=2):", False)):  # a first line not a number
            with self.subTest(name):
                mutation = {"mutants": [{"id": name, "file": "calc/core.py", "mutatorName": "mutmut", "_place": {
                    "hunk": {"first": first, "lines": [line], "changed": [True], "new": [new]}}}]}
                MutmutAdapter().fingerprint(mutation, place.Snapshot(str(root)))
                self.assertEqual("fingerprint" in mutation["mutants"][0], fingerprinted)

    def test_not_checked_mutants_are_left_out_quietly(self):
        directory = self.workspace()
        results = directory / "results.txt"
        results.write_text("    calc.core.x_sign__mutmut_3: killed\n    calc.core.x_sign__mutmut_1: not checked\n"
                           "    calc.core.x_countdown__mutmut_5: timeout\n    calc.core.x_scale__mutmut_2: no tests\n")
        located, errors = self.run_helper(directory, results, bin_dir=self.fake_cli(directory))
        self.assertEqual({n: e["line"] for n, e in located.items()}, {
            "calc.core.x_sign__mutmut_3": 11, "calc.core.x_countdown__mutmut_5": 36, "calc.core.x_scale__mutmut_2": 30})
        self.assertEqual(errors, "")

    def test_mutants_of_two_files_each_get_their_own_file_and_line(self):
        import json
        directory = self.workspace("mutmut-3.8.1")
        src = directory / "src"
        shutil.copyfile(src / "calc" / "core.py", src / "calc" / "twin.py")
        (src / "mutants" / "calc" / "twin.py.meta").write_text(json.dumps({"exit_code_by_key": {
            "calc.twin.x_sign__mutmut_3": 1, "calc.twin.x_countdown__mutmut_5": 36}}))
        shows = directory / "shows"
        shutil.copytree(FIXTURES / "mutmut-3.8.1" / "show", shows)
        for twin, core in (("calc.twin.x_sign__mutmut_3", "calc.core.x_sign__mutmut_3"),
                           ("calc.twin.x_countdown__mutmut_5", "calc.core.x_countdown__mutmut_5")):
            (shows / (twin + ".diff")).write_text((shows / (core + ".diff")).read_text().replace("calc/core.py",
                                                                                                "calc/twin.py"))
        results = directory / "results.txt"
        results.write_text((FIXTURES / "mutmut-3.8.1" / "results.txt").read_text()
                           + "    calc.twin.x_sign__mutmut_3: killed\n    calc.twin.x_countdown__mutmut_5: timeout\n")
        lib = self.fake_module(directory, "mutmut-3.8.1", failing=("calc.twin.x_countdown__mutmut_5",))
        diff_apply = lib / "mutmut" / "mutation" / "diff_apply.py"
        diff_apply.write_text(diff_apply.read_text().replace(str(FIXTURES / "mutmut-3.8.1" / "show"), str(shows))
                              .replace('if str(path) != "calc/core.py" or', 'if not name.startswith(str(path)[:-3]'
                                                                        '.replace("/", ".") + ".") or'))
        located, errors = self.run_helper(directory, results, lib=lib)
        self.assertEqual((located["calc.twin.x_sign__mutmut_3"]["file"], located["calc.twin.x_sign__mutmut_3"]["line"]),
                         ("calc/twin.py", 11))
        twin = located["calc.twin.x_countdown__mutmut_5"]  # its diff failed and there is no `mutmut show` either
        self.assertEqual((twin["file"], "line" in twin, twin["unlocated"].startswith("mutmut show")),
                         ("calc/twin.py", False, True))
        self.assert_places({n: e for n, e in located.items() if n.startswith("calc.core.")})

    def test_the_hunk_is_matched_at_its_offset_never_at_the_first_equal_place(self):
        from progon.adapters.mutmut_locate import line_from_diff, parse
        import ast
        block = ["    a += 1", "    b += 2", "    c += 3", "    d += 4", "    e += 5", "    g += 6", "    h += 7"]
        source = ["", "", "", "", "def f(a, b, c, d, e, g, h):"] + block + block + ["    return d"]
        # mutmut's diff of the function as it strips it: line 1 is `def`; d += 4 of the second block is its line 12.
        diff = "\n".join(["--- calc/core.py", "+++ calc/core.py", "@@ -9,7 +9,7 @@"]
                         + [" " + line[4:] for line in block[:3]] + ["-d += 4", "+d += 5"]
                         + [" " + line[4:] for line in block[4:]])
        _, hunks = parse(diff)
        tree = ast.parse("\n".join(source) + "\n")
        self.assertEqual(line_from_diff("calc.core.x_f__mutmut_1", hunks, source, tree), 16)
        # The same function twice, byte for byte: no line, with the reason, rather than the first.
        twice = source + ["", ""] + source[4:]
        reason = line_from_diff("calc.core.x_f__mutmut_1", hunks, twice, ast.parse("\n".join(twice) + "\n"))
        self.assertIsInstance(reason, str)
        self.assertIn("more than one", reason)

    def test_the_line_is_found_in_the_right_definition(self):
        # mutmut 3.8 diffs over the sample with another class with the same `__init__` above it: the line is the one
        # of the definition the mutant's name means (Meter's, not Gauge's; `twice`'s body, not its @overload
        # declarations; the second of two equal blocks; the nested function under a comment).
        directory = self.workspace("mutmut-3.8.1")
        core = directory / "src" / "calc" / "core.py"
        core.write_text("class Gauge:\n    def __init__(self, limit):\n        self.limit = limit\n\n\n"
                        + core.read_text())
        located, errors = self.run_helper(directory, FIXTURES / "mutmut-3.8.1" / "results.txt",
                                          lib=self.fake_module(directory, "mutmut-3.8.1"))
        self.assertEqual(located["calc.core.xǁMeterǁ__init____mutmut_1"]["line"], 24)
        self.assertEqual(located["calc.core.x_cap_twice__mutmut_8"]["line"], 50)
        self.assertEqual(located["calc.core.x_twice__mutmut_1"]["line"], 67)
        self.assertEqual(located["calc.core.x_scale__mutmut_1"]["line"], 33)


@unittest.skipUnless(shutil.which("awk"), "awk is not installed in this environment")
class MutationProgressTest(unittest.TestCase):
    @unittest.skipUnless(Path("/dev/full").exists(), "/dev/full is unavailable")
    def test_a_failed_console_write_does_not_stop_the_mutation_tool(self):
        from types import SimpleNamespace
        from progon.adapters.mutation import tool_pipeline
        from progon.script import PROGON_TOOL

        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            (directory / "source.log").write_bytes(b"tool output\n" * 100000)
            ctx = SimpleNamespace(exit_file=str(directory / "tool.exit"))
            command = ["sh", "-ec", "cat source.log; printf done > tool-report"]
            runner = "\n".join(["set -u", "P=%s" % root, "W=%s" % root] + PROGON_TOOL
                               + _progress_function(GomutantsAdapter())
                               + [tool_pipeline(command, ctx, "/dev/full")])
            result = subprocess.run(["sh", "-c", runner], cwd=root, capture_output=True, timeout=30)
            self.assertEqual((directory / "tool-report").read_text(), "done")
            self.assertEqual(Path(ctx.exit_file).read_text().strip(), "0")
            self.assertEqual(len(result.stderr.splitlines()), 1)

    def run_filter(self, adapter, data):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        script = "\n".join(["set -u", "P=%s" % directory, "W=%s" % directory]
                           + _progress_function(adapter) + ["progon_progress"])
        result = subprocess.run(["sh", "-c", script], input=data, capture_output=True, check=True)
        self.assertEqual(result.stdout, data)
        return (directory / "mutants.tsv").read_text()

    def test_gomutants_file_is_the_full_path_of_the_id_when_the_key_is_cut(self):
        import json
        import tempfile
        document = json.loads((FIXTURES / "gomutants" / "mutation.json").read_text())
        entry = document["files"].pop("calc.go")
        for mutant in entry["mutants"]:
            mutant["id"] = "internal/authz/" + mutant["id"].split("/", 1)[1]
        document["files"] = {"z/calc.go": entry}  # the shared prefix "internal/auth" cut from the key
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "mutation.json").write_text(json.dumps(document))
            _, _, mutation = GomutantsAdapter().collect(directory, {}, {})
        self.assertEqual({m["file"] for m in mutation["mutants"]}, {"internal/authz/calc.go"})

    def test_gomutants_counts_lived_results(self):
        data = (FIXTURES / "gomutants" / "stream.log").read_bytes()
        _, _, mutation = GomutantsAdapter().collect(FIXTURES / "gomutants", {}, {})
        tested = sum(1 for m in mutation["mutants"] if m["status"] != "NoCoverage")
        survived = sum(1 for m in mutation["mutants"] if m["status"] == "Survived")
        self.assertEqual(self.run_filter(GomutantsAdapter(), data), "%d\t%d\t%d\n" % (tested, tested, survived))

    def test_gomutants_survivors_are_listed_while_running(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        script = "\n".join(["set -u", "P=%s" % directory, "W=%s" % directory]
                           + _progress_function(GomutantsAdapter()) + ["progon_progress"])
        subprocess.run(["sh", "-c", script], input=(FIXTURES / "gomutants" / "stream.log").read_bytes(),
                       capture_output=True, check=True)
        rows = [l.split("\t") for l in (directory / "survivors.tsv").read_text().splitlines()]
        _, _, mutation = GomutantsAdapter().collect(FIXTURES / "gomutants", {}, {})
        self.assertEqual(len(rows), sum(1 for m in mutation["mutants"] if m["status"] == "Survived"))
        self.assertIn(["calc.go", "5", "", "< \u2192 <="], rows)

    def test_stryker_js_progress_line(self):
        data = (FIXTURES / "stryker-js" / "progress-append-only.log").read_bytes()
        last = data.decode().strip().splitlines()[-1]
        self.assertIn("133/134 tested (18 survived", last)
        self.assertEqual(self.run_filter(StrykerJsAdapter(), data), "133\t134\t18\n")

    def test_mutmut_counter(self):
        data = (FIXTURES / "mutmut" / "stream.log").read_bytes()
        self.assertEqual(self.run_filter(MutmutAdapter(), data), "36\t36\t13\n")

    def test_a_counter_write_that_fails_keeps_the_counter_written_before(self):
        # (progon-271) on a full disk the counter was rewritten in place: truncated, then its write failed, and the
        # run kept no counter at all. A write that fails is made here by a file size limit of 0 (SIGXFSZ ignored, so
        # the write returns EFBIG): truncating and renaming still work, writing any byte to a file does not.
        import resource

        def limited():
            signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
            resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
        for adapter, fixture in ((GomutantsAdapter(), "gomutants/stream.log"),
                                 (StrykerJsAdapter(), "stryker-js/progress-append-only.log"),
                                 (MutmutAdapter(), "mutmut/stream.log")):
            with self.subTest(adapter=adapter.name):
                directory = Path(tempfile.mkdtemp())
                self.addCleanup(shutil.rmtree, directory)
                (directory / "mutants.tsv").write_text("3\t36\t1\n")  # what the run counted before the disk filled
                data = (FIXTURES / fixture).read_bytes()
                program = directory / "progress.awk"
                program.write_text(adapter.progress_awk())  # as the runner writes it, before the limit
                result = subprocess.run(["awk", "-v", "P=%s" % directory, "-v", "SUFFIX=", "-f", str(program)],
                                        input=data, capture_output=True, preexec_fn=limited)
                self.assertEqual(result.stdout, data)  # the tool's output goes on, whole
                self.assertEqual((directory / "mutants.tsv").read_text(), "3\t36\t1\n")

    def test_a_survivor_write_that_fails_half_way_leaves_no_torn_row(self):
        # (progon-271) an append that stopped half-way on a full disk left a row without its end, and the next
        # survivor, written once there was room again, joined it. A file size limit just above the rows written
        # before lets the next row's write start and fail; a filter started on that file (no limit: space came
        # back) writes the next survivor after the whole rows only.
        import resource
        rows = "calc.go\t5\t\t< → <=\n"
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        (directory / "survivors.tsv").write_text(rows)
        program = directory / "progress.awk"
        program.write_text(GomutantsAdapter().progress_awk())
        limit = len(rows.encode()) + 5

        def limited():
            signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
            resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
        run = ["awk", "-v", "P=%s" % directory, "-v", "SUFFIX=", "-f", str(program)]
        first = "  [1/3] LIVED calc.go:9:7 > → >= (3ms)\n"
        result = subprocess.run(run, input=first, capture_output=True, text=True, preexec_fn=limited)
        self.assertEqual((result.returncode, result.stdout), (0, first))
        self.assertTrue((directory / "survivors.tsv").read_text().startswith(rows))
        self.assertFalse((directory / "survivors.tsv.tmp").exists())  # the failed copy is not left on the disk
        rest = "  [2/3] KILLED calc.go:10:1 + → - (3ms)\n  [3/3] LIVED calc.go:12:3 + → - (3ms)\n"
        result = subprocess.run(run, input=rest, capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stdout), (0, rest))
        self.assertEqual((directory / "survivors.tsv").read_text(), rows + "calc.go\t12\t\t+ → -\n")
        self.assertEqual((directory / "mutants.tsv").read_text(), "3\t3\t1\n")

    def test_a_survivor_longer_than_awk_s_buffer_and_a_fresh_run_go_through(self):
        # mawk's sprintf stops the filter past 8 KiB (and the tool's pipe with it); the change is cut in the
        # preview, the console keeps it whole. A first run has no survivors.tsv yet: nothing on stderr for it
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        program = directory / "progress.awk"
        program.write_text(GomutantsAdapter().progress_awk())
        long = '"' + "x" * 9000 + '"'
        stream = "  [1/2] LIVED big.go:3:9 %s → \"\" (5ms)\n  [2/2] KILLED big.go:4:1 + → - (3ms)\n" % long
        result = subprocess.run(["awk", "-v", "P=%s" % directory, "-v", "SUFFIX=", "-f", str(program)],
                                input=stream, capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, stream, ""))
        self.assertEqual((directory / "mutants.tsv").read_text(), "2\t2\t1\n")
        row = (directory / "survivors.tsv").read_text()
        self.assertTrue(row.startswith('big.go\t3\t\t"xxx') and row.endswith("...\n"), row[:40])
        self.assertEqual(len(row), len('big.go\t3\t\t') + 1000 + 1)
        # never cut inside a character of several bytes (mawk counts bytes, gawk in a UTF-8 locale characters: the
        # change is past the preview's length either way)
        (directory / "survivors.tsv").unlink()
        wide = "xx" + "\u754c" * 1200
        stream = "  [1/1] LIVED wide.go:3:9 %s → \"\" (5ms)\n" % wide
        result = subprocess.run(["awk", "-v", "P=%s" % directory, "-v", "SUFFIX=", "-f", str(program)],
                                input=stream, capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stdout), (0, stream))
        row = (directory / "survivors.tsv").read_bytes().decode("utf-8")  # strict: a cut character fails here
        self.assertTrue(row.startswith("wide.go\t3\t\txx") and row.endswith("...\n"), row[:40])

    def test_stryker_net_log_monitor(self):
        program = Path(__file__).resolve().parent.parent / "progon" / "adapters" / "stryker_net_progress.awk"
        # Each log announces 16 mutants to test; on VSTest its 8 finished test runs cover two mutants each, the MTP
        # runner tests one mutant per run.
        for fixture in ("stryker-net", "stryker-net-mtp"):
            with self.subTest(fixture):
                result = subprocess.run(["awk", "-f", str(program), str(FIXTURES / fixture / "stryker" / "logs" / "log.txt")],
                                        capture_output=True, text=True, check=True)
                self.assertEqual(result.stdout, "16\t16\t\n")

    def test_stryker_net_log_monitor_counts_a_retested_mutant_once(self):
        program = Path(__file__).resolve().parent.parent / "progon" / "adapters" / "stryker_net_progress.awk"
        log = ("[10:00:00 INF] 3 total mutants will be tested\n"
               '[10:00:01 DBG] Test run for "1: Equality mutation, 2: Equality mutation" is "failed"\n'
               '[10:00:02 DBG] Test run for "2: Equality mutation, 3: Block mutation" is "success"\n'
               '[10:00:03 DBG] Test run for "1: Equality mutation" is "failed"\n')
        result = subprocess.run(["awk", "-f", str(program)], input=log, capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout, "3\t3\t\n")


# A mutation tool for the fragments below: `results` (mutmut's second command) succeeds; otherwise it dies of SIGKILL
# with STUB_MODE=signal, else exits 3.
TOOL_STUB = """#!/bin/sh
[ "${1:-}" = results ] && exit 0
if [ "${STUB_MODE:-}" = signal ]; then kill -KILL $$; fi
exit 3
"""


@unittest.skipUnless(shutil.which("sh") and os.path.isdir("/proc/self"), "the fragments run in sh, the status is "
                     "read from /proc")
class ToolPipelineTest(unittest.TestCase):
    """gomutants, StrykerJS, Stryker.NET and mutmut start their tool alike: the status of its process, through the
    runner's progon_tool, says a signal ended it or what it exited with."""

    def run_fragment(self, adapter, raw_options, mode):
        from progon import script
        from progon.adapters import gomutants
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        for name in ("repo", "results/progon", "W", "home", "bin"):
            (directory / name).mkdir(parents=True)
        stub = directory / "bin" / "tool"
        stub.write_text(TOOL_STUB)
        stub.chmod(0o755)
        (directory / "bin" / "mutmut").symlink_to(stub)
        options = adapter.validate_options({key: ([str(stub)] if value == "STUB" else value)
                                            for key, value in raw_options.items()}, lambda key, msg: self.fail(msg))
        profile = type("P", (), {"options": options, "workdir": ".", "cpu": 1, "memory_mib": 2048})()
        paths = script.Paths(repo=str(directory / "repo"), results=str(directory / "results"),
                             scratch=str(directory / "W"))
        ctx = script.test_context(profile, adapter.name, paths)
        with mock.patch.object(gomutants, "BINARY", str(stub)):
            fragment = adapter.test_fragment(profile, {"targets": []}, ctx)
        text = "\n".join(["set -u", "P=%s" % paths.progon, "W=%s" % paths.scratch, "progon_progress() { cat; }"]
                         + script.PROGON_TOOL + ["cd %s" % paths.repo, fragment])
        env = dict(os.environ, PATH="%s:%s" % (directory / "bin", os.environ.get("PATH", "")),
                   HOME=str(directory / "home"), STUB_MODE=mode)
        subprocess.run(["sh", "-c", text], env=env, capture_output=True, timeout=120)
        status = (directory / "results/progon/test-exit.status").read_text().splitlines()
        return [line.split("\t")[:3] for line in status], (directory / "results/progon/test-exit").read_text().strip()

    def test_each_adapter_records_a_signal_and_an_exit_code_alike(self):
        adapters = {"gomutants": (GomutantsAdapter(), {}), "stryker-js": (StrykerJsAdapter(), {"command": "STUB"}),
                    "stryker-net": (StrykerNetAdapter(), {"command": "STUB"}), "mutmut": (MutmutAdapter(), {})}
        expected = {"signal": ([["main", "signal", "9"]], "137"), "exit": ([["main", "exit", "3"]], "3")}
        for name, (adapter, raw_options) in adapters.items():
            for mode, outcome in expected.items():
                with self.subTest(adapter=name, tool=mode):
                    self.assertEqual(self.run_fragment(adapter, raw_options, mode), outcome)


# the same under gomutants v0.8.0, which shows the failed baseline's output: the runner did not run it again
GOMUTANTS_BASELINE_SHOWN = FIXTURES / "gomutants-baseline-shown"


class InitialTestRunTest(unittest.TestCase):
    """Real output of each tool when a test fails before any mutant runs (the samples plus a failing test).

    tests/fixtures/mutation/initial-run/<tool>/ come from progon runs of the four mutation samples,
    each with a test added that expects clamp(0, 0, 0) to be 600.
    """

    def collect(self, adapter):
        return adapter.collect(FIXTURES / "initial-run" / adapter.name, {}, {"targets": []})

    def test_stryker_js_stops_and_names_the_failed_test(self):
        tests, stages, mutation = self.collect(StrykerJsAdapter())
        self.assertIsNone(mutation)
        self.assertEqual([(t["suite"], t["name"], t["message"], t["rawStatus"]) for t in tests],
                         [(["initial test run"], "zone self-check", "expected +0 to be 600 // Object.is equality",
                           "initial-run")])

    def test_gomutants_coverage_run_failure_names_the_test_and_its_package(self):
        tests, _, mutation = self.collect(GomutantsAdapter())
        self.assertIsNone(mutation)
        self.assertEqual([(t["suite"], t["name"], t["message"], t["filePath"], t["line"]) for t in tests],
                         [(["example.com/mgo/calc"], "TestZoneSelfCheck", "calc_test.go:26: zone self-check: got 0, "
                           "want 600", "calc_test.go", 26)])

    def test_gomutants_baseline_failure_is_an_initial_run_failure_with_the_tests_its_rerun_names(self):
        # tests/fixtures/mutation/gomutants-baseline: a run of tests/samples/go-mutation-baseline, whose TestSaveOnce
        # fails on its second run; gomutants' console has only its error, progon's rerun of the go test names the test
        tests, _, mutation = GomutantsAdapter().collect(GOMUTANTS_BASELINE, {}, {"targets": []})
        self.assertIsNone(mutation)
        self.assertEqual([(t["suite"], t["name"], t["status"], t["rawStatus"], t.get("filePath"), t.get("line"))
                          for t in tests],
                         [(["gomutants"], "baseline test run", "failed", "initial-run", None, None),
                          (["example.com/mgo/calc"], "TestSaveOnce", "failed", "initial-run", "store_test.go", 14)])
        self.assertEqual(tests[1]["message"], "store_test.go:14: save: record record.saved already exists")
        # gomutants' own error, and where the rerun's output is
        self.assertIn("exit status 1", tests[0]["message"].splitlines()[0])
        self.assertIn("results/gomutants/baseline-rerun.log", tests[0]["message"])

    def test_gomutants_baseline_rerun_reads_go_json_events(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory)
            shutil.copyfile(GOMUTANTS_BASELINE / "stream.log", report / "stream.log")
            (report / "baseline-rerun.status").write_text("exit 1\n")
            shutil.copyfile(FIXTURES.parent / "go" / "work-report" / "test.jsonl", report / "baseline-rerun.log")

            tests, _, _ = GomutantsAdapter().collect(report, {}, {"targets": []})

        by_name = {test["name"]: test for test in tests}
        failure = by_name["TestGreetFails"]
        self.assertEqual(failure["suite"], ["example.com/svc/handler"])
        self.assertEqual(failure["rawStatus"], "initial-run")
        self.assertEqual(failure["line"], 18)
        self.assertTrue(failure["filePath"].endswith("/handler/handler_test.go"))
        self.assertIn('Greet(bob) = "hello, bob", want "hi, bob"', failure["message"])
        self.assertNotIn("TestGreetPasses", by_name)

    def test_gomutants_baseline_failure_says_what_its_rerun_gave(self):
        passed = "ok  \texample.com/mgo/calc\t0.002s\n"
        build = "# example.com/mgo/calc\ncalc/x.go:3:1: syntax error\nFAIL\texample.com/mgo/calc [build failed]\n"
        cases = {  # status, log: what the message must carry
            "passed": ("exit 0\n", passed, "passed"),
            "failed without a test": ("exit 1\n", build, "calc/x.go:3:1: syntax error"),
            "skipped": ("skipped: the profile's args set --integration\n", None, "--integration"),
            "no result": (None, None, "no result"),
        }
        for case, (status, log, carried) in cases.items():
            with self.subTest(case=case):
                directory = Path(tempfile.mkdtemp())
                self.addCleanup(shutil.rmtree, directory)
                for name in ("stream.log", "gomutants-version.txt"):
                    shutil.copyfile(GOMUTANTS_BASELINE / name, directory / name)
                if status is not None:
                    (directory / "baseline-rerun.status").write_text(status)
                if log is not None:
                    (directory / "baseline-rerun.log").write_text(log)
                tests, _, mutation = GomutantsAdapter().collect(directory, {}, {"targets": []})
                self.assertIsNone(mutation)
                self.assertEqual([(t["name"], t["rawStatus"]) for t in tests], [("baseline test run", "initial-run")])
                self.assertIn(carried, tests[0]["message"])

    def test_gomutants_v0_8_baseline_failure_names_the_tests_of_its_own_output(self):
        # (progon-356) tests/fixtures/mutation/gomutants-baseline-shown: the same sample under gomutants v0.8.0, which
        # prints its failed baseline's go test output; the runner ran nothing again (`shown`)
        tests, _, mutation = GomutantsAdapter().collect(GOMUTANTS_BASELINE_SHOWN, {}, {"targets": []})
        self.assertIsNone(mutation)
        self.assertEqual([(t["suite"], t["name"], t["status"], t["rawStatus"], t.get("filePath"), t.get("line"))
                          for t in tests],
                         [(["gomutants"], "baseline test run", "failed", "initial-run", None, None),
                          (["example.com/mgo/calc"], "TestSaveOnce", "failed", "initial-run", "store_test.go", 14)])
        self.assertEqual(tests[1]["message"], "store_test.go:14: save: record record.saved already exists")
        first, *rest = tests[0]["message"].splitlines()
        self.assertIn("exit status 1", first)
        self.assertIn("results/gomutants/stream.log", rest[0])
        self.assertNotIn("baseline-rerun.log", tests[0]["message"])
        self.assertNotIn("--- FAIL", tests[0]["message"])  # its tests are listed, not quoted

    def test_recorded_version_recovers_shown_baseline_when_its_status_is_missing(self):
        cases = (
            ("v0.8.0", None, ["TestSaveOnce"]),
            ("v0.8.0", "", ["TestSaveOnce"]),
            ("v1.0.0", None, ["TestSaveOnce"]),
            ("v0.7.5", None, []),
            (None, None, []),
            ("v0.8.0", "skipped: custom config", []),
            ("v0.8.0", "exit 0", []),
        )
        for version, status, named in cases:
            with self.subTest(version=version, status=status), tempfile.TemporaryDirectory() as directory:
                report = Path(directory)
                shutil.copyfile(GOMUTANTS_BASELINE_SHOWN / "stream.log", report / "stream.log")
                if version is not None:
                    (report / "gomutants-version.txt").write_text("gomutants %s\n" % version)
                if status is not None:
                    (report / "baseline-rerun.status").write_text(status)
                (report / "baseline-rerun.log").write_text("ok\texample.com/mgo/calc\t0.001s\n")
                tests, _, _ = GomutantsAdapter().collect(report, {}, {"targets": []})
                self.assertEqual([test["name"] for test in tests], ["baseline test run"] + named)
                if named:
                    self.assertEqual((tests[1]["suite"], tests[1]["filePath"], tests[1]["line"]),
                                     (["example.com/mgo/calc"], "store_test.go", 14))

    def test_gomutants_v0_8_baseline_failure_says_what_its_output_gave(self):
        head = "Measuring baseline...gomutants: baseline test failed: exit status 1\n"
        build = "# example.com/mgo/calc\ncalc/x.go:3:1: syntax error\nFAIL\texample.com/mgo/calc [build failed]\n"
        failed = "--- FAIL: TestA (0.00s)\n    a_test.go:3: boom\nFAIL\texample.com/mgo/a\t0.1s\n"
        cases = {  # the output after the error line: the tests named, what the message must carry
            "no test named": (build, [], "calc/x.go:3:1: syntax error"),
            "no output": ("", [], "showed no output"),
            "its middle left out": ("[... 4096 bytes of output omitted ...]\n" + failed, ["TestA"], "middle"),
        }
        for case, (output, named, carried) in cases.items():
            with self.subTest(case=case):
                directory = Path(tempfile.mkdtemp())
                self.addCleanup(shutil.rmtree, directory)
                (directory / "baseline-rerun.status").write_text("shown\n")
                (directory / "stream.log").write_text(head + output)
                tests, _, mutation = GomutantsAdapter().collect(directory, {}, {"targets": []})
                self.assertIsNone(mutation)
                self.assertEqual([t["name"] for t in tests], ["baseline test run"] + named)
                self.assertIn(carried, tests[0]["message"])

    def test_baseline_output_gap_ends_failures_without_a_package(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory)
            (report / "baseline-rerun.status").write_text("shown\n")
            (report / "stream.log").write_text(
                "gomutants: baseline test failed: exit status 1\n"
                "--- FAIL: TestHead (0.00s)\n"
                "    head_test.go:3: head error\n"
                "[... 4096 bytes of output omitted ...]\n"
                "--- FAIL: TestTail (0.00s)\n"
                "    tail_test.go:8: tail error\n"
                "FAIL\texample.com/mgo/tail\t0.1s\n")
            tests, _, _ = GomutantsAdapter().collect(report, {}, {"targets": []})
            self.assertEqual([(t["name"], t["suite"]) for t in tests[1:]],
                             [("TestHead", ["initial test run"]), ("TestTail", ["example.com/mgo/tail"])])

    def test_stryker_net_goes_on_but_the_failed_test_is_reported(self):
        tests, _, mutation = self.collect(StrykerNetAdapter())
        self.assertEqual([(t["suite"], t["name"], t["message"]) for t in tests],
                         [(["Calc.Tests.NumbersTests"], "ZoneSelfCheck",
                           "Assert.Equal() Failure: Values differ\nExpected: 600\nActual:   0")])
        self.assertIsNotNone(mutation)

    def test_stryker_net_stops_when_half_of_the_tests_fail_and_both_are_named(self):
        adapter = StrykerNetAdapter()
        tests, _, mutation = adapter.collect(FIXTURES / "initial-run-abort" / adapter.name, {}, {"targets": []})
        self.assertIsNone(mutation)
        self.assertEqual([(t["name"], t["message"].splitlines()[1]) for t in tests],
                         [("ZoneSelfCheck", "Expected: 600"), ("SecondSelfCheck", "Expected: 700")])

    def test_mutmut_stats_run_failure_names_the_pytest_failure(self):
        tests, _, mutation = self.collect(MutmutAdapter())
        self.assertEqual([(t["suite"], t["name"], t["message"]) for t in tests],
                         [(["tests/test_core.py"], "test_zone_self_check", "assert 0 == 600")])
        self.assertTrue(all(m["status"] == "Pending" for m in mutation["mutants"]))

    def test_a_normal_run_has_no_initial_failures(self):
        for adapter in (StrykerJsAdapter(), GomutantsAdapter(), MutmutAdapter(), StrykerNetAdapter()):
            tests, _, _ = adapter.collect(FIXTURES / adapter.name, {}, {"targets": []})
            self.assertEqual(tests, [], adapter.name)


class StrykerJsFieldsTest(StrykerJsEventsCase):
    """The fields StrykerJS's partial results give each mutant and the run, and the events' names."""

    def events(self, export):
        return export.root / "reports" / "mutation" / "events"

    def add(self, export, name, document):
        events = self.events(export)
        number = max(int(p.name[:5]) for p in events.glob("*.json")) + 1
        (events / ("%05d-%s.json" % (number, name))).write_text(json.dumps(document))
        return events / ("%05d-%s.json" % (number, name))

    def test_event_mutants_carry_the_tool_s_column_and_edit_and_the_part_its_tool(self):
        from progon.adapters.mutation import parse_mte
        out, export = self.run_dir()
        mutation = self.collect(out, export)
        self.assertEqual(mutation["tool"], "stryker-js")
        final = {m["id"]: m for m in parse_mte(SJS / "acts-1runner" / "mutation.json")[0]}
        measured = {m["id"] for m in mutation["mutants"] if m["status"] != "Pending"}
        killed = {i for i, m in final.items() if m["status"] == "Killed"}
        self.assertTrue(killed)
        self.assertLessEqual(killed, measured)  # every mutant the tool killed is among those compared
        for mutant in mutation["mutants"]:
            if mutant["status"] == "Pending":
                continue
            self.assertEqual((mutant["location"]["start"].get("column"), mutant.get("replacement")),
                             (final[mutant["id"]]["location"]["start"].get("column"),
                              final[mutant["id"]].get("replacement")), mutant["id"])
        report, export = self.run_dir(report=True)
        self.assertEqual(self.collect(report, export)["tool"], "stryker-js")

    def test_a_bound_signal_says_why_with_the_mutant(self):
        mutation = self.collect(*self.run_dir())
        signal = [m for m in mutation["mutants"] if m.get("pendingReason") == "signal"]
        self.assertTrue(signal)
        self.assertTrue(all("SIGKILL" in m.get("statusReason", "") for m in signal))

    def test_a_reader_without_a_workdir_prefix_takes_none(self):
        out, export = self.run_dir()
        selection = {k: v for k, v in SJS_SELECTION.items() if k != "workdir_prefix"}
        self.assertEqual({m["file"] for m in self.collect(out, export, selection)["mutants"]}, {"src/numbers.js"})

    def test_cut_and_damaged_events_by_their_kind(self):
        # a cut result names its mutant (its result is lost, not an unreadable record); a cut plan is a plan seen
        out, export = self.run_dir()
        first = json.loads((SJS / "acts-1runner" / "events" / "00002-onMutantTested.json").read_text())
        (self.events(export) / "00002-onMutantTested.json").write_bytes(
            b'{"id": "%s", "status": "Kil\xff' % first["id"].encode())
        mutation = self.collect(out, export)
        self.assertEqual(self.statuses(mutation)[first["id"]], ("Pending", "result lost"))
        self.assertEqual(mutation["unreadable"], 0)
        out, export = self.run_dir()
        (self.events(export) / "00001-onMutationTestingPlanReady.json").write_text('{"mutantPlans": [')
        self.assertEqual(self.collect(out, export)["unreadable"], 1)  # the cut plan, not also a missing one
        out, export = self.run_dir()
        self.add(export, "onMutantTested", dict(first, id=""))
        self.assertEqual(self.collect(out, export)["unreadable"], 1)
        out, export = self.run_dir()
        self.add(export, "onMutantTested", dict(first, location={"start": "1:1", "end": None}))
        self.assertGreaterEqual(self.collect(out, export)["unreadable"], 1)

    def test_without_the_plan_a_pending_event_or_a_disagreeing_record_is_no_result(self):
        names = [p.name for p in (SJS / "cancel" / "events").glob("*.json") if "PlanReady" in p.name]
        out, export = self.run_dir("cancel", drop=names)
        first = json.loads((self.events(export) / "00002-onMutantTested.json").read_text())
        (self.events(export) / "00002-onMutantTested.json").write_text(json.dumps(dict(first, status="Pending")))
        state = out.parent / "progon" / "state"
        state.mkdir(parents=True)
        incremental = json.loads((SJS / "cancel" / "incremental.json").read_text())
        entry = next(iter(incremental["files"].values()))
        record = next(m for m in entry["mutants"] if m["id"] == first["id"])
        record["status"] = "Survived" if record["status"] != "Survived" else "Killed"
        (state / "stryker-incremental.json").write_text(json.dumps(incremental))
        mutation = self.collect(out, export, dict(SJS_SELECTION, baseline=True))
        self.assertNotIn(first["id"], {m["id"] for m in mutation["mutants"] if m["status"] != "Pending"})

    def test_a_pending_incremental_record_is_no_result(self):
        out, export = self.run_dir("cancel", drop=["00002-onMutantTested.json"])
        first = json.loads((SJS / "cancel" / "events" / "00002-onMutantTested.json").read_text())
        incremental = json.loads((SJS / "cancel" / "incremental.json").read_text())
        entry = next(iter(incremental["files"].values()))
        next(m for m in entry["mutants"] if m["id"] == first["id"])["status"] = "Pending"
        state = out.parent / "progon" / "state"
        state.mkdir(parents=True)
        (state / "stryker-incremental.json").write_text(json.dumps(incremental))
        mutation = self.collect(out, export, dict(SJS_SELECTION, baseline=True))
        self.assertEqual(self.statuses(mutation)[first["id"]], ("Pending", "result lost"))

    def test_a_changed_incremental_file_makes_its_data_partial(self):
        names = [p.name for p in (SJS / "cancel" / "events").glob("*.json")]
        out, export = self.run_dir("cancel", drop=names, marker={"changed": [
            {"path": "results/progon/state/stryker-incremental.json"}]})
        state = out.parent / "progon" / "state"
        state.mkdir(parents=True)
        shutil.copyfile(SJS / "cancel" / "incremental.json", state / "stryker-incremental.json")
        mutation = self.collect(out, export, dict(SJS_SELECTION, baseline=True))
        self.assertIn("changed while it was read", mutation["incomplete_reason"])

    def test_a_report_mutant_of_an_empty_id_is_not_measured(self):
        out, export = self.run_dir(report=True)
        report = json.loads((out / "mutation.json").read_text())
        entry = next(iter(report["files"].values()))
        entry["mutants"] = [dict(entry["mutants"][0], id="1", status="Killed"), dict(entry["mutants"][1], id="")]
        report["files"] = {next(iter(report["files"])): entry}
        (out / "mutation.json").write_text(json.dumps(report))
        mutation = self.collect(out, export)
        self.assertEqual([(m["id"], m["status"]) for m in mutation["mutants"]], [("1", "Killed")])
        counts = model.measured_counts(mutation)
        self.assertEqual((counts["measured"], mutation["unreadable"], counts["unlisted"], counts["not_measured"],
                          counts["plan_size"], counts["completeness"]), (1, 1, 1, 1, 2, "partial"))

    def test_an_incremental_record_of_an_empty_id_keeps_no_state(self):
        from progon.adapters.base import STATE_FAILED
        document = json.loads((SJS / "cancel" / "incremental.json").read_text())
        next(iter(document["files"].values()))["mutants"][0]["id"] = ""
        path = Path(tempfile.mkdtemp()) / "stryker-incremental.json"
        self.addCleanup(shutil.rmtree, path.parent)
        path.write_text(json.dumps(document))
        self.assertEqual(StrykerJsAdapter().drop_unmeasured_state("stryker-incremental.json", path, []), STATE_FAILED)


class StrykerJsChannelFieldsTest(unittest.TestCase):
    def test_reporters_given_as_one_argument_turn_the_channel_off_and_a_refused_channel_says_why(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        adapter = StrykerJsAdapter()
        profile = type("P", (), {"options": adapter.validate_options({"args": ["--reporters=clear-text"]},
                                                                     lambda key, msg: self.fail(msg)),
                                 "workdir": "js", "cpu": 1, "memory_mib": 2048})()
        (directory / "js").mkdir()
        selection = {"targets": []}
        adapter.snapshot_extras(profile, selection, directory)
        self.assertTrue(selection["events"]["refused"])
        self.assertEqual(selection["workdir_prefix"], "js/")
        # (the fragment of a refused channel is run in test_stryker_js_channel)


class MteSourceLineTest(unittest.TestCase):
    def test_the_first_and_the_last_line_have_their_source_and_line_0_none(self):
        from progon.adapters.mutation import mte_mutants
        document = {"files": {"a.js": {"source": "first\nmiddle\nlast", "mutants": [
            {"id": str(n), "status": "Killed", "location": {"start": {"line": line, "column": 1}}}
            for n, line in enumerate((1, 3, 0))]}}}
        self.assertEqual([m.get("sourceLine") for m in mte_mutants(document, "r")[0]], ["first", "last", None])
        # a report without the file's source, or with an empty one, gives no mutant a source line
        for source in (None, ""):
            with self.subTest(source=source):
                info = {"mutants": [{"id": "1", "status": "Killed", "location": {"start": {"line": 1, "column": 1}}}]}
                if source is not None:
                    info["source"] = source
                self.assertIsNone(mte_mutants({"files": {"a.js": info}}, "r")[0][0].get("sourceLine"))


class MteUnreadableRecordTest(StrykerJsEventsCase):
    """A record of a mutation-testing-elements report whose fields are not of the schema's types is unreadable: its
    mutant is a result lost (Ignored when its status reads so) and counted unreadable, a record of no id is counted
    and unlisted, its neighbours are read as before, nothing else is lost."""

    BROKEN = {"location is no object": {"location": "7:13"},
              "start is no object": {"location": {"start": 7}},
              "end is no object": {"location": {"start": {"line": 1, "column": 1}, "end": [1, 2]}},
              "line is no number": {"location": {"start": {"line": "7", "column": 13}}},
              "column is no number": {"location": {"start": {"line": 7, "column": [13]}}},
              "line is a boolean": {"location": {"start": {"line": True, "column": 13}}},
              "unknown status": {"status": "Dead"},
              "mutator is no text": {"mutatorName": 5},
              "replacement is no text": {"replacement": {"text": "x"}},
              "status reason is no text": {"statusReason": ["x"]}}
    GOOD = {"id": "1", "status": "Killed", "mutatorName": "Equality", "replacement": "<=",
            "location": {"start": {"line": 1, "column": 1}}}

    @staticmethod
    def read(*records, source="x\n", files=None):
        from progon.adapters.mutation import mte_mutants
        return mte_mutants({"files": files if files is not None else
                            {"a.js": {"source": source, "mutants": list(records)}}}, "r")

    def test_each_broken_field_loses_its_record_only(self):
        for why, change in self.BROKEN.items():
            with self.subTest(why):
                mutants, unreadable, nameless = self.read(self.GOOD, dict(self.GOOD, id="2", **change))
                self.assertEqual([(m["id"], m["status"], m["location"]["start"]) for m in mutants[:1]],
                                 [("1", "Killed", {"line": 1, "column": 1})])
                self.assertEqual((mutants[1]["id"], mutants[1]["status"], mutants[1]["pendingReason"],
                                  mutants[1]["file"], mutants[1]["location"]["start"]),
                                 ("2", "Pending", "result lost", "a.js", {"line": 0}))  # where it is: not known
                self.assertEqual((unreadable, nameless), (1, 0))

    def test_a_broken_record_the_tool_ignored_stays_out_of_the_plan(self):
        mutants, unreadable, nameless = self.read(self.GOOD, dict(self.GOOD, id="2", status="Ignored",
                                                                  location="broken"))
        self.assertEqual([(m["id"], m["status"], m.get("pendingReason")) for m in mutants],
                         [("1", "Killed", None), ("2", "Ignored", None)])
        self.assertEqual((unreadable, nameless), (1, 0))

    def test_a_record_of_no_id_is_counted_and_not_listed(self):
        for record in ("2", None, ["2"], dict(self.GOOD, id={"n": 2}), dict(self.GOOD, id=True), dict(self.GOOD, id=""),
                       {k: v for k, v in self.GOOD.items() if k != "id"}):
            with self.subTest(record=record):
                mutants, unreadable, nameless = self.read(self.GOOD, record)
                self.assertEqual([(m["id"], m["status"]) for m in mutants], [("1", "Killed")])
                self.assertEqual((unreadable, nameless), (1, 1))

    def test_a_file_that_is_no_file_of_the_schema_is_no_report(self):
        for info in ("a.js", {"mutants": {}}, {"mutants": "x"}, {"mutants": {"1": self.GOOD}}):
            with self.subTest(info=info):
                with self.assertRaises(ValueError):
                    self.read(files={"a.js": info})

    def test_what_the_schema_allows_is_read(self):
        # a file of null next to one that is whole, an id of 0, a deletion (replacement null), a source no text
        mutants, unreadable, _ = self.read(files={"a.js": None, "b.js": {"source": "x\n", "mutants": [
            dict(self.GOOD, id=0), dict(self.GOOD, id="2", replacement=None)]}})
        self.assertEqual([(m["id"], m["file"], m["status"], m["location"]["start"]) for m in mutants],
                         [("0", "b.js", "Killed", {"line": 1, "column": 1}),
                          ("2", "b.js", "Killed", {"line": 1, "column": 1})])
        self.assertEqual(mutants[1]["_place"]["replacement"], "")
        self.assertEqual(unreadable, 0)
        mutants, unreadable, _ = self.read(self.GOOD, source=42)
        self.assertEqual(([(m["id"], m["status"]) for m in mutants], unreadable), ([("1", "Killed")], 0))
        self.assertIsNone(mutants[0].get("sourceLine"))

    @staticmethod
    def spoil(path, intact):
        """Breaks the location of one record of the plan and takes the id of another (both not Ignored, M as it was):
        (the id broken, {id: status} of the others as the adapter read them in the report still whole, `intact`)."""
        document = json.loads(path.read_text())
        broken, nameless = [r for f in document["files"].values() for r in f["mutants"] if r["status"] != "Ignored"][:2]
        broken["location"] = "broken"
        dropped = str(nameless.pop("id"))
        path.write_text(json.dumps(document))
        others = {m["id"]: m["status"] for m in intact["mutants"] if m["id"] not in (str(broken["id"]), dropped)}
        return str(broken["id"]), others

    def assert_lost_and_counted(self, mutation, key, others, plan_size=None, unlisted=1, unreadable=2):
        statuses = {m["id"]: (m["status"], m.get("pendingReason")) for m in mutation["mutants"]}
        self.assertEqual(statuses.pop(key), ("Pending", "result lost"))
        self.assertEqual({k: s for k, (s, _) in statuses.items()}, others)  # the neighbours as the report has them
        self.assertEqual((mutation["unreadable"], mutation.get("unlisted", 0)), (unreadable, unlisted))
        self.assertEqual(model.completeness(mutation), "partial")
        self.assertIn("cannot be read", mutation["incomplete_reason"])
        counts = model.measured_counts(mutation)
        self.assertTrue(counts["consistent"], counts)
        if plan_size is not None:
            self.assertEqual(counts["plan_size"], plan_size)

    def final_of(self, name, document):
        """The mutation the adapter `name` collects of its final report, `document`."""
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        if name == "stryker-js":
            out, export = self.run_dir(report=True)
            (out / "mutation.json").write_text(json.dumps(document))
            return self.collect(out, export)
        if name == "stryker-net":
            (directory / "stryker" / "reports").mkdir(parents=True)
            (directory / "stryker" / "reports" / "mutation-report.json").write_text(json.dumps(document))
            return StrykerNetAdapter().collect(directory, {}, {"targets": []})[2]
        (directory / "mutation.json").write_text(json.dumps(document))
        return GomutantsAdapter().collect(directory, {}, {})[2]

    def test_the_final_reports_of_the_three_adapters(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        # Stryker.NET: its JSON report, the plan unchanged
        snet = directory / "stryker-net"
        (snet / "stryker" / "reports").mkdir(parents=True)
        shutil.copyfile(SNET / "mutation-report.json", snet / "stryker" / "reports" / "mutation-report.json")
        intact = StrykerNetAdapter().collect(snet, {}, {"targets": []})[2]
        key, others = self.spoil(snet / "stryker" / "reports" / "mutation-report.json", intact)
        self.assert_lost_and_counted(StrykerNetAdapter().collect(snet, {}, {"targets": []})[2], key, others,
                                     plan_size=SNET_PLAN)
        # gomutants: its Stryker report, without the console's `N found` (M from the report itself)
        go = directory / "gomutants"
        go.mkdir()
        shutil.copyfile(FIXTURES / "gomutants" / "mutation.json", go / "mutation.json")
        planned = sum(1 for f in json.loads((go / "mutation.json").read_text())["files"].values()
                      for r in f["mutants"] if r["status"] != "Ignored")
        key, others = self.spoil(go / "mutation.json", GomutantsAdapter().collect(go, {}, {})[2])
        self.assert_lost_and_counted(GomutantsAdapter().collect(go, {}, {})[2], key, others, plan_size=planned)
        # StrykerJS: its JSON report
        out, export = self.run_dir(report=True)
        planned = sum(1 for f in json.loads((out / "mutation.json").read_text())["files"].values()
                      for r in f["mutants"] if r["status"] != "Ignored")
        key, others = self.spoil(out / "mutation.json", self.collect(out, export))
        self.assert_lost_and_counted(self.collect(out, export), key, others, plan_size=planned)

    def test_a_broken_record_stryker_net_ignored_adds_nothing_to_the_plan(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        (directory / "stryker" / "reports").mkdir(parents=True)
        document = json.loads((SNET / "mutation-report.json").read_text())
        record = next(r for f in document["files"].values() for r in f["mutants"] if r["status"] == "Ignored")
        record["location"] = "broken"
        (directory / "stryker" / "reports" / "mutation-report.json").write_text(json.dumps(document))
        mutation = StrykerNetAdapter().collect(directory, {}, {"targets": []})[2]
        counts = model.measured_counts(mutation)
        self.assertEqual((counts["plan_size"], counts["not_measured"], mutation["unreadable"]), (SNET_PLAN, 0, 1))
        self.assertEqual({m["status"] for m in mutation["mutants"] if m["id"] == str(record["id"])}, {"Ignored"})

    def test_the_first_html_report_of_stryker_net(self):
        # its plan: the broken record stays a result lost whatever its event says (35, the first, has a Killed one)
        from progon.adapters import stryker_net
        report = SnetCase.report(self)
        path = report / stryker_net.START_HTML
        text = path.read_text()
        begin = text.index("app.report = ") + len("app.report = ")
        document, end = json.JSONDecoder().raw_decode(text, begin)
        plan = [r for f in document["files"].values() for r in f["mutants"] if r["status"] == "Pending"]
        broken, nameless = plan[0], plan[1]
        broken["location"] = "broken"
        dropped = str(nameless.pop("id"))
        path.write_text(text[:begin] + json.dumps(document) + text[end:])
        mutation = StrykerNetAdapter().collect(report, {}, {"targets": []})[2]
        final = {k: s for k, (s, _) in SnetCase.final().items() if k not in (str(broken["id"]), dropped)}
        # an event of the mutant of no id names no mutant of the plan: counted too
        self.assert_lost_and_counted(mutation, str(broken["id"]), final, plan_size=SNET_PLAN, unreadable=3)

    def incremental_run(self, broken, drop=(), events=True, status=None, replace=None):
        """The cancel at 25 of 27 as a --baseline run, the location of the record `broken` of the incremental file
        it wrote spoilt (none: as written), its status `status` when one is given; `replace`: events in place of
        the run's (`run_dir`)."""
        out, export = self.run_dir("cancel", drop=drop, replace=replace)
        if not events:
            shutil.rmtree(export.root / "reports")
        document = json.loads((SJS / "cancel" / "incremental.json").read_text())
        for record in next(iter(document["files"].values()))["mutants"]:
            if broken is not None and record["id"] == broken:
                record["location"] = "broken"
                if status is not None:
                    record["status"] = status
        state = out.parent / "progon" / "state"
        state.mkdir(parents=True)
        (state / "stryker-incremental.json").write_text(json.dumps(document))
        return self.collect(out, export, dict(SJS_SELECTION, baseline=True))

    def test_a_broken_record_of_the_incremental_file(self):
        first = json.loads((SJS / "cancel" / "events" / "00002-onMutantTested.json").read_text())
        key, plan = first["id"], "00001-onMutationTestingPlanReady.json"
        # no events: the file alone; its neighbours kept, the plan unknown
        intact, spoilt = self.incremental_run(None, events=False), self.incremental_run(key, events=False)
        self.assertEqual(self.statuses(spoilt)[key], ("Pending", "result lost"))
        self.assertEqual({k: v for k, v in self.statuses(spoilt).items() if k != key},
                         {k: v for k, v in self.statuses(intact).items() if k != key})
        self.assertEqual((spoilt["unreadable"], spoilt["plan_size"]), (1, None))
        # with the events, with and without the plan: no event of it, Pending; its event, the event's result
        for name, drop in (("with the plan", []), ("without the plan", [plan])):
            for evented in (False, True):
                with self.subTest(name, event=evented):
                    gone = drop + ([] if evented else ["00002-onMutantTested.json"])
                    intact, spoilt = self.incremental_run(None, drop=gone), self.incremental_run(key, drop=gone)
                    self.assertEqual(self.statuses(spoilt)[key],
                                     (first["status"], None) if evented else ("Pending", "result lost"))
                    self.assertEqual(spoilt["unreadable"] - intact["unreadable"], 1)

    def test_a_broken_incremental_record_that_reads_ignored_does_not_dispute_its_event(self):
        # no plan: its event's Killed is kept; without its event, Ignored (out of the plan), as the tool left it
        first = json.loads((SJS / "cancel" / "events" / "00002-onMutantTested.json").read_text())
        key, plan = first["id"], "00001-onMutationTestingPlanReady.json"
        self.assertEqual(first["status"], "Killed")
        for evented in (True, False):
            with self.subTest(event=evented):
                gone = [plan] + ([] if evented else ["00002-onMutantTested.json"])
                intact = self.incremental_run(None, drop=gone)
                spoilt = self.incremental_run(key, drop=gone, status="Ignored")
                self.assertEqual(self.statuses(spoilt)[key], ("Killed", None) if evented else ("Ignored", None))
                self.assertEqual([m["id"] for m in spoilt["mutants"]].count(key), 1)
                self.assertEqual(spoilt["unreadable"] - intact["unreadable"], 1)
                self.assertNotIn("disagree", spoilt["incomplete_reason"])

    def test_an_event_of_no_result_leaves_the_broken_incremental_record_pending(self):
        # no plan, the mutant's event Pending: its record that cannot be read is its mutant, result lost
        first = json.loads((SJS / "cancel" / "events" / "00002-onMutantTested.json").read_text())
        key, plan = first["id"], "00001-onMutationTestingPlanReady.json"
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        (directory / "pending.json").write_text(json.dumps(dict(first, status="Pending")))
        replace = {"00002-onMutantTested.json": directory / "pending.json"}
        intact = self.incremental_run(None, drop=[plan], replace=replace)
        spoilt = self.incremental_run(key, drop=[plan], replace=replace)
        self.assertEqual([(m["id"], m["status"], m.get("pendingReason")) for m in spoilt["mutants"] if m["id"] == key],
                         [(key, "Pending", "result lost")])
        self.assertIsNone(spoilt["plan_size"])
        # whole, its record disputes the Pending event (one counted); broken, it is counted instead and disputes none
        self.assertIn("the event and the incremental record of mutant %s disagree" % key, intact["incomplete_reason"])
        self.assertNotIn("disagree", spoilt["incomplete_reason"])
        self.assertIn("cannot be read", spoilt["incomplete_reason"])
        self.assertEqual(spoilt["unreadable"], intact["unreadable"])

    def test_an_ignored_record_of_no_id_is_out_of_the_plan(self):
        from progon.adapters.mutation import mte_mutants
        document = {"files": {"a.js": {"mutants": [{"id": "1", "status": "Killed"}, {"id": "", "status": "Ignored"}]}}}
        mutants, unreadable, nameless = mte_mutants(document, "r")
        self.assertEqual(([m["id"] for m in mutants], unreadable, nameless), (["1"], 1, 0))
        # through the final reports of the three adapters
        for name in ("stryker-js", "stryker-net", "gomutants"):
            with self.subTest(adapter=name):
                mutation = self.final_of(name, document)
                counts = model.measured_counts(mutation)
                self.assertEqual((counts["plan_size"], counts["unlisted"], counts["not_measured"],
                                  mutation["unreadable"], counts["completeness"]), (1, 0, 0, 1, "partial"))


JS_SOURCE = "function f(v, hi) {\n  if (v > hi) {\n    return hi;\n  }\n  return v;\n}\n"


def mte_document(source=JS_SOURCE, **changes):
    """A mutation-testing-elements report of one file `a.js` with one surviving mutant, `changes` applied to it."""
    mutant = {"id": "1", "mutatorName": "EqualityOperator", "status": "Survived", "replacement": "v >= hi",
              "location": {"start": {"line": 2, "column": 7}, "end": {"line": 2, "column": 13}}}
    mutant.update(changes)
    info = {"language": "javascript", "mutants": [mutant]}
    if source is not None:
        info["source"] = source
    return {"schemaVersion": "1", "thresholds": {"high": 80, "low": 60}, "files": {"a.js": info}}


class MtePlaceTest(unittest.TestCase):
    """What a mutation-testing-elements mutant leaves for the shared hook, and the fingerprint the hook makes of it,
    with the area of the whole file."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        (self.root / "a.js").write_text(JS_SOURCE)

    def fingerprinted(self, document):
        from progon.adapters import place
        from progon.adapters.mutation import mte_fingerprint, mte_mutants
        mutation = {"mutants": mte_mutants(document, "r")[0]}
        mte_fingerprint(mutation, place.Snapshot(str(self.root)))
        [mutant] = mutation["mutants"]
        return mutant

    def test_the_place_has_both_ends_with_columns_the_tools_text_and_the_replacement(self):
        from progon.adapters.mutation import mte_mutants
        [mutant] = mte_mutants(mte_document(), "r")[0]
        self.assertEqual(mutant["_place"], {"start": [2, 7], "end": [2, 13], "source": JS_SOURCE,
                                            "replacement": "v >= hi"})

    def test_a_null_replacement_is_a_known_deletion(self):
        from progon.adapters.mutation import mte_mutants
        [mutant] = mte_mutants(mte_document(replacement=None), "r")[0]
        self.assertEqual(mutant["_place"]["replacement"], "")
        self.assertNotIn("replacement", mutant)  # the mutant's own field stays as before
        found = self.fingerprinted(mte_document(replacement=None))
        self.assertEqual(found["fingerprint"]["replacement"], "")

    def test_the_fingerprint_is_of_the_snapshot_with_the_whole_file_as_its_area(self):
        found = self.fingerprinted(mte_document())["fingerprint"]
        self.assertEqual(found["area"], {"kind": "file", "digest": sha256_of(JS_SOURCE)})
        self.assertEqual((found["fragment"], found["replacement"], found["tree"]), ("v > hi", "v >= hi", "a.js"))
        self.assertEqual(found["position"], {"line": 1, "start": 7, "end": 13})
        self.assertEqual((found["mutator"], found["scope"]), ("EqualityOperator", None))
        block = self.fingerprinted(mte_document(location={"start": {"line": 2, "column": 15},
                                                          "end": {"line": 4, "column": 4}}))["fingerprint"]
        self.assertEqual(block["fragment"], "{\n    return hi;\n  }")  # the whole block, its end inside a line

    def test_a_mutant_without_enough_data_has_no_fingerprint(self):
        start = {"line": 2, "column": 7}
        cases = {
            "no end in its location": mte_document(location={"start": start}),
            "an end without a column": mte_document(location={"start": start, "end": {"line": 2}}),
            "no source of the file in the report": mte_document(source=None),
            "the tool's text of the mutated line differs": mte_document(
                source=JS_SOURCE.replace("v > hi", "v > lo")),
            "the tool's text has more indentation": mte_document(source=JS_SOURCE.replace("  if", "    if")),
            "the tool's text differs outside the mutated lines": mte_document(
                source=JS_SOURCE.replace("return v;", "return v + 0;")),
            "the tool's text lacks the last line end": mte_document(source=JS_SOURCE[:-1]),
            "an end past the tool's source": mte_document(location={"start": start, "end": {"line": 40, "column": 1}}),
            "a replacement that is no text (not known)": mte_document(replacement=5),
            "no replacement (not known)": dict(mte_document(), files={"a.js": dict(
                mte_document()["files"]["a.js"], mutants=[{k: v for k, v in mte_document()["files"]["a.js"]
                                                           ["mutants"][0].items() if k != "replacement"}])}),
        }
        for reason, document in cases.items():
            with self.subTest(reason):
                self.assertNotIn("fingerprint", self.fingerprinted(document))
        self.assertIn("fingerprint", self.fingerprinted(mte_document()))  # the control
        # such a mutant leaves the mutants after it in the report as they are
        from progon.adapters import place
        from progon.adapters.mutation import mte_fingerprint, mte_mutants
        document = mte_document(location={"start": start})
        document["files"]["a.js"]["mutants"].append(dict(mte_document()["files"]["a.js"]["mutants"][0], id="2"))
        mutation = {"mutants": mte_mutants(document, "r")[0]}
        mte_fingerprint(mutation, place.Snapshot(str(self.root)))
        self.assertEqual({m["id"]: "fingerprint" in m for m in mutation["mutants"]}, {"1": False, "2": True})

    def test_a_file_whose_text_differs_gives_none_of_its_mutants_a_fingerprint(self):
        from progon.adapters import place
        from progon.adapters.mutation import mte_fingerprint, mte_mutants
        document = mte_document(source=JS_SOURCE.replace("return v;", "return v + 0;"))
        second = dict(document["files"]["a.js"]["mutants"][0], id="2",
                      location={"start": {"line": 3, "column": 12}, "end": {"line": 3, "column": 14}})
        document["files"]["a.js"]["mutants"].append(second)
        (self.root / "b.js").write_text(JS_SOURCE)
        document["files"]["b.js"] = dict(document["files"]["a.js"], source=JS_SOURCE,
                                         mutants=[dict(second, id="3")])
        mutation = {"mutants": mte_mutants(document, "r")[0]}
        mte_fingerprint(mutation, place.Snapshot(str(self.root)))
        self.assertEqual({m["id"]: "fingerprint" in m for m in mutation["mutants"]}, {"1": False, "2": False,
                                                                                    "3": True})

    def test_the_same_start_and_replacement_with_another_end_is_another_fingerprint(self):
        short = self.fingerprinted(mte_document(location={"start": {"line": 2, "column": 7},
                                                          "end": {"line": 2, "column": 8}}))["fingerprint"]
        long = self.fingerprinted(mte_document(location={"start": {"line": 2, "column": 7},
                                                         "end": {"line": 2, "column": 13}}))["fingerprint"]
        self.assertEqual(short["replacement"], long["replacement"])
        self.assertNotEqual(short, long)
        self.assertNotEqual((short["fragment"], short["position"]), (long["fragment"], long["position"]))

    def test_an_edit_of_any_line_of_the_file_changes_its_area(self):
        before = self.fingerprinted(mte_document())["fingerprint"]
        for edited in (JS_SOURCE.replace("return v;", "return v + 0;"), "// a comment\n" + JS_SOURCE[:-1] + " \n"):
            with self.subTest(edited=edited):
                (self.root / "a.js").write_text(edited)
                start_line = 3 if edited.startswith("//") else 2
                after = self.fingerprinted(mte_document(source=edited, location={
                    "start": {"line": start_line, "column": 7}, "end": {"line": start_line, "column": 13}}))
                self.assertEqual(after["fingerprint"]["fragment"], before["fragment"])
                self.assertNotEqual(after["fingerprint"]["area"]["digest"], before["area"]["digest"])


GO_LINE = 'func F(v int) bool { _ = "\u00e9"; return v > 9 }'  # `é` before the mutant: two bytes, one character
JS_LINE = 'const s = "\U0001F600"; if (v > hi) {}'  # an emoji before the mutant: two UTF-16 units, one character


class MteColumnsTest(unittest.TestCase):
    """A tool's columns count what the tool counts (gomutants UTF-8 bytes, StrykerJS UTF-16 units): they become
    characters at the adapter's boundary, the end exclusive, the end of the file included."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)

    def fingerprinted(self, name, text, start, end, columns, replacement="v >= 9"):
        from progon.adapters import place
        from progon.adapters.mutation import mte_fingerprint, mte_mutants
        (self.root / name).write_text(text, encoding="utf-8")
        document = {"files": {name: {"source": text, "mutants": [
            {"id": "1", "mutatorName": "M", "status": "Survived", "replacement": replacement,
             "location": {"start": {"line": start[0], "column": start[1]},
                          "end": {"line": end[0], "column": end[1]}}}]}}}
        mutation = {"mutants": mte_mutants(document, "r", columns=columns)[0]}
        mte_fingerprint(mutation, place.Snapshot(str(self.root)))
        return mutation["mutants"][0].get("fingerprint")

    def test_gomutants_columns_are_utf8_bytes(self):
        from progon.adapters.mutation import UTF8
        found = self.fingerprinted("a.go", "package p\n\n" + GO_LINE + "\n", (3, 39), (3, 44), UTF8)
        self.assertEqual((found["fragment"], found["position"]["start"], found["position"]["end"]),
                         ("v > 9", 38, 43))

    def test_strykerjs_columns_are_utf16_units(self):
        from progon.adapters.mutation import UTF16
        found = self.fingerprinted("a.js", JS_LINE + "\n", (1, 21), (1, 27), UTF16, "v >= hi")
        self.assertEqual((found["fragment"], found["position"]["start"], found["position"]["end"]),
                         ("v > hi", 20, 26))

    def test_a_column_inside_a_character_gives_no_fingerprint(self):
        from progon.adapters.mutation import UTF8, UTF16
        self.assertIsNone(self.fingerprinted("a.go", GO_LINE + "\n", (1, 28), (1, 44), UTF8))  # inside `é`
        self.assertIsNone(self.fingerprinted("a.js", JS_LINE + "\n", (1, 13), (1, 27), UTF16))  # inside the emoji
        # a report's text with a lone surrogate (JSON allows "\\ud800"): no column of it is read as one, and the
        # report's other file keeps its fingerprint
        from progon.adapters import place
        from progon.adapters.mutation import mte_fingerprint, mte_mutants
        (self.root / "c.js").write_text("let v = 1;\n", encoding="utf-8")
        for columns in (UTF8, UTF16):
            with self.subTest(columns):
                document = {"files": {
                    "b.js": {"source": "a\ud800b = 1;\n", "mutants": [
                        {"id": "1", "mutatorName": "M", "status": "Survived", "replacement": "2",
                         "location": {"start": {"line": 1, "column": 9}, "end": {"line": 1, "column": 10}}}]},
                    "c.js": {"source": "let v = 1;\n", "mutants": [
                        {"id": "2", "mutatorName": "M", "status": "Survived", "replacement": "2",
                         "location": {"start": {"line": 1, "column": 9}, "end": {"line": 1, "column": 10}}}]}}}
                mutation = {"mutants": mte_mutants(document, "r", columns=columns)[0]}
                mte_fingerprint(mutation, place.Snapshot(str(self.root)))
                found = {m["id"]: m.get("fingerprint") for m in mutation["mutants"]}
                self.assertIsNone(found["1"])
                self.assertEqual((found["2"]["fragment"], found["2"]["replacement"]), ("1", "2"))

    def test_an_end_at_the_end_of_the_file(self):
        from progon.adapters.mutation import CHARACTERS, UTF16, UTF8
        for columns in (CHARACTERS, UTF8, UTF16):
            with self.subTest(columns):
                found = self.fingerprinted("a.js", JS_SOURCE, (5, 3), (7, 1), columns, "")
                self.assertEqual(found["fragment"], "return v;\n}\n")
                self.assertEqual(found["replacement"], "")
        # from the last line, from column 1, from the end of a line; over lines of other line ends, each kept
        mixed = "a\r\nb\nc\r\nd\n"
        for name, text, start, fragment in (("the last line", JS_SOURCE, (6, 1), "}\n"),
                                            ("from the end of a line", JS_SOURCE, (5, 12), "\n}\n"),
                                            ("four lines of other ends", mixed, (1, 1), mixed)):
            with self.subTest(name):
                end = (len(text.splitlines()) + 1, 1)
                self.assertEqual(self.fingerprinted("a.js", text, start, end, CHARACTERS, "")["fragment"], fragment)


class ChannelAndExportTest(unittest.TestCase):
    """base.channel_decision and Export as an adapter's collect reads them (docs/adapters.md, "Partial results")."""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)

    def test_a_decision_with_bytes_that_are_no_text_is_still_read(self):
        from progon.adapters.base import CHANNEL_FILE, DISABLED, channel_decision
        (self.directory / CHANNEL_FILE).write_bytes(b"disabled: mutmut \xff is no version\n")
        self.assertEqual(channel_decision(self.directory), (DISABLED, "mutmut � is no version"))

    def test_a_file_that_did_not_arrive_is_none(self):
        from progon.adapters.base import Export
        (self.directory / "a.meta").write_text("{}")
        export = Export(sent=True, root=self.directory, marker={"changed": [], "skipped": []})
        self.assertEqual(export.file("a.meta"), self.directory / "a.meta")
        self.assertIsNone(export.file("missing.meta"))

    def test_only_a_changed_file_of_repo_makes_the_export_incomplete(self):
        from progon.adapters.base import Export
        repo = Export(sent=True, root=self.directory, marker={"changed": [{"path": "repo/a.meta"}]})
        self.assertEqual(repo.incomplete_reason(), "1 declared file(s) changed while they were read")
        results = Export(sent=True, root=self.directory, marker={"changed": [{"path": "results/x"}]})
        self.assertIsNone(results.incomplete_reason())


if __name__ == "__main__":
    unittest.main()
