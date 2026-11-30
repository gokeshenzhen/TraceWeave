"""Independent recorded state versus bounded typed single-edge computation."""
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.schemas import DriverStateObservation
from src.state_observation import observe_state
from src.vcd_parser import VCDParser
from tests.test_dynamic_evidence import project

SOURCE = '''module t(input logic clk,rst,en, input logic [7:0] d, output logic [2:0] q);
always @(posedge clk) if(rst) q<=0; else if(en) q<=d; endmodule'''


def fixture(tmp_path, *, source=SOURCE, width=3, body=None, omit=(), scale='1ps', target='t.q'):
    path = tmp_path / 'state.vcd'
    declarations = [('c', 'clk', 1), ('r', 'rst', 1), ('e', 'en', 1), ('d', 'd', 8), ('q', 'q', width)]
    path.write_text(f'$timescale {scale} $end\n$scope module t $end\n' + ''.join(
        f'$var wire {w} {symbol} {name}' + (f' [{w-1}:0]' if w > 1 else '') + ' $end\n'
        for symbol, name, w in declarations if name not in omit) + '$upscope $end\n$enddefinitions $end\n' +
        (body or '#0\n0c\n0r\n1e\nb00001000 d\nb' + '0'*width + ' q\n#10\n1c\n#15\n0c\n#18\n0e\n#20\n1c\n#25\n0c\n#30\n'))
    backend = project(source)
    return VCDParser(str(path)), backend.get_dynamic_step(target), backend


def run(parser, step, backend, **kwargs):
    result = observe_state(step, parser, engine=backend._entry.query_engine, **kwargs)
    DriverStateObservation.model_validate(result)
    return result


def test_typed_truncation_does_not_claim_requirement_satisfaction(tmp_path):
    parser, step, backend = fixture(tmp_path)
    result = run(parser, step, backend, at=15, start=0)
    assert result['status'] == 'observed' and result['value_relation'] == 'equal'
    assert result['trigger_time_ps'] == 10 and result['action'] == 'assign'
    assert result['computed_value'] == result['actual_state']['value'] == '000'
    assert result['previous_state']['value'] == '000'
    assert result['previous_state']['sample_relation'] == 'strict_before'
    assert result['actual_state']['sample_relation'] == 'at_or_before'
    data = next(d for d in result['dependencies'] if d['signal'] == 't.d')
    assert data['value'] == '00001000' and data['time_ps'] == 10 and data['phase'] == 'before'
    cast = next(c for c in result['conversions'] if c['input_width'] == 8)
    assert cast['output_width'] == 3 and cast['retained_source_bits'] == [2, 1, 0]
    assert cast['operation'] == 'truncate_msb'
    assert result['selected_branch_id'] == cast['branch_id']
    assert result['source_wave_association'] == 'not_proven'
    assert result['clock']['wave_signal'] == 't.clk'


def test_new_eight_bit_recording_persists_after_update_is_disabled(tmp_path):
    parser, step, backend = fixture(tmp_path, width=8, source=SOURCE.replace('[2:0]', '[7:0]'),
        body='#0\n0c\n0r\n1e\nb00001000 d\nb00000000 q\n#10\n1c\n#11\nb00001000 q\n#15\n0c\n#18\n0e\n#20\n1c\n#25\n0c\n')
    updated = run(parser, step, backend, at=15, start=0)
    held = run(parser, step, backend, at=25, start=15)
    assert updated['computed_value'] == updated['actual_state']['value'] == '00001000'
    assert held['status'] == 'observed' and held['action'] == 'hold'
    assert held['trigger_time_ps'] == 20 and held['previous_state']['value'] == '00001000'
    assert held['computed_value'] == held['actual_state']['value'] == '00001000'
    assert not any(d['signal'] == 't.d' for d in held['dependencies'])


