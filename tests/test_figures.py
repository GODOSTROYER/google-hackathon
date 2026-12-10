"""figures.py: draws from data only, refuses to draw without it (synthetic data, temp dirs)."""
import csv

import pytest

pytest.importorskip("matplotlib")

import figures  # noqa: E402
import label  # noqa: E402
import synth  # noqa: E402
from conftest import rows_of, run_collect  # noqa: E402


def made(out_dir):
    return sorted(p.name for p in out_dir.iterdir()) if out_dir.exists() else []


def test_no_data_means_no_figure(tmp_path, capsys):
    out_dir = tmp_path / "figs"
    assert figures.main(["all", "--attempts", str(tmp_path / "none.jsonl"), "--out-dir", str(out_dir)]) == 2
    assert "nothing to draw" in capsys.readouterr().err and made(out_dir) == []
    (tmp_path / "empty.jsonl").write_text("")
    assert figures.main(["score-cost", "--attempts", str(tmp_path / "empty.jsonl"), "--out-dir", str(out_dir)]) == 2
    assert made(out_dir) == []


def test_score_cost_figure_and_frontier(matrix, tmp_path):
    _, out, _ = matrix
    out_dir = tmp_path / "figs"
    assert figures.main(["score-cost", "--attempts", str(out), "--out-dir", str(out_dir)]) == 0
    assert made(out_dir) == ["score_vs_cost.caption.txt", "score_vs_cost.csv", "score_vs_cost.png", "score_vs_cost.svg"]
    table = list(csv.DictReader((out_dir / "score_vs_cost.csv").open()))
    ours = {r["name"]: r for r in table if r["series"] == "ours"}
    assert ours["A-claude-opus-5-5"]["cost_usd_per_task"] == "3.9000" and ours["A-claude-opus-5-5"]["mean_score"] == "0.5500"
    assert {n for n, r in ours.items() if r["on_our_frontier"] == "yes"} == {
        "A-gpt-oss-120b", "A-gemini-3.8-flash", "A-claude-opus-5-5"}
    refs = [r for r in table if r["series"] == "reference"]
    assert len(refs) > 50 and any(r["name"] == "Gemini 4 Argon / claude-code" and r["mean_score"] == "0.4730" for r in refs)
    svg = (out_dir / "score_vs_cost.svg").read_text()
    assert "unconfirmed (third-party)" in svg and "ple-bench.com/leaderboard" in svg
    assert "unconfirmed (third-party)" in (out_dir / "score_vs_cost.caption.txt").read_text()
    assert (out_dir / "score_vs_cost.png").stat().st_size > 10_000


def test_reference_points_come_from_the_copied_csv():
    refs = figures.reference_points("test")
    names = {r["model"] for r in refs}
    assert "Gemini 4 Neon" in names and "Grok 4.7" not in names and "HARNESS AVERAGE (21 models)" not in names
    assert all(r["cost"] > 0 for r in refs)                   # rows the leaderboard shows without a cost are left out
    assert "Grok 4.7" in {r["model"] for r in figures.reference_points("dev", "all")}
    assert figures.reference_points("dev", ref_dir="/nonexistent") == []


def test_failures_figure_needs_labels(full, tmp_path, capsys):
    _, out, _ = full
    out_dir = tmp_path / "figs"
    assert figures.main(["failures", "--attempts", str(out), "--out-dir", str(out_dir)]) == 2
    assert "label.py propose" in capsys.readouterr().err and made(out_dir) == []
    assert label.main(["--attempts", str(out), "propose"]) == 0
    assert figures.main(["failures", "--attempts", str(out), "--out-dir", str(out_dir)]) == 0
    table = list(csv.DictReader((out_dir / "failure_codes.csv").open()))
    by_model = {(r["group"], r["failure_code"]): int(r["attempts"]) for r in table if r["group_by"] == "model"}
    assert by_model == {("claude-opus-5-5", "F3"): 1, ("claude-opus-5-5", "F4"): 1, ("claude-opus-5-5", "F6"): 2,
                        ("claude-opus-5-5", "F8"): 1}
    by_disc = {(r["group"], r["failure_code"]): int(r["attempts"]) for r in table if r["group_by"] == "discipline"}
    assert by_disc[("mechanical", "F4")] == 1 and by_disc[("structural", "F6")] == 1 and sum(by_disc.values()) == 5
    caption = (out_dir / "failure_codes.caption.txt").read_text()
    assert "n = 5" in caption and "5 are rule proposals" in caption and "0 labels were assigned or confirmed by a person" in caption


