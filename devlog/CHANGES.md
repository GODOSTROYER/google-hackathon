# Deviations from the build spec's scripts

The four files below started as the spec's sources, extracted byte for byte by
`devlog/spec/extract_from_spec.py` into `devlog/spec/orig/`. See every deviation with:

```bash
diff -u devlog/spec/orig/collect.py devlog/collect.py
```

Each deviation is marked `# fix:` in the code with the number used here. "shapes:N" is line N of the
evidence note `notes/eval_output_shapes.md` (written from the kit's `eval/run.py`, `kit/*.py` and the
harbor 0.20.0 wheel); "facts:N" is line N of `notes/competition_facts.md`. Nothing here was checked
against a real run: no run exists yet, so `collect.py --discover` on the first run is still required.

## devlog/collect.py

| # | what changed | why | evidence |
|---|---|---|---|
| 1 | `dev_set.yaml` and the kit are found through `PLE_DIR` (default `../ple`); `--dev-set` defaults to `$PLE_DIR/eval/dev_set.yaml` | the devkit is a separate repo, the spec assumed the kit's root as cwd | shapes:289-292 (tracked files in the entry change the digest) |
| 2 | `tokens: null` stays "no tokens" (cost null, `cost_rule: "no_tokens"`); an absent counter is 0 | `tokens` is null or holds only the non-zero ones of `input`/`cache`/`output` | shapes:94, shapes:205 |
| 3 | the no-`tomllib` TOML fallback reads booleans and quoted table names | cells carry boolean knobs; prices tables are now quoted (see prices.toml) | harness `harness/config.py` `Config.knobs()` |
| 4 | token aliases added: `cache`, `cache_read_tokens`, `n_cache_tokens`, `total_cached_tokens`, `n_input_tokens`, `total_prompt_tokens`, `n_output_tokens`, `total_completion_tokens` | results.json calls cache reads `cache`, so the spec's map dropped them and overpriced every cached run | shapes:94, shapes:199-207, shapes:356 |
| 5 | cost rule is explicit: `--cost-rule` > prices `[model].cost_rule` > `[_meta].cost_rule` > per-family table > default `input_includes_cache_read`; the family table now says "includes" for every family (it said "excludes" for Claude); uncached input = input - cache_read - cache_write, floored at 0 | the kit's usage convention is that `input` includes cache reads (and writes) for every model; the spec's rule also flipped when a run had no cache reads | shapes:208-212 |
| 6 | a model with no price entry gets `cost_usd: null`, `cost_rule: "no_price"` (was $0.00); a missing price file exits 2 (was: every run priced $0.00); the lookup walks dotted names | a silent $0 puts a model on the frontier for free; `[gemini-3.8-flash]` is a nested TOML table | `tomllib` on `devlog/spec/orig/prices.toml`: keys `gemini-3`, `glm-5` |
| 7 | `--price-date DATE|run` applies `"<model>@<date>"` price entries; `prices_version` becomes `<version>@<date>`; `--recost` re-prices stored tokens without the run dirs | the spec requires cost to be reconstructable when prices change (Flash on 2027-01-01) | spec section 4.4 "Why this shape", spec section 5.3 |
| 8 | the trial dir comes from the row's `trial` field, with a `jobs/dev/*/config.json` scan as fallback; the `{task}__*` glob is gone | Harbor cuts trial-dir names to 32 chars (`pre-application-capacity-response` is 33) and the glob also matched regrade trials and earlier attempts | shapes:61-69, shapes:358 |
| 9 | trajectory totals are read from `final_metrics`; step counts are read for every trial (null when there is no trajectory); `<trial>/result.json` `agent_result` is the last token fallback; `tokens_source` says which was used | ATIF-v1.7 has no per-step metrics, and the file is absent under 2 steps | shapes:206-207, shapes:231-244, shapes:158 |
| 10 | only lines matching `^USAGE {json}` are counted; their token sums give `serve_usage` and `cost_usd_serve` (a line with `"cumulative": true` replaces the sum) | a substring test counted any log line containing "USAGE"; serve.log is cut at 4 MiB, so the sum is a cross-check and never the primary number | shapes:246-254; harness `harness/model.py` `_report_usage` |
| 11 | `grade.json` reader accepts a list or a dict of checks under several keys, keeps `passed: null` when it cannot tell, adds `max_points`, records `grade_keys` and `grader_failed`, and never raises | the kit never parses grade.json and there are at least four grader families; the schema could not be read (gated dataset) | shapes:8, shapes:223-229, shapes:360 |
| 12 | deliverables are looked up in `<trial>/deliverables/files/<path>` with `capture.json`; a directory deliverable is present when any captured file is under it; alternate paths (`/x/...` and `/x/x/...`) count as one deliverable, present if any exists; zips are test-opened; `deliverable_ok` is null when the capture is missing | `<trial>/artifacts/` is Harbor's own collection and may hold untouched baseline files | shapes:48-53, shapes:311-313, shapes:361 |
| 13 | the dev_set reader also returns `time_limit_min`, `final_message`, and the top-level `tasks_repo` / `tasks_revision` | needed by the F6 rule, the rubric-task flag and the dataset-revision check | shapes:309-311, shapes:362 |
| 14 | `--discover` works on its own (first run under `--runs-dir`), and prints token keys, unmapped keys, `kind` values, grade.json top-level keys (unknown ones flagged), capture and trajectory keys, and the first `USAGE` / `FAILURE_SUMMARY` lines | the spec's documented call `collect.py --discover` exited with "give --run or --all"; shapes must be confirmed on the first real run | spec section 4.8 step 6; shapes:229 |
| 15 | `--cell` together with `--all` is refused | one cell file would be stamped on every run | spec `collect.py` main |
| 16 | harness name/tree/commit fall back to `<run>/export.json["harness"]` | `artifacts/manifest.json` exists only after a run finished; export.json has the same dict from the first checkpoint | shapes:24-25, shapes:195, shapes:359 |
| 17 | `model_api` is taken from results.json `model` first, then the cell; a mismatch is recorded as a warning on the run row | results.json says what actually ran | shapes:74 |
| 18 | `date`, `judge_model`, `tasks_revision` are read from results.json; `started` comes from `cell.json` | the spec's `started` read keys that do not exist; mixing judges or dataset revisions must be detectable | shapes:73-80 |
| 19 | rows with `kind == "not run"` are skipped (counted as `n_not_run`); a harness exception is read from `status.startswith("harness:")` into `harness_error` / `harness_exception` | "not run" is a checkpoint placeholder; a replay-graded task has `kind: "ok"` even when the harness timed out | shapes:98-114, shapes:357 |
| 20 | fields added to rows (none renamed or removed): `stage`, `task_set`, `run_kind`, `attempt`, `graded_by`, `verifier_dir`, `tokens_source`, `cost_flags`, `serve_usage`, `cost_usd_serve`, `deliverable_ok`, `capture_error`, `grade_keys`, `grader_failed`, `final_message`, `time_limit_min`, `tasks_revision`, `judge_model`, `date`, `claimed`, `harness_error`, `harness_exception`; run rows add `harness_commit`, `replicate`, `stage`, `task_set`, `run_kind`, `date`, `judge_model`, `tasks_revision`, `complete`, `run_score`, `no_export`, `n_not_run`, `n_costed`, `prices_version`, `cell_file`, `entry_dirty`, `warnings` | traceability, and the inputs of label.py, stats.py and figures.py | shapes:82-96 |
| 21 | re-collecting a run keeps the failure labels already written by label.py; both JSONL files are written atomically | the spec's re-run replaced the rows and lost the labels | spec section 4.7 |

