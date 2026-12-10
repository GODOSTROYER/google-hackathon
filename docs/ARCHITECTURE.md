# Architecture and module contract

This is the build contract for the harness. Module owners code against the
interfaces here; anything not listed is private to its module.

## Runtime picture

```
evaluator ── websocket (16 MiB frames, at most 8 requests in flight) ──> serve.py
serve.py            taskbridge.run(orchestrator.solve)
orchestrator        phase machine + clock + watchdog; always returns a final message
  phases/probe      programmatic: capabilities, file tree, templates, revision signals, MCP catalog
  phases/contract   explorer conversation -> contract.json + requirement ledger
  phases/plan       same explorer conversation -> plan.md (+ naive compliant baseline)
  phases/build      worker conversation: compute, write deliverables early, ledgers
  phases/verify     programmatic linters + fresh-context verifier -> numbered gap list
  phases/repair     worker conversation fixes the gaps (at most max_repair_rounds), re-verify
  phases/close      path linter, closing summary (final_message), failure log, done
model.py            OpenAI-compatible streaming client, retries, cache marks, usage meter, caps
agent.py            the tool-calling loop shared by every role
bridge.py           TaskIO: the only door to the task container (semaphore, mirror cache)
tools/*             python_run, inventory, read_any, write_deliverable, linters, ledger, MCP router
state.py            /tmp/run/<session>/ state, contract, notebook, ledgers, logs
```

Two containers. The **task container** holds the project files, has no network,
and is where deliverables must land. The **serve container** (2 CPUs, 4 GB,
1 GB `/tmp`, 1 GB `$HOME`, read-only root, uid 1000) runs this code and is the
compute engine: `python_run` executes model-written scripts there with the real
libraries, and results are pushed to the task container.

## Hard rules for every module

1. `taskbridge.Cancelled` and `asyncio.CancelledError` always propagate. Catch
   `Exception`, never `BaseException`, and re-raise `taskbridge.Cancelled`.
2. No module ever raises out of a tool handler for an ordinary failure: return
   `"error: ..."` text (or `ToolResult(ok=False)`), so the model can react.
3. Nothing depends on which task is running. No task ids, no matching on
   project names, no reading of graders, reference files or `artifacts/`.
   Classification (discipline, task type) comes from the model reading the
   brief, never from a lookup.
4. Never hard-code `/app`: use `ctx.workdir` and paths from the brief.
5. Every request to the task container goes through `ctx.io` (it holds the
   in-flight semaphore). Never call `ctx.session.exec/read_file/...` directly.
6. Heavy libraries (numpy, pandas, fitz, ifcopenshell, ezdxf, openpyxl, docx,
   reportlab, matplotlib) are imported lazily inside functions: the server
   must accept a WebSocket within 120 s and usually starts in about 1 s.
7. The serve container's root is read-only. Write only under `ctx.state.dir`
   (`/tmp/run/<session>/`), and keep it small (1 GB `/tmp`).
8. Harness working files in the TASK container go under `ctx.state.task_workdir`
   (default `/tmp/ple`), never inside a folder the brief names for deliverables:
   graders export whole deliverable folders, and judges read what is in them.
9. Logs carry digests, sizes, counts and categories, never document text.
10. Python 3.12, standard library + `requirements.txt` only. Two-space indents
    are used in the core modules; either style is fine inside a module, but be
    consistent within a file.

## Shared types (already written)

- `harness/config.py`: `Config`, `load()`. Knobs are attributes; see the file.
  Among them `parallel_tools` (`safe` | `all` | `off`, how one turn's tool
  calls run; see agent.py) and `inventory_chars` (characters of the file
  inventory shown in a prompt, at least 1000).
- `harness/clock.py`: `Clock`: `left()`, `phase_until(phase)`, `can_start(until, min_step)`,
  `frozen()`, `must_stop()`, `minutes_left()`, `stamp()`, `soft_floor()`, `task_total`
  (None when untimed), `short_scale()` (min(1, task_total / 3600)) and
  `scaled(seconds, floor)`: fixed allowances (the agent's `EVENT_GRACE_SEC`
  grace for a call in flight at the freeze, `cfg.wrap_up_sec`, the probe's
  grace) are multiplied by `short_scale()`, never below their floor.
