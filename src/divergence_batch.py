"""Find one first observed difference per logical path, across ordered dumps."""

from collections import Counter, defaultdict
from time import monotonic

from config import DIVERGENCE_MAX_TRANSITIONS
from .cancellation import check_cancelled
from .divergence_batch_stream import Signal, declaration, from_row, open_states
from .divergence_compare import file_identity
from .event_pages import page_records
from .scope_metadata import ScopeIdentityChanged, normalize_scope

MAX_SIGNALS = 1024
MAX_CLOCK_EDGES = 65536
BATCH_SIZE = 8


class WorkLimit(Exception):
    pass


class Work:
    def __init__(self):
        self.deadline = monotonic() + 30
        self.reading = dict(pages_read=0, events_read=0, record_bytes=0, fst_batches=0)

    def check(self):
        check_cancelled()
        if monotonic() >= self.deadline:
            raise WorkLimit("comparison_timeout")

    def page(self, page):
        self.check()
        self.reading["pages_read"] += 1
        self.reading["record_bytes"] += page.output_bytes
        self.reading["events_read"] += len(page_records(page))
        if self.reading["events_read"] > DIVERGENCE_MAX_TRANSITIONS:
            raise WorkLimit("event_limit")


def discover(model, parsers, work):
    catalogs, receipts = [], []
    scopes = model.scopes or [None] * len(parsers)
    for run, (scope, parser) in enumerate(zip(scopes, parsers)):
        scope = normalize_scope(scope)
        catalog = {}
        reason = None
        if model.signal_map is not None:
            for name, paths in model.signal_map.items():
                try:
                    work.check()
                except WorkLimit as exc:
                    reason = str(exc)
                    break
                catalog[name] = declaration(parser, paths[run])
        else:
            cursor = None
            size = visits = 0
            while True:
                try:
                    work.check()
                except WorkLimit as exc:
                    reason = str(exc)
                    break
                try:
                    page = parser.enumerate_scope_page(
                        scope,
                        cursor=cursor,
                        max_items=min(256, MAX_SIGNALS - len(catalog)),
                    )
                except NotImplementedError:
                    reason = "scope_paging_unavailable"
                    break
                for row in page["results"]:
                    name = row["path"][len(scope) + 1 :] if scope else row["path"]
                    catalog[name] = (
                        Signal(None, reason="signal_ambiguous")
                        if name in catalog
                        else from_row(row)
                    )
                visits += page["visited"]
                size += page["bytes_returned"]
                if page["complete"]:
                    break
                if (
                    len(catalog) >= MAX_SIGNALS
                    or size >= 1024 * 1024
                    or visits >= 16384
                    or page["cursor"] is None
                    or page["cursor"] == cursor
                ):
                    reason = "discovery_limit"
                    break
                cursor = page["cursor"]
        catalogs.append(catalog)
        receipts.append(
            dict(
                run=run,
                scope=scope,
                complete=reason is None,
                reason=reason,
                declarations=len(catalog),
            )
        )
    names = sorted(set().union(*(c.keys() for c in catalogs)))
    columns = {}
    for name in names[:MAX_SIGNALS]:
        columns[name] = [
            c.get(
                name,
                Signal(
                    None,
                    reason=(
                        "signal_not_dumped" if r["complete"] else "discovery_incomplete"
                    ),
                ),
            )
            for c, r in zip(catalogs, receipts)
        ]
    return columns, receipts, len(names)


def clocks_for(model, parsers, start, end, work):
    columns = [
        declaration(p, path) if path else Signal(None, reason="clock_missing")
        for p, path in zip(parsers, model.clocks or [None] * len(parsers))
    ]
    edges = defaultdict(set)
    issues = {}
    with open_states(parsers, [columns], start, end, work.page, work.reading) as (
        states,
    ):
        for run, state in enumerate(states):
            at = start * 1000
            if state.signal.width != 1 and not state.error:
                state.error = "clock_width_invalid"
            count = 0
            while True:
                work.check()
                state.advance(at)
                reason = state.reason(at, "known")
                if reason:
                    issues.setdefault((run, reason), at)
                if not reason and state.edge == model.comparison.edge:
                    if len(edges) >= MAX_CLOCK_EDGES and at not in edges:
                        issues[run, "clock_edge_limit"] = at
                        break
                    edges[at].add(run)
                    count += 1
                if state.next is None or end >= 0 and state.next > end * 1000:
                    break
                at = state.next
            if not count:
                issues[run, "no_confirmed_edge"] = start * 1000
    return sorted(edges.items()), issues, [s.path for s in columns]


