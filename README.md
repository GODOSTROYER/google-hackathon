# ple-harness

An entry for the Physical-Engineering's Last Exam (PLE) harness competition, named
`ple-ledger-harness` in `submission.yaml`. This README assumes you have the competition kit
(`google-research/ple`) cloned next to this repository at `../ple`.

## What this entry is

A WebSocket server that drives one model through a PLE task in six phases: probe, contract, plan,
build, verify, and repair-and-close (repair and close share the last slice of the clock). The design follows the scoring rule in the kit's `docs/rules.md`:
on constraint-and-objective tasks one missed hard constraint caps a deliverable item at 0.4, and a
task that ends without a result scores 0. So the harness first turns the brief into a validated
contract (deliverable paths exactly as written, requirements, hard constraints, objective), keeps a
ledger with one pass/fail row per hard constraint, writes a first version of every deliverable
early, has the work reviewed by a verifier that starts from a fresh context, and runs everything
against one clock with a watchdog that ends the task with a summary before the limit.

Model-written calculation scripts run in the serve container, where the numerical, spreadsheet,
document, PDF and CAD/BIM libraries of `requirements.txt` are installed, and their results are
pushed into the task container as files; the task container has no network and an unknown
toolset. The protocol layer is the kit's `taskbridge.py`, unmodified. How the modules fit together
is in [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md); how each competition rule is met is in
[`docs/FAIRPLAY.md`](docs/FAIRPLAY.md). No dev-set result is claimed in this repository: measured
numbers live in the dev kit's log and writeup.

## The loop

Shares are fractions of the task clock (6 hours unless `time_budget_min` sets less). They are caps:
a phase that ends early hands its time to the next one.

| Phase | Share | What it produces | What guards it |
|---|---|---|---|
| Probe (`phases/probe.py`) | 5% | What the task container can run, the file inventory (templates, output folders, revision and status signals), the MCP tool catalogue. Report in run state and at `<task_workdir>/inventory.md` | No model call. Time-boxed to its share or 5 minutes, whichever is less. Evaluation and application infrastructure folders are not entered. Degrades to a plain listing |
| Contract (`phases/contract.py`) | 8% | `contract.json`: deliverables with exact paths, formats, required contents and templates; requirements with sources; hard constraints with limits and checks; objective and baseline; ambiguities with the reading adopted. A provisional final message naming the paths | The contract is validated (`tools/ledger.py`, `validate_contract`). If the model never submits one: JSON found in its reply, then one follow-up turn, then a contract built from the paths the brief names |
| Plan (`phases/plan.py`) | 7% | `plan.md` in the same explorer conversation, with the unoptimised compliant baseline | `submit_plan` lists every contract id the plan does not mention |
| Build (`phases/build.py`) | 40% | The deliverables at the contracted paths; the numbers ledger and the constraint ledger | Writers read every file back and parse it. Reminders: a contracted path still missing after 35% of the build window; hard-constraint rows still failing or unchecked at 70%; an empty notebook |
| Verify (`phases/verify.py`) | 20% | A numbered gap list (at most 15), lint blockers first | Programmatic linters, then per `verify_loop` a verifier in a new conversation that gets the brief, the contract and the lint findings but not the worker's conversation |
| Repair and close (`phases/repair.py`, `phases/close.py`, `phases/failure_log.py`) | 20% | Repaired files; the final message (summary plus a machine-made block: every contracted path with its real status, the hard-constraint tally, rows not passing declared as known gaps); the failure log | At most `max_repair_rounds` rounds, each linted again, regressions recorded. Path check on every contracted path. Background jobs stopped. Only files the harness registered as its own are removed |

**Watchdog.** `harness/orchestrator.py` runs the phases as one child task and polls the clock
(`harness/clock.py`) every 2 seconds, and more often near a threshold. At freeze (`freeze_sec`, 20
minutes left) it sets a flag: the running agent loop wraps up, model phases that have not started
are skipped, and the run goes to linting and close. At hard stop (`hard_stop_sec`, 5 minutes left)
it cancels the phases and returns a final message composed from run state, with no model call. On a
short task both thresholds scale down (15% and 5% of the task). On `cancel` it returns at once with
the same state-built message; `session.final_message` is refreshed after every phase, so
`taskbridge` has a message to send even when the handler itself is cancelled.

