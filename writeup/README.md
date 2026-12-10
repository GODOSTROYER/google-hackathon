# Writeup

How the competition writeup is put together, and what has to be true before it is submitted.

## Files

| File | What it is | Edited by |
|---|---|---|
| `WRITEUP.md` | The draft. Prose is final-form; every value that needs a dev run is a `{{MEASURED: key; what, from which devlog file/column}}` placeholder | hand |
| `measured.example.toml` | Every placeholder key with an empty value. Regenerated from the draft, never edited | `fill.py --write-example` |
| `measured.toml` | The measured values, key -> value. Not committed until it is filled from real runs | hand, from `devlog/report.py` output |
| `fill.py` | Fills the placeholders, or refuses | - |
| `WRITEUP.final.md` | The document to submit. Only ever written by `fill.py` | `fill.py` |
| `make_architecture.py` | Draws Figure 1 | - |
| `figures/architecture.svg`, `.png` | Figure 1, architecture | `make_architecture.py` |
| `figures/score_vs_cost.png` | Figure 2, score against cost | `devlog/figures.py score-cost`, from real runs |
| `figures/failure_codes.png` | Figure 3, failure codes | `devlog/figures.py failures`, from real runs |
| `figures/budget_curve.csv`, `.caption.txt` | Source of the `plateau` value. The picture itself is not linked in the writeup | `devlog/figures.py budget`, from real runs |

Figures 2 and 3 are not drawn here and there is no mock of them: until
`devlog/figures.py` has produced them from `devlog/attempts.jsonl`, `fill.py`
refuses to write the final document because the files are missing.
`figures.py` itself draws nothing without data: it says what is missing and
exits with status 2. Next to each picture it writes a `.csv` of the plotted
numbers and a `.caption.txt`.

## The rule the draft follows

No number that has not been measured appears as a result. Three kinds of number are in the draft:

