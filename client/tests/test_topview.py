"""The text of `progon top`: the header, LOAD, RUNNING NOW, WAITING FOR QUOTA, WEEK and TOP 7 DAYS, coloured and
plain."""

import re
import unittest

from progon import top, topview
from tests.test_top import (ALL, DATES, Clock, Vm, announced, day, distribution, error, grant, host, reply, shot,
                            week_reply)

GREEN, YELLOW, RED, RESET = "\x1b[32m", "\x1b[33m", "\x1b[31m", "\x1b[0m"
SGR = re.compile(r"\x1b\[[0-9;]*m")


def plain(model):
    return topview.frame(model, color=False)


def coloured(model, width=None):
    return topview.frame(model, color=True, width=width)


def line_of(lines, start):
    found = [line for line in lines if line.startswith(start)]
    if len(found) != 1:
        raise AssertionError("%d lines start with %r in:\n%s" % (len(found), start, "\n".join(lines)))
    return found[0]


def after(lines, title):
    """The lines of a block, from the one after its title to the next empty line."""
    index = lines.index(title) + 1
    end = lines.index("", index) if "" in lines[index:] else len(lines)
    return lines[index:end]


def load_line(lines, label):
    """The LOAD line of a VM: the lines after the title of LOAD, up to the empty one."""
    return line_of(after(lines, lines[2]), label + " ")


def cycled(*vms, wall="2026-12-15T12:07:00Z"):
    clock = Clock(wall)
    return top.cycle(list(vms), top.WeekCache(), clock), clock


class MarksTest(unittest.TestCase):
    """Row 50: every mark is in the plain text, which holds no escape sequence; colour adds only SGR."""

    def model(self):
        vm1 = Vm("vm1", reply(host=host(load1=12.4, cores=8), room_disk=0, draining={"reason": "r", "since": "x"},
                              grants=[grant("late", overdue="lease"), grant("run", owner="b/x=1", started=4000,
                                                                              timeout=4000)],
                              waiting="?"),
                 week_reply(days={0: day(DATES[0], state="none"), 1: day(DATES[1], 3, state="partial")}))
        # neither VM gives good announcements: WAITING is unknown (vm2 keeps RUNNING incomplete with its grants)
        vm2 = Vm("vm2", reply(grants="?", waiting="?"), week_reply(days={0: day(DATES[0], state="none")}))
        return cycled(vm1, vm2)[0]

    def test_the_plain_frame_has_every_mark_and_no_escape(self):
        text = "\n".join(plain(self.model()))
        self.assertNotIn("\x1b", text)
        for mark in ("!", "OVERLOAD", "overdue", "~", "?", "unknown", "incomplete", "drained"):
            with self.subTest(mark=mark):
                self.assertIn(mark, text)

    def test_the_coloured_frame_is_the_plain_one_with_sgr(self):
        model = self.model()
        lines = coloured(model)
        self.assertTrue(any("\x1b[" in line for line in lines))
        self.assertEqual([SGR.sub("", line) for line in lines], plain(model))


