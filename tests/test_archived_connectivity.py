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
        result = await call("explain_signal_driver", design_handle=prepared["design_handle"],
            signal_path="top.u0.y", output_format="full", source_graph_out_dir=str(tmp_path / "graphs"))
        assert "backend_status" in result, result
        receipt = result["backend_status"]["source_graph"]
        assert receipt["full_graph_build_count"] == 1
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
    result = await call("trace_divergence",
        **{f"side_{v.lower()}": dict(wave_path=waves[v], signal_path="top.u0.y",
                                     source_graph_path=graphs[v]) for v in graphs},
        scope_pairs=[dict(a="top.u0", b="top.u0")], start_time_ps=0, end_time_ps=20000)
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
