"""Public, cold and archived Source Graph checks with independently recorded VCD."""
from src.evidence_output import expand_compact_result
import pytest

from tests.test_archived_connectivity import call, isolated, anyio_backend


def project(tmp_path, rtl):
    sv = tmp_path / "top.sv"
    sv.write_text(rtl)
    log = tmp_path / "compile.log"
    log.write_text(f"Chronologic VCS simulator\nCommand: vcs -sverilog {sv} -top top\n"
                   f"Parsing design file '{sv}'\nTop Level Modules:\n       top\n")
    return dict(compile_log=str(log), backend_preference="source")


def vcd(tmp_path, values, transitions):
    path = tmp_path / "dump.vcd"
    header = "$timescale 1ps $end\n$scope module top $end\n"
    keys = {name: chr(33 + i) for i, name in enumerate(values)}
    for name, val in values.items():
        decl = f" [{len(val)-1}:0]" if len(val) > 1 else ""
        header += f"$var wire {len(val)} {keys[name]} {name}{decl} $end\n"
    body = []
    for at, changes in [(0, values), *transitions]:
        body.append(f"#{at}")
        for name, val in changes.items():
            body.append((f"b{val} " if len(val) > 1 else val) + keys[name])
    path.write_text(header + "$upscope $end\n$enddefinitions $end\n" + "\n".join(body) + "\n")
    return str(path)


@pytest.mark.anyio
@pytest.mark.parametrize("generated", [True, False])
async def test_array_paths(tmp_path, isolated, generated):
    block = "for(genvar i=0;i<2;i++) begin:g" if generated else "localparam i=1;"
    scope = "top.g[1]" if generated else "top"
    args = project(tmp_path, f"""module top(input [1:0] a,b,output wire [1:0] y,z);
    {block}
    wire t; assign t=a[i]; assign y[i]=t;
    wire [3:2] mem[3:4]; assign mem[3][2]=a[i]; assign mem[4][2]=b[i];
    assign z[i]=mem[3][2]; {'end' if generated else ''} endmodule""")
    for mode in ("full", "compact"):
        result = await call("trace_signal_path", **args, from_signal="top.a[1]", to_signal="top.z[1]",
                            expand_assigns=True)
        assert result["backend_status"]["actual_backend"] == "source_graph", result
        graph = result["backend_status"]["source_graph"]
        assert result["found"], result
        assert scope + ".mem[3]" in str(result["path"]), result
        args = dict(source_graph_path=graph["source_graph_path"])
        neg = await call("trace_signal_path", **args, from_signal="top.b[1]", to_signal="top.z[1]", expand_assigns=True)
        assert neg["claim_semantics"]["negative_claim_allowed"], neg
        ctrl = await call("trace_signal_path", **args, from_signal="top.a[1]", to_signal="top.y[1]", expand_assigns=True)
        assert ctrl["found"], ctrl
        dr = await call("explain_signal_driver", **args, signal_path=scope + ".mem[3][2]", output_format="full")
        assert dr["upstream_signals"] == ["top.a"], dr
        loads = await call("find_signal_loads", **args, signal_path="top.a[1]", max_depth="all", output_format=mode)
        if mode == "compact":
            loads = expand_compact_result(loads)
        assert {(r["load_path"], r["depth"]) for r in loads["loads"]} == {
            (scope+".t",1), (scope+".mem[3]",1), ("top.y",2), ("top.z",2)}, loads


@pytest.mark.anyio
@pytest.mark.parametrize("dynamic_write", [True, False])
async def test_array_intermediate_gap(tmp_path, isolated, dynamic_write):
    write, read = ("idx", "3") if dynamic_write else ("3", "idx")
    args = project(tmp_path, f"""module top(input a,input [2:0] idx,output y);
        wire m[3:4]; wire before_mem=a; wire after_mem=m[{read}];
        assign m[{write}]=before_mem; assign y=after_mem; endmodule""")
    for _ in range(2):
        path = await call("trace_signal_path", **args, from_signal="top.a", to_signal="top.y", expand_assigns=True)
        assert path["backend_status"]["source_graph"]["query_status"] == "inconclusive", path
        assert not path["claim_semantics"]["negative_claim_allowed"], path
        args = dict(source_graph_path=path["backend_status"]["source_graph"]["source_graph_path"])
        result = await call("find_signal_loads", **args, signal_path="top.a", max_depth="all")
        assert not result["enumeration"]["search_exhaustive"], result