class LoadTest(unittest.TestCase):
    """Row 51: the header and the LOAD lines, by the state of each VM's load part."""

    def vm1(self, color=False, **changes):
        changes.setdefault("host", host(load1=2))
        frame = shot(reply(**changes), wall="2026-12-15T12:07:00Z")
        return load_line(topview.frame(frame, color=color), "vm1")

    def test_the_header_and_the_title_of_load(self):
        lines = plain(shot(reply(), wall="2026-12-15T12:07:41Z"))
        self.assertTrue(lines[0].startswith("progon top "))
        self.assertTrue(lines[0].endswith("15.12 · 12:07 UTC"))
        self.assertEqual(len(lines[0]), 76)
        self.assertEqual(lines[1], "")
        self.assertTrue(lines[2].startswith("LOAD (host)"))

    def test_the_columns_of_a_line(self):
        self.assertEqual(self.vm1(),
                         "vm1   █████░░░░░░░░░░░░░░░   25%    2 of 8   20 of 32 GB    65%       0")

    def test_cpu_its_bar_and_overload(self):
        line = self.vm1(host=host(load1=12.4, cores=8))
        self.assertIn("█" * 20 + "  155%", line)
        self.assertIn("12 of 8", line)
        self.assertTrue(line.endswith("   OVERLOAD"), line)
        line = self.vm1(host=host(load1=2.96, cores=8))
        self.assertIn("█" * 7 + "░" * 13 + "   37%", line)
        self.assertNotIn("OVERLOAD", line)
        self.assertNotIn("OVERLOAD", self.vm1(host=host(load1=8.0, cores=8)))
        self.assertIn("OVERLOAD", self.vm1(host=host(load1=8.08, cores=8)))

    def test_memory_in_whole_gib(self):
        line = self.vm1(host=host(memory_total_mib=32768, memory_available_mib=12288.5))
        self.assertIn("20 of 32 GB", line)
        self.assertIn("2 of 2 GB", self.vm1(host=host(memory_total_mib=1536, memory_available_mib=0)))

    def test_disk_as_df_counts_it_rounded_up(self):
        self.assertIn(" 91%", self.vm1(host=host(disk_total_mib=1000, disk_free_mib=98, disk_available_mib=98)))
        self.assertIn(" 95%", self.vm1(host=host(disk_total_mib=102400, disk_free_mib=10240,
                                                 disk_available_mib=5120)))
        self.assertIn("  0%", self.vm1(host=host(disk_total_mib=0, disk_free_mib=0, disk_available_mib=0)))
        self.assertIn(" 100%", self.vm1(host=host(disk_total_mib=1, disk_free_mib=0, disk_available_mib=0)))

    def test_the_disk_mark_runs_and_drained(self):
        disk = host(disk_total_mib=1000, disk_free_mib=500, disk_available_mib=500)
        self.assertIn("50% !", self.vm1(host=disk, room_disk=0))
        self.assertNotIn("!", self.vm1(host=disk, room_disk=1))
        self.assertTrue(self.vm1(active=7).rstrip().endswith(" 7"))
        self.assertTrue(self.vm1(active=-1).endswith("%" + " " * 8))
        self.assertTrue(self.vm1(draining={"reason": "r", "since": "x"}).endswith("drained"))
        self.assertNotIn("drained", self.vm1())

    def test_a_disk_refusal_younger_than_a_day_closes_the_line_in_red(self):
        refusal = {"code": "insufficient_disk", "at": "2026-12-15T11:00:00Z", "fs": "root"}
        self.assertTrue(self.vm1(disk_refusal=refusal).endswith(
            "   disk refused 1 h 7 m ago: insufficient_disk on root"))
        self.assertTrue(self.vm1(True, disk_refusal=refusal).endswith(
            RED + "disk refused 1 h 7 m ago: insufficient_disk on root" + RESET))
        self.assertTrue(self.vm1(disk_refusal=dict(refusal, fs=None)).endswith("ago: insufficient_disk"))
        self.assertNotIn("disk refused", self.vm1(disk_refusal=dict(refusal, at="2026-12-14T12:07:00Z")))
        self.assertIn("disk refused 23 h 59 m ago", self.vm1(disk_refusal=dict(refusal, at="2026-12-14T12:08:00Z")))
        self.assertNotIn("disk refused", self.vm1(disk_refusal=refusal, now=None))
        self.assertNotIn("disk refused", self.vm1())

    def test_a_disk_refusal_also_closes_a_line_without_load(self):
        refusal = {"code": "image_disk_full", "at": "2026-12-15T12:00:00Z", "fs": "docker"}
        line = self.vm1(host=None, disk_refusal=refusal)
        self.assertTrue(line.startswith("vm1   bad reply"), line)
        self.assertTrue(line.endswith("   disk refused 7 m ago: image_disk_full on docker"), line)

    def test_colours_by_the_whole_percent(self):
        for percent, colour in ((69, GREEN), (70, YELLOW), (89, YELLOW), (90, RED)):
            with self.subTest(percent=percent):
                line = self.vm1(True, host=host(load1=percent, cores=100, disk_total_mib=100,
                                                disk_free_mib=100 - percent, disk_available_mib=100 - percent))
                self.assertIn(colour + topview.FULL, line)
                self.assertIn("%s%5d%%" % (colour, percent), line)
                self.assertIn("%s%d%%%s" % (colour, percent, RESET), line)
        line = self.vm1(True, host=host(load1=12.4, cores=8), room_disk=0)
        self.assertIn(RED + "!" + RESET, line)
        self.assertIn(RED + "OVERLOAD" + RESET, line)

    def test_a_line_by_the_state_of_its_load_part(self):
        old = [name for name in ALL if name != "pool_status"]
        cases = [(reply(features=old, active=3), "vm1   server too old for top (needs pool_status)", "3"),
                 (reply(host=None, active=4), "vm1   bad reply", "4"),
                 (error("ssh_failed", "ssh: down"), "vm1   no answer: ssh: down", None),
                 (error("state_corrupt"), "vm1   error: state_corrupt", None)]
        for answer, start, runs in cases:
            with self.subTest(start):
                line = load_line(plain(shot(answer)), "vm1")
                self.assertTrue(line.startswith(start), line)
                if runs is not None:
                    self.assertTrue(line.endswith(" " + runs), line)
        line = load_line(plain(shot(reply(grants="?", waiting="?"))), "vm1")
        self.assertIn("%", line)


