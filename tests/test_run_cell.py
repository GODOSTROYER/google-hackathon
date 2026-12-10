"""run_cell.sh in DRY_RUN mode and against a stub `uv` (no Docker, no model, no real entry)."""
import json
import os
import shlex
import subprocess
from pathlib import Path

import pytest

import collect
from conftest import PRICES, ROOT, rows_of

SCRIPT = ROOT / "devlog" / "run_cell.sh"
CELLS = ROOT / "devlog" / "cells"
CORE8 = ("seismic-diaphragm-shear,foundation-strategy,lv-cable-sizing,mv-conveyance-study,"
         "pre-application-capacity-response,data-hall-mep-routing,heat-rejection-life-cycle-cost,fire-test-validation-memo")
SUBMISSION = "name: my-harness\nmodel_api: google-cloud/claude-opus-5-5\nserve: python serve.py\n"
COMMITTED_CONFIG = '{\n  "effort": "auto"\n}\n'


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def env(tmp_path):
    ple = tmp_path / "ple"
    (ple / "eval").mkdir(parents=True)
    (ple / "eval" / "run.py").write_text("# stub\n")
    (ple / "local.env").write_text("MODEL_PROXY_URL=http://localhost:4000\n")
    entry = tmp_path / "entry"
    entry.mkdir()
    (entry / "submission.yaml").write_text(SUBMISSION)
    e = {**os.environ, "PLE_DIR": str(ple), "HARNESS_DIR": str(entry), "RUNS_DIR": str(tmp_path / "runs")}
    for k in ("TASKS", "TRIALS", "CONCURRENCY", "MODEL", "EXPORT", "APPLY_ONLY", "DRY_RUN", "ENV_FILE", "PYTHON",
              "CELL_SUFFIX"):
        e.pop(k, None)
    return tmp_path, ple, entry, e


def as_git_repo(entry):
    (entry / "harness_config.json").write_text(COMMITTED_CONFIG)
    git(entry, "init", "-q")
    git(entry, "add", "-A")
    git(entry, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "entry")
    return git(entry, "rev-parse", "HEAD")


def run(e, cell, *args, **extra):
    return subprocess.run(["bash", str(SCRIPT), str(cell), *args], env={**e, **extra}, capture_output=True, text=True)


def dry(e, cell, *args, **extra):
    p = run(e, cell, *args, DRY_RUN="1", **extra)
    assert p.returncode == 0, p.stderr
    lines = p.stdout.splitlines()
    cmd = shlex.split([l for l in lines if l.startswith("DRY_RUN (cd")][0][len("DRY_RUN ("):-1])
    meta = json.loads([l for l in lines if l.startswith("DRY_RUN cell.json: ")][0].split(": ", 1)[1])
    return cmd, meta


def leftovers(tmp):
    runs = tmp / "runs"
    return sorted(p.name for p in runs.iterdir()) if runs.exists() else []


def test_dry_run_prints_the_eval_command_and_restores_a_git_entry(env):
    tmp, ple, entry, e = env
    head = as_git_repo(entry)
    cmd, meta = dry(e, CELLS / "A-gemini-4-argon.toml")
    assert cmd[:3] == ["cd", str(ple), "&&"]
    assert cmd[3:10] == ["uv", "run", "python", "eval/run.py", str(entry), "--env-file", str(ple / "local.env")]
    assert cmd[10:13] == ["--no-export", "--tasks", CORE8]
    assert "--trials" not in cmd                        # unset: eval/run.py sizes concurrency itself
    out_dir = Path(cmd[cmd.index("--out") + 1])
    assert out_dir.parent == tmp / "runs" and out_dir.name.startswith("A-gemini-4-argon-2")
    assert cmd[-2] == "--out"
    # the record collect.py will read
    assert meta["cell"]["cell_id"] == "A-gemini-4-argon" and meta["cell"]["model_api"] == "google-cloud/gemini-4-argon"
    assert meta["cell"]["deliverable_first"] is True and meta["cell"]["max_turns"] == 160
    assert meta["cell_file"] == str(CELLS / "A-gemini-4-argon.toml")
    assert meta["entry_commit"] == head and meta["entry_dirty"] is False and meta["concurrency"] is None
    assert meta["tasks"] == CORE8.split(",") and meta["export"] is False
    # the entry is exactly as committed, and nothing is left in runs/
    assert git(entry, "status", "--porcelain") == ""
    assert (entry / "submission.yaml").read_text() == SUBMISSION
    assert (entry / "harness_config.json").read_text() == COMMITTED_CONFIG
    assert leftovers(tmp) == []


