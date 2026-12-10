#!/usr/bin/env python3
"""Fill the measured values into the writeup draft, or refuse.

The draft (`WRITEUP.md`) carries every number that has to come from a dev run
as a placeholder:

    {{MEASURED: key; what the value is, and which devlog file/column it comes from}}

`key` (lower-case letters, digits, underscores) names an entry of
`measured.toml`; the text after the first `;` is documentation for whoever
fills the value in. A description may end with a word budget, `(~60 words)`,
for values that are a sentence, a paragraph or a table; without one a value is
budgeted at 2 words. Budgets only feed the projected word count of the draft.

A line that carries the marker `<!-- draft-only -->` belongs to the draft and
is dropped from the final document, as is every other HTML comment.

A draft can also demand a confirmation for prose that describes what was done:

    <!-- requires: key; what the person filling the values confirms -->

`measured.toml` must then hold `key = "yes"`.

This script replaces each placeholder with its value and writes the final
document only when all of the following hold:

  1. every placeholder has a value in `measured.toml`: a quoted string that
     is not empty, not a stand-in (TBD, n/a, -, "to be measured", ...) and
     holds no HTML comment and no braces;
  2. every confirmation the draft requires is `"yes"`;
  3. no placeholder is malformed and no `{{` survives the substitution;
  4. the filled document, counted as written, is within the word limit
     (2,000 by default; see WORD_LIMIT_STATUS below);
  5. every figure the document links to exists next to it.

Otherwise it lists what is wrong, writes nothing, and exits non-zero.

    python writeup/fill.py --count           # word count of the draft
    python writeup/fill.py --list            # the placeholders and their sources
    python writeup/fill.py --write-example   # regenerate measured.example.toml
    python writeup/fill.py                   # fill -> writeup/WRITEUP.final.md

Exit codes: 0 written (or the query succeeded), 1 usage or file error,
2 unfilled or malformed placeholders or a missing confirmation, 3 over the word limit, 4 a figure is
missing.

Standard library only (Python 3.11 or newer, for `tomllib`).
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python < 3.11
    tomllib = None

HERE = Path(__file__).resolve().parent
MAX_WORDS = 2000
# Where the limit comes from. It is enforced either way; the label is printed
# with every count so nobody takes it for an official figure.
WORD_LIMIT_STATUS = ("unconfirmed - third-party source: the 2,000-word limit and the three required figures "
                     "have not been read on an official competition page")

EXIT_OK, EXIT_USAGE, EXIT_UNFILLED, EXIT_WORDS, EXIT_FIGURES = 0, 1, 2, 3, 4

# {{MEASURED: key; description}} - the description may span lines.
PLACEHOLDER = re.compile(r"\{\{\s*MEASURED\s*:(.*?)\}\}", re.DOTALL)
KEY = re.compile(r"[a-z][a-z0-9_]{0,63}")
COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
DRAFT_ONLY = re.compile(r"^.*<!--\s*draft-only\s*-->.*(?:\n|$)", re.MULTILINE)
BUDGET = re.compile(r"\(~\s*(\d+)\s+words?\)\s*$")
DEFAULT_BUDGET = 2  # words an inline value is expected to take
IMAGE = re.compile(r"!\[[^\]]*\]\(\s*([^)\s]+)[^)]*\)")
REQUIRES = re.compile(r"<!--\s*requires:\s*([a-z][a-z0-9_]{0,63})\s*;(.*?)-->", re.DOTALL)
# Values that mean "not measured yet", whatever the case, brackets and
# closing punctuation ("TBD.", "[MEASURED]", "(n/a)").
NOT_A_VALUE = {
    "", "tbd", "todo", "tba", "xx", "xxx", "x.xx", "fixme", "pending", "n/a", "na", "none", "null", "nan",
    "unknown", "measured", "placeholder", "to be measured", "to be determined", "to be filled",
    "not measured", "not yet measured",
}
_WRAPPING = " \t\r\n.,;:!?-\u2013\u2014\u2026[](){}<>*_`'\""


class Placeholder:
    """One `{{MEASURED: ...}}` occurrence in the draft."""

    def __init__(self, raw: str, body: str, line: int):
        self.raw = raw
        self.line = line
        key, sep, description = body.partition(";")
        self.key = key.strip()
        self.description = " ".join(description.split())
        m = BUDGET.search(self.description)
        self.budget = int(m.group(1)) if m else DEFAULT_BUDGET
        self.problem = ""
        if not KEY.fullmatch(self.key):
            self.problem = "the key must be lower-case letters, digits and underscores, followed by ';'"
        elif not sep or not self.description:
            self.problem = "say after ';' what the value is and where it comes from"


def body_of(text: str) -> str:
    """The draft without draft-only lines and HTML comments, line numbers unchanged."""
    text = DRAFT_ONLY.sub("\n", text)
    return COMMENT.sub(lambda m: "\n" * m.group(0).count("\n"), text)


def tidy(text: str) -> str:
    """Collapses the blank runs that removed lines leave behind."""
    return re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"


def count_raw(text: str) -> int:
    """Whitespace-separated tokens of `text`, exactly as written, that hold a letter or digit.

    This is the count of a filled document: nothing is set aside, so whatever
    the file contains is counted. Bare markdown syntax (`|`, `---`, `#`) is
    not a word; headings, table cells, captions and link targets are.
    """
    return sum(1 for token in text.split() if any(ch.isalnum() for ch in token))


def count_words(text: str) -> int:
    """Words of a DRAFT: `count_raw` after its draft-only lines and HTML comments are removed."""
    return count_raw(body_of(text))


def find_placeholders(text: str) -> list[Placeholder]:
    out = []
    for m in PLACEHOLDER.finditer(text):
        line = text.count("\n", 0, m.start()) + 1
        out.append(Placeholder(m.group(0), m.group(1), line))
    return out


def fixed_words(text: str) -> int:
    """Words of the draft that are not placeholders, draft-only lines or comments."""
    return count_words(PLACEHOLDER.sub(" ", body_of(text)))


def projected_words(text: str) -> int:
    """Expected word count of the final document: fixed text plus each placeholder's budget."""
    return fixed_words(text) + sum(p.budget for p in find_placeholders(body_of(text)))


