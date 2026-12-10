"""The devkit's serve.log parsers against lines printed by the harness's OWN code.

tests/synth.py writes `PHASE` / `USAGE` / `FAILURE_SUMMARY` lines by hand. This test instead
drives the emit sites of ../ple-harness (orchestrator.run_phase / skip_phase / _stdout,
ModelClient._finish / _bill_failed, failure_log.emit through the real failure_log phase) with the
harness's own test doubles (its tests/fakes.py), captures what they print, puts that into a
synthetic trial's serve.log and runs collect.py and label.py over it. If the harness changes a
payload, this test fails here before a real run is misread.

Skipped when ../ple-harness (or its dependencies) are not importable. Nothing is written into the
harness tree: its run state goes to the pytest temp dir and bytecode writing is off (conftest).
"""
import asyncio
import json
import sys

import pytest

from conftest import ROOT, rows_of, run_collect
import collect
import label
import synth

HARNESS = ROOT.parent / "ple-harness"


def _import_harness():
    if not (HARNESS / "harness" / "orchestrator.py").exists() or not (HARNESS / "tests" / "fakes.py").exists():
        pytest.skip("ple-harness not found next to the devkit")
    sys.dont_write_bytecode = True
    for p in (str(HARNESS), str(HARNESS / "tests")):
        if p not in sys.path:
            sys.path.insert(0, p)
    try:
        import fakes  # the harness's own test doubles
        from harness import model as model_mod
        from harness import orchestrator
        from harness.phases.common import PhaseResult
    except Exception as exc:  # noqa: BLE001  (missing dependency in this interpreter)
        pytest.skip(f"ple-harness not importable here: {type(exc).__name__}: {exc}")
    return fakes, model_mod, orchestrator, PhaseResult


MODEL = "claude-opus-5-5"
N_TOOL_ERRORS = 5          # label.TOOL_ERRORS_MIN: enough for the F7 rule


def _harness_stdout(tmp_path, monkeypatch, capsys):
    """Runs a short pipeline through the harness's emit sites; returns its stdout lines."""
    fakes, model_mod, orchestrator, PhaseResult = _import_harness()
    ctx = fakes.make_ctx(tmp_path / "harness")
    model = model_mod.ModelClient(ctx.session, ctx.cfg, ctx.state, client=None, model_name=MODEL)

    def acc(usage, text="ok", finish="stop"):
        a = model_mod._Assembler()  # pylint: disable=protected-access
        a.text, a.usage, a.finish = text, usage, finish
        return a

    async def build(ctx, until, **kw):
        kwargs = {"stream": True, "reasoning_effort": "high",
                  "messages": [{"role": "user", "content": "synthetic prompt text " * 20}]}
        # a normal call, Chat Completions usage with cached tokens
        await model._finish(acc({"prompt_tokens": 12_000, "completion_tokens": 450,  # pylint: disable=protected-access
                                 "prompt_tokens_details": {"cached_tokens": 10_000}}),
                            kwargs, "worker", "high", 1, 2.5, 2.7)
        # Anthropic-style usage: cache reads and writes are folded into input_tokens
        await model._finish(acc({"input_tokens": 100, "output_tokens": 70,  # pylint: disable=protected-access
                                 "cache_read_input_tokens": 9_000, "cache_creation_input_tokens": 500},
                                finish="tool_use"), kwargs, "worker", "high", 2, 3.0, 9.0)
        # no usage at all: estimated from the sizes
        await model._finish(acc(None, text="x" * 400), kwargs, "verifier", None, 1, 1.0, 1.0)  # pylint: disable=protected-access
        # a failed attempt whose usage was billed
        await model._bill_failed(acc({"prompt_tokens": 3_000, "completion_tokens": 20}),  # pylint: disable=protected-access
                                 kwargs, "worker", 1, 30.0, "no_finish")
        for _ in range(N_TOOL_ERRORS):
            ctx.state.failure("calculation", "tool_call_error", detected_by="tool_error", tool="python_run",
                              note="a tool failed", recovered=True)
        return PhaseResult(ok=True, stop="done", note="built")

    async def plain(ctx, until, **kw):
        return PhaseResult(ok=True, stop="done", note="stub")

    real = orchestrator._phase_module  # pylint: disable=protected-access

    def phase_module(name):
        if name == "failure_log":
            return real(name)          # the real phase: emit() prints FAILURE_SUMMARY
        return type("Stub", (), {"run": staticmethod(build if name == "build" else plain)})

    monkeypatch.setattr(orchestrator, "_phase_module", phase_module)
    monkeypatch.setattr(orchestrator, "run_probe", plain)

    async def pipeline():
        clock = ctx.clock
        for name in ("probe", "contract"):
            await orchestrator.run_phase(ctx, name, clock.phase_until(name))
        await orchestrator.skip_phase(ctx, "plan", "small task")
        for name in ("build", "verify", "close"):
            await orchestrator.run_phase(ctx, name, clock.phase_until(name))
        await orchestrator.run_phase(ctx, "failure_log", clock.phase_until("close"))
        # the end of orchestrator.drive(): the same helper, the same payload
        ctx.state.set_phase("done")
        orchestrator._stdout("PHASE", {"phase": "done", **clock.stamp(),  # pylint: disable=protected-access
                                       "prev": {"phase": "close", **(ctx.state.meta.get("phases", {}).get("close") or {})}})

    capsys.readouterr()
    asyncio.run(pipeline())
    return capsys.readouterr().out.splitlines(), ctx