**When a phase fails.** Every phase runs behind a guard: an exception is recorded in the failure
log and the next phase still runs. If the build phase dies with nothing delivered, one plain
worker loop (`phases/fallback.py`) runs in its place; if the whole sequence dies, the same fallback
runs when time allows and nothing was delivered, followed by a close. That close makes its one
summary call only if the fallback ran; otherwise it composes the final message from run state.

**Small tasks.** A task skips the separate plan and the verifier (linters still run) when the
model's contract was submitted and validated (never for the contract built from the brief's paths
as a last resort), has no hard constraint, no objective, at most four requirements and exactly one
small plain-text deliverable, the brief is under 1,500 characters and the workspace holds at most
25 files (`orchestrator.py`, `is_small_task`). The test reads the shape of the contract and the
workspace, never the identity of the task.

Variants (`prompt_variant`): `router` is the loop above with method-hint blocks for the discipline
and task type the contract names; `staged` is the loop without hints; `master` is one conversation
driven by the master prompt. The prompt pack under `harness/prompts/pack/` is stored verbatim and
checked against `SHA256SUMS` by the tests.

## Tool surface

What the model can call, by module in `harness/tools/` (`tool_surface: "full"`). Roles see a tool
only if its access class is granted to them in `harness/tooling.py` (`ROLE_ACCESS`); the verifier
gets no `write`, `memory` or `mcp_call` tools. With `tool_surface: "bash"` only the first three exist.

| Tool | Access | What it does |
|---|---|---|
| `bash` | read | Runs a command in the task container (fresh shell per call), returns exit code and output |
| `read_file` | read | Reads a text file from the task container, whole or a numbered slice; refuses binary files |
| `write_file` | write | Creates or overwrites a plain-text file in the task container |
| `python_run` | compute | Runs a Python script in the serve container with the real libraries and no network; a helper module reads from and publishes to the task container |
| `inventory` | read | The probe's cached file inventory, or the detail for one path |
| `read_any` | read | Reads any project file as addressed text: PDF pages and tables, spreadsheet cells with formulas, Word and presentation files, DXF drawings, IFC models, CSV, XML, JSON |
| `find_in_docs` | read | Searches the extracted text of many project documents at once; hits come back grouped by file with their location |
| `view_image` | read | Renders a PDF page, an image file, a DXF layout or an SVG as a picture for the model to look at |
| `write_deliverable` | write | Creates or replaces a deliverable with the right writer for its format, then reads it back and parses it |
| `make_zip` | write | Builds a zip deliverable deterministically (sorted members, fixed timestamps) and checks every member |
| `check_deliverable` | read | Reads a file or folder back from the task container and parses it; reports size, hash and structure |
| `lint` | read | Runs the programmatic checks on the contracted deliverables and the ledgers; returns the numbered gap list or PASS |
| `notebook` | memory | Replaces the working notebook, the only memory that survives context compaction |
| `ledger_number` | memory | Records a number with its value, unit, formula, inputs and source |
| `ledger_constraint` | memory | Records or updates a constraint row: computed value, limit, utilisation, status |
| `ledger_show` | memory | Shows the ledgers as a compact table, red rows first |
| `submit_contract` | memory | Submits the task contract as structured data |
| `submit_plan` | memory | Stores the plan and reports contract ids it does not cover |
| `search_tools` | mcp_read | Finds tools of the task's MCP application servers by keyword (the catalogue is never put in the prompt) |
| `describe_tool` | mcp_read | Shows one MCP tool's description and input schema |
| `call_tool` | mcp_call | Calls one MCP tool after checking the arguments against its schema |

The three MCP tools exist only when the task lists MCP servers. When a task's catalogue is small,
its tools are also offered directly under their own names (`tools/mcp.py`, `direct_specs`).

## Knobs: `harness_config.json`