def test_concurrency_trials_alias_tasks_and_extra_args(env):
    _, _, _, e = env
    cmd, meta = dry(e, CELLS / "A-gemini-4-argon.toml", "--rebuild", "--attempts", "1", CONCURRENCY="3")
    assert cmd[cmd.index("--trials") + 1] == "3" and meta["concurrency"] == 3
    assert cmd[-3:] == ["--rebuild", "--attempts", "1"] and meta["extra_args"] == ["--rebuild", "--attempts", "1"]
    cmd, _ = dry(e, CELLS / "A-gemini-4-argon.toml", TRIALS="2")             # the spec's old name still works
    assert cmd[cmd.index("--trials") + 1] == "2"
    cmd, _ = dry(e, CELLS / "A-gemini-4-argon.toml", TRIALS="2", CONCURRENCY="5")
    assert cmd[cmd.index("--trials") + 1] == "5"
    cmd, meta = dry(e, CELLS / "A-gemini-4-argon.toml", TASKS="all")
    assert "--tasks" not in cmd and meta["tasks"] == "all"
    cmd, _ = dry(e, CELLS / "A-gemini-4-argon.toml", TASKS="lv-cable-sizing,mv-conveyance-study")
    assert cmd[cmd.index("--tasks") + 1] == "lv-cable-sizing,mv-conveyance-study"
    cmd, meta = dry(e, CELLS / "D-claude-opus-5-5-r2.toml")                  # task_set = dev29: the whole dev set
    assert "--tasks" not in cmd and meta["cell"]["replicate"] == 2
    cmd, _ = dry(e, CELLS / "D-claude-opus-5-5-r2.toml", TASKS="core8")
    assert cmd[cmd.index("--tasks") + 1] == CORE8


def test_model_placeholder(env):
    tmp, _, entry, e = env
    p = run(e, CELLS / "B-effort-high.toml", DRY_RUN="1")
    assert p.returncode != 0 and "MODEL placeholder" in p.stderr and "DRY_RUN" not in p.stdout
    assert (entry / "submission.yaml").read_text() == SUBMISSION and not (entry / "harness_config.json").exists()
    cmd, meta = dry(e, CELLS / "B-effort-high.toml", MODEL="gemini-3.8-flash")
    assert meta["cell"]["cell_id"] == "B-gemini-3.8-flash-effort-high"
    assert meta["cell"]["model_api"] == "google-cloud/gemini-3.8-flash" and meta["cell"]["effort"] == "high"
    assert Path(cmd[cmd.index("--out") + 1]).name.startswith("B-gemini-3.8-flash-effort-high-")
    cmd, meta = dry(e, CELLS / "C-turns-040.toml", MODEL="claude-opus-5-5")
    assert meta["cell"]["max_turns"] == 40 and meta["cell"]["stage"] == "C"


def test_entry_without_git_is_restored_from_a_copy(env):
    tmp, _, entry, e = env
    dry(e, CELLS / "A-gemini-3.8-flash.toml")
    assert (entry / "submission.yaml").read_text() == SUBMISSION
    assert not (entry / "harness_config.json").exists()          # it was not there before the run
    assert sorted(p.name for p in entry.iterdir()) == ["submission.yaml"]       # no backup or lock inside the entry


def test_uncommitted_edits_in_the_entry_survive(env):
    _, _, entry, e = env
    as_git_repo(entry)
    wip = SUBMISSION + "# owner's uncommitted note\n"
    (entry / "submission.yaml").write_text(wip)
    _, meta = dry(e, CELLS / "A-gemini-3.8-flash.toml")
    assert meta["entry_dirty"] is True
    assert (entry / "submission.yaml").read_text() == wip        # `git checkout` would have thrown this away
    assert (entry / "harness_config.json").read_text() == COMMITTED_CONFIG


