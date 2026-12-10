# Experiment cells

One TOML file is one cell: a model plus the ten harness knobs, run by `devlog/run_cell.sh`.
Keys are flat. Bookkeeping keys: `cell_id`, `model_api`, `stage`, `task_set` (`core8` or `dev29`),
`replicate`. Every other key is a knob, and the knob names and types are exactly
`Config.knobs()` in the harness's `harness/config.py`. All ten knobs are written in every cell, so a
cell keeps its meaning if the harness defaults move.

Validate after any edit (imports `Config` from the harness, changes nothing):

```bash
python3 devlog/check_cells.py
```

The harness loader silently resets a bad value to its default; `check_cells.py` is what catches a
misspelt value before it runs under the wrong name.

## The MODEL placeholder

Cells of stages B, C, E and the `D-any-*` cells have `model_api = "google-cloud/MODEL"` and `MODEL`
in their `cell_id`. `run_cell.sh` fills both from the `MODEL` environment variable and stops if it is
not set:

```bash
MODEL=gemini-3.8-flash devlog/run_cell.sh devlog/cells/B-effort-medium.toml
```

The run is then recorded as cell `B-gemini-3.8-flash-effort-medium`.

## Stage A: baseline, one cell per model, core-8, default knobs

| cell file | model | purpose |
|---|---|---|
| `A-claude-opus-5-5.toml` | claude-opus-5-5 | cross-model table; control for stage B on this model |
| `A-gemini-4-argon.toml` | gemini-4-argon | same |
| `A-gemini-3.8-flash.toml` | gemini-3.8-flash | same; the cheap model stage B starts on |
| `A-gemini-3.1-pro-preview.toml` | gemini-3.1-pro-preview | cross-model table |
| `A-glm-5.2.toml` | glm-5.2 | cross-model table |
| `A-gpt-oss-120b.toml` | gpt-oss-120b | cross-model table |
| `A-gemma-4-26b.toml` | gemma-4-26b | cross-model table |
| `A-llama-4-maverick.toml` | llama-4-maverick | cross-model table |

These eight are the models the live competition guide lists.

### optional/: three more models, run only after confirming they are submittable

| cell file | model | note |
|---|---|---|
| `optional/A-gemini-4-carbon.toml` | gemini-4-carbon | listed by the kit's `docs/models.md` (eleven models) and served by `kit/model_proxy/config.yaml`, but NOT on the live guide's list of eight |
| `optional/A-gemini-4-neon.toml` | gemini-4-neon | same |
| `optional/A-gemini-4-hydrogen.toml` | gemini-4-hydrogen | same |

They are in a sub-folder so that `for c in devlog/cells/A-*.toml` does not run them. `prices.toml` has
no entry for these three, so their rows get `cost_usd: null` until official list prices are added.

## Stage B: one knob changed against the default, core-8

The control of every stage B cell is the stage A cell of the same model. Run on
`MODEL=gemini-3.8-flash` first, then on the primary model.

| cell file | changed knob | default | question |
|---|---|---|---|
| `B-effort-medium.toml` | `effort = "medium"` | `"auto"` | what thinking tokens buy; they bill as output |
| `B-effort-high.toml` | `effort = "high"` | `"auto"` | same |
| `B-effort-max.toml` | `effort = "max"` | `"auto"` | same |
| `B-context-raw.toml` | `context_policy = "raw"` | `"digest"` | cost of untruncated tool output |
| `B-verify-none.toml` | `verify_loop = "none"` | `"plan-then-verify"` | what the verify loop buys in score and costs in tokens |
| `B-verify-self-check.toml` | `verify_loop = "self-check"` | `"plan-then-verify"` | same, the cheaper gate |
| `B-deliverable-first-off.toml` | `deliverable_first = false` | `true` | whether writing the deliverable early protects the score |
| `B-cache-off.toml` | `cache = false` | `true` | cost of running without explicit cache breakpoints. Meaningful on Claude only: Gemini caches on its own |
| `B-tools-bash.toml` | `tool_surface = "bash"` | `"full"` | bash only against bash plus MCP |
| `B-prompt-staged.toml` | `prompt_variant = "staged"` | `"router"` | prompt structure |
| `B-prompt-master.toml` | `prompt_variant = "master"` | `"router"` | same |
| `B-turns-320.toml` | `max_turns = 320` | `160` | the spec's 160 vs 320 comparison. Same config as stage C's 320 rung at default knobs: run one of the two |

## Stage C: budget rungs, core-8, one model

| cell file | `max_turns` | purpose |
|---|---|---|
| `C-turns-040.toml` | 40 | budget curve (`figures.py budget`) |
| `C-turns-080.toml` | 80 | same |
| `C-turns-160.toml` | 160 | same |
| `C-turns-320.toml` | 320 | same |

Before running, edit the other nine knobs to the config chosen after stage B, identically in all
four files, and validate with `python3 devlog/check_cells.py --allow-chosen-config` (without the flag
the validator requires stage C cells to differ from the defaults in `max_turns` only).

## Stage D: all 29 dev tasks, with replicates

| cell file | model | replicate | purpose |
|---|---|---|---|
| `D-claude-opus-5-5-r1.toml`, `-r2.toml` | claude-opus-5-5 | 1, 2 | cross-model table on the full dev set; run-to-run spread |
| `D-gemini-4-argon-r1.toml`, `-r2.toml` | gemini-4-argon | 1, 2 | same |
| `D-gemini-3.8-flash-r1.toml` | gemini-3.8-flash | 1 | same, one run |
| `D-any-r1.toml`, `-r2.toml`, `-r3.toml` | `MODEL` | 1, 2, 3 | full dev runs of any other model (for example one of the optional three) |

Edit the knobs to the chosen config before running (same knobs in every replicate of a model).

`-r1`, `-r2`, `-r3` files are replicates of ONE cell: `collect.py` keeps the `cell_id` as written,
and `report.py`, `stats.py` and `figures.py` group runs by the `cell_id` without its trailing `-r<N>`
(`D-claude-opus-5-5`), so the run-to-run spread comes out of `stats.py cells`.

## Stage E: final artifacts

| cell file | purpose |
|---|---|
| `E-final.toml` | the submitted config on the submitted model, all 29 tasks, exported into the entry's `artifacts/`. Run it with the `APPLY_ONLY=1`, commit, `EXPORT=1` sequence in the root README |

Stage F (offline regrade of the committed artifacts) needs no cell: it is `eval/run.py --artifacts`.