A flat JSON file at the repository root, next to `serve.py`. Every key is optional; a missing file,
an unknown key or a value of the wrong type leaves the default in place, so a bad experiment cell
cannot stop a task. Keys that are not knobs (`cell_id`, `model_api`, `replicate`, ...) are ignored
by the harness and kept for the dev log. `PLE_<KEY>` environment variables override the file.
The file in the repository sets the ten experiment knobs to their defaults and `cell_id` to
`default`.

The table below is generated from `harness/config.py` (field names, defaults, and the comment
written next to each field), so it cannot drift from the code. Do not edit it by hand. To
regenerate it, run this from the repository root, then check `git diff README.md`:

```bash
.venv/bin/python - <<'EOF'
import ast, io, json, re, tokenize
from pathlib import Path
src = Path("harness/config.py").read_text(encoding="utf-8")
comments = {t.start[0]: t.string.lstrip("# ").rstrip()
            for t in tokenize.generate_tokens(io.StringIO(src).readline) if t.type == tokenize.COMMENT}
code_lines = {n.lineno for n in ast.walk(ast.parse(src)) if hasattr(n, "lineno")}
cls = next(n for n in ast.parse(src).body if isinstance(n, ast.ClassDef) and n.name == "Config")
rows, group = [], ""
for node in cls.body:
  if not isinstance(node, ast.AnnAssign) or node.target.id == "extra":
    continue
  above, line = [], node.lineno - 1
  while line in comments and line not in code_lines:
    above.insert(0, comments[line]); line -= 1
  for text in list(above):
    m = re.fullmatch(r"-+ (.*?) -+", text)
    if m:
      group = re.sub(r" \(.*\)$", "", m.group(1)); above.remove(text)
  meaning = " ".join(above + [comments[node.lineno]] if node.lineno in comments else above)
  default = json.dumps(ast.literal_eval(node.value)).replace("|", "\\|")
  rows.append(f"| `{node.target.id}` | `{default}` | {group} | {meaning.replace('|', chr(92) + '|')} |")
table = "\n".join(["| Key | Default | Group | Meaning (the comment in `harness/config.py`) |", "|---|---|---|---|"] + rows)
readme = Path("README.md")
text = readme.read_text(encoding="utf-8")
begin, end = "<!-- knobs:begin -->", "<!-- knobs:end -->"
readme.write_text(text[:text.rindex(begin) + len(begin)] + "\n" + table + "\n" + text[text.rindex(end):], encoding="utf-8")
print(f"{len(rows)} knobs written to README.md")
EOF
```

