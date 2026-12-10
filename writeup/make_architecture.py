#!/usr/bin/env python3
"""Draws the architecture figure of the writeup.

    python writeup/make_architecture.py            # writes figures/architecture.svg and .png
    python writeup/make_architecture.py --check    # lays the figure out, checks it, writes nothing

One layout, two outputs: the SVG (text converted to outlines, so it looks the
same everywhere) and a PNG rendering at 1600 px wide. The drawing is laid out
on an 800 x 492 grid, one unit per pixel at 100 dpi, so "legible at 800 px
wide" can be checked directly.

Before anything is saved the script measures every text label and fails if two
labels overlap, if a label leaves the box it belongs to, or if a label is set
smaller than MIN_PT. A layout that passes cannot have overlapping text.

Everything the figure states is a fact of the harness code, not a result:
phase names and clock shares come from `harness/config.py` (read at run time
when the harness repo is next to the devkit, so the figure cannot drift from
the defaults), the watchdog thresholds from the same file, the state files
from `harness/state.py`.

Colours are the Okabe-Ito colour-blind-safe palette, and every coloured box
also names its role in words, so colour is never the only carrier.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import FancyArrowPatch, Rectangle  # noqa: E402

HERE = Path(__file__).resolve().parent
OUT_DIR = HERE / "figures"
W, H = 800, 492  # layout grid, px at 100 dpi
MIN_PT = 7.0

# Okabe-Ito hues (dark, for edges and swatches) with light tints for fills.
ROLE = {
    "none": {"edge": "#555555", "fill": "#EEEEEE", "tag": "code only", "label": "code only, no model call"},
    "explorer": {"edge": "#0072B2", "fill": "#DCEAF6", "tag": "explorer", "label": "explorer conversation"},
    "worker": {"edge": "#B26F00", "fill": "#FCEBCB", "tag": "worker", "label": "worker conversation"},
    "verifier": {"edge": "#007A5A", "fill": "#D6EFE7", "tag": "fresh verifier", "label": "verifier"},
}
INK = "#111111"
MUTED = "#444444"
FRAME = "#333333"
PANEL = "#F7F7F7"

# Defaults, overridden from harness/config.py when it can be imported.
SHARES = {"probe": 0.05, "contract": 0.08, "plan": 0.07, "build": 0.40, "verify": 0.20, "close": 0.20}
FREEZE_MIN, HARD_STOP_MIN, MAX_INFLIGHT, REPAIR_ROUNDS, NOTEBOOK_CHARS = 20, 5, 6, 2, 4000

PHASES = [
    # key, title, role, body lines
    ("probe", "Probe", "none", ["tools available,", "file inventory,", "MCP catalogue"]),
    ("contract", "Contract", "explorer", ["exact paths,", "hard constraints,", "objective"]),
    ("plan", "Plan", "explorer", ["method per row,", "naive compliant", "baseline"]),
    ("build", "Build", "worker", ["first version early,", "compute in code,", "fill the ledger"]),
    ("verify", "Verify", "verifier", ["linters + verifier", "give a numbered", "gap list"]),
    ("close", "Repair + close", "worker", ["fix gaps, re-verify,", "path check,", "summary, done"]),
]


def load_harness_defaults() -> str:
    """Reads shares and thresholds from the harness's Config; returns the source used."""
    global SHARES, FREEZE_MIN, HARD_STOP_MIN, MAX_INFLIGHT, REPAIR_ROUNDS, NOTEBOOK_CHARS
    repo = HERE.parent.parent / "ple-harness"
    if not (repo / "harness" / "config.py").is_file():
        return "built-in defaults (harness repo not found next to the devkit)"
    sys.path.insert(0, str(repo))
    try:
        from harness.config import Config  # pylint: disable=import-outside-toplevel
        cfg = Config()
        SHARES = dict(cfg.shares())
        FREEZE_MIN = cfg.freeze_sec / 60.0
        HARD_STOP_MIN = cfg.hard_stop_sec / 60.0
        MAX_INFLIGHT = cfg.max_inflight
        REPAIR_ROUNDS = cfg.max_repair_rounds
        NOTEBOOK_CHARS = cfg.notebook_max_chars
        return str(repo / "harness" / "config.py")
    except Exception as e:  # pylint: disable=broad-exception-caught
        return f"built-in defaults (could not import harness.config: {e})"
    finally:
        sys.path.pop(0)


