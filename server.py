#!/usr/bin/env python3
"""
TraceWeave MCP Server
For MCP-compatible debug clients such as Codex and Claude Code.

This server provides waveform-debug workflow tools, including:
- path discovery and session/workflow gating
- compile/sim log parsing and failure normalization
- testbench hierarchy and source/driver correlation
- VCD/FSDB waveform queries and signal search
- failure recommendation, structural risk scanning, and X/Z trace
"""

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
import hashlib
import inspect
import json
import re
import shlex
import sys
import os
import threading
import time

import anyio
import anyio.to_thread

# Repo-local execution keeps the historical absolute imports.  In a wheel,
# setuptools maps this module and src/ into traceweave_mcp._runtime; aliases
# preserve those imports without installing generic top-level packages.
if __package__:
    from . import config as _packaged_config
    from . import src as _packaged_src

    sys.modules.setdefault("config", _packaged_config)
    sys.modules.setdefault("src", _packaged_src)
else:
    sys.path.insert(0, os.path.dirname(__file__))

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent
from traceweave_mcp import __version__

from config import (
    AUTO_DOWNGRADE_THRESHOLD,
    CLOCK_DETECT_SAMPLE_PS,
    DEFAULT_DETAIL_LEVEL,
    DEFAULT_EXTRA_TRANSITIONS,
    DEFAULT_LOG_CONTEXT_AFTER,
    DEFAULT_LOG_CONTEXT_BEFORE,
    DEFAULT_MAX_EVENTS_PER_GROUP,
    FIRST_GROUP_CONTEXT_AFTER,
    FIRST_GROUP_CONTEXT_BEFORE,
    FALLBACK_WAVE_WINDOW_PS,
    MAX_CYCLES_PER_QUERY,
    MAX_WAVE_WINDOW_CYCLES,
    SIGNAL_SEARCH_MAX_KEYWORDS,
    STRUCTURAL_SCAN_IN_WORKFLOW,
    VERDI_RC_EXPORT,
    TRANSITIONS_MAX_RETURNED,
    DEFAULT_MAX_GROUPS,
    DEFAULT_WAVE_WINDOW_PS,
    DEFAULT_X_TRACE_MAX_DEPTH,
    get_fsdb_runtime_info,
    get_bounded_bootstrap_config,
    get_compile_source_index_config,
    get_hierarchy_execution_config,
    get_source_graph_execution_config,
)
import src.cancellation as cancellation
import src.operation_metrics as operation_metrics
from src.cancellation import OperationCancelled
from src.clock_edge_cache import discard_clock_edges
from src.log_parser import SimLogParser, diff_failure_events, get_error_context, observe_failure_events
from src.vcd_parser import VCDParser
from src.fsdb_parser import FSDBParser
from src.fst_runtime import FST_BASIC_TOOLS, FST_SUPPORTED_TOOLS, FstError, fst_runtime_info
from src.fsdb_signal_index import FSDBSignalIndex
from src.analyzer import WaveformAnalyzer
from src.compile_log_parser import (
    detect_simulator,
    merge_compile_results,
    parse_compile_log,
)
from src.bounded_hierarchy_bootstrap import build_bounded_connectivity_context
from src.compile_source_runtime import (
    CompileSourceIndexRuntime,
    compile_source_index_key,
)
from src.cursor_store import CursorStore
from src.divergence_context import resolve_context as resolve_divergence_context, driver_action, log_identity
import src.usage_telemetry as usage_telemetry
from src.hierarchy_handles import (
    HandleStore,
    compute_handle,
    compute_snapshot_fingerprint,
)
from src.hierarchy_recovery import (
    BoundedSourceReader, HierarchyRecoveryRuntime, RecoveryBlocked, RecoveryLimits,
)
from src.legacy_context_observations import verify_legacy_source_observations
from src.source_graph_adapter import (
    AdapterStatus,
    build_source_graph_frontier_plan,
    build_source_graph_initial_plan,
    build_source_graph_path_plan,
    build_source_graph_trace_plan,
)
from src.source_graph_backend import (
    SourceGraphConnectivityBackend,
    SourceGraphQueryBlocked,
)
from src.source_graph_contract import (
    QueryOperation,
    compute_source_graph_build_key,
    compute_source_graph_query_key,
)
from src.source_graph_production import get_source_graph_runtime, source_graph_runtime_created
from src.source_graph_runtime import PrepareStatus, source_artifact_fingerprint
from src.source_graph_x_trace import (
    SourceGraphTraceConnectivityBackend,
    SourceGraphTraceFallbackRequired,
    SourceGraphTraceScopeExpansion,
)
from src.timespec import resolve_timespec

# diff_value_distribution is implemented in src.verify_condition but deliberately
# not wired up as an MCP tool until the workflow earns that extra surface area.
from src.verify_condition import (
    diff_first_divergence,
    period,
    inspect_handshake,
    _resolve_signal_path,
)
from src.handshake_suggest import suggest_handshakes, suggest_protocol_bundles
from src.handshake_sweep import sweep_handshake_anomalies, build_sweep_followup_actions, sweep_coverage_gaps
from src.window_verify import verify_window
from src.txn_reconstruct import reconstruct_transactions
from src.tlul import inspect_tlul
from src.waveform_selection import prepare_selections, attach_selections
from src.packed_layout import packed_field_selections
from src.formal_path_discovery import discover_formal_paths
from src.path_discovery import discover_sim_paths
from src.problem_hints import compute_problem_hints, compute_xprop_priority_for_group
from src.waveform_hints import annotate_signal_search_result, is_tool_pseudo_signal
from src.tb_hierarchy_builder import (
    apply_npi_source_overlay,
    build_hierarchy,
    build_slim_payload,
)
from src.verdi_backend import probe_verdi_backend
from src.structural_scanner import ALL_CATEGORIES, scan_structural_risks
from src.structural_scan_runtime import StructuralScanRuntime
from src.structural_native_runtime import StructuralNativeRuntime
from src.design_identity import DesignIdentity, DesignIdentityReader
import src.design_context_runtime as design_context_runtime
from src.design_backend_binding import prepare_backend_binding, ExecutionBindingChanged
from src.kdb_anchor import KdbBindingChanged
from src.compile_input_capture import CaptureAborted, CaptureLimits
from src.structural_semantic_runtime import SemanticScanRuntime, validate_semantic_options
from src.structural_semantics import SEMANTIC_CATEGORIES
from src.x_trace import inspect_upstream_values, trace_x_source
from src.cycle_query import (
    _compute_clock_period_ps,
    _extract_edge_times,
    _read_fsdb_clock_edges,
    annotate_center_transients,
    get_signals_by_cycle,
)
from pydantic import BaseModel, ValidationError
import src.schemas as schemas
from src.evidence_output import serialize_compact_result
from src.mcp_validation import recover_tool_input_errors


# Session state and workflow prerequisite gating.
_session_state: dict[str, dict | None] = {
    "get_sim_paths": None,
    "build_tb_hierarchy": None,
}

_result_cache: dict[str, schemas.SchemaModel | None] = {
    "get_sim_paths": None,
    "build_tb_hierarchy": None,
    "parse_sim_log": None,
    "scan_structural_risks": None,
    "sweep_handshakes": None,
    "recommend_failure_debug_next_steps": None,
}

_result_provenance: dict[str, dict | None] = {
    "get_sim_paths": None,
    "build_tb_hierarchy": None,
    "parse_sim_log": None,
    "scan_structural_risks": None,
    "sweep_handshakes": None,
    "recommend_failure_debug_next_steps": None,
}

# Formal discovery is an independent artifact domain. It never participates in
# simulation prerequisite gating or simulation downstream invalidation.
_formal_session_state: dict | None = None
_formal_result_cache: schemas.FormalPathsResult | None = None
_formal_result_provenance: dict | None = None

# In-process snapshots of parsed log failure events. These preserve the
# baseline across common rerun flows where the simulator overwrites the same
# run.log path before the LLM asks for an explicit diff.
_log_snapshots: dict[str, dict] = {}
_log_snapshot_history: dict[tuple[str, ...], list[str]] = {}

# Holds the full build_tb_hierarchy payload keyed by content-addressed handle.
# The slim LLM-facing payload references this via `hierarchy_handle`; handle
# tools resolve through this store. Lifetime is tied to build_tb_hierarchy's
# cache entry - see _invalidate_downstream / _clear_simulation_result_state.
_handle_store = HandleStore()

# Explicit design handles have their own bounded process lifetime. Discovery
# does not select, clear or silently rebind another caller's design context.
_design_context_store = design_context_runtime.DesignContextStore()

_hierarchy_recovery_runtime = HierarchyRecoveryRuntime()

# Small process-session cache of parsed compile evidence.  It is populated
# before the expensive source scan, so a timed-out/blocked full hierarchy can
# still seed an explicitly requested bounded connectivity bootstrap.
_COMPILE_CONTEXT_CACHE_MAX = 4
_compile_context_cache: dict[str, dict] = {}
_compile_source_index_runtime = CompileSourceIndexRuntime()
_structural_scan_runtime = StructuralScanRuntime()
_structural_native_runtime = StructuralNativeRuntime()
_design_identity_reader = DesignIdentityReader()
_semantic_scan_runtime = SemanticScanRuntime()

# Named time anchors for the auto-debug v2 workflow (decision 5). Lifetime
# is process-scoped — same semantics as _handle_store: no persistence,
# server restart drops every cursor.
_cursor_store = CursorStore()

_DOWNSTREAM_DEPS: dict[str, list[str]] = {
    "get_sim_paths": [
        "parse_sim_log",
        "sweep_handshakes",
        "recommend_failure_debug_next_steps",
    ],
    "build_tb_hierarchy": ["recommend_failure_debug_next_steps"],
    "parse_sim_log": ["recommend_failure_debug_next_steps"],
    "scan_structural_risks": ["recommend_failure_debug_next_steps"],
}

_PREREQUISITES: dict[str, list[str]] = {
    "parse_sim_log": ["get_sim_paths"],
    "diff_sim_failure_results": ["get_sim_paths"],
    "get_error_context": ["get_sim_paths"],
    "recommend_failure_debug_next_steps": ["get_sim_paths"],
    "analyze_failures": ["get_sim_paths"],
    "analyze_failure_event": ["get_sim_paths"],
    "explain_signal_driver": ["build_tb_hierarchy"],
    "find_signal_loads": ["build_tb_hierarchy"],
    "trace_signal_path": ["build_tb_hierarchy"],
    "trace_x_source": ["build_tb_hierarchy"],
    "get_tb_subtree": ["build_tb_hierarchy"],
    "lookup_tb_files": ["build_tb_hierarchy"],
    "find_tb_instance": ["build_tb_hierarchy"],
    "get_tb_file_detail": ["build_tb_hierarchy"],
    "get_tb_class_hierarchy": ["build_tb_hierarchy"],
    "dump_tb_section": ["build_tb_hierarchy"],
}

_HANDLE_TOOL_NAMES = {
    "get_tb_subtree",
    "lookup_tb_files",
    "find_tb_instance",
    "get_tb_file_detail",
    "get_tb_class_hierarchy",
    "dump_tb_section",
}

_BOUNDED_BOOTSTRAP_TOOLS = {
    "explain_signal_driver",
    "find_signal_loads",
}

_PREREQUISITE_REASONS: dict[str, str] = {
    "get_sim_paths": (
        "get_sim_paths must be called first to discover simulator type, "
        "file paths, and FSDB runtime status."
    ),
    "build_tb_hierarchy": (
        "This legacy handle requires an explicit build_tb_hierarchy view. "
        "Independent design_handle queries use prepare_design_context."
    ),
}


def _restore_get_sim_paths_state_from_cache() -> bool:
    if _session_state["get_sim_paths"] is not None:
        return True
    sim_result = _result_cache.get("get_sim_paths")
    if sim_result is None:
        return False
    provenance = _result_provenance.get("get_sim_paths") or _build_result_provenance(
        "get_sim_paths", {}, sim_result
    )
    if provenance is None:
        return False
    _session_state["get_sim_paths"] = {
        "verif_root": provenance.get("verif_root"),
        "case_dir": provenance.get("case_dir"),
        "simulator": provenance.get("simulator"),
        "compile_log": provenance.get("compile_log"),
    }
    return True


def _handle_resolves_for_current_process(args: dict) -> bool:
    handle = args.get("handle") or ""
    return bool(handle and _handle_store.resolve(handle) is not None)


def _restore_build_tb_hierarchy_state_from_cache(tool_name: str, args: dict) -> bool:
    if _session_state["build_tb_hierarchy"] is not None:
        return True

    if tool_name in _HANDLE_TOOL_NAMES and _handle_resolves_for_current_process(args):
        full = _handle_store.resolve(args.get("handle") or "") or {}
        provenance = _result_provenance.get("build_tb_hierarchy") or {}
        project = full.get("project") if isinstance(full, dict) else {}
        _session_state["build_tb_hierarchy"] = {
            "compile_log": provenance.get("compile_log"),
            "simulator": provenance.get("simulator")
            or (project or {}).get("simulator")
            or "auto",
        }
        return True

    hierarchy_result = _result_cache.get("build_tb_hierarchy")
    provenance = _result_provenance.get("build_tb_hierarchy")
    if hierarchy_result is None or provenance is None:
        return False

    requested_compile_log = args.get("compile_log")
    if requested_compile_log and not _same_realpath(
        provenance.get("compile_log"), requested_compile_log
    ):
        return False

    requested_simulator = args.get("simulator")
    provenance_simulator = provenance.get("simulator")
    if (
        requested_simulator
        and requested_simulator != "auto"
        and provenance_simulator not in {None, "auto", requested_simulator}
    ):
        return False

    _session_state["build_tb_hierarchy"] = {
        "compile_log": provenance.get("compile_log"),
        "simulator": provenance_simulator
        or hierarchy_result.project.get("simulator")
        or "auto",
    }
    return True


def _restore_prerequisite_state_from_cache(
    step: str, tool_name: str, args: dict
) -> bool:
    if step == "get_sim_paths":
        return _restore_get_sim_paths_state_from_cache()
    if step == "build_tb_hierarchy":
        return _restore_build_tb_hierarchy_state_from_cache(tool_name, args)
    return False


def _check_prerequisites(tool_name: str, args: dict | None = None) -> dict | None:
    prereqs = _PREREQUISITES.get(tool_name)
    if not prereqs:
        return None
    args = args or {}
    for step in prereqs:
        if (
            step == "build_tb_hierarchy"
            and tool_name in _BOUNDED_BOOTSTRAP_TOOLS
            and args.get("allow_bounded_bootstrap") is True
        ):
            continue
        if _session_state[step] is None and not _restore_prerequisite_state_from_cache(
            step, tool_name, args
        ):
            if step == "build_tb_hierarchy" and tool_name not in _HANDLE_TOOL_NAMES:
                return schemas.PrerequisiteBlockResult(
                    ok=False, error_code="missing_prerequisite", missing_step="compile_metadata",
                    required_before=tool_name,
                    reason="Provide compile_log, or kdb_path with top_hint, for native-first querying. An explicit design_handle retains strict source identity.",
                    suggested_call={"tool": "get_sim_paths", "arguments": {}})
            block = {
                "ok": False,
                "error_code": "missing_prerequisite",
                "missing_step": step,
                "required_before": tool_name,
                "reason": _PREREQUISITE_REASONS[step],
                "suggested_call": _build_suggested_call(step),
            }
            return schemas.PrerequisiteBlockResult.model_validate(block)
    return None


def _build_suggested_call(
    step: str, *, sim_paths: schemas.SimPathsResult | None = None,
) -> dict:
    if step == "get_sim_paths":
        return {"tool": "get_sim_paths", "arguments": {}}
    if step in {"build_tb_hierarchy", "prepare_design_context"}:
        sim_state = _session_state.get("get_sim_paths") or _result_provenance.get("get_sim_paths")
        if sim_state and sim_state.get("compile_log"):
            args: dict = {"compile_log": sim_state["compile_log"]}
            if sim_state.get("simulator"):
                args["simulator"] = sim_state["simulator"]
            return {"tool": step, "arguments": args}
        return {"tool": step, "arguments": {}}
    if step == "parse_sim_log":
        sim_result = sim_paths if sim_paths is not None else _result_cache.get("get_sim_paths")
        if sim_result and sim_result.sim_logs:
            return {
                "tool": "parse_sim_log",
                "arguments": {
                    "log_path": sim_result.sim_logs[0].path,
                    "simulator": sim_result.simulator or "auto",
                },
            }
        return {"tool": "parse_sim_log", "arguments": {}}
    if step == "recommend_failure_debug_next_steps":
        args: dict = {}
        sim_result = _result_cache.get("get_sim_paths")
        if sim_result:
            if sim_result.sim_logs:
                args["log_path"] = sim_result.sim_logs[0].path
            if sim_result.wave_files:
                args["wave_path"] = sim_result.wave_files[0].path
            if sim_result.simulator:
                args["simulator"] = sim_result.simulator
        sim_state = _session_state.get("get_sim_paths") or _result_provenance.get("get_sim_paths") or {}
        if sim_state.get("compile_log"):
            args["compile_log"] = sim_state["compile_log"]
        return {"tool": "recommend_failure_debug_next_steps", "arguments": args}
    if step == "sweep_handshakes":
        args: dict = {}
        sim_result = _result_cache.get("get_sim_paths")
        if sim_result and sim_result.wave_files:
            args["wave_path"] = sim_result.wave_files[0].path
        return {"tool": "sweep_handshakes", "arguments": args}
    return {"tool": step, "arguments": {}}


def _invalidate_downstream(from_tool: str):
    for downstream in _DOWNSTREAM_DEPS.get(from_tool, []):
        if downstream in _session_state:
            _session_state[downstream] = None
        if downstream in _result_cache:
            _result_cache[downstream] = None
        if downstream in _result_provenance:
            _result_provenance[downstream] = None
        if downstream == "build_tb_hierarchy":
            _handle_store.invalidate()


def _invalidate_hierarchy_state() -> None:
    """Drop only the full-hierarchy lifecycle state and registered handles."""

    _session_state["build_tb_hierarchy"] = None
    _result_cache["build_tb_hierarchy"] = None
    _result_provenance["build_tb_hierarchy"] = None
    _handle_store.invalidate()


def _clear_simulation_result_state():
    for key in _result_cache:
        _result_cache[key] = None
    for key in _result_provenance:
        _result_provenance[key] = None
    _log_snapshots.clear()
    _log_snapshot_history.clear()
    _handle_store.invalidate()
    _compile_context_cache.clear()
    _cursor_store.clear()


def _clear_formal_result_state() -> None:
    global _formal_session_state, _formal_result_cache, _formal_result_provenance

    _formal_session_state = None
    _formal_result_cache = None
    _formal_result_provenance = None


def _session_identity(sim_result: schemas.SimPathsResult | dict | None) -> tuple | None:
    if sim_result is None:
        return None
    if isinstance(sim_result, schemas.SimPathsResult):
        verif_root = sim_result.verif_root
        case_name = sim_result.case_name
        case_dir = sim_result.case_dir
        simulator = sim_result.simulator
        compile_logs = [entry.model_dump() for entry in sim_result.compile_logs]
    else:
        verif_root = sim_result.get("verif_root")
        case_name = sim_result.get("case_name")
        case_dir = sim_result.get("case_dir")
        simulator = sim_result.get("simulator")
        compile_logs = list(sim_result.get("compile_logs", []))

    compile_signatures = tuple(
        (
            os.path.realpath(entry.get("path", "")) if entry.get("path") else None,
            entry.get("phase"),
            entry.get("size"),
            entry.get("mtime"),
        )
        for entry in compile_logs
        if isinstance(entry, dict)
    )
    return (
        os.path.realpath(verif_root) if verif_root else None,
        case_name,
        os.path.realpath(case_dir) if case_dir else None,
        simulator,
        compile_signatures,
    )


def _hierarchy_snapshot_is_current() -> bool:
    """Prove that the cached hierarchy still names the same ordered log set."""

    for source in (
        _session_state.get("build_tb_hierarchy"),
        _result_provenance.get("build_tb_hierarchy"),
    ):
        if not isinstance(source, dict):
            continue
        compile_log = source.get("compile_log")
        simulator = source.get("simulator")
        stored_snapshot = source.get("hierarchy_snapshot_sha256")
        supplements = source.get("supplementary_compile_logs") or ()
        if (
            not isinstance(compile_log, str)
            or not compile_log
            or not isinstance(simulator, str)
            or not simulator
            or not isinstance(stored_snapshot, str)
            or not re.fullmatch(r"[0-9a-f]{64}", stored_snapshot)
            or not isinstance(supplements, (list, tuple))
            or any(not isinstance(path, str) or not path for path in supplements)
        ):
            continue
        current_snapshot = compute_snapshot_fingerprint(
            compile_log,
            simulator,
            supplementary_compile_logs=supplements,
        )
        if current_snapshot != stored_snapshot:
            continue
        handle = source.get("hierarchy_handle")
        if not isinstance(handle, str) or not handle:
            handle = compute_handle(
                compile_log,
                simulator,
                supplementary_compile_logs=supplements,
            )
        full = _handle_store.resolve(handle)
        if full is not None:
            full_snapshot = full.get("_hierarchy_snapshot_sha256")
            if (
                isinstance(full_snapshot, str)
                and re.fullmatch(r"[0-9a-f]{64}", full_snapshot)
                and full_snapshot != current_snapshot
            ):
                continue
        return True
    return False


def _safe_probe_backend(compile_log: str, simulator: str) -> dict:
    """Probe Verdi backend status, tolerating missing/unparseable logs.

    Connectivity tools may be invoked with mocked compile_log paths
    (the underlying backend uses a monkey-patched parse_compile_log).
    The dispatch-level probe must not raise on the real path being
    absent — degrade to a Static-only status.
    """
    try:
        compile_result = parse_compile_log(compile_log, simulator)
        return probe_verdi_backend(compile_result, compile_log_path=compile_log)
    except Exception:
        return {
            "simulator": simulator if simulator in ("vcs", "xcelium", "verilator") else "unknown",
            "backend": "static",
            "parser_match": "approximate",
            "kdb_path": None,
            "kdb_flow": "none",
            "kdb_hint": None,
        }


_NPI_SKIPPED_BY_POLICY = "npi_skipped_by_policy"


def _resolve_session_simulator(args: dict) -> str:
    if args.get("_native_query") is not None:
        return args["_native_query"].context.simulator
    explicit = args.get("simulator")
    if explicit and explicit != "auto":
        return explicit
    sim_result = _result_cache.get("get_sim_paths")
    if sim_result is not None and getattr(sim_result, "simulator", None):
        return sim_result.simulator
    requested_compile_log = args.get("compile_log")
    hierarchy_provenance = _result_provenance.get("build_tb_hierarchy")
    if (
        hierarchy_provenance
        and hierarchy_provenance.get("simulator")
        and _same_realpath(
            hierarchy_provenance.get("compile_log"), requested_compile_log
        )
    ):
        return hierarchy_provenance["simulator"]
    hierarchy_result = _result_cache.get("build_tb_hierarchy")
    if (
        hierarchy_result is not None
        and hierarchy_result.project.get("simulator")
        and hierarchy_provenance is not None
        and _same_realpath(
            hierarchy_provenance.get("compile_log"), requested_compile_log
        )
    ):
        return hierarchy_result.project["simulator"]
    return "auto"


def _validated_supplementary_compile_logs(args: dict) -> list[str]:
    raw_supplements = args.get("supplementary_compile_logs") or []
    if (
        not isinstance(raw_supplements, list)
        or len(raw_supplements) > 16
        or any(
            not isinstance(path, str) or not path.strip()
            for path in raw_supplements
        )
    ):
        raise ValueError("supplementary_compile_logs must contain 0..16 paths")
    return [path.strip() for path in raw_supplements]


def _parse_merged_compile_context(
    *,
    compile_log: str,
    simulator: str,
    supplementary_compile_logs: list[str],
) -> tuple[dict, str]:
    """Parse primary/supplementary evidence without scanning source bodies."""

    primary_result = parse_compile_log(compile_log, simulator)
    context_simulator = str(primary_result.get("simulator") or simulator or "auto")
    if not supplementary_compile_logs:
        return primary_result, context_simulator
    supplementary_results = []
    for path in supplementary_compile_logs:
        cancellation.check_cancelled()
        detected = detect_simulator(path)
        parse_simulator = (
            detected if detected in {"vcs", "xcelium", "verilator"} else context_simulator
        )
        supplementary_results.append(parse_compile_log(path, parse_simulator))
    return (
        merge_compile_results(
            primary_result,
            supplementary_results,
            primary_log=compile_log,
            supplementary_logs=supplementary_compile_logs,
        ),
        context_simulator,
    )


def _cache_compile_context(
    *,
    compile_log: str,
    simulator: str,
    supplementary_compile_logs: list[str],
    snapshot_sha256: str,
    compile_result: dict,
) -> None:
    _compile_context_cache[snapshot_sha256] = {
        "compile_log": os.path.realpath(compile_log),
        "simulator": simulator,
        "supplementary_compile_logs": [
            os.path.realpath(path) for path in supplementary_compile_logs
        ],
        "snapshot_sha256": snapshot_sha256,
        "compile_result": compile_result,
    }
    while len(_compile_context_cache) > _COMPILE_CONTEXT_CACHE_MAX:
        _compile_context_cache.pop(next(iter(_compile_context_cache)))


def _resolve_cached_compile_context(
    *,
    compile_log: str,
    simulator: str,
    supplementary_compile_logs: list[str],
) -> dict | None:
    primary = os.path.realpath(compile_log)
    supplements = [os.path.realpath(path) for path in supplementary_compile_logs]
    # Newest wins when the caller omits supplements after a prior full-build
    # attempt established their exact identity.
    for record in reversed(tuple(_compile_context_cache.values())):
        if record.get("compile_log") != primary:
            continue
        record_simulator = str(record.get("simulator") or "auto")
        if simulator != "auto" and record_simulator not in {simulator, "auto"}:
            continue
        if supplements and record.get("supplementary_compile_logs") != supplements:
            continue
        expected = compute_snapshot_fingerprint(
            compile_log,
            record_simulator if simulator == "auto" else simulator,
            supplementary_compile_logs=(
                supplementary_compile_logs
                if supplements
                else record.get("supplementary_compile_logs") or ()
            ),
        )
        if expected != record.get("snapshot_sha256"):
            continue
        return record
    return None


def _hierarchy_source_preflight(
    compile_result: dict,
    *,
    max_source_bytes: int,
) -> tuple[dict[str, int], bool]:
    files = compile_result.get("files")
    user_files = files.get("user", []) if isinstance(files, dict) else []
    requested = len(user_files) if isinstance(user_files, list) else 0
    readable = 0
    missing = 0
    total_bytes = 0
    largest_bytes = 0
    if isinstance(user_files, list):
        for item in user_files:
            cancellation.check_cancelled()
            path = item.get("path") if isinstance(item, dict) else None
            if not isinstance(path, str) or not path:
                missing += 1
                continue
            try:
                size = os.stat(path).st_size
            except OSError:
                missing += 1
                continue
            readable += 1
            total_bytes += size
            largest_bytes = max(largest_bytes, size)
            if max_source_bytes and total_bytes > max_source_bytes:
                return (
                    {
                        "source_file_count_requested": requested,
                        "source_file_count_readable": readable,
                        "source_file_count_missing": missing,
                        "source_bytes_planned": total_bytes,
                        "largest_source_file_bytes": largest_bytes,
                        "source_byte_limit": max_source_bytes,
                    },
                    False,
                )
    return (
        {
            "source_file_count_requested": requested,
            "source_file_count_readable": readable,
            "source_file_count_missing": missing,
            "source_bytes_planned": total_bytes,
            "largest_source_file_bytes": largest_bytes,
            "source_byte_limit": max_source_bytes,
        },
        True,
    )


def _blocked_hierarchy_result(
    *,
    code: str,
    stage: str,
    metrics: dict | None = None,
    project: dict | None = None,
) -> schemas.BuildTbHierarchyResult:
    return schemas.BuildTbHierarchyResult.model_validate(
        {
            "build_status": "blocked",
            "project": project or {},
            "build_metrics": {"status": "blocked", **(metrics or {})},
            "blocker": {"code": code, "stage": stage},
        }
    )


def _bootstrap_blocked_receipt(
    *,
    code: str,
    stage: str,
    wall_time_ms: float = 0.0,
) -> dict:
    return {
        "used": True,
        "status": "blocked",
        "scope": "single_endpoint",
        "ancestor_chain_proved": False,
        "coverage_status": "inconclusive",
        "objective_exclusions": [
            "bootstrap_compile_inputs_scoped",
            "bootstrap_hierarchy_scoped",
        ],
        "metrics": {"wall_time_ms": round(wall_time_ms, 3)},
        "blocker": {"code": code, "stage": stage},
    }


async def _resolve_connectivity_hierarchy_context(
    *,
    args: dict,
    simulator: str,
) -> tuple[dict | None, str, dict | None, str | None]:
    """Prefer a full hierarchy, then optionally prove a bounded one."""

    prepared = args.get("_prepared_design") or args.get("_native_query")
    bound = args.get("_bound_context")
    if bound is not None:
        return bound.hierarchy, bound.snapshot, None, None

    hierarchy_result, snapshot = (
        (None, prepared.context.identity_sha256) if prepared is not None
        else _resolve_hierarchy_context(args["compile_log"], simulator)
    )
    if hierarchy_result is not None or args.get("allow_bounded_bootstrap") is not True:
        return hierarchy_result, snapshot, None, None

    started = time.perf_counter()
    config = get_bounded_bootstrap_config()
    if not config.valid:
        code = config.error_code or "bootstrap_config_invalid"
        return (
            None,
            snapshot,
            _bootstrap_blocked_receipt(
                code=code,
                stage="execution_config",
            ),
            code,
        )
    try:
        supplementary_logs = _validated_supplementary_compile_logs(args)
    except ValueError:
        code = "bootstrap_supplementary_logs_invalid"
        return (
            None,
            snapshot,
            _bootstrap_blocked_receipt(code=code, stage="compile_log_parse"),
            code,
        )

    cached = ({
        "compile_result": prepared.context.compile_result(),
        "simulator": prepared.context.simulator,
        "snapshot_sha256": prepared.context.identity_sha256,
    } if prepared is not None else _resolve_cached_compile_context(
        compile_log=args["compile_log"], simulator=simulator,
        supplementary_compile_logs=supplementary_logs,
    ))
    if cached is not None:
        compile_result = cached["compile_result"]
        context_simulator = str(cached.get("simulator") or simulator)
        snapshot = str(cached["snapshot_sha256"])
    else:
        try:
            with anyio.fail_after(config.timeout_sec):
                compile_result, context_simulator = await _run_in_cancellable_thread(
                    lambda: _parse_merged_compile_context(
                        compile_log=args["compile_log"],
                        simulator=simulator,
                        supplementary_compile_logs=supplementary_logs,
                    )
                )
        except TimeoutError:
            code = "bootstrap_timeout"
            elapsed = (time.perf_counter() - started) * 1000.0
            return (
                None,
                snapshot,
                _bootstrap_blocked_receipt(
                    code=code,
                    stage="compile_log_parse",
                    wall_time_ms=elapsed,
                ),
                code,
            )
        except (OSError, ValueError):
            code = "bootstrap_compile_log_parse_failed"
            elapsed = (time.perf_counter() - started) * 1000.0
            return (
                None,
                snapshot,
                _bootstrap_blocked_receipt(
                    code=code,
                    stage="compile_log_parse",
                    wall_time_ms=elapsed,
                ),
                code,
            )
        snapshot = compute_snapshot_fingerprint(
            args["compile_log"],
            context_simulator,
            supplementary_compile_logs=supplementary_logs,
        )
        _cache_compile_context(
            compile_log=args["compile_log"],
            simulator=context_simulator,
            supplementary_compile_logs=supplementary_logs,
            snapshot_sha256=snapshot,
            compile_result=compile_result,
        )

    elapsed_sec = time.perf_counter() - started
    remaining = config.timeout_sec - elapsed_sec
    if remaining <= 0:
        code = "bootstrap_timeout"
        return (
            None,
            snapshot,
            _bootstrap_blocked_receipt(
                code=code,
                stage="target_scope",
                wall_time_ms=elapsed_sec * 1000.0,
            ),
            code,
        )
    source_index_config = get_compile_source_index_config()
    source_index_key, source_index_paths = compile_source_index_key(
        compile_snapshot_sha256=snapshot,
        compile_result=compile_result,
    )
    source_index_lease = None
    source_index_disposition = (
        source_index_config.error_code
        or ("disabled" if not source_index_config.enabled else None)
    )
    try:
        with anyio.fail_after(remaining):
            if source_index_config.valid and source_index_config.enabled:
                source_index_lease = await _compile_source_index_runtime.acquire(
                    key=source_index_key,
                    paths=source_index_paths,
                    max_bytes=source_index_config.max_bytes,
                    max_files=source_index_config.max_files,
                    create_if_missing=False,
                )
                if source_index_lease is None:
                    source_index_disposition = "miss_no_active_session"
            try:
                result = await _run_in_cancellable_thread(
                    lambda: build_bounded_connectivity_context(
                        compile_result=compile_result,
                        hierarchy_snapshot_sha256=snapshot,
                        signal_path=args["signal_path"],
                        top_hint=args.get("top_hint"),
                        config=config,
                        source_reader=(
                            source_index_lease.index.read
                            if source_index_lease is not None
                            else None
                        ),
                    )
                )
                result.receipt["source_index"] = {
                    **(
                        source_index_lease.index.metrics_snapshot()
                        if source_index_lease is not None
                        else {}
                    ),
                    "compile_source_index_disposition": (
                        source_index_lease.disposition
                        if source_index_lease is not None
                        else source_index_disposition
                    ),
                }
            finally:
                if source_index_lease is not None:
                    await source_index_lease.release()
    except TimeoutError:
        code = "bootstrap_timeout"
        elapsed = (time.perf_counter() - started) * 1000.0
        return (
            None,
            snapshot,
            _bootstrap_blocked_receipt(
                code=code,
                stage="target_scope",
                wall_time_ms=elapsed,
            ),
            code,
        )
    if result.status != "ready" or result.hierarchy_result is None:
        blocker = result.receipt.get("blocker") or {}
        return (
            None,
            snapshot,
            result.receipt,
            str(blocker.get("code") or "bootstrap_context_blocked"),
        )
    return result.hierarchy_result, snapshot, result.receipt, None


def _resolve_hierarchy_context(
    compile_log: str,
    simulator: str,
) -> tuple[dict | None, str]:
    """Resolve the active merged hierarchy while preserving one-log callers."""

    exact_candidates: list[tuple[str, str]] = []
    recomputed_candidates: list[tuple[str, str]] = []
    for source in (
        _session_state.get("build_tb_hierarchy"),
        _result_provenance.get("build_tb_hierarchy"),
    ):
        if not isinstance(source, dict):
            continue
        if not _same_realpath(source.get("compile_log"), compile_log):
            continue
        source_simulator = source.get("simulator")
        if source_simulator not in {None, "auto", simulator}:
            continue
        resolved_simulator = (
            simulator
            if source_simulator in {None, "auto"}
            else str(source_simulator)
        )
        raw_supplements = source.get("supplementary_compile_logs") or ()
        supplements = (
            tuple(raw_supplements)
            if isinstance(raw_supplements, (list, tuple))
            and all(isinstance(path, str) and path for path in raw_supplements)
            else ()
        )
        expected_snapshot = compute_snapshot_fingerprint(
            compile_log,
            resolved_simulator,
            supplementary_compile_logs=supplements,
        )
        handle = source.get("hierarchy_handle")
        if isinstance(handle, str) and handle:
            exact_candidates.append((handle, expected_snapshot))
        if supplements:
            recomputed_candidates.append(
                (
                    compute_handle(
                        compile_log,
                        resolved_simulator,
                        supplementary_compile_logs=supplements,
                    ),
                    expected_snapshot,
                )
            )
    bare_snapshot = compute_snapshot_fingerprint(compile_log, simulator)
    candidates = [
        *exact_candidates,
        *recomputed_candidates,
        (compute_handle(compile_log, simulator), bare_snapshot),
    ]

    for handle, expected_snapshot in dict.fromkeys(candidates):
        hierarchy_result = _handle_store.resolve(handle)
        if hierarchy_result is None:
            continue
        snapshot = hierarchy_result.get("_hierarchy_snapshot_sha256")
        if isinstance(snapshot, str) and re.fullmatch(r"[0-9a-f]{64}", snapshot):
            if snapshot != expected_snapshot:
                continue
        else:
            snapshot = expected_snapshot
        return hierarchy_result, snapshot
    fallback_snapshot = (
        recomputed_candidates[0][1] if recomputed_candidates else bare_snapshot
    )
    return None, fallback_snapshot


def get_hierarchy_recovery_limits() -> RecoveryLimits:
    config = get_hierarchy_execution_config()
    if not config.valid:
        raise RecoveryBlocked(config.error_code or "hierarchy_config_invalid")
    defaults = RecoveryLimits()
    return RecoveryLimits(
        timeout_sec=min(defaults.timeout_sec, config.timeout_sec or defaults.timeout_sec),
        max_source_bytes=min(defaults.max_source_bytes, config.max_source_bytes or defaults.max_source_bytes),
        max_source_files=defaults.max_source_files,
    )


def _build_recovery_context(ctx: dict, limits: RecoveryLimits, *, prepared=None):
    """Pure worker: build and revalidate; never publish shared session state."""
    from src.divergence_compare import file_identity
    paths = [ctx["compile_log"], *ctx["supplementary_compile_logs"]]
    if any(file_identity(path) is None for path in paths):
        raise RecoveryBlocked("hierarchy_recovery_log_unavailable")
    logs_id = log_identity(ctx)
    detected = prepared.simulator if prepared is not None else detect_simulator(ctx["compile_log"])
    if (detected in {"vcs", "xcelium", "verilator"}
            and ctx["simulator"] not in {"auto", detected}):
        raise RecoveryBlocked("compile_context_changed")
    if prepared is not None:
        compile_result, simulator = prepared.compile_result(), prepared.simulator
    else:
        compile_result, simulator = _parse_merged_compile_context(
            compile_log=ctx["compile_log"], simulator=ctx["simulator"],
            supplementary_compile_logs=ctx["supplementary_compile_logs"])
    if simulator not in {"vcs", "xcelium", "verilator"}:
        raise RecoveryBlocked("compile_context_ambiguous")
    if ctx["simulator"] not in {"auto", simulator}:
        raise RecoveryBlocked("compile_context_changed")
    evidence = compile_result.get("compile_evidence") or {}
    if evidence.get("merge_conflicts") or evidence.get("merge_status") == "conflict":
        raise RecoveryBlocked("compile_context_ambiguous")
    tops = tuple(dict.fromkeys(compile_result.get("top_modules") or ()))
    top = compile_result.get("primary_top") or (tops[0] if len(tops) == 1 else None)
    if not top or (not ctx.get("top_hint") and len(tops) != 1):
        raise RecoveryBlocked("compile_context_ambiguous")
    if ctx.get("top_hint") not in (None, top):
        raise RecoveryBlocked("compile_context_changed")
    snapshot = compute_snapshot_fingerprint(ctx["compile_log"], simulator, ctx["supplementary_compile_logs"])
    handle = compute_handle(ctx["compile_log"], simulator, ctx["supplementary_compile_logs"])
    files = compile_result.get("files", {}).get("user", [])
    if len(files) > limits.max_source_files:
        raise RecoveryBlocked("hierarchy_recovery_source_file_limit")
    _, within_limit = _hierarchy_source_preflight(compile_result, max_source_bytes=limits.max_source_bytes)
    if not within_limit:
        raise RecoveryBlocked("hierarchy_recovery_source_byte_limit")
    reader = BoundedSourceReader(limits)
    full = build_hierarchy(compile_result, compile_log_path=ctx["compile_log"],
        apply_source_overlay=False, source_reader=reader.read)
    full["_hierarchy_snapshot_sha256"] = snapshot
    full["_compile_log_identity_sha256"] = logs_id
    full["_hierarchy_recovery_reads"] = {
        "source_files_read": len(reader.paths), "source_bytes_read": reader.bytes_read}
    if log_identity(ctx) != logs_id:
        raise RecoveryBlocked("compile_context_changed")
    # Reuse the read-only resolver against this private candidate. Explicit old
    # source/log/snapshot tokens are retained, never stripped to force a match.
    candidate = HandleStore()
    candidate.register(handle, full)
    bound, reason = resolve_divergence_context(
        {**ctx, "simulator": simulator, "top_hint": top}, candidate)
    if bound is None:
        raise RecoveryBlocked(reason)
    return bound


@dataclass(frozen=True)
class _DesignRecoveryReference:
    design_handle: str
    context: dict
    metrics: dict
    gaps: tuple[str, ...]


def _recovered_compile_context(ctx, context, logs_id):
    """Retain historical tokens, verifying their original meaning."""
    if ctx["simulator"] not in ("auto", context.simulator):
        raise RecoveryBlocked("compile_context_changed")
    result = context.compile_result()
    evidence = result.get("compile_evidence") or {}
    tops = tuple(dict.fromkeys(result.get("top_modules") or ()))
    top = result.get("primary_top") or (tops[0] if len(tops) == 1 else None)
    if (evidence.get("merge_conflicts") or evidence.get("merge_status") == "conflict"
            or not top or (not ctx.get("top_hint") and len(tops) != 1)):
        raise RecoveryBlocked("compile_context_ambiguous")
    if ctx.get("top_hint") not in (None, top) or context.selected_top != top:
        raise RecoveryBlocked("compile_context_changed")
    exact = {**ctx, "simulator": context.simulator, "top_hint": top,
             "compile_log_identity_sha256": logs_id,
             "snapshot_sha256": compute_snapshot_fingerprint(
                 ctx["compile_log"], context.simulator, ctx["supplementary_compile_logs"]),
             "hierarchy_handle": compute_handle(
                 ctx["compile_log"], context.simulator, ctx["supplementary_compile_logs"])}
    for field in ("compile_log_identity_sha256", "snapshot_sha256", "hierarchy_handle"):
        if ctx.get(field) not in (None, exact[field]):
            raise RecoveryBlocked("compile_context_changed")
    if log_identity(ctx) != logs_id:
        raise RecoveryBlocked("compile_context_changed")
    return exact


def _prepare_driver_recovery(ctx, limits, store):
    """Worker returns an unpublished design ticket, or source compatibility tree."""
    deadline = time.monotonic() + limits.timeout_sec

    def remaining():
        cancellation.check_cancelled()
        value = deadline - time.monotonic()
        if value <= 0:
            raise CaptureAborted("timeout")
        return value

    def capture_limits():
        return CaptureLimits(max_files=limits.max_source_files,
                             max_bytes=limits.max_source_bytes, timeout_sec=remaining())

    from src.divergence_compare import file_identity
    if any(file_identity(path) is None for path in
           (ctx["compile_log"], *ctx["supplementary_compile_logs"])):
        raise RecoveryBlocked("hierarchy_recovery_log_unavailable")
    logs_id = log_identity(ctx)
    # Auto-detection is bounded by the capture too; a FIFO log cannot block
    # an unguarded preliminary simulator probe.
    context = design_context_runtime.prepare_design_context(
        ctx["compile_log"], supplementary_compile_logs=ctx["supplementary_compile_logs"],
        simulator="auto", limits=capture_limits())
    exact = _recovered_compile_context(ctx, context, logs_id)
    for code in ("file_limit", "byte_limit", "reference_limit", "dependency_work_limit"):
        if "source_capture_" + code in context.gaps:
            raise CaptureAborted(code)
    binding = prepare_backend_binding(context, timeout_sec=remaining())
    if not binding.npi_candidate:
        # Source compatibility still uses the old full hierarchy until the
        # semantic planner migration. No native query has been attempted.
        bound = _build_recovery_context(ctx, replace(limits, timeout_sec=remaining()), prepared=context)
        if not context.current(timeout_sec=remaining()):
            raise RecoveryBlocked("compile_context_changed")
        bound.hierarchy["_hierarchy_recovery_preparation_metrics"] = {
            **dict(context.metrics), **dict(binding.metrics)}
        return bound
    if ctx.get("source_snapshot_sha256") is not None:
        context = verify_legacy_source_observations(
            context, ctx["source_snapshot_sha256"], limits=capture_limits())
        # The additional historical observations change only identity, not
        # compilation or KDB selection. Do not discover the same KDB again.
        binding = replace(binding, context_identity_sha256=context.identity_sha256)
    ticket = store.prepare_registration(context, timeout_sec=remaining())
    binding.require_current(timeout_sec=min(5, remaining()))
    exact = _recovered_compile_context(ctx, context, logs_id)
    if not context.metadata_current():
        raise RecoveryBlocked("compile_context_changed")
    remaining()
    return ticket, binding, exact


async def _resolve_explicit_driver_context(raw: dict):
    """Recover only an unavailable explicit context, once, under hard bounds."""
    started = time.perf_counter()
    receipt = {"status": "blocked", "attempted": False, "structural_scan_performed": False}
    ctx = schemas.DivergenceContext.model_validate(raw).model_dump(exclude_none=True)
    ctx["compile_log"] = os.path.abspath(ctx["compile_log"])
    ctx["supplementary_compile_logs"] = [os.path.abspath(p) for p in ctx["supplementary_compile_logs"]]
    store = _handle_store
    design_store = _design_context_store
    runtime = _hierarchy_recovery_runtime
    recovery_key = hashlib.sha256(json.dumps(ctx, sort_keys=True).encode()).hexdigest()

    def ensure_owner():
        if (store is not _handle_store or design_store is not _design_context_store
                or runtime is not _hierarchy_recovery_runtime):
            raise design_context_runtime.ContextUnavailable("design_context_generation_changed")

    try:
        limits = get_hierarchy_recovery_limits()
        receipt.update(timeout_sec=limits.timeout_sec, max_source_files=limits.max_source_files,
                       max_source_bytes=limits.max_source_bytes)
        with anyio.fail_after(limits.timeout_sec):
            bound, reason = await _run_in_cancellable_thread(
                lambda: resolve_divergence_context(ctx, store))
            ensure_owner()
            if bound is None and reason != "hierarchy_unavailable":
                raise RecoveryBlocked(reason)
            if bound is not None:
                receipt["status"] = "hit_existing"
            elif (handle := design_store.find_recovery(recovery_key)) is not None:
                with design_store.pin(handle) as entry:
                    exact = await _run_in_cancellable_thread(
                        lambda: _recovered_compile_context(ctx, entry.context, log_identity(ctx)))
                    ensure_owner()
                    bound = _DesignRecoveryReference(handle, exact, {}, entry.context.gaps)
                receipt["status"] = "hit_design_context"
            else:
                receipt["attempted"] = True
                # All explicit tokens, ordered logs, top, current log identity
                # and limits participate in live sharing. No recent-case state.
                logs_id = await _run_in_cancellable_thread(lambda: log_identity(ctx))
                ensure_owner()
                key = json.dumps([ctx, logs_id, limits.__dict__, id(design_store)], sort_keys=True)

                async def build():
                    recovered = await _run_in_cancellable_thread(
                        lambda: _prepare_driver_recovery(ctx, limits, design_store))
                    await anyio.lowlevel.checkpoint()
                    ensure_owner()
                    if isinstance(recovered, tuple):
                        ticket, binding, exact = recovered
                        handle = design_store.publish(ticket, binding=binding, recovery_key=recovery_key)
                        return _DesignRecoveryReference(
                            handle, exact, {**dict(ticket.context.metrics), **dict(binding.metrics)},
                            ticket.context.gaps)
                    store.register(recovered.context["hierarchy_handle"], recovered.hierarchy)
                    return recovered

                remaining = limits.timeout_sec - (time.perf_counter() - started)
                if remaining <= 0:
                    raise TimeoutError
                bound, coalesced = await runtime.run(key, build, timeout_sec=remaining)
                ensure_owner()
                receipt.update(coalesced=coalesced)
                if isinstance(bound, _DesignRecoveryReference):
                    receipt["status"] = "prepared_design"
                else:
                    receipt.update(status="rebuilt", **bound.hierarchy.get("_hierarchy_recovery_reads", {}),
                                   preparation_metrics=bound.hierarchy.get("_hierarchy_recovery_preparation_metrics"))
            if isinstance(bound, _DesignRecoveryReference):
                receipt.update(design_handle=bound.design_handle, hierarchy_available=False,
                               preparation_metrics=bound.metrics, context_gaps=list(bound.gaps))
            else:
                receipt.update(hierarchy_handle=bound.context["hierarchy_handle"], hierarchy_available=True)
            receipt.update(
                # Keep the exact request as the legacy replay key. The new
                # design_handle is the current process identity; do not invent
                # a historical source token when none was supplied.
                compile_context=ctx if isinstance(bound, _DesignRecoveryReference) else bound.context,
                identity_basis="validated_historical_source" if ctx.get("source_snapshot_sha256") else "current_sources",
                note=("Source identity matches the supplied historical fingerprint; this does not establish waveform/source correspondence."
                      if ctx.get("source_snapshot_sha256") else
                      "Established the current source context; historical simulation or session sources are not established.")
                     + " Historical compile-log tokens contain stat identity, not archived log bytes.")
            return bound, "ready", receipt
    except TimeoutError:
        reason = "hierarchy_recovery_timeout"
    except RecoveryBlocked as exc:
        reason = exc.code
    except CaptureAborted as exc:
        reason = {"input_changed": "compile_context_changed", "timeout": "hierarchy_recovery_timeout",
                  "file_limit": "hierarchy_recovery_source_file_limit",
                  "byte_limit": "hierarchy_recovery_source_byte_limit"}.get(
                      exc.code, "hierarchy_recovery_" + exc.code)
    except KdbBindingChanged:
        reason = "kdb_identity_changed"
    except ExecutionBindingChanged:
        reason = "design_context_execution_changed"
    except design_context_runtime.ContextUnavailable as exc:
        reason = exc.code
    except OperationCancelled as exc:
        raise asyncio.CancelledError from exc
    except (OSError, ValueError, MemoryError):
        reason = "hierarchy_recovery_failed"
    except Exception:  # Fixed receipt; do not expose tool/environment exception text.
        reason = "hierarchy_recovery_failed"
    finally:
        receipt["wall_time_ms"] = round((time.perf_counter() - started) * 1000, 3)
    receipt["blocker"] = reason
    return None, reason, receipt


def _log_stat_info(log_path: str) -> dict:
    stat_result = os.stat(log_path)
    return {
        "realpath": os.path.realpath(log_path),
        "mtime": stat_result.st_mtime,
        "mtime_ns": stat_result.st_mtime_ns,
        "size": stat_result.st_size,
    }


def _log_snapshot_id(
    log_path: str,
    simulator: str,
    stat_info: dict,
    all_failure_events: list[dict],
    native_time_unit: str | None = None,
) -> str:
    events_material = json.dumps(all_failure_events, sort_keys=True, default=str)
    events_digest = hashlib.sha256(events_material.encode("utf-8")).hexdigest()[:16]
    material = "|".join(
        [
            stat_info["realpath"],
            simulator,
            events_digest,
        ]
    )
    if native_time_unit is not None:
        material += "|native_time_unit=" + native_time_unit
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:12]
    return f"log_{digest}"


def _capture_log_snapshot(
    log_path: str,
    simulator: str,
    all_failure_events: list[dict],
    stat_info: dict | None = None,
    native_time_unit: str | None = None,
) -> str:
    stat_info = stat_info or _log_stat_info(log_path)
    snapshot_id = _log_snapshot_id(log_path, simulator, stat_info, all_failure_events, native_time_unit)
    entry = {
        "snapshot_id": snapshot_id,
        "log_path": log_path,
        "realpath": stat_info["realpath"],
        "simulator": simulator,
        "all_failure_events": list(all_failure_events),
        "log_mtime": stat_info["mtime"],
        "log_mtime_ns": stat_info["mtime_ns"],
        "log_size": stat_info["size"],
    }
    entry["native_time_unit"] = native_time_unit
    _log_snapshots[snapshot_id] = entry
    key = (entry["realpath"], simulator, native_time_unit) if native_time_unit else (entry["realpath"], simulator)
    history = _log_snapshot_history.setdefault(key, [])
    if snapshot_id not in history:
        history.append(snapshot_id)
    return snapshot_id


def _find_previous_log_snapshot(
    log_path: str,
    simulator: str,
    exclude_snapshot_id: str | None = None,
    native_time_unit: str | None = None,
) -> dict | None:
    realpath = os.path.realpath(log_path)
    key = (realpath, simulator, native_time_unit) if native_time_unit else (realpath, simulator)
    history = _log_snapshot_history.get(key, [])
    for snapshot_id in reversed(history):
        if snapshot_id == exclude_snapshot_id:
            continue
        snapshot = _log_snapshots.get(snapshot_id)
        if snapshot is None:
            continue
        return snapshot
    return None


def _snapshot_events(snapshot_id: str, simulator: str, native_time_unit: str | None = None) -> tuple[list[dict], dict]:
    snapshot = _log_snapshots.get(snapshot_id)
    if snapshot is None:
        raise ValueError(
            f"log snapshot is not available in this MCP session: {snapshot_id}. "
            "Re-run parse_sim_log before rerunning simulation to create a baseline snapshot."
        )
    if snapshot.get("simulator") != simulator:
        raise ValueError(
            f"log snapshot {snapshot_id} was parsed with simulator={snapshot.get('simulator')}, "
            f"but this diff requested simulator={simulator}."
        )
    if snapshot.get("native_time_unit") != native_time_unit:
        raise ValueError("log snapshot native_time_unit differs from this diff; use the same verified setting")
    return list(snapshot["all_failure_events"]), {
        "source": "snapshot",
        "snapshot_id": snapshot_id,
        "log_file": snapshot.get("log_path"),
    }


def _parse_log_events_for_diff(
    log_path: str, simulator: str, native_time_unit: str | None = None
) -> tuple[list[dict], dict]:
    stat_info = _log_stat_info(log_path)
    events = SimLogParser(log_path, simulator, native_time_unit).parse_failure_events()
    snapshot_id = _capture_log_snapshot(log_path, simulator, events, stat_info, native_time_unit)
    return events, {
        "source": "path",
        "snapshot_id": snapshot_id,
        "log_file": log_path,
    }


def _resolve_base_events_for_diff(
    args: dict, simulator: str
) -> tuple[list[dict], dict]:
    if args.get("base_snapshot_id"):
        return _snapshot_events(args["base_snapshot_id"], simulator, args.get("native_time_unit"))

    base_log_path = args.get("base_log_path")
    new_log_path = args.get("new_log_path")
    if (
        base_log_path
        and new_log_path
        and os.path.realpath(base_log_path) == os.path.realpath(new_log_path)
    ):
        previous = _find_previous_log_snapshot(new_log_path, simulator, native_time_unit=args.get("native_time_unit"))
        if previous is not None:
            return list(previous["all_failure_events"]), {
                "source": "auto_previous_snapshot",
                "snapshot_id": previous["snapshot_id"],
                "log_file": previous.get("log_path"),
            }

    if base_log_path:
        return _parse_log_events_for_diff(base_log_path, simulator, args.get("native_time_unit"))

    if new_log_path:
        previous = _find_previous_log_snapshot(new_log_path, simulator, native_time_unit=args.get("native_time_unit"))
        if previous is not None:
            return list(previous["all_failure_events"]), {
                "source": "auto_previous_snapshot",
                "snapshot_id": previous["snapshot_id"],
                "log_file": previous.get("log_path"),
            }
        raise ValueError(
            "baseline_snapshot_missing: no previous parsed snapshot exists for "
            f"{new_log_path}. Call parse_sim_log before rerunning simulation so "
            "TraceWeave can preserve the baseline even if the simulator overwrites the log."
        )

    raise ValueError(
        "diff_sim_failure_results requires base_snapshot_id or base_log_path, or a new_log_path with a previous parsed snapshot."
    )


def _resolve_new_events_for_diff(args: dict, simulator: str) -> tuple[list[dict], dict]:
    if args.get("new_snapshot_id"):
        return _snapshot_events(args["new_snapshot_id"], simulator, args.get("native_time_unit"))
    if args.get("new_log_path"):
        return _parse_log_events_for_diff(args["new_log_path"], simulator, args.get("native_time_unit"))
    if args.get("base_snapshot_id") and not args.get("base_log_path"):
        parse_cache = _result_provenance.get("parse_sim_log")
        if parse_cache and parse_cache.get("log_snapshot_id"):
            return _snapshot_events(parse_cache["log_snapshot_id"], simulator, args.get("native_time_unit"))
    raise ValueError(
        "diff_sim_failure_results requires new_snapshot_id or new_log_path."
    )


def _diff_source(base_meta: dict, new_meta: dict) -> str:
    if base_meta.get("source") == "auto_previous_snapshot":
        return "auto_previous_snapshot"
    if base_meta.get("source") == "snapshot" and new_meta.get("source") == "snapshot":
        return "snapshots"
    if base_meta.get("source") == "path" and new_meta.get("source") == "path":
        return "paths"
    return "mixed"


def _update_session_state(tool_name: str, args: dict, result: dict):
    if tool_name == "get_sim_paths":
        previous_identity = _session_identity(_result_cache.get("get_sim_paths"))
        new_identity = _session_identity(result)
        if previous_identity is not None and previous_identity != new_identity:
            _session_state["get_sim_paths"] = None
            _session_state["build_tb_hierarchy"] = None
            _clear_simulation_result_state()
        else:
            _invalidate_downstream(tool_name)
            if (
                _session_state.get("build_tb_hierarchy") is not None
                and not _hierarchy_snapshot_is_current()
            ):
                _invalidate_hierarchy_state()
        compile_log = None
        for entry in result.get("compile_logs", []):
            if entry.get("phase") == "elaborate":
                compile_log = entry["path"]
                break
        if compile_log is None:
            logs = result.get("compile_logs", [])
            if logs:
                compile_log = logs[0]["path"]
        _session_state["get_sim_paths"] = {
            "verif_root": result.get("verif_root"),
            "case_dir": result.get("case_dir"),
            "simulator": result.get("simulator"),
            "compile_log": compile_log,
        }
    elif tool_name == "build_tb_hierarchy":
        _invalidate_downstream(tool_name)
        _session_state["build_tb_hierarchy"] = {
            "compile_log": args.get("compile_log"),
            "simulator": args.get("simulator")
            or result.get("project", {}).get("simulator", "auto"),
            "hierarchy_handle": args.get("_hierarchy_handle"),
            "hierarchy_snapshot_sha256": args.get(
                "_hierarchy_snapshot_sha256"
            ),
            "supplementary_compile_logs": list(
                args.get("supplementary_compile_logs") or ()
            ),
        }


def reset_session_state():
    global _design_context_store, _source_fallback_runtime, _native_failure_memory
    if "_source_fallback_runtime" in globals():
        _source_fallback_runtime.close()
    from src.source_fallback_runtime import SourceFallbackRuntime
    from src.native_query import NativeFailureMemory
    _source_fallback_runtime = SourceFallbackRuntime()
    _native_failure_memory = NativeFailureMemory()
    _design_context_store = design_context_runtime.DesignContextStore()
    _session_state["get_sim_paths"] = None
    _session_state["build_tb_hierarchy"] = None
    _clear_simulation_result_state()
    _clear_formal_result_state()
    if "_property_runs" in globals():
        _property_runs.entries.clear()
    if "_property_plans" in globals():
        _property_plans.clear()


from src.source_fallback_runtime import SourceFallbackRuntime
from src.native_query import NativeFailureMemory
_source_fallback_runtime = SourceFallbackRuntime()
_native_failure_memory = NativeFailureMemory()

from src.property_runtime import PropertyRunRegistry, explain_properties
from src.property_plan import PropertyPlanStore
_property_runs = PropertyRunRegistry()
_property_plans = PropertyPlanStore()


_STRUCTURAL_SCAN_WORKFLOW_INSTRUCTION = (
    "Run scan_structural_risks on the selected compile_log as usual."
    if STRUCTURAL_SCAN_IN_WORKFLOW else
    "Structural scanning is excluded from the default workflow by "
    "TRACEWEAVE_STRUCTURAL_SCAN_IN_WORKFLOW=0. Do not call or resume "
    "scan_structural_risks unless the user explicitly requests a structural scan. "
    "This policy does not disable explicit scans; skipped checks are not passes."
)

SERVER_INSTRUCTIONS = ("""
Choose the workflow from the artifact type:

- For JasperGold/formal-run artifact discovery, start with get_formal_paths.
  Use the returned VCD/FSDB with the existing waveform tools. Do not send
  formal logs to parse_sim_log, and do not infer property status, trace kind,
  or reachability from a filename, waveform header, or pseudo-signal.
- For VCS/Xcelium simulation debugging, follow the workflow below.

Simulation waveform debug workflow:

0. Call get_diagnostic_snapshot at session start before any other step.
   - Zero-cost: only reads cached results, never triggers sub-steps.
   - If prior steps are already cached, skip them and continue from the current state.
   - Returns availability status for: sim_paths, hierarchy, log_analysis, recommended_next
   - Missing items include suggested_call with pre-filled arguments

1. For simulation debugging, start with get_sim_paths to discover file paths and simulator type.
   (Skip if step 0 confirmed sim_paths is already cached and up to date.)
   - Inspect discovery_mode first: root_dir, case_dir, or unknown.
   - If discovery_mode is unknown, do not guess deeper paths; follow returned hints.
   - If case_name is unknown in root_dir mode, omit it to get available_cases first.
   - Inform the user early when hints show missing logs, empty logs, or missing waves.
   - Prefer phase="elaborate" for a complete single-log build. For split VCS
     source-compile/elaboration logs, use the source-compile log as primary and
     pass the complementary logs in supplementary_compile_logs build order.
   - If fsdb_runtime.enabled is false, prefer .vcd entries in wave_files over .fsdb.
   - FST is optional: inspect fst_runtime and get_waveform_summary for runtime
     identity, supported tools and recording gaps. Missing observations and
     partial coverage never establish a clean analysis.

2. """ + _STRUCTURAL_SCAN_WORKFLOW_INSTRUCTION + """
   Pass the selected compile_log to connectivity, hierarchy/source, trace and failure tools.
   For native queries using only a KDB, supply kdb_path and top_hint.
   Healthy NPI needs no full source capture.
   Ordinary native unavailability automatically prepares source in that request;
   native_route returns the real source_design_handle. Source association stays
   unverified. Explicit prepare_design_context remains available for deliberate
   source analysis, strict source identity and recovery; changed/expired source
   handles require explicit preparation. Scan coverage remains independent.
   - Inspect a particular instance with find_tb_instance or get_tb_subtree
     using the same compile_log. Query dumped signals directly by waveform path.
   - Use build_tb_hierarchy only for an explicitly requested full RTL/TB view
     or legacy hierarchy handle. If also scanning the same compile log, run
     both in parallel. Use its hierarchy_handle to browse that full view.
   - scan_structural_risks: detects static structural risks (slice_overlap, multi_drive, etc.).
     Follow the workflow policy above when deciding whether to scan. For a requested
     scan, use the same compile_log and simulator; do not wait for parse_sim_log results.
     Structural risks that overlap with failing signal paths are high-priority root cause candidates.

3. Call parse_sim_log(log_path=sim_logs[0].path, simulator=simulator) when sim_logs is non-empty.
   Use the discovered suggested_calls entry; sim_log is a get_sim_paths input only.
   - Prefer normalized failure_events[].time_ps over re-parsing raw message text.
   - Use grouped errors to choose the first group_index to inspect.
   - first_group_context contains a small window (~12 lines each side) of raw log
     text around the first error. Use get_error_context for a wider view.
   - If previous_log_detected is true, consider diff_sim_failure_results early.
   - When parse_sim_log returns auto_diff, it contains a diff against the previous
     parse of the same log. Use it to verify which failures were resolved or
     introduced by the latest code change. Do not ignore resolved/introduced counts.
   - parse_sim_log also returns log_snapshot_id and, for same-path reruns,
     previous_log_snapshot_id. If the simulator overwrites the same log name
     between runs, call diff_sim_failure_results with snapshot IDs or with only
     new_log_path; TraceWeave will use the previous parsed snapshot as baseline.
   - For large error counts (>100), use detail_level="summary" first, then inspect specific groups with get_error_context or detail_level="full".
   - Default detail_level is "summary" to keep MCP responses below harness budget.

4. Choose waveform tools and their order from the current run, symptom and known
   target. sweep_handshakes is an optional batch investigation, useful for opaque
   timeout/hang or compare symptoms when the responsible interface is unknown.
   - If the module is known, pass scope and an evidence-backed time window. If
     the interface or signals are known, use inspect_handshake or targeted
     waveform queries directly. Recommendation does not require a prior sweep.
   - For build/elaboration failures, inspect the current diagnostics and source
     inputs. A waveform from an earlier run does not establish behavior of the
     changed source. Unknown run/phase association remains unknown.
   - An unperformed sweep means protocol behavior is unchecked. Its absence or
     incomplete coverage never requires automatic scanning or repeated retries.
   - Always interpret flagged_count together with coverage_status:
     zero_coverage means no protocol interfaces were checked and is NOT a pass;
     truncated/degraded means partial coverage, so flagged_count=0 is not a
     clean-protocol conclusion. Follow a suggested_next_action only when it
     changes scope/window/edge/cap; never replay an identical sweep. An unscoped
     zero-coverage result with no action is terminal for workflow routing, not
     a protocol pass.
   - Inspect the returned fact table: interfaces flagged ended_in_stall /
     payload_hold_violation / premature_valid_deassertion are the first to
     investigate. On an AHB write-data failure, a master interface holding valid
     against a never-ready slave points at the master's handshake; a
     premature_valid_deassertion flag (often with max_stall_cycles==1) is the
     master dropping the transfer instead of waiting for HREADY.

5. Call recommend_failure_debug_next_steps to get a default target and role-ranked signals.

6. Call search_signals to confirm full hierarchical signal paths when needed.
   - Derive keywords from on-demand hierarchy/source results, error messages, recommend_failure_debug_next_steps, or RTL source.
   - Before reading RTL source, verify its compiled path with
     lookup_tb_files(compile_log=..., basename=...). For duplicate basenames,
     match the exact path reported for this compilation.

7. Call analyze_failures with log_path, wave_path, simulator, and confirmed signal_paths.
   - Follow analysis_guide in the result.

8. Use deep-dive tools when needed:
   - analyze_failure_event for failure-centric instance/source correlation
   - explain_signal_driver when a suspicious waveform signal needs RTL driver lookup;
     read traversal.search_exhaustive before treating returned facts as the complete
     or exclusive driver set. A bounded partial positive is evidence, not a negative.
   - trace_x_source when a signal shows X/Z values; if it stops at instance port connections, inspect listed bit-ranges for gaps or overlaps; driver_traversal_incomplete preserves positive candidates but is not an exclusive root-cause verdict
   - get_signals_by_cycle for clock-aligned cycle-level signal value tables; ideal for state machines, pipelines, and algorithm core round-by-round comparison
   - get_error_context for other groups
   - get_signal_transitions for longer history
   - get_signals_around_time for additional signals
   - get_signal_at_time for exact values
   - get_waveform_summary for waveform sanity checks

   If connectivity ends with unsupported, shallow_only, an unresolved boundary,
   or incomplete coverage, continue with the client's source-file reading tools.
   Verify compiled file ownership with lookup_tb_files using the same compile_log.
   If continuing a prepared source query, reuse its design_handle for file lookup
   or get_tb_file_detail. Read the actual assignments, port bindings, parameters,
   generate conditions and bit ranges, then trace candidate connections manually.
   Cite file:line for each inferred hop and label it as source inference, separately
   from TraceWeave backend facts. Use waveform/log evidence to check runtime values,
   active branches and clock phases before assigning a root cause. Missing tool
   coverage does not prove disconnection; retain unresolved elaboration/identity
   gaps and respect confirmed tool exclusions, cancellation and user stop limits.
   Do not repeat an unchanged unsupported query or require a full hierarchy build
   merely to continue reading verified source files.

9. Call get_diagnostic_snapshot at any time to check workflow state.
   - Does NOT execute any sub-steps; only reads cached results
""").strip()

app = Server("traceweave", version=__version__, instructions=SERVER_INSTRUCTIONS)

# Global parser cache (bounded LRU to prevent unbounded native/64MB buffer retention).
_PARSER_CACHE_MAX = max(1, int(os.environ.get("TRACEWEAVE_PARSER_CACHE_MAX", "4") or "4"))
_FSDB_INDEX_CACHE_MAX = max(1, int(os.environ.get("TRACEWEAVE_FSDB_INDEX_CACHE_MAX", "4") or "4"))
_fsdb_index_cache: dict[str, tuple[tuple[int, ...], FSDBSignalIndex]] = {}
_parser_cache: dict[
    str, tuple[tuple[int, ...], object]
] = {}  # wave_path → (stat identity, parser)


def _lru_touch(cache: dict, key: str) -> None:
    if key in cache:
        cache[key] = cache.pop(key)


def _evict_parser_cache_locked(keep_key: str) -> None:
    while len(_parser_cache) > _PARSER_CACHE_MAX:
        old_key = next(iter(_parser_cache))
        if old_key == keep_key:
            break
        _, old_parser = _parser_cache.pop(old_key)
        discard_clock_edges(old_parser)
        _dispose_cached_object(old_parser)


def _evict_fsdb_index_cache_locked(keep_key: str) -> None:
    while len(_fsdb_index_cache) > _FSDB_INDEX_CACHE_MAX:
        old_key = next(iter(_fsdb_index_cache))
        if old_key == keep_key:
            break
        _, old_index = _fsdb_index_cache.pop(old_key)
        _dispose_cached_object(old_index)


def _get_wave_signature(wave_path: str) -> tuple[int, ...]:
    stat = os.stat(wave_path)
    return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size


def _dispose_cached_object(obj: object):
    close = getattr(obj, "close", None)
    if callable(close):
        close()
        return
    parser = getattr(obj, "_parser", None)
    parser_close = getattr(parser, "close", None)
    if callable(parser_close):
        parser_close()


def _resolve_time(spec, *, allow_sentinel: bool = False) -> int:
    """Resolve a TimeSpec (int ps, '@cursor', or unit literal) to ps.

    Thin adapter binding the shared resolver to this server's cursor
    store so every time-taking dispatch branch gets cursor + unit
    support without threading the store through each call site.
    """
    return resolve_timespec(spec, _cursor_store, allow_sentinel=allow_sentinel)


def _resolve_signal_list(parser, paths: list[str]) -> tuple[list[str], dict[str, str]]:
    """Auto-complete bare bus names to ``name[msb:lsb]`` for a list of paths.

    Returns ``(resolved_paths, aliases)`` where ``aliases`` maps an original
    path to its resolved form only when it changed. Mirrors the bare-name
    tolerance the verify/window tools already get via ``_resolve_signal_path``,
    so the point/cycle value tools accept a bare vector name (the recurring
    ``HADDRM`` -> ``HADDRM[31:0]`` papercut) instead of returning
    ``signal_not_found`` per signal.
    """
    resolved: list[str] = []
    aliases: dict[str, str] = {}
    for path in paths:
        new_path = _resolve_signal_path(parser, path)
        resolved.append(new_path)
        if new_path != path:
            aliases[path] = new_path
    return resolved, aliases


def _suggest_signal_paths(parser, path: str, limit: int = 5) -> list[str]:
    """Best-effort ``did_you_mean`` for a path the parser could not resolve.

    Searches by leaf name and returns full paths, preferring a same-scope
    bit-sliced match (``<path>[...]``) then any other signal sharing the leaf.
    Empty when the path already carries a bit-range or the search backend is
    unavailable."""
    if not path or "[" in path or not hasattr(parser, "search_signals"):
        return []
    leaf = path.rsplit(".", 1)[-1]
    try:
        results = parser.search_signals(leaf).get("results", [])
    except Exception:
        return []
    candidates = [r.get("path", "") for r in results if r.get("path")]
    same_scope = [p for p in candidates if p == path or p.startswith(path + "[")]
    ordered = same_scope + [p for p in candidates if p not in same_scope]
    return ordered[:limit]


# ---------------------------------------------------------------------------
# Blocking-work offload (event-loop protection)
# ---------------------------------------------------------------------------
# Waveform tool bodies are synchronous and CPU-bound (FSDB/VCD scans). Run
# inline in the async dispatcher they block the event loop: one heavy sweep
# starves every queued request (head-of-line blocking) and client cancellation
# can never be delivered because the coroutine never yields. Every
# wave-touching dispatch branch therefore runs its body in a worker thread via
# _run_in_wave_thread.
#
# Locking: the single-threaded loop used to serialize all tool bodies, which
# is the only reason parser access needed no locks. Worker threads reintroduce
# concurrency, so parser access is serialized explicitly. The Verdi ffr API
# makes no thread-safety promise even across handles, so ALL FSDB work shares
# one global lock; VCD parsers are pure-Python per-instance state, so a
# per-path lock suffices. Locks are threading.Lock acquired INSIDE the worker
# thread: an abandoned (cancelled) worker keeps holding its lock until the
# next cooperative checkpoint unwinds it, so a newly queued call can never
# race the abandoned one on the same parser. Lock waits poll so a call
# cancelled while still queued gives up without ever touching the parser.
#
# A client-side timeout is not necessarily an MCP cancellation notification
# (the Python SDK's read timeout, for example, only stops waiting locally).
# Therefore a background whole-design FSDB sweep can otherwise keep the global
# lock long after its caller has gone away. The lock remains global for FFR
# safety, but it is priority-aware: an interactive FSDB query waiting behind a
# background sweep arms that sweep's existing cooperative cancel event. The
# sweep releases the lock at its next checkpoint, then the light query runs;
# FFR calls never overlap.

_FSDB_WAVE_LOCK = threading.Lock()
_FSDB_ACTIVE_GUARD = threading.Lock()
_FSDB_ACTIVE: (
    tuple[threading.Event, int, operation_metrics.OperationMetrics | None] | None
) = None
_vcd_wave_locks: dict[str, threading.Lock] = {}
_vcd_wave_locks_guard = threading.Lock()
_WAVE_LOCK_POLL_S = 0.2
_WAVE_PRIORITY_BACKGROUND = 0
_WAVE_PRIORITY_INTERACTIVE = 1


def _wave_locks_for(wave_paths: Sequence[str]) -> list[threading.Lock]:
    """Deduped locks for the given wave paths, in a stable global order.

    Sorting by key gives every call the same acquisition order, so two calls
    touching overlapping path sets (diff_first_divergence a/b) cannot
    deadlock.
    """
    keyed: dict[str, threading.Lock] = {}
    for path in wave_paths:
        path = str(path)
        if path.lower().endswith(".fsdb"):
            keyed["\x00fsdb_global"] = _FSDB_WAVE_LOCK
        else:
            with _vcd_wave_locks_guard:
                keyed[path] = _vcd_wave_locks.setdefault(path, threading.Lock())
    return [keyed[key] for key in sorted(keyed)]


def _preempt_lower_priority_fsdb(
    waiter_event: threading.Event,
    waiter_priority: int,
) -> None:
    """Ask a lower-priority FSDB lock holder to stop at its next checkpoint."""
    with _FSDB_ACTIVE_GUARD:
        active = _FSDB_ACTIVE
        if (
            active is not None
            and active[0] is not waiter_event
            and active[1] < waiter_priority
        ):
            operation_metrics.mark_preemption_requested(active[2])
            active[0].set()


def _set_active_fsdb(
    event: threading.Event,
    priority: int,
    metrics: operation_metrics.OperationMetrics | None = None,
) -> None:
    global _FSDB_ACTIVE
    with _FSDB_ACTIVE_GUARD:
        _FSDB_ACTIVE = (event, priority, metrics)


def _clear_active_fsdb(event: threading.Event) -> None:
    global _FSDB_ACTIVE
    with _FSDB_ACTIVE_GUARD:
        if _FSDB_ACTIVE is not None and _FSDB_ACTIVE[0] is event:
            _FSDB_ACTIVE = None


def _fst_metadata_call(fn):
    from src.fst_runtime import metadata_request
    with metadata_request():
        return fn()


async def _run_in_wave_request(wave_paths, fn, **kwargs):
    """Add FST request ownership inside the unchanged waveform worker/locks."""
    paths = [wave_paths] if isinstance(wave_paths, str) else wave_paths
    if any(str(path).lower().endswith('.fst') for path in paths):
        original = fn
        fn = lambda: _fst_metadata_call(original)
    return await _run_in_wave_thread(wave_paths, fn, **kwargs)


async def _run_in_wave_thread(
    wave_paths: str | Sequence[str],
    fn: Callable,
    *,
    priority: int = _WAVE_PRIORITY_INTERACTIVE,
):
    """Run a synchronous wave-touching tool body in a worker thread.

    - The event loop stays free: light calls no longer queue behind a heavy
      scan on another interface/path.
    - Client cancellation propagates: ``abandon_on_cancel=True`` resumes the
      request task immediately; the worker observes the armed cancel event at
      its next ``cancellation.check_cancelled()`` checkpoint and unwinds.
    - Per-wave locks (global for FSDB) keep parser access serialized exactly
      as the single-threaded loop used to.
    - An interactive FSDB call waiting behind a background call requests
      cooperative preemption. This preserves global FFR serialization while
      preventing an abandoned whole-design sweep from monopolising the lock.
    """
    if isinstance(wave_paths, str):
        wave_paths = [wave_paths]
    cancel_event = threading.Event()
    call_metrics = operation_metrics.current()
    has_fsdb = any(str(path).lower().endswith(".fsdb") for path in wave_paths)
    # Request preemption before waiting for a worker-thread slot. A saturated
    # AnyIO limiter must not prevent an interactive request from signalling the
    # background holder it is meant to displace. The worker repeats this check
    # while waiting for the actual lock to close the acquire/register race.
    if has_fsdb:
        _preempt_lower_priority_fsdb(cancel_event, priority)
    locks = _wave_locks_for(wave_paths)

    def _worker():
        token = cancellation.push_cancel_event(cancel_event)
        acquired: list[threading.Lock] = []
        owns_fsdb = False
        lock_wait_started = time.perf_counter()
        lock_wait_recorded = False
        try:
            for lock in locks:
                if lock is _FSDB_WAVE_LOCK:
                    _preempt_lower_priority_fsdb(cancel_event, priority)
                while not lock.acquire(timeout=_WAVE_LOCK_POLL_S):
                    if cancel_event.is_set():
                        operation_metrics.set_value(
                            "wave_lock_wait_ms",
                            (time.perf_counter() - lock_wait_started) * 1000.0,
                            call_metrics,
                        )
                        lock_wait_recorded = True
                        operation_metrics.mark_cancel_observed()
                        raise OperationCancelled(
                            "tool call cancelled while waiting for wave lock"
                        )
                    if lock is _FSDB_WAVE_LOCK:
                        _preempt_lower_priority_fsdb(cancel_event, priority)
                acquired.append(lock)
                if lock is _FSDB_WAVE_LOCK:
                    owns_fsdb = True
                    _set_active_fsdb(cancel_event, priority, call_metrics)
            operation_metrics.set_value(
                "wave_lock_wait_ms",
                (time.perf_counter() - lock_wait_started) * 1000.0,
                call_metrics,
            )
            lock_wait_recorded = True
            cancellation.check_cancelled()
            return fn()
        finally:
            if not lock_wait_recorded:
                operation_metrics.set_value(
                    "wave_lock_wait_ms",
                    (time.perf_counter() - lock_wait_started) * 1000.0,
                    call_metrics,
                )
            if owns_fsdb:
                _clear_active_fsdb(cancel_event)
            for lock in reversed(acquired):
                lock.release()
            cancellation.pop_cancel_event(token)

    try:
        return await anyio.to_thread.run_sync(_worker, abandon_on_cancel=True)
    except anyio.get_cancelled_exc_class():
        # Arm the checkpoint so the abandoned worker stops computing instead
        # of running a multi-minute scan nobody is listening to.
        cancel_event.set()
        raise


async def _run_in_cancellable_thread(fn: Callable):
    """Run non-wave blocking work without starving the MCP event loop.

    This is the lock-free counterpart to ``_run_in_wave_thread``. It is used
    by source/structural scans, opt-in LSF connectivity calls, Source Graph
    adapter/query work, and Legacy Static scans: cancellation arms the same
    cooperative event while no waveform parser lock is taken. Local NPI
    behavior remains synchronous and unchanged.
    """

    cancel_event = threading.Event()

    def _worker():
        token = cancellation.push_cancel_event(cancel_event)
        try:
            cancellation.check_cancelled()
            return fn()
        finally:
            cancellation.pop_cancel_event(token)

    try:
        return await anyio.to_thread.run_sync(_worker, abandon_on_cancel=True)
    except anyio.get_cancelled_exc_class():
        cancel_event.set()
        raise


async def _call_connectivity_backend(backend, fn: Callable):
    started = time.monotonic()
    try:
        if getattr(backend, "uses_external_worker", False):
            return await _run_in_cancellable_thread(fn)
        return fn()
    finally:
        metrics = getattr(backend, "_native_metrics", None)
        if metrics is not None:
            metrics["npi_ms"] += (time.monotonic() - started) * 1000


async def _handle_prepare_design_context(args: dict):
    """Read/validate in a worker, then publish only on the requesting loop."""
    try:
        options = schemas.PrepareDesignContextOptions.model_validate(args)
    except ValidationError:
        return schemas.ToolErrorResult(
            error="Invalid design context arguments.",
            error_code="invalid_design_context_arguments",
        )
    started = time.monotonic()
    deadline = started + options.timeout_sec
    store = _design_context_store

    def remaining():
        budget = deadline - time.monotonic()
        if budget <= 0:
            raise CaptureAborted("timeout")
        return budget

    def prepare():
        context = design_context_runtime.prepare_design_context(
            options.compile_log,
            supplementary_compile_logs=options.supplementary_compile_logs,
            simulator=options.simulator,
            top_hint=options.top_hint,
            backend_preference=options.backend_preference,
            kdb_path=options.kdb_path,
            max_include_depth=options.max_include_depth,
            limits=CaptureLimits(
                max_files=options.max_files, max_bytes=options.max_bytes,
                max_references=options.max_references, timeout_sec=remaining(),
            ),
        )
        if options.context_identity_sha256 not in (None, context.identity_sha256):
            raise design_context_runtime.ContextUnavailable("design_context_changed")
        register_started = time.monotonic()
        ticket = store.prepare_registration(context, timeout_sec=remaining())
        return ticket, (time.monotonic() - register_started) * 1000

    try:
        with anyio.fail_after(remaining()):
            ticket, registration_ms = await _run_in_cancellable_thread(prepare)
            # Observe cancellation queued alongside worker completion before
            # any shared state is changed. No await follows publication.
            await anyio.lowlevel.checkpoint()
            remaining()
            if store is not _design_context_store:
                raise design_context_runtime.ContextUnavailable("design_context_generation_changed")
            context = ticket.context
            result = schemas.PrepareDesignContextResult(
                dependency_evidence=context.dependency_evidence,
                design_handle=ticket.handle,
                context_identity_sha256=context.identity_sha256,
                identity_verification=("matched_recovery_identity"
                    if options.context_identity_sha256 is not None else "current_inputs"),
                simulator=context.simulator,
                selected_top=context.selected_top,
                backend_preference=context.backend_preference,
                preparation_status="partial" if context.gaps else "prepared",
                source_snapshot_status="complete" if context.snapshot.complete else "partial",
                include_resolution_status="complete" if context.include_resolution_complete else "partial",
                capabilities=["compile_metadata", "source_observations"],
                gaps=list(context.gaps),
                metrics={
                    **dict(context.metrics), "registration_ms": registration_ms,
                    "retained_metadata_bytes": ticket.size,
                    "total_ms": (time.monotonic() - started) * 1000,
                },
                recovery_context={
                    "compile_log": context.ordered_compile_logs[0],
                    "supplementary_compile_logs": list(context.ordered_compile_logs[1:]),
                    "simulator": context.simulator, "top_hint": context.selected_top,
                    "backend_preference": context.backend_preference,
                    "kdb_path": context.requested_kdb_path,
                    "context_identity_sha256": context.identity_sha256,
                },
            )
            remaining()
            store.publish(ticket)
            return result
    except TimeoutError:
        code = "design_context_timeout"
    except CaptureAborted as exc:
        code = "design_context_changed" if exc.code == "input_changed" else "design_context_" + exc.code
    except design_context_runtime.ContextUnavailable as exc:
        code = exc.code
    except OSError:
        code = "compile_log_unavailable"
    except ValueError:
        code = "invalid_design_context"
    return schemas.ToolErrorResult(error="Design context preparation did not complete.", error_code=code)


async def _structural_query_context(compile_log, simulator, scope, mode, config):
    """Prepare only a bounded artifact identity against an existing hierarchy.

    Parallel default scanning never waits for or builds a hierarchy. Sharing
    cannot turn a lexical identity or an incomplete query key into semantic
    scope proof. Only explicit scoped semantic work is eligible.
    """
    if (not scope or mode == "fast" or not config.valid or not config.enabled
            or os.environ.get("TRACEWEAVE_STRUCTURAL_ARTIFACT_SHARING", "1") == "0"
            or (mode == "auto" and not source_graph_runtime_created())):
        return None, None
    hierarchy, snapshot = _resolve_hierarchy_context(compile_log, simulator)
    if hierarchy is None:
        return None, None
    try:
        plan = await _run_in_cancellable_thread(lambda: build_source_graph_plan(
            compile_log=compile_log, compile_result=hierarchy["compile_result"],
            hierarchy_result=hierarchy, hierarchy_snapshot_sha256=snapshot,
            operation=QueryOperation.DRIVER, signal_path=scope + ".__structural_scan_anchor__",
            top_hint=None, max_hops=10, frontend_version=config.frontend_version,
            runtime_plusarg_allowlist=config.runtime_plusarg_allowlist,
            max_instances=64, allow_adjacent=False,
        ))
        request = plan.request
        if (request is None or not compute_source_graph_build_key(request).cross_request_reusable
                or len(request.artifact_identity.scope.projection_instance_paths) > 64):
            return None, None
        return request, get_source_graph_runtime(config)
    except (OSError, ValueError, KeyError, RuntimeError):
        return None, None


_NPI_FALLBACK_REASONS = {
    "kdb_or_top_missing",
    "npi_degraded_kdb_disabled",
    "npi_degraded_result_inconclusive",
    "npi_load_failed",
    "npi_lsf_npi_unavailable",
    "npi_lsf_timeout",
    "npi_lsf_worker_failed",
}
_SOURCE_GRAPH_PREPARE_REASONS = {
    PrepareStatus.DEPENDENCY_BLOCKED: "source_graph_dependency_blocked",
    PrepareStatus.BUILD_FAILED: "source_graph_build_failed",
    PrepareStatus.WORKER_CRASH: "source_graph_worker_crash",
    PrepareStatus.TIMED_OUT: "source_graph_timed_out",
    PrepareStatus.INVALID_RESPONSE: "source_graph_invalid_response",
}
_SOURCE_GRAPH_NON_EXPANDABLE_QUERY_GAPS = frozenset(
    {
        "query_depth_limit",
        "query_state_limit",
        "query_edge_limit",
        "query_match_limit",
        "distinct_target_limit",
        "query_frontier_limit",
        "query_assignment_limit",
        "query_evidence_limit",
    }
)


def _query_gap_blocks_scope_expansion(gap_codes: set[str]) -> bool:
    return bool(gap_codes & _SOURCE_GRAPH_NON_EXPANDABLE_QUERY_GAPS)


def _sanitize_npi_fallback_reason(value: object) -> str:
    reason = str(value or "")
    if reason in _NPI_FALLBACK_REASONS:
        return reason
    if reason.startswith("exception:"):
        return "npi_query_failed"
    return "npi_result_not_usable"


def _strip_connectivity_internal_receipts(result: dict) -> dict:
    clean = dict(result)
    for key in (
        "_connectivity_fallback_deferred",
        "_npi_call_error",
        "_npi_execution_status",
        "_npi_fallback_reason",
        "_source_graph_query_receipt",
    ):
        clean.pop(key, None)
    return clean


def _single_backend_provenance(
    result: dict,
    *,
    operation: str,
    expected: str,
) -> bool:
    explicit: list[object] = []
    if operation == "driver":
        if result.get("backend") is not None:
            explicit.append(result.get("backend"))
        chain = result.get("driver_chain")
        if isinstance(chain, list):
            explicit.extend(
                hop.get("backend")
                for hop in chain
                if isinstance(hop, dict) and hop.get("backend") is not None
            )
    else:
        if result.get("backend") is not None:
            explicit.append(result.get("backend"))
        loads = result.get("loads")
        if isinstance(loads, list):
            explicit.extend(
                hop.get("backend")
                for hop in loads
                if isinstance(hop, dict) and hop.get("backend") is not None
            )
    return all(item == expected for item in explicit)


def _npi_result_usable(
    result: dict,
    operation: str,
    *,
    kdb_status: dict | None = None,
) -> bool:
    if result.get("_npi_fallback_reason") or result.get("_npi_call_error"):
        return False
    if not _single_backend_provenance(
        result,
        operation=operation,
        expected="verdi_npi",
    ):
        return False
    degraded = _npi_kdb_degraded(kdb_status=kdb_status)
    if operation == "driver":
        positive_driver = _npi_driver_result_has_positive_fact(result)
        if degraded:
            return positive_driver
        return positive_driver or result.get("driver_status") == "testbench_driven"
    if degraded:
        # A returned load is positive evidence.  An empty list is an exhaustive
        # negative claim, which a partial elaboration cannot support.
        return bool(result.get("loads")) and result.get("completeness") in {
            "exact",
            "approximate",
        }
    if result.get("loads"):
        return result.get("completeness") in {"exact", "approximate"} and result.get(
            "stopped_at"
        ) in {
            None,
            "npi_load_output_limit",
            "npi_load_work_limit",
            "npi_boundary_recovery_failed",
        }
    return result.get("completeness") == "exact" and result.get("stopped_at") in {
        None,
        "no_npi_loads",
    }


def _npi_driver_result_has_positive_fact(result: dict) -> bool:
    status = result.get("driver_status")
    if status == "resolved":
        return True
    if status != "partial" or result.get("driver_kind") is None:
        return False
    traversal = result.get("traversal")
    returned = (
        traversal.get("returned_fact_count")
        if isinstance(traversal, dict)
        else None
    )
    return bool(
        isinstance(returned, int)
        and not isinstance(returned, bool)
        and returned > 0
    )


def _npi_result_coverage_partial(
    result: dict,
    *,
    operation: str,
    kdb_status: dict | None,
) -> bool:
    if _npi_kdb_degraded(kdb_status=kdb_status):
        return True
    if operation == "driver":
        traversal = result.get("traversal")
        return bool(
            isinstance(traversal, dict)
            and traversal.get("search_exhaustive") is False
        )
    enumeration = result.get("enumeration")
    return bool(
        isinstance(enumeration, dict)
        and enumeration.get("search_exhaustive") is False
    )


def _npi_kdb_status(
    backend: object | None,
) -> dict | None:
    receipt = getattr(backend, "kdb_status", None)
    if not isinstance(receipt, dict):
        return None
    quality = receipt.get("load_quality")
    if quality not in {"clean", "degraded"}:
        return None
    clean: dict[str, object] = {"load_quality": quality}
    error_count = receipt.get("error_count")
    if isinstance(error_count, int) and error_count >= 0:
        clean["error_count"] = error_count
    error_log = receipt.get("error_log")
    if isinstance(error_log, str) and error_log:
        clean["error_log"] = error_log
    return clean


def _npi_kdb_degraded(
    *,
    kdb_status: dict | None = None,
) -> bool:
    return kdb_status is not None and kdb_status.get("load_quality") == "degraded"


def _backend_attempt(
    backend: str,
    status: str,
    *,
    reason: str | None = None,
    coverage_status: str | None = None,
) -> dict:
    result = {"backend": backend, "status": status}
    if reason is not None:
        result["reason"] = reason
    if coverage_status is not None:
        result["coverage_status"] = coverage_status
    return result


def _source_graph_metrics_dict(
    *,
    adapter_wall_ms: float | None = None,
    prepare_metrics=None,
    query_wall_ms: float | None = None,
) -> dict:
    result: dict[str, int | float] = {}
    if adapter_wall_ms is not None:
        result["adapter_wall_ms"] = max(adapter_wall_ms, 0.0)
    if prepare_metrics is not None:
        result.update(
            {
                "prepare_total_wall_ms": prepare_metrics.total_wall_ms,
                "admission_wait_ms": prepare_metrics.admission_wait_ms,
                "build_wall_ms": prepare_metrics.build_wall_ms,
                "load_wall_ms": prepare_metrics.load_wall_ms,
                "actual_build_count": prepare_metrics.actual_build_count,
                "coalesced_waiter_count": prepare_metrics.coalesced_waiter_count,
                "ir_bytes": prepare_metrics.ir_bytes,
                "cache_bytes": prepare_metrics.cache_bytes,
                "cache_entry_count": prepare_metrics.cache_entry_count,
                "cache_peak_entry_count": prepare_metrics.cache_peak_entry_count,
                "cache_peak_bytes": prepare_metrics.cache_peak_bytes,
                "cache_eviction_count": prepare_metrics.cache_eviction_count,
                "cache_oversize_bypass_count": (
                    prepare_metrics.cache_oversize_bypass_count
                ),
            }
        )
        if prepare_metrics.disk_validation_outcome != "disabled":
            result.update(
                {
                    "frontend_launch_count": prepare_metrics.frontend_launch_count,
                    "disk_lookup_wall_ms": prepare_metrics.disk_lookup_wall_ms,
                    "disk_read_wall_ms": prepare_metrics.disk_read_wall_ms,
                    "disk_validate_wall_ms": prepare_metrics.disk_validate_wall_ms,
                    "disk_publish_wall_ms": prepare_metrics.disk_publish_wall_ms,
                    "disk_write_wall_ms": prepare_metrics.disk_write_wall_ms,
                    "disk_eviction_wall_ms": (prepare_metrics.disk_eviction_wall_ms),
                    "disk_hit_count": prepare_metrics.disk_hit_count,
                    "disk_miss_count": prepare_metrics.disk_miss_count,
                    "disk_corrupt_count": prepare_metrics.disk_corrupt_count,
                    "disk_build_skip_count": prepare_metrics.disk_build_skip_count,
                    "disk_bytes_read": prepare_metrics.disk_bytes_read,
                    "disk_bytes_written": prepare_metrics.disk_bytes_written,
                    "disk_entry_count": prepare_metrics.disk_entry_count,
                    "disk_bytes": prepare_metrics.disk_bytes,
                    "disk_eviction_count": prepare_metrics.disk_eviction_count,
                }
            )
        if any(
            (
                prepare_metrics.semantic_session_hit_count,
                prepare_metrics.semantic_session_miss_count,
                prepare_metrics.semantic_session_restart_count,
                prepare_metrics.semantic_session_eviction_count,
            )
        ):
            result.update(
                {
                    "frontend_launch_count": (
                        prepare_metrics.frontend_launch_count
                    ),
                    "semantic_session_hit_count": (
                        prepare_metrics.semantic_session_hit_count
                    ),
                    "semantic_session_miss_count": (
                        prepare_metrics.semantic_session_miss_count
                    ),
                    "semantic_session_restart_count": (
                        prepare_metrics.semantic_session_restart_count
                    ),
                    "semantic_session_eviction_count": (
                        prepare_metrics.semantic_session_eviction_count
                    ),
                }
            )
        for source_name, public_name in (
            ("cancel_to_exit_ms", "cancel_to_exit_ms"),
            ("worker_cpu_ms", "worker_cpu_ms"),
            ("rss_start_kib", "rss_start_kib"),
            ("rss_peak_kib", "rss_peak_kib"),
            ("rss_end_kib", "rss_end_kib"),
        ):
            value = getattr(prepare_metrics, source_name)
            if value is not None:
                result[public_name] = value
    if query_wall_ms is not None:
        result["query_wall_ms"] = max(query_wall_ms, 0.0)
    return result


def _record_source_graph_prepare_metrics(outcome) -> None:
    metrics = outcome.metrics
    for field, value in (
        ("source_graph_prepare_total_ms", metrics.total_wall_ms),
        ("source_graph_admission_wait_ms", metrics.admission_wait_ms),
        ("source_graph_build_ms", metrics.build_wall_ms),
        ("source_graph_load_ms", metrics.load_wall_ms),
        ("source_graph_actual_build_count", metrics.actual_build_count),
        (
            "source_graph_coalesced_waiter_count",
            metrics.coalesced_waiter_count,
        ),
        ("source_graph_ir_bytes", metrics.ir_bytes),
        ("source_graph_cache_bytes", metrics.cache_bytes),
        ("source_graph_cache_entry_count", metrics.cache_entry_count),
        ("source_graph_cache_peak_entry_count", metrics.cache_peak_entry_count),
        ("source_graph_cache_peak_bytes", metrics.cache_peak_bytes),
        ("source_graph_cache_eviction_count", metrics.cache_eviction_count),
        (
            "source_graph_cache_oversize_bypass_count",
            metrics.cache_oversize_bypass_count,
        ),
        ("source_graph_cancel_to_exit_ms", metrics.cancel_to_exit_ms),
        ("source_graph_worker_cpu_ms", metrics.worker_cpu_ms),
        ("source_graph_rss_start_kib", metrics.rss_start_kib),
        ("source_graph_rss_peak_kib", metrics.rss_peak_kib),
        ("source_graph_rss_end_kib", metrics.rss_end_kib),
    ):
        if value is not None:
            operation_metrics.set_value(field, value)
    if metrics.cache_tier.value != "build":
        operation_metrics.set_value(
            "source_graph_cache_tier",
            metrics.cache_tier.value,
        )
    if metrics.disk_validation_outcome != "disabled":
        for field, value in (
            ("source_graph_frontend_launch_count", metrics.frontend_launch_count),
            ("source_graph_disk_lookup_ms", metrics.disk_lookup_wall_ms),
            ("source_graph_disk_read_ms", metrics.disk_read_wall_ms),
            ("source_graph_disk_validate_ms", metrics.disk_validate_wall_ms),
            ("source_graph_disk_publish_ms", metrics.disk_publish_wall_ms),
            ("source_graph_disk_write_ms", metrics.disk_write_wall_ms),
            ("source_graph_disk_eviction_ms", metrics.disk_eviction_wall_ms),
            ("source_graph_disk_hit_count", metrics.disk_hit_count),
            ("source_graph_disk_miss_count", metrics.disk_miss_count),
            ("source_graph_disk_corrupt_count", metrics.disk_corrupt_count),
            ("source_graph_disk_build_skip_count", metrics.disk_build_skip_count),
            ("source_graph_disk_bytes_read", metrics.disk_bytes_read),
            ("source_graph_disk_bytes_written", metrics.disk_bytes_written),
            ("source_graph_disk_entry_count", metrics.disk_entry_count),
            ("source_graph_disk_bytes", metrics.disk_bytes),
            ("source_graph_disk_eviction_count", metrics.disk_eviction_count),
        ):
            operation_metrics.set_value(field, value)
        operation_metrics.set_value(
            "source_graph_disk_validation_outcome",
            metrics.disk_validation_outcome,
        )
    session_metrics = (
        ("source_graph_semantic_session_hit_count", metrics.semantic_session_hit_count),
        (
            "source_graph_semantic_session_miss_count",
            metrics.semantic_session_miss_count,
        ),
        (
            "source_graph_semantic_session_restart_count",
            metrics.semantic_session_restart_count,
        ),
        (
            "source_graph_semantic_session_eviction_count",
            metrics.semantic_session_eviction_count,
        ),
    )
    if any(value for _, value in session_metrics):
        operation_metrics.set_value(
            "source_graph_frontend_launch_count",
            metrics.frontend_launch_count,
        )
    for field, value in session_metrics:
        if value:
            operation_metrics.set_value(field, value)


def _accumulate_source_graph_trace_metrics(
    aggregate: dict[str, int | float],
    *,
    adapter_wall_ms: float | None = None,
    prepare_metrics=None,
    query_wall_ms: float | None = None,
) -> None:
    """Aggregate identity-free metrics across discarded artifact attempts."""

    if adapter_wall_ms is not None:
        aggregate["adapter_wall_ms"] = float(
            aggregate.get("adapter_wall_ms", 0.0)
        ) + max(adapter_wall_ms, 0.0)
    if query_wall_ms is not None:
        aggregate["query_wall_ms"] = float(aggregate.get("query_wall_ms", 0.0)) + max(
            query_wall_ms, 0.0
        )
    if prepare_metrics is None:
        return

    for public_name, source_name in (
        ("prepare_total_wall_ms", "total_wall_ms"),
        ("admission_wait_ms", "admission_wait_ms"),
        ("build_wall_ms", "build_wall_ms"),
        ("load_wall_ms", "load_wall_ms"),
        ("actual_build_count", "actual_build_count"),
        ("coalesced_waiter_count", "coalesced_waiter_count"),
        ("worker_cpu_ms", "worker_cpu_ms"),
    ):
        value = getattr(prepare_metrics, source_name)
        if value is not None:
            aggregate[public_name] = aggregate.get(public_name, 0) + value

    session_fields = (
        "semantic_session_hit_count",
        "semantic_session_miss_count",
        "semantic_session_restart_count",
        "semantic_session_eviction_count",
    )
    session_observed = any(
        getattr(prepare_metrics, field) for field in session_fields
    ) or any(field in aggregate for field in session_fields)
    if session_observed:
        # Once any attempt uses the semantic-session route, frontend launches
        # from every attempt remain relevant.  This includes a later bounded
        # frontier that honestly takes the one-shot path because the retained
        # context does not cover its inputs.
        aggregate["frontend_launch_count"] = int(
            aggregate.get("frontend_launch_count", 0)
        ) + prepare_metrics.frontend_launch_count
        for field in session_fields:
            aggregate[field] = int(aggregate.get(field, 0)) + getattr(
                prepare_metrics, field
            )

    if prepare_metrics.disk_validation_outcome != "disabled":
        for public_name, source_name in (
            ("disk_lookup_wall_ms", "disk_lookup_wall_ms"),
            ("disk_read_wall_ms", "disk_read_wall_ms"),
            ("disk_validate_wall_ms", "disk_validate_wall_ms"),
            ("disk_publish_wall_ms", "disk_publish_wall_ms"),
            ("disk_write_wall_ms", "disk_write_wall_ms"),
            ("disk_eviction_wall_ms", "disk_eviction_wall_ms"),
            ("disk_hit_count", "disk_hit_count"),
            ("disk_miss_count", "disk_miss_count"),
            ("disk_corrupt_count", "disk_corrupt_count"),
            ("disk_build_skip_count", "disk_build_skip_count"),
            ("disk_bytes_read", "disk_bytes_read"),
            ("disk_bytes_written", "disk_bytes_written"),
            ("disk_eviction_count", "disk_eviction_count"),
        ):
            value = getattr(prepare_metrics, source_name)
            aggregate[public_name] = aggregate.get(public_name, 0) + value
        if not session_observed:
            aggregate["frontend_launch_count"] = int(
                aggregate.get("frontend_launch_count", 0)
            ) + prepare_metrics.frontend_launch_count

    cancel_to_exit_ms = prepare_metrics.cancel_to_exit_ms
    if cancel_to_exit_ms is not None:
        aggregate["cancel_to_exit_ms"] = max(
            float(aggregate.get("cancel_to_exit_ms", 0.0)),
            cancel_to_exit_ms,
        )
    if prepare_metrics.rss_start_kib is not None and "rss_start_kib" not in aggregate:
        aggregate["rss_start_kib"] = prepare_metrics.rss_start_kib
    if prepare_metrics.rss_peak_kib is not None:
        aggregate["rss_peak_kib"] = max(
            int(aggregate.get("rss_peak_kib", 0)),
            prepare_metrics.rss_peak_kib,
        )
    if prepare_metrics.rss_end_kib is not None:
        aggregate["rss_end_kib"] = prepare_metrics.rss_end_kib

    # These are final/peak process-cache snapshots, not per-attempt deltas.
    for field in ("ir_bytes", "cache_bytes", "cache_entry_count"):
        aggregate[field] = getattr(prepare_metrics, field)
    if prepare_metrics.disk_validation_outcome != "disabled":
        for field in ("disk_entry_count", "disk_bytes"):
            aggregate[field] = getattr(prepare_metrics, field)
    for field in (
        "cache_peak_entry_count",
        "cache_peak_bytes",
        "cache_eviction_count",
        "cache_oversize_bypass_count",
    ):
        aggregate[field] = max(
            int(aggregate.get(field, 0)),
            getattr(prepare_metrics, field),
        )


def _publish_source_graph_trace_metrics(
    aggregate: dict[str, int | float],
) -> None:
    mapping = {
        "prepare_total_wall_ms": "source_graph_prepare_total_ms",
        "admission_wait_ms": "source_graph_admission_wait_ms",
        "build_wall_ms": "source_graph_build_ms",
        "load_wall_ms": "source_graph_load_ms",
        "query_wall_ms": "source_graph_query_ms",
        "actual_build_count": "source_graph_actual_build_count",
        "coalesced_waiter_count": "source_graph_coalesced_waiter_count",
        "cancel_to_exit_ms": "source_graph_cancel_to_exit_ms",
        "worker_cpu_ms": "source_graph_worker_cpu_ms",
        "rss_start_kib": "source_graph_rss_start_kib",
        "rss_peak_kib": "source_graph_rss_peak_kib",
        "rss_end_kib": "source_graph_rss_end_kib",
        "ir_bytes": "source_graph_ir_bytes",
        "cache_bytes": "source_graph_cache_bytes",
        "cache_entry_count": "source_graph_cache_entry_count",
        "cache_peak_entry_count": "source_graph_cache_peak_entry_count",
        "cache_peak_bytes": "source_graph_cache_peak_bytes",
        "cache_eviction_count": "source_graph_cache_eviction_count",
        "cache_oversize_bypass_count": ("source_graph_cache_oversize_bypass_count"),
        "frontend_launch_count": "source_graph_frontend_launch_count",
        "semantic_session_hit_count": (
            "source_graph_semantic_session_hit_count"
        ),
        "semantic_session_miss_count": (
            "source_graph_semantic_session_miss_count"
        ),
        "semantic_session_restart_count": (
            "source_graph_semantic_session_restart_count"
        ),
        "semantic_session_eviction_count": (
            "source_graph_semantic_session_eviction_count"
        ),
        "disk_lookup_wall_ms": "source_graph_disk_lookup_ms",
        "disk_read_wall_ms": "source_graph_disk_read_ms",
        "disk_validate_wall_ms": "source_graph_disk_validate_ms",
        "disk_publish_wall_ms": "source_graph_disk_publish_ms",
        "disk_write_wall_ms": "source_graph_disk_write_ms",
        "disk_eviction_wall_ms": "source_graph_disk_eviction_ms",
        "disk_hit_count": "source_graph_disk_hit_count",
        "disk_miss_count": "source_graph_disk_miss_count",
        "disk_corrupt_count": "source_graph_disk_corrupt_count",
        "disk_build_skip_count": "source_graph_disk_build_skip_count",
        "disk_bytes_read": "source_graph_disk_bytes_read",
        "disk_bytes_written": "source_graph_disk_bytes_written",
        "disk_entry_count": "source_graph_disk_entry_count",
        "disk_bytes": "source_graph_disk_bytes",
        "disk_eviction_count": "source_graph_disk_eviction_count",
    }
    for source_name, public_name in mapping.items():
        if source_name in aggregate:
            operation_metrics.set_value(public_name, aggregate[source_name])


def _blocked_source_graph_receipt(
    adapter_status: str,
    *,
    code: str,
    stage: str,
    adapter: dict | None = None,
    adapter_wall_ms: float | None = None,
) -> dict:
    return {
        "adapter_status": adapter_status,
        "adapter": adapter,
        "blocker": {"code": code, "stage": stage},
        "metrics": _source_graph_metrics_dict(adapter_wall_ms=adapter_wall_ms),
        "fallback_used": False,
    }


def _source_graph_receipt_from_prepare(
    plan,
    outcome,
    *,
    adapter_wall_ms: float,
) -> dict:
    entry = outcome.entry
    coverage = entry.ir.coverage if entry is not None else None
    receipt = {
        "adapter_status": "ready",
        "adapter": plan.receipt.to_dict(),
        "prepare_status": outcome.status.value,
        "effective_timeout_sec": outcome.effective_timeout_sec,
        "cache_disposition": outcome.metrics.cache_disposition.value,
        "flight_disposition": outcome.metrics.flight_disposition.value,
        "coverage_status": (entry.coverage_status.value if entry is not None else None),
        "coverage_files_total": coverage.files_total if coverage is not None else 0,
        "coverage_files_projected": (
            coverage.files_projected if coverage is not None else 0
        ),
        "coverage_diagnostic_count": (
            coverage.diagnostic_count if coverage is not None else 0
        ),
        "coverage_blocking_diagnostic_count": (
            coverage.blocking_diagnostic_count if coverage is not None else 0
        ),
        "coverage_gap_count": len(coverage.gaps) if coverage is not None else 0,
        "coverage_gap_codes": (
            list(entry.artifact_scope_receipt.gap_codes) if entry is not None else []
        ),
        "objective_exclusions": list(
            plan.request.scope.coverage_boundary.objective_exclusions
        ),
        "ir_fingerprint_sha256": (
            entry.ir_fingerprint_sha256 if entry is not None else None
        ),
        "build_key_sha256": outcome.build_key.digest,
        "cache_lookup_reason": outcome.cache_lookup_reason.value,
        "artifact_fingerprint_sha256": source_artifact_fingerprint(entry) if entry and getattr(entry, "archive", None) else outcome.build_key.digest,
        "selected_artifact_fingerprint_sha256": (
            source_artifact_fingerprint(entry) if entry is not None else None
        ),
        "query_fingerprint_sha256": compute_source_graph_query_key(
            plan.request.query_identity
        ).digest,
        "compile_fingerprint_sha256": (
            plan.request.identity.compile_inputs.fingerprint
        ),
        "metrics": _source_graph_metrics_dict(
            adapter_wall_ms=adapter_wall_ms,
            prepare_metrics=outcome.metrics,
        ),
        "fallback_used": False,
    }
    if coverage and coverage.gaps:
        from src.compile_dependency_diagnostics import frontend_dependencies
        dependencies = frontend_dependencies(coverage.gaps)
        if dependencies:
            receipt["missing_dependencies"] = dependencies
    if (
        outcome.metrics.disk_validation_outcome != "disabled"
        or outcome.metrics.cache_tier.value != "build"
    ):
        receipt["cache_tier"] = outcome.metrics.cache_tier.value
    if outcome.metrics.disk_validation_outcome != "disabled":
        receipt.update(
            {
                "disk_validation_outcome": outcome.metrics.disk_validation_outcome,
            }
        )
    if outcome.metrics.cache_tier.value == "handoff":
        receipt["artifact_reuse"] = "session_handoff"
    elif outcome.metrics.cache_tier.value == "disk":
        receipt["artifact_reuse"] = "disk_exact_hit"
    elif outcome.metrics.cache_disposition.value == "hit_exact":
        receipt["artifact_reuse"] = "exact_hit"
    elif outcome.metrics.cache_disposition.value == "hit_superset":
        receipt["artifact_reuse"] = "dominating_hit"
    elif outcome.metrics.flight_disposition.value == "coalesced":
        receipt["artifact_reuse"] = "coalesced_build"
    elif outcome.metrics.cache_disposition.value == "bypass_incomplete_key":
        receipt["artifact_reuse"] = "bypass_incomplete"
    elif outcome.metrics.cache_disposition.value == "bypass_capacity":
        receipt["artifact_reuse"] = "bypass_capacity"
    else:
        receipt["artifact_reuse"] = "cold"
    if outcome.scope_match is not None:
        receipt["scope_match"] = {
            "relation": outcome.scope_match.relation.value,
            "reusable": outcome.scope_match.reusable,
            "complete_for_request": outcome.scope_match.complete_for_request,
            "reason": outcome.scope_match.reason,
        }
    if getattr(entry, "archive", None):
        from src.archive_connectivity import archive_receipt
        receipt.update(archive_receipt(entry, outcome.metrics.cache_tier.value, outcome.metrics.actual_build_count))
    if outcome.blocker is not None:
        receipt["blocker"] = outcome.blocker.to_dict(include_message=False)
    return receipt


def _merge_source_graph_query_receipt(
    receipt: dict,
    query: dict,
    *,
    query_wall_ms: float,
) -> None:
    if receipt.get("source_graph_path") and "query_gaps" in query:
        receipt.update(query_gaps=query["query_gaps"], query_gap_count=query["query_gap_count"])
    receipt["query_status"] = query.get("status")
    receipt["query_confidence"] = query.get("confidence")
    receipt["query_match_count"] = int(query.get("match_count", 0))
    receipt["traversed_binding_edges"] = int(query.get("traversed_binding_edges", 0))
    receipt["max_depth"] = query.get("max_depth")
    for field in (
        "queried_bit_count",
        "resolved_bit_count",
        "unresolved_bit_count",
        "constant_bit_count",
        "multi_driver_bit_count",
    ):
        if field in query:
            receipt[field] = int(query[field])
    for field in (
        "path_edge_count",
        "traversed_edge_count",
        "visited_state_count",
        "inspected_edge_count",
        "structural_driver_count",
        "inspected_assignment_count",
        "retained_evidence_count",
        "assignment_limit",
        "evidence_limit",
        "assignment_truncated",
        "evidence_truncated",
        "state_limit",
        "edge_limit",
        "match_limit",
        "frontier_limit",
        "state_truncated",
        "edge_truncated",
        "match_truncated",
        "frontier_truncated",
        "query_truncated",
        "traversal_limit",
        "output_limit",
        "traversal_truncated",
        "output_truncated",
        "endpoint_alias_equivalent",
        "expand_assigns",
    ):
        if field in query:
            receipt[field] = query[field]
    claim_semantics = query.get("claim_semantics")
    if isinstance(claim_semantics, dict):
        receipt["claim_semantics"] = dict(claim_semantics)
    receipt["coverage_status"] = query.get("coverage_status")
    receipt["coverage_gap_codes"] = sorted(
        {
            *receipt.get("coverage_gap_codes", []),
            *query.get("unresolved_boundary_codes", []),
        }
    )
    receipt["metrics"]["query_wall_ms"] = max(query_wall_ms, 0.0)


def _mark_source_graph_hierarchy_scope_gap(receipt: dict) -> None:
    """Upgrade a deferred ancestor prefix after the IR rejects its root."""

    gap_code = "hierarchy_ancestor_chain_truncated"
    adapter = receipt.get("adapter")
    if isinstance(adapter, dict):
        adapter["gap_codes"] = sorted({*adapter.get("gap_codes", []), gap_code})
        scope = adapter.get("scope")
        if isinstance(scope, dict):
            resolution = scope.get("hierarchy_resolution")
            if isinstance(resolution, dict):
                resolution["status"] = "truncated"
                deferred = int(resolution.get("deferred_endpoint_count", 0))
                truncated = int(resolution.get("truncated_endpoint_count", 0))
                if deferred > 0:
                    resolution["deferred_endpoint_count"] = deferred - 1
                    truncated += 1
                resolution["truncated_endpoint_count"] = max(truncated, 1)
                resolution["query_confirmed_missing_intermediate_scope"] = True
    receipt["coverage_status"] = "inconclusive"
    receipt["coverage_gap_codes"] = sorted(
        {*receipt.get("coverage_gap_codes", []), gap_code}
    )
    receipt["coverage_gap_count"] = len(receipt["coverage_gap_codes"])


def _finalize_public_connectivity_status(
    *,
    backend_status: dict,
    selected_backend: str,
    actual_backend: str,
    attempts: list[dict],
    fallback_reason: str | None,
    npi_backend,
    npi_execution: dict | None,
    source_graph_receipt: dict | None,
    npi_kdb_status: dict | None = None,
) -> dict:
    if (
        backend_status.get("connectivity_route") == "source_graph"
        and actual_backend != "verdi_npi"
    ):
        legacy_skip_reasons = {
            "npi_backend_initialization_failed",
            "npi_kdb_unavailable",
        }
        attempts = [
            (
                _backend_attempt(
                    "verdi_npi",
                    "skipped",
                    reason=_NPI_SKIPPED_BY_POLICY,
                )
                if attempt.get("backend") == "verdi_npi"
                and attempt.get("reason") in legacy_skip_reasons
                else attempt
            )
            for attempt in attempts
        ]
        if fallback_reason in legacy_skip_reasons:
            fallback_reason = _NPI_SKIPPED_BY_POLICY

    status = dict(backend_status)
    status.pop("_npi_selection_reason", None)
    status["backend"] = selected_backend
    status["selected_backend"] = selected_backend
    # The singular field names the preferred backend whose failure/blocker
    # caused a final Static fallback.  ``attempted_backends`` retains the full
    # ordered chain, including the final Static recomputation.
    attempted_backend = actual_backend
    if actual_backend == "static":
        attempted_backend = next(
            (
                attempt["backend"]
                for attempt in reversed(attempts)
                if attempt["backend"] != "static"
            ),
            actual_backend,
        )
    status["attempted_backend"] = attempted_backend
    status["attempted_backends"] = attempts
    status["actual_backend"] = actual_backend
    # Every successful public driver/load/path return reaches this helper only
    # after its payload has passed the backend-specific provenance check.  Make
    # that existing guarantee explicit for the non-X-trace tools too.
    status["single_backend_provenance"] = True
    if fallback_reason:
        status["fallback_reason"] = fallback_reason
    else:
        status.pop("fallback_reason", None)
    if source_graph_receipt is not None:
        status["source_graph"] = source_graph_receipt
    if isinstance(npi_execution, dict):
        for key in ("execution_mode", "scheduler_status", "worker_status"):
            if key in npi_execution:
                status[key] = npi_execution[key]
    elif (
        npi_backend is not None
        and getattr(npi_backend, "execution_mode", None) == "local"
    ):
        status["execution_mode"] = "local"
    if npi_kdb_status is not None:
        degraded = npi_kdb_status.get("load_quality") == "degraded"
        status["kdb_degraded"] = degraded
        if degraded:
            status["kdb_validation_status"] = "elaboration_error"
            if "error_count" in npi_kdb_status:
                status["kdb_error_count"] = npi_kdb_status["error_count"]
            if "error_log" in npi_kdb_status:
                status["kdb_error_log"] = npi_kdb_status["error_log"]
    if "kdb_load_status" in status:
        if any(a.get("reason") in {"npi_load_failed", "npi_lsf_npi_unavailable"} for a in attempts):
            status["kdb_load_status"] = "failed"
        elif npi_kdb_status is not None or actual_backend == "verdi_npi":
            status["kdb_load_status"] = "loaded"
    if actual_backend == "verdi_npi" and not status.get("kdb_degraded"):
        status["parser_match"] = "exact"
    return status


async def _call_public_connectivity_operation(
    backend,
    *,
    operation: str,
    args: dict,
    simulator: str,
) -> dict:
    if operation == "driver":

        def query():
            return backend.find_driver(
                signal_path=args["signal_path"],
                wave_path=args["wave_path"],
                compile_log=args["compile_log"],
                top_hint=args.get("top_hint"),
                recursive=args.get("recursive", False),
                max_depth=args.get("max_depth", 10),
                simulator=simulator,
            )
    else:

        def query():
            return backend.find_loads(
                signal_path=args["signal_path"],
                compile_log=args["compile_log"],
                top_hint=args.get("top_hint"),
                max_depth=args.get("max_depth", 1) if backend.name == "source_graph" else 1,
                **({"target_limit": args["target_limit"]} if backend.name == "source_graph" and
                   "target_limit" in args else {}),
                include_expr=args.get("include_expr", True),
                kind_filter=args.get("kind_filter"),
                simulator=simulator,
                **({"activity_candidates": True} if backend.name in {"verdi_npi", "source_graph"} and
                    ("check_at_time_ps" in args or "state_observation" in args or "change_window" in args
                     or backend.name == "verdi_npi" and ("target_limit" in args or args.get("max_depth", 1) != 1))
                    else {}),
            )

    if backend.name in {"static", "source_graph"}:
        raw = await _run_in_cancellable_thread(query)
    else:
        raw = await _call_connectivity_backend(backend, query)
    if not isinstance(raw, dict):
        raise TypeError("connectivity backend result must be a mapping")
    if operation == "loads" and "enumeration" not in raw and (
            args.get("max_depth", 1) != 1 or "target_limit" in args or "change_window" in args):
        raw["enumeration"] = dict(returned_count=len(raw.get("loads", ())), output_limit=256,
                                  output_truncated=False, search_exhaustive=False,
                                  incomplete_reasons=["coverage_incomplete"])
    if operation == "loads" and "enumeration" in raw:
        enumeration = raw["enumeration"]
        depth = args.get("_requested_load_depth", args.get("max_depth", 1))
        enumeration["requested_depth"] = depth
        if raw.get("backend", backend.name) != "source_graph":
            loads = raw.get("loads", [])
            from src.connectivity_backend import limit_direct_load_targets
            native = raw.get("backend", backend.name) == "verdi_npi"
            count, limited, unresolved = limit_direct_load_targets(
                loads, native=native, limit=args.get("target_limit"))
            if limited:
                enumeration["output_truncated"] = True
                enumeration["incomplete_reasons"].append("target_limit")
            if depth != 1:
                enumeration["incomplete_reasons"].append("backend_direct_only")
            unresolved_census = native and unresolved and any(
                key in args for key in ("target_limit", "change_window", "check_at_time_ps", "state_observation"))
            if unresolved_census and "coverage_incomplete" not in enumeration["incomplete_reasons"]:
                enumeration["incomplete_reasons"].append("coverage_incomplete")
            if depth != 1 or limited or unresolved_census:
                enumeration["search_exhaustive"] = False
                raw["completeness"] = ("approximate" if raw.get("backend", backend.name) == "verdi_npi"
                                       and loads else "shallow_only")
                if raw.get("claim_semantics"):
                    raw["claim_semantics"].update(exhaustive_search=False, negative_claim_allowed=False)
            enumeration.update(distinct_target_count=None if unresolved and not count else count,
                               returned_count=len(loads))
    if operation == "loads" and "change_window" in args and raw.get("backend", backend.name) == backend.name:
        from src.load_changes import attach
        await attach(sys.modules[__name__], raw, backend, args)
    if operation == "loads" and raw.get("backend", backend.name) == backend.name and (
            "check_at_time_ps" in args or "state_observation" in args):
        from src.load_activity import attach
        await attach(sys.modules[__name__], raw, backend, args, simulator)
    elif operation == "loads":
        for load in raw.get("loads", ()):
            load.pop("_activity_candidates", None)
    return raw


def _source_graph_backend_for_plan(entry, plan):
    """Create a backend and attach optional query-local hierarchy evidence."""

    backend = SourceGraphConnectivityBackend(entry)
    configure = getattr(backend, "set_unprojected_instance_candidates", None)
    if callable(configure):
        configure(plan.unprojected_instance_candidates)
    return backend


async def _execute_source_graph_connectivity_plan(
    *,
    plan,
    config,
    operation: str,
    args: dict,
    simulator: str,
    adapter_wall_ms: float,
) -> dict:
    """Prepare and query exactly one Source Graph artifact attempt."""

    assert plan.request is not None
    operation_metrics.set_value("source_graph_phase", "prepare")
    try:
        runtime = get_source_graph_runtime(config)
        outcome = await runtime.prepare(
            plan.request,
            timeout_seconds=config.timeout_sec,
        )
    except OperationCancelled as exc:
        raise asyncio.CancelledError from exc
    except RuntimeError:
        outcome = None
        reason = "source_graph_runtime_config_changed"
    except Exception:  # noqa: BLE001
        outcome = None
        reason = "source_graph_prepare_failed"
    if outcome is None:
        receipt = _blocked_source_graph_receipt(
            "ready",
            code=reason,
            stage="runtime_prepare",
            adapter=plan.receipt.to_dict(),
            adapter_wall_ms=adapter_wall_ms,
        )
        receipt["prepare_status"] = "build_failed"
        receipt["effective_timeout_sec"] = config.timeout_sec
        receipt["build_key_sha256"] = compute_source_graph_build_key(
            plan.request
        ).digest
        receipt["compile_fingerprint_sha256"] = (
            plan.request.identity.compile_inputs.fingerprint
        )
        return {
            "outcome": None,
            "receipt": receipt,
            "result": None,
            "query": None,
            "frontiers": (),
            "reason": reason,
        }

    _record_source_graph_prepare_metrics(outcome)
    receipt = _source_graph_receipt_from_prepare(
        plan,
        outcome,
        adapter_wall_ms=adapter_wall_ms,
    )
    if outcome.status is PrepareStatus.CANCELLED:
        operation_metrics.set_value("source_graph_phase", "cancelled")
        raise asyncio.CancelledError
    if outcome.status is not PrepareStatus.READY:
        return {
            "outcome": outcome,
            "receipt": receipt,
            "result": None,
            "query": None,
            "frontiers": (),
            "reason": _SOURCE_GRAPH_PREPARE_REASONS.get(
                outcome.status,
                "source_graph_prepare_failed",
            ),
        }

    assert outcome.entry is not None
    operation_metrics.set_value("source_graph_phase", "query")
    query_started = time.perf_counter()
    source_backend = _source_graph_backend_for_plan(outcome.entry, plan)
    source_result = None
    query_receipt = None
    frontiers: tuple[str, ...] = ()
    try:
        source_result = await _call_public_connectivity_operation(
            source_backend,
            operation=operation,
            args=args,
            simulator=simulator,
        )
        query_receipt = source_result.pop("_source_graph_query_receipt")
        raw_frontiers = query_receipt.pop("expansion_frontiers", ())
        if isinstance(raw_frontiers, list) and all(
            isinstance(item, str) for item in raw_frontiers
        ):
            frontiers = tuple(dict.fromkeys(raw_frontiers))
        reason = "source_graph_coverage_inconclusive"
    except OperationCancelled as exc:
        raise asyncio.CancelledError from exc
    except SourceGraphQueryBlocked as exc:
        reason = f"source_graph_{exc.code}"
        if exc.code == "instance_not_in_projected_scope":
            _mark_source_graph_hierarchy_scope_gap(receipt)
    except (KeyError, ValueError):
        reason = "source_graph_query_target_unresolved"
    except Exception:  # noqa: BLE001
        reason = "source_graph_query_failed"
    query_wall_ms = (time.perf_counter() - query_started) * 1000.0
    operation_metrics.set_value("source_graph_query_ms", query_wall_ms)
    if query_receipt is not None:
        _merge_source_graph_query_receipt(
            receipt,
            query_receipt,
            query_wall_ms=query_wall_ms,
        )
    else:
        receipt["blocker"] = {
            "code": reason.removeprefix("source_graph_"),
            "stage": "query",
        }
        receipt["metrics"]["query_wall_ms"] = query_wall_ms
    return {
        "outcome": outcome,
        "receipt": receipt,
        "result": source_result,
        "query": query_receipt,
        "frontiers": frontiers,
        "reason": reason,
    }


def build_source_graph_plan(**kwargs):
    """Select the first artifact behind the historical Source Graph stage.

    The server-level stage name is intentionally stable for tracked route-order
    audits. The adapter implementation now applies the bounded initial-scope
    policy before falling back to its exact-ancestor plan.
    """

    return build_source_graph_initial_plan(**kwargs)


async def _bind_wave_design_root(args, simulator, signal_key="signal_path"):
    """Metadata under the wave lock; current compile identity outside it."""
    from src.wave_design_binding import bind_root
    if not args.get("wave_path") or not str(args.get(signal_key, "")).startswith("TOP."):
        return None
    prepared = args.get("_prepared_design") or args.get("_native_query")
    if args.get("_archive") is not None:
        compile_result = args["_archive"].compile_result
    elif prepared is not None:
        compile_result = prepared.context.compile_result()
        if compile_result is None:
            from src.wave_design_binding import bind_kdb_root
            from src.hierarchy_source_ir import HierarchyQueryBudget
            remaining = prepared.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            if not getattr(prepared, "top_proven", False):
                proof = await _query_prepared_hierarchy(prepared, "find_tb_instance",
                    {"path": prepared.context.selected_top}, HierarchyQueryBudget(timeout_sec=remaining))
                hits = proof.get("hits", ())
                if (len(hits) != 1 or hits[0]["path"] != prepared.context.selected_top
                        or hits[0].get("parent") is not None or proof.get("facts_origin") != "verdi_npi"):
                    raise ValueError("wave_design_mapping_requires_native_top_proof")
                prepared.top_proven = True
            return await _run_in_wave_thread(args["wave_path"], lambda: bind_kdb_root(
                _get_parser(args["wave_path"]), args[signal_key], kdb_top=prepared.context.selected_top))
    else:
        bound = args.get("_bound_context")
        hierarchy, _ = ((bound.hierarchy, bound.snapshot) if bound is not None
                        else _resolve_hierarchy_context(args["compile_log"], simulator))
        if hierarchy is None:
            return None
        compile_result = hierarchy["compile_result"]
    return await _run_in_wave_thread(args["wave_path"], lambda: bind_root(
        _get_parser(args["wave_path"]), args[signal_key], compile_result,
        top_hint=args.get("top_hint")))


async def _attach_driver_dependencies(result, backend, args, simulator):
    """Extra one-hop evidence must come from the already selected backend.

    Semantic work stays outside the wave lock. Failure of this optional query
    never changes the selected driver backend or overwrites its positive facts.
    """
    dependencies = args.get('include_dependencies', False)
    checking = 'check_at_time_ps' in args
    observing = 'state_observation' in args
    if not dependencies and not checking and not observing:
        return
    from src.driver_dependencies import inventory, unavailable, LIMITS
    from src.driver_consistency import check_driver, unavailable as check_unavailable
    from src.state_observation import observe_state, resolve_request, unavailable as state_unavailable
    from src.scope_metadata import ScopeIdentityChanged, file_identity
    at = (args['_driver_check_time_ps'] if '_driver_check_time_ps' in args else
          _resolve_time(args['check_at_time_ps']) if checking else 0)
    phase = args.get('check_sample_phase', 'after')
    state_request = (args.get('_state_observation') or
                     resolve_request(args['state_observation'], _resolve_time)) if observing else None
    def missing_state(reason, status='unsupported'):
        return state_unavailable(backend.name, state_request['time_ps'], state_request['history_start_ps'],
                                 state_request['sample_phase'], reason, status=status)
    reason = ('testbench_driven' if result.get('driver_status') == 'testbench_driven'
              else 'dynamic_evidence_unavailable')
    context = unavailable(backend.name, reason)
    dependencies_ready = False
    check_context = check_unavailable(backend.name, at, phase, reason) if checking else None
    state_context = missing_state(reason) if observing else None
    if backend.name not in {'source_graph', 'verdi_npi'} or reason == 'testbench_driven':
        if dependencies:
            result['dependency_context'] = context
        if checking:
            result['runtime_check'] = check_context
        if observing:
            result['state_update_context'] = state_context
        return
    deadline = time.monotonic() + LIMITS['timeout_sec']
    for owner in (backend, args.get('_native_query'), args.get('_prepared_design')):
        remaining_deadline = getattr(owner, '_request_deadline', None) or getattr(owner, 'deadline', None)
        if remaining_deadline is not None:
            deadline = min(deadline, remaining_deadline)
    def query():
        return backend.get_dynamic_step(signal_path=args['signal_path'],
            compile_log=args['compile_log'], top_hint=args.get('top_hint'), simulator=simulator,
            **({'include_dependency_candidates': True} if backend.name == 'verdi_npi' and (dependencies or observing) else {}))
    try:
        async with asyncio.timeout(max(0, deadline - time.monotonic())):
            wave_identity = file_identity(args['wave_path']) if checking or observing else None
            step = (await _run_in_cancellable_thread(query) if backend.name == 'source_graph'
                    else await _call_connectivity_backend(backend, query))
            if step.get('backend') != backend.name:
                context = unavailable(backend.name, 'dependency_backend_mismatch')
                if checking:
                    check_context = check_unavailable(backend.name, at, phase, 'driver_check_backend_mismatch')
                if observing:
                    state_context = missing_state('state_observation_backend_mismatch')
            elif time.monotonic() >= deadline:
                context = unavailable(backend.name, 'dependency_timeout')
                if checking:
                    check_context = check_unavailable(backend.name, at, phase, 'driver_check_timeout', status='inconclusive')
                if observing:
                    state_context = missing_state('state_observation_timeout', 'inconclusive')
            else:
                entry = getattr(backend, '_entry', None)
                if dependencies:
                    context = await _run_in_wave_thread(args['wave_path'], lambda: inventory(
                        step, _get_parser(args['wave_path']), binding=args.get('_wave_design_binding'),
                        engine=entry.query_engine if entry else None, deadline=deadline))
                    dependencies_ready = True
                if checking or observing:
                    if (result.get('traversal') or {}).get('search_exhaustive') is False:
                        step = {**step, 'complete': False,
                                'gaps': [*step.get('gaps', ()), 'driver_set_incomplete']}
                    anchor = getattr(backend, '_bound_kdb_anchor', None)
                    artifact = ((getattr(entry, 'archive', None) or {}).get('artifact_id')
                                or getattr(entry, 'ir_fingerprint_sha256', None) or getattr(anchor, 'identity_sha256', None))
                if checking:
                    check_context = await _run_in_wave_request(args['wave_path'], lambda: check_driver(
                        step, _get_parser(args['wave_path']), at=at, phase=phase,
                        binding=args.get('_wave_design_binding'), engine=entry.query_engine if entry else None,
                        deadline=deadline, expected_identity=wave_identity, artifact_sha256=artifact))
                if observing:
                    anchor = getattr(backend, '_bound_kdb_anchor', None)
                    state_context = await _run_in_wave_request(args['wave_path'], lambda: observe_state(
                        step, _get_parser(args['wave_path']), at=state_request['time_ps'],
                        start=state_request['history_start_ps'], phase=state_request['sample_phase'],
                        binding=args.get('_wave_design_binding'), engine=entry.query_engine if entry else None,
                        deadline=deadline, expected_identity=wave_identity,
                        artifact_sha256=artifact or getattr(anchor, 'identity_sha256', None)))
    except (OperationCancelled, KdbBindingChanged, ExecutionBindingChanged, CaptureAborted, ScopeIdentityChanged):
        raise
    except TimeoutError:
        if not dependencies_ready:
            context = unavailable(backend.name, 'dependency_timeout')
        if checking:
            check_context = check_unavailable(backend.name, at, phase, 'driver_check_timeout', status='inconclusive')
        if observing:
            state_context = missing_state('state_observation_timeout', 'inconclusive')
    except Exception:
        if not dependencies_ready:
            context = unavailable(backend.name, 'dependency_query_failed')
        if checking:
            check_context = check_unavailable(backend.name, at, phase, 'driver_check_query_failed', status='inconclusive')
        if observing:
            state_context = missing_state('state_observation_query_failed', 'inconclusive')
    if (result.get('traversal') or {}).get('search_exhaustive') is False:
        context['complete'] = False
        context['gaps'] = sorted(set(context['gaps']) | {'driver_set_incomplete'})
    if dependencies:
        result['dependency_context'] = context
    if checking:
        result['runtime_check'] = check_context
    if observing:
        result['state_update_context'] = state_context


def _select_prepared_backend(entry, deferred, *, rebuild_source_graph=False):
    """Use the handle's fixed candidate and policy without a new probe."""
    from src.connectivity_backend import select_backend
    binding = entry.binding
    binding.require_policy_current()
    status = binding.backend_status(npi_failure=entry.npi_failure)
    status["connectivity_route"] = (
        "source_graph" if entry.context.backend_preference == "source" else binding.route.mode
    )
    if rebuild_source_graph:
        status["connectivity_route"] = "source_graph"
        return deferred, status, "npi_skipped_by_policy"
    if binding.route.error_code:
        status["connectivity_route_error"] = binding.route.error_code
    if not binding.npi_candidate or entry.npi_failure is not None:
        return deferred, status, None
    try:
        backend = select_backend(status, fallback=deferred)
    except (OperationCancelled, KdbBindingChanged, ExecutionBindingChanged, CaptureAborted,
            design_context_runtime.ContextUnavailable, TimeoutError):
        raise
    except Exception:
        return deferred, status, "npi_backend_initialization_failed"
    if getattr(backend, "name", None) == "verdi_npi":
        if getattr(entry, "native", False):
            if hasattr(backend, "bind_native_inputs"):
                backend.bind_native_inputs(entry.context)
            elif entry.context.compile_result_json is not None:
                backend.bind_compile_context(entry.context.compile_result())
            else:
                raise ValueError("backend lacks native input binding")
        else:
            backend.bind_compile_context(entry.context.compile_result())
        backend.bind_kdb_anchor(binding.anchor)
        if getattr(entry, "native", False):
            backend._request_deadline = entry.deadline
            backend._native_metrics = entry.metrics
    return backend, status, None


async def _query_prepared_source(*, operation, args, simulator, config):
    """Shared on-demand source route; every result belongs to one artifact."""
    from src.prepared_source_connectivity import (
        SourceQueryBudget, build_prepared_source_plan, semantic_expansion_root,
    )
    from src.source_graph_contract import SemanticScopeSearch

    context = args["_prepared_design"].context
    budget = SourceQueryBudget(args["_design_query_started"] + args.get("timeout_sec", 30))
    async def validate_execution():
        budget.remaining()
        if (get_source_graph_execution_config() != config
                or args.get("_prepared_source_execution", config) != config):
            raise ExecutionBindingChanged()
        await _validate_design_binding(args["_prepared_design"].binding,
                                       timeout_sec=min(5, budget.remaining()))

    await validate_execution()
    if operation == "path":
        budget.edges = 4096
    worker_cap = min(config.timeout_sec, args.get("timeout_sec", 30))
    signals = ((args["from_signal"], args["to_signal"]) if operation == "path"
               else (args["signal_path"],))
    started = time.perf_counter()
    budget.remaining()
    plan = await _run_in_cancellable_thread(lambda: build_prepared_source_plan(
        context=context, operation=operation, args=args, config=config, full_design=True))
    receipt = _blocked_source_graph_receipt("blocked", code="source_context_unavailable", stage="target_scope")
    reason = "source_graph_context_unavailable"
    result = None
    attempts, aggregate = [], {}
    for depth in range(3):
        budget.remaining()
        await validate_execution()
        await _validate_design_source(context, timeout_sec=min(30, budget.remaining()))
        if plan.status is AdapterStatus.BLOCKED:
            if "limit" in plan.receipt.blocker.code or "budget" in plan.receipt.blocker.code:
                raise CaptureAborted("source_scope_limit")
            reason = "source_graph_" + plan.receipt.blocker.code
            receipt = _blocked_source_graph_receipt("blocked", code=plan.receipt.blocker.code,
                stage=plan.receipt.blocker.stage, adapter=plan.receipt.to_dict())
            break
        attempts.append(compute_source_graph_build_key(plan.request).digest)
        with anyio.fail_after(budget.remaining()):
            outcome = await get_source_graph_runtime(config).prepare(plan.request, timeout_seconds=worker_cap)
        budget.remaining()
        await validate_execution()
        if outcome.status is PrepareStatus.CANCELLED:
            raise asyncio.CancelledError
        if outcome.status is PrepareStatus.TIMED_OUT:
            raise TimeoutError("source worker deadline")
        _record_source_graph_prepare_metrics(outcome)
        receipt = _source_graph_receipt_from_prepare(plan, outcome,
            adapter_wall_ms=(time.perf_counter() - started) * 1000 if depth == 0 else 0)
        if context.dependency_evidence:
            receipt["compile_evidence"] = context.dependency_evidence
        for key, value in receipt["metrics"].items():
            if key.endswith("_ms") or key in {"actual_build_count", "frontend_launch_count", "coalesced_waiter_count"}:
                aggregate[key] = aggregate.get(key, 0) + value
        if outcome.status is not PrepareStatus.READY:
            if outcome.blocker is not None and outcome.blocker.code == "semantic_scope_budget_exceeded":
                raise CaptureAborted("source_scope_limit")
            reason = _SOURCE_GRAPH_PREPARE_REASONS.get(outcome.status, "source_graph_prepare_failed")
            result = None
            break
        budget.account_projection(outcome.entry)
        if dict(outcome.entry.ir.metadata).get("semantic_scope_limited") == "1":
            raise CaptureAborted("source_scope_limit")
        backend = _source_graph_backend_for_plan(outcome.entry, plan)
        backend.query_budget = budget
        query_started = time.perf_counter()
        budget.remaining()
        try:
            with anyio.fail_after(budget.remaining()):
                result = (await _call_signal_path_backend(backend, args=args, simulator=simulator)
                          if operation == "path" else await _call_public_connectivity_operation(
                              backend, operation=operation, args=args, simulator=simulator))
        except SourceGraphQueryBlocked as exc:
            reason = "source_graph_" + exc.code
            receipt["blocker"] = {"code": exc.code, "stage": "query"}
            result = None
            break
        budget.remaining()
        await validate_execution()
        result["backend"] = backend.name
        query = result.pop("_source_graph_query_receipt")
        _merge_source_graph_query_receipt(receipt, query, query_wall_ms=(time.perf_counter() - query_started) * 1000)
        aggregate["query_wall_ms"] = aggregate.get("query_wall_ms", 0) + receipt["metrics"]["query_wall_ms"]
        budget.account_query(query)
        receipt.update(final_artifact_fingerprint_sha256=source_artifact_fingerprint(outcome.entry),
                       single_artifact_provenance=True, final_artifact_scope_match=True)
        reason = "source_graph_coverage_inconclusive"
        found = query.get("status") == "found"
        frontiers = tuple(query.get("expansion_frontiers", ()))
        limited = dict(outcome.entry.ir.metadata).get("semantic_scope_limited") == "1"
        truncated = any(query.get(key, False) for key in (
            "query_truncated", "state_truncated", "edge_truncated", "assignment_truncated",
            "evidence_truncated", "frontier_truncated", "traversal_truncated", "output_truncated"))
        if outcome.entry.archive or found or query.get("coverage_status") == "complete":
            break
        if budget.exhausted or limited or truncated:
            receipt["blocker"] = {"code": "source_query_budget_exceeded", "stage": "query"}
            reason = "source_graph_source_query_budget_exceeded"
            break
        if depth == 2 or (operation != "path" and not frontiers):
            break
        root = await _run_in_cancellable_thread(
            lambda: semantic_expansion_root(outcome.entry, (*signals, *frontiers)))
        if root is None:
            break
        budget.remaining()
        await validate_execution()
        await _validate_design_source(context, timeout_sec=min(30, budget.remaining()))
        plan = await _run_in_cancellable_thread(lambda: build_prepared_source_plan(
            context=context, operation=operation, args=args, config=config, base=plan,
            search=SemanticScopeSearch(roots=(root,), depth=depth + 1,
                                       max_instances=budget.instances, max_members=budget.members)))
        # No prefix facts survive into a different artifact.
        result = None
    budget.remaining()
    receipt.update(artifact_attempt_count=len(attempts), scope_expansion_count=max(0, len(attempts)-1),
                   attempted_artifact_fingerprints_sha256=attempts,
                   request_timeout_sec=args.get("timeout_sec", 30),
                   request_remaining_sec=budget.remaining(),
                   semantic_instances_charged=64-budget.instances,
                   semantic_members_charged=4096-budget.members)
    receipt.setdefault("metrics", {}).update(aggregate)
    if result is None:
        if operation == "path":
            from src.connectivity_backend import StaticConnectivityBackend
            backend = StaticConnectivityBackend()
            backend.bind_compile_context(context.compile_result())
            budget.remaining()
            result = await _call_signal_path_backend(backend, args=args, simulator=simulator)
            result["backend"] = backend.name
            receipt["fallback_used"] = True
        elif reason == "source_graph_dependency_blocked" and not args.get("allow_bounded_bootstrap"):
            # The caller owns the whole-result Static recomputation and its receipt.
            await validate_execution()
            return None, receipt, reason
        else:
            claims = {"positive_fact_confidence": None, "target_bit_coverage": "none",
                      "global_coverage_status": "inconclusive", "exhaustive_search": False,
                      "exclusive_driver_proved": False if operation == "driver" else None,
                      "negative_claim_allowed": False}
            result = {"signal_path": args["signal_path"], "backend": "source_graph",
                      "resolved_rtl_name": args["signal_path"].rsplit(".", 1)[-1],
                      "claim_semantics": claims, "unsupported_reason": reason}
            if operation == "driver":
                result.update(wave_path=args["wave_path"], driver_status="unknown", confidence="unverified",
                              recursive=args.get("recursive", False))
            else:
                result.update(loads=[], completeness="shallow_only")
    elif operation == "driver" and result.get("driver_status") in {"resolved", "partial"}:
        await _attach_driver_dependencies(result, backend, args, simulator)
    budget.remaining()
    await validate_execution()
    return _strip_connectivity_internal_receipts(result), receipt, reason


async def _route_public_connectivity(
    *,
    operation: str,
    args: dict,
    simulator: str,
) -> tuple[dict, dict]:
    """Route one public driver/load request without mixed provenance."""

    if args.get("_archive") is not None:
        return await args["_archive"].connectivity(sys.modules[__name__], operation, args, simulator)
    from src.connectivity_backend import (  # noqa: PLC0415
        DeferredConnectivityFallbackBackend,
        StaticConnectivityBackend,
        select_backend,
    )

    bound = args.get("_bound_context")
    prepared = args.get("_prepared_design") or args.get("_native_query")
    deferred = DeferredConnectivityFallbackBackend()
    npi_selection_reason: str | None = None
    if prepared is not None:
        npi_backend, backend_status, npi_selection_reason = _select_prepared_backend(prepared, deferred, **(
            {"rebuild_source_graph": True} if args.get("rebuild_source_graph") else {}))
    else:
        backend_status = await _run_in_cancellable_thread(
            lambda: (probe_verdi_backend(bound.compile_result, compile_log_path=args["compile_log"])
                     if bound is not None else _safe_probe_backend(args["compile_log"], simulator))
        )
        try:
            npi_backend = select_backend(backend_status, fallback=deferred)
        except (OperationCancelled, KdbBindingChanged, ExecutionBindingChanged, CaptureAborted,
                design_context_runtime.ContextUnavailable, TimeoutError):
            raise
        except Exception:  # noqa: BLE001
            npi_backend = deferred
            npi_selection_reason = "npi_backend_initialization_failed"
    npi_selected = getattr(npi_backend, "name", None) == "verdi_npi"
    if bound is not None and hasattr(npi_backend, "bind_compile_context"):
        npi_backend.bind_compile_context(bound.compile_result)
    selected_backend = "verdi_npi" if npi_selected else "source_graph"
    attempts: list[dict] = []
    npi_execution: dict | None = None
    npi_kdb_status: dict | None = None
    fallback_reason: str | None = None
    probe_npi_reason = backend_status.pop("_npi_selection_reason", None)

    if npi_selected:
        try:
            npi_result = await _call_public_connectivity_operation(
                npi_backend,
                operation=operation,
                args=args,
                simulator=simulator,
            )
        except OperationCancelled as exc:
            raise asyncio.CancelledError from exc
        except (KdbBindingChanged, ExecutionBindingChanged, CaptureAborted, TimeoutError, design_context_runtime.ContextUnavailable):
            raise
        except Exception:  # noqa: BLE001
            npi_result = None
            fallback_reason = "npi_query_failed"
            attempts.append(
                _backend_attempt(
                    "verdi_npi",
                    "failed",
                    reason=fallback_reason,
                )
            )
        if npi_result is not None:
            from src.native_query import native_budget_exhausted
            positive = (_npi_driver_result_has_positive_fact(npi_result) if operation == "driver"
                        else bool(npi_result.get("loads")))
            if args.get("_native_query") is not None and native_budget_exhausted(npi_result) and not positive:
                raise design_context_runtime.ContextUnavailable("native_analysis_limit")
            npi_kdb_status = _npi_kdb_status(npi_backend)
            execution = npi_result.get("_npi_execution_status")
            if isinstance(execution, dict):
                npi_execution = dict(execution)
            if _npi_result_usable(
                npi_result,
                operation,
                kdb_status=npi_kdb_status,
            ):
                attempts.append(
                    _backend_attempt(
                        "verdi_npi",
                        "success",
                        coverage_status=(
                            "partial"
                            if _npi_result_coverage_partial(
                                npi_result,
                                operation=operation,
                                kdb_status=npi_kdb_status,
                            )
                            else None
                        ),
                    )
                )
                clean = _strip_connectivity_internal_receipts(npi_result)
                clean["backend"] = "verdi_npi"
                if operation == 'driver':
                    await _attach_driver_dependencies(clean, npi_backend, args, simulator)
                status = _finalize_public_connectivity_status(
                    backend_status=backend_status,
                    selected_backend=selected_backend,
                    actual_backend="verdi_npi",
                    attempts=attempts,
                    fallback_reason=None,
                    npi_backend=npi_backend,
                    npi_execution=npi_execution,
                    source_graph_receipt=None,
                    npi_kdb_status=npi_kdb_status,
                )
                return clean, status
            raw_reason = npi_result.get("_npi_fallback_reason")
            fallback_reason = (
                "npi_degraded_result_inconclusive"
                if _npi_kdb_degraded(kdb_status=npi_kdb_status) and not raw_reason
                else _sanitize_npi_fallback_reason(raw_reason)
            )
            attempts.append(
                _backend_attempt(
                    "verdi_npi",
                    "failed" if raw_reason else "inconclusive",
                    reason=fallback_reason,
                    coverage_status=(
                        "partial"
                        if _npi_result_coverage_partial(
                            npi_result,
                            operation=operation,
                            kdb_status=npi_kdb_status,
                        )
                        else None
                    ),
                )
            )
    else:
        fallback_reason = (
            npi_selection_reason or probe_npi_reason or "npi_kdb_unavailable"
        )
        attempts.append(
            _backend_attempt(
                "verdi_npi",
                "failed" if npi_selection_reason else (
                    "skipped" if fallback_reason in {"source_backend_requested", "npi_previous_load_failure"}
                    else "unavailable"
                ),
                reason=fallback_reason,
            )
        )

    if args.get("_native_query") is not None:
        from src.native_query import NativeFallback
        raise NativeFallback(attempts)

    config = get_source_graph_execution_config()
    source_graph_receipt: dict
    source_graph_reason: str
    bootstrap_receipt: dict | None = None
    bootstrap_active = False
    inconclusive_source: dict | None = None
    if args.get("allow_bounded_bootstrap") is True:
        existing_hierarchy, _ = ((None, "") if prepared is not None else _resolve_hierarchy_context(
            args["compile_log"], simulator
        ))
        bootstrap_active = existing_hierarchy is None
    if prepared is not None and config.enabled and config.valid:
        clean, source_graph_receipt, source_graph_reason = await _query_prepared_source(
            operation=operation, args=args, simulator=simulator, config=config)
        usable = source_graph_receipt.get("query_status") == "found"
        attempt_status = "success" if usable else "inconclusive"
        attempts.append(_backend_attempt(
            "source_graph", attempt_status if clean is not None else "blocked",
            reason=None if usable else source_graph_reason, coverage_status=source_graph_receipt.get("coverage_status")))
        if clean is not None:
            status = _finalize_public_connectivity_status(
                backend_status=backend_status, selected_backend=selected_backend, actual_backend="source_graph",
                attempts=attempts, fallback_reason=fallback_reason if usable else source_graph_reason,
                npi_backend=npi_backend if npi_selected else None, npi_execution=npi_execution,
                source_graph_receipt=source_graph_receipt, npi_kdb_status=npi_kdb_status)
            return clean, status
    elif not config.enabled:
        source_graph_reason = "source_graph_disabled"
        source_graph_receipt = _blocked_source_graph_receipt(
            "disabled",
            code=source_graph_reason,
            stage="execution_config",
        )
        if bootstrap_active:
            bootstrap_receipt = _bootstrap_blocked_receipt(
                code=source_graph_reason,
                stage="execution_config",
            )
            source_graph_receipt["bootstrap_context"] = bootstrap_receipt
        attempts.append(
            _backend_attempt("source_graph", "blocked", reason=source_graph_reason)
        )
    elif not config.valid:
        source_graph_reason = config.error_code or "source_graph_config_invalid"
        source_graph_receipt = _blocked_source_graph_receipt(
            "invalid",
            code=source_graph_reason,
            stage="execution_config",
        )
        if bootstrap_active:
            bootstrap_receipt = _bootstrap_blocked_receipt(
                code=source_graph_reason,
                stage="execution_config",
            )
            source_graph_receipt["bootstrap_context"] = bootstrap_receipt
        attempts.append(
            _backend_attempt("source_graph", "blocked", reason=source_graph_reason)
        )
    else:
        operation_metrics.set_value("source_graph_phase", "adapter")
        adapter_started = time.perf_counter()
        (
            hierarchy_result,
            hierarchy_snapshot_sha256,
            bootstrap_receipt,
            bootstrap_blocker_reason,
        ) = await _resolve_connectivity_hierarchy_context(
            args=args,
            simulator=simulator,
        )
        bootstrap_active = bootstrap_receipt is not None
        if hierarchy_result is None:
            adapter_wall_ms = (time.perf_counter() - adapter_started) * 1000.0
            operation_metrics.set_value("source_graph_adapter_ms", adapter_wall_ms)
            source_graph_reason = (
                f"source_graph_{bootstrap_blocker_reason}"
                if bootstrap_blocker_reason
                else "source_graph_hierarchy_context_unavailable"
            )
            source_graph_receipt = _blocked_source_graph_receipt(
                "blocked",
                code=source_graph_reason,
                stage="target_scope",
                adapter_wall_ms=adapter_wall_ms,
            )
            if bootstrap_receipt is not None:
                source_graph_receipt["bootstrap_context"] = bootstrap_receipt
            attempts.append(
                _backend_attempt("source_graph", "blocked", reason=source_graph_reason)
            )
        else:
            compile_result = hierarchy_result.get("compile_result")
            if not isinstance(compile_result, dict):
                adapter_wall_ms = (time.perf_counter() - adapter_started) * 1000.0
                operation_metrics.set_value("source_graph_adapter_ms", adapter_wall_ms)
                source_graph_reason = "source_graph_compile_context_unavailable"
                source_graph_receipt = _blocked_source_graph_receipt(
                    "blocked",
                    code=source_graph_reason,
                    stage="compile_manifest",
                    adapter_wall_ms=adapter_wall_ms,
                )
                if bootstrap_receipt is not None:
                    source_graph_receipt["bootstrap_context"] = bootstrap_receipt
                attempts.append(
                    _backend_attempt(
                        "source_graph", "blocked", reason=source_graph_reason
                    )
                )
            else:
                plan = await _run_in_cancellable_thread(
                    lambda: build_source_graph_plan(
                        compile_log=args["compile_log"],
                        compile_result=compile_result,
                        hierarchy_result=hierarchy_result,
                        hierarchy_snapshot_sha256=hierarchy_snapshot_sha256,
                        operation=(
                            QueryOperation.DRIVER
                            if operation == "driver"
                            else QueryOperation.LOADS
                        ),
                        signal_path=args["signal_path"],
                        top_hint=args.get("top_hint"),
                        max_hops=args.get(
                            "max_depth", 10 if operation == "driver" else 1
                        ),
                        frontend_version=config.frontend_version,
                        runtime_plusarg_allowlist=(
                            config.runtime_plusarg_allowlist
                        ),
                        recursive=(
                            bool(args.get("recursive", False))
                            if operation == "driver"
                            else False
                        ),
                        include_expr=(
                            bool(args.get("include_expr", True))
                            if operation == "loads"
                            else True
                        ),
                        **({"target_limit": args["target_limit"]} if "target_limit" in args else {}),
                        kind_filter=(
                            tuple(args.get("kind_filter") or ())
                            if operation == "loads"
                            else ()
                        ),
                        max_instances=config.frontier_max_instances,
                        allow_adjacent=not bootstrap_active,
                        enable_semantic_context=(
                            config.semantic_session_enabled
                        ),
                        semantic_context_max_instances=(
                            config.semantic_session_max_instances
                        ),
                        semantic_context_max_inputs=(
                            config.semantic_session_max_inputs
                        ),
                    )
                )
                adapter_wall_ms = (time.perf_counter() - adapter_started) * 1000.0
                operation_metrics.set_value("source_graph_adapter_ms", adapter_wall_ms)
                if plan.status is AdapterStatus.BLOCKED:
                    assert plan.receipt.blocker is not None
                    source_graph_reason = f"source_graph_{plan.receipt.blocker.code}"
                    source_graph_receipt = _blocked_source_graph_receipt(
                        "blocked",
                        code=plan.receipt.blocker.code,
                        stage=plan.receipt.blocker.stage,
                        adapter=plan.receipt.to_dict(),
                        adapter_wall_ms=adapter_wall_ms,
                    )
                    if bootstrap_receipt is not None:
                        source_graph_receipt["bootstrap_context"] = bootstrap_receipt
                    attempts.append(
                        _backend_attempt(
                            "source_graph",
                            "blocked",
                            reason=source_graph_reason,
                        )
                    )
                else:
                    current_plan = plan
                    current_adapter_ms = adapter_wall_ms
                    accumulated_frontiers: list[str] = list(
                        current_plan.scope_expansion_anchors
                    )
                    attempted_artifacts: list[str] = []
                    artifact_attempt_count = 0
                    attempted_query_count = 0
                    scope_expansion_count = 0
                    aggregate_metrics: dict[str, int | float] = {}
                    previous_artifact: str | None = None
                    while True:
                        assert current_plan.request is not None
                        artifact_fingerprint = compute_source_graph_build_key(
                            current_plan.request
                        ).digest
                        attempted_artifacts.append(artifact_fingerprint)
                        artifact_attempt_count += 1
                        execution = await _execute_source_graph_connectivity_plan(
                            plan=current_plan,
                            config=config,
                            operation=operation,
                            args=args,
                            simulator=simulator,
                            adapter_wall_ms=current_adapter_ms,
                        )
                        outcome = execution["outcome"]
                        source_graph_receipt = execution["receipt"]
                        if bootstrap_receipt is not None:
                            source_graph_receipt["bootstrap_context"] = (
                                bootstrap_receipt
                            )
                        source_graph_reason = execution["reason"]
                        source_result = execution["result"]
                        query_receipt = execution["query"]
                        frontiers = execution["frontiers"]
                        query_wall_ms = source_graph_receipt.get("metrics", {}).get(
                            "query_wall_ms"
                        )
                        _accumulate_source_graph_trace_metrics(
                            aggregate_metrics,
                            adapter_wall_ms=current_adapter_ms,
                            prepare_metrics=(
                                outcome.metrics if outcome is not None else None
                            ),
                            query_wall_ms=query_wall_ms,
                        )
                        if outcome is not None and outcome.entry is not None:
                            artifact_fingerprint = source_artifact_fingerprint(outcome.entry)
                            attempted_artifacts[-1] = artifact_fingerprint
                        if query_receipt is not None:
                            attempted_query_count += 1

                        source_provenance_ok = (
                            source_result is not None
                            and _single_backend_provenance(
                                source_result,
                                operation=operation,
                                expected="source_graph",
                            )
                        )
                        if source_result is not None and not source_provenance_ok:
                            source_graph_reason = (
                                "source_graph_mixed_provenance_rejected"
                            )
                            source_graph_receipt["blocker"] = {
                                "code": "mixed_provenance_rejected",
                                "stage": "query",
                            }

                        gap_codes = set(
                            query_receipt.get("unresolved_boundary_codes", ())
                            if query_receipt is not None
                            else ()
                        )
                        scope_limited = bool(
                            gap_codes
                            & {
                                "hierarchy_projection_scoped",
                                "ancestor_definition_skeleton_only",
                            }
                        )
                        query_status = (
                            query_receipt.get("status")
                            if query_receipt is not None
                            else None
                        )
                        inconclusive_source = (
                            source_result if operation == "driver"
                            and not bootstrap_active and source_provenance_ok
                            and query_status == "inconclusive" else None
                        )
                        needs_more_bits = bool(
                            query_receipt is not None
                            and query_status == "found"
                            and int(query_receipt.get("unresolved_bit_count", 0)) > 0
                        )
                        can_expand = (
                            not bootstrap_active
                            and bool(frontiers)
                            and scope_limited
                            and source_provenance_ok
                            and not _query_gap_blocks_scope_expansion(gap_codes)
                            and (
                                query_status == "inconclusive"
                                or needs_more_bits
                                or (
                                    operation == "loads"
                                    and query_receipt is not None
                                    and query_receipt.get("coverage_status")
                                    != "complete"
                                )
                            )
                        )
                        if can_expand:
                            if scope_expansion_count >= config.frontier_max_rounds:
                                source_graph_reason = (
                                    "source_graph_frontier_round_limit"
                                )
                                source_graph_receipt["blocker"] = {
                                    "code": "frontier_round_limit",
                                    "stage": "target_scope",
                                }
                                break
                            new_frontiers = [
                                item
                                for item in frontiers
                                if item not in accumulated_frontiers
                            ]
                            if not new_frontiers:
                                source_graph_reason = (
                                    "source_graph_frontier_expansion_stalled"
                                )
                                source_graph_receipt["blocker"] = {
                                    "code": "frontier_expansion_stalled",
                                    "stage": "target_scope",
                                }
                                break
                            accumulated_frontiers.extend(new_frontiers)
                            attempts.append(
                                _backend_attempt(
                                    "source_graph",
                                    "inconclusive",
                                    reason="source_graph_scope_expansion",
                                    coverage_status=(
                                        query_receipt.get("coverage_status")
                                        if query_receipt is not None
                                        else None
                                    ),
                                )
                            )
                            operation_metrics.set_value("source_graph_phase", "adapter")
                            expansion_started = time.perf_counter()
                            semantic_context = (
                                current_plan.request.artifact_identity.semantic_context
                            )
                            try:
                                expanded = await _run_in_cancellable_thread(
                                    lambda: build_source_graph_frontier_plan(
                                        compile_log=args["compile_log"],
                                        compile_result=compile_result,
                                        hierarchy_result=hierarchy_result,
                                        hierarchy_snapshot_sha256=(
                                            hierarchy_snapshot_sha256
                                        ),
                                        operation=(
                                            QueryOperation.DRIVER
                                            if operation == "driver"
                                            else QueryOperation.LOADS
                                        ),
                                        signal_path=args["signal_path"],
                                        frontier_signal_paths=tuple(
                                            accumulated_frontiers
                                        ),
                                        top_hint=args.get("top_hint"),
                                        max_hops=args.get(
                                            "max_depth",
                                            10 if operation == "driver" else 1,
                                        ),
                                        frontend_version=config.frontend_version,
                                        runtime_plusarg_allowlist=(
                                            config.runtime_plusarg_allowlist
                                        ),
                                        recursive=(
                                            bool(args.get("recursive", False))
                                            if operation == "driver"
                                            else False
                                        ),
                                        include_expr=(
                                            bool(args.get("include_expr", True))
                                            if operation == "loads"
                                            else True
                                        ),
                                        **({"target_limit": args["target_limit"]} if "target_limit" in args else {}),
                                        kind_filter=(
                                            tuple(args.get("kind_filter") or ())
                                            if operation == "loads"
                                            else ()
                                        ),
                                        max_instances=(config.frontier_max_instances),
                                        semantic_context=semantic_context,
                                    )
                                )
                            except OperationCancelled as exc:
                                raise asyncio.CancelledError from exc
                            except (KdbBindingChanged, ExecutionBindingChanged, CaptureAborted,
                                    design_context_runtime.ContextUnavailable, TimeoutError):
                                raise
                            except Exception:  # noqa: BLE001
                                expanded = None
                            current_adapter_ms = (
                                time.perf_counter() - expansion_started
                            ) * 1000.0
                            operation_metrics.set_value(
                                "source_graph_adapter_ms", current_adapter_ms
                            )
                            if expanded is None:
                                source_graph_reason = (
                                    "source_graph_frontier_adapter_failed"
                                )
                                source_graph_receipt["blocker"] = {
                                    "code": "frontier_adapter_failed",
                                    "stage": "target_scope",
                                }
                                break
                            if expanded.status is AdapterStatus.BLOCKED:
                                assert expanded.receipt.blocker is not None
                                source_graph_reason = (
                                    f"source_graph_{expanded.receipt.blocker.code}"
                                )
                                source_graph_receipt["blocker"] = {
                                    "code": expanded.receipt.blocker.code,
                                    "stage": expanded.receipt.blocker.stage,
                                }
                                break
                            assert expanded.request is not None
                            expanded_fingerprint = compute_source_graph_build_key(
                                expanded.request
                            ).digest
                            if expanded_fingerprint in attempted_artifacts:
                                source_graph_reason = (
                                    "source_graph_frontier_expansion_stalled"
                                )
                                source_graph_receipt["blocker"] = {
                                    "code": "frontier_expansion_stalled",
                                    "stage": "target_scope",
                                }
                                break
                            previous_artifact = artifact_fingerprint
                            current_plan = expanded
                            scope_expansion_count += 1
                            continue

                        if (
                            source_result is not None
                            and query_receipt is not None
                            and source_provenance_ok
                            and query_status in {"found", "not_connected"}
                            and (not bootstrap_active or query_status == "found")
                        ):
                            break

                        if outcome is None:
                            attempt_status = "failed"
                        elif outcome.status is PrepareStatus.TIMED_OUT:
                            attempt_status = "timed_out"
                        elif outcome.status is not PrepareStatus.READY:
                            attempt_status = "failed"
                        else:
                            attempt_status = "inconclusive"
                        attempts.append(
                            _backend_attempt(
                                "source_graph",
                                attempt_status,
                                reason=source_graph_reason,
                                coverage_status=(
                                    query_receipt.get("coverage_status")
                                    if query_receipt is not None
                                    else (
                                        outcome.coverage_status.value
                                        if outcome is not None
                                        and outcome.coverage_status is not None
                                        else None
                                    )
                                ),
                            )
                        )
                        break

                    source_graph_receipt["artifact_attempt_count"] = (
                        artifact_attempt_count
                    )
                    source_graph_receipt["scope_expansion_count"] = (
                        scope_expansion_count
                    )
                    source_graph_receipt["attempted_query_count"] = (
                        attempted_query_count
                    )
                    source_graph_receipt["attempted_artifact_fingerprints_sha256"] = (
                        attempted_artifacts
                    )
                    source_graph_receipt["metrics"].update(aggregate_metrics)
                    _publish_source_graph_trace_metrics(aggregate_metrics)
                    # A stalled or capped expansion does not invalidate facts
                    # from the final artifact. Keep its gaps and blocker, and
                    # never combine it with facts from an earlier attempt.
                    if (
                        source_result is not None
                        and query_receipt is not None
                        and source_provenance_ok
                        and query_status in {"found", "not_connected"}
                        and (not bootstrap_active or query_status == "found")
                    ):
                        source_graph_receipt[
                            "final_artifact_fingerprint_sha256"
                        ] = artifact_fingerprint
                        source_graph_receipt["single_artifact_provenance"] = True
                        source_graph_receipt["final_artifact_scope_match"] = True
                        attempts.append(
                            _backend_attempt(
                                "source_graph",
                                "success",
                                coverage_status=query_receipt.get(
                                    "coverage_status"
                                ),
                            )
                        )
                        clean = _strip_connectivity_internal_receipts(source_result)
                        clean["backend"] = "source_graph"
                        if operation == 'driver':
                            await _attach_driver_dependencies(clean,
                                _source_graph_backend_for_plan(outcome.entry, current_plan), args, simulator)
                        operation_metrics.set_value(
                            "source_graph_phase", "complete"
                        )
                        status = _finalize_public_connectivity_status(
                            backend_status=backend_status,
                            selected_backend=selected_backend,
                            actual_backend="source_graph",
                            attempts=attempts,
                            fallback_reason=fallback_reason,
                            npi_backend=(npi_backend if npi_selected else None),
                            npi_execution=npi_execution,
                            source_graph_receipt=source_graph_receipt,
                            npi_kdb_status=npi_kdb_status,
                        )
                        return clean, status

                    if inconclusive_source is not None:
                        source_graph_receipt["final_artifact_fingerprint_sha256"] = artifact_fingerprint
                        source_graph_receipt["single_artifact_provenance"] = True
                        source_graph_receipt["final_artifact_scope_match"] = True
                        if not attempts or attempts[-1].get("reason") != source_graph_reason:
                            attempts.append(_backend_attempt("source_graph", "inconclusive",
                                reason=source_graph_reason,
                                coverage_status=query_receipt.get("coverage_status")))

    if bootstrap_active:
        # Bounded bootstrap negative/inconclusive results must not trigger the
        # same whole-source Legacy Static scan that this route is intended to
        # avoid. Only the proved-positive return above may carry connectivity
        # facts from an incomplete bootstrap artifact.
        source_graph_receipt["fallback_used"] = False
        claim_semantics = {
            "positive_fact_confidence": None,
            "target_bit_coverage": "none",
            "global_coverage_status": "inconclusive",
            "exhaustive_search": False,
            "exclusive_driver_proved": (
                False if operation == "driver" else None
            ),
            "negative_claim_allowed": False,
        }
        if operation == "driver":
            clean = {
                "signal_path": args["signal_path"],
                "wave_path": args["wave_path"],
                "resolved_rtl_name": args["signal_path"].rsplit(".", 1)[-1],
                "driver_status": "unknown",
                "confidence": "unverified",
                "claim_semantics": claim_semantics,
                "unsupported_reason": source_graph_reason,
                "recursive": bool(args.get("recursive", False)),
                "backend": "source_graph",
            }
        else:
            clean = {
                "signal_path": args["signal_path"],
                "resolved_rtl_name": args["signal_path"].rsplit(".", 1)[-1],
                "loads": [],
                "completeness": "shallow_only",
                "unsupported_reason": source_graph_reason,
                "claim_semantics": claim_semantics,
                "backend": "source_graph",
            }
        status = _finalize_public_connectivity_status(
            backend_status=backend_status,
            selected_backend=selected_backend,
            actual_backend="source_graph",
            attempts=attempts,
            fallback_reason=source_graph_reason,
            npi_backend=npi_backend if npi_selected else None,
            npi_execution=npi_execution,
            source_graph_receipt=source_graph_receipt,
            npi_kdb_status=npi_kdb_status,
        )
        return clean, status

    # Legacy Static is always a whole-result recomputation.  No NPI or Source
    # Graph facts survive into the payload; their attempt receipts remain only
    # on the envelope.
    operation_metrics.set_value("source_graph_phase", "fallback")
    source_graph_receipt["fallback_used"] = True
    final_reason = source_graph_reason
    static_backend = StaticConnectivityBackend()
    if prepared is not None:
        if not prepared.context.snapshot.complete or any(
            gap.startswith("source_capture_") or gap == "include_depth_exceeded" for gap in prepared.context.gaps
        ):
            raise CaptureAborted("source_capture_incomplete")
        # Recheck the pinned inputs before Static opens source text. The
        # prepared dispatcher enforces the original deadline across both tiers.
        await _validate_design_source(prepared.context, timeout_sec=min(30, args.get("timeout_sec", 30)))
        await _validate_design_binding(prepared.binding, timeout_sec=min(5, args.get("timeout_sec", 30)))
        if get_source_graph_execution_config() != args["_prepared_source_execution"]:
            raise ExecutionBindingChanged()
        static_backend.bind_compile_context(prepared.context.compile_result())
    elif bound is not None:
        static_backend.bind_compile_context(bound.compile_result)
    static_result = await _call_public_connectivity_operation(
        static_backend,
        operation=operation,
        args=args,
        simulator=simulator,
    )
    if not _single_backend_provenance(
        static_result,
        operation=operation,
        expected="static",
    ):
        raise RuntimeError("Legacy Static result contains mixed provenance")
    static_unsupported = bool(
        operation == "loads" and static_result.get("unsupported_reason") and not static_result.get("loads")
    ) or bool(
        operation == "driver" and static_result.get("unsupported_reason")
        and not static_result.get("source_file")
        and not static_result.get("driver_chain")
        and not static_result.get("upstream_signals")
        and static_result.get("driver_status") not in {
            "resolved", "not_connected", "primary_input", "testbench_driven"}
    )
    static_reason = None
    if static_unsupported:
        static_reason = "static_loads_unsupported" if operation == "loads" else static_result["unsupported_reason"]
    attempts.append(_backend_attempt("static", "inconclusive" if static_unsupported else "success",
                                     reason=static_reason))
    # Keep one artifact's bounded check when Static has no supported fact.
    # No Static payload fields are merged into that result.
    actual_backend = "source_graph" if static_unsupported and inconclusive_source is not None else "static"
    clean = _strip_connectivity_internal_receipts(
        inconclusive_source if actual_backend == "source_graph" else static_result)
    clean["backend"] = actual_backend
    status = _finalize_public_connectivity_status(
        backend_status=backend_status,
        selected_backend=selected_backend,
        actual_backend=actual_backend,
        attempts=attempts,
        fallback_reason=final_reason,
        npi_backend=npi_backend if npi_selected else None,
        npi_execution=npi_execution,
        source_graph_receipt=source_graph_receipt,
        npi_kdb_status=npi_kdb_status,
    )
    return clean, status


def _single_path_backend_provenance(result: dict, *, expected: str) -> bool:
    explicit: list[object] = []
    if result.get("backend") is not None:
        explicit.append(result.get("backend"))
    path = result.get("path")
    if isinstance(path, list):
        explicit.extend(
            hop.get("backend")
            for hop in path
            if isinstance(hop, dict) and hop.get("backend") is not None
        )
    return all(item == expected for item in explicit)


def _npi_path_result_usable(
    result: dict,
    *,
    kdb_status: dict | None = None,
) -> bool:
    if result.get("_npi_fallback_reason") or result.get("_npi_call_error"):
        return False
    if not _single_path_backend_provenance(result, expected="verdi_npi"):
        return False
    if result.get("found") is True:
        return result.get("unsupported_reason") is None and bool(result.get("path"))
    if _npi_kdb_degraded(kdb_status=kdb_status):
        # A partial netlist can prove that a path exists, but it cannot prove
        # that no path exists through a unit omitted by elaboration.
        return False
    return result.get("unsupported_reason") in {
        "from_not_found",
        "to_not_found",
        "not_connected",
    }


async def _call_signal_path_backend(
    backend,
    *,
    args: dict,
    simulator: str,
) -> dict:
    def query():
        return backend.find_path(
            from_signal=args["from_signal"],
            to_signal=args["to_signal"],
            compile_log=args["compile_log"],
            top_hint=args.get("top_hint"),
            expand_assigns=args.get("expand_assigns", False),
            simulator=simulator,
        )

    if backend.name in {"static", "source_graph"}:
        raw = await _run_in_cancellable_thread(query)
    else:
        raw = await _call_connectivity_backend(backend, query)
    if not isinstance(raw, dict):
        raise TypeError("connectivity path backend result must be a mapping")
    return raw


def _source_graph_path_fallback_reason(query_status: str | None) -> str:
    return {
        "from_unresolved": "source_graph_path_from_unresolved",
        "to_unresolved": "source_graph_path_to_unresolved",
        "endpoints_unresolved": "source_graph_path_endpoints_unresolved",
        "truncated": "source_graph_path_truncated",
        "inconclusive": "source_graph_coverage_inconclusive",
    }.get(query_status, "source_graph_query_failed")


async def _route_public_signal_path(
    *,
    args: dict,
    simulator: str,
) -> tuple[dict, dict]:
    """Route one path result through NPI, Source Graph, then Legacy Static."""

    if args.get("_archive") is not None:
        return await args["_archive"].connectivity(sys.modules[__name__], "path", args, simulator)
    from src.connectivity_backend import (  # noqa: PLC0415
        DeferredConnectivityFallbackBackend,
        StaticConnectivityBackend,
        select_backend,
    )

    prepared = args.get("_prepared_design") or args.get("_native_query")
    deferred = DeferredConnectivityFallbackBackend()
    npi_selection_reason: str | None = None
    if prepared is not None:
        npi_backend, backend_status, npi_selection_reason = _select_prepared_backend(prepared, deferred, **(
            {"rebuild_source_graph": True} if args.get("rebuild_source_graph") else {}))
    else:
        backend_status = _safe_probe_backend(args["compile_log"], simulator)
        try:
            npi_backend = select_backend(backend_status, fallback=deferred)
        except (OperationCancelled, KdbBindingChanged, ExecutionBindingChanged, CaptureAborted,
                design_context_runtime.ContextUnavailable, TimeoutError):
            raise
        except Exception:  # noqa: BLE001
            npi_backend = deferred
            npi_selection_reason = "npi_backend_initialization_failed"
    npi_selected = getattr(npi_backend, "name", None) == "verdi_npi"
    selected_backend = "verdi_npi" if npi_selected else "source_graph"
    attempts: list[dict] = []
    npi_execution: dict | None = None
    npi_kdb_status: dict | None = None
    fallback_reason: str | None = None
    probe_npi_reason = backend_status.pop("_npi_selection_reason", None)

    if npi_selected:
        try:
            npi_result = await _call_signal_path_backend(
                npi_backend,
                args=args,
                simulator=simulator,
            )
        except OperationCancelled as exc:
            raise asyncio.CancelledError from exc
        except (KdbBindingChanged, ExecutionBindingChanged, CaptureAborted, TimeoutError, design_context_runtime.ContextUnavailable):
            raise
        except Exception:  # noqa: BLE001
            npi_result = None
            fallback_reason = "npi_query_failed"
            attempts.append(
                _backend_attempt(
                    "verdi_npi",
                    "failed",
                    reason=fallback_reason,
                )
            )
        if npi_result is not None:
            npi_kdb_status = _npi_kdb_status(npi_backend)
            execution = npi_result.get("_npi_execution_status")
            if isinstance(execution, dict):
                npi_execution = dict(execution)
            if _npi_path_result_usable(
                npi_result,
                kdb_status=npi_kdb_status,
            ):
                attempts.append(
                    _backend_attempt(
                        "verdi_npi",
                        "success",
                        coverage_status=(
                            "partial"
                            if _npi_kdb_degraded(kdb_status=npi_kdb_status)
                            else None
                        ),
                    )
                )
                clean = _strip_connectivity_internal_receipts(npi_result)
                clean["backend"] = "verdi_npi"
                status = _finalize_public_connectivity_status(
                    backend_status=backend_status,
                    selected_backend=selected_backend,
                    actual_backend="verdi_npi",
                    attempts=attempts,
                    fallback_reason=None,
                    npi_backend=npi_backend,
                    npi_execution=npi_execution,
                    source_graph_receipt=None,
                    npi_kdb_status=npi_kdb_status,
                )
                return clean, status
            raw_reason = npi_result.get("_npi_fallback_reason")
            fallback_reason = (
                "npi_query_failed"
                if npi_result.get("_npi_call_error")
                else (
                    "npi_degraded_result_inconclusive"
                    if _npi_kdb_degraded(kdb_status=npi_kdb_status)
                    and not raw_reason
                    else _sanitize_npi_fallback_reason(raw_reason)
                )
            )
            attempts.append(
                _backend_attempt(
                    "verdi_npi",
                    "failed"
                    if raw_reason or npi_result.get("_npi_call_error")
                    else "inconclusive",
                    reason=fallback_reason,
                    coverage_status=(
                        "partial"
                        if _npi_kdb_degraded(kdb_status=npi_kdb_status)
                        else None
                    ),
                )
            )
    else:
        fallback_reason = (
            npi_selection_reason or probe_npi_reason or "npi_kdb_unavailable"
        )
        attempts.append(
            _backend_attempt(
                "verdi_npi",
                "failed" if npi_selection_reason else (
                    "skipped" if fallback_reason in {"source_backend_requested", "npi_previous_load_failure"}
                    else "unavailable"
                ),
                reason=fallback_reason,
            )
        )

    if args.get("_native_query") is not None:
        from src.native_query import NativeFallback
        raise NativeFallback(attempts)

    config = get_source_graph_execution_config()
    if prepared is not None and config.enabled and config.valid:
        clean, source_receipt, source_reason = await _query_prepared_source(
            operation="path", args=args, simulator=simulator, config=config)
        actual = clean.get("backend", "source_graph")
        usable = source_receipt.get("query_status") == "found"
        attempts.append(_backend_attempt("source_graph", "success" if usable else "inconclusive",
            reason=None if usable else source_reason, coverage_status=source_receipt.get("coverage_status")))
        if actual == "static":
            attempts.append(_backend_attempt("static", "success"))
        status = _finalize_public_connectivity_status(
            backend_status=backend_status, selected_backend=selected_backend, actual_backend=actual,
            attempts=attempts, fallback_reason=fallback_reason if usable else source_reason,
            npi_backend=npi_backend if npi_selected else None, npi_execution=npi_execution,
            source_graph_receipt=source_receipt, npi_kdb_status=npi_kdb_status)
        return clean, status

    source_graph_receipt: dict
    source_graph_reason: str
    if not config.enabled:
        source_graph_reason = "source_graph_disabled"
        source_graph_receipt = _blocked_source_graph_receipt(
            "disabled",
            code=source_graph_reason,
            stage="execution_config",
        )
        attempts.append(
            _backend_attempt("source_graph", "blocked", reason=source_graph_reason)
        )
    elif not config.valid:
        source_graph_reason = config.error_code or "source_graph_config_invalid"
        source_graph_receipt = _blocked_source_graph_receipt(
            "invalid",
            code=source_graph_reason,
            stage="execution_config",
        )
        attempts.append(
            _backend_attempt("source_graph", "blocked", reason=source_graph_reason)
        )
    else:
        operation_metrics.set_value("source_graph_phase", "adapter")
        adapter_started = time.perf_counter()
        hierarchy_result, hierarchy_snapshot_sha256 = (
            (None, prepared.context.identity_sha256) if prepared is not None
            else _resolve_hierarchy_context(args["compile_log"], simulator)
        )
        if hierarchy_result is None:
            adapter_wall_ms = (time.perf_counter() - adapter_started) * 1000.0
            operation_metrics.set_value("source_graph_adapter_ms", adapter_wall_ms)
            source_graph_reason = "source_graph_hierarchy_context_unavailable"
            source_graph_receipt = _blocked_source_graph_receipt(
                "blocked",
                code=source_graph_reason,
                stage="target_scope",
                adapter_wall_ms=adapter_wall_ms,
            )
            attempts.append(
                _backend_attempt("source_graph", "blocked", reason=source_graph_reason)
            )
        else:
            compile_result = hierarchy_result.get("compile_result")
            if not isinstance(compile_result, dict):
                adapter_wall_ms = (time.perf_counter() - adapter_started) * 1000.0
                operation_metrics.set_value("source_graph_adapter_ms", adapter_wall_ms)
                source_graph_reason = "source_graph_compile_context_unavailable"
                source_graph_receipt = _blocked_source_graph_receipt(
                    "blocked",
                    code=source_graph_reason,
                    stage="compile_manifest",
                    adapter_wall_ms=adapter_wall_ms,
                )
                attempts.append(
                    _backend_attempt(
                        "source_graph", "blocked", reason=source_graph_reason
                    )
                )
            else:
                try:
                    plan = await _run_in_cancellable_thread(
                        lambda: build_source_graph_path_plan(
                            compile_log=args["compile_log"],
                            compile_result=compile_result,
                            hierarchy_result=hierarchy_result,
                            hierarchy_snapshot_sha256=hierarchy_snapshot_sha256,
                            from_signal=args["from_signal"],
                            to_signal=args["to_signal"],
                            top_hint=args.get("top_hint"),
                            expand_assigns=args.get("expand_assigns", False),
                            frontend_version=config.frontend_version,
                            runtime_plusarg_allowlist=(
                                config.runtime_plusarg_allowlist
                            ),
                        )
                    )
                except OperationCancelled as exc:
                    raise asyncio.CancelledError from exc
                adapter_wall_ms = (time.perf_counter() - adapter_started) * 1000.0
                operation_metrics.set_value("source_graph_adapter_ms", adapter_wall_ms)
                if plan.status is AdapterStatus.BLOCKED:
                    assert plan.receipt.blocker is not None
                    source_graph_reason = f"source_graph_{plan.receipt.blocker.code}"
                    source_graph_receipt = _blocked_source_graph_receipt(
                        "blocked",
                        code=plan.receipt.blocker.code,
                        stage=plan.receipt.blocker.stage,
                        adapter=plan.receipt.to_dict(),
                        adapter_wall_ms=adapter_wall_ms,
                    )
                    attempts.append(
                        _backend_attempt(
                            "source_graph",
                            "blocked",
                            reason=source_graph_reason,
                        )
                    )
                else:
                    assert plan.request is not None
                    operation_metrics.set_value("source_graph_phase", "prepare")
                    try:
                        runtime = get_source_graph_runtime(config)
                        outcome = await runtime.prepare(
                            plan.request,
                            timeout_seconds=config.timeout_sec,
                        )
                    except OperationCancelled as exc:
                        raise asyncio.CancelledError from exc
                    except (KdbBindingChanged, ExecutionBindingChanged, CaptureAborted,
                            design_context_runtime.ContextUnavailable, TimeoutError):
                        raise
                    except RuntimeError:
                        outcome = None
                        source_graph_reason = "source_graph_runtime_config_changed"
                    except Exception:  # noqa: BLE001
                        outcome = None
                        source_graph_reason = "source_graph_prepare_failed"
                    if outcome is None:
                        source_graph_receipt = _blocked_source_graph_receipt(
                            "ready",
                            code=source_graph_reason,
                            stage="runtime_prepare",
                            adapter=plan.receipt.to_dict(),
                            adapter_wall_ms=adapter_wall_ms,
                        )
                        source_graph_receipt["prepare_status"] = "build_failed"
                        source_graph_receipt["effective_timeout_sec"] = (
                            config.timeout_sec
                        )
                        source_graph_receipt["build_key_sha256"] = (
                            compute_source_graph_build_key(plan.request).digest
                        )
                        source_graph_receipt["compile_fingerprint_sha256"] = (
                            plan.request.identity.compile_inputs.fingerprint
                        )
                        attempts.append(
                            _backend_attempt(
                                "source_graph",
                                "failed",
                                reason=source_graph_reason,
                            )
                        )
                    else:
                        _record_source_graph_prepare_metrics(outcome)
                        source_graph_receipt = _source_graph_receipt_from_prepare(
                            plan,
                            outcome,
                            adapter_wall_ms=adapter_wall_ms,
                        )
                        if outcome.status is PrepareStatus.CANCELLED:
                            operation_metrics.set_value(
                                "source_graph_phase", "cancelled"
                            )
                            raise asyncio.CancelledError
                        if outcome.status is not PrepareStatus.READY:
                            source_graph_reason = _SOURCE_GRAPH_PREPARE_REASONS.get(
                                outcome.status,
                                "source_graph_prepare_failed",
                            )
                            attempts.append(
                                _backend_attempt(
                                    "source_graph",
                                    (
                                        "timed_out"
                                        if outcome.status is PrepareStatus.TIMED_OUT
                                        else "failed"
                                    ),
                                    reason=source_graph_reason,
                                    coverage_status=(
                                        outcome.coverage_status.value
                                        if outcome.coverage_status is not None
                                        else None
                                    ),
                                )
                            )
                        else:
                            assert outcome.entry is not None
                            operation_metrics.set_value("source_graph_phase", "query")
                            query_started = time.perf_counter()
                            source_backend = _source_graph_backend_for_plan(
                                outcome.entry, plan
                            )
                            source_result = None
                            query_receipt = None
                            try:
                                source_result = await _call_signal_path_backend(
                                    source_backend,
                                    args=args,
                                    simulator=simulator,
                                )
                                query_receipt = source_result.pop(
                                    "_source_graph_query_receipt"
                                )
                                source_graph_reason = (
                                    _source_graph_path_fallback_reason(
                                        query_receipt.get("status")
                                    )
                                )
                            except OperationCancelled as exc:
                                raise asyncio.CancelledError from exc
                            except (KdbBindingChanged, ExecutionBindingChanged, CaptureAborted,
                                    design_context_runtime.ContextUnavailable, TimeoutError):
                                raise
                            except SourceGraphQueryBlocked as exc:
                                source_graph_reason = f"source_graph_{exc.code}"
                            except (KeyError, ValueError):
                                source_graph_reason = (
                                    "source_graph_query_target_unresolved"
                                )
                            except Exception:  # noqa: BLE001
                                source_graph_reason = "source_graph_query_failed"
                            query_wall_ms = (
                                time.perf_counter() - query_started
                            ) * 1000.0
                            operation_metrics.set_value(
                                "source_graph_query_ms", query_wall_ms
                            )
                            if query_receipt is not None:
                                _merge_source_graph_query_receipt(
                                    source_graph_receipt,
                                    query_receipt,
                                    query_wall_ms=query_wall_ms,
                                )
                            else:
                                source_graph_receipt["blocker"] = {
                                    "code": source_graph_reason.removeprefix(
                                        "source_graph_"
                                    ),
                                    "stage": "query",
                                }
                                source_graph_receipt["metrics"]["query_wall_ms"] = (
                                    query_wall_ms
                                )
                            source_provenance_ok = (
                                source_result is not None
                                and _single_path_backend_provenance(
                                    source_result,
                                    expected="source_graph",
                                )
                            )
                            if source_result is not None and not source_provenance_ok:
                                source_graph_reason = (
                                    "source_graph_mixed_provenance_rejected"
                                )
                                source_graph_receipt["blocker"] = {
                                    "code": "mixed_provenance_rejected",
                                    "stage": "query",
                                }
                            query_status = (
                                query_receipt.get("status")
                                if query_receipt is not None
                                else None
                            )
                            coverage_status = (
                                query_receipt.get("coverage_status")
                                if query_receipt is not None
                                else None
                            )
                            source_usable = query_status == "found" or (
                                query_status == "not_connected"
                                and coverage_status == "complete"
                            )
                            if (
                                source_result is not None
                                and query_receipt is not None
                                and source_provenance_ok
                                and source_usable
                            ):
                                attempts.append(
                                    _backend_attempt(
                                        "source_graph",
                                        "success",
                                        coverage_status=coverage_status,
                                    )
                                )
                                clean = _strip_connectivity_internal_receipts(
                                    source_result
                                )
                                clean["backend"] = "source_graph"
                                operation_metrics.set_value(
                                    "source_graph_phase", "complete"
                                )
                                status = _finalize_public_connectivity_status(
                                    backend_status=backend_status,
                                    selected_backend=selected_backend,
                                    actual_backend="source_graph",
                                    attempts=attempts,
                                    fallback_reason=fallback_reason,
                                    npi_backend=(npi_backend if npi_selected else None),
                                    npi_execution=npi_execution,
                                    source_graph_receipt=source_graph_receipt,
                                    npi_kdb_status=npi_kdb_status,
                                )
                                return clean, status
                            attempts.append(
                                _backend_attempt(
                                    "source_graph",
                                    "inconclusive",
                                    reason=source_graph_reason,
                                    coverage_status=(
                                        coverage_status
                                        if coverage_status is not None
                                        else outcome.coverage_status.value
                                    ),
                                )
                            )

    operation_metrics.set_value("source_graph_phase", "fallback")
    source_graph_receipt["fallback_used"] = True
    static_backend = StaticConnectivityBackend()
    if prepared is not None:
        static_backend.bind_compile_context(prepared.context.compile_result())
    try:
        static_result = await _call_signal_path_backend(
            static_backend,
            args=args,
            simulator=simulator,
        )
    except OperationCancelled as exc:
        raise asyncio.CancelledError from exc
    if not _single_path_backend_provenance(static_result, expected="static"):
        raise RuntimeError("Legacy Static path result contains mixed provenance")
    attempts.append(_backend_attempt("static", "success"))
    clean = _strip_connectivity_internal_receipts(static_result)
    clean["backend"] = "static"
    status = _finalize_public_connectivity_status(
        backend_status=backend_status,
        selected_backend=selected_backend,
        actual_backend="static",
        attempts=attempts,
        fallback_reason=source_graph_reason,
        npi_backend=npi_backend if npi_selected else None,
        npi_execution=npi_execution,
        source_graph_receipt=source_graph_receipt,
        npi_kdb_status=npi_kdb_status,
    )
    return clean, status


class _TraceBackendFallback(RuntimeError):
    """Abort one X-trace attempt when NPI internally used its fallback.

    Connectivity backends currently fall back per driver query. X-trace issues
    several such queries, so consuming the returned Static result in-place
    could produce one chain that mixes exact NPI nodes with approximate Static
    nodes. The dispatch layer catches this marker and restarts the whole trace
    with Static instead.
    """

    def __init__(
        self,
        reason: str,
        execution_status: dict | None = None,
        kdb_status: dict | None = None,
    ):
        super().__init__(reason)
        self.reason = reason
        self.execution_status = dict(execution_status or {})
        self.kdb_status = dict(kdb_status or {})


async def _run_trace_x_attempt(
    *,
    backend,
    wave_path: str,
    signal_path: str,
    time_ps: int,
    compile_log: str,
    top_hint: str | None,
    max_depth: int,
    simulator: str,
    abort_on_backend_fallback: bool,
    upstream_scope_guard: Callable[[list[str]], object] | None = None,
    root_binding=None,
    parser_observer=None,
    backend_guard=None,
) -> tuple[dict, dict]:
    """Run one backend-consistent X-trace attempt.

    Wave callbacks each take the parser lock only for the actual read/resolve
    phase. Driver lookup happens after that callback returns, so local NPI,
    LSF waits, and Static source scans never run while the wave lock is held.
    """

    execution_status: dict = {}
    kdb_status: dict | None = None

    async def _value_lookup(path: str, at_ps: int) -> dict:
        def _work():
            parser = _get_parser(wave_path)
            if parser_observer is not None:
                parser_observer(parser)
            return parser.get_value_at_time(
                root_binding.to_wave(path) if root_binding else path, at_ps)

        return await _run_in_wave_request(wave_path, _work)

    async def _upstream_lookup(
        upstream_names: list[str],
        current_signal_path: str,
        at_ps: int,
    ) -> list[dict]:
        def _work():
            parser = _get_parser(wave_path)
            if parser_observer is not None:
                parser_observer(parser)
            observations = inspect_upstream_values(
                parser,
                [root_binding.to_wave(p) for p in upstream_names] if root_binding else upstream_names,
                root_binding.to_wave(current_signal_path) if root_binding else current_signal_path,
                at_ps,
            )
            if root_binding:
                for row in observations:
                    row['name'] = root_binding.to_design(row['name'])
                    if row.get('path'):
                        row['path'] = root_binding.to_design(row['path'])
            return observations

        return await _run_in_wave_request(wave_path, _work)

    async def _driver_lookup(path: str) -> dict:
        nonlocal kdb_status
        if backend_guard is not None:
            backend_guard()

        def _query_backend():
            return backend.find_driver(
                signal_path=path,
                wave_path=wave_path,
                compile_log=compile_log,
                top_hint=top_hint,
                # NPI must walk the elaborated fan-in cone here. A shallow
                # query can stop on an intermediate positional-port alias
                # (for example the top-level bridge_prdata net) even though
                # fan_in_reg_list can reach the real sequential driver.
                # Keep Static shallow so its legacy X-trace semantics and
                # blind-spot baseline remain unchanged.
                recursive=backend.name != "static",
                max_depth=max_depth,
                simulator=simulator,
            )

        # Before backend injection, the Static scan ran inside the X-trace
        # wave worker. Keep its event-loop liveness without keeping the wave
        # lock: Static is pure Python/source I/O and already ran in a worker.
        # Local NPI intentionally retains its existing synchronous execution
        # model; LSF uses its established cancellable worker path.
        if backend.name in {"static", "source_graph"}:
            raw = await _run_in_cancellable_thread(_query_backend)
        else:
            raw = await _call_connectivity_backend(backend, _query_backend)
        if backend_guard is not None:
            backend_guard()
        if not isinstance(raw, dict):
            raise TypeError("connectivity backend find_driver must return a mapping")

        execution = raw.get("_npi_execution_status")
        if isinstance(execution, dict):
            execution_status.update(execution)
        current_kdb_status = _npi_kdb_status(backend)
        if current_kdb_status is not None:
            kdb_status = current_kdb_status

        fallback_reason = raw.get("_npi_fallback_reason")
        fallback_deferred = raw.get("_connectivity_fallback_deferred") is True
        explicit_backends = []
        if raw.get("backend") is not None:
            explicit_backends.append(raw.get("backend"))
        driver_chain = raw.get("driver_chain")
        if isinstance(driver_chain, list):
            explicit_backends.extend(
                hop.get("backend")
                for hop in driver_chain
                if isinstance(hop, dict) and hop.get("backend") is not None
            )
        mixed_provenance = any(item != "verdi_npi" for item in explicit_backends)
        degraded_inconclusive = (
            abort_on_backend_fallback
            and _npi_kdb_degraded(kdb_status=current_kdb_status)
            and not _npi_driver_result_has_positive_fact(raw)
        )
        from src.native_query import native_budget_exhausted
        if (getattr(backend, "_native_metrics", None) is not None
                and native_budget_exhausted(raw) and not _npi_driver_result_has_positive_fact(raw)):
            raise design_context_runtime.ContextUnavailable("native_analysis_limit")
        if abort_on_backend_fallback and (
            fallback_reason
            or fallback_deferred
            or mixed_provenance
            or degraded_inconclusive
        ):
            raise _TraceBackendFallback(
                str(
                    fallback_reason
                    or (
                        "npi_degraded_result_inconclusive"
                        if degraded_inconclusive
                        else "npi_result_not_usable"
                    )
                ),
                execution_status,
                kdb_status,
            )

        # Internal routing receipts belong on the trace envelope, not on one
        # propagation node. Keep the driver facts themselves unchanged.
        clean = dict(raw)
        clean.pop("_npi_execution_status", None)
        clean.pop("_npi_fallback_reason", None)
        clean.pop("_npi_call_error", None)
        clean.pop("_connectivity_fallback_deferred", None)
        return clean

    attempt = trace_x_source(
        wave_path=wave_path,
        signal_path=signal_path,
        time_ps=time_ps,
        compile_log=compile_log,
        parser=None,
        top_hint=top_hint,
        max_depth=max_depth,
        simulator=simulator,
        driver_lookup=_driver_lookup,
        value_lookup=_value_lookup,
        upstream_lookup=_upstream_lookup,
        upstream_scope_guard=upstream_scope_guard,
        **({"propagate_value_errors": (design_context_runtime.ContextUnavailable,)}
           if parser_observer is not None else {}),
    )
    result = await attempt if inspect.isawaitable(attempt) else attempt
    if not isinstance(result, dict):
        raise TypeError("trace_x_source must return a mapping")
    if kdb_status is not None:
        execution_status["_trace_npi_kdb_status"] = kdb_status
    return result, execution_status


async def _handle_trace_x_source(args: dict, simulator: str):
    """Route X-trace through NPI -> one Source Graph artifact -> Static."""

    mode = args.get("mode", "snapshot")
    prepared = args.get("_prepared_design") or args.get("_native_query")
    if args.get("_archive") is not None:
        archive = args["_archive"]
        if mode == "history":
            from src.x_history import trace_x_history
            raw = {k: v for k, v in args.items() if k not in {"_archive", "source_graph_path"}}
            return await trace_x_history(sys.modules[__name__], raw, bound_context=archive)
        return await archive.snapshot_trace(sys.modules[__name__], args, simulator)
    if mode == "history":
        from src.x_history import trace_x_history
        if prepared is not None:
            from src.prepared_trace_context import PreparedTraceContext, NativeTraceContext
            history_args = {k: v for k, v in args.items() if k not in {
                "design_handle", "_prepared_design", "supplementary_compile_logs",
                "_design_query_started", "_prepared_source_execution", "_native_query", "_trace_budget", "_trace_deadline",
            }}
            return await trace_x_history(
                sys.modules[__name__], {**history_args, "simulator": simulator},
                bound_context=(NativeTraceContext(prepared) if args.get("_native_query") else
                    PreparedTraceContext(prepared, args["design_handle"], args.get("_prepared_source_execution"), args.get("_trace_budget"), native_input_contract=args.get("_trace_deadline") is not None)),
                started_at=args.get("_design_query_started"),
            )
        return await trace_x_history(sys.modules[__name__], {**args, "simulator": simulator})
    if mode != "snapshot":
        raise ValueError("trace_x_source mode must be snapshot or history")
    if any(k in args for k in ("history_start_ps", "signal_bits", "phase", "max_nodes", "max_events", "max_read_bytes", "timeout_sec", "compile_context")):
        raise ValueError("history parameters require mode=history")
    original_signal = args['signal_path']
    wave_guard = None
    if prepared is not None:
        from src.prepared_trace_context import PreparedTraceWave
        wave_guard = PreparedTraceWave(args["wave_path"])
    root_binding = await _bind_wave_design_root(args, simulator)
    if root_binding:
        args = {**args, 'signal_path': root_binding.to_design(original_signal)}

    from src.connectivity_backend import (  # noqa: PLC0415
        DeferredConnectivityFallbackBackend,
        StaticConnectivityBackend,
        select_backend,
    )

    wave_path = args["wave_path"]
    compile_log = args["compile_log"]
    time_ps = _resolve_time(args["time_ps"])
    signal_path = args["signal_path"]
    top_hint = args.get("top_hint")
    max_depth = args.get("max_depth", DEFAULT_X_TRACE_MAX_DEPTH)
    deferred = DeferredConnectivityFallbackBackend()
    npi_selection_reason: str | None = None
    if prepared is not None:
        npi_backend, backend_status, npi_selection_reason = _select_prepared_backend(prepared, deferred, **(
            {"rebuild_source_graph": True} if args.get("rebuild_source_graph") else {}))
    else:
        backend_status = _safe_probe_backend(compile_log, simulator)
        try:
            selector_parameters = inspect.signature(select_backend).parameters.values()
            supports_injected_fallback = any(
                parameter.name == "fallback"
                or parameter.kind is inspect.Parameter.VAR_KEYWORD
                for parameter in selector_parameters
            )
            npi_backend = (
                select_backend(backend_status, fallback=deferred)
                if supports_injected_fallback
                else select_backend(backend_status)
            )
        except (OperationCancelled, KdbBindingChanged, ExecutionBindingChanged, CaptureAborted, TimeoutError, design_context_runtime.ContextUnavailable):
            raise
        except Exception:  # noqa: BLE001
            npi_backend = deferred
            npi_selection_reason = "npi_backend_initialization_failed"
    npi_selected = getattr(npi_backend, "name", None) == "verdi_npi"
    selected_backend = "verdi_npi" if npi_selected else "source_graph"
    attempts: list[dict] = []
    restart_reasons: list[str] = []
    npi_execution: dict | None = None
    npi_kdb_status: dict | None = None
    npi_reason: str | None = None
    probe_npi_reason = backend_status.pop("_npi_selection_reason", None)

    async def _finalize_trace(
        result: dict,
        *,
        actual_backend: str,
        fallback_reason: str | None,
        source_graph_receipt: dict | None,
    ):
        if wave_guard is not None:
            await _run_in_wave_request(wave_path, lambda: wave_guard.observe(_get_parser(wave_path)))
            wave_guard.require_current()
        finalized = _finalize_public_connectivity_status(
            backend_status=backend_status,
            selected_backend=selected_backend,
            actual_backend=actual_backend,
            attempts=attempts,
            fallback_reason=fallback_reason,
            npi_backend=npi_backend if npi_selected else None,
            npi_execution=npi_execution,
            source_graph_receipt=source_graph_receipt,
            npi_kdb_status=npi_kdb_status,
        )
        if prepared is not None and actual_backend == "verdi_npi" and npi_kdb_status is None:
            # A clean or absent waveform signal can finish without asking a
            # driver. Backend selection alone is not evidence of a KDB load.
            finalized["kdb_load_status"] = backend_status["kdb_load_status"]
        configured_mode = getattr(npi_backend, "execution_mode", None)
        if finalized.get("execution_mode") is None and configured_mode in {
            "local",
            "lsf",
            "invalid",
        }:
            # A clean/missing waveform signal may require no driver query, so
            # no per-call scheduler receipt exists. Preserve selected policy.
            finalized["execution_mode"] = configured_mode
        finalized["whole_trace_restart_count"] = len(restart_reasons)
        finalized["whole_trace_restart_reasons"] = list(restart_reasons)
        finalized["single_backend_provenance"] = True
        result["backend_status"] = finalized
        if prepared is not None and actual_backend == "source_graph" and any(
                n.get("trace_stop_reason") in {"driver_traversal_incomplete", "source_graph_input_boundary"}
                for n in result.get("propagation_chain", ())):
            result["root_cause"] = None
        result["trace_restarted"] = bool(restart_reasons)
        if root_binding:
            from src.scope_metadata import file_identity
            if root_binding.wave_identity != file_identity(wave_path):
                raise ValueError('wave_design_binding_changed')
            result['start_signal'] = original_signal
            result['wave_design_binding'] = root_binding.receipt(original_signal)
        return schemas.TraceXSourceResult.model_validate(result)

    if npi_selected:
        try:
            result, execution_status = await _run_trace_x_attempt(
                backend=npi_backend,
                wave_path=wave_path,
            **({"root_binding": root_binding} if root_binding else {}),
                signal_path=signal_path,
                time_ps=time_ps,
                compile_log=compile_log,
                top_hint=top_hint,
                max_depth=max_depth,
                simulator=simulator,
                abort_on_backend_fallback=True,
                **({"parser_observer": wave_guard.observe} if wave_guard else {}),
                **({"backend_guard": prepared.binding.require_policy_current} if prepared else {}),
            )
        except OperationCancelled as exc:
            raise asyncio.CancelledError from exc
        except (KdbBindingChanged, ExecutionBindingChanged, CaptureAborted, design_context_runtime.ContextUnavailable, TimeoutError):
            raise
        except _TraceBackendFallback as exc:
            npi_reason = _sanitize_npi_fallback_reason(exc.reason)
            npi_execution = dict(exc.execution_status) or None
            npi_kdb_status = dict(exc.kdb_status) or None
            degraded = (
                npi_kdb_status is not None
                and npi_kdb_status.get("load_quality") == "degraded"
            )
            attempts.append(
                _backend_attempt(
                    "verdi_npi",
                    "inconclusive" if degraded else "failed",
                    reason=npi_reason,
                    coverage_status="partial" if degraded else None,
                )
            )
            restart_reasons.append(
                "npi_degraded_inconclusive"
                if degraded
                else "npi_internal_fallback"
            )
        except Exception:  # noqa: BLE001
            npi_reason = "npi_query_failed"
            attempts.append(_backend_attempt("verdi_npi", "failed", reason=npi_reason))
            restart_reasons.append("npi_query_failed")
        else:
            loaded_kdb_status = execution_status.pop(
                "_trace_npi_kdb_status",
                None,
            )
            if execution_status:
                npi_execution = execution_status
            npi_kdb_status = loaded_kdb_status
            degraded = (
                npi_kdb_status is not None
                and npi_kdb_status.get("load_quality") == "degraded"
            )
            attempts.append(
                _backend_attempt(
                    "verdi_npi",
                    "success",
                    coverage_status="partial" if degraded else None,
                )
            )
            return await _finalize_trace(
                result,
                actual_backend="verdi_npi",
                fallback_reason=None,
                source_graph_receipt=None,
            )
    else:
        npi_reason = (
            npi_selection_reason or probe_npi_reason or "npi_kdb_unavailable"
        )
        attempts.append(
            _backend_attempt(
                "verdi_npi",
                "failed" if npi_selection_reason else (
                    "skipped" if prepared is not None and (
                        prepared.binding.disposition == "source_policy" or prepared.npi_failure
                    ) else "unavailable"
                ),
                reason=npi_reason,
            )
        )

    if args.get("_native_query") is not None:
        from src.native_query import NativeFallback
        raise NativeFallback(attempts)

    config = args.get("_prepared_source_execution") or get_source_graph_execution_config()
    trace_plan_state = None
    if prepared is not None:
        from src.prepared_source_trace import PreparedTracePlan, PreparedTraceArtifactGuard
        trace_plan_state = PreparedTracePlan(prepared.context, config,
            min(args.get("_trace_deadline", float("inf")), args["_design_query_started"] + config.timeout_sec), max_depth, args)

    async def validate_source_trace():
        if trace_plan_state is None:
            return
        remaining = trace_plan_state.budget.remaining
        remaining()
        if get_source_graph_execution_config() != config:
            raise ExecutionBindingChanged()
        await _validate_design_source(prepared.context, timeout_sec=min(30, remaining()))
        await _validate_design_binding(prepared.binding, timeout_sec=min(5, remaining()))
        remaining()

    source_graph_receipt: dict
    source_graph_reason: str
    source_graph_attempted = False
    artifact_attempt_count = 0
    scope_expansion_count = 0
    attempted_query_count = 0
    attempted_artifact_fingerprints: list[str] = []
    trace_metrics: dict[str, int | float] = {}
    source_result: dict | None = None

    if not config.enabled:
        source_graph_reason = "source_graph_disabled"
        source_graph_receipt = _blocked_source_graph_receipt(
            "disabled",
            code=source_graph_reason,
            stage="execution_config",
        )
        attempts.append(
            _backend_attempt("source_graph", "blocked", reason=source_graph_reason)
        )
    elif not config.valid:
        source_graph_reason = config.error_code or "source_graph_config_invalid"
        source_graph_receipt = _blocked_source_graph_receipt(
            "invalid",
            code=source_graph_reason,
            stage="execution_config",
        )
        attempts.append(
            _backend_attempt("source_graph", "blocked", reason=source_graph_reason)
        )
    else:
        hierarchy_result, hierarchy_snapshot_sha256 = (
            (None, prepared.context.identity_sha256) if prepared is not None
            else _resolve_hierarchy_context(compile_log, simulator)
        )
        if hierarchy_result is None and prepared is None:
            source_graph_reason = "source_graph_hierarchy_context_unavailable"
            source_graph_receipt = _blocked_source_graph_receipt(
                "blocked",
                code=source_graph_reason,
                stage="target_scope",
            )
            attempts.append(
                _backend_attempt("source_graph", "blocked", reason=source_graph_reason)
            )
        else:
            compile_result = (prepared.context.compile_result() if prepared is not None
                              else hierarchy_result.get("compile_result"))
            if not isinstance(compile_result, dict):
                source_graph_reason = "source_graph_compile_context_unavailable"
                source_graph_receipt = _blocked_source_graph_receipt(
                    "blocked",
                    code=source_graph_reason,
                    stage="compile_manifest",
                )
                attempts.append(
                    _backend_attempt(
                        "source_graph", "blocked", reason=source_graph_reason
                    )
                )
            else:
                scope_targets = [signal_path]
                while True:
                    operation_metrics.set_value("source_graph_phase", "adapter")
                    adapter_started = time.perf_counter()
                    try:
                        await validate_source_trace()
                        plan = await _run_in_cancellable_thread(
                            lambda: trace_plan_state.build(scope_targets) if trace_plan_state is not None
                            else build_source_graph_trace_plan(
                                compile_log=compile_log,
                                compile_result=compile_result,
                                hierarchy_result=hierarchy_result,
                                hierarchy_snapshot_sha256=(
                                    hierarchy_snapshot_sha256
                                ),
                                signal_paths=tuple(scope_targets),
                                top_hint=top_hint,
                                max_hops=max_depth,
                                frontend_version=config.frontend_version,
                                runtime_plusarg_allowlist=(
                                    config.runtime_plusarg_allowlist
                                ),
                            )
                        )
                    except OperationCancelled as exc:
                        raise asyncio.CancelledError from exc
                    except (KdbBindingChanged, ExecutionBindingChanged, CaptureAborted,
                            design_context_runtime.ContextUnavailable, TimeoutError):
                        raise
                    except Exception:  # noqa: BLE001
                        plan = None
                    adapter_wall_ms = (time.perf_counter() - adapter_started) * 1000.0
                    operation_metrics.set_value(
                        "source_graph_adapter_ms", adapter_wall_ms
                    )
                    _accumulate_source_graph_trace_metrics(
                        trace_metrics,
                        adapter_wall_ms=adapter_wall_ms,
                    )
                    if plan is None:
                        source_graph_reason = "source_graph_adapter_failed"
                        source_graph_receipt = _blocked_source_graph_receipt(
                            "blocked",
                            code=source_graph_reason,
                            stage="target_scope",
                            adapter_wall_ms=adapter_wall_ms,
                        )
                        attempts.append(
                            _backend_attempt(
                                "source_graph",
                                "failed",
                                reason=source_graph_reason,
                            )
                        )
                        break
                    if plan.status is AdapterStatus.BLOCKED:
                        assert plan.receipt.blocker is not None
                        source_graph_reason = (
                            f"source_graph_{plan.receipt.blocker.code}"
                        )
                        source_graph_receipt = _blocked_source_graph_receipt(
                            "blocked",
                            code=plan.receipt.blocker.code,
                            stage=plan.receipt.blocker.stage,
                            adapter=plan.receipt.to_dict(),
                            adapter_wall_ms=adapter_wall_ms,
                        )
                        attempts.append(
                            _backend_attempt(
                                "source_graph",
                                "blocked",
                                reason=source_graph_reason,
                            )
                        )
                        break

                    assert plan.request is not None
                    await validate_source_trace()
                    operation_metrics.set_value("source_graph_phase", "prepare")
                    try:
                        runtime = get_source_graph_runtime(config)
                        outcome = await runtime.prepare(
                            plan.request,
                            timeout_seconds=config.timeout_sec,
                        )
                    except OperationCancelled as exc:
                        raise asyncio.CancelledError from exc
                    except (KdbBindingChanged, ExecutionBindingChanged, CaptureAborted,
                            design_context_runtime.ContextUnavailable, TimeoutError):
                        raise
                    except RuntimeError:
                        outcome = None
                        source_graph_reason = "source_graph_runtime_config_changed"
                    except Exception:  # noqa: BLE001
                        outcome = None
                        source_graph_reason = "source_graph_prepare_failed"

                    artifact_attempt_count += 1
                    attempted_artifact_fingerprints.append(
                        compute_source_graph_build_key(plan.request).digest
                    )
                    if outcome is None:
                        source_graph_receipt = _blocked_source_graph_receipt(
                            "ready",
                            code=source_graph_reason,
                            stage="runtime_prepare",
                            adapter=plan.receipt.to_dict(),
                            adapter_wall_ms=adapter_wall_ms,
                        )
                        source_graph_receipt["prepare_status"] = "build_failed"
                        source_graph_receipt["effective_timeout_sec"] = (
                            config.timeout_sec
                        )
                        source_graph_receipt["build_key_sha256"] = (
                            attempted_artifact_fingerprints[-1]
                        )
                        source_graph_receipt["compile_fingerprint_sha256"] = (
                            plan.request.identity.compile_inputs.fingerprint
                        )
                        attempts.append(
                            _backend_attempt(
                                "source_graph",
                                "failed",
                                reason=source_graph_reason,
                            )
                        )
                        break

                    if prepared is not None and outcome.status is PrepareStatus.TIMED_OUT:
                        raise TimeoutError("source trace preparation deadline")
                    await validate_source_trace()
                    if trace_plan_state is not None:
                        trace_plan_state.observe(outcome)
                    _record_source_graph_prepare_metrics(outcome)
                    _accumulate_source_graph_trace_metrics(
                        trace_metrics,
                        prepare_metrics=outcome.metrics,
                    )
                    source_graph_receipt = _source_graph_receipt_from_prepare(
                        plan,
                        outcome,
                        adapter_wall_ms=adapter_wall_ms,
                    )
                    if outcome.status is PrepareStatus.CANCELLED:
                        operation_metrics.set_value("source_graph_phase", "cancelled")
                        raise asyncio.CancelledError
                    if outcome.status is not PrepareStatus.READY:
                        source_graph_reason = _SOURCE_GRAPH_PREPARE_REASONS.get(
                            outcome.status,
                            "source_graph_prepare_failed",
                        )
                        attempts.append(
                            _backend_attempt(
                                "source_graph",
                                (
                                    "timed_out"
                                    if outcome.status is PrepareStatus.TIMED_OUT
                                    else "failed"
                                ),
                                reason=source_graph_reason,
                                coverage_status=(
                                    outcome.coverage_status.value
                                    if outcome.coverage_status is not None
                                    else None
                                ),
                            )
                        )
                        break

                    assert outcome.entry is not None
                    selected_artifact_fingerprint = source_artifact_fingerprint(outcome.entry)
                    attempted_artifact_fingerprints[-1] = selected_artifact_fingerprint
                    source_backend = _source_graph_backend_for_plan(outcome.entry, plan)
                    if trace_plan_state is not None:
                        source_backend.query_budget = trace_plan_state.budget
                    trace_backend = SourceGraphTraceConnectivityBackend(
                        backend=source_backend,
                        guard=(PreparedTraceArtifactGuard(outcome.entry, plan) if prepared is not None else None),
                        artifact_scope=(outcome.entry.artifact_scope_receipt.scope),
                        hierarchy_result=hierarchy_result,
                        artifact_fingerprint_sha256=(selected_artifact_fingerprint),
                    )
                    source_graph_attempted = True
                    operation_metrics.set_value("source_graph_phase", "query")
                    try:
                        source_result, _ = await _run_trace_x_attempt(
                            backend=trace_backend,
                            wave_path=wave_path,
                            **({"root_binding": root_binding} if root_binding else {}),
                            signal_path=signal_path,
                            time_ps=time_ps,
                            compile_log=compile_log,
                            top_hint=top_hint,
                            max_depth=max_depth,
                            simulator=simulator,
                            abort_on_backend_fallback=False,
                            upstream_scope_guard=(trace_backend.require_scope),
                            **({"parser_observer": wave_guard.observe} if wave_guard else {}),
                            **({"backend_guard": prepared.binding.require_policy_current} if prepared else {}),
                        )
                    except OperationCancelled as exc:
                        raise asyncio.CancelledError from exc
                    except (KdbBindingChanged, ExecutionBindingChanged, CaptureAborted, design_context_runtime.ContextUnavailable, TimeoutError):
                        raise
                    except SourceGraphTraceScopeExpansion as exc:
                        attempted_query_count += len(
                            trace_backend.ledger.query_fingerprints_sha256
                        )
                        _accumulate_source_graph_trace_metrics(
                            trace_metrics,
                            query_wall_ms=trace_backend.query_wall_ms,
                        )
                        new_targets = [
                            path
                            for path in exc.signal_paths
                            if path not in scope_targets
                        ]
                        changed_scope = trace_plan_state.expand(exc) if trace_plan_state is not None else False
                        if not new_targets and not changed_scope:
                            source_graph_reason = "source_graph_scope_expansion_stalled"
                            source_graph_receipt["blocker"] = {
                                "code": "scope_expansion_stalled",
                                "stage": "target_scope",
                            }
                            attempts.append(
                                _backend_attempt(
                                    "source_graph",
                                    "blocked",
                                    reason=source_graph_reason,
                                )
                            )
                            break
                        if (
                            len(scope_targets) + len(new_targets)
                            > config.frontier_max_instances
                        ):
                            if prepared is not None:
                                raise CaptureAborted("source_scope_limit")
                            source_graph_reason = "source_graph_frontier_instance_limit"
                            source_graph_receipt["blocker"] = {
                                "code": "frontier_instance_limit",
                                "stage": "target_scope",
                            }
                            attempts.append(
                                _backend_attempt(
                                    "source_graph",
                                    "blocked",
                                    reason=source_graph_reason,
                                )
                            )
                            break
                        scope_targets.extend(new_targets)
                        scope_expansion_count += 1
                        restart_reasons.append("source_graph_scope_expansion")
                        # The partial chain and its artifact are intentionally
                        # discarded. Rebuild the exact union and restart root.
                        continue
                    except SourceGraphTraceFallbackRequired as exc:
                        attempted_query_count += len(
                            trace_backend.ledger.query_fingerprints_sha256
                        )
                        _accumulate_source_graph_trace_metrics(
                            trace_metrics,
                            query_wall_ms=trace_backend.query_wall_ms,
                        )
                        source_graph_reason = exc.code
                        source_graph_receipt["blocker"] = {
                            "code": exc.code,
                            "stage": "query",
                        }
                        if trace_backend.ledger.last_query_receipt is not None:
                            _merge_source_graph_query_receipt(
                                source_graph_receipt,
                                trace_backend.ledger.last_query_receipt,
                                query_wall_ms=trace_backend.query_wall_ms,
                            )
                        source_graph_receipt.update(trace_backend.ledger.to_dict())
                        attempts.append(
                            _backend_attempt(
                                "source_graph",
                                "inconclusive",
                                reason=source_graph_reason,
                                coverage_status=(
                                    source_graph_receipt.get("coverage_status")
                                ),
                            )
                        )
                        break
                    except Exception:  # noqa: BLE001
                        attempted_query_count += len(
                            trace_backend.ledger.query_fingerprints_sha256
                        )
                        _accumulate_source_graph_trace_metrics(
                            trace_metrics,
                            query_wall_ms=trace_backend.query_wall_ms,
                        )
                        source_graph_reason = "source_graph_trace_query_failed"
                        source_graph_receipt["blocker"] = {
                            "code": "trace_query_failed",
                            "stage": "query",
                        }
                        attempts.append(
                            _backend_attempt(
                                "source_graph",
                                "failed",
                                reason=source_graph_reason,
                            )
                        )
                        break
                    else:
                        await validate_source_trace()
                        final_query_count = len(
                            trace_backend.ledger.query_fingerprints_sha256
                        )
                        attempted_query_count += final_query_count
                        _accumulate_source_graph_trace_metrics(
                            trace_metrics,
                            query_wall_ms=trace_backend.query_wall_ms,
                        )
                        if trace_backend.ledger.last_query_receipt is not None:
                            _merge_source_graph_query_receipt(
                                source_graph_receipt,
                                trace_backend.ledger.last_query_receipt,
                                query_wall_ms=trace_backend.query_wall_ms,
                            )
                        ledger_receipt = trace_backend.ledger.to_dict()
                        source_graph_receipt.update(ledger_receipt)
                        coverage_statuses = trace_backend.ledger.coverage_statuses
                        if "inconclusive" in coverage_statuses:
                            source_graph_receipt["coverage_status"] = "inconclusive"
                        elif "partial" in coverage_statuses:
                            source_graph_receipt["coverage_status"] = "partial"
                        source_graph_receipt["coverage_gap_codes"] = sorted(
                            {
                                *source_graph_receipt.get("coverage_gap_codes", []),
                                *ledger_receipt["query_gap_codes"],
                            }
                        )
                        source_graph_receipt["artifact_attempt_count"] = (
                            artifact_attempt_count
                        )
                        source_graph_receipt["scope_expansion_count"] = (
                            scope_expansion_count
                        )
                        source_graph_receipt["attempted_query_count"] = (
                            attempted_query_count
                        )
                        source_graph_receipt[
                            "attempted_artifact_fingerprints_sha256"
                        ] = list(attempted_artifact_fingerprints)
                        source_graph_receipt["metrics"].update(trace_metrics)
                        _publish_source_graph_trace_metrics(trace_metrics)
                        operation_metrics.set_value(
                            "source_graph_trace_query_count", final_query_count
                        )
                        operation_metrics.set_value(
                            "source_graph_trace_artifact_attempt_count",
                            artifact_attempt_count,
                        )
                        operation_metrics.set_value(
                            "source_graph_trace_scope_expansion_count",
                            scope_expansion_count,
                        )
                        attempts.append(
                            _backend_attempt(
                                "source_graph",
                                "success",
                                coverage_status=(
                                    source_graph_receipt.get("coverage_status")
                                ),
                            )
                        )
                        operation_metrics.set_value("source_graph_phase", "complete")
                        return await _finalize_trace(
                            source_result,
                            actual_backend="source_graph",
                            fallback_reason=npi_reason,
                            source_graph_receipt=source_graph_receipt,
                        )

    # Static is a whole-trace recomputation. No NPI or Source Graph node facts
    # survive into this payload; only identity-free attempt receipts remain.
    operation_metrics.set_value("source_graph_phase", "fallback")
    source_graph_receipt["fallback_used"] = True
    source_graph_receipt["artifact_attempt_count"] = artifact_attempt_count
    source_graph_receipt["scope_expansion_count"] = scope_expansion_count
    source_graph_receipt["attempted_query_count"] = attempted_query_count
    source_graph_receipt["attempted_artifact_fingerprints_sha256"] = list(
        attempted_artifact_fingerprints
    )
    source_graph_receipt["metrics"].update(trace_metrics)
    _publish_source_graph_trace_metrics(trace_metrics)
    operation_metrics.set_value(
        "source_graph_trace_artifact_attempt_count", artifact_attempt_count
    )
    operation_metrics.set_value(
        "source_graph_trace_scope_expansion_count", scope_expansion_count
    )
    if source_graph_attempted or artifact_attempt_count:
        restart_reasons.append("source_graph_to_static")
    operation_metrics.set_value(
        "source_graph_trace_restart_count", len(restart_reasons)
    )
    static_backend = StaticConnectivityBackend()
    if prepared is not None:
        static_backend.bind_compile_context(prepared.context.compile_result())
    try:
        static_result, _ = await _run_trace_x_attempt(
            backend=static_backend,
            wave_path=wave_path,
            **({"root_binding": root_binding} if root_binding else {}),
            signal_path=signal_path,
            time_ps=time_ps,
            compile_log=compile_log,
            top_hint=top_hint,
            max_depth=max_depth,
            simulator=simulator,
            abort_on_backend_fallback=False,
            **({"parser_observer": wave_guard.observe} if wave_guard else {}),
            **({"backend_guard": prepared.binding.require_policy_current} if prepared else {}),
        )
    except OperationCancelled as exc:
        raise asyncio.CancelledError from exc
    attempts.append(_backend_attempt("static", "success"))
    final_reason = (
        source_graph_reason
        if source_graph_attempted or artifact_attempt_count
        else npi_reason or source_graph_reason
    )
    return await _finalize_trace(
        static_result,
        actual_backend="static",
        fallback_reason=final_reason,
        source_graph_receipt=source_graph_receipt,
    )


def _finalize_connectivity_backend_status(
    result: dict,
    backend_status: dict,
    backend,
) -> tuple[dict, str]:
    """Merge internal backend receipts into the public, validated status."""

    status = dict(backend_status)
    status.pop("_npi_selection_reason", None)
    status["backend"] = backend.name
    fallback_reason = result.get("_npi_fallback_reason")
    actual_backend = "static" if fallback_reason else backend.name
    status["actual_backend"] = actual_backend
    if fallback_reason:
        status["fallback_reason"] = fallback_reason
    execution = result.pop("_npi_execution_status", None)
    if isinstance(execution, dict):
        for key in ("execution_mode", "scheduler_status", "worker_status"):
            if key in execution:
                status[key] = execution[key]
    elif getattr(backend, "execution_mode", None) == "local":
        status["execution_mode"] = "local"
    kdb_status = _npi_kdb_status(backend)
    if kdb_status is not None:
        degraded = kdb_status.get("load_quality") == "degraded"
        status["kdb_degraded"] = degraded
        if degraded:
            status["kdb_validation_status"] = "elaboration_error"
            if "error_count" in kdb_status:
                status["kdb_error_count"] = kdb_status["error_count"]
            if "error_log" in kdb_status:
                status["kdb_error_log"] = kdb_status["error_log"]
    if actual_backend == "verdi_npi" and not status.get("kdb_degraded"):
        status["parser_match"] = "exact"
    result.pop("_npi_fallback_reason", None)
    return status, actual_backend


def _get_parser(wave_path: str):
    """Return a cached parser instance to avoid reparsing VCDs or reopening FSDBs."""
    ext = wave_path.lower().rsplit(".", 1)[-1]
    try:
        signature = _get_wave_signature(wave_path)
    except (FileNotFoundError, PermissionError) as exc:
        if ext == "fst":
            code = "fst_file_not_found" if isinstance(exc, FileNotFoundError) else "fst_permission_denied"
            raise FstError(f"{code}: {wave_path}") from exc
        raise
    cached = _parser_cache.get(wave_path)
    if cached is not None and cached[0] == signature:
        _lru_touch(_parser_cache, wave_path)
        return cached[1]
    if cached is not None:
        _parser_cache.pop(wave_path, None)
        discard_clock_edges(cached[1])
        _dispose_cached_object(cached[1])
    if ext == "vcd":
        parser = VCDParser(wave_path)
    elif ext == "fsdb":
        parser = FSDBParser(wave_path)
    elif ext == "fst":
        from src.fst_parser import FSTParser
        parser = FSTParser(wave_path)
    else:
        raise ValueError(f"Unsupported waveform format: .{ext}")
    _parser_cache[wave_path] = (signature, parser)
    _evict_parser_cache_locked(wave_path)
    return parser


def _prepare_signal_transitions_result(
    result: dict, max_transitions: int
) -> schemas.SignalTransitionsResult:
    """Apply the public return cap while preserving native-prefix honesty."""
    if type(max_transitions) is not int or max_transitions < 1:
        raise ValueError("max_transitions must be a positive integer")
    transitions = result.get("transitions") or []
    native_truncated = bool(result.get("transition_count_is_lower_bound"))
    total = result.get("transition_count", len(transitions))
    if total > max_transitions:
        result["transitions"] = transitions[:max_transitions]
        result["truncated"] = True
        if native_truncated:
            result["hint"] = (
                f"showing the first {max_transitions} of at least "
                f"{total} transitions; native output also reached "
                "its buffer limit, so transition_count is a lower bound. "
                "Narrow [start_time_ps, end_time_ps]."
            )
        else:
            result["hint"] = (
                f"showing the first {max_transitions} of {total} transitions; "
                "narrow [start_time_ps, end_time_ps] or raise max_transitions explicitly"
            )
    elif native_truncated:
        result["hint"] = (
            "native output reached its buffer limit; transitions contains only "
            "a prefix and transition_count is a lower bound. Narrow "
            "[start_time_ps, end_time_ps] for complete data."
        )
    return schemas.SignalTransitionsResult.model_validate(result)


def _detect_wave_clock(parser) -> tuple[str | None, int | None]:
    """Best-effort clock auto-detect, cached on the parser instance."""
    cached = getattr(parser, "_cached_clock_info", None)
    if cached is not None:
        return cached

    clock_path: str | None = None
    period_ps: int | None = None
    detect_reason: str | None = None
    cacheable = True

    try:
        candidate_paths: set[str] = set()
        for keyword in ("clk", "clock"):
            try:
                search = parser.search_signals(keyword, max_results=20)
            except OperationCancelled:
                raise
            except Exception as exc:
                if detect_reason is None:
                    detect_reason = (
                        f"search_signals({keyword!r}) failed: "
                        f"{type(exc).__name__}: {exc}"
                    )
                continue
            for item in search.get("results", []):
                if item.get("width", 0) == 1 and item.get("path"):
                    candidate_paths.add(item["path"])

        scored: list[tuple[str, int, int, bool]] = []
        for candidate in sorted(
            candidate_paths, key=lambda path: (path.count("."), len(path))
        ):
            try:
                compact = (_read_fsdb_clock_edges(parser, candidate, "posedge", 0,
                    CLOCK_DETECT_SAMPLE_PS) if isinstance(parser, FSDBParser) else None)
                if compact is not None:
                    edge_times, period, complete = compact
                    edge_count = len(edge_times)
                    del edge_times, compact  # Release a large index before the next candidate.
                    if not complete:
                        cacheable = False
                        raise RuntimeError("incomplete clock event pages")
                else:
                    transitions = parser.get_transitions(
                        candidate, 0, CLOCK_DETECT_SAMPLE_PS
                    ).get("transitions", [])
                    edge_times = _extract_edge_times(transitions, "posedge")
                    period = _compute_clock_period_ps(edge_times)
                    edge_count = len(edge_times)
                if period and period > 0:
                    scored.append(
                        (
                            candidate,
                            period,
                            edge_count,
                            is_tool_pseudo_signal(candidate),
                        )
                    )
            except OperationCancelled:
                raise
            except Exception as exc:
                if detect_reason is None:
                    detect_reason = (
                        f"get_transitions({candidate!r}) failed: "
                        f"{type(exc).__name__}: {exc}"
                    )
                continue

        if scored:
            scored.sort(
                key=lambda item: (
                    item[3],
                    -item[2],
                    item[0].count("."),
                    len(item[0]),
                    item[0],
                )
            )
            clock_path, period_ps, _, _ = scored[0]
            detect_reason = None
    except OperationCancelled:
        raise
    except Exception as exc:
        detect_reason = f"{type(exc).__name__}: {exc}"

    try:
        if cacheable:
            parser._cached_clock_info = (clock_path, period_ps)
            parser._cached_clock_detect_reason = detect_reason
    except Exception:
        pass

    return clock_path, period_ps


def _validate_signals_around_time_args(
    parser,
    center_ps: int,
    window_ps: int,
    signal_paths: list[str] | None,
) -> None:
    """Guardrails for get_signals_around_time; raise ValueError with recovery hints."""
    signal_paths = signal_paths or []

    if window_ps < 0:
        raise ValueError("window_ps must be non-negative")

    # FST's first-round boundary excludes clock inference, especially across
    # recording gaps and distinct physical edges sharing one public ps label.
    basic_only = getattr(parser, "_bounded_local_windows", False)
    clock_path, clock_period_ps = (None, None) if basic_only else _detect_wave_clock(parser)

    if clock_period_ps and clock_period_ps > 0:
        requested_cycles = window_ps // clock_period_ps
        if requested_cycles > MAX_WAVE_WINDOW_CYCLES:
            raise ValueError(
                f"window_ps={window_ps} (±{window_ps / 1000:.0f} ns) "
                f"= {requested_cycles} clock cycles, exceeds the per-call cap "
                f"MAX_WAVE_WINDOW_CYCLES={MAX_WAVE_WINDOW_CYCLES} "
                f"(clock_period_ps={clock_period_ps}, detected from {clock_path}). "
                f"This tool is for local causal-chain inspection around a failure "
                f"timestamp. For multi-cycle sampling use get_signals_by_cycle "
                f"(same {MAX_CYCLES_PER_QUERY}-cycle budget). "
                f"Typical window_ps: glitch 1-5 ns; 1 clock cycle = clock_period_ps; "
                f"N cycles = N * clock_period_ps."
            )
    elif window_ps > FALLBACK_WAVE_WINDOW_PS:
        if basic_only:
            raise ValueError(
                f"FST basic window_ps must be <= {FALLBACK_WAVE_WINDOW_PS}; narrow the window. "
                "FST clock inference and cycle queries are not yet validated."
            )
        detect_reason = getattr(parser, "_cached_clock_detect_reason", None)
        reason_suffix = f" (detection error: {detect_reason})" if detect_reason else ""
        raise ValueError(
            f"window_ps={window_ps} (±{window_ps / 1000:.0f} ns) exceeds the "
            f"fallback cap FALLBACK_WAVE_WINDOW_PS={FALLBACK_WAVE_WINDOW_PS} ps "
            f"(auto-detect found no 1-bit clock signal matching 'clk'/'clock' "
            f"in this waveform{reason_suffix}). For multi-cycle sampling use "
            f"get_signals_by_cycle."
        )

    sim_end_ps = 0
    try:
        header = getattr(parser, "get_header", None) or parser.get_summary
        sim_end_ps = int(header().get("simulation_duration_ps") or 0)
    except OperationCancelled:
        raise
    except Exception:
        pass

    if sim_end_ps > 0 and center_ps > sim_end_ps:
        raise ValueError(
            f"center_time_ps={center_ps} ({center_ps / 1000:.0f} ns, "
            f"{center_ps / 1_000_000_000:.3f} ms) is past the recorded waveform end "
            f"(simulation_duration_ps={sim_end_ps}, "
            f"{sim_end_ps / 1_000_000_000:.3f} ms). "
            f"Common pitfall: ns->ps conversion - if the sim log shows `Time: X ns`, "
            f"set center_time_ps = X*1000. Call get_waveform_summary to confirm "
            f"the recorded duration."
        )


def _strip_signals_to_values_only(result: dict) -> None:
    """return_mode='values_only': drop the per-signal transition lists in place.

    Keeps value_at_center, any transient annotation, and error entries; replaces
    transitions_in_window with its length (window_transition_count) so activity
    level stays visible at near-zero cost. annotate_center_transients must run
    BEFORE this — the transient detection needs the window transitions."""
    result["return_mode"] = "values_only"
    for sig in (result.get("signals") or {}).values():
        if not isinstance(sig, dict) or sig.get("error"):
            continue
        window = sig.pop("transitions_in_window", None)
        sig.pop("pre_window_transitions", None)
        if window is not None:
            sig["window_transition_count"] = len(window)


# ═══════════════════════════════════════════════════════════════════
# Tool definitions
# ═══════════════════════════════════════════════════════════════════


# Vertex function declarations use an OpenAPI subset whose ``type`` field is a
# single enum value, so JSON-Schema-style type arrays are rejected.  Express
# integer-or-string inputs through the supported ``anyOf`` keyword instead.
def _integer_or_string_schema() -> dict:
    return {"anyOf": [{"type": "integer"}, {"type": "string"}]}


def _signal_selection_schema() -> dict:
    return {"$ref": "#/$defs/WaveformSignalInput"}


def _strip_schema_titles(schema: dict) -> None:
    """Drop generated display labels, preserving property names and examples."""
    schema.pop("title", None)
    for keyword in ("properties", "patternProperties", "$defs", "definitions", "dependentSchemas"):
        for child in schema.get(keyword, {}).values():
            if isinstance(child, dict):
                _strip_schema_titles(child)
    for keyword in ("items", "additionalProperties", "unevaluatedProperties", "contains",
                    "propertyNames", "not", "if", "then", "else"):
        child = schema.get(keyword)
        if isinstance(child, dict):
            _strip_schema_titles(child)
    for keyword in ("allOf", "anyOf", "oneOf", "prefixItems"):
        for child in schema.get(keyword, []):
            if isinstance(child, dict):
                _strip_schema_titles(child)


def _signal_selection_definitions() -> dict:
    """Keep reusable inputs once per tool, including nested recursive types."""
    expression = schemas.WaveformExpression.model_json_schema()
    definitions = expression.pop("$defs", {})
    definitions["WaveformExpression"] = expression
    definitions["WaveformSignalInput"] = {
        "description": "Paths/selections/{expr,...}; explicit types or "
                       "unsigned dump vectors via wave_bits.",
        "anyOf": [{"type": "string"}, {"$ref": "#/$defs/WaveformSelection"},
                  {"$ref": "#/$defs/WaveformExpression"}]
    }
    return definitions


async def _resolve_packed_fields(args):
    """Semantic work stays outside the wave lock; dump validation stays inside."""
    from src.npi_packed_layout import validate_packed_query
    from src.hierarchy_source_ir import HierarchyQueryBudget
    validate_packed_query({key: args[key] for key in ("source_signal", "fields")})
    status, native = None, None
    def blocked(reason):
        return schemas.PackedFieldsResult(status="mapping_required", reasons=[reason],
            evidence={"native_query": native} if native is not None else {}, backend_status=status)
    fields = args["fields"]
    simulator = _resolve_session_simulator(args)
    root_binding = await _bind_wave_design_root(args, simulator)
    if root_binding:
        args = {**args, 'source_signal': root_binding.to_design(args['source_signal'])}
    prepared, result = args.get("_prepared_design") or args.get("_native_query"), None
    if prepared is not None:
        budget = HierarchyQueryBudget(timeout_sec=args.get("timeout_sec", 30))
        budget.deadline = args.get("_design_query_started", budget.started) + args.get("timeout_sec", 30)
        if prepared.context.selected_top is None:
            return blocked("compile_tops_unresolved")
        native = await _query_prepared_hierarchy(prepared, "resolve_packed_fields",
            {"source_signal": args["source_signal"], "fields": fields}, budget)
        status = schemas.BackendStatus.model_validate(native.pop("backend_status"))
        if native.get("status") == "resolved":
            result = {"status": "resolved", "fields": {
                name: {"path": args["signal_path"], "bits": bits} for name, bits in native["field_bits"].items()},
                "evidence": {"source_signal": args["source_signal"], "declared_range": native["declared_range"],
                    "layout_source": "verdi_npi_bit_identity", "artifact_identity": native["artifact_identity"],
                    "native_query": native, "validity": ("kdb_only; source_association_unverified" if args.get("_native_query") else "current_compile_snapshot; re-resolve after input changes")}}
        elif native["analysis_limits"]:
            return blocked(native["analysis_limits"][0])
    if result is None:
        if args.get("_native_query") is not None:
            from src.native_query import NativeFallback
            raise NativeFallback(status.model_dump().get("attempted_backends", []) if status else [])
        result, reason = await _resolve_source_packed_fields(args, simulator)
        if status is not None:
            raw_status = status.model_dump(mode="json", exclude_unset=True)
            raw_status.update(actual_backend="source_graph" if result is not None else None,
                single_backend_provenance=True,
                attempted_backends=[*raw_status.get("attempted_backends", []),
                    _backend_attempt("source_graph", "success" if result is not None else "blocked",
                        reason=reason, coverage_status="complete" if result is not None else None)])
            if result is not None and "source_graph" in result.get("evidence", {}):
                raw_status["source_graph"] = result["evidence"]["source_graph"]
            status = schemas.BackendStatus.model_validate(raw_status)
        if result is None:
            return blocked(reason)
        if native is not None:
            result["evidence"]["native_query"] = native

    def validate_dump():
        if root_binding:
            from src.scope_metadata import file_identity
            if root_binding.wave_identity != file_identity(args['wave_path']):
                raise ValueError('wave_design_binding_changed')
        parser = _get_parser(args["wave_path"])
        declaration = parser.get_signal_declaration(args["signal_path"])
        if declaration["declared_range"] != result["evidence"]["declared_range"]:
            raise ValueError("dump_and_type_range_mismatch")
        prepare_selections(parser, result["fields"])
    try:
        await _run_in_wave_request(args["wave_path"], validate_dump)
    except (KeyError, ValueError) as exc:
        return blocked(str(exc))
    return schemas.PackedFieldsResult.model_validate({**result, "backend_status": status})


async def _resolve_source_packed_fields(args, simulator):
    """Prepare typed semantic scopes directly from the captured design context."""
    config = get_source_graph_execution_config()
    if not config.enabled or not config.valid:
        return None, "semantic_runtime_unavailable"
    prepared = args.get("_prepared_design") or args.get("_native_query")
    if prepared is not None:
        from src.prepared_source_connectivity import SourceQueryBudget, build_prepared_source_plan
        from src.source_graph_contract import SemanticScopeSearch
        budget = SourceQueryBudget(args["_design_query_started"] + args.get("timeout_sec", 30))

        async def validate():
            budget.remaining()
            if (get_source_graph_execution_config() != config
                    or args.get("_prepared_source_execution", config) != config):
                raise ExecutionBindingChanged()
            await _validate_design_binding(prepared.binding, timeout_sec=min(5, budget.remaining()))
            await _validate_design_source(prepared.context, timeout_sec=min(30, budget.remaining()))
            budget.remaining()

        await validate()
        started = time.perf_counter()
        plan = await _run_in_cancellable_thread(lambda: build_prepared_source_plan(
            context=prepared.context, operation="driver",
            args={"signal_path": args["source_signal"], "max_depth": 0}, config=config,
            search=SemanticScopeSearch(purpose="packed_layout")))
        await validate()
        if plan.status is AdapterStatus.BLOCKED:
            return None, plan.receipt.blocker.code
        if not compute_source_graph_build_key(plan.request).cross_request_reusable:
            return None, "compile_identity_incomplete"
        adapter_ms = (time.perf_counter() - started) * 1000
        with anyio.fail_after(budget.remaining()):
            outcome = await get_source_graph_runtime(config).prepare(
                plan.request, timeout_seconds=min(config.timeout_sec, args.get("timeout_sec", 30)))
        if outcome.status is PrepareStatus.CANCELLED:
            raise asyncio.CancelledError
        if outcome.status is PrepareStatus.TIMED_OUT:
            raise TimeoutError("source layout deadline")
        await validate()
        _record_source_graph_prepare_metrics(outcome)
        if outcome.status is not PrepareStatus.READY:
            return None, "semantic_" + outcome.status.value
        try:
            result = await _run_in_cancellable_thread(lambda: packed_field_selections(
                outcome.entry, args["source_signal"], args["signal_path"], args["fields"]))
        except (ValueError, KeyError) as exc:
            return None, getattr(exc, "code", str(exc))
        await validate()
        result["evidence"]["source_graph"] = _source_graph_receipt_from_prepare(
            plan, outcome, adapter_wall_ms=adapter_ms)
        return result, None
    hierarchy, snapshot = _resolve_hierarchy_context(args["compile_log"], simulator)
    blocker = "current_hierarchy_required"
    if hierarchy is None:
        return None, blocker or "source_context_unavailable"
    # Use the established identity/scope adapter, without an NPI driver query
    # or a guessed layout from names, widths, or port-binding-only artifacts.
    from src.source_graph_adapter import build_source_graph_plan as exact_plan
    def plan_now():
        return exact_plan(compile_log=args["compile_log"], compile_result=hierarchy["compile_result"],
                          hierarchy_result=hierarchy, hierarchy_snapshot_sha256=snapshot,
                          operation=QueryOperation.DRIVER, signal_path=args["source_signal"],
                          top_hint=args.get("top_hint"), max_hops=0,
                          frontend_version=config.frontend_version,
                          runtime_plusarg_allowlist=config.runtime_plusarg_allowlist)
    plan = await _run_in_cancellable_thread(plan_now)
    if plan.status is AdapterStatus.BLOCKED:
        return None, plan.receipt.blocker.code
    if not compute_source_graph_build_key(plan.request).cross_request_reusable:
        return None, "compile_identity_incomplete"
    outcome = await get_source_graph_runtime(config).prepare(plan.request, timeout_seconds=config.timeout_sec)
    if outcome.status is PrepareStatus.CANCELLED:
        raise asyncio.CancelledError
    if outcome.status is not PrepareStatus.READY:
        return None, "semantic_" + outcome.status.value
    # Revalidate current compile bytes after the worker/cache lookup as well.
    current = await _run_in_cancellable_thread(plan_now)
    if current.request != plan.request:
        return None, "compile_identity_changed"
    try:
        result = await _run_in_cancellable_thread(lambda: packed_field_selections(
            outcome.entry, args["source_signal"], args["signal_path"], args["fields"]))
    except (ValueError, KeyError) as exc:
        return None, str(exc)
    return result, None


def _bounded_bootstrap_input_properties() -> dict:
    return {
        "supplementary_compile_logs": {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": 16,
            "description": (
                "Optional complementary compile/elaboration logs used by bounded "
                "bootstrap when no hierarchy handle exists."
            ),
        },
        "allow_bounded_bootstrap": {
            "type": "boolean",
            "default": False,
            "description": (
                "If true and full hierarchy is unavailable, prove a hard-bounded "
                "single-endpoint Source Graph context. Only positive facts may be "
                "returned; no-match remains inconclusive and never triggers a "
                "whole-source Static rescan."
            ),
        },
    }


# Time inputs accept a TimeSpec: an integer (ps), a cursor reference
# "@<name>", or a unit literal like "12.34ns". See src/timespec.py.
_TIMESPEC_HINT = " Accepts an integer (ps), a cursor reference like '@div_3a7c', or a unit literal like '12.34ns'."

_SIGNAL_READBACK_HINT = (
    "Select full paths from results; matches are candidates, not a read list. "
    "At a known time, use get_signal_at_time for one selected signal, or "
    'get_signals_around_time(return_mode="values_only", window_ps=0, '
    "extra_transitions=0) for several. For clock-aligned sequences use "
    "get_signals_by_cycle with an explicit clock and sampling offset; check "
    "returned times/counts and read any missing initial state by timestamp. "
    "For glitches or asynchronous changes use get_signal_transitions or a full "
    "time window. Choose signals, times and clock from the task, not match counts."
)


@app.list_tools()
async def list_tools():
    _tools = [
        Tool(
            name="explain_property",
            description=(
                "Explain located SVA text/source as a bounded typed graph of matches, obligations, "
                "clocks, locals and recursion. One target or ordered items with unique IDs; units "
                "share declarations/macros/parameters/clocks within explicit scopes. Select "
                "target/instance_path/line; definitions/fragments imply no active assert. Optional "
                "pyslang in the Source Graph interpreter; isolated worker, no simulation/proof/LLM "
                "or wave lock. Read syntax_status, semantic_status, context_status and gaps. "
                "run_anchor links exact get_sim_paths/get_formal_paths discovery; otherwise mode "
                "unknown. Formal discovery proves neither enabled roles nor outcomes. Gaps include "
                "source/recovery; label extra AI reasoning as inference. No failed log required."
            ),
            inputSchema=schemas.ExplainPropertyOptions.model_json_schema(),
        ),
        Tool(
            name="prepare_design_context",
            description=(
                "Capture compile inputs, source content identities and include dependencies from "
                "VCS, Xcelium or Verilator logs. Returns an explicit process-scoped design_handle, "
                "coverage gaps, preparation costs and recovery identity. Does not build a hierarchy, "
                "run Slang or check/load a KDB. Input capture completeness is separate from "
                "include resolution and semantic coverage. Replay recovery_context as this tool's "
                "arguments to require the same compile/source identity after eviction or restart; "
                "identity mismatch publishes no handle. Driver/load/path, X-trace and all six hierarchy/source "
                "tools accept design_handle; their first semantic query fixes a KDB candidate and reports validation costs. "
                "Metadata-only queries do not select a backend. An optional kdb_path declares a candidate without "
                "asserting source association. Legacy hierarchy handles retain their existing views."
            ),
            inputSchema=schemas.PrepareDesignContextOptions.model_json_schema(),
        ),
        Tool(
            name="get_sim_paths",
            description=(
                "Discover compile/sim logs and waveforms under verif_root. Omit case_name to list cases. "
                "Explicit sim_log/wave_file/compile_log override those paths; others are auto-discovered. "
                "sim_log anchors related wave/build logs. suggested_calls supplies "
                "parse_sim_log(log_path, simulator) when known."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "verif_root": {
                        "type": "string",
                        "description": "Absolute path to the project's verif/ directory, for example /path/to/project/verif",
                    },
                    "case_name": {
                        "type": "string",
                        "description": "Optional case name, for example case0 (matching make SV_CASE=case0)",
                    },
                    "sim_log": {
                        "type": "string",
                        "description": "Explicit sim log, absolute or relative to verif_root; anchors related wave/build logs.",
                    },
                    "wave_file": {
                        "type": "string",
                        "description": "Explicit FSDB/VCD/FST path, absolute or relative to verif_root; overrides discovery.",
                    },
                    "compile_log": {
                        "type": "string",
                        "description": "Explicit compile/elaborate log, absolute or relative to verif_root; otherwise search case, parent top and sibling build/elab dirs.",
                    },
                },
                "required": ["verif_root"],
            },
        ),
        Tool(
            name="get_formal_paths",
            description=(
                "Discover local formal project directories, role-labelled logs, and exported "
                "VCD/FSDB files under a bounded root. JasperGold is the first discovery provider. "
                "This tool reports filesystem evidence only: it does not parse proof results or "
                "classify a waveform as a counterexample, witness, SST trace, or reachable trace."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "formal_root": {
                        "type": "string",
                        "description": "Absolute local root containing formal run artifacts.",
                    },
                    "formal_tool": {
                        "type": "string",
                        "enum": ["auto", "jaspergold"],
                        "default": "auto",
                        "description": "Discovery provider to run; this is a filter, not proof of artifact origin.",
                    },
                    "project_dir": {
                        "type": "string",
                        "description": "Optional project directory, absolute or relative to formal_root.",
                    },
                    "formal_log": {
                        "type": "string",
                        "description": "Optional formal log, absolute or relative to formal_root.",
                    },
                    "wave_file": {
                        "type": "string",
                        "description": "Optional VCD/FSDB file, absolute or relative to formal_root.",
                    },
                },
                "required": ["formal_root"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="parse_sim_log",
            description=(
                "Group runtime failures from VCS, Xcelium, or Verilator logs. "
                "Pass log_path and simulator, using get_sim_paths.suggested_calls. "
                "Includes first-group context. candidate_previous_logs excludes compile/elaboration logs with bounded sampling. "
                "Verilator compiler/host diagnostics are excluded; unknown time stays null."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "native_time_unit": {
                        "type": "string", "enum": ["fs", "ps", "ns", "us", "ms", "s"],
                        "description": "Verified Verilator bare unit; explicit units win.",
                    },
                    "log_path": {
                        "type": "string",
                        "description": "Absolute sim log from get_sim_paths.sim_logs[].path; use log_path here, sim_log in discovery.",
                    },
                    "simulator": {"type": "string", "description": "vcs / xcelium / verilator"},
                    "max_groups": {
                        "type": "integer",
                        "description": f"Maximum number of error groups to return. Default: {DEFAULT_MAX_GROUPS}",
                        "default": DEFAULT_MAX_GROUPS,
                    },
                    "detail_level": {
                        "type": "string",
                        "enum": ["summary", "compact", "full"],
                        "description": f"Detail level to return. Default: {DEFAULT_DETAIL_LEVEL}",
                        "default": DEFAULT_DETAIL_LEVEL,
                    },
                    "max_events_per_group": {
                        "type": "integer",
                        "description": f"Events per group in compact/full modes. Default: {DEFAULT_MAX_EVENTS_PER_GROUP}",
                        "default": DEFAULT_MAX_EVENTS_PER_GROUP,
                    },
                },
                "required": ["log_path", "simulator"],
            },
        ),
        Tool(
            name="diff_sim_failure_results",
            description=(
                "Compare failure events: resolved, persistent, new, timing, X/Z, and convergence. "
                "For overwritten logs, capture parse_sim_log snapshots before rerunning, "
                "then use snapshot IDs or new_log_path with its previous snapshot."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "native_time_unit": {
                        "type": "string", "enum": ["fs", "ps", "ns", "us", "ms", "s"],
                        "description": "Verified Verilator bare unit; explicit units win.",
                    },
                    "base_log_path": {
                        "type": "string",
                        "description": "Baseline log; alternatively use snapshots or a captured same-path rerun.",
                    },
                    "new_log_path": {
                        "type": "string",
                        "description": "New log path; may be overwritten after baseline capture.",
                    },
                    "base_snapshot_id": {
                        "type": "string",
                        "description": "Baseline log snapshot ID returned by parse_sim_log.",
                    },
                    "new_snapshot_id": {
                        "type": "string",
                        "description": "New log snapshot ID returned by parse_sim_log.",
                    },
                    "simulator": {
                        "type": "string",
                        "description": "vcs / xcelium / verilator / auto; session default.",
                    },
                },
                "required": [],
            },
        ),
        Tool(
            name="get_error_context",
            description=(
                "Extract raw log text around a given error line. "
                "Typically used with first_line returned by parse_sim_log."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "log_path": {
                        "type": "string",
                        "description": "Absolute path to the simulation log, for example irun.log",
                    },
                    "line": {
                        "type": "integer",
                        "description": "Center error line number",
                    },
                    "before": {
                        "type": "integer",
                        "description": f"Number of lines before the target line. Default: {DEFAULT_LOG_CONTEXT_BEFORE}",
                        "default": DEFAULT_LOG_CONTEXT_BEFORE,
                    },
                    "after": {
                        "type": "integer",
                        "description": f"Number of lines after the target line. Default: {DEFAULT_LOG_CONTEXT_AFTER}",
                        "default": DEFAULT_LOG_CONTEXT_AFTER,
                    },
                },
                "required": ["log_path", "line"],
            },
        ),
        Tool(
            name="search_signals",
            description=(
                "Search for signals in a waveform file (FSDB/VCD/FST) and return full hierarchical paths. "
                "Use this when the client knows a leaf signal name but not the full path. "
                "keyword accepts a single string OR a list of strings: pass a list to batch several "
                "lookups in one call (one result entry per keyword, in input order) instead of issuing "
                "consecutive single-keyword searches. "
                "Each result also carries `direction` (input/output/inout/implicit/...) and `var_type` "
                "(wire/reg/integer/real/parameter/memory/...), so callers can filter by port direction "
                "or language type within a scope by combining a hierarchical keyword with these fields — "
                "no separate listing tool is needed. "
                "Note: VCD format does not encode port direction; `direction` is always null for VCD waves, "
                "while `var_type` is populated. FSDB populates both. "
                "FSDB search uses a scope-tree index and does not read value changes, so it scales well to large files. "
                "FSDB support depends on fsdb_runtime.enabled returned by get_sim_paths."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "wave_path": {
                        "type": "string",
                        "description": "Absolute path to the waveform file",
                    },
                    "keyword": {
                        "anyOf": [
                            {"type": "string"},
                            {
                                "type": "array",
                                "items": {"type": "string"},
                                "minItems": 1,
                                "maxItems": SIGNAL_SEARCH_MAX_KEYWORDS,
                            },
                        ],
                        "description": "Signal keyword (for example s_bits, clk, or data), or a list of "
                        f"keywords (max {SIGNAL_SEARCH_MAX_KEYWORDS}) to batch several "
                        "lookups in one call — prefer the list form over consecutive "
                        "single-keyword calls",
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Maximum number of matches to return. Default: 50",
                        "default": 50,
                    },
                },
                "required": ["wave_path", "keyword"],
            },
        ),
        Tool(
            name="get_signal_at_time",
            description="Read a signal or evaluate an SV expression at one time. Pass formulas as {expr,bindings,types} or explicitly use typing=wave_bits. FSDB support depends on fsdb_runtime.enabled.",
            inputSchema={
                "type": "object",
                "properties": {
                    "wave_path": {"type": "string"},
                    "signal_path": {
                        "type": "string",
                        "description": "Full hierarchical path, for example top_tb.dut.s_bits. A bare bus name (no [msb:lsb]) is auto-completed when it resolves uniquely (resolved_from echoes the input); an unresolved name raises with a did_you_mean list.",
                    },
                    "time_ps": {
                        **_integer_or_string_schema(),
                        "description": "Query time." + _TIMESPEC_HINT,
                    },
                },
                "required": ["wave_path", "signal_path", "time_ps"],
            },
        ),
        Tool(
            name="get_signal_transitions",
            description=(
                "Return signal or SV expression transitions over the strict closed time range "
                "[start_time_ps, end_time_ps] (capped at "
                f"{TRANSITIONS_MAX_RETURNED} by default; truncated=true + hint mark a clipped "
                "result, transition_count is always the total found). FSDB support depends "
                "on fsdb_runtime.enabled. The last value-change strictly before the window "
                "is returned separately as predecessor and is never mixed into transitions."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "wave_path": {"type": "string"},
                    "signal_path": {"type": "string"},
                    "start_time_ps": {
                        **_integer_or_string_schema(),
                        "default": 0,
                        "description": "Window start." + _TIMESPEC_HINT,
                    },
                    "end_time_ps": {
                        **_integer_or_string_schema(),
                        "default": -1,
                        "description": "-1 means through the end of simulation."
                        + _TIMESPEC_HINT,
                    },
                    "max_transitions": {
                        "type": "integer",
                        "default": TRANSITIONS_MAX_RETURNED,
                        "description": "Cap on returned transitions (earliest in range kept). "
                        "Raise explicitly only for deliberate bulk extraction; "
                        "prefer narrowing the time range.",
                    },
                },
                "required": ["wave_path", "signal_path"],
            },
        ),
        Tool(
            name="get_signals_around_time",
            description=(
                "Return values and transitions for signals or SV expressions in a NARROW window "
                "around a target timestamp (typically the failure time). Designed for "
                "local causal-chain inspection; NOT for bulk trace extraction. For "
                "round-by-round or multi-cycle sampling use get_signals_by_cycle.\n"
                "\n"
                "Unit reminder: all times are picoseconds. If the sim log reports "
                "`Time: X ns`, set center_time_ps = X*1000 (example: 75,100 ns -> "
                "75,100,000 ps).\n"
                "\n"
                "Typical window_ps:\n"
                "  - Glitch inspection:     1,000 - 5,000 ps\n"
                "  - One clock cycle:       = clock_period_ps (NOT exposed by\n"
                "                             get_waveform_summary; use\n"
                "                             get_signals_by_cycle after you\n"
                "                             identify a clock_path, or read it\n"
                "                             from your sim environment /\n"
                "                             compile log)\n"
                "  - N cycles around fail:  N * clock_period_ps\n"
                "\n"
                "The server enforces a cap of MAX_WAVE_WINDOW_CYCLES (default 256) "
                "clock cycles per call, computed at runtime from an auto-detected "
                "clock_period_ps. It also rejects center_time_ps past the recorded "
                "simulation end. For multi-cycle sampling, get_signals_by_cycle "
                "still requires an explicit clock_path. FSDB support depends on "
                "fsdb_runtime.enabled.\n"
                "\n"
                "If a value_at_center is a SUB-CYCLE TRANSIENT — a combinational "
                "glitch at the clock edge that settles back within the same cycle "
                "(e.g. an interconnect mux re-settling to idle for ~1ns at each edge) "
                "— the result sets `transient_note` and the signal carries "
                "`center_transient`/`center_settles_to`/`center_settle_ps`. Treat the "
                "SETTLED value as the protocol value; do not attribute a root cause to "
                "an edge-sampled value that is flagged transient.\n"
                "\n"
                'return_mode="values_only" keeps the atomic multi-signal sample but '
                "strips the transition lists from every signal: each entry carries "
                "value_at_center + window_transition_count (+ any transient "
                "annotation, computed before stripping). Use it when you only need "
                "the values at one instant — e.g. comparing the same time point "
                "across several traces — instead of paying for transition history "
                "or falling back to one get_signal_at_time call per signal."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "wave_path": {"type": "string"},
                    "signal_paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of full hierarchical signal paths. A bare bus name (no [msb:lsb]) is auto-completed when unique (see resolved_aliases); unresolved names get did_you_mean entries in signal_suggestions.",
                    },
                    "center_time_ps": {
                        **_integer_or_string_schema(),
                        "description": (
                            "Center time in PICOSECONDS (not ns). Convert sim-log ns "
                            "via *1000. Must be within the waveform duration reported "
                            "by get_waveform_summary." + _TIMESPEC_HINT
                        ),
                    },
                    "window_ps": {
                        "type": "integer",
                        "description": (
                            f"Half-window in ps (center +/- window_ps). "
                            f"Default: {DEFAULT_WAVE_WINDOW_PS}. "
                            f"Hard cap: MAX_WAVE_WINDOW_CYCLES clock cycles. "
                            f"For N-cycle sweeps prefer get_signals_by_cycle."
                        ),
                        "default": DEFAULT_WAVE_WINDOW_PS,
                    },
                    "extra_transitions": {
                        "type": "integer",
                        "description": f"Extra transitions to include before the time window. Default: {DEFAULT_EXTRA_TRANSITIONS}. 0 means none.",
                        "default": DEFAULT_EXTRA_TRANSITIONS,
                    },
                    "return_mode": {
                        "type": "string",
                        "enum": ["full", "values_only"],
                        "default": "full",
                        "description": (
                            "values_only drops transitions_in_window/pre_window_transitions "
                            "from every signal, returning value_at_center + "
                            "window_transition_count (+ transient annotation). "
                            "Compact point-sample mode for multi-trace value comparison."
                        ),
                    },
                },
                "required": ["wave_path", "signal_paths", "center_time_ps"],
            },
        ),
        Tool(
            name="get_signals_by_cycle",
            description=(
                "Sample signals or SV expressions each cycle; dynamic indices are re-evaluated at every sample. "
                "Useful for state machines, pipelines, and round-by-round algorithm checks. "
                "Choose start_cycle OR start_time_ps. With end_time_ps, num_cycles limits the window's returned cycles. "
                "Use cycle_index_origin=window with start_time_ps for bounded local cycles; inspect local_coverage. "
                f"At most {MAX_CYCLES_PER_QUERY} cycles; check capped and continue with the next start_cycle. "
                "sample_phase=before reads strictly before each edge; omit sample_offset_ps or set 0. "
                "Default after samples edge+1ps; sample_offset_ps must be >=0. "
                "Check returned sample times and counts: an initially high clock is not a "
                "rising edge, so read any required initial state separately by timestamp."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "wave_path": {
                        "type": "string",
                        "description": "Absolute path to the waveform file",
                    },
                    "clock_path": {
                        "type": "string",
                        "description": "Full hierarchical clock path, for example top_tb.des_clk",
                    },
                    "edge": {
                        "type": "string",
                        "enum": ["posedge", "negedge"],
                        "description": "Sampling edge. Default: posedge",
                        "default": "posedge",
                    },
                    "signal_paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of full hierarchical signal paths to sample. A bare bus name (no [msb:lsb]) is auto-completed when unique (see resolved_aliases); unresolved names get did_you_mean entries in signal_suggestions.",
                    },
                    "start_cycle": {
                        "type": "integer",
                        "description": "Starting cycle index (0-based). Default: 0. Mutually exclusive with start_time_ps.",
                        "default": 0,
                        "minimum": 0,
                    },
                    "cycle_index_origin": {
                        "type": "string",
                        "enum": ["global", "window"],
                        "description": "Default global preserves simulation-wide numbering. window requires start_time_ps, numbers from zero locally, and stops at the first clock gap or read budget.",
                    },
                    "num_cycles": {
                        "type": "integer",
                        "description": f"Maximum cycles to return. Default: 16 without end_time_ps; otherwise all window edges, capped at {MAX_CYCLES_PER_QUERY}.",
                        "minimum": 0,
                    },
                    "start_time_ps": {
                        **_integer_or_string_schema(),
                        "description": "Alternative start axis: window start; snapped to the first clock edge at/after this time. Mutually exclusive with start_cycle."
                        + _TIMESPEC_HINT,
                    },
                    "end_time_ps": {
                        **_integer_or_string_schema(),
                        "description": "Inclusive window end. Optional num_cycles limits returned edges; capped=true means the whole window was not returned."
                        + _TIMESPEC_HINT,
                    },
                    "sample_phase": {
                        "type": "string",
                        "enum": ["after", "before"],
                        "description": "after (default): edge plus offset. before: last value strictly before the physical edge, excluding all same-timestamp updates.",
                    },
                    "sample_offset_ps": {
                        "type": "integer",
                        "description": "Offset in ps: after defaults to 1; before requires 0 or omission. Negative offsets are unsupported; use sample_phase=before for accepted inputs.",
                        "minimum": 0,
                    },
                },
                "required": ["wave_path", "clock_path", "signal_paths"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_waveform_summary",
            description=("Return waveform format, duration, scale, top modules and a bounded signal sample. "
                         "For FSDB, read metadata_query_mode, sample_signals_order and top_modules_complete; "
                         "a sample never proves full-design coverage. FSDB support depends on fsdb_runtime.enabled."),
            inputSchema={
                "type": "object",
                "properties": {
                    "wave_path": {"type": "string"},
                },
                "required": ["wave_path"],
            },
        ),
        Tool(
            name="build_tb_hierarchy",
            description=(
                "Use for an explicitly requested full RTL/TB view or legacy hierarchy handle. "
                "Stream one compile/elaborate log plus optional complementary phase logs, scan source files, and cache the full testbench hierarchy server-side without retaining raw source bodies. "
                "For split VCS flows, prefer the source-compile log as compile_log and pass VHDL/source/elaboration companions in build order; later connectivity tools continue using that primary path. "
                "Returns a SLIM payload: project, stats, tree_skeleton (depth 2), interfaces, ambiguous_basenames, "
                "build_metrics, and hierarchy_handle. A configured timeout/source-byte guard returns build_status='blocked' plus a fixed blocker and no handle. Use a completed handle with get_tb_subtree / lookup_tb_files / find_tb_instance / "
                "get_tb_file_detail / get_tb_class_hierarchy / dump_tb_section to access the full data on demand."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "compile_log": {
                        "type": "string",
                        "description": "Absolute path to the primary compile or elaborate log",
                    },
                    "supplementary_compile_logs": {
                        "type": "array",
                        "items": {"type": "string"},
                        "maxItems": 16,
                        "description": (
                            "Optional ordered complementary compile/elaboration logs "
                            "from the same simulator build; their order participates "
                            "in the hierarchy and Source Graph identity"
                        ),
                    },
                    "simulator": {
                        "type": "string",
                        "description": "vcs / xcelium / verilator / auto (default: auto)",
                        "default": "auto",
                    },
                },
                "required": ["compile_log"],
            },
        ),
        Tool(
            name="scan_structural_risks",
            description=(
                "Scan compiled RTL/TB for structural risks. fast runs lexical rules only. auto (default) "
                "also tries existing/cached KDBs through Verdi NPI, then reuses compatible source semantic "
                "results for missing categories without a cold Slang build. deep also allows bounded Slang "
                "supplementation. NPI may request a license locally or through configured LSF; scans never build "
                "a KDB. Native checks cover elaborated input-port bindings and explicitly requested bit-level "
                "multiple_driver / undriven_signal checks; Slang also supports both driver categories. "
                "Driver facts describe the observed static model, not runtime contention; an undriven fact requires "
                "a complete empty inventory for the reported bits. Unsupported constructs remain gaps. "
                "Read lexical_coverage_status, semantic.category_coverage, result_groups and gaps separately; "
                "zero_coverage scanned no supported sources. "
                "Zero risks, cached facts and not_run do not establish semantic completeness. These are investigation "
                "facts, not confirmed defects or root causes."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "compile_log": {
                        "type": "string",
                        "description": "Absolute path to a compile or elaborate log",
                    },
                    "simulator": {
                        "type": "string",
                        "description": "vcs / xcelium / verilator / auto (default: auto)",
                        "default": "auto",
                    },
                    "top_hint": {"type": "string", "minLength": 1,
                                 "description": "Select an elaborated top when compile metadata lacks a unique top; verified against compile evidence and KDB."},
                    "scan_scope": {
                        "type": "string",
                        "description": "Scan scope version. Currently only scope1 is supported.",
                        "default": "scope1",
                    },
                    "categories": {
                        "type": "array",
                        "items": {"type": "string", "enum": ALL_CATEGORIES},
                        "description": "Optional list of risk categories to scan. If omitted, all categories are scanned.",
                    },
                    "analysis_mode": {"type": "string", "enum": ["fast", "auto", "deep"], "default": "auto"},
                    "semantic_categories": {"type": "array", "minItems": 1, "items": {"type": "string", "enum": list(SEMANTIC_CATEGORIES)}, "description": "Replaces defaults: constant_connection, open_input, constant_comparison. Explicit multiple_driver / undriven_signal checks use bit-level static driver inventories through NPI or Slang. Request propagated_constant / constant_control explicitly for bounded cross-hierarchy propagation."},
                    "semantic_scope": {"type": "string", "description": "Exact elaborated instance path and its descendants; omitted scans all elaborated tops."},
                    "semantic_continuation": {"type": "string", "minLength": 32, "maxLength": 32,
                        "description": "Process-local token from semantic.continuation. Resume the same native inventory with unchanged compile log, top, scope and categories. Work budgets may change. Tokens expire after 10 minutes and are consumed on success."},
                    "semantic_timeout_sec": {"type": "number", "exclusiveMinimum": 0, "maximum": 120, "default": 15},
                    "semantic_max_rss_mib": {"type": "integer", "minimum": 64, "maximum": 4096, "default": 512},
                    "semantic_max_instances": {"type": "integer", "minimum": 1, "maximum": 100000, "default": 25000},
                    "semantic_max_facts": {"type": "integer", "minimum": 1, "maximum": 50000, "default": 20000},
                    "semantic_max_ast_nodes": {"type": "integer", "minimum": 1, "maximum": 5000000, "default": 1000000},
                    "semantic_max_propagation_steps": {"type": "integer", "minimum": 1, "maximum": 1000000, "default": 100000},
                    "semantic_max_propagation_bits": {"type": "integer", "minimum": 1, "maximum": 1048576, "default": 262144},
                },
                "required": ["compile_log"],
            },
        ),
        Tool(
            name="analyze_failures",
            description=(
                "Inspect one failure group with "
                "log context and a waveform snapshot at its reliable timestamp."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "native_time_unit": {
                        "type": "string", "enum": ["fs", "ps", "ns", "us", "ms", "s"],
                        "description": "Verified Verilator bare unit; explicit units win.",
                    },
                    "log_path": {
                        "type": "string",
                        "description": "Simulation log path, for example irun.log",
                    },
                    "wave_path": {
                        "type": "string",
                        "description": "Waveform file path, for example top_tb.fsdb",
                    },
                    "signal_paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Signal paths to inspect. Clients should confirm full paths with search_signals after inferring candidates from RTL or log output.",
                    },
                    "window_ps": {
                        "type": "integer",
                        "description": f"Waveform window around each failure time in ps. Default: {DEFAULT_WAVE_WINDOW_PS}",
                        "default": DEFAULT_WAVE_WINDOW_PS,
                    },
                    "simulator": {"type": "string", "description": "vcs / xcelium / verilator"},
                    "group_index": {
                        "type": "integer",
                        "description": "Failure group index to analyze. Default: 0",
                        "default": 0,
                    },
                    "extra_transitions": {
                        "type": "integer",
                        "description": f"Extra transitions to include before the window for each signal. Default: {DEFAULT_EXTRA_TRANSITIONS}",
                        "default": DEFAULT_EXTRA_TRANSITIONS,
                    },
                },
                "required": ["log_path", "wave_path", "signal_paths", "simulator"],
            },
        ),
        Tool(
            name="analyze_failure_event",
            description=(
                "Start from a single normalized failure_event and combine waveform, hierarchy, and source information "
                "to return recommended instances, signals, and source files."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "native_time_unit": {
                        "type": "string", "enum": ["fs", "ps", "ns", "us", "ms", "s"],
                        "description": "Verified Verilator bare unit; explicit units win.",
                    },
                    "log_path": {"type": "string"},
                    "wave_path": {"type": "string"},
                    "simulator": {"type": "string", "description": "vcs / xcelium / verilator"},
                    "failure_event": {
                        "type": "object",
                        "description": "Normalized failure_event from parse_sim_log for the same log",
                    },
                    "design_handle": {"type": "string", "description": "Prepared design for bounded source correlation; no full hierarchy required."},
                    "compile_log": {"type": "string"},
                    "supplementary_compile_logs": {"type": "array", "items": {"type": "string"}, "maxItems": 16},
                    "top_hint": {"type": "string"},
                    "timeout_sec": {"type": "number", "exclusiveMinimum": 0, "maximum": 300, "default": 30},
                },
                "required": ["log_path", "wave_path", "simulator", "failure_event"],
            },
        ),
        Tool(
            name="recommend_failure_debug_next_steps",
            description=(
                "Prioritize a failure using log, waveform, and bounded source correlation; "
                "recommend signals, instances, and failure class. "
                "Also suggests a diff_sim_failure_results call to use on the next run."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "native_time_unit": {
                        "type": "string", "enum": ["fs", "ps", "ns", "us", "ms", "s"],
                        "description": "Verified Verilator bare unit; explicit units win.",
                    },
                    "log_path": {"type": "string"},
                    "wave_path": {"type": "string"},
                    "simulator": {"type": "string", "description": "vcs / xcelium / verilator"},
                    "design_handle": {"type": "string", "description": "Prepared design for bounded source correlation; no full hierarchy required."},
                    "compile_log": {"type": "string"},
                    "supplementary_compile_logs": {"type": "array", "items": {"type": "string"}, "maxItems": 16},
                    "top_hint": {"type": "string"},
                    "timeout_sec": {"type": "number", "exclusiveMinimum": 0, "maximum": 300, "default": 30},
                },
                "required": ["log_path", "wave_path", "simulator"],
            },
        ),
        Tool(
            name="get_diagnostic_snapshot",
            description=(
                "Cold-start accelerator that aggregates cached tool results into a single summary view. "
                "It never runs analysis sub-steps; an optional legacy Xcelium KDB hint reads compile metadata. "
                "Returns availability status, compact summaries, and suggested calls for missing steps. "
                "The result cache is process-global and survives across cases, so at the start of a new "
                "session pass your target case (verif_root and/or case_dir): the snapshot validates the "
                "cache against it and reports a clean cold start if the cache belongs to a different case. "
                "Prepared design_context summaries are observed metadata, not revalidated source/KDB facts. "
                "Pass design_handle to select one explicitly; multiple matching contexts remain ambiguous. "
                "If you pass no target, a cached sim_paths is returned with summary.carried_over=true to "
                "signal it may belong to a previous case — confirm it or re-run get_sim_paths."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "design_handle": {"type": "string", "description": "Explicit prepared context for this cache-only summary."},
                    "verif_root": {
                        "type": "string",
                        "description": (
                            "Absolute path to the project's verif/ directory. Builds a suggested_call "
                            "when get_sim_paths has not run, and validates that a cached get_sim_paths "
                            "result belongs to this project (mismatch ⇒ honest cold start)."
                        ),
                    },
                    "case_dir": {
                        "type": "string",
                        "description": (
                            "Absolute path to the specific case directory you are debugging. When given, "
                            "the snapshot confirms the cached get_sim_paths is for this case; if it is for "
                            "a different case, the snapshot degrades to a cold start instead of leaking the "
                            "previous case's paths/hierarchy/log."
                        ),
                    },
                },
                "required": [],
            },
        ),
        Tool(
            name="explain_signal_driver",
            description=(
                "Trace a signal to RTL drivers/file:line; recursive crosses instances. Route: trusted NPI -> bounded Source Graph -> Static. Read actual_backend, source_info_origin, traversal and claim_semantics: partial facts are not exhaustive; uniqueness requires exclusive_driver_proved, absence requires negative_claim_allowed. multiple_driver does not prove value conflict. testbench_driven with cross_check.conflict identifies a consumer alias; investigate TB/BFM. Default traceweave.driver.compact.v1 is lossless: statement_semantics_ref indexes evidence_tables.statement_semantics; statement_evidence_ref indexes {locations_ref,evidence_indices_ref} pairs. Preserve order; entries/locations are not writer counts. full restores the original shape. include_dependencies adds one-hop data/control/clock/reset candidates, without sampled values or active-branch verdict. Verify runtime hypotheses with waveforms. Unresolved source inferences must be cited separately from backend facts. Explicit compile_context retains historical recovery; inspect hierarchy_recovery."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "signal_path": {"type": "string"},
                    "wave_path": {"type": "string"},
                    "compile_log": {"type": "string"},
                    "compile_context": schemas.DivergenceContext.model_json_schema(),
                    "design_handle": {"type": "string", "minLength": 1},
                    **_bounded_bootstrap_input_properties(),
                    "simulator": {
                        "type": "string",
                        "description": "vcs / xcelium / verilator / auto; session default.",
                    },
                    "top_hint": {"type": "string"},
                    "include_dependencies": {
                        "type": "boolean", "default": False,
                        "description": "Opt in to one-hop data/control/clock/reset candidates with exact wave selections and gaps (max 32). source is omitted when identical to wave. No values or active-branch verdict. Choose a window/phase, then sample with get_signals_by_cycle; query a direct data input separately for another hop.",
                    },
                    "check_at_time_ps": {
                        **_integer_or_string_schema(),
                        "description": "Opt-in single-point combinational runtime_check.",
                    },
                    "check_sample_phase": {"type": "string", "enum": ["before", "after"]},
                    "state_observation": {
                        "type": "object", "additionalProperties": False,
                        "description": "Sample the latest confirmed trigger in the bounded history. Inspect gaps and source_wave_association.",
                        "properties": {
                            "time_ps": _integer_or_string_schema(),
                            "history_start_ps": _integer_or_string_schema(),
                            "sample_phase": {"type": "string", "enum": ["before", "after"], "default": "after"},
                        },
                        "required": ["time_ps", "history_start_ps"],
                    },
                    "recursive": {
                        "type": "boolean",
                        "default": False,
                        "description": "Whether to trace the upstream driver chain recursively",
                    },
                    "max_depth": {
                        "type": "integer",
                        "default": 10,
                        "description": "Maximum recursive depth when recursive=true",
                    },
                },
                "dependentRequired": {"check_sample_phase": ["check_at_time_ps"], "check_at_time_ps": ["wave_path"],
                                      "state_observation": ["wave_path"]},
                "not": {"required": ["check_at_time_ps", "state_observation"]},
                "required": ["signal_path"],
                "anyOf": [{"required": ["compile_log"]}, {"required": ["design_handle"]}],
            },
        ),
        Tool(
            name="find_signal_loads",
            description=(
                "Find consuming ports, RHS and sensitivity lists. Source Graph follows selected bits across ports and "
                "registers. Read actual_backend, enumeration.search_exhaustive and negative_claim_allowed. NPI "
                "and Static provide direct loads. change_window observes selected targets independently of load_activity."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "signal_path": {"type": "string"},
                    "wave_path": {"type": "string", "description": "Optional waveform for an evidence-checked wave/design root binding."},
                    "compile_log": {"type": "string"},
                    "design_handle": {"type": "string", "minLength": 1},
                    **_bounded_bootstrap_input_properties(),
                    "simulator": {
                        "type": "string",
                        "description": "vcs / xcelium / verilator / auto; session default.",
                    },
                    "top_hint": {"type": "string"},
                    "max_depth": {
                        "anyOf": [{"type": "integer", "minimum": 1}, {"const": "all"}],
                        "default": 1,
                        "description": "Cumulative logical depth. Port aliases cost zero.",
                    },
                    "change_window": {"type": "object", "additionalProperties": False,
                        "description": "Observe selected bits at the start and their first change through the inclusive end.",
                        "required": ["start_time_ps", "end_time_ps"], "properties": {
                            "start_time_ps": _integer_or_string_schema(), "end_time_ps": _integer_or_string_schema(),
                            "targets": {"type": "array", "items": {"type": "string"}, "maxItems": 32, "uniqueItems": True},
                            "max_targets": {"type": "integer", "minimum": 1, "maximum": 32}}},
                    "target_limit": {"type": "integer", "minimum": 1, "maximum": 256,
                        "description": "Stop after discovering this many distinct downstream targets."},
                    "include_expr": {
                        "type": "boolean",
                        "default": True,
                        "description": "Include the surrounding expression for each load.",
                    },
                    "kind_filter": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": ["module_input", "rhs_expr", "always_sensitivity"],
                        },
                        "description": "Restrict result to a subset of load kinds.",
                    },
                },
                "required": ["signal_path"],
                "anyOf": [{"required": ["compile_log"]}, {"required": ["design_handle"]}],
            },
        ),
        Tool(
            name="trace_signal_path",
            description=(
                "Find structural connectivity between signals through trusted NPI, bounded dual-endpoint Source Graph, then Static. A found path is positive evidence, not exhaustive enumeration or temporal driver direction. Absence requires negative_claim_allowed; incomplete/unsupported cannot prove disconnection. Static may report static_backend_no_path_api. Read actual_backend, coverage and claim_semantics; use driver/load queries or cite verified source inferences at unresolved boundaries. Do not repeat an unchanged unsupported call."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "from_signal": {"type": "string"},
                    "wave_path": {"type": "string", "description": "Optional waveform for an evidence-checked wave/design root binding."},
                    "to_signal": {"type": "string"},
                    "compile_log": {"type": "string"},
                    "design_handle": {"type": "string", "minLength": 1},
                    "simulator": {
                        "type": "string",
                        "description": "vcs / xcelium / verilator / auto; session default.",
                    },
                    "top_hint": {"type": "string"},
                    "expand_assigns": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Expose supported assignment transitions. NPI may show "
                            "assign cells; Source Graph shows only real IR/source "
                            "evidence and never invents an NPI cell identity. This "
                            "changes presentation, not the connectivity verdict."
                        ),
                    },
                },
                "required": ["from_signal", "to_signal"],
                "anyOf": [{"required": ["compile_log"]}, {"required": ["design_handle"]}],
            },
        ),
        Tool(
            name="build_kdb",
            description=(
                "Auto-build a Verdi KDB from a parsed compile log using vericom + elabcom. "
                "Preserves recorded compilation-unit order and parent include context, with "
                "bounded log-anchored path recovery for nested filelists when project variables "
                "are absent or stale. Does not execute project setup scripts; incomplete replay "
                "returns a precheck failure. "
                "Use this when the simulator is Xcelium (xrun) and the NPI backend reports no KDB, "
                "or to force-refresh a stale cached KDB. Output is cached under TRACEWEAVE_CACHE_DIR "
                "(default ~/.cache/traceweave/kdb/<hash>/); cache hits reuse the previous KDB without "
                "re-invoking Verdi. When TRACEWEAVE_NPI_EXECUTION=lsf, every cache-miss/rebuild runs "
                "on the configured LSF queue and never falls back to a local licensed build. A runnable "
                "build.sh is written next to the KDB for inspection or reproduction. Requires VERDI_HOME "
                "with bin/vericom and bin/elabcom."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "compile_log": {
                        "type": "string",
                        "description": "Absolute path to the compile/elaborate log to drive the build from.",
                    },
                    "simulator": {
                        "type": "string",
                        "description": "vcs / xcelium / verilator / auto; log auto-detection.",
                    },
                    "top_hint": {
                        "type": "string",
                        "description": "Override the top module. Defaults to the first non-recorder top in compile_result.",
                    },
                    "force_rebuild": {
                        "type": "boolean",
                        "description": "Rebuild even if the cache key matches an existing KDB. Default: false.",
                        "default": False,
                    },
                },
                "required": ["compile_log"],
            },
        ),
        Tool(
            name="trace_x_source",
            description=(
                "Trace X/Z upstream from a real signal. snapshot follows same-time propagation; history requires history_start_ps and returns observed intervals, sampling/hold evidence and partial frontiers. Native/backend/artifact changes discard the chain and restart at the original target/window. Connectivity runs outside wave locks. Read actual_backend, trace_restarted and node claim_semantics: a positive edge does not prove exclusive drive or global coverage. Keep TB-driver cross-checks. Same-edge predecessors retain scheduling gaps; ambiguous controls/clocks, CDC, missing history and unsupported asynchronous controls stop expansion. Async evidence does not infer assignment values or causality; dump onset is not a proven first origin. Cite source inference separately and verify timing against waveforms."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "wave_path": {"type": "string"},
                    "signal_path": {"type": "string"},
                    "time_ps": {
                        **_integer_or_string_schema(),
                        "description": "Trace start time." + _TIMESPEC_HINT,
                    },
                    "compile_log": {"type": "string"},
                    "design_handle": {"type": "string", "minLength": 1,
                                      "description": "Explicit independent context; replaces compile_log and legacy hierarchy prerequisite."},
                    "simulator": {
                        "type": "string",
                        "description": "vcs / xcelium / verilator / auto; session default.",
                    },
                    "top_hint": {"type": "string"},
                    "max_depth": {
                        "type": "integer",
                        "description": f"Maximum trace depth. Default: {DEFAULT_X_TRACE_MAX_DEPTH}",
                        "default": DEFAULT_X_TRACE_MAX_DEPTH,
                    },
                    "mode": {"type": "string", "enum": ["snapshot", "history"], "default": "snapshot"},
                    "history_start_ps": {**_integer_or_string_schema(), "description": "Required explicit history window start in history mode." + _TIMESPEC_HINT},
                    "signal_bits": {"type": "array", "items": {"type": "integer"}, "minItems": 1, "maxItems": 4096, "description": "History-only ordered selection in declared coordinates. signal_path remains the exact dump declaration."},
                    "phase": {"type": "string", "enum": ["before", "after"], "default": "after", "description": "History observation phase; before excludes events exactly at time_ps."},
                    "max_nodes": {"type": "integer", "minimum": 1, "maximum": 1024, "default": 128},
                    "max_events": {"type": "integer", "minimum": 1, "maximum": 262144, "default": 65536},
                    "max_read_bytes": {"type": "integer", "minimum": 1024, "maximum": 134217728, "default": 33554432, "description": "Cumulative estimated decoded event byte budget in history mode."},
                    "timeout_sec": {"type": "number", "exclusiveMinimum": 0, "maximum": 120, "default": 30},
                    "compile_context": schemas.DivergenceContext.model_json_schema(),
                },
                "required": ["wave_path", "signal_path", "time_ps"],
                "anyOf": [{"required": ["compile_log"]}, {"required": ["design_handle"]}],
                "allOf": [{"if": {"properties": {"mode": {"const": "history"}}, "required": ["mode"]},
                           "then": {"required": ["history_start_ps"]}}],
            },
        ),
        # ── Hierarchy handle tools (phase 4) ────────────────────────────
        # Legacy handles resolve through HandleStore. Prepared queries keep
        # compile ownership distinct from NPI semantic observations.
        Tool(
            name="get_tb_subtree",
            description=(
                "Return root plus depth levels; max_nodes includes root. New routes return schema_version=2; legacy handle shape is retained. bounded count is a lower bound at unvisited frontiers; exact traverses undisplayed descendants within work/time budgets. Raw NPI locations with *_location_unbound gaps are unverified locators. Inspect coverage/count limits; source fallback uses a bounded semantic artifact."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "handle": {
                        "type": "string",
                        "description": "hierarchy_handle from build_tb_hierarchy",
                    },
                    "design_handle": {"type": "string", "minLength": 1},
                    "root": {
                        "type": "string",
                        "default": "",
                        "description": "dotted instance path (e.g. 'top.u_cpu'); empty = top module",
                    },
                    "depth": {
                        "type": "integer",
                        "default": 1,
                        "description": "-1 = unbounded; otherwise number of levels to include",
                    },
                    "max_nodes": {
                        "type": "integer",
                        "default": 500,
                        "description": "hard cap on emitted nodes",
                    },
                    "count_mode": {"type": "string", "enum": ["bounded", "exact"], "default": "bounded",
                                   "description": "Native-first and prepared queries may traverse undisplayed descendants for an exact count."},
                    "timeout_sec": {"type": "number", "exclusiveMinimum": 0, "maximum": 300, "default": 30,
                                    "description": "Time budget for native-first and prepared queries, including validation and binding."},
                },
                "oneOf": [{"required": ["handle"]}, {"required": ["design_handle"]}],
            },
        ),
        Tool(
            name="lookup_tb_files",
            description=(
                "AND compiled-file filters; at least one required. Name/path-only filters use metadata without KDB/backend work; semantic fields stay null. has_module/contains_uvm/file_type need semantic evidence: unknown is not a negative match. Read ownership_basis, unknown_filter_files, semantic_work_scope and separate declaration/import/UVM coverage. bounded stops at an omitted match; exact inspects all candidates within budgets. New schema_version=2; legacy handle shape remains."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "handle": {"type": "string"},
                    "design_handle": {"type": "string", "minLength": 1},
                    "basename": {
                        "type": "string",
                        "description": "exact basename match",
                    },
                    "name_contains": {"type": "string"},
                    "path_contains": {"type": "string"},
                    "has_module": {
                        "type": "string",
                        "description": "file defines this module",
                    },
                    "contains_uvm": {
                        "type": "boolean",
                        "description": "proved UVM usage; unknown semantic coverage cannot prove false",
                    },
                    "file_type": {
                        "type": "string",
                        "description": "classification from the selected source provider, not compiler file-type hints",
                    },
                    "limit": {"type": "integer", "default": 50},
                    "count_mode": {"type": "string", "enum": ["bounded", "exact"], "default": "bounded",
                                   "description": "Native-first and prepared queries may inspect all candidate files for an exact count."},
                    "timeout_sec": {"type": "number", "exclusiveMinimum": 0, "maximum": 300, "default": 30,
                                    "description": "Time budget for native-first and prepared queries, including validation and binding."},
                },
                "oneOf": [{"required": ["handle"]}, {"required": ["design_handle"]}],
            },
        ),
        Tool(
            name="find_tb_instance",
            description=(
                "Find by exact path OR module, never both. Exact paths do not enumerate children; module searches are bounded. exact count requests complete counting within budgets. New schema_version=2 carries semantic identities, separate instance/definition locations, count and coverage limits; legacy handle shape remains. Raw *_location_unbound paths are unverified source locators."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "handle": {"type": "string"},
                    "design_handle": {"type": "string", "minLength": 1},
                    "path": {
                        "type": "string",
                        "description": "exact dotted instance path",
                    },
                    "module": {
                        "type": "string",
                        "description": "module name; returns all instances",
                    },
                    "limit": {"type": "integer", "default": 100},
                    "count_mode": {"type": "string", "enum": ["bounded", "exact"], "default": "bounded",
                                   "description": "Native-first and prepared queries track output and search limits separately."},
                    "timeout_sec": {"type": "number", "exclusiveMinimum": 0, "maximum": 300, "default": 30,
                                    "description": "Time budget for native-first and prepared queries, including validation and binding."},
                },
                "oneOf": [{"required": ["handle"]}, {"required": ["design_handle"]}],
            },
        ),
        Tool(
            name="get_tb_file_detail",
            description=(
                "Read module/class/interface declarations for an exact compiled path or alias. Nonmembers return basename suggestions without backend work. New schema_version=2 reports ownership_basis, semantic_work_scope, symbol_inventory_complete and semantic_gaps; legacy handle shape remains. Budgeted native namespace lookup may omit uninstantiated declarations/imports/variables; unprocessed files and unelaborated bodies cannot prove absence."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "handle": {"type": "string"},
                    "design_handle": {"type": "string", "minLength": 1},
                    "path": {"type": "string", "minLength": 1},
                    "timeout_sec": {"type": "number", "exclusiveMinimum": 0, "maximum": 300, "default": 30,
                                    "description": "Time budget for native-first and prepared queries, including validation and binding."},
                },
                "required": ["path"],
                "oneOf": [{"required": ["handle"]}, {"required": ["design_handle"]}],
            },
        ),
        Tool(
            name="get_tb_class_hierarchy",
            description=(
                "Static inheritance, not runtime UVM topology. root_class accepts symbol ID, qualified name or unambiguous short name. New schema_version=2; legacy shape remains. Derived discovery may need budgeted global inventory. total counts rendered nodes; class_inventory_* describes declaration coverage. External reference bases are not recovered declarations. declaration bases carry observed base_value_parameters/status/gaps; specialization bases carry actual type bindings. Generic defaults are not derived actuals; Slang canonical IDs are artifact-local. Raw npi_class_location_unbound paths are unverified locators."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "handle": {"type": "string"},
                    "design_handle": {"type": "string", "minLength": 1},
                    "root_class": {"type": "string"},
                    "depth": {"type": "integer", "default": -1},
                    "max_nodes": {"type": "integer", "minimum": 1, "maximum": 5000, "default": 5000,
                                  "description": "Caps displayed nodes in native-first and prepared queries. Inventory work has its own limit."},
                    "timeout_sec": {"type": "number", "exclusiveMinimum": 0, "maximum": 300, "default": 30,
                                    "description": "Time budget for native-first and prepared queries, including validation and binding."},
                },
                "oneOf": [{"required": ["handle"]}, {"required": ["design_handle"]}],
            },
        ),
        Tool(
            name="dump_tb_section",
            description=(
                "Export one named section. compile_result/include_tree/filelist_tree use metadata without backend work. Semantic sections may traverse globally within work/time budgets; max_items limits display only. component_tree_full requests exact descendant counting. export_complete=false remains partial even with exact counts. Class sections describe static inheritance; declarations retain coverage gaps. New schema_version=2; legacy handle shape remains."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "handle": {"type": "string"},
                    "design_handle": {"type": "string", "minLength": 1},
                    "section": {
                        "type": "string",
                        "enum": [
                            "compile_result",
                            "include_tree",
                            "filelist_tree",
                            "interfaces",
                            "files_full",
                            "component_tree_full",
                            "class_hierarchy_full",
                        ],
                    },
                    "max_items": {"type": "integer", "minimum": 1, "maximum": 5000, "default": 5000,
                                  "description": "Caps returned items in native-first and prepared queries. Check export_complete for completeness."},
                    "timeout_sec": {"type": "number", "exclusiveMinimum": 0, "maximum": 300, "default": 30,
                                    "description": "Time budget for native-first and prepared exports, including validation and binding."},
                },
                "required": ["section"],
                "oneOf": [{"required": ["handle"]}, {"required": ["design_handle"]}],
            },
        ),
        Tool(
            name="cursor_set",
            description=(
                "Register a named time anchor (in ps) for the current session. "
                "Other tools that take a time may reference '@<name>' instead of "
                "copying ps integers across calls. Cursors are process-scoped "
                "and dropped on server restart. Names must match [A-Za-z_][A-Za-z0-9_-]*."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Cursor name."},
                    "time_ps": {
                        "type": "integer",
                        "description": "Anchor time in ps. Must be >= 0.",
                    },
                    "note": {
                        "type": "string",
                        "description": "Optional human-readable note.",
                    },
                },
                "required": ["name", "time_ps"],
            },
        ),
        Tool(
            name="cursor_list",
            description="List all cursors registered in the current session, ordered by time.",
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        Tool(
            name="cursor_delete",
            description="Delete a named cursor. Returns whether the cursor existed.",
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Cursor name to delete."},
                },
                "required": ["name"],
            },
        ),
        Tool(
            name="diff_first_divergence",
            description=(
                "Compare ordered wave_paths (2–16 dumps). Run 0 is the default trace reference. "
                "Match full paths, relative scopes or explicit signal_map columns. Event or aligned "
                "clock samples include same-time updates. Report first observed fs per signal, ties, "
                "value groups, coverage and trace targets. Alternatively pass an A/B pair of signals "
                "or independently bound expressions, within or across files. A/B compares known values, "
                "reports reading and earliest_difference_proven, and registers a rounded-up ps cursor. "
                "Optional contexts bind follow-up actions."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "wave_path_a": {
                        "type": "string",
                        "description": "First waveform (FSDB, FST or VCD).",
                    },
                    "signal_a": {
                        "type": "string",
                        "description": "Full hierarchical signal path in wave_path_a.",
                    },
                    "wave_path_b": {
                        "type": "string",
                        "description": "Second waveform. May equal wave_path_a for within-run diff.",
                    },
                    "signal_b": {
                        "type": "string",
                        "description": "Full hierarchical signal path in wave_path_b.",
                    },
                    "context_a": {"$ref": "#/$defs/DivergenceQueryContext"},
                    "context_b": {"$ref": "#/$defs/DivergenceQueryContext"},
                    "start_time_ps": {
                        **_integer_or_string_schema(),
                        "description": "Inclusive start (ps, unit literal or @cursor).",
                        "default": 0,
                    },
                    "end_time_ps": {
                        **_integer_or_string_schema(),
                        "description": "Inclusive end. -1 uses recorded durations.",
                        "default": -1,
                    },
                    "cursor_name": {
                        "type": "string",
                        "description": "A/B cursor name (default div_<sha8>).",
                    },
                    "cursor_note": {
                        "type": "string",
                        "description": "A/B cursor note.",
                    },
                },
                "required": ["wave_path_a", "signal_a", "wave_path_b", "signal_b"],
            },
        ),
        Tool(
            name="trace_divergence",
            description=(
                "Backtrace a waveform difference on both designs using NPI, Source Graph or Static. "
                "Each side takes a real signal path and compile_log, kdb_path + top_hint, design_handle "
                "or exact legacy context. Map signals/scopes across designs. A diff target rechecks "
                "file identities, exact fs, values and aligned clock edges after same-time updates. "
                "Trace keeps history from start_time_ps; sub-ps hits stop at a sampling frontier. "
                "Without a target, find the first observed pair difference."
            ),
            inputSchema=schemas.TraceDivergenceInput.model_json_schema(),
        ),
        Tool(
            name="period",
            description=(
                "Estimate a 1-bit signal or SV expression's dominant period inside a window and flag the "
                "first beat that deviates from it. Use for rhythm/throughput "
                "questions an LLM cannot eyeball from a transition dump: stalled "
                "clocks, dropped burst beats, backpressure bubbles, irregular "
                "strobes. The dominant period is the median edge-to-edge interval; "
                "the first off-beat is auto-registered as a cursor. Reads existing "
                "waveforms only — does NOT rerun simulation."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "wave_path": {
                        "type": "string",
                        "description": "Waveform (FSDB or VCD).",
                    },
                    "signal": {
                        "type": "string",
                        "description": "Full hierarchical signal path.",
                    },
                    "edge": {
                        "type": "string",
                        "enum": ["posedge", "negedge", "any"],
                        "description": "Edge to count. 'any' for multi-bit/strobe signals. Default posedge.",
                        "default": "posedge",
                    },
                    "start_time_ps": {
                        **_integer_or_string_schema(),
                        "description": "Window start. Default 0." + _TIMESPEC_HINT,
                        "default": 0,
                    },
                    "end_time_ps": {
                        **_integer_or_string_schema(),
                        "description": "Window end. -1 means end of simulation."
                        + _TIMESPEC_HINT,
                        "default": -1,
                    },
                    "tolerance_frac": {
                        "type": "number",
                        "description": "Fraction of the period a beat may deviate before counting as an off-beat. Default 0.05 (5%).",
                        "default": 0.05,
                    },
                    "cursor_name": {
                        "type": "string",
                        "description": "Optional explicit cursor name for the first off-beat. Defaults to beat_<sha8>.",
                    },
                    "cursor_note": {
                        "type": "string",
                        "description": "Optional note attached to the registered cursor.",
                    },
                },
                "required": ["wave_path", "signal"],
            },
        ),
        Tool(
            name="suggest_handshakes",
            description=(
                "Scan a waveform and propose ready-to-use inspect_handshake bundles: "
                "it pairs *valid/*ready signals by scope and stem, finds the clock, and "
                "groups the channel payload buses (the signals that must hold steady "
                "during a stall). Use this BEFORE inspect_handshake so you don't have to "
                "hand-assemble {clock, valid, ready, payload} signal paths. Covers AXI "
                "*valid/*ready, generic valid/ready, and req/ack. It does NOT synthesise "
                "an AHB 'valid' (there is no literal valid signal — it is htrans != IDLE); "
                "use suggest_protocol_bundles for AHB/APB. Port _i/_o suffixes retain "
                "actual paths and directions; ambiguous clocks/payload require explicit "
                "mapping. Req/ack candidates require confirmation of valid-hold semantics. "
                "Read discovery for bounded enumeration coverage. Reads existing waveforms only."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "wave_path": {
                        "type": "string",
                        "description": "Waveform (FSDB or VCD).",
                    },
                    "scope": {
                        "type": "string",
                        "description": "Optional hierarchy prefix to restrict candidates (e.g. 'tb_top.u_dut').",
                    },
                    "max_candidates": {
                        "type": "integer",
                        "description": "Max bundles to return. Default 8.",
                        "default": 8,
                    },
                },
                "required": ["wave_path"],
            },
        ),
        Tool(
            name="suggest_protocol_bundles",
            description=(
                "Scan a waveform for protocol-specific AHB/APB bundles. AHB candidates "
                "return ready-to-use inspect_handshake args with valid_htrans + ready + "
                "payload (address-phase control), plus hwrite/write_data (HWDATA, for the "
                "write data-phase hold check) ONLY on initiator-side interfaces (a "
                "responder's HWDATA is an interconnect-mux output that glitches at the "
                "clock edge, so the check is withheld there to stay zero-FP), because "
                "AHB has no literal valid signal. "
                "APB candidates return "
                "psel/penable/pready facts and loudly report that inspect_handshake still "
                "needs a derived valid signal for psel && penable. Direction tags are "
                "mechanical discovery facts only; unknown/conflicting markers degrade to "
                "direction_tag='unknown' rather than guessing a side. Reads existing "
                "waveforms only."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "wave_path": {
                        "type": "string",
                        "description": "Waveform (FSDB or VCD).",
                    },
                    "protocol": {
                        "type": "string",
                        "enum": ["ahb", "apb"],
                        "description": "Protocol bundle family to discover.",
                    },
                    "scope": {
                        "type": "string",
                        "description": "Optional hierarchy prefix to restrict candidates (e.g. 'tb_top.u_dut').",
                    },
                    "max_candidates": {
                        "type": "integer",
                        "description": "Max bundles to return. Default 8.",
                        "default": 8,
                    },
                },
                "required": ["wave_path", "protocol"],
            },
        ),
        Tool(
            name="sweep_handshakes",
            description=(
                "Samples strictly before each selected physical clock edge (sampling_phase=before). "
                "Bounded handshake anomaly sweep: discover valid/ready "
                "interface and every AHB interface, then inspect each over the window in "
                "one call, returning a comparative fact table (per-interface stalls, "
                "deadlock signature ended_in_stall, x-while-valid, payload-hold, "
                "write-data-hold, premature valid deassertion, backpressure) ordered by "
                "a transparent mechanical key. "
                "Use for timeout/hang when the responsible interface is unknown. Interpret flagged_count with "
                "coverage_status: zero_coverage means no protocol interfaces were "
                "checked and is NOT a pass; truncated/degraded means partial coverage. "
                "Read discovery for enumeration budgets, exact scope totals or lower bounds; "
                "increasing max_interfaces cannot repair incomplete discovery. Both families "
                "share one request metadata snapshot. Idle-ready stays a count, without "
                "a flag or ranking weight. Req/ack names need explicit valid-hold semantics. "
                "Workflow follow-ups relay only parameter-changing retries: an unscoped "
                "zero-coverage result is not blindly replayed, but remains inconclusive. "
                "FSDB native transition-buffer truncation is propagated per row and "
                "forces degraded coverage; zero findings then cover only returned prefixes. "
                "Returns FACTS, not a root-cause verdict; re-rank as the symptom "
                "warrants. VCD first use parses the entire file; scope/window reduce "
                "subsequent analysis work. Reads existing waveforms only."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "wave_path": {
                        "type": "string",
                        "description": "Waveform (FSDB or VCD).",
                    },
                    "scope": {
                        "type": "string",
                        "description": "Optional hierarchy prefix to limit the sweep (e.g. 'tb_top.u_dut'). If the scope contains no discovered interfaces the result reports coverage_status=zero_coverage; retry unscoped or with a parent/interface scope.",
                    },
                    "edge": {
                        "type": "string",
                        "enum": ["posedge", "negedge"],
                        "description": "Clock edge to sample on. Default posedge.",
                        "default": "posedge",
                    },
                    "start_time_ps": {
                        **_integer_or_string_schema(),
                        "description": "Window start (ps int, '@cursor', or unit literal like '12.3ns'). Default 0.",
                        "default": 0,
                    },
                    "end_time_ps": {
                        **_integer_or_string_schema(),
                        "description": "Window end. -1 = end of trace. Accepts ps int, '@cursor', or unit literal.",
                        "default": -1,
                    },
                    "max_wait_cycles": {
                        "type": "integer",
                        "description": "Stall length (cycles) above which a stall becomes a long_stall finding. Default 16.",
                        "default": 16,
                    },
                    "max_interfaces": {
                        "type": "integer",
                        "description": "Interface cap (default 64). Increase for a cap-only gap; discovery/transition gaps need scope/window changes.",
                        "default": 64,
                    },
                },
                "required": ["wave_path"],
            },
        ),
        Tool(
            name="verify_window",
            description=(
                "Check existing waveforms. Template modes: always, never, eventually, implication, "
                "numeric sequence. Terms {signal,op,value} or typed {expr,...} combine with AND. "
                "Implication checks every edge by default; response bounds select exact delays. "
                "Hold checks need overlap=false, within_cycles>=1. Inspect holds, vacuous, unknown "
                "and coverage together; partial holds excludes nothing. Driver links are evidence."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "wave_path": {
                        "type": "string",
                        "description": "Waveform (FSDB or VCD).",
                    },
                    "clock": {
                        "type": "string",
                        "description": "1-bit clock signal full path.",
                    },
                    "mode": {
                        "type": "string",
                        "enum": [
                            "always",
                            "never",
                            "eventually",
                            "implication",
                            "sequence",
                            "property",
                        ],
                        "description": "Temporal template to evaluate.",
                    },
                    "predicate": {
                        "type": "array",
                        "description": "always/never/eventually (or sequence gate): AND-combined {signal,op,value} or {expr,...} terms. Expressions use SV truth conversion.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "signal": {"type": "string"},
                                "op": {
                                    "type": "string",
                                    "enum": [
                                        "eq",
                                        "ne",
                                        "gt",
                                        "ge",
                                        "lt",
                                        "le",
                                        "is_x",
                                        "is_known",
                                    ],
                                },
                                "value": {
                                    **_integer_or_string_schema(),
                                    "description": "Integer (or '0x..'/'0b..'); omit for is_x/is_known.",
                                },
                            },
                            "required": ["signal", "op"],
                        },
                    },
                    "antecedent": {
                        "type": "array",
                        "description": "implication only: AND-combined A terms, each {signal,op,value} or {expr,...}.",
                        "items": {"type": "object"},
                    },
                    "consequent": {
                        "type": "array",
                        "description": "implication only: AND-combined B terms that must follow A, each {signal,op,value} or {expr,...}.",
                        "items": {"type": "object"},
                    },
                    "delta": {
                        "type": "object",
                        "description": "sequence: accepted-beat numeric increment, not SVA matching. predicate gates beats; modulo handles WRAP regions; restart_when re-seeds burst boundaries.",
                        "properties": {
                            "signal": {
                                "type": "string",
                                "description": "Signal whose cycle-over-cycle increment is checked (e.g. haddr).",
                            },
                            "value": {
                                **_integer_or_string_schema(),
                                "description": "Expected per-beat increment / stride (e.g. 1 byte, 4 word). Integer or '0x..'.",
                            },
                            "op": {
                                "type": "string",
                                "enum": ["eq", "ne", "gt", "ge", "lt", "le"],
                                "description": "How the actual increment is compared to value. Default eq.",
                            },
                            "modulo": {
                                **_integer_or_string_schema(),
                                "description": "Optional WRAP region (size*len) in the signal's units; the increment is taken modulo this so a legal wrap-around is not a violation. Omit for INCR.",
                            },
                            "restart_when": {
                                "type": "array",
                                "description": "AND terms; on a matching accepted beat, re-seed without checking its increment.",
                                "items": {"type": "object"},
                            },
                        },
                        "required": ["signal", "value"],
                    },
                    "within_cycles": {
                        "type": "integer",
                        "description": "implication deadline N: [i,i+N] if overlapping, [i+1,i+N] otherwise. Default 1; not an exact delay.",
                    },
                    "overlap": {
                        "type": "boolean",
                        "description": "Include antecedent cycle (default true). false starts next cycle and requires within_cycles>=1. Hold checks need false; same-cycle satisfaction may be flagged vacuous.",
                    },
                    "response_min_cycles": {"type": "integer", "minimum": 0, "maximum": 1000000,
                        "description": "implication: minimum response offset from antecedent end; use with response_max_cycles instead of overlap/within_cycles."},
                    "response_max_cycles": {"type": "integer", "minimum": 0, "maximum": 1000000,
                        "description": "Inclusive maximum offset; min=max checks an exact delay."},
                    "attempt_start_indices": {"type": "array", "minItems": 1, "maxItems": 4096,
                        "uniqueItems": True, "items": {"type": "integer", "minimum": 0},
                        "description": "implication: selected zero-based edges in the sampled window; other edges remain response evidence. Omit for every edge."},
                    "sample_phase": {"type": "string", "enum": ["before", "after"],
                        "description": "Default after. Before reads strictly before the physical edge, excluding same-timestamp updates; requires zero offset."},
                    "sample_offset_ps": {"type": "integer", "minimum": 0,
                        "description": "Default 1ps after, 0 before. Physical sampling does not certify all SVA scheduling regions."},
                    "edge": {
                        "type": "string",
                        "enum": ["posedge", "negedge"],
                        "description": "Clock edge to sample on. Default posedge.",
                        "default": "posedge",
                    },
                    "start_time_ps": {
                        **_integer_or_string_schema(),
                        "description": "Window start (ps int, '@cursor', or unit literal). Default 0.",
                        "default": 0,
                    },
                    "end_time_ps": {
                        **_integer_or_string_schema(),
                        "description": "Window end. -1 = end of trace.",
                        "default": -1,
                    },
                    "cursor_name": {
                        "type": "string",
                        "description": "Optional explicit cursor name for the witness/counterexample.",
                    },
                    "cursor_note": {
                        "type": "string",
                        "description": "Optional note for the registered cursor.",
                    },
                },
                "required": ["wave_path", "clock", "mode"],
            },
        ),
        Tool(
            name="reconstruct_transactions",
            description=(
                "Reconstruct transactions using signal paths or SV expressions for channel fields. "
                "Samples acceptance and fields strictly before each selected physical clock edge "
                "(sampling_phase=before); all changes at that timestamp are excluded. "
                "Reconstruct id-correlated request/response transactions from two "
                "handshake channels: walk every clock edge, match accepted request beats "
                "to completion beats by id, and return per-transaction latency plus "
                "aggregate facts (outstanding curve incl. per-id peak, ordering, "
                "window-local unmatched endpoints). Inspect coverage_status and analysis: "
                "state/read budgets return a partial prefix; max_transactions limits display only. "
                "Pending at a window boundary does not prove a hang. One generic core. "
                "AXI READ: req=AR (req_valid=arvalid, req_ready=arready, req_id=arid), "
                "cmp=R (cmp_valid=rvalid, cmp_ready=rready, cmp_id=rid, cmp_last=rlast); "
                "AXI WRITE: req=AW (awvalid/awready/awid), cmp=B (bvalid/bready/bid, no "
                "cmp_last). Pass req_fields/cmp_fields (e.g. araddr,arlen / rresp) to "
                "capture payload per txn; pass req_len (arlen/awlen) to also check each "
                "txn's beat_count against AxLEN+1 (beat_count_mismatch). Out-of-order "
                "completion across ids is supported "
                "(per-id FIFO); reorder_count is an informational FACT (legal in AXI), "
                "latency is a distribution not an 'outlier' verdict. Reads waveforms only."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "wave_path": {
                        "type": "string",
                        "description": "Waveform (FSDB or VCD).",
                    },
                    "clock": {
                        "type": "string",
                        "description": "Shared 1-bit clock full path (e.g. AXI aclk).",
                    },
                    "req_valid": {
                        "type": "string",
                        "description": "Request channel valid (e.g. arvalid/awvalid).",
                    },
                    "req_ready": {
                        "type": "string",
                        "description": "Request channel ready (e.g. arready/awready).",
                    },
                    "req_id": {
                        "type": "string",
                        "description": "Request id bus (e.g. arid/awid). Optional: omit both req_id and cmp_id for an unindexed in-order stream (AXI-Lite, APB) — txns pair in FIFO order and report id=null.",
                    },
                    "req_fields": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional request payload signals to capture per txn (e.g. araddr, arlen, arsize, arburst).",
                    },
                    "req_len": {
                        "type": "string",
                        "description": "Optional AxLEN bus (arlen/awlen). Each txn's observed beat_count is compared to req_len+1; a mismatch (early/late LAST, dropped/extra beat) is a real burst-length violation, surfaced per-txn (beat_count vs expected_beats) and as beat_count_mismatch_count. x/z len → no check.",
                    },
                    "cmp_valid": {
                        "type": "string",
                        "description": "Completion channel valid (e.g. rvalid/bvalid).",
                    },
                    "cmp_ready": {
                        "type": "string",
                        "description": "Completion channel ready (e.g. rready/bready).",
                    },
                    "cmp_id": {
                        "type": "string",
                        "description": "Completion id bus (e.g. rid/bid). Optional; see req_id (omit both for in-order FIFO pairing).",
                    },
                    "cmp_last": {
                        "type": "string",
                        "description": "Optional last-beat signal (e.g. rlast). With it, a multi-beat burst completes one txn on last; without it every completion beat is a txn (e.g. AXI B channel).",
                    },
                    "cmp_fields": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional completion payload signals to capture per txn (e.g. rresp, bresp).",
                    },
                    "data_valid": {
                        "type": "string",
                        "description": "AXI WRITE only: W-channel valid (wvalid). The W channel carries no id; beats attach in order to the oldest data-incomplete request. Needs data_ready too.",
                    },
                    "data_ready": {
                        "type": "string",
                        "description": "AXI WRITE only: W-channel ready (wready).",
                    },
                    "data_last": {
                        "type": "string",
                        "description": "AXI WRITE only: W-channel last (wlast); marks the end of a write burst's data.",
                    },
                    "data_fields": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "AXI WRITE only: W-channel payload to capture per beat (e.g. wdata, wstrb).",
                    },
                    "reset": {
                        "type": "string",
                        "description": "Optional reset signal; while asserted, in-flight transactions are cleared so a txn straddling reset is not reported as a phantom hang.",
                    },
                    "reset_active_low": {
                        "type": "boolean",
                        "description": "reset is active-low (rst_n). Default true.",
                        "default": True,
                    },
                    "capture_beats": {
                        "type": "boolean",
                        "description": "Include per-beat data (data_beats[]) on each txn. Default false (only beat_count). Enable for data-integrity debugging; can be large.",
                        "default": False,
                    },
                    "edge": {
                        "type": "string",
                        "enum": ["posedge", "negedge"],
                        "description": "Clock edge to sample on. Default posedge.",
                        "default": "posedge",
                    },
                    "start_time_ps": {
                        **_integer_or_string_schema(),
                        "description": "Window start (ps int, '@cursor', or unit literal). Default 0.",
                        "default": 0,
                    },
                    "end_time_ps": {
                        **_integer_or_string_schema(),
                        "description": "Window end. -1 = end of trace.",
                        "default": -1,
                    },
                    "active_high": {
                        "type": "boolean",
                        "description": "valid/ready/last polarity. Default true.",
                        "default": True,
                    },
                    "timeout_cycles": {
                        "type": "integer",
                        "description": "Optional: count completed txns with latency above this many cycles (slow_count fact).",
                    },
                    "max_transactions": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 65536,
                        "description": "Display cap (default 256). Counts/stats cover all analyzed edges independently of display; inspect analysis.stop_reason and display_stop_reason for budget boundaries.",
                        "default": 256,
                    },
                    "cursor_name": {
                        "type": "string",
                        "description": "Optional explicit cursor name.",
                    },
                    "cursor_note": {
                        "type": "string",
                        "description": "Optional cursor note.",
                    },
                },
                "required": [
                    "wave_path",
                    "clock",
                    "req_valid",
                    "req_ready",
                    "cmp_valid",
                    "cmp_ready",
                ],
            },
        ),
        Tool(
            name="inspect_handshake",
            description=(
                "Inspect a handshake with signal paths or SV expressions for valid, ready and payload; clocks/control must have the required bit width. "
                "Samples strictly before each selected physical clock edge (sampling_phase=before); "
                "all changes at that timestamp are excluded. "
                "Classify a clocked valid/ready handshake cycle-by-cycle and report "
                "protocol facts that leave no value pattern in scoreboard logs: stalls "
                "(valid high, ready low), the longest/over-threshold stall windows, "
                "backpressure imbalance (ready high, valid low), and — when payload "
                "signals are given — payload-hold violations (a payload that changes "
                "while the transfer is still stalled), and premature valid "
                "deassertion (a stalled beat whose valid/htrans drops before ready/"
                "HREADY arrives — the AHB master-not-waiting-for-HREADY bug, which "
                "needs no payload to detect). For AHB (valid_htrans) it ALSO runs "
                "x_while_valid (a control field is x/z while valid is asserted) and, "
                "when hwrite+write_data are given, a write data-phase HWDATA-hold check "
                "(HWDATA must stay stable through a write data-phase wait state). "
                "Protocol-agnostic: AXI "
                "*valid/*ready, an AHB pair (ready=hready, valid=a 1-bit 'htrans!=IDLE' "
                "signal, payload=[haddr,hwrite,hsize] address-phase control which must "
                "hold while hready is low; HWDATA goes in write_data, not payload), a "
                "generic valid-ready stream, or a credit interface. "
                "Returns coverage facts for the checks it actually ran "
                "(stall, backpressure, payload-hold, valid-hold, x-while-valid, "
                "write-data-hold) without assigning protocol side. Auto-registers a "
                "cursor at the first problem (x-while-valid > payload-hold > write-data "
                "hold > premature deassertion > long stall > longest stall). On AHB it "
                "also returns a protocol_semantics receipt naming which metrics are "
                "faithful vs suppressed. "
                "For the one-sided violations (x-while-valid, payload-hold, write-data "
                "hold, premature deassertion) it also returns a structured `attribution` block "
                "(violating_side=valid_driver, exonerated_side=ready_driver) so the "
                "caller does NOT start in the slave driver/monitor — the responder "
                "cannot cause either; a plain two-sided stall leaves attribution empty. "
                "Reads existing waveforms only — does NOT rerun simulation."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "wave_path": {
                        "type": "string",
                        "description": "Waveform (FSDB or VCD).",
                    },
                    "clock": {
                        "type": "string",
                        "description": "1-bit clock signal full path.",
                    },
                    "valid": {
                        "type": "string",
                        "description": "Initiator valid/request signal (1-bit). Provide this OR valid_htrans.",
                    },
                    "valid_htrans": {
                        "type": "string",
                        "description": "AHB only: path to the htrans signal. A derived valid is computed from it (AHB has no literal valid). Provide this OR valid, not both.",
                    },
                    "htrans_rule": {
                        "type": "string",
                        "enum": ["active", "non_idle"],
                        "description": "How valid_htrans derives valid. 'active' (default) = NONSEQ/SEQ (htrans[1]==1); 'non_idle' = htrans != IDLE (counts BUSY too).",
                        "default": "active",
                    },
                    "ready": {
                        "type": "string",
                        "description": "Receiver ready/grant signal (1-bit). For AHB, hready.",
                    },
                    "payload": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional signals that MUST stay stable while stalled (e.g. AHB htrans/haddr/hwrite/hsize, AXI awaddr/awlen). A mid-stall change is a payload_hold_violation. For AHB do NOT include hwdata here — pass it as write_data (it is a data-phase signal, a different window).",
                    },
                    "hwrite": {
                        "type": "string",
                        "description": "AHB only: path to HWRITE. With write_data, enables the write data-phase HWDATA-hold check.",
                    },
                    "write_data": {
                        "type": "string",
                        "description": "AHB only: path to HWDATA. With hwrite, checks that write data is held stable through a data-phase wait state (HREADY low) — a write_data_hold_violation otherwise. This is the data-phase window, distinct from the address-phase payload-hold. Pass it ONLY for the producer (initiator/master) interface: on a responder/slave interface HWDATA is an interconnect-mux output that glitches at the clock edge and would false-positive.",
                    },
                    "edge": {
                        "type": "string",
                        "enum": ["posedge", "negedge"],
                        "description": "Clock edge to sample on. Default posedge.",
                        "default": "posedge",
                    },
                    "start_time_ps": {
                        **_integer_or_string_schema(),
                        "description": "Window start. Default 0." + _TIMESPEC_HINT,
                        "default": 0,
                    },
                    "end_time_ps": {
                        **_integer_or_string_schema(),
                        "description": "Window end. -1 means end of simulation."
                        + _TIMESPEC_HINT,
                        "default": -1,
                    },
                    "max_wait_cycles": {
                        "type": "integer",
                        "description": "A stall longer than this many cycles becomes a long_stall finding. Default 16.",
                        "default": 16,
                    },
                    "check_payload_hold": {
                        "type": "boolean",
                        "description": "Flag payload changes during a stall. Default true (only meaningful when payload is given).",
                        "default": True,
                    },
                    "check_valid_hold": {
                        "type": "boolean",
                        "description": "Flag premature valid/transfer deassertion: a stalled beat (valid high, ready low) whose valid goes low the next edge before ready arrives = the master dropped the transfer instead of waiting (e.g. AHB htrans->IDLE without waiting for HREADY). Needs no payload. Default true.",
                        "default": True,
                    },
                    "active_high": {
                        "type": "boolean",
                        "description": "valid/ready are active-high. Set false for active-low handshakes. Default true.",
                        "default": True,
                    },
                    "cursor_name": {
                        "type": "string",
                        "description": "Optional explicit cursor name. Defaults to hs_<sha8>.",
                    },
                    "cursor_note": {
                        "type": "string",
                        "description": "Optional note attached to the registered cursor.",
                    },
                },
                "required": ["wave_path", "clock", "ready"],
            },
        ),
        # NOTE: diff_value_distribution is intentionally NOT registered as an
        # MCP tool. Internal pilots showed no clear benefit over baseline on the
        # common "scoreboard data-mismatch + readable RTL" flow, so it is kept
        # out of the tool surface to avoid LLM selection noise. The
        # implementation, schema and tests are retained in src/verify_condition.py
        # / schemas.py / tests so it can be re-registered here in one block if a
        # real use-case appears.
    ]
    # Shared selection input contract; legacy string schemas remain a branch.
    selectable = {
        "get_signal_at_time": ("signal_path",),
        "get_signal_transitions": ("signal_path",),
        "get_signals_around_time": ("signal_paths",),
        "get_signals_by_cycle": ("clock_path", "signal_paths"),
        "diff_first_divergence": ("signal_a", "signal_b"),
        "period": ("signal",),
        "verify_window": ("clock",),
        "inspect_handshake": ("clock", "valid", "ready", "valid_htrans", "payload", "hwrite", "write_data"),
        "reconstruct_transactions": ("clock", "req_valid", "req_ready", "req_id", "req_fields", "req_len",
                                     "cmp_valid", "cmp_ready", "cmp_id", "cmp_last", "cmp_fields",
                                     "data_valid", "data_ready", "data_last", "data_fields", "reset"),
    }
    for tool in _tools:
        for name in selectable.get(tool.name, ()):
            prop = tool.inputSchema["properties"][name]
            if prop.get("type") == "array":
                prop["items"] = _signal_selection_schema()
            else:
                prop.pop("type", None)
                prop.update(_signal_selection_schema())
        if tool.name == 'verify_window':
            props = tool.inputSchema['properties']
            legacy = props['predicate']['items']
            legacy['properties']['signal'] = _signal_selection_schema()
            expression = {'$ref': '#/$defs/WaveformExpression'}
            term = {'anyOf':[legacy,expression]}
            for name in ('predicate','antecedent','consequent'):
                props[name]['items'] = term
                props[name]['maxItems'] = 128
            props['delta']['properties']['signal'] = _signal_selection_schema()
            props['delta']['properties']['restart_when']['items'] = term
    _tools.extend([
        Tool(name="inspect_tlul", description=(
            "Inspect TL-UL fields mapped to signal paths, fixed selections or SV expressions. "
            "Uses strict before-edge sampling for A/D fields and nested checks (sampling_phase=before). "
            "Inspect explicitly mapped TL-UL A/D fields with the existing handshake and transaction "
            "engines. Missing mappings return mapping_required; packed widths are never guessed. "
            "Reports accepted fields, stalls, source pairing and latency, reset/unknown history, "
            "carry-in and tail boundaries. Read checks and gaps; no integrity or full compliance claim."),
            inputSchema={"type": "object", "properties": {
                "wave_path": {"type": "string"}, "clock": _signal_selection_schema(),
                "fields": {"type": "object", "additionalProperties": False,
                           "properties": {n: _signal_selection_schema() for n in schemas.TlulFields.model_fields}},
                "reset": _signal_selection_schema(), "reset_active_low": {"type": "boolean", "default": True},
                "edge": {"type": "string", "enum": ["posedge", "negedge"]},
                "start_time_ps": _integer_or_string_schema(), "end_time_ps": _integer_or_string_schema(),
                "max_cycles": {"type": "integer", "minimum": 1, "maximum": 65536, "default": 65536},
                "max_transactions": {"type": "integer", "minimum": 1, "maximum": 65536, "default": 256},
                "max_wait_cycles": {"type": "integer", "minimum": 0, "default": 16},
            }, "required": ["wave_path", "clock"]}),
        Tool(name="resolve_packed_fields", description=(
            "Resolve packed members using actual compiled type membership, instance specialization, bit identity and exact dump range. Unsupported NPI layouts may use bounded Source Graph. mapping_required means identity/type/range could not be proved. Returned selections are a compile observation: re-resolve after input changes; no waveform/source version association is inferred."),
            inputSchema={"type": "object", "properties": {
                "wave_path": {"type": "string"}, "compile_log": {"type": "string"},
                "design_handle": {"type": "string"},
                "supplementary_compile_logs": {"type": "array", "items": {"type": "string"}, "maxItems": 16},
                "timeout_sec": {"type": "number", "exclusiveMinimum": 0, "maximum": 300, "default": 30},
                "simulator": {"type": "string"}, "top_hint": {"type": "string"},
                "signal_path": {"type": "string", "description": "Exact dump declaration path."},
                "source_signal": {"type": "string", "description": "Exact whole aggregate in the compiled hierarchy."},
                "fields": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 128},
            }, "required": ["wave_path", "signal_path", "source_signal", "fields"],
            "anyOf": [{"required": ["compile_log"]}, {"required": ["design_handle"]}]}),
    ])
    from src.native_query import NATIVE_TOOLS
    native_properties = {
        "compile_log": {"type": "string", "minLength": 1},
        "supplementary_compile_logs": {"type": "array", "items": {"type": "string", "minLength": 1}, "maxItems": 16},
        "simulator": {"type": "string", "enum": ["auto", "vcs", "xcelium", "verilator"], "default": "auto"},
        "top_hint": {"type": "string", "minLength": 1},
        "kdb_path": {"type": "string", "minLength": 1},
        "backend_preference": {"type": "string", "enum": ["auto", "source"], "default": "auto"},
        "retry_npi": {"type": "boolean", "default": False},
        "timeout_sec": {"type": "number", "exclusiveMinimum": 0, "maximum": 300, "default": 30},
    }
    native_selector = {"anyOf": [{"required": ["compile_log"]}, {"required": ["kdb_path", "top_hint"]}],
        "not": {"anyOf": [{"required": [k]} for k in ("handle", "design_handle", "compile_context")]}}
    from src.archive_connectivity import TOOLS, IDENTITIES
    for tool in _tools:
        if tool.name in TOOLS:
            tool.inputSchema["properties"].update(
                source_graph_path={"type": "string", "minLength": 1, "description": "Absolute archived manifest path."},
                source_graph_out_dir={"type": "string", "minLength": 1},
                rebuild_source_graph={"type": "boolean", "default": False})
            tool.inputSchema["anyOf"].append({"required": ["source_graph_path"]})
            tool.inputSchema.setdefault("allOf", []).append({"if": {"required": ["source_graph_path"]},
                "then": {"propertyNames": {"not": {"enum": sorted(IDENTITIES)}}}})
        if tool.name in NATIVE_TOOLS:
            if tool.name in {"analyze_failure_event", "recommend_failure_debug_next_steps"}:
                tool.description += " KDB-only log consumers require an explicit simulator."
            tool.inputSchema["properties"].update(native_properties)
            tool.inputSchema["required"] = [k for k in tool.inputSchema.get("required", []) if k != "compile_log"]
            if "oneOf" in tool.inputSchema:
                tool.inputSchema["oneOf"].append(native_selector)
            elif "anyOf" in tool.inputSchema:
                tool.inputSchema["anyOf"].append(native_selector)
            if tool.name in {"lookup_tb_files", "get_tb_file_detail"}:
                route_hint = "Pass compile_log directly to verify file ownership. "
            else:
                route_hint = "compile_log or kdb_path+top_hint: NPI, then automatic source fallback. "
            tool.description = route_hint + tool.description
    for tool in _tools:
        properties = tool.inputSchema["properties"]
        if tool.name == 'verify_window':
            from src.property_check import PropertyCheckOptions
            properties.update({k:{a:b for a,b in v.items() if a!='default'} for k,v in PropertyCheckOptions.model_json_schema()['properties'].items()
                               if k not in {'wave_path','mode'}})
            tool.inputSchema['required']=['wave_path','mode']
            tool.inputSchema['allOf']=[{'if':{'properties':{'mode':{'const':'property'}}},
                'then':{'required':['property_plan'],'anyOf':[{'required':[key]} for key in
                    ('failure_event','failure_time_ps','log_path')]},'else':{'required':['clock']}}]
            tool.description+=' property: use an explain_property include_check_plan handle plus failure event/time or log_path. Automatically locate history/attempts; scope/bindings resolve names. Read status, coverage and gaps; not_reproduced is not a global pass.'
        if tool.name == "get_waveform_summary":
            tool.description += (
                " VCD first use reads/parses the entire file, including for this summary. "
                "Optional FST: see fst_backend/fst_reading capabilities and gaps.")
        if tool.name in selectable or tool.name == 'inspect_tlul':
            tool.inputSchema['$defs'] = _signal_selection_definitions()
            if tool.name == "diff_first_divergence":
                batch = schemas.MultiWaveInput.model_json_schema()
                legacy = tool.inputSchema.pop("required")
                shared = {"start_time_ps", "end_time_ps"}
                pair_only = sorted(properties.keys() - shared)
                batch_only = sorted(batch["properties"].keys() - shared)
                tool.inputSchema["oneOf"] = [
                    {"required": required, "not": {"anyOf": [{"required": [k]} for k in forbidden]}}
                    for required, forbidden in ((legacy, batch_only), (["wave_paths"], pair_only))
                ]
                properties.update({k: batch["properties"][k] for k in batch_only})
                tool.inputSchema["$defs"].update(batch["$defs"])
            tool.description += (
                " Signals: paths, selections or {expr,bindings,types}; see input $defs for typing/arrays. "
                "Check expressions.coverage_status/gaps: partial/not_observed cannot exclude issues; "
                "X/Z is observed data. observations_truncated limits display only. "
                "error means failure; follow error_code/recovery before retrying.")
        if tool.name in schemas.COMPACT_OUTPUT_TOOLS:
            properties.update(schemas.output_options_for_tool(tool.name).model_json_schema()["properties"])
        if tool.name in {"explain_signal_driver", "find_signal_loads"}:
            tool.description += (" Use wave_path with check_at_time_ps or state_observation. "
                                 "source_graph_path pins an archive.")
        if tool.name == "find_signal_loads":
            driver_schema = next(t.inputSchema for t in _tools if t.name == "explain_signal_driver")
            properties.update({key: driver_schema["properties"][key] for key in
                               ("check_at_time_ps", "check_sample_phase", "state_observation")})
            for key in ("dependentRequired", "not"):
                tool.inputSchema[key] = driver_schema[key]
            tool.inputSchema["dependentRequired"] = {**tool.inputSchema["dependentRequired"], "change_window": ["wave_path"]}
        if tool.name == "explain_signal_driver":
            tool.inputSchema["examples"] = [{
                "signal_path": "tb.dut.q", "wave_path": "/path/to/run.vcd",
                "compile_log": "/path/to/compile.log", "recursive": True,
                "output_format": "compact",
            }]
        if tool.name in {"inspect_tlul", "reconstruct_transactions"}:
            model = (schemas.TlulAnalysisOptions if tool.name == "inspect_tlul"
                     else schemas.TransactionDisplayOptions)
            for key, prop in model.model_json_schema()["properties"].items():
                properties[key] = {**properties.get(key, {}), **prop}
        _strip_schema_titles(tool.inputSchema)
    # A/B harness toggle: hide the WHOLE handshake feature (suggestion and
    # inspection tools) from list_tools so a cold
    # "baseline" session cannot see or be hinted by it. Enabled by either
    # TRACEWEAVE_AB_HIDE_HANDSHAKE=1 or the presence of the sentinel file
    # /tmp/tw_ab_hide_handshake (touch it + reconnect for Arm A, rm it +
    # reconnect for Arm B). Used only for the handshake blind A/B pilots; off by
    # default for normal operation.
    if os.environ.get("TRACEWEAVE_AB_HIDE_HANDSHAKE") == "1" or os.path.exists(
        "/tmp/tw_ab_hide_handshake"
    ):
        hidden = {
            "inspect_tlul",
            "inspect_handshake",
            "suggest_handshakes",
            "suggest_protocol_bundles",
            "sweep_handshakes",
        }
        return [t for t in _tools if t.name not in hidden]
    from src.expression_examples import expression_examples
    examples = {e["tool"]: e["arguments"] for e in expression_examples()}
    for tool in _tools:
        if tool.name in examples:
            tool.inputSchema["examples"] = [examples[tool.name]]
            # Keep one runnable example visible even in clients that discard
            # the optional JSON Schema examples annotation.
            tool.description += " Example arguments: " + json.dumps(examples[tool.name], separators=(",", ":"))
    return _tools


# ═══════════════════════════════════════════════════════════════════
# Tool dispatch
# ═══════════════════════════════════════════════════════════════════


@recover_tool_input_errors(app)
@app.call_tool(validate_input=False)  # Wrapper validates every input with checked schemas.
async def call_tool(name: str, arguments: dict):
    start = time.perf_counter()
    attribution = usage_telemetry.begin_call(arguments)
    metrics = operation_metrics.OperationMetrics()
    metrics_token = operation_metrics.push(metrics)
    ok = True
    blocked = False
    error_code = None
    text = ""
    result = None
    try:
        dispatch_args = dict(arguments)
        output_options = schemas.output_options_for_tool(name).model_validate(
            {"output_format": dispatch_args.pop("output_format")}
            if "output_format" in dispatch_args else {}
        )
        if output_options.output_format == "compact" and name not in schemas.COMPACT_OUTPUT_TOOLS:
            raise ValueError("compact_output_tool_unsupported")
        from src.fst_runtime import has_fst_input, request_budget
        if has_fst_input(dispatch_args):
            try:
                with request_budget() as deadline, anyio.fail_after(max(0, deadline - time.monotonic())):
                    result = await _dispatch(name, dispatch_args)
            except TimeoutError as exc:
                raise FstError('fst_timeout: total FST request deadline exceeded') from exc
        else:
            result = await _dispatch(name, dispatch_args)
        serialize_started = time.perf_counter()
        compact_success = (isinstance(result, schemas.ExplainDriverResult)
            if name == "explain_signal_driver" else not isinstance(
                result, (schemas.ToolErrorResult, schemas.PrerequisiteBlockResult)))
        if output_options.output_format == "compact" and compact_success:
            text = await _run_in_cancellable_thread(lambda: serialize_compact_result(name, result))
        else:
            text = _serialize_result(result)
        if name == "sweep_handshakes":
            operation_metrics.set_value(
                "sweep_result_serialize_ms",
                (time.perf_counter() - serialize_started) * 1000.0,
            )
            operation_metrics.set_value("sweep_result_bytes", len(text.encode("utf-8")))
        hierarchy_blocked = (
            isinstance(result, schemas.BuildTbHierarchyResult)
            and result.build_status == "blocked"
        )
        ok = not isinstance(
            result, (schemas.ToolErrorResult, schemas.PrerequisiteBlockResult)
        ) and not hierarchy_blocked
        blocked = isinstance(result, schemas.PrerequisiteBlockResult) or hierarchy_blocked
        if isinstance(result, schemas.PrerequisiteBlockResult):
            error_code = result.error_code
        elif isinstance(result, schemas.ToolErrorResult):
            error_code = result.error_code or "tool_error"
        elif hierarchy_blocked:
            error_code = str((result.blocker or {}).get("code") or "hierarchy_blocked")
        if ok and name in {"get_sim_paths", "get_formal_paths"}:
            attribution = usage_telemetry.note_discovery(name, result)
        return [TextContent(type="text", text=text)]
    except anyio.get_cancelled_exc_class():
        # Client abandoned the request; the finally block still records the
        # call so cancelled work is visible in telemetry.
        ok = False
        error_code = "cancelled"
        raise
    except Exception as e:
        ok = False
        formatted = _format_error(e)
        # A classification code is a safe scalar (never a path/value); the
        # exception class name is the fallback so failure telemetry stays
        # analyzable without guessing from result byte sizes.
        error_code = formatted.error_code or type(e).__name__
        text = _serialize_result(formatted)
        return [TextContent(type="text", text=text)]
    finally:
        latency_ms = (time.perf_counter() - start) * 1000.0
        try:
            usage_telemetry.record_call(
                name,
                arguments,
                result_bytes=len(text.encode("utf-8")),
                ok=ok,
                blocked=blocked,
                error_code=error_code,
                latency_ms=latency_ms,
                case=None,
                attribution=usage_telemetry.finish_call(attribution),
                readback=usage_telemetry.readback_counts(name, arguments, result, ok),
                diagnostics=operation_metrics.snapshot(metrics),
            )
        finally:
            operation_metrics.pop(metrics_token)


def _require_design_store_owner(store):
    if store is not _design_context_store:
        raise design_context_runtime.ContextUnavailable("design_context_generation_changed")


async def _validate_design_source(context, *, timeout_sec=30):
    with anyio.fail_after(timeout_sec):
        current = await _run_in_cancellable_thread(context.current)
    if not current:
        raise design_context_runtime.ContextUnavailable("design_context_changed")


async def _validate_design_binding(binding, *, timeout_sec=5):
    with anyio.fail_after(timeout_sec):
        await _run_in_cancellable_thread(binding.require_current)


async def _prepare_pinned_design_entry(store, handle, entry, *, metrics,
                                       remaining=lambda limit: limit, budget_binding=False):
    """Validate and bind one entry while its caller owns the whole-query pin.

    Shared by tracing consumers. No wave lock or native load is acquired here;
    the caller must perform final identity validation before returning facts.
    """
    context = entry.context
    phase = time.monotonic()
    await _validate_design_source(context, timeout_sec=remaining(30))
    metrics["source_validation_ms"] += (time.monotonic() - phase) * 1000
    phase = time.monotonic()
    with anyio.fail_after(remaining(30)):
        async with entry.binding_lock:
            metrics["binding_wait_ms"] += (time.monotonic() - phase) * 1000
            reused = entry.binding is not None
            if reused:
                binding = entry.binding
            else:
                binding_budget = remaining(30)
                binding = await _run_in_cancellable_thread(
                    lambda: prepare_backend_binding(context, timeout_sec=binding_budget)
                    if budget_binding else prepare_backend_binding(context)
                )
                phase = time.monotonic()
                await _validate_design_source(context, timeout_sec=remaining(30))
                metrics["source_validation_ms"] += (time.monotonic() - phase) * 1000
                phase = time.monotonic()
                await _validate_design_binding(binding, timeout_sec=remaining(5))
                metrics["binding_validation_ms"] += (time.monotonic() - phase) * 1000
                await anyio.lowlevel.checkpoint()
                remaining(30)
                _require_design_store_owner(store)
                store.publish_binding(handle, binding)
                metrics.update(dict(binding.metrics))
    phase = time.monotonic()
    await _validate_design_binding(binding, timeout_sec=remaining(5))
    metrics["binding_validation_ms"] += (time.monotonic() - phase) * 1000
    await anyio.lowlevel.checkpoint()
    _require_design_store_owner(store)
    return binding, reused


async def _query_slang_hierarchy(entry, plan, arguments, budget):
    """Use the shared isolated runtime for this provider's declared capability."""
    from src.slang_hierarchy_source import capability_gap, build_instance_plan, SlangHierarchyProvider
    from src.hierarchy_source_ir import HierarchyBudgetExceeded
    from src.hierarchy_source_service import finish_hierarchy_query

    def unavailable(gap, context_gaps=()):
        raw = plan.execute()
        raw["coverage_gaps"] = sorted(set(raw["coverage_gaps"]) | {gap} | set(context_gaps))
        return raw, None

    gap = ("compile_tops_unresolved" if entry.context.selected_top is None else
           capability_gap(plan.operation, arguments))
    if gap is not None:
        return unavailable(gap)
    if (plan.operation in {"get_tb_file_detail", "lookup_tb_files", "get_tb_class_hierarchy"}
        or plan.operation == "dump_tb_section" and arguments.get("section") in {
            "files_full", "interfaces", "class_hierarchy_full"}) and (
        not entry.context.snapshot.complete
        or set(entry.context.gaps) & {
            "source_capture_byte_limit", "source_capture_file_limit",
            "source_capture_reference_limit", "source_capture_dependency_work_limit",
        }
    ):
        # A stable partial capture still proves compile membership. The legacy
        # manifest adapter instead requires a complete hierarchy snapshot and
        # reports an incomplete one as changed; do not ask it to repair this
        # source capture. The pinned caller validates observed inputs before
        # and after these metadata facts, including files that remain absent.
        # NPI has already had its normal opportunity to provide native facts.
        return unavailable("source_capture_incomplete", entry.context.gaps)
    config = get_source_graph_execution_config()
    if not config.valid or not config.enabled:
        return unavailable("source_hierarchy_provider_unavailable")
    budget.checkpoint()
    remaining = budget.deadline - time.monotonic()
    if remaining <= 0:
        raise HierarchyBudgetExceeded("timeout_sec")
    started = time.perf_counter()
    with anyio.fail_after(remaining):
        build = await _run_in_cancellable_thread(lambda: build_instance_plan(
            entry.context, plan.operation, arguments, config, budget, catalog=plan.catalog))
        budget.checkpoint()
        if build.status is AdapterStatus.BLOCKED:
            return unavailable("source_hierarchy_scope_unavailable")
        adapter_ms = (time.perf_counter() - started) * 1000
        outcome = await get_source_graph_runtime(config).prepare(build.request,
            timeout_seconds=min(config.timeout_sec, budget.deadline - time.monotonic()))
        if outcome.status is PrepareStatus.CANCELLED:
            raise asyncio.CancelledError
        if outcome.status is PrepareStatus.TIMED_OUT:
            raise TimeoutError("source hierarchy worker deadline")
        budget.checkpoint()
        entry.binding.require_policy_current()
        if get_source_graph_execution_config() != config:
            raise ExecutionBindingChanged()
        _record_source_graph_prepare_metrics(outcome)
        receipt = _source_graph_receipt_from_prepare(build, outcome,
            adapter_wall_ms=adapter_ms)
        if outcome.status is not PrepareStatus.READY:
            from src.slang_hierarchy_source import _LIMITS
            if outcome.blocker is not None and outcome.blocker.code in _LIMITS:
                raw = plan._unstarted(_LIMITS[outcome.blocker.code])
                raw["coverage_gaps"] = sorted(set(raw["coverage_gaps"]) | {"source_hierarchy_projection_unstarted"})
                return raw, receipt
            raw, _ = unavailable("source_hierarchy_provider_unavailable")
            return raw, receipt
        def query():
            if build.request.scope.semantic_search.purpose == "source_catalog":
                from src.slang_source_provider import SlangSourceProvider
                provider = SlangSourceProvider(outcome.entry, entry.context, budget,
                    build.request.scope.semantic_search.source_files,
                    capabilities=build.request.scope.semantic_search.source_capabilities)
            else:
                provider = SlangHierarchyProvider(outcome.entry, entry.context, budget)
            result = plan.execute(provider)
            limits = getattr(provider, "analysis_limits", ())
            if limits:
                result["analysis_limits"] = sorted(set(result["analysis_limits"]) | set(limits))
                result["coverage_status"] = "partial"
                if "export_complete" in result:
                    result["export_complete"] = False
                    result["warning"] = "section export is incomplete; inspect coverage and output limits"
            return finish_hierarchy_query(result, budget)
        raw = await _run_in_cancellable_thread(query)
        if get_source_graph_execution_config() != config:
            raise ExecutionBindingChanged()
        entry.binding.require_policy_current()
        receipt.update(final_artifact_fingerprint_sha256=source_artifact_fingerprint(outcome.entry),
                       single_artifact_provenance=True, final_artifact_scope_match=True)
        return raw, receipt


async def _query_prepared_hierarchy(entry, operation, arguments, budget, *, plan=None, allow_source=True):
    """Public semantic queries over the prepared NPI query service.

    Keep local native work synchronous, like driver/load/path. Only explicit
    LSF placement uses a worker; this does not introduce a second local native
    thread or change session ownership. Missing source providers stay explicit.
    """
    from src.connectivity_backend import DeferredConnectivityFallbackBackend
    from src.hierarchy_source_codec import validate_source_result
    from src.hierarchy_source_ir import HierarchyBudgetExceeded
    from src.hierarchy_source_request import prepare_source_query
    from src.npi_hierarchy_source import NpiHierarchyUnavailable

    from src.native_query import NativeFallback, NATIVE_IDENTITY_ERRORS
    from src.hierarchy_source_request import prepare_native_source_query
    from src.hierarchy_source_metadata import observation_identity
    native = getattr(entry, "native", False)
    context = entry.context
    identity = observation_identity(context)
    plan = plan if plan is not None else (prepare_native_source_query if native else prepare_source_query)(context, operation, arguments, budget=budget)
    backend, status, selection_reason = _select_prepared_backend(entry, DeferredConnectivityFallbackBackend())
    selected = getattr(backend, "name", None) == "verdi_npi"
    reason = selection_reason or status.pop("_npi_selection_reason", None) or "npi_kdb_unavailable"
    raw, execution, attempts, kdb_status = None, None, [], None
    source_receipt = None
    if selected:
        try:
            entry.binding.require_policy_current()
            raw = await _call_connectivity_backend(backend, lambda: backend.query_source(plan))
        except HierarchyBudgetExceeded as exc:
            raw = plan._unstarted(exc.reason)
        except (OperationCancelled, KdbBindingChanged, ExecutionBindingChanged, CaptureAborted,
                TimeoutError, design_context_runtime.ContextUnavailable):
            raise
        except NpiHierarchyUnavailable as exc:
            if native and exc.reason in NATIVE_IDENTITY_ERRORS:
                raise design_context_runtime.ContextUnavailable("native_identity_or_result_invalid") from exc
            reason = _sanitize_npi_fallback_reason(exc.reason)
            execution = getattr(exc, "execution_status", None)
        except (TypeError, ValueError, KeyError) as exc:
            if native:
                raise design_context_runtime.ContextUnavailable("native_result_invalid") from exc
            reason = "npi_query_failed"
        except Exception:
            reason = "npi_query_failed"
        kdb_status = _npi_kdb_status(backend)
        if raw is not None:
            execution = raw.pop("_npi_execution_status", None)
            raw = validate_source_result(operation, raw)
            if operation == "resolve_packed_fields" and "source_signal" in raw:
                if (raw["source_signal"] != arguments["source_signal"] or
                        raw["status"] == "resolved" and set(raw["field_bits"]) != set(arguments["fields"])):
                    raise ValueError("npi_packed_result_query_mismatch")
            if (operation == "get_tb_subtree" and "node" in raw
                    and raw["root"] != (arguments.get("root") or context.selected_top)):
                raise ValueError("npi_source_result_root_mismatch")
            section = arguments.get("section") if operation == "dump_tb_section" else None
            if section is not None and "section" in raw and raw["section"] != section:
                raise ValueError("npi_source_result_section_mismatch")
            if section == "component_tree_full" and raw.get("data") is not None:
                if raw.get("root") != context.selected_top or raw["data"].get("path") != context.selected_top:
                    raise ValueError("npi_source_result_root_mismatch")
            if (operation == "get_tb_class_hierarchy" and arguments.get("root_class") is not None
                    and "roots" in raw and "error" not in raw and raw["roots"]):
                root = raw["roots"][0]
                if (len(raw["roots"]) != 1 or arguments["root_class"] not in
                        (root["symbol_id"], root.get("declaration_id"), root["qualified_name"], root["name"])):
                    raise ValueError("npi_source_result_class_root_mismatch")
            if (operation in {"lookup_tb_files", "get_tb_file_detail"}
                    or section in {"files_full", "interfaces"}) and "error" not in raw:
                if raw.get("ownership_identity") != identity or (native and raw.get("ownership_basis") != "compile_metadata"):
                    raise ValueError("npi_source_result_ownership_mismatch")
                expected_file = (plan.catalog.find_file(arguments["path"])
                                 if operation == "get_tb_file_detail" else None)
                rows = ([raw] if operation == "get_tb_file_detail" else
                        raw["matches"] if operation == "lookup_tb_files" else raw["data"])
                for row in rows:
                    if section == "interfaces":
                        if row["source_file"] is None or plan.catalog.find_file(row["source_file"]) is None:
                            raise ValueError("npi_source_result_file_mismatch")
                        continue
                    if native and row.get("source_status") != "not_captured":
                        raise ValueError("native_source_content_claim_invalid")
                    member = plan.catalog.find_file(row["path"])
                    if (member is None or row["path"] != member.path
                            or row["file_id"] != member.file_id
                            or row["aliases"] != list(member.aliases)
                            or expected_file is not None and member != expected_file):
                        raise ValueError("npi_source_result_file_mismatch")
            origin = raw["facts_origin"]
            if origin == "verdi_npi":
                anchor = entry.binding.anchor
                expected = hashlib.sha256((anchor.identity_sha256 + "\0" + context.selected_top).encode()).hexdigest()
                evidence = raw.get("kdb_binding") or {}
                if (raw["artifact_identity"] != expected
                        or (not native and raw.get("context_identity_sha256") != identity)
                        or (native and "context_identity_sha256" in raw)
                        or evidence.get("identity_sha256") != anchor.identity_sha256
                        or evidence.get("load_status") != "loaded"):
                    raise ValueError("npi_source_result_identity_mismatch")
                from src.hierarchy_source_metadata import mark_unbound_source_locations
                if native:
                    from src.native_dispatch import mark_native_locations
                    mark_native_locations(raw)
                else:
                    mark_unbound_source_locations(raw, context)
            elif (origin != "compile_metadata" or raw["artifact_identity"] != identity
                  or raw.get("context_identity_sha256") not in (None, identity)):
                raise ValueError("npi_source_result_origin_mismatch")
            attempts.append(_backend_attempt("verdi_npi", "success" if origin == "verdi_npi" else "inconclusive",
                                             coverage_status=raw["coverage_status"]))
        else:
            attempts.append(_backend_attempt("verdi_npi", "failed", reason=reason))
    else:
        attempts.append(_backend_attempt("verdi_npi", "skipped" if reason in {
            "source_backend_requested", "npi_previous_load_failure",
        } else "unavailable", reason=reason))
    if raw is None:
        if native and allow_source:
            raise NativeFallback(attempts)
        try:
            if allow_source:
                raw, source_receipt = await _query_slang_hierarchy(entry, plan, arguments, budget)
            else:
                raw = plan.execute()
        except HierarchyBudgetExceeded as exc:
            raw = plan._unstarted(exc.reason)
        available = raw["facts_origin"] == "slang"
        attempts.append(_backend_attempt("source_graph", "success" if available else "blocked",
            **({"coverage_status": raw["coverage_status"]} if available else
               {"reason": "source_hierarchy_provider_unavailable"})))
    actual = {"verdi_npi": "verdi_npi", "slang": "source_graph"}.get(raw["facts_origin"])
    if not native:
        raw["context_identity_sha256"] = identity
    raw["backend_status"] = _finalize_public_connectivity_status(
        backend_status=status, selected_backend="verdi_npi" if selected else "source_graph",
        actual_backend=actual, attempts=attempts,
        fallback_reason=reason if raw.get("semantic_status") == "unavailable" else None,
        npi_backend=backend if selected else None, npi_execution=execution,
        source_graph_receipt=source_receipt, npi_kdb_status=kdb_status,
    )
    # The codec validates trees iteratively. Do not round-trip a valid deep
    # subtree through Pydantic's recursive Any serializer or discard nulls.
    return validate_source_result(operation, raw)


async def _failure_source_context(args, event):
    """Copy one artifact's bounded candidates before acquiring a wave lock.

    A source query uses the exact log scope (or bounded top when absent).
    Native partial/empty results retain priority; neither route builds a tree.
    """
    entry = args.get("_prepared_design") or args.get("_native_query")
    if entry is None or event is None:
        return {}, None
    from src.hierarchy_source_ir import HierarchyQueryBudget
    from src.hierarchy_source_metadata import observation_identity
    context = entry.context
    identity = (context.compile_metadata_identity_sha256 if getattr(entry, "native", False)
                else observation_identity(context))
    identity_key = ("compile_metadata_identity_sha256" if getattr(entry, "native", False)
                    else "context_identity_sha256")
    if context.selected_top is None:
        return {"source_correlation": {
            "facts_origin": "log_only", "coverage_status": "partial",
            "coverage_gaps": sorted(set(context.gaps) | {"compile_tops_unresolved"}),
            identity_key: identity,
            "full_hierarchy_fallback": False, "queries": [],
        }}, None
    budget = HierarchyQueryBudget(timeout_sec=args.get("timeout_sec", 30),
                                  max_scopes=256, max_calls=8192, max_bytes=1024 * 1024)
    budget.deadline = args.get("_design_query_started", budget.started) + args.get("timeout_sec", 30)
    event_path = event.get("instance_path")
    queries = []
    if isinstance(event_path, str) and event_path and (
            event_path == context.selected_top or event_path.startswith(context.selected_top + ".")):
        queries.append(("find_tb_instance", {"path": event_path}))
    queries.append(("get_tb_subtree", {"root": context.selected_top, "depth": 1,
                                      "max_nodes": 128, "count_mode": "bounded"}))
    candidates, receipts, gaps, status = {}, [], {"failure_candidate_scope_bounded"}, None
    attempts = []
    native_observed = False
    for operation, arguments in queries:
        result = await _query_prepared_hierarchy(entry, operation, arguments, budget,
                                                  allow_source=not native_observed)
        status = result["backend_status"]
        receipts.append({"operation": operation, **{key: result[key] for key in (
            "facts_origin", "artifact_identity", "coverage_status", "coverage_gaps", "analysis_limits",
            "query_metrics", "kdb_binding", "backend_status", "error") if key in result}})
        attempts.extend(status.get("attempted_backends", []))
        status = {**status, "attempted_backends": list(attempts)}
        gaps.update(result["coverage_gaps"])
        gaps.update(result["analysis_limits"])
        if result["facts_origin"] not in {"verdi_npi", "slang"}:
            if native_observed:
                gaps.add("failure_candidate_query_unavailable")
                status = {**previous_status, "attempted_backends": list(attempts)}
                break
            return {"source_correlation": {
                "facts_origin": "log_only", "coverage_status": "partial",
                "coverage_gaps": sorted(gaps), "analysis_limits": result["analysis_limits"],
                identity_key: identity,
                "full_hierarchy_fallback": False, "queries": receipts,
            }}, status
        origin = result["facts_origin"]
        native_observed = True
        previous_status = status
        rows = list(result.get("hits", []))
        if result.get("node") is not None:
            rows.extend([result["node"], *result["node"].get("children", [])])
        for row in rows:
            # Prefer the definition location. Unbound SDK paths remain raw
            # evidence and are never converted into a guessed project path.
            candidates[row["path"]] = {
                "instance_path": row["path"], "class": row.get("module"),
                "src": row.get("definition_file") or row.get("source_file"),
                "source_evidence": {key: row.get(key) for key in (
                    "kind", "definition_id", "definition_file", "definition_line",
                    "source_file", "source_line", "gaps")},
            }
        if result["analysis_limits"] or origin == "slang":
            break
    return {"instance_candidates": list(candidates.values()), "source_correlation": {
        "facts_origin": origin, "coverage_status": "partial", "coverage_gaps": sorted(gaps),
        identity_key: identity, "candidate_count": len(candidates),
        "selection": "exact_log_path_or_bounded_top" if origin == "slang" else "exact_log_path_and_top_direct_children", "full_hierarchy_fallback": False,
        "queries": receipts}}, status


async def _dispatch_design_query(name: str, args: dict, *, started=None, deadline=None, trace_budget=None,
                                 publish=True, failure_events_observation=None):
    """Own one independent context across binding, query and publication.

    All source/KDB validation runs outside wave locks. Abandoned preparation
    workers cannot publish registry state. NPI placement remains the existing
    local/explicit-LSF policy; this boundary does not pool native sessions.
    """
    handle = args.get("design_handle")
    if not isinstance(handle, str) or not handle:
        return schemas.ToolErrorResult(error="Invalid design handle.", error_code="invalid_design_handle")
    store = _design_context_store
    started = time.monotonic() if started is None else started
    metrics = dict.fromkeys(schemas.DesignQueryMetrics.model_fields, 0)
    history_deadline = None
    connectivity_query = name in {"explain_signal_driver", "find_signal_loads", "trace_signal_path"}
    snapshot_query = name == "trace_x_source" and args.get("mode", "snapshot") == "snapshot"
    enforce_total_deadline = connectivity_query or snapshot_query or name in {
        "analyze_failure_event", "recommend_failure_debug_next_steps", "resolve_packed_fields",
    }
    prepared_source_execution = get_source_graph_execution_config()
    if snapshot_query:
        history_deadline = started + prepared_source_execution.timeout_sec
    if connectivity_query:
        from src.hierarchy_source_ir import HierarchyQueryBudget
        try:
            HierarchyQueryBudget(timeout_sec=args.get("timeout_sec", 30))
        except (TypeError, ValueError) as exc:
            return schemas.ToolErrorResult(error=str(exc), error_code="invalid_design_connectivity_arguments")
        history_deadline = started + args.get("timeout_sec", 30)
    source_budget, source_arguments = None, None
    if name in {"find_tb_instance", "get_tb_subtree", "lookup_tb_files", "get_tb_file_detail",
                "get_tb_class_hierarchy", "dump_tb_section"}:
        from src.hierarchy_source_ir import HierarchyQueryBudget
        from src.hierarchy_source_request import validate_source_query
        try:
            if "handle" in args:
                raise ValueError("provide exactly one handle or design_handle")
            source_arguments = {key: value for key, value in args.items() if key not in {"design_handle", "timeout_sec"}}
            validate_source_query(name, source_arguments)
            source_budget = HierarchyQueryBudget(timeout_sec=args.get("timeout_sec", 30))
            # Include parameter validation in the same start used by receipts.
            source_budget.deadline -= source_budget.started - started
            source_budget.started = started
        except (TypeError, ValueError) as exc:
            code = {"find_tb_instance": "invalid_design_instance_arguments",
                    "get_tb_subtree": "invalid_design_subtree_arguments",
                    "lookup_tb_files": "invalid_design_file_arguments",
                    "get_tb_file_detail": "invalid_design_file_arguments",
                    "get_tb_class_hierarchy": "invalid_design_class_arguments",
                    "dump_tb_section": "invalid_design_section_arguments"}[name]
            return schemas.ToolErrorResult(error=str(exc), error_code=code)

    def remaining(limit):
        effective_deadline = source_budget.deadline if source_budget is not None else history_deadline
        if deadline is not None:
            effective_deadline = min(effective_deadline, deadline) if effective_deadline else deadline
        if effective_deadline is None:
            return limit
        value = effective_deadline - time.monotonic()
        if value <= 0:
            raise TimeoutError
        return min(limit, value)

    try:
        with store.pin(handle) as entry:
            context = entry.context
            if name in {"analyze_failure_event", "recommend_failure_debug_next_steps", "resolve_packed_fields"}:
                from src.hierarchy_source_ir import HierarchyQueryBudget
                # Validate the same finite deadline used by native work and
                # final publication; local native calls remain synchronous.
                try:
                    HierarchyQueryBudget(timeout_sec=args.get("timeout_sec", 30))
                    if name == "resolve_packed_fields":
                        from src.npi_packed_layout import validate_packed_query
                        validate_packed_query({key: args.get(key) for key in ("source_signal", "fields")})
                except (TypeError, ValueError) as exc:
                    return schemas.ToolErrorResult(error=str(exc), error_code=("invalid_packed_layout_arguments"
                        if name == "resolve_packed_fields" else "invalid_failure_analysis_arguments"))
                history_deadline = started + args.get("timeout_sec", 30)
            supplied_logs = args.get("supplementary_compile_logs")
            if (args.get("compile_context") is not None or args.get("kdb_path") is not None
                    or (args.get("compile_log") is not None and not _same_realpath(
                        args["compile_log"], context.ordered_compile_logs[0]))
                    or args.get("simulator") not in (None, "auto", context.simulator)
                    or args.get("top_hint") not in (None, context.selected_top)
                    or args.get("backend_preference") not in (None, context.backend_preference)):
                raise design_context_runtime.ContextUnavailable("design_context_arguments_mismatch")
            if supplied_logs is not None and (
                not isinstance(supplied_logs, list)
                or len(supplied_logs) != len(context.ordered_compile_logs) - 1
                or any(not isinstance(path, str) or not _same_realpath(path, expected)
                       for path, expected in zip(supplied_logs, context.ordered_compile_logs[1:]))
            ):
                raise design_context_runtime.ContextUnavailable("design_context_arguments_mismatch")
            if name == "trace_x_source" and args.get("mode") == "history":
                history_args = {k: v for k, v in args.items() if k not in {
                    "design_handle", "supplementary_compile_logs",
                }}
                history_request = (schemas.NativeXHistoryInput if deadline is not None else schemas.XHistoryInput).model_validate({
                    **history_args, "compile_log": context.ordered_compile_logs[0],
                    "simulator": context.simulator, "top_hint": context.selected_top,
                })
                history_deadline = started + history_request.timeout_sec
            source_plan = None
            if source_budget is not None:
                from src.hierarchy_source_request import prepare_source_query
                source_plan = prepare_source_query(context, name, source_arguments, budget=source_budget)
                if not source_plan.needs_provider:
                    # Ownership/filter misses and metadata-only filters must
                    # not depend on KDB availability, policy, or a native load.
                    # The existing optional backend receipts remain absent.
                    from src.hierarchy_source_codec import validate_source_result
                    from src.hierarchy_source_service import finish_hierarchy_query
                    await _validate_design_source(context, timeout_sec=remaining(30))
                    _require_design_store_owner(store)
                    raw = source_plan.execute()
                    await _validate_design_source(context)
                    await anyio.lowlevel.checkpoint()
                    _require_design_store_owner(store)
                    raw["design_handle"] = handle
                    raw["context_identity_sha256"] = context.identity_sha256
                    finish_hierarchy_query(raw, source_budget)
                    raw = validate_source_result(name, raw)
                    finish_hierarchy_query(raw, source_budget)
                    return raw
            binding, reused = await _prepare_pinned_design_entry(
                store, handle, entry, metrics=metrics, remaining=remaining,
                budget_binding=(history_deadline is not None and not connectivity_query) or source_budget is not None)
            resolved = {
                **args, "compile_log": context.ordered_compile_logs[0],
                "supplementary_compile_logs": list(context.ordered_compile_logs[1:]),
                "simulator": context.simulator, "top_hint": context.selected_top,
                "_prepared_design": entry,
            }
            if failure_events_observation is not None:
                resolved["_failure_events_observation"] = failure_events_observation
            if history_deadline is not None:
                resolved["_design_query_started"] = started
            if trace_budget is not None:
                resolved["_trace_budget"] = trace_budget
            if deadline is not None:
                resolved["_trace_deadline"] = deadline
            if connectivity_query or name in {"resolve_packed_fields", "trace_x_source"}:
                resolved["_prepared_source_execution"] = prepared_source_execution
            phase = time.monotonic()
            previous_failure = entry.npi_failure
            # X history owns its graph budget and returns a partial graph when
            # it expires; only the total-deadline APIs reject late results.
            if enforce_total_deadline:
                with anyio.fail_after(remaining(300)):
                    result = await _dispatch_inner(name, resolved)
            else:
                result = (await _query_prepared_hierarchy(entry, name, source_arguments, source_budget, plan=source_plan)
                          if source_budget is not None else await _dispatch_inner(name, resolved))
            metrics["query_ms"] = (time.monotonic() - phase) * 1000
            query_status = (result.get("backend_status", {}) if isinstance(result, dict)
                            else getattr(result, "backend_status", None))
            used_source = (query_status.get("actual_backend") == "source_graph" if isinstance(query_status, dict)
                           else getattr(query_status, "actual_backend", None) == "source_graph")
            phase = time.monotonic()
            if enforce_total_deadline:
                remaining(30)
            await _validate_design_source(context, timeout_sec=remaining(30) if enforce_total_deadline else 30)
            await _validate_design_binding(binding, timeout_sec=remaining(5) if enforce_total_deadline else 5)
            if (connectivity_query or used_source) and get_source_graph_execution_config() != prepared_source_execution:
                raise ExecutionBindingChanged()
            metrics["final_validation_ms"] = (time.monotonic() - phase) * 1000
            await anyio.lowlevel.checkpoint()
            _require_design_store_owner(store)
            if used_source and get_source_graph_execution_config() != prepared_source_execution:
                raise ExecutionBindingChanged()
            if enforce_total_deadline:
                remaining(30)
            status = (schemas.BackendStatus.model_validate(result["backend_status"])
                      if source_budget is not None else getattr(result, "backend_status", None))
            if status is not None:
                for attempt in status.attempted_backends:
                    if attempt.backend == "verdi_npi":
                        store.note_npi_failure(handle, attempt.reason)
                receipt = binding.receipt()
                receipt["gaps"] = sorted(set(receipt["gaps"]) | set(context.gaps))
                if receipt["artifact"] is not None:
                    receipt["artifact"]["load_status"] = status.kdb_load_status or "not_checked"
                metrics["total_ms"] = (time.monotonic() - started) * 1000
                status.design_context = schemas.DesignQueryReceipt(
                    **receipt, design_handle=handle, context_identity_sha256=context.identity_sha256,
                    backend_preference=context.backend_preference, binding_reused=reused,
                    source_snapshot_status="complete" if context.snapshot.complete else "partial",
                    include_resolution_status="complete" if context.include_resolution_complete else "partial",
                    previous_npi_failure=previous_failure, metrics=metrics,
                )
                history = getattr(result, "history", None)
                if history is not None:
                    history.context.setdefault("backend_status", {})["design_context"] = (
                        status.design_context.model_dump(mode="json", exclude_none=True)
                    )
            if source_budget is not None:
                from src.hierarchy_source_codec import validate_source_result
                from src.hierarchy_source_service import finish_hierarchy_query
                raw = result
                raw["backend_status"] = status.model_dump(mode="json", exclude_unset=True)
                raw["design_handle"] = handle
                finish_hierarchy_query(raw, source_budget)
                raw = validate_source_result(name, raw)
                # Include validation in the original deadline, including an
                # empty exact result whose final checks completed too late.
                finish_hierarchy_query(raw, source_budget)
                raw["backend_status"]["design_context"]["metrics"]["total_ms"] = (
                    time.monotonic() - started) * 1000
                return raw
            if name == "recommend_failure_debug_next_steps" and publish:
                _result_cache[name] = result
                _result_provenance[name] = _build_result_provenance(name, resolved, result)
            return result
    except OperationCancelled as exc:
        raise asyncio.CancelledError from exc
    except KdbBindingChanged:
        code = "kdb_identity_changed"
    except ExecutionBindingChanged:
        code = "design_context_execution_changed"
    except (TimeoutError, CaptureAborted) as exc:
        code = ("design_context_changed" if isinstance(exc, CaptureAborted) and exc.code == "input_changed"
                else "design_context_" + exc.code if isinstance(exc, CaptureAborted) else "design_context_timeout")
    except design_context_runtime.ContextUnavailable as exc:
        code = exc.code
    return schemas.ToolErrorResult(
        error="Design query did not complete; prepare a new context when its identity or policy changes.",
        error_code=code,
    )


async def _handle_explain_property(args: dict):
    options = schemas.ExplainPropertyOptions.model_validate(args)
    config = get_source_graph_execution_config()
    if not options.design_handle:
        return await explain_properties(args, registry=_property_runs, config=config,
                                        run_thread=_run_in_cancellable_thread, plan_store=_property_plans)
    store = _design_context_store
    try:
        with store.pin(options.design_handle) as entry:
            context = entry.context
            async def validate(deadline):
                if (store is not _design_context_store
                        or options.compile_log and not _same_realpath(options.compile_log, context.ordered_compile_logs[0])
                        or options.simulator not in ("auto", context.simulator)
                        or options.top_hint not in (None, context.selected_top)):
                    raise ValueError("design_context_arguments_mismatch")
                try:
                    await _validate_design_source(context, timeout_sec=max(.001, deadline-time.monotonic()))
                except design_context_runtime.ContextUnavailable:
                    raise ValueError("design_context_changed") from None
            return await explain_properties(args, registry=_property_runs, config=config,
                run_thread=_run_in_cancellable_thread, prepared=context, validate=validate, plan_store=_property_plans)
    except design_context_runtime.ContextUnavailable:
        return await explain_properties(args, registry=_property_runs, config=config,
            run_thread=_run_in_cancellable_thread, source_blocker="design_context_expired", plan_store=_property_plans)


async def _handle_property_check(args):
    from src.property_check import PropertyCheckOptions, PropertyReadIncomplete, check_property, failure_from_log, validate_failure
    from src.property_engine import UnsupportedPlan, EvaluationLimit
    from src.property_runtime import _stamp
    raw=dict(args)
    def blocked(code,status='insufficient_evidence',gaps=None):
        return schemas.PropertyCheckResult(wave_path=str(args.get('wave_path','')),status=status,
                                          error_code=code,gap_codes=gaps or [code])
    try:
        if isinstance(raw.get('failure_time_ps'),str):raw['failure_time_ps']=_resolve_time(raw['failure_time_ps'])
        options=PropertyCheckOptions.model_validate(raw)
        deadline=time.monotonic()+options.timeout_sec
        async with asyncio.timeout(options.timeout_sec):
            entry=_property_plans.resolve(options.property_plan)
            async def validate():
                if _property_plans.entries.get(options.property_plan) is not entry:
                    raise ValueError('property_plan_expired')
                if entry.current and not await _run_in_cancellable_thread(entry.current):
                    raise ValueError('property_source_identity_changed')
                if entry.validate:await entry.validate(deadline)
            await validate()
            log_stamp=_stamp(options.log_path) if options.log_path else None
            if options.log_path:
                event=await _run_in_cancellable_thread(lambda:failure_from_log(options,entry.plan))
            elif options.failure_event is not None:
                event={**options.failure_event,'selection_basis':'supplied_failure_event'}
            else:
                event=dict(time_ps=options.failure_time_ps,selection_basis='caller_supplied_time')
            validate_failure(event,entry.plan)
            wave_stamp=_stamp(options.wave_path)
            def work():
                cancellation.check_cancelled()
                if time.monotonic()>=deadline:raise TimeoutError('property_timeout')
                return check_property(_get_parser(options.wave_path),entry.plan,options,event,deadline=deadline)
            result=await _run_in_wave_request(options.wave_path,work)
            await validate()
            if _stamp(options.wave_path)!=wave_stamp:
                raise ValueError('property_wave_identity_changed')
            if options.log_path and _stamp(options.log_path)!=log_stamp:
                raise ValueError('property_log_identity_changed')
            return schemas.PropertyCheckResult.model_validate(result)
    except PropertyReadIncomplete as exc:
        return blocked(str(exc),gaps=exc.gap_codes)
    except UnsupportedPlan as exc:
        return blocked(str(exc),'unsupported')
    except EvaluationLimit as exc:
        return blocked(str(exc))
    except TimeoutError:
        return blocked('property_timeout')
    except ValidationError:
        return blocked('property_check_arguments_invalid')
    except KeyError:
        return blocked('property_signal_unavailable')
    except FstError:
        raise
    except (OSError,ValueError,RuntimeError) as exc:
        code=str(exc)
        if len(code)>100 or not code or any(not(c.islower() or c.isdigit() or c=='_') for c in code):
            code='property_input_or_wave_unavailable'
        return blocked(code)


async def _dispatch(name: str, args: dict):
    if any(key.startswith("_") for key in args):
        return schemas.ToolErrorResult(error="Reserved internal argument.", error_code="invalid_design_context_arguments")
    from src.archive_connectivity import ArchivedContext, ArchiveError, TOOLS, validate
    if name in TOOLS:
        try:
            validate(args)
            if name in {"explain_signal_driver", "find_signal_loads"}:
                from src.driver_consistency import validate_observation
                validate_observation(args, _resolve_time)
            if name == "find_signal_loads":
                depth = args.get("max_depth", 1)
                limit = args.get("target_limit", 256)
                if depth != "all" and (type(depth) is not int or depth < 1):
                    raise ValueError("max_depth requires a positive integer or all")
                if type(limit) is not int or not 1 <= limit <= 256:
                    raise ValueError("target_limit must be between 1 and 256")
                if "change_window" in args:
                    from src.load_changes import resolve_window
                    if not args.get("wave_path"):
                        raise ValueError("change_window requires wave_path")
                    resolve_window(args["change_window"], _resolve_time)
            if args.get("source_graph_path"):
                from src.native_query import RequestBudget
                limit = RequestBudget(args.get("timeout_sec", 30))
                with anyio.fail_after(limit.remaining()):
                    archive = await _run_in_cancellable_thread(lambda: ArchivedContext.open(args))
                    return await _dispatch_inner(name, {**args, "_archive": archive, **archive.context})
            if args.get("rebuild_source_graph") and "design_handle" not in args:
                args = {**args, "backend_preference": "source"}
        except ArchiveError as exc:
            return schemas.ToolErrorResult(error=str(exc), error_code=exc.code)
    if name == "explain_property":
        return await _handle_explain_property(args)
    if name == 'verify_window' and args.get('mode')=='property':
        return await _handle_property_check(args)
    if name == 'verify_window':
        from src.property_check import PropertyCheckOptions
        if (set(args)&(set(PropertyCheckOptions.model_fields)-{'mode','wave_path'})):
            return schemas.ToolErrorResult(error='Property plan options require mode=property.',
                                           error_code='property_options_require_property_mode')
    if name == "get_diagnostic_snapshot":
        return await _dispatch_inner(name, args)
    from src.native_query import NATIVE_TOOLS
    hierarchy_tools = {"get_tb_subtree", "find_tb_instance", "lookup_tb_files", "get_tb_file_detail",
                       "get_tb_class_hierarchy", "dump_tb_section"}
    if "design_handle" in args:
        if name not in NATIVE_TOOLS:
            return schemas.ToolErrorResult(error="This tool does not accept design_handle.", error_code="design_handle_tool_unsupported")
        if "retry_npi" in args or ("handle" in args and name not in {
            "get_tb_subtree", "find_tb_instance", "lookup_tb_files", "get_tb_file_detail",
            "get_tb_class_hierarchy", "dump_tb_section"}):
            return schemas.ToolErrorResult(error="Conflicting identity modes.", error_code="design_context_arguments_mismatch")
        return await _dispatch_design_query(name, args)
    if name in NATIVE_TOOLS and (
        ("handle" in args and name not in hierarchy_tools)
        or ("compile_context" in args and name not in {"explain_signal_driver", "trace_x_source"})
        or ("retry_npi" in args and ("handle" in args or "compile_context" in args))
    ):
        return schemas.ToolErrorResult(error="Conflicting or unsupported identity inputs.", error_code="invalid_native_query_arguments")
    if (name in NATIVE_TOOLS and not any(key in args for key in ("handle", "compile_context"))
            and (args.get("compile_log") or args.get("kdb_path"))):
        from src.native_dispatch import dispatch_native_query
        return await dispatch_native_query(sys.modules[__name__], name, args)
    return await _dispatch_inner(name, args)


async def _dispatch_inner(name: str, args: dict):
    fst_paths = [args[key] for key in ("wave_path", "wave_path_a", "wave_path_b")
                 if isinstance(args.get(key), str) and args[key].lower().endswith(".fst")]
    if fst_paths and name not in FST_SUPPORTED_TOOLS:
        return schemas.FstCapabilityErrorResult(
            error="This FST analysis has not been validated; see supported_tools.",
            supported_tools=list(FST_SUPPORTED_TOOLS),
            suggested_call={"tool": "get_waveform_summary", "arguments": {"wave_path": fst_paths[0]}},
        )
    # An exact action is independent of the mutable most-recent session gate.
    bound = None
    hierarchy_recovery = None
    if name == "explain_signal_driver" and args.get("compile_context") is not None:
        raw_context = args["compile_context"]
        if not _same_realpath(args["compile_log"], raw_context.get("compile_log")):
            raise ValueError("compile_context does not match compile_log")
        if args.get("top_hint") is not None and raw_context.get("top_hint") not in (None, args["top_hint"]):
            raise ValueError("compile_context does not match top_hint")
        if args.get("simulator") not in (None, "auto") and raw_context.get("simulator", "auto") not in ("auto", args["simulator"]):
            raise ValueError("compile_context does not match simulator")
        if args.get("top_hint") and not raw_context.get("top_hint"):
            raw_context = {**raw_context, "top_hint": args["top_hint"]}
        if args.get("simulator") not in (None, "auto") and raw_context.get("simulator", "auto") == "auto":
            raw_context = {**raw_context, "simulator": args["simulator"]}
        bound, reason, hierarchy_recovery = await _resolve_explicit_driver_context(raw_context)
        if bound is None:
            return schemas.PrerequisiteBlockResult.model_validate({
                "ok": False, "error_code": reason, "missing_step": "prepare_design_context",
                "required_before": name, "reason": reason + "; historical identity was not recovered. A new preparation describes current inputs only; retain the old action tokens.",
                "hierarchy_recovery": hierarchy_recovery,
                "suggested_call": {"tool": "prepare_design_context", "arguments": {
                    k: v for k, v in args["compile_context"].items()
                    if k in {"compile_log", "simulator", "supplementary_compile_logs", "top_hint"}}},
            })
        if not _same_realpath(args["compile_log"], bound.context["compile_log"]):
            raise ValueError("compile_context does not match compile_log")
        if args.get("top_hint") not in (None, bound.context.get("top_hint")):
            raise ValueError("compile_context does not match top_hint")
        if isinstance(bound, _DesignRecoveryReference):
            resolved = {key: value for key, value in args.items() if key != "compile_context"}
            resolved.update(design_handle=bound.design_handle, simulator=bound.context["simulator"],
                            top_hint=bound.context.get("top_hint"))
            result = await _dispatch_design_query(name, resolved)
            if isinstance(result, schemas.ToolErrorResult):
                hierarchy_recovery = {**hierarchy_recovery, "status": "blocked",
                                      "blocker": result.error_code or "design_query_failed"}
            if hasattr(result, "hierarchy_recovery"):
                result.hierarchy_recovery = schemas.HierarchyRecoveryReceipt.model_validate(hierarchy_recovery)
            return result
        args = {**args, "_bound_context": bound, "simulator": bound.context["simulator"],
                "top_hint": bound.context.get("top_hint")}
    has_design = bound is not None or any(args.get(key) is not None for key in ("_archive", "_prepared_design", "_native_query"))
    block = None if has_design else _check_prerequisites(name, args)
    if block is not None:
        return schemas.PrerequisiteBlockResult.model_validate(block)

    if name == "prepare_design_context":
        return await _handle_prepare_design_context(args)

    elif name == "get_sim_paths":
        result = discover_sim_paths(
            args["verif_root"],
            args.get("case_name"),
            sim_log=args.get("sim_log"),
            wave_file=args.get("wave_file"),
            compile_log=args.get("compile_log"),
        )
        _update_session_state(name, args, result)
        validated = schemas.SimPathsResult.model_validate(result)
        if validated.sim_logs and validated.simulator:
            validated.suggested_calls = [
                _build_suggested_call("parse_sim_log", sim_paths=validated)
            ]
        _result_cache["get_sim_paths"] = validated
        _result_provenance["get_sim_paths"] = _build_result_provenance(
            name, args, validated
        )
        _property_runs.note("simulation", validated)
        return validated

    elif name == "get_formal_paths":
        result = discover_formal_paths(
            args["formal_root"],
            formal_tool=args.get("formal_tool", "auto"),
            project_dir=args.get("project_dir"),
            formal_log=args.get("formal_log"),
            wave_file=args.get("wave_file"),
        )
        validated = schemas.FormalPathsResult.model_validate(result)
        _cache_formal_discovery(validated)
        _property_runs.note("formal", validated)
        return validated

    elif name == "parse_sim_log":
        return _handle_parse_sim_log(args)

    elif name == "diff_sim_failure_results":
        simulator = _resolve_session_simulator(args)
        base_events, base_meta = _resolve_base_events_for_diff(args, simulator)
        new_events, new_meta = _resolve_new_events_for_diff(args, simulator)
        result = diff_failure_events(base_events, new_events)
        result.update(
            {
                "base_log_file": base_meta.get("log_file"),
                "new_log_file": new_meta.get("log_file"),
                "base_snapshot_id": base_meta.get("snapshot_id"),
                "new_snapshot_id": new_meta.get("snapshot_id"),
                "diff_source": _diff_source(base_meta, new_meta),
            }
        )
        return schemas.DiffResult.model_validate(result)

    elif name == "get_error_context":
        result = get_error_context(
            args["log_path"],
            line=args["line"],
            before=args.get("before", DEFAULT_LOG_CONTEXT_BEFORE),
            after=args.get("after", DEFAULT_LOG_CONTEXT_AFTER),
        )
        return schemas.ErrorContextResult.model_validate(result)

    elif name == "search_signals":
        wave_path = args["wave_path"]
        keyword = args["keyword"]
        max_r = args.get("max_results", 50)

        def _work():
            ext = wave_path.lower().rsplit(".", 1)[-1]
            if ext == "fsdb":
                signature = _get_wave_signature(wave_path)
                cached = _fsdb_index_cache.get(wave_path)
                if cached is None or cached[0] != signature:
                    if cached is not None:
                        _fsdb_index_cache.pop(wave_path, None)
                        _dispose_cached_object(cached[1])
                    _fsdb_index_cache[wave_path] = (
                        signature,
                        FSDBSignalIndex(wave_path),
                    )
                    _evict_fsdb_index_cache_locked(wave_path)
                else:
                    _lru_touch(_fsdb_index_cache, wave_path)
                index = _fsdb_index_cache[wave_path][1]

                def _search_one(kw: str) -> dict:
                    return index.search(kw, max_r)
            elif ext in {"vcd", "fst"}:
                parser = _get_parser(wave_path)

                def _search_one(kw: str) -> dict:
                    return parser.search_signals(kw, max_r)
            else:
                raise ValueError(f"Unsupported format: .{ext}")
            # Batch mode: a list keyword runs each lookup against the same parser/
            # index and returns one entry per keyword, collapsing the consecutive
            # keyword-groping round trips telemetry surfaced into a single call.
            if isinstance(keyword, list):
                if not keyword:
                    raise ValueError("keyword list must not be empty")
                if len(keyword) > SIGNAL_SEARCH_MAX_KEYWORDS:
                    raise ValueError(
                        f"keyword list has {len(keyword)} entries; "
                        f"max {SIGNAL_SEARCH_MAX_KEYWORDS} per call"
                    )
                entries = [
                    annotate_signal_search_result(_search_one(str(kw)), wave_format=ext)
                    for kw in keyword
                ]
                return schemas.SearchSignalsBatchResult.model_validate(
                    {
                        "batch": entries,
                        "hint": "One entry per keyword, in input order. "
                        + ((entries[0].get("hint") or "") + " " if ext == "vcd" else "")
                        + _SIGNAL_READBACK_HINT,
                    }
                )
            result = annotate_signal_search_result(_search_one(keyword), wave_format=ext)
            result["hint"] = " ".join(
                part for part in (result.get("hint"), _SIGNAL_READBACK_HINT) if part
            )
            return schemas.SearchSignalsResult.model_validate(result)

        return await _run_in_wave_request(wave_path, _work)

    elif name == "get_signal_at_time":

        def _work():
            parser = _get_parser(args["wave_path"])
            parser, selected = prepare_selections(parser, {"signal_path": args["signal_path"]})
            raw_path = selected["signal_path"]
            # FST already resolves exact declarations / unique range aliases.
            # A capped search cannot prove that an ambiguous name is unique.
            resolved_path = raw_path if getattr(parser, "_exact_names", False) else _resolve_signal_path(parser, raw_path)
            try:
                result = parser.get_value_at_time(
                    resolved_path, _resolve_time(args["time_ps"])
                )
            except KeyError as exc:
                suggestions = _suggest_signal_paths(parser, raw_path)
                if suggestions:
                    raise KeyError(
                        f"{exc} did_you_mean: {', '.join(suggestions)}"
                    ) from exc
                raise
            if resolved_path != raw_path:
                result["resolved_from"] = raw_path
            return schemas.SignalAtTimeResult.model_validate(attach_selections(result, parser))

        return await _run_in_wave_request(args["wave_path"], _work)

    elif name == "get_signal_transitions":

        def _work():
            max_transitions = args.get("max_transitions", TRANSITIONS_MAX_RETURNED)
            if type(max_transitions) is not int or max_transitions < 1:
                raise ValueError("max_transitions must be a positive integer")
            parser, selected = prepare_selections(_get_parser(args["wave_path"]), {"signal_path": args["signal_path"]})
            start = _resolve_time(args.get("start_time_ps", 0))
            end = _resolve_time(args.get("end_time_ps", -1), allow_sentinel=True)
            # Selection/expression adapters forward unknown attributes. Check
            # the actual parser class so this path cannot bypass projection or
            # expression evaluation via their underlying FSDB method.
            if isinstance(parser, FSDBParser):
                result = parser.get_transitions_capped(
                    selected["signal_path"], start, end, max_transitions=max_transitions)
            else:
                result = parser.get_transitions(selected["signal_path"], start, end)
            return _prepare_signal_transitions_result(attach_selections(result, parser), max_transitions)

        return await _run_in_wave_request(args["wave_path"], _work)

    elif name == "get_signals_around_time":

        def _work():
            parser = _get_parser(args["wave_path"])
            center_ps = _resolve_time(args["center_time_ps"])
            window_ps = int(args.get("window_ps", DEFAULT_WAVE_WINDOW_PS))
            return_mode = args.get("return_mode", "full")
            if return_mode not in ("full", "values_only"):
                raise ValueError(
                    f"unknown return_mode {return_mode!r}; expected 'full' or 'values_only'"
                )
            parser, selected = prepare_selections(parser, {"signal_paths": args.get("signal_paths") or []})
            raw_paths = selected["signal_paths"]
            signal_paths, aliases = ((raw_paths, {}) if getattr(parser, "_exact_names", False)
                                     else _resolve_signal_list(parser, raw_paths))
            _validate_signals_around_time_args(
                parser, center_ps, window_ps, signal_paths
            )
            result = parser.get_signals_around_time(
                signal_paths,
                center_ps,
                window_ps,
                args.get("extra_transitions", DEFAULT_EXTRA_TRANSITIONS),
            )
            # Flag any value_at_center that is a sub-cycle transient (combinational
            # glitch at the clock edge) so a point sample is not misread as the settled
            # protocol value (e.g. an interconnect mux glitching to idle at each edge).
            # Must run BEFORE values_only stripping: it needs the window transitions
            # to detect the dip-and-return signature.
            if getattr(parser, "_infer_center_transients", True):
                annotate_center_transients(result)
            if return_mode == "values_only":
                _strip_signals_to_values_only(result)
            result["resolved_aliases"] = aliases
            signals = result.get("signals") or {}
            suggestions: dict[str, list[str]] = {}
            for raw_path, resolved_path in zip(raw_paths, signal_paths):
                entry = signals.get(resolved_path)
                if isinstance(entry, dict) and entry.get("error"):
                    hits = _suggest_signal_paths(parser, raw_path)
                    if hits:
                        suggestions[raw_path] = hits
            result["signal_suggestions"] = suggestions
            return schemas.SignalsAroundTimeResult.model_validate(attach_selections(result, parser))

        return await _run_in_wave_request(args["wave_path"], _work)

    elif name == "get_signals_by_cycle":

        def _work():
            start_time_ps = (
                _resolve_time(args["start_time_ps"])
                if "start_time_ps" in args
                else None
            )
            end_time_ps = (
                _resolve_time(args["end_time_ps"]) if "end_time_ps" in args else None
            )
            # One start axis; an explicit count may cap the requested time window.
            if start_time_ps is not None and "start_cycle" in args:
                raise ValueError(
                    "start_time_ps and start_cycle are mutually exclusive; pass one"
                )
            if (
                start_time_ps is not None
                and end_time_ps is not None
                and end_time_ps < start_time_ps
            ):
                raise ValueError("end_time_ps must be >= start_time_ps")
            parser = _get_parser(args["wave_path"])
            parser, selected = prepare_selections(parser, {"signal_paths": args["signal_paths"], "clock_path": args["clock_path"]})
            raw_paths = selected["signal_paths"]
            signal_paths, aliases = _resolve_signal_list(parser, raw_paths)
            if end_time_ps is not None:
                # Count derived from the time window; the function applies the cap via
                # max_cycles since the count is unknown until clock edges resolve.
                result = get_signals_by_cycle(
                    parser=parser,
                    clock_path=selected["clock_path"],
                    signal_paths=signal_paths,
                    edge=args.get("edge", "posedge"),
                    start_cycle=args.get("start_cycle", 0),
                    sample_offset_ps=args.get("sample_offset_ps"),
                    sample_phase=args.get("sample_phase", "after"),
                    cycle_index_origin=args.get("cycle_index_origin", "global"),
                    start_time_ps=start_time_ps,
                    end_time_ps=end_time_ps,
                    max_cycles=min(args.get("num_cycles", MAX_CYCLES_PER_QUERY), MAX_CYCLES_PER_QUERY),
                )
            else:
                requested_num_cycles = args.get("num_cycles", 16)
                effective_num_cycles = min(requested_num_cycles, MAX_CYCLES_PER_QUERY)
                result = get_signals_by_cycle(
                    parser=parser,
                    clock_path=selected["clock_path"],
                    signal_paths=signal_paths,
                    edge=args.get("edge", "posedge"),
                    start_cycle=args.get("start_cycle", 0),
                    num_cycles=effective_num_cycles,
                    sample_offset_ps=args.get("sample_offset_ps"),
                    sample_phase=args.get("sample_phase", "after"),
                    cycle_index_origin=args.get("cycle_index_origin", "global"),
                    requested_num_cycles=requested_num_cycles,
                    capped=requested_num_cycles > MAX_CYCLES_PER_QUERY,
                    start_time_ps=start_time_ps,
                )
            result["resolved_aliases"] = aliases
            result["signal_suggestions"] = {
                path: hits
                for path in result.get("signal_errors", {})
                for hits in [_suggest_signal_paths(parser, path)]
                if hits
            }
            return schemas.GetSignalsByCycleResult.model_validate(attach_selections(result, parser))

        return await _run_in_wave_request(args["wave_path"], _work)

    elif name == "get_waveform_summary":

        def _work():
            result = _get_parser(args["wave_path"]).get_summary()
            return schemas.WaveformSummaryResult.model_validate(result)

        return await _run_in_wave_request(args["wave_path"], _work)

    elif name == "build_tb_hierarchy":
        simulator = _resolve_session_simulator(args)
        compile_log = args["compile_log"]
        supplementary_compile_logs = _validated_supplementary_compile_logs(args)
        compile_logs_identity = log_identity({"compile_log":compile_log,
                                              "supplementary_compile_logs":supplementary_compile_logs})
        hierarchy_config = get_hierarchy_execution_config()
        if not hierarchy_config.valid:
            return _blocked_hierarchy_result(
                code=hierarchy_config.error_code or "hierarchy_config_invalid",
                stage="execution_config",
            )
        hierarchy_started = time.perf_counter()
        timeout_sec = hierarchy_config.timeout_sec
        try:
            if timeout_sec:
                with anyio.fail_after(timeout_sec):
                    compile_result, context_simulator = (
                        await _run_in_cancellable_thread(
                            lambda: _parse_merged_compile_context(
                                compile_log=compile_log,
                                simulator=simulator,
                                supplementary_compile_logs=(
                                    supplementary_compile_logs
                                ),
                            )
                        )
                    )
            else:
                compile_result, context_simulator = (
                    await _run_in_cancellable_thread(
                        lambda: _parse_merged_compile_context(
                            compile_log=compile_log,
                            simulator=simulator,
                            supplementary_compile_logs=(
                                supplementary_compile_logs
                            ),
                        )
                    )
                )
        except TimeoutError:
            return _blocked_hierarchy_result(
                code="hierarchy_timeout",
                stage="compile_log_parse",
                metrics={
                    "timeout_ms": round(timeout_sec * 1000.0, 3),
                    "total_wall_ms": round(
                        (time.perf_counter() - hierarchy_started) * 1000.0, 3
                    ),
                },
            )
        except MemoryError:
            return _blocked_hierarchy_result(
                code="hierarchy_memory_exhausted",
                stage="compile_log_parse",
                metrics={
                    "total_wall_ms": round(
                        (time.perf_counter() - hierarchy_started) * 1000.0, 3
                    ),
                },
            )
        parse_wall_ms = (time.perf_counter() - hierarchy_started) * 1000.0
        hierarchy_snapshot_sha256 = compute_snapshot_fingerprint(
            compile_log,
            context_simulator,
            supplementary_compile_logs=supplementary_compile_logs,
        )
        _cache_compile_context(
            compile_log=compile_log,
            simulator=context_simulator,
            supplementary_compile_logs=supplementary_compile_logs,
            snapshot_sha256=hierarchy_snapshot_sha256,
            compile_result=compile_result,
        )
        handle = compute_handle(
            compile_log,
            context_simulator,
            supplementary_compile_logs=supplementary_compile_logs,
        )
        resolved_args = {
            **args,
            "simulator": context_simulator,
            "supplementary_compile_logs": supplementary_compile_logs,
            "_hierarchy_handle": handle,
            "_hierarchy_snapshot_sha256": hierarchy_snapshot_sha256,
        }

        source_index_config = get_compile_source_index_config()
        source_index_key, source_index_paths = compile_source_index_key(
            compile_snapshot_sha256=hierarchy_snapshot_sha256,
            compile_result=compile_result,
        )

        def _build_full_hierarchy_work(source_index=None, disposition=None):
            result = build_hierarchy(
                compile_result,
                compile_log_path=compile_log,
                apply_source_overlay=False,
                source_index=source_index,
                source_index_disposition=disposition,
            )
            result.setdefault("build_metrics", {})["parse_wall_ms"] = round(
                parse_wall_ms, 3
            )
            return result

        async def _build_full_hierarchy_async():
            preflight, within_limit = await _run_in_cancellable_thread(
                lambda: _hierarchy_source_preflight(
                    compile_result,
                    max_source_bytes=hierarchy_config.max_source_bytes,
                )
            )
            if not within_limit:
                return None, preflight
            lease = None
            disposition = (
                source_index_config.error_code
                or ("disabled" if not source_index_config.enabled else None)
            )
            if source_index_config.valid and source_index_config.enabled:
                lease = await _compile_source_index_runtime.acquire(
                    key=source_index_key,
                    paths=source_index_paths,
                    max_bytes=source_index_config.max_bytes,
                    max_files=source_index_config.max_files,
                )
                assert lease is not None
            try:
                result = await _run_in_cancellable_thread(
                    lambda: _build_full_hierarchy_work(
                        lease.index if lease is not None else None,
                        lease.disposition if lease is not None else disposition,
                    )
                )
                return result, preflight
            finally:
                if lease is not None:
                    await lease.release()

        if timeout_sec:
            remaining_sec = timeout_sec - (time.perf_counter() - hierarchy_started)
            if remaining_sec <= 0:
                return _blocked_hierarchy_result(
                    code="hierarchy_timeout",
                    stage="compile_log_parse",
                    metrics={
                        "parse_wall_ms": round(parse_wall_ms, 3),
                        "timeout_ms": round(timeout_sec * 1000.0, 3),
                    },
                    project={"simulator": context_simulator},
                )
            try:
                with anyio.fail_after(remaining_sec):
                    full_result, preflight = await _build_full_hierarchy_async()
            except TimeoutError:
                return _blocked_hierarchy_result(
                    code="hierarchy_timeout",
                    stage="source_scan",
                    metrics={
                        "parse_wall_ms": round(parse_wall_ms, 3),
                        "timeout_ms": round(timeout_sec * 1000.0, 3),
                        "total_wall_ms": round(
                            (time.perf_counter() - hierarchy_started) * 1000.0,
                            3,
                        ),
                    },
                    project={"simulator": context_simulator},
                )
            except MemoryError:
                return _blocked_hierarchy_result(
                    code="hierarchy_memory_exhausted",
                    stage="source_scan",
                    metrics={
                        "parse_wall_ms": round(parse_wall_ms, 3),
                        "total_wall_ms": round(
                            (time.perf_counter() - hierarchy_started) * 1000.0,
                            3,
                        ),
                    },
                    project={"simulator": context_simulator},
                )
        else:
            try:
                full_result, preflight = await _build_full_hierarchy_async()
            except MemoryError:
                return _blocked_hierarchy_result(
                    code="hierarchy_memory_exhausted",
                    stage="source_scan",
                    metrics={
                        "parse_wall_ms": round(parse_wall_ms, 3),
                        "total_wall_ms": round(
                            (time.perf_counter() - hierarchy_started) * 1000.0,
                            3,
                        ),
                    },
                    project={"simulator": context_simulator},
                )
        if full_result is None:
            return _blocked_hierarchy_result(
                code="hierarchy_source_byte_limit_exceeded",
                stage="source_preflight",
                metrics={
                    **preflight,
                    "parse_wall_ms": round(parse_wall_ms, 3),
                    "total_wall_ms": round(
                        (time.perf_counter() - hierarchy_started) * 1000.0, 3
                    ),
                },
                project={"simulator": context_simulator},
            )
        # Preserve the existing local-NPI execution model: only the lock-free
        # parse/source scan moved to a cancellable worker thread.
        apply_npi_source_overlay(full_result, compile_log)
        evidence = compile_result.get("compile_evidence")
        evidence = evidence if isinstance(evidence, dict) else {}
        source_logs = evidence.get("source_logs")
        phase_roles = (
            [
                str(item.get("role") or "unknown")
                for item in source_logs
                if isinstance(item, dict)
            ]
            if isinstance(source_logs, list)
            else ["single_log"]
        )
        merge_conflicts = evidence.get("merge_conflicts")
        full_result["project"]["compile_context"] = {
            "status": str(
                evidence.get("merge_status")
                or ("single_log" if not supplementary_compile_logs else "incomplete")
            ),
            "log_count": 1 + len(supplementary_compile_logs),
            "supplementary_log_count": len(supplementary_compile_logs),
            "phase_roles": phase_roles,
            "conflicts": (
                [str(item) for item in merge_conflicts]
                if isinstance(merge_conflicts, list)
                else []
            ),
        }
        full_result["_hierarchy_snapshot_sha256"] = hierarchy_snapshot_sha256
        if compile_logs_identity != log_identity({"compile_log":compile_log,
                                                  "supplementary_compile_logs":supplementary_compile_logs}):
            return _blocked_hierarchy_result(code="compile_context_changed", stage="compile_log_parse")
        full_result["_compile_log_identity_sha256"] = compile_logs_identity
        _update_session_state(name, resolved_args, full_result)
        scan_call = None
        if _get_compatible_scan_cache(compile_log, context_simulator) is None:
            scan_call = _build_scan_required_next_call(
                compile_log, context_simulator
            )
        suggested = None
        if scan_call is not None:
            suggested = {
                **scan_call,
                "reason": (
                    "scan_structural_risks independently parses the same compile_log "
                    "to detect structural risks (slice_overlap, multi_drive, etc.). "
                    "Results feed into recommend_failure_debug_next_steps."
                ),
            }

        # Legacy escape hatch: temporary migration safety net. Remove once
        # the slim payload is proven across real cases.
        if os.environ.get("TRACEWEAVE_LEGACY_HIERARCHY_PAYLOAD") == "1":
            legacy = dict(full_result)
            legacy.pop("_scan_results", None)
            legacy["required_next_call"] = scan_call
            legacy["suggested_next"] = suggested
            validated = schemas.BuildTbHierarchyResultLegacy.model_validate(legacy)
            _result_cache["build_tb_hierarchy"] = validated
            _result_provenance["build_tb_hierarchy"] = _build_result_provenance(
                name, resolved_args, validated
            )
            return validated

        # Slim path. Register full result against a content-addressed
        # handle so handle tools (phase 4) can resolve later. The slim
        # payload is what crosses the wire to the LLM.
        _handle_store.register(handle, full_result)
        slim = build_slim_payload(full_result, handle, kdb_hint=None)
        slim["required_next_call"] = scan_call
        slim["suggested_next"] = suggested
        validated = schemas.BuildTbHierarchyResult.model_validate(slim)
        _result_cache["build_tb_hierarchy"] = validated
        _result_provenance["build_tb_hierarchy"] = _build_result_provenance(
            name, resolved_args, validated
        )
        return validated

    elif name == "scan_structural_risks":
        analysis_mode, semantic_options = validate_semantic_options(args)
        continuation = args.get('semantic_continuation')
        if continuation is not None and (analysis_mode == 'fast' or not isinstance(continuation, str)
                or not re.fullmatch(r'[A-Za-z0-9_-]{32}', continuation)):
            raise ValueError('semantic_continuation requires auto/deep and a current 32-character token')
        simulator = _resolve_session_simulator(args)
        resolved_args = {**args, "simulator": simulator}
        top_hint = args.get("top_hint")
        if top_hint is not None and (not isinstance(top_hint, str) or not top_hint.strip() or "\x00" in top_hint):
            raise ValueError("top_hint must be nonempty")
        compile_result, context_simulator = await _run_in_cancellable_thread(
            lambda: _parse_merged_compile_context(
                compile_log=args["compile_log"],
                simulator=simulator,
                supplementary_compile_logs=[],
            )
        )
        if top_hint is not None and compile_result.get("top_modules") and top_hint not in compile_result["top_modules"]:
            raise ValueError("top_hint does not match compile evidence")
        compile_snapshot_sha256 = compute_snapshot_fingerprint(
            args["compile_log"],
            context_simulator,
        )
        _cache_compile_context(
            compile_log=args["compile_log"],
            simulator=context_simulator,
            supplementary_compile_logs=[],
            snapshot_sha256=compile_snapshot_sha256,
            compile_result=compile_result,
        )
        source_index_config = get_compile_source_index_config()
        source_index_key, source_index_paths = compile_source_index_key(
            compile_snapshot_sha256=compile_snapshot_sha256,
            compile_result=compile_result,
        )
        identity_lease = None
        if source_index_config.valid and source_index_config.enabled:
            identity_lease = await _compile_source_index_runtime.acquire(
                key=source_index_key, paths=source_index_paths,
                max_bytes=source_index_config.max_bytes,
                max_files=source_index_config.max_files, create_if_missing=False,
            )
        try:
            if os.environ.get("TRACEWEAVE_STRUCTURAL_SCAN_CACHE", "1") != "0" or analysis_mode == "deep":
                identity = await _run_in_cancellable_thread(
                    lambda: _design_identity_reader.capture(
                        args["compile_log"], compile_result,
                        **({"reader": identity_lease.index.read} if identity_lease else {}),
                    )
                )
            else:
                identity = DesignIdentity("disabled", (), (), ("cache_disabled",))
        except BaseException:
            if identity_lease is not None:
                await identity_lease.release()
            raise

        async def build_scan():
            nonlocal identity_lease
            # Transfer the active preload lease into the shared rule build.
            # Releasing after identity capture would clear its source bodies
            # when hierarchy has finished, forcing a second preload on a miss.
            lease, identity_lease = identity_lease, None
            source_index_disposition = (
                source_index_config.error_code
                or ("disabled" if not source_index_config.enabled else None)
            )
            if lease is None and source_index_config.valid and source_index_config.enabled:
                lease = await _compile_source_index_runtime.acquire(
                    key=source_index_key,
                    paths=source_index_paths,
                    max_bytes=source_index_config.max_bytes,
                    max_files=source_index_config.max_files,
                )
                assert lease is not None
            try:
                result = await _run_in_cancellable_thread(
                    lambda: scan_structural_risks(
                        compile_log=args["compile_log"],
                        simulator=simulator,
                        scan_scope=args.get("scan_scope", "scope1"),
                        categories=args.get("categories"),
                        compile_result=compile_result,
                        source_loader=(
                            lease.index.read_text if lease is not None else None
                        ),
                    )
                )
                result["scan_metrics"] = {
                    **(
                        lease.index.metrics_snapshot() if lease is not None else {}
                    ),
                    "compile_source_index_disposition": (
                        lease.disposition
                        if lease is not None
                        else source_index_disposition
                    ),
                }
            finally:
                if lease is not None:
                    await lease.release()
            return result

        try:
            result, cache_disposition = await _structural_scan_runtime.run(
                identity,
                {"scan_scope": args.get("scan_scope", "scope1"),
                 "categories": args.get("categories"), "simulator": simulator},
                build_scan,
            )
        finally:
            # Cache hits/coalesced callers never transfer their lease. Clear
            # ownership before yielding so a late shared build cannot take an
            # already released index after its original caller was cancelled.
            unused_lease, identity_lease = identity_lease, None
            if unused_lease is not None:
                await unused_lease.release()
        if cache_disposition == "hit_memory":
            result["scan_metrics"] = {
                "compile_source_index_disposition": "not_requested_result_cache_hit",
            }
        result.setdefault("scan_metrics", {}).update({
            "result_cache_disposition": cache_disposition,
            "rule_execution_count": int(cache_disposition not in {"hit_memory", "coalesced"}),
            **_structural_scan_runtime.metrics(),
        })
        result["analysis_mode"] = analysis_mode
        result["lexical_coverage_status"] = result.get("coverage_status", "complete")
        async def source_scan(missing, deadline, validate):
            semantic_config = get_source_graph_execution_config()
            async def source_guard():
                await validate()
                if get_source_graph_execution_config() != semantic_config:
                    raise ExecutionBindingChanged()
            async def source_identity_guard():
                await source_guard()
                if identity.complete and not await _run_in_cancellable_thread(identity.current):
                    from src.native_query import NativeInputChanged
                    raise NativeInputChanged("structural_source_identity_changed")
            # Auto probes only existing source artifacts. The semantic runtime
            # validates content before consuming a positive cache/IR candidate;
            # probing a miss needs only the request guards and a final content
            # check. Deep keeps full validation around preparation/build work.
            guard = source_identity_guard if analysis_mode == "deep" else source_guard
            await guard()
            query_request, query_runtime = await _structural_query_context(
                args["compile_log"], simulator, semantic_options["scope"], analysis_mode, semantic_config,
            )
            await guard()
            source_options = {**semantic_options, "categories": missing,
                              "timeout_sec": min(semantic_options["timeout_sec"], deadline-time.monotonic())}
            raw = await _semantic_scan_runtime.scan(
                identity=identity, mode=analysis_mode, options=source_options,
                compile_log=args["compile_log"], compile_result=compile_result,
                config=semantic_config, run_thread=_run_in_cancellable_thread,
                query_request=query_request, query_runtime=query_runtime,
                deadline=deadline, validate=guard, selected_top=args.get("top_hint"),
            )
            await source_identity_guard()
            observed = bool(raw.get("categories_checked") or raw.get("facts"))
            raw["artifact_identity"] = identity.digest if observed else None
            raw["selected_top"] = args.get("top_hint")
            raw["checked_scope"] = ((semantic_options["scope"] or args.get("top_hint"))
                                    if observed else None)
            return raw

        def metadata_guard():
            if compute_snapshot_fingerprint(args["compile_log"], context_simulator) != compile_snapshot_sha256:
                from src.native_query import NativeInputChanged
                raise NativeInputChanged("compile_metadata_changed")

        result["semantic"] = await _structural_native_runtime.scan(
            mode=analysis_mode, options=semantic_options, compile_log=args["compile_log"], simulator=simulator,
            source_scan=source_scan, run_thread=_run_in_cancellable_thread,
            top_hint=args.get("top_hint"), metadata_guard=metadata_guard,
            continuation=continuation,
        )
        if analysis_mode != "fast" and result["semantic"]["status"] != "complete":
            result.setdefault("coverage_warnings", []).append(
                "Requested semantic checks are incomplete; inspect semantic.category_coverage and semantic.gaps."
            )
        if analysis_mode == "deep" and result["semantic"]["status"] != "complete":
            if result["coverage_status"] != "zero_coverage":
                result["coverage_status"] = "degraded"
        validated = _enforce_output_budget(
            schemas.ScanStructuralRisksResult.model_validate(result),
            [
                _shrink_scan_structural_risks_stage1,
                _shrink_scan_structural_risks_stage2,
                _shrink_scan_structural_risks_terminal,
            ],
        )
        _invalidate_downstream("scan_structural_risks")
        _result_cache["scan_structural_risks"] = validated
        _result_provenance["scan_structural_risks"] = _build_result_provenance(
            name, resolved_args, validated
        )
        return validated

    elif name == "analyze_failures":
        simulator = _resolve_session_simulator(args)
        request_context = _build_recommend_request_context(args)
        def analyze():
            return WaveformAnalyzer(
                log_path=args["log_path"],
                parser=_get_parser(args["wave_path"]),
                simulator=simulator,
                native_time_unit=args.get("native_time_unit"),
            ).analyze(
                signal_paths=args["signal_paths"],
                group_index=args.get("group_index", 0),
                window_ps=args.get("window_ps", DEFAULT_WAVE_WINDOW_PS),
                extra_transitions=args.get("extra_transitions", DEFAULT_EXTRA_TRANSITIONS),
            )
        result = await _run_in_wave_request(args["wave_path"], analyze)
        if _get_compatible_recommend_scan_cache(request_context) is None:
            original_guide = result.get("analysis_guide", {})
            result["analysis_guide"] = {
                "step0": (
                    "scan_structural_risks has not been run, so this analysis does not include structural risk correlation."
                    if STRUCTURAL_SCAN_IN_WORKFLOW else
                    "Structural scanning is skipped in the default workflow by "
                    "TRACEWEAVE_STRUCTURAL_SCAN_IN_WORKFLOW=0; structural risks remain unchecked."
                ),
                **original_guide,
            }
        return _enforce_output_budget(
            schemas.AnalyzeFailuresResult.model_validate(result),
            [
                _shrink_analyze_failures_stage1,
                _shrink_analyze_failures_stage2,
                _shrink_analyze_failures_terminal,
            ],
        )

    elif name == "analyze_failure_event":
        simulator = _resolve_session_simulator(args)
        source, backend_status = await _failure_source_context(args, args["failure_event"])
        def analyze():
            return WaveformAnalyzer(
                log_path=args["log_path"],
                parser=_get_parser(args["wave_path"]),
                simulator=simulator,
                native_time_unit=args.get("native_time_unit"),
            ).analyze_failure_event(
                failure_event=args["failure_event"],
                wave_path=args["wave_path"],
                compile_log=args.get("compile_log"),
                top_hint=args.get("top_hint"),
                **source,
            )
        result = await _run_in_wave_request(args["wave_path"], analyze)
        if backend_status is not None:
            result["backend_status"] = backend_status
        return schemas.AnalyzeFailureEventResult.model_validate(result)

    elif name == "recommend_failure_debug_next_steps":
        simulator = _resolve_session_simulator(args)
        resolved_args = {**args, "simulator": simulator}
        request_context = _build_recommend_request_context(args)
        scan_cache = _get_compatible_recommend_scan_cache(request_context)
        parse_cache = _get_compatible_recommend_parse_cache(request_context)
        sweep_cache = _get_compatible_recommend_sweep_cache(request_context)
        from src.analyzer import select_primary_failure, _build_runtime_protocol_coverage
        observation = None
        if args.get("_native_query") is not None or args.get("_failure_events_observation") is not None:
            observation = await _run_in_cancellable_thread(lambda: observe_failure_events(
                args["log_path"], simulator, args.get("native_time_unit"),
                previous=args.get("_failure_events_observation")))
            events = observation.events
        else:
            events = await _run_in_cancellable_thread(lambda: SimLogParser(
                args["log_path"], simulator, args.get("native_time_unit")).parse_failure_events())
        from src.native_query import NativeFallback
        try:
            source, backend_status = await _failure_source_context(args, select_primary_failure(events))
        except NativeFallback as fallback:
            fallback.failure_events_observation = observation
            raise
        def analyze():
            return WaveformAnalyzer(
                log_path=args["log_path"],
                parser=_get_parser(args["wave_path"]),
                simulator=simulator,
                native_time_unit=args.get("native_time_unit"),
            ).recommend_debug_next_steps(
                wave_path=args["wave_path"],
                compile_log=args.get("compile_log"),
                top_hint=args.get("top_hint"),
                structural_risks=[risk.model_dump() for risk in scan_cache.risks]
                if scan_cache is not None
                else None,
                problem_hints=parse_cache.problem_hints.model_dump()
                if parse_cache and parse_cache.problem_hints
                else None,
                handshake_sweep=sweep_cache.model_dump()
                if sweep_cache is not None
                else None,
                failure_events=events,
                **source,
            )
        result = await _run_in_wave_request(args["wave_path"], analyze)
        if backend_status is not None:
            result["backend_status"] = backend_status
        has_failure_context = False
        if parse_cache is not None:
            has_failure_context = parse_cache.runtime_total_errors > 0
        elif (
            result.get("primary_failure_target") is not None
            and result.get("suspected_failure_class") != "no_failure_detected"
        ):
            has_failure_context = True
        # Sweep evidence is advisory. Preserve its coverage independently from
        # required source/structural prerequisites and the chosen debug path.
        result["runtime_protocol_coverage"] = _build_runtime_protocol_coverage(
            sweep_cache.model_dump() if sweep_cache is not None else None,
            wave_path=args["wave_path"],
        )
        missing_scan = STRUCTURAL_SCAN_IN_WORKFLOW and scan_cache is None and has_failure_context
        if not STRUCTURAL_SCAN_IN_WORKFLOW and scan_cache is None:
            result.setdefault("why", []).append(
                "Structural scanning is skipped in the default workflow by "
                "TRACEWEAVE_STRUCTURAL_SCAN_IN_WORKFLOW=0; structural risks remain unchecked."
            )
        from src.log_parser import _protocol_symptom_hint
        protocol_symptom = (_recommend_has_protocol_symptom(parse_cache)
                            or _protocol_symptom_hint(events) is not None)
        sweep_needs_attention = _sweep_coverage_incomplete(sweep_cache) and (
            sweep_cache is not None or (has_failure_context and protocol_symptom)
        )
        sweep_calls = (
            _build_sweep_suggested_calls(args["wave_path"], sweep_cache)
            if sweep_needs_attention
            else []
        )
        if sweep_calls:
            result.setdefault("suggested_next_actions", []).extend(sweep_calls)
        elif sweep_needs_attention:
            result.setdefault("why", []).append(_describe_non_actionable_sweep(sweep_cache))
        if missing_scan:
            result["workflow_incomplete"] = True
            result["degraded_reason"] = "missing_structural_scan"
            result["required_next_call"] = _build_scan_required_next_call(
                request_context.get("compile_log"),
                request_context.get("simulator"),
            )
            result["missing_inputs"] = []
        else:
            result["workflow_incomplete"] = False
            result["degraded_reason"] = None
            result["required_next_call"] = None
        validated = schemas.RecommendNextStepsResult.model_validate(result)
        if args.get("_prepared_design") is None and args.get("_native_query") is None:
            _result_cache["recommend_failure_debug_next_steps"] = validated
            _result_provenance["recommend_failure_debug_next_steps"] = (
                _build_result_provenance(name, resolved_args, validated)
            )
        return validated

    elif name == "get_diagnostic_snapshot":
        return _handle_diagnostic_snapshot(args)

    elif name == "explain_signal_driver":
        if 'state_observation' in args:
            from src.state_observation import resolve_request
            args = {**args, '_state_observation': resolve_request(args['state_observation'], _resolve_time)}
        if 'check_at_time_ps' in args:
            args = {**args, '_driver_check_time_ps': _resolve_time(args['check_at_time_ps'])}
        elif 'check_sample_phase' in args:
            raise ValueError('check_sample_phase requires check_at_time_ps')
        args = {"wave_path": None, **args}
        simulator = _resolve_session_simulator(args)
        root_binding = await _bind_wave_design_root(args, simulator)
        original_path = args["signal_path"]
        if root_binding:
            args = {**args, "signal_path": root_binding.to_design(original_path),
                    '_wave_design_binding': root_binding}
        result, backend_status = await _route_public_connectivity(
            operation="driver",
            args=args,
            simulator=simulator,
        )
        result["backend_status"] = backend_status
        if hierarchy_recovery is not None:
            result["hierarchy_recovery"] = hierarchy_recovery
        if args.get('include_dependencies') and 'dependency_context' not in result:
            from src.driver_dependencies import unavailable
            result['dependency_context'] = unavailable(result.get('backend', 'static'), 'dynamic_evidence_unavailable')
        if 'check_at_time_ps' in args and 'runtime_check' not in result:
            from src.driver_consistency import unavailable
            result['runtime_check'] = unavailable(result.get('backend', 'static'),
                args['_driver_check_time_ps'], args.get('check_sample_phase', 'after'), 'dynamic_evidence_unavailable')
        if 'state_observation' in args and 'state_update_context' not in result:
            from src.state_observation import unavailable
            request = args['_state_observation']
            result['state_update_context'] = unavailable(result.get('backend', 'static'),
                request['time_ps'], request['history_start_ps'], request['sample_phase'], 'dynamic_evidence_unavailable')
        if root_binding:
            from src.scope_metadata import file_identity
            if root_binding.wave_identity != file_identity(args["wave_path"]):
                raise ValueError("wave_design_binding_changed")
            result["wave_design_binding"] = root_binding.receipt(original_path)
            result["signal_path"] = original_path
        if bound is not None and not await _run_in_cancellable_thread(bound.current):
            raise ValueError("compile_context_changed")
        return schemas.ExplainDriverResult.model_validate(result)

    elif name == "find_signal_loads":
        simulator = _resolve_session_simulator(args)
        if args.get("max_depth") == "all":
            from src.source_graph_contract import DEFAULT_QUERY_STATE_LIMIT
            args = {**args, "_requested_load_depth": "all", "max_depth": DEFAULT_QUERY_STATE_LIMIT + 1}
        original_path = args["signal_path"]
        root_binding = await _bind_wave_design_root(args, simulator)
        if root_binding:
            args = {**args, "signal_path": root_binding.to_design(original_path), "_wave_design_binding": root_binding}
        result, backend_status = await _route_public_connectivity(
            operation="loads",
            args=args,
            simulator=simulator,
        )
        result["backend_status"] = backend_status
        if root_binding:
            from src.scope_metadata import file_identity
            if root_binding.wave_identity != file_identity(args["wave_path"]):
                raise ValueError("wave_design_binding_changed")
            result["wave_design_binding"] = root_binding.receipt(original_path)
            result["signal_path"] = original_path
        return schemas.FindSignalLoadsResult.model_validate(result)

    elif name == "trace_signal_path":
        simulator = _resolve_session_simulator(args)
        original_paths = {k: args[k] for k in ("from_signal", "to_signal")}
        bindings = {}
        for key, path in original_paths.items():
            binding = await _bind_wave_design_root(args, simulator, key)
            if binding:
                bindings[key] = binding
                args = {**args, key: binding.to_design(path)}
        result, backend_status = await _route_public_signal_path(
            args=args,
            simulator=simulator,
        )
        result["backend_status"] = backend_status
        if bindings:
            from src.scope_metadata import file_identity
            if any(b.wave_identity != file_identity(args["wave_path"]) for b in bindings.values()):
                raise ValueError("wave_design_binding_changed")
            result["wave_design_binding"] = {k: b.receipt(original_paths[k]) for k, b in bindings.items()}
            result.update(original_paths)
        return schemas.TraceSignalPathResult.model_validate(result)

    elif name == "build_kdb":
        from src.kdb_builder import build_kdb as _build_kdb
        from config import get_npi_execution_config

        simulator = _resolve_session_simulator(args)
        compile_log = args["compile_log"]
        cr = parse_compile_log(compile_log, simulator)
        execution = get_npi_execution_config()
        if execution.mode == "local" and execution.valid:
            result = _build_kdb(
                cr,
                top_hint=args.get("top_hint"),
                force_rebuild=bool(args.get("force_rebuild", False)),
            )
            result["execution_mode"] = "local"
            result["scheduler_status"] = "not_started"
            result["worker_status"] = "not_started"
        else:
            from src.npi_lsf import build_kdb_over_lsf

            result = await _run_in_cancellable_thread(
                lambda: build_kdb_over_lsf(
                    cr,
                    compile_log=compile_log,
                    simulator=simulator,
                    top_hint=args.get("top_hint"),
                    force_rebuild=bool(args.get("force_rebuild", False)),
                    config=execution,
                )
            )
        # If the build succeeded (or cache-hit), wipe the verdi probe
        # cache so the next get_sim_paths / find_driver call picks up
        # the new KDB path.
        if result.get("status") in ("rebuilt", "cached"):
            _result_cache.pop("get_sim_paths", None)
        return result

    elif name == "trace_x_source":
        simulator = _resolve_session_simulator(args)
        return await _handle_trace_x_source(args, simulator)

    elif name == "cursor_set":
        ref = _cursor_store.set(
            args["name"],
            int(args["time_ps"]),
            note=args.get("note"),
        )
        return schemas.CursorSetResult.model_validate({"cursor": ref.as_dict()})

    elif name == "cursor_list":
        return schemas.CursorListResult.model_validate(
            {
                "cursors": [ref.as_dict() for ref in _cursor_store.list()],
            }
        )

    elif name == "cursor_delete":
        deleted = _cursor_store.delete(args["name"])
        return schemas.CursorDeleteResult.model_validate(
            {
                "name": args["name"],
                "deleted": deleted,
            }
        )

    elif name == "trace_divergence":
        from src.divergence_trace import trace_divergence
        return await trace_divergence(sys.modules[__name__], args)

    elif name == "diff_first_divergence":
        from src.divergence_diff_context import diff_with_context
        return await diff_with_context(sys.modules[__name__], args)

    elif name == "period":

        def _work():
            result = period(
                get_parser=_get_parser,
                wave_path=args["wave_path"],
                signal=args["signal"],
                start_ps=_resolve_time(args.get("start_time_ps", 0)),
                end_ps=_resolve_time(args.get("end_time_ps", -1), allow_sentinel=True),
                edge=args.get("edge", "posedge"),
                tolerance_frac=args.get("tolerance_frac", 0.05),
                cursor_store=_cursor_store,
                cursor_name=args.get("cursor_name"),
                cursor_note=args.get("cursor_note"),
            )
            return schemas.PeriodResult.model_validate(result)

        return await _run_in_wave_request(args["wave_path"], _work)

    elif name == "suggest_handshakes":

        def _work():
            result = suggest_handshakes(
                get_parser=_get_parser,
                wave_path=args["wave_path"],
                scope=args.get("scope"),
                max_candidates=args.get("max_candidates", 8),
            )
            return schemas.SuggestHandshakesResult.model_validate(result)

        return await _run_in_wave_request(args["wave_path"], _work)

    elif name == "suggest_protocol_bundles":

        def _work():
            result = suggest_protocol_bundles(
                get_parser=_get_parser,
                wave_path=args["wave_path"],
                protocol=args["protocol"],
                scope=args.get("scope"),
                max_candidates=args.get("max_candidates", 8),
            )
            return schemas.SuggestProtocolBundlesResult.model_validate(result)

        return await _run_in_wave_request(args["wave_path"], _work)

    elif name == "sweep_handshakes":

        def _work():
            started = time.perf_counter()
            try:
                result = sweep_handshake_anomalies(
                    get_parser=_get_parser,
                    wave_path=args["wave_path"],
                    scope=args.get("scope"),
                    edge=args.get("edge", "posedge"),
                    start_ps=_resolve_time(args.get("start_time_ps", 0)),
                    end_ps=_resolve_time(
                        args.get("end_time_ps", -1), allow_sentinel=True
                    ),
                    max_wait_cycles=args.get("max_wait_cycles", 16),
                    max_interfaces=args.get("max_interfaces", 64),
                    cursor_store=_cursor_store,
                )
                return schemas.HandshakeSweepResult.model_validate(result)
            finally:
                operation_metrics.set_value(
                    "sweep_total_ms", (time.perf_counter() - started) * 1000.0
                )

        # Result-cache/provenance writes stay on the event-loop thread: the
        # worker thread computes, the loop remains the single writer of
        # dispatch-level session state.
        validated = await _run_in_wave_request(
            args["wave_path"], _work, priority=_WAVE_PRIORITY_BACKGROUND
        )
        _result_cache["sweep_handshakes"] = validated
        _result_provenance["sweep_handshakes"] = _build_result_provenance(
            name, args, validated
        )
        return validated

    elif name == "resolve_packed_fields":
        return await _resolve_packed_fields(args)

    elif name == "inspect_tlul":
        options = schemas.TlulAnalysisOptions.model_validate({
            key: args[key] for key in schemas.TlulAnalysisOptions.model_fields if key in args
        })
        args = {**args, **options.model_dump()}
        def _work():
            return inspect_tlul(
                get_parser=_get_parser, wave_path=args["wave_path"], clock=args["clock"],
                fields=args.get("fields"), reset=args.get("reset"),
                reset_active_low=args.get("reset_active_low", True), edge=args.get("edge", "posedge"),
                start_ps=_resolve_time(args.get("start_time_ps", 0)),
                end_ps=_resolve_time(args.get("end_time_ps", -1), allow_sentinel=True),
                max_cycles=args.get("max_cycles", 65536), max_transactions=args.get("max_transactions", 256),
                max_wait_cycles=args.get("max_wait_cycles", 16))
        result = await _run_in_wave_request(args["wave_path"], _work)
        return schemas.TlulInspectResult.model_validate(result)

    elif name == "inspect_handshake":

        def _work():
            return inspect_handshake(
                get_parser=_get_parser,
                wave_path=args["wave_path"],
                clock=args["clock"],
                valid=args.get("valid"),
                valid_htrans=args.get("valid_htrans"),
                htrans_rule=args.get("htrans_rule", "active"),
                ready=args["ready"],
                payload=args.get("payload"),
                hwrite=args.get("hwrite"),
                write_data=args.get("write_data"),
                edge=args.get("edge", "posedge"),
                start_ps=_resolve_time(args.get("start_time_ps", 0)),
                end_ps=_resolve_time(args.get("end_time_ps", -1), allow_sentinel=True),
                max_wait_cycles=args.get("max_wait_cycles", 16),
                check_payload_hold=args.get("check_payload_hold", True),
                check_valid_hold=args.get("check_valid_hold", True),
                active_high=args.get("active_high", True),
                cursor_store=_cursor_store,
                cursor_name=args.get("cursor_name"),
                cursor_note=args.get("cursor_note"),
            )

        result = await _run_in_wave_request(args["wave_path"], _work)
        return schemas.HandshakeInspectResult.model_validate(result)

    elif name == "verify_window":

        def _work():
            return verify_window(
                get_parser=_get_parser,
                wave_path=args["wave_path"],
                clock=args["clock"],
                mode=args["mode"],
                predicate=args.get("predicate"),
                antecedent=args.get("antecedent"),
                consequent=args.get("consequent"),
                delta=args.get("delta"),
                within_cycles=args.get("within_cycles"),
                overlap=args.get("overlap"),
                response_min_cycles=args.get("response_min_cycles"),
                response_max_cycles=args.get("response_max_cycles"),
                attempt_start_indices=args.get("attempt_start_indices"),
                sample_phase=args.get("sample_phase", "after"),
                sample_offset_ps=args.get("sample_offset_ps"),
                edge=args.get("edge", "posedge"),
                start_ps=_resolve_time(args.get("start_time_ps", 0)),
                end_ps=_resolve_time(args.get("end_time_ps", -1), allow_sentinel=True),
                cursor_store=_cursor_store,
                cursor_name=args.get("cursor_name"),
                cursor_note=args.get("cursor_note"),
            )

        result = await _run_in_wave_request(args["wave_path"], _work)
        return schemas.WindowVerifyResult.model_validate(result)

    elif name == "reconstruct_transactions":
        options = schemas.TransactionDisplayOptions.model_validate({
            key: args[key] for key in schemas.TransactionDisplayOptions.model_fields if key in args
        })
        args = {**args, **options.model_dump()}

        def _work():
            return reconstruct_transactions(
                get_parser=_get_parser,
                wave_path=args["wave_path"],
                clock=args["clock"],
                req_valid=args["req_valid"],
                req_ready=args["req_ready"],
                req_id=args.get("req_id"),
                req_fields=args.get("req_fields"),
                req_len=args.get("req_len"),
                cmp_valid=args["cmp_valid"],
                cmp_ready=args["cmp_ready"],
                cmp_id=args.get("cmp_id"),
                cmp_last=args.get("cmp_last"),
                cmp_fields=args.get("cmp_fields"),
                data_valid=args.get("data_valid"),
                data_ready=args.get("data_ready"),
                data_last=args.get("data_last"),
                data_fields=args.get("data_fields"),
                reset=args.get("reset"),
                reset_active_low=args.get("reset_active_low", True),
                capture_beats=args.get("capture_beats", False),
                edge=args.get("edge", "posedge"),
                start_ps=_resolve_time(args.get("start_time_ps", 0)),
                end_ps=_resolve_time(args.get("end_time_ps", -1), allow_sentinel=True),
                active_high=args.get("active_high", True),
                timeout_cycles=args.get("timeout_cycles"),
                max_transactions=args.get("max_transactions", 256),
                cursor_store=_cursor_store,
                cursor_name=args.get("cursor_name"),
                cursor_note=args.get("cursor_note"),
            )

        result = await _run_in_wave_request(args["wave_path"], _work)
        return schemas.TxnReconstructResult.model_validate(result)

    elif name in {
        "get_tb_subtree",
        "lookup_tb_files",
        "find_tb_instance",
        "get_tb_file_detail",
        "get_tb_class_hierarchy",
        "dump_tb_section",
    }:
        return _dispatch_handle_tool(name, args)

    else:
        raise ValueError(f"Unknown tool: {name}")


def _dispatch_handle_tool(name: str, args: dict):
    from src import handle_tools

    handle = args.get("handle") or ""
    full = _handle_store.resolve(handle)
    if full is None:
        return schemas.HandleErrorResult.model_validate(
            {
                "error": "handle_expired",
                "hint": "the handle is unknown to this server — re-run build_tb_hierarchy",
                "current_handle": None,
            }
        )

    if name == "get_tb_subtree":
        raw = handle_tools.get_tb_subtree(
            full,
            handle,
            root=args.get("root", ""),
            depth=args.get("depth", 1),
            max_nodes=args.get("max_nodes", 500),
        )
        return _wrap_handle_result(raw, schemas.GetTbSubtreeResult)

    if name == "lookup_tb_files":
        raw = handle_tools.lookup_tb_files(
            full,
            handle,
            basename=args.get("basename"),
            name_contains=args.get("name_contains"),
            path_contains=args.get("path_contains"),
            has_module=args.get("has_module"),
            contains_uvm=args.get("contains_uvm"),
            file_type=args.get("file_type"),
            limit=args.get("limit", 50),
        )
        return _wrap_handle_result(raw, schemas.LookupTbFilesResult)

    if name == "find_tb_instance":
        raw = handle_tools.find_tb_instance(
            full,
            handle,
            path=args.get("path"),
            module=args.get("module"),
            limit=args.get("limit", 100),
        )
        return _wrap_handle_result(raw, schemas.FindTbInstanceResult)

    if name == "get_tb_file_detail":
        raw = handle_tools.get_tb_file_detail(full, handle, path=args["path"])
        return _wrap_handle_result(raw, schemas.GetTbFileDetailResult)

    if name == "get_tb_class_hierarchy":
        raw = handle_tools.get_tb_class_hierarchy(
            full,
            handle,
            root_class=args.get("root_class"),
            depth=args.get("depth", -1),
        )
        return _wrap_handle_result(raw, schemas.GetTbClassHierarchyResult)

    if name == "dump_tb_section":
        raw = handle_tools.dump_tb_section(full, handle, section=args["section"])
        return _wrap_handle_result(raw, schemas.DumpTbSectionResult)

    raise ValueError(f"unhandled handle tool: {name}")


def _wrap_handle_result(raw: dict, result_schema):
    if "error" in raw:
        return schemas.HandleErrorResult.model_validate(raw)
    return result_schema.model_validate(raw)


def _truncate_failure_events_by_group(
    events: list[dict], max_per_group: int
) -> list[dict]:
    counts: dict[str, int] = {}
    result: list[dict] = []
    for event in events:
        signature = event["group_signature"]
        count = counts.get(signature, 0)
        if count < max_per_group:
            result.append(event)
            counts[signature] = count + 1
    return result


def _slim_returned_events(events: list[dict], log_file: str | None) -> list[dict]:
    """为响应 payload 生成浅拷贝并去掉逐事件冗余字段。

    只作用于返回副本：绝不可就地修改入参 dict（它们与快照/provenance 的完整
    事件集共享对象，diff_sim_failure_results 依赖其完整字段）。保留
    field_provenance（可信度信号）。
    """
    slimmed: list[dict] = []
    for event in events:
        copy = dict(event)  # 浅拷贝，pop 只影响副本
        # log_path 在每条事件上重复顶层 log_file
        if log_file is not None and copy.get("log_path") == log_file:
            copy.pop("log_path", None)
        # missing_fields 在完整解析的常见情形下为空列表
        if not copy.get("missing_fields"):
            copy.pop("missing_fields", None)
        # structured_fields.reporter 重复 instance_path；tag 已在 group_signature 里
        sf = copy.get("structured_fields")
        if isinstance(sf, dict):
            trimmed = {
                key: value
                for key, value in sf.items()
                if not (
                    (key == "reporter" and value == copy.get("instance_path"))
                    or (
                        key == "tag"
                        and value
                        and str(value) in (copy.get("group_signature") or "")
                    )
                )
            }
            if trimmed:
                copy["structured_fields"] = trimmed
            else:
                copy.pop("structured_fields", None)
        slimmed.append(copy)
    return slimmed


# ── Diagnostic Snapshot helpers ──────────────────────────────────


def _extract_sim_paths_summary(result: schemas.SimPathsResult) -> dict:
    return {
        "verif_root": result.verif_root,
        "case_dir": result.case_dir,
        "simulator": result.simulator,
        "discovery_mode": result.discovery_mode,
        "compile_log_count": len(result.compile_logs),
        "sim_log_count": len(result.sim_logs),
        "wave_file_count": len(result.wave_files),
        "hints": result.hints,
    }


def _extract_hierarchy_summary(result: schemas.BuildTbHierarchyResult) -> dict:
    stats = getattr(result, "stats", {}) or {}
    return {
        "top_module": result.project.get("top_module"),
        "file_count": stats.get("file_count", 0),
        "uvm_file_count": stats.get("uvm_file_count", 0),
        "interface_count": stats.get("interface_count", len(result.interfaces)),
        "component_tree_depth": stats.get("tree_depth", 0),
    }


def _extract_log_summary(result: schemas.ParseSimLogResult) -> dict:
    summary = {
        "log_file": result.log_file,
        "runtime_total_errors": result.runtime_total_errors,
        "group_count": len(result.groups),
        "problem_hints": result.problem_hints.model_dump()
        if result.problem_hints
        else None,
        "first_group_signature": result.groups[0].signature if result.groups else None,
        "previous_log_detected": result.previous_log_detected,
    }
    if result.auto_diff is not None:
        summary.update(
            {
                "auto_diff_available": True,
                "auto_diff_resolved_count": len(result.auto_diff.resolved_events),
                "auto_diff_introduced_count": len(result.auto_diff.new_events),
            }
        )
    else:
        summary["auto_diff_available"] = False
    return summary


def _extract_structural_scan_summary(result: schemas.ScanStructuralRisksResult) -> dict:
    return schemas.StructuralScanSummary.model_validate({
        "eligible_file_count": result.eligible_file_count,
        "files_scanned": result.files_scanned,
        "coverage_status": result.coverage_status,
        "coverage_warnings": result.coverage_warnings,
        "analysis_mode": result.analysis_mode,
        "lexical_coverage_status": result.lexical_coverage_status,
        "categories_scanned": result.categories_scanned,
        "semantic_status": result.semantic.status,
        "semantic_backend": result.semantic.backend,
        "semantic_category_coverage": result.semantic.category_coverage,
        "semantic_result_groups": result.semantic.result_groups,
        "semantic_backend_attempts": result.semantic.backend_attempts,
        "semantic_native_execution": result.semantic.native_execution,
        "semantic_termination_reason": result.semantic.termination_reason,
        "semantic_continuation": result.semantic.continuation,
        "semantic_fact_count": result.semantic.total_facts,
        "semantic_scope": result.semantic.scope,
        "semantic_categories_checked": result.semantic.categories_checked,
        "semantic_gaps": result.semantic.gaps,
        "semantic_propagation": result.semantic.propagation,
        "semantic_query_artifact_status": result.semantic.query_artifact_status,
        "semantic_output_truncated": result.semantic.output_truncated,
        "total_risks": result.total_risks,
        "risks_returned": len(result.risks),
        "display_truncated": (result.auto_downgraded or len(result.risks) < result.total_risks
                              or result.semantic.output_truncated),
        "high_risk_count": sum(1 for risk in result.risks if risk.risk_level == "high"),
    }).model_dump(exclude_none=True)


def _extract_protocol_health_summary(result: schemas.HandshakeSweepResult) -> dict:
    summary = schemas.ProtocolHealthSummary.model_validate({
        "interfaces_inspected": result.interface_count,
        "flagged_count": result.flagged_count,
        "discovered_count": result.discovered_count,
        "truncated": result.truncated,
        "coverage_status": result.coverage_status,
        "coverage_warnings": result.coverage_warnings,
        "suggested_next_actions": result.suggested_next_actions,
        "scope": result.scope,
        "start_ps": result.start_ps,
        "end_ps": result.end_ps,
        "edge": result.edge,
        "discovery": result.discovery,
        "finding_summary": result.finding_summary,
        "transition_truncated_count": result.transition_truncated_count,
        "sampling_phase": result.sampling_phase,
        "skipped_count": len(result.skipped),
    }).model_dump(exclude_none=True)
    return {**summary, "wave_path": result.wave_path, "facts_origin": "waveform", "optional": True}


def _extract_recommend_summary(result: schemas.RecommendNextStepsResult) -> dict:
    return {
        "suspected_failure_class": result.suspected_failure_class,
        "failure_window_center_ps": result.failure_window_center_ps,
        "primary_failure_target": result.primary_failure_target,
        "signal_count": len(result.recommended_signals),
        "instance_count": len(result.recommended_instances),
        "runtime_protocol_coverage": result.runtime_protocol_coverage,
    }


def _build_recommend_request_context(args: dict) -> dict[str, str | None]:
    sim_state = _session_state.get("get_sim_paths") or {}
    return {
        "log_path": args.get("log_path"),
        "native_time_unit": args.get("native_time_unit"),
        "wave_path": args.get("wave_path"),
        "simulator": _resolve_session_simulator(args) or sim_state.get("simulator"),
        "compile_log": (args.get("compile_log") if args.get("_native_query") is not None
                        else args.get("compile_log") or sim_state.get("compile_log")),
    }


def _same_realpath(path_a: str | None, path_b: str | None) -> bool:
    if not path_a or not path_b:
        return False
    return os.path.realpath(path_a) == os.path.realpath(path_b)


def _scan_request_is_compatible(
    compile_log: str | None,
    simulator: str | None,
    provenance: dict | None,
) -> bool:
    if provenance is None:
        return False
    if not _same_realpath(provenance.get("compile_log"), compile_log):
        return False
    provenance_simulator = provenance.get("simulator")
    if provenance_simulator not in {None, "auto"} and provenance_simulator != simulator:
        return False
    return True


def _build_scan_required_next_call(
    compile_log: str | None,
    simulator: str | None,
) -> dict[str, dict[str, str]] | None:
    if not STRUCTURAL_SCAN_IN_WORKFLOW or not compile_log or not simulator:
        return None
    return {
        "tool": "scan_structural_risks",
        "arguments": {
            "compile_log": compile_log,
            "simulator": simulator,
        },
    }


def _get_compatible_scan_cache(
    compile_log: str | None,
    simulator: str | None,
) -> schemas.ScanStructuralRisksResult | None:
    scan_cache = _result_cache.get("scan_structural_risks")
    provenance = _result_provenance.get("scan_structural_risks")
    if scan_cache is None:
        return None
    if not _scan_request_is_compatible(compile_log, simulator, provenance):
        return None
    return scan_cache


def _get_compatible_recommend_parse_cache(
    request_context: dict[str, str | None],
) -> schemas.ParseSimLogResult | None:
    parse_cache = _result_cache.get("parse_sim_log")
    provenance = _result_provenance.get("parse_sim_log")
    if parse_cache is None or provenance is None:
        return None
    if provenance.get("simulator") != request_context.get("simulator"):
        return None
    if provenance.get("native_time_unit") != request_context.get("native_time_unit"):
        return None
    if not _same_realpath(provenance.get("log_path"), request_context.get("log_path")):
        return None
    return parse_cache


def _get_compatible_recommend_scan_cache(
    request_context: dict[str, str | None],
) -> schemas.ScanStructuralRisksResult | None:
    return _get_compatible_scan_cache(
        request_context.get("compile_log"),
        request_context.get("simulator"),
    )


def _get_compatible_recommend_sweep_cache(
    request_context: dict[str, str | None],
) -> schemas.HandshakeSweepResult | None:
    sweep_cache = _result_cache.get("sweep_handshakes")
    provenance = _result_provenance.get("sweep_handshakes")
    if sweep_cache is None or provenance is None:
        return None
    if not _same_realpath(
        provenance.get("wave_path"), request_context.get("wave_path")
    ):
        return None
    return sweep_cache


def _sweep_coverage_incomplete(
    sweep_result: schemas.HandshakeSweepResult | None,
) -> bool:
    return sweep_result is None or sweep_result.coverage_status != "complete"


def _build_sweep_suggested_call(
    wave_path: str | None,
    sweep_result: schemas.HandshakeSweepResult | None = None,
) -> dict | None:
    return next(iter(_build_sweep_suggested_calls(wave_path, sweep_result)), None)


def _build_sweep_suggested_calls(
    wave_path: str | None,
    sweep_result: schemas.HandshakeSweepResult | None = None,
) -> list[dict]:
    if not wave_path:
        return []
    if sweep_result is None:
        return [{
            "tool": "sweep_handshakes",
            "arguments": {"wave_path": wave_path},
            "reason": (
                "Protocol behavior remains unchecked. For an unknown interface behind "
                "a timeout/hang or compare symptom, consider a bounded handshake sweep. "
                "Choose scope/window from evidence, or inspect a known interface directly."
            ),
        }]
    if (sweep_result.coverage_status == "complete"
            or not _same_realpath(wave_path, sweep_result.wave_path)):
        return []

    result = sweep_result.model_dump()
    actions, seen = [], set()
    candidates = [action for action in sweep_result.suggested_next_actions
                  if _sweep_action_makes_progress(action, wave_path, sweep_result)]
    if not candidates:
        candidates = build_sweep_followup_actions(result)
    for action in candidates:
        if _sweep_action_makes_progress(action, wave_path, sweep_result):
            key = (action["tool"], json.dumps(action["arguments"], sort_keys=True))
            if key not in seen:
                actions.append(action)
                seen.add(key)
    return actions


def _sweep_action_makes_progress(
    action: dict,
    wave_path: str,
    sweep_result: schemas.HandshakeSweepResult,
) -> bool:
    tool = action.get("tool")
    if tool not in {"sweep_handshakes", "suggest_handshakes", "suggest_protocol_bundles"}:
        return False
    arguments = action.get("arguments")
    if not isinstance(arguments, dict) or not arguments:
        return False
    action_wave = arguments.get("wave_path")
    if not action_wave or not _same_realpath(action_wave, wave_path):
        return False

    prior_scope = sweep_result.scope or None
    next_scope = arguments.get("scope") or None
    if tool != "sweep_handshakes":
        return bool(next_scope and next_scope != prior_scope and (
            not prior_scope or next_scope.startswith(prior_scope.rstrip(".") + ".")
        ))
    if prior_scope != next_scope:
        # A narrower investigation may make progress while global coverage
        # remains incomplete. Parent scopes can recover empty scoped discovery.
        if next_scope and (not prior_scope or next_scope.startswith(prior_scope.rstrip(".") + ".")):
            return True
        if prior_scope and next_scope is None:
            return not (sweep_result.coverage_status == "zero_coverage"
                        and "discovery_incomplete" in sweep_coverage_gaps(sweep_result.model_dump()))
        if (
            prior_scope
            and next_scope
            and prior_scope.startswith(next_scope.rstrip(".") + ".")
        ):
            return True
        return False

    if sweep_result.coverage_status == "truncated":
        try:
            next_max = int(arguments.get("max_interfaces"))
        except (TypeError, ValueError):
            next_max = 0
        if (sweep_coverage_gaps(sweep_result.model_dump()) == ["interface_cap"]
                and next_max >= int(sweep_result.discovered_count or 0)
                and next_max > int(sweep_result.interface_count or 0)):
            return True
    if arguments.get("edge", sweep_result.edge) != sweep_result.edge:
        return True

    try:
        next_start = int(arguments.get("start_time_ps", sweep_result.start_ps))
        next_end = int(arguments.get("end_time_ps", sweep_result.end_ps))
    except (TypeError, ValueError):
        return False
    if next_start < sweep_result.start_ps or (next_end >= 0 and next_end < next_start):
        return False
    end_is_narrower = (
        next_end != sweep_result.end_ps
        and next_end >= 0
        and (sweep_result.end_ps < 0 or next_end <= sweep_result.end_ps)
    )
    start_is_narrower = next_start > sweep_result.start_ps
    end_is_not_wider = sweep_result.end_ps < 0 or (
        next_end >= 0 and next_end <= sweep_result.end_ps
    )
    return (start_is_narrower or end_is_narrower) and end_is_not_wider


def _describe_non_actionable_sweep(
    sweep_result: schemas.HandshakeSweepResult | None,
) -> str:
    if sweep_result is None:
        return "A compatible sweep_handshakes result is unavailable."
    if sweep_result.coverage_status == "zero_coverage" and not sweep_result.scope:
        return (
            "The unscoped sweep found no supported AHB or valid/ready interfaces. "
            "This is not a protocol pass, and repeating the same sweep cannot add "
            "coverage; provide a waveform with supported interface and clock signals "
            "dumped, or use a targeted protocol check when signal paths are known."
        )
    if sweep_result.coverage_status == "degraded":
        return (
            "Protocol coverage is degraded and no parameter-changing retry was "
            "provided. Resolve the reported skipped/dumped-signal prerequisite, or "
            "supply a narrower failure-correlated time window before rerunning."
        )
    return (
        f"Protocol coverage_status={sweep_result.coverage_status!r} remains incomplete, "
        "but no retry action would change the previous sweep parameters."
    )


def _recommend_has_protocol_symptom(
    parse_cache: schemas.ParseSimLogResult | None,
) -> bool:
    if parse_cache is None:
        return False
    if getattr(parse_cache, "protocol_symptom_hint", None):
        return True
    hints = getattr(parse_cache, "problem_hints", None)
    if hints is not None and getattr(hints, "error_pattern", None) in {
        "mismatch",
        "xprop",
    }:
        return True
    return False


def _build_result_provenance(
    tool_name: str, args: dict, result: schemas.SchemaModel
) -> dict | None:
    if tool_name == "get_sim_paths":
        compile_log = None
        for entry in result.compile_logs:
            if entry.phase == "elaborate":
                compile_log = entry.path
                break
        if compile_log is None and result.compile_logs:
            compile_log = result.compile_logs[0].path
        return {
            "verif_root": result.verif_root,
            "case_dir": result.case_dir,
            "simulator": result.simulator,
            "compile_log": compile_log,
        }
    if tool_name == "build_tb_hierarchy":
        return {
            "compile_log": args.get("compile_log"),
            "simulator": args.get("simulator")
            or result.project.get("simulator")
            or "auto",
            "hierarchy_handle": args.get("_hierarchy_handle")
            or result.hierarchy_handle,
            "hierarchy_snapshot_sha256": args.get(
                "_hierarchy_snapshot_sha256"
            ),
            "supplementary_compile_logs": list(
                args.get("supplementary_compile_logs") or ()
            ),
        }
    if tool_name == "scan_structural_risks":
        return {
            "compile_log": args.get("compile_log"),
            "simulator": _resolve_session_simulator(args),
        }
    if tool_name == "sweep_handshakes":
        return {
            "wave_path": args.get("wave_path"),
            "scope": args.get("scope"),
        }
    if tool_name == "recommend_failure_debug_next_steps":
        log_path = args.get("log_path")
        log_mtime = None
        log_size = None
        if log_path:
            try:
                stat_result = os.stat(log_path)
                log_mtime = stat_result.st_mtime
                log_size = stat_result.st_size
            except OSError:
                pass
        prepared = args.get("_prepared_design") or args.get("_native_query")
        correlation = getattr(result, "source_correlation", None) or {}
        return {
            "log_path": log_path,
            "wave_path": args.get("wave_path"),
            "simulator": _resolve_session_simulator(args),
            "compile_log": args.get("compile_log"),
            "log_mtime": log_mtime,
            "log_size": log_size,
            "design_handle": args.get("design_handle"),
            "context_identity_sha256": prepared.context.identity_sha256 if prepared is not None else None,
            "facts_origin": correlation.get("facts_origin"),
            "source_coverage_status": correlation.get("coverage_status"),
        }
    return None


def _formal_discovery_identity(
    result: schemas.FormalPathsResult | None,
) -> tuple | None:
    if result is None:
        return None
    return (
        os.path.realpath(result.formal_root),
        result.requested_formal_tool,
        os.path.realpath(result.selected_project_dir)
        if result.selected_project_dir
        else None,
        tuple(project.path for project in result.projects),
        tuple(log.path for log in result.formal_logs),
        tuple(wave.path for wave in result.wave_files),
    )


def _cache_formal_discovery(result: schemas.FormalPathsResult) -> None:
    global _formal_session_state, _formal_result_cache, _formal_result_provenance

    previous_identity = _formal_discovery_identity(_formal_result_cache)
    new_identity = _formal_discovery_identity(result)
    if previous_identity is not None and previous_identity != new_identity:
        _clear_formal_result_state()
    _formal_session_state = {
        "formal_root": result.formal_root,
        "requested_formal_tool": result.requested_formal_tool,
        "selected_project_dir": result.selected_project_dir,
        "detected_formal_tools": list(result.detected_formal_tools),
    }
    _formal_result_cache = result
    _formal_result_provenance = {
        "formal_root": result.formal_root,
        "selected_project_dir": result.selected_project_dir,
        "project_dirs": [project.path for project in result.projects],
        "formal_logs": [log.path for log in result.formal_logs],
        "wave_files": [wave.path for wave in result.wave_files],
    }


def _can_suggest_parse_sim_log(anchor: dict | None) -> bool:
    sim_result = _result_cache.get("get_sim_paths")
    return bool(
        anchor and anchor.get("simulator") and sim_result and sim_result.sim_logs
    )


def _can_suggest_recommend(anchor: dict | None) -> bool:
    sim_result = _result_cache.get("get_sim_paths")
    return bool(
        anchor
        and anchor.get("simulator")
        and anchor.get("compile_log")
        and sim_result
        and sim_result.sim_logs
        and sim_result.wave_files
    )


def _is_under_case_dir(path: str | None, case_dir: str | None) -> bool:
    if not path or not case_dir:
        return False
    try:
        return os.path.commonpath(
            [os.path.realpath(path), os.path.realpath(case_dir)]
        ) == os.path.realpath(case_dir)
    except ValueError:
        return False


def _path_matches_session(
    path: str | None, candidates: list[str], case_dir: str | None
) -> bool:
    if not path:
        return False
    real_path = os.path.realpath(path)
    if candidates:
        return real_path in {os.path.realpath(candidate) for candidate in candidates}
    return _is_under_case_dir(real_path, case_dir)


def _file_unchanged(
    provenance: dict, path_key: str, mtime_key: str, size_key: str
) -> bool:
    """Return True when the file on disk still matches cached provenance."""
    fpath = provenance.get(path_key)
    expected_mtime = provenance.get(mtime_key)
    expected_size = provenance.get(size_key)
    if fpath is None or expected_mtime is None or expected_size is None:
        return True
    try:
        stat_result = os.stat(fpath)
    except OSError:
        return False
    return (
        stat_result.st_mtime == expected_mtime and stat_result.st_size == expected_size
    )


def _matches_anchor(
    tool_name: str, anchor: dict | None, provenance: dict | None
) -> bool:
    if anchor is None or provenance is None:
        return False
    sim_result = _result_cache.get("get_sim_paths")
    sim_logs = (
        [entry.path for entry in sim_result.sim_logs] if sim_result is not None else []
    )
    wave_files = (
        [entry.path for entry in sim_result.wave_files]
        if sim_result is not None
        else []
    )
    case_dir = anchor.get("case_dir")
    if tool_name == "build_tb_hierarchy":
        return provenance.get("compile_log") == anchor.get(
            "compile_log"
        ) and provenance.get("simulator") == anchor.get("simulator")
    if tool_name == "parse_sim_log":
        return (
            provenance.get("simulator") == anchor.get("simulator")
            and _path_matches_session(provenance.get("log_path"), sim_logs, case_dir)
            and _file_unchanged(provenance, "log_path", "log_mtime", "log_size")
        )
    if tool_name == "scan_structural_risks":
        return _scan_request_is_compatible(
            anchor.get("compile_log"),
            anchor.get("simulator"),
            provenance,
        )
    if tool_name == "recommend_failure_debug_next_steps":
        return (
            _cached_design_provenance_observed(provenance)
            and
            provenance.get("simulator") == anchor.get("simulator")
            and provenance.get("compile_log") == anchor.get("compile_log")
            and _path_matches_session(provenance.get("log_path"), sim_logs, case_dir)
            and _path_matches_session(provenance.get("wave_path"), wave_files, case_dir)
            and _file_unchanged(provenance, "log_path", "log_mtime", "log_size")
        )
    return False


def _cached_design_provenance_observed(provenance):
    """Check registry association only; diagnostics do not rehash sources."""
    handle = provenance.get("design_handle")
    if handle is None:
        return True
    return any(row["design_handle"] == handle and row["context_identity_sha256"] ==
               provenance.get("context_identity_sha256") for row in _design_context_store.summaries())


def _diagnostic_design_context(args, anchor, *, case_mismatch=False):
    """Select observed metadata explicitly or by one unambiguous case match."""
    explicit = args.get("design_handle")
    rows = [] if case_mismatch else _design_context_store.summaries()
    if explicit is not None:
        rows = [row for row in rows if row["design_handle"] == explicit]
    elif anchor is None or not anchor.get("compile_log"):
        rows = []
    if anchor is not None:
        rows = [row for row in rows if _same_realpath(row["compile_log"], anchor.get("compile_log"))
                and anchor.get("simulator") in (None, "auto", row["simulator"])]
    if len(rows) == 1:
        row = rows[0]
        return schemas.DiagnosticSnapshotSection(available=True, summary=row), row
    reason = ("case_mismatch" if case_mismatch else "ambiguous" if rows else
              "handle_unavailable_or_mismatched" if explicit is not None else "not_prepared")
    return schemas.DiagnosticSnapshotSection(available=False, summary={
        "status": reason, "candidates": rows, "identity_validation": "not_revalidated",
        "query_validation_required": True}), None


def _handle_diagnostic_snapshot(args: dict) -> schemas.DiagnosticSnapshot:
    sections: dict[str, schemas.DiagnosticSnapshotSection] = {}
    quick_ref: dict[str, object] = {}
    missing_steps: list[dict] = []

    sim_result = _result_cache.get("get_sim_paths")
    anchor = _result_provenance.get("get_sim_paths")

    # Identity guard. The result cache is process-global and outlives a single
    # case (it self-heals only when get_sim_paths re-runs with a new identity).
    # This snapshot is documented to run *before* get_sim_paths, so a fresh
    # session targeting a new case would otherwise be handed the *previous*
    # case's paths/hierarchy/log as if they were current. When the caller names
    # its target (verif_root/case_dir) and the cache is for a different case,
    # present an honest cold start for the requested case rather than leaking
    # the stale one.
    requested_root = args.get("verif_root")
    requested_case = args.get("case_dir")
    case_mismatch = False
    if sim_result is not None:
        if requested_case and not _same_realpath(requested_case, sim_result.case_dir):
            case_mismatch = True
        if requested_root and not _same_realpath(requested_root, sim_result.verif_root):
            case_mismatch = True
    if case_mismatch:
        sim_result = None
        anchor = None
    sections["design_context"], selected_design = _diagnostic_design_context(
        args, anchor, case_mismatch=case_mismatch)
    if selected_design is not None:
        quick_ref["top_module"] = selected_design["selected_top"]

    if sim_result is not None:
        summary = _extract_sim_paths_summary(sim_result)
        # Served from a prior call without a confirming target: the snapshot
        # cannot prove this cache belongs to the case the caller is now
        # debugging. Flag it so a fresh session does not trust a stale case.
        if not (requested_root or requested_case):
            summary = {**(summary or {}), "carried_over": True}
        sections["sim_paths"] = schemas.DiagnosticSnapshotSection(
            available=True,
            summary=summary,
        )
        quick_ref["simulator"] = sim_result.simulator
        quick_ref["case_dir"] = sim_result.case_dir
    else:
        suggested = _build_suggested_call("get_sim_paths")
        if requested_root:
            suggested["arguments"]["verif_root"] = requested_root
        sections["sim_paths"] = schemas.DiagnosticSnapshotSection(
            available=False,
            suggested_call=suggested,
        )
        missing_steps.append(
            {
                "tool": "get_sim_paths",
                "arguments": suggested["arguments"],
                "reason": (
                    "Cached get_sim_paths is for a different case than the requested "
                    "target; re-run get_sim_paths for the current case."
                    if case_mismatch
                    else "Path discovery has not run yet, so simulation artifacts cannot be located."
                ),
            }
        )

    hier_result = None if case_mismatch else _result_cache.get("build_tb_hierarchy")
    if hier_result is not None:
        is_stale = anchor is not None and not _matches_anchor(
            "build_tb_hierarchy",
            anchor,
            _result_provenance.get("build_tb_hierarchy"),
        )
        if args.get("design_handle") is not None and selected_design is None:
            is_stale = True
        if selected_design is not None:
            legacy = _result_provenance.get("build_tb_hierarchy") or {}
            legacy_logs = legacy.get("supplementary_compile_logs") or []
            current_logs = selected_design["supplementary_compile_logs"]
            is_stale |= (not _same_realpath(legacy.get("compile_log"), selected_design["compile_log"])
                or legacy.get("simulator") != selected_design["simulator"]
                or hier_result.project.get("top_module") != selected_design["selected_top"]
                or len(legacy_logs) != len(current_logs)
                or any(not _same_realpath(a, b) for a, b in zip(legacy_logs, current_logs)))
        sections["hierarchy"] = schemas.DiagnosticSnapshotSection(
            available=True,
            stale=is_stale,
            summary=_extract_hierarchy_summary(hier_result),
        )
        if not is_stale and anchor is not None and selected_design is None:
            quick_ref["top_module"] = hier_result.project.get("top_module")
    else:
        sections["hierarchy"] = schemas.DiagnosticSnapshotSection(
            available=False,
            summary={"view": "legacy_full_hierarchy", "optional": True},
        )
    if anchor is not None and selected_design is None and anchor.get("compile_log"):
        sections["design_context"].suggested_call = {
            "tool": "get_tb_subtree", "arguments": {
                "compile_log": anchor["compile_log"], "simulator": anchor.get("simulator") or "auto"}}

    log_result = None if case_mismatch else _result_cache.get("parse_sim_log")
    compatible_log_result = None
    if log_result is not None:
        is_stale = anchor is not None and not _matches_anchor(
            "parse_sim_log",
            anchor,
            _result_provenance.get("parse_sim_log"),
        )
        sections["log_analysis"] = schemas.DiagnosticSnapshotSection(
            available=True,
            stale=is_stale,
            summary=_extract_log_summary(log_result),
        )
        if not is_stale and anchor is not None:
            quick_ref["total_errors"] = log_result.runtime_total_errors
            quick_ref["problem_hints"] = log_result.problem_hints
            compatible_log_result = log_result
    else:
        sections["log_analysis"] = schemas.DiagnosticSnapshotSection(available=False)
    if anchor is not None and (log_result is None or sections["log_analysis"].stale):
        suggested = (
            _build_suggested_call("parse_sim_log")
            if _can_suggest_parse_sim_log(anchor)
            else None
        )
        sections["log_analysis"].suggested_call = suggested
        missing_steps.append(
            {
                "tool": "parse_sim_log",
                "arguments": suggested["arguments"] if suggested else {},
                "reason": "Simulation log analysis has not run yet, so failure information is unavailable.",
            }
        )

    scan_result = None if case_mismatch else _result_cache.get("scan_structural_risks")
    compatible_scan_result = (
        _get_compatible_scan_cache(anchor.get("compile_log"), anchor.get("simulator"))
        if anchor is not None
        else None
    )
    if scan_result is not None:
        is_stale = anchor is not None and not _matches_anchor(
            "scan_structural_risks",
            anchor,
            _result_provenance.get("scan_structural_risks"),
        )
        sections["structural_scan"] = schemas.DiagnosticSnapshotSection(
            available=True,
            stale=is_stale,
            summary=_extract_structural_scan_summary(scan_result),
        )
        if not STRUCTURAL_SCAN_IN_WORKFLOW:
            sections["structural_scan"].summary["workflow_enabled"] = False
    elif not STRUCTURAL_SCAN_IN_WORKFLOW:
        sections["structural_scan"] = schemas.DiagnosticSnapshotSection(
            available=False,
            summary={
                "workflow_enabled": False,
                "status": "skipped_by_policy",
                "coverage_status": "not_run",
                "reason": "TRACEWEAVE_STRUCTURAL_SCAN_IN_WORKFLOW=0; structural risks remain unchecked.",
            },
        )
    else:
        sections["structural_scan"] = None
    if (STRUCTURAL_SCAN_IN_WORKFLOW and anchor is not None
            and anchor.get("compile_log") and compatible_scan_result is None):
        has_failure_context = bool(
            compatible_log_result is not None
            and compatible_log_result.runtime_total_errors > 0
        )
        scan_call = _build_scan_required_next_call(
            anchor.get("compile_log"),
            anchor.get("simulator"),
        )
        missing_steps.append(
            {
                "tool": "scan_structural_risks",
                "arguments": scan_call["arguments"] if scan_call else {},
                "reason": (
                    "Structural scan is missing, so recommendation quality will be degraded."
                    if has_failure_context
                    else "Structural scan has not been run yet."
                ),
            }
        )

    # Optional protocol evidence remains visible independently of workflow
    # completeness. An unchecked waveform never acquires a clean status.
    sweep_result = None if case_mismatch else _result_cache.get("sweep_handshakes")
    has_waveform = bool(sim_result is not None and sim_result.wave_files)
    sweep_failure_context = bool(
        compatible_log_result is not None
        and compatible_log_result.runtime_total_errors > 0
    )
    sweep_wave_path = sim_result.wave_files[0].path if has_waveform else None
    if sweep_wave_path is None and sweep_result is not None:
        sweep_wave_path = sweep_result.wave_path
    if sweep_result is not None:
        stale = bool(sweep_wave_path and not _same_realpath(sweep_result.wave_path, sweep_wave_path))
        sweep_call = (
            _build_sweep_suggested_call(sweep_wave_path, sweep_result)
            if not stale and _sweep_coverage_incomplete(sweep_result)
            else None
        )
        sections["protocol_health"] = schemas.DiagnosticSnapshotSection(
            available=True,
            stale=stale,
            summary=_extract_protocol_health_summary(sweep_result),
            suggested_call=sweep_call,
        )
    elif has_waveform:
        from src.analyzer import _build_runtime_protocol_coverage
        sweep_call = (
            _build_sweep_suggested_call(sweep_wave_path)
            if sweep_failure_context and _recommend_has_protocol_symptom(compatible_log_result)
            else None
        )
        sections["protocol_health"] = schemas.DiagnosticSnapshotSection(
            available=False,
            summary={**_build_runtime_protocol_coverage(None, wave_path=sweep_wave_path), "optional": True},
            suggested_call=sweep_call,
        )
    else:
        sections["protocol_health"] = None

    is_clean_run = (
        anchor is not None
        and log_result is not None
        and not sections["log_analysis"].stale
        and getattr(log_result, "runtime_total_errors", None) == 0
    )
    rec_result = (
        None
        if case_mismatch
        else _result_cache.get("recommend_failure_debug_next_steps")
    )
    if rec_result is not None:
        rec_provenance = _result_provenance.get("recommend_failure_debug_next_steps") or {}
        is_stale = (anchor is not None and not _matches_anchor(
            "recommend_failure_debug_next_steps",
            anchor,
            rec_provenance,
        )) or not _cached_design_provenance_observed(rec_provenance)
        if args.get("design_handle") is not None or (anchor is not None and rec_provenance.get("design_handle") is not None):
            is_stale |= (selected_design is None or rec_provenance.get("design_handle") !=
                         selected_design["design_handle"] or rec_provenance.get("context_identity_sha256") !=
                         selected_design["context_identity_sha256"])
        rec_summary = _extract_recommend_summary(rec_result)
        if rec_provenance.get("design_handle") is not None:
            rec_summary = {**(rec_summary or {}), "design_handle": rec_provenance["design_handle"],
                "context_identity_sha256": rec_provenance.get("context_identity_sha256"),
                "identity_validation": "not_revalidated", "facts_origin": rec_provenance.get("facts_origin"),
                "source_coverage_status": rec_provenance.get("source_coverage_status")}
        sections["recommended_next"] = schemas.DiagnosticSnapshotSection(
            available=True,
            stale=is_stale,
            summary=rec_summary,
        )
        if not is_stale and anchor is not None:
            quick_ref["primary_failure_target"] = rec_result.primary_failure_target
            quick_ref["suspected_failure_class"] = rec_result.suspected_failure_class
            quick_ref["recommended_signals"] = rec_result.recommended_signals
    elif is_clean_run:
        sections["recommended_next"] = schemas.DiagnosticSnapshotSection(
            available=False
        )
    else:
        sections["recommended_next"] = schemas.DiagnosticSnapshotSection(
            available=False
        )
    if (
        anchor is not None
        and not is_clean_run
        and (rec_result is None or sections["recommended_next"].stale)
    ):
        suggested = (
            _build_suggested_call("recommend_failure_debug_next_steps")
            if _can_suggest_recommend(anchor)
            else None
        )
        if suggested is not None and selected_design is not None:
            suggested["arguments"]["design_handle"] = selected_design["design_handle"]
        sections["recommended_next"].suggested_call = suggested
        missing_steps.append(
            {
                "tool": "recommend_failure_debug_next_steps",
                "arguments": suggested["arguments"] if suggested else {},
                "reason": "Recommendation analysis has not run yet, so no prioritized debug target is available.",
            }
        )

    if missing_steps:
        problem_hints = (
            compatible_log_result.problem_hints
            if compatible_log_result is not None
            else None
        )
        prioritize_scan = bool(
            problem_hints
            and (
                problem_hints.has_x
                or problem_hints.has_z
                or problem_hints.error_pattern in {"xprop", "mismatch"}
            )
        )
        workflow_order = {
            "get_sim_paths": 0,
            "prepare_design_context": 1,
            "build_tb_hierarchy": 1,
            "scan_structural_risks": 2,
            "parse_sim_log": 3,
            "recommend_failure_debug_next_steps": 5,
        }
        missing_steps.sort(
            key=lambda step: (
                0 if prioritize_scan and step["tool"] == "scan_structural_risks" else 1,
                workflow_order.get(step["tool"], 99),
            )
        )

    protocol_symptom_hint = (
        getattr(compatible_log_result, "protocol_symptom_hint", None)
        if (compatible_log_result is not None and not is_clean_run)
        else None
    )

    return schemas.DiagnosticSnapshot(
        sim_paths=sections["sim_paths"],
        hierarchy=sections["hierarchy"],
        design_context=sections["design_context"],
        log_analysis=sections["log_analysis"],
        structural_scan=sections["structural_scan"],
        protocol_health=sections["protocol_health"],
        recommended_next=sections["recommended_next"],
        protocol_symptom_hint=protocol_symptom_hint,
        missing_steps=missing_steps if missing_steps else None,
        **quick_ref,
    )


def _enforce_output_budget(
    model: schemas.TruncatableResult,
    shrink_stages: list[
        Callable[[schemas.TruncatableResult], schemas.TruncatableResult]
    ],
) -> schemas.TruncatableResult:
    payload = model.model_dump_json(exclude_none=True)
    model.payload_bytes = len(payload.encode("utf-8"))
    if model.payload_bytes <= schemas.TOKEN_BUDGET_SOFT_LIMIT:
        return model

    current = model
    for shrink in shrink_stages:
        current = shrink(current)
        current.auto_downgraded = True
        payload = current.model_dump_json(exclude_none=True)
        current.payload_bytes = len(payload.encode("utf-8"))
        if current.payload_bytes <= schemas.TOKEN_BUDGET_SOFT_LIMIT:
            return current
    return current


def _shrink_parse_sim_log_stage1(
    model: schemas.TruncatableResult,
) -> schemas.TruncatableResult:
    assert isinstance(model, schemas.ParseSimLogResult)
    groups = []
    for group in model.groups[:3]:
        payload = group.model_dump()
        payload["sample_message"] = payload["sample_message"][:40]
        groups.append(payload)
    return schemas.ParseSimLogResult.model_validate(
        {
            **model.model_dump(exclude_none=True),
            "groups": groups,
            "max_groups": min(model.max_groups, len(groups)),
            "detail_level": "summary",
            "detail_hint": (
                'Call parse_sim_log with detail_level="full" and max_groups=<n> '
                "for a targeted follow-up."
            ),
            "failure_events": [],
            "failure_events_returned": 0,
            "failure_events_truncated": model.failure_events_total > 0,
            "candidate_previous_logs": [],
            "first_group_context": None,
            "auto_diff": None,
        }
    )


def _shrink_parse_sim_log_stage2(
    model: schemas.TruncatableResult,
) -> schemas.TruncatableResult:
    assert isinstance(model, schemas.ParseSimLogResult)
    groups = []
    if model.groups:
        payload = model.groups[0].model_dump()
        payload["sample_message"] = payload["sample_message"][:24]
        groups.append(payload)
    return schemas.ParseSimLogResult.model_validate(
        {
            **model.model_dump(exclude_none=True),
            "groups": groups,
            "max_groups": min(model.max_groups, len(groups)),
            "detail_level": "summary",
            "detail_hint": "Call get_error_context or rerun parse_sim_log for a specific group.",
            "candidate_previous_logs": [],
            "first_group_context": None,
            "parser_capabilities": [],
            "auto_diff": None,
        }
    )


def _shrink_parse_sim_log_terminal(
    model: schemas.TruncatableResult,
) -> schemas.TruncatableResult:
    assert isinstance(model, schemas.ParseSimLogResult)
    return schemas.ParseSimLogResult.model_validate(
        {
            **model.model_dump(exclude_none=True),
            "groups": [],
            "max_groups": 0,
            "detail_level": "summary",
            "detail_hint": "Response truncated to fit budget. Re-run for one target group.",
            "failure_events": [],
            "failure_events_returned": 0,
            "failure_events_truncated": model.failure_events_total > 0,
            "candidate_previous_logs": [],
            "parser_capabilities": [],
            "first_group_context": None,
            "auto_diff": None,
        }
    )


def _trim_group_like_payload(group: dict | None, sample_limit: int) -> dict | None:
    if not isinstance(group, dict):
        return None
    trimmed = dict(group)
    sample_message = trimmed.get("sample_message")
    if isinstance(sample_message, str):
        trimmed["sample_message"] = sample_message[:sample_limit]
    return trimmed


def _trim_focused_event(event: dict | None, message_limit: int = 96) -> dict | None:
    if not isinstance(event, dict):
        return None
    allowed_keys = [
        "event_id",
        "group_signature",
        "time_ps",
        "source_file",
        "source_line",
        "instance_path",
        "mechanism",
        "log_phase",
        "time_parse_status",
        "value_repr",
        "message",
    ]
    trimmed = {key: event[key] for key in allowed_keys if key in event}
    if isinstance(trimmed.get("message"), str):
        trimmed["message"] = trimmed["message"][:message_limit]
    return trimmed


def _trim_analyze_summary(summary: dict, group_limit: int, sample_limit: int) -> dict:
    trimmed = dict(summary)
    groups = trimmed.get("groups")
    if isinstance(groups, list):
        trimmed["groups"] = [
            _trim_group_like_payload(group, sample_limit)
            for group in groups[:group_limit]
            if isinstance(group, dict)
        ]
    return trimmed


def _summarize_wave_context(
    wave_context: dict | None, signal_limit: int, transition_limit: int
) -> dict | None:
    if not isinstance(wave_context, dict):
        return None
    trimmed = {key: value for key, value in wave_context.items() if key != "signals"}
    signals = wave_context.get("signals")
    if not isinstance(signals, dict):
        return trimmed
    trimmed_signals: dict[str, dict] = {}
    for signal_name, signal_payload in list(signals.items())[:signal_limit]:
        if not isinstance(signal_payload, dict):
            continue
        entry = dict(signal_payload)
        transitions = entry.get("transitions")
        if isinstance(transitions, list):
            entry["transitions"] = transitions[:transition_limit]
        trimmed_signals[signal_name] = entry
    trimmed["signals"] = trimmed_signals
    return trimmed


def _shrink_analyze_failures_stage1(
    model: schemas.TruncatableResult,
) -> schemas.TruncatableResult:
    assert isinstance(model, schemas.AnalyzeFailuresResult)
    summary = _trim_analyze_summary(model.summary, group_limit=1, sample_limit=80)
    wave_context = _summarize_wave_context(
        model.wave_context, signal_limit=1, transition_limit=4
    )
    log_context = model.log_context
    if isinstance(log_context, dict) and isinstance(log_context.get("context"), str):
        log_context = {
            **log_context,
            "context": log_context["context"][:400],
        }
    return schemas.AnalyzeFailuresResult.model_validate(
        {
            **model.model_dump(exclude_none=True),
            "detail_hint": (
                "Narrow signal_paths or inspect a single failure group to get the full waveform payload."
            ),
            "summary": summary,
            "focused_group": _trim_group_like_payload(model.focused_group, 80),
            "focused_event": _trim_focused_event(model.focused_event, 96),
            "log_context": log_context,
            "wave_context": wave_context,
            "signals_queried": (model.signals_queried or [])[:2],
        }
    )


def _shrink_analyze_failures_stage2(
    model: schemas.TruncatableResult,
) -> schemas.TruncatableResult:
    assert isinstance(model, schemas.AnalyzeFailuresResult)
    summary = _trim_analyze_summary(model.summary, group_limit=1, sample_limit=32)
    return schemas.AnalyzeFailuresResult.model_validate(
        {
            **model.model_dump(exclude_none=True),
            "detail_hint": "Response truncated. Re-run analyze_failures for one group and fewer signals.",
            "summary": summary,
            "focused_group": _trim_group_like_payload(model.focused_group, 32),
            "focused_event": _trim_focused_event(model.focused_event, 48),
            "log_context": None,
            "wave_context": None,
            "signals_queried": (model.signals_queried or [])[:1],
            "analysis_guide": {
                "step1": "Re-run analyze_failures with a single target signal for full context.",
            },
        }
    )


def _shrink_analyze_failures_terminal(
    model: schemas.TruncatableResult,
) -> schemas.TruncatableResult:
    assert isinstance(model, schemas.AnalyzeFailuresResult)
    summary = {
        "runtime_total_errors": model.summary.get("runtime_total_errors"),
        "total_groups": model.summary.get("total_groups"),
        "truncated": True,
    }
    return schemas.AnalyzeFailuresResult.model_validate(
        {
            **model.model_dump(exclude_none=True),
            "detail_level": "summary",
            "detail_hint": "Response truncated to fit budget. Re-run analyze_failures for one group.",
            "summary": summary,
            "focused_group": None,
            "focused_event": None,
            "log_context": None,
            "wave_context": None,
            "signals_queried": [],
            "analysis_guide": {
                "step1": "Re-run analyze_failures with one group_index and one signal_path.",
            },
        }
    )


def _truncate_risk_payload(
    risk: schemas.StructuralRisk, detail_limit: int, evidence_limit: int
) -> dict:
    payload = risk.model_dump()
    payload["detail"] = payload["detail"][:detail_limit]
    payload["evidence"] = payload["evidence"][:evidence_limit]
    return payload


def _trim_semantic_scan(model: schemas.SemanticScanResult, limit: int) -> dict:
    payload = model.model_dump(exclude_none=True)
    facts = payload["facts"][:limit]
    template_ids = {f.get("template") for f in facts if f.get("template")}
    bindings = [b for b in payload["instance_bindings"] if b["template"] in template_ids][:limit]
    payload["output_truncated"] = (
        payload["output_truncated"] or len(facts) < len(payload["facts"])
        or len(bindings) < len(payload["instance_bindings"])
    )
    payload["facts"] = facts
    payload["instance_bindings"] = bindings
    if limit <= 3:
        payload.pop('suggested_next_action', None)
    for group in payload['result_groups']:
        if limit <= 3 and group.get('scan_progress'):
            group['scan_progress']['next_scopes'] = []
        if limit <= 3:
            for row in group.get('gap_summary', []):
                row['examples_truncated'] |= bool(row['examples'])
                row['examples'] = []
        if limit == 0 and group.get('gap_summary'):
            group['gap_summary'] = []
            group['gap_summary_truncated'] = True
        if limit == 0:
            group.pop('scan_progress', None)
            group['limitations'] = []
    if limit == 0:
        referenced = {row['result_group'] for row in payload['category_coverage']}
        omitted = [g['group_id'] for g in payload['result_groups'] if
            g['group_id'] not in referenced and g['status'] == 'not_run'
            and g.get('artifact_identity') is None and not g['total_facts']
            and not g['selected_categories']]
        if omitted:
            payload['omitted_result_groups'] = omitted
            payload['result_groups'] = [g for g in payload['result_groups'] if g['group_id'] not in omitted]
    return payload


def _shrink_scan_structural_risks_stage1(
    model: schemas.TruncatableResult,
) -> schemas.TruncatableResult:
    assert isinstance(model, schemas.ScanStructuralRisksResult)
    risks = [
        _truncate_risk_payload(risk, detail_limit=120, evidence_limit=2)
        for risk in model.risks[:10]
    ]
    return schemas.ScanStructuralRisksResult.model_validate(
        {
            **model.model_dump(exclude_none=True),
            "detail_hint": "Re-run with narrower categories or semantic_scope for complete displayed facts.",
            "semantic": _trim_semantic_scan(model.semantic, 10),
            "risks": risks,
            "total_risks": model.total_risks,
            "skipped_files": [],
        }
    )


def _shrink_scan_structural_risks_stage2(
    model: schemas.TruncatableResult,
) -> schemas.TruncatableResult:
    assert isinstance(model, schemas.ScanStructuralRisksResult)
    risks = [
        _truncate_risk_payload(risk, detail_limit=64, evidence_limit=0)
        for risk in model.risks[:3]
    ]
    return schemas.ScanStructuralRisksResult.model_validate(
        {
            **model.model_dump(exclude_none=True),
            "detail_hint": "Response truncated. Re-run scan_structural_risks with narrower categories.",
            "semantic": _trim_semantic_scan(model.semantic, 3),
            "risks": risks,
            "categories_scanned": model.categories_scanned,
            "skipped_files": [],
        }
    )


def _shrink_scan_structural_risks_terminal(
    model: schemas.TruncatableResult,
) -> schemas.TruncatableResult:
    assert isinstance(model, schemas.ScanStructuralRisksResult)
    return schemas.ScanStructuralRisksResult.model_validate(
        {
            **model.model_dump(exclude_none=True),
            "detail_level": "summary",
            "detail_hint": ("Resume with semantic_continuation and unchanged scope/categories."
                            if model.semantic.continuation else
                            "Response truncated to fit budget. Re-run scan_structural_risks with one category."),
            # Keep coverage/identity/counters, shed explanatory prose and
            # optional timings before ever dropping required semantic receipts.
            "semantic": {**_trim_semantic_scan(model.semantic, 0), "note": None, "metrics": {}},
            "scan_metrics": {},
            "risks": [],
            "categories_scanned": model.categories_scanned,
            "skipped_files": [],
        }
    )


def _handle_parse_sim_log(args: dict) -> schemas.ParseSimLogResult:
    prev_provenance = _result_provenance.get("parse_sim_log")
    simulator = _resolve_session_simulator(args)
    stat_info = _log_stat_info(args["log_path"])
    log_mtime = stat_info["mtime"]
    log_size = stat_info["size"]
    parser = SimLogParser(args["log_path"], simulator, args.get("native_time_unit"))
    summary = parser.parse(max_groups=args.get("max_groups", DEFAULT_MAX_GROUPS))
    detail_level = args.get("detail_level", DEFAULT_DETAIL_LEVEL)
    max_events_per_group = args.get(
        "max_events_per_group", DEFAULT_MAX_EVENTS_PER_GROUP
    )

    if detail_level not in {"summary", "compact", "full"}:
        raise ValueError("detail_level must be one of: summary, compact, full")
    if max_events_per_group <= 0:
        raise ValueError("max_events_per_group must be greater than 0")

    allowed_signatures = {group["signature"] for group in summary.get("groups", [])}
    all_events = parser.parse_failure_events()
    log_snapshot_id = _capture_log_snapshot(
        args["log_path"], simulator, all_events, stat_info, args.get("native_time_unit")
    )
    previous_snapshot = _find_previous_log_snapshot(
        args["log_path"],
        simulator,
        exclude_snapshot_id=log_snapshot_id,
        native_time_unit=args.get("native_time_unit"),
    )

    if detail_level == "summary":
        total = len(all_events)
        returned_events = []
        summary["detail_hint"] = (
            'Call parse_sim_log with detail_level="full" and max_groups=<n> '
            "for a specific follow-up."
        )
    else:
        scoped_events = [
            event
            for event in all_events
            if event["group_signature"] in allowed_signatures
        ]
        total = len(scoped_events)
        if detail_level == "full" and total <= AUTO_DOWNGRADE_THRESHOLD:
            returned_events = scoped_events
        else:
            returned_events = _truncate_failure_events_by_group(
                scoped_events, max_events_per_group
            )
            if detail_level == "full" and total > AUTO_DOWNGRADE_THRESHOLD:
                summary["auto_downgraded"] = True

    first_group_context = None
    groups = summary.get("groups", [])
    if groups:
        first_line = groups[0].get("first_line")
        if isinstance(first_line, int) and first_line > 0:
            try:
                context = get_error_context(
                    args["log_path"],
                    first_line,
                    before=FIRST_GROUP_CONTEXT_BEFORE,
                    after=FIRST_GROUP_CONTEXT_AFTER,
                )
                first_group_context = schemas.ErrorContextResult.model_validate(context)
            except Exception:
                first_group_context = None

    summary["detail_level"] = detail_level
    summary["auto_downgraded"] = False
    summary["failure_events"] = _slim_returned_events(
        returned_events, summary.get("log_file")
    )
    summary["failure_events_total"] = total
    summary["failure_events_returned"] = len(returned_events)
    summary["failure_events_truncated"] = len(returned_events) < total
    summary["first_group_context"] = first_group_context
    problem_hints = compute_problem_hints(summary, all_events)
    summary["problem_hints"] = problem_hints
    summary["native_time_unit"] = args.get("native_time_unit")
    summary["log_snapshot_id"] = log_snapshot_id
    summary["previous_log_snapshot_id"] = (
        previous_snapshot.get("snapshot_id") if previous_snapshot is not None else None
    )
    grouped_events: dict[str, list[dict]] = {}
    for event in all_events:
        grouped_events.setdefault(event["group_signature"], []).append(event)
    for group in summary.get("groups", []):
        group["xprop_priority"] = compute_xprop_priority_for_group(
            grouped_events.get(group["signature"], []),
            problem_hints.has_x,
            problem_hints.has_z,
        )

    auto_diff = None
    if (
        prev_provenance is not None
        and isinstance(prev_provenance.get("all_failure_events"), list)
        and prev_provenance.get("simulator") == simulator
        and _same_realpath(prev_provenance.get("log_path"), args["log_path"])
        and (
            prev_provenance.get("log_mtime") != log_mtime
            or prev_provenance.get("log_size") != log_size
        )
    ):
        auto_diff = diff_failure_events(
            prev_provenance["all_failure_events"],
            all_events,
        )
    summary["auto_diff"] = auto_diff

    # Spell out the concrete sweep call at the one layer where its args first
    # co-exist: the symptom (just computed) + the wave path (cached get_sim_paths).
    # Gated on both a symptom and an available wave. This is an optional
    # investigation; known interfaces may use targeted tools directly.
    summary["protocol_symptom_next_step"] = None
    if summary.get("protocol_symptom_hint"):
        sim_paths = _result_cache.get("get_sim_paths")
        matching_log = bool(sim_paths and any(
            _same_realpath(entry.path, args["log_path"])
            for entry in getattr(sim_paths, "sim_logs", [])
        ))
        wave_path = (
            sim_paths.wave_files[0].path
            if matching_log and getattr(sim_paths, "wave_files", None)
            else None
        )
        sweep_cache = _result_cache.get("sweep_handshakes")
        sweep_provenance = _result_provenance.get("sweep_handshakes")
        compatible_sweep = (
            sweep_cache
            if (
                sweep_cache is not None
                and sweep_provenance is not None
                and _same_realpath(sweep_provenance.get("wave_path"), wave_path)
            )
            else None
        )
        summary["protocol_symptom_next_step"] = _build_sweep_suggested_call(
            wave_path, compatible_sweep
        )

    validated = _enforce_output_budget(
        schemas.ParseSimLogResult.model_validate(summary),
        [
            _shrink_parse_sim_log_stage1,
            _shrink_parse_sim_log_stage2,
            _shrink_parse_sim_log_terminal,
        ],
    )
    _invalidate_downstream("parse_sim_log")
    _result_cache["parse_sim_log"] = validated
    _result_provenance["parse_sim_log"] = {
        "log_path": validated.log_file,
        "simulator": validated.simulator,
        "native_time_unit": args.get("native_time_unit"),
        "all_failure_events": all_events,
        "log_mtime": log_mtime,
        "log_mtime_ns": stat_info["mtime_ns"],
        "log_size": log_size,
        "log_snapshot_id": log_snapshot_id,
        "previous_log_snapshot_id": summary["previous_log_snapshot_id"],
    }
    return validated


def _serialize_result(result: BaseModel | dict) -> str:
    if isinstance(result, schemas.ExplainDriverResult) and result.wave_path is None:
        return json.dumps({**result.model_dump(mode="json", exclude_none=True), "wave_path": None},
                          ensure_ascii=False, indent=2)
    if isinstance(result, BaseModel):
        return result.model_dump_json(indent=2, exclude_none=True)
    return json.dumps(result, ensure_ascii=False, indent=2)


def _format_error(exc: Exception) -> schemas.ToolErrorResult:
    from src.expression_errors import ExpressionError
    from src.source_graph_archive import ArchiveError
    if isinstance(exc, ArchiveError):
        return schemas.ToolErrorResult(error=str(exc), error_code=exc.code)
    if isinstance(exc, ExpressionError):
        return schemas.ExpressionToolErrorResult.model_validate(exc.payload())
    message = str(exc)
    if isinstance(exc, FstError):
        return schemas.ToolErrorResult(
            error=message, error_code=message.split(":", 1)[0], fst_runtime=fst_runtime_info(),
        )
    if "FSDB parsing unavailable" in message:
        return schemas.ToolErrorResult.model_validate(
            {
                "error": message,
                "error_code": "fsdb_runtime_unavailable",
                "fsdb_runtime": get_fsdb_runtime_info(),
                "fallback": {
                    "supported_wave_formats": ["vcd"],
                    "action": "prefer_vcd_waveforms",
                },
            }
        )
    return schemas.ToolErrorResult.model_validate({"error": message})


# ═══════════════════════════════════════════════════════════════════
# Entry
# ═══════════════════════════════════════════════════════════════════


_STDIO_TRANSPORT_PREPARED = False


def _prepare_stdio_transport():
    """Keep MCP protocol bytes separate from native-library stdout noise.

    Verdi NPI and the native FSDB reader can write banners directly to file
    descriptor 1, bypassing Python's logging and stream redirection. A single
    non-JSON line corrupts an MCP stdio session. Preserve a private duplicate
    of the original stdout for the protocol writer, then route both native fd 1
    and ordinary Python stdout to stderr before any EDA library is opened.
    """

    global _STDIO_TRANSPORT_PREPARED
    if _STDIO_TRANSPORT_PREPARED:
        raise RuntimeError("MCP stdio transport is already prepared")

    try:
        stdout_fd = sys.stdout.fileno()
        stderr_fd = sys.stderr.fileno()
    except (AttributeError, OSError) as exc:
        raise RuntimeError("MCP stdio requires file-backed standard streams") from exc
    if stderr_fd == 1:
        raise RuntimeError("MCP stdio requires a stderr channel distinct from stdout")

    sys.stdout.flush()
    sys.stderr.flush()
    protocol_fd = os.dup(stdout_fd)
    os.set_inheritable(protocol_fd, False)
    protocol_file = os.fdopen(
        protocol_fd,
        "w",
        buffering=1,
        encoding="utf-8",
        errors="strict",
        newline="\n",
    )
    protocol_stream = anyio.wrap_file(protocol_file)
    try:
        os.dup2(stderr_fd, 1, inheritable=False)
    except Exception:
        protocol_file.close()
        raise

    sys.stdout = sys.stderr
    _STDIO_TRANSPORT_PREPARED = True
    return protocol_stream


def _client_initialization_options():
    options = app.create_initialization_options()
    exporter = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts", "export_verdi_rc.py")
    if not VERDI_RC_EXPORT:
        options.instructions += "\n\nTRACEWEAVE_VERDI_RC_EXPORT=0 disables Verdi RC export. Skip this report attachment."
    elif os.path.isfile(exporter):
        options.instructions += f"""

When writing the final debug report, export one Verdi signal RC per independent issue
with confirmed signals and a time in the selected FSDB. Group repeated occurrences.
To write under debug/, run the following command from the agent's current working directory.
{shlex.join([sys.executable, exporter])}
Send one JSON object on stdin with issue (short name), fsdb (absolute path), groups
(function names to signal lists), error_time and/or first_deviation.
Mark each signal or slice whose observed value, transition or comparison supports the
final analysis with {{"path":"tb.actual","role":"evidence"}}. Include evidence that
ruled out a competing explanation. This applies even when there is no code edit.
When the report describes code edits, include every edit site in changes. Each key
names the file, line and what changed. Its rows default to role "modified". For port
rewiring include the port and both old and new slices. For a changed case value,
mark the observed selector as "evidence" and the assigned signal as "modified".
Use role "context" for orientation-only rows in a change group. A slice is
{{"path":"tb.u.bus[1:32]","slice":[6,9]}} in declared order. If an edit has no
mapped waveform signal, keep its entry with an empty list and explain the gap.
Use integer ps or unit strings. Prefer exact fs for a proved first deviation.
Omit unknown times. Include the returned absolute rc_path and fsdb in the report.
Explain the highlight colors there. Evidence is cyan and modified signals are yellow.
Yellow takes priority for a signal or slice used in both roles.
If the local command returns status=disabled, skip the attachment.
DV opens that FSDB first and restores the RC. If export fails, report the reason."""
    return options


async def main():
    protocol_stdout = _prepare_stdio_transport()
    try:
        async with stdio_server(stdout=protocol_stdout) as (read_stream, write_stream):
            await app.run(
                read_stream, write_stream, _client_initialization_options()
            )
    finally:
        await protocol_stdout.aclose()


if __name__ == "__main__":
    asyncio.run(main())
