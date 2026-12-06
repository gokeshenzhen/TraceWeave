"""Public archive qualification with independently authored source and waveforms."""
import json
from pathlib import Path

import pytest

import server
from src import source_graph_production, source_graph_runtime


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    server.reset_session_state()
    source_graph_production._reset_source_graph_runtime_for_tests()
    monkeypatch.setenv("TRACEWEAVE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("TRACEWEAVE_AUTO_KDB", "0")
    yield
    server.reset_session_state()
    source_graph_production._reset_source_graph_runtime_for_tests()


def design(directory, expression="a", count=1):
    directory.mkdir(exist_ok=True, parents=True)
    source = directory / "design.sv"
    source.write_text(
        "module leaf(input wire a,b,sel, output wire y,z);\n"
        f"assign y = {expression};\nassign z = sel ? b : a;\nendmodule\n"
        "module top(input wire a,b,sel, output wire y);\n"
        + "\n".join(f"wire y{i}, z{i}; leaf u{i}(a,b,sel,y{i},z{i});" for i in range(count))
        + "\nassign y=y0;\nendmodule\n"
    )
    log = directory / "compile.log"
    log.write_text(f"Chronologic VCS simulator\nCommand: vcs -sverilog {source} -top top\n"
                   f"Parsing design file '{source}'\nTop Level Modules:\n       top\n")
    return source, log


def wave(path, selected="a"):
    path.write_text(
        "$timescale 1ns $end\n$scope module top $end\n"
        "$var wire 1 ! a $end\n$var wire 1 @ b $end\n$var wire 1 # y $end\n"
        "$var wire 1 $ sel $end\n$var wire 1 % y0 $end\n$scope module u0 $end\n"
        "$var wire 1 ! a $end\n$var wire 1 @ b $end\n$var wire 1 # y $end\n"
        "$var wire 1 $ sel $end\n$var wire 1 & z $end\n$upscope $end\n"
        "$upscope $end\n$enddefinitions $end\n#0\n0!\n0@\n0#\n0$\n0%\n0&\n"
        "#5\n1$\n#10\n1@\n" + ("1#\n1%\n" if selected == "b" else "") + "1&\n#20\n"
    )
    return str(path)


async def call(name, **arguments):
    blocks = await server.call_tool(name, arguments)
    return json.loads(blocks[0].text)


def count_workers(monkeypatch):
    calls = []
    run = source_graph_runtime.IsolatedSourceGraphProcessRunner.run

    async def counted(self, request, **kwargs):
        calls.append(request)
        return await run(self, request, **kwargs)

    monkeypatch.setattr(source_graph_runtime.IsolatedSourceGraphProcessRunner, "run", counted)
    return calls


@pytest.mark.anyio
async def test_driver_then_history_worker_count(tmp_path, isolated, monkeypatch):
    from tests.test_prepared_source_trace import project
    _, log, waveform = project(tmp_path)
    calls = count_workers(monkeypatch)
    context = await call("prepare_design_context", compile_log=str(log), backend_preference="source")
    assert len(calls) == 0
    args = dict(design_handle=context["design_handle"], wave_path=str(waveform), signal_path="top.dst.y")
    driver = await call("explain_signal_driver", **args, output_format="full")
    assert driver["backend_status"]["actual_backend"] == "source_graph", driver
    assert len(calls) == 1
    history = await call("trace_x_source", **args, time_ps=20, history_start_ps=0,
                         mode="history", timeout_sec=30)
    assert history["backend_status"]["actual_backend"] == "source_graph", history
    assert len(calls) == 1
    assert driver["backend_status"]["source_graph"]["artifact_id"] == history["backend_status"]["source_graph"]["artifact_id"]


def full_plan(log, args=None):
    from config import get_source_graph_execution_config
    from src.design_context_runtime import prepare_design_context
    from src.prepared_source_connectivity import build_prepared_source_plan
    context = prepare_design_context(str(log), backend_preference="source")
    return build_prepared_source_plan(context=context, operation="driver",
        args={"signal_path": "top.u0.y", **(args or {})},
        config=get_source_graph_execution_config(), full_design=True)


@pytest.mark.anyio
async def test_full_design_publication_and_reopen(tmp_path, isolated):
    from src.source_graph_archive import open_archive, ArchiveError
    source, log = design(tmp_path, "sel ? a : b", count=70)
    plan = full_plan(log)
    assert plan.request.archive is not None, plan.receipt
    runtime = source_graph_runtime.SourceGraphRuntime(source_graph_runtime.IsolatedSourceGraphProcessRunner())
    result = await runtime.prepare(plan.request)
    assert result.entry, result.to_receipt(include_blocker_message=True)
    entry = result.entry
    assert len(entry.ir.instances) == 71
    path = Path(entry.archive["source_graph_path"])
    assert path.is_file()
    runtime = source_graph_runtime.SourceGraphRuntime(source_graph_runtime.IsolatedSourceGraphProcessRunner())
    disk = await runtime.prepare(plan.request)
    assert disk.metrics.actual_build_count == 0 and disk.metrics.cache_tier.value == "disk"
    source.unlink()
    log.unlink()
    from src.source_graph_archive_index import index_path
    directory = index_path(entry.archive["artifact_id"])
    assert directory.is_file()
    directory.unlink()
    saved = open_archive(path)
    assert saved.archive["index_recovery_count"] == 1
    assert saved.query_engine.query_driver("top.u69.y") == entry.query_engine.query_driver("top.u69.y")
    assert saved.query_engine.decoded_records < 20
    assert open_archive(path).archive["index_recovery_count"] == 0
    body = path.parent / "ir" / "records.jsonl"
    body.write_bytes(body.read_bytes()[:32])
    with pytest.raises(ArchiveError, match="mismatch"):
        open_archive(path)


@pytest.mark.anyio
async def test_two_archives_same_source_path(tmp_path, isolated, monkeypatch):
    launches = count_workers(monkeypatch)
    graphs, waves = {}, {}
    for version, expression in (("A", "a"), ("B", "b")):
        source, log = design(tmp_path, expression)
        waves[version] = wave(tmp_path / f"{version}.vcd", expression)
        prepared = await call("prepare_design_context", compile_log=str(log), backend_preference="source")
        if version == "B":
            both = await call("trace_divergence",
                side_a=dict(source_graph_path=graphs["A"], wave_path=waves["A"], signal_path="top.u0.y"),
                side_b=dict(design_handle=prepared["design_handle"], source_graph_out_dir=str(tmp_path / "graphs"),
                            wave_path=waves["B"], signal_path="top.u0.y"),
                scope_pairs=[dict(a="top.u0", b="top.u0")], start_time_ps=0, end_time_ps=20000)
            assert both["operation_metrics"]["frontend_launch_count"] == 1, both
            assert both["contexts"]["a"]["backend_status"]["source_graph"]["full_graph_build_count"] == 0
            assert both["contexts"]["b"]["backend_status"]["source_graph"]["full_graph_build_count"] == 1
        result = await call("explain_signal_driver", design_handle=prepared["design_handle"],
            signal_path="top.u0.y", output_format="full", source_graph_out_dir=str(tmp_path / "graphs"))
        assert "backend_status" in result, result
        receipt = result["backend_status"]["source_graph"]
        assert receipt["full_graph_build_count"] == (1 if version == "A" else 0)
        graphs[version] = receipt["source_graph_path"]
    assert graphs["A"] != graphs["B"] and len(launches) == 2
    source.unlink()
    log.unlink()
    source_graph_production._reset_source_graph_runtime_for_tests()
    server.reset_session_state()
    for version in graphs:
        res = await call("explain_signal_driver", source_graph_path=graphs[version],
                         signal_path="top.u0.y", output_format="full")
        assert "backend_status" in res, res
        assert res["backend_status"]["source_graph"]["archive_status"] == "disk_open"
        assert res["upstream_signals"] == ["top.u0." + version.lower()], res
    import shutil
    destination = tmp_path / "relocated"
    original = tmp_path / "graphs"
    shutil.move(original, destination)
    graphs = {v: str(destination / Path(path).relative_to(original)) for v, path in graphs.items()}
    disk = fresh_calls([["trace_divergence", dict(
        **{f"side_{v.lower()}": dict(wave_path=waves[v], signal_path="top.u0.y",
                                     source_graph_path=graphs[v]) for v in graphs},
        scope_pairs=[dict(a="top.u0", b="top.u0")], start_time_ps=0, end_time_ps=20000)]])
    assert disk["launches"] == 0
    result = disk["results"][0]
    assert "comparison" in result, result
    assert result["comparison"]["first_divergence_time_ps"] == 10000, result
    assert len(launches) == 2
    for version, expected in (("A", "0"), ("B", "1")):
        label = version.lower()
        row = result["nodes"][0][label]
        assert row["value"] == expected
        assert row["observation"]["reference"] == {"signal": "top.u0." + label, "bits": [0]}, row
        assert row["observation"]["value"] == expected
        assert result["operation_metrics"]["frontend_launch_count"] == 0
        assert result["contexts"][label]["backend_status"]["source_graph"]["source_graph_path"] == graphs[version]


@pytest.mark.anyio
@pytest.mark.parametrize("time_ps,phase,active", [(4000, "after", "z"), (5000, "before", "z"),
                                                (6000, "after", "y"), (10000, "after", "y")])
async def test_mux_active_both_directions(tmp_path, isolated, time_ps, phase, active):
    _, log = design(tmp_path, "sel ? a : b")
    waveform = wave(tmp_path / "mux.vcd")
    static = await call("explain_signal_driver", compile_log=str(log), backend_preference="source",
                        signal_path="top.u0.y", output_format="full")
    args = dict(wave_path=waveform, source_graph_path=static["backend_status"]["source_graph"]["source_graph_path"],
                check_at_time_ps=time_ps, check_sample_phase=phase)
    result = await call("explain_signal_driver", **args, signal_path="top.u0.y", output_format="full")
    evidence = result["runtime_check"]
    assert {row["signal"] for row in evidence["dependencies"]} == {
        "top.u0.sel", "top.u0." + ("a" if active == "y" else "b")}
    result = await call("find_signal_loads", **args, signal_path="top.u0.a")
    assert "load_activity" in result, result
    rows = result["load_activity"]["rows"]
    assert {(r["target"], r["status"]) for r in rows} == {
        ("top.u0." + active, "active"), ("top.u0." + ("y" if active == "z" else "z"), "inactive")}, rows
    assert all(r["role"] == "data" and r["source_bits"] == [0] and r["target_bits"] == [0] for r in rows)
    assert all(any(d["signal"] == "top.u0.sel" and d["value"] == ("1" if active == "y" else "0")
                   for c in r["conditions"] for d in c["controls"]) for r in rows)


async def _check_native_mux(directory):
    args = dict(top_hint="tb", kdb_path=str(directory / "simv.daidir/kdb.elab++"),
                wave_path=str(directory / "trace.vcd"))
    for at, active in ((4000, "z"), (10000, "y")):
        driver = await call("explain_signal_driver", **args, signal_path="tb.y",
                            check_at_time_ps=at, output_format="full")
        assert driver["backend_status"]["actual_backend"] == "verdi_npi", driver
        deps = {r["signal"] for r in driver["runtime_check"]["dependencies"]}
        assert deps == {"tb.sel", "tb.a" if active == "y" else "tb.b"}, deps
        loads = await call("find_signal_loads", **args, signal_path="tb.a",
                           check_at_time_ps=at, output_format="full")
        assert loads["backend_status"]["actual_backend"] == "verdi_npi", loads
        assert loads["native_route"]["metrics"]["source_prepare_count"] == 0, loads
        assert {(r.get("target"), r["status"]) for r in loads["load_activity"]["rows"]} == {
            ("tb." + active, "active"), ("tb." + ("z" if active == "y" else "y"), "inactive")}, loads

    direct = await call("find_signal_loads", **args, signal_path="tb.a", max_depth="all",
                        change_window={"start_time_ps": 4000, "end_time_ps": 10000})
    assert direct["backend_status"]["actual_backend"] == "verdi_npi", direct
    assert "backend_direct_only" in direct["enumeration"]["incomplete_reasons"]
    assert not direct["enumeration"]["search_exhaustive"]
    assert direct["enumeration"]["distinct_target_count"] == direct["load_changes"]["discovered_targets"] == 2
    limited = await call("find_signal_loads", **args, signal_path="tb.a", target_limit=1,
                         change_window={"start_time_ps": 4000, "end_time_ps": 10000})
    assert limited["backend_status"]["actual_backend"] == "verdi_npi", limited
    assert limited["enumeration"]["distinct_target_count"] == limited["load_changes"]["discovered_targets"] == 1
    assert "target_limit" in limited["enumeration"]["incomplete_reasons"]
    assert direct["load_changes"]["observed_targets"] == 2
    assert all(row["first_subsequent_change"]["status"] == "unchanged" for row in direct["load_changes"]["rows"])

    import tempfile
    from src import load_activity
    with tempfile.TemporaryDirectory() as tmp:
        for mode in ("missing", "x", "z", "before", "same_tick", "limit"):
            path = Path(tmp) / (mode + ".vcd")
            header = "$timescale 1ns $end\n$scope module tb $end\n" + "".join(
                f"$var wire 1 {symbol} {name} $end\n" for symbol, name in zip("abcde", ("a", "b", "sel", "y", "z"))
                if name != "sel" or mode != "missing")
            value = mode if mode in {"x", "z"} else "1"
            path.write_text(header + "$upscope $end\n$enddefinitions $end\n#0\n1a\n1b\n1d\n1e\n"
                            + ("" if mode == "missing" else f"0c\n#5\n{value}c\n") + "#20\n")
            cap = load_activity.MAX_ROWS
            if mode == "limit":
                load_activity.MAX_ROWS = 1
            try:
                result = await call("find_signal_loads", **{**args, "wave_path": str(path)}, signal_path="tb.a",
                    check_at_time_ps=5000 if mode in {"before", "same_tick"} else 10000,
                    check_sample_phase="before" if mode == "before" else "after", output_format="full")
            finally:
                load_activity.MAX_ROWS = cap
            assert result["backend_status"]["actual_backend"] == "verdi_npi", result
            active = result["load_activity"]
            if mode == "limit":
                assert len(active["rows"]) == 1 and active["output_truncated"], active
            elif mode == "before":
                assert [r["target"] for r in active["rows"] if r["status"] == "active"] == ["tb.z"], active
            else:
                assert len(active["rows"]) == 2 and all(r["status"] == "unknown" and r["gaps"] for r in active["rows"]), active
    assert not source_graph_production.source_graph_runtime_created()
    from src.npi_lsf import FindLoadsWorkerRequest, execute_worker_request, _validate_operation_result
    request = FindLoadsWorkerRequest(kdb_path=args["kdb_path"], top="tb", signal_path="tb.a", activity_candidates=True)
    wire = execute_worker_request(request)
    checked = _validate_operation_result(request, wire.result)
    assert {f["target"] for row in checked["loads"] for f in row["_activity_candidates"]} == {"tb.y", "tb.z"}


def test_real_kdb_active_consumers(require_fsdb_runtime):
    import sys
    from scripts.test_fixtures import current_cache, run
    rtl = """`timescale 1ns/1ps
module tb;
reg a=1,b=1,sel=0;
wire y,z;
assign y=sel?a:b;
assign z=sel?b:a;
initial begin
  $dumpfile("trace.vcd"); $dumpvars(0,tb);
  #5 sel=1; #10 sel=0; #5 $finish;
end
endmodule
"""
    directory = current_cache().vcs_design("archive-dual-mux", {"dut.sv": rtl}, "tb", simulate=True, kdb=True)
    run([sys.executable, "-c", "import asyncio, sys; from pathlib import Path; "
         "from tests.test_archived_connectivity import _check_native_mux; "
         "asyncio.run(_check_native_mux(Path(sys.argv[1])))", directory],
        Path(__file__).resolve().parents[1], timeout=30, label=str(directory / "mux-check"))


@pytest.mark.anyio
@pytest.mark.parametrize("value", ["x", "z", "missing", "edge", "limit"])
async def test_load_unknown_and_output_limit(tmp_path, isolated, monkeypatch, value):
    from src import load_activity
    _, log = design(tmp_path, "sel ? a : b")
    waveform = Path(wave(tmp_path / "mux.vcd"))
    if value in {"x", "z"}:
        waveform.write_text(waveform.read_text().replace("1$", value + "$"))
    if value == "missing":
        waveform.write_text("\n".join(line for line in waveform.read_text().splitlines()
            if " sel " not in line and line not in {"1$", "0$"}))
    if value == "limit":
        monkeypatch.setattr(load_activity, "MAX_ROWS", 1)
    result = await call("find_signal_loads", compile_log=str(log), backend_preference="source",
                        wave_path=str(waveform), check_at_time_ps=5000 if value == "edge" else 8000,
                        signal_path="top.u0.a", output_format="full")
    assert len(result["loads"]) == 2, result
    activity = result["load_activity"]
    if value == "limit":
        assert len(activity["rows"]) == 1 and activity["output_truncated"]
    else:
        assert len(activity["rows"]) == 2 and all(r["status"] == "unknown" and r["gaps"] for r in activity["rows"])


@pytest.mark.anyio
@pytest.mark.parametrize("at,start,reset,trigger,status,action", [
    (15, 0, False, 10, "active", "assign"), (25, 15, False, 20, "inactive", "hold"),
    (15, 0, True, 10, "inactive", "assign"), (25, 22, False, None, "unknown", None)])
async def test_load_state_use_at_edge(tmp_path, isolated, at, start, reset, trigger, status, action):
    from tests.test_state_observation import SOURCE, fixture
    source = tmp_path / "state.sv"
    source.write_text(SOURCE)
    log = tmp_path / "compile.log"
    log.write_text(f"Chronologic VCS simulator\nCommand: vcs -sverilog {source} -top t\n"
                   f"Parsing design file '{source}'\nTop Level Modules:\n       t\n")
    parser, _, _ = fixture(tmp_path)
    if reset:
        path = Path(parser.file_path)
        path.write_text(path.read_text().replace("0r", "1r"))
    result = await call("find_signal_loads", signal_path="t.d", compile_log=str(log), backend_preference="source",
                        wave_path=parser.file_path, state_observation=dict(time_ps=at, history_start_ps=start))
    assert "load_activity" in result, result
    evidence = result["load_activity"]
    observation = evidence["state_observations"]["t.q"]
    assert observation.get("trigger_time_ps") == trigger and observation.get("action") == action, observation
    assert {r["status"] for r in evidence["rows"]} == {status}, evidence


def fresh_calls(requests):
    import subprocess
    import sys
    program = """
import asyncio, json, sys
from tests.test_archived_connectivity import call, source_graph_runtime
runner = source_graph_runtime.IsolatedSourceGraphProcessRunner
original = runner.run
launches = []
async def counted(self, request, **options):
    launches.append(1)
    return await original(self, request, **options)
runner.run = counted
async def main():
    results = [await call(name, **args) for name, args in json.load(sys.stdin)]
    print(json.dumps(dict(results=results, launches=len(launches))))
asyncio.run(main())
"""
    process = subprocess.run([sys.executable, "-c", program], cwd=Path(__file__).resolve().parents[1],
                             input=json.dumps(requests), text=True, capture_output=True, check=True, timeout=90)
    return json.loads(process.stdout)


@pytest.mark.anyio
async def test_archive_partial_diagnostics_and_complete_empty(tmp_path, isolated, monkeypatch):
    launches = count_workers(monkeypatch)
    source, log = design(tmp_path)
    rtl = "module top(input a, unused, output y); assign #2 y=a; %s endmodule\n"
    source.write_text(rtl % "")
    base = dict(compile_log=str(log), backend_preference="source", output_format="full")
    result = await call("find_signal_loads", signal_path="top.unused", **base)
    assert result["loads"] == [] and result["claim_semantics"]["negative_claim_allowed"], result
    assert result["backend_status"]["source_graph"]["archive_coverage"] == "complete"
    source.write_text(rtl % "missing u_ip(.x(a));")
    # A freshly prepared context explicitly observes the new source version.
    log.write_text(log.read_text().replace("-top top", "-top top -top missing_top")
        .replace("       top\n", "       top\n       missing_top\n"))
    prepared = await call("prepare_design_context", compile_log=str(log), top_hint="top", backend_preference="source")
    kwargs = dict(design_handle=prepared["design_handle"], signal_path="top.a", output_format="full")
    result = await call("find_signal_loads", **kwargs)
    graph = result["backend_status"]["source_graph"]
    assert graph["archive_coverage"] == "partial" and graph["archive_diagnostics"]["skipped_member_lower_bound"] >= 1, graph
    assert graph["archive_diagnostics"]["failed_tops"] == ["missing_top"], graph
    assert [r["load_path"] for r in result["loads"]] == ["top.y"]
    assert any(r["scopes"] == ["top.a", "top.u_ip.x"] for r in graph["query_gaps"]), graph
    assert any(r["scopes"] == ["*"] for r in graph["query_gaps"]), graph
    assert not result["enumeration"]["search_exhaustive"]
    empty = await call("find_signal_loads", **{**kwargs, "signal_path": "top.unused"})
    assert empty["loads"] == [] and not empty["claim_semantics"]["negative_claim_allowed"], empty
    assert len(launches) == 2
    source.unlink()
    log.unlink()
    disk = fresh_calls([["find_signal_loads", dict(source_graph_path=graph["source_graph_path"],
                                                   signal_path="top.a", output_format="full")]])
    assert disk["launches"] == 0
    assert disk["results"][0]["loads"] == result["loads"]
    reopened = disk["results"][0]["backend_status"]["source_graph"]
    assert reopened["query_gaps"] == graph["query_gaps"] and reopened["archive_diagnostics"] == graph["archive_diagnostics"]


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["structure", "changed", "disk", "cancel"])
async def test_failed_publication_never_yields_a_manifest(tmp_path, isolated, monkeypatch, failure):
    import asyncio
    from src import source_graph_archive as archive
    source, log = design(tmp_path)
    if failure == "structure":
        source.write_text("module top; endmodule\n")
    first = asyncio.Event()
    release = asyncio.Event()
    original = source_graph_runtime.IsolatedSourceGraphProcessRunner.run

    async def gate(self, request, **kwargs):
        first.set()
        if failure == "cancel":
            await release.wait()
        result = await original(self, request, **kwargs)
        if failure == "changed":
            source.write_text(source.read_text() + "// concurrent edit\n")
        return result

    monkeypatch.setattr(source_graph_runtime.IsolatedSourceGraphProcessRunner, "run", gate)
    if failure == "disk":
        def fail(*_):
            raise OSError("simulated failed archive write")
        monkeypatch.setattr(archive, "_write", fail)
    task = asyncio.create_task(call("explain_signal_driver", compile_log=str(log), backend_preference="source",
                                    signal_path="top.y", source_graph_out_dir=str(tmp_path / "graphs")))
    if failure == "cancel":
        await asyncio.wait_for(first.wait(), 10)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        result = await task
        assert "source_graph_path" not in json.dumps(result), result
    assert not list((tmp_path / "graphs").rglob("manifest.json"))


