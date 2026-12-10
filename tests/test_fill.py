"""Tests for writeup/fill.py: placeholders, the refusal rules and the word limit.

Run from the devkit root:
    ../ple-harness/.venv/bin/python -m pytest tests/test_fill.py -q
"""
from __future__ import annotations

import importlib.util
import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WRITEUP_DIR = ROOT / "writeup"

_spec = importlib.util.spec_from_file_location("writeup_fill", WRITEUP_DIR / "fill.py")
fill = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fill)


DRAFT = """# Title

<!-- a draft note with a {{MEASURED: ghost; never required, it sits in a comment}} -->

*Filled later by fill.py.* <!-- draft-only -->

The score is {{MEASURED: dev_score; mean score, runs.jsonl mean_score}} at
{{MEASURED: cost; mean cost per task in USD,
runs.jsonl mean_cost_usd}} per task, again {{MEASURED: dev_score; mean score, runs.jsonl mean_score}}.

{{MEASURED: table; markdown table from report.py (~12 words)}}

![Figure 1. A figure.](figures/one.png)
"""


def setup(tmp_path: Path, draft: str = DRAFT, measured: str | None = None, figure: bool = True):
    (tmp_path / "WRITEUP.md").write_text(draft, encoding="utf-8")
    if measured is not None:
        (tmp_path / "measured.toml").write_text(measured, encoding="utf-8")
    if figure:
        (tmp_path / "figures").mkdir(exist_ok=True)
        (tmp_path / "figures" / "one.png").write_bytes(b"\x89PNG\r\n")
    return [
        "--writeup", str(tmp_path / "WRITEUP.md"),
        "--measured", str(tmp_path / "measured.toml"),
        "--out", str(tmp_path / "WRITEUP.final.md"),
    ]


FULL = 'dev_score = "0.5"\ncost = "$4.20"\ntable = """\n| a | b |\n|---|---|\n| 1 | 2 |\n"""\n'


# ---------------------------------------------------------------- parsing and counting

def test_placeholders_are_found_with_key_description_and_line():
    found = fill.find_placeholders(fill.body_of(DRAFT))
    assert [p.key for p in found] == ["dev_score", "cost", "dev_score", "table"]
    assert found[0].description == "mean score, runs.jsonl mean_score"
    assert found[1].description == "mean cost per task in USD, runs.jsonl mean_cost_usd"  # spans two lines
    assert found[0].line == 7 and found[3].line == 11
    assert all(not p.problem for p in found)


def test_budget_is_read_from_the_description():
    found = {p.key: p for p in fill.find_placeholders(fill.body_of(DRAFT))}
    assert found["table"].budget == 12
    assert found["cost"].budget == fill.DEFAULT_BUDGET


def test_count_words_skips_comments_draft_only_lines_and_bare_syntax():
    text = "# One two\n\n<!-- three four -->\n\n*five six* <!-- draft-only -->\n\n| a | b |\n|---|---|\n\nseven, eight.\n"
    assert fill.count_words(text) == 6  # One two a b seven, eight.


def test_projected_count_is_fixed_text_plus_budgets():
    fixed = fill.fixed_words(DRAFT)
    assert fill.projected_words(DRAFT) == fixed + 2 + 2 + 2 + 12
    assert "ghost" not in [p.key for p in fill.find_placeholders(fill.body_of(DRAFT))]


# ---------------------------------------------------------------- refusal rules

def test_refuses_and_lists_every_unfilled_placeholder(tmp_path, capsys):
    args = setup(tmp_path, measured='dev_score = "0.5"\ncost = ""\n')
    assert fill.main(args) == fill.EXIT_UNFILLED
    err = capsys.readouterr().err
    assert "NOT written" in err
    assert "cost is empty or not a value" in err
    assert "table is missing from the measured file" in err
    assert "dev_score" not in err
    assert not (tmp_path / "WRITEUP.final.md").exists()


@pytest.mark.parametrize("value", [
    '""', '"   "', '"TBD"', '"todo"', '"?"', '"{{MEASURED: x; y}}"', "true",
    # weak stand-ins, whatever the case, brackets or closing punctuation
    '"n/a"', '"N/A"', '"TBD."', '"-"', '"to be measured"', '"[MEASURED]"', '"(n/a)"', '"{MEASURED: later}"',
    # bare numbers would be re-rendered by TOML (0.50 -> 0.5), so only strings are values
    "0.50", "12", "1e1",
])
def test_values_that_are_not_measurements_count_as_unfilled(tmp_path, value):
    args = setup(tmp_path, measured=FULL.replace('dev_score = "0.5"', f"dev_score = {value}"))
    assert fill.main(args) == fill.EXIT_UNFILLED
    assert not (tmp_path / "WRITEUP.final.md").exists()


