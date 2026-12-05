"""Hand-authored physical-time oracles through the public diff and trace tools."""

import copy
import json
from pathlib import Path
import sys

import anyio
import pytest
from mcp import types

import server
from src import divergence_batch
from src.vcd_parser import VCDParser


def call(tool, **kwargs):
    async def request():
        req = types.CallToolRequest(
            params=types.CallToolRequestParams(name=tool, arguments=kwargs)
        )
        return (await server.app.request_handlers[types.CallToolRequest](req)).root

    response = anyio.run(request)
    assert not response.isError, response.content
    result = json.loads(response.content[0].text)
    assert "error" not in result, result
    return result


def wave(path, signals, events, end=50, scale="1ps", scope="top"):
    ids = {name: f"d{i}" for i, name in enumerate(signals)}
    lines = [
        f"$timescale {scale} $end",
        f"$scope module {scope} $end",
        *(f"$var wire {w} {ids[name]} {name} $end" for name, w in signals.items()),
        "$upscope $end",
        "$enddefinitions $end",
    ]
    for t, values in events:
        lines.append(f"#{t}")
        for name, v in values.items():
            lines.append(f"b{v} {ids[name]}" if signals[name] > 1 else v + ids[name])
    lines.append(f"#{end}")
    path.write_text("\n".join(lines) + "\n")
    return str(path)


def diff(paths, **args):
    return call("diff_first_divergence", wave_paths=paths, **args)


def test_ordered_missing_reference_and_pair_specific_prefix(tmp_path):
    paths = [
        wave(
            tmp_path / f"{i}.vcd",
            {"req": 1},
            [(90, {"req": "0"}), (100, {"req": "0"})]
            if i == 0
            else [(0, {"req": "0"}), (100, {"req": "1"})]
            if i == 1
            else [(0, {"req": "0"}), (80, {"req": "1"})],
            end=110,
        )
        for i in range(3)
    ]
    r = diff(paths)
    (h,) = r["differences"]
    assert (h["sample_time_fs"], h["groups"], h["excluded"]) == (
        80000,
        {"0": [1], "1": [2]},
        [{"run": 0, "reason": "no_record"}],
    )
    assert (
        not r["next_actions"]
        and h["participating_prefix_proven"]
        and not r["earliest_difference_proven"]
    )
    r = diff(paths[:2])
    assert r["earliest_time_fs"] == 100000 and not r["earliest_difference_proven"]
    swapped = diff(paths[::-1])
    assert swapped["earliest_time_fs"] == 80000 and swapped["differences"][0][
        "groups"
    ] == {"1": [0], "0": [1]}


def test_ties_display_scope_maps_and_short_record(tmp_path, monkeypatch):
    signs = {"req": 1, "ack": 1, "grant": 1}
    zeros = dict.fromkeys(signs, "0")
    paths = [
        wave(
            tmp_path / f"{i}.vcd",
            dict(signs, **({"extra": 1} if i == 0 else {})),
            [(0, zeros)]
            if i < 2
            else [
                (0, zeros),
                (10, {"ack": "1", "req": "1"}),
                (20, {"ack": "0", "req": "0"}),
                (30, {"grant": "1"}),
                (40, {"req": "1"}),
            ],
            end=5 if i == 0 else 50,
            scope=f"tb{i}",
        )
        for i in range(3)
    ]
    args = dict(scopes=["tb0", "tb1", "tb2"])
    r = diff(paths, **args)
    assert r["unpaired_count"] == 1 and r["compared_count"] == 3
    assert [(h["signal"], h["sample_time_fs"]) for h in r["differences"]] == [
        ("ack", 10000),
        ("req", 10000),
        ("grant", 30000),
    ]
    assert r["earliest_signals"] == ["ack", "req"] and r["earliest_count"] == 2
    assert r["differences"][0]["excluded"] == [
        {"run": 0, "reason": "outside_recorded_range"}
    ]
    short = diff(paths[:2], signal_map={"mapped": ["tb0.req", "tb1.ack"]})
    (row,) = short["signal_coverage"]
    assert row["equal_observed"] and row["status"] == "inconclusive"
    assert dict(run=0, reason="outside_recorded_range", from_fs=5001) in row["gaps"]
    cap = diff(paths, max_rows=1, **args)
    assert (
        cap["difference_count"] == 3
        and cap["earliest_count"] == 2
        and cap["display_truncated"]
        and cap["analysis_complete"]
    )
    monkeypatch.setattr(divergence_batch, "MAX_SIGNALS", 2)
    capped = diff(paths, **args)
    assert not capped["analysis_complete"] and all(
        not d["complete"] for d in capped["discovery"]
    )


