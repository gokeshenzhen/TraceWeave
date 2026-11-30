#!/usr/bin/env python3
"""Isolated optional-Slang worker for the internal Source Graph runtime."""

from __future__ import annotations

import argparse
import base64
import collections
from dataclasses import dataclass, replace
import importlib.metadata
import json
import os
from pathlib import Path
import re
import resource
import shlex
import stat
import sys
import tempfile
import time
from typing import Any, Mapping, Sequence


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.connectivity_ir import CoverageGap, CoverageStatus, SourceLocation  # noqa: E402
from src.cancellation import check_cancelled  # noqa: E402
from src.hdl_suffixes import (  # noqa: E402
    FRONTEND_HDL_SUFFIXES,
    VHDL_SOURCE_SUFFIXES,
)
from src.slang_connectivity_projector import (  # noqa: E402
    MAX_RECORDED_PROJECTION_GAPS,
    ProjectionDiagnostic,
    ProjectionExclusion,
    ProjectionOptions,
    SLANG_FRONTEND_NAME,
    project_slang_design,
)
from src.source_graph_contract import (  # noqa: E402
    SOURCE_GRAPH_PROJECTOR_NAME,
    SOURCE_GRAPH_PROJECTOR_SCHEMA_VERSION,
    SourceGraphArtifactBuildRequest,
    SourceGraphArtifactScopeReceipt,
    SourceGraphBuildRequest,
)
from src.source_graph_runtime import (  # noqa: E402
    InternalBuildBlocker,
    PrepareStatus,
    SOURCE_GRAPH_WORKER_PROTOCOL_VERSION,
    WorkerResourceMetrics,
)


_FRONTEND_HDL_SUFFIXES = FRONTEND_HDL_SUFFIXES
_VHDL_SUFFIXES = VHDL_SOURCE_SUFFIXES


def _read_rss_kib() -> tuple[int | None, int | None]:
    """Read the current executable's RSS and peak in KiB.

    Linux VmHWM belongs to the current address space. ru_maxrss can retain a
    parent's pre-exec high water mark, so it is only a conservative fallback
    when the address-space peak is unavailable (not proof of post-exec usage).
    """
    current = peak = None
    try:
        with open("/proc/self/status", encoding="utf-8") as stream:
            for line in stream:
                parts = line.split()
                if len(parts) != 3 or parts[0] not in {"VmRSS:", "VmHWM:"} or parts[2] != "kB":
                    continue
                try:
                    value = int(parts[1])
                except ValueError:
                    continue
                if value < 0:
                    continue
                if parts[0] == "VmRSS:":
                    current = value
                else:
                    peak = value
    except (OSError, ValueError, IndexError):
        pass
    if peak is None:
        try:
            peak = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
            if peak < 0:
                peak = None
            elif sys.platform == "darwin":
                peak = (peak + 1023) // 1024
        except (ValueError, OSError):
            pass
    if current is not None and peak is not None:
        peak = max(current, peak)
    return current, peak


def _normalize_location(
    item: Mapping[str, Any], source_root: Path
) -> SourceLocation | None:
    file_name = item.get("file")
    line = item.get("line")
    if not file_name or not line:
        return None
    path = Path(str(file_name))
    try:
        normalized = path.resolve().relative_to(source_root.resolve()).as_posix()
    except (OSError, ValueError):
        normalized = path.as_posix()
    return SourceLocation(
        file=normalized,
        line=int(line),
        column=max(int(item.get("column") or 0), 0),
    )


def _projection_diagnostics(
    payload: Mapping[str, Any], source_root: Path
) -> tuple[ProjectionDiagnostic, ...]:
    return tuple(
        ProjectionDiagnostic(
            code=str(item["code"]),
            severity=str(item["severity"]),
            message=str(item["message"]),
            location=_normalize_location(item, source_root),
            constructs=("frontend_diagnostic",),
            scopes=("*",),
        )
        for item in payload.get("items", ())
    )


def _gap_label(value: str) -> str:
    label = re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")
    if not label or not label[0].isalpha():
        label = "gap_" + label
    return label[:120]


