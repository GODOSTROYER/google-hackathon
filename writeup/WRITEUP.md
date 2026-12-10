# Contract, ledger, clock: a harness built around the hard-constraint gate

<!--
DRAFT. Not for submission as it stands.
- Every value that needs a dev run is a MEASURED placeholder. `python writeup/fill.py` fills them
  from writeup/measured.toml and refuses to write the final document while one is empty.
- These HTML comments are removed from the final document and are not counted as words.
- Figures 2 and 3 (score_vs_cost, failure_codes) are drawn by devlog/figures.py from real runs.
  They do not exist until then, and fill.py refuses to finish without them.
-->

## Summary

*The MEASURED placeholders in this section are filled from `devlog/runs.jsonl` / `devlog/attempts.jsonl` by `writeup/fill.py` after the dev runs.* <!-- draft-only -->

- **What we built.** A six-phase harness whose central object is a ledger of hard constraints: each is a row with a computed value, a limit and a pass or fail, and a failing row is repaired or declared before the task ends.
- **What it scored.** On the 29 dev tasks with {{MEASURED: submitted_model; the model_api of the submitted cell, runs.jsonl model_api}} it scores {{MEASURED: dev_score; mean score of the submitted cell on all 29 dev tasks, runs.jsonl mean_score averaged over its replicates}} (run means span {{MEASURED: dev_score_spread; lowest and highest runs.jsonl mean_score among the replicates of the submitted cell (~3 words)}} over {{MEASURED: dev_replicates; number of full-dev-set replicates of the submitted cell, attempts.jsonl replicate}} runs) at {{MEASURED: dev_cost_per_task; mean cost per task in USD of the submitted cell, runs.jsonl mean_cost_usd}} per task.
- **Where it still fails.** {{MEASURED: summary_top_failure; one sentence naming the most frequent primary failure code of the submitted cell and its count, attempts.jsonl failure_code (~20 words)}}

## 1. What the score rewards

Tasks graded on constraints and a design objective score each deliverable item as `s = 0.4·p + 0.6·G·O'` (kit, `docs/rules.md`). `p` is the fraction of constraints met. `G` is 1 only if every hard (safety or feasibility) constraint holds, so one missed hard constraint caps the item at 0.4. `O'` is the objective, normalised between an unoptimised compliant baseline and the certified bound. A task with no result scores 0, files written before a failure are still graded, and on judged tasks the judge also reads the final message.

The benchmark paper (Han et al., arXiv:2610.30537) reports three things that shaped the design:

1. **The gate, not the average, is where points go.** For the strongest baseline, items on co-authored tasks satisfy 91% of their constraints on average, yet only 41.3% satisfy every hard constraint.
2. **Zeros are common.** 23.2% of all baseline runs score 0; of those, 25.3% end without a gradable deliverable and 70.4% deliver files the grader scores 0.
3. **Time is not the binding limit.** The same baseline uses 63 of the 360 minutes allowed per task; the rest is room for checking.

It also reports a 50-point spread across models against a median 3.0 points across harnesses for one model, and a mean 15.4-point range for one task over three runs. We therefore expected a small harness effect and treat single-task differences as noise.

## 2. Design

![Figure 1. The harness. The evaluator relays every request to the task container; six phases share one clock and one run state; the verifier starts from a fresh context.](figures/architecture.png)

**Six phases, one clock.** Probe is code only: it records what the task container can run, the file tree, templates, revision signals and the catalogue of any MCP application servers. Contract and plan are one "explorer" conversation; build and repair are one "worker" conversation; verify is a new conversation each round. Phase shares of the clock (5, 8, 7, 40, 20 and 20%) are caps: a phase that ends early hands its time on. Every phase is guarded: one failing does not stop the next. A task whose validated contract shows no hard constraint, no objective and one small text deliverable skips the plan and the verifier.

**The contract.** Before any computing, the explorer submits a JSON contract that the harness validates: every deliverable path exactly as the brief writes it, with its format, required contents and template; each requirement with its source; each hard constraint with its limit and the test that proves it; the objective and its unoptimised compliant baseline; and each ambiguity with the reading adopted.

**The ledger.** This is the device aimed at the 41.3%. Every hard constraint in the contract becomes a ledger row: statement, source, computed value, limit, utilisation, and a status of pass, fail, unknown or assumed. A hard row that is failing or unknown is a red row: the linter reports it, the repair rounds work on it, and any that remains is declared in the closing summary. A second ledger records each delivered number with its inputs, formula, source and script, so a repair re-derives a value instead of patching it.