class RunningTextTest(unittest.TestCase):
    """Row 52: RUNNING NOW as text."""

    def rows(self, *answers, color=False):
        return after(topview.frame(shot(*answers), color=color), "RUNNING NOW")

    def test_the_columns_and_a_folded_row(self):
        lines = self.rows(reply(grants=[grant("a", started=120), grant("b", started=1320),
                                        grant("c", started=600)]))
        self.assertEqual(lines[0].split(), ["VM", "PROJECT", "KIND", "FOR", "CPU", "MEMORY", "REPO", "WHOSE"])
        self.assertEqual(lines[1].split(), ["vm1", "demo", "unit", "×3", "2–22", "m", "6", "6", "GB", "demo",
                                            "01234567", "(claude)"])
        header, row = lines
        # PROJECT, KIND, FOR, REPO and WHOSE start under their titles; CPU and MEMORY end under theirs
        self.assertEqual(row.index("demo"), header.index("PROJECT"))
        self.assertEqual(row.index("unit"), header.index("KIND"))
        self.assertEqual(row.index("2–22"), header.index("FOR"))
        self.assertTrue(row[:header.index("CPU") + len("CPU")].endswith(" 6"), row)
        self.assertTrue(row[:header.index("MEMORY") + len("MEMORY")].endswith(" 6 GB"), row)
        self.assertEqual(row[header.index("REPO"):header.index("WHOSE")].rstrip(), "demo")
        self.assertEqual(row[header.index("WHOSE"):], "01234567 (claude)")

    def test_the_parts_of_for(self):
        rows = {
            "2–22 m, 1 done, 1 prep, 1 overdue": [grant("a", started=120), grant("b", started=1320),
                                                  grant("c", state="exited", started=600),
                                                  grant("d", state="offered", created=30),
                                                  grant("e", overdue="lease")],
            "prep 2–5 m": [grant("a", state="offered", created=120), grant("b", state="offered", created=300)],
            "overdue": [grant("a", overdue="activation", state="offered")],
            "15 m done": [grant("a", state="exited", started=900)],
            "prep 5 m": [grant("a", state="offered", created=300)],
            "2–10 m, 1 done": [grant("a", started=120), grant("b", state="exited", started=600)],
        }
        for text, grants in rows.items():
            with self.subTest(text):
                self.assertIn("  %s  " % text, self.rows(reply(grants=grants))[1])
        folded = self.rows(reply(grants=rows["2–10 m, 1 done"]))[1]
        self.assertIn(" unit ×2 ", folded)
        self.assertNotIn("×", self.rows(reply(grants=[grant()]))[1])

    def test_durations_and_ranges(self):
        self.assertEqual([topview.duration(s) for s in (0, 59, 60, 3599, 3600, 7140, 86399, 86400, 90000, 90061)],
                         ["0 s", "59 s", "1 m", "59 m", "1 h 0 m", "1 h 59 m", "23 h 59 m", "1 d 0 h", "1 d 1 h",
                          "1 d 1 h"])
        self.assertEqual([topview.span(pair) for pair in ([120, 1320], [60, 3599], [30, 120], [600, 7200],
                                                          [300, 300], [60, 3600])],
                         ["2–22 m", "1–59 m", "30 s–2 m", "10 m–2 h 0 m", "5 m", "1 m–1 h 0 m"])

    def test_cpu_as_it_is_and_memory_in_gb(self):
        whole = self.rows(reply(grants=[grant(cpu=2, memory=2048)]))[1]
        self.assertIn("  2   ", whole)
        self.assertNotIn("2.0", whole)
        self.assertIn(" 1.234 ", self.rows(reply(grants=[grant(cpu=1.234)]))[1])
        self.assertIn(" 2 GB ", whole)
        self.assertIn(" 1.5 GB ", self.rows(reply(grants=[grant(memory=1536)]))[1])
        self.assertIn(" 100 GB ", self.rows(reply(grants=[grant(memory=102400)]))[1])
        self.assertIn(" 1.1 GB ", self.rows(reply(grants=[grant(memory=1100)]))[1])
        # a folded sum of fractions that lands a hair below a whole number prints as that number
        self.assertEqual(topview.number(0.9999999999999999), "1")

    def test_out_of_range_folded_resources_keep_other_cells_and_rows(self):
        for large in (10 ** 308, 1e308):
            with self.subTest(type=type(large).__name__):
                lines = self.rows(reply(grants=[
                    grant("cpu-a", project="large-cpu", cpu=large),
                    grant("cpu-b", project="large-cpu", cpu=large),
                    grant("mem-a", project="large-memory", memory=large),
                    grant("mem-b", project="large-memory", memory=large),
                    grant("normal", project="healthy"),
                ]))
                rows = {line.split()[1]: line.split() for line in lines[1:]}
                self.assertEqual(list(rows), ["large-memory", "healthy", "large-cpu"])
                self.assertEqual(rows["large-cpu"][6:9], ["?", "4", "GB"])
                self.assertEqual(rows["large-memory"][6:8], ["4", "?"])
                self.assertEqual(rows["healthy"][5:8], ["2", "2", "GB"])

    def test_yellow_past_an_hour_and_the_red_mark(self):
        line = self.rows(reply(grants=[grant(started=3700, timeout=4000)]), color=True)[1]
        self.assertIn(YELLOW + "1 h 1 m" + RESET, line)
        self.assertIn(" " + RED + "!" + RESET, line)
        line = self.rows(reply(grants=[grant(started=3600, timeout=None)]), color=True)[1]
        self.assertNotIn(YELLOW, line)
        self.assertNotIn("!", line)
        line = self.rows(reply(grants=[grant(overdue="activation", state="offered")]), color=True)[1]
        self.assertIn(RED + "overdue" + RESET, line)

    def test_none_unknown_and_incomplete(self):
        self.assertEqual(self.rows(reply()), ["none"])
        self.assertEqual(self.rows(reply(grants="?")), ["unknown", "incomplete: vm1 (bad reply)"])
        self.assertEqual(self.rows(reply(), reply(grants="?"), reply(features=["stats"])),
                         ["none", "incomplete: vm2 (bad reply), vm3 (server too old)"])


