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
reported as written. Input contract: raw decoded instructions for one code object, as ``decode_instructions``
returns them (jump and SETUP arguments already resolved to target offsets in
``argval``), plus the parsed exception table on 3.11+. Not the decompiler's
normalised/renumbered stream: evidence must describe the layout as written, so that
the same source yields the same vocabulary on every version.
"""
from dataclasses import dataclass
from enum import Enum
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from ..instructions import BytecodeInstruction
from .exception_table import ExceptionTableEntry
from .handlers import classify_handlers


class EdgeKind(str, Enum):
    """How control reaches an edge's target."""

    NORMAL = "normal"            # fallthrough or an unconditional forward jump
    CONDITIONAL = "conditional"  # taken only when the tested value has the edge's polarity
    BACK = "back"                # unconditional jump to an earlier offset (a loop back-edge)
    EXIT = "exit"                # leaves the code object: return / raise / reraise
    EXCEPTION = "exception"      # a protected interval transferring to its handler entry
    CLEANUP = "cleanup"          # a handler entry that only cleans up and re-raises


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
    (the compiler splits one try body into several table entries) keep distinct
    identities, and region recovery groups them by ``handler_target``.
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
    "JUMP_IF_TRUE_OR_POP": True, "POP_JUMP_IF_NOT_NONE": True,
    "POP_JUMP_IF_FALSE": False, "POP_JUMP_FORWARD_IF_FALSE": False, "POP_JUMP_BACKWARD_IF_FALSE": False,
    "JUMP_IF_FALSE_OR_POP": False, "POP_JUMP_IF_NONE": False,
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


def _intervals(instrs: Sequence[BytecodeInstruction],
               entries: Sequence[ExceptionTableEntry]) -> List[ProtectedInterval]:
    """Protected intervals from the exception table, or from SETUP_* blocks (3.9/3.10)."""
    if entries:
        # depth is interval nesting depth on every layout (the table's own depth is
        # stack depth, which differs); lasti is table-only evidence. One try body is
        # split into several entries sharing a handler, so nesting is computed over
        # each handler group's merged span, not single entries.
        spans: Dict[int, Tuple[int, int]] = {}
        for e in entries:
            lo, hi = spans.get(e.target, (e.start, e.end))
            spans[e.target] = (min(lo, e.start), max(hi, e.end))
        return [ProtectedInterval(i, e.start, e.end, e.target,
                                  sum(1 for target, (lo, hi) in spans.items()
                                      if target != e.target and lo <= e.start and e.end <= hi),
                                  e.lasti, IntervalSource.EXCEPTION_TABLE)
                for i, e in enumerate(entries)]
    intervals: List[ProtectedInterval] = []
    for idx, ins in enumerate(instrs):
        if ins.opname not in _SETUP_OPS:
            continue
        target = _target(ins)
        if target is None:
            continue
        start = instrs[idx + 1].offset if idx + 1 < len(instrs) else ins.offset
        # The protected body ends at its matching POP_BLOCK (nested SETUP_* blocks
        # pop first); the normal-exit sequence after it is not protected.
        end, nesting = target, 1
        for other in instrs[idx + 1:]:
            if other.opname in _SETUP_OPS:
                nesting += 1
            elif other.opname == "POP_BLOCK":
                nesting -= 1
                if not nesting:
                    end = other.offset
                    break
        depth = sum(1 for other in intervals if other.start <= ins.offset < other.end)
        intervals.append(ProtectedInterval(len(intervals), start, end, target, depth,
                                           False, IntervalSource.SETUP))
    return intervals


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


def extract_evidence(instrs: Sequence[BytecodeInstruction],
                     entries: Iterable[ExceptionTableEntry] = ()) -> CodeEvidence:
    """Lower one code object's instructions to version-neutral evidence.

    ``entries`` are the parsed exception table (3.11+); on 3.9/3.10 pass none and the
    ``SETUP_*`` blocks supply the intervals. Pure: the inputs are not mutated.
    """
    entry_list = list(entries)
    intervals = _intervals(instrs, entry_list)
    classification = classify_handlers(list(instrs), entry_list)
    wrappers = classification.reraise_wrapper_targets
    by_offset = {ins.offset: idx for idx, ins in enumerate(instrs)}

    def is_cleanup(interval: ProtectedInterval) -> bool:
        """Whether the handler only cleans up and re-raises, on any layout."""
        idx = by_offset.get(interval.handler_target)
        segment = instrs[idx:idx + 40] if idx is not None else []
        except_star = any(ins.opname == "CHECK_EG_MATCH" for ins in segment[:12])
        # An except* clause is a real handler classify_handlers misses; a typed/bare
        # except is in except_targets. Everything else that only re-raises is cleanup.
        if except_star or interval.handler_target in classification.except_targets:
            return False
        if interval.handler_target in wrappers:
            return True
        if segment and segment[0].opname in ("RERAISE", "CLEANUP_THROW", "END_ASYNC_FOR"):
            return True
        # A 3.9/3.10 except handler tests the type; a finally/with handler does not.
        return interval.source is IntervalSource.SETUP and not any(
            ins.opname == "JUMP_IF_NOT_EXC_MATCH" for ins in segment)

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
        kind = EdgeKind.CLEANUP if is_cleanup(interval) else EdgeKind.EXCEPTION
        edges.append(EvidenceEdge(interval.start, interval.handler_target, kind,
                                  exit_kind=ExitKind.RERAISE if kind is EdgeKind.CLEANUP else None,
                                  interval_identity=interval.identity))
    edges.sort(key=lambda edge: (edge.source_offset, edge.kind.value,
                                 -1 if edge.target_offset is None else edge.target_offset))
    return CodeEvidence(tuple(intervals), tuple(edges))