def _frontend_args(
    request: SourceGraphBuildRequest | SourceGraphArtifactBuildRequest,
) -> list[str]:
    source_identity = (
        request.identity
        if isinstance(request, SourceGraphBuildRequest)
        else request.source
    )
    manifest = source_identity.compile_inputs
    artifact_identity = (
        request.artifact_identity
        if isinstance(request, SourceGraphBuildRequest)
        else request.identity
    )
    semantic_context = artifact_identity.semantic_context
    compile_projection = (
        semantic_context.compile_projection
        if semantic_context is not None
        else artifact_identity.compile_projection
    )
    ordered_inputs = (
        compile_projection.ordered_inputs
        if compile_projection is not None
        else manifest.ordered_inputs
    )
    result = [
        *manifest.ordered_options,
        *(
            path
            for path in ordered_inputs
            if Path(path).suffix.lower() in _FRONTEND_HDL_SUFFIXES
        ),
    ]
    # A dependency-closure build compiles every proved top/bind definition but
    # elaborates only the hierarchy-selected design top.  Full-manifest calls
    # retain the historical all-top replay for compatibility.
    tops = (
        (request.scope.top,)
        if compile_projection is not None
        else manifest.ordered_tops or (request.scope.top,)
    )
    for top in tops:
        result.extend(["--top", top])
    return result


def _worker_metrics(
    *,
    wall_started: float,
    cpu_started: float,
    rss_start: int | None,
    ir_bytes: int = 0,
    frontend_launch_count: int | None = 1,
    semantic_session_hit_count: int = 0,
    semantic_session_miss_count: int = 0,
    semantic_session_restart_count: int = 0,
    semantic_session_eviction_count: int = 0,
) -> WorkerResourceMetrics:
    rss_end, rss_peak = _read_rss_kib()
    return WorkerResourceMetrics(
        wall_time_ms=(time.perf_counter() - wall_started) * 1000,
        cpu_time_ms=(time.process_time() - cpu_started) * 1000,
        rss_start_kib=rss_start,
        rss_peak_kib=rss_peak,
        rss_end_kib=rss_end,
        ir_bytes=ir_bytes,
        frontend_launch_count=frontend_launch_count,
        semantic_session_hit_count=semantic_session_hit_count,
        semantic_session_miss_count=semantic_session_miss_count,
        semantic_session_restart_count=semantic_session_restart_count,
        semantic_session_eviction_count=semantic_session_eviction_count,
    )


def _failure_payload(
    status: PrepareStatus,
    blocker: InternalBuildBlocker,
    metrics: WorkerResourceMetrics,
) -> dict[str, Any]:
    return {
        "protocol_version": SOURCE_GRAPH_WORKER_PROTOCOL_VERSION,
        "status": status.value,
        "blocker": blocker.to_dict(include_message=True),
        "metrics": metrics.to_dict(),
        "fallback_used": False,
    }


def _projection_blocker_code(exc):
    from src.slang_hierarchy_projection import HierarchyProjectionLimit
    if isinstance(exc, HierarchyProjectionLimit):
        return exc.reason
    return ('semantic_scope_budget_exceeded' if type(exc).__name__ == '_SemanticScopeLimit'
            else 'frontend_build_failed')


@dataclass
class SemanticFrontendSession:
    """Worker-local Slang state; never imported into the MCP parent process."""

    driver: Any
    compilation: Any
    root: Any
    diagnostic_payload: Mapping[str, Any]
    frontend_version: str


def _configure_driver(driver_module: Any, frontend_args: Sequence[str]) -> Any:
    """Configure Slang without importing the repository-only spike harness."""

    driver = driver_module.Driver()
    driver.addStandardArgs()
    options = driver_module.CommandLineOptions()
    options.ignoreProgramName = True
    options.expandEnvVars = True
    options.supportsComments = True
    command = shlex.join(list(frontend_args))
    parsed = bool(driver.parseCommandLine(command, options))
    processed = bool(driver.processOptions()) if parsed else False
    errors = list(driver.sourceLoader.errors)
    if not parsed or not processed or errors:
        raise RuntimeError(
            "frontend rejected translated options: "
            + json.dumps(
                {"parsed": parsed, "processed": processed, "errors": errors},
                ensure_ascii=False,
            )
        )
    return driver


def _diagnostic_location(source_manager: Any, location: Any) -> dict[str, Any]:
    try:
        file_name = str(source_manager.getFileName(location))
        line = int(source_manager.getLineNumber(location))
        column = int(source_manager.getColumnNumber(location))
    except Exception:
        return {"file": None, "line": None, "column": None}
    if file_name:
        path = Path(file_name)
        if not path.is_absolute():
            candidate = (Path.cwd() / path).resolve()
            if candidate.exists():
                file_name = str(candidate)
    return {"file": file_name or None, "line": line, "column": column}