**Fresh-context verification.** Linters run first. Then a verifier starts a new conversation holding the brief, the contract and the lint findings, but none of the worker's reasoning. It has inspection tools only (no file-writing, ledger or application-action tools), opens the files itself and returns a numbered gap list, which the worker repairs for at most two rounds, each checked again.

**Deliverable first.** The worker writes a valid minimal version of every deliverable early and improves it in place, and is reminded if a contracted path is still empty a third of the way into the build. A run that later times out or crashes still leaves gradable files, which addresses the no-deliverable quarter of zeros.

**Clock and watchdog.** Twenty minutes before the limit the watchdog freezes scope: no new work, check what exists, write the closing summary. Five minutes before, it ends the task with whatever is on disk. The closing summary is rebuilt from run state after every phase, so a cancelled or crashed task still ends with one.

**Compute where the libraries are.** The task container has no network and an unknown toolset, so model-written scripts run in the harness's own container, which ships numerical, spreadsheet, document, PDF and CAD/BIM libraries, and results are pushed to the task container as files. Arithmetic is done by code, not by the model.

**Cost levers.** Three, each a configuration knob so its effect can be measured:

- *Caching:* explicit cache marks for the model family that needs them, and a system prompt that never changes within a conversation.
- *Digests:* tool output enters the conversation clipped to head and tail; the full extract stays on disk and is searched, not re-read.
- *Effort routing:* effort is set per role (high for explorer and verifier, medium for worker and repair, low for wrap-up), except that Claude keeps one level per conversation.

Per-task caps on model calls and tokens bound the worst case.

## 3. Method

<!-- requires: method_confirmed; the method was carried out as written: iteration on eight dev tasks chosen to mirror the hidden discipline mix, one knob changed at a time, the full dev set run only for surviving configurations, the headline configuration replicated, failure codes proposed by rule and then settled by reading each attempt (section 3); the model-call cap raised from 40 to 320 in four steps (section 4, Scaling); judged tasks scored locally with the judge named in section 8 and costs from the dated price table (section 7). Edit any sentence that does not describe what was done before setting this to yes. -->

One experiment *cell* is a model plus a dictionary of knobs, stored as a file and copied into the entry's `harness_config.json` for the run; every log row records the cell, its knobs and the entry's commit. We iterated on eight dev tasks chosen to mirror the hidden set's published discipline mix, changed one knob at a time, and ran the full dev set only for configurations that survived.

Each task attempt becomes one row of `devlog/attempts.jsonl`: score, status, token counts as reported, cost from a dated price table with the cost rule stated, the deliverables present, the grader's checks, and the trial directory. The headline configuration is replicated and stated with its spread; `n` is given wherever it is 1.

We report *cost per solved task* (total cost divided by tasks scoring at least 0.5) rather than score per dollar, which rewards a cheap model that solves nothing.

Each failed attempt gets one primary code from a fixed ten-code taxonomy (misread source, wrong criterion, arithmetic or units, deliverable missing or unparseable, incomplete, out of time or context, tool misuse, geometry violation, unverified, stopped early), proposed by rule from mechanical evidence, then settled by reading the attempt.

## 4. Results

*The MEASURED placeholders in this section are filled from `devlog/runs.jsonl` / `devlog/attempts.jsonl` by `writeup/fill.py` after the dev runs.* <!-- draft-only -->

**Score and cost across models.**

{{MEASURED: cross_model_table; markdown table, one row per model: tasks, replicates, mean score, spread, cost per task, cost per solved task, tasks solved; from devlog/report.py --by model over attempts.jsonl (~80 words)}}

For reference, the public leaderboard lists {{MEASURED: reference_dev_point; best reference-harness dev-set score and cost per task for the submitted model, devlog/reference/leaderboard_set_dev.csv; a leaderboard figure, not our measurement (~6 words)}} for the same model on the dev set.