1. **Measured by us**: always a placeholder until `fill.py` puts the value in.
2. **Reported by others** (the benchmark paper, the public leaderboard, the kit's rules): written out, with the source named in the same sentence.
3. **Facts of the harness** (phase shares, thresholds, round limits): written out; they are defaults in the harness's `harness/config.py`, and Figure 1 reads them from that file.

If you add a sentence with a number, decide which of the three it is. If it is the first, write a placeholder.

## Placeholders

```
{{MEASURED: key; what the value is, and the devlog file and column it comes from}}
{{MEASURED: key; a longer value such as a table or a paragraph (~60 words)}}
```

- `key` is lower-case letters, digits and underscores, and is the name of the entry in `measured.toml`.
- The text after the first `;` tells whoever fills the value in where to get it. It is required.
- `(~N words)` at the end is a word budget for values longer than a number. Without it the value is budgeted at 2 words. Budgets only feed the projected word count; the real limit is checked on the filled document.
- The same key may appear more than once; it gets the same value everywhere.
- A line ending in `<!-- draft-only -->` (the italic notes that open the results sections) and every other HTML comment are dropped from the final document and are not counted as words.

List them with their sources:

```bash
python writeup/fill.py --list
```

## Assembling the document

Run from the devkit root. Any Python 3.11 or newer works; `fill.py` uses the standard library only.

1. Count the draft. The projected count is the fixed text plus each placeholder's budget, and must stay at or under 2,000. **The 2,000-word limit and the three required figures are unconfirmed: they come from a third-party summary of the competition rules, not from an official page.** `fill.py` enforces them anyway and prints this status with every count; change `MAX_WORDS` (or pass `--max-words`) once the official page has been read:

```bash
python writeup/fill.py --count
```

2. Regenerate the key list after any change to the placeholders:

```bash
python writeup/fill.py --write-example
```

3. After the dev runs are collected (`devlog/collect.py`) and reported (`devlog/report.py`), copy the example and fill every value. Every value must be a quoted string, so it appears exactly as written (a bare number is refused: TOML would turn `0.50` into `0.5`); a table or a paragraph goes in a `"""` multi-line string. The draft also asks for `method_confirmed = "yes"`: set it only after checking that the Method, Scaling and Limits sentences it lists describe what was actually done, and edit those sentences where they do not:

```bash
cp writeup/measured.example.toml writeup/measured.toml
```

4. Draw Figure 1 (needs matplotlib; the harness's virtual environment has it). The script lays the figure out on an 800 px grid, fails if any two labels overlap or a label leaves its box, and reads the phase shares and watchdog thresholds from the harness's `harness/config.py` when the harness repository sits next to this one:

```bash
../ple-harness/.venv/bin/python writeup/make_architecture.py
```

5. Label the failed attempts (rule proposals first, then the human re-read; `devlog/label.py` documents the steps), then draw the data figures. Each command needs matplotlib and real rows in `devlog/attempts.jsonl`:

```bash
python devlog/label.py propose
```

```bash
../ple-harness/.venv/bin/python devlog/figures.py score-cost
```

```bash
../ple-harness/.venv/bin/python devlog/figures.py failures
```

```bash
../ple-harness/.venv/bin/python devlog/figures.py budget
```

The last one writes `figures/budget_curve.csv` and its caption, which state the plateau rule's outcome for the `plateau` placeholder.

6. Fill:

```bash
python writeup/fill.py
```

`fill.py` writes `writeup/WRITEUP.final.md` only if every placeholder has a value, every confirmation the draft requires (`<!-- requires: key; ... -->`) is `"yes"`, no `{{` is left, the filled document, counted as written, is at most 2,000 words, and every linked figure exists. Otherwise it lists what is wrong, writes nothing and exits non-zero:

| Exit code | Meaning |
|---|---|
| 0 | written (or the query succeeded) |
| 1 | usage or file error (for example no `measured.toml`) |
| 2 | a placeholder is unfilled or malformed, or a required confirmation is not `"yes"`; each one is listed with its source |
| 3 | over the word limit |
| 4 | a linked figure file is missing |

An empty value, a bare number, `TBD`, `TODO`, `?`, `n/a`, `-`, `to be measured`, `[MEASURED]` and similar count as unfilled, and so does a value that holds an HTML comment (`<!--`) or braces. If `fill.py` refuses, an older `WRITEUP.final.md` is left untouched and is stale: delete it rather than submit it.

## How words are counted

Whitespace-separated tokens that contain at least one letter or digit, over the whole final document exactly as filled (nothing inside a value is set aside): headings, table cells, figure captions and link targets all count; bare markdown syntax (`|`, `---`, `#`) does not. This is stricter than most counters. The submission site's own counter is the authority; check the final text there with room to spare.

## Tests

```bash
../ple-harness/.venv/bin/python -m pytest tests/test_fill.py -q
```

The tests cover the refusal rules on synthetic drafts and also check the real draft: placeholders well formed and each naming its source file, `measured.example.toml` in step with the draft and holding no values, the draft within the limit, and exactly three figures linked.

## Before submission

Every line must be true. None of them can be checked off from memory.

**Numbers**

- [ ] `python writeup/fill.py` exits 0 and reports a count at or under 2,000 (or under the official limit, once read).
- [ ] Every value in `measured.toml` was copied from `devlog/report.py` output or computed from `devlog/attempts.jsonl` / `devlog/runs.jsonl`; none was estimated, rounded up or remembered.
- [ ] The rows behind the headline numbers come from the submitted harness commit and the submitted `model_api` (`harness_commit`, `harness_tree` and `model_api` columns of `attempts.jsonl`).
- [ ] All runs in one table used the same judge, the same dataset revision and the same price table (`prices_version`), and the document names all three.
- [ ] Every comparison states `n`; a difference smaller than the replicate spread is not described as an effect.
- [ ] Numbers quoted from the paper or the leaderboard still match the source and are attributed in the sentence that uses them.
- [ ] The "What did not work" section reports real negative results from the knob cells, not hypotheticals.
- [ ] The engineer comparison paragraph is either filled from a real graded attempt or removed together with its bold lead-in and its placeholder.

**Text**

- [ ] The method section describes what was actually run (iteration subset, one knob at a time, replicates, the four `max_turns` steps, how failure codes were assigned). Edit it if the runs differed.
- [ ] The design section still matches the harness at the submitted commit (phase names, shares, thresholds, round limits). `make_architecture.py` re-reads the shares; the prose does not.
- [ ] No sentence presents the judging criteria, the stage-2 mechanics or a score floor as official unless it has been read on the official competition page; third-party summaries are not a source.
- [ ] No task instruction text, file content or values from any task appear, in prose, figures or the failure case. Failure cases describe mechanisms.
- [ ] No personal details, no API keys, no model named as an author.

**Figures**

- [ ] `figures/architecture.png` was regenerated after the last change to the harness's phase shares or thresholds, and it has been looked at, at 800 px wide.
- [ ] `figures/score_vs_cost.png` and `figures/failure_codes.png` were produced by `devlog/figures.py` from the same `attempts.jsonl` the numbers come from. Neither was drawn, retouched or mocked.
- [ ] Axis labels, units and `n` are on each data figure; the plateau sentence in the text is the one `figures/budget_curve.caption.txt` states.
- [ ] Figure 2 as drawn by `devlog/figures.py` carries a dashed line for a stage-2 score floor, labelled unconfirmed (third-party). Either that label is still on the figure, or the floor has been read on an official competition page.

**Entry**

- [ ] `uv run python -m kit check <entry>` ends in `ready to submit` for the commit the writeup names.
- [ ] The open questions on submission mechanics (which portal takes the writeup, word limit, required figures, how many submissions) have been answered from the official competition pages.
