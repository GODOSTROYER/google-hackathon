"""check_cells.py against the harness's real Config (read-only import from HARNESS_DIR)."""
import os
from pathlib import Path

import pytest

import check_cells
from conftest import ROOT

HARNESS = Path(os.environ.get("HARNESS_DIR") or ROOT.parent / "ple-harness")
pytestmark = pytest.mark.skipif(not (HARNESS / "harness" / "config.py").exists(), reason="harness not present")

GOOD = '''cell_id = "B-MODEL-effort-high"
model_api = "google-cloud/MODEL"
stage = "B"
task_set = "core8"
replicate = 1
effort = "high"
max_turns = 160
context_policy = "digest"
verify_loop = "plan-then-verify"
deliverable_first = true
cache = true
tool_surface = "full"
prompt_variant = "router"
max_total_tokens = 30000000
time_budget_min = 0.0
'''


def check(tmp_path, text, capsys):
    d = tmp_path / "cells"
    d.mkdir(exist_ok=True)
    (d / "c.toml").write_text(text)
    code = check_cells.main([str(d), "--harness-dir", str(HARNESS)])
    return code, capsys.readouterr().out


def test_every_shipped_cell_is_valid(capsys):
    assert check_cells.main(["--harness-dir", str(HARNESS)]) == 0
    out = capsys.readouterr().out
    assert "36/36 cells valid" in out
    cells = sorted(p.name for p in (ROOT / "devlog" / "cells").glob("*.toml"))
    assert sum(n.startswith("A-") for n in cells) == 8 and sum(n.startswith("B-") for n in cells) == 12
    assert sum(n.startswith("C-") for n in cells) == 4
    assert sorted(p.name for p in (ROOT / "devlog" / "cells" / "optional").glob("*.toml")) == [
        "A-gemini-4-carbon.toml", "A-gemini-4-hydrogen.toml", "A-gemini-4-neon.toml"]


def test_knob_names_match_the_harness_exactly():
    hc = check_cells.load_harness_config(HARNESS)
    import tomllib
    names = set(hc.Config().knobs())
    for f in (ROOT / "devlog" / "cells").rglob("*.toml"):
        cell = tomllib.loads(f.read_text())
        assert set(cell) - set(check_cells.BOOKKEEPING) == names, f.name


def test_good_cell_passes(tmp_path, capsys):
    code, out = check(tmp_path, GOOD, capsys)
    assert code == 0 and "{'effort': 'high'}" in out


@pytest.mark.parametrize("old,new,message", [
    ('effort = "high"', 'effort = "ultra"', "is not accepted by the harness"),                 # loader would reset it
    ("max_turns = 160", "max_turns = 2", "is not accepted by the harness"),                    # clamped to 4
    ("cache = true", 'cache = "true"', "wrong type"),
    ("max_turns = 160", "max_turns = 160.5", "wrong type"),
    ('tool_surface = "full"', 'tool_surface = "full"\nturbo = true', "unknown knob 'turbo'"),
    ('prompt_variant = "router"\n', "", "knob 'prompt_variant' is missing"),
    ("cache = true", "cache = false", "changes one knob per cell"),                            # two knobs changed in a B cell
    ('effort = "high"', 'effort = "auto"', "changes one knob per cell"),                       # none changed
    ("replicate = 1", "replicate = 0", "replicate"),
    ('model_api = "google-cloud/MODEL"', 'model_api = "openai/gpt-x"', "must be google-cloud/<id>"),
    ('model_api = "google-cloud/MODEL"', 'model_api = "google-cloud/gemini-9"', "MODEL placeholder"),
    ('task_set = "core8"', 'task_set = "all"', "task_set"),
])
def test_bad_cells_fail(tmp_path, capsys, old, new, message):
    assert old in GOOD
    code, out = check(tmp_path, GOOD.replace(old, new), capsys)
    assert code == 1 and message in out, out


def test_duplicate_ids_and_broken_toml_fail(tmp_path, capsys):
    d = tmp_path / "cells"
    d.mkdir()
    (d / "a.toml").write_text(GOOD)
    (d / "b.toml").write_text(GOOD)
    (d / "c.toml").write_text("cell_id = ")
    assert check_cells.main([str(d), "--harness-dir", str(HARNESS)]) == 1
    out = capsys.readouterr().out
    assert "is also used by" in out and "not valid TOML" in out and "1/3 cells valid" in out