def _diagnostic_code_name(code: Any) -> str:
    rendered = str(code)
    if rendered.startswith("DiagCode(") and rendered.endswith(")"):
        return rendered[len("DiagCode(") : -1]
    return rendered


def _diagnostics_payload(
    driver: Any,
    diagnostics: Sequence[Any],
) -> dict[str, Any]:
    """Return the bounded diagnostic receipt used by the production worker."""

    engine = driver.diagEngine
    source_manager = driver.sourceManager
    by_severity: collections.Counter[str] = collections.Counter()
    by_code: collections.Counter[str] = collections.Counter()
    blocking_items: list[dict[str, Any]] = []
    warning_items: list[dict[str, Any]] = []
    suppressed_items: list[dict[str, Any]] = []
    suppressed_unknown = 0
    for diagnostic in diagnostics:
        code = _diagnostic_code_name(diagnostic.code)
        try:
            severity = engine.getSeverity(
                diagnostic.code, diagnostic.location
            ).name
        except Exception:
            severity = "Unknown"
        by_severity[severity] += 1
        by_code[code] += 1
        option = engine.getOptionName(diagnostic.code)
        if option == "unknown-sys-name" and severity == "Ignored":
            suppressed_unknown += 1
        if severity in {"Error", "Fatal", "Warning"} or option == "unknown-sys-name":
            item = {
                "code": code,
                "option": option or None,
                "severity": severity,
                "message": engine.formatMessage(diagnostic),
                **_diagnostic_location(source_manager, diagnostic.location),
            }
            if severity in {"Error", "Fatal"}:
                blocking_items.append(item)
            elif severity == "Warning":
                warning_items.append(item)
            else:
                suppressed_items.append(item)
    blocking = by_severity["Error"] + by_severity["Fatal"]
    candidate_count = len(blocking_items) + len(warning_items) + len(suppressed_items)
    items = [*blocking_items, *warning_items, *suppressed_items][:100]
    return {
        "total": len(diagnostics),
        "blocking_error_count": blocking,
        "by_effective_severity": dict(sorted(by_severity.items())),
        "by_code": dict(sorted(by_code.items())),
        "items": items,
        "items_truncated": len(items) < candidate_count,
        "item_ordering": "Error/Fatal, then Warning, then suppressed unknown-system",
        "explicitly_suppressed_unknown_system_count": suppressed_unknown,
        "suppression_receipt": {
            "option": "-Wno-unknown-sys-name",
            "scope": "external simulator runtime hooks only",
            "not_modeled": "DPI/system-task behavior",
        },
    }


def create_semantic_frontend_session(
    request: SourceGraphArtifactBuildRequest,
    *,
    driver_module: Any,
    frontend_version: str,
) -> SemanticFrontendSession:
    """Parse and elaborate one bounded semantic context."""

    driver = _configure_driver(driver_module, _frontend_args(request))
    if not driver.parseAllSources():
        raise RuntimeError("Driver.parseAllSources returned false")
    compilation = driver.createCompilation()
    root = compilation.getRoot()
    diagnostics = list(compilation.getAllDiagnostics())
    return SemanticFrontendSession(
        driver=driver,
        compilation=compilation,
        root=root,
        diagnostic_payload=_diagnostics_payload(driver, diagnostics),
        frontend_version=frontend_version,
    )