@pytest.mark.anyio
async def test_sibling_depth_feedback_and_register(tmp_path, isolated):
    args = project(tmp_path, """module leaf(input i,output w);assign w=~i;endmodule
        module top(input a,clk,input [1:0] b,output wire w,x,z,k,output reg q);
        leaf u(a,w), v(a,x); assign z=w; always @(posedge clk) q<=z; assign k=q;
        wire [1:0] ring; assign ring[0]=b[0]|ring[1]; assign ring[1]=ring[0];
        endmodule""")
    for start in ["top.a","top.u.i"]:
        for depth, expected in [(None,{"top.u.w","top.v.w"}),(2,{"top.u.w","top.v.w","top.z"}),
                ("all",{"top.u.w","top.v.w","top.z","top.q","top.k"})]:
            r = await call("find_signal_loads", **args, signal_path=start, **({"max_depth":depth} if depth else {}))
            assert {x["load_path"] for x in r["loads"]} == expected, r
            args = dict(source_graph_path=r["backend_status"]["source_graph"]["source_graph_path"])
            if depth == "all":
                q = next(x for x in r["loads"] if x["load_path"]=="top.q")
                assert q["depth"]==3 and q["boundary"]=="sequential"
    r = await call("find_signal_loads", **args, signal_path="top.b[0]", max_depth="all")
    assert r["enumeration"]["search_exhaustive"]
    assert {(tuple(row["target_bits"]),row["depth"]) for row in r["loads"]} >= {((0,),1),((1,),2)}


@pytest.mark.anyio
@pytest.mark.parametrize("kind,selector,expected", [
    ("case","10","b"), ("case","11","a"), ("case","00","c"), ("case","xz","e"),
    ("casez","0z","a"), ("casex","x0","b"), ("case","missing",None)])
async def test_case_driver_and_consumer(tmp_path, isolated, kind, selector, expected):
    args = project(tmp_path, f"""module top(input [1:0] sel,input a,b,c,e,output logic y);
        always_comb {kind} (1'b1)
          sel[0]: y=a;
          sel[1],1'b0: y=b;
          (sel === 2'bxz): y=e;
          default:y=c;
        endcase endmodule""")
    values = dict(a="0",b="1",c="0",e="1",y="1" if expected in ("b","e") else "0")
    if selector != "missing":
        values["sel"] = selector
    args.update(wave_path=vcd(tmp_path, values, [(20,{})]), check_at_time_ps=8)
    result = await call("explain_signal_driver", **args, signal_path="top.y", output_format="full")
    check = result["runtime_check"]
    sources = [source for branch in check["branches"] for source in branch["case_sources"]]
    assert {source["role"] for source in sources} == {"selector", "label"}
    assert {source["line"] for source in sources} >= {2, 3, 4, 5}
    if expected:
        assert check["status"] == "consistent", check
        assert {r["signal"] for r in check["dependencies"] if r["role"]=="data"} == {"top."+expected}
    else:
        assert check["status"]=="inconclusive", check
    result = await call("find_signal_loads", **args, signal_path="top.a")
    assert {r["status"] for r in result["load_activity"]["rows"]} == {
        "unknown" if not expected else "active" if expected=="a" else "inactive"}, result


@pytest.mark.anyio
@pytest.mark.parametrize("en0,en1,d1,bus,opposite", [
    ("1","0","0","1",[]), ("1","1","0","x",[0]), ("1","1","1","1",[]),
    ("0","0","1","z",[]), ("x","0","1","x",[]), ("0","1",None,"x",[])])