<!-- knobs:begin -->
| Key | Default | Group | Meaning (the comment in `harness/config.py`) |
|---|---|---|---|
| `effort` | `"auto"` | experiment knobs | "auto": per-role levels from the `effort_<role>` knobs below; or one of EFFORT_LEVELS for every call. |
| `max_turns` | `160` | experiment knobs | Model calls allowed per task, all roles together. Stage C's x-axis. |
| `context_policy` | `"digest"` | experiment knobs | "digest": tool output clipped to `tool_result_chars`, full extracts kept on disk and grepped; "raw": tool output passed through up to `raw_result_chars`. |
| `verify_loop` | `"plan-then-verify"` | experiment knobs | "plan-then-verify": linters + fresh-context verifier + repair rounds. "self-check": linters + one self-review turn by the worker, no verifier. "none": path linter only. |
| `deliverable_first` | `true` | experiment knobs | Write a valid minimal version of every deliverable early, then improve. |
| `cache` | `true` | experiment knobs | Explicit cache_control breakpoints for Claude (others cache implicitly). |
| `tool_surface` | `"full"` | experiment knobs | "full": python_run + read_any + write_deliverable + MCP router + ledger. "bash": bash / read_file / write_file only (the plan-verify surface). |
| `prompt_variant` | `"router"` | experiment knobs | "router": staged loop + discipline and task-type hint blocks. "staged": staged loop, no hint blocks. "master": one conversation driven by the master prompt. |
| `max_total_tokens` | `30000000` | budgets | Total tokens (input + output, as reported by the provider) allowed per task; reaching it forces wrap-up. 0 disables the cap. |
| `time_budget_min` | `0.0` | budgets | Optional soft wall-clock budget in minutes, smaller than the task limit. 0 means "use the task's own limit". |
| `share_probe` | `0.05` | budgets | Phase shares of the effective budget (probe, contract, plan, build, verify, repair+close). They are caps, not targets. |
| `share_contract` | `0.08` | budgets |  |
| `share_plan` | `0.07` | budgets |  |
| `share_build` | `0.4` | budgets |  |
| `share_verify` | `0.2` | budgets |  |
| `share_close` | `0.2` | budgets |  |
| `freeze_sec` | `1200.0` | budgets | Watchdog thresholds, in seconds of task time left. T-20 min: freeze scope, verify, write summary |
| `hard_stop_sec` | `300.0` | budgets | T-5 min: send done regardless |
| `max_repair_rounds` | `2` | budgets |  |
| `min_step_sec` | `120.0` | budgets | A phase starts only with at least this long before its own wrap-up. |
| `wrap_up_sec` | `240.0` | budgets | One wrap-up model call may take this long. |
| `max_output_tokens` | `32000` | model call |  |
| `effort_explorer` | `"high"` | model call |  |
| `effort_worker` | `"medium"` | model call |  |
| `effort_verifier` | `"high"` | model call |  |
| `effort_repair` | `"medium"` | model call |  |
| `effort_wrapup` | `"low"` | model call |  |
| `effort_master` | `"high"` | model call |  |
| `effort_fallback` | `"medium"` | model call |  |
| `retry_waits` | `[5, 15, 30, 60, 120]` | model call | Seconds between retries once quick retries are exhausted. |
| `stream` | `true` | model call |  |
| `vision` | `true` | model call | Send page images to models that accept them (Claude, Gemini). |
| `tool_result_chars` | `6000` | context | digest policy: head + tail kept in context |
| `raw_result_chars` | `40000` | context | raw policy |
| `compact_at_tokens` | `140000` | context | Compaction starts when the last prompt exceeded this many tokens. |
| `compact_keep_tokens` | `40000` | context | After compaction the conversation keeps roughly this many recent tokens. |
| `notebook_max_chars` | `4000` | context |  |
| `max_inflight` | `6` | tool layer | evaluator allows 8; keep headroom for done/log |
| `exec_timeout_sec` | `120` | tool layer |  |
| `python_timeout_sec` | `300` | tool layer |  |
| `python_max_timeout_sec` | `900` | tool layer |  |
| `python_memory_mb` | `2500` | tool layer |  |
| `mirror_cap_mb` | `400` | tool layer | local cache of task files in the serve container |
| `mcp_timeout_sec` | `300` | tool layer |  |
| `mcp_search_limit` | `8` | tool layer |  |
| `parallel_tools` | `"safe"` | tool layer | Tool calls of one turn: "safe" runs read-only calls concurrently and every changing call alone; "all" runs every call concurrently; "off" one at a time. |
| `inventory_chars` | `9000` | tool layer | Characters of the file inventory shown to the model in a prompt. |
| `final_message_words` | `300` | close |  |
| `task_workdir` | `"/tmp/ple"` | close | Directory in the TASK container for the harness's own working files (contract, plan, ledger). Must stay outside every deliverable folder. |
| `run_root` | `"/tmp/run"` | close | Directory in the SERVE container for run state. |
| `export_trajectory` | `true` | close |  |
| `log_level` | `"info"` | close |  |
<!-- knobs:end -->

Rows with an empty meaning have no comment in `harness/config.py`. For those: `share_*` are the
phase shares described at `share_probe`; `effort_<role>` is the reasoning effort of that role's
model calls when `effort` is `"auto"` (for a Claude model the level is fixed per conversation, so
`effort_wrapup` and `effort_repair` only apply to other model families); `log_level` is reserved
and nothing reads it yet; `max_repair_rounds` is clamped to 0..4, `max_turns` to at
least 4, `max_inflight` to 1..7 and `inventory_chars` to at least 1000 when the file is loaded,
and an unknown value of `effort`, `context_policy`, `verify_loop`, `tool_surface`,
`prompt_variant` or `parallel_tools` falls back to its default. Without a value in the file,
the `REASONING_EFFORT` and `MAX_OUTPUT_TOKENS` environment variables set `effort` and
`max_output_tokens`.

