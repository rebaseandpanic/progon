"""`progon show <run>`: the way the run's sources reached its VM, the `upload` its state.json records."""

import contextlib
import io
import json
import unittest
from unittest import mock

from progon import model, store
from progon.cli import main
from tests.test_cli import SummaryTailCase

NOW = 1800000000.0  # the clock both outputs of a comparison are read at: a live run's figures follow it

STORE = {"via": "source_store", "manifest_files": 120, "sent_files": 3, "sent_bytes": 40960}
RECORDS = [  # (the record, the line it shows as)
    (STORE, "upload: source store, 120 files, 3 sent (40 KiB)"),
    ({"via": "source_store", "manifest_files": 9, "sent_files": 2, "sent_bytes": 12},
     "upload: source store, 9 files, 2 sent (12 B)"),
    ({"via": "archive", "reason": "no_feature"}, "upload: archive (no_feature)"),
    ({"via": "archive", "reason": "client_off"}, "upload: archive (client_off)"),
    ({"via": "archive", "reason": "miss"}, "upload: archive (miss)"),
    ({"via": "archive", "reason": "fallback", "code": "source_store_unavailable"},
     "upload: archive (fallback source_store_unavailable)"),
    ({"via": "unknown"}, "upload: unknown"),
    # the way read from the VM after lost answers: no counts, none shown as 0; a measured 0 is shown
    ({"via": "source_store"}, "upload: source store"),
    ({"via": "source_store", "manifest_files": 9}, "upload: source store, 9 files"),
    ({"via": "source_store", "manifest_files": 9, "sent_files": 0, "sent_bytes": 0},
     "upload: source store, 9 files, 0 sent (0 B)"),
    ({"via": "archive"}, "upload: archive"),
    # what is no count is left out as one the record lacks: true is not 1, a text or a negative number no count
    ({"via": "source_store", "manifest_files": True, "sent_files": -1, "sent_bytes": 5}, "upload: source store"),
    ({"via": "source_store", "manifest_files": "9", "sent_files": 2, "sent_bytes": False},
     "upload: source store, 2 sent"),
    # bytes below 1 KiB as bytes, from 1 KiB on as the run cache writes sizes
    ({"via": "source_store", "manifest_files": 9, "sent_files": 1, "sent_bytes": 1023},
     "upload: source store, 9 files, 1 sent (1023 B)"),
    ({"via": "source_store", "manifest_files": 9, "sent_files": 1, "sent_bytes": 1024},
     "upload: source store, 9 files, 1 sent (1 KiB)"),
]
# The summary a run without a context shows as written (tests.test_acceptance.Runs, `with_context=False`).
SUMMARY = "progon demo mutation: GREEN\nsurvived 0\n"


class ShowUploadCase(SummaryTailCase):
    """A finished mutation run `demo-a` with a failed and a skipped test, a group `demo-g` of two finished parts and a
    running run `demo-r`: one set of records, read with and without `upload` in their states."""

    def setUp(self):
        super().setUp()
        self.run_dir = self.run_of("demo-a", [self.mutant(1), self.mutant(2, "Timeout"),
                                              self.mutant(3, "RuntimeError")])
        report = model.read_report(self.run_dir / "report.json")
        report["results"]["tests"] = [model.new_test("t_fail", model.FAILED, ["s"], message="boom"),
                                      model.new_test("t_skip", model.SKIPPED, ["s"], message="not here")]
        model.write_report(self.run_dir / "report.json", report)
        self.group("demo-g", [("finished", [self.mutant(1)]), ("finished", [self.mutant(2)])])
        self.parts = [self.runs.config.runs_dir / ("demo-g-p%d" % number) for number in (1, 2)]
        for part in self.parts:
            self.finished(part)
        self.running = self.add_run("demo-r", [self.mutant(1, "Pending")], status="running")
        self.plain = self.runs.run("demo-p", "finished", [self.mutant(1)], with_context=False)
        (self.plain / "summary.txt").write_text(SUMMARY)

    def output(self, *argv):
        """(exit code, stdout, stderr) of `progon <argv>`."""
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("time.time", return_value=NOW), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def record(self, run_dir, upload):
        store.update_state(run_dir, upload=upload)


