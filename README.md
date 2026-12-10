# ple-devkit: the dev loop for the PLE harness entry

Run experiment cells on the 29 public dev tasks, log score and cost per attempt, and turn the logs
into the tables and figures of the writeup. This is a separate repository on purpose: every file the
entry repo would commit is part of its harness digest, so no dev tool lives there.

No measurement exists in this repository yet. `devlog/attempts.jsonl` and `devlog/runs.jsonl` appear
with the first collected run; the only data shipped here are the official leaderboard's reference
points (`devlog/reference/`) and synthetic run directories that the tests generate into a temp dir.

| path | what it is |
|---|---|
| `devlog/run_cell.sh` | run one cell: write model + knobs into the entry, call `eval/run.py`, put the entry back |
| `devlog/cells/` | the cells (TOML), one per model / knob / budget rung; table in `devlog/cells/README.md` |
| `devlog/check_cells.py` | validate cells against the harness's own `Config` |
| `devlog/collect.py` | run dirs to `devlog/attempts.jsonl` (one row per task attempt) and `devlog/runs.jsonl` |
| `devlog/prices.toml` | list prices per 1M tokens, dated entries, cost rule |
| `devlog/report.py` | score/cost table, Pareto frontier, failure counts, `devlog/points.csv` |
| `devlog/label.py` | failure codes F1-F10: rule proposals, sample for the human re-read, import |
| `devlog/stats.py` | paired deltas with bootstrap CI, replicate spread, projection to the hidden mix |
| `devlog/figures.py` | the three data figures into `writeup/figures/` (needs matplotlib) |
| `devlog/CHANGES.md` | every deviation from the build spec's scripts; originals in `devlog/spec/orig/` |
| `devlog/reference/` | official leaderboard tables (grey reference points), with provenance |
| `tests/` | synthetic run-dir generator and tests |
| `writeup/` | the writeup draft and its tools (separate README there) |

All commands below run from this directory unless a block starts with `cd`. Layout assumed:
`../ple` (the kit), `../ple-harness` (the entry), `./runs` (run dirs). Override with `PLE_DIR`,
`HARNESS_DIR`, `RUNS_DIR`.

## Prerequisites

- x86-64 Linux with Docker. Not Apple silicon: task containers are `linux/amd64` and emulation lowers
  the scores of timed verifiers.
- `uv`, `git`, and Python >= 3.11 as `python3` (the scripts are stdlib-only; `figures.py` needs
  matplotlib).
- Harbor 0.20.0 with websockets (the version the kit pins).
- A Hugging Face account that has accepted the terms of `google/physical-engineerings-last-exam`,
  and a read token.
- A Google Cloud project with Vertex AI enabled. Dev runs bill this project through
  `kit/model_proxy`; the same proxy serves the judge.
- An env file for `eval/run.py`. Default location `../ple/local.env` (the kit's `.gitignore` covers
  `*.env`); set `ENV_FILE` to keep it elsewhere:

```
MODEL_PROXY_URL=http://localhost:4000
MODEL_PROXY_KEY=<the key given to kit/model_proxy/start.sh>
HF_TOKEN=<read token>
```

Leave `JUDGE_*` unset: `eval/run.py` then asks the proxy for `claude-opus-5-5-judge`, the judge the
leaderboard uses.

## Machine sizing (facts from the kit's eval/README.md and eval/run.py)

- One task slot = the task container (2 to 4 CPUs, 4 to 12 GB) plus 2 CPUs and 4.25 GB for its serve
  and egress containers. For the full dev set a slot is sized for the largest task: 6 CPUs, 16.25 GB.
- `eval/run.py` runs `min(tasks, CPUs // 6, memory // 16.25 GB)` slots at once by default, so an 8-CPU
  machine runs one task at a time. `--trials N` overrides this number; it is concurrency, not repeats.
- Disk: about 10 GB for base images plus about 17 GB for the world images of the 12 rubric tasks.
- Each task may run up to 6 hours (`time_limit_min: 360` for all 29).
- Contended CPUs lower the scores of timed verifiers. Do not set `CONCURRENCY` above what the
  machine fits.
- The spec's recommendation is 64 vCPU / 256 GB / 500 GB: ten slots, a 29-task sweep in three waves,
  estimated 3 to 4 hours. A 4-CPU / 15 GB machine is below one full-dev slot and runs one task at a
  time, oversubscribed.

## Tonight, in order

1. Install Harbor.

