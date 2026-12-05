"""
waveform_batch.py
Batch waveform-read protocol shared by FSDB and VCD backends.

The protocol returns *value-change transitions* for a set of signals
over a time window in chronological order. Callers needing a value at
a specific time should use the existing ``get_value_at_time`` /
``get_signal_at_time`` paths — this protocol is a perf-oriented
alternative to "iterate N signals × M time points".

Both implementations return data in identical shape so that test
fixtures can assert byte-equal output across backends.
"""

from __future__ import annotations

import ctypes
import time
from contextlib import contextmanager, ExitStack
from bisect import bisect_left
from typing import Any, Protocol, runtime_checkable

from .fsdb_parser import FSDBParser, _BUF_SIZE, _buffer_was_truncated
from .vcd_parser import VCDParser


@runtime_checkable
class WaveformBatchReader(Protocol):
    """Single-pass batched value-change reader."""

    def values_in_window(
        self,
        signals: list[str],
        start_ps: int,
        end_ps: int,
    ) -> dict[str, Any]:
        """Return per-signal transitions inside ``[start_ps, end_ps]``.

        Result shape:
            {
              "start_ps": int,
              "end_ps":   int,
              "signals":  list[str]            # echoed
              "transitions": list[             # chronological
                  {"time_ps": int, "signal": str, "value": str}
              ],
              "missing":     list[str],        # signals not in design
              "truncated":   bool,
            }
        """
        ...


class EventPagingUnavailable(Exception):
    """The active wrapper/group configuration only supports materialized reads."""


@contextmanager
def sampling_batch(parser, paths, start, end):
    """Prepare FST backing declarations once for existing column consumers."""
    owner = getattr(parser, '_event_owner', parser)
    if getattr(owner, '_event_batch', None) is None or getattr(owner, '_active_batch', None) is not None:
        yield
        return
    expand = getattr(parser, '_event_source_paths', None)
    bases = list(dict.fromkeys(p for path in paths for p in
        (expand(path) if expand else [getattr(parser, '_event_source_path', lambda p: p)(path)])))
    if not bases:
        yield
        return
    with owner._event_batch(bases, start, end):
        yield


@contextmanager
def event_readers(requests, start, end, *, max_events=1024, max_bytes=262144,
                  spool_bytes=64 * 1024 * 1024):
    """Private batch session over existing parsers, under the caller's wave lock.

    Share a lazy event group where supported, otherwise a resident group; free
    every cursor before group unload. The old time-based batch ABI lacks
    predecessor/raw tick evidence and is intentionally not used to manufacture
    a streaming capability.
    """
    with ExitStack() as stack:
        # A single budget covers all native preparation plus page consumption.
        # Prepared FST spools hold no native slot while another file opens.
        deadline = time.monotonic() + 30
        groups = {}
        for parser, path in requests:
            if not getattr(parser, '_supports_event_pages', lambda: False)():
                raise EventPagingUnavailable()
            expand = getattr(parser, '_event_source_paths', None)
            bases = (expand(path) if expand else
                     [getattr(parser, '_event_source_path', lambda p: p)(path)])
            owner = getattr(parser, '_event_owner', parser)
            if bases:
                groups.setdefault(id(owner), (owner, []))[1].extend(bases)
        spool_remaining = spool_bytes
        fst_signals = sum(len(set(paths)) for parser, paths in groups.values()
                          if getattr(parser, '_event_batch', None) is not None)
        if fst_signals > 128:
            from .fst_runtime import FstError
            raise FstError('fst_batch_signal_limit: at most 128 backing declarations per session')
        for parser, paths in sorted(groups.values(), key=lambda item: (str(getattr(item[0], 'file_path', '')), id(item[0]))):
            batch = getattr(parser, '_event_batch', None)
            if batch is not None and getattr(parser, '_active_batch', None) is None:
                if spool_remaining < 128:
                    from .fst_runtime import FstError
                    raise FstError('fst_spool_byte_limit: request spools exhausted')
                prepared = stack.enter_context(batch(paths, start, end, deadline=deadline,
                                                     spool_bytes=spool_remaining))
                spool_remaining -= prepared.metrics['spool_bytes']
            event_group = getattr(parser, '_event_transition_group', None)
            group = event_group or getattr(parser, 'transition_group', None)
            if group is not None and not getattr(parser, '_transition_group_active', False):
                session = group(paths, start, end) if event_group is not None else group(paths)
                if not stack.enter_context(session):
                    raise EventPagingUnavailable()
        readers = [stack.enter_context(parser._event_pages(path, start, end,
                   max_events=max_events, max_bytes=max_bytes)) for parser, path in requests]
        yield readers


