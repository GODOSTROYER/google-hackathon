"""Shared fixtures. All data is synthetic and lives in pytest temp dirs (see synth.py)."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "devlog"))
sys.path.insert(0, str(ROOT / "tests"))

import collect  # noqa: E402
import synth  # noqa: E402

PRICES = ROOT / "devlog" / "prices.toml"


def rows_of(path):
    return [json.loads(l) for l in Path(path).read_text().splitlines() if l.strip()]


def run_collect(tmp, *extra, runs="runs"):
    """collect.py --all over tmp/runs into tmp/devlog/attempts.jsonl; returns (exit code, attempts path)."""
    out = tmp / "devlog" / "attempts.jsonl"
    code = collect.main(["--runs-dir", str(tmp / runs), "--dev-set", str(tmp / "dev_set.yaml"),
                         "--prices", str(PRICES), "--out", str(out), *extra])
    return code, out


@pytest.fixture
def work(tmp_path):
    """A temp workspace with a dev_set.yaml and an empty runs/ dir."""
    synth.write_dev_set(tmp_path / "dev_set.yaml")
    (tmp_path / "runs").mkdir()
    return tmp_path


@pytest.fixture
def full(work):
    """The ten-task run that covers every special case, collected once."""
    synth.make_run(work / "runs", "full-20261210-201500", synth.full_specs(),
                   cell=synth.make_cell("A-claude-opus-5-5"))
    code, out = run_collect(work, "--all")
    assert code == 0
    return work, out, {r["task_id"]: r for r in rows_of(out)}


@pytest.fixture
def matrix(work):
    """Several small cells for report / stats / figures tests: {cell_id: {task: score}}."""
    t = synth.CORE8
    cells = {
        "A-claude-opus-5-5": ("google-cloud/claude-opus-5-5", "A", dict(zip(t, [0.9, 0.8, 0.6, 0.4, 0.5, 0.3, 0.7, 0.2])),
                              (2_000_000, 1_500_000, 80_000), {}),
        "A-gemini-3.8-flash": ("google-cloud/gemini-3.8-flash", "A", dict(zip(t, [0.5, 0.4, 0.2, 0.1, 0.3, 0.0, 0.4, 0.1])),
                               (3_000_000, 2_000_000, 100_000), {}),
        "A-gpt-oss-120b": ("google-cloud/gpt-oss-120b", "A", dict(zip(t, [0.1, 0.0, 0.0, 0.0, 0.1, 0.0, 0.2, 0.0])),
                           (1_000_000, 0, 50_000), {}),
        # dominated: costs more than opus and scores less
        "B-claude-opus-5-5-cache-off": ("google-cloud/claude-opus-5-5", "B",
                                        dict(zip(t, [0.9, 0.7, 0.6, 0.4, 0.5, 0.3, 0.6, 0.2])),
                                        (2_000_000, 0, 80_000), {"cache": False}),
    }
    for cid, (model, stage, scores, tokens, knobs) in cells.items():
        synth.make_run(work / "runs", f"{cid}-20261210-201500", synth.simple_specs(scores, tokens), model=model,
                       cell=synth.make_cell(cid, model, stage, **knobs))
    code, out = run_collect(work, "--all")
    assert code == 0
    return work, out, cells
