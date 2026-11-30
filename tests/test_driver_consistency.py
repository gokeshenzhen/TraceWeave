"""A single selected driver is checked against recorded values, not attributed."""
import json
import time
from types import SimpleNamespace

import pytest

from src.driver_consistency import check_driver
from src.schemas import DriverRuntimeCheck
from src.vcd_parser import VCDParser
from tests.test_dynamic_evidence import project

SOURCE = '''module tb(input logic en,busy0,busy1, output wire busy);
assign busy = en ? busy0 : busy1; endmodule'''


def fixture(tmp_path, *, body=None, scale='1ps', omit=None, source=SOURCE, signal='tb.busy'):
    path = tmp_path / 'check.vcd'
    names = [('s', 'en'), ('a', 'busy0'), ('b', 'busy1'), ('q', 'busy')]
    path.write_text(f'$timescale {scale} $end\n$scope module tb $end\n'
        + ''.join(f'$var wire 1 {symbol} {name} $end\n' for symbol, name in names if name != omit)
        + '$upscope $end\n$enddefinitions $end\n'
        + (body or '#0\n1s\n0a\n1b\n0q\n#10\n1q\n#20\n0q\n#30\n0s\n1q\n#40\n'))
    backend = project(source)
    return VCDParser(str(path)), backend.get_dynamic_step(signal), backend


def run(parser, step, backend, **kwargs):
    result = check_driver(step, parser, engine=backend._entry.query_engine, **kwargs)
    DriverRuntimeCheck.model_validate(result)
    return result


@pytest.mark.parametrize('at,status,expected,actual', [
    (5, 'consistent', '0', '0'), (15, 'inconsistent', '0', '1'),
    (25, 'consistent', '0', '0'), (35, 'consistent', '1', '1')])
def test_mux_compares_active_branch_and_keeps_actual_dependencies(tmp_path, at, status, expected, actual):
    parser, step, backend = fixture(tmp_path)
    result = run(parser, step, backend, at=at)
    assert result['status'] == status and not result['gaps']
    assert result['expected_value'] == expected and result['actual_value'] == actual
    assert {d['signal'] for d in result['dependencies']} == {'tb.en', 'tb.busy0' if at < 30 else 'tb.busy1'}
    assert 'force' not in json.dumps(result) and 'deposit' not in json.dumps(result)


def test_same_timestamp_difference_is_visible_with_scheduling_gap(tmp_path):
    parser, step, backend = fixture(tmp_path)
    result = run(parser, step, backend, at=10)
    assert result['status'] == 'inconclusive' and result['value_relation'] == 'different'
    assert result['expected_value'] == '0' and result['actual_value'] == '1'
    assert 'sampling_order_unresolved' in result['gaps']
    before = run(parser, step, backend, at=10, phase='before')
    assert before['status'] == 'consistent' and before['actual_value'] == '0'
    assert before['sample_relation'] == 'strict_before'


def test_partial_driver_inventory_never_becomes_a_complete_verdict(tmp_path):
    parser, step, backend = fixture(tmp_path)
    step = {**step, 'complete': False, 'gaps': ['multiple_driver_candidates']}
    result = run(parser, step, backend, at=15)
    assert result['status'] == 'inconclusive' and result['value_relation'] == 'different'
    assert 'driver_set_incomplete' in result['gaps'] and 'multiple_driver_candidates' in result['gaps']


@pytest.mark.parametrize('at,relation', [(5, 'equal'), (15, 'different')])
@pytest.mark.parametrize('phase', ['before', 'after'])
def test_native_complete_logical_step_does_not_prove_zero_delay(tmp_path, at, relation, phase):
    parser, step, backend = fixture(tmp_path)
    native = {**step, 'backend': 'verdi_npi'}
    result = run(parser, native, backend, at=at, phase=phase)
    assert result['status'] == 'inconclusive' and result['value_relation'] == relation
    assert result['gaps'] == ['temporal_context_unavailable']
    assert native['complete'] and not native['gaps']
    assert run(parser, step, backend, at=at, phase=phase)['status'] != 'inconclusive'


def test_missing_active_input_is_distinct_from_missing_inactive_input(tmp_path):
    parser, step, backend = fixture(tmp_path, omit='busy1')
    assert run(parser, step, backend, at=5)['status'] == 'consistent'
    parser, step, backend = fixture(tmp_path, omit='busy0')
    result = run(parser, step, backend, at=5)
    assert result['status'] == 'inconclusive' and 'signal_not_dumped' in result['gaps']
    assert result['expected_value'] is None and result['actual_value'] == '0'


