"""Version-neutral control-flow evidence: the input contract for the CFG (#81) and
structured region recovery (#459), provided by #84 and extracted as a pure pass (#120).

Every supported layout (3.9/3.10 ``SETUP_*`` blocks, 3.11+ exception tables, 3.14/3.15
cold handlers) lowers to the same vocabulary: protected intervals with a stable identity,
and edges classified as normal, conditional (with polarity), back, exit, exception or
cleanup. Explicit ``raise`` and bare ``raise`` (re-raise) are distinct exit kinds and are
never collapsed.

This module retains evidence only. It assigns no semantic region ownership -- which
handler section belongs to which try, or whether a jump is a ``break`` or a ``continue``,
is #459's job, performed from this evidence. Accordingly ``ExitKind.BREAK`` and
``ExitKind.CONTINUE`` are part of the vocabulary but are not emitted here: a jump out of
a loop is evidence, its source-level name is ownership. Nothing consumes this yet; it is
shadow analysis with direct tests, so no decompiler output changes. Shadow is not
permanent by default: when #81/#459 consume this evidence for a construct, the
heuristic that construct previously relied on (handler classification windows,
merge-label and suppression sets) is deleted in the same change -- heuristic
retirement is the success criterion (#117 section 9), not the existence of this module.

Reachability is not promised: dead handler copies the compiler emitted are
reported as written. An empty or unconditional-exit try body may leave no
interval at all, on any layout. One shape is layout-dependent by construction:
a bare ``except:`` whose body only exits and a ``finally:`` whose body only
exits share a handler prologue, so their transfer kind differs per layout;
disambiguating them needs the normal-path copy, which is region recovery's
job (#459), not evidence. Input contract: raw decoded instructions for one code object, as ``decode_instructions``
returns them (jump and SETUP arguments already resolved to target offsets in
``argval``), plus the parsed exception table on 3.11+. Not the decompiler's
normalised/renumbered stream: evidence must describe the layout as written, so that
the same source yields the same vocabulary on every version.
"""
from dataclasses import dataclass
from enum import Enum
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .._constants import _EXC_TYPE_EXPR_OPS
from ..instructions import BytecodeInstruction
from .exception_table import ExceptionTableEntry
from .handlers import HandlerClassification, classify_handlers


class EdgeKind(str, Enum):
    """How control reaches an edge's target."""

    NORMAL = "normal"            # fallthrough or an unconditional forward jump
    CONDITIONAL = "conditional"  # taken only when the tested value has the edge's polarity
    BACK = "back"                # unconditional jump to an earlier offset (a loop back-edge)
    EXIT = "exit"                # leaves the code object: return / raise / reraise
    EXCEPTION = "exception"      # a protected interval transferring to its handler entry
    CLEANUP = "cleanup"          # a cleanup handler entry (finally/with/wrapper); its
    # outcome is not part of this edge -- a with/finally handler may suppress, return
    # or raise instead of re-raising, and those exits are their own edges


class ExitKind(str, Enum):
    """The source-level exit an edge serves; raise and reraise are never collapsed."""

    FALLTHROUGH = "fallthrough"
    BREAK = "break"          # vocabulary only here; assigned by region recovery (#459)
    CONTINUE = "continue"    # vocabulary only here; assigned by region recovery (#459)
    RETURN = "return"
    RAISE = "raise"          # explicit ``raise X`` / ``raise X from Y``
    RERAISE = "reraise"      # bare ``raise``, and the compiler's re-raise wrappers


class IntervalSource(str, Enum):
    """Where a protected interval's identity came from in the source layout."""

    EXCEPTION_TABLE = "exception_table"  # 3.11+ ``co_exceptiontable`` entry
    SETUP = "setup"                      # 3.9/3.10 ``SETUP_FINALLY``/``SETUP_EXCEPT``/``SETUP_WITH``