def test_physical_scale_start_and_four_state(tmp_path):
    def single(n, events, end, scale="1ps"):
        return wave(
            tmp_path / (n + ".vcd"),
            {"d": 1},
            [(t, {"d": v}) for t, v in events],
            end,
            scale,
        )

    a = single("ps", [(0, "0"), (1000, "1")], 2000)
    b = single("ns", [(0, "0"), (1, "1")], 2, "1ns")
    r = diff([a, b])
    assert (
        r["coverage_status"] == "complete"
        and r["signal_coverage"][0]["status"] == "equal"
    )
    a = single("ac", [(0, "x"), (10, "1"), (20, "0")], 40)
    b = single("bc", [(0, "x"), (10, "x"), (20, "1")], 40)
    r = diff([a, b])
    assert r["earliest_time_fs"] == 20000 and not r["earliest_difference_proven"]
    r = diff([a, b], comparison={"value_policy": "four_state"})
    assert r["earliest_time_fs"] == 10000 and r["earliest_difference_proven"]
    r = diff([a, b], start_time_ps="30ps")
    assert r["earliest_time_fs"] == 30000 and r["differences"][0]["at_window_start"]
    c = single("z", [(0, "z")], 40)
    r = diff([a, c], comparison={"value_policy": "four_state"})
    assert r["differences"][0]["groups"] == {"x": [0], "z": [1]}


def design(tmp_path, monkeypatch):
    monkeypatch.setenv("TRACEWEAVE_CONNECTIVITY_ROUTE", "source_graph")
    monkeypatch.setenv("TRACEWEAVE_SOURCE_GRAPH_PYTHON", sys.executable)
    monkeypatch.setenv("TRACEWEAVE_AUTO_KDB", "0")
    src = tmp_path / "top.sv"
    src.write_text(
        "module top(input logic clk,cap,d, output logic q);\n"
        "always_ff @(posedge cap) q <= d;\nendmodule\n"
    )
    log = tmp_path / "compile.log"
    log.write_text(
        f"Chronologic VCS simulator\nCommand: vcs -sverilog {src} -top top\n"
        f"Parsing design file '{src}'\nTop Level Modules:\n       top\n"
    )
    ctx = dict(compile_log=str(log), simulator="vcs")
    call("build_tb_hierarchy", **ctx)
    return ctx


def clock_wave(tmp_path, run, shift=0):
    changes = [
        (0, dict(clk="0", cap="0", d="0", q="0")),
        (10, dict(clk="1")),
        (12, dict(q=str(run))),
        (14, dict(q="0")),
        (15, dict(clk="0", d=str(run))),
        (20, dict(clk="1", cap="1")),
        (25, dict(clk="0", cap="0")),
        (30, dict(q=str(run))),
        (30 + shift, dict(clk="1")),
        (35, dict(clk="0")),
        (40, dict(clk="1")),
    ]
    return wave(
        tmp_path / f"{run}-{shift}.vcd",
        dict.fromkeys(changes[0][1], 1),
        changes,
        50,
        scale="1ns",
    )


@pytest.mark.parametrize("mode,expected", [("event", 12000), ("clock", 30000)])
def test_relay_executes_exact_root_and_keeps_register_history(
    tmp_path, monkeypatch, mode, expected
):
    ctx = design(tmp_path, monkeypatch)
    paths = [clock_wave(tmp_path, r) for r in range(2)]
    args = dict(
        comparison=dict(mode=mode),
        contexts=[ctx, ctx],
        signal_map={"out": ["top.q"] * 2},
    )
    if mode == "clock":
        args["clocks"] = ["top.clk"] * 2
    (action,) = diff(paths, **args)["next_actions"]
    assert action["status"] == "ready"
    observations = []
    from src import divergence_trace

    original = divergence_trace.observe_step

    def observe(step, **kwargs):
        observations.append((kwargs["wave"], kwargs["time"], kwargs["history_start"]))
        return original(step, **kwargs)

    monkeypatch.setattr(divergence_trace, "observe_step", observe)
    r = call(action["tool"], **action["arguments"])
    assert r["comparison"]["first_divergence_time_fs"] == expected * 1000
    root = r["nodes"][0]
    for i, label in enumerate("ab"):
        side = root[label]
        assert (side["signal"], side["value"], side["time_ps"]) == (
            "top.q",
            str(i),
            expected,
        )
        assert (paths[i], expected, 0) in observations
        obs = r["comparison"]["verified_observations"][label]
        assert (obs["signal_path"], obs["value"], obs["sample_time_fs"]) == (
            "top.q",
            str(i),
            expected * 1000,
        )
        if mode == "clock":
            assert (obs["edge"], obs["edge_time_fs"], obs["phase"]) == (
                "posedge",
                30000000,
                "after_same_time_group",
            )
            assert side["observation"]["trigger_time_ps"] == 20000
    if mode == "clock":
        stale = copy.deepcopy(action["arguments"])
        Path(paths[1]).touch()
        rejected = call("trace_divergence", **stale)
        assert (
            not rejected["nodes"]
            and "waveform_identity_mismatch" in rejected["coverage"]["gaps"]
        )
        shifted = clock_wave(tmp_path, 1, shift=1)
        # A fresh observation of the shifted dump still differs at 30ns. Its clock does not rise there.
        from src.divergence_compare import file_identity
        from src.divergence_target import wave_fingerprint

        stale["side_b"]["wave_path"] = shifted
        stale["target"]["b"]["waveform_identity"] = wave_fingerprint(
            file_identity(shifted)
        )
        rejected = call("trace_divergence", **stale)
        assert (
            not rejected["nodes"]
            and dict(
                side="b",
                reason="target_clock_edge_unconfirmed",
                sample_time_fs=30000000,
            )
            in rejected["comparison"]["coverage_gaps"]
        )
        partial = diff(
            [*paths, shifted],
            comparison={"mode": "clock"},
            clocks=["top.clk"] * 3,
            signal_map={"q": ["top.q"] * 3},
        )
        assert partial["differences"][0]["aligned_runs"] == [0, 1]