def _refresh_class_projection_diagnostics(session, request, projection, source_root):
    """Reconcile the observed post-projection class diagnostic snapshot.

    Inventory completeness and base resolution do not imply SDK diagnostics.
    The original missing-base fixture observed zero before and after this
    call. Refresh only the explicit class capability within the same worker;
    never invent an error, reproject or construct a default specialization.
    Ordinary connectivity and file-only projection paths are unchanged.
    """
    ir, receipt = projection.ir, projection.receipt.to_dict()
    search = request.scope.semantic_search
    if (search is None or search.purpose != 'source_catalog'
            or 'class_inheritance' not in search.source_capabilities):
        return ir, receipt
    check_cancelled()
    before = session.diagnostic_payload
    current = _diagnostics_payload(session.driver, list(session.compilation.getAllDiagnostics()))
    check_cancelled()
    if (current['total'] < before['total']
            or current['blocking_error_count'] < before['blocking_error_count']):
        raise ValueError('class diagnostic observation regressed within one semantic session')
    session.diagnostic_payload = current
    metadata = dict(ir.metadata)
    metadata.pop('source_class_diagnostics_v1', None)
    catalog = json.loads(metadata['source_catalog_v1'])
    retained_bytes = catalog['coordinate_bytes']
    # Reserve a fixed envelope for counts/status only. Diagnostic messages
    # belong in bounded coverage rows, never a second metadata copy.
    marker_reserved = retained_bytes + 2048 <= search.source_max_bytes
    if marker_reserved:
        retained_bytes += 2048
    gaps = list(ir.coverage.gaps)
    added_gaps, omitted_gaps = 0, False
    if current['blocking_error_count']:
        classes = catalog['classes']
        classes['gaps'] = sorted(set(classes['gaps']) | {'source_class_frontend_diagnostics'})
        classes['complete'] = False
        for row in catalog['files'].values():
            check_cancelled()
            for field in ('inventory_gaps', 'import_gaps', 'usage_gaps'):
                row[field] = sorted(set(row[field]) | {'source_catalog_frontend_diagnostics'})
            row['gaps'] = sorted(set(row['inventory_gaps'] + row['import_gaps'] + row['usage_gaps']))
            row['complete'] = False
            # Positive imports/usage survive; no incomplete domain may become
            # a complete false predicate after new blocking diagnostics.
            for field in ('has_uvm_import', 'uses_uvm'):
                if row[field] is False:
                    row[field] = None
        diagnostics = _projection_diagnostics(current, source_root)
        omitted_gaps |= current['blocking_error_count'] > sum(item.blocking for item in diagnostics)
        known = set(gaps)
        for diagnostic in diagnostics:
            check_cancelled()
            if not diagnostic.blocking:
                continue
            gap = CoverageGap(code='frontend_diagnostic:' + diagnostic.code,
                message=diagnostic.message, impact=CoverageStatus.INCONCLUSIVE,
                constructs=diagnostic.constructs, scopes=diagnostic.scopes,
                location=diagnostic.location)
            if gap not in known:
                known.add(gap)
                added_gaps += 1
                size = 512 + 4 * (len(gap.code) + len(gap.message) +
                                  (len(gap.location.file) if gap.location else 0))
                if (len(gaps) < MAX_RECORDED_PROJECTION_GAPS
                        and retained_bytes + size <= search.source_max_bytes):
                    gaps.append(gap)
                    retained_bytes += size
                else:
                    omitted_gaps = True
    catalog['coordinate_bytes'] = retained_bytes
    metadata['source_catalog_v1'] = json.dumps(catalog, sort_keys=True)
    if marker_reserved:
        metadata['source_class_diagnostics_v1'] = json.dumps(dict(
            observation='post_class_binding', initial_total=before['total'],
            initial_blocking=before['blocking_error_count'], total=current['total'],
            blocking=current['blocking_error_count'],
            details_status='truncated' if omitted_gaps else 'complete'), sort_keys=True)
    coverage = replace(ir.coverage, gaps=tuple(gaps),
        status=CoverageStatus.INCONCLUSIVE if current['blocking_error_count'] else ir.coverage.status,
        diagnostic_count=current['total'], blocking_diagnostic_count=current['blocking_error_count'])
    receipt['projection_gap_count'] += added_gaps
    receipt['projection_gaps_truncated'] |= omitted_gaps
    return replace(ir, coverage=coverage, metadata=tuple(sorted(metadata.items()))), receipt