@dataclass(frozen=True)
class ProtectedInterval:
    """One protected range and the handler entry it transfers to.

    ``identity`` is stable within one code object: intervals sharing a handler entry
    (the compiler splits one try body into several table entries, and a SETUP body
    with a branch exit into several protected ranges) keep distinct identities, and
    region recovery groups them by ``handler_target``.

    ``depth`` is the handler stack depth as the layout encodes it -- the exception
    table's own depth on 3.11+, the block-stack position on 3.9/3.10. It is not
    source nesting depth and is not comparable across layouts for a nested try:
    the table gives each instruction only its innermost handler, so an enclosing
    try may have no interval around an inner body. Recovering source nesting from
    this evidence is region recovery's job (#459).
    """

    identity: int
    start: int
    end: int
    handler_target: int
    depth: int
    lasti: bool
    source: IntervalSource


@dataclass(frozen=True)
class EvidenceEdge:
    """One classified transfer of control, with the evidence that produced it."""

    source_offset: int
    target_offset: Optional[int]     # None for exits, which leave the code object
    kind: EdgeKind
    polarity: Optional[bool] = None  # conditional edges: predicate outcome that takes it
    exit_kind: Optional[ExitKind] = None
    interval_identity: Optional[int] = None  # exception/cleanup edges: the interval served
    is_back: bool = False            # conditional edge whose target lies behind its source


@dataclass(frozen=True)
class CodeEvidence:
    """All evidence extracted from one code object: intervals and edges, in offset order."""

    intervals: Tuple[ProtectedInterval, ...]
    edges: Tuple[EvidenceEdge, ...]

    def edges_of(self, kind: EdgeKind) -> Tuple[EvidenceEdge, ...]:
        """The edges of one kind, in offset order."""
        return tuple(edge for edge in self.edges if edge.kind is kind)

    def exit_kinds(self) -> Tuple[ExitKind, ...]:
        """The distinct exit kinds present, in vocabulary order."""
        present = {edge.exit_kind for edge in self.edges if edge.exit_kind is not None}
        return tuple(kind for kind in ExitKind if kind in present)


# Conditional jumps and the tested value that takes them. FOR_ITER/SEND leave the loop
# or generator when exhausted, which is the false-like outcome of the iteration test.
_CONDITIONAL_POLARITY = {
    "POP_JUMP_IF_TRUE": True, "POP_JUMP_FORWARD_IF_TRUE": True, "POP_JUMP_BACKWARD_IF_TRUE": True,
    "JUMP_IF_TRUE_OR_POP": True, "JUMP_IF_TRUE": True, "POP_JUMP_IF_NOT_NONE": True,
    "POP_JUMP_IF_FALSE": False, "POP_JUMP_FORWARD_IF_FALSE": False, "POP_JUMP_BACKWARD_IF_FALSE": False,
    "JUMP_IF_FALSE_OR_POP": False, "JUMP_IF_FALSE": False, "POP_JUMP_IF_NONE": False,
    "POP_JUMP_FORWARD_IF_NONE": False, "POP_JUMP_BACKWARD_IF_NONE": False,
    "POP_JUMP_FORWARD_IF_NOT_NONE": True, "POP_JUMP_BACKWARD_IF_NOT_NONE": True,
    "JUMP_IF_NOT_EXC_MATCH": False,  # 3.9/3.10: taken when the clause type does not match
    "FOR_ITER": False, "SEND": False,
}
_UNCONDITIONAL_JUMPS = frozenset({
    "JUMP_FORWARD", "JUMP_ABSOLUTE", "JUMP_BACKWARD", "JUMP_BACKWARD_NO_INTERRUPT",
    "JUMP", "JUMP_NO_INTERRUPT",
})
_SETUP_OPS = frozenset({"SETUP_FINALLY", "SETUP_EXCEPT", "SETUP_WITH", "SETUP_ASYNC_WITH"})
_TERMINAL_OPS = frozenset({"RETURN_VALUE", "RETURN_CONST", "RAISE_VARARGS", "RERAISE"})


