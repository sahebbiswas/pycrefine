"""Explicit control-flow graph over version-neutral evidence (#81), shadow only.

The graph is built from :func:`~pycrefine.analysis.evidence.extract_evidence` output, so
every supported layout (3.9/3.10 ``SETUP_*`` blocks, 3.11+ exception tables, 3.14/3.15
cold handlers) yields the same block/edge vocabulary. Basic blocks start at leaders: the
entry instruction, every in-stream jump or handler target, the fallthrough after a
conditional, unconditional or exit transfer, and in-stream protected interval boundaries
(start and end). That no block spans protected and unprotected code is a property of
extraction-supplied evidence, whose boundaries fall on instruction offsets (or past the
stream): a boundary between instructions names no leader offset, so it lies inside its
containing block instead of splitting it. Block edges carry the evidence edge they came
from -- kind, polarity, exit kind, interval identity and back-edge flag -- unchanged.
``cleanup_blocks``, ``pop_stub_blocks`` and ``jump_stub_blocks`` name the blocks holding
only loop-exit / stack cleanup (``END_FOR`` and its iterator pop, or pops alone) plus at
most a jump, or a bare jump alone: the one place the graph records opcodes, because
those stubs and a short loop-``else`` body or a return arm are the same CFG shape, so
region recovery cannot tell them apart from edges alone. A pop stub is how a ``break``
(iterator pop) or a handler exit (``POP_EXCEPT``) leaves. A return arm in a ``for`` loop
pops the iterator too, so a pop-then-code block is a pop stub only when the code after
the pop starts on a later line than the pop: that is a break threaded straight to the
following tail (a bare ``return``, or a semicolon tail such as ``k(); return 2`` merged
into the pop's block), not a return written in the loop, whose pop and return share a
line. Work before the ``break`` in its arm (``g(); break``, ``y = 1`` then ``break``)
merges into the same block, so the pop need not start the block: then the pop must be
break-like (a run of pops, a pop on a later line than the work, or a pop after a store,
where an expression statement's pop follows its call on the call's line) and any code
after it must start at least two lines later, the loop-``else`` clause sitting between
the break and the tail. A pop that does not start its line (``if x: break``) takes the
line of the most recent line start in offset order, which is the break's line. A
pop-then-code block entered by plain fallthrough is not a pop stub: that is a return arm
whose pop is attributed to an enclosing ``else:``/``finally:`` line (a try/else return),
where a threaded break is entered from its guard branch; a pop-then-code join entered
both by fallthrough from one arm of branching work and by a branch from the other (``if
g(): h()`` then ``break``) is that break's join, not a return arm.
``explicit_jump_blocks`` name blocks whose final jump starts on a later line than the
work before it: an explicit ``continue``/``break`` written after arm work (``g()`` then
``continue``), where the same CFG with the jump on the work's line is an ``if``/``else``
arm reaching the body end, so edges alone cannot tell a work-before-continue arm from a
branch-end arm. ``cleanup_jump_blocks`` name blocks carrying statement markers
(``NOP``/``SETUP_*``/``POP_BLOCK``) on at least two distinct lines before cleanup work
and a final jump: an inline ``finally`` copy of a ``continue``/``break`` arm, marked for
both the ``try`` and the exit inside it, where a closing work block holds no such
markers. ``threaded_tail_blocks`` name branch targets whose first real instruction
starts at least two lines after the guard: a ``break`` guard threaded straight to the
tail after the loop (the break statement sits between guard and tail), where a return
arm starts on the line after its guard. A final break guard whose arm is only the
break's ``NOP`` marker falling into that tail is named on the tail's line the same way.
``guard_only_blocks`` name branch blocks whose operand lines never go backwards: a
guard/condition (with any loop-target store before it), where a rotated ``while``'s
body-entry block holds body work before its duplicated condition, whose operand line
goes back to the loop line. The branch jump itself is not counted: a compound guard
spelled over several lines (``if (c`` / ``and c):``) carries the statement's opening
line on its jump, behind the second operand's line, and is still only a guard.
``head_marker_blocks`` name blocks starting with a statement marker
(``NOP``/``SETUP_LOOP``) on an earlier line than the code after it: a ``while True``
head merged with its first guard, where a genuine condition block starts with the
condition itself, so an else-arm ``break`` guard threaded straight to the tail is not a
condition whose fallthrough is that tail. ``same_line_branch_blocks`` name branch blocks
entered from a branch on the same line: the next block of one compound guard/condition
statement spelled on one line, where a guard after a genuine condition branches on a
later line, so a compound else-arm ``break`` guard is one guard chain, not a condition
plus a guard. A multiline statement's later blocks branch on their operands' lines
and are not named here; their identity is the statement's branch-line set.
``later_line_jump_stub_blocks`` name jump stubs whose jump starts on a later line
than every guard branch reaching them, or than the arm work (or ``case _:`` marker)
in every predecessor block: an explicit ``continue`` stub, where a branch-end arm
stub jumps on its arm work's line. ``work_branch_blocks`` name branch blocks holding
a statement on an earlier line than the branch: work merged before a guard, where a
pure guard/condition block holds only its own statement. ``branch_lines`` gives
each block's conditional-branch line (``None`` where it has none or they
disagree): the blocks of one condition statement branch on its span of lines,
initial and duplicated alike -- one line spelled on one line, each operand's
line spelled over several -- where a guard in the body branches after that
span, so a compound guard chain is not a condition DAG however its arms
thread to a pure return block. ``jump_lines`` gives each block's
unconditional-jump line: a closing jump carries the loop line, an explicit
``continue`` after a wrapper its own later line, even where the jump merges
into the wrapper's cleanup block and no stub signal survives (3.9).

This module assigns no semantic region ownership. Whether a jump is a ``break`` or a
``continue``, and which handler section belongs to which try, is #459's job, performed
from this graph and the evidence under it; accordingly no ``ExitKind.BREAK`` or
``ExitKind.CONTINUE`` is invented here. Nothing consumes the graph yet, so no decompiler
output changes. Shadow is not permanent by default: heuristic retirement is the success
criterion (#117 section 9) -- when region recovery (#459) consumes this graph for a
construct, the heuristic that construct previously relied on (handler classification
windows, merge-label and suppression sets) is deleted in the same change, not merely
re-hosted behind the graph.

Reachability is as written: dead handler copies the compiler emitted are reported
unreachable rather than dropped. An exception/cleanup transfer is modelled once per
protected interval, from the block containing the interval's start, not once per
protected instruction. An exit edge (target ``None``) and an edge whose target lies
outside the instruction stream are recorded with no target block; they contribute no
successor. For instructions at distinct offsets, input order does not matter:
instructions are read by offset and edges and intervals are canonicalised (intervals
into identity order, not offset order), so the debug dump is deterministic. Instructions
sharing an offset keep their relative order into extraction under :func:`build_cfg`;
:func:`cfg_from_evidence` reads offsets only, so duplicates there collapse to the one
offset.
"""
from bisect import bisect_right
from dataclasses import dataclass, field
from typing import (AbstractSet, Dict, FrozenSet, Iterable, List, Optional,
                    Sequence, Set, Tuple)

