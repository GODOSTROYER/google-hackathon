# Reference points: the official PLE leaderboard

These two files are the only numbers in this repository that are not our own measurements. They are
the published results of the organisers' reference harnesses, used as grey context points in
`figures.py score-cost` and as the source of the dev-to-hidden comparison in `stats.py project`.
They are never mixed into `attempts.jsonl` and never presented as results of this harness.

| file | source page | content |
|---|---|---|
| `leaderboard_set_test.csv` | https://ple-bench.com/leaderboard | the 56 hidden test tasks |
| `leaderboard_set_dev.csv` | https://ple-bench.com/leaderboard?set=dev | the 29 public dev tasks |

- Source status: official (ple-bench.com, the competition site).
- Captured: 2026-12-10 (UTC), from the server-rendered HTML of the two pages, transcribed to CSV.
- The copies here are byte-identical to the capture
  (`sha256`: test `1f459b05204801a688d481a4fe601e04cc4a2a86aa3ef78129938ccc9f7ecc98`,
  dev `1349e9628932d7f56cad094bdbac9dc75927990360803dcee30ec97d021e3060`).
  Do not edit them. To refresh, capture the pages again, replace both files, and change the date
  here and `REFERENCE_CAPTURED` in `devlog/figures.py`.

## Columns

`set, domain, n_tasks, rank_in_table, model, harness, native, score, std, cost_usd_per_task, cost_flags, minutes, top_for_model`

- 785 rows per file: `domain` is `overall` or one of the four disciplines, 157 rows each
  (150 model-harness pairs and 7 `HARNESS AVERAGE (21 models)` rows, which the scripts skip).
- `score` is the mean of three runs on a 0 to 1 scale; `std` is the spread across those runs.
- `cost_usd_per_task` and `minutes` are per-task averages. The site's definition: "Cost per task is
  calculated from token usage at list prices, including cached reads."
- `cost_flags`: `≈` estimated cost, `†` no prompt caching, `none` no cost shown.
- In the discipline rows, cost and minutes are the set-wide figures repeated: the site does not
  break cost out by discipline. Only the `overall` rows are plotted against cost.
- `native` marks a model's native harness; `top_for_model` marks its best harness.

## Limits

- The leaderboard does not publish token counts or a price table, so these costs cannot be
  recomputed with `prices.toml`; they are comparable to our `cost_usd` only as far as our price table
  matches the one the organisers used.
- Reference pairs ran at each model's highest reasoning effort, three times, on all tasks of the set.
  A cell of ours that ran core-8 once is not like-for-like with a grey point.