def _target(ins: BytecodeInstruction) -> Optional[int]:
    """A jump/setup instruction's target offset, as decoded into ``argval``."""
    return ins.argval if isinstance(ins.argval, int) else None


def _setup_successors(instrs: Sequence[BytecodeInstruction], by_offset: Dict[int, int],
                      idx: int, stack: Tuple[int, ...]) -> List[Tuple[int, Tuple[int, ...]]]:
    """(index, block stack) successors of one instruction on the SETUP layout."""
    ins = instrs[idx]
    successors = []
    setups = [entry for entry in stack if entry >= 0]
    if setups:  # an exception here transfers to the innermost handler
        inner = setups[-1]
        target = _target(instrs[inner])
        if target is not None and target in by_offset:
            successors.append((by_offset[target], stack[:stack.index(inner)]))
    if ins.opname in _TERMINAL_OPS:
        pass
    elif ins.opname in _SETUP_OPS:
        successors.append((idx + 1, stack + (idx,)))
    elif ins.opname == "SETUP_LOOP":
        successors.append((idx + 1, stack + (-(idx + 1),)))
    elif ins.opname == "POP_BLOCK":
        successors.append((idx + 1, stack[:-1]))
    elif ins.opname in _CONDITIONAL_POLARITY:
        successors.append((idx + 1, stack))
        target = _target(ins)
        if target is not None and target in by_offset:
            successors.append((by_offset[target], stack))
    elif ins.opname in _UNCONDITIONAL_JUMPS or ins.opname in ("BREAK_LOOP", "CONTINUE_LOOP"):
        target = _target(ins)
        if target is not None and target in by_offset:
            successors.append((by_offset[target], stack))
    else:
        successors.append((idx + 1, stack))
    return successors


def _protected_runs(instrs: Sequence[BytecodeInstruction],
                    states: Dict[int, Set[Tuple[int, ...]]], idx: int,
                    target: int) -> List[ProtectedInterval]:
    """One interval per contiguous run of instructions setup ``idx`` protects."""
    intervals: List[ProtectedInterval] = []
    run_start: Optional[int] = None
    run_depth = 0
    for pos in range(len(instrs) + 1):
        # A POP_BLOCK that pops this setup is the exit, not protected code.
        depths = [stack.index(idx) for stack in states.get(pos, ())
                  if idx in stack and not (instrs[pos].opname == "POP_BLOCK"
                                           and stack[-1] == idx)] \
            if pos < len(instrs) else []
        depth = min(depths) if depths else None
        if depth is not None and run_start is not None and depth == run_depth:
            continue
        if run_start is not None:
            end = instrs[pos].offset if pos < len(instrs) else instrs[-1].offset + 2
            intervals.append(ProtectedInterval(0, instrs[run_start].offset, end,
                                               target, run_depth, False,
                                               IntervalSource.SETUP))
            run_start = None
        if depth is not None:
            run_start, run_depth = pos, depth
    return intervals


def _setup_intervals(instrs: Sequence[BytecodeInstruction]) -> List[ProtectedInterval]:
    """Protected ranges on the SETUP_* layout, by block-stack reachability.

    A linear scan for the matching POP_BLOCK is wrong: a branch exit pops the
    block on one path (``if c: return`` inside a try) while the other path is
    still protected, and a nested block's POP_BLOCK is not the outer one's.
    So track the block stack along control-flow paths -- SETUP_* and SETUP_LOOP
    push, POP_BLOCK pops, jumps carry the stack, and an exception transfers to
    the innermost setup handler with the stack below it -- and emit one
    interval per contiguous run of instructions a setup actually protects,
    excluding unprotected exit epilogues between runs.
    """
    by_offset = {ins.offset: idx for idx, ins in enumerate(instrs)}
    states: Dict[int, Set[Tuple[int, ...]]] = {0: {()}} if instrs else {}
    work = [0] if instrs else []
    while work:
        idx = work.pop()
        for stack in list(states.get(idx, ())):
            for nxt, nxt_stack in _setup_successors(instrs, by_offset, idx, stack):
                if nxt < len(instrs) and nxt_stack not in states.setdefault(nxt, set()):
                    states[nxt].add(nxt_stack)
                    work.append(nxt)
    intervals: List[ProtectedInterval] = []
    for idx, ins in enumerate(instrs):
        target = _target(ins) if ins.opname in _SETUP_OPS else None
        if target is not None:
            intervals.extend(_protected_runs(instrs, states, idx, target))
    intervals.sort(key=lambda interval: (interval.start, interval.handler_target))
    return [ProtectedInterval(i, interval.start, interval.end, interval.handler_target,
                              interval.depth, interval.lasti, interval.source)
            for i, interval in enumerate(intervals)]


