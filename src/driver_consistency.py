"""Explicit, single-point checks of one typed combinational driver.

The caller owns the wave/source association. All reads use existing raw event
pages under the caller's wave lock; no clock, simulation or cause is inferred.
"""
from __future__ import annotations

from dataclasses import asdict
import hashlib
import json
import time

from .cancellation import check_cancelled
from .divergence_compare import bit_value, known
from .dynamic_evidence import Expr, evaluate, validate_step
from .dynamic_observe import observe_step
from .event_pages import GroupCursor, IncompleteGroup, page_records
from .scope_metadata import ScopeIdentityChanged, file_identity
from .wave_design_binding import bind_source_expression
from .waveform_batch import EventPagingUnavailable, event_readers

LIMITS = dict(selections=64, events=4096, read_bytes=1024 * 1024,
              output_bytes=32768, dependencies=32, timeout_sec=10)


def validate_observation(args, resolve_time):
    """Validate before design discovery, including cursor/time resolution."""
    checking = "check_at_time_ps" in args
    observing = "state_observation" in args
    if checking and observing:
        raise ValueError("choose one point check or state observation")
    if (checking or observing) and not args.get("wave_path"):
        raise ValueError("wave_path is required for dynamic evidence")
    if "check_sample_phase" in args and (not checking or args["check_sample_phase"] not in ("before", "after")):
        raise ValueError("check_sample_phase requires check_at_time_ps and before/after")
    if checking:
        at = args["check_at_time_ps"]
        if type(at) not in (int, str) or resolve_time(at) < 0:
            raise ValueError("invalid check_at_time_ps")
    if observing:
        from .state_observation import resolve_request
        resolve_request(args["state_observation"], resolve_time)


def unavailable(backend, at, phase, reason, *, status='unsupported'):
    return dict(status=status, value_relation='unknown', backend=backend,
        time_ps=at, time_fs=at * 1000, sample_phase=phase,
        sample_relation='strict_before' if phase == 'before' else 'at_or_before',
        scope='single_combinational_driver_sample', boundary=None, target=None,
        timing_model='zero_delay_combinational',
        expected_value=None, actual_value=None, dependencies=[], branches=[],
        gaps=[reason], output_truncated=False, events_read=0, read_bytes=0, limits=LIMITS)


class PointReader:
    def __init__(self, parser, *, at, phase, binding, engine, deadline):
        self.parser, self.at, self.phase = parser, at, phase
        self.binding, self.engine, self.deadline = binding, engine, deadline
        self.samples, self.raw = {}, {}
        self.events = self.nbytes = 0

    def checkpoint(self):
        check_cancelled()
        if time.monotonic() >= self.deadline:
            raise TimeoutError('driver_check_timeout')

    def consume(self, page):
        self.checkpoint()
        self.events += len(page_records(page))
        self.nbytes += page.output_bytes
        if self.events > LIMITS['events'] or self.nbytes > LIMITS['read_bytes']:
            raise IncompleteGroup('driver_check_read_limit')

    def _read(self, path):
        self.checkpoint()
        if path in self.raw:
            return self.raw[path]
        if len(self.raw) >= LIMITS['selections']:
            raise IncompleteGroup('driver_check_selection_limit')
        value, origin, origin_kind, gaps = None, None, None, []
        at = self.at * 1000
        start = max(0, self.at - 1)
        with event_readers([(self.parser, path)], start, self.at) as readers:
            reader = readers[0]
            if reader.end_fs is None or at > reader.end_fs:
                return None, None, None, ['outside_recorded_range']
            cursor = GroupCursor(reader, checkpoint=self.checkpoint, consume=self.consume)
            anchor = cursor.anchor
            value, origin = (anchor.value, anchor.time_fs) if anchor else (None, None)
            origin_kind = anchor.kind if anchor else None
            while (next_at := cursor.peek()) is not None and next_at <= at:
                previous = value
                current = cursor.take_group(next_at)
                if next_at < at or self.phase == 'after':
                    value, origin = current, next_at
                    origin_kind = 'initial_state' if cursor.group_kinds == {'initial_state'} else 'transition'
                if (next_at == at and self.phase == 'after' and 'transition' in cursor.group_kinds
                        and (current != previous or cursor.group_changed)):
                    gaps.append('sampling_order_unresolved')
            if cursor.page.truncated or not cursor.page.complete:
                gaps.append('transition_data_truncated')
                value = None
            for gap in cursor.recording_gaps:
                # Gaps end at this signal's next valid observation. A gap in
                # the read prefix cannot invalidate a recovered point sample.
                # Before excludes that recovery group, so the gap still
                # applies at its right boundary even when the end is open.
                if ((gap.start_fs < at or gap.start_fs == at
                     and gap.start_inclusive and self.phase == 'after')
                        and (gap.end_fs > at or gap.end_fs == at
                             and (gap.end_inclusive or self.phase == 'before'))):
                    gaps.append(gap.reason)
                    value = None
        self.raw[path] = value, origin, origin_kind, list(dict.fromkeys(gaps))
        return self.raw[path]

    def sample(self, expr, time_ps=None, phase=None):
        self.checkpoint()
        key = (expr.signal, expr.bits, expr.declared_bits, expr.array_indices)
        if key in self.samples:
            return self.samples[key]
        result = dict(value=None, time_ps=self.at, time_fs=self.at * 1000,
                      phase=self.phase, gaps=[])
        if len(self.samples) >= LIMITS['selections']:
            result['gaps'] = ['driver_check_selection_limit']
            return result
        try:
            bound = bind_source_expression(self.parser, expr, self.binding, engine=self.engine)
            result.update(wave_signal=bound.signal, wave_bits=list(bound.bits))
            value, origin, origin_kind, gaps = self._read(bound.signal)
            bits = bit_value(value, len(bound.declared_bits))
            if bits is not None:
                bits = ''.join(bits[bound.declared_bits.index(b)] for b in bound.bits)
            result.update(value=bits, value_origin_time_fs=origin, value_origin_kind=origin_kind, gaps=gaps)
        except KeyError:
            result['gaps'] = ['signal_not_dumped']
        except EventPagingUnavailable:
            result['gaps'] = ['exact_sampling_unavailable']
        except IncompleteGroup as exc:
            result['gaps'] = [str(exc)]
        except ValueError:
            result['gaps'] = ['dynamic_bit_mapping_unavailable']
        self.samples[key] = result
        return result


