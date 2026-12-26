"""
verdi_npi_backend.py
NPI-backed connectivity backend. Wraps a fallback (typically Static) and
returns to it on any NPI failure. Never crashes the MCP server.

Design:
- Lazy: pynpi imported on first call requiring NPI; npisys.init / load_design
  triggered on first call with a valid kdb_path.
- Reentrant: load_design can be re-called for a different kdb_path; failure
  to load a new design tries to restore the previous one.
- Defensive: every NPI call site wrapped in try/except. Any failure flips
  state to "failed" for the current request and delegates to fallback.
- Path-normalized: synthesized PinHdl paths truncated at first ':' so the
  scope returned to LLMs is FSDB-compatible. Raw form preserved in expr.
"""

from __future__ import annotations

import atexit
import contextlib
import ctypes
import hashlib
import json
import logging
import os
import re
import sys
import tempfile
import threading
import time
from typing import Any

from config import NPI_ALLOW_DEGRADED_KDB, NPI_VENDOR_DIRECT
from .cancellation import OperationCancelled, check_cancelled
from .compile_input_capture import CaptureAborted
from .compile_log_parser import parse_compile_log
from .connectivity_backend import StaticConnectivityBackend
from .kdb_identity import kdb_identity
from .kdb_anchor import KdbAnchor, KdbBindingChanged, validate_query_anchor
from .connectivity_limits import (
    DEFAULT_DRIVER_OUTPUT_LIMIT,
    DEFAULT_LOAD_OUTPUT_LIMIT,
    DEFAULT_NPI_DRIVER_STATE_LIMIT,
    DEFAULT_NPI_LOAD_BOUNDARY_STATE_LIMIT,
    DEFAULT_NPI_LOAD_HANDLE_LIMIT,
)
from .hierarchy_provider import (
    HierarchyCandidateLimitExceeded,
    NpiHierarchyProvider,
    NpiInstanceBindingFact,
    hierarchy_candidate_instance_paths,
)
from .operation_metrics import read_process_rss_kib
from .verdi_backend import (
    kdb_has_elaboration_errors,
    probe_verdi_backend,
    read_kdb_elab_error_metadata,
)


_LOG = logging.getLogger(__name__)
# Best-effort native getters may omit ordinary missing data, never lifecycle
# failures. These errors must reach dispatch without advancing fallback.
_FATAL_QUERY_ERRORS = (OperationCancelled, CaptureAborted, KdbBindingChanged, TimeoutError)

# Process-level guard: NPI's npisys.init is non-reentrant. The native
# library prints "Repeated npi_init ... ignored until npi_end" and
# returns 0 on the second call even though the previously loaded
# design is still queryable. We key the guard on ``id(npisys)`` so
# unit tests that swap in a mock npisys do not leak init-state into
# subsequent integration tests with the real native module.
_NPI_INITIALIZED_IDS: set[int] = set()
_NPI_ACTIVE_DESIGNS: dict[int, tuple] = {}
_NPI_ACTIVE_DESIGN_META: dict[int, tuple[bool, int | None, str | None]] = {}
# A reload can invalidate native handles without changing the design identity.
# Increment before every load attempt, including restoration after a failure.
_NPI_LOAD_GENERATIONS: dict[int, int] = {}
_BANNER_SILENCER_INSTALLED = False
_NPI_FAN_IN_CALLBACK_LOCK = threading.Lock()


def _simflow_dbdir(kdb_path: str) -> str:
    """Return the database root expected by ``-simflow -dbdir``.

    Probing deliberately identifies the elaborated artifact itself.  For a
    VCS two-step database, that artifact is
    ``<run>/simv.daidir/kdb.elab++``; NPI simflow expects the containing
    ``simv.daidir``.  Verdi 2020 otherwise
    searches for a nested ``kdb.elab++/kdb.elab++``.  Newer releases may
    accept both forms, but the containing directory is compatible with both.

    Other database layouts (for example ``*.lib++``) retain the path supplied
    by the probe.  The caller also keeps ``kdb_path`` unchanged as its cache
    identity; this helper is only for the native command-line argument.
    """

    normalized = os.path.normpath(kdb_path)
    if os.path.basename(normalized) == "kdb.elab++":
        return os.path.dirname(normalized) or os.curdir
    return kdb_path


def _install_shutdown_banner_silencer() -> None:
    """Hook Python's atexit so Verdi's C-level atexit cannot leak its
    license banner onto fd=1 / fd=2 at process shutdown.

    Verdi's libNPI registers its banner via C's ``atexit()``, which
    runs *after* Python's atexit handlers (Python flushes its own
    cleanup first, then libc handlers fire). By dup'ing fd=1 / fd=2
    onto ``/dev/null`` during our Python atexit handler, the
    subsequent C-level banner write lands on the null device. This is
    the only point in the lifetime where we can shut Verdi up: the
    banner is emitted unconditionally on first init/load_design as a
    pending atexit task, not synchronously during the call.

    Installing the hook is idempotent — call multiple times safely.
    """
    global _BANNER_SILENCER_INSTALLED
    if _BANNER_SILENCER_INSTALLED:
        return

    def _silence_at_shutdown() -> None:
        # Flush any pending Python output *before* swapping fds so the
        # user's last print() / logger output is not lost. After the
        # dup2, the only writers are Verdi's banner and the libc
        # atexit chain, which is exactly what we want to silence.
        try:
            sys.stdout.flush()
        except Exception:  # noqa: BLE001
            pass
        try:
            sys.stderr.flush()
        except Exception:  # noqa: BLE001
            pass
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
        except OSError:
            return
        try:
            os.dup2(devnull, 1)
            os.dup2(devnull, 2)
        except OSError:
            pass
        finally:
            try:
                os.close(devnull)
            except OSError:
                pass

    atexit.register(_silence_at_shutdown)
    _BANNER_SILENCER_INSTALLED = True


@contextlib.contextmanager
def _silence_native_stdio():
    """Redirect fd 1 / fd 2 to a temp file for the duration of an NPI call.

    The Verdi NPI runtime writes a license / version banner straight to
    fd=1 the first time ``npisys.init`` or ``load_design`` runs. When
    TraceWeave runs under stdio-based MCP that fd is the JSON-RPC
    channel — any non-JSON byte breaks the protocol and the host
    reports ``Transport closed``. We dup the original fds, swap in a
    temp file, then restore on exit (even on exception).

    Under pytest's default ``fd`` capture mode our dup2 fights with
    pytest's own fd capture and corrupts the captured output stream.
    Skip the swap when pytest is driving so unit tests stay clean —
    the mocked tests never invoke real native code anyway, so there
    is nothing to silence in that environment.
    """
    if "PYTEST_CURRENT_TEST" in os.environ:
        yield None
        return
    saved_out = os.dup(1)
    saved_err = os.dup(2)
    sink = tempfile.TemporaryFile(prefix="traceweave_npi_", suffix=".log")
    try:
        os.dup2(sink.fileno(), 1)
        os.dup2(sink.fileno(), 2)
        try:
            yield sink
        finally:
            os.dup2(saved_out, 1)
            os.dup2(saved_err, 2)
    finally:
        os.close(saved_out)
        os.close(saved_err)
        sink.close()

def _module_of(hdl: Any) -> str | None:
    """Best-effort lookup of the module *definition* name owning an NPI handle.

    Walks ``hdl.scope_inst().def_name()`` defensively — NPI handles can
    miss any of those steps depending on the construct. Returns None
    when the chain is unavailable; callers should fall through to other
    sources (e.g. the queried net's parent scope) rather than guess.
    """
    if hdl is None:
        return None
    try:
        scope = hdl.scope_inst() if hasattr(hdl, "scope_inst") else None
    except _FATAL_QUERY_ERRORS:
        raise
    except Exception:
        return None
    if scope is None:
        return None
    try:
        name = scope.def_name() if hasattr(scope, "def_name") else None
    except _FATAL_QUERY_ERRORS:
        raise
    except Exception:
        return None
    return name or None


def _npi_handle_key(hdl: Any) -> tuple[str, str] | tuple[str, int]:
    """Return a stable-in-query key without retaining another native handle."""

    try:
        kind = str(hdl.type()) if hasattr(hdl, "type") else type(hdl).__name__
        name = hdl.full_name() if hasattr(hdl, "full_name") else None
    except _FATAL_QUERY_ERRORS:
        raise
    except Exception:
        return ("object", id(hdl))
    if isinstance(name, str) and name:
        return kind, name
    return ("object", id(hdl))


def _is_output_boundary_load(hdl: Any) -> bool:
    """Whether a reported load is only the module's outward-facing port."""

    if not all(hasattr(hdl, attr) for attr in ("type", "direction", "connected_pin")):
        return False
    try:
        kind = str(hdl.type())
        direction = str(hdl.direction())
    except _FATAL_QUERY_ERRORS:
        raise
    except Exception:
        return False
    return kind in {"npiNlPort", "npiNlPseudoPort"} and direction in {
        "npiNlOutput",
        "npiNlInout",
    }


def _is_boundary_driver(hdl: Any) -> bool:
    """True when an NPI driver pin is a raw hierarchy port, not a real driver.

    NPI returns a port handle for module inputs because the design net
    itself has no in-scope driver — the value crosses an instance
    boundary. Such pins have no synthesized cell tag (no ``:`` in their
    full name). For these we prefer fan_in_reg_list, which walks through
    the boundary.
    """
    try:
        raw = hdl.full_name() if hasattr(hdl, "full_name") else None
    except _FATAL_QUERY_ERRORS:
        raise
    except Exception:
        return False
    if not raw:
        return False
    return ":" not in raw


def _import_pynpi() -> tuple[Any, Any] | None:
    """Locate and import pynpi using ``$VERDI_HOME``.

    Mirrors the `fsdb_parser._load_wrapper` discipline: derive every
    Verdi-specific path from ``VERDI_HOME`` so the codebase has zero
    hardcoded installation prefixes. Returns ``None`` (without raising)
    when VERDI_HOME is unset, the pynpi tree is missing, or the import
    itself fails — caller is expected to fall back to the static
    backend in those cases.
    """
    verdi_home = os.environ.get("VERDI_HOME")
    if not verdi_home:
        _LOG.info("VERDI_HOME unset; skipping NPI backend.")
        return None
    pynpi_dir = os.path.join(verdi_home, "share", "NPI", "python")
    if not os.path.isdir(pynpi_dir):
        _LOG.info("NPI tree absent at %s; skipping NPI backend.", pynpi_dir)
        return None
    if pynpi_dir not in sys.path:
        sys.path.insert(0, pynpi_dir)

    # Pre-load librt before libNPI: Synopsys's libNPI.so references
    # `shm_unlink` from librt but does not list it as a DT_NEEDED, so
    # dlopen on glibc 2.34+ (where shm_unlink lives in librt.so.1, not
    # libc) raises ``undefined symbol`` at load time. Preloading librt
    # with RTLD_GLOBAL makes the symbol visible to subsequent dlopens
    # of libNPI and the SWIG `_npisys.so` extension. Without this the
    # MCP server segfaults the first time pynpi is imported.
    for librt_name in ("librt.so.1", "librt.so"):
        try:
            ctypes.CDLL(librt_name, ctypes.RTLD_GLOBAL)
            break
        except OSError:
            continue

    # Pre-load NPI shared libs with RTLD_GLOBAL so the SWIG-wrapped
    # `_*.so` extensions resolve their dependencies even when the user
    # has not exported LD_LIBRARY_PATH.
    npi_lib_dir = os.path.join(verdi_home, "share", "NPI", "lib", "LINUX64")
    if os.path.isdir(npi_lib_dir):
        for lib in ("libNPI.so", "libnpiL1.so"):
            lib_path = os.path.join(npi_lib_dir, lib)
            if not os.path.exists(lib_path):
                continue
            try:
                ctypes.CDLL(lib_path, ctypes.RTLD_GLOBAL)
            except OSError as exc:
                _LOG.info("Failed to preload %s: %s", lib_path, exc)

    try:
        from pynpi import npisys, netlist  # type: ignore
    except ImportError as exc:
        _LOG.info("pynpi import failed: %s", exc)
        return None
    return (npisys, netlist)


# ---------------------------------------------------------------------------
# Backend
# ---------------------------------------------------------------------------