def minutes(x: float) -> str:
    return f"{x:g}"


class Canvas:
    """A fixed grid with boxes, arrows and labels that remembers what it drew."""

    def __init__(self):
        self.fig = plt.figure(figsize=(W / 100, H / 100), dpi=100)
        self.ax = self.fig.add_axes([0, 0, 1, 1])
        self.ax.set_xlim(0, W)
        self.ax.set_ylim(H, 0)  # y grows downwards, like a page
        self.ax.axis("off")
        self.labels = []  # (text artist, owner box or None, description)

    def box(self, x, y, w, h, fill="white", edge=FRAME, lw=1.0, dashed=False, z=1):
        self.ax.add_patch(Rectangle(
            (x, y), w, h, facecolor=fill, edgecolor=edge, linewidth=lw,
            linestyle=(0, (4, 2)) if dashed else "solid", zorder=z, joinstyle="miter"))
        return (x, y, w, h)

    def text(self, x, y, s, size=7.5, weight="normal", ha="left", va="center",
             color=INK, owner=None, style="normal"):
        if size < MIN_PT:
            raise SystemExit(f"label {s!r} is set at {size} pt, below the {MIN_PT} pt minimum")
        t = self.ax.text(x, y, s, fontsize=size, fontweight=weight, ha=ha, va=va,
                         color=color, zorder=5, fontstyle=style, family="DejaVu Sans")
        self.labels.append((t, owner, s))
        return t

    def right_of(self, t, pad=8.0) -> float:
        """The x coordinate `pad` px to the right of label `t`."""
        self.fig.canvas.draw()
        bb = t.get_window_extent(self.fig.canvas.get_renderer()).transformed(self.ax.transData.inverted())
        return max(bb.x0, bb.x1) + pad

    def arrow(self, x0, y0, x1, y1, both=True, color=FRAME, lw=1.1):
        self.ax.add_patch(FancyArrowPatch(
            (x0, y0), (x1, y1), arrowstyle="<|-|>" if both else "-|>", mutation_scale=8,
            linewidth=lw, color=color, zorder=4, shrinkA=0, shrinkB=0))

    def check(self) -> list[str]:
        """Returns layout problems: overlapping labels, labels outside their box or the page."""
        self.fig.canvas.draw()
        renderer = self.fig.canvas.get_renderer()
        inv = self.ax.transData.inverted()
        boxes = []
        problems = []
        for t, owner, s in self.labels:
            bb = t.get_window_extent(renderer).transformed(inv)
            x0, x1 = sorted((bb.x0, bb.x1))
            y0, y1 = sorted((bb.y0, bb.y1))
            boxes.append((x0, y0, x1, y1, s))
            if x0 < 2 or y0 < 2 or x1 > W - 2 or y1 > H - 2:
                problems.append(f"label leaves the page: {s!r}")
            if owner is not None:
                ox, oy, ow, oh = owner
                pad = 2.0
                if x0 < ox + pad or x1 > ox + ow - pad or y0 < oy + pad - 1 or y1 > oy + oh - pad + 1:
                    problems.append(
                        f"label leaves its box by up to "
                        f"{max(ox + pad - x0, x1 - (ox + ow - pad), 0):.0f} px: {s!r}")
        for i, a in enumerate(boxes):
            for b in boxes[i + 1:]:
                if min(a[2], b[2]) - max(a[0], b[0]) > 0.5 and min(a[3], b[3]) - max(a[1], b[1]) > 0.5:
                    problems.append(f"labels overlap: {a[4]!r} and {b[4]!r}")
        return problems