## devlog/report.py

| # | what changed | why | evidence |
|---|---|---|---|
| 22 | the 0.138 floor is printed as "unconfirmed (third-party)" | the number is not on any official page that could be read | facts:63-64 |
| 23 | table gains an `unmeas` column and shows the cost denominator when fewer tasks were costed than scored; footer lines explain both | an unmeasured task scores 0 in the mean; a model without a price would otherwise show a too-low $/task | shapes:75, shapes:85 |
| 24 | warnings when one table mixes judges, dataset revisions, price tables or cost rules, contains `no_price` rows, or pools more than one harness version in one cell; a note when rows come from several harness commits; rows of an offline `--artifacts` regrade are listed apart and not averaged into a cell or model | the spec's reproducibility rules forbid mixing them; the report did not check | spec section 4.5 "Reproducibility rules" |
| 25 | `main(argv=None)` returns a status; a missing or empty attempts file exits 2 with a message | no traceback and no empty table; callable from tests | - |

## devlog/run_cell.sh

| # | what changed | why | evidence |
|---|---|---|---|
| 26 | `PLE_DIR`, `HARNESS_DIR`, `RUNS_DIR`, `ENV_FILE` instead of `../my-harness`, `runs/`, `local.env` relative to cwd; the run dir is outside the entry and gets seconds in its name | separate devkit repo; `--out` must be new, empty and outside the entry | shapes:14, shapes:271 |
| 27 | the cell is parsed once with `tomllib` (Python >= 3.11) and the run stops if that fails; `submission.yaml` gets the model through the same parsed value | the spec wrote `{}` on older Pythons, i.e. ran the defaults under the cell's name | `devlog/spec/orig/run_cell.sh:13-17` |
| 28 | `CONCURRENCY` (alias `TRIALS`) maps to `--trials`; unset, the flag is omitted and eval/run.py sizes it | `--trials` is concurrency, not repeats; the spec's fixed 8 oversubscribes any machine under 48 CPUs / 130 GB and contended CPUs lower timed scores | shapes:267, shapes:294-305 |
| 29 | the entry is restored by an EXIT trap: `git checkout -- <file>` only when the entry is a git repo with that file tracked and unmodified beforehand, otherwise from a backup copy, otherwise the created file is removed | the spec's last line did not run when eval/run.py exited 1 (`set -e`; exit 1 = some task unmeasured), and `git checkout` fails on an untracked file or discards an uncommitted edit | shapes:278 |
| 30 | `<run>/cell.json` records the cell file, its parsed content, the entry path, its commit and dirty flag, tasks, concurrency and start time (written as `<run>.cell.json` and moved in after the run) | `collect.py --all` then needs no `--cell`; the run dir must be empty when eval/run.py starts | shapes:14 |