def test_subps_exact_four_state_recheck_and_same_tick_page(tmp_path, monkeypatch):
    ctx = design(tmp_path, monkeypatch)
    from contextlib import contextmanager

    original = VCDParser._event_pages

    @contextmanager
    def tiny(self, *args, **kwargs):
        kwargs.update(max_events=1)
        with original(self, *args, **kwargs) as reader:
            yield reader

    monkeypatch.setattr(VCDParser, "_event_pages", tiny)
    paths = [
        wave(
            tmp_path / f"{i}.vcd",
            {"q": 1},
            [
                (0, {"q": "1"}),
                (300, {"q": str(i)}),
                (300, {"q": "1"}),
                (302, {"q": "x" if i else "1"}),
                (308, {"q": "1"}),
            ],
            400,
            "100fs",
        )
        for i in range(2)
    ]
    r = diff(paths, contexts=[ctx, ctx], comparison={"value_policy": "four_state"})
    (action,) = r["next_actions"]
    result = call(action["tool"], **action["arguments"])
    assert result["comparison"]["first_divergence_time_fs"] == 30200
    assert result["comparison"]["verified_observations"]["b"]["value"] == "x"
    assert (
        not result["nodes"]
        and "sampling_order_unresolved" in result["coverage"]["gaps"]
    )
    action["arguments"]["target"]["a"]["value"] = "0"
    rejected = call("trace_divergence", **action["arguments"])
    assert (
        "target_value_or_width_mismatch" in rejected["coverage"]["gaps"]
        and not rejected["nodes"]
    )


def test_group_representative_prefers_first_traceable_run(tmp_path, monkeypatch):
    ctx = design(tmp_path, monkeypatch)
    vals = ["00", "00", "00", "01", "01", "10"]
    paths = [
        wave(tmp_path / f"{i}.vcd", {"q": 2}, [(0, {"q": v})])
        for i, v in enumerate(vals)
    ]
    for contexts, expected in [
        ([ctx] * 6, [3, 5]),
        ([ctx, ctx, ctx, None, ctx, ctx], [4, 5]),
    ]:
        r = diff(paths, contexts=contexts)
        assert [a["evidence"]["runs"] for a in r["next_actions"]] == [
            [0, b] for b in expected
        ]
        assert all(a["status"] == "ready" for a in r["next_actions"])
    r = diff(paths, comparison={"mode": "clock"}, clocks=["top.q"] * 6)
    assert not r["differences"] and "clock_width_invalid" in {
        g["reason"] for g in r["signal_coverage"][0]["gaps"]
    }


def test_native_cross_format_batch(tmp_path, require_fsdb_runtime):
    from fst_fixture import write_fst

    fsdb = str(Path(__file__).parent / "fixtures/scale_100fs.fsdb")
    signal = "scale_100fs_tb.addr[31:0]"
    vals = [(0, 0), (1000000, 0xAAAA0000), (1001000, 0xBBBB0000), (1001005, 0xCCCC0000)]
    fst = str(
        write_fst(
            tmp_path / "scale.fst",
            [(t, "addr [31:0]", f"{v:032b}") for t, v in vals],
            scale=-13,
            end=1100000,
            declarations=[("addr [31:0]", 32, "wire", "input", None)],
        )
    )
    vcd = wave(
        tmp_path / "scale.vcd",
        {"addr": 32},
        [(t, {"addr": f"{v:032b}"}) for t, v in vals[:-1]],
        end=1100000,
        scale="100fs",
    )
    r = diff(
        [vcd, fst, fsdb],
        signal_map={"addr": ["top.addr", "top.addr", signal]},
        end_time_ps=109999,
    )
    assert r["earliest_time_fs"] == 100100500 and r["differences"][0]["groups"][
        f"{0xCCCC0000:032b}"
    ] == [1, 2]
    assert r["reading"]["fst_batches"] == 1


