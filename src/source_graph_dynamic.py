"""Single-step dynamic projection over one prepared Source Graph artifact."""

from dataclasses import asdict, replace

from .cancellation import check_cancelled
from .connectivity_ir import CoverageStatus, EdgeKind
from .dynamic_evidence import DYNAMIC_VERSION, Expr, TRUE, expression_gaps


def query_step(backend, signal):
    from .source_graph_backend import (
        _query_claim_semantics,
        _driver_traversal_receipt,
        _query_receipt,
    )

    entry = backend._entry
    engine = entry.query_engine
    query = engine.query_driver(
        signal,
        max_depth=16,
        unprojected_instance_candidates=backend._unprojected_instance_candidates,
        **({'state_limit': backend.query_budget.states, 'edge_limit': backend.query_budget.edges,
            'assignment_limit': backend.query_budget.assignments, 'match_limit': backend.query_budget.matches,
            'frontier_limit': backend.query_budget.frontiers, 'evidence_limit': backend.query_budget.evidence}
           if getattr(backend, "query_budget", None) is not None else {}),
    )
    claims = _query_claim_semantics(query)
    target_definition = engine.definition_index[engine.instance_index[query.signal.instance_path].definition_id]
    target_range = target_definition.direct_signal_range(query.signal.symbol)
    result = dict(
        version=DYNAMIC_VERSION,
        backend="source_graph",
        signal=signal,
        width=query.signal.width,
        bits=list(query.signal.bits),
        state=asdict(Expr("signal", query.signal.width, signal=query.signal.path(),
                         bits=query.signal.bits, declared_bits=target_range.indices if target_range else (),
                         array_indices=next((indices for sig in target_definition.signals
                                             if (indices := sig.element_indices(query.signal.symbol))), ())
                                       if query.signal.symbol.endswith("]") else ())),
        boundary="combinational",
        complete=query.coverage_status is CoverageStatus.COMPLETE
        and not query.truncated,
        branches=[],
        clock=None,
        gaps=[],
        claim_semantics=claims,
        traversal=_driver_traversal_receipt(query, claim_semantics=claims),
        _source_graph_query_receipt=_query_receipt(query, claim_semantics=claims),
    )
    if not query.matches:
        definition = engine.definition_index[
            engine.instance_index[query.signal.instance_path].definition_id
        ]
        port = definition.port(query.signal.symbol)
        if (
            port
            and port.direction.value == "input"
            and query.signal.instance_path in entry.ir.top_instances
        ):
            result["boundary"] = "input"
            if not result["complete"]:
                result["gaps"].append("driver_set_incomplete")
            return result
        # A port-only walk can end at a different declared signal without an
        # assignment match. Keep the positive binding path as one alias step.
        if len(query.frontiers) == 1:
            endpoint = query.frontiers[0]
            if endpoint.signal != query.signal and set(
                endpoint.query_target.bits
            ) == set(query.signal.bits):
                budget = getattr(backend, 'query_budget', None)
                limits = {}
                if budget is not None:
                    edges = min(budget.edges-query.inspected_edge_count,
                                budget.states-query.visited_state_count-1, 4096)
                    evidence = min(budget.evidence-len(query.matches), 256)
                    if edges <= 0 or evidence <= 0:
                        result['_source_graph_query_receipt']['query_truncated'] = True
                        result.update(boundary='unsupported', complete=False,
                                      gaps=['source_query_budget_exceeded'])
                        return result
                    limits = {'traversal_limit': edges, 'output_limit': evidence}
                path = engine.query_path(
                    endpoint.signal.path(include_bits=True), signal, **limits)
                if budget is not None:
                    receipt = result['_source_graph_query_receipt']
                    receipt['inspected_edge_count'] += path.traversed_edge_count
                    receipt['visited_state_count'] += path.visited_state_count
                    receipt['retained_evidence_count'] += len(path.path)
                    receipt['query_truncated'] = receipt['query_truncated'] or path.traversal_truncated or path.output_truncated

                allowed = {
                    EdgeKind.PORT_BIND_INPUT,
                    EdgeKind.PORT_BIND_OUTPUT,
                    EdgeKind.PORT_BIND_INOUT,
                }
                if (
                    path.status.value == "found"
                    and path.path
                    and all(
                        h.edge_kind in allowed and h.exact_bit_mapping
                        for h in path.path
                    )
                ):
                    target_map = dict(
                        zip(endpoint.query_target.bits, endpoint.signal.bits)
                    )
                    source_definition = engine.definition_index[
                        engine.instance_index[
                            endpoint.signal.instance_path
                        ].definition_id
                    ]
                    declared = source_definition.direct_signal_range(
                        endpoint.signal.symbol
                    )
                    expr = Expr(
                        "signal",
                        query.signal.width,
                        signal=endpoint.signal.path(),
                        bits=tuple(target_map[b] for b in query.signal.bits),
                        declared_bits=declared.indices if declared else (),
                    )
                    result["branches"] = [
                        dict(
                            id="port_alias",
                            order=0,
                            guard=asdict(TRUE),
                            value=asdict(expr),
                            port_hops=[
                                dict(
                                    source=h.source.path(include_bits=True),
                                    target=h.target.path(include_bits=True),
                                    binding_id=h.edge_id,
                                )
                                for h in path.path
                            ],
                        )
                    ]
                    if not result["complete"]:
                        result["gaps"].append("driver_set_incomplete")
                    return result
        result.update(
            complete=False,
            boundary="unsupported",
            gaps=["dynamic_evidence_unavailable"],
        )
        return result
    if query.unresolved_bits or not result["complete"]:
        result["gaps"].append("driver_set_incomplete")
    processes = set()
    clocks = set()
    for match in query.matches:
        check_cancelled()
        source = {
            "file": match.evidence.location.file,
            "line": match.evidence.location.line,
        }
        if match.kind is EdgeKind.CONSTANT_DRIVER and len(query.matches) == 1:
            value = Expr(
                "const", len(match.constant_bits), value="".join(match.constant_bits)
            )
            result["branches"].append(
                dict(
                    id=match.fact_id,
                    guard=asdict(TRUE),
                    value=asdict(value),
                    order=0,
                    source=source,
                )
            )
            result["boundary"] = "constant"
            continue
        definition = engine.definition_index[
            engine.instance_index[match.instance_path].definition_id
        ]
        fact = next(
            (a for a in definition.assignments if a.assignment_id == match.fact_id),
            None,
        )
        if fact is None or fact.dynamic is None:
            result["gaps"].append("dynamic_evidence_unavailable")
            continue
        dynamic = fact.dynamic
        value = dynamic.value
        selected = match.selected_target
        mapped = selected is not None and value.width == fact.target.width
        if mapped:
            from .dynamic_selection import select_expression
            value = select_expression(value, tuple(fact.target.bits.index(b) for b in selected.bits))

        def bind(expr):
            declared = (
                definition.direct_signal_range(expr.signal) if expr.signal else None
            )
            indices = next((indices for sig in definition.signals if
                            (indices := sig.element_indices(expr.signal))), ()) if expr.signal and expr.signal.endswith("]") else ()
            return replace(
                expr, array_indices=indices or expr.array_indices,
                signal=f"{match.instance_path}.{expr.signal}" if expr.signal else None,
                declared_bits=declared.indices if declared else expr.declared_bits,
                args=tuple(bind(a) for a in expr.args),
            )

        processes.add((match.instance_path, fact.structural_driver_id or dynamic.process))
        result["gaps"].extend(dynamic.gaps)
        result["gaps"].extend(
            expression_gaps(dynamic.guard) + expression_gaps(value)
        )
        if (
            (set(match.covered_signal.bits) != set(query.signal.bits)
             and not (len(query.matches) > 1 and fact.kind is EdgeKind.CONTINUOUS_ASSIGN))
            or not mapped
        ):
            result["gaps"].append("dynamic_bit_mapping_unavailable")
        if dynamic.edge:
            result["boundary"] = "sequential"
            clock = bind(dynamic.clock)
            clocks.add((clock.signal, clock.bits, dynamic.edge))
            result["clock"] = {"expression": asdict(clock), "edge": dynamic.edge}
        result["branches"].append(
            dict(
                id=match.fact_id,
                guard=asdict(bind(dynamic.guard)),
                value=asdict(bind(value)),
                order=dynamic.order,
                writer_id=f"{match.instance_path}:{fact.structural_driver_id or dynamic.process}",
                continuous=fact.kind is EdgeKind.CONTINUOUS_ASSIGN,
                covered_bits=list(match.covered_signal.bits) if mapped else [],
                writer_gaps=list(dynamic.gaps),
                **({"case_sources": [dict(role=role, file=file, line=line, column=column)
                                     for role, file, line, column in dynamic.case_sources]}
                   if dynamic.case_sources else {}),
                nonblocking=dynamic.nonblocking,
                source=source,
                port_hops=[
                    {
                        "source": h.source.path(include_bits=True),
                        "target": h.target.path(include_bits=True),
                        "binding_id": h.binding_id,
                    }
                    for h in match.traversal
                ],
            )
        )
    if len(processes) > 1:
        result["gaps"].append("multiple_driver_candidates")
    if len(clocks) > 1:
        result["gaps"].append("temporal_context_unavailable")
    result["gaps"] = list(dict.fromkeys(result["gaps"]))
    result["complete"] = result["complete"] and not result["gaps"]
    return result