def event_times(states, start, stop):
    at = start
    while at <= stop:
        yield at, None
        following = [s.next for s in states if s.next is not None]
        # The last recorded tick is inclusive. Expiry can change participation
        # even if every remaining signal is constant.
        following.extend(s.end + 1 for s in states if s.end is not None and s.end >= at)
        if not following:
            break
        at = min(following)


def analyze_signal(name, states, start, stop, policy, clocks, work):
    paths = [s.signal.path for s in states]
    gaps = dict(clocks[1]) if clocks else {}
    hit = None
    samples = 0
    last_equal = first_equal = None
    widths = {s.signal.width for s in states if s.signal.width}
    for i, s in enumerate(states):
        if s.error:
            gaps[i, s.error] = start
        if s.end is not None and s.end < max(start, stop):
            gaps[i, "outside_recorded_range"] = max(start, s.end + 1)
    if len(widths) > 1:
        gaps[None, "width_mismatch"] = start
    timeline = clocks[0] if clocks else event_times(states, start, stop)
    for at, aligned in timeline:
        work.check()
        if at > stop:
            break
        groups = defaultdict(list)
        excluded = {}
        for run, s in enumerate(states):
            s.advance(at)
            reason = s.reason(at, policy.value_policy)
            if aligned is not None and run not in aligned:
                reason = reason or "clock_edge_unconfirmed"
            if reason:
                excluded[run] = reason
                gaps.setdefault((run, reason), at)
            else:
                groups[s.value].append(run)
        width_counts = Counter()
        for bits, runs in groups.items():
            width_counts[len(bits)] += len(runs)
        for bits in list(groups):
            if width_counts[len(bits)] < 2:
                for run in groups.pop(bits):
                    excluded[run] = "no_comparable_width"
        if not groups:
            continue
        samples += 1
        divergent = {w for w, n in Counter(map(len, groups)).items() if n > 1}
        if divergent:
            participants = {
                i for v, ids in groups.items() if len(v) in divergent for i in ids
            }
            hit = dict(
                signal=name,
                sample_time_fs=at,
                paths=paths,
                groups=dict(groups),
                excluded=[dict(run=i, reason=r) for i, r in excluded.items()],
                earliest_difference_proven=not any(t <= at for t in gaps.values()),
                participating_prefix_proven=not any(
                    t <= at and i in participants for (i, _), t in gaps.items()
                ),
                at_window_start=at == start,
            )
            if aligned is not None:
                hit.update(
                    edge_time_fs=at,
                    edge=policy.edge,
                    phase="after_same_time_group",
                    aligned_runs=sorted(aligned),
                )
            break
        if first_equal is None:
            first_equal = at
        last_equal = at
    # The intentionally unvisited suffix is irrelevant to proof of a first hit.
    equal_through = None
    if not clocks and first_equal == start:
        boundary = min(
            [stop + 1, *gaps.values(), *([hit["sample_time_fs"]] if hit else [])]
        )
        if boundary > start:
            equal_through = boundary - 1
    row = dict(
        equal_prefix_through_fs=equal_through,
        signal=name,
        paths=paths,
        samples_compared=samples,
        equal_observed=first_equal is not None,
        first_equal_sample_fs=first_equal,
        last_equal_sample_fs=last_equal,
        status="different"
        if hit
        else "equal"
        if samples and not gaps
        else "inconclusive",
        gaps=[dict(run=i, reason=r, from_fs=t) for (i, r), t in gaps.items()],
    )
    return row, hit