def _intervals(instrs: Sequence[BytecodeInstruction],
               entries: Sequence[ExceptionTableEntry]) -> List[ProtectedInterval]:
    """Protected intervals from the exception table, or from SETUP_* blocks (3.9/3.10)."""
    if entries:
        return [ProtectedInterval(i, e.start, e.end, e.target, e.depth, e.lasti,
                                  IntervalSource.EXCEPTION_TABLE)
                for i, e in enumerate(entries)]
    return _setup_intervals(instrs)


def _exit_kind(ins: BytecodeInstruction) -> Optional[ExitKind]:
    """The exit kind of a terminal instruction, or None when it is not one."""
    if ins.opname in ("RETURN_VALUE", "RETURN_CONST"):
        return ExitKind.RETURN
    if ins.opname == "RERAISE":
        return ExitKind.RERAISE
    if ins.opname == "RAISE_VARARGS":
        # arg 0 is a bare ``raise``; 1 and 2 are ``raise X`` and ``raise X from Y``.
        return ExitKind.RERAISE if not ins.arg else ExitKind.RAISE
    return None


def _reaches_match(segment: Sequence[BytecodeInstruction], by_offset: Dict[int, int],
                   match_op: str) -> bool:
    """Whether a handler prologue's type expression reaches its match op.

    Follows the expression's own control flow -- a conditional or boolean
    type expression jumps inside the prologue -- through type-expression ops
    and conditional jumps only, so a nested handler inside a finally body,
    whose entry is not a type expression, does not false-positive.
    """
    if not segment:
        return False
    base = by_offset.get(segment[0].offset, 0)
    seen, work = set(), [0]
    while work:
        pos = work.pop()
        if pos in seen or pos >= len(segment):
            continue
        seen.add(pos)
        ins = segment[pos]
        if ins.opname == match_op:
            return True
        if ins.opname in ("PUSH_EXC_INFO", "NOP", "CACHE", "RESUME", "NOT_TAKEN"):
            work.append(pos + 1)
        elif ins.opname in _EXC_TYPE_EXPR_OPS:
            work.append(pos + 1)
        elif ins.opname in _CONDITIONAL_POLARITY:
            work.append(pos + 1)
            target = _target(ins)
            if target is not None and target in by_offset:
                work.append(by_offset[target] - base)
        elif ins.opname in _UNCONDITIONAL_JUMPS:
            target = _target(ins)
            if target is not None and target in by_offset:
                work.append(by_offset[target] - base)
    return False