def test_toml_conversion_fails_loudly(env, tmp_path):
    _, _, entry, e = env
    p = run(e, CELLS / "A-gemini-4-argon.toml", DRY_RUN="1", PYTHON="/bin/false")
    assert p.returncode != 0 and "DRY_RUN" not in p.stdout
    old = tmp_path / "python3.9"                                 # an interpreter that reports an old version
    old.write_text('#!/bin/sh\necho "run_cell.sh: fake Python 3.9; the cell conversion needs >= 3.11" >&2\nexit 1\n')
    old.chmod(0o755)
    p = run(e, CELLS / "A-gemini-4-argon.toml", DRY_RUN="1", PYTHON=str(old))
    assert p.returncode != 0 and "needs >= 3.11" in p.stderr and "DRY_RUN" not in p.stdout
    bad = tmp_path / "bad.toml"
    bad.write_text('cell_id = "x"\nmodel_api = \n')
    p = run(e, bad, DRY_RUN="1")
    assert p.returncode != 0 and "DRY_RUN" not in p.stdout
    assert (entry / "submission.yaml").read_text() == SUBMISSION and not (entry / "harness_config.json").exists()
    p = run(e, tmp_path / "missing.toml", DRY_RUN="1")
    assert p.returncode == 2 and "not found" in p.stderr


def test_real_path_with_stub_uv_writes_cell_json_and_restores_on_failure(env):
    tmp, ple, entry, e = env
    head = as_git_repo(entry)
    stub = tmp / "bin"
    stub.mkdir()
    (stub / "uv").write_text('''#!/bin/sh
# stands in for `uv run python eval/run.py <entry> ... --out <dir>`: records what the entry
# looked like DURING the run, writes an empty results.json, and exits 1 like a run with an unmeasured task
entry="$4"; out=""; prev=""
for a in "$@"; do [ "$prev" = "--out" ] && out="$a"; prev="$a"; done
mkdir -p "$out"
cp "$entry/harness_config.json" "$out/seen_config.json"
cp "$entry/submission.yaml" "$out/seen_submission.yaml"
pwd > "$out/seen_cwd"
echo '{"submission": "my-harness", "model": "google-cloud/gemini-3.8-flash", "tasks": []}' > "$out/results.json"
exit 1
''')
    (stub / "uv").chmod(0o755)
    p = run({**e, "PATH": f"{stub}:{e['PATH']}"}, CELLS / "B-context-raw.toml", MODEL="gemini-3.8-flash")
    assert p.returncode == 1, p.stderr                       # eval/run.py's exit status is passed on
    runs = [d for d in (tmp / "runs").iterdir() if d.is_dir()]
    assert len(runs) == 1 and leftovers(tmp) == [runs[0].name]          # no sidecar, no lock left behind
    run_dir = runs[0]
    seen = json.loads((run_dir / "seen_config.json").read_text())
    assert seen["context_policy"] == "raw" and seen["cell_id"] == "B-gemini-3.8-flash-context-raw"
    assert "model_api: google-cloud/gemini-3.8-flash" in (run_dir / "seen_submission.yaml").read_text()
    assert (run_dir / "seen_cwd").read_text().strip() == str(ple)
    meta = json.loads((run_dir / "cell.json").read_text())
    assert meta["cell"]["context_policy"] == "raw" and meta["entry_commit"] == head
    # the entry is back to its commit even though the run "failed"
    assert git(entry, "status", "--porcelain") == "" and (entry / "submission.yaml").read_text() == SUBMISSION
    # collect.py --all needs no --cell
    out = tmp / "devlog" / "attempts.jsonl"
    assert collect.main(["--all", "--runs-dir", str(tmp / "runs"), "--prices", str(PRICES),
                         "--dev-set", str(tmp / "none.yaml"), "--out", str(out)]) == 0
    rr = rows_of(out.parent / "runs.jsonl")[0]
    assert rr["cell_id"] == "B-gemini-3.8-flash-context-raw" and rr["knobs"]["context_policy"] == "raw"
    assert rr["harness_commit"] == head and rr["stage"] == "B" and rr["started"]


def test_missing_env_file_stops_a_real_run(env):
    tmp, ple, entry, e = env
    (ple / "local.env").unlink()
    p = run(e, CELLS / "A-gemini-4-argon.toml")
    assert p.returncode == 2 and "env file" in p.stderr
    assert (entry / "submission.yaml").read_text() == SUBMISSION and leftovers(tmp) == []