def project_semantic_frontend_session(
    session: SemanticFrontendSession,
    request: SourceGraphArtifactBuildRequest,
) -> tuple[bytes, str, SourceGraphArtifactScopeReceipt, Mapping[str, Any]]:
    """Project one narrow deterministic artifact from a prepared root."""

    identity = request.source
    source_root = Path.cwd()
    manifest = identity.compile_inputs
    semantic_context = request.identity.semantic_context
    compile_projection = (
        semantic_context.compile_projection
        if semantic_context is not None
        else request.identity.compile_projection
    )
    projected_inputs = (
        compile_projection.ordered_inputs
        if compile_projection is not None
        else manifest.ordered_inputs
    )
    frontend_inputs = tuple(
        path
        for path in projected_inputs
        if Path(path).suffix.lower() in _FRONTEND_HDL_SUFFIXES
    )
    vhdl_inputs = tuple(
        path
        for path in manifest.ordered_inputs
        if Path(path).suffix.lower() in _VHDL_SUFFIXES
    )
    exclusion_codes = set(request.scope.coverage_boundary.objective_exclusions)
    if semantic_context is not None:
        exclusion_codes.update(
            semantic_context.scope.coverage_boundary.objective_exclusions
        )
    exclusions = tuple(
        ProjectionExclusion(
            code=code,
            message=f"objective exclusion retained by build contract: {code}",
            impact=CoverageStatus.INCONCLUSIVE,
            scopes=("*",),
            constructs=(code,),
        )
        for code in sorted(exclusion_codes)
    )
    if vhdl_inputs and "opaque_vhdl_boundary" not in {
        item.code for item in exclusions
    }:
        exclusions = (
            *exclusions,
            ProjectionExclusion(
                code="opaque_vhdl_boundary",
                message=(
                    "VHDL source is retained in build identity but projected "
                    "as an opaque mixed-language boundary"
                ),
                impact=CoverageStatus.INCONCLUSIVE,
                scopes=("*",),
                constructs=("vhdl", "mixed_language_boundary"),
            ),
        )
    diagnostic_payload = session.diagnostic_payload
    full_design = request.scope.semantic_search is not None and request.scope.semantic_search.purpose == "full_design"
    projection = project_slang_design(
        root=session.root,
        source_manager=session.driver.sourceManager,
        frontend_version=session.frontend_version,
        options=ProjectionOptions(
            source_root=source_root,
            files_total=len(manifest.ordered_inputs),
            files_projected=sum(
                Path(path).expanduser().is_file() for path in frontend_inputs
            ),
            diagnostics=_projection_diagnostics(diagnostic_payload, source_root),
            diagnostic_total=int(diagnostic_payload["total"]),
            blocking_diagnostic_total=int(
                diagnostic_payload["blocking_error_count"]
            ),
            exclusions=exclusions,
            focus_instance_paths=() if full_design else request.scope.coverage_boundary.instance_paths,
            assignment_instance_paths=() if full_design else request.scope.projection_instance_paths,
            semantic_search=None if full_design else request.scope.semantic_search,
            full_design=full_design,
            metadata=(
                (
                    "runtime",
                    (
                        "phase5_semantic_context"
                        if semantic_context is not None
                        else "phase3b_bounded_artifact"
                    ),
                ),
                ("scope_contract", request.contract_version),
            ),
        ),
    )
    ir, projection_receipt = _refresh_class_projection_diagnostics(session, request, projection, source_root)
    if full_design:
        # Keep diagnostic counts, severity, locations and truncation with the immutable graph.
        missing = sorted(set(manifest.ordered_tops) - set(ir.top_instances))
        if missing:
            from dataclasses import replace
            from .connectivity_ir import CoverageGap
            gap = CoverageGap("top_not_elaborated", "Requested top was not elaborated",
                              CoverageStatus.INCONCLUSIVE, scopes=tuple(missing))
            ir = replace(ir, coverage=replace(ir.coverage, status=CoverageStatus.INCONCLUSIVE,
                                               gaps=(*ir.coverage.gaps, gap)))
        projection_receipt = {**projection_receipt, "frontend_diagnostics": diagnostic_payload,
                              "requested_tops": list(manifest.ordered_tops), "failed_tops": missing}
    serialized = ir.to_json_bytes()
    gap_codes = {_gap_label(gap.code) for gap in ir.coverage.gaps}
    if ir.coverage.status is not CoverageStatus.COMPLETE and not gap_codes:
        gap_codes.add("coverage_incomplete_without_detailed_gap")
    scope_receipt = SourceGraphArtifactScopeReceipt(
        scope=request.scope,
        coverage_status=ir.coverage.status,
        gap_codes=tuple(sorted(gap_codes)),
    )
    return (
        serialized,
        ir.fingerprint_sha256(),
        scope_receipt,
        projection_receipt,
    )


