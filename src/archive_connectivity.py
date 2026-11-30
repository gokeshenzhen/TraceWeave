"""Explicit historical selector and request-local archived connectivity services."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .source_graph_archive import ArchiveError, open_archive
from .source_graph_backend import SourceGraphConnectivityBackend

TOOLS = frozenset({"explain_signal_driver", "find_signal_loads", "trace_signal_path", "trace_x_source"})
CONTROLS = {"source_graph_path", "source_graph_out_dir", "rebuild_source_graph"}
IDENTITIES = {"compile_log", "supplementary_compile_logs", "design_handle", "kdb_path",
              "compile_context", "handle", "hierarchy_handle", "snapshot_sha256",
              "source_snapshot_sha256", "compile_log_identity_sha256", "retry_npi"}


def validate(args):
    for name in ("source_graph_path", "source_graph_out_dir"):
        if name in args and (not isinstance(args[name], str) or not args[name].strip()):
            raise ArchiveError("source_graph_archive_invalid_path")
    if "rebuild_source_graph" in args and type(args["rebuild_source_graph"]) is not bool:
        raise ArchiveError("source_graph_archive_invalid_rebuild")
    if args.get("source_graph_path") is not None:
        if IDENTITIES.intersection(args) or args.get("source_graph_out_dir") or args.get("rebuild_source_graph"):
            raise ArchiveError("source_graph_archive_selector_conflict")
        if not Path(args["source_graph_path"]).is_absolute():
            raise ArchiveError("source_graph_archive_absolute_path_required")
    elif (args.get("rebuild_source_graph") or args.get("source_graph_out_dir")) and not (
            args.get("compile_log") or args.get("design_handle")):
        raise ArchiveError("source_graph_archive_compile_inputs_required")


def archive_receipt(entry, tier, builds=0):
    info = entry.archive
    return dict(source_graph_path=info["source_graph_path"], design_id=info["design_id"],
                artifact_id=info["artifact_id"], archive_coverage=info["archive_coverage"],
                archive_status={"build": "built", "memory": "memory_hit", "disk": "disk_open"}[tier],
                full_graph_build_count=builds, index_recovery_count=info["index_recovery_count"] if tier == "disk" else 0,
                archive_diagnostics=info["diagnostics"], archive_tops=list(info["tops"]), source_log_identities=info["compile_logs"])


@dataclass
class ArchivedContext:
    entry: object
    context: dict
    snapshot: str
    compile_result: dict
    prepared = design_handle = hierarchy = None
    native_input_contract = True

    @classmethod
    def open(cls, args):
        entry = open_archive(args["source_graph_path"], args.get("top_hint"))
        tops = list(entry.ir.top_instances)
        top = args.get("top_hint") or entry.artifact_scope_receipt.scope.top
        context = dict(source_graph_path=entry.archive["source_graph_path"], top_hint=top,
                       simulator=entry.archive.get("simulator", "unknown"), compile_log=None)
        return cls(entry, context, entry.archive["artifact_id"], dict(top_modules=tops))

    def current(self):
        # Source reads are pinned immutable objects or checked blocks from this archive.
        return True

    def receipt(self):
        entry = self.entry
        return dict(adapter_status="ready", prepare_status="ready", cache_tier="disk",
                    single_artifact_provenance=True, metrics=dict(actual_build_count=0, frontend_launch_count=0),
                    coverage_status=entry.coverage_status.value, coverage_gap_codes=list(entry.artifact_scope_receipt.gap_codes),
                    final_artifact_fingerprint_sha256=self.snapshot, **archive_receipt(entry, "disk"))

    def status(self, receipt):
        return dict(simulator=self.context["simulator"], backend="source_graph", actual_backend="source_graph",
            selected_backend="source_graph", single_backend_provenance=True, source_graph=receipt,
            attempted_backends=[dict(backend="source_graph", status="success")])

    async def connectivity(self, services, operation, args, simulator):
        backend = SourceGraphConnectivityBackend(self.entry)
        if operation == "path":
            result = await services._call_signal_path_backend(backend, args=args, simulator=simulator)
        else:
            result = await services._call_public_connectivity_operation(backend, operation=operation,
                                                                        args=args, simulator=simulator)
            if operation == "driver":
                await services._attach_driver_dependencies(result, backend, args, simulator)
        receipt = self.receipt()
        services._merge_source_graph_query_receipt(receipt, result.pop("_source_graph_query_receipt"), query_wall_ms=0)
        return result, self.status(receipt)

    async def snapshot_trace(self, services, args, simulator):
        from .prepared_source_trace import PreparedTraceArtifactGuard
        from .prepared_trace_context import PreparedTraceWave
        from .source_graph_x_trace import SourceGraphTraceConnectivityBackend
        guard = PreparedTraceArtifactGuard(self.entry)
        backend = SourceGraphTraceConnectivityBackend(backend=SourceGraphConnectivityBackend(self.entry),
            guard=guard, artifact_scope=self.entry.artifact_scope_receipt.scope,
            hierarchy_result=None, artifact_fingerprint_sha256=self.snapshot)
        wave = PreparedTraceWave(args["wave_path"])
        binding = await services._bind_wave_design_root(args, simulator)
        signal = args["signal_path"]
        raw, _ = await services._run_trace_x_attempt(backend=backend, wave_path=wave.path,
            signal_path=binding.to_design(signal) if binding else signal, time_ps=services._resolve_time(args["time_ps"]),
            compile_log=None, top_hint=self.context["top_hint"], max_depth=args.get("max_depth", services.DEFAULT_X_TRACE_MAX_DEPTH),
            simulator=simulator, abort_on_backend_fallback=False, root_binding=binding,
            upstream_scope_guard=backend.require_scope, parser_observer=wave.observe)
        wave.require_current()
        raw["backend_status"] = self.status({**self.receipt(), **backend.ledger.to_dict()})
        if binding:
            raw["start_signal"] = signal
            raw["wave_design_binding"] = binding.receipt(signal)
        return services.schemas.TraceXSourceResult.model_validate(raw)
