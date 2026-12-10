#!/usr/bin/env python3
"""Extract the dev-loop scripts VERBATIM from the owner's build spec.

    python devlog/spec/extract_from_spec.py <PLE-build-kit.md> [out_dir]

Writes run_cell.sh, collect.py, report.py and prices.toml exactly as they are
printed in the spec's "Appendix: scripts" (the fenced block that follows each
marker line), byte for byte, into out_dir (default: devlog/spec/orig next to
this file). The working copies in devlog/ start from these files;
`diff -u devlog/spec/orig/<f> devlog/<f>` shows every deviation, and
devlog/CHANGES.md explains each one.
"""
import sys
from pathlib import Path

MARKERS = [                      # (text that starts the marker line, output name)
    ("`devlog/run_cell.sh`, the per-cell runner:", "run_cell.sh"),
    ("#### devlog/collect.py", "collect.py"),
    ("#### devlog/report.py", "report.py"),
    ("#### devlog/prices.toml", "prices.toml"),
]


def extract(spec_text):
    lines = spec_text.split("\n")
    out = {}
    for marker, name in MARKERS:
        starts = [i for i, l in enumerate(lines) if l.startswith(marker)]
        if len(starts) != 1:
            raise SystemExit(f"marker for {name} found {len(starts)} times, expected 1")
        i = starts[0] + 1
        while not lines[i].startswith("```"):
            i += 1
        j = i + 1
        while not lines[j].startswith("```"):
            j += 1
        out[name] = "\n".join(lines[i + 1:j]) + "\n"
    return out


def main(argv):
    if len(argv) < 2:
        raise SystemExit(__doc__)
    spec = Path(argv[1]).read_text(encoding="utf-8")
    out_dir = Path(argv[2]) if len(argv) > 2 else Path(__file__).resolve().parent / "orig"
    out_dir.mkdir(parents=True, exist_ok=True)
    for name, text in extract(spec).items():
        (out_dir / name).write_text(text, encoding="utf-8")
        print(f"{name}: {text.count(chr(10))} lines -> {out_dir / name}")


if __name__ == "__main__":
    main(sys.argv)
