"""Branch- and bit-specific evidence for uses in an enumerated static load."""
from __future__ import annotations

from dataclasses import asdict
import asyncio
import hashlib
import json
import time

from .cancellation import check_cancelled
from .driver_consistency import PointReader
from .dynamic_evidence import Expr, evaluate
from .scope_metadata import ScopeIdentityChanged, file_identity
from .state_observation import observe_state, resolve_request

MAX_ROWS = 256
MAX_TARGETS = 32
MAX_OUTPUT_BYTES = 256 * 1024


def _uses(step, candidate, reader, state=None):
    """Follow typed use positions, retaining the predicate that admits each arm."""
    output = []
    sampled = {}
    def condition(expr):
        if expr not in sampled:
            value = evaluate(expr, reader.sample, "control")
            truth = value.truth if not value.gaps else "unknown"
            if truth not in {"true", "false"} and not value.gaps:
                value.gaps.append("guard_unknown")
            sampled[expr] = truth, dict(expression=asdict(expr), value=value.value,
                controls=value.dependencies, gaps=value.gaps)
        return sampled[expr]

    def walk(expr, role, position, predicates, branch):
        reader.checkpoint()
        if len(output) > MAX_ROWS:
            return
        if expr.op == "signal":
            if expr.signal == candidate["source"]:
                bits = [bit for bit in expr.bits if bit in candidate.get("source_bits", expr.bits)]
                arm = candidate.get("mux_arm")
                if bits and (not arm or position == "value." + arm):
                    status = ("inactive" if any(v is False for v, _ in predicates)
                              else "unknown" if any(v is None for v, _ in predicates) else "active")
                    gaps = list(dict.fromkeys([*step.get("gaps", ()),
                        *(g for _, p in predicates for g in p.get("gaps", ())),
                        *((state or {}).get("gaps", ())) ]))
                    if (not step["complete"] or state and state["trigger_time_ps"] is None
                            or any(g in gaps for g in ("multiple_driver_candidates", "dynamic_bit_mapping_unavailable",
                                                     "async_control_value_unmodeled", "sampling_order_unresolved"))):
                        status = "unknown"
                    output.append(dict(role=role, status=status, use_position=position, branch_id=branch,
                        source_bits=bits, conditions=[p for _, p in predicates], gaps=gaps))
            return
        if expr.op == "mux":
            control, left, right = expr.args
            walk(control, "control", position + ".select", predicates, branch)
            truth, fact = condition(control)
            for arm, wanted, child in (("true", "true", left), ("false", "false", right)):
                known = truth in ("true", "false")
                walk(child, role, position + "." + arm,
                     [*predicates, (truth == wanted if known else None, {**fact, "required": wanted})], branch)
            return
        # Short-circuit expressions and run-time indexing require specific operand
        # selection. Keep reads whose reachability is unproved explicitly unknown.
        for i, child in enumerate(expr.args):
            extra = []
            if expr.op in {"&&", "||", "->"} and i == 1:
                truth, fact = condition(expr.args[0])
                wanted = "false" if expr.op == "||" else "true"
                extra = [(truth == wanted if truth in {"false", "true"} else None, {**fact, "required": wanted})]
            elif expr.op in {"array_select", "array", "array_ref", "unsupported"}:
                extra = [(None, {"gaps": ["dynamic_use_position_unresolved"]})]
            walk(child, role, f"{position}.{i}", predicates + extra, branch)

    if step.get("clock"):
        walk(Expr.from_dict(step["clock"]["expression"]), "clock", "clock", [], None)
    for control in step.get("async_controls", ()):
        walk(Expr.from_dict(control["expression"]), control["kind"], "async_control", [], None)
    branches = sorted(step.get("branches", ()), key=lambda b: b["order"])
    guards = [condition(Expr.from_dict(b["guard"])) for b in branches]
    for i, branch in enumerate(branches):
        if candidate.get("assignment") and branch["id"] != candidate["assignment"]:
            continue
        guard = Expr.from_dict(branch["guard"])
        first_row = len(output)
        walk(guard, "control", "guard", [], branch["id"])
        predicates = []
        for j in range(i, len(guards)):
            truth, fact = guards[j]
            wanted = "true" if j == i else "false"
            predicates.append((truth == wanted if truth in {"true", "false"} else None, {**fact, "required": wanted}))
        walk(Expr.from_dict(branch["value"]), "data", "value", predicates, branch["id"])
        if branch.get("case_sources"):
            for row in output[first_row:]:
                row["case_sources"] = branch["case_sources"]
    return output


