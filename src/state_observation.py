"""Bounded evidence for one target at the latest confirmed clock edge.

The existing typed step and observe_step own assignment/hold semantics. This
adapter binds exact dump selections, bounds retained event history and reads
the actual state independently of the computed value. It proves no requirement
and never searches for an earlier write when the selected edge holds state.
"""
from __future__ import annotations

from dataclasses import asdict
import hashlib
import json
import time

from .cancellation import check_cancelled
from .divergence_compare import SignalStream, known, stream_anchor
from .dynamic_evidence import Expr, validate_step
from .dynamic_observe import ObservationReader, observe_step
from .event_pages import IncompleteGroup, page_records
from .scope_metadata import ScopeIdentityChanged, file_identity
from .wave_design_binding import bind_source_expression
from .waveform_batch import EventPagingUnavailable, event_readers

LIMITS = dict(selections=32, expression_nodes=256, events=8192,
              read_bytes=1024 * 1024, output_bytes=32768, dependencies=32,
              page_events=1024, page_bytes=262144, timeout_sec=10)


def resolve_request(raw, resolve_time=None):
    if (not isinstance(raw, dict) or set(raw) - {'time_ps', 'history_start_ps', 'sample_phase'}
            or not {'time_ps', 'history_start_ps'} <= set(raw)):
        raise ValueError('requires time_ps and history_start_ps; optional sample_phase')
    result = {'sample_phase': raw.get('sample_phase', 'after')}
    if result['sample_phase'] not in ('before', 'after'):
        raise ValueError('sample_phase requires before/after')
    for key in ('time_ps', 'history_start_ps'):
        value = raw[key]
        if not (type(value) is int and value >= 0 or isinstance(value, str) and value):
            raise ValueError('requires nonnegative times or resolvable TimeSpec strings')
        result[key] = resolve_time(value) if resolve_time is not None else value
    if (all(type(result[k]) is int for k in ('time_ps', 'history_start_ps'))
            and not 0 <= result['history_start_ps'] <= result['time_ps']):
        raise ValueError('requires 0 <= history_start_ps <= time_ps')
    return result


def unavailable(backend, at, start, phase, reason, *, status='unsupported'):
    return dict(version='1.0', status=status, backend=backend, artifact_sha256=None,
        wave_identity_sha256=None, source_wave_association='not_proven',
        scope='single_target_latest_edge', time_ps=at, history_start_ps=start,
        sample_phase=phase, boundary=None, target=None, clock=None, trigger_time_ps=None,
        previous_state=None, computed_value=None, actual_state=None,
        value_relation='unknown', action=None, selected_branch_id=None, branches=[], dependencies=[],
        conversions=[], gaps=[reason], output_truncated=False,
        events_read=0, read_bytes=0, limits=dict(LIMITS))