def test_actual_state_is_independent_and_equal_values_do_not_imply_hold(tmp_path):
    parser, step, backend = fixture(tmp_path,
        body='#0\n0c\n0r\n1e\nb00001000 d\nb011 q\n#10\n1c\n#15\n0c\n')
    result = run(parser, step, backend, at=15, start=0)
    assert result['computed_value'] == '000' and result['actual_state']['value'] == '011'
    assert result['value_relation'] == 'different' and result['action'] == 'assign'
    # A local numerical difference is evidence, never automatic attribution.
    assert result['status'] == 'observed'


@pytest.mark.parametrize('controls,expected,action', [('1r\n1e', '000', 'assign'), ('0r\n0e', '011', 'hold')])
def test_synchronous_reset_priority_and_enable_hold(tmp_path, controls, expected, action):
    parser, step, backend = fixture(tmp_path,
        body=f'#0\n0c\n{controls}\nb00001111 d\nb011 q\n#10\n1c\n#15\n0c\n')
    result = run(parser, step, backend, at=15, start=0)
    assert result['computed_value'] == expected and result['action'] == action
    assert not any(d['signal'] == 't.d' for d in result['dependencies'])


@pytest.mark.parametrize('at,start,phase,trigger', [(20, 0, 'before', 10), (20, 0, 'after', 20),
                                                   (25, 21, 'after', None)])
def test_history_and_phase_choose_latest_edge_without_searching_for_a_write(tmp_path, at, start, phase, trigger):
    parser, step, backend = fixture(tmp_path)
    result = run(parser, step, backend, at=at, start=start, phase=phase)
    assert result['trigger_time_ps'] == trigger
    if trigger is None:
        assert 'history_window_exhausted' in result['gaps'] and result['computed_value'] is None
    elif trigger == 20:
        assert result['action'] == 'hold'


@pytest.mark.parametrize('body,gap', [
    ('#0\n0c\n0r\nxe\nb00001000 d\nb000 q\n#10\n1c\n#15\n0c\n', 'guard_unresolved'),
    ('#0\n0c\n0r\n1e\nbxxxxxxxx d\nb000 q\n#10\n1c\n#15\n0c\n', 'value_unknown'),
    ('#0\n0r\n1e\nb00001000 d\nb000 q\n#10\n1c\n#15\n0c\n', 'history_window_exhausted'),
    ('#0\n0c\n0r\n0e\nb00000001 d\nb000 q\n#10\n1c\n1e\nb001 q\n#15\n0c\n', 'sampling_order_unresolved'),
])
def test_unknown_clock_predecessor_and_same_timestamp_are_explicit(tmp_path, body, gap):
    parser, step, backend = fixture(tmp_path, body=body)
    result = run(parser, step, backend, at=15, start=0)
    assert result['status'] == 'inconclusive' and gap in result['gaps']


def test_unknown_prior_state_and_absent_recording_suffix_remain_gaps(tmp_path):
    parser, step, backend = fixture(tmp_path, body='#0\n0c\n0r\n1e\nb00001000 d\nbxxx q\n#10\n1c\n#11\nb000 q\n#15\n0c\n')
    result = run(parser, step, backend, at=15, start=0)
    assert result['computed_value'] == result['actual_state']['value'] == '000'
    assert result['status'] == 'inconclusive' and 'previous_state_unknown' in result['gaps']
    outside = run(parser, step, backend, at=17, start=0)
    assert outside['actual_state']['value'] is None and 'outside_recorded_range' in outside['gaps']
    assert outside['trigger_time_ps'] is None


def test_last_assignment_priority_is_explicit(tmp_path):
    source = SOURCE.replace('if(rst) q<=0; else if(en) q<=d;', 'begin if(en) q<=d; if(rst) q<=3; end')
    parser, step, backend = fixture(tmp_path, source=source,
        body='#0\n0c\n1r\n1e\nb00001000 d\nb011 q\n#10\n1c\n#15\n0c\n')
    result = run(parser, step, backend, at=15, start=0)
    assert result['computed_value'] == '011'
    assert [b['state'] for b in result['branches']] == ['true', 'true']
    assert result['selected_branch_id'] == result['branches'][-1]['id']