- `harness/state.py`: `RunState` (`dir`, `work`, `mirror`, `extracts`, `contract`,
  `ledger`, `notebook`, `inventory_md`, `capabilities`, `plan_md`, `task_workdir`,
  `mcp_index`, `deliverable_status`, `issues`, `counters`, `event()`, `failure()`,
  `step()`, `upsert_number()`, `upsert_constraint()`, `red_rows()`,
  `deliverable_paths()`, `set_notebook()`, `save()`, `set_phase()`), `digest()`,
  `empty_contract()`, `FAILURE_CATEGORIES`, `FAILURE_STAGES`.
- `harness/tooling.py`: `Ctx`, `ToolSpec`, `ToolResult`, `ToolRegistry`, `params()`,
  `clip_text()`, access classes `READ COMPUTE WRITE MEMORY MCP_READ MCP_CALL`,
  `ROLE_ACCESS`. The verifier role has `READ COMPUTE MCP_READ`: it may search
  and describe application tools but never call them (`MCP_CALL`), and its
  `python_run` is set read-only for the review.
- `ToolSpec(name, description, parameters, handler, access=READ, clip=True,
  exclusive=False)`. `exclusive=True` (set for `bash`): the call runs alone and
  in call order within its turn, whatever its access class, so a `read_file`
  after a `bash` in the same turn waits for it. `access` stays the class that
  decides which roles get the tool.

`Ctx` fields: `session cfg clock state io model relay mcp tools freeze convos`,
plus `workdir`, `instruction`, `log(text)`, `log_json(kind, **fields)`. While an
agent step runs, `ctx.step_until` holds its wrap-up threshold (`python_run`
caps its own timeout with it); it is restored when the step ends. The
orchestrator sets `ctx.io.clock = ctx.clock` after building the context, so
the bridge clamps its own waits to the task clock.

## The contract (`state.contract`)

```json
{
  "task_type": "calculation | drawing | model | memo | review | mixed | unknown",
  "discipline": "electrical | mechanical | civil | structural | unknown",
  "deliverables": [{
    "id": "D1", "path": "/absolute/path/exactly/as/the/brief/writes/it",
    "kind": "file | zip | dir | app_record",
    "format": "xlsx | docx | pdf | md | csv | json | ifc | dxf | py | zip | ...",
    "required_contents": ["verbatim names of sections, tabs, columns, fields, layers"],
    "layout": [{"member": "path/inside/the/zip", "format": "xlsx", "template": "/abs/template/or/null"}],
    "template": "/absolute/path/of/a/template/already/in/the/container or null",
    "grading_surface": "parsed values | named cells | headings | drawing entities | judged narrative"
  }],
  "requirements": [{"id": "Q1", "type": "quantitative | qualitative", "statement": "",
                    "value": null, "unit": "", "source": "file, page/sheet/cell or clause",
                    "hard": true, "check": "the exact test that proves it"}],
  "hard_constraints": [{"id": "H1", "statement": "", "source": "", "limit": "", "check": ""}],
  "objective": {"statement": "", "direction": "min | max | none", "metric": "", "baseline": ""},
  "ambiguities": [{"id": "A1", "issue": "", "adopted": "", "why": ""}],
  "app_actions": [{"id": "M1", "app": "", "action": "", "check": ""}],
  "notes": ""
}
```

## The ledgers (`state.ledger`)

- `numbers`: `{id, name, value, unit, formula, inputs, source, script}`.
- `constraints`: `{id, statement, source, computed, limit, unit, utilisation,
  status: pass|fail|unknown|assumed, hard, note}`. A hard row that is `fail` or
  `unknown` is a red row; red rows block `done` until repaired or declared as an
  assumption in the closing summary.

## An issue (the gap list, `state.issues`)

`{id, severity: blocker|major|minor, deliverable, location, problem, fix,
source: lint|verifier|self, category: <one of FAILURE_CATEGORIES>}`. There is
one renderer: `phases.common.render_issues` uses `linters.render_issues` when
that module imports and its own `builtin_render_issues` otherwise.

## Deliverable status (`state.deliverable_status`)

`path -> {exists, size, is_file, is_dir, is_link, stamp, sha256, parsed_ok, t}`.
`exists` has three states: `True` (present), `False` (looked for and not
there) and `None` / no entry (not checked: nobody looked, or the task container
gave no usable answer). `phases.common.state_of(entry)` gives
`"present" | "missing" | "unknown"`. A path that could not be checked is never
reported MISSING and never becomes a lint gap; the final message lists it as
"not checked". After any `bash` or compute (`python_run`) call the cached
`exists: False` entries are dropped (back to "not checked"), since the command
may have created the file.