Additions that have no counterpart in the spec's script (same `# fix:`-free code, documented in the
script header): extra arguments are passed to eval/run.py; `TASKS` accepts `all`/`dev29`/`core8` and
defaults to the cell's `task_set`; `MODEL` fills the `MODEL` placeholder of stage B/C/D/E cells;
`CELL_SUFFIX` is appended to the `cell_id` (smoke runs); a
lock directory stops two cells from rewriting the same entry at once; `EXPORT=1` (no `--no-export`,
refuses unless the entry is git-clean with the cell already applied), `APPLY_ONLY=1`, `DRY_RUN=1`.

## Changes after the independent review (2026-12-10)

Each has a regression test in `tests/`; the three tests that asserted the wrong behaviour were
replaced (`test_by_model_collapses_cells`, the same-id replicate stand-in in `test_replicate_spread`,
the invented `FAILURE_SUMMARY` shape in `tests/synth.py`).

| # | file | what changed | why |
|---|---|---|---|
| 29 (extended) | run_cell.sh | the clean-up runs with `set +e`; a failing `git checkout` falls back to the backup copy and the second file is restored whatever happened to the first; if a file still cannot be put back the script says so, keeps the lock with the backups and exits non-zero | with `.git/index.lock` held by another git process the EXIT trap aborted: the entry kept the cell's `model_api` and config, and the lock blocked every later cell |
| 31 | run_cell.sh | backups of `submission.yaml` / `harness_config.json` live in the lock directory (`runs/.lock-<n>/backup.*`, `clean.*`, `absent.*`, `applied`, `pid`); a lock whose owner process is gone is recovered: the entry is restored from it, with a message, and the run continues | after SIGKILL or power loss the entry stayed on the cell's model and the next run would have backed up the modified files as the original |
| 32 | run_cell.sh | `git rev-parse --verify -q HEAD` | in a repository without commits plain `rev-parse HEAD` prints `HEAD`, which was recorded as `entry_commit` / `harness_commit` |
| 33 | run_cell.sh | `DRY_RUN=1` no longer writes the cell into the entry (still does with `EXPORT=1`, where the git-clean check needs it) | a dry run rewrote both entry files and relied on the clean-up to undo it |
| 34 | collect.py, prices.toml | `cost_flags` gains `cache_write_unpriced` (the model has a cache-write price but no cache-write count exists), `tier_unmodelled` (price entry has `tiered = true`; set on gemini-3.1-pro-preview), `cache_read_price_stale` (a dated entry in force changed input without a cache-read price); `--recost` refreshes the flags | all three make `cost_usd` a lower bound and the caveat was only in the README. No price value changed |
| 35 | report.py, figures.py, devlib.py, collect.py, run_cell.sh | `--by model` takes one stage (default A; `--stage`), or the cells matching `--cells <glob>`; runs with a `CELL_SUFFIX` are left out (`cell_suffix` is recorded in `cell.json` and on each row); the cells pooled into each model row are printed, with a warning when there is more than one; no matching row exits 2 | it averaged every attempt row of a model (smoke runs, knob variants, rungs, full-dev runs): after README steps 8, 11, 12 a model showed n=10 and a score pulled down by the smoke run, and after stage B a cost that is the average of cache on and cache off |
| 36 | report.py, stats.py, figures.py, devlib.py | cells are grouped by `cell_id` without a trailing `-r<N>` (`cell_key`); report.py computes every number from per-task means, so `n` counts tasks and `$/solved` is the cost of one pass over the tasks; `stats.py pair/project` accept a replicate's name for the pooled cell | the shipped stage D files are `<cell>-r1` / `-r2`, so replicates were never pooled and the run-to-run spread was never computed |
| 37 | report.py | `$/solved` and `$/strong` carry the `*` of `$/task` when a task has no cost | they divide the costed tasks' cost by counts over all tasks and were too low without a mark |
| 38 | report.py | `†` after `n` and an INCOMPLETE line when a run of the row has tasks that never ran (`n_not_run` in runs.jsonl) | after an interrupted run the mean covers the finished tasks only (results.json counts the others as 0) |
| 39 | label.py, tests/synth.py | `category_counts` reads `counts_by_category`, the key `harness/phases/failure_log.py` prints (the old names stay as fallbacks); the synthetic `FAILURE_SUMMARY` / `PHASE` lines follow the harness's payloads key for key, and a test checks the key names against the harness source | the real summary was parsed as "no counts", so the F6 / F7 / F10 rules from the harness's own log never fired |
| 40 | collect.py, label.py, tests/synth.py, tests/test_harness_shapes.py | `n_usage_lines` counts model calls only: a `USAGE` line with `"failed": <kind>` (a failed attempt whose usage was billed, `harness/model.py` `_bill_failed`) is left out of the count but its tokens stay in `serve_usage`; a `FAILURE_SUMMARY` line of the error shape (`{"summary", "failures", "error"}`, printed when `summarise()` itself fails) attaches no `harness_failures` instead of an empty count; synth.py's `PHASE` lines carry the real `prev` (`phase`, `ok`, `stop`, `note`, `sec`), a completed run ends with `failure_log`, `FAILURE_SUMMARY`, `done`, and each task has one failed-attempt `USAGE` row; a new test prints the three lines with the harness's own code (`run_phase` / `skip_phase` / `_stdout`, `ModelClient._finish` / `_bill_failed`, the real failure_log phase) and runs collect.py and label.py over them | the fixtures had `prev: {phase, seconds}` and no failed-attempt rows, so a retried call was counted as a turn and an errored summary read as "no failures"; checked against the harness as it is on 2026-12-10 |

## devlog/prices.toml

| what changed | why |
|---|---|
| table names containing a dot are quoted (`["gemini-3.8-flash"]`, `["gemini-3.1-pro-preview"]`, `["glm-5.2"]`) | unquoted, TOML reads `[gemini-3.8-flash]` as table `gemini-3` with sub-table `8-flash`; three models were priced at $0 (#6) |
| commented `cost_rule` in `[_meta]` | the rule can be set per table or per model (#5) |
| `["gemini-3.8-flash@2027-01-01"]` with input 1.50, output 7.50 | the announced change from spec section 5.3, applied only with `--price-date` (#7); the new cache-read price is not in the spec and is not overridden |
| header notes | the Argon deprecation date and all prices are marked as not confirmed by an official PLE source; no price is given for gemini-4-carbon / -neon / -hydrogen |

No price value from the spec was changed.
