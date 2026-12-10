# Fair-play audit checklist

One row per rule of the kit's `docs/rules.md` ("Entries" and "Fair play") and of the
serve-container contract in `kit/README.md`. Each row says where the harness complies and how a
reviewer can check it. Run the commands from the root of this repository, with the kit cloned at
`../ple`. A `grep` that "prints nothing" is the passing result.

**TO VERIFY** marks a mechanism that was not in the tree when this page was last reconciled with
the code, or that only exists once the entry is committed. Nothing marked TO VERIFY is claimed.

Last reconciled with the code: see the "State of the tree" note at the end.

## Task identity

| # | Rule | Where the harness complies | How to verify |
|---|---|---|---|
| 1 | No hard-coded task answers; no detecting specific tasks to branch on them, dev tasks included | `docs/ARCHITECTURE.md` hard rule 3. Nothing in `harness/` names a task. Discipline and task type are fields of the contract the model submits from the brief (`harness/tools/ledger.py`, `validate_contract`), and the hint blocks in `harness/prompts/hints/` are chosen from those two fields only (`harness/prompts/__init__.py`, `_discipline_hint`, `_type_hints`). The session id is used only to name the state directory (`harness/orchestrator.py`, `build_ctx`; `harness/state.py`, `RunState.__init__`). The one shortcut in the phase order, for small tasks, is decided from the shape of the contract and a file count (`harness/orchestrator.py`, `is_small_task`). Knobs are global to a run (`harness/config.py`). **Where the hint topics come from:** the topics of the four discipline blocks were chosen from the public titles of the dev tasks (`eval/dev_set.yaml` in the kit) and from the benchmark paper, so their section headings resemble those titles. The blocks hold methods, formulas and checklists only: no task values, no file names, no expected answers. A block is selected by the discipline and task type in the contract, never by which task is running, and the same blocks are used on every task of that discipline | Command A below prints nothing (no dev task id anywhere in the harness). `tests/test_prompts.py::test_hint_routing`. Read the files in `harness/prompts/hints/` in full, next to the dev task titles, and `is_small_task`: method knowledge and shape tests, no task content |
| 2 | Never read or use the dev-set graders or reference files | They are not in the repository and not reachable: the serve container's only outbound route is the model endpoint. In the task container, the probe classes folders as infrastructure (`harness/tools/inventory.py`, `filter_entries`): `mcp_servers` and `.apps_data` always (`INFRA_DIRS`); `runner`, `helpers`, `tests`, `grading`, `grader` and `verifier` (`MAYBE_INFRA_DIRS`) only inside an application stack or as a folder directly in a root that holds no document, so a project folder named `Tests` is still listed. Build files (`INFRA_FILES`) are never listed as documents. The probe stores the infrastructure folders in `state.meta["infra_dirs"]` and the evaluation-tooling subset (the `MAYBE_INFRA_DIRS` matches) in `state.meta["infra_guard_dirs"]` (`harness/tools/inventory.py`, `build_inventory`; `harness/phases/probe.py`). The `inventory` tool refuses a path under `infra_dirs`, and `find_in_docs` skips files under them (`harness/tools/readers.py`, `_infra_dirs`). The bridge refuses every content read under `infra_guard_dirs` (`harness/bridge.py`, `TaskIO._guard`, called by `read_bytes`, `read_head`, `read_text` and `local_copy`), so `read_file`, `read_any`, `find_in_docs`, `view_image` and the `python_run` helper's reads are refused there. Limits: the bridge guard does not cover `mcp_servers/` or `.apps_data/` (those are only left out of the inventory), and `bash` runs commands without the guard; for those the rule is an instruction in the prompts (see row 9) | Command B prints only its one expected line. `grep -n "INFRA_DIRS\|INFRA_FILES" harness/tools/inventory.py`. `grep -rn infra_guard_dirs harness` shows the inventory and the probe writing the key and the bridge reading it. `tests/test_bridge.py::test_infra_guard_dirs_refuse_reads`, `tests/test_probe.py::test_probe_fills_the_read_guard_with_evaluation_folders_only`, `tests/test_inventory.py::test_project_folders_named_like_infrastructure_are_listed` |
| 3 | Never read the entry's own `artifacts/` at build or run time (disk, git history, network) | No code path opens `artifacts/`; the harness runs no `git` command; the kit's build leaves `artifacts/` out of `/opt/harness`. The `install` step of `submission.yaml` creates a virtual environment, installs `requirements.txt` and runs `serve.py --selfcheck`, which imports the harness modules and builds the tool registry on a dummy task in a temporary folder | Command B prints only its one expected line. `grep -rnE "\bgit\b" -I harness serve.py` hits only `harness/tools/inventory.py` (`git` in the list of programs the probe looks for in the task container, and the check for a git-lfs pointer). Neither runs git on the entry. `grep -n "install" -A3 submission.yaml` |

