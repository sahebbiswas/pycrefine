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

The receiver may also span a control-flow join, because the marker is
emitted before the whole receiver expression: ``del (a if c else b).attr``
and ``del (a or b).attr`` put jumps between the marker and the
``STORE_ATTR``, and the receiver reaches the store along more than one
path. Those are recognised by walking the control-flow graph backwards
from the store, accounting for the stack slots each path still owes, and
requiring every path to arrive at the same marker with nothing left
owing. The compiler may also copy the store into a branch
(``del (a if c else b or a).attr`` stores in both arms), so one marker
can feed several stores: a marker is only removed when every path out
of it ends at a store proven to delete through it, and all of those
stores are rewritten together. Anything that cannot be proven that way
(an instruction the walk does not model, a cycle, a path that leaves the
receiver, a second marker) is left alone.
"""
from dataclasses import replace
from typing import Dict, List, Optional, Set, Tuple

from ..instructions import BytecodeInstruction
from ..opcodes.decode import stack_effect

# Opcodes a receiver expression is built from, by how many items they push.
# Everything else (stores, jumps, stack shuffling) ends the scan: the
# marker is then not where a deletion would put it.
_PUSH_ONE = ("BINARY_", "BUILD_", "CALL", "COMPARE_OP", "CONTAINS_OP",
             "CONVERT_VALUE", "COPY", "DICT_MERGE", "IS_OP", "LIST_EXTEND",
             "LOAD_", "PUSH_NULL", "SET_UPDATE", "TO_BOOL", "UNARY_")

# The jumps a conditional or short-circuit receiver is built from, and the
# other instructions whose argument names a code offset. A backward jump is
# never part of a receiver expression, so it is not crossed, but a jump
# landing on a removed marker still has to be retargeted.
_CONDITIONAL_JUMPS = ("POP_JUMP_IF_FALSE", "POP_JUMP_IF_TRUE",
                      "POP_JUMP_IF_NONE", "POP_JUMP_IF_NOT_NONE",
                      "JUMP_IF_FALSE", "JUMP_IF_TRUE",
                      "JUMP_IF_NONE", "JUMP_IF_NOT_NONE")
_UNCONDITIONAL_JUMPS = ("JUMP", "JUMP_FORWARD", "JUMP_NO_INTERRUPT")
_OFFSET_OPS = ("FOR_ITER", "SEND", "SETUP_CLEANUP", "SETUP_FINALLY",
               "SETUP_WITH", "END_ASYNC_FOR")
# Instructions that do not fall through to the next one.
_NO_FALLTHROUGH = _UNCONDITIONAL_JUMPS + (
    "JUMP_BACKWARD", "JUMP_BACKWARD_NO_INTERRUPT",
    "RETURN_VALUE", "RETURN_CONST", "RAISE_VARARGS", "RERAISE")
# Bound on the backward walk, so a store that is not a deletion cannot make
# it wander the whole code object: a receiver expression is far smaller.
_MAX_WALK_STATES = 8192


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


def _net(ins: BytecodeInstruction, version: Tuple[int, int]) -> Optional[int]:
    """Net stack effect of *ins*, or None when it is not known exactly."""
    try:
        return stack_effect(version, ins.opname, ins.arg)
    except ValueError:
        if ins.arg is not None:
            return None
        return _pushes(ins)     # a synthetic load (normalised common constant)


def _marker_before(body: List[BytecodeInstruction], end: int,
                   version: Tuple[int, int]) -> Optional[int]:
    """Index of the marker before the straight-line receiver ending at *end*."""
    need = 1
    j = end - 1
    while j >= 0 and need > 0:
        if _pushes(body[j]) is None:
            return None
        net = _net(body[j], version)
        if net is None:
            return None
        need -= net
        j -= 1
    if need == 0 and j >= 0 and body[j].opname == "PUSH_NULL":
        return j
    return None


def _has_offset_arg(ins: BytecodeInstruction) -> bool:
    """Whether *ins*'s argval names a code offset (a jump or handler)."""
    return "JUMP" in ins.opname or ins.opname in _OFFSET_OPS


def _successors(body: List[BytecodeInstruction], index: int,
                by_offset: Dict[int, int],
                store_offset: Optional[int] = None) -> List[int]:
    """Points control can reach from ``body[index]``.

    A point is the position before an instruction. When *store_offset* is
    given, that offset is the point ``len(body)`` (the store just past the
    prefix being walked); -1 is anywhere outside the known body.
    """
    ins = body[index]
    points = []
    if ins.opname not in _NO_FALLTHROUGH:
        points.append(index + 1)
    if _has_offset_arg(ins) and isinstance(ins.argval, int):
        if store_offset is not None and ins.argval == store_offset:
            points.append(len(body))
        elif ins.argval in by_offset:
            points.append(by_offset[ins.argval])
        else:
            points.append(-1)
    return points