from ..instructions import BytecodeInstruction
from .evidence import (CodeEvidence, EdgeKind, EvidenceEdge, ExitKind, ProtectedInterval,
                       extract_evidence)
from .cfg_signals import _STUB_FILLER_OPS, _STUB_TAIL_OPS, _line_signals
from .exception_table import ExceptionTableEntry


@dataclass(frozen=True)
class BasicBlock:
    """One basic block: a maximal leader-to-leader run of instruction offsets.

    ``offsets`` are the block's instruction offsets in stream order (unique; a
    decoder that emits two instructions at one offset, such as a cache entry,
    contributes that offset once). ``predecessors`` and ``successors`` are block
    identities, sorted and without repeats; a self-loop lists the block in both.
    """

    identity: int
    offsets: Tuple[int, ...]
    predecessors: Tuple[int, ...]
    successors: Tuple[int, ...]
    reachable: bool

    @property
    def start_offset(self) -> int:
        """The offset of the block's first instruction (its leader)."""
        return self.offsets[0]

    @property
    def end_offset(self) -> int:
        """The offset of the block's last instruction, not one past it.

        Instruction sizes are not part of the evidence, so the offset past the
        block is the next block's start, where there is one.
        """
        return self.offsets[-1]


@dataclass(frozen=True)
class BlockEdge:
    """One evidence edge lifted to blocks, with the evidence carried unchanged.

    ``target_block`` is ``None`` for an exit (``target_offset is None``) and for a
    target outside the instruction stream; both are recorded but connect no blocks.
    ``source_block`` is ``None`` only when the evidence names a source outside the
    stream, which extraction never produces.
    """

    source_block: Optional[int]
    target_block: Optional[int]
    evidence: EvidenceEdge

    @property
    def source_offset(self) -> int:
        """The evidence edge's source offset."""
        return self.evidence.source_offset

    @property
    def target_offset(self) -> Optional[int]:
        """The evidence edge's target offset; ``None`` for an exit."""
        return self.evidence.target_offset

    @property
    def kind(self) -> EdgeKind:
        """How control reaches the target, as classified by the evidence."""
        return self.evidence.kind

    @property
    def polarity(self) -> Optional[bool]:
        """For a conditional edge, the tested outcome that takes it."""
        return self.evidence.polarity

    @property
    def exit_kind(self) -> Optional[ExitKind]:
        """The exit the edge serves, where the evidence assigns one."""
        return self.evidence.exit_kind

    @property
    def interval_identity(self) -> Optional[int]:
        """For an exception/cleanup edge, the protected interval it serves."""
        return self.evidence.interval_identity

    @property
    def is_back(self) -> bool:
        """Whether the edge's target lies behind its source (a loop back-edge)."""
        return self.evidence.is_back

    @property
    def is_exit(self) -> bool:
        """Whether the edge leaves the code object (return / raise / reraise)."""
        return self.evidence.target_offset is None

    @property
    def is_external(self) -> bool:
        """Whether the edge targets an offset outside the instruction stream."""
        return self.evidence.target_offset is not None and self.target_block is None

    @property
    def connects_blocks(self) -> bool:
        """Whether the edge runs from one block of this graph to another."""
        return self.source_block is not None and self.target_block is not None