class VerdiNpiBackend:
    """NPI backend with internal Static fallback."""

    name = "verdi_npi"
    execution_mode = "local"
    uses_external_worker = False
    supports_targeted_instance_src_map = True
    supports_targeted_hierarchy_provider = True

    def __init__(self, fallback: StaticConnectivityBackend | None = None):
        self._fallback = fallback or StaticConnectivityBackend()
        self._state: str = "uninit"  # uninit | ready | failed
        self._loaded_kdb: str | None = None
        self._loaded_top: str | None = None
        self._loaded_degraded = False
        self._degraded_error_count: int | None = None
        self._degraded_error_log: str | None = None
        self._last_query_kdb_status: dict[str, Any] | None = None
        self._last_instance_src_map_metrics: dict[str, Any] | None = None
        self._last_instance_binding_map: dict[str, NpiInstanceBindingFact] = {}
        self._last_hierarchy_provider_metrics: dict[str, Any] | None = None
        self._hierarchy_context_cache: tuple[
            tuple[Any, ...], dict[str, Any]
        ] | None = None
        self._npi_modules: tuple[Any, Any] | None = None  # (npisys, netlist)

    # ── public API matching ConnectivityBackend ────────────────────────

    def bind_compile_context(self, compile_result: dict) -> None:
        """Bind one immutable caller-validated compile context to this instance."""
        from copy import deepcopy
        self._bound_compile_result = deepcopy(compile_result)
        if hasattr(self._fallback, "bind_compile_context"):
            self._fallback.bind_compile_context(compile_result)

    def bind_native_inputs(self, inputs) -> None:
        from .native_query import NativeQueryInputs
        if not isinstance(inputs, NativeQueryInputs):
            raise TypeError("native metadata inputs required")
        self._native_inputs = inputs
        if inputs.compile_result_json is not None:
            self.bind_compile_context(inputs.compile_result())

    def bind_kdb_anchor(self, anchor: KdbAnchor) -> None:
        validate_query_anchor(anchor)
        previous = getattr(self, "_bound_kdb_anchor", None)
        if previous is not None and previous.identity_sha256 != anchor.identity_sha256:
            self._clear_loaded_state(failed=False)
        self._bound_kdb_anchor = anchor

    def _finish_bound_query(self, result):
        check_cancelled()
        anchor = getattr(self, "_bound_kdb_anchor", None)
        if anchor is not None:
            anchor.require_current()
        return result

    def query_hierarchy(self, operation: str, arguments: dict, *, top: str,
                        budget=None) -> dict:
        """Internal prepared-context source service; no discovery or fallback.

        Like the existing local NPI entry points, this runs synchronously on
        the dispatch/native-owner thread. The caller pins and validates its
        compile context and execution policy; this method validates the bound
        KDB and ensures no Language handle survives the operation.
        """
        from .hierarchy_source_ir import HierarchyQueryBudget
        from .hierarchy_source_service import HierarchySourceService, validate_hierarchy_query

        validate_hierarchy_query(operation, arguments)
        budget = budget if budget is not None else HierarchyQueryBudget()

        def execute(provider):
            service = HierarchySourceService(provider)
            method = {"get_tb_subtree": service.subtree,
                      "find_tb_instance": service.find_instances,
                      "get_tb_class_hierarchy": service.class_hierarchy}[operation]
            return method(**arguments, budget=budget)

        return self._query_language(execute, top=top, budget=budget)

    def query_source(self, request) -> dict:
        """Execute a six-tool plan in one owner, or metadata without any owner.

        The caller pins and validates request.context before and after this
        synchronous operation. Compile ownership is not proof that the KDB was
        compiled from those source bytes; the separate binding receipt retains
        that limitation. No fallback, discovery or source parsing occurs here.
        """
        from .hierarchy_source_ir import HierarchyBudgetExceeded
        from .hierarchy_source_request import HierarchySourceRequest
        from .npi_hierarchy_source import NpiHierarchyUnavailable

        check_cancelled()
        if not isinstance(request, HierarchySourceRequest):
            raise TypeError("a prepared hierarchy/source request is required")
        request.validate()
        self._last_query_kdb_status = None
        if not request.needs_provider or request.preparation_limit is not None:
            return request.execute()
        try:
            request.budget.checkpoint()
        except HierarchyBudgetExceeded as exc:
            return request._unstarted(exc.reason)
        if request.context.backend_preference == "source":
            raise NpiHierarchyUnavailable("npi_source_only_context")
        if getattr(self, "_bound_compile_result", None) != request.context.compile_result():
            raise NpiHierarchyUnavailable("npi_compile_context_mismatch")
        def execute(provider):
            arguments = json.loads(request.arguments_json)
            if request.operation == "get_tb_file_detail" and request.catalog is not None:
                entry = request.catalog.find_file(arguments["path"], checkpoint=request.budget.checkpoint)
                if entry is not None:
                    # A single-file query need not retain unrelated declarations.
                    # Exports and multi-file queries keep their shared inventory.
                    provider._file_query_paths = frozenset((entry.path, *entry.aliases))
            if request.operation == "get_tb_class_hierarchy":
                provider._class_query_root = arguments.get("root_class")
            return request.execute(provider)

        result = self._query_language(execute, top=request.context.selected_top,
                                      budget=request.budget)
        from .hierarchy_source_request import NativeSourceRequest
        if not isinstance(request, NativeSourceRequest):
            result["context_identity_sha256"] = request.context.identity_sha256
        result["kdb_binding"] = dict(self._bound_kdb_anchor.receipt(), load_status="loaded",
                                      load_quality=self.kdb_load_quality)
        return result

    def _query_language(self, execute, *, top, budget) -> dict:
        """Common exclusive owner for instance, class, file and export work."""
        from .hierarchy_source_ir import HierarchyQueryBudget
        from .hierarchy_source_service import finish_hierarchy_query
        from .npi_hierarchy_source import NpiHierarchyUnavailable, language_query_owner

        if not isinstance(top, str) or not top:
            raise ValueError("an explicit selected top is required")
        if not isinstance(budget, HierarchyQueryBudget):
            raise TypeError("a hierarchy query budget is required")
        anchor = getattr(self, "_bound_kdb_anchor", None)
        if anchor is None or (getattr(self, "_bound_compile_result", None) is None
                              and getattr(self, "_native_inputs", None) is None):
            raise NpiHierarchyUnavailable("npi_prepared_context_required")
        budget.checkpoint()
        self._last_query_kdb_status = None
        started = time.monotonic()
        npisys_id, load_generation, load_ms = None, None, 0.0
        expected = (anchor.path, top, ("bounded_maps", anchor.identity_sha256))
        owner_thread = threading.get_ident()

        def prepare_owner():
            nonlocal npisys_id, load_generation, load_ms
            load_started = time.monotonic()
            if not self._ensure_loaded(anchor.path, top):
                raise NpiHierarchyUnavailable("npi_load_failed")
            load_ms = (time.monotonic() - load_started) * 1000
            budget.checkpoint()
            self._record_query_kdb_status()
            npisys_id = id(self._npi_modules[0])
            load_generation = _NPI_LOAD_GENERATIONS.get(npisys_id, 0)

        def require_owner():
            # Identity-only: cleanup must still run when the caller cancelled.
            if (threading.get_ident() != owner_thread or self._state != "ready"
                    or self._npi_modules is None or id(self._npi_modules[0]) != npisys_id
                    or _NPI_LOAD_GENERATIONS.get(npisys_id, 0) != load_generation
                    or _NPI_ACTIVE_DESIGNS.get(npisys_id) != expected):
                raise NpiHierarchyUnavailable("npi_loaded_generation_changed")

        def cleanup_failed():
            if (_NPI_LOAD_GENERATIONS.get(npisys_id, 0) == load_generation
                    and _NPI_ACTIVE_DESIGNS.get(npisys_id) == expected):
                _NPI_ACTIVE_DESIGNS.pop(npisys_id, None)
                _NPI_ACTIVE_DESIGN_META.pop(npisys_id, None)
                if self._npi_modules is not None and id(self._npi_modules[0]) == npisys_id:
                    self._clear_loaded_state(failed=True)

        identity = hashlib.sha256((anchor.identity_sha256 + "\0" + top).encode()).hexdigest()
        with _silence_native_stdio():
            with language_query_owner(top=top, artifact_identity=identity, budget=budget,
                                      require_owner=require_owner, cleanup_failed=cleanup_failed,
                                      prepare_owner=prepare_owner,
                                      degraded=lambda: self._loaded_degraded) as provider:
                result = execute(provider)
        require_owner()
        self._finish_bound_query(None)
        finish_hierarchy_query(result, budget)
        # Native cleanup and final map validation are mandatory even after an
        # analysis limit; expose their cost rather than hiding it in a cache hit.
        result["query_metrics"].update(
            native_handle_count=provider.handle_count,
            native_iterator_release_count=provider.iterator_releases,
            language_cleanup_ms=provider.cleanup_ms, design_load_ms=load_ms,
            query_with_cleanup_validation_ms=(time.monotonic() - started) * 1000,
        )
        return result

    def get_dynamic_step(self, signal_path: str, compile_log: str, *,
                         top_hint: str | None = None, simulator: str = "auto",
                         include_dependency_candidates: bool = False, **_kwargs) -> dict:
        from .dynamic_evidence import unsupported_step
        from .npi_dynamic import query_step
        self._last_query_kdb_status = None
        try:
            compile_result = getattr(self, "_bound_compile_result", None)
            if compile_result is None and getattr(self, "_native_inputs", None) is None:
                compile_result = parse_compile_log(compile_log, simulator)
            kdb = self._kdb_path_from(compile_result, compile_log)
            top = top_hint or self._top_from(compile_result)
            if not kdb or not top or not self._ensure_loaded(kdb, top):
                return self._finish_bound_query(unsupported_step(signal_path, self.name, "npi_load_failed"))
            self._record_query_kdb_status()
            with _silence_native_stdio():
                result = query_step(self, signal_path,
                                    include_dependency_candidates=include_dependency_candidates)
            return self._finish_bound_query(result)
        except (OperationCancelled, CaptureAborted, KdbBindingChanged, TimeoutError):
            raise
        except Exception:
            self._finish_bound_query(None)
            return unsupported_step(signal_path, self.name, "npi_dynamic_query_failed")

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
        self._last_query_kdb_status = None
        try:
            compile_result = getattr(self, "_bound_compile_result", None)
            if compile_result is None and getattr(self, "_native_inputs", None) is None:
                compile_result = parse_compile_log(compile_log, simulator)
            kdb_path = self._kdb_path_from(compile_result, compile_log)
            top = top_hint or self._top_from(compile_result)
            if not kdb_path or not top:
                result = self._fallback.find_driver(
                    signal_path, wave_path, compile_log,
                    top_hint=top_hint, recursive=recursive, max_depth=max_depth,
                    simulator=simulator,
                )
                result.setdefault("_npi_fallback_reason", "kdb_or_top_missing")
                return self._finish_bound_query(result)
            if not self._ensure_loaded(kdb_path, top):
                result = self._fallback.find_driver(
                    signal_path, wave_path, compile_log,
                    top_hint=top_hint, recursive=recursive, max_depth=max_depth,
                    simulator=simulator,
                )
                result.setdefault("_npi_fallback_reason", "npi_load_failed")
                return self._finish_bound_query(result)
            self._record_query_kdb_status()
            result = self._npi_find_driver(
                signal_path,
                wave_path,
                top,
                recursive=recursive,
            )
            return self._finish_bound_query(result)
        except (OperationCancelled, CaptureAborted, KdbBindingChanged, TimeoutError):
            raise
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("VerdiNpiBackend.find_driver failed: %s", exc)
            self._finish_bound_query(None)
            result = self._fallback.find_driver(
                signal_path, wave_path, compile_log,
                top_hint=top_hint, recursive=recursive, max_depth=max_depth,
                simulator=simulator,
            )
            result.setdefault("_npi_fallback_reason", f"exception: {exc}")
            return self._finish_bound_query(result)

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
        self._last_query_kdb_status = None
        try:
            compile_result = getattr(self, "_bound_compile_result", None)
            if compile_result is None and getattr(self, "_native_inputs", None) is None:
                compile_result = parse_compile_log(compile_log, simulator)
            kdb_path = self._kdb_path_from(compile_result, compile_log)
            top = top_hint or self._top_from(compile_result)
            if not kdb_path or not top:
                return self._fallback_with_reason(
                    signal_path, compile_log, top_hint, max_depth,
                    include_expr, kind_filter, simulator, "kdb_or_top_missing"
                )
            if not self._ensure_loaded(kdb_path, top):
                return self._fallback_with_reason(
                    signal_path, compile_log, top_hint, max_depth,
                    include_expr, kind_filter, simulator, "npi_load_failed"
                )
            self._record_query_kdb_status()
            result = self._npi_find_loads(
                signal_path, compile_result, kdb_path, top,
                include_expr, kind_filter, **({"activity_candidates": True} if activity_candidates else {}),
            )
            return self._finish_bound_query(result)
        except (OperationCancelled, CaptureAborted, KdbBindingChanged, TimeoutError):
            raise
        except Exception as exc:  # noqa: BLE001 - never crash the MCP server
            _LOG.warning("VerdiNpiBackend.find_loads failed: %s", exc)
            self._finish_bound_query(None)
            return self._fallback_with_reason(
                signal_path, compile_log, top_hint, max_depth,
                include_expr, kind_filter, simulator, f"exception: {exc}"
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
        self._last_query_kdb_status = None
        try:
            compile_result = getattr(self, "_bound_compile_result", None)
            if compile_result is None and getattr(self, "_native_inputs", None) is None:
                compile_result = parse_compile_log(compile_log, simulator)
            kdb_path = self._kdb_path_from(compile_result, compile_log)
            top = top_hint or self._top_from(compile_result)
            if not kdb_path or not top:
                return self._path_fallback(
                    from_signal, to_signal, expand_assigns,
                    reason="kdb_or_top_missing",
                )
            if not self._ensure_loaded(kdb_path, top):
                return self._path_fallback(
                    from_signal, to_signal, expand_assigns,
                    reason="npi_load_failed",
                )
            self._record_query_kdb_status()
            result = self._npi_find_path(
                from_signal, to_signal, expand_assigns=expand_assigns,
            )
            return self._finish_bound_query(result)
        except (OperationCancelled, CaptureAborted, KdbBindingChanged, TimeoutError):
            raise
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("VerdiNpiBackend.find_path failed: %s", exc)
            self._finish_bound_query(None)
            return self._path_fallback(
                from_signal, to_signal, expand_assigns,
                reason=f"exception: {exc}",
            )

    def _path_fallback(
        self,
        from_signal: str,
        to_signal: str,
        expand_assigns: bool,
        *,
        reason: str,
    ) -> dict[str, Any]:
        """Delegate to the static backend (which always returns
        static_backend_no_path_api) and tag the NPI-level reason so the
        dispatch layer can surface it through backend_status."""
        result = self._fallback.find_path(
            from_signal,
            to_signal,
            compile_log="",  # static backend does not consult it
            expand_assigns=expand_assigns,
        )
        result.setdefault("_npi_fallback_reason", reason)
        return self._finish_bound_query(result)

    def _npi_find_path(
        self,
        from_signal: str,
        to_signal: str,
        *,
        expand_assigns: bool,
    ) -> dict[str, Any]:
        _, netlist = self._npi_modules  # type: ignore[misc]
        base: dict[str, Any] = {
            "from_signal": from_signal,
            "to_signal": to_signal,
            "found": False,
            "hops": 0,
            "path": [],
            "expand_assigns": expand_assigns,
            "unsupported_reason": None,
            "backend": "verdi_npi",
        }

        from_hdl = self._resolve_net(netlist, from_signal)
        if from_hdl is None:
            base["unsupported_reason"] = "from_not_found"
            return base
        to_hdl = self._resolve_net(netlist, to_signal)
        if to_hdl is None:
            base["unsupported_reason"] = "to_not_found"
            return base

        # Same-net is structurally valid: the user asked about a path
        # between two names that resolve to the same elaborated net
        # (e.g. via get_actual_net alias). Surface it as a one-hop
        # "found" with hops=0 so the caller does not have to special-case.
        if from_hdl == to_hdl:
            base["found"] = True
            base["path"] = [self._format_path_hop(from_hdl, 0, is_endpoint=True)]
            return base

        try:
            with _silence_native_stdio():
                hdl_list = netlist.sig_to_sig_conn_list(
                    from_hdl, to_hdl, assign_cell=expand_assigns,
                ) or []
        except _FATAL_QUERY_ERRORS:
            raise
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("sig_to_sig_conn_list failed: %s", exc)
            base["unsupported_reason"] = "npi_call_failed"
            base["_npi_call_error"] = str(exc)
            return base

        if not hdl_list:
            base["unsupported_reason"] = "not_connected"
            return base

        last_idx = len(hdl_list) - 1
        base["path"] = [
            self._format_path_hop(
                h, idx, is_endpoint=(idx == 0 or idx == last_idx),
            )
            for idx, h in enumerate(hdl_list)
        ]
        base["found"] = True
        base["hops"] = max(0, len(hdl_list) - 1)
        return base

    def _format_path_hop(
        self,
        net_hdl: Any,
        index: int,
        *,
        is_endpoint: bool,
    ) -> dict[str, Any]:
        try:
            net_path = net_hdl.full_name() if hasattr(net_hdl, "full_name") else None
        except _FATAL_QUERY_ERRORS:
            raise
        except Exception:  # noqa: BLE001
            net_path = None
        scope_inst = _scope_inst_of(net_hdl)
        scope_path: str | None = None
        if scope_inst is not None:
            try:
                scope_path = (
                    scope_inst.full_name()
                    if hasattr(scope_inst, "full_name") else None
                )
            except _FATAL_QUERY_ERRORS:
                raise
            except Exception:  # noqa: BLE001
                scope_path = None
        file_val, line_val = _inst_src_info(scope_inst)
        return {
            "index": index,
            "net_path": net_path or "",
            "scope_inst": scope_path,
            "source_file": file_val,
            "source_line": line_val,
            "is_endpoint": is_endpoint,
            "source_info_origin": (
                "npi" if (file_val is not None or line_val is not None) else None
            ),
            "backend": "verdi_npi",
        }

    def collect_instance_src_map(
        self,
        compile_log: str,
        simulator: str = "auto",
        *,
        instance_paths: tuple[str, ...] | None = None,
        top_hint: str | None = None,
    ) -> dict[str, tuple[str | None, int | None]]:
        """Return ``full_path -> (file, line)`` from the elaborated netlist.

        Used by ``build_tb_hierarchy`` to upgrade compile-log-derived
        source info with NPI's elaborated truth.  When ``instance_paths`` is
        supplied, query only those already-proved hierarchy paths through
        ``netlist.get_inst``; the legacy recursive full walk remains available
        to direct callers that omit it. ``top_hint`` selects an explicitly
        requested elaborated top instead of silently reusing the compile-log
        primary top. NPI failures return an empty dict so the caller can keep
        going without annotation; cooperative cancellation still propagates.
        """
        started = time.perf_counter()
        rss_start_kib = read_process_rss_kib()
        self._last_instance_binding_map = {}
        metrics: dict[str, Any] = {
            "status": "started",
            "compile_parse_wall_ms": 0.0,
            "compile_context_cache_hit": 0,
            "kdb_probe_wall_ms": 0.0,
            "design_load_wall_ms": 0.0,
            "top_list_wall_ms": 0.0,
            "instance_walk_wall_ms": 0.0,
            "instance_lookup_wall_ms": 0.0,
            "lookup_mode": (
                "target_paths" if instance_paths is not None else "full_walk"
            ),
            "requested_instance_count": 0,
            "lookup_error_count": 0,
            "top_instance_count": 0,
            "instance_visited_count": 0,
            "source_entry_count": 0,
            "binding_entry_count": 0,
            "binding_lookup_miss_count": 0,
            "binding_path_mismatch_count": 0,
            "depth_limit_count": 0,
            "full_name_error_count": 0,
            "child_list_error_count": 0,
            "design_load_cache_hit": 0,
            "rss_start_kib": rss_start_kib,
            "rss_after_load_kib": None,
            "rss_peak_kib": rss_start_kib,
            "rss_end_kib": None,
        }
        self._last_instance_src_map_metrics = metrics

        def _sample_rss() -> int | None:
            rss_kib = read_process_rss_kib()
            if isinstance(rss_kib, int):
                peak_kib = metrics.get("rss_peak_kib")
                metrics["rss_peak_kib"] = max(
                    int(peak_kib) if isinstance(peak_kib, int) else 0,
                    rss_kib,
                )
            return rss_kib

        def _finish(status: str) -> None:
            metrics["status"] = status
            metrics["total_wall_ms"] = round(
                (time.perf_counter() - started) * 1000.0,
                3,
            )
            metrics["rss_end_kib"] = _sample_rss()

        try:
            phase_started = time.perf_counter()
            compile_result, context_cache_hit = self._hierarchy_lookup_context(
                compile_log, simulator
            )
            metrics["compile_context_cache_hit"] = int(context_cache_hit)
            metrics["compile_parse_wall_ms"] = round(
                (time.perf_counter() - phase_started) * 1000.0,
                3,
            )
            phase_started = time.perf_counter()
            kdb_path = self._kdb_path_from(compile_result, compile_log)
            metrics["kdb_probe_wall_ms"] = round(
                (time.perf_counter() - phase_started) * 1000.0,
                3,
            )
            top = top_hint or self._top_from(compile_result)
            if not kdb_path or not top:
                _finish("missing_kdb_or_top")
                return {}
            metrics["design_load_cache_hit"] = int(
                self._state == "ready"
                and self._loaded_kdb == kdb_path
                and self._loaded_top == top
            )
            phase_started = time.perf_counter()
            if not self._ensure_loaded(kdb_path, top):
                metrics["design_load_wall_ms"] = round(
                    (time.perf_counter() - phase_started) * 1000.0,
                    3,
                )
                metrics["rss_after_load_kib"] = _sample_rss()
                _finish("design_load_failed")
                return {}
            metrics["design_load_wall_ms"] = round(
                (time.perf_counter() - phase_started) * 1000.0,
                3,
            )
            metrics["rss_after_load_kib"] = _sample_rss()
        except _FATAL_QUERY_ERRORS:
            raise
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("collect_instance_src_map setup failed: %s", exc)
            _finish("setup_failed")
            return {}

        _, netlist = self._npi_modules  # type: ignore[misc]
        out: dict[str, tuple[str | None, int | None]] = {}
        if instance_paths is not None and not hasattr(netlist, "get_inst"):
            metrics["lookup_mode"] = "target_paths_unavailable"
            _finish("targeted_lookup_unavailable")
            return {}
        if instance_paths is not None:
            ordered_paths = tuple(
                dict.fromkeys(
                    path
                    for path in instance_paths
                    if isinstance(path, str) and path
                )
            )
            metrics["requested_instance_count"] = len(ordered_paths)
            phase_started = time.perf_counter()
            with _silence_native_stdio():
                for index, path in enumerate(ordered_paths):
                    if index % 256 == 0:
                        check_cancelled()
                    metrics["instance_visited_count"] += 1
                    try:
                        inst = netlist.get_inst(path)
                    except _FATAL_QUERY_ERRORS:
                        raise
                    except Exception:  # noqa: BLE001
                        metrics["lookup_error_count"] += 1
                        continue
                    if inst is None:
                        metrics["binding_lookup_miss_count"] += 1
                        continue
                    actual_path = _inst_full_name(inst)
                    if actual_path != path:
                        metrics["binding_path_mismatch_count"] += 1
                        continue
                    file_val, line_val = _inst_src_info(inst)
                    definition_name = _inst_definition_name(inst)
                    if definition_name:
                        binding_line = (
                            line_val
                            if isinstance(line_val, int)
                            and not isinstance(line_val, bool)
                            and line_val > 0
                            else None
                        )
                        self._last_instance_binding_map[path] = (
                            NpiInstanceBindingFact(
                                path=path,
                                definition_name=definition_name,
                                source_file=str(file_val) if file_val else None,
                                source_line=binding_line,
                            )
                        )
                        metrics["binding_entry_count"] += 1
                    if file_val is None and line_val is None:
                        continue
                    out[path] = (file_val, line_val)
                    metrics["source_entry_count"] += 1
            metrics["instance_lookup_wall_ms"] = round(
                (time.perf_counter() - phase_started) * 1000.0,
                3,
            )
            _finish("completed")
            return out

        try:
            phase_started = time.perf_counter()
            with _silence_native_stdio():
                top_list = netlist.get_top_inst_list() or []
            metrics["top_list_wall_ms"] = round(
                (time.perf_counter() - phase_started) * 1000.0,
                3,
            )
        except _FATAL_QUERY_ERRORS:
            raise
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("get_top_inst_list failed: %s", exc)
            _finish("top_list_failed")
            return {}
        metrics["top_instance_count"] = len(top_list)
        walk_stats = {
            "instance_visited_count": 0,
            "source_entry_count": 0,
            "depth_limit_count": 0,
            "full_name_error_count": 0,
            "child_list_error_count": 0,
        }
        phase_started = time.perf_counter()
        for inst in top_list:
            _walk_inst_src(inst, out, stats=walk_stats)
        metrics["instance_walk_wall_ms"] = round(
            (time.perf_counter() - phase_started) * 1000.0,
            3,
        )
        metrics.update(walk_stats)
        _finish("completed")
        return out

    @property
    def instance_src_map_metrics(self) -> dict[str, Any] | None:
        """Return privacy-safe metrics from the latest hierarchy source walk."""

        return (
            dict(self._last_instance_src_map_metrics)
            if self._last_instance_src_map_metrics is not None
            else None
        )

    def collect_instance_binding_map(
        self,
        compile_log: str,
        simulator: str = "auto",
        *,
        instance_paths: tuple[str, ...],
        top_hint: str | None = None,
    ) -> dict[str, NpiInstanceBindingFact]:
        """Return exact target-path instance/definition facts without a walk."""

        self.collect_instance_src_map(
            compile_log,
            simulator,
            instance_paths=instance_paths,
            top_hint=top_hint,
        )
        return dict(self._last_instance_binding_map)

    def build_hierarchy_provider(
        self,
        compile_log: str,
        signal_path: str,
        simulator: str = "auto",
        *,
        top_hint: str | None = None,
        max_candidate_paths: int = 256,
    ) -> NpiHierarchyProvider | None:
        """Build one bounded exact-prefix NPI hierarchy fragment.

        This is an explicit provider operation for differential evaluation and
        future routing. It never calls ``get_top_inst_list`` or ``inst_list``;
        each candidate is one dotted prefix of the target signal and is queried
        by exact ``netlist.get_inst``. Missing generate-block prefixes are safe
        misses. The normal hierarchy build does not invoke this method.
        """

        started = time.perf_counter()
        metrics: dict[str, Any] = {
            "status": "started",
            "candidate_path_limit": max_candidate_paths,
            "candidate_path_count": 0,
            "binding_count": 0,
            "matched_ancestor_count": 0,
            "total_wall_ms": 0.0,
        }
        self._last_hierarchy_provider_metrics = metrics

        def _finish(status: str) -> None:
            metrics["status"] = status
            metrics["total_wall_ms"] = round(
                (time.perf_counter() - started) * 1000.0,
                3,
            )

        if (
            not isinstance(max_candidate_paths, int)
            or isinstance(max_candidate_paths, bool)
            or not 1 <= max_candidate_paths <= 1024
        ):
            _finish("candidate_limit_invalid")
            return None
        top = top_hint
        if not top:
            try:
                compile_result, _ = self._hierarchy_lookup_context(
                    compile_log, simulator
                )
                top = self._top_from(compile_result)
            except _FATAL_QUERY_ERRORS:
                raise
            except Exception:  # noqa: BLE001
                _finish("top_unresolved")
                return None
        if not top:
            _finish("top_unresolved")
            return None
        try:
            candidates = hierarchy_candidate_instance_paths(
                top=top,
                signal_path=signal_path,
                max_candidates=max_candidate_paths,
            )
        except HierarchyCandidateLimitExceeded:
            _finish("candidate_limit_exceeded")
            return None
        except ValueError:
            _finish("candidate_limit_invalid")
            return None
        metrics["candidate_path_count"] = len(candidates)
        if not candidates:
            _finish("target_scope_invalid")
            return None
        facts = self.collect_instance_binding_map(
            compile_log,
            simulator,
            instance_paths=candidates,
            top_hint=top,
        )
        metrics["binding_count"] = len(facts)
        if top not in facts:
            _finish("top_binding_unavailable")
            return None
        identity = hashlib.sha256(
            "\0".join((self._loaded_kdb or "unloaded_kdb", top)).encode()
        ).hexdigest()
        try:
            provider = NpiHierarchyProvider(
                tuple(facts.values()),
                top=top,
                design_identity=identity,
            )
        except ValueError:
            _finish("binding_fragment_invalid")
            return None
        resolution = provider.resolve_scope(top=top, signal_path=signal_path)
        if resolution is None:
            _finish("target_scope_unresolved")
            return None
        metrics["matched_ancestor_count"] = len(resolution.ancestors)
        _finish(
            "completed"
            if resolution.status == "resolved"
            else "completed_deferred"
        )
        return provider

    @property
    def hierarchy_provider_metrics(self) -> dict[str, Any] | None:
        return (
            dict(self._last_hierarchy_provider_metrics)
            if self._last_hierarchy_provider_metrics is not None
            else None
        )

    def _hierarchy_lookup_context(
        self, compile_log: str, simulator: str
    ) -> tuple[dict[str, Any], bool]:
        """Reuse one stat-anchored compile parse for targeted hierarchy reads."""

        check_cancelled()
        try:
            path = os.path.realpath(compile_log)
            stat_result = os.stat(path)
            key: tuple[Any, ...] | None = (
                path,
                simulator,
                stat_result.st_dev,
                stat_result.st_ino,
                stat_result.st_size,
                stat_result.st_mtime_ns,
                stat_result.st_ctime_ns,
            )
        except OSError:
            key = None
        if (
            key is not None
            and self._hierarchy_context_cache is not None
            and self._hierarchy_context_cache[0] == key
        ):
            return self._hierarchy_context_cache[1], True
        compile_result = parse_compile_log(compile_log, simulator)
        if key is not None:
            self._hierarchy_context_cache = (key, compile_result)
        return compile_result, False

    # ── lifecycle ─────────────────────────────────────────────────────

    def _ensure_loaded(self, kdb_path: str, top: str) -> bool:
        anchor = getattr(self, "_bound_kdb_anchor", None)
        if anchor is not None:
            if os.path.abspath(kdb_path) != anchor.path:
                raise KdbBindingChanged()
            anchor.require_current()
        identity = ("bounded_maps", anchor.identity_sha256) if anchor is not None else kdb_identity(kdb_path)
        if (self._state == "ready" and self._loaded_kdb == kdb_path and self._loaded_top == top
                and self._npi_modules is not None
                and _NPI_ACTIVE_DESIGNS.get(id(self._npi_modules[0])) == (kdb_path, top, identity)):
            return True
        if self._state == "failed":
            return False
        if self._npi_modules is None:
            if NPI_VENDOR_DIRECT:
                # Configure before importing the SDK. Seed an empty/absent
                # spelling from the other to preserve existing proxy exceptions.
                for key, other in (("NO_PROXY", "no_proxy"), ("no_proxy", "NO_PROXY")):
                    current = os.environ.get(key) or os.environ.get(other, "")
                    entries = {item.strip().lower() for item in current.split(",")}
                    missing = [
                        domain for domain in ("srv1.sw.synopsys.com", ".updates.synopsys.com")
                        if domain not in entries
                    ]
                    os.environ[key] = current + ("," if current and missing else "") + ",".join(missing)
            modules = _import_pynpi()
            if modules is None:
                self._state = "failed"
                return False
            self._npi_modules = modules

        npisys, netlist = self._npi_modules
        npisys_id = id(npisys)
        if (
            npisys_id in _NPI_INITIALIZED_IDS
            and _NPI_ACTIVE_DESIGNS.get(npisys_id) == (kdb_path, top, identity)
        ):
            degraded, error_count, error_log = _NPI_ACTIVE_DESIGN_META.get(
                npisys_id, (False, None, None)
            )
            self._state = "ready"
            self._loaded_kdb = kdb_path
            self._loaded_top = top
            self._loaded_degraded = degraded
            self._degraded_error_count = error_count
            self._degraded_error_log = error_log
            self._finish_bound_query(None)
            return True
        dbdir = _simflow_dbdir(kdb_path)
        try:
            with _silence_native_stdio():
                if npisys_id not in _NPI_INITIALIZED_IDS:
                    # init may return 0 if NPI was already initialised by
                    # someone else in this process; trust load_design to
                    # surface real failures.
                    npisys.init(["traceweave_npi"])
                    _NPI_INITIALIZED_IDS.add(npisys_id)
                    # Verdi registers a C atexit() that prints its
                    # license banner during process shutdown. Install
                    # our Python atexit hook *after* init so our
                    # fd-redirect runs before Verdi's banner write.
                    _install_shutdown_banner_silencer()

                old_state = self._state
                old_kdb, old_top = self._loaded_kdb, self._loaded_top
                old_degraded = self._loaded_degraded
                old_error_count = self._degraded_error_count
                old_error_log = self._degraded_error_log
                old_active = _NPI_ACTIVE_DESIGNS.pop(npisys_id, None)
                old_active_meta = _NPI_ACTIVE_DESIGN_META.pop(npisys_id, None)
                _NPI_LOAD_GENERATIONS[npisys_id] = _NPI_LOAD_GENERATIONS.get(npisys_id, 0) + 1
                rc = npisys.load_design([
                    "traceweave_npi",
                    "-simflow", "-dbdir", dbdir,
                    "-top", top,
                ])
                degraded = (
                    rc == 0
                    and NPI_ALLOW_DEGRADED_KDB
                    and kdb_has_elaboration_errors(kdb_path)
                    and self._netlist_usable(netlist, top)
                )
                if rc != 1 and not degraded:
                    # Failed load wipes the previously loaded case in NPI.
                    # Best-effort restore so subsequent calls can still hit cache.
                    if old_kdb and old_top:
                        _NPI_LOAD_GENERATIONS[npisys_id] += 1
                        restore_rc = npisys.load_design([
                            "traceweave_npi",
                            "-simflow", "-dbdir", _simflow_dbdir(old_kdb),
                            "-top", old_top,
                        ])
                        restored = restore_rc == 1 or (
                            restore_rc == 0
                            and old_degraded
                            and self._netlist_usable(netlist, old_top)
                        )
                        if restored:
                            # Restore only the identity already owned by this
                            # backend; never bless a fresh stat as its old load.
                            if old_active is not None and old_active[:2] == (old_kdb, old_top):
                                _NPI_ACTIVE_DESIGNS[npisys_id] = old_active
                                if old_active_meta is not None:
                                    _NPI_ACTIVE_DESIGN_META[npisys_id] = old_active_meta
                            self._state = old_state
                            self._loaded_kdb = old_kdb
                            self._loaded_top = old_top
                            self._loaded_degraded = old_degraded
                            self._degraded_error_count = old_error_count
                            self._degraded_error_log = old_error_log
                        else:
                            _NPI_ACTIVE_DESIGNS.pop(npisys_id, None)
                            _NPI_ACTIVE_DESIGN_META.pop(npisys_id, None)
                            self._clear_loaded_state(failed=True)
                    self._finish_bound_query(None)
                    return False
            self._state = "ready"
            _NPI_ACTIVE_DESIGNS[npisys_id] = (kdb_path, top, identity)
            self._loaded_kdb = kdb_path
            self._loaded_top = top
            self._loaded_degraded = degraded
            if degraded:
                (
                    self._degraded_error_count,
                    self._degraded_error_log,
                ) = read_kdb_elab_error_metadata(kdb_path)
            else:
                self._degraded_error_count = None
                self._degraded_error_log = None
            _NPI_ACTIVE_DESIGN_META[npisys_id] = (
                self._loaded_degraded,
                self._degraded_error_count,
                self._degraded_error_log,
            )
            self._finish_bound_query(None)
            return True
        except (OperationCancelled, CaptureAborted, KdbBindingChanged, TimeoutError):
            _NPI_ACTIVE_DESIGNS.pop(id(npisys), None)
            _NPI_ACTIVE_DESIGN_META.pop(id(npisys), None)
            self._clear_loaded_state(failed=True)
            raise
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("npisys.load_design crashed: %s", exc)
            self._clear_loaded_state(failed=True)
            self._finish_bound_query(None)
            return False

    def _netlist_usable(self, netlist: Any, top: str) -> bool:
        """Require a non-empty netlist and the requested top when inspectable."""

        if not hasattr(netlist, "get_top_inst_list"):
            return False
        try:
            with _silence_native_stdio():
                top_list = netlist.get_top_inst_list() or []
        except _FATAL_QUERY_ERRORS:
            raise
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("degraded KDB top-instance self-check failed: %s", exc)
            return False
        if not top_list:
            return False

        names: set[str] = set()
        for inst in top_list:
            if isinstance(inst, str):
                names.add(inst)
                continue
            for accessor in ("full_name", "name", "def_name"):
                member = getattr(inst, accessor, None)
                if member is None:
                    continue
                try:
                    value = member() if callable(member) else member
                except _FATAL_QUERY_ERRORS:
                    raise
                except Exception:  # noqa: BLE001
                    continue
                if isinstance(value, str) and value:
                    names.add(value)
        if not names:
            return True
        normalized_top = top.split("(@", 1)[0]
        return any(
            name.split("(@", 1)[0] == normalized_top
            or name.endswith(f".{normalized_top}")
            or name.endswith(f"/{normalized_top}")
            for name in names
        )

    def _clear_loaded_state(self, *, failed: bool) -> None:
        self._state = "failed" if failed else "uninit"
        self._loaded_kdb = None
        self._loaded_top = None
        self._loaded_degraded = False
        self._degraded_error_count = None
        self._degraded_error_log = None
        self._last_query_kdb_status = None

    @property
    def kdb_load_quality(self) -> str:
        return "degraded" if self._loaded_degraded else "clean"

    @property
    def kdb_status(self) -> dict[str, Any] | None:
        return (
            dict(self._last_query_kdb_status)
            if self._last_query_kdb_status is not None
            else None
        )

    def _record_query_kdb_status(self) -> None:
        self._last_query_kdb_status = {
            "load_quality": self.kdb_load_quality,
            "error_count": self._degraded_error_count,
            "error_log": self._degraded_error_log,
        }

    # ── querying ──────────────────────────────────────────────────────

    def _npi_find_loads(
        self,
        signal_path: str,
        compile_result: dict[str, Any],
        kdb_path: str,
        top: str,
        include_expr: bool,
        kind_filter: list[str] | None,
        activity_candidates: bool = False,
    ) -> dict[str, Any]:
        _, netlist = self._npi_modules  # type: ignore[misc]
        net = self._resolve_net(netlist, signal_path)
        rtl_name = signal_path.split(".")[-1]
        instance_path = signal_path.rsplit(".", 1)[0] if "." in signal_path else signal_path
        result: dict[str, Any] = {
            "signal_path": signal_path,
            "resolved_rtl_name": rtl_name,
            "resolved_module": top,
            "resolved_instance_path": instance_path,
            "loads": [],
            "completeness": (
                "approximate" if self._loaded_degraded else "exact"
            ),
            "stopped_at": None,
            "unsupported_reason": None,
            "backend": "verdi_npi",
        }
        if net is None:
            result["stopped_at"] = "signal_path_unresolved_in_npi"
            return result

        try:
            with _silence_native_stdio():
                raw_loads = net.load_list() or []
        except _FATAL_QUERY_ERRORS:
            raise
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("net.load_list crashed for %s: %s", signal_path, exc)
            result["stopped_at"] = "npi_load_list_failed"
            return result

        keep = set(kind_filter) if kind_filter else None
        (
            direct_handles,
            boundary_work_truncated,
            recovery_failed,
        ) = self._bounded_direct_load_handles(
            net,
            raw_loads,
            handle_limit=DEFAULT_NPI_LOAD_HANDLE_LIMIT,
            state_limit=DEFAULT_NPI_LOAD_BOUNDARY_STATE_LIMIT,
        )
        loads, output_truncated, format_work_truncated, _ = (
            self._bounded_format_load_handles(
                direct_handles,
                include_expr=include_expr,
                keep=keep, activity_candidates=activity_candidates,
                output_limit=DEFAULT_LOAD_OUTPUT_LIMIT,
                handle_limit=DEFAULT_NPI_LOAD_HANDLE_LIMIT,
            )
        )
        output_limit = DEFAULT_LOAD_OUTPUT_LIMIT
        work_truncated = boundary_work_truncated or format_work_truncated

        incomplete_reasons: list[str] = []
        if output_truncated:
            incomplete_reasons.append("output_limit")
        if work_truncated:
            incomplete_reasons.append("work_limit")
        if recovery_failed:
            incomplete_reasons.append("coverage_incomplete")
        if self._loaded_degraded:
            incomplete_reasons.append("backend_degraded")
        exhaustive = not incomplete_reasons
        result["loads"] = loads
        result["enumeration"] = {
            "returned_count": len(loads),
            "output_limit": output_limit,
            "output_truncated": output_truncated,
            "search_exhaustive": exhaustive,
            "incomplete_reasons": incomplete_reasons,
            "continuation_supported": False,
        }
        if not exhaustive:
            result["completeness"] = "approximate"
        if recovery_failed:
            result["stopped_at"] = "npi_boundary_recovery_failed"
        elif output_truncated:
            result["stopped_at"] = "npi_load_output_limit"
        elif work_truncated:
            result["stopped_at"] = "npi_load_work_limit"
        if not result["loads"]:
            result["stopped_at"] = result["stopped_at"] or "no_npi_loads"
        return result

    def _bounded_direct_load_handles(
        self,
        initial_net: Any,
        initial_handles: list[Any],
        *,
        handle_limit: int,
        state_limit: int,
    ) -> tuple[list[Any], bool, bool]:
        """Collect direct consumers while transparently crossing output ports.

        NPI models a child output as a load on the child's local net.  That
        port is a hierarchy boundary, not the design-level consumer.  Follow
        only its paired parent net and call ``load_list`` again; never invoke
        ``fan_out_reg_list``, whose native implementation materialises an
        unbounded combinational cone before Python can apply a result slice.
        """

        queue: list[tuple[Any, list[Any] | None]] = [(initial_net, initial_handles)]
        visited: set[tuple[str, str] | tuple[str, int]] = set()
        consumers: list[Any] = []
        inspected = 0
        work_truncated = False
        recovery_failed = False

        while queue:
            check_cancelled()
            current, supplied_handles = queue.pop(0)
            state_key = _npi_handle_key(current)
            if state_key in visited:
                continue
            if len(visited) >= state_limit:
                work_truncated = True
                break
            visited.add(state_key)
            if supplied_handles is None:
                try:
                    with _silence_native_stdio():
                        handles = current.load_list() or []
                except _FATAL_QUERY_ERRORS:
                    raise
                except Exception as exc:  # noqa: BLE001
                    _LOG.warning("NPI boundary load_list failed: %s", exc)
                    recovery_failed = True
                    continue
            else:
                handles = supplied_handles

            remaining = handle_limit - inspected
            if remaining <= 0:
                work_truncated = True
                break
            if len(handles) > remaining:
                work_truncated = True
            bounded_handles = handles[:remaining]
            inspected += len(bounded_handles)

            for hdl in bounded_handles:
                check_cancelled()
                if not _is_output_boundary_load(hdl):
                    consumers.append(hdl)
                    continue
                try:
                    with _silence_native_stdio():
                        peer = hdl.connected_pin()
                        parent_net = peer.connected_net() if peer is not None else None
                except _FATAL_QUERY_ERRORS:
                    raise
                except Exception as exc:  # noqa: BLE001
                    _LOG.warning("NPI output-boundary recovery failed: %s", exc)
                    recovery_failed = True
                    continue
                if parent_net is not None and _npi_handle_key(parent_net) not in visited:
                    queue.append((parent_net, None))

        return consumers, work_truncated, recovery_failed

    def _bounded_format_load_handles(
        self,
        handles: list[Any],
        *,
        include_expr: bool,
        keep: set[str] | None,
        output_limit: int,
        handle_limit: int,
        activity_candidates: bool = False,
    ) -> tuple[list[dict[str, Any]], bool, bool, int]:
        """Format a bounded handle prefix and publish every lost-coverage fact."""

        inspected = min(len(handles), handle_limit)
        formatted: list[dict[str, Any]] = []
        for hdl in handles[:handle_limit]:
            check_cancelled()
            entry = self._format_load(hdl, include_expr=include_expr)
            if entry is None:
                continue
            if keep is not None and entry["kind"] not in keep:
                continue
            if activity_candidates and len(formatted) < output_limit:
                from .npi_dynamic import consumer_candidates
                entry["_activity_candidates"] = consumer_candidates(hdl) or [dict(pin=entry.get("_npi_raw"))]
            formatted.append(entry)
        deduped = _dedup(formatted)
        output_truncated = len(deduped) > output_limit
        work_truncated = len(handles) > handle_limit
        return (
            deduped[:output_limit],
            output_truncated,
            work_truncated,
            inspected,
        )

    def _npi_find_driver(
        self,
        signal_path: str,
        wave_path: str,
        top: str,
        *,
        recursive: bool = False,
    ) -> dict[str, Any]:
        _, netlist = self._npi_modules  # type: ignore[misc]
        rtl_name = signal_path.split(".")[-1]
        instance_path = signal_path.rsplit(".", 1)[0] if "." in signal_path else top
        net = self._resolve_net(netlist, signal_path)
        # Prefer NPI's own scope_inst().def_name() for the module name —
        # ``top`` is only a last-resort placeholder when the net is
        # unresolvable.
        resolved_module = _module_of(net) or top
        base = {
            "signal_path": signal_path,
            "wave_path": wave_path,
            "resolved_rtl_name": rtl_name,
            "resolved_module": resolved_module,
            "resolved_instance_path": instance_path,
            "driver_status": "unsupported",
            "driver_kind": None,
            "source_file": None,
            "source_line": None,
            "expression_summary": None,
            "upstream_signals": [],
            "instance_port_connections": None,
            "confidence": "exact",
            "unsupported_reason": None,
            "stopped_at": None,
            "recursive": recursive,
            "driver_chain": None,
            "chain_summary": None,
            "traversal": None,
            "backend": "verdi_npi",
        }

        if net is None:
            base["driver_status"] = "unsupported"
            base["unsupported_reason"] = "signal_path_unresolved_in_npi"
            base["stopped_at"] = "signal_path_unresolved_in_npi"
            return base

        try:
            with _silence_native_stdio():
                drivers = net.driver_list() or []
        except _FATAL_QUERY_ERRORS:
            raise
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("net.driver_list crashed for %s: %s", signal_path, exc)
            base["driver_status"] = "unsupported"
            base["unsupported_reason"] = "npi_driver_list_failed"
            base["stopped_at"] = "npi_driver_list_failed"
            return base

        if not drivers:
            base["driver_status"] = "unsupported"
            base["unsupported_reason"] = "no_npi_drivers"
            base["stopped_at"] = "no_npi_drivers"
            return base

        direct_work_truncated = len(drivers) > DEFAULT_NPI_DRIVER_STATE_LIMIT
        drivers = drivers[:DEFAULT_NPI_DRIVER_STATE_LIMIT]

        # The net's own loads, used to detect the misattribution where NPI
        # reports a LOAD (or an interface-slice alias of a load) as the driver:
        # the true driver is testbench/behavioral (procedural drive via virtual
        # interface + clocking block), invisible to NPI's RTL fan-in.
        load_raws = self._net_load_raws(net)

        # Load-alias short-circuit BEFORE fan-in. The judgment must be keyed on
        # NPI's ORIGINAL driver_list (what it *claims* drives the net), not on
        # the fan-in result: when the driver_list head is an interface-slice
        # alias of a load and no genuine RTL register driver remains, the net
        # has no RTL driver regardless of recursive/boundary. Deciding here is
        # what covers recursive=True — otherwise fan-in walks across the
        # boundary to a downstream LOAD register (e.g. an AHB matrix lock_owner
        # that merely READS the net) and the (lock_owner, load_list) comparison
        # misses because lock_owner is in fan-OUT, not the net's load_list.
        # FP-safe: a real self-referential counter's driver_list head is a
        # genuine Reg cell that is NOT in its own load_list (the load is a
        # distinct Add/Assignment), so it never short-circuits.
        driver_pairs = [
            (hdl, fmt)
            for hdl, fmt in ((h, self._format_driver(h)) for h in drivers)
            if fmt is not None
        ]
        if driver_pairs:
            pre = self._loadcheck_head([f for _, f in driver_pairs], load_raws)
            if pre == "testbench" and not direct_work_truncated:
                return self._apply_testbench_driven(
                    base, _testbench_verdict(driver_pairs[0][1]),
                )
            if isinstance(pre, int):
                # Promote the genuine RTL driver so boundary detection and the
                # downstream formatting use it as head, not the load-alias.
                driver_pairs = [driver_pairs[pre]] + driver_pairs[:pre] + driver_pairs[pre + 1:]
                drivers = [hdl for hdl, _ in driver_pairs]

        # Detect "boundary-only" drivers: every reported driver is a raw
        # hierarchy port (no synthesized cell tag — i.e. no ':' in name).
        # These are NPI's way of saying "the net is a module port; the
        # real driver lives across the boundary". For both recursive and
        # non-recursive callers, walking through with fan_in_reg_list is
        # strictly more useful than reporting the port-as-self.
        boundary_only = all(_is_boundary_driver(d) for d in drivers)
        if recursive or boundary_only:
            chain, traversal = self._bounded_fan_in_chain(
                net,
                signal_path,
                top,
                state_limit=DEFAULT_NPI_DRIVER_STATE_LIMIT,
                output_limit=DEFAULT_DRIVER_OUTPUT_LIMIT,
                initial_work_truncated=direct_work_truncated,
            )
            base["traversal"] = traversal
            if chain is not None:
                decision = self._loadcheck_head(chain, load_raws)
                if decision == "testbench":
                    if traversal["search_exhaustive"]:
                        return self._apply_testbench_driven(
                            base, _testbench_verdict(chain[0]),
                        )
                    # The observed head is definitely a LOAD alias, but a
                    # bounded/degraded traversal cannot prove that no genuine
                    # driver exists beyond its coverage. Never return the
                    # contradicted load as a positive driver fact.
                    traversal["returned_fact_count"] = 0
                    base.update({
                        "driver_status": "partial",
                        "confidence": "partial",
                        "unsupported_reason": "npi_driver_load_alias_inconclusive",
                        "stopped_at": "npi_driver_traversal_incomplete",
                    })
                    return base
                if isinstance(decision, int):
                    chain = [chain[decision]] + chain[:decision] + chain[decision + 1:]
                return self._apply_chain(base, chain, signal_path, recursive)
            # fan_in unavailable / failed — fall through to single-hop
            # formatting so we surface *something* instead of crashing.

        formatted = [d for d in (self._format_driver(h) for h in drivers) if d is not None]
        if not formatted:
            base["driver_status"] = "unsupported"
            base["unsupported_reason"] = "all_drivers_unformattable"
            return base

        # The driver_list load-alias check + genuine-driver promotion already ran
        # above (the single source of truth — that is what covers recursive=True);
        # ``formatted`` here just re-formats the same, possibly-reordered drivers,
        # so its head is already the promoted genuine driver. Only drop the
        # cross-check scratch field before the hops enter the result schema.
        direct_output_truncated = len(formatted) > DEFAULT_DRIVER_OUTPUT_LIMIT
        formatted = [
            _strip_npi_raw(d) for d in formatted[:DEFAULT_DRIVER_OUTPUT_LIMIT]
        ]
        if base["traversal"] is None:
            base["traversal"] = self._driver_traversal_receipt(
                returned_fact_count=len(formatted),
                output_truncated=direct_output_truncated,
                visited_state_count=min(
                    len(drivers), DEFAULT_NPI_DRIVER_STATE_LIMIT
                ),
                state_truncated=direct_work_truncated,
            )
        else:
            # The bounded native fan-in path was unavailable or failed, so the
            # surfaced facts come from the already materialized direct-driver
            # list. Keep the fan-in diagnostics but make the public count and
            # truncation fields describe the facts actually returned.
            traversal = dict(base["traversal"])
            traversal["returned_fact_count"] = len(formatted)
            traversal["output_truncated"] = bool(
                traversal.get("output_truncated") or direct_output_truncated
            )
            traversal["visited_state_count"] = max(
                int(traversal.get("visited_state_count", 0)),
                min(len(drivers), DEFAULT_NPI_DRIVER_STATE_LIMIT),
            )
            traversal["state_truncated"] = bool(
                traversal.get("state_truncated") or direct_work_truncated
            )
            reasons = list(traversal.get("incomplete_reasons") or [])
            if direct_output_truncated and "output_limit" not in reasons:
                reasons.insert(0, "output_limit")
            if direct_work_truncated and "work_limit" not in reasons:
                insert_at = 1 if reasons[:1] == ["output_limit"] else 0
                reasons.insert(insert_at, "work_limit")
            traversal["incomplete_reasons"] = reasons
            traversal["search_exhaustive"] = False
            base["traversal"] = traversal

        head = formatted[0]
        base.update({
            "driver_status": (
                "resolved"
                if base["traversal"]["search_exhaustive"]
                else "partial"
            ),
            "driver_kind": head["driver_kind"],
            "source_file": head["source_file"],
            "source_line": head["source_line"],
            "expression_summary": head["expression_summary"],
            "confidence": (
                "exact"
                if base["traversal"]["search_exhaustive"]
                else "partial"
            ),
        })
        if not base["traversal"]["search_exhaustive"]:
            base["stopped_at"] = "npi_driver_traversal_incomplete"
        if len(formatted) > 1:
            # Multi-driven net (rare but real): expose all candidates as
            # depth-0 chain entries so the caller can see the conflict.
            base["driver_chain"] = [
                {
                    "depth": 0,
                    "signal_path": signal_path,
                    "resolved_module": top,
                    "resolved_instance_path": instance_path,
                    "driver_kind": entry["driver_kind"],
                    "source_file": entry["source_file"],
                    "source_line": entry["source_line"],
                    "source_info_origin": entry.get("source_info_origin"),
                    "expression_summary": entry["expression_summary"],
                    "upstream_signals": [],
                    "instance_port_connections": None,
                    "branch_candidates": None,
                    "stopped_at": None,
                    "backend": "verdi_npi",
                    "backend_confidence": "exact",
                }
                for entry in formatted
            ]
            base["chain_summary"] = (
                f"{len(formatted)} drivers reported by NPI (multi-driven net)"
            )
        return base

    def _driver_traversal_receipt(
        self,
        *,
        returned_fact_count: int,
        output_truncated: bool,
        visited_state_count: int,
        state_truncated: bool,
        callback_observed_count: int | None = None,
        callback_pruned_count: int | None = None,
        coverage_incomplete: bool = False,
    ) -> dict[str, Any]:
        reasons: list[str] = []
        if output_truncated:
            reasons.append("output_limit")
        if state_truncated:
            reasons.append("work_limit")
        if coverage_incomplete:
            reasons.append("coverage_incomplete")
        if self._loaded_degraded:
            reasons.append("backend_degraded")
        result: dict[str, Any] = {
            "returned_fact_count": returned_fact_count,
            "output_limit": DEFAULT_DRIVER_OUTPUT_LIMIT,
            "output_truncated": output_truncated,
            "visited_state_count": visited_state_count,
            "state_limit": DEFAULT_NPI_DRIVER_STATE_LIMIT,
            "state_truncated": state_truncated,
            "search_exhaustive": not reasons,
            "incomplete_reasons": reasons,
            "continuation_supported": False,
        }
        if callback_observed_count is not None:
            result["callback_observed_count"] = callback_observed_count
        if callback_pruned_count is not None:
            result["callback_pruned_count"] = callback_pruned_count
        return result

    def _bounded_fan_in_chain(
        self,
        net: Any,
        signal_path: str,
        top: str,
        *,
        state_limit: int,
        output_limit: int,
        initial_work_truncated: bool,
    ) -> tuple[list[dict[str, Any]] | None, dict[str, Any]]:
        """Run native fan-in with callback admission before materialization.

        ``fan_in_reg_list`` normally traverses the entire combinational cone
        before Python can slice its returned list. Official pynpi FAN_IN
        callbacks run during that traversal; returning ``False`` prunes the
        current branch. Admit a bounded prefix and reject every later state,
        preserving NPI's endpoint semantics without unbounded native work.

        Older wrappers without callback registration never invoke the unsafe
        whole-cone call. They return a coverage-incomplete receipt and let the
        caller expose only its already available direct driver facts.
        """
        _, netlist = self._npi_modules  # type: ignore[misc]
        callback_api_ready = bool(
            callable(getattr(net, "fan_in_reg_list", None))
            and callable(getattr(netlist, "register_cb", None))
            and callable(getattr(netlist, "reset_cb", None))
            and hasattr(netlist, "FuncType")
            and hasattr(netlist.FuncType, "FAN_IN")
        )
        if not callback_api_ready:
            return None, self._driver_traversal_receipt(
                returned_fact_count=0,
                output_truncated=False,
                visited_state_count=0,
                state_truncated=initial_work_truncated,
                coverage_incomplete=True,
            )

        # Bound the traversal at the signal's own top-level scope so
        # fan-in does not wander into unrelated design hierarchies.
        # Falling back to the loaded ``top`` keeps behaviour sensible
        # for single-segment signal paths.
        bound = signal_path.split(".", 1)[0] if "." in signal_path else top
        callback_state = {
            "admitted": 0,
            "observed": 0,
            "pruned": 0,
            "cancelled": False,
        }

        def _admit_fan_in_state(unused_hdl: Any, state: dict[str, Any]) -> bool:
            del unused_hdl
            state["observed"] += 1
            if state["cancelled"] or state["admitted"] >= state_limit:
                state["pruned"] += 1
                return False
            try:
                check_cancelled()
            except OperationCancelled:
                state["cancelled"] = True
                state["pruned"] += 1
                return False
            state["admitted"] += 1
            return True

        registered = False
        registration_attempted = False
        reset_failed = False
        lock_acquired = False
        try:
            while not lock_acquired:
                check_cancelled()
                lock_acquired = _NPI_FAN_IN_CALLBACK_LOCK.acquire(timeout=0.05)
            try:
                check_cancelled()
                registration_attempted = True
                with _silence_native_stdio():
                    registered = bool(
                        netlist.register_cb(
                            netlist.FuncType.FAN_IN,
                            _admit_fan_in_state,
                            callback_state,
                        )
                    )
                if registered:
                    with _silence_native_stdio():
                        pins = net.fan_in_reg_list(
                            stop_at_pin=True,
                            report_primary_port=True,
                            top_scope_name=bound,
                        ) or []
                else:
                    pins = []
            finally:
                if registration_attempted:
                    active_error = sys.exc_info()[1]
                    try:
                        with _silence_native_stdio():
                            netlist.reset_cb()
                    except _FATAL_QUERY_ERRORS:
                        # Cleanup cannot replace an earlier cancellation or
                        # identity/timeout failure with a later reset failure.
                        if isinstance(active_error, _FATAL_QUERY_ERRORS):
                            raise active_error
                        check_cancelled()
                        raise
                    except Exception as exc:  # noqa: BLE001
                        reset_failed = True
                        _LOG.warning("NPI fan-in callback reset failed: %s", exc)
        except _FATAL_QUERY_ERRORS:
            raise
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("net.fan_in_reg_list failed for %s: %s", signal_path, exc)
            return None, self._driver_traversal_receipt(
                returned_fact_count=0,
                output_truncated=False,
                visited_state_count=int(callback_state["admitted"]),
                state_truncated=bool(
                    initial_work_truncated or callback_state["pruned"]
                ),
                callback_observed_count=int(callback_state["observed"]),
                callback_pruned_count=int(callback_state["pruned"]),
                coverage_incomplete=True,
            )
        finally:
            if lock_acquired:
                _NPI_FAN_IN_CALLBACK_LOCK.release()
        if not registered:
            return None, self._driver_traversal_receipt(
                returned_fact_count=0,
                output_truncated=False,
                visited_state_count=0,
                state_truncated=initial_work_truncated,
                coverage_incomplete=True,
            )
        if callback_state["cancelled"]:
            raise OperationCancelled("NPI fan-in traversal cancelled")

        output_truncated = len(pins) > output_limit
        hops: list[dict[str, Any]] = []
        formatting_incomplete = False
        for pin in pins[:output_limit]:
            check_cancelled()
            entry = self._format_fan_in_pin(pin)
            if entry is None:
                formatting_incomplete = True
                continue
            hops.append(entry)
        state_truncated = bool(
            initial_work_truncated or callback_state["pruned"]
        )
        receipt = self._driver_traversal_receipt(
            returned_fact_count=len(hops),
            output_truncated=output_truncated,
            visited_state_count=int(callback_state["admitted"]),
            state_truncated=state_truncated,
            callback_observed_count=int(callback_state["observed"]),
            callback_pruned_count=int(callback_state["pruned"]),
            coverage_incomplete=bool(formatting_incomplete or reset_failed),
        )
        return hops, receipt

    def _net_load_raws(self, net: Any) -> list[str] | None:
        """Raw NPI full-names of every load of ``net`` (for the driver-vs-load
        cross-check). Returns None when there is no load list or the NPI call
        fails — never raises, so a cross-check failure cannot break driver
        resolution."""
        if not hasattr(net, "load_list"):
            return None
        try:
            with _silence_native_stdio():
                raw_loads = net.load_list() or []
        except _FATAL_QUERY_ERRORS:
            raise
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("cross-check load_list failed: %s", exc)
            return None
        names: list[str] = []
        for hdl in raw_loads:
            try:
                name = hdl.full_name() if hasattr(hdl, "full_name") else None
            except _FATAL_QUERY_ERRORS:
                raise
            except Exception:  # noqa: BLE001
                name = None
            if name:
                names.append(name)
        return names or None

    @staticmethod
    def _loadcheck_head(
        candidates: list[dict[str, Any]],
        load_raws: list[str] | None,
    ) -> int | str | None:
        """Decide what to do with the reported head driver given the net's loads.

        - ``None``  → head is a genuine driver (or no loads to compare); proceed.
        - ``int``   → head is a load-alias but candidate[int] is a genuine RTL
                      driver; promote it to head.
        - ``"testbench"`` → head is a load-alias and no genuine RTL driver
                      remains; the real driver is testbench/behavioral.
        """
        if not candidates or not load_raws:
            return None
        head = candidates[0]
        if not driver_is_load_alias(head.get("_npi_raw"), load_raws):
            return None
        for idx, cand in enumerate(candidates[1:], start=1):
            raw = cand.get("_npi_raw")
            if driver_is_load_alias(raw, load_raws):
                continue
            if _is_genuine_runtime_driver(raw, cand.get("driver_kind")):
                return idx
        return "testbench"

    @staticmethod
    def _apply_testbench_driven(
        base: dict[str, Any],
        verdict: dict[str, Any],
    ) -> dict[str, Any]:
        """Rewrite the result as an honest no-op: the net has no RTL driver
        (the driver NPI reported is actually a load-alias of the same net), so
        the real driver is testbench/behavioral. Do NOT surface the load as a
        driver/exact."""
        base.update({
            "driver_status": "testbench_driven",
            "driver_kind": None,
            "source_file": None,
            "source_line": None,
            "expression_summary": verdict["note"],
            "upstream_signals": [],
            "instance_port_connections": None,
            "confidence": None,
            "unsupported_reason": "driver_is_load_real_driver_is_testbench",
            "stopped_at": "testbench_driven",
            "driver_chain": None,
            "chain_summary": None,
            "cross_check": verdict,
        })
        return base

    @staticmethod
    def _apply_chain(
        base: dict[str, Any],
        hops: list[dict[str, Any]],
        signal_path: str,
        recursive: bool,
    ) -> dict[str, Any]:
        if not hops:
            base["driver_status"] = "unsupported"
            base["unsupported_reason"] = "no_npi_fan_in"
            base["stopped_at"] = "no_npi_fan_in"
            return base
        # Drop the cross-check-only raw name before hops enter driver_chain
        # (the schema forbids extra fields).
        hops = [_strip_npi_raw(hop) for hop in hops]
        head = hops[0]
        traversal = base.get("traversal")
        exhaustive = bool(
            isinstance(traversal, dict)
            and traversal.get("search_exhaustive") is True
        )
        base.update({
            "driver_status": "resolved" if exhaustive else "partial",
            "driver_kind": head["driver_kind"],
            "source_file": head["source_file"],
            "source_line": head["source_line"],
            "expression_summary": head["expression_summary"],
            "confidence": "exact" if exhaustive else "partial",
            "stopped_at": (
                None if exhaustive else "npi_driver_traversal_incomplete"
            ),
        })
        if recursive:
            # depth-0 entry represents the queried net itself; fan-in
            # boundary points are depth-1 branches. We deliberately do
            # not synthesise depth-2+ entries: fan_in_reg_list already
            # collapses the entire combinational cone into a single
            # boundary set, so deeper synthetic depth would be noise.
            chain: list[dict[str, Any]] = [{
                "depth": 0,
                "signal_path": signal_path,
                "resolved_module": None,
                "resolved_instance_path": signal_path.rsplit(".", 1)[0]
                    if "." in signal_path else None,
                "driver_kind": None,
                "source_file": None,
                "source_line": None,
                "expression_summary": f"queried net {signal_path}",
                "upstream_signals": [],
                "instance_port_connections": None,
                "branch_candidates": None,
                "stopped_at": None,
                "backend": "verdi_npi",
                "backend_confidence": "exact",
            }]
            chain.extend({**hop, "depth": 1} for hop in hops)
            base["driver_chain"] = chain
            base["chain_summary"] = (
                f"NPI fan-in: queried -> {len(hops)} boundary point(s)"
            )
        elif len(hops) > 1:
            base["driver_chain"] = hops
            base["chain_summary"] = (
                f"{len(hops)} fan-in points reported by NPI"
            )
        return base

    def _format_fan_in_pin(self, hdl: Any) -> dict[str, Any] | None:
        try:
            raw = hdl.full_name() if hasattr(hdl, "full_name") else None
            t = hdl.type() if hasattr(hdl, "type") else None
        except _FATAL_QUERY_ERRORS:
            raise
        except Exception:
            return None
        if not raw:
            return None
        kind = _classify_fan_in_kind(raw, t)
        scope = _scope_from_synthesized(raw)
        inst_file, inst_line = _inst_src_info(_scope_inst_of(hdl))
        line = inst_line if inst_line is not None else _line_from_synthesized(raw)
        file_val = inst_file
        origin = "npi" if (file_val is not None or line is not None) else None
        return {
            "depth": 1,
            "signal_path": scope,
            "resolved_module": _module_of(hdl),
            "resolved_instance_path": scope,
            "driver_kind": kind,
            "source_file": file_val,
            "source_line": line,
            "source_info_origin": origin,
            "expression_summary": _fan_in_summary(raw, kind),
            "upstream_signals": [],
            "instance_port_connections": None,
            "branch_candidates": None,
            "stopped_at": None,
            "backend": "verdi_npi",
            "backend_confidence": "exact",
            # For driver-vs-load cross-check only; stripped before return.
            "_npi_raw": raw,
        }

    def _format_driver(self, hdl: Any) -> dict[str, Any] | None:
        try:
            raw = hdl.full_name() if hasattr(hdl, "full_name") else None
        except _FATAL_QUERY_ERRORS:
            raise
        except Exception:
            return None
        if not raw:
            return None
        kind = _classify_driver_kind(raw)
        inst_file, inst_line = _inst_src_info(_scope_inst_of(hdl))
        line = inst_line if inst_line is not None else _line_from_synthesized(raw)
        return {
            "driver_kind": kind,
            "source_file": inst_file,
            "source_line": line,
            "source_info_origin": (
                "npi" if (inst_file is not None or line is not None) else None
            ),
            "expression_summary": _driver_summary(raw, kind),
            # For driver-vs-load cross-check only; stripped before return.
            "_npi_raw": raw,
        }

    def _format_load(self, hdl: Any, include_expr: bool) -> dict[str, Any] | None:
        try:
            raw = hdl.full_name() if hasattr(hdl, "full_name") else None
            t = hdl.type() if hasattr(hdl, "type") else None
        except _FATAL_QUERY_ERRORS:
            raise
        except Exception:
            return None
        if not raw:
            return None
        scope = _scope_from_synthesized(raw)
        kind = _classify_load_kind(raw, t)
        # Pin-level src_info first (closest to the actual load site);
        # fall back to the enclosing instance's src_info when NPI did
        # not record anything for synthesized pins. Synthesized names
        # still provide a usable line as a last resort.
        src = _safe_src_info(hdl)
        file_val = src.get("file")
        line_val = src.get("line")
        if file_val is None or line_val is None:
            inst_file, inst_line = _inst_src_info(_scope_inst_of(hdl))
            if file_val is None:
                file_val = inst_file
            if line_val is None:
                line_val = inst_line
        if line_val is None:
            line_val = _line_from_synthesized(raw)
        origin = "npi" if (file_val is not None or line_val is not None) else None
        return {
            "load_path": scope,
            "kind": kind,
            "expr": raw if include_expr else None,
            "source_file": file_val,
            "source_line": line_val,
            "source_info_origin": origin,
            "backend": "verdi_npi",
            "confidence": "exact",
            # ``_npi_raw`` is for dedup only — stripped before schema
            # validation in the dispatch layer.
            "_npi_raw": raw,
        }

    def _resolve_net(self, netlist: Any, signal_path: str) -> Any:
        try:
            with _silence_native_stdio():
                net = netlist.get_net(signal_path)
            if net is not None:
                return net
        except _FATAL_QUERY_ERRORS:
            raise
        except Exception:
            pass
        if "[" in signal_path:
            try:
                with _silence_native_stdio():
                    return netlist.get_actual_net(signal_path)
            except _FATAL_QUERY_ERRORS:
                raise
            except Exception:
                return None
        return None

    # ── fallback / helpers ────────────────────────────────────────────

    def _fallback_with_reason(
        self,
        signal_path: str,
        compile_log: str,
        top_hint: str | None,
        max_depth: int,
        include_expr: bool,
        kind_filter: list[str] | None,
        simulator: str,
        reason: str,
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
        # Tag the reason; the dispatch layer surfaces it through
        # backend_status.fallback_reason / actual_backend.
        result.setdefault("_npi_fallback_reason", reason)
        return self._finish_bound_query(result)

    def _kdb_path_from(self, compile_result: dict[str, Any], compile_log: str) -> str | None:
        anchor = getattr(self, "_bound_kdb_anchor", None)
        if anchor is not None:
            anchor.require_current()
            return anchor.path
        status = probe_verdi_backend(compile_result, compile_log_path=compile_log)
        return status.get("kdb_path")

    @staticmethod
    def _top_from(compile_result: dict[str, Any]) -> str | None:
        tops = compile_result.get("top_modules") or []
        return tops[0] if tops else None


# ---------------------------------------------------------------------------
# Path normalization helpers
# ---------------------------------------------------------------------------


def _scope_from_synthesized(npi_path: str) -> str:
    """Truncate at first ':' to get the user-visible scope.

    Synthesized PinHdl names are `<scope>:<construct>...:<cell>.<port>`
    where `<scope>` is the FSDB-visible module instance path.
    """
    idx = _first_colon_outside_brackets(npi_path)
    return npi_path[:idx] if idx is not None else npi_path


def _line_from_synthesized(npi_path: str) -> int | None:
    """Parse the start line out of a synthesized PinHdl name.

    Format: ``<scope>:<construct><idx>#<inner><idx>:<line_start>:<line_end>:<cell>.<port>``
    The two integer fields after the construct identifier are start and
    end line; we surface start line only.
    """
    if _first_colon_outside_brackets(npi_path) is None:
        return None
    parts = npi_path.split(":")
    for tok in parts:
        if tok.isdigit():
            return int(tok)
    return None


def _first_colon_outside_brackets(text: str) -> int | None:
    depth = 0
    for idx, ch in enumerate(text):
        if ch == "[":
            depth += 1
        elif ch == "]" and depth > 0:
            depth -= 1
        elif ch == ":" and depth == 0:
            return idx
    return None


def _strip_trailing_npi_selectors(npi_path: str) -> str:
    """Remove every trailing NPI bit/range selector from a display copy.

    NPI appends packed and unpacked selections to both synthesized pins and
    interface aliases (for example ``foo[7:0]`` and ``foo[0][1]``).  Colons
    inside those selectors are not synthesized-path separators.  Keep the raw
    name untouched everywhere else; driver/load identity checks deliberately
    operate on their own raw normalization path.
    """
    end = len(npi_path)
    while end > 0 and npi_path[end - 1] == "]":
        depth = 1
        idx = end - 2
        while idx >= 0 and depth:
            if npi_path[idx] == "]":
                depth += 1
            elif npi_path[idx] == "[":
                depth -= 1
            idx -= 1
        if depth:
            break
        end = idx + 1
    return npi_path[:end]


def _classify_driver_kind(npi_path: str) -> str:
    """Map a synthesized driver PinHdl to one of the existing driver_kind
    enum values used by Static.

    Synthesized cell tag is the segment immediately before the final
    `.<port>`. Common cell types observed in cc20:
      Init  → ``initial`` block (initial-value driver) → driver_kind=initial
      Reg   → ``always_ff`` register → driver_kind=always_ff
      Mux / Or / And / Buf → combinational logic → driver_kind=always_comb
      Assignment → continuous ``assign`` → driver_kind=assign
    Falls back to ``unknown`` for cell types we have not seen.
    """
    display_path = _strip_trailing_npi_selectors(npi_path)
    if _first_colon_outside_brackets(display_path) is None:
        # Non-synthesized: top-level decl-net or instance port
        return "instance_port"
    last_segment = display_path.rsplit(":", 1)[-1]
    cell = last_segment.split(".", 1)[0]
    cell_lower = cell.lower()
    if cell_lower == "init":
        return "initial"
    if cell_lower in ("reg", "ff", "dff"):
        return "always_ff"
    if cell_lower == "assignment":
        return "assign"
    if cell_lower in ("mux", "or", "and", "xor", "not", "buf", "notredu",
                      "andredu", "orredu", "selop", "sigtap", "sigop"):
        return "always_comb"
    return "unknown"


def _driver_summary(raw: str, kind: str) -> str:
    """Build a short human-readable summary for a driver PinHdl."""
    line = _line_from_synthesized(raw)
    line_part = f" at line {line}" if line is not None else ""
    if kind == "unknown":
        return f"NPI driver {raw}{line_part}"
    display_path = _strip_trailing_npi_selectors(raw)
    if _first_colon_outside_brackets(display_path) is None:
        driver_segment = display_path
    else:
        driver_segment = display_path.rsplit(":", 1)[-1]
    return f"{kind} driver via {driver_segment}{line_part}"


def _classify_fan_in_kind(npi_path: str, hdl_type: str | None) -> str:
    """Classify a pin returned by ``fan_in_reg_list``.

    fan_in collapses combinational logic and stops at registers or
    primary ports — so the answer is always one of:
      - a synthesized cell pin (Reg / Init / Assignment / Mux-family)
      - a top-level port handle (``npiNlPort``) when the fan-in walked
        out to a primary input boundary
    """
    display_path = _strip_trailing_npi_selectors(npi_path)
    if _first_colon_outside_brackets(display_path) is None:
        # No synthesized tag → fan-in terminated at a primary port.
        if hdl_type == "npiNlPort":
            return "primary_input_port"
        return "instance_port"
    return _classify_driver_kind(npi_path)


def _fan_in_summary(raw: str, kind: str) -> str:
    if kind == "primary_input_port":
        return f"fan-in stops at primary port {raw}"
    return _driver_summary(raw, kind)


def _strip_npi_raw(entry: dict[str, Any]) -> dict[str, Any]:
    """Return ``entry`` without the cross-check-only ``_npi_raw`` field, so it
    can pass the ``extra='forbid'`` result schema."""
    if "_npi_raw" not in entry:
        return entry
    return {k: v for k, v in entry.items() if k != "_npi_raw"}


def _norm_raw(raw: str | None) -> str | None:
    """Normalize an NPI full-name to a stable identity for driver-vs-load
    comparison: drop every bit-range / bit-index ``[...]`` segment so that, e.g.,
    ``tb.m_if.ahb_intf#[3:4]`` and ``tb.m_if.ahb_intf#[3:4]`` (or per-bit slices)
    collapse to one identity. Returns None for a falsy input."""
    if not raw:
        return None
    return re.sub(r"\[[^\]]*\]", "", raw)


def driver_is_load_alias(head_raw: str | None, load_raws: list[str] | None) -> bool:
    """True when the reported driver is byte-identical (modulo bit-indexing) to a
    LOAD of the same net.

    A net cannot be both driven by and a load of the same elaborated pin/alias —
    when NPI reports the same identity on both sides it is an aliasing artifact
    (an interface slice or a boundary alias of the net's own consumer), so that
    "driver" is really a load and cannot be the source. This is the FP-safe
    discriminator: a legitimate self-referential counter (``q <= q + 1``) drives
    net ``q`` from a ``Reg`` cell while net ``q`` loads into a distinct ``Add`` /
    ``Assignment`` cell — different identities, so it never matches here.

    Pure and string-keyed → fully unit-testable without a live KDB.
    """
    if not head_raw or not load_raws:
        return False
    norm = _norm_raw(head_raw)
    return any(_norm_raw(lr) == norm for lr in load_raws if lr)


def _is_genuine_runtime_driver(raw: str | None, kind: str | None) -> bool:
    """True when a non-alias driver candidate is a real runtime logic/register
    driver — i.e. it carries a synthesized logic-cell tag and is not an
    initial-value block or a bare hierarchy/primary port. Used to decide whether,
    after discarding a load-alias head, any genuine RTL driver remains (else the
    real driver is testbench/behavioral)."""
    if not raw:
        return False
    if _first_colon_outside_brackets(raw) is None:
        return False  # bare hierarchy port / primary-input alias, not a logic driver
    return kind not in ("initial", "primary_input_port", "instance_port", None)


def _testbench_verdict(head: dict[str, Any]) -> dict[str, Any]:
    """Build the ``cross_check`` receipt for a testbench_driven no-op from the
    load-alias head hop that triggered it."""
    scope = (
        head.get("resolved_instance_path")
        or head.get("load_path")
        or head.get("signal_path")
    )
    line = head.get("source_line")
    where = scope if scope else "the reported driver"
    note = (
        f"NPI resolved this net's driver to {where}"
        + (f" (line {line})" if line is not None else "")
        + ", but that same construct is also a LOAD of this net (it reads the net "
        "as an input / is an interface-slice alias of the net's own consumer). A net "
        "cannot be both driven by and read into the same pin, so this is a load, not "
        "the driver: NPI found no RTL register/logic driver for this net. The real "
        "driver is testbench/behavioral (e.g. a UVM driver writing through a virtual "
        "interface + clocking block), which NPI's RTL fan-in cannot see. Do NOT treat "
        f"{where} as the driver, and do NOT read this as a mis-wire pointing at that "
        "module."
    )
    return {
        "performed": True,
        "conflict": True,
        "matched_scope": str(scope) if scope else None,
        "matched_line": int(line) if isinstance(line, int) else None,
        "note": note,
    }


def _classify_load_kind(npi_path: str, hdl_type: str | None) -> str:
    """Best-effort classification mapping NPI to the existing kind enum.

    Synthesized cell names (containing ':') are RHS-expression consumers
    in the elaborated netlist. Sensitivity and rhs_expr are
    indistinguishable in NPI without further introspection; default to
    'rhs_expr' as the closer match. Module-level instance ports map to
    'module_input'.
    """
    if ":" in npi_path:
        return "rhs_expr"
    return "module_input"


def _walk_inst_src(
    inst: Any,
    accumulator: dict[str, tuple[str | None, int | None]],
    _depth: int = 0,
    *,
    stats: dict[str, int] | None = None,
) -> None:
    """Recursively populate ``full_name() -> (file, line)`` for an instance tree.

    Bounded by design size. Skips silently on any per-node failure so a
    pathological instance never breaks the whole annotation pass.
    """
    if inst is None:
        return
    if stats is not None:
        stats["instance_visited_count"] += 1
    # Guard runaway hierarchies (synthesized loops should not happen but
    # libNPI has surprised us before).
    if _depth > 256:
        if stats is not None:
            stats["depth_limit_count"] += 1
        return
    try:
        path = inst.full_name() if hasattr(inst, "full_name") else None
    except _FATAL_QUERY_ERRORS:
        raise
    except Exception:  # noqa: BLE001
        path = None
        if stats is not None:
            stats["full_name_error_count"] += 1
    if path:
        file_val, line_val = _inst_src_info(inst)
        if file_val is not None or line_val is not None:
            accumulator[path] = (file_val, line_val)
            if stats is not None:
                stats["source_entry_count"] += 1
    try:
        children = inst.inst_list() if hasattr(inst, "inst_list") else []
    except _FATAL_QUERY_ERRORS:
        raise
    except Exception:  # noqa: BLE001
        children = []
        if stats is not None:
            stats["child_list_error_count"] += 1
    for child in children or []:
        _walk_inst_src(child, accumulator, _depth + 1, stats=stats)


def _scope_inst_of(hdl: Any) -> Any:
    """Defensive ``hdl.scope_inst()``. Returns None on any failure."""
    if hdl is None or not hasattr(hdl, "scope_inst"):
        return None
    try:
        return hdl.scope_inst()
    except _FATAL_QUERY_ERRORS:
        raise
    except Exception:  # noqa: BLE001
        return None


def _inst_full_name(inst_hdl: Any) -> str | None:
    if inst_hdl is None or not hasattr(inst_hdl, "full_name"):
        return None
    try:
        value = inst_hdl.full_name()
    except _FATAL_QUERY_ERRORS:
        raise
    except Exception:  # noqa: BLE001
        return None
    return str(value) if value else None


def _inst_definition_name(inst_hdl: Any) -> str | None:
    """Read an instance's elaborated definition name without guessing."""

    if inst_hdl is None or not hasattr(inst_hdl, "def_name"):
        return None
    try:
        value = inst_hdl.def_name()
    except _FATAL_QUERY_ERRORS:
        raise
    except Exception:  # noqa: BLE001
        return None
    return str(value) if value else None


def _inst_src_info(inst_hdl: Any) -> tuple[str | None, int | None]:
    """Best-effort ``(file, begin_line)`` from an ``InstHdl``.

    NPI exposes elaborated-instance source info via ``file()`` and
    ``begin_line_no()``; some backends populate ``src_info()`` instead.
    We try the explicit accessors first because their semantics are
    unambiguous, then fall back to ``_safe_src_info`` for the
    dict/tuple-shaped variant. Never raises; returns ``(None, None)``
    when NPI did not record source info for this instance (common for
    library cells and synthesized helpers).
    """
    if inst_hdl is None:
        return (None, None)

    file_val: str | None = None
    line_val: int | None = None

    if hasattr(inst_hdl, "file"):
        try:
            raw = inst_hdl.file()
            if raw:
                file_val = str(raw)
        except _FATAL_QUERY_ERRORS:
            raise
        except Exception:  # noqa: BLE001
            pass
    if hasattr(inst_hdl, "begin_line_no"):
        try:
            raw = inst_hdl.begin_line_no()
            if raw is not None:
                line_val = int(raw)
        except _FATAL_QUERY_ERRORS:
            raise
        except Exception:  # noqa: BLE001
            pass

    if file_val is not None or line_val is not None:
        return (file_val, line_val)

    src = _safe_src_info(inst_hdl)
    fallback_file = src.get("file") if isinstance(src, dict) else None
    fallback_line = src.get("line") if isinstance(src, dict) else None
    return (fallback_file, fallback_line)


def _safe_src_info(hdl: Any) -> dict[str, Any]:
    if not hasattr(hdl, "src_info"):
        return {}
    try:
        info = hdl.src_info()
    except _FATAL_QUERY_ERRORS:
        raise
    except Exception:
        return {}
    if info is None:
        return {}
    if isinstance(info, dict):
        return info
    # src_info may return a tuple/list (file, begin_line, end_line)
    if isinstance(info, (list, tuple)) and info:
        out: dict[str, Any] = {}
        if len(info) >= 1:
            out["file"] = str(info[0]) if info[0] else None
        if len(info) >= 2:
            try:
                out["line"] = int(info[1])
            except (TypeError, ValueError):
                out["line"] = None
        return out
    return {}


def _dedup(loads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Dedup using the raw synthesized name when available.

    Two NPI loads share the same user-visible scope but live on
    different cells (e.g. multiple muxes in the same module reading the
    same signal). Use the raw NPI path as the disambiguator and drop it
    from the entry before returning.
    """
    seen: set[tuple[str, str, str]] = set()
    out: list[dict[str, Any]] = []
    for entry in loads:
        raw = entry.pop("_npi_raw", entry.get("expr") or "")
        key = (entry["load_path"], entry["kind"], raw)
        if key in seen:
            continue
        seen.add(key)
        out.append(entry)
    return out