async def test_tristate(tmp_path, isolated, en0,en1,d1,bus,opposite):
    args=project(tmp_path,"""module top(input en0,en1,d0,d1,output wire bus);
        assign bus=en0 ? d0 : 1'bz;
        assign bus=!en1 ? 1'bz : d1;
        endmodule""")
    values = dict(en0=en0,en1=en1,d0="1",bus=bus)
    if d1: values["d1"]=d1
    res=await call("explain_signal_driver", **args, signal_path="top.bus", wave_path=vcd(tmp_path,values,[(20,{})]),
                   check_at_time_ps=7)
    assert "runtime_check" in res or "result" in res, res
    check=res.get("result",res)["runtime_check"]
    evidence=check["writer_evidence"]
    assert evidence["opposing_value_bits"]==opposite and evidence["observed_x_bits"]==([0] if bus=="x" else [])
    writers=sorted(evidence["writers"],key=lambda row:row["source"]["line"])
    assert [r["driven_value"] for r in writers]==[{"1":"1","0":"z","x":None}[en0], d1 if en1=="1" else "z"]
    assert writers[0]["writer_id"]!=writers[1]["writer_id"]


@pytest.mark.anyio
async def test_closed_window_and_independent_activity(tmp_path, isolated):
    args=project(tmp_path,"""module top(input [1:0] a,b,input sel, output wire [1:0] w,y,output wire missing);
        assign w[0]=sel?a[0]:b[0]; assign w[1]=b[1]; assign y=w; assign missing=a[0]; endmodule""")
    wave=vcd(tmp_path,dict(a="01",b="00",sel="0",w="00",y="00"),
        [(3,dict(w="10",y="10")),(5,dict(sel="1",w="11",y="11")),(20,{})])
    args.update(wave_path=wave,signal_path="top.a[0]",max_depth="all")
    for start,end,status,first in [(1,5,"unchanged","changed"),(5,5,"changed","unchanged"),
                                   (0,0,"unknown","unchanged"),(7,20,"unchanged","unchanged")]:
        res=await call("find_signal_loads",**args,check_at_time_ps=start,
            change_window=dict(start_time_ps=start,end_time_ps=end))
        assert "load_changes" in res, res
        info=res["load_changes"]
        rows={r["target"]:r for r in info["rows"]}
        for name in ("top.w","top.y"):
            assert rows[name]["start_change"]["status"]==status and rows[name]["first_subsequent_change"]["status"]==first, rows[name]
        if first=="changed":
            assert rows["top.y"]["first_subsequent_change"]==dict(status="changed",time_fs=5000,before="0",after="1")
            assert next(r for r in res["load_activity"]["rows"] if r["target"]=="top.w")["status"]=="inactive"
        assert rows["top.missing"]["gap"]=="signal_not_dumped"
        assert info["observed_targets"]==2


@pytest.mark.anyio
async def test_computed_port_actual_costs_a_hop(tmp_path, isolated):
    args = project(tmp_path, """module leaf(input i,output q); assign q=i; endmodule
        module top(input a,output y); leaf u(.i(~a), .q(y)); endmodule""")
    for depth in (1, 2):
        result = await call("find_signal_loads", **args, signal_path="top.a", max_depth=depth)
        assert [(r["load_path"], r["depth"]) for r in result["loads"]] == [
            ("top.u.i", 1), ("top.u.q", 2)][:depth], result


@pytest.mark.anyio
async def test_tristate_partial_overlap(tmp_path, isolated):
    args = project(tmp_path, """module top(input e, output wire [3:0] bus);
        assign bus[3:2]=e ? 2'b01 : 2'bzz;
        assign bus[2:1]=e ? 2'b00 : 2'bzz;
        assign bus[0]=e ? 1'b1 : 1'bz;
        endmodule""")
    wave = vcd(tmp_path, dict(e="1",bus="0x01"), [(10,{})])
    result = await call("explain_signal_driver", **args, signal_path="top.bus", check_at_time_ps=4,
                        wave_path=wave, output_format="full")
    evidence = result["runtime_check"]["writer_evidence"]
    assert evidence["opposing_value_bits"] == [2]
    assert evidence["observed_x_bits"] == [2]
    assert {tuple(w["bits"]) for w in evidence["writers"]} == {(3,2),(2,1),(0,)}