The ten experiment knobs the dev log records per run are those returned by `Config.knobs()`:
`effort`, `max_turns`, `context_policy`, `verify_loop`, `deliverable_first`, `cache`,
`tool_surface`, `prompt_variant`, `max_total_tokens`, `time_budget_min`.

## Unit tests

No network, no Docker, no model. From the repository root:

```bash
.venv/bin/python -m pytest tests -q
```

One module:

```bash
.venv/bin/python -m pytest tests/test_pyrun.py -q
```

`tests/test_prompts.py::test_pack_equals_the_build_spec` compares the stored prompt pack with the
build spec it was extracted from. The spec is not in this repository: the test is skipped unless
`PLE_BUILD_SPEC` names the file. The pack's `SHA256SUMS` check always runs.

The server's own self-check imports every harness module, loads the prompts and builds the tool
registry on a dummy task; the `install` step of `submission.yaml` runs it, so a broken bundle fails
the build and not a task. It exits 0 when the bundle is sound:

```bash
.venv/bin/python serve.py --selfcheck
```

`tests/fakes.py` plays the task container on the local filesystem; `tests/fake_evaluator.py`
speaks the wire protocol (8 requests in flight, cancel, the 10-second grace); `tests/fake_model.py`
and `tests/fake_mcp.py` stand in for the model endpoint and an MCP server.

## `kit check`

`kit check` builds the entry in the kit's builder image, starts the server behind the egress
proxy, tests the model, and runs a smoke task and an MCP task. It needs a local Docker daemon and
`uv`. All commands run from the kit's root.

```bash
cd ../ple
```

Check `submission.yaml` alone (no Docker):

```bash
uv run python -m kit validate ../ple-harness
```

Start the kit's local proxy for the `google-cloud` models. It bills your own Google Cloud project:

```bash
gcloud auth application-default login
```

```bash
export VERTEXAI_PROJECT=<your-gcp-project> MODEL_PROXY_KEY=$(openssl rand -hex 24)
```

```bash
kit/model_proxy/start.sh &
```

```bash
export MODEL_PROXY_URL=http://localhost:4000
```

Run every stage:

```bash
uv run python -m kit check ../ple-harness
```

Also check that a cancelled task still ends with `done` (cancels a long task after 45 seconds):

```bash
uv run python -m kit check ../ple-harness --cancel-test
```

The last line says `ready to submit` only when every stage passes, `artifacts/` is valid and
committed, and the entry is the root of its own repository with everything committed. Until
`artifacts/` exists the stages can pass while the last line says what is still missing. Logs are in
`~/.cache/plebench/<name>/`.

## Running the dev set through the dev kit

