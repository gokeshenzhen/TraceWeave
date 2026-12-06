"""Internal structural connectivity queries over :mod:`connectivity_ir`.

Port and interface bindings are transparent hierarchy edges. Source assignments
are terminal driver/consumer facts for driver/load queries and directed
combinational edges for path queries. Sequential boundaries are never crossed.
"""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import asdict, dataclass, replace
from enum import Enum
import re
from types import MappingProxyType
from typing import Any, Container, Iterable, Mapping

from .cancellation import check_cancelled
from .connectivity_ir import (
    AssignmentFact,
    BindingSourceKind,
    BindingStyle,
    BitMapping,
    BoundaryKind,
    ConnectivityIR,
    CoverageGap,
    CoverageReport,
    CoverageStatus,
    DefinitionTemplate,
    DependencyFact,
    DependencyRole,
    EdgeKind,
    InstanceDecl,
    PortBinding,
    PortDirection,
    ResolutionKind,
    SignalSelection,
    SourceEvidence,
    SourceLocation,
)
from .source_graph_contract import (
    DEFAULT_PATH_OUTPUT_LIMIT,
    DEFAULT_PATH_TRAVERSAL_LIMIT,
    DEFAULT_QUERY_EDGE_LIMIT,
    DEFAULT_QUERY_FRONTIER_LIMIT,
    DEFAULT_QUERY_MATCH_LIMIT,
    DEFAULT_QUERY_STATE_LIMIT,
    DEFAULT_QUERY_ASSIGNMENT_LIMIT,
    DEFAULT_QUERY_EVIDENCE_LIMIT,
)


class QueryStatus(str, Enum):
    FOUND = "found"
    NOT_CONNECTED = "not_connected"
    INCONCLUSIVE = "inconclusive"


class QueryConfidence(str, Enum):
    EXACT_SOURCE = "exact_source"
    CONDITIONAL = "conditional"
    PARTIAL = "partial"


class SignalResolutionError(ValueError):
    """Fixed-code failure to resolve a public signal path against the IR."""

    code = "signal_resolution_failed"

    def __init__(self, signal_path: str, detail: str) -> None:
        self.signal_path = signal_path
        super().__init__(detail)


class SignalPathInvalid(SignalResolutionError):
    code = "signal_path_invalid"


class SignalInstanceUnresolved(SignalResolutionError):
    code = "signal_instance_unresolved"


class SignalInstanceNotInProjectedScope(SignalResolutionError):
    code = "instance_not_in_projected_scope"


class SignalNotDeclared(SignalResolutionError):
    code = "signal_not_declared"


class SignalSelectionOutOfRange(SignalResolutionError):
    code = "signal_selection_out_of_range"


class PathQueryStatus(str, Enum):
    FOUND = "found"
    NOT_CONNECTED = "not_connected"
    FROM_UNRESOLVED = "from_unresolved"
    TO_UNRESOLVED = "to_unresolved"
    ENDPOINTS_UNRESOLVED = "endpoints_unresolved"
    INCONCLUSIVE = "inconclusive"
    TRUNCATED = "truncated"


@dataclass(frozen=True)
class TraversalHop:
    edge_kind: EdgeKind
    source: SignalSelection
    target: SignalSelection
    binding_id: str
    binding_style: BindingStyle
    evidence: SourceEvidence


@dataclass(frozen=True)
class QueryDependency:
    source: SignalSelection
    target: SignalSelection
    role: str
    exact_bit_mapping: bool
    guard: str | None


@dataclass(frozen=True)
class QueryMatch:
    instance_path: str
    fact_id: str
    kind: EdgeKind
    target: SignalSelection
    covered_signal: SignalSelection
    source: SignalSelection | None
    dependencies: tuple[QueryDependency, ...]
    dependency_role: str | None
    boundary: BoundaryKind
    procedure_kind: str | None
    guard: str | None
    generate_scope: str | None
    evidence: SourceEvidence
    traversal: tuple[TraversalHop, ...]
    confidence: QueryConfidence
    constant_bits: tuple[str, ...] = ()
    # ``confidence`` retains the historical coverage-combined value. When a
    # positive match is downgraded because the surrounding artifact is
    # incomplete, preserve the source-evidence strength independently.
    positive_fact_confidence: QueryConfidence | None = None
    structural_driver_id: str | None = None
    selected_target: SignalSelection | None = None
    logical_depth: int = 0
    exact_load_bits: bool = True


@dataclass(frozen=True)
class QueryFrontier:
    """A dynamic signal segment whose surrounding scope may need expansion."""

    signal: SignalSelection
    query_target: SignalSelection


@dataclass(frozen=True)
class QueryBitResolution:
    bit: int
    resolution: str
    reason_codes: tuple[str, ...]
    driver_set_complete: bool


@dataclass(frozen=True)
class ConnectivityQueryResult:
    operation: str
    signal: SignalSelection
    status: QueryStatus
    coverage_status: CoverageStatus
    matches: tuple[QueryMatch, ...]
    unresolved_boundaries: tuple[CoverageGap, ...]
    traversed_binding_edges: int
    max_depth: int
    resolved_bits: tuple[int, ...] = ()
    unresolved_bits: tuple[int, ...] = ()
    constant_bits: tuple[int, ...] = ()
    multi_driver_bits: tuple[int, ...] = ()
    frontiers: tuple[QueryFrontier, ...] = ()
    visited_state_count: int = 0
    inspected_edge_count: int = 0
    state_limit: int = DEFAULT_QUERY_STATE_LIMIT
    edge_limit: int = DEFAULT_QUERY_EDGE_LIMIT
    match_limit: int = DEFAULT_QUERY_MATCH_LIMIT
    frontier_limit: int = DEFAULT_QUERY_FRONTIER_LIMIT
    state_truncated: bool = False
    edge_truncated: bool = False
    match_truncated: bool = False
    frontier_truncated: bool = False
    structural_matches: tuple[QueryMatch, ...] = ()
    structural_driver_count: int = 0
    inspected_assignment_count: int = 0
    assignment_limit: int = DEFAULT_QUERY_ASSIGNMENT_LIMIT
    evidence_limit: int = DEFAULT_QUERY_EVIDENCE_LIMIT
    assignment_truncated: bool = False
    evidence_truncated: bool = False
    bit_resolutions: tuple[QueryBitResolution, ...] = ()

    @property
    def truncated(self) -> bool:
        return bool(
            self.state_truncated
            or self.edge_truncated
            or self.match_truncated
            or self.frontier_truncated
            or self.assignment_truncated
            or self.evidence_truncated
        )

    def to_dict(self) -> dict[str, Any]:
        return _enum_values(asdict(self))


@dataclass(frozen=True)
class PathTraversalEdge:
    edge_id: str
    edge_kind: EdgeKind
    source: SignalSelection
    target: SignalSelection
    evidence: SourceEvidence
    exact_bit_mapping: bool
    binding_style: BindingStyle | None = None
    dependency_role: str | None = None
    boundary: BoundaryKind | None = None
    procedure_kind: str | None = None


@dataclass(frozen=True)
class ConnectivityPathQueryResult:
    operation: str
    from_signal: str
    to_signal: str
    from_endpoint: SignalSelection | None
    to_endpoint: SignalSelection | None
    status: PathQueryStatus
    coverage_status: CoverageStatus
    path: tuple[PathTraversalEdge, ...]
    unresolved_boundaries: tuple[CoverageGap, ...]
    endpoint_alias_equivalent: bool
    expand_assigns: bool
    traversed_edge_count: int
    visited_state_count: int
    traversal_limit: int
    output_limit: int
    traversal_truncated: bool
    output_truncated: bool

    def to_dict(self) -> dict[str, Any]:
        return _enum_values(asdict(self))


@dataclass(frozen=True)
class _FlowSegment:
    source: SignalSelection
    target: SignalSelection
    binding: PortBinding


@dataclass(frozen=True)
class _TerminalBindingSegment:
    mapping: BitMapping
    binding: PortBinding


@dataclass(frozen=True)
class _ResolvedSymbol:
    symbol: str
    declared_bits: tuple[int, ...]
    canonical_bits: tuple[int, ...]


@dataclass(frozen=True)
class _PathEdge:
    edge_id: str
    edge_kind: EdgeKind
    source: SignalSelection
    target: SignalSelection
    evidence: SourceEvidence
    exact_bit_mapping: bool
    binding_style: BindingStyle | None = None
    dependency_role: str | None = None
    boundary: BoundaryKind | None = None
    procedure_kind: str | None = None


_PathStateKey = tuple[str, str, tuple[int, ...]]