```bash
uv tool install harbor==0.20.0 --with websockets
```

2. Authenticate to Google Cloud.

```bash
gcloud auth application-default login
```

3. Start the model proxy (leave it running; use a second shell or `tmux`).

```bash
cd ../ple && VERTEXAI_PROJECT=<project> MODEL_PROXY_KEY=<key> kit/model_proxy/start.sh
```

4. Write `../ple/local.env` as shown above, then list the models the kit accepts today.

```bash
cd ../ple && uv run python -m kit models
```

5. Check the entry. Every stage up to `smoke` and `mcp` must pass. The last line is
   `ready to submit` only once the entry is fully committed with valid `artifacts/` (after stage E).

```bash
cd ../ple && uv run python -m kit check ../ple-harness --env-file local.env
```

6. Validate the cells against the harness.

```bash
python3 devlog/check_cells.py
```

7. Print the eval command of one cell without running it.

```bash
DRY_RUN=1 devlog/run_cell.sh devlog/cells/A-gemini-3.8-flash.toml
```

8. Smoke run: one checks task and one rubric task on the cheap model. `CELL_SUFFIX` records it as
   cell `A-gemini-3.8-flash-smoke`, so it is not pooled with the stage A run of the same cell.

```bash
CELL_SUFFIX=smoke TASKS=seismic-diaphragm-shear,fire-test-validation-memo devlog/run_cell.sh devlog/cells/A-gemini-3.8-flash.toml
```

9. Confirm the real shapes before trusting any number. Read the output: token keys, `kind` values,
   `grade.json` top-level keys (unknown ones are flagged), the first `USAGE` line.

```bash
python3 devlog/collect.py --discover
```

10. Collect and report the smoke run.

```bash
python3 devlog/collect.py --all && python3 devlog/report.py --by cell
```

11. Stage A overnight: one cell per model on core-8. `run_cell.sh` exits 1 when a task is unmeasured;
    the loop keeps going.

```bash
for c in devlog/cells/A-*.toml; do devlog/run_cell.sh "$c" || echo "exit $? from $c"; done
```

12. In the morning. `--by model` shows each model's stage A cell (the smoke run of step 8 carries a
    `CELL_SUFFIX` and is left out); the lines under the table name the cells behind each row.

```bash
python3 devlog/collect.py --all && python3 devlog/report.py --by model
```

`run_cell.sh` never leaves the cell in the entry (except with `EXPORT=1`, below): `submission.yaml`
and `harness_config.json` are restored on any exit, from copies kept in the lock directory
`runs/.lock-<n>/` when `git checkout` cannot run. One cell runs at a time per entry. If a run is
killed outright (SIGKILL, power loss) the cell stays in the entry and the lock stays in `runs/`;
the next `run_cell.sh` (a `DRY_RUN=1` is enough) sees that the lock's owner is gone, puts both files
back from the lock's backups and says so. Do not delete a `.lock-*` directory that holds `backup.*`
files without copying them back first. `DRY_RUN=1` does not write to the entry. Extra arguments go
to `eval/run.py`, for example `--rebuild` or `--attempts 1`.

## Experiment matrix

Spend figures are the spec's estimates from the leaderboard's per-task costs, not measurements;
stage A is what measures this harness.

| stage | tasks | models | runs | est. model spend | command |
|---|---|---|---|---|---|
| A baseline | core-8 | the 8 listed models | 64 | ~$350 | step 11 |
| B knobs | core-8 | Flash, then the primary model | 48 + 24 | ~$360 | below |
| C budget curve | core-8 | chosen model | 4 rungs x 8 | ~$270 | below |
| D full dev | all 29 | Opus 5.5 x2, Argon x2, Flash x1 | 145 | ~$1,500 | below |
| E final artifacts | all 29 | submitted model | 29 | $75 to $500 | below |
| F offline regrade | all 29 | none (judge only) | 29 | ~$30 | below |

Stage B, one knob per cell against the stage A cell of the same model. Twelve cells are provided
(96 runs per model if all are run); the spec's estimate covers six cells on Flash and three on the
primary model, so pick the knobs that matter or expect to spend more:

```bash
for c in devlog/cells/B-*.toml; do MODEL=gemini-3.8-flash devlog/run_cell.sh "$c" || echo "exit $? from $c"; done
```

Stage C, after editing the four rung files to the chosen config (see `devlog/cells/README.md`):