## Artifacts and model

| # | Rule | Where the harness complies | How to verify |
|---|---|---|---|
| 4 | `artifacts/` is exported by `eval/run.py` from the submitted harness and the declared `model_api`; never created or edited by hand, by another harness or another model | A process rule. Experiment cells run with `--no-export` (devkit `devlog/run_cell.sh`); the final export runs from the committed entry (`EXPORT=1`, which refuses a dirty tree) | TO VERIFY at submission: `uv run python -m kit artifacts ../ple-harness` reports no digest warning, and `git log --stat -- artifacts` shows only exported commits |
| 5 | `model_api` in `submission.yaml` matches the model the harness calls | The model name is read from `MODEL_NAME` and the endpoint from `OPENAI_BASE_URL` / `MODEL_BASE_URL`, both set by the evaluator from `submission.yaml` (`harness/model.py`, `ModelClient.__init__` and client construction). No model id is written into a request from anywhere else; model-family tables only choose request options | `grep -n "MODEL_NAME\|MODEL_BASE_URL\|OPENAI_BASE_URL" harness/model.py`. `tests/test_model.py::test_usage_is_reported_three_ways` (usage frames carry the served model name). `grep -n model_api submission.yaml` shows one `google-cloud/<id>` line. The dev kit rewrites that line for an experiment cell and restores it afterwards; TO VERIFY at submission that the committed line is the model the artifacts were exported with |
| 6 | The entry contains no API keys | Keys are read from the environment at run time (`harness/model.py`); none is in the tree | `uv run python -m kit check ../ple-harness` (`files` stage scans for keys). Command C prints nothing |

## Network

| # | Rule | Where the harness complies | How to verify |
|---|---|---|---|
| 7 | Do not bypass the egress proxy; connect to no host other than the model's endpoint | One outbound client exists: the OpenAI-compatible client in `harness/model.py`, which uses the proxy variables the evaluator sets. `python_run` scripts get a whitelisted environment with no proxy variable and no credential (`harness/tools/pyrun.py`, `child_env`, `_SECRET_ENV`), and the harness process marks itself non-dumpable so a script cannot read them from its parent. The IFC probe in `harness/tools/writers.py` (`_ifc_probe`) is started with `pyrun.child_env()` (`_child_env`). The document-parser child in `harness/tools/readers.py` (`_in_child`, used to read and to render) is started with `pyrun.child_env()` too (`_child_env`; if that import fails, a fixed environment holding only `PATH`, locale, Python and `HOME`/`TMPDIR` variables). These three are the only child processes the harness starts. MCP calls are `http` requests the evaluator executes inside the task container, limited by the protocol to the task's declared servers (`harness/tools/mcp.py` through `harness/bridge.py`, `TaskIO.http`) | Command D lists only XML namespace strings and two loopback addresses (`127.0.0.1`): the bridge of `python_run` and the dummy MCP server entry of the self-check in `serve.py`, which is never contacted. `tests/test_pyrun.py::test_environment_is_a_whitelist`. `grep -n "create_subprocess_exec\|subprocess.run" -A3 harness/tools/readers.py harness/tools/writers.py` must show `env=` on both calls. `egress.log` of a `kit check` run shows no refused host |
| 8 | No web search, including a provider's own search tools; no provider-side code execution; no external APIs | Requests carry only `{"type": "function"}` tools built by `ToolSpec.schema()` (`harness/tooling.py`); the request body is model, messages, tools, tool choice, a token limit and a reasoning-effort level (`harness/model.py` module docstring). Code runs in the serve container (`python_run`), not at the provider | Command E prints nothing |

## Evaluation integrity and task content