@pytest.mark.anyio
async def test_current_compile_fresh_observation_and_strict_old_handle(tmp_path, isolated, monkeypatch):
    launches = count_workers(monkeypatch)
    _, log = design(tmp_path, "a")
    kwargs = dict(compile_log=str(log), signal_path="top.u0.y", backend_preference="source", output_format="full")
    first = await call("explain_signal_driver", **kwargs)
    _, log = design(tmp_path, "b")
    second = await call("explain_signal_driver", **kwargs)
    assert [first["upstream_signals"], second["upstream_signals"]] == [["top.u0.a"], ["top.u0.b"]]
    assert len(launches) == 2
    old = await call("explain_signal_driver", design_handle=first["native_route"]["source_design_handle"],
                     signal_path="top.u0.y", output_format="full")
    assert old["error_code"] == "design_context_changed", old
    assert first["backend_status"]["source_graph"]["design_id"] != second["backend_status"]["source_graph"]["design_id"]


@pytest.mark.anyio
async def test_versions_include_options_order_tops_and_generate(tmp_path, isolated, monkeypatch):
    workers = count_workers(monkeypatch)
    header, leaf, source, log = [tmp_path / n for n in ("inputs.svh", "leaf.sv", "top.sv", "compile.log")]
    header.write_text("`define SWAP 0\n")
    leaf.write_text("""`include "inputs.svh"
module leaf #(parameter SEL=0)(input a,b,output y);
generate if (SEL ^ `SWAP) begin assign y=b; end else begin assign y=a; end endgenerate
endmodule
""")
    source.write_text("""module top(input a,b,output y,z);
leaf #(0) u0(a,b,y); leaf #(1) u1(a,b,z); endmodule
module alt(input a,output y); assign y=a; endmodule
""")
    versions = set()
    for variant, macro, order, top in (
        ("initial", "", [leaf, source], "top"), ("header", "", [leaf, source], "top"),
        ("macro", "+define+CHECK=1", [leaf, source], "top"),
        ("order", "+define+CHECK=1", [source, leaf], "top"), ("top", "+define+CHECK=1", [source, leaf], "alt")):
        if variant == "header":
            header.write_text("`define SWAP 1\n")
        log.write_text(f"Chronologic VCS simulator\nCommand: vcs -sverilog +incdir+{tmp_path} {macro} "
            + " ".join(map(str, order)) + " -top top -top alt\n"
            + "".join(f"Parsing design file '{f}'\n" + (f"Parsing included file '{header}'\nBack to file '{leaf}'\n"
                       if f == leaf else "") for f in order) + "Top Level Modules:\n       top\n       alt\n")
        kwargs = dict(compile_log=str(log), top_hint=top, backend_preference="source", output_format="full")
        root = "top.u0.y" if top == "top" else "alt.y"
        result = await call("explain_signal_driver", signal_path=root, **kwargs)
        graph = result["backend_status"]["source_graph"]
        assert graph.get("design_id") and graph["design_id"] not in versions and graph["full_graph_build_count"] == 1, (variant, graph.get("blocker"), graph["adapter"])
        versions.add(graph["design_id"])
        if top == "top":
            selected = "a" if variant == "initial" else "b"
            assert result["upstream_signals"] == ["top.u0." + selected]
            other = await call("explain_signal_driver", signal_path="top.u1.y", **kwargs)
            assert other["upstream_signals"] == ["top.u1." + ("b" if selected == "a" else "a")]
            path = await call("trace_signal_path", from_signal="top.u0." + selected, to_signal=root,
                              expand_assigns=True, **kwargs)
            assert path["found"] and path["backend_status"]["source_graph"]["full_graph_build_count"] == 0, path
    assert len(workers) == len(versions) == 5