class WaitingTextTest(unittest.TestCase):
    """Row 53: WAITING FOR QUOTA as text."""

    def rows(self, *answers):
        return after(plain(shot(*answers)), "WAITING FOR QUOTA")

    def test_an_item_with_its_fractional_cpu(self):
        item = announced(cpu=1.234, waited=360)
        item["memory_mib"] = 2048
        line = self.rows(reply(waiting=[item]))[0]
        self.assertEqual(line.split(), ["demo", "unit", "waits", "6", "m", "needs", "1.234", "CPU", "2", "GB",
                                        "01234567", "(claude)"])
        # in the columns of RUNNING NOW: PROJECT at 6, KIND at 26, FOR at 40
        self.assertEqual((line.index("demo"), line.index("unit"), line.index("waits")), (6, 26, 40))
        self.assertEqual(line.index("needs"), 53)

    def test_none_unknown_and_incomplete(self):
        self.assertEqual(self.rows(reply()), ["none"])
        self.assertEqual(self.rows(reply(waiting="?")), ["unknown", "incomplete: vm1"])
        lines = self.rows(reply(waiting=[announced()]), reply(incomplete=True), reply(grants="?"))
        self.assertEqual(lines[1:], ["incomplete: vm2, vm3"])
        self.assertEqual(self.rows(reply(incomplete=True)), ["incomplete: vm1"])