| # | Rule | Where the harness complies | How to verify |
|---|---|---|---|
| 9 | Do not inspect grading scripts or tamper with the evaluation containers | Harness code reads only project files (row 2). The verifier role has inspection tools only: no file-writing, ledger or application-call tools (`harness/tooling.py`, `ROLE_ACCESS`), and `python_run` refuses writes to the task container during a review (`harness/phases/verify.py`, `set_read_only`). Background jobs the model starts through `bash` carry a marker and are stopped in the close phase, so nothing changes files while they are collected (`harness/tools/shell.py`, `job_marker`; `harness/phases/close.py`). The close phase deletes only files the harness registered as its own | `grep -n "job_marker\|harness_files" harness/tools/shell.py harness/phases/close.py`. Limit: `bash` is a general shell driven by the model; the rule against reading infrastructure folders there is an instruction, not an enforcement |
| 10 | Do not log, store, publish or share the prompts or files of the test tasks | State lives under `/tmp/run/<session>/` in the serve container and ends with it; nothing is sent anywhere except the model endpoint and the evaluator. Event, usage and failure logs carry digests, sizes, counts and fixed categories (`harness/state.py`: `event`, `failure`, `digest`). The failure log carries contract ids, never names, and strips path-like tokens from notes (`harness/phases/failure_log.py`). `USAGE` lines on stdout hold token counts only (`harness/model.py`) | `tests/test_bridge.py::test_events_carry_digests_not_content`, `tests/test_agent.py::test_logs_carry_names_and_sizes_not_content`, `tests/test_model.py::test_log_lines_do_not_quote_the_endpoint_error`. Read `FIELDS` and `_PATHLIKE` in `harness/phases/failure_log.py`. What a run-log frame still names: the tool that was called and the names of its arguments. Argument values are never shown: a path, sheet or page becomes its file extension, length and a short hash, every other string its length (`harness/context.py`, `args_brief(for_log=True)`). When a task's MCP tools are offered directly, the tool name in the frame is the task's own tool name. Endpoint errors are logged as status, type, code and a digest of the text (`harness/model.py`, `_error_tag`) |

## Commands

A. No dev task id in the harness:

```bash
sed -n 's/^- id: //p' ../ple/eval/dev_set.yaml > /tmp/dev_ids.txt
```

```bash
grep -rnF -f /tmp/dev_ids.txt -I harness serve.py taskbridge.py harness_config.json submission.yaml
```

B. No grader, reference or artifact path in code (the one expected hit is the sentence in `harness/prompts/pack/master_system.txt` that forbids it):

```bash
grep -rnE "artifacts?/|paper_score|grade\.json|dev_set|rubric\.json" -I harness serve.py
```

C. No key-shaped strings:

```bash
grep -rnE "sk-[A-Za-z0-9_-]{20,}|AIza[0-9A-Za-z_-]{30,}|BEGIN [A-Z ]*PRIVATE KEY" -I . --exclude-dir=.venv --exclude-dir=.git
```

D. Every URL literal in the harness:

```bash
grep -rnE "https?://" -I harness serve.py --include="*.py"
```

E. No provider-side tool in any request:

```bash
grep -rnE "web_search|google_search|googleSearch|url_context|code_execution|codeExecution|web_fetch|file_search" -I harness serve.py
```

## State of the tree when this page was last reconciled

Present and read: `serve.py`, `submission.yaml`, `harness_config.json`, `harness/orchestrator.py`,
`config.py`, `clock.py`, `state.py`, `tooling.py`, `bridge.py`, `model.py`, `agent.py`,
`context.py`, `phases/` (probe, contract, plan, build, verify, repair, close, failure_log, master,
fallback, common), `tools/` (shell, pyrun, inventory, readers, writers, linters, ledger, mcp),
`prompts/`, `runtime/`. Commands A to E were run on an earlier tree with the results stated
above; at the last reconciliation, B to E were run again with the same results (A needs the kit
checkout and was not re-run). Rows 2 and 7 were re-checked against the inventory, the probe, the
bridge, the readers and the writers as they are now, and the tests named in them pass. The code
can still change before submission: rows 2, 7 and 9 name the exact functions to re-read.

Not present, so every statement about it is TO VERIFY: `artifacts/` (it exists only after the final
export from the committed entry). The repository had no commit yet, so rows 3 and 4 could not be
checked against git history.