## `state.meta` keys

| key | written by | meaning |
|---|---|---|
| `phases` | orchestrator | `name -> {ok, stop, note, sec}` or `{skipped: why}` |
| `last_phase`, `skipped` | orchestrator | the previous phase; skips since the last PHASE line |
| `stopped_by` | orchestrator | `freeze`, `hard_stop` or `cancel` |
| `trivial` | orchestrator | the small-task decision |
| `probe` | orchestrator | scalar fields of the probe's result |
| `infra_dirs`, `infra_guard_dirs` | probe / inventory | infrastructure folders kept out of the inventory (the `inventory` tool and `find_in_docs` skip them); `infra_guard_dirs` is the evaluation-tooling subset, under which the bridge refuses reads |
| `worker_stop`, `worker_role`, `worker_summary` | build / repair (read by close) | how the worker conversation last ended; its reply |
| `files_written` | agent | paths the write tools wrote |
| `background_jobs` | shell | count of marked background jobs (close stops them) |
| `verify` | verify | `{mode, lint, review, passed, stop, rounds}` |
| `repair` | repair | per round `{round, listed, closed, open, regressions, reviewed, stop, changed}` |
| `path_issues`, `closing_summary` | close | path-lint count; the wrap-up reply |
| `failure_summary` | failure_log | the FAILURE_SUMMARY record |
| `task_clock_skew` | linters | measured skew between the task container's clock and ours |

## Lines on stdout

`PHASE {json}` at every phase transition (`phase`, `t`, `min_left`, `until`,
`prev`, `skipped`), a last `PHASE` with `"phase": "done"` (`t`, `min_left`,
`prev`), or `PHASE {"phase": "abort", "error": ...}` when the context could not
be built (orchestrator.py); `USAGE {json}` per model call, and per failed
attempt whose usage the endpoint had already reported (that row carries
`failed`) (model.py); and one `FAILURE_SUMMARY {json}` at the end
(failure_log.py, written once per task). Nothing else is printed during a task.

## Module interfaces

### `harness/bridge.py` — `TaskIO`

```python
class TaskIOError(Exception): ...
@dataclass
class ExecResult: exit_code: int; output: str; truncated: bool; timed_out: bool
class TaskIO:
  def __init__(self, session, cfg, state): ...
  async def sh(self, command, timeout=None) -> ExecResult            # never raises TaskError; exit_code -1 + "error: ..." instead
  async def sh_ok(self, command, timeout=None) -> str                # output; raises TaskIOError on a non-zero exit or a timeout
  async def read_bytes(self, path, max_bytes=None) -> bytes          # any size (chunks past 10 MB); raises TaskIOError
  async def read_head(self, path, n) -> bytes                        # the first n bytes (n <= 10 MB); only about n are transferred
  async def read_text(self, path, max_chars=None) -> str             # utf-8, errors="replace"
  async def write_bytes(self, path, data, verify=True) -> dict       # {"size", "sha256"}; chunks past 10 MB; verify re-reads size (+hash when small)
  async def write_text(self, path, text, verify=True) -> dict
  async def append_text(self, path, text) -> int                     # the new size (-1 unknown)
  async def remove(self, path, recursive=False) -> bool              # one explicit path; recursive only inside the harness workdir
  async def cleanup_staging(self) -> bool                            # clears the harness's own transfer leftovers (close phase)
  async def stat(self, path) -> dict | None                          # {"size","mtime","is_file","is_dir","is_link","stamp"};
                                                                     # None when absent OR when no usable answer came
  async def exists(self, path) -> bool
  async def find(self, root, max_depth=6, limit=5000, prune=()) -> FindResult
                                                                     # list of {"path","size","mtime","type": "f|d|l"};
                                                                     # .truncated, .error
  async def sha256(self, path) -> str | None
  async def local_copy(self, path, refresh=False) -> pathlib.Path    # mirror cache under state.mirror, keyed by size+mtime, capped by cfg.mirror_cap_mb
  async def http(self, url, method="POST", headers=None, body=b"", timeout_sec=120) -> dict
  async def ensure_task_workdir(self) -> str                         # picks a writable harness dir in the task container, sets state.task_workdir
```