def _release_arm(expr):
    """Slang can insert a context-sized cast around a high-impedance literal."""
    if expr.op == "mux":
        for arm in (1, 2):
            child = expr.args[arm]
            if child.op in {"cast", "const"}:
                constant = evaluate(child, lambda _: {"value": None})
                if constant.value and set(constant.value) == {"z"}:
                    return arm
    return None


def _writer_samples(step, reader, actual):
    branches = step["branches"]
    if not all(b.get("continuous") for b in branches):
        return None
    expressions = [Expr.from_dict(b["value"]) for b in branches]
    arms = [_release_arm(expr) for expr in expressions]
    if not any(arms):
        return None
    rows, drives = [], {}
    for branch, expr, arm in zip(branches, expressions, arms):
        reader.checkpoint()
        bits = branch["covered_bits"]
        enable = evaluate(expr.args[0], reader.sample, "control") if arm else None
        data = evaluate(expr.args[3-arm] if arm else expr, reader.sample)
        enabled = None
        if enable is None:
            enabled = True
        elif enable.truth in {"true", "false"} and not enable.gaps:
            enabled = (enable.truth == "true") == (arm == 2)
        driven = "z" * len(bits) if enabled is False else data.value if enabled else None
        gaps = list(branch["writer_gaps"])
        if enable:
            gaps.extend(enable.gaps)
        if enabled is not False:
            gaps.extend(data.gaps)
        if not bits or driven is not None and len(driven) != len(bits):
            driven = None
            gaps.append("dynamic_bit_mapping_unavailable")
        if driven and not set(gaps) - {"value_unknown"}:
            for bit, value in zip(bits, driven):
                if value in "01":
                    drives.setdefault(bit, {}).setdefault(value, set()).add(branch["writer_id"])
        rows.append(dict(writer_id=branch["writer_id"], assignment=branch["id"],
            source=branch["source"], bits=bits, enable_value=enable.value if enable else None,
            enable_expression=asdict(expr.args[0]) if arm else None,
            enable_active_high=arm == 2 if arm else None, enabled=enabled,
            enable_sources=enable.dependencies if enable else [], data_value=data.value,
            data_sources=data.dependencies, driven_value=driven,
            released_bits=[bit for bit, value in zip(bits, driven or "") if value == "z"],
            gaps=list(dict.fromkeys(gaps))))
    conflicts = [bit for bit, values in drives.items() if "0" in values and "1" in values
                 and len(values["0"] | values["1"]) > 1]
    return dict(writers=rows, opposing_value_bits=conflicts,
                observed_x_bits=[bit for bit, v in zip(step["bits"], actual["value"] or "") if v == "x"],
                model="sampled_logic_values_without_strength_or_delay_resolution")