def test_unknown_and_outside_recording_remain_unresolved(tmp_path):
    parser, step, backend = fixture(tmp_path, body='#0\n1s\nxa\n1b\n0q\n#20\n')
    result = run(parser, step, backend, at=5)
    assert result['status'] == 'inconclusive' and result['expected_value'] == 'x'
    assert result['value_relation'] == 'unknown' and 'value_unknown' in result['gaps']
    outside = run(parser, step, backend, at=30)
    assert outside['status'] == 'inconclusive' and 'outside_recorded_range' in outside['gaps']


def test_raw_subps_history_does_not_make_stable_sample_ambiguous(tmp_path):
    parser, step, backend = fixture(tmp_path, scale='100fs',
        body='#0\n1s\n0a\n1b\n0q\n#5\n1q\n#40\n0q\n#60\n')
    result = run(parser, step, backend, at=2)
    assert result['status'] == 'inconsistent'
    assert result['time_fs'] == 2000 and not result['gaps']


def test_register_checks_are_explicitly_unsupported(tmp_path):
    parser, step, backend = fixture(tmp_path, source='''module tb(input logic en,busy0,busy1,
        output logic busy); always_ff @(posedge en) busy <= busy0; endmodule''')
    result = run(parser, step, backend, at=5)
    assert result['status'] == 'unsupported' and result['events_read'] == 0
    assert 'combinational_driver_required' in result['gaps']


def test_explicit_assignment_delay_cannot_be_claimed_as_zero_delay_logic(tmp_path):
    parser, step, backend = fixture(tmp_path, source=SOURCE.replace('assign busy', 'assign #2 busy'))
    result = run(parser, step, backend, at=15)
    assert result['status'] == 'inconclusive'
    assert 'temporal_context_unavailable' in result['gaps']


@pytest.mark.parametrize('declaration', [
    'wire #2 delayed; assign delayed=en?busy0:busy1;',
    'wire #2 delayed=en?busy0:busy1;'])
def test_explicit_net_delay_remains_a_temporal_gap(tmp_path, declaration):
    parser, step, backend = fixture(tmp_path, source=f'''module tb(input logic en,busy0,busy1, output busy);
        {declaration} assign busy=delayed; endmodule''', signal='tb.delayed')
    result = run(parser, step, backend, at=15)
    assert result['status'] == 'inconclusive'
    assert 'temporal_context_unavailable' in result['gaps']


def test_ordered_selection_and_ascending_declarations(tmp_path):
    backend = project('module tb(input logic [0:3] a, output wire [0:3] y); assign y=~a; endmodule')
    path = tmp_path / 'bits.vcd'
    path.write_text('$timescale 1ps $end\n$scope module tb $end\n'
        '$var wire 4 a a [0:3] $end\n$var wire 4 y y [0:3] $end\n$upscope $end\n'
        '$enddefinitions $end\n#0\nb1010 a\nb0101 y\n#10\n')
    step = backend.get_dynamic_step('tb.y[2:3]')
    result = run(VCDParser(str(path)), step, backend, at=5)
    assert result['status'] == 'consistent', result
    assert result['target']['bits'] == [2, 3]
    assert result['actual_value'] == result['expected_value'] == '01'


def test_deadline_and_cancellation_are_not_clean_results(tmp_path, monkeypatch):
    from src.cancellation import OperationCancelled
    import src.driver_consistency as consistency
    parser, step, backend = fixture(tmp_path)
    with pytest.raises(TimeoutError):
        run(parser, step, backend, at=5, deadline=time.monotonic() - 1)
    def cancel():
        raise OperationCancelled()
    monkeypatch.setattr(consistency, 'check_cancelled', cancel)
    with pytest.raises(OperationCancelled):
        run(parser, step, backend, at=5)


