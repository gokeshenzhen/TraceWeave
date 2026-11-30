"""Optional LSF execution for licensed Verdi/NPI operations.

The public connectivity API stays synchronous and unchanged. In ``lsf`` mode
the server runs this module in a cancellable worker thread; this transport then
submits one short-lived worker through ``bsub -K`` for either an NPI query or a
KDB build. Scheduler and worker diagnostics are reduced to fixed labels before
they leave this module. Queue names, hostnames, commands, and native license
output never enter MCP status or telemetry.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import math
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import time
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

from config import (
    KDB_BUILD_TIMEOUT_SEC,
    TRACEWEAVE_CACHE_ROOT,
    NpiExecutionConfig,
)
from . import schemas
from .cancellation import OperationCancelled, check_cancelled
from .compile_input_capture import CaptureAborted
from .compile_log_parser import parse_compile_log
from .connectivity_backend import StaticConnectivityBackend
from .kdb_anchor import KdbAnchor, KdbBindingChanged, capture_kdb_anchor, validate_query_anchor
from .verdi_backend import (
    kdb_has_elaboration_errors,
    probe_verdi_backend,
    read_kdb_elab_error_metadata,
)


_LOG = logging.getLogger(__name__)

NPI_WORKER_PROTOCOL_VERSION: Literal["5.0"] = "5.0"
NPI_EXECUTION_STATUS_KEY = "_npi_execution_status"
_MAX_REQUEST_BYTES = 1 * 1024 * 1024
# Source observations include bounded snapshots, never source bodies. Other
# operations keep their original request cap.
MAX_WORKER_REQUEST_BYTES = 16 * 1024 * 1024
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_WAIT_POLL_SEC = 0.1
_CANCEL_WAIT_SEC = 2.0
_BKILL_TIMEOUT_SEC = 5.0


class _ProtocolModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _WorkerRequestBase(_ProtocolModel):
    protocol_version: Literal["4.0", "5.0"] = NPI_WORKER_PROTOCOL_VERSION


class _ConnectivityWorkerRequestBase(_WorkerRequestBase):
    kdb_path: str = Field(min_length=1, max_length=16_384)
    top: str = Field(min_length=1, max_length=1_024)
    kdb_identity_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    kdb_identity_max_bytes: int = Field(default=16 * 1024 * 1024, ge=1, le=16 * 1024 * 1024, strict=True)


class FindDriverWorkerRequest(_ConnectivityWorkerRequestBase):
    operation: Literal["find_driver"] = "find_driver"
    signal_path: str = Field(min_length=1, max_length=16_384)
    recursive: bool = False


class DynamicStepWorkerRequest(_ConnectivityWorkerRequestBase):
    operation: Literal["dynamic_step"] = "dynamic_step"
    signal_path: str = Field(min_length=1, max_length=16_384)
    include_dependency_candidates: bool = False


class _ConsumerCandidate(_ProtocolModel):
    pin: str = Field(max_length=16_384)
    source: str | None = Field(default=None, max_length=16_384)
    target: str | None = Field(default=None, max_length=16_384)
    source_bits: list[int] | None = Field(default=None, max_length=4096)
    target_bits: list[int] | None = Field(default=None, max_length=4096)
    role: Literal["control", "clock", "reset", "set", "data"] | None = None
    mux_arm: Literal["true", "false"] | None = None
    gap: Literal["consumer_traversal_limit", "consumer_assignment_unresolved", "consumer_port_binding_unresolved",
                 "consumer_mux_arm_unresolved", "dynamic_bit_mapping_unavailable"] | None = None


class FindLoadsWorkerRequest(_ConnectivityWorkerRequestBase):
    activity_candidates: bool = False
    operation: Literal["find_loads"] = "find_loads"
    signal_path: str = Field(min_length=1, max_length=16_384)
    include_expr: bool = True
    kind_filter: list[str] | None = None


class FindPathWorkerRequest(_ConnectivityWorkerRequestBase):
    operation: Literal["find_path"] = "find_path"
    from_signal: str = Field(min_length=1, max_length=16_384)
    to_signal: str = Field(min_length=1, max_length=16_384)
    expand_assigns: bool = False


class SourceWorkerLimits(_ProtocolModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    timeout_sec: float = Field(gt=0, le=300)
    max_scopes: int = Field(ge=1, le=100000)
    max_calls: int = Field(ge=1, le=1000000)
    max_bytes: int = Field(ge=1, le=64 * 1024 * 1024)
    max_depth: int = Field(ge=1, le=256)
    max_symbols: int = Field(ge=1, le=100000)
    max_files: int = Field(ge=1, le=100000)


class HierarchySourceWorkerRequest(_ConnectivityWorkerRequestBase):
    operation: Literal["hierarchy_source"] = "hierarchy_source"
    kdb_identity_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    tool: Literal["get_tb_subtree", "find_tb_instance", "lookup_tb_files",
                  "get_tb_file_detail", "get_tb_class_hierarchy", "dump_tb_section", "resolve_packed_fields"]
    arguments: dict[str, Any]
    context_payload: dict[str, Any]
    limits: SourceWorkerLimits

    @model_validator(mode="after")
    def valid_query(self):
        from .hierarchy_source_request import validate_source_query
        validate_source_query(self.tool, self.arguments)
        return self


class NativeSourceWorkerRequest(_ConnectivityWorkerRequestBase):
    protocol_version: Literal["5.0"] = "5.0"
    operation: Literal["native_source"] = "native_source"
    kdb_identity_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    tool: Literal["get_tb_subtree", "find_tb_instance", "lookup_tb_files",
                  "get_tb_file_detail", "get_tb_class_hierarchy", "dump_tb_section", "resolve_packed_fields"]
    arguments: dict[str, Any]
    metadata_payload: dict[str, Any]
    limits: SourceWorkerLimits

    @model_validator(mode="after")
    def valid_query(self):
        from .hierarchy_source_request import validate_source_query
        from .native_query_codec import decode_native_inputs
        validate_source_query(self.tool, self.arguments)
        inputs = decode_native_inputs(self.metadata_payload)
        if inputs.selected_top != self.top or inputs.requested_kdb_path not in (None, self.kdb_path):
            raise ValueError("worker top or explicit KDB mismatch")
        return self


class StructuralScanWorkerRequest(_ConnectivityWorkerRequestBase):
    protocol_version: Literal["5.0"] = "5.0"
    operation: Literal["structural_scan"] = "structural_scan"
    kdb_identity_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    metadata_payload: dict[str, Any]
    options: dict[str, Any]
    scan_state: dict[str, Any] | None = None

    @model_validator(mode="after")
    def valid_scan(self):
        from .native_query_codec import decode_native_inputs
        from .npi_structural_lsf import validate_scan_options
        validate_scan_options(self.options)
        if self.scan_state is not None:
            from .structural_scan_continuation import validate_state
            validate_state(self.scan_state, top=self.top, root=self.options['scope'] or self.top,
                           categories=set(self.options['categories']))
        inputs = decode_native_inputs(self.metadata_payload)
        if inputs.selected_top != self.top or inputs.requested_kdb_path not in (None, self.kdb_path):
            raise ValueError("worker scan top or KDB mismatch")
        return self


class BuildKdbWorkerRequest(_WorkerRequestBase):
    operation: Literal["build_kdb"] = "build_kdb"
    compile_log: str = Field(min_length=1, max_length=16_384)
    simulator: Literal["auto", "vcs", "xcelium"] = "auto"
    cache_root: str = Field(min_length=1, max_length=16_384)
    verdi_home: str | None = Field(default=None, max_length=16_384)
    top_hint: str | None = Field(default=None, max_length=1_024)
    phase_timeout_sec: int = Field(ge=1, le=86_400)
    force_rebuild: bool = False


NpiWorkerRequest = Annotated[
    FindDriverWorkerRequest
    | DynamicStepWorkerRequest
    | FindLoadsWorkerRequest
    | FindPathWorkerRequest
    | HierarchySourceWorkerRequest
    | NativeSourceWorkerRequest
    | StructuralScanWorkerRequest
    | BuildKdbWorkerRequest,
    Field(discriminator="operation"),
]
_REQUEST_ADAPTER = TypeAdapter(NpiWorkerRequest)


class WorkerSuccess(_ProtocolModel):
    protocol_version: Literal["4.0", "5.0"] = NPI_WORKER_PROTOCOL_VERSION
    status: Literal["ok"] = "ok"
    result: dict[str, Any]
    kdb_load_quality: Literal["clean", "degraded"] | None = None


class WorkerUnavailable(_ProtocolModel):
    protocol_version: Literal["4.0", "5.0"] = NPI_WORKER_PROTOCOL_VERSION
    status: Literal["npi_unavailable"] = "npi_unavailable"
    error_code: Literal["npi_load_failed"] = "npi_load_failed"
    stage: Literal["load"] = "load"


class WorkerError(_ProtocolModel):
    protocol_version: Literal["4.0", "5.0"] = NPI_WORKER_PROTOCOL_VERSION
    status: Literal["error"] = "error"
    error_code: Literal[
        "request_invalid",
        "result_invalid",
        "worker_internal_error",
        "kdb_identity_changed",
        "kdb_identity_timeout",
        "context_identity_changed",
        "context_identity_timeout",
        "query_timeout",
        "hierarchy_source_unavailable",
    ]
    stage: Literal["request", "load", "query", "result", "response"]


class _BuildKdbWorkerResult(_ProtocolModel):
    status: Literal["cached", "rebuilt", "failed"]
    kdb_path: str | None = None
    cache_dir: str | None = None
    build_script_path: str | None = None
    vericom_log: str | None = None
    elabcom_log: str | None = None
    top: str | None = None
    hash: str | None = None
    rebuilt: bool
    phase: str | None = None
    reason: str | None = None
    returncode: int | None = None


NpiWorkerResponse = Annotated[
    WorkerSuccess | WorkerUnavailable | WorkerError,
    Field(discriminator="status"),
]
_RESPONSE_ADAPTER = TypeAdapter(NpiWorkerResponse)


@dataclass(frozen=True)
class LsfExecutionResult:
    result: dict[str, Any] | None
    scheduler_status: Literal["completed", "failed", "timed_out"]
    worker_status: Literal["completed", "npi_unavailable", "failed"]
    fallback_reason: str | None = None
    kdb_load_quality: Literal["clean", "degraded"] | None = None


class LsfNpiTransport:
    """Submit one exact Verdi/NPI request and return sanitized execution facts."""

    def __init__(
        self,
        config: NpiExecutionConfig,
        *,
        timeout_sec: int | None = None,
    ):
        self._config = config
        self._timeout_sec = timeout_sec or config.timeout_sec

    def execute(self, request: NpiWorkerRequest, *, deadline: float | None = None) -> LsfExecutionResult:
        if deadline is not None:
            if isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or not math.isfinite(deadline):
                raise ValueError("invalid local submission deadline")
            # Monotonic timestamps stay in this process. The remote request
            # carries a duration; this deadline also bounds its queue wait.
            deadline = min(deadline, time.monotonic() + self._timeout_sec)
        if not self._config.valid or self._config.mode != "lsf":
            return _failed_execution("npi_lsf_config_invalid")
        check_cancelled()
        if deadline is not None and time.monotonic() >= deadline:
            return _timed_out_execution()

        try:
            self._config.staging_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not self._config.staging_dir.is_dir():
                return _failed_execution("npi_lsf_worker_failed")
        except TimeoutError:
            raise
        except OSError:
            return _failed_execution("npi_lsf_worker_failed")

        try:
            with tempfile.TemporaryDirectory(
                prefix="request_",
                dir=str(self._config.staging_dir),
            ) as temp_dir:
                os.chmod(temp_dir, 0o700)
                if deadline is not None:
                    return self._execute_in_dir(request, Path(temp_dir), deadline=deadline)
                return self._execute_in_dir(request, Path(temp_dir))
        except (OperationCancelled, CaptureAborted, KdbBindingChanged, TimeoutError):
            raise
        except Exception as exc:  # noqa: BLE001
            _LOG.warning(
                "LSF NPI transport failed before completion (%s)",
                type(exc).__name__,
            )
            return _failed_execution("npi_lsf_worker_failed")

    def _execute_in_dir(
        self,
        request: NpiWorkerRequest,
        temp_dir: Path,
        *,
        deadline: float | None = None,
    ) -> LsfExecutionResult:
        request_path = temp_dir / "request.json"
        response_path = temp_dir / "response.json"
        scheduler_log = temp_dir / "scheduler.log"
        _write_private_text(
            request_path,
            _REQUEST_ADAPTER.dump_json(request).decode("utf-8"),
            max_bytes=(MAX_WORKER_REQUEST_BYTES if isinstance(request, (HierarchySourceWorkerRequest, NativeSourceWorkerRequest, StructuralScanWorkerRequest))
                       else _MAX_REQUEST_BYTES),
        )

        job_name = f"tw_npi_{secrets.token_hex(8)}"
        worker_path = Path(__file__).with_name("npi_worker.py").resolve()
        argv = [
            self._config.bsub_bin,
            *self._config.extra_args,
            "-K",
            "-q",
            self._config.queue or "",
            "-J",
            job_name,
            # LSF otherwise emails batch stdout/stderr by default. The worker
            # communicates only through its private response file, so discard
            # native output instead of leaking license text through job mail.
            "-o",
            "/dev/null",
            self._config.python_bin,
            str(worker_path),
            "--request",
            str(request_path),
            "--response",
            str(response_path),
        ]

        log_fd = os.open(
            scheduler_log,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
        )
        proc: subprocess.Popen[bytes] | None = None
        try:
            with os.fdopen(log_fd, "wb") as log_file:
                check_cancelled()
                if deadline is not None and time.monotonic() >= deadline:
                    return _timed_out_execution()
                try:
                    proc = subprocess.Popen(
                        argv,
                        stdin=subprocess.DEVNULL,
                        stdout=log_file,
                        stderr=subprocess.STDOUT,
                        shell=False,
                    )
                except TimeoutError:
                    raise
                except (OSError, ValueError) as exc:
                    _LOG.warning(
                        "LSF NPI submission failed (%s)",
                        type(exc).__name__,
                    )
                    return _failed_execution("npi_lsf_submit_failed")

                wait_status = (self._wait_for_submission(proc, deadline=deadline)
                               if deadline is not None else self._wait_for_submission(proc))
                if wait_status == "timed_out":
                    self._cancel_submission(proc, job_name)
                    return _timed_out_execution()
        except (OperationCancelled, CaptureAborted, KdbBindingChanged, TimeoutError):
            if proc is not None:
                self._cancel_submission(proc, job_name)
            raise

        response = _read_worker_response(response_path)
        if response is None:
            if request.protocol_version == "5.0" and (response_path.exists() or proc is not None and proc.returncode == 0):
                return LsfExecutionResult(None, "completed", "failed", "npi_lsf_protocol_invalid")
            if proc is not None and proc.returncode == 0:
                return _worker_failed_execution()
            return _failed_execution("npi_lsf_worker_failed")
        if response.protocol_version != request.protocol_version:
            return LsfExecutionResult(None, "completed", "failed", "npi_lsf_protocol_mismatch")
        if isinstance(response, WorkerError):
            if request.protocol_version == "5.0" and response.error_code in {"request_invalid", "result_invalid"}:
                return LsfExecutionResult(None, "completed", "failed", "npi_lsf_result_invalid")
            # A valid error envelope proves that the scheduled worker started
            # and finished its protocol handling, even though it exits nonzero.
            if response.error_code in {"kdb_identity_changed", "kdb_identity_timeout",
                                       "context_identity_changed", "context_identity_timeout",
                                       "query_timeout", "hierarchy_source_unavailable"}:
                return LsfExecutionResult(None, "completed", "failed", response.error_code)
            return _worker_failed_execution()
        if proc is None or proc.returncode != 0:
            return _failed_execution("npi_lsf_worker_failed")
        if isinstance(response, WorkerSuccess):
            result = _validate_operation_result(request, response.result)
            if result is None:
                return (LsfExecutionResult(None, "completed", "failed", "npi_lsf_result_invalid")
                        if isinstance(request, (NativeSourceWorkerRequest, StructuralScanWorkerRequest)) else _worker_failed_execution())
            return LsfExecutionResult(
                result=result,
                scheduler_status="completed",
                worker_status="completed",
                kdb_load_quality=response.kdb_load_quality,
            )
        if isinstance(response, WorkerUnavailable):
            return LsfExecutionResult(
                result=None,
                scheduler_status="completed",
                worker_status="npi_unavailable",
                fallback_reason="npi_lsf_npi_unavailable",
            )
        return _worker_failed_execution()

    def _wait_for_submission(
        self,
        proc: subprocess.Popen[bytes],
        *,
        deadline: float | None = None,
    ) -> Literal["completed", "timed_out"]:
        if deadline is None:
            deadline = time.monotonic() + self._timeout_sec
        while proc.poll() is None:
            check_cancelled()
            if time.monotonic() >= deadline:
                return "timed_out"
            time.sleep(_WAIT_POLL_SEC)
        return "completed"

    def _cancel_submission(
        self,
        proc: subprocess.Popen[bytes],
        job_name: str,
    ) -> None:
        # bsub -K is only the local waiter. Cancel the uniquely named remote
        # job first, then stop the waiter. Both calls are bounded and best-effort.
        try:
            subprocess.run(
                [self._config.bkill_bin, "-J", job_name, "0"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=_BKILL_TIMEOUT_SEC,
                check=False,
                shell=False,
            )
        except (OSError, subprocess.TimeoutExpired, ValueError):
            pass
        if proc.poll() is not None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=_CANCEL_WAIT_SEC)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=_CANCEL_WAIT_SEC)
            except (OSError, subprocess.TimeoutExpired):
                pass
        except OSError:
            pass


def build_kdb_over_lsf(
    compile_result: dict[str, Any],
    *,
    compile_log: str,
    simulator: str = "auto",
    top_hint: str | None = None,
    force_rebuild: bool = False,
    config: NpiExecutionConfig,
    transport: LsfNpiTransport | None = None,
) -> dict[str, Any]:
    """Build a KDB on an LSF node without a local licensed fallback.

    Exact cache reuse is intentionally handled on the parent because it is a
    pure filesystem operation.  Every cache miss/rebuild goes through the
    worker; invalid configuration, submission failure, timeout, or worker
    failure is returned as a structured failure and never launches local Verdi.
    """

    from .kdb_builder import get_cached_kdb_result  # noqa: PLC0415

    if not force_rebuild:
        cached = get_cached_kdb_result(
            compile_result,
            cache_root=TRACEWEAVE_CACHE_ROOT,
            top_hint=top_hint,
        )
        if cached is not None:
            return _attach_build_execution_receipt(
                cached,
                execution_mode=config.mode,
                scheduler_status="not_started",
                worker_status="not_started",
            )

    if not config.valid or config.mode != "lsf":
        return _lsf_build_failure(
            execution_mode=config.mode,
            fallback_reason="npi_lsf_config_invalid",
            scheduler_status="not_started",
            worker_status="not_started",
        )

    try:
        request = BuildKdbWorkerRequest(
            compile_log=compile_log,
            simulator=simulator,
            cache_root=str(TRACEWEAVE_CACHE_ROOT),
            verdi_home=os.environ.get("VERDI_HOME"),
            top_hint=top_hint,
            phase_timeout_sec=KDB_BUILD_TIMEOUT_SEC,
            force_rebuild=force_rebuild,
        )
    except (TypeError, ValueError, ValidationError):
        return _lsf_build_failure(
            execution_mode=config.mode,
            fallback_reason="npi_lsf_config_invalid",
            scheduler_status="not_started",
            worker_status="not_started",
        )

    active_transport = transport or LsfNpiTransport(
        config,
        timeout_sec=config.kdb_timeout_sec,
    )
    outcome = active_transport.execute(request)
    if outcome.result is None:
        return _lsf_build_failure(
            execution_mode=config.mode,
            fallback_reason=outcome.fallback_reason or "npi_lsf_worker_failed",
            scheduler_status=outcome.scheduler_status,
            worker_status=outcome.worker_status,
        )
    result = dict(outcome.result)
    if result.get("status") == "failed":
        return _attach_build_execution_receipt(
            result,
            execution_mode=config.mode,
            scheduler_status=outcome.scheduler_status,
            worker_status=outcome.worker_status,
            fallback_reason="npi_lsf_kdb_build_failed",
        )
    if result.get("status") in {"cached", "rebuilt"}:
        published_kdb = result.get("kdb_path")
        if not published_kdb or not Path(str(published_kdb)).is_dir():
            return _lsf_build_failure(
                execution_mode=config.mode,
                fallback_reason="npi_lsf_artifact_unavailable",
                scheduler_status=outcome.scheduler_status,
                worker_status=outcome.worker_status,
            )
    return _attach_build_execution_receipt(
        result,
        execution_mode=config.mode,
        scheduler_status=outcome.scheduler_status,
        worker_status=outcome.worker_status,
    )


class LsfConnectivityBackend:
    """Connectivity backend that delegates NPI work to an LSF worker."""

    name = "verdi_npi"
    uses_external_worker = True

    def bind_compile_context(self, compile_result: dict) -> None:
        from copy import deepcopy
        self._bound_compile_result = deepcopy(compile_result)
        if hasattr(self._fallback, "bind_compile_context"):
            self._fallback.bind_compile_context(compile_result)

    def bind_native_inputs(self, inputs):
        self._native_inputs = inputs
        if inputs.compile_result_json is not None:
            self.bind_compile_context(inputs.compile_result())

    def bind_kdb_anchor(self, anchor: KdbAnchor) -> None:
        validate_query_anchor(anchor)
        self._bound_kdb_anchor = anchor

    def _anchor_request_fields(self):
        anchor = getattr(self, "_bound_kdb_anchor", None)
        if anchor is None:
            return {}
        return {"kdb_identity_sha256": anchor.identity_sha256,
                "kdb_identity_max_bytes": anchor.max_bytes}

    def _finish_bound_query(self, result):
        check_cancelled()
        anchor = getattr(self, "_bound_kdb_anchor", None)
        if anchor is not None:
            anchor.require_current()
        return result

    def _execute_bound_request(self, request, *, deadline=None):
        deadline = deadline if deadline is not None else getattr(self, "_request_deadline", None)
        check_cancelled()
        anchor = getattr(self, "_bound_kdb_anchor", None)
        if anchor is not None:
            anchor.require_current()
        try:
            outcome = (self._transport.execute(request, deadline=deadline) if deadline is not None
                       else self._transport.execute(request))
        except (OperationCancelled, CaptureAborted, KdbBindingChanged, TimeoutError):
            raise
        except Exception:
            if anchor is not None:
                anchor.require_current()
            raise
        check_cancelled()
        if getattr(self, "_native_inputs", None) is not None and outcome.fallback_reason in {
            "npi_lsf_protocol_mismatch", "npi_lsf_result_invalid", "npi_lsf_protocol_invalid"}:
            from .design_context_runtime import ContextUnavailable
            raise ContextUnavailable(outcome.fallback_reason)
        if outcome.fallback_reason == "kdb_identity_changed":
            raise KdbBindingChanged()
        if outcome.fallback_reason == "kdb_identity_timeout":
            raise CaptureAborted("timeout")
        if outcome.fallback_reason == "context_identity_changed":
            raise CaptureAborted("input_changed")
        if outcome.fallback_reason == "context_identity_timeout":
            raise CaptureAborted("timeout")
        if outcome.fallback_reason == "query_timeout":
            raise TimeoutError("npi_query_timeout")
        if deadline is not None and (outcome.scheduler_status == "timed_out"
                                     or outcome.fallback_reason == "npi_lsf_timeout"):
            raise TimeoutError("npi_lsf_timeout")
        if anchor is not None:
            anchor.require_current()
        return outcome

    def query_source(self, request) -> dict:
        """Execute a prepared source plan locally for metadata, or over LSF."""
        from .npi_source_lsf import query_source_over_lsf
        return query_source_over_lsf(self, request)

    def get_dynamic_step(self, signal_path: str, compile_log: str, *,
                         top_hint: str | None = None, simulator: str = "auto",
                         include_dependency_candidates: bool = False, **_kwargs) -> dict:
        from .dynamic_evidence import unsupported_step
        self._last_kdb_status = None
        target, reason = self._resolve_target(compile_log, simulator, top_hint)
        if target is None:
            return self._finish_bound_query(unsupported_step(signal_path, self.name, reason))
        outcome = self._execute_bound_request(DynamicStepWorkerRequest(
            kdb_path=target[0], top=target[1], signal_path=signal_path,
            include_dependency_candidates=include_dependency_candidates,
            **self._anchor_request_fields()))
        result = dict(outcome.result) if outcome.result is not None else unsupported_step(
            signal_path, self.name, outcome.fallback_reason or "npi_lsf_worker_failed")
        self._last_kdb_status = _attach_execution_receipt(result, self.execution_mode, outcome,
                                                        kdb_path=target[0])
        return self._finish_bound_query(result)

    def __init__(
        self,
        config: NpiExecutionConfig,
        fallback: StaticConnectivityBackend | None = None,
        transport: LsfNpiTransport | None = None,
    ):
        self.execution_mode = config.mode
        self._config = config
        self._fallback = fallback or StaticConnectivityBackend()
        self._transport = transport or LsfNpiTransport(config)
        self._last_kdb_status: dict[str, Any] | None = None

    @property
    def kdb_status(self) -> dict[str, Any] | None:
        return (
            dict(self._last_kdb_status)
            if self._last_kdb_status is not None
            else None
        )

    def find_driver(
        self,
        signal_path: str,
        wave_path: str,
        compile_log: str,
        *,
        top_hint: str | None = None,
        recursive: bool = False,
        max_depth: int = 10,
        simulator: str = "auto",
    ) -> dict[str, Any]:
        self._last_kdb_status = None
        target, setup_reason = self._resolve_target(compile_log, simulator, top_hint)
        if target is None:
            return self._fallback_driver(
                signal_path,
                wave_path,
                compile_log,
                top_hint,
                recursive,
                max_depth,
                simulator,
                setup_reason,
            )
        request = FindDriverWorkerRequest(
            kdb_path=target[0],
            top=target[1],
            signal_path=signal_path,
            recursive=recursive,
            **self._anchor_request_fields(),
        )
        outcome = self._execute_bound_request(request)
        if outcome.result is not None:
            result = dict(outcome.result)
            result["wave_path"] = wave_path
            self._last_kdb_status = _attach_execution_receipt(
                result,
                self.execution_mode,
                outcome,
                kdb_path=target[0],
            )
            return self._finish_bound_query(result)
        return self._fallback_driver(
            signal_path,
            wave_path,
            compile_log,
            top_hint,
            recursive,
            max_depth,
            simulator,
            outcome.fallback_reason,
            outcome,
        )

    def find_loads(
        self,
        signal_path: str,
        compile_log: str,
        *,
        top_hint: str | None = None,
        max_depth: int = 1,
        include_expr: bool = True,
        kind_filter: list[str] | None = None,
        activity_candidates: bool = False,
        simulator: str = "auto",
    ) -> dict[str, Any]:
        self._last_kdb_status = None
        target, setup_reason = self._resolve_target(compile_log, simulator, top_hint)
        if target is None:
            return self._fallback_loads(
                signal_path,
                compile_log,
                top_hint,
                max_depth,
                include_expr,
                kind_filter,
                simulator,
                setup_reason,
            )
        request = FindLoadsWorkerRequest(
            kdb_path=target[0],
            top=target[1],
            signal_path=signal_path,
            include_expr=include_expr, activity_candidates=activity_candidates,
            kind_filter=kind_filter,
            **self._anchor_request_fields(),
        )
        outcome = self._execute_bound_request(request)
        if outcome.result is not None:
            result = dict(outcome.result)
            self._last_kdb_status = _attach_execution_receipt(
                result,
                self.execution_mode,
                outcome,
                kdb_path=target[0],
            )
            return self._finish_bound_query(result)
        return self._fallback_loads(
            signal_path,
            compile_log,
            top_hint,
            max_depth,
            include_expr,
            kind_filter,
            simulator,
            outcome.fallback_reason,
            outcome,
        )

    def find_path(
        self,
        from_signal: str,
        to_signal: str,
        compile_log: str,
        *,
        top_hint: str | None = None,
        expand_assigns: bool = False,
        simulator: str = "auto",
    ) -> dict[str, Any]:
        self._last_kdb_status = None
        target, setup_reason = self._resolve_target(compile_log, simulator, top_hint)
        if target is None:
            return self._fallback_path(
                from_signal,
                to_signal,
                expand_assigns,
                setup_reason,
            )
        request = FindPathWorkerRequest(
            kdb_path=target[0],
            top=target[1],
            from_signal=from_signal,
            to_signal=to_signal,
            expand_assigns=expand_assigns,
            **self._anchor_request_fields(),
        )
        outcome = self._execute_bound_request(request)
        if outcome.result is not None:
            result = dict(outcome.result)
            self._last_kdb_status = _attach_execution_receipt(
                result,
                self.execution_mode,
                outcome,
                kdb_path=target[0],
            )
            return self._finish_bound_query(result)
        return self._fallback_path(
            from_signal,
            to_signal,
            expand_assigns,
            outcome.fallback_reason,
            outcome,
        )

    def _resolve_target(
        self,
        compile_log: str,
        simulator: str,
        top_hint: str | None,
    ) -> tuple[tuple[str, str] | None, str]:
        check_cancelled()
        anchor = getattr(self, "_bound_kdb_anchor", None)
        if anchor is not None:
            anchor.require_current()
        if not self._config.valid:
            return None, "npi_lsf_config_invalid"
        try:
            compile_result = getattr(self, "_bound_compile_result", None)
            if compile_result is None and getattr(self, "_native_inputs", None) is None:
                compile_result = parse_compile_log(compile_log, simulator)
            if anchor is not None:
                kdb_path = anchor.path
            else:
                status = probe_verdi_backend(compile_result, compile_log_path=compile_log)
                kdb_path = status.get("kdb_path")
            tops = (compile_result or {}).get("top_modules") or []
            top = top_hint or (tops[0] if tops else None)
        except (OperationCancelled, CaptureAborted, KdbBindingChanged):
            raise
        except Exception:  # noqa: BLE001
            return None, "kdb_or_top_missing"
        if not kdb_path or not top:
            return None, "kdb_or_top_missing"
        return (str(kdb_path), str(top)), ""

    def _fallback_driver(
        self,
        signal_path: str,
        wave_path: str,
        compile_log: str,
        top_hint: str | None,
        recursive: bool,
        max_depth: int,
        simulator: str,
        reason: str | None,
        outcome: LsfExecutionResult | None = None,
    ) -> dict[str, Any]:
        result = self._fallback.find_driver(
            signal_path,
            wave_path,
            compile_log,
            top_hint=top_hint,
            recursive=recursive,
            max_depth=max_depth,
            simulator=simulator,
        )
        return self._finish_bound_query(_tag_fallback(
            result,
            reason or "npi_lsf_worker_failed",
            self.execution_mode,
            outcome,
        ))

    def _fallback_loads(
        self,
        signal_path: str,
        compile_log: str,
        top_hint: str | None,
        max_depth: int,
        include_expr: bool,
        kind_filter: list[str] | None,
        simulator: str,
        reason: str | None,
        outcome: LsfExecutionResult | None = None,
    ) -> dict[str, Any]:
        result = self._fallback.find_loads(
            signal_path,
            compile_log,
            top_hint=top_hint,
            max_depth=max_depth,
            include_expr=include_expr,
            kind_filter=kind_filter,
            simulator=simulator,
        )
        return self._finish_bound_query(_tag_fallback(
            result,
            reason or "npi_lsf_worker_failed",
            self.execution_mode,
            outcome,
        ))

    def _fallback_path(
        self,
        from_signal: str,
        to_signal: str,
        expand_assigns: bool,
        reason: str | None,
        outcome: LsfExecutionResult | None = None,
    ) -> dict[str, Any]:
        result = self._fallback.find_path(
            from_signal,
            to_signal,
            compile_log="",
            expand_assigns=expand_assigns,
        )
        return self._finish_bound_query(_tag_fallback(
            result,
            reason or "npi_lsf_worker_failed",
            self.execution_mode,
            outcome,
        ))


def execute_worker_request(request, *, backend=None):
    response = _execute_worker_request(request, backend=backend)
    return response.model_copy(update={"protocol_version": request.protocol_version})


def _execute_worker_request(
    request: NpiWorkerRequest,
    *,
    backend: Any | None = None,
) -> NpiWorkerResponse:
    """Execute one licensed worker request, never a local parent fallback."""

    if isinstance(request, StructuralScanWorkerRequest):
        from .npi_structural_lsf import execute_scan_worker
        return execute_scan_worker(request, backend=backend)

    if isinstance(request, (HierarchySourceWorkerRequest, NativeSourceWorkerRequest)):
        # This path must acquire the Language owner BEFORE loading a KDB.
        # The old connectivity pre-load path below cannot own Language handles.
        from .npi_source_worker import execute_source_worker
        return execute_source_worker(request, backend=backend)

    if isinstance(request, BuildKdbWorkerRequest):
        try:
            from .kdb_builder import build_kdb  # noqa: PLC0415

            compile_result = parse_compile_log(
                request.compile_log,
                request.simulator,
            )
            result = build_kdb(
                compile_result,
                cache_root=request.cache_root,
                verdi_home=request.verdi_home,
                top_hint=request.top_hint,
                timeout_sec=request.phase_timeout_sec,
                force_rebuild=request.force_rebuild,
            )
        except OperationCancelled:
            raise
        except Exception:  # noqa: BLE001
            return WorkerError(error_code="worker_internal_error", stage="query")
        payload = _validate_operation_result(request, result)
        if payload is None:
            return WorkerError(error_code="result_invalid", stage="result")
        return WorkerSuccess(result=payload)

    if backend is None:
        from .verdi_npi_backend import VerdiNpiBackend  # noqa: PLC0415

        backend = VerdiNpiBackend()
    anchor = None
    stage = "load"
    try:
        if request.kdb_identity_sha256 is not None:
            anchor = capture_kdb_anchor(request.kdb_path, max_bytes=request.kdb_identity_max_bytes)
            if (not anchor.identity_complete
                    or anchor.identity_sha256 != request.kdb_identity_sha256
                    or anchor.artifact_status not in {"elaborated_candidate", "elaboration_error"}):
                raise KdbBindingChanged()
            backend.bind_kdb_anchor(anchor)
        if not backend._ensure_loaded(request.kdb_path, request.top):
            if anchor is not None:
                anchor.require_current()
            return WorkerUnavailable()
        stage = "query"
        if isinstance(request, DynamicStepWorkerRequest):
            from .npi_dynamic import query_step
            result = query_step(backend, request.signal_path,
                                include_dependency_candidates=request.include_dependency_candidates)
        elif isinstance(request, FindDriverWorkerRequest):
            result = backend._npi_find_driver(
                request.signal_path,
                "",
                request.top,
                recursive=request.recursive,
            )
        elif isinstance(request, FindLoadsWorkerRequest):
            result = backend._npi_find_loads(
                request.signal_path,
                {},
                request.kdb_path,
                request.top,
                request.include_expr,
                request.kind_filter,
                **({"activity_candidates": True} if request.activity_candidates else {}),
            )
        else:
            result = backend._npi_find_path(
                request.from_signal,
                request.to_signal,
                expand_assigns=request.expand_assigns,
            )
            result.pop("_npi_call_error", None)
        check_cancelled()
        if anchor is not None:
            anchor.require_current()
    except OperationCancelled:
        raise
    except KdbBindingChanged:
        return WorkerError(error_code="kdb_identity_changed", stage=stage)
    except CaptureAborted as exc:
        code = "kdb_identity_timeout" if exc.code == "timeout" else "kdb_identity_changed"
        return WorkerError(error_code=code, stage=stage)
    except TimeoutError:
        return WorkerError(error_code="query_timeout", stage=stage)
    except Exception:  # noqa: BLE001
        if anchor is not None:
            try:
                anchor.require_current()
            except KdbBindingChanged:
                return WorkerError(error_code="kdb_identity_changed", stage=stage)
            except CaptureAborted as exc:
                code = "kdb_identity_timeout" if exc.code == "timeout" else "kdb_identity_changed"
                return WorkerError(error_code=code, stage=stage)
        return WorkerError(error_code="worker_internal_error", stage="query")

    payload = _validate_operation_result(request, result)
    if payload is None:
        return WorkerError(error_code="result_invalid", stage="result")
    load_quality = getattr(backend, "kdb_load_quality", "clean")
    if load_quality not in {"clean", "degraded"}:
        load_quality = "clean"
    return WorkerSuccess(result=payload, kdb_load_quality=load_quality)


def _validate_operation_result(
    request: NpiWorkerRequest,
    result: dict[str, Any],
) -> dict[str, Any] | None:
    """Validate and normalize a worker result on both protocol boundaries."""

    try:
        if isinstance(request, StructuralScanWorkerRequest):
            from .npi_structural_lsf import validate_scan_worker_result
            return validate_scan_worker_result(request, result)
        if isinstance(request, (HierarchySourceWorkerRequest, NativeSourceWorkerRequest)):
            from .npi_source_worker import validate_source_worker_result
            return validate_source_worker_result(request, result)
        if isinstance(request, BuildKdbWorkerRequest):
            validated_build = _BuildKdbWorkerResult.model_validate(result)
            payload = validated_build.model_dump(exclude_none=True)
            if validated_build.status == "failed":
                # Never relay native compiler/license text from a compute node.
                # The detailed log remains in the private/shared cache path.
                phase = validated_build.phase or "worker"
                payload["reason"] = f"KDB build failed during {phase}."
            return payload
        if isinstance(request, DynamicStepWorkerRequest):
            from .dynamic_evidence import validate_step
            if result.get("backend") != "verdi_npi":
                return None
            return validate_step(result)
        if isinstance(request, FindDriverWorkerRequest):
            validated = schemas.ExplainDriverResult.model_validate(result)
            if validated.backend != "verdi_npi":
                return None
        elif isinstance(request, FindLoadsWorkerRequest):
            candidates = []
            if request.activity_candidates:
                loads = []
                for load in result["loads"]:
                    row = dict(load)
                    facts = row.pop("_activity_candidates", [])
                    if not isinstance(facts, list) or len(facts) > 40:
                        return None
                    candidates.append([_ConsumerCandidate.model_validate(f).model_dump(exclude_none=True) for f in facts])
                    loads.append(row)
                result = {**result, "loads": loads}
            validated = schemas.FindSignalLoadsResult.model_validate(result)
            if validated.backend != "verdi_npi":
                return None
        else:
            validated = schemas.TraceSignalPathResult.model_validate(result)
            if validated.backend != "verdi_npi":
                return None
    except (ValidationError, TypeError, ValueError, KeyError):
        return None
    normalized = validated.model_dump(exclude_none=True, exclude={"backend_status"})
    if isinstance(request, FindLoadsWorkerRequest) and request.activity_candidates:
        for row, facts in zip(normalized["loads"], candidates):
            row["_activity_candidates"] = facts
    return normalized


def parse_worker_request_bytes(data: bytes) -> NpiWorkerRequest:
    if len(data) > MAX_WORKER_REQUEST_BYTES:
        raise ValueError("request too large")
    raw = json.loads(data.decode("utf-8"))
    if (not isinstance(raw, dict)
            or (raw.get("operation") not in {"hierarchy_source", "native_source", "structural_scan"} and len(data) > _MAX_REQUEST_BYTES)):
        raise ValueError("invalid or oversized worker request")
    return _REQUEST_ADAPTER.validate_python(raw)


def write_worker_response(path: Path, response: NpiWorkerResponse) -> None:
    payload = _RESPONSE_ADAPTER.dump_json(response).decode("utf-8")
    if len(payload.encode("utf-8")) > _MAX_RESPONSE_BYTES:
        response = WorkerError(protocol_version=response.protocol_version, error_code="result_invalid", stage="response")
        payload = _RESPONSE_ADAPTER.dump_json(response).decode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".response_",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_worker_response(path: Path) -> NpiWorkerResponse | None:
    try:
        size = path.stat().st_size
        if size <= 0 or size > _MAX_RESPONSE_BYTES:
            return None
        with path.open("rb") as stream:
            data = stream.read(_MAX_RESPONSE_BYTES + 1)
        if not data or len(data) > _MAX_RESPONSE_BYTES:
            return None
        raw = json.loads(data.decode("utf-8"))
        return _RESPONSE_ADAPTER.validate_python(raw)
    except TimeoutError:
        raise
    except (OSError, UnicodeError, ValueError, ValidationError, json.JSONDecodeError):
        return None


def _write_private_text(path: Path, text: str, *, max_bytes: int = _MAX_REQUEST_BYTES) -> None:
    encoded = text.encode("utf-8")
    if len(encoded) > max_bytes:
        raise ValueError("request too large")
    fd = os.open(
        path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
        0o600,
    )
    with os.fdopen(fd, "wb") as stream:
        stream.write(encoded)
        stream.flush()
        os.fsync(stream.fileno())


def _failed_execution(reason: str) -> LsfExecutionResult:
    return LsfExecutionResult(
        result=None,
        scheduler_status="failed",
        worker_status="failed",
        fallback_reason=reason,
    )


def _timed_out_execution() -> LsfExecutionResult:
    return LsfExecutionResult(None, "timed_out", "failed", "npi_lsf_timeout")


def _worker_failed_execution() -> LsfExecutionResult:
    return LsfExecutionResult(
        result=None,
        scheduler_status="completed",
        worker_status="failed",
        fallback_reason="npi_lsf_worker_failed",
    )


def _attach_build_execution_receipt(
    result: dict[str, Any],
    *,
    execution_mode: str,
    scheduler_status: str,
    worker_status: str,
    fallback_reason: str | None = None,
) -> dict[str, Any]:
    result["execution_mode"] = execution_mode
    result["scheduler_status"] = scheduler_status
    result["worker_status"] = worker_status
    if fallback_reason is not None:
        result["fallback_reason"] = fallback_reason
    return result


def _lsf_build_failure(
    *,
    execution_mode: str,
    fallback_reason: str,
    scheduler_status: str,
    worker_status: str,
) -> dict[str, Any]:
    return _attach_build_execution_receipt(
        {
            "status": "failed",
            "phase": "lsf",
            "reason": f"LSF KDB build did not complete ({fallback_reason}).",
            "returncode": None,
            "cache_dir": None,
            "build_script_path": None,
            "kdb_path": None,
            "rebuilt": False,
        },
        execution_mode=execution_mode,
        scheduler_status=scheduler_status,
        worker_status=worker_status,
        fallback_reason=fallback_reason,
    )


def _attach_execution_receipt(
    result: dict[str, Any],
    mode: str,
    outcome: LsfExecutionResult,
    *,
    kdb_path: str,
) -> dict[str, Any] | None:
    result[NPI_EXECUTION_STATUS_KEY] = {
        "execution_mode": mode,
        "scheduler_status": outcome.scheduler_status,
        "worker_status": outcome.worker_status,
    }
    if outcome.result is None:
        # Scheduler/worker failure is execution evidence only. Filesystem
        # markers cannot establish that this request loaded the design.
        return None
    load_quality = outcome.kdb_load_quality
    if load_quality is None:
        load_quality = (
            "degraded" if kdb_has_elaboration_errors(kdb_path) else "clean"
        )
    error_count: int | None = None
    error_log: str | None = None
    if load_quality == "degraded":
        error_count, error_log = read_kdb_elab_error_metadata(kdb_path)
    return {
        "load_quality": load_quality,
        "error_count": error_count,
        "error_log": error_log,
    }


def _tag_fallback(
    result: dict[str, Any],
    reason: str,
    mode: str,
    outcome: LsfExecutionResult | None,
) -> dict[str, Any]:
    result.setdefault("_npi_fallback_reason", reason)
    result[NPI_EXECUTION_STATUS_KEY] = {
        "execution_mode": mode,
        "scheduler_status": (
            outcome.scheduler_status if outcome is not None else "not_started"
        ),
        "worker_status": (
            outcome.worker_status if outcome is not None else "not_started"
        ),
    }
    return result