def test_apply_only_then_export(env):
    tmp, _, entry, e = env
    as_git_repo(entry)
    cell = CELLS / "E-final.toml"
    # EXPORT=1 refuses while the cell is not what the entry has committed, and puts the entry back
    p = run(e, cell, MODEL="gemini-4-argon", EXPORT="1", DRY_RUN="1")
    assert p.returncode == 2 and "differs from its last commit" in p.stderr and "DRY_RUN" not in p.stdout
    assert git(entry, "status", "--porcelain") == ""
    # APPLY_ONLY=1 writes the cell and leaves it for the owner to commit
    p = run(e, cell, MODEL="gemini-4-argon", APPLY_ONLY="1")
    assert p.returncode == 0 and "nothing was run" in p.stdout
    assert "model_api: google-cloud/gemini-4-argon" in (entry / "submission.yaml").read_text()
    assert json.loads((entry / "harness_config.json").read_text())["cell_id"] == "E-gemini-4-argon-final"
    git(entry, "add", "-A")
    git(entry, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "final config")
    cmd, meta = dry(e, cell, MODEL="gemini-4-argon", EXPORT="1")
    assert "--no-export" not in cmd and "--tasks" not in cmd and meta["export"] is True
    assert git(entry, "status", "--porcelain") == ""          # byte-identical rewrite: still clean
    assert meta["entry_commit"] == git(entry, "rev-parse", "HEAD")


def test_lock_and_runs_dir_inside_entry(env):
    tmp, _, entry, e = env
    (tmp / "runs").mkdir()
    cksum = subprocess.run(f"printf %s {shlex.quote(str(entry.resolve()))} | cksum | cut -d' ' -f1", shell=True,
                           capture_output=True, text=True).stdout.strip()
    (tmp / "runs" / f".lock-{cksum}").mkdir()
    p = run(e, CELLS / "A-gemini-4-argon.toml", DRY_RUN="1")
    assert p.returncode == 2 and "another run_cell.sh" in p.stderr
    assert (entry / "submission.yaml").read_text() == SUBMISSION
    p = run(e, CELLS / "A-gemini-4-argon.toml", DRY_RUN="1", RUNS_DIR=str(entry / "runs"))
    assert p.returncode == 2 and "outside the entry" in p.stderr
    assert not (entry / "runs").exists()


def test_cell_suffix_keeps_a_smoke_run_out_of_the_cell(env):
    tmp, ple, entry, e = env
    cmd, meta = dry(e, CELLS / "A-gemini-3.8-flash.toml", CELL_SUFFIX="smoke", TASKS="lv-cable-sizing")
    assert meta["cell"]["cell_id"] == "A-gemini-3.8-flash-smoke"
    assert Path(cmd[cmd.index("--out") + 1]).name.startswith("A-gemini-3.8-flash-smoke-2")
    assert cmd[cmd.index("--tasks") + 1] == "lv-cable-sizing"
    p = run(e, CELLS / "A-gemini-3.8-flash.toml", DRY_RUN="1", CELL_SUFFIX="no good")
    assert p.returncode != 0 and "cell_id" in p.stderr


def _stub_uv(tmp, exit_code=0):
    stub = tmp / "bin"
    stub.mkdir()
    (stub / "uv").write_text('''#!/bin/sh
out=""; prev=""
for a in "$@"; do [ "$prev" = "--out" ] && out="$a"; prev="$a"; done
mkdir -p "$out"
echo '{"submission": "my-harness", "model": "google-cloud/glm-5.2", "tasks": []}' > "$out/results.json"
exit %d
''' % exit_code)
    (stub / "uv").chmod(0o755)
    return stub


def test_entry_is_restored_when_git_checkout_cannot_run(env):
    """.git/index.lock held by another git process: `git checkout` fails, the copy is used instead,
    the second file is restored too, and no lock is left to block the next cell."""
    tmp, ple, entry, e = env
    as_git_repo(entry)
    stub = _stub_uv(tmp)
    (entry / ".git" / "index.lock").write_text("")
    p = run({**e, "PATH": f"{stub}:{e['PATH']}"}, CELLS / "A-glm-5.2.toml")
    (entry / ".git" / "index.lock").unlink()
    assert p.returncode == 0, p.stderr
    assert (entry / "submission.yaml").read_text() == SUBMISSION
    assert (entry / "harness_config.json").read_text() == COMMITTED_CONFIG
    assert git(entry, "status", "--porcelain") == ""
    runs = leftovers(tmp)
    assert len(runs) == 1 and not runs[0].startswith(".lock") and (tmp / "runs" / runs[0] / "cell.json").exists()


