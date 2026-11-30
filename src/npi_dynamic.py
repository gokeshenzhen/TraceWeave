"""Bounded NPI cell/pin single-step evidence; never a recursive fan-in cone.

Synthetic nets are expanded using NPI's is_generated/is_literal properties.
Real declared nets are observation boundaries, irrespective of their names.
"""
from __future__ import annotations

from dataclasses import asdict
import re

from .cancellation import check_cancelled, OperationCancelled
from .compile_input_capture import CaptureAborted
from .kdb_anchor import KdbBindingChanged
from .dynamic_evidence import DYNAMIC_VERSION, Expr, TRUE, expression_gaps, unsupported_step
from .dynamic_selection import select_expression

_MAX_STATES = 256
_MAX_DEPTH = 32
_MAX_PINS = 64
_SELECT = re.compile(r"(?:\[-?\d+(?::-?\d+)?\]#)?\[-?\d+(?::-?\d+)?\]$")


class ProjectionGap(Exception):
    pass


def query_step(backend, signal: str, *, include_dependency_candidates: bool = False) -> dict:
    _, netlist = backend._npi_modules
    root = backend._resolve_net(netlist, signal)
    if root is None:
        return unsupported_step(signal, "verdi_npi", "signal_path_unresolved_in_npi")
    result = dict(version=DYNAMIC_VERSION, signal=signal, backend="verdi_npi", width=int(root.size()),
                  bits=[], boundary="combinational", complete=False, branches=[], clock=None,
                  gaps=[], sources=[], cross_check=None)
    visited = 0
    active = set()

    def bounded(items):
        if len(items) > _MAX_PINS:
            raise ProjectionGap("driver_set_incomplete")
        return items

    def reference(net):
        width = int(net.size())
        left, right = int(net.left()), int(net.right())
        if not 1 <= width <= 4096 or abs(left-right)+1 != width:
            raise ProjectionGap('dynamic_bit_mapping_unavailable')
        bits = tuple(range(left, right + (-1 if left > right else 1), -1 if left > right else 1))
        base = _SELECT.sub("", net.full_name())
        declaration = netlist.get_net(base)
        if declaration is None:
            raise ProjectionGap("signal_declaration_unavailable")
        dl, dr = int(declaration.left()), int(declaration.right())
        if abs(dl-dr) >= 4096:
            raise ProjectionGap('dynamic_expression_limit')
        declared = tuple(range(dl, dr + (-1 if dl > dr else 1), -1 if dl > dr else 1))
        return Expr("signal", width, signal=base, bits=bits, declared_bits=declared,
                    signed=bool(net.is_signed()))

    def drivers(net, depth):
        original = bounded(net.driver_list() or [])
        # Preserve the normal tool's original-driver vs own-load alias guard.
        loads = [pin.full_name() for pin in bounded(net.load_list() or [])]
        pairs = [(d, backend._format_driver(d)) for d in original]
        formatted = [f for _, f in pairs if f is not None]
        if formatted:
            verdict = backend._loadcheck_head(formatted, loads)
            if verdict == "testbench":
                from .verdi_npi_backend import _testbench_verdict
                result["cross_check"] = _testbench_verdict(formatted[0])
                raise ProjectionGap("testbench_driven")
        from .verdi_npi_backend import _norm_raw
        own_loads = {_norm_raw(name) for name in loads}
        genuine = [d for d, f in pairs if f is not None and f.get("driver_kind") != "initial"
                   and _norm_raw(f.get("_npi_raw", "")) not in own_loads]
        # Preserve undecodable native handles as an explicit incompleteness gap.
        if any(f is None for _, f in pairs):
            raise ProjectionGap("driver_set_incomplete")
        # An initial-only declaration has no modeled runtime expression. Keep
        # its explicit native source evidence without promoting initialization
        # to a permanent value, a runtime producer, or a testbench verdict.
        # Only the queried root and a clean, fully decoded inventory qualify;
        # missing/unknown/mixed drivers retain the ordinary fallback behavior.
        if (depth == 0 and pairs and backend.kdb_load_quality == "clean"
            and all(f.get("driver_kind") == "initial"
                    and f.get("source_file")
                    and isinstance(f.get("source_line"), int) and f["source_line"] > 0
                    and f.get("_npi_raw") for _, f in pairs)):
            result["boundary"] = "unsupported"
            result["sources"].extend(dict(
                kind="initial", cell=f["_npi_raw"],
                location=f"{f['source_file']}:{f['source_line']}",
                declaration=result["state"]["signal"],
            ) for _, f in pairs)
        return genuine

    def expand(net, depth=0, force=False):
        nonlocal visited
        check_cancelled()
        visited += 1
        if visited > _MAX_STATES or depth > _MAX_DEPTH:
            raise ProjectionGap("dynamic_expression_limit")
        width = int(net.size())
        if not 1 <= width <= 4096:
            raise ProjectionGap('dynamic_expression_limit')
        if net.is_literal():
            value = str(net.value()).lower()
            if len(value)!=width or any(c not in '01xz' for c in value):
                raise ProjectionGap('literal_type_unresolved')
            return Expr("const", width, value=value, signed=bool(net.is_signed()))
        if net.type() == "npiNlConcatNet":
            names = bounded(net.actual_name_list() or [])
            children = [netlist.get_net(n) for n in names]
            if not children or any(n is None for n in children):
                raise ProjectionGap("dynamic_bit_mapping_unavailable")
            return Expr("concat", width, tuple(expand(n, depth+1) for n in children))
        if not force and not net.is_generated():
            return reference(net)
        key = net.full_name()
        if key in active:
            raise ProjectionGap("combinational_cycle")
        active.add(key)
        try:
            ds = drivers(net, depth)
            if len(ds) != 1:
                raise ProjectionGap("multiple_driver_candidates" if ds else "dynamic_evidence_unavailable")
            pin = ds[0]
            scope = pin.scope_inst()
            if scope is None or scope.inst_type() != "npiNlRTLInst":
                if pin.type() in {"npiNlPort", "npiNlPseudoPort"} and pin.direction() == "npiNlInput" and scope and scope.full_name() == backend._loaded_top:
                    if depth == 0:
                        result["boundary"] = "input"
                    return reference(net)
                other = pin.connected_pin()
                linked = other.connected_net() if other is not None else None
                if linked is None or linked.full_name() == key:
                    raise ProjectionGap("dynamic_evidence_unavailable")
                return expand(linked, depth+1)
            cell_type = scope.cell_type()
            pins = bounded(scope.instport_list() or [])
            outputs = [p.connected_net() for p in pins if p.direction() == "npiNlOutput"]
            outputs = [n for n in outputs if n is not None and
                       _SELECT.sub('', n.full_name()) == _SELECT.sub('', net.full_name())]
            if len(outputs) != 1:
                raise ProjectionGap('dynamic_bit_mapping_unavailable')
            output = outputs[0]
            if output is not None and (int(output.left()), int(output.right()), int(output.size())) != (
                    int(net.left()), int(net.right()), width):
                # A pseudo net may select only part of a generated cell output.
                # Expand the full cell first, then project exact native indices;
                # using the pseudo width as the mux's width selects wrong lanes.
                if _SELECT.sub('', output.full_name()) != _SELECT.sub('', net.full_name()):
                    raise ProjectionGap('dynamic_bit_mapping_unavailable')
                left, right = int(output.left()), int(output.right())
                declared = tuple(range(left, right + (-1 if left > right else 1), -1 if left > right else 1))
                left, right = int(net.left()), int(net.right())
                selected = tuple(range(left, right + (-1 if left > right else 1), -1 if left > right else 1))
                if len(declared) != int(output.size()) or len(selected) != width or not set(selected).issubset(declared):
                    raise ProjectionGap('dynamic_bit_mapping_unavailable')
                return select_expression(expand(output, depth + 1, force=True),
                                         tuple(declared.index(bit) for bit in selected))
            inputs = [p for p in pins if p.direction() == "npiNlInput"]
            result["sources"].append({"cell": scope.full_name(), "kind": cell_type, "location": scope.src_info()})
            def linked(p):
                n = p.connected_net()
                if n is None:
                    raise ProjectionGap("dynamic_bit_mapping_unavailable")
                return expand(n, depth+1)
            if cell_type == "npiNlFlipFlopCell":
                clocks = [p for p in inputs if p.port_type() == "npiNlClockPort"]
                data = [p for p in inputs if p.port_type() == "npiNlDataPort"]
                controls = [p for p in inputs if p.port_type() in {'npiNlAsyncResetPort', 'npiNlAsyncSetPort'}]
                if depth != 0 or len(clocks) != 1 or len(data) != 1 or len(controls) > 2 or len(inputs) != 2 + len(controls):
                    raise ProjectionGap("temporal_context_unavailable")
                edge = {"npiNlRisingActive": "posedge", "npiNlFallingActive": "negedge"}.get(clocks[0].port_state())
                clock = linked(clocks[0])
                if edge is None or clock.op != "signal" or clock.width != 1:
                    raise ProjectionGap("temporal_context_unavailable")
                result.update(boundary="sequential", clock={"expression": asdict(clock), "edge": edge})
                if controls:
                    facts = []
                    for p in controls:
                        control = linked(p)
                        active_value = {'npiNlHighActive': '1', 'npiNlLowActive': '0'}.get(p.port_state())
                        if control.op != 'signal' or control.width != 1 or active_value is None:
                            raise ProjectionGap('temporal_context_unavailable')
                        facts.append(dict(kind='reset' if p.port_type() == 'npiNlAsyncResetPort' else 'set',
                            expression=asdict(control), active_value=active_value,
                            assertion_edge='posedge' if active_value == '1' else 'negedge'))
                    # Native pin kind/polarity does not encode the original
                    # assigned value (including RTL X). Retain observation
                    # targets, never infer a reset-to-zero/set-to-one value.
                    result['async_controls'] = facts
                    # The data pin remains a real observation candidate even
                    # though NPI does not prove the async assigned value.
                    if include_dependency_candidates:
                        result['data_inputs'] = [asdict(linked(data[0]))]
                    result['gaps'].append('temporal_context_unavailable')
                    return Expr('unsupported', width, reason='async_control_value_unmodeled')
                return linked(data[0])
            if cell_type == "npiNlMuxCell":
                controls = [p for p in inputs if p.port_type() == "npiNlControlPort"]
                data = [p for p in inputs if p.port_type() == "npiNlDataPort"]
                if len(controls) != 1 or len(data) != 2 or len(inputs) != 3:
                    raise ProjectionGap("guard_unresolved")
                cond = linked(controls[0])
                annotated = {p.cond_annot(): p for p in data}
                if cond.width != 1 or set(annotated) != {"1'b1", "1'b0"}:
                    raise ProjectionGap("guard_unresolved")
                operands = []
                for annotation in ("1'b1", "1'b0"):
                    value = linked(annotated[annotation])
                    if value.width < width:
                        raise ProjectionGap('operand_type_unresolved')
                    # A directly assigned narrow output also truncates wider
                    # mux inputs. Keep only the contributing declared bits.
                    operands.append(select_expression(value, tuple(range(value.width - width, value.width))))
                return Expr("mux", width, (cond, *operands))
            ordered = sorted(inputs, key=lambda p: p.port_order() if p.port_order() is not None else -1)
            if [p.port_order() for p in ordered] != list(range(len(inputs))):
                raise ProjectionGap('operand_order_unresolved')
            operands = tuple(linked(p) for p in ordered)
            states = [p.port_state() for p in ordered]
            if any(state not in {'npiNlHighActive','npiNlLowActive'} for state in states):
                raise ProjectionGap('operand_polarity_unresolved')
            logical = {'npiNlLogAndCell':'&&','npiNlLogOrCell':'||','npiNlNotCell':'not'}
            bitwise = {'npiNlAndCell':'&','npiNlOrCell':'|','npiNlXorCell':'^','npiNlXNorCell':'~^',
                       'npiNlNandCell':'&','npiNlNorCell':'|'}
            unary = {'npiNlNegCell':'~','npiNlMinusCell':'u-',
                     'npiNlAndReduCell':'reduce_&','npiNlOrReduCell':'reduce_|',
                     'npiNlXorReduCell':'reduce_^','npiNlNandReduCell':'reduce_~&',
                     'npiNlNorReduCell':'reduce_~|','npiNlXNorReduCell':'reduce_~^'}
            arithmetic = {'npiNlAdderCell':'+','npiNlSubCell':'-','npiNlMulCell':'*',
                          'npiNlDivCell':'/','npiNlModCell':'%','npiNlExpCell':'**',
                          'npiNlShiftLeftCell':'<<','npiNlShiftRightCell':'>>','npiNlSlaCell':'<<<',
                          'npiNlSraCell':'>>>','npiNlGreateCompCell':'>','npiNlGreateEqCompCell':'>=',
                          'npiNlLessCompCell':'<','npiNlLessEqCompCell':'<='}
            # Netlist EqComp loses == versus ===. OpCell also loses its
            # original operation and packed dimensions. Let the route restart
            # on Source Graph; pin count and generated names cannot prove it.
            if cell_type in {'npiNlEqCompCell','npiNlNotEqCompCell','npiNlOpCell','npiNlUnsignedCell'}:
                if not include_dependency_candidates:
                    raise ProjectionGap('npi_operator_semantics_unresolved')
                # Input pins still prove candidate dependencies. Retain them
                # without evaluating the lost operator semantics; dynamic
                # tracing keeps the same gap/fallback behavior.
                return Expr('unsupported', width, operands,
                            reason='npi_operator_semantics_unresolved')
            op = logical.get(cell_type) or bitwise.get(cell_type) or unary.get(cell_type) or arithmetic.get(cell_type)
            if cell_type in logical or cell_type in bitwise:
                operands = tuple(Expr('not' if cell_type in logical else '~',
                    1 if cell_type in logical else value.width,(value,),signed=value.signed)
                    if state == 'npiNlLowActive' else value for value,state in zip(operands,states))
            elif any(state != 'npiNlHighActive' for state in states):
                raise ProjectionGap('operand_polarity_unresolved')
            if cell_type in arithmetic and arithmetic[cell_type] not in {'+','*'}:
                # Detailed RTL's order for synthetic operands is extraction
                # order, not a reliable left/right expression ordering.
                if any(p.connected_net().is_generated() for p in ordered):
                    raise ProjectionGap('operand_order_unresolved')
            if cell_type in {'npiNlBufCell','npiNlAssignCell'} and len(operands)==1 and operands[0].width==width:
                return operands[0]
            expected = 1 if cell_type in unary or op=='not' else 2
            if op and len(operands)==expected:
                signed = (operands[0].signed if op in {'<<','>>','<<<','>>>','**'} else
                          all(a.signed for a in operands))
                if op in {'~','u-'} and operands[0].width != width:
                    operands = (Expr('cast',width,(operands[0],),signed=signed),)
                value = Expr(op,width,operands,signed=signed)
                if cell_type in {'npiNlNandCell','npiNlNorCell'}:
                    value = Expr('~',width,(value,),signed=signed)
                return value
            return Expr('unsupported',width,operands,reason='npi_operator_semantics_unresolved')
        finally:
            active.remove(key)

    try:
        state = reference(root)
        result["bits"] = list(state.bits)
        result["state"] = asdict(state)
        value = expand(root, force=True)
        result["gaps"].extend(expression_gaps(value))
        if result["boundary"] != "input":
            result["branches"] = [dict(id="npi_step", guard=asdict(TRUE), value=asdict(value), order=0)]
        if backend.kdb_load_quality != "clean":
            result["gaps"].append("driver_set_incomplete")
        result["complete"] = not result["gaps"]
    except (OperationCancelled, CaptureAborted, KdbBindingChanged, TimeoutError):
        raise
    except ProjectionGap as exc:
        result["gaps"].append(str(exc))
    except Exception:
        result["gaps"].append("npi_dynamic_query_failed")
    result["traversal"] = dict(visited_state_count=visited, state_limit=_MAX_STATES,
                                search_exhaustive=result["complete"], incomplete_reasons=result["gaps"])
    return result


