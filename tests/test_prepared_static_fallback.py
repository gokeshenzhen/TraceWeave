"""Public driver/load routing when a prepared context has no semantic frontend."""
import pytest

import server
from src import source_graph_production
from tests.native_first_helpers import public


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def project(tmp_path, monkeypatch):
    server.reset_session_state()
    source_graph_production._reset_source_graph_runtime_for_tests()
    monkeypatch.setenv("TRACEWEAVE_NPI_EXECUTION", "local")
    monkeypatch.setenv("TRACEWEAVE_SOURCE_GRAPH_PYTHON", str(tmp_path / "missing-worker-python"))
    monkeypatch.setenv("TRACEWEAVE_SOURCE_GRAPH_DISK_CACHE", "0")
    rtl = tmp_path / "top.sv"
    rtl.write_text("module top(input wire a, output wire y);\nassign y = a;\nendmodule\n")
    log = tmp_path / "compile.log"
    log.write_text(f"Chronologic VCS simulator\nCommand: vcs -sverilog {rtl} -top top\n"
                   f"Parsing design file '{rtl}'\nTop Level Modules:\n       top\n")
    yield log, rtl
    server.reset_session_state()
    source_graph_production._reset_source_graph_runtime_for_tests()


@pytest.mark.anyio
@pytest.mark.parametrize("enabled", [True, False], ids=["missing_dependency", "disabled"])
@pytest.mark.parametrize("prepared", [False, True], ids=["compile_log", "design_handle"])
async def test_prepared_driver_and_loads_recompute_with_static(project, monkeypatch, enabled, prepared):
    log, rtl = project
    monkeypatch.setenv("TRACEWEAVE_SOURCE_GRAPH", str(int(enabled)))
    route = {"compile_log": str(log)}
    if prepared:
        context = await public("prepare_design_context", **route)
        route = {"design_handle": context["design_handle"]}
    driver = await public("explain_signal_driver", **route, signal_path="top.y", wave_path=str(log.with_suffix(".vcd")))
    loads = await public("find_signal_loads", **route, signal_path="top.a")
    for result in (driver, loads):
        status = result["backend_status"]
        assert [item["backend"] for item in status["attempted_backends"]] == ["verdi_npi", "source_graph", "static"]
        assert status["actual_backend"] == "static" and status["single_backend_provenance"]
        graph = status["source_graph"]
        assert graph["fallback_used"] and graph["blocker"]["code"] == (
            "frontend_python_unavailable" if enabled else "source_graph_disabled")
    assert driver["source_file"] == str(rtl) and driver["source_line"] == 2
    assert driver["driver_status"] == "resolved" and driver["upstream_signals"] == ["a"]
    assert loads["completeness"] == "shallow_only"
    assert [row["source_line"] for row in loads["loads"]] == [2]
    assert all(row["backend"] == "static" for row in loads["loads"])

    unsupported = await public("find_signal_loads", **route, signal_path="top.fields.member")
    assert unsupported["unsupported_reason"] == "dotted_signal_member_requires_source_graph"
    assert unsupported["backend_status"]["attempted_backends"][-1]["status"] == "inconclusive"
    assert not unsupported["loads"] and not unsupported["enumeration"]["search_exhaustive"]


@pytest.mark.anyio
@pytest.mark.parametrize("enabled", [True, False])
async def test_explicit_bounded_route_does_not_run_whole_design_static(project, monkeypatch, enabled):
    log, _ = project
    monkeypatch.setenv("TRACEWEAVE_SOURCE_GRAPH", str(int(enabled)))
    result = await public("find_signal_loads", compile_log=str(log), signal_path="top.a", allow_bounded_bootstrap=True)
    status = result["backend_status"]
    assert [item["backend"] for item in status["attempted_backends"]] == ["verdi_npi", "source_graph"]
    assert not status["source_graph"]["fallback_used"] and not result["loads"]
    assert not result["claim_semantics"]["negative_claim_allowed"]


@pytest.mark.anyio
async def test_dependency_failure_after_input_change_never_starts_static(project, monkeypatch):
    from src.connectivity_backend import StaticConnectivityBackend
    from src.source_graph_runtime import SourceGraphRuntime

    log, rtl = project
    handle = (await public("prepare_design_context", compile_log=str(log)))["design_handle"]
    prepare = SourceGraphRuntime.prepare

    async def change_after_attempt(self, request, **kwargs):
        outcome = await prepare(self, request, **kwargs)
        rtl.write_text(rtl.read_text().replace("y = a", "y = ~a"))
        return outcome

    def forbidden(*args, **kwargs):
        pytest.fail("changed source reached Static")

    monkeypatch.setattr(SourceGraphRuntime, "prepare", change_after_attempt)
    monkeypatch.setattr(StaticConnectivityBackend, "find_loads", forbidden)
    result = await public("find_signal_loads", design_handle=handle, signal_path="top.a")
    assert result["error_code"] == "design_context_changed", result


@pytest.mark.anyio
async def test_disabled_source_graph_respects_capture_limit(project, monkeypatch):
    from src.connectivity_backend import StaticConnectivityBackend

    log, _ = project
    monkeypatch.setenv("TRACEWEAVE_SOURCE_GRAPH", "0")
    def forbidden(*args, **kwargs):
        pytest.fail("incomplete capture reached Static")
    monkeypatch.setattr(StaticConnectivityBackend, "find_loads", forbidden)
    context = await public("prepare_design_context", compile_log=str(log), max_files=1)
    result = await public("find_signal_loads", design_handle=context["design_handle"], signal_path="top.a")
    assert result["error_code"] == "design_context_source_capture_incomplete", result