def test_plateau_rule():
    def rungs(scores, turns=(40, 80, 160, 320)):
        return [{"turns": t, "score": s} for t, s in zip(turns, scores)]
    idx, gains = figures.plateau(rungs([0.30, 0.40, 0.405, 0.43]))
    assert idx == 2 and gains[0] is None and gains[1:] == pytest.approx([0.10, 0.005, 0.025])
    assert figures.plateau(rungs([0.30, 0.32, 0.34, 0.36]))[0] is None            # every doubling adds >= 0.01
    assert figures.plateau(rungs([0.30, 0.29, 0.50, 0.60]))[0] == 1               # a drop is below the threshold too
    # the gain is per doubling: a x4 step of +0.018 is +0.009 per doubling
    idx, gains = figures.plateau(rungs([0.30, 0.318], turns=(40, 160)))
    assert idx == 1 and gains[1] == pytest.approx(0.009)


def budget_runs(work, model="google-cloud/gemini-3.8-flash", scores=(0.30, 0.40, 0.405, 0.43)):
    tasks = synth.CORE8[:4]
    for turns, mean in zip((40, 80, 160, 320), scores):
        per_task = dict(zip(tasks, [mean + 0.1, mean - 0.1, mean + 0.05, mean - 0.05]))
        cid = f"C-{model.split('/')[1]}-turns-{turns:03d}"
        synth.make_run(work / "runs", f"{cid}-20261210-201500",
                       synth.simple_specs(per_task, tokens=(turns * 20_000, turns * 12_000, turns * 500)),
                       model=model, cell=synth.make_cell(cid, model, "C", max_turns=turns))
    return run_collect(work, "--all")[1]


def test_budget_curve(work, tmp_path, capsys):
    out = budget_runs(work)
    out_dir = tmp_path / "figs"
    assert figures.main(["budget", "--attempts", str(out), "--out-dir", str(out_dir)]) == 0
    text = capsys.readouterr().out
    assert "Plateau: 160 turns, the first rung whose gain over the previous rung is below 0.01" in text
    assert "Last step (160 to 320 turns, x2): +0.025 score for +" in text
    table = list(csv.DictReader((out_dir / "budget_curve.csv").open()))
    assert [r["max_turns"] for r in table] == ["40", "80", "160", "320"]
    assert [r["plateau"] for r in table] == ["", "", "yes", ""]
    assert [r["mean_score"] for r in table] == ["0.3000", "0.4000", "0.4050", "0.4300"]
    # 40 turns: 0.8M input of which 0.48M cached, 20k output on Flash = 0.32*0.75 + 0.48*0.075 + 0.02*3.75
    assert float(table[0]["cost_usd_per_task"]) == pytest.approx(0.351)
    assert table[2]["gain_per_doubling"] == "0.0050"
    caption = (out_dir / "budget_curve.caption.txt").read_text()
    assert "first rung whose gain over the previous rung is below 0.01 per doubling of max_turns" in caption
    assert "Last step (160 to 320 turns" in caption
    assert "plateau at 160 turns" in (out_dir / "budget_curve.svg").read_text()


def test_budget_needs_two_rungs_and_one_model(work, matrix, tmp_path, capsys):
    _, out, _ = matrix                                         # stage A/B cells only: no stage C rung at all
    out_dir = tmp_path / "figs"
    assert figures.main(["budget", "--attempts", str(out), "--out-dir", str(out_dir)]) == 2
    assert "needs at least two" in capsys.readouterr().err and made(out_dir) == []
    budget_runs(work)
    out = budget_runs(work, model="google-cloud/claude-opus-5-5")
    assert figures.main(["budget", "--attempts", str(out), "--out-dir", str(out_dir)]) == 2
    assert "pass --model" in capsys.readouterr().err and made(out_dir) == []
    assert figures.main(["budget", "--attempts", str(out), "--out-dir", str(out_dir), "--model", "claude-opus-5-5"]) == 0


def test_score_cost_by_model_uses_one_stage_and_pools_replicates(matrix, work):
    _, out, _ = matrix
    rows = rows_of(out)
    by_model = {n: (c, s, k) for c, s, n, k in figures.score_cost_data(rows, "model")}
    # opus = its stage A cell (3.90, 0.55), not the average with the stage B cache-off cell (6.75, 0.5375)
    assert by_model["claude-opus-5-5"] == (pytest.approx(3.90), pytest.approx(0.55), 8)
    pooled = {n: (c, s) for c, s, n, _ in figures.score_cost_data(rows, "model", cells="*claude-opus*")}
    assert pooled == {"claude-opus-5-5": (pytest.approx(6.75), pytest.approx(0.5375))}
    assert figures.score_cost_data(rows, "model", stage="D") == []
    # by cell: -r1 / -r2 are one point
    twice = rows + [dict(r, cell_id="D-y-r1", run_id="a") for r in rows[:8]] + [dict(r, cell_id="D-y-r2", run_id="b") for r in rows[:8]]
    names = {n for _, _, n, _ in figures.score_cost_data(twice, "cell")}
    assert "D-y" in names and not {"D-y-r1", "D-y-r2"} & names
