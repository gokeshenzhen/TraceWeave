"""
connectivity_backend.py
Backend abstraction for driver / load / path (connectivity) queries.

Three execution shapes are wired: ``StaticConnectivityBackend`` (pure-Python
source-regex, always available), local ``VerdiNpiBackend``, and the optional
LSF-backed NPI wrapper selected by environment policy when a Verdi KDB is
detected. They share one Protocol so MCP tool arguments never branch on
execution placement.

Design intent: backend selection happens at the dispatch site (server.py)
based on probe_verdi_backend status — not inside individual scanners.
The NPI backend normally wraps Static internally and degrades to it on any
per-call failure. Production driver/load/path routing may
instead inject :class:`DeferredConnectivityFallbackBackend` so Source Graph gets
the first fallback opportunity. Legacy Static still returns a structured
``static_backend_no_path_api`` for ``find_path`` because source regex has no
honest path equivalent.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from .signal_driver import explain_signal_driver
from .signal_load import find_signal_loads


def limit_direct_load_targets(loads, *, native, limit):
    """Keep a prefix of distinct target nets and its corresponding use records.

    A synthesized native pin's public load_path can name its enclosing instance.
    Only resolved candidates identify its downstream nets.
    """
    targets = set()
    unresolved = False
    for index, row in enumerate(loads):
        facts = row.get("_activity_candidates") if native else [{"target": row["load_path"]}]
        if not facts:
            unresolved = True
            continue
        for position, fact in enumerate(facts):
            target = fact.get("target")
            if not target:
                unresolved = True
                continue
            if target not in targets and limit is not None and len(targets) >= limit:
                if native and position:
                    row["_activity_candidates"] = facts[:position]
                    del loads[index + 1:]
                else:
                    del loads[index:]
                return len(targets), True, unresolved
            targets.add(target)
    return len(targets), False, unresolved


@runtime_checkable
class ConnectivityBackend(Protocol):
    """Protocol shared by Static and (future) VerdiNpiBackend."""

    name: str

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
    ) -> dict[str, Any]: ...

    def find_loads(
        self,
        signal_path: str,
        compile_log: str,
        *,
        top_hint: str | None = None,
        max_depth: int = 1,
        include_expr: bool = True,
        kind_filter: list[str] | None = None,
        simulator: str = "auto",
    ) -> dict[str, Any]: ...

    def find_path(
        self,
        from_signal: str,
        to_signal: str,
        compile_log: str,
        *,
        top_hint: str | None = None,
        expand_assigns: bool = False,
        simulator: str = "auto",
    ) -> dict[str, Any]: ...


class StaticConnectivityBackend:
    """Source-regex backend. Always available; never consumes a license."""

    name = "static"

    def bind_compile_context(self, compile_result: dict) -> None:
        from copy import deepcopy
        self._bound_compile_result = deepcopy(compile_result)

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
        return explain_signal_driver(
            signal_path=signal_path,
            wave_path=wave_path,
            compile_log=compile_log,
            top_hint=top_hint,
            recursive=recursive,
            max_depth=max_depth,
            simulator=simulator,
            **({"compile_result": self._bound_compile_result}
               if hasattr(self, "_bound_compile_result") else {}),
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
        simulator: str = "auto",
    ) -> dict[str, Any]:
        return find_signal_loads(
            signal_path=signal_path,
            compile_log=compile_log,
            top_hint=top_hint,
            max_depth=max_depth,
            include_expr=include_expr,
            kind_filter=kind_filter,
            simulator=simulator,
            **({"compile_result": self._bound_compile_result}
               if hasattr(self, "_bound_compile_result") else {}),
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
        # No honest static equivalent: ``sig_to_sig_conn_list`` walks
        # the elaborated netlist across assigns / interface bindings /
        # generates, which source-regex cannot reproduce reliably.
        # Returning a structured unsupported response lets the caller
        # fall back to explain_signal_driver + find_signal_loads.
        return {
            "from_signal": from_signal,
            "to_signal": to_signal,
            "found": False,
            "hops": 0,
            "path": [],
            "expand_assigns": expand_assigns,
            "unsupported_reason": "static_backend_no_path_api",
        }


class DeferredConnectivityFallbackBackend:
    """Internal no-I/O fallback used by the public connectivity router.

    Verdi backends historically own their Static fallback.  Injecting this
    placeholder lets them retain that control flow and attach their normal NPI
    failure receipt without running Legacy Static before Source Graph.  These
    placeholder shapes are discarded by the router and never cross MCP schema
    validation.
    """

    name = "source_graph_deferred"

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
        del compile_log, top_hint, max_depth, simulator
        return {
            "signal_path": signal_path,
            "wave_path": wave_path,
            "resolved_rtl_name": signal_path.rsplit(".", 1)[-1],
            "driver_status": "deferred",
            "recursive": recursive,
            "backend": self.name,
            "_connectivity_fallback_deferred": True,
        }

    def find_loads(
        self,
        signal_path: str,
        compile_log: str,
        *,
        top_hint: str | None = None,
        max_depth: int = 1,
        include_expr: bool = True,
        kind_filter: list[str] | None = None,
        simulator: str = "auto",
    ) -> dict[str, Any]:
        del (
            compile_log,
            top_hint,
            max_depth,
            include_expr,
            kind_filter,
            simulator,
        )
        return {
            "signal_path": signal_path,
            "resolved_rtl_name": signal_path.rsplit(".", 1)[-1],
            "loads": [],
            "completeness": "deferred",
            "_connectivity_fallback_deferred": True,
        }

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
        del compile_log, top_hint, simulator
        return {
            "from_signal": from_signal,
            "to_signal": to_signal,
            "found": False,
            "hops": 0,
            "path": [],
            "expand_assigns": expand_assigns,
            "unsupported_reason": "connectivity_fallback_deferred",
            "_connectivity_fallback_deferred": True,
        }


def select_backend(
    backend_status: dict[str, Any],
    *,
    fallback: ConnectivityBackend | None = None,
) -> ConnectivityBackend:
    """Pick the active backend based on probe output.

    If a usable KDB is present, return a local VerdiNpiBackend or the opt-in
    LSF wrapper.  The default fallback remains Static for direct/library
    callers; production driver/load/path/X-trace routing injects a deferred
    fallback so it can attempt Source Graph before whole-result Static.

    If no KDB is detected, the configured fallback is returned directly —
    starting NPI without a design to load would just consume a license
    for nothing.

    ``TRACEWEAVE_CONNECTIVITY_ROUTE=source_graph`` is an explicit validation
    policy: retain the probe's usable-KDB facts but return the injected
    deferred fallback before constructing an NPI backend. Public routing then
    attempts Source Graph and records NPI as skipped by policy.
    """
    fallback_backend = fallback or StaticConnectivityBackend()
    from config import get_connectivity_route_config  # noqa: PLC0415

    route = get_connectivity_route_config()
    backend_status["connectivity_route"] = route.mode
    if route.error_code:
        backend_status["connectivity_route_error"] = route.error_code
    else:
        backend_status.pop("connectivity_route_error", None)
    if route.mode == "source_graph":
        return fallback_backend

    if backend_status.get("kdb_flow", "none") != "none" and backend_status.get(
        "kdb_path"
    ):
        from config import get_npi_execution_config  # noqa: PLC0415

        execution = get_npi_execution_config()
        if execution.mode != "local" or not execution.valid:
            from .npi_lsf import LsfConnectivityBackend  # noqa: PLC0415

            return LsfConnectivityBackend(
                execution,
                fallback=fallback_backend,
            )
        # Imported lazily so callers without verdi never trigger the
        # pynpi import path (and the import itself may itself fail).
        from .verdi_npi_backend import VerdiNpiBackend  # noqa: PLC0415

        return VerdiNpiBackend(fallback_backend)
    return fallback_backend