def test_identity_change_during_check_is_not_published(tmp_path, monkeypatch):
    from src.scope_metadata import ScopeIdentityChanged
    import src.driver_consistency as consistency
    parser, step, backend = fixture(tmp_path)
    original = consistency.PointReader.sample
    def mutate(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        from pathlib import Path
        with Path(parser.file_path).open('a') as output:
            output.write('#50\n')
        return result
    monkeypatch.setattr(consistency.PointReader, 'sample', mutate)
    with pytest.raises(ScopeIdentityChanged):
        run(parser, step, backend, at=5)


@pytest.mark.anyio
async def test_opt_in_shares_semantic_query_and_preserves_default_cost(tmp_path, monkeypatch):
    import server
    parser, step, source = fixture(tmp_path)
    calls = []
    def query(**kwargs):
        assert not server._FSDB_WAVE_LOCK.locked()
        calls.append(kwargs)
        return step
    backend = SimpleNamespace(name='source_graph', get_dynamic_step=query, _entry=source._entry)
    monkeypatch.setattr(server, '_get_parser', lambda _: parser)
    args = dict(signal_path='tb.busy', wave_path=parser.file_path, compile_log='unused')
    result = dict(backend='source_graph', driver_status='resolved')
    await server._attach_driver_dependencies(result, backend, args, 'vcs')
    assert calls == [] and 'runtime_check' not in result
    await server._attach_driver_dependencies(result, backend,
        {**args, 'check_at_time_ps': 15, 'include_dependencies': True}, 'vcs')
    assert len(calls) == 1
    assert result['runtime_check']['status'] == 'inconsistent'
    assert result['dependency_context']['active_branch'] == 'not_evaluated'
    step['backend'] = 'verdi_npi'
    await server._attach_driver_dependencies(result, backend, {**args, 'check_at_time_ps': 15}, 'vcs')
    assert result['backend'] == 'source_graph'
    assert result['runtime_check']['status'] == 'unsupported'


@pytest.fixture
def anyio_backend():
    return 'asyncio'


@pytest.mark.anyio
@pytest.mark.parametrize('rtl', [SOURCE, '''module tb(input logic en,busy0,busy1, output busy);
    wire busy = en ? busy0 : busy1; endmodule'''], ids=['assign', 'net_initializer'])
async def test_public_source_route_full_compact_and_native_validation(tmp_path, monkeypatch, rtl):
    import config
    import server
    from jsonschema import Draft202012Validator
    from src.driver_evidence_codec import expand_driver_result
    from src.source_graph_production import _reset_source_graph_runtime_for_tests
    from tests.native_first_helpers import public
    parser, _, _ = fixture(tmp_path)
    source, log = tmp_path / 'dut.sv', tmp_path / 'compile.log'
    source.write_text(rtl)
    log.write_text(f'Chronologic VCS simulator\nCommand: vcs -sverilog {source} -top tb\n'
                   f"Parsing design file '{source}'\nTop Level Modules:\n       tb\n")
    monkeypatch.setenv('TRACEWEAVE_CONNECTIVITY_ROUTE', 'source_graph')
    monkeypatch.setenv('TRACEWEAVE_AUTO_KDB', '0')
    monkeypatch.setattr(config, 'TRACEWEAVE_CACHE_ROOT', tmp_path / 'cache')
    server.reset_session_state()
    _reset_source_graph_runtime_for_tests()
    args = dict(signal_path='tb.busy', wave_path=parser.file_path, compile_log=str(log))
    try:
        tools = {t.name: t for t in await server.list_tools()}
        validator = Draft202012Validator(tools['explain_signal_driver'].inputSchema)
        validator.validate({**args, 'check_at_time_ps': '15ps'})
        assert not validator.is_valid({**args, 'check_sample_phase': 'before'})
        baseline = await public('explain_signal_driver', **args)
        assert baseline['driver_status'] == 'resolved', baseline
        assert baseline.get('runtime_check') is None, baseline
        checked = await public('explain_signal_driver', **args, check_at_time_ps='15ps')
        # The archived full design covers every writer in this fixture.
        assert checked['runtime_check']['value_relation'] == 'different'
        assert checked['runtime_check']['status'] == 'inconsistent'
        assert not checked['runtime_check']['gaps']
        assert checked['backend_status']['actual_backend'] == checked['runtime_check']['backend'] == 'source_graph'
        assert checked['runtime_check']['artifact_sha256']
        assert checked['native_route']['source_context_status'] == 'reused'
        prepared = await public('explain_signal_driver', signal_path='tb.busy', wave_path=parser.file_path,
            design_handle=checked['native_route']['source_design_handle'], check_at_time_ps=15)
        assert prepared['runtime_check']['value_relation'] == 'different', prepared
        assert prepared['runtime_check']['expected_value'] == '0' and prepared['runtime_check']['actual_value'] == '1'
        compact = await public('explain_signal_driver', **args, check_at_time_ps=15, output_format='compact')
        restored = expand_driver_result(compact)
        assert restored['runtime_check'] == checked['runtime_check']
    finally:
        server.reset_session_state()
        _reset_source_graph_runtime_for_tests()


def test_wrapper_binding_preserves_source_and_wave_coordinates(tmp_path):
    from src.wave_design_binding import bind_root
    parser, step, backend = fixture(tmp_path)
    from pathlib import Path
    path = Path(parser.file_path)
    path.write_text(path.read_text().replace('$scope module tb $end',
        '$scope module TOP $end\n$scope module tb $end').replace('$upscope $end',
        '$upscope $end\n$upscope $end'))
    parser = VCDParser(str(path))
    binding = bind_root(parser, 'TOP.tb.busy', dict(simulator='verilator', top_modules=['tb']))
    result = run(parser, step, backend, at=15, binding=binding)
    assert result['status'] == 'inconsistent'
    assert result['target']['signal'] == 'tb.busy' and result['target']['wave_signal'] == 'TOP.tb.busy'
    assert all(d['signal'].startswith('tb.') and d['wave_signal'].startswith('TOP.tb.')
               for d in result['dependencies'])


def test_output_limit_is_display_only_and_read_limit_is_analysis_gap(tmp_path, monkeypatch):
    import src.driver_consistency as consistency
    parser, step, backend = fixture(tmp_path)
    monkeypatch.setitem(consistency.LIMITS, 'dependencies', 1)
    result = run(parser, step, backend, at=15)
    assert result['status'] == 'inconsistent' and result['output_truncated']
    assert len(result['dependencies']) == 1
    monkeypatch.setitem(consistency.LIMITS, 'events', 1)
    limited = run(parser, step, backend, at=15)
    assert limited['status'] == 'inconclusive' and 'driver_check_read_limit' in limited['gaps']


@pytest.mark.anyio
@pytest.mark.parametrize('selector', ['compile_log', 'kdb_only'])
async def test_public_controlled_native_route_accepts_check_without_source_capture(tmp_path, monkeypatch, selector):
    import config
    import server
    from src import connectivity_backend
    from tests.native_first_helpers import NativeControls, project as native_project, public
    parser, step, _ = fixture(tmp_path)
    _, log, kdb = native_project(tmp_path, top='tb')
    controls = NativeControls()
    original = controls.select
    def select(status, *, fallback):
        backend = original(status, fallback=fallback)
        backend.get_dynamic_step = lambda **_: {**step, 'backend': 'verdi_npi'}
        return backend
    monkeypatch.setattr(connectivity_backend, 'select_backend', select)
    monkeypatch.setattr(config, 'TRACEWEAVE_CACHE_ROOT', tmp_path / 'cache')
    monkeypatch.setenv('TRACEWEAVE_CONNECTIVITY_ROUTE', 'auto')
    server.reset_session_state()
    try:
        args = dict(signal_path='tb.busy', wave_path=parser.file_path, check_at_time_ps='15ps',
                    kdb_path=str(kdb), top_hint='tb')
        if selector == 'compile_log':
            args['compile_log'] = str(log)
        result = await public('explain_signal_driver', **args)
        assert result['runtime_check']['status'] == 'inconclusive', result
        assert result['runtime_check']['value_relation'] == 'different', result
        assert result['runtime_check']['gaps'] == ['temporal_context_unavailable'], result
        assert result['native_route']['source_context_status'] == 'not_required'
        assert result['native_route']['metrics']['source_prepare_count'] == 0
    finally:
        server.reset_session_state()


@pytest.mark.parametrize('at,value', [(15000, '00111100'), (25000, '00110011'), (35000, '10101010')])
def test_real_rtl_vcd_and_fsdb_combinational_samples_match(require_fsdb_runtime, at, value):
    import os
    from pathlib import Path
    from scripts.test_fixtures import current_cache, identity, run as build_command
    from src.fsdb_parser import FSDBParser
    base = Path(__file__).parent / 'fixtures/dual_trace_npi/a.sv'
    source = base.read_text().replace('$fsdbDumpfile("trace.fsdb")', '$dumpfile("trace.vcd")').replace('$fsdbDumpvars', '$dumpvars')
    cache = current_cache()
    design = cache.vcs_design('driver-check-rtl', {'dut.sv': source}, 'p4_s2_a_tb', simulate=True, kdb=False)
    converter = Path(os.environ['VERDI_HOME']) / 'bin/vcd2fsdb'
    def convert(directory):
        return build_command([converter, design / 'trace.vcd', '-seq_num', '-o', directory / 'trace.fsdb'],
                             directory, timeout=30)
    wave = cache.get('driver-check-wave', identity([design / 'trace.vcd', converter]), convert)
    backend = project(source)
    step = backend.get_dynamic_step('p4_s2_a_tb.result')
    native = FSDBParser(str(wave / 'trace.fsdb'))
    try:
        results = [run(parser, step, backend, at=at) for parser in
                   (VCDParser(str(design / 'trace.vcd')), native)]
        assert all(result['actual_value'] == result['expected_value'] == value for result in results), results
        assert all(result['value_relation'] == 'equal' for result in results)
        assert results[0]['status'] == results[1]['status']
        assert not native._transition_group_active
    finally:
        native.close()


def test_real_npi_mux_model_matches_three_stable_samples(require_fsdb_runtime):
    import sys
    from pathlib import Path
    from scripts.test_fixtures import current_cache, run as build_command
    base = Path(__file__).parent / 'fixtures/dual_trace_npi/a.sv'
    source = base.read_text().replace('$fsdbDumpfile("trace.fsdb")', '$dumpfile("trace.vcd")').replace('$fsdbDumpvars', '$dumpvars')
    design = current_cache().vcs_design('driver-check-native', {'dut.sv': source},
                                      'p4_s2_a_tb', simulate=True, kdb=True)
    script = '''import json, sys
from src.verdi_npi_backend import VerdiNpiBackend
from src.vcd_parser import VCDParser
from src.driver_consistency import check_driver
step = VerdiNpiBackend().get_dynamic_step('p4_s2_a_tb.result', sys.argv[1],
    top_hint='p4_s2_a_tb', simulator='vcs')
assert step['backend'] == 'verdi_npi' and step.get('complete'), step.get('gaps')
parser = VCDParser(sys.argv[2])
rows = [check_driver(step, parser, at=t) for t in (15000, 25000, 35000)]
assert all(r['value_relation'] == 'equal' for r in rows), rows
assert all(r['status'] == 'inconclusive' and r['gaps'] == ['temporal_context_unavailable'] for r in rows), rows
assert [r['actual_value'] for r in rows] == ['00111100', '00110011', '10101010']
print(json.dumps({'backend': step['backend'], 'checks': len(rows)}))
'''
    build_command([sys.executable, '-c', script, design / 'compile.log', design / 'trace.vcd'],
                  Path(__file__).resolve().parents[1], timeout=30,
                  label=str(design / 'driver-check'))
    assert '"checks": 3' in (design / 'driver-check.log').read_text()


@pytest.mark.parametrize('selector', ['compile_log', 'kdb_only'])
def test_real_npi_public_check_retains_unavailable_delay_context(require_fsdb_runtime, selector):
    import sys
    from pathlib import Path
    from scripts.test_fixtures import current_cache, run as build_command
    source = '''`timescale 1ns/1ps
module tb;
  reg en=0, a=1, b=0;
  wire busy, net_delay, plain;
  assign #2 busy = en ? a : b;
  wire #2 delayed;
  assign delayed = en ? a : b;
  assign net_delay = delayed;
  wire #2 initialized = en ? a : b;
  assign plain = en ? a : b;
  initial begin
    $dumpfile("trace.vcd"); $dumpvars(0, tb);
    #10 en=1;
    #10 en=0;
    #1 $finish;
  end
endmodule'''
    design = current_cache().vcs_design('driver-check-delays', {'dut.sv': source},
                                      'tb', simulate=True, kdb=True)
    script = '''import asyncio, json, sys
from pathlib import Path
import server
from tests.native_first_helpers import public
async def main():
    design = Path(sys.argv[1])
    args = dict(wave_path=str(design / 'trace.vcd'), top_hint='tb')
    if sys.argv[2] == 'compile_log':
        args['compile_log'] = str(design / 'compile.log')
    else:
        args['kdb_path'] = str(design / 'simv.daidir/kdb.elab++')
    rows = []
    for name in ('busy', 'delayed', 'initialized', 'plain'):
        baseline = await public('explain_signal_driver', signal_path='tb.'+name, **args)
        assert baseline['backend_status']['actual_backend'] == 'verdi_npi', baseline
        assert baseline.get('runtime_check') is None, baseline
        for at in (11000, 13000):
            result = await public('explain_signal_driver', signal_path='tb.'+name,
                                  check_at_time_ps=at, **args)
            check = result['runtime_check']
            assert check['backend'] == result['backend_status']['actual_backend'] == 'verdi_npi', result
            assert result['native_route']['source_context_status'] == 'not_required', result
            assert result['native_route']['metrics']['source_prepare_count'] == 0, result
            assert 'expected_value' in check, (name, check)
            assert check['expected_value'] == '1', check
            assert check['actual_value'] == ('0' if at == 11000 and name != 'plain' else '1'), check
            assert check['value_relation'] == ('different' if at == 11000 and name != 'plain' else 'equal'), check
            assert check['status'] == 'inconclusive', check
            assert check['gaps'] == ['temporal_context_unavailable'], check
            rows.append(check)
    print(json.dumps({'checks': len(rows)}))
asyncio.run(main())
'''
    build_command([sys.executable, '-c', script, design, selector],
                  Path(__file__).resolve().parents[1], timeout=45,
                  label=str(design / ('check-' + selector)))
    assert '"checks": 8' in (design / ('check-' + selector + '.log')).read_text()


def test_fst_point_check_matches_vcd_and_labels_state_observations(tmp_path):
    from tests.fst_analysis_fixture import write_pair
    from src.fst_parser import FSTParser
    backend = project(SOURCE.replace('module tb', 'module top'))
    declarations = [(name, 1, 'wire', 'input', None) for name in ('en', 'busy0', 'busy1', 'busy')]
    fst, vcd = write_pair(tmp_path, declarations,
        [(0, 'en', '1'), (0, 'busy0', '0'), (0, 'busy1', '1'), (0, 'busy', '0'), (10, 'busy', '1')], end=40)
    step = backend.get_dynamic_step('top.busy')
    results = [run(parser, step, backend, at=15) for parser in (FSTParser(str(fst)), VCDParser(str(vcd)))]
    assert all(r['status'] == 'inconsistent' and r['value_relation'] == 'different' for r in results), results
    assert all(d['value_origin_kind'] in {'initial_state', 'transition'} for r in results for d in r['dependencies'])


def fst_recovery_fixture(tmp_path, *, restore=125, omit=None, activity=((100, 0), (120, 1))):
    from tests.fst_fixture import write_fst
    from src.fst_parser import FSTParser
    backend = project(SOURCE.replace('module tb', 'module top'))
    names = ('en', 'busy0', 'busy1', 'busy')
    rows = [(0, name, '0') for name in names]
    # Only the active branch and target have fresh observations after resume.
    rows += [(restore, name, '1') for name in ('en', 'busy0', 'busy') if name != omit]
    path = write_fst(tmp_path / 'resume.fst', rows, scale=-13, end=200, activity=activity,
                     declarations=[(name, 1, 'wire', 'input', None) for name in names])
    return FSTParser(str(path)), backend.get_dynamic_step('top.busy'), backend


@pytest.mark.parametrize('phase', ['before', 'after'])
@pytest.mark.parametrize('page_size', [1, 1024])
def test_fst_driver_check_keeps_fresh_subps_observations(tmp_path, monkeypatch, phase, page_size):
    from contextlib import contextmanager
    from src.fst_parser import FSTParser
    original = FSTParser._event_pages
    @contextmanager
    def pages(self, *args, **kwargs):
        with original(self, *args, **{**kwargs, 'max_events': page_size}) as reader:
            yield reader
    monkeypatch.setattr(FSTParser, '_event_pages', pages)
    parser, step, backend = fst_recovery_fixture(tmp_path)
    direct = parser.get_value_at_time('top.busy', 13)
    assert direct['value']['bin'] == '1' and direct['fst_reading']['coverage_status'] == 'complete'
    result = run(parser, step, backend, at=13, phase=phase)
    assert result['status'] == 'consistent' and not result['gaps'], result
    assert result['expected_value'] == result['actual_value'] == '1'
    assert {d['signal'] for d in result['dependencies']} == {'top.en', 'top.busy0'}
    assert all(d['value_origin_time_fs'] == 12500 for d in result['dependencies'])
    assert parser._active_batch is None


@pytest.mark.parametrize('at,phase,reason', [
    (10, 'before', None), (10, 'after', 'dump_inactive'),
    (12, 'before', 'dump_inactive'), (12, 'after', 'unrecorded_after_dump_resume'),
    (13, 'before', 'unrecorded_after_dump_resume'), (13, 'after', 'sampling_order_unresolved')])
def test_fst_driver_check_respects_gap_end_and_sampling_phase(tmp_path, at, phase, reason):
    parser, step, backend = fst_recovery_fixture(tmp_path, restore=130)
    result = run(parser, step, backend, at=at, phase=phase)
    if reason is None:
        assert result['status'] == 'consistent' and not result['gaps'], result
        assert result['expected_value'] == result['actual_value'] == '0'
    elif reason == 'sampling_order_unresolved':
        assert result['status'] == 'inconclusive' and result['gaps'] == [reason], result
        assert result['expected_value'] == result['actual_value'] == '1'
        assert result['value_relation'] == 'equal'
    else:
        assert result['status'] == 'inconclusive' and reason in result['gaps'], result
        assert result['expected_value'] is result['actual_value'] is None


@pytest.mark.parametrize('omit', ['busy0', 'busy'])
def test_fst_recovery_is_per_signal_and_requires_a_fresh_observation(tmp_path, omit):
    parser, step, backend = fst_recovery_fixture(tmp_path, omit=omit)
    result = run(parser, step, backend, at=13)
    assert result['status'] == 'inconclusive' and 'unrecorded_after_dump_resume' in result['gaps']
    assert result['expected_value'] == (None if omit == 'busy0' else '1')
    assert result['actual_value'] == (None if omit == 'busy' else '1')


def test_fst_new_gap_invalidates_previously_recovered_driver_values(tmp_path):
    parser, step, backend = fst_recovery_fixture(tmp_path,
        activity=((100, 0), (120, 1), (135, 0), (140, 1)))
    assert run(parser, step, backend, at=13)['status'] == 'consistent'
    result = run(parser, step, backend, at=15)
    assert result['status'] == 'inconclusive' and 'unrecorded_after_dump_resume' in result['gaps']
    assert result['expected_value'] is result['actual_value'] is None


@pytest.mark.anyio
async def test_cancelled_check_waiter_never_touches_parser(tmp_path, monkeypatch):
    import asyncio
    import server
    parser, step, source = fixture(tmp_path)
    backend = SimpleNamespace(name='source_graph', _entry=source._entry, get_dynamic_step=lambda **_: step)
    reads = []
    def get_parser(path):
        reads.append(path)
        return parser
    monkeypatch.setattr(server, '_get_parser', get_parser)
    lock = server._wave_locks_for([parser.file_path])[0]
    lock.acquire()
    task = asyncio.create_task(server._attach_driver_dependencies(
        dict(driver_status='resolved'), backend,
        dict(signal_path='tb.busy', compile_log='unused', wave_path=parser.file_path, check_at_time_ps=15), 'vcs'))
    try:
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        lock.release()
    await asyncio.sleep(0.25)
    assert reads == []


@pytest.mark.anyio
async def test_optional_check_failure_preserves_completed_dependency_inventory(tmp_path, monkeypatch):
    import server
    import src.driver_consistency as consistency
    parser, step, source = fixture(tmp_path)
    backend = SimpleNamespace(name='source_graph', _entry=source._entry, get_dynamic_step=lambda **_: step)
    monkeypatch.setattr(server, '_get_parser', lambda _: parser)
    def timeout(*args, **kwargs):
        raise TimeoutError('controlled timeout')
    monkeypatch.setattr(consistency, 'check_driver', timeout)
    result = dict(driver_status='resolved', backend='source_graph', traversal=None)
    await server._attach_driver_dependencies(result, backend,
        dict(signal_path='tb.busy', compile_log='unused', wave_path=parser.file_path,
             check_at_time_ps=15, include_dependencies=True), 'vcs')
    assert result['backend'] == 'source_graph' and result['driver_status'] == 'resolved'
    assert result['dependency_context']['dependencies'] and result['dependency_context']['complete']
    assert result['runtime_check']['status'] == 'inconclusive'
    assert result['runtime_check']['gaps'] == ['driver_check_timeout']
