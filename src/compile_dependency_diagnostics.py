"""Bounded descriptions of existing compile observations for connectivity users."""
from __future__ import annotations

from .cancellation import check_cancelled


def frontend_dependencies(gaps):
    rows = []
    for gap in gaps:
        check_cancelled()
        code = gap.code.lower()
        if "include" in code:
            kind, needed = "include", "Same-run parent-to-header include record and ordered include directories."
        elif "package" in code or "classorpackage" in code:
            kind, needed = "package", "Same-run ordered compilation units including the defining package."
        elif "unknownmodule" in code or "unknowninstantiation" in code or code == "instance_not_elaborated":
            kind, needed = "module", "Same-run library mapping or compiled definition and elaboration top."
        else:
            continue
        rows.append(dict(kind=kind, diagnostic=gap.message, code=gap.code,
                         file=gap.location.file if gap.location else None,
                         line=gap.location.line if gap.location else None,
                         evidence="source_projection", needed=needed))
        if len(rows) == 24:
            break
    return rows


def replay_evidence(context):
    """Only captured observations enter a receipt or historical archive."""
    record = context.compile_result()
    details = record.get("dependency_observations", {})
    if not details:
        return None
    evidence = record.get("compile_evidence") or {}
    units = evidence.get("ordered_compilation_units") or []
    return dict(**details, unit_order_source=evidence.get("unit_order_source"),
                compilation_unit_count=len(units),
                compilation_unit_sample=[r.get("path") for r in units[:8]],
                command_recorded=bool(record.get("compile_replay_command") or record.get("compile_command")))