# ---------------------------------------------------------------------------
# FSDB implementation
# ---------------------------------------------------------------------------


class FSDBBatchReader:
    """FSDB batch reader using the time-based VC traverse handle."""

    def __init__(self, parser: FSDBParser):
        self._parser = parser

    def values_in_window(
        self,
        signals: list[str],
        start_ps: int,
        end_ps: int,
    ) -> dict[str, Any]:
        self._parser._open()
        if not signals:
            return _empty_result(signals, start_ps, end_ps)

        buf = self._parser._get_buf()
        encoded = [s.encode() for s in signals]
        c_paths = (ctypes.c_char_p * len(encoded))(*encoded)
        rc = self._parser._lib.fsdb_batch_window_transitions(
            self._parser._handle,
            c_paths,
            len(encoded),
            ctypes.c_uint64(start_ps),
            ctypes.c_uint64(end_ps),
            buf,
            _BUF_SIZE,
        )
        if rc == -4:
            raise self._parser._scale_unknown_error()
        self._parser._check_native_cleanup(rc, "batch-read")
        if rc < 0:
            raise RuntimeError(f"fsdb_batch_window_transitions failed, rc={rc}")
        text = buf.value.decode()
        return _parse_batch_buf(
            text, signals, start_ps, end_ps,
            truncated=_buffer_was_truncated(text),
        )


def _parse_batch_buf(
    text: str,
    requested: list[str],
    start_ps: int,
    end_ps: int,
    truncated: bool,
) -> dict[str, Any]:
    transitions: list[dict[str, Any]] = []
    missing: list[str] = []
    for raw in text.splitlines():
        if not raw:
            continue
        if raw.startswith("@SIGNAL\t"):
            continue
        if raw.startswith("@ERROR\t"):
            parts = raw.split("\t")
            if len(parts) >= 3 and parts[2] == "signal_not_found":
                missing.append(parts[1])
            continue
        parts = raw.split("\t")
        if len(parts) < 3:
            continue
        try:
            t_ps = int(parts[0])
        except ValueError:
            continue
        transitions.append({
            "time_ps": t_ps,
            "signal":  parts[1],
            "value":   parts[2],
        })
    return {
        "start_ps":   start_ps,
        "end_ps":     end_ps,
        "signals":    list(requested),
        "transitions": transitions,
        "missing":    missing,
        "truncated":  truncated,
    }


# ---------------------------------------------------------------------------
# VCD implementation (pure Python — no Verdi dependency)
# ---------------------------------------------------------------------------