The dev kit (`../ple-devkit`) runs experiment cells against this entry and logs score and cost.
A cell is a TOML file naming a model and the ten experiment knobs; `devlog/run_cell.sh` writes it
into this entry's `submission.yaml` and `harness_config.json`, calls the kit's `eval/run.py` with
`--no-export`, and puts both files back however the run ends. It needs the same proxy as
`kit check`, a Hugging Face token with access to the gated dataset, and an env file at
`../ple/local.env` (see the kit's `eval/README.md`).

```bash
cd ../ple-devkit
```

Print the `eval/run.py` command a cell would run, without running it:

```bash
DRY_RUN=1 devlog/run_cell.sh devlog/cells/A-claude-opus-5-5.toml
```

Run the cell (its `task_set` decides the tasks; `TASKS=all` runs the 29 dev tasks):

```bash
devlog/run_cell.sh devlog/cells/A-claude-opus-5-5.toml
```

Collect every run into `devlog/attempts.jsonl` and `devlog/runs.jsonl`:

```bash
python3 devlog/collect.py --all
```

Print the score and cost table:

```bash
python3 devlog/report.py --by model
```

The artifacts that go into the entry must be exported from the committed entry. Write the final
cell into the entry, commit it, then export:

```bash
APPLY_ONLY=1 MODEL=<model-id> devlog/run_cell.sh devlog/cells/E-final.toml
```

```bash
EXPORT=1 MODEL=<model-id> devlog/run_cell.sh devlog/cells/E-final.toml
```

## Before you commit

- Set your own git identity in this repository before the first commit; the entry is one public
  commit and carries its author:

```bash
git config user.name "<your name>"
```

```bash
git config user.email "<your email>"
```

- Run the unit tests and `kit check` (above) on the tree you are about to commit.
- `artifacts/` must come from the final export of the committed entry (see the dev-kit section).

## Fair play

The harness is built to the fair-play rules of the kit's `docs/rules.md`. It never does any of the
following; [`docs/FAIRPLAY.md`](docs/FAIRPLAY.md) maps each rule to the code and to a check.

- **No task-id branching.** Nothing in the code names a task or matches on project names. The
  discipline and task type that select a hint block come from the model's own reading of the
  brief, never from a lookup.
- **No reading of graders, reference files or its own artifacts.** They are not in the repository,
  not in the build, and no code path opens them. The probe does not enter evaluation or
  application infrastructure folders in the task container, and the harness refuses file reads
  under the evaluation-tooling ones (`bash` excepted; row 2 of `docs/FAIRPLAY.md`).
- **No provider-side search or code execution.** Requests carry only function tools defined in
  this repository. Code runs in the serve container.
- **No bypassing the egress proxy.** The only outbound client is the model client, through the
  proxy the evaluator sets. Model-written scripts run with no proxy variables and no credentials,
  so they have no network; the harness's other child processes (the document parser and the IFC
  probe) get the same environment (row 7 of `docs/FAIRPLAY.md`).
- **No retained task content.** Logs carry digests, sizes, counts and categories. Run state lives
  under `/tmp` in the serve container and ends with it.

Everything task-specific that the harness uses comes from the task's own files and instruction at
run time. What it brings with it is method knowledge (the prompt pack and the hint blocks under
`harness/prompts/`), which can be read in full. The topics of the discipline hint blocks were
chosen from the public titles of the dev tasks and from the benchmark paper; they hold methods and
formulas, no task values, and a block is selected by the discipline and task type the model reads
from the brief, never by which task is running (row 1 of `docs/FAIRPLAY.md`).

## Licence

Apache-2.0, the same licence as the kit; see [`LICENSE`](LICENSE). `taskbridge.py` is copied
unmodified from the kit (`sample_submissions/taskbridge.py`, Copyright Google LLC, Apache-2.0).
To confirm it is unmodified:

```bash
cmp taskbridge.py ../ple/sample_submissions/taskbridge.py
```

## Known limits

- **Nothing here is measured.** This README describes mechanisms. Whether they raise the score, and
  at what cost, is a question for the dev runs; phase shares, thresholds and effort levels are
  starting values that have not been tuned on data.
- **Not yet run against the real gateway.** The unit tests use a fake model, a fake evaluator and
  a fake MCP server. `kit check` and a dev-set run are the first real tests.
- **The verifier is the same model.** A fresh context removes the worker's reasoning, not the
  model's blind spots.
- **Read-only review is partly an instruction.** The verifier has no file-writing, ledger or
  application-call tools and `python_run` refuses writes during a review, but `bash` is classed as
  a read tool and is not sandboxed.
- **The ledger gates what the model records.** A hard constraint the explorer does not extract has
  no row, and a row's status is what the worker's own check reported. The harness enforces that
  rows exist and are not red at the end, or are declared; it does not prove them.
- **Classification is the model's.** A wrong discipline or task type selects the wrong hint block.
- **Small serve container.** 2 CPUs and 4 GB: at most two scripts run at once, each under
  `python_memory_mb`, and the local cache of task files is capped at `mirror_cap_mb`. A very large
  model or drawing can exceed these.
- **Unknown task toolset.** The probe adapts to what the task container has; a tool the brief
  expects but the container lacks is worked around in the serve container where a library exists,
  and not otherwise.
- **Run-log frames name tools.** A tool-call log line carries the tool's name and its argument
  names; argument values appear only as lengths, file extensions and short hashes. When a task's
  MCP tools are offered directly, their names are the task's own. See row 10 of `docs/FAIRPLAY.md`.