@pytest.mark.anyio
async def test_generate_case_and_runtime_if_index(tmp_path, isolated):
    args = project(tmp_path, """module top #(parameter MODE=2)(input [1:0] sel,input idx,a,b,output logic y,output wire z);
        case (MODE) 2: assign z=y; default: assign z=b; endcase
        always_comb if(sel[idx]) y=a; else y=b;
        endmodule""")
    wave = vcd(tmp_path, dict(sel="10",idx="0",a="0",b="1",y="1",z="1"), [(10,{})])
    result = await call("explain_signal_driver", **args, signal_path="top.y", wave_path=wave,
                        check_at_time_ps=4, output_format="full")
    check = result["runtime_check"]
    assert check["status"]=="consistent" and {r["signal"] for r in check["dependencies"] if r["role"]=="data"}=={"top.b"}, check
    args = dict(source_graph_path=result["backend_status"]["source_graph"]["source_graph_path"])
    result = await call("find_signal_loads", **args, signal_path="top.y")
    assert [r["load_path"] for r in result["loads"]] == ["top.z"]


@pytest.mark.anyio
async def test_include_candidates_and_missing_module(tmp_path, isolated, monkeypatch):
    rtl = '`include "settings.svh"\nmodule top(input a,output y); missing_ip u(a); assign y=a; endmodule'
    args = project(tmp_path, rtl)
    from pathlib import Path
    log = Path(args["compile_log"])
    sv = tmp_path / "top.sv"
    a, b = tmp_path/"version_a", tmp_path/"version_b"
    for folder in (a,b):
        folder.mkdir()
        (folder/"settings.svh").write_text("\n")
    filelist = tmp_path/"design.f"
    filelist.write_text(f"+incdir+{a}+{b}\n{sv}\n")
    log.write_text(log.read_text().replace(f"vcs -sverilog {sv}", f"vcs -sverilog -f {filelist}"))
    original = filelist.read_bytes()
    prep = await call("prepare_design_context", **args)
    evidence = prep["dependency_evidence"]
    item = evidence["includes"][0]
    assert item["name"]=="settings.svh" and item["recorded_includes"]==[]
    assert set(item["location_candidates"])=={str(a/"settings.svh"),str(b/"settings.svh")}
    assert evidence["compilation_unit_sample"]==[str(sv)]
    result = await call("find_signal_loads", **args, signal_path="top.a")
    graph=result["backend_status"]["source_graph"]
    assert any(row["kind"]=="module" and "missing_ip" in row["diagnostic"] for row in graph["missing_dependencies"])
    assert filelist.read_bytes()==original


@pytest.mark.anyio
async def test_unmodeled_aggregate_copy_does_not_prove_disconnection(tmp_path, isolated):
    args = project(tmp_path, """module top(input a, output y);
        wire m[2:3], n[2:3]; assign m[2]=a; assign n=m; assign y=n[2]; endmodule""")
    result = await call("trace_signal_path", **args, from_signal="top.a", to_signal="top.y", expand_assigns=True)
    assert result["backend_status"]["actual_backend"] == "source_graph"
    assert not result["claim_semantics"]["negative_claim_allowed"]


@pytest.mark.anyio
async def test_verified_environment_in_dependency_receipt(tmp_path, isolated, monkeypatch):
    import os
    rtl = tmp_path / "rtl"
    rtl.mkdir()
    leaf, top = rtl / "leaf.sv", rtl / "top.sv"
    leaf.write_text("module leaf(input a,output q); assign q=a; endmodule")
    top.write_text("module top(input a,output y); leaf u(a,y); endmodule")
    nested, outer = tmp_path / "nested.f", tmp_path / "outer.f"
    nested.write_text("$TW_RTL/leaf.sv\n$TW_RTL/top.sv\n")
    outer.write_text(f"-f {nested}\n")
    log = tmp_path / "compile.log"
    log.write_text(f"Chronologic VCS simulator\nCommand: vcs -f {outer} -top top\n"
                   f"Parsing design file '{leaf}'\nParsing design file '{top}'\n")
    original = [path.read_bytes() for path in (outer, nested)]
    stale = str(tmp_path / "older_version")
    monkeypatch.setenv("TW_RTL", stale)
    prep = await call("prepare_design_context", compile_log=str(log), backend_preference="source")
    evidence = prep["dependency_evidence"]
    assert evidence["verified_environment"]["TW_RTL"] == str(rtl)
    assert evidence["compilation_unit_sample"] == [str(leaf), str(top)]
    assert original == [path.read_bytes() for path in (outer, nested)]
    assert os.environ["TW_RTL"] == stale