@pytest.mark.parametrize('omit', [('d',), ('q',), ('clk',)])
def test_missing_dump_is_never_filled_with_zero(tmp_path, omit):
    parser, step, backend = fixture(tmp_path, omit=omit)
    result = run(parser, step, backend, at=15, start=0)
    assert result['status'] == 'inconclusive' and 'signal_not_dumped' in result['gaps']
    if 'q' in omit:
        assert result['actual_state']['value'] is None


def test_sub_ps_and_native_timing_limits_remain_visible(tmp_path):
    parser, step, backend = fixture(tmp_path, scale='100fs')
    result = run(parser, step, backend, at=2, start=0)
    assert result['status'] == 'inconclusive' and 'sampling_order_unresolved' in result['gaps']
    parser, step, backend = fixture(tmp_path)
    native = run(parser, {**step, 'backend': 'verdi_npi'}, backend, at=15, start=0)
    assert native['value_relation'] == 'equal'
    assert native['status'] == 'inconclusive' and 'temporal_context_unavailable' in native['gaps']


@pytest.mark.parametrize('source', [SOURCE.replace('posedge clk', 'posedge clk or posedge rst'),
    SOURCE.replace('endmodule', 'always @(posedge clk) q<=3; endmodule'),
    SOURCE.replace('q<=d', 'q<=#2 d')])
def test_unmodeled_async_multiwriter_and_delay_never_become_complete(tmp_path, source):
    parser, step, backend = fixture(tmp_path, source=source)
    result = run(parser, step, backend, at=15, start=0)
    assert result['status'] in {'unsupported', 'inconclusive'} and result['gaps']
    assert result['action'] is None


def test_ascending_declaration_and_signed_extension_use_typed_bits(tmp_path):
    source = SOURCE.replace('[7:0] d', '[0:7] d')
    parser, step, backend = fixture(tmp_path, source=source)
    path = Path(parser.file_path)
    path.write_text(path.read_text().replace('d [7:0]', 'd [0:7]'))
    result = run(VCDParser(str(path)), step, backend, at=15, start=0)
    cast = next(c for c in result['conversions'] if c['input_width'] == 8)
    assert cast['retained_source_bits'] == [5, 6, 7] and result['computed_value'] == '000'
    parser, step, backend = fixture(tmp_path, source=SOURCE.replace('logic [7:0] d', 'logic signed [7:0] d').replace('[2:0] q', '[11:0] q'),
        width=12, body='#0\n0c\n0r\n1e\nb10001000 d\nb111110001000 q\n#10\n1c\n#15\n0c\n')
    result = run(parser, step, backend, at=15, start=0)
    assert result['computed_value'] == '111110001000'
    assert any(c.get('operation') == 'sign_extend' for c in result['conversions'])


def test_wrapper_binding_retains_source_and_wave_coordinates(tmp_path):
    from src.wave_design_binding import bind_root
    parser, step, backend = fixture(tmp_path)
    path = Path(parser.file_path)
    path.write_text(path.read_text().replace('$scope module t $end', '$scope module TOP $end\n$scope module t $end')
                    .replace('$upscope $end', '$upscope $end\n$upscope $end'))
    parser = VCDParser(str(path))
    binding = bind_root(parser, 'TOP.t.q', dict(simulator='verilator', top_modules=['t']))
    result = run(parser, step, backend, at=15, start=0, binding=binding)
    assert result['target']['signal'] == 't.q' and result['actual_state']['wave_signal'] == 'TOP.t.q[2:0]'
    assert result['clock']['wave_signal'] == 'TOP.t.clk'
    assert all(d['signal'].startswith('t.') and d['wave_signal'].startswith('TOP.t.') for d in result['dependencies'])