@dataclass
class _QueryWorkBudget:
    """Deterministic work and output bounds for driver/load graph walks."""

    state_limit: int
    edge_limit: int
    match_limit: int
    frontier_limit: int
    inspected_edge_count: int = 0
    state_truncated: bool = False
    edge_truncated: bool = False
    match_truncated: bool = False
    frontier_truncated: bool = False
    assignment_limit: int = DEFAULT_QUERY_ASSIGNMENT_LIMIT
    evidence_limit: int = DEFAULT_QUERY_EVIDENCE_LIMIT
    inspected_assignment_count: int = 0
    assignment_truncated: bool = False
    evidence_truncated: bool = False

    @property
    def truncated(self) -> bool:
        return bool(
            self.state_truncated
            or self.edge_truncated
            or self.match_truncated
            or self.frontier_truncated
            or self.assignment_truncated
        )

    def admit_state(self, visited_state_count: int) -> bool:
        check_cancelled()
        if visited_state_count >= self.state_limit:
            self.state_truncated = True
            return False
        return True

    def inspect_edge(self) -> bool:
        check_cancelled()
        if self.inspected_edge_count >= self.edge_limit:
            self.edge_truncated = True
            return False
        self.inspected_edge_count += 1
        return True

    def inspect_assignment(self) -> bool:
        check_cancelled()
        if self.inspected_assignment_count >= self.assignment_limit:
            self.assignment_truncated = True
            return False
        if not self.inspect_edge():
            return False
        self.inspected_assignment_count += 1
        return True


class _BoundedQueryCollector:
    """Keep deterministic unique matches/frontiers within fixed output caps."""

    def __init__(self, budget: _QueryWorkBudget, *, drivers: bool = False) -> None:
        self.budget = budget
        self.drivers = drivers
        self._driver_keys: set[tuple[str, str]] = set()
        self.structural_matches: dict[tuple[Any, ...], QueryMatch] = {}
        self.evidence_truncated_bits: set[int] = set()
        self._matches: dict[tuple[Any, ...], QueryMatch] = {}
        self._frontiers: dict[tuple[Any, ...], QueryFrontier] = {}

    @property
    def matches(self) -> list[QueryMatch]:
        return list(self._matches.values())

    @property
    def frontiers(self) -> list[QueryFrontier]:
        return list(self._frontiers.values())

    def add_match(self, match: QueryMatch) -> bool:
        key = _query_match_key(match)
        current = self._matches.get(key)
        if current is not None:
            if (match.logical_depth, len(match.traversal)) < (current.logical_depth, len(current.traversal)):
                self._matches[key] = match
            return True
        driver_key = _structural_driver_key(match)
        admitted_key = driver_key or (match.instance_path, "unknown:" + match.fact_id)
        count = len(self._driver_keys) if self.drivers else len(self._matches)
        is_new = admitted_key not in self._driver_keys if self.drivers else True
        if is_new and count >= self.budget.match_limit:
            self.budget.match_truncated = True
            return False
        if self.drivers:
            self._driver_keys.add(admitted_key)
            # Structural summaries carry bit mappings, not substitutes for
            # statements. Dynamic/dependency consumers still use all matches.
            structural_key = (admitted_key, match.target, match.covered_signal,
                              match.constant_bits, match.traversal)
            self.structural_matches.setdefault(structural_key, match)
            if len(self._matches) >= self.budget.evidence_limit:
                self.budget.evidence_truncated = True
                self.evidence_truncated_bits.update(match.covered_signal.bits)
                return True
        self._matches[key] = match
        return True

    def add_frontier(self, frontier: QueryFrontier) -> bool:
        key = (*_state_key(frontier.signal), frontier.query_target.bits)
        if key in self._frontiers:
            return True
        if len(self._frontiers) >= self.budget.frontier_limit:
            self.budget.frontier_truncated = True
            return False
        self._frontiers[key] = frontier
        return True


_TRAILING_SELECT_RE = re.compile(
    r"^(?P<base>.+?)(?:\[(?P<left>-?\d+)(?::(?P<right>-?\d+))?\])?$"
)