def _crossable(ins: BytecodeInstruction, any_copy: bool = False) -> bool:
    """Whether a walk may account for *ins* by stack effect alone.

    Expression instructions and the receiver's own jumps qualify; anything
    that shuffles the stack (``SWAP``, ``COPY`` of a deeper slot) or has a
    side effect on it beyond popping its operands does not, because slot
    counting alone could then mistake which slot the marker is. The
    straight-line scan has always accepted any ``COPY``, so the forward
    check for a marker proven that way keeps accepting it (*any_copy*).
    """
    if ins.opname in _CONDITIONAL_JUMPS + _UNCONDITIONAL_JUMPS:
        return True
    if ins.opname in ("NOT_TAKEN", "POP_TOP"):
        return True
    if ins.opname == "COPY":
        return any_copy or ins.arg == 1     # short-circuit tests copy the top
    return _pushes(ins) is not None


def _prefix_predecessors(body: List[BytecodeInstruction],
                         end: int) -> Dict[int, List[int]]:
    """Predecessor instruction indices by point, for the prefix before *end*."""
    prefix = body[:end]
    by_offset = {ins.offset: i for i, ins in enumerate(prefix)}
    predecessors: Dict[int, List[int]] = {}
    for index in range(end):
        for point in _successors(prefix, index, by_offset, body[end].offset):
            if point >= 0:
                predecessors.setdefault(point, []).append(index)
    return predecessors


def _marker_before_join(body: List[BytecodeInstruction], end: int,
                        version: Tuple[int, int]) -> Optional[int]:
    """Index of the deletion marker for a receiver spanning a join, if proven.

    Walk backwards from the store at *end* over every predecessor path,
    carrying ``need``: how many of the top stack slots at that point are
    still unaccounted for. The receiver itself is the one slot owed at
    the store; crossing an instruction backwards settles the slots it
    pushed and owes the ones it popped, by its exact net effect. A path
    proves the marker when it arrives just after a ``PUSH_NULL`` owing
    nothing, which puts that NULL directly below the receiver on that
    path. Every path must prove the same marker, and no path may owe a
    negative number of slots (that would mean the marker is not directly
    below the receiver) or cycle.
    """
    predecessors = _prefix_predecessors(body, end)
    markers = set()
    active = set()
    done = set()
    # (point, need, exiting): the exiting entries close a state once every
    # predecessor branch under it has been explored, so meeting a state
    # that is still active is a cycle rather than a shared join.
    stack = [(end, 1, False)]
    while stack:
        point, need, exiting = stack.pop()
        state = (point, need)
        if exiting:
            active.discard(state)
            done.add(state)
            continue
        if state in done:
            continue
        if state in active or need < 0 or len(done) + len(active) > _MAX_WALK_STATES:
            return None
        incoming = predecessors.get(point, [])
        if not incoming:
            return None
        active.add(state)
        stack.append((point, need, True))
        for index in incoming:
            ins = body[index]
            if need == 0 and ins.opname == "PUSH_NULL":
                markers.add(index)
                continue
            if not _crossable(ins):
                return None
            net = _net(ins, version)
            if net is None or need - net < 0:
                return None
            if (index, need - net) not in done:
                stack.append((index, need - net, False))
    if len(markers) != 1:
        return None
    return markers.pop()


def _forward_terminals(body: List[BytecodeInstruction], marker: int,
                       any_copy: bool) -> Optional[Set[int]]:
    """The ``STORE_ATTR`` indices every path out of *marker* ends at.

    None when a path leaves the receiver, loops inside it, or ends
    anywhere else: removing the marker would strand its NULL there.
    """
    by_offset = {ins.offset: i for i, ins in enumerate(body)}
    successors: Dict[int, List[int]] = {}
    reachable: Set[int] = set()
    terminals: Set[int] = set()
    stack = [marker + 1]
    while stack:
        point = stack.pop()
        if point in reachable:
            continue
        if point <= marker or point >= len(body):
            return None
        ins = body[point]
        reachable.add(point)
        if ins.opname == "STORE_ATTR":
            terminals.add(point)
            continue
        if not _crossable(ins, any_copy):
            return None
        points = _successors(body, point, by_offset)
        if -1 in points:
            return None
        successors[point] = points
        stack.extend(points)
    if not terminals or max(reachable) > max(terminals):
        return None
    if not _all_reach_terminals(successors, reachable, terminals):
        return None
    return terminals