@pytest.mark.anyio
async def test_window_read_budget_retains_only_observed_prefix(tmp_path, isolated, monkeypatch):
    from src import load_changes
    monkeypatch.setattr(load_changes, "MAX_EVENTS", 2)
    args = project(tmp_path, "module top(input a,output x,y); assign x=a; assign y=a; endmodule")
    wave = vcd(tmp_path, {"x": "0", "y": "0"}, [(10, {"x": "1", "y": "1"}), (15, {})])
    res = await call("find_signal_loads", **args, signal_path="top.a", wave_path=wave,
                     change_window=dict(start_time_ps=5, end_time_ps=10, targets=["top.y", "top.x"]))
    changes = res["load_changes"]
    assert changes["total_targets"] == 2 and changes["gaps"] == ["change_window_read_limit"]
    assert changes["rows"][0]["first_subsequent_change"]["time_fs"] == 10000
    assert changes["rows"][1]["first_subsequent_change"]["status"] == "unknown"


@pytest.mark.anyio
async def test_wave_deadline_and_client_cancellation(tmp_path):
    import asyncio
    from types import SimpleNamespace
    from src import load_changes
    wave = vcd(tmp_path, {"x": "0"}, [(10, {})])
    ready = asyncio.Event()

    async def waiting_for_wave_lock(*unused):
        ready.set()
        await asyncio.Event().wait()

    services = SimpleNamespace(_resolve_time=int, _run_in_wave_request=waiting_for_wave_lock)
    backend = SimpleNamespace(name="source_graph")
    args = dict(wave_path=wave, change_window=dict(start_time_ps=2, end_time_ps=10))
    result = {"loads": [dict(load_path="top.x", target_bits=[0])]}
    await load_changes.attach(services, result, backend, {**args, "timeout_sec": 0.02})
    assert result["load_changes"]["gaps"] == ["change_window_timeout"]
    assert result["load_changes"]["observed_targets"] == 0
    ready.clear()
    task = asyncio.create_task(load_changes.attach(services, result, backend, args))
    await ready.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.anyio
async def test_native_direct_facts_remain_usable_for_deeper_request(monkeypatch):
    from types import SimpleNamespace
    import server

    def direct(**kwargs):
        assert kwargs["max_depth"] == 1
        return dict(backend="verdi_npi", completeness="exact", stopped_at=None,
                    loads=[dict(load_path="top.q", kind="module_input", backend="verdi_npi")],
                    enumeration=dict(returned_count=1, output_limit=256, output_truncated=False,
                                     incomplete_reasons=[], search_exhaustive=True))

    async def immediate(backend, query):
        return query()

    monkeypatch.setattr(server, "_call_connectivity_backend", immediate)
    result = await server._call_public_connectivity_operation(SimpleNamespace(name="verdi_npi", find_loads=direct),
            operation="loads", args=dict(signal_path="top.a", compile_log="", max_depth=3), simulator="vcs")
    assert server._npi_result_usable(result, "loads", kdb_status={"load_quality": "clean"})
    assert result["enumeration"]["incomplete_reasons"] == ["backend_direct_only"]
    assert not result["enumeration"]["search_exhaustive"]