def compare_many(get_parser, model, start, end):
    if start < 0 or end < -1 or (end >= 0 and end < start):
        raise ValueError("comparison_window_invalid")
    work = Work()
    paths = model.wave_paths
    ids = [file_identity(p) for p in paths]
    parsers = [get_parser(p) for p in paths]
    columns, discovery, count = discover(model, parsers, work)
    complete = count == len(columns) and all(d["complete"] for d in discovery)
    # Keep headers outside resident groups; exact ends come from each cursor.
    for parser in dict.fromkeys(parsers):
        parser.get_header()
    hits, coverage = [], []
    compared = unpaired = 0
    clocks = None
    stop_reason = None
    try:
        if model.comparison.mode == "clock":
            clocks = clocks_for(model, parsers, start, end, work)
        names = list(columns)
        batch_size = min(BATCH_SIZE, 128 // len(paths))
        for parser, runs in Counter(parsers).items():
            if hasattr(parser, "transition_group_limit"):
                batch_size = min(
                    batch_size, max(1, parser.transition_group_limit // runs)
                )
        for i in range(0, len(names), batch_size):
            work.check()
            batch = names[i : i + batch_size]
            with open_states(
                parsers,
                [columns[n] for n in batch],
                start,
                end,
                work.page,
                work.reading,
            ) as rows:
                stop = (
                    end * 1000
                    if end >= 0
                    else max(
                        (s.end for row in rows for s in row if s.end is not None),
                        default=start * 1000,
                    )
                )
                for name, states in zip(batch, rows):
                    row, hit = analyze_signal(
                        name, states, start * 1000, stop, model.comparison, clocks, work
                    )
                    if row["samples_compared"]:
                        compared += 1
                    present = sum(s.signal.width > 0 for s in states)
                    if present == 1 and all(
                        s.signal.width
                        or s.signal.reason in {"path_not_mapped", "signal_not_dumped"}
                        for s in states
                    ):
                        row["status"] = "unpaired"
                        unpaired += 1
                    coverage.append(row)
                    if hit:
                        hits.append(hit)
    except WorkLimit as exc:
        stop_reason = str(exc)
        complete = False
    if ids != [file_identity(p) for p in paths]:
        raise ScopeIdentityChanged("waveform_changed")
    if stop_reason:
        for receipt in discovery:
            receipt["analysis_stop"] = stop_reason
    hits.sort(key=lambda h: (h["sample_time_fs"], h["signal"]))
    first = hits[0]["sample_time_fs"] if hits else None
    earliest = [h["signal"] for h in hits if h["sample_time_fs"] == first]
    limit = model.max_rows
    gaps = [gap for r in coverage for gap in r["gaps"]]
    if any(
        g["reason"]
        in {
            "event_pages_unavailable",
            "transition_data_truncated",
            "clock_edge_limit",
            "fst_spool_byte_limit",
            "fst_result_memory_limit",
            "signal_width_limit",
            "fst_batch_signal_limit",
        }
        for g in gaps
    ):
        complete = False
    result = dict(
        wave_paths=paths,
        discovery=discovery,
        comparison=model.comparison.model_dump(),
        start_time_ps=start,
        end_time_ps=end,
        differences=hits[:limit],
        signal_coverage=coverage[:limit],
        compared_count=compared,
        unpaired_count=unpaired,
        difference_count=len(hits),
        earliest_time_fs=first,
        earliest_count=len(earliest),
        earliest_signals=earliest[:limit],
        earliest_difference_proven=first is not None
        and complete
        and all(g["from_fs"] > first for g in gaps),
        coverage_status="none"
        if not compared
        else "partial"
        if gaps or not complete
        else "complete",
        analysis_complete=complete,
        discovered_signal_count=count,
        analyzed_signal_count=len(coverage),
        analysis_stop=stop_reason or ("signal_limit" if count > len(columns) else None),
        display_truncated=len(coverage) > limit,
        reading=work.reading,
        next_actions=[],
    )
    return result, ids, clocks[2] if clocks else None, columns