```bash
for c in devlog/cells/C-*.toml; do MODEL=<model> devlog/run_cell.sh "$c" || echo "exit $? from $c"; done
```

Stage D, all 29 tasks with replicates:

```bash
for c in devlog/cells/D-claude-opus-5-5-r*.toml devlog/cells/D-gemini-4-argon-r*.toml devlog/cells/D-gemini-3.8-flash-r1.toml; do devlog/run_cell.sh "$c" || echo "exit $? from $c"; done
```

Stage E. The exported artifacts must come from the committed harness, so the final config is
committed first. Write the cell into the entry:

```bash
APPLY_ONLY=1 MODEL=<model> devlog/run_cell.sh devlog/cells/E-final.toml
```

Commit the entry:

```bash
git -C ../ple-harness add -A && git -C ../ple-harness commit -m "Final config"
```

Run and export (refuses to start if the entry differs from its last commit):

```bash
EXPORT=1 MODEL=<model> devlog/run_cell.sh devlog/cells/E-final.toml
```

A task that came back unmeasured can be re-run alone and exported the same way
(`EXPORT=1 TASKS=<id> MODEL=<model> devlog/run_cell.sh devlog/cells/E-final.toml`).

Stage F, grade the artifacts offline (no harness run), then commit harness and artifacts together
and check. With `--out` under `runs/`, `collect.py --all` records the regrade; `report.py` lists it
apart from the harness runs:

```bash
cd ../ple && uv run python eval/run.py --artifacts ../ple-harness --env-file local.env --out ../ple-devkit/runs/F-artifacts-$(date +%Y%m%d-%H%M%S)
```

```bash
git -C ../ple-harness add -A && git -C ../ple-harness commit -m "Dev-set artifacts"
```

```bash
cd ../ple && uv run python -m kit check ../ple-harness
```

Core-8 (default task set of stage A, B, C cells): `seismic-diaphragm-shear`, `foundation-strategy`,
`lv-cable-sizing`, `mv-conveyance-study`, `pre-application-capacity-response`,
`data-hall-mep-routing`, `heat-rejection-life-cycle-cost`, `fire-test-validation-memo`. After stage
A, replace a task that scored 0.0 or 1.0 on every model by the next one of its discipline (pass
`TASKS=...`), and keep the same list for every later cell you compare.

## Reading the morning table

`report.py` prints one row per cell (or per model with `--by model`):

- `--by model` is each model's stage A cell. `--stage D` picks another stage, `--cells 'D-*'` picks
  cells by glob; the lines under the table list the cells pooled into each row and warn when a row
  averages more than one cell (different configurations).
- Runs whose `cell_id` differs only in a trailing `-r1`, `-r2`, ... (the stage D replicate files) are
  one cell, shown without the suffix. A row that pools several runs takes each task's mean over
  its runs first.
- `n` tasks in the row; `unmeas` attempts unmeasured (evaluator fault, counted as 0 in `score`).
  Re-run a cell with unmeasured tasks before comparing it. `†` after `n` means a run of the row
  was interrupted and some tasks never ran: the row covers the finished tasks only.
- `score` mean over tasks; `sd` is the spread across tasks, not run-to-run noise.
- `$/task` mean cost at `prices.toml`. A `*` means fewer tasks were costed than scored. `-` means no
  price or no tokens: the cost is unknown, not zero.
- `$/solved`, `$/strong`: cost of one pass over the tasks divided by tasks scoring >= 0.5 and >= 0.8.
  `solve@0.5` is the count. With a `*` they leave out the uncosted tasks' cost and are too low.
- The frontier table lists the cells no other cell beats on both score and cost. Do not rank by
  score per dollar: the cheapest model wins that with a useless score.
- The floor line is marked unconfirmed, and it is a hidden-set threshold shown against dev scores.
- Warnings at the top mean the rows are not comparable (mixed judges, dataset revisions, price
  tables or cost rules).

Decide two things from it: the model to carry forward, and the knob to test first in stage B.
Before believing a difference between two cells:

```bash
python3 devlog/stats.py pair A-gemini-3.8-flash B-gemini-3.8-flash-effort-medium --tasks
```

It prints the mean per-task delta (second minus first) on the tasks both ran, with a bootstrap 95%
interval over tasks. On 8 tasks and one run, an interval that includes 0 is the usual result.

Other analysis commands:

```bash
python3 devlog/stats.py cells
```

```bash
python3 devlog/stats.py project D-claude-opus-5-5
```