@pytest.mark.anyio
async def test_concurrent_processes_share_first_publication(tmp_path, isolated):
    import asyncio
    _, log = design(tmp_path, count=8)
    def request(i):
        return fresh_calls([["explain_signal_driver", dict(compile_log=str(log), backend_preference="source",
            signal_path=f"top.u{i}.y", output_format="full")]])
    results = await asyncio.gather(*(asyncio.to_thread(request, i) for i in (0, 7)))
    assert sum(r["launches"] for r in results) == 1
    paths = {r["results"][0]["backend_status"]["source_graph"]["source_graph_path"] for r in results}
    assert len(paths) == len(list(tmp_path.rglob("manifest.json"))) == 1


@pytest.mark.anyio
async def test_wire_formats_and_shared_graph_for_distinct_waves(tmp_path, isolated, monkeypatch):
    from src.evidence_output import expand_compact_result
    workers = count_workers(monkeypatch)
    _, log = design(tmp_path, "sel ? a : b")
    path_a = Path(wave(tmp_path / "A.vcd"))
    path_b = tmp_path / "B.vcd"
    path_b.write_text(path_a.read_text().replace("1$", "0$"))
    value = await call("get_signal_at_time", wave_path=str(path_a), signal_path="top.u0.sel", time_ps=6000)
    assert value["value"]["bin"] == "1" and not workers
    design_args = dict(compile_log=str(log), backend_preference="source")
    for form in ("full", "compact"):
        driver = await call("explain_signal_driver", **design_args, signal_path="top.u0.y", output_format=form)
        if form == "compact":
            driver = expand_compact_result(driver)
        assert driver["wave_path"] is None
    path = driver["backend_status"]["source_graph"]["source_graph_path"]
    for wave_path, selected in ((path_a, "y"), (path_b, "z")):
        args = dict(source_graph_path=path, signal_path="top.u0.a", wave_path=str(wave_path), check_at_time_ps="6ns")
        full = await call("find_signal_loads", **args, output_format="full")
        compact = await call("find_signal_loads", **args, output_format="compact")
        assert expand_compact_result(compact)["load_activity"] == full["load_activity"]
        assert {r["target"] for r in full["load_activity"]["rows"] if r["status"] == "active"} == {"top.u0." + selected}
    history_wave = tmp_path / "history.vcd"
    history_wave.write_text(path_a.read_text().replace("#10\n", "#10\nx#\n"))
    reopened = fresh_calls([["trace_x_source", dict(**design_args, wave_path=str(history_wave), signal_path="top.u0.y",
                                                     mode="history", history_start_ps=0, time_ps=11000)]])
    assert len(workers) == 1 and reopened["launches"] == 0
    assert reopened["results"][0]["backend_status"]["source_graph"]["source_graph_path"] == path