Every call holds `asyncio.Semaphore(cfg.max_inflight)` and appends an `io` event
(operation, path digest, bytes, duration, ok). Works with or without python in
the task container (plain coreutils only). Reads under a directory listed in
`state.meta["infra_guard_dirs"]` are refused with a TaskIOError. `stat` cannot
tell "absent" from "no answer"; `phases.common.stat_deliverables` tells them
apart and records the latter as "not checked".

### `harness/model.py` — `ModelClient`

```python
class ContextOverflow(Exception): ...
class BudgetExhausted(Exception): ...      # turn cap or token cap reached
class ModelGiveUp(Exception): ...          # retries exhausted / unrecoverable 4xx
@dataclass
class Reply:
  message: dict        # the assistant turn exactly as it must be appended to the conversation
  text: str
  tool_calls: list     # [{"id", "type": "function", "function": {"name", "arguments"}}]
  finish_reason: str
  cut: bool            # stopped at the output limit
  usage: dict          # {"input_tokens", "output_tokens", "cache_read_tokens"}
class ModelClient:
  name: str; family: str; supports_vision: bool; context_window: int; last_prompt_tokens: int
  def __init__(self, session, cfg, state, client=None): ...
  async def complete(self, messages, tools=None, *, role, tool_choice="auto", timeout=None, effort=None) -> Reply
  def budget_ok(self) -> bool
  def turns_left(self) -> int
```

`complete` streams, retries 408/409/429/5xx/dropped connections with backoff
(never past `timeout`), discards partial replies, marks cache breakpoints for
Claude, maps the effort level per model family, never sends parameters a model
rejects, reports usage three ways (`session.usage`, `state.usage_row`, and a
`USAGE {json}` line on stdout), and enforces `cfg.max_turns` /
`cfg.max_total_tokens`. A context-overflow 400 raises `ContextOverflow`.

### `harness/context.py`

```python
def clip_result(cfg, text, full_path=None) -> str      # per cfg.context_policy
def estimate_tokens(messages) -> int
async def compact(ctx, messages, role) -> bool         # in place; keeps system + first user + notebook + recent turns
```

### `harness/agent.py`

```python
@dataclass
class AgentResult: text: str; stop: str; turns: int; messages: list
# stop: "answer" | "wrap_up" | "turn_cap" | "budget" | "frozen" | "error"
def conversation(system, user) -> list
async def run_agent(ctx, *, role, messages, tools, until, final=False,
                    max_turns=None, on_turn=None, stop_event=None) -> AgentResult
```

`until` is the seconds-left threshold at which the step wraps up (the model is
asked once to stop and answer, with `tool_choice="none"`). Tool calls of one
turn follow `cfg.parallel_tools`: `safe` (default) runs consecutive READ / MCP_READ
calls concurrently and every other call, and every `exclusive` tool,
alone in call order; `all` runs every call concurrently; `off` one at a time.
Results are appended in call order. `final=True`
keeps `session.final_message` up to date. `on_turn(ctx, n, messages)` may return
a user reminder to inject. The loop never raises for model trouble: it returns
`stop="error"` with the best text so far.

### Tools: `harness/tools/<module>.py`, each `def specs(ctx) -> list[ToolSpec]`

| module | tools (access) | programmatic API |
|---|---|---|
| `shell.py` | `bash` (read, exclusive), `read_file` (read), `write_file` (write) | `job_marker(ctx)` |
| `pyrun.py` | `python_run` (compute) | `async start(ctx)`, `async stop(ctx)`, `cleanup_tmp(ctx, force=False) -> int`, `published(ctx) -> list`, `set_read_only(ctx, flag=True)`, `child_env(ctx=None) -> dict` (the whitelisted environment for every child process); ships `harness/runtime/task_io.py` |
| `inventory.py` | `inventory` (read) | `async build_inventory(ctx) -> dict`, `render_inventory(inv, max_chars) -> str` |
| `readers.py` | `read_any`, `find_in_docs`, `view_image` (read) | `async extract(ctx, path, **opts) -> ToolResult` |
| `writers.py` | `write_deliverable`, `make_zip` (write), `check_deliverable` (read) | `async verify_file(ctx, path) -> dict` |
| `linters.py` | `lint` (read) | `async run_linters(ctx, quick=False, budget_sec=120.0) -> list[issue]`, `async path_check(ctx, budget_sec=20.0) -> list[issue]`, `render_issues(issues, max_chars=4000) -> str`; verify passes a clock-derived `budget_sec` |
| `ledger.py` | `notebook`, `ledger_number`, `ledger_constraint`, `ledger_show`, `submit_contract`, `submit_plan` (memory) | `validate_contract(obj) -> (contract, problems)` |
| `mcp.py` | `search_tools`, `describe_tool` (mcp_read), `call_tool` (mcp_call) | `class McpRouter`: `async start()`, `summary() -> str`, `tools` |
| `__init__.py` | | `build_registry(ctx) -> ToolRegistry` (honours `cfg.tool_surface`; compute tools are wrapped so they drop cached `exists: False` statuses), `forget_absent(ctx)`, `async start_services(ctx)`, `async stop_services(ctx, timeout)` |