**Scaling.** Figure 2 plots dev score against cost per task for every cell. We also raised the cap on model calls from 40 to 320 in four steps, calling a plateau the first step whose gain per doubling is below 0.01. {{MEASURED: plateau; one sentence: the plateau step and its cost per task, or that none was found in the range, and the last step's score change with n; figures/budget_curve.csv, written by devlog/figures.py budget (~25 words)}}

![Figure 2. Dev score against cost per task: one point per cell, the frontier of our cells, and the public leaderboard's reference pairs in grey.](figures/score_vs_cost.png)

**What each mechanism bought.**

{{MEASURED: ablation_table; markdown table, one row per knob changed alone (verify_loop, deliverable_first, context_policy, effort, cache, tool_surface, prompt_variant): score change, cost change, n, spread; from the knob cells in attempts.jsonl (~45 words)}}

In the submitted configuration {{MEASURED: n_solved; dev tasks scoring at least 0.5, runs.jsonl n_solved_05}} of 29 tasks are solved at {{MEASURED: cost_per_solved; total cost divided by tasks scoring at least 0.5 for the submitted cell, attempts.jsonl score and cost_usd}} per solved task; {{MEASURED: cache_read_share; cache_read tokens as a share of input tokens for the submitted cell, attempts.jsonl tokens (~1 words)}} of input tokens were cache reads, and a task took {{MEASURED: minutes_per_task; mean minutes per task for the submitted cell, attempts.jsonl seconds}} minutes on average.

**Against an engineer.** {{MEASURED: engineer_comparison; short paragraph: one dev task done by the harness and by a licensed engineer, both scored by the task's grader (attempts.jsonl score; the engineer's grade.json), time taken, where they differed; delete paragraph and heading if no comparison was run (~45 words)}}

## 5. Failure analysis

*The MEASURED placeholders in this section are filled from `devlog/runs.jsonl` / `devlog/attempts.jsonl` by `writeup/fill.py` after the dev runs.* <!-- draft-only -->

![Figure 3. Primary failure code of each dev attempt scoring below 0.5, by model and by discipline.](figures/failure_codes.png)

Of the attempts in the submitted cell, {{MEASURED: zero_score_attempts; attempts scoring 0, attempts.jsonl score}} scored 0 and {{MEASURED: missing_deliverable_attempts; attempts with any declared deliverable absent, attempts.jsonl deliverables present}} left a declared deliverable missing. We labelled {{MEASURED: n_labelled; failed attempts given a primary failure code, attempts.jsonl failure_code}} failed attempts; the three most frequent codes were {{MEASURED: failure_top3; the three most frequent failure codes with their counts, attempts.jsonl failure_code (~10 words)}}. The weakest discipline was {{MEASURED: worst_discipline; discipline with the lowest mean score and that score, attempts.jsonl discipline and score (~3 words)}}.

{{MEASURED: failure_case; one paragraph on a real failed dev attempt: what the harness did, which check failed, and which mechanism let it through, described without quoting task content; taken from the trial_dir of one attempts.jsonl row (~60 words)}}

## 6. What did not work

*The MEASURED placeholders in this section are filled from `devlog/runs.jsonl` / `devlog/attempts.jsonl` by `writeup/fill.py` after the dev runs.* <!-- draft-only -->

{{MEASURED: negative_results; two or three sentences, each naming a change that lowered the score or raised cost without gain, with its delta and n; from the knob cells in attempts.jsonl (~50 words)}}

## 7. Limits

- **Small sample.** The dev set has 29 tasks and single tasks swing widely; differences smaller than the replicate spread are not findings.
- **Dev is not test.** The hidden set has a different discipline mix, and the public leaderboard shows reference harnesses scoring lower on it than on dev (0.483 against 0.551 for one pairing).
- **One model tuned.** Knobs chosen on one model may not carry over to another.
- **The contract is only as good as its reading.** A hard constraint the explorer never extracts gets no ledger row. The verifier is the only second chance, and it is the same model.
- **Self-classification.** Discipline and task type come from the model's reading of the brief; a wrong reading selects the wrong method hints.
- **Local judge and prices.** Judged tasks were scored locally and may differ from official grading; costs use a dated price table we assembled, as no official one is published.

## 8. Reproducibility

The entry is one commit ({{MEASURED: harness_commit; commit of the submitted harness, attempts.jsonl harness_commit}}) holding the harness, its configuration file and the artifacts exported by the kit's `eval/run.py` from that harness and model. Dependencies are pinned. The harness never branches on a task's identity and never reads graders, reference files or its own artifacts; `docs/FAIRPLAY.md` maps each rule to the code and to a check.

Runs used dataset revision {{MEASURED: dataset_revision; runs.jsonl tasks_revision of the submitted run}}, judge {{MEASURED: judge_model; runs.jsonl judge_model of the reported runs}}, and price table {{MEASURED: prices_version; attempts.jsonl prices_version}}. To regenerate every number: `devlog/run_cell.sh` per cell, then `devlog/collect.py`, `devlog/label.py`, `devlog/report.py`, `devlog/figures.py` and `writeup/fill.py`.