def test_malformed_placeholder_is_refused(tmp_path, capsys):
    draft = DRAFT + "\nBad: {{MEASURED: the mean score}} and {{MEASURED: Bad Key; text}}.\n"
    args = setup(tmp_path, draft=draft, measured=FULL)
    assert fill.main(args) == fill.EXIT_UNFILLED
    assert capsys.readouterr().err.count("malformed placeholder") == 2
    assert not (tmp_path / "WRITEUP.final.md").exists()


def test_stray_braces_are_refused(tmp_path, capsys):
    draft = DRAFT + "\nTypo: {{MEASURE: cost; x}}.\n"
    args = setup(tmp_path, draft=draft, measured=FULL)
    assert fill.main(args) == fill.EXIT_UNFILLED
    assert "stray braces" in capsys.readouterr().err
    assert not (tmp_path / "WRITEUP.final.md").exists()


def test_missing_measured_file_is_an_error_not_a_document(tmp_path, capsys):
    args = setup(tmp_path, measured=None)
    assert fill.main(args) == fill.EXIT_USAGE
    assert "measured.example.toml" in capsys.readouterr().err
    assert not (tmp_path / "WRITEUP.final.md").exists()


def test_word_limit_is_enforced_on_the_filled_document(tmp_path, capsys):
    args = setup(tmp_path, measured=FULL)
    assert fill.main(args + ["--max-words", "10"]) == fill.EXIT_WORDS
    assert "the limit is 10" in capsys.readouterr().err
    assert not (tmp_path / "WRITEUP.final.md").exists()


def test_a_long_value_can_push_the_document_over_the_limit(tmp_path):
    long_table = 'table = "' + " ".join(["word"] * 2100) + '"\n'
    measured = 'dev_score = "0.5"\ncost = "$4.20"\n' + long_table
    args = setup(tmp_path, measured=measured)
    assert fill.main(args) == fill.EXIT_WORDS
    assert not (tmp_path / "WRITEUP.final.md").exists()


def test_missing_figure_is_refused_unless_waived(tmp_path, capsys):
    args = setup(tmp_path, measured=FULL, figure=False)
    assert fill.main(args) == fill.EXIT_FIGURES
    assert "figures/one.png" in capsys.readouterr().err
    assert not (tmp_path / "WRITEUP.final.md").exists()
    assert fill.main(args + ["--no-figure-check"]) == fill.EXIT_OK
    assert (tmp_path / "WRITEUP.final.md").exists()


# ---------------------------------------------------------------- the filled document

def test_filled_document_has_values_and_no_draft_material(tmp_path, capsys):
    args = setup(tmp_path, measured=FULL + 'unused = "1"\n')
    assert fill.main(args) == fill.EXIT_OK
    out = (tmp_path / "WRITEUP.final.md").read_text(encoding="utf-8")
    assert "The score is 0.5 at\n$4.20 per task, again 0.5." in out
    assert "| 1 | 2 |" in out
    assert "{{" not in out and "}}" not in out
    assert "<!--" not in out and "draft-only" not in out and "Filled later" not in out
    assert "ghost" not in out
    assert "\n\n\n" not in out
    captured = capsys.readouterr()
    assert "values no placeholder uses: unused" in captured.err
    assert f"{fill.count_words(out)} words" in captured.out


