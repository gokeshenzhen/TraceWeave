"""First recorded changes on selected downstream bits under the waveform lock."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import hashlib
import json
import time

from .cancellation import check_cancelled
from .divergence_compare import bit_value
from .dynamic_evidence import Expr
from .event_pages import IncompleteGroup, page_records
from .scope_metadata import ScopeIdentityChanged, file_identity
from .wave_design_binding import bind_source_expression
from .waveform_batch import EventPagingUnavailable, event_readers

MAX_TARGETS = 32
BATCH_SIZE = 8
MAX_EVENTS = 65536
MAX_BYTES = 8 * 1024 * 1024


def resolve_window(request, resolve_time):
    if not isinstance(request, dict) or request.keys() - {"start_time_ps", "end_time_ps", "targets", "max_targets"}:
        raise ValueError("invalid change_window")
    if any(type(request.get(key)) not in (int, str) for key in ("start_time_ps", "end_time_ps")):
        raise ValueError("change_window requires both times")
    limit = request.get("max_targets", MAX_TARGETS)
    if type(limit) is not int or not 1 <= limit <= MAX_TARGETS:
        raise ValueError("change_window.max_targets must be between 1 and 32")
    targets = request.get("targets", [])
    if (not isinstance(targets, list) or len(targets) > MAX_TARGETS
            or any(not isinstance(t, str) or not t for t in targets) or len(set(targets)) != len(targets)):
        raise ValueError("change_window.targets requires at most 32 distinct signal paths")
    start = resolve_time(request["start_time_ps"])
    end = resolve_time(request["end_time_ps"])
    if not 0 <= start <= end:
        raise ValueError("change_window requires 0 <= start_time_ps <= end_time_ps")
    return start, end


def _observe(reader, bound, start, end, row, consume):
    positions = tuple(bound.declared_bits.index(b) for b in bound.bits)
    def project(value):
        raw = bit_value(value, len(bound.declared_bits))
        return "".join(raw[i] for i in positions) if raw is not None else None

    previous = None
    first_gap = None
    start_gap = None
    first_page = True
    while True:
        page = reader.read_page()
        consume(page)
        if first_page and page.predecessor:
            previous = project(page.predecessor.value)
        first_page = False
        gaps = page.recording_gaps
        for gap in gaps:
            begins_before_start = gap.start_fs < start or gap.start_fs == start and gap.start_inclusive
            if begins_before_start and (gap.end_fs > start or gap.end_fs == start and gap.end_inclusive):
                start_gap = gap.reason
                row["start_change"] = {"status": "unknown", "reason": start_gap}
            if gap.end_fs > start and (gap.start_fs < end or gap.start_fs == end and gap.start_inclusive):
                boundary = (gap.start_fs, not gap.start_inclusive)
                first_gap = boundary if first_gap is None else min(first_gap, boundary)
        events = ((page.initial_state,) if page.initial_state else ()) + page.events
        for event in events:
            check_cancelled()
            at = event.time_fs
            current = project(event.value)
            if at < start:
                previous = current
                continue
            if at > end:
                break
            if at > start and row["start_change"]["status"] == "pending":
                row["start_change"] = {"status": "unchanged" if previous is not None else "unknown"}
            missing = start_gap if at == start else first_gap is not None and first_gap <= (at, False)
            key = "start_change" if at == start else "first_subsequent_change"
            if current is None or previous is None or event.kind != "transition" or missing:
                if row[key]["status"] == "pending":
                    row[key] = {"status": "unknown", "reason": "recording_gap" if missing else "no_transition_predecessor"}
            elif previous != current and (row[key]["status"] == "pending" or
                    at == start and row[key]["status"] == "unknown"):
                row[key] = dict(status="changed", time_fs=at, before=previous, after=current)
            previous = current
        if (row["start_change"]["status"] == "pending" and page.next_time is not None
                and page.next_time > start and previous is not None):
            row["start_change"] = {"status": "unchanged"}
        if page.truncated:
            raise IncompleteGroup("transition_data_truncated")
        if page.complete or row["first_subsequent_change"]["status"] == "changed":
            break
    if row["start_change"]["status"] == "pending":
        row["start_change"] = {"status": "unchanged"} if previous is not None and reader.end_fs is not None and start <= reader.end_fs else {"status": "unknown", "reason": "state_unavailable"}
    if row["first_subsequent_change"]["status"] == "pending":
        if start == end or (previous is not None and reader.end_fs is not None and end <= reader.end_fs and first_gap is None):
            row["first_subsequent_change"] = {"status": "unchanged"}
        else:
            row["first_subsequent_change"] = {"status": "unknown", "reason": "window_coverage_incomplete"}


async def attach(services, result, backend, args):
    request = args["change_window"]
    start, end = resolve_window(request, services._resolve_time)
    entry = getattr(backend, "_entry", None)
    engine = getattr(entry, "query_engine", None)
    uses = {}
    unresolved = False
    for i, load in enumerate(result.get("loads", ())):
        for fact in load.get("_activity_candidates") or [load]:
            target = fact.get("target") if backend.name == "verdi_npi" else fact.get("target", load["load_path"])
            if not target:
                unresolved = True
                continue
            bits = fact.get("target_bits")
            item = uses.setdefault(target, dict(indices=[], bits=set(), exact=True))
            if not item["indices"] or item["indices"][-1] != i:
                item["indices"].append(i)
            item["bits"].update(bits or ())
            # Native candidates name every bit of a resolved output net. A
            # vector pin alone does not prove which output bits a selected input drives.
            exact = load.get("exact_target_bits", backend.name != "verdi_npi" or len(bits or ()) == 1)
            item["exact"] &= bool(bits) and exact
    selected = list(request.get("targets", uses))[:request.get("max_targets", MAX_TARGETS)]
    rows = [dict(target=t, load_indices=uses[t]["indices"] if t in uses else [],
                 start_change={"status": "pending"}, first_subsequent_change={"status": "pending"}) for t in selected]
    enumeration = result.get("enumeration") or {}
    info = dict(start_time_ps=start, end_time_ps=end, backend=backend.name, rows=rows,
                discovered_targets=len(uses), total_targets=len(uses) if enumeration.get("search_exhaustive") and not unresolved else None,
                observed_targets=0, attempted_targets=0, unobserved_discovered_targets=len(uses), batch_count=0, pages_read=0,
                events_read=0, bytes_read=0, gaps=[], source_wave_association="not_proven",
                artifact_sha256=(getattr(entry, "archive", None) or {}).get("artifact_id")
                    or getattr(entry, "ir_fingerprint_sha256", None)
                    or getattr(getattr(backend, "_bound_kdb_anchor", None), "identity_sha256", None))
    if unresolved:
        info["gaps"].append("consumer_target_unresolved")
    result["load_changes"] = info
    if not rows:
        return
    wave = args["wave_path"]
    try:
        identity = file_identity(wave)
    except FileNotFoundError:
        info["gaps"].append("wave_file_unavailable")
        for row in rows:
            for key in ("start_change", "first_subsequent_change"):
                row[key] = {"status": "unknown", "reason": "wave_file_unavailable"}
        return
    info["wave_identity_sha256"] = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    deadline = min(time.monotonic() + 10, args.get("_design_query_started", time.monotonic()) + args.get("timeout_sec", 30))
    for owner in (backend, args.get("_native_query"), args.get("_prepared_design")):
        limit = getattr(owner, "_request_deadline", None) or getattr(owner, "deadline", None)
        if limit is not None:
            deadline = min(deadline, limit)

    def consume(page):
        check_cancelled()
        info["pages_read"] += 1
        info["events_read"] += len(page_records(page))
        info["bytes_read"] += page.output_bytes
        if time.monotonic() >= deadline:
            raise TimeoutError
        if info["events_read"] > MAX_EVENTS or info["bytes_read"] > MAX_BYTES:
            raise IncompleteGroup("change_window_read_limit")

    def checkpoint():
        check_cancelled()
        if time.monotonic() >= deadline:
            raise TimeoutError

    def sample():
        checkpoint()
        parser = services._get_parser(wave)
        pending = []
        for row in rows:
            checkpoint()
            target = row["target"]
            item = uses.get(target)
            if not item or not item["exact"]:
                row["gap"] = "target_not_discovered" if not item else "target_bit_mapping_unavailable"
                continue
            try:
                declared, indices = (), ()
                if engine:
                    sel = engine.resolve_signal(target)
                    declared = sel.bits
                    definition = engine.definition_index[engine.instance_index[sel.instance_path].definition_id]
                    if sel.symbol.endswith("]"):
                        indices = next((ix for signal in definition.signals if (ix := signal.element_indices(sel.symbol))), ())
                bits = tuple(b for b in declared if b in item["bits"]) if declared else tuple(sorted(item["bits"], reverse=True))
                expr = Expr("signal", len(bits), signal=target, bits=bits, declared_bits=declared, array_indices=indices)
                bound = bind_source_expression(parser, expr, args.get("_wave_design_binding"), engine=engine)
                row.update(bits=list(bits), wave_signal=bound.signal)
                pending.append((row, bound))
            except KeyError:
                row["gap"] = "signal_not_dumped"
            except ValueError:
                row["gap"] = "target_bit_mapping_unavailable"
        group_size = min(BATCH_SIZE, getattr(parser, "transition_group_limit", BATCH_SIZE))
        for offset in range(0, len(pending), group_size):
            checkpoint()
            group = pending[offset:offset + group_size]
            try:
                with event_readers([(parser, b.signal) for _, b in group], start, end) as readers:
                    info["batch_count"] += 1
                    for (row, bound), reader in zip(group, readers):
                        info["attempted_targets"] += 1
                        _observe(reader, bound, start * 1000, end * 1000, row, consume)
            except EventPagingUnavailable:
                for row, _ in group:
                    row["gap"] = "exact_sampling_unavailable"
            except IncompleteGroup as exc:
                info["gaps"].append(str(exc))
                break

    try:
        async with asyncio.timeout(max(0, deadline - time.monotonic())):
            await services._run_in_wave_request(wave, sample)
    except TimeoutError:
        # The native worker can still be unwinding inside its wave lock.
        receipt = deepcopy(info)
        receipt["gaps"].append("change_window_timeout")
        result["load_changes"] = receipt
    else:
        receipt = info
    if file_identity(wave) != identity:
        raise ScopeIdentityChanged("wave changed during downstream observation")
    for row in receipt["rows"]:
        if any(row[key]["status"] != "pending" for key in ("start_change", "first_subsequent_change")):
            receipt["observed_targets"] += 1
        for key in ("start_change", "first_subsequent_change"):
            if row[key]["status"] == "pending":
                row[key] = {"status": "unknown", "reason": row.get("gap") or next(iter(receipt["gaps"]), "unobserved")}
    receipt["unobserved_discovered_targets"] -= receipt["observed_targets"]