def check_driver(step, parser, *, at, phase='after', binding=None, engine=None,
                 deadline=None, expected_identity=None, artifact_sha256=None):
    """Evaluate the selected backend's existing step, never a fallback backend."""
    deadline = deadline or time.monotonic() + LIMITS['timeout_sec']
    check_cancelled()
    if time.monotonic() >= deadline:
        raise TimeoutError('driver_check_timeout')
    if type(at) is not int or at < 0 or phase not in {'before', 'after'}:
        raise ValueError('driver check requires a nonnegative time and before/after phase')
    identity = file_identity(parser.file_path)
    if expected_identity is not None and identity != expected_identity:
        raise ScopeIdentityChanged('wave changed before driver check')
    result = unavailable(step['backend'], at, phase, 'combinational_driver_required')
    result['artifact_sha256'] = artifact_sha256
    result['wave_identity_sha256'] = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    result['source_wave_association'] = 'not_proven'
    result['boundary'] = step.get('boundary')
    if step.get('boundary') != 'combinational' or step.get('clock') or step.get('async_controls'):
        return result
    validate_step(step)
    if not step.get('state') or not step.get('branches'):
        result['gaps'] = ['dynamic_evidence_unavailable']
        return result
    reader = PointReader(parser, at=at, phase=phase, binding=binding, engine=engine, deadline=deadline)
    root = Expr.from_dict(step['state'])
    actual = reader.sample(root)
    writers = _writer_samples(step, reader, actual)
    if writers:
        result["writer_evidence"] = writers
    if writers and len({b["writer_id"] for b in step["branches"]}) > 1:
        # Independent continuous writers have no procedural assignment priority.
        gaps = [*step.get("gaps", ()), *actual["gaps"]]
        for row in writers["writers"]:
            gaps.extend(row["gaps"])
        if not step.get("complete"):
            gaps.append("driver_set_incomplete")
        result.update(scope="parallel_combinational_writer_sample", status="inconclusive",
                      actual_value=actual["value"], gaps=list(dict.fromkeys(gaps)),
                      target=dict(signal=root.signal, bits=list(root.bits),
                                  wave_signal=actual.get("wave_signal"), wave_bits=actual.get("wave_bits")),
                      events_read=reader.events, read_bytes=reader.nbytes)
        observation = {"dependencies": []}
    else:
        observation = observe_step(step, get_parser=lambda _: parser, wave=parser.file_path,
            time=at, history_start=max(0, at - 1), phase=phase, reader=reader)
        reader.checkpoint()
        gaps = list(dict.fromkeys([*step.get('gaps', ()), *actual['gaps'], *observation['gaps']]))
        if step['backend'] == 'verdi_npi':
            # The NPI netlist step proves logical connectivity, not absence of RTL
            # or annotated delays. Its complete flag is not a timing guarantee.
            # Keep this limit local to runtime checks: ordinary driver/dependency
            # evidence and local/LSF routing retain their existing contracts.
            gaps.append('temporal_context_unavailable')
        if not step.get('complete') and 'driver_set_incomplete' not in gaps:
            gaps.append('driver_set_incomplete')
        expected, observed = observation['value'], actual['value']
        relation = 'unknown'
        if expected is not None and observed is not None and len(expected) != len(observed):
            gaps.append('dynamic_bit_mapping_unavailable')
        elif known(expected) and known(observed):
            relation = 'equal' if expected == observed else 'different'
        else:
            gaps.append('value_unknown' if expected is not None and observed is not None else 'value_unavailable')
        result.update(status=('consistent' if relation == 'equal' else 'inconsistent')
                      if not gaps and relation != 'unknown' else 'inconclusive',
            value_relation=relation, target=dict(signal=root.signal, bits=list(root.bits),
                wave_signal=actual.get('wave_signal'), wave_bits=actual.get('wave_bits')),
            expected_value=expected, actual_value=observed, gaps=list(dict.fromkeys(gaps)),
            branches=observation['branches'], events_read=reader.events, read_bytes=reader.nbytes)
    cost, seen = len(json.dumps(result).encode()), set()
    for dependency in observation['dependencies']:
        reader.checkpoint()
        key = (dependency['signal'], tuple(dependency['bits']), dependency['role'])
        if key in seen:
            continue
        seen.add(key)
        row = {k: v for k, v in dependency.items() if k != 'declared_bits'}
        size = len(json.dumps(row).encode()) + 2
        if len(result['dependencies']) >= LIMITS['dependencies'] or cost + size > LIMITS['output_bytes']:
            result['output_truncated'] = True
            continue
        result['dependencies'].append(row)
        cost += size
    if result['output_truncated']:
        result['gaps'].append('driver_check_output_limit')
    if writers and len(json.dumps(result).encode()) > LIMITS['output_bytes']:
        writers["writer_count"] = len(writers["writers"])
        result["output_truncated"] = True
        result["gaps"].append("driver_check_output_limit")
        while writers["writers"] and len(json.dumps(result).encode()) > LIMITS['output_bytes']:
            writers["writers"].pop()
    if len(json.dumps(result).encode()) > LIMITS['output_bytes']:
        result = unavailable(step['backend'], at, phase, 'driver_check_output_limit', status='inconclusive')
        result['output_truncated'] = True
    reader.checkpoint()
    if identity != file_identity(parser.file_path):
        raise ScopeIdentityChanged('wave changed during driver check')
    return result