class ConnectivityQueryEngine:
    """Build lightweight indexes and answer driver/load/path queries."""

    def __init__(self, ir: ConnectivityIR):
        self.ir = ir
        self._definitions = ir.definition_index
        self._instances = ir.instance_index
        self._definition_view = MappingProxyType(self._definitions)
        self._instance_view = MappingProxyType(self._instances)
        self._incoming: dict[tuple[str, str], list[_FlowSegment]] = defaultdict(list)
        self._outgoing: dict[tuple[str, str], list[_FlowSegment]] = defaultdict(list)
        self._constant_incoming: dict[
            tuple[str, str], list[_TerminalBindingSegment]
        ] = defaultdict(list)
        self._unresolved_incoming: dict[
            tuple[str, str], list[_TerminalBindingSegment]
        ] = defaultdict(list)
        self._writes: dict[tuple[str, str], list[AssignmentFact]] = defaultdict(list)
        self._reads: dict[
            tuple[str, str], list[tuple[AssignmentFact, DependencyFact]]
        ] = defaultdict(list)
        self._path_outgoing: dict[tuple[str, str], list[_PathEdge]] = defaultdict(list)
        self._path_exclusions: dict[
            tuple[str, str], list[tuple[SignalSelection, CoverageGap]]
        ] = defaultdict(list)
        self._build_indexes()

    @property
    def definition_index(self) -> Mapping[str, DefinitionTemplate]:
        """Shared read-only definition index for adjacent semantic services."""

        return self._definition_view

    @property
    def instance_index(self) -> Mapping[str, InstanceDecl]:
        """Shared read-only instance index; never rebuild it from the IR."""

        return self._instance_view

    def query_driver(
        self,
        signal_path: str,
        *,
        max_depth: int = 64,
        unprojected_instance_candidates: Iterable[str] = (),
        state_limit: int = DEFAULT_QUERY_STATE_LIMIT,
        edge_limit: int = DEFAULT_QUERY_EDGE_LIMIT,
        match_limit: int = DEFAULT_QUERY_MATCH_LIMIT,
        frontier_limit: int = DEFAULT_QUERY_FRONTIER_LIMIT,
        assignment_limit: int = DEFAULT_QUERY_ASSIGNMENT_LIMIT,
        evidence_limit: int = DEFAULT_QUERY_EVIDENCE_LIMIT,
    ) -> ConnectivityQueryResult:
        if max_depth < 0:
            raise ValueError("max_depth must not be negative")
        state_limit = _positive_query_limit(state_limit, "state_limit")
        edge_limit = _positive_query_limit(edge_limit, "edge_limit")
        match_limit = _positive_query_limit(match_limit, "match_limit")
        frontier_limit = _positive_query_limit(frontier_limit, "frontier_limit")
        assignment_limit = _positive_query_limit(assignment_limit, "assignment_limit")
        evidence_limit = _positive_query_limit(evidence_limit, "evidence_limit")
        budget = _QueryWorkBudget(
            state_limit=state_limit,
            edge_limit=edge_limit,
            match_limit=match_limit,
            frontier_limit=frontier_limit,
            assignment_limit=assignment_limit,
            evidence_limit=evidence_limit,
        )
        collector = _BoundedQueryCollector(budget, drivers=True)
        check_cancelled()
        signal = self.resolve_signal(
            signal_path,
            unprojected_instance_candidates=unprojected_instance_candidates,
        )
        visited: set[tuple[str, str, tuple[int, ...], tuple[int, ...]]] = set()
        query_gaps: list[CoverageGap] = []
        traversed = 0
        depth_limited = False
        touched_paths: set[str] = {signal.path()}
        bit_paths: list[tuple[SignalSelection, SignalSelection]] = []
        depth_limited_bits: set[int] = set()

        def visit(
            current: SignalSelection,
            query_target: SignalSelection,
            depth: int,
            traversal: tuple[TraversalHop, ...],
        ) -> None:
            nonlocal traversed, depth_limited
            check_cancelled()
            if budget.truncated:
                return
            if current.width != query_target.width:
                raise ValueError("driver traversal lost query-bit alignment")
            state = (*_state_key(current), query_target.bits)
            if state in visited:
                return
            if not budget.admit_state(len(visited)):
                return
            visited.add(state)
            touched_paths.add(current.path())
            bit_paths.append((current, query_target))
            covered_positions: set[int] = set()

            for assignment in self._writes.get(_endpoint_key(current), ()):
                if not budget.inspect_assignment():
                    return
                if not _overlaps(assignment.target.bits, current.bits):
                    continue
                selected, covered, positions = _aligned_overlap(
                    current,
                    query_target,
                    assignment.target.bits,
                )
                covered_positions.update(positions)
                if not collector.add_match(
                    self._driver_match(
                        assignment,
                        current.instance_path or "",
                        selected,
                        covered,
                        traversal,
                    )
                ):
                    return

            for terminal in self._constant_incoming.get(_endpoint_key(current), ()):
                if not budget.inspect_edge():
                    return
                mapping = terminal.mapping
                if not _overlaps(mapping.target.bits, current.bits):
                    continue
                selected, covered, positions = _aligned_overlap(
                    current,
                    query_target,
                    mapping.target.bits,
                )
                covered_positions.update(positions)
                if not collector.add_match(
                    self._constant_driver_match(
                        terminal,
                        selected_target=selected,
                        covered_signal=covered,
                        traversal=traversal,
                    )
                ):
                    return

            for terminal in self._unresolved_incoming.get(_endpoint_key(current), ()):
                if not budget.inspect_edge():
                    return
                mapping = terminal.mapping
                if not _overlaps(mapping.target.bits, current.bits):
                    continue
                selected, covered, positions = _aligned_overlap(
                    current,
                    query_target,
                    mapping.target.bits,
                )
                covered_positions.update(positions)
                query_gaps.append(
                    CoverageGap(
                        code="port_segment_unresolved",
                        message=(
                            "port binding contains a dynamic bit segment with "
                            "unresolved source provenance"
                        ),
                        impact=CoverageStatus.INCONCLUSIVE,
                        constructs=("port_binding", "bit_provenance"),
                        scopes=(
                            selected.path(include_bits=True),
                            covered.path(include_bits=True),
                        ),
                        location=terminal.binding.evidence.location,
                    )
                )

            for segment in self._incoming.get(_endpoint_key(current), ()):
                if not budget.inspect_edge():
                    return
                if not _overlaps(segment.target.bits, current.bits):
                    continue
                selected, covered, positions = _aligned_overlap(
                    current,
                    query_target,
                    segment.target.bits,
                )
                covered_positions.update(positions)
                upstream = _map_selection(
                    selected=selected,
                    mapped_from=segment.target,
                    mapped_to=segment.source,
                )
                if depth >= max_depth:
                    depth_limited = True
                    depth_limited_bits.update(covered.bits)
                    if not collector.add_frontier(
                        QueryFrontier(signal=upstream, query_target=covered)
                    ):
                        return
                    continue
                hop = _hop(segment, source=upstream, target=selected)
                traversed += 1
                visit(upstream, covered, depth + 1, traversal + (hop,))
                if budget.truncated:
                    return

            residual = tuple(
                index
                for index in range(current.width)
                if index not in covered_positions
            )
            if residual:
                collector.add_frontier(
                    QueryFrontier(
                        signal=_selection_at_positions(current, residual),
                        query_target=_selection_at_positions(query_target, residual),
                    )
                )

        visit(signal, signal, 0, ())
        return self._finish_result(
            operation="driver",
            signal=signal,
            matches=collector.matches,
            touched_paths=touched_paths,
            traversed=traversed,
            depth_limited=depth_limited,
            max_depth=max_depth,
            frontiers=collector.frontiers,
            query_gaps=query_gaps,
            budget=budget,
            visited_state_count=len(visited),
            structural_matches=list(collector.structural_matches.values()),
            bit_paths=bit_paths,
            depth_limited_bits=depth_limited_bits,
            evidence_truncated_bits=collector.evidence_truncated_bits,
        )

    def query_loads(
        self,
        signal_path: str,
        *,
        max_depth: int = 1,
        target_limit: int | None = None,
        unprojected_instance_candidates: Iterable[str] = (),
        state_limit: int = DEFAULT_QUERY_STATE_LIMIT,
        edge_limit: int = DEFAULT_QUERY_EDGE_LIMIT,
        match_limit: int = DEFAULT_QUERY_MATCH_LIMIT,
        frontier_limit: int = DEFAULT_QUERY_FRONTIER_LIMIT,
    ) -> ConnectivityQueryResult:
        if max_depth < 1:
            raise ValueError("load max_depth must be positive")
        state_limit = _positive_query_limit(state_limit, "state_limit")
        edge_limit = _positive_query_limit(edge_limit, "edge_limit")
        match_limit = _positive_query_limit(match_limit, "match_limit")
        frontier_limit = _positive_query_limit(frontier_limit, "frontier_limit")
        budget = _QueryWorkBudget(
            state_limit=state_limit,
            edge_limit=edge_limit,
            match_limit=match_limit,
            frontier_limit=frontier_limit,
        )
        collector = _BoundedQueryCollector(budget)
        check_cancelled()
        signal = self.resolve_signal(
            signal_path,
            unprojected_instance_candidates=unprojected_instance_candidates,
        )
        if target_limit is not None:
            _positive_query_limit(target_limit, "target_limit")
        # A queue layer is one RTL consumer. Exact port mappings stay in the
        # current layer in both directions. Keep bit selections in the state,
        # including the aligned origin when several paths converge.
        queue = deque([(signal, signal, True, True, 0, None)])
        visited = set()
        targets = set()
        touched_paths = {signal.path()}
        traversed = 0
        target_limited = False
        uncertain_downstream = False
        while queue and not budget.truncated and not target_limited:
            check_cancelled()
            current, origin, aligned, exact_input, depth, trail = queue.popleft()
            state = (current, origin, aligned, exact_input)
            if state in visited:
                continue
            if not budget.admit_state(len(visited)):
                break
            visited.add(state)
            touched_paths.add(current.path())
            covered_positions = set()

            def overlap(bits):
                selected, _, positions = _aligned_overlap(current, current, bits)
                covered_positions.update(positions)
                return selected, _selection_at_positions(origin, positions) if aligned else origin

            for assignment, dep in self._reads.get(_endpoint_key(current), ()):
                if not budget.inspect_edge():
                    break
                if not _overlaps(current.bits, dep.source.bits):
                    continue
                selected, covered = overlap(dep.source.bits)
                instance = current.instance_path
                dest = dep.target.bind(instance)
                if dep.exact_bit_mapping:
                    dest = _map_selection(selected=selected, mapped_from=dep.source, mapped_to=dest)
                hops = []
                link = trail
                while link is not None:
                    link, hop = link
                    hops.append(hop)
                match = self._load_match(assignment, dep, instance, selected, covered, tuple(reversed(hops)))
                exact = dep.exact_bit_mapping or dest.width == 1
                match = replace(match, logical_depth=depth + 1, selected_target=dest,
                                exact_load_bits=exact and exact_input)
                if not exact_input:
                    uncertain_downstream = True
                    match = replace(match, confidence=QueryConfidence.PARTIAL)
                if not collector.add_match(match):
                    break
                targets.add(dest.path())
                if target_limit is not None and len(targets) >= target_limit:
                    target_limited = True
                    break
                if depth + 1 < max_depth:
                    queue.append((dest, covered, aligned and dep.exact_bit_mapping, match.exact_load_bits, depth + 1, None))
            if budget.truncated or target_limited:
                break

            for reverse, table in ((False, self._outgoing), (True, self._incoming)):
                for segment in table.get(_endpoint_key(current), ()):
                    if not budget.inspect_edge():
                        break
                    source, target = ((segment.target, segment.source) if reverse else
                                      (segment.source, segment.target))
                    if not _overlaps(current.bits, source.bits):
                        continue
                    selected, covered = overlap(source.bits)
                    dest = _map_selection(selected=selected, mapped_from=source, mapped_to=target)
                    if (dest, covered, aligned, exact_input) not in visited:
                        hop = _hop(segment, source=selected, target=dest)
                        queue.appendleft((dest, covered, aligned, exact_input, depth, (trail, hop)))
                        traversed += 1
                if budget.truncated:
                    break
            residual = tuple(i for i in range(current.width) if i not in covered_positions)
            if residual:
                collector.add_frontier(QueryFrontier(_selection_at_positions(current, residual),
                    _selection_at_positions(origin, residual) if aligned else origin))

        gaps = (CoverageGap(code="distinct_target_limit", message="requested distinct target count reached",
                            impact=CoverageStatus.PARTIAL, scopes=(signal.path(),)),) if target_limited else ()
        if uncertain_downstream:
            gaps += (CoverageGap(code="downstream_bit_mapping_partial",
                                 message="a preceding consumer has an inexact bit mapping",
                                 impact=CoverageStatus.PARTIAL, scopes=(signal.path(),)),)
        return self._finish_result(
            operation="load", signal=signal, matches=collector.matches, touched_paths=touched_paths,
            traversed=traversed, depth_limited=False, max_depth=max_depth, frontiers=collector.frontiers,
            query_gaps=gaps, budget=budget, visited_state_count=len(visited),
        )

    def query_path(
        self,
        from_signal: str,
        to_signal: str,
        *,
        expand_assigns: bool = False,
        traversal_limit: int = DEFAULT_PATH_TRAVERSAL_LIMIT,
        output_limit: int = DEFAULT_PATH_OUTPUT_LIMIT,
    ) -> ConnectivityPathQueryResult:
        """Return the deterministic shortest structural data-flow path.

        Port bindings and combinational assignment dependencies are directed
        structural edges.  Sequential and control-only dependencies are
        deliberately not crossed; if one is encountered while searching for a
        negative result it remains an explicit inconclusive boundary.
        """

        if not isinstance(expand_assigns, bool):
            raise ValueError("expand_assigns must be boolean")
        if (
            not isinstance(traversal_limit, int)
            or isinstance(traversal_limit, bool)
            or traversal_limit < 1
        ):
            raise ValueError("traversal_limit must be a positive integer")
        if (
            not isinstance(output_limit, int)
            or isinstance(output_limit, bool)
            or output_limit < 1
        ):
            raise ValueError("output_limit must be a positive integer")
        check_cancelled()

        from_endpoint, from_error = self._try_resolve_path_endpoint(
            from_signal, label="from"
        )
        to_endpoint, to_error = self._try_resolve_path_endpoint(to_signal, label="to")
        endpoint_gaps = tuple(gap for gap in (from_error, to_error) if gap is not None)
        if from_endpoint is None or to_endpoint is None:
            if from_endpoint is None and to_endpoint is None:
                status = PathQueryStatus.ENDPOINTS_UNRESOLVED
            elif from_endpoint is None:
                status = PathQueryStatus.FROM_UNRESOLVED
            else:
                status = PathQueryStatus.TO_UNRESOLVED
            return ConnectivityPathQueryResult(
                operation="path",
                from_signal=from_signal,
                to_signal=to_signal,
                from_endpoint=from_endpoint,
                to_endpoint=to_endpoint,
                status=status,
                coverage_status=CoverageStatus.INCONCLUSIVE,
                path=(),
                unresolved_boundaries=endpoint_gaps,
                endpoint_alias_equivalent=False,
                expand_assigns=expand_assigns,
                traversed_edge_count=0,
                visited_state_count=0,
                traversal_limit=traversal_limit,
                output_limit=output_limit,
                traversal_truncated=False,
                output_truncated=False,
            )

        if _same_path_endpoint(from_endpoint, to_endpoint):
            coverage_gaps = _relevant_gaps(
                self.ir.coverage.gaps,
                {from_endpoint.path(), to_endpoint.path()},
            )
            return ConnectivityPathQueryResult(
                operation="path",
                from_signal=from_signal,
                to_signal=to_signal,
                from_endpoint=from_endpoint,
                to_endpoint=to_endpoint,
                status=PathQueryStatus.FOUND,
                coverage_status=_query_coverage(self.ir.coverage, coverage_gaps),
                path=(),
                unresolved_boundaries=coverage_gaps,
                endpoint_alias_equivalent=True,
                expand_assigns=expand_assigns,
                traversed_edge_count=0,
                visited_state_count=1,
                traversal_limit=traversal_limit,
                output_limit=output_limit,
                traversal_truncated=False,
                output_truncated=False,
            )

        from_state = _state_key(from_endpoint)
        queue: deque[SignalSelection] = deque((from_endpoint,))
        visited = {from_state}
        predecessors: dict[
            _PathStateKey,
            tuple[_PathStateKey, PathTraversalEdge],
        ] = {}
        touched_paths = {from_endpoint.path(), to_endpoint.path()}
        query_gaps: dict[tuple[str, str, int, str], CoverageGap] = {}
        traversed_edges = 0
        traversal_truncated = False

        while queue and not traversal_truncated:
            check_cancelled()
            current = queue.popleft()
            current_state = _state_key(current)
            touched_paths.add(current.path())
            for excluded_source, gap in self._path_exclusions.get(
                _endpoint_key(current), ()
            ):
                if _overlaps(excluded_source.bits, current.bits):
                    query_gaps[_gap_key(gap)] = gap

            edges = self._path_outgoing.get(_endpoint_key(current), ())
            for edge in edges:
                check_cancelled()
                if not _overlaps(edge.source.bits, current.bits):
                    continue
                if traversed_edges >= traversal_limit:
                    traversal_truncated = True
                    break
                traversed_edges += 1
                downstream = _follow_path_edge(current, edge)
                touched_paths.add(downstream.path())
                path_gap = None
                if edge.evidence.resolution is ResolutionKind.UNRESOLVED:
                    path_gap = CoverageGap(
                        code="path_edge_evidence_unresolved",
                        message="path edge source evidence is unresolved",
                        impact=CoverageStatus.INCONCLUSIVE,
                        scopes=(edge.source.path(), edge.target.path()),
                        location=edge.evidence.location,
                    )
                    query_gaps[_gap_key(path_gap)] = path_gap
                hop = _public_path_edge(edge, current, downstream)
                state = _state_key(downstream)
                if _same_path_endpoint(downstream, to_endpoint):
                    predecessors.setdefault(state, (current_state, hop))
                    next_path = _reconstruct_path(
                        from_state=from_state,
                        to_state=state,
                        predecessors=predecessors,
                    )
                    path_touched = {
                        from_endpoint.path(),
                        to_endpoint.path(),
                        *(
                            endpoint.path()
                            for path_hop in next_path
                            for endpoint in (path_hop.source, path_hop.target)
                        ),
                    }
                    relevant_gaps = _merge_path_gaps(
                        self.ir.coverage,
                        path_touched,
                        _path_evidence_gaps(next_path),
                    )
                    output_truncated = len(next_path) > output_limit
                    return ConnectivityPathQueryResult(
                        operation="path",
                        from_signal=from_signal,
                        to_signal=to_signal,
                        from_endpoint=from_endpoint,
                        to_endpoint=to_endpoint,
                        status=(
                            PathQueryStatus.TRUNCATED
                            if output_truncated
                            else PathQueryStatus.FOUND
                        ),
                        coverage_status=(
                            CoverageStatus.INCONCLUSIVE
                            if output_truncated
                            else _query_coverage(self.ir.coverage, relevant_gaps)
                        ),
                        path=() if output_truncated else next_path,
                        unresolved_boundaries=(
                            relevant_gaps
                            + (
                                CoverageGap(
                                    code="path_output_limit",
                                    message=(
                                        "shortest path exceeds the internal output limit"
                                    ),
                                    impact=CoverageStatus.INCONCLUSIVE,
                                    scopes=(from_endpoint.path(), to_endpoint.path()),
                                ),
                            )
                            if output_truncated
                            else relevant_gaps
                        ),
                        endpoint_alias_equivalent=False,
                        expand_assigns=expand_assigns,
                        traversed_edge_count=traversed_edges,
                        visited_state_count=len(visited | {state}),
                        traversal_limit=traversal_limit,
                        output_limit=output_limit,
                        traversal_truncated=False,
                        output_truncated=output_truncated,
                    )
                if state in visited:
                    continue
                visited.add(state)
                predecessors[state] = (current_state, hop)
                queue.append(downstream)

        relevant_gaps = _merge_path_gaps(
            self.ir.coverage,
            touched_paths,
            query_gaps.values(),
        )
        if traversal_truncated:
            truncation_gap = CoverageGap(
                code="path_traversal_limit",
                message="path search reached the internal traversal edge limit",
                impact=CoverageStatus.INCONCLUSIVE,
                scopes=(from_endpoint.path(), to_endpoint.path()),
            )
            relevant_gaps = relevant_gaps + (truncation_gap,)
            coverage = CoverageStatus.INCONCLUSIVE
            status = PathQueryStatus.TRUNCATED
        else:
            coverage = _query_coverage(self.ir.coverage, relevant_gaps)
            status = (
                PathQueryStatus.NOT_CONNECTED
                if coverage is CoverageStatus.COMPLETE
                else PathQueryStatus.INCONCLUSIVE
            )
        return ConnectivityPathQueryResult(
            operation="path",
            from_signal=from_signal,
            to_signal=to_signal,
            from_endpoint=from_endpoint,
            to_endpoint=to_endpoint,
            status=status,
            coverage_status=coverage,
            path=(),
            unresolved_boundaries=relevant_gaps,
            endpoint_alias_equivalent=False,
            expand_assigns=expand_assigns,
            traversed_edge_count=traversed_edges,
            visited_state_count=len(visited),
            traversal_limit=traversal_limit,
            output_limit=output_limit,
            traversal_truncated=traversal_truncated,
            output_truncated=False,
        )

    def _try_resolve_path_endpoint(
        self, signal_path: str, *, label: str
    ) -> tuple[SignalSelection | None, CoverageGap | None]:
        if label not in {"from", "to"}:
            raise ValueError("path endpoint label must be from or to")
        try:
            return self.resolve_signal(signal_path), None
        except (KeyError, ValueError):
            return None, CoverageGap(
                code=f"path_{label}_endpoint_unresolved",
                message=f"path {label} endpoint is absent from the bounded IR",
                impact=CoverageStatus.INCONCLUSIVE,
                scopes=(signal_path,),
            )

    def resolve_signal(
        self,
        signal_path: str,
        *,
        unprojected_instance_candidates: Iterable[str] = (),
    ) -> SignalSelection:
        match = _TRAILING_SELECT_RE.fullmatch(signal_path.strip())
        if not match:
            raise SignalPathInvalid(
                signal_path,
                f"invalid signal path {signal_path!r}",
            )
        base = match.group("base")
        instance_path = _longest_instance_prefix(base, self._instances)
        if instance_path is None:
            raise SignalInstanceUnresolved(
                signal_path,
                f"signal path does not resolve to an IR instance: {signal_path}",
            )
        symbol = base[len(instance_path) + 1 :]
        # An elaborated packed-array alias such as req[4] is an element,
        # whereas req.data[4] is a bit select. Exact typed aliases win before
        # interpreting the last bracket as a flat packed selection.
        full_symbol = signal_path.strip()[len(instance_path) + 1:]
        definition = self._definitions[self._instances[instance_path].definition_id]
        if full_symbol != symbol and definition.direct_signal_range(full_symbol) is not None:
            return SignalSelection.bound(instance_path, full_symbol, definition.direct_signal_range(full_symbol))
        exact_member = definition.packed_member(full_symbol)
        if exact_member is not None:
            return SignalSelection(instance_path=instance_path,
                                   symbol=exact_member.aggregate,
                                   bits=exact_member.aggregate_bits)
        resolved = self._resolve_symbol(instance_path, symbol)
        if resolved is None:
            root, separator, _ = symbol.partition(".")
            candidate_path = f"{instance_path}.{root}"
            candidates = frozenset(
                str(path) for path in unprojected_instance_candidates
            )
            if (
                separator
                and candidate_path in candidates
                and not self._symbol_root_declared(instance_path, root)
            ):
                raise SignalInstanceNotInProjectedScope(
                    signal_path,
                    "intermediate instance scope is absent from the bounded IR: "
                    f"{signal_path}",
                )
            raise SignalNotDeclared(
                signal_path,
                f"signal is not declared in the IR: {signal_path}",
            )
        if match.group("left") is None:
            requested_bits = resolved.declared_bits
        else:
            left = int(match.group("left"))
            right = int(match.group("right") or left)
            step = -1 if left > right else 1
            requested_bits = tuple(range(left, right + step, step))
            undeclared = set(requested_bits) - set(resolved.declared_bits)
            if undeclared:
                raise SignalSelectionOutOfRange(
                    signal_path,
                    f"selection {signal_path} contains undeclared bits {sorted(undeclared)}",
                )
        bit_map = dict(zip(resolved.declared_bits, resolved.canonical_bits))
        return SignalSelection(
            instance_path=instance_path,
            symbol=resolved.symbol,
            bits=tuple(bit_map[bit] for bit in requested_bits),
        )

    def _symbol_root_declared(self, instance_path: str, root: str) -> bool:
        instance = self._instances[instance_path]
        definition = self._definitions[instance.definition_id]
        return definition.direct_signal_range(root) is not None

    def _build_indexes(self) -> None:
        for binding in self.ir.bindings:
            for mapping in binding.mappings:
                if mapping.source_kind is BindingSourceKind.CONSTANT:
                    if binding.direction in {
                        PortDirection.INPUT,
                        PortDirection.INOUT,
                    }:
                        self._constant_incoming[_endpoint_key(mapping.target)].append(
                            _TerminalBindingSegment(mapping=mapping, binding=binding)
                        )
                    continue
                if mapping.source_kind is BindingSourceKind.UNRESOLVED:
                    if binding.direction in {
                        PortDirection.INPUT,
                        PortDirection.INOUT,
                    }:
                        self._unresolved_incoming[_endpoint_key(mapping.target)].append(
                            _TerminalBindingSegment(mapping=mapping, binding=binding)
                        )
                    continue
                for segment in self._oriented_segments(binding, mapping):
                    self._incoming[_endpoint_key(segment.target)].append(segment)
                    self._outgoing[_endpoint_key(segment.source)].append(segment)
                    self._path_outgoing[_endpoint_key(segment.source)].append(
                        _PathEdge(
                            edge_id=segment.binding.binding_id,
                            edge_kind=segment.binding.edge_kind,
                            source=segment.source,
                            target=segment.target,
                            evidence=segment.binding.evidence,
                            exact_bit_mapping=True,
                            binding_style=segment.binding.style,
                        )
                    )
        for instance in self.ir.instances:
            definition = self._definitions[instance.definition_id]
            for assignment in definition.assignments:
                self._writes[(instance.path, assignment.target.symbol)].append(
                    assignment
                )
                for dependency in assignment.dependencies:
                    self._reads[(instance.path, dependency.source.symbol)].append(
                        (assignment, dependency)
                    )
                    source = dependency.source.bind(instance.path)
                    target = dependency.target.bind(instance.path)
                    if assignment.boundary is BoundaryKind.SEQUENTIAL:
                        self._path_exclusions[_endpoint_key(source)].append(
                            (
                                source,
                                CoverageGap(
                                    code="sequential_boundary",
                                    message=(
                                        "path traversal does not cross sequential state"
                                    ),
                                    impact=CoverageStatus.INCONCLUSIVE,
                                    scopes=(source.path(), target.path()),
                                    location=assignment.evidence.location,
                                ),
                            )
                        )
                        continue
                    if dependency.role is DependencyRole.CONTROL:
                        self._path_exclusions[_endpoint_key(source)].append(
                            (
                                source,
                                CoverageGap(
                                    code="control_dependency_excluded",
                                    message=(
                                        "path traversal excludes control-only dependencies"
                                    ),
                                    impact=CoverageStatus.INCONCLUSIVE,
                                    scopes=(source.path(), target.path()),
                                    location=assignment.evidence.location,
                                ),
                            )
                        )
                        continue
                    self._path_outgoing[_endpoint_key(source)].append(
                        _PathEdge(
                            edge_id=assignment.assignment_id,
                            edge_kind=assignment.kind,
                            source=source,
                            target=target,
                            evidence=assignment.evidence,
                            exact_bit_mapping=dependency.exact_bit_mapping,
                            dependency_role=dependency.role.value,
                            boundary=assignment.boundary,
                            procedure_kind=assignment.procedure_kind,
                        )
                    )
        for segments in self._incoming.values():
            segments.sort(key=_flow_segment_sort_key)
        for segments in self._outgoing.values():
            segments.sort(key=_flow_segment_sort_key)
        for terminals in self._constant_incoming.values():
            terminals.sort(key=_terminal_segment_sort_key)
        for terminals in self._unresolved_incoming.values():
            terminals.sort(key=_terminal_segment_sort_key)
        for assignments in self._writes.values():
            assignments.sort(key=_assignment_sort_key)
        for dependencies in self._reads.values():
            dependencies.sort(key=_read_dependency_sort_key)
        for edges in self._path_outgoing.values():
            edges.sort(key=_path_edge_sort_key)

    @staticmethod
    def _oriented_segments(
        binding: PortBinding,
        mapping: BitMapping,
    ) -> Iterable[_FlowSegment]:
        actual = mapping.source
        formal = mapping.target
        if actual is None:
            raise ValueError("signal binding mapping is missing its source")
        if binding.direction is PortDirection.INPUT:
            yield _FlowSegment(source=actual, target=formal, binding=binding)
        elif binding.direction is PortDirection.OUTPUT:
            yield _FlowSegment(source=formal, target=actual, binding=binding)
        elif binding.direction is PortDirection.INOUT:
            yield _FlowSegment(source=actual, target=formal, binding=binding)
            yield _FlowSegment(source=formal, target=actual, binding=binding)
        elif binding.style in {BindingStyle.INTERFACE, BindingStyle.MODPORT}:
            raise ValueError(
                f"interface binding {binding.binding_id} must use member input/output/inout direction"
            )
        else:
            raise ValueError(f"unsupported binding direction {binding.direction}")

    def _resolve_symbol(
        self, instance_path: str, symbol: str
    ) -> _ResolvedSymbol | None:
        instance = self._instances[instance_path]
        definition = self._definitions[instance.definition_id]
        direct = definition.direct_signal_range(symbol)
        if direct is not None:
            return _ResolvedSymbol(symbol, direct.indices, direct.indices)
        packed_member = definition.packed_member(symbol)
        if packed_member is not None:
            return _ResolvedSymbol(
                packed_member.aggregate,
                packed_member.packed_range.indices,
                packed_member.aggregate_bits,
            )
        if "." not in symbol:
            return None
        port_name, member_name = symbol.split(".", 1)
        port = definition.port(port_name)
        if port is None or not port.interface_definition:
            return None
        interface_definition = self._definition_by_name(port.interface_definition)
        member_range = interface_definition.direct_signal_range(member_name)
        if member_range is None:
            return None
        return _ResolvedSymbol(symbol, member_range.indices, member_range.indices)

    def _definition_by_name(self, name: str) -> DefinitionTemplate:
        exact = self._definitions.get(name)
        if exact is not None:
            return exact
        matches = [item for item in self.ir.definitions if item.name == name]
        if len(matches) != 1:
            raise KeyError(f"interface definition {name!r} is not uniquely available")
        return matches[0]

    def _driver_match(
        self,
        assignment: AssignmentFact,
        instance_path: str,
        selected_target: SignalSelection,
        covered_signal: SignalSelection,
        traversal: tuple[TraversalHop, ...],
    ) -> QueryMatch:
        dependencies = tuple(
            _bound_dependency(dependency, instance_path)
            for dependency in assignment.dependencies
            if _overlaps(dependency.target.bits, selected_target.bits)
        )
        return QueryMatch(
            instance_path=instance_path,
            fact_id=assignment.assignment_id,
            structural_driver_id=assignment.structural_driver_id,
            selected_target=selected_target,
            kind=assignment.kind,
            target=assignment.target.bind(instance_path),
            covered_signal=covered_signal,
            source=None,
            dependencies=dependencies,
            dependency_role=None,
            boundary=assignment.boundary,
            procedure_kind=assignment.procedure_kind,
            guard=assignment.guard,
            generate_scope=assignment.generate_scope,
            evidence=assignment.evidence,
            traversal=traversal,
            confidence=_base_confidence(assignment.evidence, traversal),
        )

    def _constant_driver_match(
        self,
        terminal: _TerminalBindingSegment,
        *,
        selected_target: SignalSelection,
        covered_signal: SignalSelection,
        traversal: tuple[TraversalHop, ...],
    ) -> QueryMatch:
        mapping = terminal.mapping
        bit_values = dict(zip(mapping.target.bits, mapping.constant_bits))
        constant_bits = tuple(bit_values[bit] for bit in selected_target.bits)
        return QueryMatch(
            instance_path=selected_target.instance_path or "",
            fact_id=(
                f"{terminal.binding.binding_id}:constant:"
                + ",".join(str(bit) for bit in selected_target.bits)
            ),
            kind=EdgeKind.CONSTANT_DRIVER,
            target=selected_target,
            covered_signal=covered_signal,
            source=None,
            dependencies=(),
            dependency_role=None,
            boundary=BoundaryKind.COMBINATIONAL,
            procedure_kind=None,
            guard=None,
            generate_scope=None,
            evidence=terminal.binding.evidence,
            traversal=traversal,
            confidence=_base_confidence(terminal.binding.evidence, traversal),
            constant_bits=constant_bits,
        )

    def _load_match(
        self,
        assignment: AssignmentFact,
        dependency: DependencyFact,
        instance_path: str,
        selected_source: SignalSelection,
        covered_signal: SignalSelection,
        traversal: tuple[TraversalHop, ...],
    ) -> QueryMatch:
        bound = _bound_dependency(dependency, instance_path)
        selected_source_bits = set(selected_source.bits)
        source_bits = tuple(
            bit for bit in bound.source.bits if bit in selected_source_bits
        )
        source = SignalSelection(
            instance_path=instance_path,
            symbol=bound.source.symbol,
            bits=source_bits,
        )
        return QueryMatch(
            instance_path=instance_path,
            fact_id=assignment.assignment_id,
            kind=assignment.kind,
            target=assignment.target.bind(instance_path),
            covered_signal=covered_signal,
            source=source,
            dependencies=(bound,),
            dependency_role=dependency.role.value,
            boundary=assignment.boundary,
            procedure_kind=assignment.procedure_kind,
            guard=assignment.guard,
            generate_scope=assignment.generate_scope,
            evidence=assignment.evidence,
            traversal=traversal,
            confidence=_base_confidence(assignment.evidence, traversal),
        )

    def _finish_result(
        self,
        *,
        operation: str,
        signal: SignalSelection,
        matches: list[QueryMatch],
        touched_paths: set[str],
        traversed: int,
        depth_limited: bool,
        max_depth: int,
        frontiers: list[QueryFrontier],
        query_gaps: Iterable[CoverageGap],
        budget: _QueryWorkBudget,
        visited_state_count: int,
        structural_matches: list[QueryMatch] | None = None,
        bit_paths: list[tuple[SignalSelection, SignalSelection]] | None = None,
        depth_limited_bits: set[int] | None = None,
        evidence_truncated_bits: set[int] | None = None,
    ) -> ConnectivityQueryResult:
        coverage_gaps = (
            tuple(gap for gap in self.ir.coverage.gaps if
                  any(_gap_affects_selection(gap, current) for current, _ in bit_paths))
            if bit_paths is not None else _relevant_gaps(self.ir.coverage.gaps, touched_paths)
        )
        gaps_by_key = {
            _gap_key(gap): gap
            for gap in (
                *coverage_gaps,
                *query_gaps,
            )
        }
        if depth_limited:
            gap = CoverageGap(
                code="query_depth_limit",
                message=f"query traversal reached max_depth={max_depth}",
                impact=CoverageStatus.INCONCLUSIVE,
                scopes=(signal.path(),),
            )
            gaps_by_key[_gap_key(gap)] = gap
        truncation_gaps = (
            (
                budget.state_truncated,
                "query_state_limit",
                "query traversal reached the internal state limit",
            ),
            (
                budget.edge_truncated,
                "query_edge_limit",
                "query traversal reached the internal inspected-edge limit",
            ),
            (
                budget.match_truncated,
                "query_match_limit",
                "query result exceeds the internal match output limit",
            ),
            (
                budget.frontier_truncated,
                "query_frontier_limit",
                "query result exceeds the internal expansion-frontier limit",
            ),
            (budget.assignment_truncated, "query_assignment_limit",
             "query reached the assignment inspection work limit"),
            (budget.evidence_truncated, "query_evidence_limit",
             "statement evidence retention limit reached; structural inspection continued"),
        )
        for active, code, message in truncation_gaps:
            if not active:
                continue
            gap = CoverageGap(
                code=code,
                message=message,
                impact=CoverageStatus.INCONCLUSIVE,
                scopes=(signal.path(),),
            )
            gaps_by_key[_gap_key(gap)] = gap
        deduped = _dedupe_matches(matches)
        drivers_by_bit: dict[int, set[tuple[str, str]]] = defaultdict(set)
        constant_bit_set: set[int] = set()
        structural = _dedupe_matches(structural_matches) if structural_matches is not None else deduped
        resolved_bit_set: set[int] = set()
        for match in structural:
            driver_key = _structural_driver_key(match)
            resolved_bit_set.update(match.covered_signal.bits)
            if driver_key is None and operation == "driver":
                gap = CoverageGap(code="driver_identity_unavailable",
                    message="statement evidence has no known structural writer identity",
                    impact=CoverageStatus.PARTIAL,
                    scopes=(match.covered_signal.path(include_bits=True),))
                gaps_by_key[_gap_key(gap)] = gap
            for bit in match.covered_signal.bits:
                if driver_key is not None:
                    drivers_by_bit[bit].add(driver_key)
                if match.kind is EdgeKind.CONSTANT_DRIVER:
                    constant_bit_set.add(bit)
        unresolved_bits = tuple(
            bit for bit in signal.bits if bit not in resolved_bit_set
        )
        bit_resolutions = ()
        if operation == "driver":
            reasons: dict[int, set[str]] = {bit: set() for bit in signal.bits}
            # This is query evidence, computed before rendering. A missing bit
            # inherits only gaps on the inspected paths that map to that bit.
            for current, target in bit_paths or [(signal, signal)]:
                check_cancelled()
                for gap in gaps_by_key.values():
                    if gap.code in {"query_evidence_limit", "query_depth_limit"}:
                        continue
                    for local_bit, query_bit in zip(current.bits, target.bits):
                        selected = SignalSelection(current.symbol, (local_bit,), current.instance_path)
                        if _gap_affects_selection(gap, selected):
                            reasons[query_bit].add(gap.code)
            # Query-local gaps use requested bit coordinates, including paths
            # whose traversal was prevented by a work budget.
            for bit in signal.bits:
                check_cancelled()
                selected = SignalSelection(signal.symbol, (bit,), signal.instance_path)
                for gap in gaps_by_key.values():
                    if gap.code not in {"query_evidence_limit", "query_depth_limit"} and _gap_affects_selection(gap, selected):
                        reasons[bit].add(gap.code)
                if _query_coverage(self.ir.coverage, ()) is not CoverageStatus.COMPLETE:
                    # Missing files or unscoped global incompleteness cannot
                    # turn into a negative merely because no local row exists.
                    if not reasons[bit]:
                        reasons[bit].add("projection_coverage_incomplete")
                if bit in (depth_limited_bits or ()):
                    reasons[bit].add("query_depth_limit")
            resolutions = []
            for bit in signal.bits:
                complete = not reasons[bit]
                if bit in (evidence_truncated_bits or ()):
                    reasons[bit].add("query_evidence_limit")
                resolutions.append(QueryBitResolution(
                    bit=bit,
                    resolution=("found" if bit in resolved_bit_set else
                                "proved_no_driver" if complete else "unknown"),
                    reason_codes=tuple(sorted(reasons[bit])),
                    driver_set_complete=complete,
                ))
            bit_resolutions = tuple(resolutions)
        if operation == "driver" and deduped and unresolved_bits:
            base_gaps = tuple(gaps_by_key.values())
            base_coverage = _query_coverage(self.ir.coverage, base_gaps)
            gap = CoverageGap(
                code=(
                    "driver_bits_unconnected"
                    if base_coverage is CoverageStatus.COMPLETE
                    else "driver_bits_unresolved"
                ),
                message=(
                    "only a subset of the requested signal bits has proved driver "
                    "provenance"
                ),
                impact=(
                    CoverageStatus.PARTIAL
                    if base_coverage is CoverageStatus.COMPLETE
                    else CoverageStatus.INCONCLUSIVE
                ),
                scopes=(signal.path(include_bits=True),),
            )
            gaps_by_key[_gap_key(gap)] = gap
        gaps = tuple(gaps_by_key[key] for key in sorted(gaps_by_key))
        coverage = _query_coverage(self.ir.coverage, gaps)
        if deduped:
            status = QueryStatus.FOUND
            if coverage is not CoverageStatus.COMPLETE:
                deduped = tuple(
                    _with_confidence(match, QueryConfidence.PARTIAL)
                    for match in deduped
                )
        elif coverage is CoverageStatus.COMPLETE:
            status = QueryStatus.NOT_CONNECTED
        else:
            status = QueryStatus.INCONCLUSIVE
        return ConnectivityQueryResult(
            operation=operation,
            signal=signal,
            status=status,
            coverage_status=coverage,
            matches=deduped,
            unresolved_boundaries=gaps,
            traversed_binding_edges=traversed,
            max_depth=max_depth,
            resolved_bits=tuple(bit for bit in signal.bits if bit in resolved_bit_set),
            unresolved_bits=unresolved_bits,
            constant_bits=tuple(bit for bit in signal.bits if bit in constant_bit_set),
            multi_driver_bits=tuple(
                bit for bit in signal.bits if len(drivers_by_bit.get(bit, ())) > 1
            ),
            frontiers=_dedupe_frontiers(frontiers),
            visited_state_count=visited_state_count,
            inspected_edge_count=budget.inspected_edge_count,
            state_limit=budget.state_limit,
            edge_limit=budget.edge_limit,
            match_limit=budget.match_limit,
            frontier_limit=budget.frontier_limit,
            state_truncated=budget.state_truncated,
            edge_truncated=budget.edge_truncated,
            match_truncated=budget.match_truncated,
            frontier_truncated=budget.frontier_truncated,
            structural_matches=structural if operation == "driver" else (),
            structural_driver_count=len({key for m in structural if (key := _structural_driver_key(m)) is not None}),
            inspected_assignment_count=budget.inspected_assignment_count,
            assignment_limit=budget.assignment_limit,
            evidence_limit=budget.evidence_limit,
            assignment_truncated=budget.assignment_truncated,
            evidence_truncated=budget.evidence_truncated,
            bit_resolutions=bit_resolutions,
        )