def test_packed_member_and_explicit_slice_keep_exact_target_bits(tmp_path):
    source = '''module t(input logic clk,rst,en, input logic [7:0] d);
    typedef struct packed {logic [2:0] a; logic [4:0] b;} word_t;
    word_t q; always @(posedge clk) if(en) q.a<=d; endmodule'''
    parser, step, backend = fixture(tmp_path, source=source, width=8, target='t.q.a')
    result = run(parser, step, backend, at=15, start=0)
    assert result['target']['bits'] == result['actual_state']['wave_bits'] == [7, 6, 5]
    assert result['computed_value'] == result['actual_state']['value'] == '000'
    parser, step, backend = fixture(tmp_path, target='t.q[1:0]')
    result = run(parser, step, backend, at=15, start=0)
    assert result['target']['bits'] == [1, 0] and result['computed_value'] == '00'


def test_exact_element_contract_does_not_enumerate_array_or_invent_write_mapping(tmp_path):
    # A backend must already supply this exact element's writing semantics.
    # Source Graph currently rejects unpacked-array writes; this controlled
    # contract checks the observation adapter, not a new projector capability.
    parser, step, backend = fixture(tmp_path)
    path = Path(parser.file_path)
    path.write_text(path.read_text().replace('q [2:0]', 'q[1] [2:0]'))
    state = {**step['state'], 'signal': 't.q[1]', 'array_indices': [1]}
    result = run(VCDParser(str(path)), {**step, 'signal': 't.q[1]', 'state': state}, backend, at=15, start=0)
    assert result['target']['array_indices'] == [1] and result['actual_state']['wave_signal'] == 't.q[1][2:0]'
    assert result['computed_value'] == result['actual_state']['value'] == '000'


def test_read_limit_cannot_select_last_edge_of_a_truncated_prefix(tmp_path, monkeypatch):
    from src import state_observation as module
    parser, step, backend = fixture(tmp_path)
    monkeypatch.setitem(module.LIMITS, 'events', 3)
    result = run(parser, step, backend, at=25, start=0)
    assert result['status'] == 'inconclusive' and 'state_observation_read_limit' in result['gaps']
    assert result['trigger_time_ps'] is None
    monkeypatch.setitem(module.LIMITS, 'events', 8192)
    monkeypatch.setitem(module.LIMITS, 'dependencies', 1)
    result = run(parser, step, backend, at=15, start=0)
    assert result['status'] == 'observed' and result['output_truncated'] and len(result['dependencies']) == 1


def test_expression_and_selection_budgets_never_claim_complete_update(tmp_path, monkeypatch):
    from src import state_observation as module
    parser, step, backend = fixture(tmp_path)
    monkeypatch.setitem(module.LIMITS, 'expression_nodes', 1)
    result = run(parser, step, backend, at=15, start=0)
    assert result['computed_value'] is None and 'state_observation_expression_limit' in result['gaps']
    assert result['actual_state']['value'] == '000'
    monkeypatch.setitem(module.LIMITS, 'expression_nodes', 256)
    monkeypatch.setitem(module.LIMITS, 'selections', 1)
    result = run(parser, step, backend, at=15, start=0)
    assert result['status'] == 'inconclusive' and 'state_observation_selection_limit' in result['gaps']


def test_identity_cancellation_and_deadline_do_not_publish_partial_success(tmp_path, monkeypatch):
    from src import state_observation as module
    from src.cancellation import OperationCancelled
    from src.scope_metadata import ScopeIdentityChanged
    parser, step, backend = fixture(tmp_path)
    with pytest.raises(TimeoutError):
        run(parser, step, backend, at=15, start=0, deadline=time.monotonic()-1)
    original = module.file_identity
    identities = iter([original(parser.file_path), ('changed',)])
    monkeypatch.setattr(module, 'file_identity', lambda _: next(identities))
    with pytest.raises(ScopeIdentityChanged):
        run(parser, step, backend, at=15, start=0)
    monkeypatch.setattr(module, 'check_cancelled', lambda: (_ for _ in ()).throw(OperationCancelled()))
    with pytest.raises(OperationCancelled):
        run(parser, step, backend, at=15, start=0)