def _is_cleanup(instrs: Sequence[BytecodeInstruction], by_offset: Dict[int, int],
                classification: HandlerClassification,
                interval: ProtectedInterval) -> bool:
    """Whether the handler only cleans up, on any layout.

    A real except clause is recognised by classify_handlers (typed/bare) or
    by its CHECK_EG_MATCH (except*, which classify_handlers misses); the
    type expression is followed to its match op, however long it is, rather
    than searched in a fixed window. On the table layout everything else a
    protected interval transfers to is cleanup: finally/with handlers and
    the compiler's COPY/POP_EXCEPT/RERAISE wrappers. On the SETUP layout a
    typed clause starts DUP_TOP + type expression + JUMP_IF_NOT_EXC_MATCH
    and a bare clause discards the exception with three POP_TOPs; a
    finally/with handler matches neither at its own entry, whatever its
    body contains.
    """
    idx = by_offset.get(interval.handler_target)
    segment = instrs[idx:] if idx is not None else []
    if _reaches_match(segment, by_offset, "CHECK_EG_MATCH") or \
            _reaches_match(segment, by_offset, "CHECK_EXC_MATCH"):
        return False
    if interval.handler_target in classification.except_targets:
        return False
    if interval.source is IntervalSource.EXCEPTION_TABLE:
        return True
    if segment and segment[0].opname == "DUP_TOP" and \
            _reaches_match(segment[1:], by_offset, "JUMP_IF_NOT_EXC_MATCH"):
        return False
    # A bare clause discards the exception, then runs its body. The same
    # triple POP_TOP + POP_EXCEPT prologue opens a finally copy whose body
    # exits, so only a body before POP_EXCEPT proves a bare clause here.
    if [ins.opname for ins in segment[:3]] == ["POP_TOP"] * 3 and \
            (len(segment) < 4 or segment[3].opname != "POP_EXCEPT"):
        return False
    return True



def extract_evidence(instrs: Sequence[BytecodeInstruction],
                     entries: Iterable[ExceptionTableEntry] = ()) -> CodeEvidence:
    """Lower one code object's instructions to version-neutral evidence.

    ``entries`` are the parsed exception table (3.11+); on 3.9/3.10 pass none and the
    ``SETUP_*`` blocks supply the intervals. Pure: the inputs are not mutated.
    """
    entry_list = list(entries)
    intervals = _intervals(instrs, entry_list)
    classification = classify_handlers(list(instrs), entry_list)
    by_offset = {ins.offset: idx for idx, ins in enumerate(instrs)}

    edges: List[EvidenceEdge] = []
    for idx, ins in enumerate(instrs):
        exit_kind = _exit_kind(ins)
        if exit_kind is not None:
            edges.append(EvidenceEdge(ins.offset, None, EdgeKind.EXIT, exit_kind=exit_kind))
            continue
        target = _target(ins)
        if ins.opname in _CONDITIONAL_POLARITY and target is not None:
            edges.append(EvidenceEdge(ins.offset, target, EdgeKind.CONDITIONAL,
                                      polarity=_CONDITIONAL_POLARITY[ins.opname],
                                      is_back=target <= ins.offset))
        elif ins.opname in _UNCONDITIONAL_JUMPS and target is not None:
            kind = EdgeKind.BACK if target <= ins.offset else EdgeKind.NORMAL
            edges.append(EvidenceEdge(ins.offset, target, kind, is_back=kind is EdgeKind.BACK))
        if ins.opname not in _TERMINAL_OPS and ins.opname not in _UNCONDITIONAL_JUMPS \
                and idx + 1 < len(instrs):
            # A conditional's companion fallthrough carries the opposite polarity, so
            # both branches are recoverable; plain sequential edges claim no exit kind.
            companion = (not _CONDITIONAL_POLARITY[ins.opname]
                         if ins.opname in _CONDITIONAL_POLARITY else None)
            edges.append(EvidenceEdge(ins.offset, instrs[idx + 1].offset, EdgeKind.NORMAL,
                                      polarity=companion))
    for interval in intervals:
        kind = EdgeKind.CLEANUP if _is_cleanup(instrs, by_offset, classification, interval) \
            else EdgeKind.EXCEPTION
        # No exit kind on the transfer itself: cleanup may suppress, return or
        # raise; the handler's own exit instructions carry those kinds.
        edges.append(EvidenceEdge(interval.start, interval.handler_target, kind,
                                  interval_identity=interval.identity))
    edges.sort(key=lambda edge: (edge.source_offset, edge.kind.value,
                                 -1 if edge.target_offset is None else edge.target_offset))
    return CodeEvidence(tuple(intervals), tuple(edges))
