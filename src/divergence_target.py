"""Relay and independently verify a specific observation, retaining trace history."""

import hashlib
import json

from .divergence_batch_stream import declaration, open_states
from .divergence_compare import file_identity
from .divergence_mapping import Mapping
from .scope_metadata import normalize_scope


def wave_fingerprint(identity):
    # Stat nanoseconds do not round-trip as JSON numbers in every MCP client.
    if identity is None:
        return None
    return hashlib.sha256(
        json.dumps(identity, separators=(",", ":")).encode()
    ).hexdigest()


def trace_actions(result, model, identities, clocks, bindings, columns):
    for hit in result["differences"]:
        groups = hit["groups"]
        reference = next((value for value, runs in groups.items() if 0 in runs), None)
        if reference is None:
            hit["trace_status"] = "reference_unavailable"
            continue
        for value, runs in groups.items():
            if value == reference or len(value) != len(reference):
                continue
            if len(result["next_actions"]) >= 16:
                result["display_truncated"] = True
                return
            b = next((i for i in runs if bindings[i][1] == "ready"), runs[0])
            at = hit["sample_time_fs"]
            target = dict(
                mode=model.comparison.mode,
                value_policy=model.comparison.value_policy,
                sample_time_fs=at,
                phase="after_same_time_group",
                sample_offset_ps=0,
            )
            policy = dict(mode=model.comparison.mode)
            args = dict(
                target=target,
                comparison=policy,
                reference_side="a",
                start_time_ps=result["start_time_ps"],
                end_time_ps=result["end_time_ps"],
            )
            missing, prerequisites = [], []
            for label, run, bits in (("a", 0, reference), ("b", b, value)):
                ctx, status = bindings[run]
                path = hit["paths"][run]
                args["side_" + label] = dict(
                    ctx or {}, wave_path=model.wave_paths[run], signal_path=path
                )
                target[label] = dict(
                    waveform_identity=wave_fingerprint(identities[run]),
                    signal_path=path,
                    width=len(bits),
                    value=bits,
                )
                if clocks:
                    policy["clock_" + label] = target[label]["clock_path"] = clocks[run]
                    policy["edge"] = target["edge"] = model.comparison.edge
                    target["edge_time_fs"] = at
                if status != "ready":
                    missing.append(
                        f"side_{label}.design_handle" if ctx else f"contexts[{run}]"
                    )
                    if ctx and status == "hierarchy_unavailable":
                        prerequisites.append(
                            dict(
                                tool="prepare_design_context",
                                arguments={
                                    k: v
                                    for k, v in ctx.items()
                                    if k
                                    in (
                                        "compile_log",
                                        "supplementary_compile_logs",
                                        "simulator",
                                        "top_hint",
                                    )
                                },
                            )
                        )
            if model.scopes and model.scopes[0] and model.scopes[b]:
                args["scope_pairs"] = [
                    dict(
                        a=normalize_scope(model.scopes[0]),
                        b=normalize_scope(model.scopes[b]),
                    )
                ]
            if model.signal_map:
                args["signal_pairs"] = [
                    dict(a=col[0].path, b=col[b].path)
                    for col in columns.values()
                    if not col[0].reason and not col[b].reason
                ]
            try:
                Mapping(
                    args.get("signal_pairs", []),
                    args.get("scope_pairs", []),
                    hit["paths"][0],
                    hit["paths"][b],
                    False,
                )
            except ValueError:
                missing.append("verified_signal_mapping")
            status = (
                "ready"
                if not missing
                else "needs_prerequisite"
                if prerequisites
                else "needs_context"
            )
            result["next_actions"].append(
                dict(
                    tool="trace_divergence",
                    side="both",
                    arguments=args,
                    status=status,
                    reason="trace_observed_difference",
                    missing_fields=missing,
                    prerequisite_calls=prerequisites,
                    evidence=dict(
                        signal=hit["signal"],
                        runs=[0, b],
                        sample_time_fs=at,
                        context_status=[bindings[0][1], bindings[b][1]],
                    ),
                )
            )


def verify_target(get_parser, sides, target, policy, start, end, budget):
    at = target["sample_time_fs"]
    labels = ("a", "b")
    result = dict(
        mode=target["mode"],
        value_policy=target["value_policy"],
        diverged=False,
        comparison_status="inconclusive",
        earliest_difference_proven=False,
        coverage_gaps=[],
        first_divergence_time_ps=None,
        first_divergence_time_fs=None,
        verified_observations={},
        **{f"wave_path_{s}": sides[s]["wave_path"] for s in labels},
        **{f"signal_{s}": sides[s]["signal_path"] for s in labels},
    )

    def gap(reason, side="both"):
        result["coverage_gaps"].append(
            dict(side=side, reason=reason, sample_time_fs=at)
        )

    clock = target["mode"] == "clock"
    if at < start * 1000 or end >= 0 and at > end * 1000:
        gap("target_outside_history_window")
    if (
        target["mode"] != policy["mode"]
        or policy["sample_offset_ps"] != 0
        or (
            clock
            and (target.get("edge_time_fs") != at or target["edge"] != policy["edge"])
        )
        or (not clock and "edge_time_fs" in target)
    ):
        gap("target_sampling_mismatch")
    for s in labels:
        if target[s]["waveform_identity"] != wave_fingerprint(
            file_identity(sides[s]["wave_path"])
        ):
            gap("waveform_identity_mismatch", s)
        if target[s]["signal_path"] != sides[s]["signal_path"]:
            gap("target_path_mismatch", s)
        if policy.get("clock_" + s) != target[s].get("clock_path"):
            gap("target_clock_path_mismatch", s)
    if result["coverage_gaps"]:
        return result
    parsers = [get_parser(sides[s]["wave_path"]) for s in labels]
    signals = [
        declaration(p, target[s]["signal_path"]) for p, s in zip(parsers, labels)
    ]
    columns = [signals]
    if clock:
        columns.append(
            [declaration(p, target[s]["clock_path"]) for p, s in zip(parsers, labels)]
        )
    with open_states(
        parsers,
        columns,
        at // 1000,
        (at + 999) // 1000,
        budget.consume_page,
        {"fst_batches": 0},
    ) as rows:
        for i, s in enumerate(labels):
            state = rows[0][i]
            state.advance(at)
            reason = state.reason(at, target["value_policy"])
            obs = dict(
                signal_path=state.signal.path,
                sample_time_fs=at,
                width=state.signal.width,
                value=state.value if not reason else None,
                phase="after_same_time_group",
            )
            result["verified_observations"][s] = obs
            if reason:
                gap(reason, s)
            elif (
                state.signal.width != target[s]["width"]
                or state.value != target[s]["value"]
            ):
                gap("target_value_or_width_mismatch", s)
            if clock:
                cs = rows[1][i]
                cs.advance(at)
                obs.update(
                    clock_path=cs.signal.path,
                    edge=cs.edge,
                    sample_offset_ps=0,
                    edge_time_fs=at if cs.edge else None,
                )
                if (
                    cs.reason(at, "known")
                    or cs.signal.width != 1
                    or cs.edge != policy["edge"]
                ):
                    gap("target_clock_edge_unconfirmed", s)
    a, b = (result["verified_observations"][s] for s in labels)
    if not result["coverage_gaps"]:
        if a["width"] != b["width"] or a["value"] == b["value"]:
            gap("target_difference_unconfirmed")
        else:
            result.update(
                diverged=True,
                comparison_status="different",
                value_a=a["value"],
                value_b=b["value"],
                first_divergence_time_fs=at,
                first_divergence_time_ps=(at + 999) // 1000,
            )
    return result