### Phases: `harness/phases/<name>.py`, each `async def run(ctx, **kw)`

Phases read and write `ctx.state` and return small result objects; the
orchestrator owns ordering, deadlines and fallbacks. See `orchestrator.py`.

### Prompts: `harness/prompts/`

```python
def load(name) -> str                       # raw file text, e.g. load("pack/stage6_review_system")
def render(name, **placeholders) -> str     # {{NAME}} placeholders; unknown ones are left as they are
def system_for(role, ctx) -> str            # role: explorer | worker | verifier | master | fallback
def user_for(step, ctx, **kw) -> str        # step: contract | plan | build | deliverable_first | self_check |
                                            #       verify | repair | wrapup | freeze | master | fallback
```

The prompt pack is stored verbatim under `pack/`; harness addenda, the tool
guide and the hint blocks are separate files that are appended, so the pack text
is never edited. `system_for` composes: pack stage text for the role + the
role addendum + the tool guide for `cfg.tool_surface` + (when
`cfg.prompt_variant == "router"` and the contract already names them) the
discipline and task-type hint blocks. A system prompt never changes during a
conversation (some model routes reject that), so hints that depend on the
contract are delivered in the first user turn of conversations that start
before the contract exists.

### Phases: signatures

Every phase is `async def run(ctx, until, **kw) -> PhaseResult` (`harness/phases/common.py`:
`PhaseResult(ok: bool, stop: str = "", text: str = "", note: str = "")`), where
`until` is the seconds-left threshold at which the phase must wrap up. Phases
keep live conversations in `ctx.convos` (`"explorer"`, `"worker"`) and never
raise except for `taskbridge.Cancelled` / `asyncio.CancelledError`.

Keyword arguments: `contract.run(ctx, until, use_model=True)` (False: the
heuristic contract only), `verify.run(ctx, until, lint_only=False)`,
`close.run(ctx, until, deterministic=False)` (True: no wrap-up model call).

`stop` values: an agent stop (`answer`, `wrap_up`, `turn_cap`, `budget`,
`frozen`, `error`) for model phases, `done` (probe, close, failure_log),
`skipped`, `error` (the phase raised or its agent loop died) and `lint_only`
(verify without a review).

Rules the phases keep:

- **Review verdicts.** `PASS` alone, or leading a sentence that reports nothing
  wrong ("PASS - all verified", "PASS. ..."), on the first or last line, and
  plain "No gaps found" / "All checks passed" are passes. Prose with no
  itemised gap and no problem word is no verdict (not a gap). A review step
  whose stop is `error` (or anything but an answer or a reply to "stop and
  answer") gives no verdict and no gaps; a cut step counts only when its reply
  itemises gaps or says PASS.
- **Repair** runs only when a blocker or major is open, at most
  `cfg.max_repair_rounds` rounds, and stops early when a round closed no gap and
  changed nothing on disk or in the ledger.
- **Small task** (no plan, no reviewer) is never decided on the heuristic
  contract, after a failed contract phase, or with no deliverables.
- **The contract phase** gets a floor window (half its share, at least four
  minimum steps) when start-up overran its window while most of the task is
  still ahead. The heuristic contract skips a bare file name that the
  inventory shows elsewhere (an input named without its folder).
- **Container steps outside the agent loop** (probe box, minimal inventory,
  stashes, small-task check, close steps) are time-boxed with
  `common.bounded` / `common.step_box`, never past the hard stop.
- **Close cleanup** stops marked background jobs, calls
  `ctx.io.cleanup_staging()` and removes the harness's own known file names
  from a task-side folder that had to sit inside the project. It never deletes
  anything else.
