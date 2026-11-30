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
    # Baseline: trace and static queries request different projection capabilities.
    assert len(calls) > 1