@pytest.mark.anyio
async def test_distinct_limit_and_query_identity(tmp_path, isolated):
    args = project(tmp_path, "module top(input a, output b,c,d); assign b=a; assign c=a; assign d=b; endmodule")
    args.update(signal_path="top.a", max_depth="all")
    full = await call("find_signal_loads", **args, output_format="full")
    compact = expand_compact_result(await call("find_signal_loads", **args, output_format="compact"))
    assert full["loads"] == compact["loads"]
    assert full["enumeration"] == compact["enumeration"]
    prefix = await call("find_signal_loads", **args, target_limit=2, output_format="full")
    assert prefix["enumeration"]["distinct_target_count"] == 2
    assert not prefix["enumeration"]["search_exhaustive"]
    assert "target_limit" in prefix["enumeration"]["incomplete_reasons"]
    before, after = (r["backend_status"]["source_graph"] for r in (full, prefix))
    assert before["artifact_id"] == after["artifact_id"]
    assert before["query_fingerprint_sha256"] != after["query_fingerprint_sha256"]


def test_resumed_recording_separates_start_and_subsequent_coverage():
    from types import SimpleNamespace
    from src.event_pages import Event, EventPage, RecordingGap
    from src.load_changes import _observe

    page = EventPage(
        events=(Event(10000, 10, "0", "initial_state"), Event(13000, 13, "1")),
        recording_gaps=(RecordingGap(8000, 10000, "dump_inactive"),), complete=True)
    reader = SimpleNamespace(read_page=lambda: page, end_fs=20000)
    row = {key: {"status": "pending"} for key in ("start_change", "first_subsequent_change")}
    _observe(reader, SimpleNamespace(declared_bits=(0,), bits=(0,)), 10000, 20000, row, lambda _: None)
    assert row["start_change"]["status"] == "unknown"
    assert row["first_subsequent_change"] == dict(status="changed", time_fs=13000, before="0", after="1")


@pytest.mark.anyio
async def test_missing_header_and_package_name_same_run_evidence(tmp_path, isolated):
    args = project(tmp_path, '`include "missing.svh"\nmodule top(input a, output y,z);'
                             ' assign y=a; assign z=missing_pkg::FLAG; endmodule')
    prepared = await call("prepare_design_context", **args)
    include = prepared["dependency_evidence"]["includes"][0]
    assert include["name"] == "missing.svh" and include["status"] == "missing"
    result = await call("find_signal_loads", **args, signal_path="top.a")
    rows = result["backend_status"]["source_graph"]["missing_dependencies"]
    assert any(r["kind"] == "include" and "missing.svh" in r["diagnostic"] and r["needed"] for r in rows)
    assert any(r["kind"] == "package" and "missing_pkg" in r["diagnostic"] and r["line"] == 2 for r in rows)


@pytest.mark.anyio
async def test_inexact_intermediate_bits_remain_partial(tmp_path, isolated):
    args = project(tmp_path, """module top(input [1:0] a,b,output [1:0] w,output y);
        assign w=a+b; assign y=w[1]; endmodule""")
    result = await call("find_signal_loads", **args, signal_path="top.a[0]", max_depth=2,
                        output_format="full")
    assert result["backend_status"]["actual_backend"] == "source_graph"
    row = next(load for load in result["loads"] if load["load_path"] == "top.y")
    assert row["depth"] == 2 and not row["exact_target_bits"]
    assert row["confidence"] == "partial"
    assert not result["enumeration"]["search_exhaustive"]
    assert not result["claim_semantics"]["negative_claim_allowed"]


def test_native_target_limit_with_shared_scope_and_multioutput_pin():
    from src.connectivity_backend import limit_direct_load_targets

    rows = [
        {"load_path": "tb", "_activity_candidates": [{"target": "tb.y"}]},
        {"load_path": "tb", "_activity_candidates": [
            {"target": "tb.y"}, {"gap": "consumer_assignment_unresolved"},
            {"target": "tb.z"}, {"target": "tb.w"}]},
    ]
    count, limited, unresolved = limit_direct_load_targets(rows, native=True, limit=2)
    assert (count, limited, unresolved) == (2, True, True)
    assert rows[1]["_activity_candidates"] == [
        {"target": "tb.y"}, {"gap": "consumer_assignment_unresolved"}, {"target": "tb.z"}]