def test_bare_numbers_are_refused_and_quoted_ones_kept_as_written(tmp_path, capsys):
    measured = FULL.replace('dev_score = "0.5"', "dev_score = 0.50")
    args = setup(tmp_path, measured=measured)
    assert fill.main(args) == fill.EXIT_UNFILLED
    assert "must be a quoted string (found a bare float)" in capsys.readouterr().err
    assert not (tmp_path / "WRITEUP.final.md").exists()
    args = setup(tmp_path, measured=FULL.replace('dev_score = "0.5"', 'dev_score = "0.50"'))
    assert fill.main(args) == fill.EXIT_OK
    assert "The score is 0.50 at" in (tmp_path / "WRITEUP.final.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("value", [
    " ".join(["word"] * 2100) + " <!-- draft-only -->",
    "<!-- " + " ".join(["word"] * 2100) + " -->",
    "short -->",
])
def test_a_value_holding_an_html_comment_is_refused(tmp_path, capsys, value):
    """A comment inside a value would hide its words from a count that skips comments."""
    measured = FULL.replace('dev_score = "0.5"', f"dev_score = {value!r}".replace("'", '"'))
    args = setup(tmp_path, measured=measured)
    assert fill.main(args) == fill.EXIT_UNFILLED
    assert "holds an HTML comment" in capsys.readouterr().err
    assert not (tmp_path / "WRITEUP.final.md").exists()


def test_filled_text_is_counted_raw():
    assert fill.count_raw("a <!-- b c --> d") == 4
    assert fill.count_words("a <!-- b c --> d") == 2


def test_required_confirmation_must_be_yes(tmp_path, capsys):
    draft = DRAFT + "\n<!-- requires: method_confirmed; the method ran as written -->\nWe did it.\n"
    for value, code in (("", fill.EXIT_UNFILLED), ('method_confirmed = "no"\n', fill.EXIT_UNFILLED),
                        ("method_confirmed = true\n", fill.EXIT_UNFILLED), ('method_confirmed = "yes"\n', fill.EXIT_OK)):
        args = setup(tmp_path, draft=draft, measured=FULL + value)
        assert fill.main(args) == code, value
        err = capsys.readouterr().err
        if code != fill.EXIT_OK:
            assert 'method_confirmed must be "yes"' in err and "the method ran as written" in err
            assert not (tmp_path / "WRITEUP.final.md").exists()
    out = (tmp_path / "WRITEUP.final.md").read_text(encoding="utf-8")
    assert "requires" not in out and "We did it." in out


def test_example_lists_confirmations_after_the_values(tmp_path):
    draft = DRAFT + "\n<!-- requires: method_confirmed; the method ran as written -->\n"
    args = setup(tmp_path, draft=draft)
    assert fill.main(args + ["--write-example"]) == fill.EXIT_OK
    text = (tmp_path / "measured.example.toml").read_text(encoding="utf-8")
    assert tomllib.loads(text) == {"dev_score": "", "cost": "", "table": "", "method_confirmed": ""}
    assert "CONFIRMATION, not a measurement" in text


def test_limit_is_labelled_unconfirmed_wherever_it_is_reported(tmp_path, capsys):
    assert "unconfirmed" in fill.WORD_LIMIT_STATUS and "third-party" in fill.WORD_LIMIT_STATUS
    args = setup(tmp_path, measured=FULL)
    assert fill.main(args + ["--count"]) == fill.EXIT_OK
    assert fill.WORD_LIMIT_STATUS in capsys.readouterr().out
    assert fill.main(args + ["--max-words", "10"]) == fill.EXIT_WORDS
    assert fill.WORD_LIMIT_STATUS in capsys.readouterr().err
    assert fill.main(args) == fill.EXIT_OK
    assert fill.WORD_LIMIT_STATUS in capsys.readouterr().out


def test_count_and_list_modes(tmp_path, capsys):
    args = setup(tmp_path)
    assert fill.main(args + ["--count"]) == fill.EXIT_OK
    assert "projected final document" in capsys.readouterr().out
    assert fill.main(args + ["--count", "--max-words", "5"]) == fill.EXIT_WORDS
    capsys.readouterr()
    assert fill.main(args + ["--list"]) == fill.EXIT_OK
    listed = capsys.readouterr().out
    assert "dev_score: mean score, runs.jsonl mean_score" in listed and "ghost" not in listed


def test_write_example_lists_each_key_once_with_an_empty_value(tmp_path):
    args = setup(tmp_path)
    assert fill.main(args + ["--write-example"]) == fill.EXIT_OK
    data = tomllib.loads((tmp_path / "measured.example.toml").read_text(encoding="utf-8"))
    assert data == {"dev_score": "", "cost": "", "table": ""}
    # the example, used as it is, must be refused
    (tmp_path / "measured.toml").write_text(
        (tmp_path / "measured.example.toml").read_text(encoding="utf-8"), encoding="utf-8")
    assert fill.main(args) == fill.EXIT_UNFILLED