def draw() -> Canvas:
    c = Canvas()

    # ---- the three parties outside the harness -------------------------------------
    top_y, top_h = 10, 62
    gw = c.box(12, top_y, 186, top_h, fill="white")
    c.text(22, top_y + 14, "Model gateway", 8.5, "bold", owner=gw)
    c.text(22, top_y + 31, "the one declared model;", owner=gw)
    c.text(22, top_y + 46, "no other host is reachable", owner=gw)

    ev = c.box(300, top_y, 150, top_h, fill="white")
    c.text(310, top_y + 14, "Evaluator", 8.5, "bold", owner=ev)
    c.text(310, top_y + 31, "sends the task, relays", owner=ev)
    c.text(310, top_y + 46, "requests, grades files", owner=ev)

    tk = c.box(608, top_y, 180, top_h, fill="white")
    c.text(618, top_y + 14, "Task container", 8.5, "bold", owner=tk)
    c.text(618, top_y + 31, "project files, deliverables,", owner=tk)
    c.text(618, top_y + 46, "MCP app servers; no network", owner=tk)

    mid = top_y + top_h / 2
    c.arrow(452, mid, 606, mid)
    c.text(529, mid - 12, "exec · read_file", ha="center", color=MUTED)
    c.text(529, mid + 12, "write_file · http → MCP", ha="center", color=MUTED)

    # ---- the harness ---------------------------------------------------------------
    hx, hy, hw, hh = 12, 112, 776, 370
    c.box(hx, hy, hw, hh, fill=PANEL, lw=1.3, z=0)
    t = c.text(hx + 12, hy + 14, "Harness", 9.5, "bold")
    c.text(c.right_of(t), hy + 14.5, "serve container: 2 CPUs, 4 GB, read-only root; state under /tmp only",
           color=MUTED)

    link_y0, link_y1 = top_y + top_h + 2, hy - 2
    c.arrow(60, link_y0, 60, link_y1)
    c.text(70, (link_y0 + link_y1) / 2 - 7, "HTTPS through the egress proxy:", color=MUTED)
    c.text(70, (link_y0 + link_y1) / 2 + 7, "streamed chat completions, tool calls", color=MUTED)
    c.arrow(340, link_y0, 340, link_y1)
    c.text(350, (link_y0 + link_y1) / 2 - 7, "one WebSocket per task", color=MUTED)
    c.text(350, (link_y0 + link_y1) / 2 + 7,
           f"8 requests in flight allowed, harness uses at most {MAX_INFLIGHT}", color=MUTED)

    ix, iw = hx + 12, hw - 24  # inner left edge and width

    # watchdog, spanning every phase
    wd = c.box(ix, hy + 28, iw, 36, fill="white", lw=1.0)
    t = c.text(ix + 10, hy + 46, "Watchdog", 8.5, "bold", owner=wd)
    wx = c.right_of(t, 12)
    c.text(wx, hy + 39,
           f"freeze at T−{minutes(FREEZE_MIN)} min: no new work; verify, write the closing summary",
           owner=wd)
    c.text(wx, hy + 53,
           f"hard stop at T−{minutes(HARD_STOP_MIN)} min: send done with what is on disk"
           "  ·  on cancel: done within 10 s", owner=wd)

    # clock strip: widths proportional to the phase shares
    total = sum(SHARES.values()) or 1.0
    strip_y, strip_h = hy + 86, 14
    c.text(ix, strip_y - 9,
           "Share of the task clock (caps: a phase that ends early hands its time on)", color=MUTED)
    x = ix
    for key, _title, role, _body in PHASES:
        w = iw * SHARES[key] / total
        seg = c.box(x, strip_y, w, strip_h, fill=ROLE[role]["fill"], edge=ROLE[role]["edge"], lw=0.9)
        c.text(x + w / 2, strip_y + strip_h / 2 + 0.5, f"{SHARES[key] * 100 / total:.0f}%", 7.0,
               ha="center", owner=seg)
        x += w

    # the six phases, left to right
    gap = 12
    bw = (iw - gap * (len(PHASES) - 1)) / len(PHASES)
    py, ph = strip_y + strip_h + 12, 104
    centres = []
    for i, (key, title, role, body) in enumerate(PHASES):
        bx = ix + i * (bw + gap)
        b = c.box(bx, py, bw, ph, fill=ROLE[role]["fill"], edge=ROLE[role]["edge"], lw=1.3,
                  dashed=(role == "verifier"))
        c.text(bx + 8, py + 13, title, 8.5, "bold", owner=b)
        c.text(bx + 8, py + 27, f"{SHARES[key] * 100 / total:.0f}% of the clock", color=MUTED, owner=b)
        for j, line in enumerate(body):
            c.text(bx + 8, py + 44 + 13 * j, line, owner=b)
        c.text(bx + 8, py + ph - 11, ROLE[role]["tag"], 7.5, color=ROLE[role]["edge"],
               weight="bold", owner=b)
        centres.append(bx + bw / 2)
        if i:
            c.arrow(bx - gap + 1, py + ph / 2, bx - 1, py + ph / 2, both=False)

    # run state under the phases
    sy, sh = py + ph + 22, 72
    for cx in centres:
        c.arrow(cx, py + ph + 2, cx, sy - 2)
    st = c.box(ix, sy, iw, sh, fill="white", lw=1.0)
    t = c.text(ix + 10, sy + 12, "Run state", 8.5, "bold", owner=st)
    c.text(c.right_of(t), sy + 12.5,
           "/tmp/run/<session>/ in the serve container: what every phase reads and writes",
           color=MUTED, owner=st)
    chips = [
        ("contract", ["deliverable paths,", "constraints, objective"]),
        ("ledger", ["numbers with sources;", "constraint rows pass/fail"]),
        ("notebook", [f"working memory, {NOTEBOOK_CHARS / 1000:g} kB;", "survives compaction"]),
        ("inventory", ["files, templates,", "revision signals"]),
        ("failure log", ["categories and timings,", "never task text"]),
    ]
    cgap = 8
    cw = (iw - 20 - cgap * (len(chips) - 1)) / len(chips)
    for i, (name, lines) in enumerate(chips):
        cx = ix + 10 + i * (cw + cgap)
        chip = c.box(cx, sy + 23, cw, 43, fill=PANEL, edge="#777777", lw=0.8)
        c.text(cx + 7, sy + 33, name, 8.0, "bold", owner=chip)
        for j, line in enumerate(lines):
            c.text(cx + 7, sy + 46 + 11.5 * j, line, 7.0, owner=chip)

    # key: who runs each phase, and what the verifier is allowed to see
    ky = sy + sh + 14
    t = c.text(ix, ky, "Who runs a phase:", 7.5, "bold")
    kx0 = kx = c.right_of(t, 10)
    for role in ("none", "explorer", "worker"):
        c.box(kx, ky - 5, 10, 10, fill=ROLE[role]["fill"], edge=ROLE[role]["edge"], lw=1.2)
        t = c.text(kx + 15, ky, ROLE[role]["label"])
        kx = c.right_of(t, 18)
    ky2 = ky + 17
    c.box(kx0, ky2 - 5, 10, 10, fill=ROLE["verifier"]["fill"], edge=ROLE["verifier"]["edge"],
          lw=1.2, dashed=True)
    c.text(kx0 + 15, ky2,
           "verifier: a new conversation each round; it gets the brief, the contract and the lint findings,")
    c.text(kx0 + 15, ky2 + 13,
           f"opens the files itself, and never sees the worker's conversation.  Repair: at most {REPAIR_ROUNDS} rounds.")
    return c


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--check", action="store_true", help="lay out and check only; write nothing")
    ap.add_argument("--out-dir", default=str(OUT_DIR))
    ap.add_argument("--preview", default="", help="also write an 800 px wide PNG to this path")
    args = ap.parse_args(argv)

    source = load_harness_defaults()
    plt.rcParams["svg.fonttype"] = "path"
    plt.rcParams["svg.hashsalt"] = "ple-architecture"
    canvas = draw()
    problems = canvas.check()
    if problems:
        print("make_architecture.py: layout problems, nothing written:", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        return 1
    print(f"layout ok: {len(canvas.labels)} labels, none overlapping; shares from {source}")
    if args.check:
        return 0
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    canvas.fig.savefig(out / "architecture.svg", format="svg", metadata={
        "Date": None, "Creator": None,
        "Title": "Harness architecture: evaluator, serve container, task container, six phases",
    })
    canvas.fig.savefig(out / "architecture.png", format="png", dpi=200,
                       metadata={"Software": None})
    if args.preview:
        canvas.fig.savefig(args.preview, format="png", dpi=100, metadata={"Software": None})
    print(f"wrote {out / 'architecture.svg'} and {out / 'architecture.png'} (1600 px wide)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