class WeekTextTest(unittest.TestCase):
    """Row 54: WEEK and TOP 7 DAYS as text."""

    def week(self, *vms):
        model, _ = cycled(*vms)
        return plain(model)

    def days(self, lines):
        return [line for line in lines if re.match(r"\d\d\.12 ", line)]

    def test_8_days_bars_and_numbers(self):
        lines = self.week(Vm("vm1", week=week_reply(capacity=8, days={
            0: day(DATES[0], state="none"), 1: day(DATES[1], 95.6, wait=distribution([[7, 1]])),
            2: day(DATES[2], 300), 3: day(DATES[3], 12, state="partial", reasons=["skipped_lines"]),
            5: day(DATES[5], 192)})))
        days = self.days(lines)
        self.assertEqual([line[:5] for line in days], ["08.12", "09.12", "10.12", "11.12", "12.12", "13.12",
                                                       "14.12", "15.12"])
        self.assertNotIn("█", days[0])
        self.assertNotIn("░", days[0])
        self.assertEqual(days[0].split(), ["08.12", "?", "?"])
        self.assertEqual(days[1].split(), ["09.12", "█" * 10 + "░" * 10, "96", "7", "s"])
        self.assertEqual(days[2].split(), ["10.12", "█" * 20, "300", "—"])
        self.assertEqual(days[3].split(), ["11.12", "█" + "░" * 19, "12~", "—"])
        self.assertEqual(days[4].split(), ["12.12", "░" * 20, "0", "—"])
        self.assertEqual(days[5].split(), ["13.12", "█" * 20, "192", "—"])  # 8 CPU × 24 h: exactly full

    def test_no_bar_without_capacity(self):
        days = self.days(self.week(Vm("vm1", week=week_reply(capacity=0, days={7: day(DATES[7], 40)}))))
        self.assertEqual(days[7].split(), ["15.12", "40", "—"])
        days = self.days(self.week(Vm("vm1", week=week_reply(capacity=1, days={7: day(DATES[7], 12)}))))
        self.assertEqual(days[7].split(), ["15.12", "█" * 10 + "░" * 10, "12", "—"])

    def test_partial_day_keeps_its_marker_when_only_wait_can_be_shown(self):
        days = {7: day(DATES[7], 1e308, wait=distribution([[7, 1]]))}
        partial = {7: day(DATES[7], 1e308, state="partial", reasons=["skipped_lines"])}
        lines = self.week(Vm("vm1", week=week_reply(days=days)), Vm("vm2", week=week_reply(days=partial)))
        self.assertEqual(self.days(lines)[7].split(), ["15.12", "?~", "7", "s"])

    def test_the_header_names_the_vms_left_out(self):
        lines = self.week(Vm("vm1"), Vm("vm2", error("ssh_failed")), Vm("vm3", week=error("ssh_failed")),
                          Vm("vm4", reply(features=[name for name in ALL if name != "stats_week"])),
                          Vm("vm5", week={"ok": True, "format": 1, "week": {}}), Vm("vm6", week=error("state_corrupt")))
        header = line_of(lines, "WEEK")
        # US-5: not every VM, so the header names how many and the age of the oldest data shown (all of now)
        self.assertTrue(header.endswith("(1 of 6 VMs, oldest data 0 s old; vm2 not asked, vm3 no answer, "
                                        "vm4 server too old, vm5 bad reply, vm6 error: state_corrupt)"), header)
        self.assertEqual(len(self.days(lines)), 8)

    def test_the_header_tells_old_data_and_is_silent_when_all_are_fresh(self):
        vm = Vm("vm1")
        cache, clock = top.WeekCache(), Clock("2026-12-15T12:07:00Z")
        header = line_of(plain(top.cycle([vm], cache, clock)), "WEEK")
        self.assertEqual(header, "WEEK            CPU·h (requested)            quota wait, p95")
        vm.status_outcome = error("ssh_failed")
        clock.advance(400)
        header = line_of(plain(top.cycle([vm], cache, clock)), "WEEK")
        self.assertTrue(header.endswith("(1 of 1 VMs, oldest data 6 m old)"), header)

    def test_unknown_without_a_vm_shown(self):
        lines = self.week(Vm("vm1", week=error("state_corrupt")), Vm("vm2", error("ssh_failed")))
        self.assertIn("unknown (0 of 2 VMs)", lines)
        self.assertEqual(self.days(lines), [])
        self.assertEqual(line_of(lines, "TOP 7 DAYS"), "TOP 7 DAYS, CPU·h    unknown")

    def test_the_top_line(self):
        projects = [("api", 1237.4), ("backend-mutation", 633), ("backend", 569), ("tool", 460), ("web", 146),
                    ("rest", 1)]
        lines = self.week(Vm("vm1", week=week_reply(projects=projects)))
        line = line_of(lines, "TOP 7 DAYS")
        self.assertEqual(line, "TOP 7 DAYS, CPU·h    api 1237 · backend-mutation 633 · backend 569 · tool 460 · "
                               "web 146")
        self.assertEqual(lines[lines.index(line) - 1], "")
        line = line_of(self.week(Vm("vm1", week=week_reply(projects=[("api", 3)], top_state="partial",
                                                           top_reasons=["before_data"]))), "TOP 7 DAYS")
        self.assertEqual(line, "TOP 7 DAYS, CPU·h    api 3 ~")
        self.assertEqual(line_of(self.week(Vm("vm1")), "TOP 7 DAYS"), "TOP 7 DAYS, CPU·h    none")


