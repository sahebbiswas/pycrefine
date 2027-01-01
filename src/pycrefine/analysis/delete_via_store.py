"""Normalise 3.16 alpha's delete-via-store spelling (#448).

3.16 removed the ``DELETE_*`` opcodes: ``del x`` is ``PUSH_NULL; STORE_*``
and ``del o.p`` is ``PUSH_NULL; <receiver>; STORE_ATTR p``. The prescans
and emission read the old spelling, so the marker is folded back into a
synthetic ``DELETE_*`` here, early, the way common constants are
normalised.

The receiver may be call-computed (``del factory().attr``): the call's own
NULL/call sequence sits between the marker and the ``STORE_ATTR``, so the
marker is found by scanning back over one balanced receiver expression.
Stack effects come from the target version's opcode table
(:func:`pycrefine.opcodes.decode.stack_effect`), so flagged loads
(``LOAD_GLOBAL``/``LOAD_ATTR`` pushing the NULL sentinel beside the
value), ``BUILD_MAP`` consuming two items per entry, and the
argument-dependent ``CALL_KW``/``CALL_FUNCTION_EX`` counts are exact.
"""
from dataclasses import replace
from typing import List, Optional, Tuple

from ..instructions import BytecodeInstruction
from ..opcodes.decode import stack_effect

# Opcodes a receiver expression is built from, by how many items they push.
# Everything else (stores, jumps, stack shuffling) ends the scan: the
# marker is then not where a deletion would put it.
_PUSH_ONE = ("BINARY_", "BUILD_", "CALL", "COMPARE_OP", "CONTAINS_OP",
             "CONVERT_VALUE", "COPY", "DICT_MERGE", "IS_OP", "LIST_EXTEND",
             "LOAD_", "PUSH_NULL", "SET_UPDATE", "TO_BOOL", "UNARY_")


def _pushes(ins: BytecodeInstruction) -> Optional[int]:
    """Items *ins* pushes, or None when it cannot be part of a receiver."""
    name = ins.opname
    if name in ("NOP", "CACHE"):
        return 0
    if not name.startswith(_PUSH_ONE):
        return None
    if name in ("LOAD_GLOBAL", "LOAD_ATTR") and (ins.arg or 0) & 1:
        return 2        # the NULL sentinel beside the value
    if name.startswith("LOAD_") and "_LOAD_" in name:
        return 2        # a fused pair of loads
    return 1


def _marker_before(out: List[BytecodeInstruction],
                   version: Tuple[int, int]) -> Optional[int]:
    """Index of the deletion marker before the receiver ending *out*, if any."""
    need = 1
    j = len(out) - 1
    while j >= 0 and need > 0:
        pushes = _pushes(out[j])
        if pushes is None:
            return None
        try:
            net = stack_effect(version, out[j].opname, out[j].arg)
        except ValueError:
            if out[j].arg is not None:
                return None
            net = pushes    # a synthetic load (normalised common constant)
        need -= net
        j -= 1
    if need == 0 and j >= 0 and out[j].opname == "PUSH_NULL":
        return j
    return None


def normalise_delete_via_store(body: List[BytecodeInstruction],
                               version: Tuple[int, int]) -> List[BytecodeInstruction]:
    """Rewrite 3.16's ``PUSH_NULL; STORE_*`` deletions as ``DELETE_*``."""
    out: List[BytecodeInstruction] = []
    for ins in body:
        if ins.opname == "CALL_INTRINSIC_2" and ins.arg == 6:
            out.append(replace(ins, opname="SET_ADD", opcode=-1, arg=1,
                               argval=1, argrepr=""))
        elif ins.opname == "STORE_ATTR" and (marker := _marker_before(out, version)) is not None:
            del out[marker]
            out.append(replace(ins, opname="DELETE_ATTR", opcode=-1))
        elif out and out[-1].opname == "PUSH_NULL" and ins.opname in (
                "STORE_FAST", "STORE_NAME", "STORE_GLOBAL", "STORE_DEREF"):
            out.pop()
            out.append(replace(ins, opname="DELETE_" + ins.opname[6:], opcode=-1))
        else:
            out.append(ins)
    return out