# ---------------------------------------------------------------- the real draft

REAL = WRITEUP_DIR / "WRITEUP.md"
needs_draft = pytest.mark.skipif(not REAL.is_file(), reason="writeup/WRITEUP.md not present")


@needs_draft
def test_real_draft_placeholders_are_well_formed_and_documented():
    found = fill.find_placeholders(fill.body_of(REAL.read_text(encoding="utf-8")))
    assert found, "the draft must carry MEASURED placeholders until the dev runs are in"
    assert [p for p in found if p.problem] == []
    for p in found:
        assert re.search(r"jsonl|csv|json|env file|report\.py", p.description), (
            f"{p.key}: the description must name the file the value comes from")


@needs_draft
def test_real_example_file_matches_the_draft_and_holds_no_values():
    found = fill.find_placeholders(fill.body_of(REAL.read_text(encoding="utf-8")))
    example = tomllib.loads((WRITEUP_DIR / "measured.example.toml").read_text(encoding="utf-8"))
    confirmations = {k for k, _ in fill.required_confirmations(REAL.read_text(encoding="utf-8"))}
    assert set(example) == {p.key for p in found} | confirmations
    assert all(v == "" for v in example.values()), "the example file must not carry numbers"


@needs_draft
def test_real_draft_is_refused_with_the_example_values(tmp_path, capsys):
    code = fill.main([
        "--writeup", str(REAL), "--measured", str(WRITEUP_DIR / "measured.example.toml"),
        "--out", str(tmp_path / "final.md"),
    ])
    assert code == fill.EXIT_UNFILLED
    assert not (tmp_path / "final.md").exists()
    n_keys = len({p.key for p in fill.find_placeholders(fill.body_of(REAL.read_text(encoding="utf-8")))})
    err = capsys.readouterr().err
    assert err.count("is empty or not a value") == n_keys
    assert 'method_confirmed must be "yes"' in err


@needs_draft
def test_real_draft_gates_its_method_statements_on_a_confirmation():
    """Method prose that describes runs not yet made must not reach the final text unconfirmed."""
    text = REAL.read_text(encoding="utf-8")
    keys = [k for k, _ in fill.required_confirmations(text)]
    assert "method_confirmed" in keys
    method = text.split("## 3. Method", 1)[1].split("\n## ", 1)[0]
    assert "requires: method_confirmed" in method


@needs_draft
def test_real_draft_fits_the_word_limit_with_room_for_the_measured_values():
    text = REAL.read_text(encoding="utf-8")
    assert fill.projected_words(text) <= fill.MAX_WORDS
    assert fill.count_words(text) <= fill.MAX_WORDS, "even with placeholder text counted in full"


@needs_draft
def test_real_draft_sections_with_placeholders_open_with_the_italic_note():
    text = REAL.read_text(encoding="utf-8")
    sections = re.split(r"^## ", text, flags=re.MULTILINE)[1:]
    assert sections
    for section in sections:
        title, _, body = section.partition("\n")
        if "{{MEASURED:" not in body:
            continue
        first = next(line for line in body.splitlines() if line.strip())
        if title.strip().startswith("8."):  # reproducibility: identifiers, not results
            continue
        assert first.startswith("*") and "fill.py" in first and "devlog/runs.jsonl" in first, (
            f"section {title!r} must open with the italic note about how its numbers are filled")


@needs_draft
def test_real_draft_links_exactly_three_figures():
    text = fill.body_of(REAL.read_text(encoding="utf-8"))
    targets = fill.IMAGE.findall(text)
    assert len(targets) == 3
    assert "figures/architecture.png" in targets


@needs_draft
def test_real_draft_data_figures_are_names_the_figure_script_writes():
    """Figures 2 and 3 are drawn by devlog/figures.py; a link to any other name would never resolve."""
    script = ROOT / "devlog" / "figures.py"
    if not script.exists():
        pytest.skip("devlog/figures.py is not in the tree")
    source = script.read_text(encoding="utf-8")
    text = fill.body_of(REAL.read_text(encoding="utf-8"))
    for target in fill.IMAGE.findall(text):
        stem = Path(target).stem
        if stem == "architecture":
            continue
        assert target == f"figures/{stem}.png"
        assert f'"{stem}"' in source, f"devlog/figures.py writes no figure named {stem}"