class WidthTest(unittest.TestCase):
    """Row 55: a coloured frame is cut to the terminal's width; a plain one never."""

    def model(self):
        return shot(reply(host=host(load1=12.4), room_disk=0,
                          grants=[grant(project="a-very-long-project-name-" * 3, started=4000, timeout=4000)]))

    def test_the_coloured_lines_fit_and_end_with_a_reset(self):
        lines = coloured(self.model(), width=40)
        for line in lines:
            with self.subTest(line=line):
                self.assertLessEqual(len(SGR.sub("", line)), 40)
                self.assertNotIn("\x1b", SGR.sub("", line))
                if "\x1b" in line:
                    self.assertTrue(line.endswith(RESET))
        self.assertEqual(max(len(SGR.sub("", line)) for line in lines), 40)
        # wider than every line: nothing is cut
        self.assertEqual([SGR.sub("", line) for line in coloured(self.model(), width=200)], plain(self.model()))

    def test_plain_and_no_width_are_never_cut(self):
        model = self.model()
        long = [line for line in plain(model) if len(line) > 100]
        self.assertTrue(long)
        self.assertIn("a-very-long-project-name-" * 3 + " unit", long[0])
        self.assertEqual(topview.frame(model, color=False, width=40), plain(model))
        self.assertEqual([SGR.sub("", line) for line in coloured(model)], plain(model))


class SameDataTest(unittest.TestCase):
    """Row 56: the text and the `--json` document of one model show the same numbers."""

    def test_the_numbers_of_the_text_are_those_of_the_document(self):
        model, _ = cycled(
            Vm("vm1", reply(host=host(load1=1), grants=[grant()], waiting=[announced(owner="you/x=1", waited=420)],
                            active=5),
               week_reply(days={7: day(DATES[7], 47.6)}, projects=[("api", 12.2), ("web", 3)])),
            Vm("vm2", reply(host=host(load1=1), active=2),
               week_reply(days={7: day(DATES[7], 10)}, projects=[("api", 1)])),
            Vm("vm3", reply(host=host(load1=1)), error("ssh_failed")))
        lines = plain(model)
        document = top.document(model, "/r")
        self.assertEqual(document["week"]["days"][7]["cpu_hours"], 57.6)
        self.assertEqual(self.days_today(lines), "58")
        self.assertEqual(document["top"]["projects"], [
            {"project": "api", "cpu_hours": 13.2}, {"project": "web", "cpu_hours": 3}])
        self.assertEqual(line_of(lines, "TOP 7 DAYS"), "TOP 7 DAYS, CPU·h    api 13 · web 3")
        self.assertEqual(document["waiting"]["items"][0]["waited_seconds"], 420)
        waiting = after(lines, "WAITING FOR QUOTA")[0]
        self.assertIn("waits 7 m", waiting)
        for entry in document["vms"]:
            self.assertTrue(load_line(lines, entry["vm"]).endswith(" %d" % entry["active_grants"]))
        self.assertEqual([(vm["vm"], vm["age_seconds"]) for vm in document["week"]["vms"]], [("vm1", 0), ("vm2", 0)])
        self.assertTrue(line_of(lines, "WEEK").endswith("(2 of 3 VMs, oldest data 0 s old; vm3 no answer)"))

    @staticmethod
    def days_today(lines):
        return line_of(lines, "15.12 ").split()[2]


if __name__ == "__main__":
    unittest.main()