class ShowUploadLineTest(ShowUploadCase):
    """The full forms of `show` of a run and of a part: the line last in the text, the key in the JSON."""

    def test_the_text_ends_with_the_way_the_sources_went(self):
        for run_dir in (self.run_dir, self.parts[0]):
            before = self.output("show", run_dir.name)
            report = (run_dir / "report.json").read_bytes()
            for upload, line in RECORDS:
                with self.subTest(run=run_dir.name, upload=upload):
                    self.record(run_dir, upload)
                    code, out, err = self.output("show", run_dir.name)
                    self.assertEqual((code, err), (before[0], ""))
                    # the summary as before, the line after it: never between the first line and `source:`
                    self.assertEqual(out, before[1] + line + "\n")
                    self.assertEqual((run_dir / "report.json").read_bytes(), report)

    def test_the_line_follows_the_summary_as_written(self):
        for upload, line in RECORDS:
            with self.subTest(upload=upload):
                self.record(self.plain, upload)
                self.assertEqual(self.output("show", "demo-p"), (0, SUMMARY + line + "\n", ""))

    def test_the_json_has_the_record_as_its_key(self):
        for run_dir in (self.run_dir, self.parts[0]):
            report = (run_dir / "report.json").read_bytes()
            for upload, _ in RECORDS:
                with self.subTest(run=run_dir.name, upload=upload):
                    self.record(run_dir, upload)
                    code, out, err = self.output("show", run_dir.name, "--json")
                    self.assertEqual((code, err), (0, ""))
                    self.assertEqual(json.loads(out), dict(json.loads(report), upload=upload))
                    self.assertEqual((run_dir / "report.json").read_bytes(), report)


    def test_a_field_that_is_no_record_shows_as_none(self):
        # a state.json whose `upload` is not an object (edited, or written by no client): show as without the field
        for upload in ("archive", ["source_store"], 3):
            with self.subTest(upload=upload):
                self.record(self.plain, upload)
                self.assertEqual(self.output("show", "demo-p"), (0, SUMMARY, ""))
                code, out, err = self.output("show", "demo-p", "--json")
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(json.loads(out), json.loads((self.plain / "report.json").read_text()))


class ShowWithoutUploadTest(ShowUploadCase):
    """A record without `upload` shows as today; with it, every other form is the same as without."""

    FORMS = [
        ("show", "demo-g"), ("show", "demo-g", "--json"),
        ("show", "demo-a", "--failed"), ("show", "demo-a", "--failed", "--json"),
        ("show", "demo-a", "--infra"), ("show", "demo-a", "--infra", "--json"),
        ("show", "demo-a", "--survived"), ("show", "demo-a", "--survived", "--json"),
        ("show", "demo-a", "--skipped"), ("show", "demo-a", "--skipped", "--json"),
        ("show", "demo-a", "--timeouts"), ("show", "demo-a", "--timeouts", "--json"),
        ("show", "demo-a", "--errors"), ("show", "demo-a", "--errors", "--json"),
        ("show", "demo-a", "--accepted"), ("show", "demo-a", "--accepted", "--json"),
        ("show", "demo-a", "--build-log"),
        ("show", "demo-a", "t_fail"), ("show", "demo-a", "t_fail", "--json"),
        ("show", "demo-r", "--failed"), ("show", "demo-r", "--failed", "--json"),
        ("show", "demo-r", "--infra"), ("show", "demo-r", "--infra", "--json"),
        ("show", "demo-r", "--survived"), ("show", "demo-r", "--survived", "--json"),
        ("status", "demo-a"), ("status", "demo-a", "--json"),
        ("status", "demo-g"), ("status", "demo-g", "--json"),
        ("status", "demo-r"), ("status", "demo-r", "--json"),
        ("wait", "demo-a"), ("wait", "demo-g"),
    ]

    def test_a_record_without_the_field_shows_as_today(self):
        # the summary as written and report.json as stored: references no code of show makes
        self.assertNotIn("upload", store.read_state(self.plain))
        self.assertEqual(self.output("show", "demo-p"), (0, SUMMARY, ""))
        code, out, err = self.output("show", "demo-p", "--json")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out), json.loads((self.plain / "report.json").read_text()))
        for run_dir in (self.run_dir, self.parts[0]):
            with self.subTest(run=run_dir.name):
                code, out, err = self.output("show", run_dir.name)
                self.assertEqual((code, err), (0, ""))
                self.assertTrue(out.startswith("progon "), out)
                self.assertFalse([line for line in out.splitlines() if line.startswith("upload:")])
                code, out, err = self.output("show", run_dir.name, "--json")
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(json.loads(out), json.loads((run_dir / "report.json").read_text()))

    def test_every_other_form_is_the_same_with_the_field(self):
        files = [path for run_dir in [self.run_dir, self.running] + self.parts
                 for path in sorted(run_dir.iterdir()) if path.name not in ("state.json",)]
        before = {form: self.output(*form) for form in self.FORMS}
        written = {path: path.read_bytes() for path in files if path.is_file()}
        for run_dir in [self.run_dir, self.running] + self.parts:
            self.record(run_dir, STORE)
        for form in self.FORMS:
            with self.subTest(form=" ".join(form)):
                code, out, err = before[form]
                # each form answers what it shows, not an error both outputs would share
                self.assertEqual((code in (0, 1), err), (True, ""), out)
                self.assertTrue(out.strip(), form)
                if "--json" in form:
                    json.loads(out)
                self.assertEqual(self.output(*form), before[form])
        # the summary and report.json of each run are the files they were
        self.assertEqual({path: path.read_bytes() for path in written}, written)


if __name__ == "__main__":
    unittest.main()