def execute_build(request: SourceGraphArtifactBuildRequest) -> dict[str, Any]:
    """Build a focused Connectivity IR; imports pyslang only in this process."""

    wall_started = time.perf_counter()
    cpu_started = time.process_time()
    rss_start, _ = _read_rss_kib()
    identity = request.source
    if request.identity.worker_protocol_version != SOURCE_GRAPH_WORKER_PROTOCOL_VERSION:
        return _failure_payload(
            PrepareStatus.DEPENDENCY_BLOCKED,
            InternalBuildBlocker(
                code="worker_protocol_identity_mismatch",
                stage="frontend_import",
            ),
            _worker_metrics(
                wall_started=wall_started,
                cpu_started=cpu_started,
                rss_start=rss_start,
            ),
        )
    if identity.frontend_name != SLANG_FRONTEND_NAME:
        return _failure_payload(
            PrepareStatus.DEPENDENCY_BLOCKED,
            InternalBuildBlocker(
                code="frontend_identity_unsupported",
                stage="frontend_import",
            ),
            _worker_metrics(
                wall_started=wall_started,
                cpu_started=cpu_started,
                rss_start=rss_start,
            ),
        )
    if (
        identity.projector_name != SOURCE_GRAPH_PROJECTOR_NAME
        or identity.projector_version != SOURCE_GRAPH_PROJECTOR_SCHEMA_VERSION
        or identity.projector_schema_version != SOURCE_GRAPH_PROJECTOR_SCHEMA_VERSION
    ):
        return _failure_payload(
            PrepareStatus.DEPENDENCY_BLOCKED,
            InternalBuildBlocker(
                code="projector_version_mismatch",
                stage="frontend_import",
            ),
            _worker_metrics(
                wall_started=wall_started,
                cpu_started=cpu_started,
                rss_start=rss_start,
            ),
        )
    try:
        from pyslang import driver as driver_module

        version = importlib.metadata.version("pyslang")
    except Exception as exc:
        return _failure_payload(
            PrepareStatus.DEPENDENCY_BLOCKED,
            InternalBuildBlocker(
                code="frontend_unavailable",
                stage="frontend_import",
                message=f"{type(exc).__name__}: {exc}",
            ),
            _worker_metrics(
                wall_started=wall_started,
                cpu_started=cpu_started,
                rss_start=rss_start,
            ),
        )

    if version != identity.frontend_version:
        return _failure_payload(
            PrepareStatus.DEPENDENCY_BLOCKED,
            InternalBuildBlocker(
                code="frontend_version_mismatch",
                stage="frontend_import",
                message=(f"expected {identity.frontend_version}, found {version}"),
            ),
            _worker_metrics(
                wall_started=wall_started,
                cpu_started=cpu_started,
                rss_start=rss_start,
            ),
        )

    try:
        session = create_semantic_frontend_session(
            request,
            driver_module=driver_module,
            frontend_version=version,
        )
        (
            serialized,
            ir_fingerprint_sha256,
            scope_receipt,
            projection_receipt,
        ) = project_semantic_frontend_session(session, request)
    except Exception as exc:
        return _failure_payload(
            PrepareStatus.BUILD_FAILED,
            InternalBuildBlocker(
                code=_projection_blocker_code(exc),
                stage="projection",
                message=f"{type(exc).__name__}: {exc}",
            ),
            _worker_metrics(
                wall_started=wall_started,
                cpu_started=cpu_started,
                rss_start=rss_start,
            ),
        )

    metrics = _worker_metrics(
        wall_started=wall_started,
        cpu_started=cpu_started,
        rss_start=rss_start,
        ir_bytes=len(serialized),
    )
    return {
        "protocol_version": SOURCE_GRAPH_WORKER_PROTOCOL_VERSION,
        "status": PrepareStatus.READY.value,
        "ir_json_base64": base64.b64encode(serialized).decode("ascii"),
        "ir_fingerprint_sha256": ir_fingerprint_sha256,
        "scope_receipt": scope_receipt.to_dict(),
        "projection_receipt": projection_receipt,
        "metrics": metrics.to_dict(),
        "fallback_used": False,
    }


def _read_request(path: Path) -> SourceGraphArtifactBuildRequest:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, Mapping):
        raise ValueError("worker request must be an object")
    if payload.get("protocol_version") != SOURCE_GRAPH_WORKER_PROTOCOL_VERSION:
        raise ValueError("worker protocol version mismatch")
    request = payload.get("request")
    if not isinstance(request, Mapping):
        raise ValueError("worker request payload is missing")
    return SourceGraphArtifactBuildRequest.from_dict(request)


def _write_response(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary_path = Path(temporary)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary_path, stat.S_IRUSR | stat.S_IWUSR)
        os.replace(temporary_path, path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--request", type=Path, required=True)
    parser.add_argument("--response", type=Path, required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_argument_parser().parse_args(argv)
    try:
        request = _read_request(args.request)
        payload = execute_build(request)
    except Exception as exc:
        payload = _failure_payload(
            PrepareStatus.INVALID_RESPONSE,
            InternalBuildBlocker(
                code="worker_request_invalid",
                stage="worker_request",
                message=f"{type(exc).__name__}: {exc}",
            ),
            WorkerResourceMetrics(),
        )
    _write_response(args.response, payload)
    return 0 if payload["status"] == PrepareStatus.READY.value else 2


if __name__ == "__main__":
    raise SystemExit(main())
