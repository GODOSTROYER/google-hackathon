#!/usr/bin/env python3
"""Validate every experiment cell against the harness's own Config.

    python devlog/check_cells.py [devlog/cells] [--harness-dir ../ple-harness]

Checks, per cell file (flat TOML):
  - cell_id (unique, safe characters), model_api (google-cloud/<known id> or the MODEL
    placeholder), replicate (int >= 1), stage (A-E), task_set (core8 | dev29);
  - every other key is one of Config.knobs() and all of them are present;
  - each value has the type of the Config default and survives the harness's own loader
    unchanged (the loader silently resets a bad value to the default, which would run a
    mislabelled cell);
  - stage A cells equal the defaults; stage B cells differ from them in exactly one knob;
    stage C cells differ at most in max_turns.
Exit status 1 if any cell fails. Needs Python >= 3.11 (tomllib).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path

DEVKIT = Path(__file__).resolve().parent.parent
BOOKKEEPING = ("cell_id", "model_api", "replicate", "stage", "task_set", "note")
MODELS_SITE = ("gemini-4-argon", "gemini-3.8-flash", "gemini-3.1-pro-preview", "claude-opus-5-5",
               "gpt-oss-120b", "glm-5.2", "gemma-4-26b", "llama-4-maverick")
MODELS_KIT_ONLY = ("gemini-4-carbon", "gemini-4-neon", "gemini-4-hydrogen")   # docs/models.md, not the site guide


def load_harness_config(harness_dir):
    """Import harness.config from the entry (read-only use)."""
    harness_dir = Path(harness_dir).resolve()
    if not (harness_dir / "harness" / "config.py").exists():
        raise SystemExit(f"no harness/config.py under {harness_dir}: set HARNESS_DIR or pass --harness-dir")
    sys.dont_write_bytecode = True          # never leave __pycache__ files in the entry
    sys.path.insert(0, str(harness_dir))
    try:
        import importlib
        return importlib.import_module("harness.config")
    finally:
        sys.path.pop(0)


def check_cell(path, cell, hc):
    """List of problems for one parsed cell."""
    problems = []
    defaults = hc.Config().knobs()
    cid = cell.get("cell_id")
    if not isinstance(cid, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", cid or ""):
        problems.append(f"cell_id {cid!r} must be letters, digits, '.', '_' or '-'")
    api = cell.get("model_api")
    if not isinstance(api, str) or not api.startswith("google-cloud/"):
        problems.append(f"model_api {api!r} must be google-cloud/<id>")
    else:
        mid = api.split("/", 1)[1]
        if mid != "MODEL" and mid not in MODELS_SITE + MODELS_KIT_ONLY:
            problems.append(f"model id {mid!r} is not a Google-sponsored model the kit lists")
        if (mid == "MODEL") != ("MODEL" in (cid or "")):
            problems.append("the MODEL placeholder must appear in both cell_id and model_api, or in neither")
    rep = cell.get("replicate")
    if isinstance(rep, bool) or not isinstance(rep, int) or rep < 1:
        problems.append(f"replicate {rep!r} must be an integer >= 1")
    stage = cell.get("stage")
    if stage not in ("A", "B", "C", "D", "E"):
        problems.append(f"stage {stage!r} must be one of A-E")
    if cell.get("task_set") not in ("core8", "dev29"):
        problems.append(f"task_set {cell.get('task_set')!r} must be core8 or dev29")

    knobs = {k: v for k, v in cell.items() if k not in BOOKKEEPING}
    for k in knobs:
        if k not in defaults:
            problems.append(f"unknown knob {k!r} (Config.knobs() has: {', '.join(defaults)})")
    for k in defaults:
        if k not in knobs:
            problems.append(f"knob {k!r} is missing (write all of them so the cell is self-contained)")
    for k, v in knobs.items():
        if k not in defaults:
            continue
        d = defaults[k]
        ok = (isinstance(v, bool) if isinstance(d, bool)
              else isinstance(v, int) and not isinstance(v, bool) if isinstance(d, int)
              else isinstance(v, (int, float)) and not isinstance(v, bool) if isinstance(d, float)
              else isinstance(v, str))
        if not ok:
            problems.append(f"{k} = {v!r} has the wrong type (default {d!r} is {type(d).__name__})")
    if not problems:
        # what the harness would actually run with this cell
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "harness_config.json"
            p.write_text(json.dumps(cell))
            loaded = hc.load(p, env={}).knobs()
        for k, v in knobs.items():
            if loaded[k] != v:
                problems.append(f"{k} = {v!r} is not accepted by the harness (it would run with {loaded[k]!r})")
        changed = sorted(k for k, v in knobs.items() if v != defaults[k])
        if stage == "A" and changed:
            problems.append(f"stage A is the baseline but changes {changed}")
        if stage == "B" and len(changed) != 1:
            problems.append(f"stage B changes one knob per cell; this one changes {changed or 'none'}")
        if stage == "C" and [k for k in changed if k != "max_turns"]:
            # allowed once a config is chosen, but it must be a decision, not an accident
            problems.append(f"stage C differs from the defaults in {changed}: pass --allow-chosen-config "
                            "once that is the config chosen after stage B")
    return problems


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cells", nargs="?", default=str(DEVKIT / "devlog" / "cells"))
    ap.add_argument("--harness-dir", default=os.environ.get("HARNESS_DIR") or str(DEVKIT.parent / "ple-harness"))
    ap.add_argument("--allow-chosen-config", action="store_true",
                    help="stage C/D/E cells may carry a non-default config (after stage B picked one)")
    args = ap.parse_args(argv)
    if sys.version_info < (3, 11):
        print("check_cells.py needs Python >= 3.11 (tomllib)", file=sys.stderr)
        return 2
    import tomllib

    hc = load_harness_config(args.harness_dir)
    files = sorted(Path(args.cells).rglob("*.toml"))
    if not files:
        print(f"no cell files under {args.cells}", file=sys.stderr)
        return 2
    defaults = hc.Config().knobs()
    seen, bad = {}, 0
    for f in files:
        try:
            cell = tomllib.loads(f.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as e:
            print(f"FAIL {f}: not valid TOML: {e}")
            bad += 1
            continue
        problems = check_cell(f, cell, hc)
        if args.allow_chosen_config:
            problems = [p for p in problems if "--allow-chosen-config" not in p]
        cid = cell.get("cell_id")
        if cid in seen:
            problems.append(f"cell_id {cid!r} is also used by {seen[cid]}")
        seen.setdefault(cid, f)
        if problems:
            bad += 1
            print(f"FAIL {f}")
            for p in problems:
                print(f"     - {p}")
        else:
            changed = {k: v for k, v in cell.items() if k in defaults and v != defaults[k]}
            print(f"ok   {str(cid):34s} stage {cell['stage']} {cell['task_set']:6s} r{cell['replicate']} "
                  f"{cell['model_api'].split('/', 1)[1]:24s} {changed or 'defaults'}")
    print(f"{len(files) - bad}/{len(files)} cells valid against {Path(args.harness_dir).resolve()}/harness/config.py")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