class StateReader(ObservationReader):
    """Reuse observation sampling with bounded, raw-time event pages.

    One request owns the caches and cumulative budget. A consumed page can
    exceed the remaining budget by at most one page; that page is discarded.
    Parser indexes and native/FST preparation retain their existing limits.
    """
    def __init__(self, parser, *, at, start, binding, engine, deadline):
        super().__init__(lambda _: parser, parser.file_path, start, at)
        self.parser, self.binding, self.engine, self.deadline = parser, binding, engine, deadline
        self.events = self.nbytes = 0
        self.header = None

    def checkpoint(self):
        check_cancelled()
        if time.monotonic() >= self.deadline:
            raise TimeoutError('state_observation_timeout')

    def bind(self, expr):
        self.checkpoint()
        key = (expr.signal, expr.bits, expr.declared_bits, expr.array_indices)
        if key not in self.bindings:
            if len(self.bindings) >= LIMITS['selections']:
                return expr, ['state_observation_selection_limit']
            try:
                bound = bind_source_expression(self.parser, expr, self.binding, engine=self.engine)
                self.bindings[key] = bound, []
            except KeyError:
                self.bindings[key] = expr, ['signal_not_dumped']
            except ValueError:
                self.bindings[key] = expr, ['dynamic_bit_mapping_unavailable']
        return self.bindings[key]

    def stream(self, signal):
        self.checkpoint()
        if signal in self.streams:
            return self.streams[signal]
        stream = SignalStream(parser=self.parser, start_fs=self.start * 1000)
        # Cache failures too: repeated expressions must not restart exhausted work.
        self.streams[signal] = stream
        try:
            if len(self.streams) > LIMITS['selections']:
                raise IncompleteGroup('state_observation_selection_limit')
            if self.events >= LIMITS['events'] or self.nbytes >= LIMITS['read_bytes']:
                raise IncompleteGroup('state_observation_read_limit')
            if self.header is None:
                self.header = self.parser.get_summary()
            header = self.header
            stream.scale_fs = header.get('scale_fs_per_tick')
            if stream.scale_fs is None and header.get('timescale_ps') is not None:
                stream.scale_fs = int(header['timescale_ps'] * 1000)
            with event_readers([(self.parser, signal)], self.start, self.end,
                    max_events=LIMITS['page_events'], max_bytes=LIMITS['page_bytes']) as readers:
                reader = readers[0]
                stream.width = reader.width
                stream.end = reader.end_fs // 1000 if reader.end_fs is not None else -1
                stream.range_known = reader.end_fs is not None
                first = True
                while True:
                    self.checkpoint()
                    page = reader.read_page()
                    self.checkpoint()
                    self.events += len(page_records(page))
                    self.nbytes += page.output_bytes
                    if self.events > LIMITS['events'] or self.nbytes > LIMITS['read_bytes']:
                        raise IncompleteGroup('state_observation_read_limit')
                    if first:
                        stream.predecessor = asdict(page.predecessor) if page.predecessor else None
                        stream.initial_state = asdict(page.initial_state) if page.initial_state else None
                        if page.initial_state and page.initial_state.time_fs >= stream.start_fs:
                            stream.transitions.append(asdict(page.initial_state))
                    elif page.predecessor is not None or page.initial_state is not None:
                        raise IncompleteGroup('transition_order_invalid')
                    first = False
                    stream.transitions.extend(asdict(event) for event in page.events)
                    stream.recording_gaps += page.recording_gaps
                    if page.truncated or not page.complete and page.next_time is None:
                        raise IncompleteGroup('transition_data_truncated')
                    if page.complete:
                        break
            if stream.end < self.end:
                stream.error = 'outside_recorded_range'
        except KeyError:
            stream.missing, stream.error = True, 'signal_not_dumped'
        except EventPagingUnavailable:
            stream.error = 'exact_sampling_unavailable'
        except IncompleteGroup as exc:
            # Never mistake the last edge of a prefix for the requested latest edge.
            stream.error = str(exc)
            stream.truncated, stream.safe_before = True, self.start
        return stream

    def sample(self, expr, time, phase='after', offset=0):
        self.checkpoint()
        result = super().sample(expr, time, phase, offset)
        bound, gaps = self.bind(expr)
        if not gaps:
            result.update(wave_signal=bound.signal, wave_bits=list(bound.bits))
            stream = self.stream(bound.signal)
            event = stream_anchor(stream)
            for current in stream.transitions:
                if current['time_fs'] > (time + offset) * 1000 or (
                        current['time_fs'] == (time + offset) * 1000 and phase == 'before'):
                    break
                event = current
            result.update(value_origin_time_fs=event['time_fs'] if event else None,
                          value_origin_kind=event.get('kind', 'transition') if event else None)
        result.update(time_fs=(time + offset) * 1000,
                      sample_relation='strict_before' if phase == 'before' else 'at_or_before')
        return result


def _conversions(step, checkpoint):
    """Structural conversion facts, with branch ownership; no guessed upstream hop."""
    rows, remaining = [], LIMITS['expression_nodes']
    def walk(raw, branch, path):
        nonlocal remaining
        checkpoint()
        remaining -= 1
        if remaining < 0:
            raise ValueError('state_observation_expression_limit')
        args = raw.get('args', ())
        if args and raw['op'] in {'cast', 'project', 'select', 'part_up', 'part_down'}:
            base = args[0]
            row = dict(branch_id=branch, expression_path=path, operator=raw['op'],
                       input_width=base['width'], output_width=raw['width'],
                       input_signed=base.get('signed', False), output_signed=raw.get('signed', False),
                       input_two_state=base.get('two_state', False), output_two_state=raw.get('two_state', False))
            if base['op'] == 'signal':
                row['input_selection'] = dict(signal=base['signal'], bits=list(base['bits']))
            if raw['op'] == 'cast':
                row['operation'] = ('truncate_msb' if raw['width'] < base['width'] else
                    'sign_extend' if raw['width'] > base['width'] and base.get('signed') else
                    'zero_extend' if raw['width'] > base['width'] else 'reinterpret')
                if base['op'] == 'signal' and raw['width'] <= base['width']:
                    row['retained_source_bits'] = list(base['bits'][-raw['width']:])
            elif raw['op'] == 'project':
                row['input_positions'] = list(raw['bits'])
                if base['op'] == 'signal':
                    row['retained_source_bits'] = [base['bits'][i] for i in raw['bits']]
            else:
                row['declared_bounds'] = raw.get('bounds')
                row['selection_stride'] = raw.get('stride', 1)
            rows.append(row)
        for i, child in enumerate(args):
            walk(child, branch, f'{path}.args[{i}]')
    if step.get('state'):
        walk(step['state'], None, 'state')
    if step.get('clock'):
        walk(step['clock']['expression'], None, 'clock')
    for branch in step.get('branches', ()):
        for key in ('guard', 'value'):
            walk(branch[key], branch['id'], key)
    return rows