def consumer_candidates(pin, *, limit=32):
    """Resolve this native use to declared output nets, through paired or generated pins."""
    pending = [(pin, None)]
    seen = set()
    rows = []
    gaps = set()

    def enqueue(net, origin):
        handles = net.load_list() or []
        room = max(0, limit - len(seen) - len(pending))
        if len(handles) > room:
            gaps.add("consumer_traversal_limit")
        pending.extend((handle, origin) for handle in reversed(handles[:room]))

    def bits(net):
        left, right = int(net.left()), int(net.right())
        stride = -1 if left > right else 1
        if not 1 <= int(net.size()) == abs(left - right) + 1 <= 4096:
            raise ProjectionGap("dynamic_bit_mapping_unavailable")
        return list(range(left, right + stride, stride))

    while pending:
        check_cancelled()
        current, origin = pending.pop()
        try:
            name = current.full_name()
            key = (name, origin["pin"] if origin else None)
            if key in seen:
                continue
            seen.add(key)
            owner = current.scope_inst()
            if owner is None:
                raise ProjectionGap("consumer_assignment_unresolved")
            if owner.inst_type() != "npiNlRTLInst":
                peer = current.connected_pin()
                net = peer.connected_net() if peer is not None else None
                if net is None:
                    raise ProjectionGap("consumer_port_binding_unresolved")
                enqueue(net, origin)
                continue
            net = current.connected_net()
            if net is None or current.direction() != "npiNlInput":
                raise ProjectionGap("consumer_assignment_unresolved")
            if origin is None:
                role = {"npiNlControlPort": "control", "npiNlClockPort": "clock",
                        "npiNlAsyncResetPort": "reset", "npiNlAsyncSetPort": "set"}.get(current.port_type(), "data")
                origin = dict(pin=name, source=_SELECT.sub("", net.full_name()), source_bits=bits(net), role=role)
                if owner.cell_type() == "npiNlMuxCell" and role == "data":
                    arm = {"1'b1": "true", "1'b0": "false"}.get(current.cond_annot())
                    if not arm:
                        raise ProjectionGap("consumer_mux_arm_unresolved")
                    origin["mux_arm"] = arm
            outputs = owner.instport_list() or []
            if len(outputs) > _MAX_PINS:
                gaps.add("consumer_traversal_limit")
            for other in outputs[:_MAX_PINS]:
                if other.direction() != "npiNlOutput":
                    continue
                target = other.connected_net()
                if target is None:
                    gaps.add("consumer_assignment_unresolved")
                elif target.is_generated():
                    enqueue(target, origin)
                elif len(rows) < limit:
                    rows.append(dict(origin, target=target.full_name(), target_bits=bits(target)))
                else:
                    gaps.add("consumer_traversal_limit")
        except (OperationCancelled, CaptureAborted, KdbBindingChanged, TimeoutError):
            raise
        except ProjectionGap as exc:
            gaps.add(str(exc))
        except (AttributeError, TypeError, RuntimeError, ValueError):
            gaps.add("consumer_assignment_unresolved")
    rows.extend(dict(pin=pin.full_name(), gap=gap) for gap in sorted(gaps))
    return rows