class VCDBatchReader:
    """Pure-Python batch reader matching FSDBBatchReader's surface."""

    def __init__(self, parser: VCDParser):
        self._parser = parser

    def values_in_window(
        self,
        signals: list[str],
        start_ps: int,
        end_ps: int,
    ) -> dict[str, Any]:
        self._parser._ensure_parsed()  # type: ignore[attr-defined]
        if not signals:
            return _empty_result(signals, start_ps, end_ps)

        path_to_sym = self._parser._path_to_sym
        sym_transitions = self._parser._transitions

        merged: list[tuple[int, str, str]] = []
        missing: list[str] = []
        for path in signals:
            sym = path_to_sym.get(path)
            if sym is None:
                missing.append(path)
                continue
            tlist = sym_transitions.get(sym, [])
            if not tlist:
                continue
            times = [t for t, _ in tlist]
            lo = bisect_left(times, start_ps)
            for idx in range(lo, len(tlist)):
                t_ps, val = tlist[idx]
                if t_ps > end_ps:
                    break
                merged.append((t_ps, path, val))

        # Stable chronological sort to match FSDB's time-based walker
        # behaviour (FSDB's order is by physical position in the file
        # which for normal dumps is chronological).
        merged.sort(key=lambda item: (item[0], signals.index(item[1])))

        return {
            "start_ps":   start_ps,
            "end_ps":     end_ps,
            "signals":    list(signals),
            "transitions": [
                {"time_ps": t, "signal": s, "value": v} for (t, s, v) in merged
            ],
            "missing":    missing,
            "truncated":  False,
        }


def _empty_result(signals: list[str], start_ps: int, end_ps: int) -> dict[str, Any]:
    return {
        "start_ps":    start_ps,
        "end_ps":      end_ps,
        "signals":     list(signals),
        "transitions": [],
        "missing":     [],
        "truncated":   False,
    }


class FSTBatchReader:
    """Bounded merged window; initial observations remain separate from changes."""

    def __init__(self, parser):
        self._parser = parser

    def values_in_window(self, signals, start_ps, end_ps):
        from dataclasses import asdict
        from .fst_parser import MAX_RESULT_BYTES, MAX_RESULT_EVENTS
        result = _empty_result(signals, start_ps, end_ps)
        result.update(initial_states={}, predecessors={}, recording_gaps={})
        if not signals:
            return result
        size = 0
        with self._parser._event_batch(signals, start_ps, end_ps) as batch:
            for path in dict.fromkeys(signals):
                try:
                    batch.declaration(path)
                except KeyError:
                    result['missing'].append(path)
                    continue
                with self._parser._event_pages(path, start_ps, end_ps) as reader:
                    while True:
                        page = reader.read_page()
                        for field, event in (('initial_states', page.initial_state), ('predecessors', page.predecessor)):
                            if event:
                                size += 512 + 4 * len(event.value or '')
                                result[field][path] = asdict(event)
                        if page.recording_gaps:
                            result['recording_gaps'].setdefault(path, []).extend(asdict(g) for g in page.recording_gaps)
                            size += 512 * len(page.recording_gaps)
                        for event in page.events:
                            if event.kind != 'transition':
                                continue
                            size += 512 + 4 * len(event.value or '')
                            if size > MAX_RESULT_BYTES or len(result['transitions']) >= MAX_RESULT_EVENTS:
                                result['truncated'] = True
                                break
                            result['transitions'].append(dict(time_ps=event.time_ps, time_fs=event.time_fs,
                                                              signal=path, value=event.value))
                        if size > MAX_RESULT_BYTES:
                            result['truncated'] = True
                        if page.complete or page.truncated or result['truncated']:
                            result['truncated'] |= page.truncated
                            break
                if result['truncated']:
                    break
            result['reading'] = dict(batch.metrics)
        order = {p: i for i, p in enumerate(signals)}
        result['transitions'].sort(key=lambda row: (row['time_fs'], order[row['signal']]))
        return result


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------


def make_batch_reader(wave_path: str) -> WaveformBatchReader:
    """Return the right batch reader for a given waveform path."""
    lower = wave_path.lower()
    if lower.endswith(".fsdb"):
        return FSDBBatchReader(FSDBParser(wave_path))
    if lower.endswith(".vcd"):
        return VCDBatchReader(VCDParser(wave_path))
    if lower.endswith(".fst"):
        from .fst_parser import FSTParser
        return FSTBatchReader(FSTParser(wave_path))
    raise ValueError(f"Unsupported waveform extension: {wave_path}")