def observe_state(step, parser, *, at, start, phase='after', binding=None, engine=None,
                  deadline=None, expected_identity=None, artifact_sha256=None):
    deadline = deadline or time.monotonic() + LIMITS['timeout_sec']
    reader = StateReader(parser, at=at, start=start, binding=binding, engine=engine, deadline=deadline)
    reader.checkpoint()
    if type(at) is not int or type(start) is not int or not 0 <= start <= at or phase not in {'before', 'after'}:
        raise ValueError('state observation requires 0 <= history_start_ps <= time_ps and before/after phase')
    identity = file_identity(parser.file_path)
    if expected_identity is not None and identity != expected_identity:
        raise ScopeIdentityChanged('wave changed before state observation')
    result = unavailable(step['backend'], at, start, phase, 'sequential_driver_required')
    result.update(boundary=step.get('boundary'), artifact_sha256=artifact_sha256,
                  wave_identity_sha256=hashlib.sha256(json.dumps(identity).encode()).hexdigest())
    validate_step(step)
    if step.get('state'):
        root = Expr.from_dict(step['state'])
        actual = reader.sample(root, at, phase)
        result.update(target=dict(signal=root.signal, bits=list(root.bits), width=root.width,
            declared_bits=list(root.declared_bits), array_indices=list(root.array_indices)), actual_state=actual)
    else:
        actual = None
    if step.get('boundary') == 'sequential' and step.get('state'):
        result['gaps'] = list(step.get('gaps', ()))
        try:
            result['conversions'] = _conversions(step, reader.checkpoint)
        except ValueError as exc:
            result['gaps'].append(str(exc))
        else:
            observation = observe_step(step, get_parser=lambda _: parser, wave=parser.file_path,
                time=at, history_start=start, phase=phase, include_state=True, reader=reader)
            result.update(trigger_time_ps=observation['trigger_time_ps'],
                previous_state=observation.get('previous_state'), computed_value=observation['value'],
                branches=observation['branches'], dependencies=observation['dependencies'])
            if step.get('clock'):
                clock = Expr.from_dict(step['clock']['expression'])
                bound_clock, clock_gaps = reader.bind(clock)
                result['clock'] = dict(signal=clock.signal, bits=list(clock.bits), edge=step['clock']['edge'],
                    wave_signal=bound_clock.signal if not clock_gaps else None,
                    wave_bits=list(bound_clock.bits) if not clock_gaps else None)
            result['gaps'].extend(observation['gaps'])
            if observation['complete'] and step.get('complete'):
                result['action'] = observation.get('action', 'assign')
                branch_ids = {branch['id'] for branch in step['branches']}
                selected = [b['id'] for b in observation['branches']
                            if b.get('id') in branch_ids and b.get('state') == 'true']
                result['selected_branch_id'] = selected[-1] if selected else None
        if not step.get('complete'):
            result['gaps'].append('driver_set_incomplete')
        if step.get('async_controls'):
            result['gaps'].append('async_control_value_unmodeled')
        if step['backend'] == 'verdi_npi':
            result['gaps'].append('temporal_context_unavailable')
        for state in (result['previous_state'], actual):
            if state:
                result['gaps'].extend(state['gaps'])
        previous = result['previous_state']
        if previous is not None and not known(previous['value']):
            result['gaps'].append('previous_state_unavailable' if previous['value'] is None else 'previous_state_unknown')
        expected, observed = result['computed_value'], actual['value']
        if expected is not None and observed is not None and len(expected) != len(observed):
            result['gaps'].append('dynamic_bit_mapping_unavailable')
        elif known(expected) and known(observed):
            result['value_relation'] = 'equal' if expected == observed else 'different'
        else:
            result['gaps'].append('value_unknown' if expected is not None and observed is not None else 'value_unavailable')
        result['status'] = 'inconclusive' if result['gaps'] else 'observed'
    else:
        result['gaps'].extend(step.get('gaps', ()))
        if actual:
            result['gaps'].extend(actual['gaps'])
    result['gaps'] = list(dict.fromkeys(result['gaps']))
    result.update(events_read=reader.events, read_bytes=reader.nbytes)
    # Display trimming is separate from analysis coverage; no recomputation/read.
    unique = {}
    for row in result['dependencies']:
        key = (row['signal'], tuple(row['bits']), row['role'])
        unique.setdefault(key, {k: v for k, v in row.items() if k != 'declared_bits'})
    result['dependencies'] = list(unique.values())
    if len(result['dependencies']) > LIMITS['dependencies']:
        result['dependencies'] = result['dependencies'][:LIMITS['dependencies']]
        result['output_truncated'] = True
    for key in ('conversions', 'dependencies', 'branches'):
        while result[key] and len(json.dumps(result).encode()) > LIMITS['output_bytes'] - 1024:
            reader.checkpoint()
            result[key].pop()
            result['output_truncated'] = True
    if len(json.dumps(result).encode()) > LIMITS['output_bytes'] - 1024:
        result = unavailable(step['backend'], at, start, phase, 'state_observation_output_limit', status='inconclusive')
        result.update(output_truncated=True, events_read=reader.events, read_bytes=reader.nbytes,
            artifact_sha256=artifact_sha256,
            wave_identity_sha256=hashlib.sha256(json.dumps(identity).encode()).hexdigest())
    reader.checkpoint()
    if identity != file_identity(parser.file_path):
        raise ScopeIdentityChanged('wave changed during state observation')
    return result