@pytest.mark.anyio
@pytest.mark.parametrize("tool", ["explain_signal_driver", "find_signal_loads", "trace_signal_path", "trace_x_source"])
async def test_archive_selector_conflict_before_io(tool, isolated):
    args = dict(source_graph_path="/absent/manifest.json", compile_log="/absent/compile.log")
    args.update(dict(from_signal="top.a", to_signal="top.y") if tool == "trace_signal_path" else dict(signal_path="top.y"))
    result = await call(tool, **args)
    assert result["error_code"] == "source_graph_archive_selector_conflict", result


@pytest.mark.anyio
async def test_explicit_rebuild_and_corrupt_historical_archive(tmp_path, isolated, monkeypatch):
    workers = count_workers(monkeypatch)
    _, log = design(tmp_path)
    args = dict(signal_path="top.u0.y", compile_log=str(log), backend_preference="source", output_format="full")
    initial = await call("explain_signal_driver", **args)
    graph = initial["backend_status"]["source_graph"]
    rebuilt = await call("explain_signal_driver", **args, rebuild_source_graph=True)
    receipt = rebuilt["backend_status"]["source_graph"]
    assert receipt["archive_status"] == "built" and receipt["full_graph_build_count"] == 1
    assert len(workers) == 2 and receipt["source_graph_path"] == graph["source_graph_path"]
    manifest = Path(graph["source_graph_path"])
    historical = dict(signal_path="top.u0.y", source_graph_path=str(manifest), output_format="full")
    mismatch = await call("explain_signal_driver", **historical, top_hint="another")
    assert mismatch["error_code"] == "source_graph_archive_top_mismatch"
    (manifest.parent/"ir"/"graph.json").write_bytes(b"bad")
    corrupt = await call("explain_signal_driver", **historical)
    assert corrupt["error_code"] == "source_graph_archive_size_mismatch" and len(workers) == 2
