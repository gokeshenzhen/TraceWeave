"""Bounded per-file reader groups and exact, after-group digital observations."""

from bisect import bisect_left
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass

from .cancellation import check_cancelled
from .divergence_compare import bit_value, known
from .event_pages import GroupCursor, IncompleteGroup
from .fst_runtime import FstError
from .scope_metadata import ScopeIdentityChanged
from .waveform_batch import EventPagingUnavailable, event_readers


@dataclass(frozen=True)
class Signal:
    path: str | None
    width: int = 0
    reason: str | None = None


def declaration(parser, path):
    if not path:
        return Signal(None, reason="path_not_mapped")
    try:
        if hasattr(parser, "resolve_signal_path"):
            # FST ranges can be absent even for a perfectly usable whole vector.
            path = parser.resolve_signal_path(path)
            return from_row({"path": path, "width": parser.get_signal_width(path)})
        return from_row(parser.get_signal_declaration(path))
    except KeyError as exc:
        return Signal(
            path,
            reason="signal_ambiguous"
            if "ambiguous" in str(exc)
            else "signal_not_dumped",
        )
    except FstError as exc:
        if "type_unsupported" in str(exc):
            return Signal(path, reason="signal_type_unsupported")
        raise


def from_row(row):
    if row.get("supported") is False or row.get("var_type") in {
        "real",
        "realtime",
        "shortreal",
        "string",
        "real_parameter",
        "event",
    }:
        return Signal(row["path"], reason="signal_type_unsupported")
    if not 1 <= row["width"] <= 4096:
        return Signal(row["path"], reason="signal_width_limit")
    return Signal(row["path"], row["width"])


class State:
    """One cursor position. Never carry a value past a recording boundary."""

    def __init__(self, signal, reader=None, account=None):
        self.signal = signal
        self.error = signal.reason
        self.cursor = None
        self.end = None
        self.value = None
        self.gap = None
        self.edge = None
        self.activity = ()
        self.activity_index = 0
        self.recording = True
        if reader is not None:
            self.end = reader.end_fs
            if self.end is None:
                self.error = "recorded_range_unavailable"
                return
            self.cursor = GroupCursor(reader, check_cancelled, account)
            anchor = self.cursor.anchor
            if anchor:
                self.value = bit_value(anchor.value, signal.width)
            self.activity = getattr(
                getattr(reader, "parser", None), "_dump_activity", ()
            )
            if self.activity:
                self.activity_index = bisect_left(self.activity, (reader.start_fs,))
                if self.activity_index:
                    marker, self.recording = self.activity[self.activity_index - 1]
                    if (
                        not self.recording
                        or not anchor
                        or anchor.time_fs < marker
                        or anchor.time_fs == marker
                        and not self.resumed_value(marker)
                    ):
                        self.value = None
                        self.gap = (
                            "unrecorded_after_dump_resume"
                            if self.recording
                            else "dump_inactive"
                        )

    def resumed_value(self, at):
        reader = self.cursor.reader
        return reader.symbol in reader.parser._resume_values.get(at, ())

    @property
    def next(self):
        if not self.cursor or self.error:
            return None
        raw = self.cursor.peek()
        if self.activity_index < len(self.activity):
            marker = self.activity[self.activity_index][0]
            return marker if raw is None else min(raw, marker)
        return raw

    def advance(self, through):
        self.edge = None
        while (at := self.next) is not None and at <= through:
            check_cancelled()
            marker = (
                self.activity_index < len(self.activity)
                and self.activity[self.activity_index][0] == at
            )
            if marker:
                self.recording = self.activity[self.activity_index][1]
                self.activity_index += 1
                self.value = None
                self.gap = (
                    "unrecorded_after_dump_resume"
                    if self.recording
                    else "dump_inactive"
                )
            if self.cursor.peek() != at:
                continue
            previous = self.value
            try:
                raw = self.cursor.take_group(at)
            except IncompleteGroup as exc:
                self.error = str(exc)
                return
            if not self.recording or marker and not self.resumed_value(at):
                continue
            self.value = bit_value(raw, self.signal.width)
            self.gap = None
            if raw is None:
                self.gap = next(
                    (
                        g.reason
                        for g in reversed(self.cursor.recording_gaps)
                        if g.start_fs <= at <= g.end_fs
                    ),
                    "value_unavailable",
                )
            if at == through and "transition" in self.cursor.group_kinds:
                if previous == "0" and self.value == "1":
                    self.edge = "posedge"
                elif previous == "1" and self.value == "0":
                    self.edge = "negedge"

    def reason(self, at, policy):
        if self.error:
            return self.error
        if self.end is None or at > self.end:
            return "outside_recorded_range"
        if self.value is None:
            return self.gap or "no_record"
        if policy == "known" and not known(self.value):
            return "value_unknown"
        return None


@contextmanager
def open_states(parsers, columns, start, end, account, reading):
    """Open each physical file once per batch. Logical cursors remain independent."""
    states = [[State(sig) for sig in column] for column in columns]
    groups = defaultdict(list)
    for col, signals in enumerate(columns):
        for run, sig in enumerate(signals):
            if not sig.reason:
                groups[parsers[run]].append((col, run, sig))
    with ExitStack() as stack:
        remaining = 64 * 1024 * 1024
        for parser, entries in groups.items():
            check_cancelled()
            try:
                requests = [(parser, sig.path) for _, _, sig in entries]
                readers = stack.enter_context(
                    event_readers(requests, start, end, spool_bytes=remaining)
                )
            except EventPagingUnavailable:
                reason = "event_pages_unavailable"
            except FstError as exc:
                reason = str(exc).split(":")[0]
                if reason not in {
                    "fst_spool_byte_limit",
                    "fst_result_memory_limit",
                    "fst_batch_signal_limit",
                }:
                    raise
            else:
                batch = getattr(parser, "_active_batch", None)
                if batch:
                    remaining -= batch.metrics["spool_bytes"]
                    reading["fst_batches"] += 1
                for (col, run, sig), reader in zip(entries, readers):
                    if reader.width != sig.width:
                        raise ScopeIdentityChanged("waveform declaration changed")
                    states[col][run] = State(sig, reader, account)
                continue
            for col, run, _ in entries:
                states[col][run].error = reason
        yield states