def test_stale_lock_of_a_killed_run_is_recovered(env):
    """A run killed with SIGKILL leaves the cell in the entry and its lock; the next run puts the entry back."""
    tmp, ple, entry, e = env
    stub = _stub_uv(tmp)
    # simulate the state a SIGKILL leaves, with the backups run_cell.sh keeps in the lock dir
    dead = subprocess.Popen(["true"]); dead.wait()
    cksum = subprocess.run(f"printf %s {shlex.quote(str(entry.resolve()))} | cksum | cut -d' ' -f1", shell=True,
                           capture_output=True, text=True).stdout.strip()
    lock = tmp / "runs" / f".lock-{cksum}"
    lock.mkdir(parents=True)
    (lock / "pid").write_text(f"{dead.pid}\n")
    (lock / "backup.submission.yaml").write_text(SUBMISSION)
    (lock / "absent.harness_config.json").write_text("")
    (lock / "applied").write_text("")
    (entry / "submission.yaml").write_text(SUBMISSION.replace("claude-opus-5-5", "gemma-4-26b"))
    (entry / "harness_config.json").write_text('{"cell_id": "A-gemma-4-26b"}\n')
    p = run(e, CELLS / "A-glm-5.2.toml", DRY_RUN="1")
    assert p.returncode == 0, p.stderr
    assert "stale lock" in p.stderr and "Restored submission.yaml and harness_config.json" in p.stderr
    assert (entry / "submission.yaml").read_text() == SUBMISSION and not (entry / "harness_config.json").exists()
    assert leftovers(tmp) == []
    # a lock whose owner is alive (or unknown) still stops the run, and nothing is touched
    lock.mkdir()
    (lock / "pid").write_text(f"{os.getpid()}\n")
    p = run(e, CELLS / "A-glm-5.2.toml", DRY_RUN="1")
    assert p.returncode == 2 and "another run_cell.sh" in p.stderr and lock.exists()


def test_real_kill_leaves_backups_that_the_next_run_uses(env):
    tmp, ple, entry, e = env
    stub = tmp / "bin"
    stub.mkdir()
    (stub / "uv").write_text("#!/bin/sh\nexec sleep 30\n")
    (stub / "uv").chmod(0o755)
    p = subprocess.Popen(["bash", str(SCRIPT), str(CELLS / "A-glm-5.2.toml")], env={**e, "PATH": f"{stub}:{e['PATH']}"},
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    import time
    for _ in range(100):
        if "glm-5.2" in (entry / "submission.yaml").read_text():
            break
        time.sleep(0.05)
    time.sleep(0.3)
    os.killpg(p.pid, 9)
    p.wait()
    assert "google-cloud/glm-5.2" in (entry / "submission.yaml").read_text()          # left behind by the kill
    q = run(e, CELLS / "A-gemma-4-26b.toml", DRY_RUN="1")
    assert q.returncode == 0 and "stale lock" in q.stderr
    assert (entry / "submission.yaml").read_text() == SUBMISSION and not (entry / "harness_config.json").exists()
    assert [n for n in leftovers(tmp) if n.startswith(".lock")] == []


def test_dry_run_never_writes_to_the_entry(env):
    tmp, _, entry, e = env
    (entry / "harness_config.json").write_text(COMMITTED_CONFIG)
    before = {f.name: (f.stat().st_ino, f.stat().st_mtime_ns) for f in entry.iterdir()}
    for f in entry.iterdir():
        f.chmod(0o444)
    entry.chmod(0o555)                                       # any write, rename or new file in the entry fails
    try:
        _, meta = dry(e, CELLS / "A-gemini-3.8-flash.toml", CELL_SUFFIX="smoke")
    finally:
        entry.chmod(0o755)
    assert {f.name: (f.stat().st_ino, f.stat().st_mtime_ns) for f in entry.iterdir()} == before
    assert meta["cell_suffix"] == "smoke" and meta["cell"]["cell_id"] == "A-gemini-3.8-flash-smoke"
    _, meta = dry(e, CELLS / "A-gemini-3.8-flash.toml")
    assert meta["cell_suffix"] is None


def test_entry_repo_without_commits_has_no_commit_recorded(env):
    _, _, entry, e = env
    git(entry, "init", "-q")
    _, meta = dry(e, CELLS / "A-gemini-3.8-flash.toml")
    assert meta["entry_commit"] is None                      # plain `git rev-parse HEAD` printed "HEAD" here