def test_dump_activity_excludes_placeholder_and_inactive_predecessor(tmp_path):
    paths = [wave(tmp_path / f"{i}.vcd", {"d": 1}, [(0, {"d": "0"})]) for i in range(2)]
    b = Path(paths[1])
    b.write_text(
        b.read_text().replace(
            "#50", "#5\n$dumpoff\nxd0\n$end\n#10\n$dumpon\n$end\n#20\n1d0\n#50"
        )
    )
    for start in (0, 7, 12):
        r = diff(paths, start_time_ps=start, comparison={"value_policy": "four_state"})
        assert r["earliest_time_fs"] == 20000 and not r["earliest_difference_proven"]
        assert "unrecorded_after_dump_resume" in {
            g["reason"] for g in r["signal_coverage"][0]["gaps"]
        }


def test_negedge_width_mismatch_and_partial_page_preserve_other_runs(
    tmp_path, monkeypatch
):
    paths = [
        wave(
            tmp_path / f"{i}.vcd",
            {"clk": 1, "q": 1 if i < 3 else 2},
            [
                (0, {"clk": "0", "q": "0"}),
                (1, {"clk": "1"}),
                (2, {"q": str(i % 2)}),
                (3, {"clk": "0"}),
            ],
        )
        for i in range(4)
    ]
    mapped = {"q": ["top.q"] * 4}
    r = diff(
        paths,
        clocks=["top.clk"] * 4,
        comparison={"mode": "clock", "edge": "negedge"},
        signal_map=mapped,
    )
    assert r["earliest_time_fs"] == 3000 and r["differences"][0]["groups"] == {
        "0": [0, 2],
        "1": [1],
    }
    assert {"run": 3, "reason": "no_comparable_width"} in r["differences"][0][
        "excluded"
    ]
    from src.event_pages import EventPage, VcdEventReader

    original = VcdEventReader.read_page

    def truncate(reader):
        if reader.parser.file_path == paths[0]:
            return EventPage((), next_time=0, truncated=True)
        return original(reader)

    monkeypatch.setattr(VcdEventReader, "read_page", truncate)
    r = diff(paths, signal_map=mapped)
    assert r["earliest_time_fs"] == 2000 and not r["analysis_complete"]
    assert {"run": 0, "reason": "transition_data_truncated"} in r["differences"][0][
        "excluded"
    ]
    assert not r["next_actions"]


def test_fst_activity_and_batch_sharing(tmp_path):
    from fst_analysis_fixture import write_pair

    fst, vcd = write_pair(
        tmp_path,
        [(n, 1, "wire", "input", None) for n in ("a", "b")],
        [(0, "a", "0"), (0, "b", "0"), (30, "a", "1"), (30, "b", "1")],
        activity=[(10, 0), (20, 1)],
    )
    r = diff([str(fst), str(vcd)], comparison={"value_policy": "four_state"})
    assert r["reading"]["fst_batches"] == 1 and r["difference_count"] == 0
    assert r["coverage_status"] == "partial" and all(
        "dump_inactive" in {g["reason"] for g in row["gaps"]}
        for row in r["signal_coverage"]
    )


def test_prepared_action_compact_and_mixed_argument_diagnostic(tmp_path, monkeypatch):
    ctx = design(tmp_path, monkeypatch)
    handle = call("prepare_design_context", **ctx, backend_preference="source")[
        "design_handle"
    ]
    paths = [clock_wave(tmp_path, r) for r in range(2)]
    compact = diff(
        paths,
        signal_map={"signal": ["top.q"] * 2},
        contexts=[{"design_handle": handle}] * 2,
        output_format="compact",
    )
    (action,) = compact["result"]["next_actions"]
    assert (
        action["status"] == "ready"
        and action["arguments"]["side_a"]["design_handle"] == handle
    )
    result = call(action["tool"], **action["arguments"])
    assert result["nodes"][0]["b"]["time_ps"] == 12000

    async def mixed():
        req = types.CallToolRequest(
            params=types.CallToolRequestParams(
                name="diff_first_divergence",
                arguments={"wave_paths": paths, "signal_a": "top.q"},
            )
        )
        return (await server.app.request_handlers[types.CallToolRequest](req)).root

    rejected = anyio.run(mixed)
    assert rejected.isError and "mutually exclusive" in rejected.content[0].text