def _endpoint_key(selection: SignalSelection) -> tuple[str, str]:
    if selection.instance_path is None:
        raise ValueError("query endpoint must be hierarchy-bound")
    return selection.instance_path, selection.symbol


def _longest_instance_prefix(
    signal_base: str,
    instance_paths: Container[str],
) -> str | None:
    """Resolve the longest dotted instance prefix without scanning the design."""

    boundary = signal_base.rfind(".")
    while boundary > 0:
        candidate = signal_base[:boundary]
        if boundary < len(signal_base) - 1 and candidate in instance_paths:
            return candidate
        boundary = signal_base.rfind(".", 0, boundary)
    return None


def _positive_query_limit(value: int, label: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError(f"{label} must be a positive integer")
    return value


def _state_key(selection: SignalSelection) -> _PathStateKey:
    instance, symbol = _endpoint_key(selection)
    return instance, symbol, selection.bits


def _same_path_endpoint(left: SignalSelection, right: SignalSelection) -> bool:
    return _endpoint_key(left) == _endpoint_key(right) and _overlaps(
        left.bits, right.bits
    )


def _overlaps(left: tuple[int, ...], right: tuple[int, ...]) -> bool:
    return not set(left).isdisjoint(right)


def _selection_at_positions(
    selection: SignalSelection,
    positions: Iterable[int],
) -> SignalSelection:
    indexes = tuple(positions)
    return SignalSelection(
        instance_path=selection.instance_path,
        symbol=selection.symbol,
        bits=tuple(selection.bits[index] for index in indexes),
    )


def _aligned_overlap(
    selected: SignalSelection,
    aligned: SignalSelection,
    overlap_bits: tuple[int, ...],
) -> tuple[SignalSelection, SignalSelection, tuple[int, ...]]:
    if selected.width != aligned.width:
        raise ValueError("aligned selections must have equal widths")
    overlap = set(overlap_bits)
    positions = tuple(
        index for index, bit in enumerate(selected.bits) if bit in overlap
    )
    if not positions:
        raise ValueError("aligned selections do not overlap requested bits")
    return (
        _selection_at_positions(selected, positions),
        _selection_at_positions(aligned, positions),
        positions,
    )


def _map_selection(
    *,
    selected: SignalSelection,
    mapped_from: SignalSelection,
    mapped_to: SignalSelection,
) -> SignalSelection:
    bit_map = dict(zip(mapped_from.bits, mapped_to.bits))
    selected_bits = tuple(bit for bit in selected.bits if bit in bit_map)
    if not selected_bits:
        raise ValueError("selected bits do not overlap mapping")
    return SignalSelection(
        instance_path=mapped_to.instance_path,
        symbol=mapped_to.symbol,
        bits=tuple(bit_map[bit] for bit in selected_bits),
    )


def _dedupe_frontiers(frontiers: Iterable[QueryFrontier]) -> tuple[QueryFrontier, ...]:
    by_key = {
        (*_state_key(frontier.signal), frontier.query_target.bits): frontier
        for frontier in frontiers
    }
    return tuple(by_key[key] for key in sorted(by_key))


def _follow_path_edge(
    selected: SignalSelection,
    edge: _PathEdge,
) -> SignalSelection:
    if edge.exact_bit_mapping:
        return _map_selection(
            selected=selected,
            mapped_from=edge.source,
            mapped_to=edge.target,
        )
    return edge.target


def _public_path_edge(
    edge: _PathEdge,
    source: SignalSelection,
    target: SignalSelection,
) -> PathTraversalEdge:
    return PathTraversalEdge(
        edge_id=edge.edge_id,
        edge_kind=edge.edge_kind,
        source=source,
        target=target,
        evidence=edge.evidence,
        exact_bit_mapping=edge.exact_bit_mapping,
        binding_style=edge.binding_style,
        dependency_role=edge.dependency_role,
        boundary=edge.boundary,
        procedure_kind=edge.procedure_kind,
    )


def _reconstruct_path(
    *,
    from_state: _PathStateKey,
    to_state: _PathStateKey,
    predecessors: Mapping[
        _PathStateKey,
        tuple[_PathStateKey, PathTraversalEdge],
    ],
) -> tuple[PathTraversalEdge, ...]:
    """Rebuild one BFS path without retaining full prefixes in the queue."""

    reversed_path: list[PathTraversalEdge] = []
    state = to_state
    while state != from_state:
        check_cancelled()
        state, hop = predecessors[state]
        reversed_path.append(hop)
    reversed_path.reverse()
    return tuple(reversed_path)


def _path_edge_sort_key(edge: _PathEdge) -> tuple[Any, ...]:
    return (
        edge.target.instance_path or "",
        edge.target.symbol,
        edge.target.bits,
        edge.edge_kind.value,
        edge.edge_id,
        edge.source.bits,
        edge.evidence.location.file,
        edge.evidence.location.line,
    )


def _flow_segment_sort_key(segment: _FlowSegment) -> tuple[Any, ...]:
    return (
        segment.binding.binding_id,
        segment.source.instance_path or "",
        segment.source.symbol,
        segment.source.bits,
        segment.target.instance_path or "",
        segment.target.symbol,
        segment.target.bits,
    )


def _terminal_segment_sort_key(
    terminal: _TerminalBindingSegment,
) -> tuple[Any, ...]:
    mapping = terminal.mapping
    return (
        terminal.binding.binding_id,
        mapping.target.instance_path or "",
        mapping.target.symbol,
        mapping.target.bits,
        mapping.source_kind.value,
        mapping.constant_bits,
        mapping.unresolved_reason or "",
    )


def _assignment_sort_key(assignment: AssignmentFact) -> tuple[Any, ...]:
    return (assignment.assignment_id,)


def _read_dependency_sort_key(
    item: tuple[AssignmentFact, DependencyFact],
) -> tuple[Any, ...]:
    assignment, dependency = item
    return (
        *_assignment_sort_key(assignment),
        dependency.role.value,
        dependency.source.symbol,
        dependency.source.bits,
        dependency.target.symbol,
        dependency.target.bits,
    )


def _gap_key(gap: CoverageGap) -> tuple[str, str, int, str]:
    location = gap.location
    return (
        gap.code,
        location.file if location is not None else "",
        location.line if location is not None else 0,
        "\x1f".join(gap.scopes),
    )


def _merge_path_gaps(
    coverage: CoverageReport,
    touched_paths: set[str],
    query_gaps: Iterable[CoverageGap],
) -> tuple[CoverageGap, ...]:
    by_key = {
        _gap_key(gap): gap for gap in _relevant_gaps(coverage.gaps, touched_paths)
    }
    for gap in query_gaps:
        by_key[_gap_key(gap)] = gap
    return tuple(by_key[key] for key in sorted(by_key))


def _path_evidence_gaps(
    path: tuple[PathTraversalEdge, ...],
) -> tuple[CoverageGap, ...]:
    gaps: list[CoverageGap] = []
    for edge in path:
        if edge.evidence.resolution is ResolutionKind.UNRESOLVED:
            gaps.append(
                CoverageGap(
                    code="path_edge_evidence_unresolved",
                    message="path edge source evidence is unresolved",
                    impact=CoverageStatus.INCONCLUSIVE,
                    scopes=(edge.source.path(), edge.target.path()),
                    location=edge.evidence.location,
                )
            )
        if not edge.exact_bit_mapping:
            gaps.append(
                CoverageGap(
                    code="path_bit_mapping_inexact",
                    message=(
                        "structural dependency is known but its exact bit mapping "
                        "is not available"
                    ),
                    impact=CoverageStatus.PARTIAL,
                    scopes=(edge.source.path(), edge.target.path()),
                    location=edge.evidence.location,
                )
            )
    return tuple(gaps)


def _hop(
    segment: _FlowSegment,
    *,
    source: SignalSelection | None = None,
    target: SignalSelection | None = None,
) -> TraversalHop:
    return TraversalHop(
        edge_kind=segment.binding.edge_kind,
        source=source or segment.source,
        target=target or segment.target,
        binding_id=segment.binding.binding_id,
        binding_style=segment.binding.style,
        evidence=segment.binding.evidence,
    )


def _bound_dependency(
    dependency: DependencyFact,
    instance_path: str,
) -> QueryDependency:
    return QueryDependency(
        source=dependency.source.bind(instance_path),
        target=dependency.target.bind(instance_path),
        role=dependency.role.value,
        exact_bit_mapping=dependency.exact_bit_mapping,
        guard=dependency.guard,
    )


def _base_confidence(
    evidence: SourceEvidence,
    traversal: tuple[TraversalHop, ...],
) -> QueryConfidence:
    resolutions = [evidence.resolution, *(hop.evidence.resolution for hop in traversal)]
    if ResolutionKind.UNRESOLVED in resolutions:
        return QueryConfidence.PARTIAL
    if ResolutionKind.CONDITIONAL in resolutions:
        return QueryConfidence.CONDITIONAL
    return QueryConfidence.EXACT_SOURCE


def _relevant_gaps(
    gaps: tuple[CoverageGap, ...],
    touched_paths: set[str],
) -> tuple[CoverageGap, ...]:
    return tuple(
        gap for gap in gaps if any(gap.affects(path) for path in touched_paths)
    )


def _gap_affects_selection(gap: CoverageGap, selected: SignalSelection) -> bool:
    if gap.affects(selected.path()):
        return True
    for scope in gap.scopes:
        prefix = selected.path() + "["
        if scope.startswith(prefix) and scope.endswith("]"):
            indices = scope[len(prefix):-1].split(",")
            if len(indices) > 1:
                if all(re.fullmatch(r"-?\d+", item) for item in indices):
                    if set(map(int, indices)).intersection(selected.bits):
                        return True
                    continue
                return True  # an unmodeled selection cannot exclude a writer
        match = _TRAILING_SELECT_RE.fullmatch(scope)
        if not match or match.group("base") != selected.path() or match.group("left") is None:
            continue
        left = int(match.group("left"))
        right = int(match.group("right") or left)
        if any(min(left, right) <= bit <= max(left, right) for bit in selected.bits):
            return True
    return False


def _query_coverage(
    report: CoverageReport,
    gaps: tuple[CoverageGap, ...],
) -> CoverageStatus:
    if any(gap.impact is CoverageStatus.INCONCLUSIVE for gap in gaps):
        return CoverageStatus.INCONCLUSIVE
    if gaps:
        return CoverageStatus.PARTIAL
    if report.status is CoverageStatus.COMPLETE:
        return CoverageStatus.COMPLETE
    # A globally partial projection can still establish a complete result for
    # a cone that is disjoint from every explicitly scoped gap.  Missing files
    # or a gap without a scope remain global and therefore never take this path.
    if (
        report.status is CoverageStatus.PARTIAL
        and report.files_projected == report.files_total
        and report.gaps
        and all(gap.scopes and "*" not in gap.scopes for gap in report.gaps)
    ):
        return CoverageStatus.COMPLETE
    if report.status is CoverageStatus.INCONCLUSIVE:
        return CoverageStatus.INCONCLUSIVE
    if report.status is CoverageStatus.PARTIAL:
        return CoverageStatus.PARTIAL
    return CoverageStatus.COMPLETE


def _structural_driver_key(match: QueryMatch) -> tuple[str, str] | None:
    if match.structural_driver_id:
        return match.instance_path, match.structural_driver_id
    # Continuous assignments and constant bindings are independent sources by
    # construction. A missing procedural identity cannot prove independence.
    if match.kind in {EdgeKind.CONTINUOUS_ASSIGN, EdgeKind.CONSTANT_DRIVER}:
        return match.instance_path, match.fact_id
    return None


def _query_match_key(match: QueryMatch) -> tuple[Any, ...]:
    return (
        match.instance_path,
        match.fact_id,
        match.target.symbol,
        match.target.bits,
        match.covered_signal.bits,
        match.dependency_role,
        match.source if match.logical_depth else None,
        match.selected_target if match.logical_depth else None,
        match.exact_load_bits if match.logical_depth else None,
    )


def _dedupe_matches(matches: list[QueryMatch]) -> tuple[QueryMatch, ...]:
    by_key: dict[tuple[Any, ...], QueryMatch] = {}
    for match in matches:
        key = _query_match_key(match)
        current = by_key.get(key)
        if current is None or len(match.traversal) < len(current.traversal):
            by_key[key] = match
    return tuple(
        sorted(
            by_key.values(),
            key=lambda item: (
                item.logical_depth,
                item.instance_path,
                item.evidence.location.file,
                item.evidence.location.line,
                item.fact_id,
                item.dependency_role or "",
            ),
        )
    )


def _with_confidence(match: QueryMatch, confidence: QueryConfidence) -> QueryMatch:
    return QueryMatch(
        instance_path=match.instance_path,
        fact_id=match.fact_id,
        kind=match.kind,
        target=match.target,
        covered_signal=match.covered_signal,
        source=match.source,
        dependencies=match.dependencies,
        dependency_role=match.dependency_role,
        boundary=match.boundary,
        procedure_kind=match.procedure_kind,
        guard=match.guard,
        generate_scope=match.generate_scope,
        evidence=match.evidence,
        traversal=match.traversal,
        confidence=confidence,
        constant_bits=match.constant_bits,
        positive_fact_confidence=(match.positive_fact_confidence or match.confidence),
        structural_driver_id=match.structural_driver_id,
        selected_target=match.selected_target,
        logical_depth=match.logical_depth, exact_load_bits=match.exact_load_bits,
    )


def _enum_values(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, SourceLocation):
        return _enum_values(asdict(value))
    if isinstance(value, dict):
        return {key: _enum_values(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_enum_values(item) for item in value]
    return value