@dataclass(frozen=True)
class ControlFlowGraph:  # pylint: disable=too-many-instance-attributes
    """The explicit CFG of one code object: blocks, block edges and the evidence.

    Blocks are in offset order and ``identity`` is the index into ``blocks``.
    ``edges`` is in a canonical order independent of input order, and includes the
    recorded exit and external edges that connect no blocks; the builders likewise
    canonicalise ``evidence.intervals`` into identity order (not offset order).
    ``entry_block`` is the first block's identity, or ``None`` for an empty
    instruction list.
    """

    blocks: Tuple[BasicBlock, ...]
    edges: Tuple[BlockEdge, ...]
    evidence: CodeEvidence
    entry_block: Optional[int]
    # Blocks holding only loop-exit cleanup (``END_FOR`` and the iterator
    # pop after it on 3.12+): region recovery must tell that stub from a
    # short ``else`` body, which is the same CFG shape without the opcode.
    # An ``else`` clause is not a cleanup stub, even ``else: pass``: its
    # jump or ``NOP`` body marker keeps the block out of this set.
    cleanup_blocks: Tuple[int, ...] = ()
    # Blocks holding only stack pops (iterator, exception or block cleanup)
    # and at most a jump/reraise, or code starting on a later line than the
    # pop (a break threaded to the following tail, which the block then
    # also holds): a break or handler-exit stub, not a return arm written
    # in the loop.
    pop_stub_blocks: Tuple[int, ...] = ()
    # Blocks holding only a jump (and a leading ``NOP`` marker): a break
    # stub where no stack cleanup was needed, as opposed to an arm block
    # that loads a value and jumps to its merge.
    jump_stub_blocks: Tuple[int, ...] = ()
    # Blocks ending in a jump that starts on a later line than the work
    # before it: an explicit continue/break after arm work, not the
    # compiler's body-end jump on the arm work's own line.
    explicit_jump_blocks: Tuple[int, ...] = ()
    # Blocks with try/exit statement markers on distinct lines before
    # cleanup work and a jump: an inline finally copy of an exit arm.
    cleanup_jump_blocks: Tuple[int, ...] = ()
    # Branch targets starting at least two lines after their guard:
    # the tail after a break guard, not a return arm on the next line.
    threaded_tail_blocks: Tuple[int, ...] = ()
    # Branch blocks whose operand lines never go backwards: a guard
    # or condition, not body work plus a duplicated condition.
    guard_only_blocks: Tuple[int, ...] = ()
    # Blocks starting with a statement marker on an earlier line than
    # the code after it: a while-True head merged with its first
    # guard, not a condition block.
    head_marker_blocks: Tuple[int, ...] = ()
    # Branch blocks entered from a branch on the same line: the next
    # block of one compound guard/condition statement spelled on
    # one line, not a guard after a genuine condition.
    same_line_branch_blocks: Tuple[int, ...] = ()
    # Jump stubs whose jump starts on a later line than every guard
    # branch reaching them, or than the arm work in every
    # predecessor block: an explicit continue stub.
    later_line_jump_stub_blocks: Tuple[int, ...] = ()
    # Branch blocks holding a statement on an earlier line than the
    # branch: work merged before a guard, not a pure guard block.
    work_branch_blocks: Tuple[int, ...] = ()
    # Blocks holding a handler-exit pop run followed by code at
    # least two lines later: a break pop merged with the post-loop
    # tail (the loop-else clause sits between), as in a handler's
    # break copy, where a handler return's pops sit on the return's
    # own line and a handler raise's match pops carry no
    # ``POP_EXCEPT`` however many blank lines precede the raise.
    break_copy_blocks: Tuple[int, ...] = ()
    # Each block's conditional-branch line by identity, ``None``
    # where the block has no conditional branch or its branches
    # disagree: condition blocks branch on the condition span's
    # lines, a body guard after that span.
    branch_lines: Tuple[Optional[int], ...] = ()
    # Each block's unconditional-jump line by identity, ``None``
    # where it has none: a closing jump carries the loop line, an
    # explicit continue its own later line.
    jump_lines: Tuple[Optional[int], ...] = ()
    # Blocks holding a ``FOR_ITER``: a for loop's header, named
    # even where no reachable back-edge survives to name it (an
    # inner loop in a finally wrapper that never exits normally
    # leaves the closing jump dead or eliminated).
    for_iter_blocks: Tuple[int, ...] = ()
    # Each block's latest instruction line by identity, ``None``
    # where it has none: an explicit continue stub jumps later
    # than every line in its predecessor blocks, where a closing
    # stub jumps on the last work's line.
    max_block_lines: Tuple[Optional[int], ...] = ()
    # Explicit raise opcode blocks, and comparison operand duplication blocks.
    bare_raise_blocks: FrozenSet[int] = frozenset()
    comparison_chain_blocks: FrozenSet[int] = frozenset()
    marker_blocks: FrozenSet[int] = frozenset()
    stack_stub_blocks: FrozenSet[int] = frozenset()
    unpack_blocks: FrozenSet[int] = frozenset()
    terminal_copy_signatures: Tuple[Optional[Tuple[Tuple[str, Optional[int], Optional[int]], ...]], ...] = ()
    # Adjacency and offset indexes, built once below: recovery
    # walks edges and looks intervals up per visited block, and
    # scanning every edge/block per visit is cubic on sequential
    # inner loops. Derived alone (excluded from equality/repr);
    # buckets keep canonical order, first block wins an offset.
    _outgoing: Tuple[Tuple[BlockEdge, ...], ...] = field(
        default=(), init=False, repr=False, compare=False)
    _incoming: Tuple[Tuple[BlockEdge, ...], ...] = field(
        default=(), init=False, repr=False, compare=False)
    _block_by_offset: Dict[int, BasicBlock] = field(
        default_factory=dict, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        buckets: List[List[List[BlockEdge]]] = [
            [[] for _ in self.blocks] for _ in range(2)]
        for edge in self.edges:
            for bucket, identity in zip(
                    buckets, (edge.source_block, edge.target_block)):
                if identity is not None and 0 <= identity < len(bucket):
                    bucket[identity].append(edge)
        for name, bucket in zip(("_outgoing", "_incoming"), buckets):
            object.__setattr__(
                self, name, tuple(tuple(edges) for edges in bucket))
        object.__setattr__(self, "_block_by_offset", {
            offset: block for block in reversed(self.blocks)
            for offset in block.offsets})

    def outgoing_edges(self, identity: int) -> Tuple[BlockEdge, ...]:
        """Edges leaving ``identity``; none outside the graph."""
        return self._outgoing[identity] if 0 <= identity < len(self._outgoing) else ()

    def incoming_edges(self, identity: int) -> Tuple[BlockEdge, ...]:
        """Edges entering ``identity``; none outside the graph."""
        return self._incoming[identity] if 0 <= identity < len(self._incoming) else ()

    @property
    def intervals(self) -> Tuple[ProtectedInterval, ...]:
        """The protected intervals the exception/cleanup edges serve, by identity.

        Identity order, not offset order: the builders canonicalise the evidence,
        so this is the stored order however the intervals were supplied.
        """
        return self.evidence.intervals

    def edges_of(self, kind: EdgeKind) -> Tuple[BlockEdge, ...]:
        """The block edges of one kind, in canonical order."""
        return tuple(edge for edge in self.edges if edge.kind is kind)

    def block_at(self, offset: int) -> Optional[BasicBlock]:
        """The block holding the instruction at ``offset``, or ``None``."""
        return self._block_by_offset.get(offset)

    def reachable_blocks(self) -> Tuple[BasicBlock, ...]:
        """Blocks reachable from the entry block, in offset order."""
        return tuple(block for block in self.blocks if block.reachable)

    def unreachable_blocks(self) -> Tuple[BasicBlock, ...]:
        """Blocks no path from the entry block reaches, in offset order."""
        return tuple(block for block in self.blocks if not block.reachable)

    def predecessors(self, identity: int) -> Tuple[int, ...]:
        """The identities of the blocks with an edge into block ``identity``."""
        return self._block(identity).predecessors

    def successors(self, identity: int) -> Tuple[int, ...]:
        """The identities of the blocks block ``identity`` has an edge into."""
        return self._block(identity).successors

    def _block(self, identity: int) -> BasicBlock:
        if not 0 <= identity < len(self.blocks):
            raise IndexError(f"no block {identity!r} in a graph of {len(self.blocks)} blocks")
        return self.blocks[identity]

    def dump(self) -> str:
        """A deterministic debug dump: one line per block, edge and interval.

        Ordering is by block identity, then the canonical edge order, then interval
        identity, so the same graph dumps identically however its inputs were
        ordered. Exit edges dump their target as ``exit`` and out-of-stream targets
        as ``external``.
        """
        entry = "-" if self.entry_block is None else str(self.entry_block)

        def identities(values: Tuple[int, ...]) -> str:
            return ",".join(str(value) for value in values) if values else "-"

        lines = [f"cfg blocks={len(self.blocks)} edges={len(self.edges)} entry={entry} "
                 f"cleanup={identities(self.cleanup_blocks)} "
                 f"pop_stubs={identities(self.pop_stub_blocks)} "
                 f"jump_stubs={identities(self.jump_stub_blocks)} "
                 f"explicit_jumps={identities(self.explicit_jump_blocks)} "
                 f"cleanup_jumps={identities(self.cleanup_jump_blocks)} "
                 f"threaded_tails={identities(self.threaded_tail_blocks)} "
                 f"guard_only={identities(self.guard_only_blocks)} "
                 f"head_markers={identities(self.head_marker_blocks)} "
                 f"same_line_branches="
                 f"{identities(self.same_line_branch_blocks)} "
                 f"later_line_jump_stubs="
                 f"{identities(self.later_line_jump_stub_blocks)} "
                 f"work_branches={identities(self.work_branch_blocks)} "
                 f"break_copies={identities(self.break_copy_blocks)} "
                 f"branch_lines="
                 f"{','.join('-' if line is None else str(line) for line in self.branch_lines) or '-'} "
                 f"jump_lines="
                 f"{','.join('-' if line is None else str(line) for line in self.jump_lines) or '-'} "
                 f"for_iter={identities(self.for_iter_blocks)} "
                 f"max_block_lines="
                 f"{','.join('-' if line is None else str(line) for line in self.max_block_lines) or '-'}"]
        lines.extend(_dump_block(block) for block in self.blocks)
        lines.extend(_dump_edge(edge) for edge in self.edges)
        lines.extend(_dump_interval(interval) for interval in self.intervals)
        return "\n".join(lines)


def _yes_no(value: bool) -> str:
    return "yes" if value else "no"


def _dump_block(block: BasicBlock) -> str:
    def identities(values: Tuple[int, ...]) -> str:
        return ",".join(str(value) for value in values) if values else "-"

    return (f"block {block.identity} offsets={identities(block.offsets)} "
            f"reachable={_yes_no(block.reachable)} "
            f"predecessors={identities(block.predecessors)} "
            f"successors={identities(block.successors)}")


def _dump_edge(edge: BlockEdge) -> str:
    source = "external" if edge.source_block is None else str(edge.source_block)
    if edge.target_block is not None:
        target = str(edge.target_block)
    elif edge.is_exit:
        target = "exit"
    else:
        target = "external"
    polarity = "-" if edge.polarity is None else ("true" if edge.polarity else "false")
    exit_kind = "-" if edge.exit_kind is None else edge.exit_kind.value
    interval = "-" if edge.interval_identity is None else str(edge.interval_identity)
    target_offset = "-" if edge.target_offset is None else str(edge.target_offset)
    return (f"edge {source}->{target} kind={edge.kind.value} polarity={polarity} "
            f"exit_kind={exit_kind} interval={interval} back={_yes_no(edge.is_back)} "
            f"source_offset={edge.source_offset} target_offset={target_offset}")


def _dump_interval(interval: ProtectedInterval) -> str:
    return (f"interval {interval.identity} start={interval.start} end={interval.end} "
            f"handler_target={interval.handler_target} depth={interval.depth} "
            f"lasti={_yes_no(interval.lasti)} source={interval.source.value}")


def _evidence_key(edge: EvidenceEdge) -> Tuple[int, str, int, int, str, int, bool]:
    polarity = 0 if edge.polarity is None else (2 if edge.polarity else 1)
    return (edge.source_offset, edge.kind.value,
            -1 if edge.target_offset is None else edge.target_offset, polarity,
            "" if edge.exit_kind is None else edge.exit_kind.value,
            -1 if edge.interval_identity is None else edge.interval_identity, edge.is_back)


def _interval_key(interval: ProtectedInterval) -> Tuple[int, int, int, int, int, bool, str]:
    return (interval.identity, interval.start, interval.end, interval.handler_target,
            interval.depth, interval.lasti, interval.source.value)


def _canonical(evidence: CodeEvidence) -> CodeEvidence:
    """The evidence with intervals and edges in an input-order-independent order."""
    return CodeEvidence(tuple(sorted(evidence.intervals, key=_interval_key)),
                        tuple(sorted(evidence.edges, key=_evidence_key)))


def _is_unconditional(edge: EvidenceEdge, next_offset: Dict[int, int]) -> bool:
    """Whether a NORMAL edge is an unconditional jump, not plain fallthrough.

    Extraction spells plain fallthrough as a NORMAL edge to the next instruction
    with no polarity, a conditional's companion fallthrough with the opposite
    polarity, and an unconditional jump as a NORMAL edge to its target. A jump to
    the immediately following instruction is indistinguishable from fallthrough,
    and needs no distinction: control reaches that instruction either way, so the
    block simply continues through it.
    """
    return edge.kind is EdgeKind.NORMAL and edge.polarity is None \
        and edge.target_offset != next_offset.get(edge.source_offset)


def _leaders(offsets: Sequence[int], next_offset: Dict[int, int],
             evidence: CodeEvidence) -> Set[int]:
    """Block-start offsets: entry, edge targets, transfer fallthroughs, boundaries."""
    in_stream = set(offsets)
    leaders = {offsets[0]}
    for interval in evidence.intervals:
        leaders.update(boundary for boundary in
                       (interval.start, interval.end, interval.handler_target)
                       if boundary in in_stream)
    for edge in evidence.edges:
        # Jump and handler targets are leaders; a plain or companion fallthrough
        # target is not one by virtue of being fallen through to -- the companion
        # case is covered by the fallthrough-after-conditional rule below, and
        # making every fallthrough a leader would split every block per instruction.
        if edge.target_offset in in_stream and (
                edge.kind in (EdgeKind.CONDITIONAL, EdgeKind.BACK, EdgeKind.EXCEPTION,
                              EdgeKind.CLEANUP)
                or _is_unconditional(edge, next_offset)):
            leaders.add(edge.target_offset)
        if edge.kind in (EdgeKind.CONDITIONAL, EdgeKind.BACK, EdgeKind.EXIT) \
                or _is_unconditional(edge, next_offset):
            fallthrough = next_offset.get(edge.source_offset)
            if fallthrough is not None:
                leaders.add(fallthrough)
    return leaders


def _group_offsets(offsets: Sequence[int], leaders: Set[int]) -> List[Tuple[int, ...]]:
    """Split sorted unique offsets into one tuple per block, at the leaders."""
    groups: List[List[int]] = []
    for offset in offsets:
        if offset in leaders or not groups:
            groups.append([offset])
        else:
            groups[-1].append(offset)
    return [tuple(group) for group in groups]


def _source_block(edge: EvidenceEdge, offset_to_block: Dict[int, int],
                  block_starts: Sequence[int], last_offset: int) -> Optional[int]:
    """The block an edge leaves, or ``None`` when its source is outside the stream.

    An exception/cleanup edge's source is its interval's start, which is a leader
    where it names an instruction; where it falls between instructions, the block
    containing it is the interval-start block the transfer is modelled from.
    """
    if edge.source_offset in offset_to_block:
        return offset_to_block[edge.source_offset]
    if edge.kind in (EdgeKind.EXCEPTION, EdgeKind.CLEANUP) \
            and block_starts and block_starts[0] <= edge.source_offset <= last_offset:
        return bisect_right(block_starts, edge.source_offset) - 1
    return None


def _block_edges(evidence: CodeEvidence, offset_to_block: Dict[int, int],
                 block_starts: Sequence[int], offsets: Sequence[int],
                 next_offset: Dict[int, int]) -> List[BlockEdge]:
    """Lift evidence edges to blocks, dropping intra-block plain fallthrough.

    A plain fallthrough edge inside one block is the block's own sequencing, not a
    transfer; every other edge is kept, including a conditional or back edge whose
    source and target share a block (a self-loop), and the recorded exit and
    external edges.
    """
    edges: List[BlockEdge] = []
    for edge in evidence.edges:
        source = _source_block(edge, offset_to_block, block_starts,
                               offsets[-1] if offsets else -1)
        target = offset_to_block.get(edge.target_offset) \
            if edge.target_offset is not None else None
        plain = edge.kind is EdgeKind.NORMAL and edge.polarity is None \
            and edge.target_offset == next_offset.get(edge.source_offset)
        if plain and source is not None and source == target:
            continue
        edges.append(BlockEdge(source, target, edge))
    edges.sort(key=lambda block_edge: (
        -1 if block_edge.source_block is None else block_edge.source_block,
        _evidence_key(block_edge.evidence),
        -1 if block_edge.target_block is None else block_edge.target_block))
    return edges


def _reachable(entry: int, successors: Sequence[Set[int]]) -> Set[int]:
    """Block identities reachable from ``entry``, following block edges only."""
    seen: Set[int] = set()
    work = [entry]
    while work:
        identity = work.pop()
        if identity in seen:
            continue
        seen.add(identity)
        work.extend(sorted(successors[identity], reverse=True))
    return seen

_POP_OPS = frozenset({"POP_TOP", "POP_ITER", "POP_EXCEPT", "POP_BLOCK"})

def _mid_block_break_pop(effective: List[Tuple[str, Optional[int]]]) -> bool:
    """Whether a mid-block pop run is a break after arm work.

    Work in the break arm before the break (``g()`` or ``y = 1``, then
    ``break``) merges into the threaded block, so the iterator pop sits
    mid-block, followed by the tail code or by a jump to the merge
    block. It still names the break when the pop is break-like -- a
    run of pops (the work statement's pop beside the iterator's), a
    pop starting a later line than the work, or a pop after a store
    completing an assignment -- where an expression statement's pop
    follows its call on the call's line, as does a with-exit pop, and
    a return arm's first pop is that expression pop. Code after the
    pop must start at least two lines later, the loop-else clause
    sitting between the break and the tail.
    """
    for start in range(1, len(effective)):
        if effective[start][0] not in _POP_OPS \
                or effective[start - 1][0] in _POP_OPS:
            continue
        end = start
        while end < len(effective) and effective[end][0] in _POP_OPS:
            end += 1
        if not any(name != "POP_BLOCK" for name, _ in effective[start:end]):
            continue
        previous, previous_line = effective[start - 1]
        pop_line = effective[start][1]
        break_like = end - start >= 2 \
            or (pop_line is not None and previous_line is not None
                and pop_line > previous_line) \
            or previous.startswith(("STORE_", "DELETE_"))
        if not break_like:
            continue
        tail = effective[end:]
        if len(tail) == 1 and tail[0][0] in _STUB_TAIL_OPS:
            return True
        # The gap is measured from the run's last pop, the iterator's:
        # a return arm's expression pop can sit lines before its return
        # (blank lines, a folded constant) beside the iterator pop.
        pop_line = effective[end - 1][1]
        if not tail or pop_line is None or tail[0][1] is None \
                or tail[0][1] < pop_line + 2:
            continue
        return True
    return False


def _break_copy(effective: List[Tuple[str, Optional[int]]]) -> bool:
    """Whether a handler-exit pop run precedes code two-plus lines on.

    That gap is the loop-``else`` clause between a ``break`` and the
    tail merged into its block, as in a handler's break copy; a
    handler return's pops sit on the return's own line. The gap
    alone is not evidence: a handler ``raise`` after a blank line
    sits two-plus lines past its match pops, which carry no
    ``POP_EXCEPT`` because the raise keeps the exception state,
    where a break leaving a handler pops it (in the gap run, or
    before cleanup work merged into the same block). Require that
    handler-exit evidence at or before the gap run.
    """
    body = effective[1:] if effective and effective[0][0] in {"NOP", "RESUME"} \
        else effective
    index = 0
    while index < len(body):
        if body[index][0] not in _POP_OPS:
            index += 1
            continue
        end = index
        while end < len(body) and body[end][0] in _POP_OPS:
            end += 1
        tail = body[end:]
        pop_line = body[end - 1][1]
        gap = pop_line is not None and tail and tail[0][1] is not None \
            and tail[0][1] >= pop_line + 2
        if gap and tail[0][0] not in _STUB_TAIL_OPS \
                and any(name != "POP_BLOCK" for name, _ in body[index:end]) \
                and any(name == "POP_EXCEPT" for name, _ in body[:end]):
            return True
        index = end
    return False


def _stub_kind(block: Sequence[Tuple[AbstractSet[str], AbstractSet[Optional[int]]]]
               ) -> Tuple[bool, bool, bool, bool, bool, bool, bool, bool, bool]:
    """Whether a block is a cleanup stub / pop stub, from opnames and lines.

    ``block`` holds, per offset, every opname and start line seen there, so
    a duplicated offset (a cache entry beside the real instruction)
    classifies the same however the duplicates were ordered: an offset
    counts as the cleanup or pop it names when every other name there is
    filler, and an ambiguous offset (two real names) is no stub at all.
    """
    effective: List[Tuple[str, Optional[int]]] = []
    for opnames, lines in block:
        named = opnames - _STUB_FILLER_OPS
        if len(named) > 1:
            return (False,) * 9
        if named:
            line = next(iter(lines)) if len(lines) == 1 else None
            effective.append((next(iter(named)), line))
    if not effective:
        return (False,) * 9
    names = [name for name, _ in effective]
    break_copy = _break_copy(effective)
    cleanup = names[0] == "END_FOR" and all(
        name in _POP_OPS or name == "END_FOR" for name in names)
    jump_stub = names[-1] in _STUB_TAIL_OPS and all(
        name == "NOP" for name in names[:-1])
    explicit_jump = len(effective) >= 2 \
        and names[-1] in _STUB_TAIL_OPS - {"RERAISE"} \
        and effective[-1][1] is not None \
        and effective[-2][1] is not None \
        and effective[-1][1] > effective[-2][1]
    # The branch jump carries the guard statement's opening line,
    # which a multiline compound guard puts behind its later
    # operands; only the operand lines name body work before a
    # duplicated condition, whose operand line goes back.
    guard_lines = [line for name, line in effective
                   if name != "NOP" and not name.startswith("POP_JUMP")
                   and line is not None]
    guard_only = any(name.startswith("POP_JUMP") for name in names) \
        and guard_lines == sorted(guard_lines)
    # A while-True head marker merged with the first guard/work: the
    # marker sits on the loop line, the code after it on a later line.
    # A genuine condition block starts with the condition itself.
    head = effective[1:] if names[0] == "RESUME" else effective
    head_marker = len(head) >= 2 \
        and head[0][0] in {"NOP", "SETUP_LOOP"} \
        and head[0][1] is not None \
        and any(line is not None and line > head[0][1]
                for _name, line in head[1:])
    # An inline finally copy carries a marker for the try and for
    # the exit inside it, then the cleanup work and the jump; a
    # closing work block's jump back carries the loop line too,
    # but holds no such markers.
    cleanup_jump = len(effective) >= 2 \
        and names[-1] in _STUB_TAIL_OPS - {"RERAISE"} \
        and effective[-1][1] is not None \
        and effective[-2][1] is not None \
        and len({line for name, line in effective
                     if name in {"NOP", "SETUP_FINALLY", "SETUP_WITH",
                                 "POP_BLOCK"}}) >= 2
    # Pop stub: pops (a leading NOP is a try/with marker), then at most a
    # jump/reraise, or code starting on a later line than the pop -- a break
    # threaded to the following tail, however long that tail is (``return
    # 2``, or ``k(); return 2`` on one line after the loop). A return arm
    # in a for loop pops the iterator on the return's own line and is not a
    # stub. Lines here are inferred lines (see cfg_from_evidence): a pop
    # that does not start its line still carries the break's line.
    body = effective[1:] if names[0] == "NOP" else effective
    pops = 0
    while pops < len(body) and body[pops][0] in _POP_OPS:
        pops += 1
    # A bare POP_BLOCK jump is a try-else/finally normal exit, not a break
    # or handler exit; it does not stop the mid-block scan below.
    leading = any(name != "POP_BLOCK" for name, _ in body[:pops])
    tail = body[pops:]
    if leading and (not tail
                    or (len(tail) == 1 and tail[0][0] in _STUB_TAIL_OPS)):
        return cleanup, True, jump_stub, False, explicit_jump, cleanup_jump, \
            guard_only, head_marker, break_copy
    if leading and tail:
        pop_line = body[pops - 1][1]
        # The fourth flag names the ambiguous next-line tail: a
        # try/else return pop sits on the ``else:`` line before its
        # return. A tail at least two lines past the pop has the
        # loop-``else`` clause between a ``break`` and its tail, so
        # the pop is the break's however it is entered.
        threaded = pop_line is not None and tail[0][1] is not None \
            and tail[0][1] == pop_line + 1
        if pop_line is not None and tail[0][1] is not None \
                and tail[0][1] > pop_line:
            return cleanup, True, jump_stub, threaded, explicit_jump, \
                cleanup_jump, guard_only, head_marker, break_copy
    return cleanup, _mid_block_break_pop(effective), jump_stub, False, \
        explicit_jump, cleanup_jump, guard_only, head_marker, break_copy


def _threaded_tails(blocks: Tuple[BasicBlock, ...],
                    edges: Sequence[BlockEdge],
                    opnames_at: Dict[int, Set[str]],
                    lines_at: Dict[int, Set[Optional[int]]]) -> Tuple[int, ...]:
    """Branch targets a break guard threads straight to the tail."""
    def line_of(offset: int) -> Optional[int]:
        lines = lines_at[offset]
        return next(iter(lines)) if len(lines) == 1 else None

    threaded_tails = set()
    for edge in edges:
        if edge.evidence.polarity is None or edge.source_block is None \
                or edge.target_block is None:
            continue
        guard_line = line_of(blocks[edge.source_block].offsets[-1])
        if guard_line is None:
            continue
        marker_lines = set()
        offsets = list(blocks[edge.target_block].offsets)
        # A final break guard's arm can be only the break's NOP
        # marker, falling through into the tail after it (the jump
        # optimised away where an earlier break already reaches
        # that tail): look through that marker block to the tail's
        # first real instruction, on the same line evidence.
        if all(opnames_at[offset]
               <= {"NOP", "NOT_TAKEN", "CACHE", "RESUME", "EXTENDED_ARG"}
               for offset in offsets) \
                and any(opnames_at[offset] == {"NOP"}
                        for offset in offsets) \
                and len(blocks[edge.target_block].successors) == 1:
            successor = blocks[edge.target_block].successors[0]
            offsets += blocks[successor].offsets
        for offset in offsets:
            if opnames_at[offset] <= {"NOP", "NOT_TAKEN", "CACHE", "RESUME", "EXTENDED_ARG"}:
                if opnames_at[offset] == {"NOP"}:
                    marker_lines.add(line_of(offset))
                continue
            target_line = line_of(offset)
            # A try/with arm carries a NOP marker per statement line
            # (try, then the exit inside it) before its cleanup work;
            # a break tail carries only the break's own marker. A
            # return arm popping the iterator first is not a tail.
            if target_line is not None and target_line >= guard_line + 2 \
                    and len(marker_lines) <= 1 \
                    and not opnames_at[offset] <= _POP_OPS:
                threaded_tails.add(edge.target_block)
            break
    return tuple(sorted(threaded_tails))


def cfg_from_evidence(instrs: Sequence[BytecodeInstruction],
                      evidence: CodeEvidence) -> ControlFlowGraph:
    """Build the CFG of one code object from its instructions and evidence. Pure.

    ``instrs`` are read by offset only, so their order does not matter (duplicate
    offsets collapse to one), and neither does the order of the evidence's edges
    and intervals. An empty instruction list
    yields an empty graph whose recorded edges, if the evidence carries any, have
    no source or target block.
    """
    offsets = sorted({ins.offset for ins in instrs})
    opnames_at: Dict[int, Set[str]] = {}
    starts_at: Dict[int, Set[Optional[int]]] = {}
    for ins in instrs:
        opnames_at.setdefault(ins.offset, set()).add(ins.opname)
        starts_at.setdefault(ins.offset, set()).add(ins.starts_line)
    # Inferred line per offset: starts_line names only the first instruction
    # of a line, so carry the most recent line start forward in offset
    # order. A break pop after ``if x:`` on the same line then carries that
    # line, where its own starts_line is None. An offset whose duplicates
    # disagree on the line is ambiguous and carries none.
    lines_at: Dict[int, Set[Optional[int]]] = {}
    current_line: Optional[int] = None
    for offset in offsets:
        starts = {line for line in starts_at[offset] if line is not None}
        if len(starts) == 1:
            current_line = next(iter(starts))
            lines_at[offset] = {current_line}
        elif starts:
            current_line = None
            lines_at[offset] = {None}
        else:
            lines_at[offset] = {current_line}
    canonical = _canonical(evidence)
    if not offsets:
        edges = _block_edges(canonical, {}, [], [], {})
        return ControlFlowGraph((), tuple(edges), canonical, None)
    next_offset = {offset: offsets[idx + 1] for idx, offset in enumerate(offsets[:-1])}
    groups = _group_offsets(offsets, _leaders(offsets, next_offset, canonical))
    offset_to_block = {offset: identity for identity, group in enumerate(groups)
                       for offset in group}
    edges = _block_edges(canonical, offset_to_block, [group[0] for group in groups],
                         offsets, next_offset)
    predecessors: List[Set[int]] = [set() for _ in groups]
    successors: List[Set[int]] = [set() for _ in groups]
    for edge in edges:
        if edge.source_block is not None and edge.target_block is not None:
            successors[edge.source_block].add(edge.target_block)
            predecessors[edge.target_block].add(edge.source_block)
    reachable = _reachable(0, successors)
    blocks = tuple(BasicBlock(identity, group, tuple(sorted(predecessors[identity])),
                              tuple(sorted(successors[identity])), identity in reachable)
                   for identity, group in enumerate(groups))
    stub_kinds = [_stub_kind([(opnames_at[offset], lines_at[offset])
                               for offset in block.offsets])
                  for block in blocks]
    cleanup_blocks = tuple(block.identity for block, kind in zip(blocks, stub_kinds)
                           if kind[0])
    # A pop-then-code block entered by plain fallthrough is a return arm
    # whose pop is attributed to an enclosing ``else:``/``finally:`` line
    # (try/else return), not a break threaded to the tail: a threaded
    # break is entered from its guard branch (polarity set) or a jump.
    fallthrough_entered = {edge.target_block for edge in edges
                           if edge.kind is EdgeKind.NORMAL
                           and edge.evidence.polarity is None}
    # A branching-work join is also entered by a branch from the arm
    # that skips the work; only a block entered solely by fallthrough
    # is the try/else return arm the exclusion names.
    branch_entered = {edge.target_block for edge in edges
                      if edge.evidence.polarity is not None
                      or (edge.kind is EdgeKind.NORMAL
                          and edge.target_block is not None
                          and edge.source_block is not None
                          and edge.target_block != edge.source_block + 1)}
    pop_stub_blocks = tuple(block.identity for block, kind in zip(blocks, stub_kinds)
                            if kind[1] and not (kind[3]
                                                and block.identity in fallthrough_entered
                                                and block.identity not in branch_entered))
    jump_stub_blocks = tuple(block.identity for block, kind in zip(blocks, stub_kinds)
                             if kind[2])
    explicit_jump_blocks = tuple(
        block.identity for block, kind in zip(blocks, stub_kinds) if kind[4])
    cleanup_jump_blocks = tuple(
        block.identity for block, kind in zip(blocks, stub_kinds) if kind[5])
    guard_only_blocks = tuple(
        block.identity for block, kind in zip(blocks, stub_kinds) if kind[6])
    head_marker_blocks = tuple(
        block.identity for block, kind in zip(blocks, stub_kinds) if kind[7])
    break_copy_blocks = tuple(
        block.identity for block, kind in zip(blocks, stub_kinds) if kind[8])

    threaded_tails = _threaded_tails(blocks, edges, opnames_at, lines_at)
    same_line_branches, later_line_jump_stubs, work_branches, branch_lines, \
        jump_lines, for_iter_blocks, max_block_lines = \
        _line_signals(blocks, edges, jump_stub_blocks, opnames_at, lines_at)
    terminal_offsets = {edge.source_offset for edge in edges if edge.is_exit}
    by_offset = {ins.offset: ins for ins in instrs}
    terminal_copies = tuple(
        tuple((ins.opname, ins.arg, ins.starts_line) for ins in
              (by_offset[offset] for offset in block.offsets)
              if ins.opname not in {"END_FOR", "POP_ITER", "POP_TOP",
                                    "CACHE", "EXTENDED_ARG", "NOP"})
        if block.end_offset in terminal_offsets else None
        for block in blocks)
    return ControlFlowGraph(blocks, tuple(edges), canonical, 0, cleanup_blocks,
                            pop_stub_blocks, jump_stub_blocks,
                            explicit_jump_blocks, cleanup_jump_blocks,
                            threaded_tails, guard_only_blocks,
                            head_marker_blocks, same_line_branches,
                            later_line_jump_stubs, work_branches,
                            break_copy_blocks, branch_lines, jump_lines,
                            for_iter_blocks, max_block_lines,
                            frozenset(block.identity for block in blocks
                                      if "RAISE_VARARGS" in opnames_at[block.end_offset]),
                            frozenset(block.identity for block in blocks
                                      if any(opnames_at[offset] & {"DUP_TOP", "COPY"}
                                             for offset in block.offsets)
                                      and any(opnames_at[offset] & {"ROT_THREE", "SWAP"}
                                              for offset in block.offsets)),
                            frozenset(block.identity for block in blocks if all(
                                opnames_at[offset] <= _STUB_FILLER_OPS | {"NOP"}
                                for offset in block.offsets)),
                            frozenset(block.identity for block in blocks if all(
                                opnames_at[offset] <= _STUB_FILLER_OPS | _POP_OPS
                                | _STUB_TAIL_OPS | {"NOP", "SWAP", "ROT_TWO", "END_FOR"}
                                for offset in block.offsets)),
                            frozenset(block.identity for block in blocks if any(
                                opnames_at[offset] & {"UNPACK_SEQUENCE", "UNPACK_EX"}
                                for offset in block.offsets)), terminal_copies)


def build_cfg(instrs: Sequence[BytecodeInstruction],
              entries: Iterable[ExceptionTableEntry] = ()) -> ControlFlowGraph:
    """Extract evidence from one code object and build its CFG (#81). Pure.

    ``entries`` are the parsed exception table (3.11+); on 3.9/3.10 pass none and
    the ``SETUP_*`` blocks supply the intervals, exactly as for
    :func:`~pycrefine.analysis.evidence.extract_evidence`. Instructions are read
    in offset order, so for distinct offsets their input order does not matter
    here either; instructions sharing an offset keep their relative order into
    extraction.
    """
    ordered = sorted(instrs, key=lambda ins: ins.offset)
    return cfg_from_evidence(ordered, extract_evidence(ordered, entries))


def _dominators(graph: ControlFlowGraph) -> Dict[int, Set[int]]:
    """Dominator sets of reachable blocks, by iterative intersection."""
    reachable = [block.identity for block in graph.blocks if block.reachable]
    dominators = {identity: set(reachable) for identity in reachable}
    if graph.entry_block is not None:
        dominators[graph.entry_block] = {graph.entry_block}
    changed = True
    while changed:
        changed = False
        for identity in reachable:
            if identity == graph.entry_block:
                continue
            predecessors = [pred for pred in graph.blocks[identity].predecessors
                            if pred in dominators]
            if not predecessors:
                continue
            new = set.intersection(*(dominators[pred] for pred in predecessors))
            new.add(identity)
            if new != dominators[identity]:
                dominators[identity] = new
                changed = True
    return dominators


def _can_reach_header(graph: ControlFlowGraph, start: int, header: int,
                      barriers: Set[int]) -> bool:
    """Whether ``start`` reaches ``header`` without passing a barrier."""
    seen: Set[int] = set()
    work = [start]
    while work:
        identity = work.pop()
        if identity == header:
            return True
        if identity in seen or identity in barriers:
            continue
        seen.add(identity)
        work.extend(graph.blocks[identity].successors)
    return False


def _reraise_only(graph: ControlFlowGraph, identity: int) -> bool:
    """Whether a block only re-raises: a handler wrapper leaf, not a merge."""
    outgoing = graph.outgoing_edges(identity)
    return bool(outgoing) and all(
        edge.is_exit and edge.exit_kind is ExitKind.RERAISE for edge in outgoing)
