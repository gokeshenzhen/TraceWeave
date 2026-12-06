"""Content-addressed full-design archives. Only relative members are persisted."""
from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
import asyncio
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import time

from config import _default_cache_root
from .compile_input_capture import CaptureAborted
from .connectivity_ir import ConnectivityIR
from .connectivity_query import ConnectivityQueryEngine
from .source_graph_contract import (
    SourceGraphArtifactIdentity, SourceGraphArtifactScopeReceipt, SourceGraphBuildKey,
    compute_source_graph_artifact_key,
)

FORMAT = 1
MAX_BODY = 512 * 1024 * 1024


class ArchiveError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _checked(path, digest, length, maximum=MAX_BODY):
    if type(length) is not int or not 0 <= length <= maximum or path.stat().st_size != length:
        raise ArchiveError("source_graph_archive_size_mismatch")
    raw = path.read_bytes()
    if sha(raw) != digest:
        raise ArchiveError("source_graph_archive_digest_mismatch")
    return raw


def _write(path, raw):
    if len(raw) > MAX_BODY:
        raise ArchiveError("source_graph_archive_size_mismatch")
    with path.open("xb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    return dict(bytes=len(raw), sha256=sha(raw))


@dataclass(frozen=True)
class ArchiveBuild:
    context: object
    directory: Path
    design_id: str
    rebuild: bool

    @classmethod
    def from_context(cls, context, manifest, args):
        if not manifest.complete or not context.include_resolution_complete or not context.snapshot.complete:
            return None
        logs = {os.path.realpath(p) for p in context.ordered_compile_logs}
        content = [(r.path, r.sha256) for r in context.snapshot.records if r.path not in logs]
        design_id = sha(encode(dict(simulator=context.simulator, inputs=manifest.ordered_inputs,
            options=manifest.ordered_options, tops=manifest.ordered_tops, selected_top=context.selected_top,
            content=sorted(content), includes=[(r.candidates, r.selected) for r in context.include_resolutions],
            environment=context.replay_environment)))
        parent = args.get("source_graph_out_dir") or _default_cache_root() / "source_graph/archives"
        return cls(context, Path(parent).expanduser().resolve() / design_id, design_id,
                   args.get("rebuild_source_graph", False))

    @asynccontextmanager
    async def locked(self, key, checkpoint):
        def create():
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            return (self.directory / (key + ".lock")).open("a+b")
        stream = await asyncio.to_thread(create)
        try:
            while True:
                checkpoint()
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(.025)
            yield
        finally:
            stream.close()

    def lookup(self, key):
        pointer = self.directory / (key + ".ref")
        if not pointer.exists():
            return None
        artifact = pointer.read_text().strip()
        if not re.fullmatch("[0-9a-f]{64}", artifact):
            raise ArchiveError("source_graph_archive_reference_invalid")
        entry = open_archive(self.directory / artifact / "manifest.json")
        if entry.archive["design_id"] != self.design_id or entry.archive["lookup_key"] != key:
            raise ArchiveError("source_graph_archive_identity_mismatch")
        return entry

    def publish(self, entry, projection, checkpoint, deadline):
        ir = entry.ir
        if not ir.instances or not any(d.signals or d.ports or d.assignments for d in ir.definitions):
            raise ArchiveError("source_graph_archive_no_queryable_structure")
        stage = Path(tempfile.mkdtemp(dir=self.directory, prefix=".stage-"))
        key = entry.build_key.digest
        try:
            (stage / "ir").mkdir()
            from .source_graph_archive_index import INDEX_THRESHOLD, ROWS, write_records, scan_records, save_index
            payload = json.loads(entry.ir_json_bytes)
            index = None
            if entry.ir_bytes >= INDEX_THRESHOLD:
                body_name = ROWS
                body = write_records(stage / ROWS, payload)
                index = scan_records(stage / ROWS, body)
            else:
                body_name = "ir/graph.json"
                body = _write(stage / body_name, entry.ir_json_bytes)
            coverage = payload["coverage"]
            diagnostics = dict(projection or {})
            skipped = {name: diagnostics.get(name, 0) for name in
                       ("skipped_unelaborated_members", "skipped_assignments", "skipped_bindings")}
            summary = dict(requested_tops=diagnostics.get("requested_tops", []), successful_tops=list(ir.top_instances),
                           failed_tops=diagnostics.get("failed_tops", []), skipped_by_reason=skipped,
                           skipped_member_lower_bound=sum(skipped.values()),
                           details_truncated=bool(diagnostics.get("projection_gaps_truncated") or
                                                  diagnostics.get("frontend_diagnostics", {}).get("items_truncated")),
                           source_snippets="not_archived")
            from .compile_dependency_diagnostics import frontend_dependencies
            dependencies = frontend_dependencies(ir.coverage.gaps)
            if dependencies:
                summary["missing_dependencies"] = dependencies
            if self.context.dependency_evidence:
                summary["compile_evidence"] = self.context.dependency_evidence
            diagnostics.update(coverage=coverage, **summary)
            diagnostic_file = _write(stage / "diagnostics.json", encode(diagnostics))
            core = dict(format=FORMAT, design_id=self.design_id, lookup_key=key,
                        simulator=self.context.simulator, artifact_identity=entry.artifact_identity.to_dict(),
                        scope_receipt=entry.artifact_scope_receipt.to_dict(),
                        ir_fingerprint=entry.ir_fingerprint_sha256, tops=list(ir.top_instances),
                        coverage="complete" if ir.coverage.status.value == "complete" else "partial",
                        diagnostics_summary=summary, files={body_name: body, "diagnostics.json": diagnostic_file})
            if index is not None:
                core["index_sha256"] = sha(index)
            artifact = sha(encode(core))
            target = self.directory / artifact
            # Provenance belongs to the observation; source identity excludes the log.
            log_paths = {os.path.realpath(p) for p in self.context.ordered_compile_logs}
            provenance = [(r.path, r.sha256) for r in self.context.snapshot.records if r.path in log_paths]
            manifest = dict(core, artifact_id=artifact, compile_logs=provenance)
            manifest["manifest_sha256"] = sha(encode(manifest))
            _write(stage / "manifest.json", encode(manifest))
            if not self.context.current(timeout_sec=max(.001, deadline - time.monotonic())):
                raise CaptureAborted("input_changed")
            if target.exists():
                open_archive(target / "manifest.json")
            ref = stage / "new.ref"
            _write(ref, artifact.encode())
            if index is not None:
                save_index(artifact, index)
            checkpoint()
            created = not target.exists()
            if created:
                ref = stage.parent / (stage.name + ".ref")
                os.replace(stage / "new.ref", ref)
                try:
                    os.rename(stage, target)
                except BaseException:
                    ref.unlink(missing_ok=True)
                    raise
            try:
                os.replace(ref, self.directory / (key + ".ref"))
            except BaseException:
                if created:
                    shutil.rmtree(target)
                    ref.unlink(missing_ok=True)
                raise
            return replace(entry, archive=_receipt(manifest, target / "manifest.json"))
        finally:
            shutil.rmtree(stage, ignore_errors=True)


def _receipt(manifest, path):
    return dict(source_graph_path=str(path), design_id=manifest["design_id"],
                artifact_id=manifest["artifact_id"], lookup_key=manifest["lookup_key"],
                archive_coverage=manifest["coverage"], tops=manifest["tops"], simulator=manifest["simulator"],
                compile_logs=manifest["compile_logs"], diagnostics=manifest.get("diagnostics_summary", {}), index_recovery_count=0)


def open_archive(path, top_hint=None):
    """Validate the historical manifest and the exact body used by this reader."""
    from .source_graph_runtime import SourceGraphCacheEntry
    path = Path(path)
    if not path.is_absolute():
        raise ArchiveError("source_graph_archive_absolute_path_required")
    try:
        if path.stat().st_size > 16 * 1024 * 1024:
            raise ArchiveError("source_graph_archive_manifest_invalid")
        manifest = json.loads(path.read_bytes())
        if manifest["format"] != FORMAT:
            raise ArchiveError("source_graph_archive_version_unsupported")
        if sha(encode({k: v for k, v in manifest.items() if k != "manifest_sha256"})) != manifest["manifest_sha256"]:
            raise ArchiveError("source_graph_archive_manifest_invalid")
        core = {k: v for k, v in manifest.items() if k not in {"artifact_id", "compile_logs", "manifest_sha256"}}
        if sha(encode(core)) != manifest["artifact_id"]:
            raise ArchiveError("source_graph_archive_manifest_invalid")
        if top_hint and top_hint not in manifest["tops"]:
            raise ArchiveError("source_graph_archive_top_mismatch")
        def member(name):
            spec = manifest["files"][name]
            return _checked(path.parent / name, spec["sha256"], spec["bytes"])
        json.loads(member("diagnostics.json"))
        identity = SourceGraphArtifactIdentity.from_dict(manifest["artifact_identity"])
        from .source_graph_contract import SOURCE_GRAPH_PROJECTOR_SCHEMA_VERSION
        if identity.source.projector_schema_version != SOURCE_GRAPH_PROJECTOR_SCHEMA_VERSION:
            raise ArchiveError("source_graph_archive_version_unsupported")
        receipt = SourceGraphArtifactScopeReceipt.from_dict(manifest["scope_receipt"])
        key = compute_source_graph_artifact_key(identity)
        if (key.digest != manifest["lookup_key"] or not key.cross_request_reusable
                or receipt.scope != identity.scope or not receipt.scope.semantic_search
                or receipt.scope.semantic_search.purpose != "full_design"):
            raise ArchiveError("source_graph_archive_identity_mismatch")
        info = _receipt(manifest, path)
        if "index_sha256" in manifest:
            from .source_graph_archive_index import read_index, ROWS
            engine, info["index_recovery_count"], retained = read_index(path.parent, manifest)
            ir, raw, size = engine.ir, b"", manifest["files"][ROWS]["bytes"]
        else:
            raw = member("ir/graph.json")
            if sha(raw) != manifest["ir_fingerprint"]:
                raise ArchiveError("source_graph_archive_identity_mismatch")
            ir = ConnectivityIR.from_json_bytes(raw)
            engine = ConnectivityQueryEngine(ir)
            size = retained = len(raw)
        if list(ir.top_instances) != manifest["tops"] or ir.coverage.status != receipt.coverage_status:
            raise ArchiveError("source_graph_archive_coverage_mismatch")
        return SourceGraphCacheEntry(SourceGraphBuildKey(key.digest, key.build_semantics_digest,
            key.scope_digest, True, ()), receipt, receipt, ir, engine,
            raw, manifest["ir_fingerprint"], size, retained, identity, archive=info)
    except ArchiveError:
        raise
    except FileNotFoundError as exc:
        raise ArchiveError("source_graph_archive_missing") from exc
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ArchiveError("source_graph_archive_invalid") from exc
