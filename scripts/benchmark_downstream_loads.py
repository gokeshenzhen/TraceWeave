"""Run the public load query on 100 direct consumers with a 1 ps VCD."""
import asyncio
import json
import os
from pathlib import Path
import statistics
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server


def resident_kib():
    return int(next(line.split()[1] for line in Path("/proc/self/status").read_text().splitlines()
                    if line.startswith("VmRSS:")))


async def benchmark(root):
    os.environ.update(TRACEWEAVE_CACHE_DIR=str(root / "cache"), TRACEWEAVE_AUTO_KDB="0")
    source, log, wave = (root / name for name in ("design.sv", "compile.log", "trace.vcd"))
    names = [f"w{i}" for i in range(100)]
    source.write_text("module top(input a,output wire [99:0] y);\n" +
                      "".join(f"wire {name}; assign {name}=a; assign y[{i}]={name};\n"
                              for i, name in enumerate(names)) + "endmodule\n")
    log.write_text(f"Chronologic VCS simulator\nCommand: vcs -sverilog {source} -top top\n"
                   f"Parsing design file '{source}'\nTop Level Modules:\n       top\n")
    wave.write_text("$timescale 1ps $end\n$scope module top $end\n" +
                    "".join(f"$var wire 1 s{i} {name} $end\n" for i, name in enumerate(names)) +
                    "$upscope $end\n$enddefinitions $end\n#0\n" +
                    "".join(f"0s{i}\n" for i in range(100)) + "#108\n" +
                    "".join(f"1s{i}\n" for i in range(100)) + "#200\n")
    base = dict(signal_path="top.a", compile_log=str(log), backend_preference="source", output_format="full")
    window = dict(wave_path=str(wave), change_window=dict(start_time_ps=100, end_time_ps=108))
    print(json.dumps({"server_initial_rss_kib": resident_kib()}))
    for label, options, repeats in (
        ("static_cold", {}, 1), ("static_warm", {}, 5), ("all_warm", {"max_depth": "all"}, 5),
        ("window_cold_parser", window, 1), ("window_warm", window, 5),
        ("limit_30_window_warm", {**window, "target_limit": 30}, 5),
    ):
        elapsed = []
        for _ in range(repeats):
            started = time.perf_counter()
            response = await server.call_tool("find_signal_loads", {**base, **options})
            elapsed.append((time.perf_counter() - started) * 1000)
            result = json.loads(response[0].text)
            assert result["backend_status"]["actual_backend"] == "source_graph", result
        counts = result["enumeration"]
        change = result.get("load_changes") or {}
        if window.keys() <= options.keys():
            assert change["observed_targets"] == min(32, counts["distinct_target_count"])
            assert all(row["first_subsequent_change"].get("time_fs") == 108000 for row in change["rows"])
        print(json.dumps(dict(case=label, repeats=repeats, median_ms=round(statistics.median(elapsed), 2),
                              server_rss_kib=resident_kib(), distinct=counts["distinct_target_count"],
                              returned=counts["returned_count"], exhaustive=counts["search_exhaustive"],
                              **{k: change.get(k, 0) for k in
                                 ("observed_targets", "batch_count", "pages_read", "bytes_read", "events_read")})))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(benchmark(Path(directory)))