def test_parsers_read_what_the_harness_prints(work, tmp_path, monkeypatch, capsys):
    lines, ctx = _harness_stdout(tmp_path, monkeypatch, capsys)
    usage = [json.loads(l[len("USAGE "):]) for l in lines if l.startswith("USAGE ")]
    phases = [json.loads(l[len("PHASE "):]) for l in lines if l.startswith("PHASE ")]
    summaries = [json.loads(l[len("FAILURE_SUMMARY "):]) for l in lines if l.startswith("FAILURE_SUMMARY ")]

    # ---- the shapes the devkit relies on (and that tests/synth.py copies) ----
    assert len(usage) == 4 and sum(1 for u in usage if u.get("failed")) == 1
    ok_keys = {"role", "model", "input_tokens", "output_tokens", "cache_read_tokens", "latency_s", "wall_s",
               "effort", "finish_reason", "attempts", "stream", "tool_calls"}
    assert set(usage[0]) == ok_keys and set(usage[2]) == ok_keys | {"estimated"}
    assert set(usage[3]) == {"role", "model", "input_tokens", "output_tokens", "cache_read_tokens", "latency_s",
                             "attempts", "stream", "failed"}
    assert usage[1]["input_tokens"] == 9_600 and usage[1]["cache_read_tokens"] == 9_000   # writes folded in
    synth_ok = json.loads(synth.usage_lines((10, 0, 10), 1, MODEL)[0][6:])
    synth_failed = json.loads(synth.usage_lines((10, 0, 10), 1, MODEL)[1][6:])
    assert set(synth_ok) == ok_keys and set(synth_failed) == set(usage[3])

    assert [p["phase"] for p in phases] == ["probe", "contract", "build", "verify", "close", "failure_log", "done"]
    assert set(phases[0]) == {"phase", "t", "min_left", "until"}
    assert set(phases[3]) == {"phase", "t", "min_left", "until", "prev"}
    assert set(phases[3]["prev"]) == {"phase", "ok", "stop", "note", "sec"}
    assert phases[2]["skipped"] == {"plan": "small task"}                 # the skip rides on the next line
    assert set(phases[-1]) == {"phase", "t", "min_left", "prev"} and phases[-1]["prev"]["phase"] == "close"
    synth_phases = [json.loads(l[6:]) for l in synth.phase_lines(synth.COMPLETED) if l.startswith("PHASE ")]
    assert set(synth_phases[1]) == set(phases[3]) and set(synth_phases[1]["prev"]) == set(phases[3]["prev"])
    assert set(synth_phases[-1]) == set(phases[-1])

    assert len(summaries) == 1
    assert lines.index(next(l for l in lines if l.startswith("FAILURE_SUMMARY "))) \
        < lines.index(next(l for l in lines if '"phase": "done"' in l))
    assert set(summaries[0]) == set(synth.failure_summary({"tool_call_error": 1}))
    assert summaries[0]["counts_by_category"] == {"tool_call_error": N_TOOL_ERRORS}

    # ---- the devkit over a trial whose serve.log holds exactly those lines ----
    tok_in = sum(u["input_tokens"] for u in usage)
    tok_cache = sum(u["cache_read_tokens"] for u in usage)
    tok_out = sum(u["output_tokens"] for u in usage)
    synth.make_run(work / "runs", "shapes-20261210-201500",
                   [synth.spec("lv-cable-sizing", 0.2, tokens=(tok_in, tok_cache, tok_out), suffix="Sh4pes1",
                               files=synth.zip_for("lv-cable-sizing"))],
                   cell=synth.make_cell("A-claude-opus-5-5"))
    (log,) = (work / "runs" / "shapes-20261210-201500").glob("attempt1/jobs/dev/*/agent/serve.log")
    log.write_text("serve listening on 0.0.0.0:8000\n" + "\n".join(lines) + "\n")

    code, out = run_collect(work, "--all")
    assert code == 0
    (row,) = rows_of(out)
    assert row["n_usage_lines"] == 3                    # model calls; the failed attempt is no turn
    assert row["serve_usage"] == {"input": float(tok_in), "cache_read": float(tok_cache), "output": float(tok_out)}
    assert row["serve_usage"] == row["tokens"]          # every billed token, the failed attempt's included
    assert collect.serve_log_usage(None) == 0

    assert label.main(["--attempts", str(out), "propose"]) == 0
    (row,) = rows_of(out)
    assert row["harness_failures"] == {"tool_call_error": N_TOOL_ERRORS}
    assert row["harness_last_phase"] == "done"
    assert row["failure_code"] == "F7" and row["failure_evidence"] == ["FAILURE_SUMMARY"]


def test_summary_with_an_error_attaches_no_counts(tmp_path):
    """failure_log.emit() prints {"summary", "failures", "error"} when summarise() fails: counts unknown."""
    (tmp_path / "agent").mkdir()
    (tmp_path / "agent" / "serve.log").write_text(
        'FAILURE_SUMMARY {"error": "KeyError", "failures": 3, "summary": true}\n'
        'PHASE {"error": "RuntimeError", "phase": "abort"}\n')
    assert label.harness_log(tmp_path) == (None, "abort")