def load_measured(path: Path) -> dict:
    if tomllib is None:
        raise SystemExit("fill.py needs Python 3.11 or newer (tomllib)")
    with open(path, "rb") as f:
        data = tomllib.load(f)
    flat = {}
    for key, value in data.items():
        if isinstance(value, dict):  # a table such as [_meta]: not a value
            continue
        flat[key] = value
    return flat


def as_text(value) -> str | None:
    """The text a value puts into the document, or None when it is not usable.

    Only a string is usable: a bare TOML number would be re-rendered (0.50
    becomes 0.5, 1e1 becomes 10.0), and the document must show a value exactly
    as it was typed. A stand-in for a missing value, an HTML comment or a
    brace is not a value either.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.strip(_WRAPPING).lower() in NOT_A_VALUE:
        return None
    if "{{" in text or "}}" in text or "<!--" in text or "-->" in text:
        return None
    if re.search(r"[\[{(<]\s*MEASURED\b", text):
        return None
    return text


def why_unusable(measured: dict, key: str) -> str:
    """Says why `measured[key]` was refused."""
    if key not in measured:
        return "missing from the measured file"
    value = measured[key]
    if not isinstance(value, str):
        return f"empty or not a value: it must be a quoted string (found a bare {type(value).__name__})"
    if "<!--" in value or "-->" in value:
        return "empty or not a value: it holds an HTML comment"
    return "empty or not a value"


def required_confirmations(draft: str) -> list[tuple[str, str]]:
    """(key, what is confirmed) for every `<!-- requires: key; ... -->` of the raw draft."""
    return [(m.group(1), " ".join(m.group(2).split())) for m in REQUIRES.finditer(draft)]


def missing_confirmations(draft: str, measured: dict) -> list[str]:
    problems = []
    for key, what in required_confirmations(draft):
        value = measured.get(key)
        if not (isinstance(value, str) and value.strip().lower() == "yes"):
            problems.append(f'{key} must be "yes" in the measured file to confirm: {what}')
    return problems


def fill(text: str, measured: dict) -> tuple[str, list[str], list[str]]:
    """Returns (filled text, problems, notes). The text is usable only if problems is empty."""
    problems: list[str] = []
    notes: list[str] = []
    seen_unfilled = set()
    # Draft-only lines and comments go first (keeping line numbers), so a
    # placeholder inside one is never required.
    text = body_of(text)

    def replace(m: re.Match) -> str:
        ph = Placeholder(m.group(0), m.group(1), text.count("\n", 0, m.start()) + 1)
        if ph.problem:
            problems.append(f"line {ph.line}: malformed placeholder {ph.raw[:60]!r}: {ph.problem}")
            return m.group(0)
        value = as_text(measured.get(ph.key))
        if value is None:
            if ph.key not in seen_unfilled:
                seen_unfilled.add(ph.key)
                state = why_unusable(measured, ph.key)
                problems.append(f"line {ph.line}: {ph.key} is {state} ({ph.description})")
            return m.group(0)
        if count_raw(value) > ph.budget:
            notes.append(f"{ph.key} is {count_raw(value)} words, budgeted {ph.budget}")
        return value

    filled = tidy(PLACEHOLDER.sub(replace, text))
    if not problems:
        for n, line in enumerate(filled.splitlines(), 1):
            if "{{" in line or "}}" in line:
                problems.append(f"output line {n}: stray braces left after filling: {line.strip()[:80]!r}")
    return filled, problems, notes


def missing_figures(text: str, base: Path) -> list[str]:
    """Relative image links in `text` that do not resolve to a file under `base`."""
    missing = []
    for target in IMAGE.findall(body_of(text)):
        if re.match(r"[a-z][a-z0-9+.-]*:", target, re.IGNORECASE):  # http:, data: ...
            continue
        if not (base / target).is_file() and target not in missing:
            missing.append(target)
    return missing


def example_toml(placeholders: list[Placeholder], confirmations: list[tuple[str, str]] = ()) -> str:
    """The keys of the draft with empty values, in order of first appearance."""
    lines = [
        "# Values for the {{MEASURED: ...}} placeholders of WRITEUP.md.",
        "# Copy to measured.toml and fill every value from devlog/runs.jsonl and",
        "# devlog/attempts.jsonl (devlog/report.py prints most of them).",
        "# Every value must be a quoted string: it appears in the document exactly as written,",
        "# and a bare number is refused (TOML would turn 0.50 into 0.5).",
        "# An empty value means \"not measured\": fill.py then refuses to emit the document.",
        "# Regenerate this file with: python writeup/fill.py --write-example",
        "",
    ]
    seen = set()
    for ph in placeholders:
        if ph.problem or ph.key in seen:
            continue
        seen.add(ph.key)
        lines.append(f"# {ph.description}")
        lines.append(f'{ph.key} = ""')
        lines.append("")
    for key, what in confirmations:
        if key in seen:
            continue
        seen.add(key)
        lines.append(f'# CONFIRMATION, not a measurement. Set to "yes" only if this is true: {what}')
        lines.append(f'{key} = ""')
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--writeup", default=str(HERE / "WRITEUP.md"), help="the draft with placeholders")
    ap.add_argument("--measured", default=str(HERE / "measured.toml"), help="key -> value file")
    ap.add_argument("--out", default=str(HERE / "WRITEUP.final.md"), help="where the filled document goes")
    ap.add_argument("--max-words", type=int, default=MAX_WORDS)
    ap.add_argument("--count", action="store_true", help="print the draft's word count and stop")
    ap.add_argument("--list", action="store_true", help="print the placeholders and stop")
    ap.add_argument("--write-example", action="store_true",
                    help="write measured.example.toml (keys with empty values) next to the draft and stop")
    ap.add_argument("--no-figure-check", action="store_true", help="do not require linked figures to exist")
    args = ap.parse_args(argv)

    draft_path = Path(args.writeup)
    try:
        draft = draft_path.read_text(encoding="utf-8")
    except OSError as e:
        print(f"fill.py: cannot read the draft: {e}", file=sys.stderr)
        return EXIT_USAGE
    placeholders = find_placeholders(body_of(draft))

    if args.count:
        fixed = fixed_words(draft)
        projected = projected_words(draft)
        print(f"fixed text (no placeholders, no draft-only lines): {fixed} words")
        print(f"budgeted for the measured values:                  {projected - fixed} words")
        print(f"projected final document:                          {projected} words")
        print(f"draft as it stands (placeholder text in full):     {count_words(draft)} words")
        print(f"placeholders: {len(placeholders)} ({len({p.key for p in placeholders})} distinct keys)")
        print(f"limit: {args.max_words}, headroom {args.max_words - projected}")
        print(f"limit status: {WORD_LIMIT_STATUS}")
        return EXIT_OK if projected <= args.max_words else EXIT_WORDS

    if args.list:
        for ph in placeholders:
            flag = f"  [MALFORMED: {ph.problem}]" if ph.problem else ""
            print(f"{ph.line:4d}  {ph.key or '?'}: {ph.description}{flag}")
        return EXIT_UNFILLED if any(p.problem for p in placeholders) else EXIT_OK

    if args.write_example:
        bad = [p for p in placeholders if p.problem]
        if bad:
            for p in bad:
                print(f"fill.py: line {p.line}: malformed placeholder: {p.problem}", file=sys.stderr)
            return EXIT_UNFILLED
        target = draft_path.parent / "measured.example.toml"
        target.write_text(example_toml(placeholders, required_confirmations(draft)), encoding="utf-8")
        print(f"wrote {target}")
        return EXIT_OK

    try:
        measured = load_measured(Path(args.measured))
    except OSError as e:
        print(f"fill.py: cannot read the measured values: {e}", file=sys.stderr)
        print("fill.py: copy measured.example.toml to measured.toml and fill it in", file=sys.stderr)
        return EXIT_USAGE
    except Exception as e:  # tomllib.TOMLDecodeError and friends
        print(f"fill.py: {args.measured} is not valid TOML: {e}", file=sys.stderr)
        return EXIT_USAGE

    filled, problems, notes = fill(draft, measured)
    problems += missing_confirmations(draft, measured)
    if problems:
        print(f"fill.py: NOT written: {len(problems)} placeholder or confirmation problem(s):", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        return EXIT_UNFILLED

    unused = sorted(set(measured) - {p.key for p in placeholders} - {k for k, _ in required_confirmations(draft)})
    if unused:
        print("fill.py: note: values no placeholder uses: " + ", ".join(unused), file=sys.stderr)
    for note in notes:
        print(f"fill.py: note: {note}", file=sys.stderr)

    words = count_raw(filled)  # the document as written: nothing in it is set aside
    if words > args.max_words:
        print(f"fill.py: NOT written: {words} words, the limit is {args.max_words} "
              f"(cut {words - args.max_words})", file=sys.stderr)
        print(f"fill.py: limit status: {WORD_LIMIT_STATUS}", file=sys.stderr)
        return EXIT_WORDS

    if not args.no_figure_check:
        missing = missing_figures(filled, draft_path.parent)
        if missing:
            print("fill.py: NOT written: figure file(s) missing next to the draft:", file=sys.stderr)
            for m in missing:
                print(f"  - {m}", file=sys.stderr)
            return EXIT_FIGURES

    out = Path(args.out)
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_text(filled, encoding="utf-8")
    os.replace(tmp, out)
    print(f"wrote {out}: {words} words (limit {args.max_words}), {len(placeholders)} placeholders filled")
    print(f"limit status: {WORD_LIMIT_STATUS}")
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
