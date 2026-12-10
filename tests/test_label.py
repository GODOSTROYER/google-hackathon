"""label.py: conservative rule proposals, human labels are never overwritten, CSV round trip."""
import csv
import json

import re

import pytest

import label
import synth
from conftest import ROOT, rows_of, run_collect


def base_row(**kw):
    row = {"run_id": "r", "task_id": "t", "measured": True, "score": 0.1, "status": "ok", "kind": "ok",
           "deliverables": [{"path": "/a/b.zip", "present": True, "kind": "file", "valid_zip": True}],
           "deliverable_ok": True, "seconds": 1200, "time_limit_min": 360, "checks": [], "trial_dir": None}
    row.update(kw)
    return row


def test_rules_on_the_full_run(full):
    work, out, _ = full
    assert label.main(["--attempts", str(out), "propose"]) == 0
    rows = {r["task_id"]: r for r in rows_of(out)}
    got = {t: r["failure_code"] for t, r in rows.items()}
    assert got == {
        "data-center-site-model": None,                  # 0.83: not a failure
        "foundation-strategy": None,                     # 0.9
        "pre-application-capacity-response": None,       # 0.5 is not below 0.5
        "lv-cable-sizing": None,                         # unmeasured: outside the taxonomy
        "wind-diaphragm-shear": None,                    # unmeasured
        "seismic-diaphragm-shear": "F6",                 # status "harness: NonZeroAgentExitCodeError"
        "mv-conveyance-study": "F3",                     # failed checks say units / unit conversion
        "heat-rejection-life-cycle-cost": "F4",          # declared deliverable not captured
        "data-hall-mep-routing": "F8",                   # failed check says clash
        "fire-test-validation-memo": "F6",               # harness's FAILURE_SUMMARY: time_exhausted
    }
    assert all(rows[t]["failure_proposed_by"] == "rule" for t, c in got.items() if c)
    assert rows["lv-cable-sizing"]["failure_note"].startswith("unmeasured")
    assert rows["data-center-site-model"]["failure_note"] is None
    assert "units" in " ".join(rows["mv-conveyance-study"]["failure_evidence"])
    assert rows["heat-rejection-life-cycle-cost"]["failure_evidence"][0].startswith("not captured: /filesystem/")
    # the harness's own log is attached to the row
    fire = rows["fire-test-validation-memo"]
    assert fire["harness_failures"] == {"time_exhausted": 1, "tool_call_error": 2}
    assert fire["harness_last_phase"] == "verify"
    assert "harness_failures" not in rows["mv-conveyance-study"]       # no FAILURE_SUMMARY line in its serve.log


def test_propose_single_rules():
    assert label.propose(base_row(status="harness: AgentTimeoutError; graded again from its deliverables"))[0] == "F6"
    assert label.propose(base_row(status="harness: ContextWindowExceededError"))[0] == "F6"
    assert label.propose(base_row(status="harness: AgentSafetyRefusalError"))[0] == "F10"
    assert label.propose(base_row(deliverable_ok=False, deliverables=[
        {"path": "/a/b.zip", "present": True, "kind": "file", "valid_zip": False}]))[0] == "F4"
    assert label.propose(base_row(seconds=21500))[0] == "F6"            # 358 of 360 minutes
    assert label.propose(base_row(seconds=20000))[0] is None
    checks = [{"name": "section_4", "passed": False, "note": "load schedule not provided"},
              {"name": "section_5", "passed": False, "note": "short-circuit study omitted"},
              {"name": "x", "passed": False, "note": "kN vs kip"}]
    assert label.propose(base_row(checks=checks))[0] == "F5"            # two F5 matches beat one F3
    # a check that passed, or whose state is unknown, is never evidence
    assert label.propose(base_row(checks=[{"name": "units", "passed": True, "note": ""},
                                          {"name": "clash", "passed": None, "note": ""}]))[0] is None
    assert label.propose(base_row(harness_failures={"tool_call_error": 3, "mcp_schema_misread": 2}))[0] == "F7"
    assert label.propose(base_row(harness_failures={"tool_call_error": 4}))[0] is None
    assert label.propose(base_row(harness_failures={"model_refusal": 1}))[0] == "F10"
    # no mechanical evidence: no code, and never F1, F2 or F9
    code, note, _ = label.propose(base_row(checks=[{"name": "beam_size", "passed": False, "note": "expected W18x35"}]))
    assert code is None and "human" in note
    assert label.propose(base_row(measured=False, score=0.0))[0] is None


def test_final_message_rule(tmp_path):
    (tmp_path / "deliverables").mkdir()
    (tmp_path / "deliverables" / "final_message.md").write_text("Could you please provide the soil report?")
    assert label.propose(base_row(trial_dir=str(tmp_path)))[0] == "F10"
    (tmp_path / "deliverables" / "final_message.md").write_text("Wrote calc.xlsx and memo.docx to /app/files.")
    assert label.propose(base_row(trial_dir=str(tmp_path)))[0] is None


def test_failure_summary_in_the_harness_shape():
    """The payload harness/phases/failure_log.py summarise() prints: counts are under counts_by_category."""
    real = synth.failure_summary({"time_exhausted": 1, "tool_call_error": 2}, stopped_by="hard_stop")
    assert "categories" not in real and isinstance(real["failures"], int)
    assert label.category_counts(real) == {"time_exhausted": 1, "tool_call_error": 2}
    row = base_row(harness_failures=label.category_counts(real))
    assert label.propose(row)[0] == "F6"
    assert label.category_counts(synth.failure_summary({})) == {}
    row = base_row(harness_failures=label.category_counts(synth.failure_summary({"tool_call_error": 5})))
    assert label.propose(row)[0] == "F7"


