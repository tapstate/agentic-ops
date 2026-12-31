"""脱敏快照的只读分析与反例。"""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from internal.experience import analyse, example, MCP_PROPERTY


class ExperienceTests(unittest.TestCase):
    def setUp(self):
        self.data = example()
        self.left, self.right = self.data["tasks"]

    def test_read_only_cli(self):
        tool = Path(__file__).resolve().parents[1] / "experience.py"
        command = [sys.executable, "-B", str(tool)]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.json"
            raw = subprocess.check_output(command + ["--example"], cwd=directory)
            path.write_bytes(raw)
            report = json.loads(subprocess.check_output(command + ["--input", str(path)], cwd=directory))
            self.assertEqual(raw, path.read_bytes())
            self.assertEqual([path], list(path.parent.iterdir()))
            self.assertEqual((10, 8, .2), (report["baseline_median"], report["candidate_median"], report["relative_reduction"]))
            self.assertTrue(report["concerns"])
            self.assertNotIn("baseline-1", str(report))

    def test_backfill_then_takeover_order_and_evidence(self):
        records = self.right["events"]
        records.append({"id": "change", "kind": "backfill", "at": "2026-12-01T16:50+08:00",
                        "change_ref": "history/1", "assistance_ref": "comment/2", "source_ref": "issue", "version": "v2"})

        def view():
            return analyse(self.data)["tasks"][self.right["id"]]

        self.assertEqual("正式接管", view()["participation"])
        self.assertEqual("change", view()["timeline"][0]["id"])
        self.assertEqual("history/1", view()["timeline"][0]["change_ref"])
        self.assertEqual("comment/2", view()["timeline"][0]["assistance_ref"])
        del records[1]["run_id"]
        self.assertEqual("待核实", view()["participation"])
        del records[1:3]
        self.assertEqual("仅协助补录", view()["participation"])
        del records[1]["assistance_ref"]
        self.assertEqual("待核实", view()["participation"])
        records.pop()
        self.assertEqual("无可核实记录", view()["participation"])
        self.right["history_complete"] = False
        self.assertEqual("待核实", view()["participation"])

    def test_disagreeing_takeover_origins_do_not_enter_pairs(self):
        origin = self.right["events"][1]
        other = dict(origin, id="takeover-2", source_ref="history/2", begin_at="2026-12-01T17:01:55+08:00")
        self.right["events"].append(other)
        self.assertTrue(analyse(self.data)["pairs"])  # 同一 UTC 分钟
        for change in ({"station": "another"}, {"begin_at": "2026-12-01T09:02Z"}):
            with self.subTest(change):
                self.right["events"][-1] = dict(other, **change)
                report = analyse(self.data)
                view = report["tasks"][self.right["id"]]
                self.assertEqual("待核实", view["participation"])
                self.assertEqual([origin["run_id"]], view["conflicting_runs"])
                self.assertFalse(view["traceable"])
                self.assertFalse(report["pairs"])
                self.assertEqual(1, report["groups"]["candidate"]["counts"]["enrolled"])
        self.right["events"][-1] = dict(other, run_id="new", station="another")
        report = analyse(self.data)
        origins = [event for event in report["tasks"][self.right["id"]]["timeline"] if event["kind"] == "takeover"]
        self.assertEqual([origin, self.right["events"][-1]], [{k: row[k] for k in origin} for row in origins])
        self.assertTrue(report["pairs"])
        self.right["history_complete"] = False
        self.assertEqual("待核实", analyse(self.data)["tasks"][self.right["id"]]["participation"])

    def test_distinguish_retries_conflicts_and_independent_requests(self):
        events = self.right["events"]
        events.extend([deepcopy(events[0]), dict(events[0], id="q2", at=None)])
        self.data["tasks"].append(deepcopy(self.right))
        report = analyse(self.data)
        self.assertEqual(1, report["duplicate_inputs"])
        self.assertEqual(1, report["groups"]["candidate"]["counts"]["retries"])
        session = next(s for s in report["session_cost"] if s["group"] == "candidate")
        self.assertEqual((2, 1, 180), (session["requests"], session["advice_seconds"]["n"], session["advice_seconds"]["median"]))
        self.assertIsNone(session["dialog_seconds"]["median"])
        events[0]["version"] = "v3"
        with self.assertRaises(ValueError):
            analyse(self.data)
        self.data["tasks"].pop()
        info = analyse(self.data)["tasks"][self.right["id"]]
        self.assertEqual((1, "待核实"), (info["conflicting_events"], info["participation"]))

    def test_optional_switching_cost_and_reply_reasons_do_not_count_retries(self):
        events = self.right["events"]
        events[0].pop("extra_projects")
        events.append(dict(events[0]))
        reply = dict(id="r1", kind="reply", reason="acceptance", source_ref="fixture:确认")
        events.extend([reply, dict(reply), dict(reply, id="r2", reason=None)])
        self.right["comment_ids"] = ["12", "12", "34"]
        report = analyse(self.data)
        group = next(s for s in report["session_cost"] if s["group"] == "candidate")
        self.assertEqual({"n": 0, "unknown": 1, "total": None}, group["extra_projects"])
        self.assertEqual(0, group["manual_directory_changes"]["total"])
        self.assertEqual(1, group["repeated_inputs"]["total"])
        row = report["tasks"][self.right["id"]]
        self.assertEqual(2, row["new_comments"])
        self.assertEqual({"acceptance": 1, "unknown": 1}, row["reply_reasons"])

    def test_request_elapsed_and_union_of_explicit_waits(self):
        events = self.right["events"]
        row = events[0]
        row["waits"].extend([{"start": "2026-12-01T17:10+08:00", "end": "2026-12-01T09:15Z"},
                             {"start": "2026-12-01T09:11Z", "end": "2026-12-01T09:12Z"},
                             {"start": "2026-12-01T10:00Z", "end": "2026-12-01T10:05Z"}])
        events.extend([deepcopy(row), dict(row, id="no-start", at=None),
                       dict(row, id="partial", required_prs={"one": row["accepted_at"], "two": None},
                            waits=[{"start": row["at"]}], accepted_at="2026-11-30T00:00Z", jira_synced_at=None)])
        group = next(s for s in analyse(self.data)["session_cost"] if s["group"] == "candidate")
        self.assertEqual(3, group["requests"])
        for name, minutes in (("wait", 15), ("accepted", 30), ("all_prs_merged", 105), ("jira_synced", 120)):
            self.assertEqual({"n": 1, "unknown": 2, "median": minutes * 60, "p90": minutes * 60}, group[name + "_seconds"])
        row["waits"] = []
        del events[-3:]
        events.append(dict(row, id="missing", waits=None))
        group = next(s for s in analyse(self.data)["session_cost"] if s["group"] == "candidate")
        self.assertEqual((1, 1, 0), tuple(group["wait_seconds"][k] for k in ("n", "unknown", "median")))

    def test_followup_uses_distinct_exposures_and_only_full_windows(self):
        windows = self.right["followup"]
        windows["returns"]["events"] = ["2026-12-01T09:12Z", "2026-12-02T09:11Z"]
        windows["reopens"]["events"] = ["2026-12-31T11:00Z"]  # 窗口终点
        windows["escapes"]["observed_until"] = "2026-12-31T12:59Z"
        self.data["tasks"].extend([dict(self.right, id="absent", pair=None, effort={}, followup={}),
                                   dict(self.right, id="before", pair=None, effort={},
                                        followup={"escapes": {"exposed": False}})])
        report = analyse(self.data)
        self.assertEqual(30, report["observation_days"])
        group = report["groups"]["candidate"]["followup"]
        self.assertEqual((1, 1, 1), tuple(group["returns"][k] for k in ("n", "affected", "rate")))
        self.assertEqual(0, group["reopens"]["rate"])
        self.assertEqual({"unexposed": 1, "pending": 1, "unknown": 1, "clear": 0,
                          "affected": 0, "n": 0, "rate": None}, group["escapes"])
        self.data["observation_days"] = 1
        windows["returns"]["events"] = ["2026-12-01T09:10Z"]  # 先于首次提审
        del windows["reopens"]["events"]
        windows["escapes"]["events"] = ["2026-12-02T20:59+08:00"]
        view = analyse(self.data)["tasks"][self.right["id"]]
        self.assertEqual({"returns": "unknown", "reopens": "unknown", "escapes": "affected",
                          "recurrences": "clear"}, view["followup"])
        del self.right["quality_review_ref"]
        self.assertEqual("unknown", analyse(self.data)["tasks"][self.right["id"]]["followup"]["escapes"])
        self.data["observation_days"] = 0
        with self.assertRaisesRegex(ValueError, "观察天数"):
            analyse(self.data)

    def test_mixed_missing_or_mismatched_versions_excluded_from_pairs_only(self):
        for version in ("v1", None, "unread"):
            with self.subTest(version):
                self.right["events"][-1]["version"] = version
                report = analyse(self.data)
                self.assertEqual(1, report["groups"]["candidate"]["counts"]["enrolled"])
                self.assertEqual(int(bool(version)), report["groups"]["candidate"]["counts"]["mixed"])
                self.assertFalse(report["pairs"])
                self.assertIsNone(report["relative_reduction"])

    def test_no_consent_or_unsupported_zero_not_derived_from_worklogs(self):
        for field, value in (("consent_ref", ""), ("complete", False), ("source_ref", None), ("intervals", [])):
            with self.subTest(field):
                data = example()
                data["tasks"][0]["effort"][field] = value
                report = analyse(data)
                self.assertIsNone(report["groups"]["baseline"]["observed_minutes"])
                self.assertEqual(0, report["groups"]["baseline"]["observation_coverage"])
                self.assertIsNone(report["paired_median_saved"])
        self.left["effort"].update(intervals=[], zero_ref="确认未投入")
        report = analyse(self.data)
        self.assertIsNone(report["relative_reduction"])
        self.assertEqual(-8, report["paired_median_saved"])

    def test_merge_same_person_overlap_and_exclude_ambiguous_cross_task_overlap(self):
        interval = self.left["effort"]["intervals"][0]
        self.left["effort"]["intervals"].append(dict(interval, start="2026-12-01T09:05Z", end="2026-12-01T09:16Z"))
        self.assertEqual(16, analyse(self.data)["baseline_median"])
        self.right["effort"]["intervals"][0]["person"] = interval["person"]
        report = analyse(self.data)
        self.assertTrue(all(item["overlapping"] and item["minutes"] is None for item in report["tasks"].values()))
        self.assertFalse(report["pairs"])

    def test_stage_and_field_coverage(self):
        self.left["required_stages"].append("验证")
        fields = self.left["fields"]
        fields.extend([dict(fields[0], id="not_due", due=False), dict(fields[0], id="unknown", applicable=None),
                       dict(fields[0], id="unread", state="unread"), dict(fields[0], id="stale", current=False),
                       dict(fields[0], id="placeholder", state="placeholder"), dict(fields[0], id="missing", state="missing"),
                       dict(fields[0], id="unchecked", readback_ref=None)])
        report = analyse(self.data)
        info = report["tasks"][self.left["id"]]
        self.assertEqual(["验证"], info["missing_stages"])
        self.assertFalse(info["traceable"])
        self.assertEqual({"unknown": "unknown_scope", "unread": "unread", "stale": "unverified",
                          "placeholder": "placeholder", "missing": "missing", "unchecked": "unverified"}, info["field_gaps"])
        self.assertEqual(1 / 6, report["groups"]["baseline"]["valid_field_rate"])
        fields.append(dict(fields[0], state="missing"))
        self.assertIsNone(analyse(self.data)["groups"]["baseline"]["valid_field_rate"])

    def test_skip_status_acceptance_old_candidate_zero_tests_are_not_passes(self):
        case = self.right["checks"][0]
        self.right["checks"].extend([dict(case, id="skip", result="skipped", status_accept_ref="jira"),
                                     dict(case, id="zero", executed_count=0), dict(case, id="old", executed_candidate="old"),
                                     dict(case, id="missing", source_ref=None), dict(case, id="fail", result="fail")])
        case["first_failure_ref"] = "report-1"
        report = analyse(self.data)
        group = report["groups"]["candidate"]
        self.assertEqual((3, 1, 1), tuple(group["checks"][name] for name in ("unknown", "skipped", "first_failure")))
        self.assertEqual({"passed": 1 / 6, "executed": 2 / 6, "status_accepted": 1 / 6, "human_accepted": 5 / 6},
                         group["check_rates"])
        self.assertTrue(any("质量" in msg for msg in report["concerns"]))

    def test_property_collision_and_missing_ownership(self):
        worklogs = self.right["worklogs"]
        worklogs.extend([dict(worklogs[0], id="2"), dict(worklogs[0], id="3", properties=[]),
                         dict(worklogs[0], id="4", properties=[{"key": MCP_PROPERTY, "value": {"id": "c"*64}}])])
        group = analyse(self.data)["groups"]["candidate"]
        self.assertEqual(1 / 4, group["worklog_attribution"])
        self.assertEqual(1, group["worklog_seconds"]["conflicts"])
        self.assertEqual(8, group["observed_minutes"])

    def test_conflicting_worklog_is_not_zero_and_only_affects_its_group(self):
        row = self.right["worklogs"][0]
        self.right["worklogs"] = [dict(row, timeSpentSeconds=n) for n in (60, 120)]
        groups = analyse(self.data)["groups"]
        self.assertIsNone(groups["candidate"]["worklog_seconds"]["visible"])
        self.assertIsNone(groups["candidate"]["worklog_attribution"])
        self.assertEqual(600, groups["baseline"]["worklog_seconds"]["visible"])
        self.right["worklogs"] = []
        self.assertEqual(0, analyse(self.data)["groups"]["candidate"]["worklog_seconds"]["visible"])

    def test_session_rates_only_count_verified_outcomes(self):
        def summary():
            return next(row for row in analyse(self.data)["session_cost"] if row["group"] == "candidate")

        request = self.right["events"][0]
        request.pop("direct")
        request["handoff_started"] = True
        missing = summary()
        for key in ("direct", "resumed"):
            self.assertEqual(0, missing[key + "_known"])
            self.assertEqual(1, missing[key + "_unknown"])
            self.assertIsNone(missing[key + "_rate"])
        self.right["events"].extend([
            dict(request, id="direct", direct=True, handoff_started=False),
            dict(request, id="fallback", direct=False, handoff_resumed=True),
            dict(request, id="incomplete", direct=1, handoff_resumed=False),
        ])
        mixed = summary()
        self.assertEqual((4, 2, 2, 0.5), tuple(mixed[k] for k in
                         ("needs_station", "direct_known", "direct_unknown", "direct_rate")))
        self.assertEqual((3, 2, 1, 0.5), tuple(mixed[k] for k in
                         ("handoffs", "resumed_known", "resumed_unknown", "resumed_rate")))

    def test_conflicting_values_for_one_worklog_make_group_denominator_unknown(self):
        rows = self.right["worklogs"]
        rows.append(deepcopy(rows[0]))
        self.assertEqual(1, analyse(self.data)["groups"]["candidate"]["worklog_attribution"])
        rows.extend(dict(rows[0], id="other", properties=[], timeSpentSeconds=n) for n in (500, 1000))
        report = analyse(self.data)
        group = report["groups"]["candidate"]
        self.assertEqual(1, group["worklog_seconds"]["conflicting_entries"])
        self.assertIsNone(group["worklog_seconds"]["visible"])
        self.assertEqual(600, group["worklog_seconds"]["verified_subtotal"])
        self.assertEqual(600, group["worklog_seconds"]["attributed"])
        self.assertIsNone(group["worklog_attribution"])
        self.assertEqual(1, report["groups"]["baseline"]["worklog_attribution"])
        self.assertTrue(any("工时记录" in msg for msg in report["concerns"]))

    def test_savings_do_not_hide_field_or_acceptance_evidence_loss(self):
        self.data["tasks"] = []
        for index in range(20):
            for task in example()["tasks"]:
                task["id"] += str(index)
                task["pair"] = str(index)
                task["effort"]["intervals"][0]["person"] = task["id"]
                task["events"][1]["run_id"] = task["id"]
                self.data["tasks"].append(task)
        self.assertEqual([], analyse(self.data)["concerns"])
        for task in self.data["tasks"]:
            if task["group"] == "candidate":
                task["fields"][0]["state"] = "placeholder"
                del task["checks"][0]["human_accept_ref"]
        report = analyse(self.data)
        self.assertEqual(.2, report["relative_reduction"])
        group = report["groups"]["candidate"]
        self.assertEqual(0, group["valid_field_rate"])
        self.assertEqual(0, group["check_rates"]["human_accepted"])
        self.assertEqual(20, group["checks"]["human_accept_unverified"])
        self.assertEqual(20, group["checks"]["pass"])
        self.assertTrue(any("字段" in msg and "下降" in msg for msg in report["concerns"]))
        self.assertTrue(any("研发验收" in msg and "下降" in msg for msg in report["concerns"]))
        for task in self.data["tasks"]:
            if task["group"] == "candidate":
                del task["fields"]
                task["checks"] = []
        report = analyse(self.data)
        self.assertIsNone(report["groups"]["candidate"]["valid_field_rate"])
        self.assertIsNone(report["groups"]["candidate"]["check_rates"]["human_accepted"])
        self.assertTrue(any("字段" in msg and "缺证" in msg for msg in report["concerns"]))
        self.assertFalse(any("下降" in msg for msg in report["concerns"]))

    def test_cancelled_unfinished_and_unknown_remain_enrolled(self):
        self.right["outcome"] = "cancelled"
        self.data["tasks"].extend([dict(self.right, id="open", pair=None, outcome="unfinished", effort={}),
                                   dict(self.right, id="unread", pair=None, outcome_ref=None, effort={})])
        report = analyse(self.data)
        self.assertEqual(0, report["groups"]["candidate"]["completion"])
        self.assertEqual(1 / 3, report["groups"]["candidate"]["observation_coverage"])
        self.assertEqual(8, report["groups"]["candidate"]["unfinished_observed_minutes"])
        self.assertFalse(report["pairs"])
        self.assertIn("同期限完成率下降", report["concerns"])

    def test_original_workflow_requires_its_own_evidence(self):
        self.left["events"] = []
        self.assertEqual([], analyse(self.data)["pairs"])
        self.data["versions"]["baseline"] = "original-v1"
        self.left["events"] = [{"id": "1", "kind": "original", "source_ref": "原有流程观察",
                              "at": "2026-12-01T09:00Z", "stage": "方案", "result": "已确认", "version": "original-v1"}]
        report = analyse(self.data)
        self.assertEqual(1, len(report["pairs"]))
        self.assertEqual("已核实原有方式", report["tasks"][self.left["id"]]["participation"])
        self.left["events"].append(self.right["events"][1])
        self.assertFalse(analyse(self.data)["pairs"])

    def test_medians_hide_slower_majority_and_increased_total(self):
        self.data["tasks"] = []
        for index, durations in enumerate(((10, 11), (25, 15), (26, 57))):
            for task, minutes in zip(example()["tasks"], durations):
                task["id"] += str(index)
                task["pair"] = str(index)
                task["effort"]["intervals"][0].update(person=task["id"], end=f"2026-12-01T09:{minutes:02d}Z")
                self.data["tasks"].append(task)
        report = analyse(self.data)
        self.assertEqual(.4, report["relative_reduction"])
        self.assertEqual(2 / 3, report["slower_share"])
        self.assertEqual(-1, report["paired_median_saved"])
        self.assertEqual(-22, report["total_saved"])
        self.assertTrue(any("总投入" in msg for msg in report["concerns"]))


if __name__ == "__main__":
    unittest.main()