def test_cancellation_inside_event_reader_closes_the_session(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from src.cancellation import OperationCancelled
    parser, step, backend = fixture(tmp_path)
    original, closed = parser._event_pages, []
    @contextmanager
    def cancelled(*args, **kwargs):
        try:
            with original(*args, **kwargs) as reader:
                def read_page():
                    reader.read_page()
                    raise OperationCancelled()
                yield SimpleNamespace(width=reader.width, end_fs=reader.end_fs, read_page=read_page)
        finally:
            closed.append(True)
    monkeypatch.setattr(parser, '_event_pages', cancelled)
    with pytest.raises(OperationCancelled):
        run(parser, step, backend, at=15, start=0)
    assert closed == [True]


def test_oversized_target_preserves_identity_and_read_accounting_in_bounded_output(tmp_path):
    parser, step, backend = fixture(tmp_path, source=SOURCE.replace('[2:0] q', '[4095:0] q'), width=4096)
    result = run(parser, step, backend, at=15, start=0, artifact_sha256='a'*64)
    encoded = DriverStateObservation.model_validate(result).model_dump_json().encode()
    assert len(encoded) <= result['limits']['output_bytes']
    assert result['output_truncated'] and result['gaps'] == ['state_observation_output_limit']
    assert result['artifact_sha256'] == 'a'*64 and result['wave_identity_sha256']
    assert result['events_read'] > 0 and result['read_bytes'] > 0


@pytest.fixture
def anyio_backend():
    return 'asyncio'


@pytest.mark.anyio
async def test_opt_in_shares_step_and_deadline_with_inventory(tmp_path, monkeypatch):
    import server
    parser, step, source = fixture(tmp_path)
    calls = []
    def query(**kwargs):
        assert not server._FSDB_WAVE_LOCK.locked()
        calls.append(kwargs)
        return step
    backend = SimpleNamespace(name='source_graph', get_dynamic_step=query, _entry=source._entry)
    monkeypatch.setattr(server, '_get_parser', lambda _: parser)
    args = dict(signal_path='t.q', wave_path=parser.file_path, compile_log='unused')
    result = dict(backend='source_graph', driver_status='resolved')
    await server._attach_driver_dependencies(result, backend, args, 'vcs')
    assert not calls and 'state_update_context' not in result
    await server._attach_driver_dependencies(result, backend, {**args, 'include_dependencies': True,
        'state_observation': dict(time_ps=15, history_start_ps=0)}, 'vcs')
    assert len(calls) == 1 and result['state_update_context']['value_relation'] == 'equal'
    assert result['dependency_context']['active_branch'] == 'not_evaluated'
    step['backend'] = 'verdi_npi'
    await server._attach_driver_dependencies(result, backend, {**args,
        'state_observation': dict(time_ps=15, history_start_ps=0)}, 'vcs')
    assert result['backend'] == 'source_graph'
    assert result['state_update_context']['gaps'] == ['state_observation_backend_mismatch']


@pytest.mark.anyio
async def test_inventory_and_state_cannot_refresh_the_shared_deadline(tmp_path, monkeypatch):
    import server
    import src.state_observation as module
    import src.driver_dependencies as dependencies
    parser, step, source = fixture(tmp_path)
    deadlines = []
    original = dependencies.inventory
    def inventory(*args, **kwargs):
        deadlines.append(kwargs['deadline'])
        return original(*args, **kwargs)
    def observe(*args, **kwargs):
        assert kwargs['deadline'] == deadlines[0]
        raise TimeoutError('expired shared deadline')
    monkeypatch.setattr(dependencies, 'inventory', inventory)
    monkeypatch.setattr(module, 'observe_state', observe)
    monkeypatch.setattr(server, '_get_parser', lambda _: parser)
    backend = SimpleNamespace(name='source_graph', get_dynamic_step=lambda **_: step,
                              _entry=source._entry, _request_deadline=time.monotonic()+5)
    result = dict(backend='source_graph', driver_status='resolved')
    await server._attach_driver_dependencies(result, backend, dict(signal_path='t.q', compile_log='unused',
        wave_path=parser.file_path, include_dependencies=True,
        state_observation=dict(time_ps=15, history_start_ps=0)), 'vcs')
    assert result['dependency_context']['complete'] and result['dependency_context']['dependencies']
    assert result['state_update_context']['gaps'] == ['state_observation_timeout']
    assert result['backend'] == 'source_graph' and deadlines == [backend._request_deadline]


@pytest.mark.anyio
@pytest.mark.parametrize('selector', ['compile_log', 'kdb_only'])
async def test_public_native_state_does_not_prepare_source(tmp_path, monkeypatch, selector):
    import config
    import server
    from src import connectivity_backend
    from tests.native_first_helpers import NativeControls, project as native_project, public
    parser, step, _ = fixture(tmp_path)
    _, log, kdb = native_project(tmp_path, top='t')
    controls, calls = NativeControls(), []
    original = controls.select
    def select(status, *, fallback):
        backend = original(status, fallback=fallback)
        def query(**kwargs):
            calls.append(kwargs)
            return {**step, 'backend': 'verdi_npi'}
        backend.get_dynamic_step = query
        return backend
    monkeypatch.setattr(connectivity_backend, 'select_backend', select)
    monkeypatch.setattr(config, 'TRACEWEAVE_CACHE_ROOT', tmp_path/'cache')
    monkeypatch.setenv('TRACEWEAVE_CONNECTIVITY_ROUTE', 'auto')
    server.reset_session_state()
    try:
        args = dict(signal_path='t.q', wave_path=parser.file_path, kdb_path=str(kdb), top_hint='t',
            state_observation=dict(time_ps=15, history_start_ps=0))
        if selector == 'compile_log':
            args['compile_log'] = str(log)
        result = await public('explain_signal_driver', **args)
        assert result['state_update_context']['value_relation'] == 'equal', result
        assert result['state_update_context']['gaps'] == ['temporal_context_unavailable']
        assert result['native_route']['source_context_status'] == 'not_required'
        assert result['native_route']['metrics']['source_prepare_count'] == 0
        assert len(calls) == 1 and calls[0]['include_dependency_candidates'] is True
    finally:
        server.reset_session_state()


@pytest.mark.anyio
async def test_lsf_step_is_observed_locally_without_another_backend(tmp_path, monkeypatch):
    import server
    from src.npi_lsf import LsfConnectivityBackend, LsfExecutionResult, DynamicStepWorkerRequest
    from tests.test_npi_lsf import _lsf_config
    parser, step, _ = fixture(tmp_path)
    requests = []
    def execute(request):
        requests.append(request)
        return LsfExecutionResult({**step, 'backend': 'verdi_npi'}, 'completed', 'completed', kdb_load_quality='clean')
    backend = LsfConnectivityBackend(_lsf_config(tmp_path), transport=SimpleNamespace(execute=execute))
    monkeypatch.setattr(backend, '_resolve_target', lambda *a: (('/shared/kdb', 't'), 'ready'))
    monkeypatch.setattr(server, '_get_parser', lambda _: parser)
    result = dict(backend='verdi_npi', driver_status='resolved')
    await server._attach_driver_dependencies(result, backend, dict(signal_path='t.q', compile_log='unused',
        wave_path=parser.file_path, state_observation=dict(time_ps=15, history_start_ps=0)), 'vcs')
    assert len(requests) == 1 and isinstance(requests[0], DynamicStepWorkerRequest)
    assert requests[0].include_dependency_candidates is True
    assert result['state_update_context']['value_relation'] == 'equal'
    assert result['state_update_context']['gaps'] == ['temporal_context_unavailable']


@pytest.mark.anyio
async def test_public_source_full_compact_handle_and_validation(tmp_path, monkeypatch):
    import config
    import server
    from jsonschema import Draft202012Validator
    from src.driver_evidence_codec import expand_driver_result
    from src.source_graph_production import _reset_source_graph_runtime_for_tests
    from tests.native_first_helpers import public
    parser, _, _ = fixture(tmp_path)
    source, log = tmp_path/'dut.sv', tmp_path/'compile.log'
    source.write_text(SOURCE)
    log.write_text(f"Chronologic VCS simulator\nCommand: vcs -sverilog {source} -top t\nParsing design file '{source}'\nTop Level Modules:\n       t\n")
    monkeypatch.setenv('TRACEWEAVE_CONNECTIVITY_ROUTE', 'source_graph')
    monkeypatch.setenv('TRACEWEAVE_AUTO_KDB', '0')
    monkeypatch.setattr(config, 'TRACEWEAVE_CACHE_ROOT', tmp_path/'cache')
    server.reset_session_state()
    _reset_source_graph_runtime_for_tests()
    args = dict(signal_path='t.q', wave_path=parser.file_path, compile_log=str(log))
    state = dict(time_ps='15ps', history_start_ps='0ps')
    try:
        tool = next(t for t in await server.list_tools() if t.name == 'explain_signal_driver')
        validator = Draft202012Validator(tool.inputSchema)
        validator.validate({**args, 'state_observation': state})
        assert not validator.is_valid({**args, 'state_observation': {'time_ps': 15}})
        assert not validator.is_valid({**args, 'state_observation': state, 'check_at_time_ps': 15})
        for request in ({'time_ps': 2, 'history_start_ps': 3}, {'time_ps': True, 'history_start_ps': 0},
                        {'time_ps': '@absent', 'history_start_ps': 0}, {'time_ps': 15}):
            invalid = await public('explain_signal_driver', **args, state_observation=request)
            assert invalid.get('error'), invalid
        baseline = await public('explain_signal_driver', **args)
        assert baseline['driver_status'] == 'resolved' and baseline.get('state_update_context') is None
        result = await public('explain_signal_driver', **args, state_observation=state, include_dependencies=True)
        context = result['state_update_context']
        assert context['computed_value'] == context['actual_state']['value'] == '000', result
        assert context['artifact_sha256'] and context['wave_identity_sha256']
        assert context['backend'] == result['backend_status']['actual_backend'] == 'source_graph'
        assert context['status'] == 'observed' and not context['gaps']
        prepared = await public('explain_signal_driver', signal_path='t.q', wave_path=parser.file_path,
            design_handle=result['native_route']['source_design_handle'], state_observation=state)
        assert prepared['state_update_context'] == context
        compact = await public('explain_signal_driver', **args, state_observation=state, output_format='compact')
        assert expand_driver_result(compact)['state_update_context'] == context
    finally:
        server.reset_session_state()
        _reset_source_graph_runtime_for_tests()


def test_fst_and_vcd_agree_on_prior_computed_and_actual_state(tmp_path):
    from tests.fst_analysis_fixture import write_pair
    from src.fst_parser import FSTParser
    declarations = [(n, w, 'wire', 'input', None) for n, w in
                    [('clk', 1), ('rst', 1), ('en', 1), ('d [7:0]', 8), ('q [2:0]', 3)]]
    rows = [(0, 'clk', '0'), (0, 'rst', '0'), (0, 'en', '1'), (0, 'd [7:0]', '00001000'),
            (0, 'q [2:0]', '000'), (10, 'clk', '1'), (15, 'clk', '0')]
    fst, vcd = write_pair(tmp_path, declarations, rows, end=20)
    backend = project(SOURCE.replace('module t(', 'module top('))
    step = backend.get_dynamic_step('top.q')
    results = [run(p, step, backend, at=15, start=0) for p in (FSTParser(str(fst)), VCDParser(str(vcd)))]
    for result in results:
        assert result['status'] == 'observed' and result['trigger_time_ps'] == 10
        assert result['previous_state']['value'] == result['computed_value'] == result['actual_state']['value'] == '000'


RTL = '''`timescale 1ns/1ps
module state_dut(input logic clk,rst,en, input logic [7:0] d,
                 output logic [2:0] narrow, output logic [7:0] wide);
  always @(posedge clk) if(rst) begin narrow<=0; wide<=0; end
                       else if(en) begin narrow<=d; wide<=d; end
endmodule
module tb;
  logic clk=0, rst=1, en=1;
  logic [7:0] d=8;
  wire [2:0] narrow;
  wire [7:0] wide;
  state_dut dut(.*);
  always #5 clk=~clk;
  initial begin
    $dumpfile("trace.vcd"); $dumpvars(0,tb);
    #8 rst=0;
    #10 en=0;
    #14 $finish;
  end
endmodule'''


def real_design():
    from scripts.test_fixtures import current_cache
    return current_cache().vcs_design('state-observation', {'dut.sv': RTL}, 'tb', simulate=True, kdb=True)


@pytest.mark.eda_integration
def test_real_rtl_vcd_and_fsdb_record_truncation_and_persistence(require_fsdb_runtime):
    import os
    from scripts.test_fixtures import current_cache, identity, run as build_command
    from src.fsdb_parser import FSDBParser
    design = real_design()
    converter = Path(os.environ['VERDI_HOME'])/'bin/vcd2fsdb'
    wave = current_cache().get('state-observation-wave', identity([design/'trace.vcd', converter]),
        lambda directory: build_command([converter, design/'trace.vcd', '-seq_num', '-o', directory/'trace.fsdb'], directory, timeout=30))
    backend = project(RTL)
    native = FSDBParser(str(wave/'trace.fsdb'))
    try:
        for signal, expected in [('tb.dut.narrow', '000'), ('tb.dut.wide', '00001000')]:
            step = backend.get_dynamic_step(signal)
            for at in (17000, 27000):
                results = [run(p, step, backend, at=at, start=8000) for p in
                           (VCDParser(str(design/'trace.vcd')), native)]
                for result in results:
                    assert result['computed_value'] == result['actual_state']['value'] == expected, result
                    assert result['trigger_time_ps'] == (15000 if at == 17000 else 25000)
                    assert result['action'] == ('assign' if at == 17000 else 'hold')
                assert results[0]['gaps'] == results[1]['gaps']
        assert not native._transition_group_active
    finally:
        native.close()


@pytest.mark.eda_integration
def test_real_native_public_state_keeps_timing_limit(require_fsdb_runtime):
    import sys
    from scripts.test_fixtures import run as build_command
    design = real_design()
    script = '''import asyncio,json,sys
from pathlib import Path
from tests.native_first_helpers import public
async def main():
    d=Path(sys.argv[1])
    for signal,expected in [('tb.dut.narrow','000'),('tb.dut.wide','00001000')]:
        r=await public('explain_signal_driver',signal_path=signal,wave_path=str(d/'trace.vcd'),
            compile_log=str(d/'compile.log'),top_hint='tb',
            state_observation=dict(time_ps=27000,history_start_ps=18000))
        s=r['state_update_context']
        assert r['backend_status']['actual_backend']==s['backend']=='verdi_npi',r
        assert s['actual_state']['value']==expected,r
        assert s['status']=='inconclusive' and 'temporal_context_unavailable' in s['gaps'],r
        assert s['artifact_sha256'],r
        assert r['native_route']['source_context_status']=='not_required',r
    print(json.dumps({'native_state_observations':2}))
asyncio.run(main())
'''
    build_command([sys.executable, '-c', script, design], Path(__file__).resolve().parents[1],
                  timeout=45, label=str(design/'state-public'))
    assert '"native_state_observations": 2' in (design/'state-public.log').read_text()