`D-claude-opus-5-5` is the cell of both replicate files (`-r1`, `-r2`); `stats.py cells` shows its
run-to-run spread once both have run.

`project` re-weights dev discipline means to the hidden mix (6/9/18/23 against dev 4/9/9/7). It is
labelled a projection, and the reference harnesses' dev-to-hidden gap is printed separately and not
applied.

Failure codes (rules propose only from mechanical evidence; a person's label is never overwritten):

```bash
python3 devlog/label.py propose
```

```bash
python3 devlog/label.py sample --n 30
```

Fill `human_code` / `human_note` in `devlog/label_sample.csv`, then:

```bash
python3 devlog/label.py import devlog/label_sample.csv
```

Figures (SVG, PNG, a CSV of the plotted numbers and a caption each; a figure without data is not
drawn and the command exits 2):

```bash
../ple-harness/.venv/bin/python devlog/figures.py all
```

Re-price stored rows when prices change (no run dirs needed):

```bash
python3 devlog/collect.py --recost --price-date 2027-01-01
```

## Reproducibility rules

- One judge for every run: Claude Opus 5.5 through the proxy. `judge_model` is stored per row and
  `report.py` warns when a table mixes judges.
- One dataset revision. `tasks_revision` is stored per row; if `eval/dev_set.yaml` moves, re-baseline.
- One price table and one cost rule per table. `prices_version` and `cost_rule` are stored per row.
- Every row carries `harness_tree`, `harness_commit`, the full knob dict and `trial_dir`. Commit the
  entry before a run you intend to cite, so `entry_dirty` is false and the commit identifies the code.
- n = 1 for iteration; 2 or 3 runs for anything cited in the writeup (stage D replicates).
- Cells are compared on the same task list only (`stats.py pair` uses the common tasks).
- Runs with the same `cell_id`, or whose `cell_id`s differ only in a trailing `-r<N>`, are pooled as
  replicates of one cell. After a harness change, re-run the control
  cell too, or give the new runs a `CELL_SUFFIX`; `report.py` warns when one cell pools more than one
  harness version, and `stats.py pair` warns when the two cells ran at different harness commits.
- Never edit `attempts.jsonl` by hand except through `label.py`. Re-collecting a run replaces its
  rows and keeps its labels.
- `attempts.jsonl` and `runs.jsonl` are tracked in git; `runs/` is not (large, and it holds task
  content, which must not be shared).

## Fair-play rules that bind the dev loop

From the kit's `docs/rules.md`:

- The committed `artifacts/` must be exported by `eval/run.py` from the harness you submit, running
  the `model_api` declared in `submission.yaml`. Only `EXPORT=1` runs write there; every other cell
  runs with `--no-export`.
- Never create or edit a file under `artifacts/` by hand, with another harness or with another
  model. Re-running single dev tasks and exporting them is allowed.
- Commit the harness and its `artifacts/` together, in one commit.
- The harness must never read graders, reference files or its own `artifacts/`. The devkit reads
  `verifier/grade.json` to label failures; nothing from it may be copied into prompts or code as a
  task-specific answer or a task-detecting branch.
- Knob changes chosen from dev results are fine; logic keyed to a task id is not.
- Do not publish run directories or task files.

## Open items to confirm

Status as of 2026-12-10. "Third-party" means aicontest.info, a summary of the Kaggle pages; the
Kaggle pages themselves could not be read (JS shell behind a CAPTCHA), so a person has to read them.

| item | status | source |
|---|---|---|
| Dates 9 Nov 2026 to 5 Jan 2027; prizes $250k / $100k / $50k | CONFIRMED | ple-bench.com/competition |
| Cut-off time 23:59 UTC | UNCONFIRMED | third-party only |
| Entry = one git commit with `submission.yaml`, harness, `artifacts/` | CONFIRMED | ple-bench.com/competition/agents; kit `docs/rules.md` |
| Entries are submitted on Kaggle | CONFIRMED | ple-bench.com/competition, /competition/guide |
| Writeup of at most 2,000 words, rubric 25/25/15/20/15, three figures, top 100 advance | UNCONFIRMED | third-party only; the word "writeup" is on no official page read |
| "3 scored submissions, one in the queue" | UNCONFIRMED, probably obsolete | only in the superseded submission-template doc (2026-10-20); third-party describes one editable Writeup per team |
| 56 hidden tasks, mix 6/9/18/23; dev mix 4/9/9/7 | CONFIRMED | ple-bench.com/competition, /tasks |
| Hidden set run three times, score = mean | CONFIRMED for the leaderboard method; for entries UNCONFIRMED | ple-bench.com/leaderboard; third-party |
| Prizes go to systems on the score/cost Pareto frontier, ranked by score | UNCONFIRMED | third-party only; kit `docs/rules.md` says ranking "will be announced" |
| Score floor 0.138 | UNCONFIRMED | third-party only. The number equals Gemini 3.1 Pro's native-harness hidden score on the official leaderboard, which is not a rule |
| Cost per task = "token usage at list prices, including cached reads" | CONFIRMED | ple-bench.com/leaderboard |
| Which price table, and how an entry's cost is measured in stage 2 | UNCONFIRMED | no official price table exists; `prices.toml` is the spec's reading of vendor pages |
| Submittable models: 8 or 11 | UNCONFIRMED, official sources disagree | live guide lists 8; kit `docs/models.md` (2026-11-23) lists 11, adding gemini-4-carbon, -neon, -hydrogen. `kit/model_proxy/config.yaml` serves all 11 (the spec said 8). Run `kit models` and confirm on Kaggle before submitting on one of the three |
| gemini-4-argon deprecated on 2026-12-15 | UNCONFIRMED | stated by the spec only; found in no official page, the kit, or the third-party summary |
| Gemini 3.8 Flash price doubles on 2027-01-01 | UNCONFIRMED | stated by the spec; no PLE source. Dated entry in `prices.toml`, applied only with `--price-date` |
| Artifacts may be generated with another model before switching `model_api` | REFUTED by the kit | third-party claim; kit `docs/rules.md` forbids artifacts made "with another model" |
| Tools inside task containers (python, pdftotext, LibreOffice) | UNCONFIRMED | no official list; dev-set evidence only |
| Whether every `checks` task includes the objective term (`tests/paper_score.py`) | UNCONFIRMED | graders are in the gated dataset, not read |

## Known limits of the numbers

- Nothing here has been run against a real `eval/run.py` output. The shapes come from reading the
  kit's code; `collect.py --discover` on the first run is the check.
- `grade.json` is not defined by the kit and differs per grader family. The reader is tolerant, and
  `checks` may be empty for some tasks; scores always come from `results.json`.
- The kit reports no cache-write and no thinking-token counter, and the harness folds cache writes
  into `input_tokens`. `cost_usd` therefore contains no cache-write surcharge (Claude): such rows
  carry `cost_flags: ["cache_write_unpriced"]` and their cost is a lower bound. `cost_usd_serve`,
  summed from the harness's own `USAGE` lines, is a cross-check, and `serve.log` is cut at 4 MiB.
- The cost rule assumes the harness reports `input_tokens` including cache reads (the kit's
  convention, which the kit does not enforce). A row with `cost_flags: ["cache_gt_input"]` breaks it.
- Tiered prices (for example long-prompt rates) are not modelled: rows of a model whose price entry
  says `tiered = true` (gemini-3.1-pro-preview) carry `cost_flags: ["tier_unmodelled"]`, a lower bound.
- With `--price-date`, a dated price entry that changes the input price without a cache-read price
  (Flash on 2027-01-01) keeps the old cache-read price: `cost_flags: ["cache_read_price_stale"]`.
- `label.py` reads the harness's `FAILURE_SUMMARY {json}` line from `serve.log` (category counts under
  `counts_by_category`, as `harness/phases/failure_log.py` prints it; older key names are accepted
  too) and attaches nothing when the line is absent or is the error-only summary. `harness_last_phase`
  is the last `PHASE` line: `done` for a run that finished, the phase it was in when the watchdog
  stopped it. `n_usage_lines` counts model calls; a `USAGE` line of a failed but billed attempt
  (`"failed": ...`) is not counted there, but its tokens are in `serve_usage`.
  `tests/test_harness_shapes.py` prints the three lines with the harness's own code (skipped when
  `../ple-harness` is absent) and runs `collect.py` and `label.py` over them.

## Tests

```bash
../ple-harness/.venv/bin/python -m pytest -q
```

The suite builds synthetic run directories in the real shapes under a temp dir (33-character task
id, null tokens, regraded task, `harness:` status, directory deliverable, alternate-path zip,
unmeasured task) and checks collect, cost arithmetic, report, labels, stats, cells and the
`run_cell.sh` dry run. Synthetic numbers never leave the temp dir.