def _all_reach_terminals(successors: Dict[int, List[int]], reachable: Set[int],
                         terminals: Set[int]) -> bool:
    """Whether every reachable point can reach a terminal store.

    A path that loops inside the receiver forever still holds the marker,
    so forward reachability alone is not enough.
    """
    predecessors: Dict[int, List[int]] = {}
    for index, points in successors.items():
        for point in points:
            predecessors.setdefault(point, []).append(index)
    can_reach: Set[int] = set()
    stack = list(terminals)
    while stack:
        point = stack.pop()
        for index in predecessors.get(point, []):
            if index not in can_reach:
                can_reach.add(index)
                stack.append(index)
    return reachable - terminals <= can_reach


def _resolve(offset: int, removed: Dict[int, int]) -> int:
    """Follow *offset* past any removed markers to the instruction now there."""
    seen = set()
    while offset in removed and offset not in seen:
        seen.add(offset)
        offset = removed[offset]
    return offset


def _retarget(ins: BytecodeInstruction, removed: Dict[int, int]) -> BytecodeInstruction:
    """Point a jump at the instruction that replaced a removed marker."""
    if _has_offset_arg(ins) and isinstance(ins.argval, int) and ins.argval in removed:
        target = _resolve(ins.argval, removed)
        return replace(ins, argval=target, argrepr=f"to {target}")
    return ins


def _proven_deletions(body: List[BytecodeInstruction],
                      version: Tuple[int, int]) -> Tuple[Set[int], Set[int]]:
    """(store indices, marker indices) of the attribute deletions in *body*."""
    # store index -> (marker index, proven by the straight-line scan)
    claims: Dict[int, Tuple[int, bool]] = {}
    for end, ins in enumerate(body):
        if ins.opname != "STORE_ATTR":
            continue
        marker = _marker_before(body, end, version)
        if marker is not None:
            claims[end] = (marker, True)
        elif (marker := _marker_before_join(body, end, version)) is not None:
            claims[end] = (marker, False)
    stores: Set[int] = set()
    markers: Set[int] = set()
    for marker in {marker for marker, _ in claims.values()}:
        claiming = {end for end, (found, _) in claims.items() if found == marker}
        any_copy = all(claims[end][1] for end in claiming)
        if _forward_terminals(body, marker, any_copy) == claiming:
            stores |= claiming
            markers.add(marker)
    return stores, markers


def normalise_delete_via_store(body: List[BytecodeInstruction],
                               version: Tuple[int, int]) -> List[BytecodeInstruction]:
    """Rewrite 3.16's ``PUSH_NULL; STORE_*`` deletions as ``DELETE_*``."""
    delete_stores, delete_markers = _proven_deletions(body, version)
    out: List[BytecodeInstruction] = []
    out_index: List[int] = []
    removed: Dict[int, int] = {}
    for index, ins in enumerate(body):
        if index in delete_markers:
            continue
        if ins.opname == "CALL_INTRINSIC_2" and ins.arg == 6:
            out.append(replace(ins, opname="SET_ADD", opcode=-1, arg=1,
                               argval=1, argrepr=""))
        elif index in delete_stores:
            out.append(replace(ins, opname="DELETE_ATTR", opcode=-1))
        elif out and out[-1].opname == "PUSH_NULL" and out_index[-1] == index - 1 \
                and ins.opname in ("STORE_FAST", "STORE_NAME",
                                   "STORE_GLOBAL", "STORE_DEREF"):
            marker_ins = out.pop()
            out_index.pop()
            removed[marker_ins.offset] = ins.offset
            out.append(replace(
                ins, opname="DELETE_" + ins.opname[6:], opcode=-1,
                is_jump_target=ins.is_jump_target or marker_ins.is_jump_target,
                starts_line=(ins.starts_line if ins.starts_line is not None
                             else marker_ins.starts_line)))
        else:
            out.append(ins)
        out_index.append(index)
    # A jump to a removed marker lands on the instruction that followed
    # it, which also inherits the marker's jump-target and line marks.
    for marker in delete_markers:
        following = next((pos for pos, index in enumerate(out_index)
                          if index > marker), None)
        if following is None:
            continue
        marker_ins = body[marker]
        removed[marker_ins.offset] = out[following].offset
        out[following] = replace(
            out[following],
            is_jump_target=out[following].is_jump_target or marker_ins.is_jump_target,
            starts_line=(out[following].starts_line
                         if out[following].starts_line is not None
                         else marker_ins.starts_line))
    if removed:
        out = [_retarget(ins, removed) for ins in out]
    return out