def test_harness_still_prints_the_keys_the_parsers_read():
    """Guards against the harness renaming its stdout payloads (skipped when the entry is not next to the devkit)."""
    harness = ROOT.parent / "ple-harness" / "harness"
    if not (harness / "phases" / "failure_log.py").exists():
        pytest.skip("entry repo not found")
    flog = (harness / "phases" / "failure_log.py").read_text()
    assert '"counts_by_category"' in flog and '"FAILURE_SUMMARY "' in flog
    assert set(re.findall(r'"(\w+)":', flog)) >= {"counts_by_category", "counts_by_stage", "stopped_by", "counters"}
    orch = (harness / "orchestrator.py").read_text()
    assert '_stdout("PHASE", ' in orch and '{"phase": name' in orch
    model = (harness / "model.py").read_text()
    assert '"USAGE " + json.dumps(row' in model
    assert '{"input_tokens": total, "output_tokens": output, "cache_read_tokens": cached}' in model


def test_category_counts_shapes():
    assert label.category_counts({"categories": {"unit_error": 2}, "total": 2}) == {"unit_error": 2}
    assert label.category_counts({"unit_error": 2, "time_exhausted": 1}) == {"unit_error": 2, "time_exhausted": 1}
    assert label.category_counts([{"category": "unit_error"}, {"category": "unit_error"}, {"stage": "x"}]) == {"unit_error": 2}
    assert label.category_counts({"failures": [{"category": "protocol_error"}]}) == {"protocol_error": 1}
    assert label.category_counts("nonsense") == {} and label.category_counts({"a": "b"}) == {}


def test_human_labels_are_never_overwritten_and_survive_recollect(full):
    work, out, _ = full
    assert label.main(["--attempts", str(out), "set", "--run", "full-20261210-201500", "--task", "mv-conveyance-study",
                       "--code", "f1", "--note", "read the wrong feeder schedule"]) == 0
    assert label.main(["--attempts", str(out), "propose"]) == 0
    r = {x["task_id"]: x for x in rows_of(out)}["mv-conveyance-study"]
    assert (r["failure_code"], r["failure_proposed_by"], r["failure_note"]) == ("F1", "human", "read the wrong feeder schedule")
    # a legacy row with a code and no author counts as a human's
    rows = rows_of(out)
    for x in rows:
        if x["task_id"] == "data-hall-mep-routing":
            x["failure_code"], x["failure_proposed_by"] = "F2", None
    out.write_text("".join(json.dumps(x) + "\n" for x in rows))
    assert label.main(["--attempts", str(out), "propose"]) == 0
    assert run_collect(work, "--all")[0] == 0               # re-collecting the run keeps the labels
    rows = {x["task_id"]: x for x in rows_of(out)}
    assert rows["data-hall-mep-routing"]["failure_code"] == "F2"
    assert rows["mv-conveyance-study"]["failure_code"] == "F1"
    assert rows["heat-rejection-life-cycle-cost"]["failure_code"] == "F4"
    assert label.main(["--attempts", str(out), "set", "--run", "full-20261210-201500", "--task", "nope", "--code", "F1"]) == 2
    assert label.main(["--attempts", str(out), "set", "--run", "full-20261210-201500", "--task", "lv-cable-sizing",
                       "--code", "F11"]) == 2


def test_sample_csv_round_trip_and_summary(full, capsys):
    work, out, _ = full
    assert label.main(["--attempts", str(out), "propose"]) == 0
    sample = work / "devlog" / "label_sample.csv"
    assert label.main(["--attempts", str(out), "sample", "--n", "3", "--seed", "1", "--out", str(sample)]) == 0
    lines = list(csv.DictReader(sample.open()))
    assert len(lines) == 3 and all(l["human_code"] == "" for l in lines)
    assert all(float(l["score"]) < 0.5 and l["trial_dir"] for l in lines)
    assert label.main(["--attempts", str(out), "sample", "--n", "30", "--out", str(sample)]) == 0
    lines = list(csv.DictReader(sample.open()))
    assert len(lines) == 5                                   # all five failed, measured attempts
    for l in lines:                                          # the human agrees with one rule label, corrects another
        if l["task_id"] == "mv-conveyance-study":
            l["human_code"], l["human_note"] = "F3", "confirmed: kip used as kN"
        if l["task_id"] == "fire-test-validation-memo":
            l["human_code"], l["human_note"] = "f9", "never compared the memo against the test report"
        if l["task_id"] == "data-hall-mep-routing":
            l["human_code"] = "F99"
    with sample.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=label.SAMPLE_COLUMNS)
        w.writeheader()
        w.writerows(lines)
    assert label.main(["--attempts", str(out), "import", str(sample)]) == 1      # the F99 line is refused
    rows = {x["task_id"]: x for x in rows_of(out)}
    assert rows["fire-test-validation-memo"]["failure_code"] == "F9"
    assert rows["fire-test-validation-memo"]["failure_rule_code"] == "F6"
    assert rows["fire-test-validation-memo"]["failure_proposed_by"] == "human"
    assert rows["mv-conveyance-study"]["failure_rule_code"] == "F3"
    assert rows["data-hall-mep-routing"]["failure_proposed_by"] == "rule"
    capsys.readouterr()
    assert label.main(["--attempts", str(out), "summary"]) == 0
    text = capsys.readouterr().out
    assert "| claude-opus-5-5 | 5 | 1 | 1 | 1 | 1 | 1 |" in text         # F3 F4 F6 F8 F9, one each
    assert "| mechanical | 3 |" in text and "Rule vs human on the re-read sample: 1/2 agree." in text
    assert "2 unmeasured attempts are not in these tables" in text