async def attach(services, result, backend, args, simulator):
    state = args.get("state_observation")
    window = resolve_request(state, services._resolve_time) if state is not None else None
    at = window["time_ps"] if window else services._resolve_time(args["check_at_time_ps"])
    phase = window["sample_phase"] if window else args.get("check_sample_phase", "after")
    wave = args["wave_path"]
    deadline = min(time.monotonic() + 10, args.get("_design_query_started", time.monotonic()) + args.get("timeout_sec", 30))
    for owner in (backend, args.get("_native_query"), args.get("_prepared_design")):
        bound = getattr(owner, "_request_deadline", None) or getattr(owner, "deadline", None)
        if bound is not None:
            deadline = min(deadline, bound)
    info = dict(time_ps=at, sample_phase=phase, backend=backend.name, rows=[], gaps=[],
                source_wave_association="not_proven", output_truncated=False)
    result["load_activity"] = info
    candidates = []
    for idx, load in enumerate(result.get("loads", ())):
        facts = load.pop("_activity_candidates", ())
        for candidate in facts or [{}]:
            if candidate.get("gap") == "consumer_traversal_limit":
                info["output_truncated"] = True
            candidates.append(dict(candidate, load_index=idx, load_path=load["load_path"]))
    if backend.name not in {"verdi_npi", "source_graph"}:
        info["gaps"].append("dynamic_evidence_unavailable")
    if args.get("kind_filter") or result.get("completeness") != "exact" or not (
            result.get("enumeration") or {}).get("search_exhaustive", False):
        info["gaps"].append("load_enumeration_partial")
    try:
        identity = file_identity(wave)
    except FileNotFoundError:
        info["gaps"].append("wave_file_unavailable")
        for candidate in candidates[:MAX_ROWS]:
            info["rows"].append({**candidate, "status": "unknown", "gaps": ["wave_file_unavailable"]})
        info["output_truncated"] = len(candidates) > MAX_ROWS
        return
    info["wave_identity_sha256"] = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    entry = getattr(backend, "_entry", None)
    anchor = getattr(backend, "_bound_kdb_anchor", None)
    artifact = ((getattr(entry, "archive", None) or {}).get("artifact_id")
                or getattr(entry, "ir_fingerprint_sha256", None) or getattr(anchor, "identity_sha256", None))
    info["artifact_sha256"] = artifact
    def step_key(candidate):
        return (candidate.get("target"), tuple(candidate.get("target_bits", ())))
    targets = list(dict.fromkeys(step_key(c) for c in candidates if c.get("target")))
    steps = {}
    binding = args.get("_wave_design_binding")
    engine = getattr(entry, "query_engine", None)

    def sample():
        parser = services._get_parser(wave)
        readers, observations = {}, {}
        output_bytes = 0
        for candidate in candidates:
            check_cancelled()
            target = candidate.get("target")
            step = steps.get(step_key(candidate))
            rows = []
            observation = None
            reason = candidate.get("gap", "consumer_assignment_unresolved")
            if step:
                read_at, read_phase = at, phase
                selection = step_key(candidate)
                if window and selection not in observations:
                    observations[selection] = observe_state(step, parser, at=at, start=window["history_start_ps"],
                        phase=phase, binding=binding, engine=engine, deadline=deadline,
                        expected_identity=identity, artifact_sha256=artifact)
                if window:
                    observation = observations[selection]
                    read_at, read_phase = observation["trigger_time_ps"], "before"
                    reason = next(iter(observation["gaps"]), "trigger_unresolved")
                elif step.get("boundary") == "sequential":
                    read_at = None
                    reason = "state_observation_required"
                if read_at is not None:
                    key = (read_at, read_phase)
                    if key not in readers:
                        readers[key] = PointReader(parser, at=read_at, phase=read_phase,
                            binding=binding, engine=engine, deadline=deadline)
                    rows = _uses(step, candidate, readers[key], observation)
            for row in rows or [dict(status="unknown", role=candidate.get("role", "unknown"), gaps=[reason])]:
                item = {**candidate, **row}
                output_bytes += len(json.dumps(item).encode())
                if len(info["rows"]) >= MAX_ROWS or output_bytes > MAX_OUTPUT_BYTES:
                    info["output_truncated"] = True
                    return
                info["rows"].append(item)
            if observation is not None:
                # Preserve the ordinary path key, qualify disjoint selections of one target.
                key = step["signal"] if sum(path == target for path, _ in targets) > 1 else target
                info.setdefault("state_observations", {})[key] = observation

    try:
        async with asyncio.timeout(max(0, deadline-time.monotonic())):
            for target, bits in targets[:MAX_TARGETS]:
                check_cancelled()
                def query():
                    path = target
                    if engine and bits:
                        selection = engine.resolve_signal(target)
                        if bits != selection.bits and (len(bits) == 1 or all(
                                b-a == bits[1]-bits[0] and abs(b-a)==1 for a,b in zip(bits,bits[1:]))):
                            from dataclasses import replace
                            path = replace(selection, bits=bits).path(include_bits=True)
                    return backend.get_dynamic_step(signal_path=path, compile_log=args.get("compile_log"),
                        top_hint=args.get("top_hint"), simulator=simulator,
                        **({"include_dependency_candidates": True} if window and backend.name == "verdi_npi" else {}))
                step = (await services._run_in_cancellable_thread(query) if backend.name == "source_graph"
                        else await services._call_connectivity_backend(backend, query))
                if step.get("backend") == backend.name:
                    steps[target, bits] = step
            await services._run_in_wave_request(wave, sample)
    except TimeoutError:
        info["gaps"].append("load_activity_timeout")
        info["output_truncated"] = True
    if file_identity(wave) != identity:
        raise ScopeIdentityChanged("wave changed during load query")
    if len(targets) > MAX_TARGETS or info["output_truncated"]:
        info["output_truncated"] = True
        info["gaps"].append("load_activity_output_limit")
