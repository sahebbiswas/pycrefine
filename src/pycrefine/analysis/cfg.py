"""Explicit control-flow graph over version-neutral evidence (#81), shadow only.

The graph is built from :func:`~pycrefine.analysis.evidence.extract_evidence` output, so
every supported layout (3.9/3.10 ``SETUP_*`` blocks, 3.11+ exception tables, 3.14/3.15
cold handlers) yields the same block/edge vocabulary. Basic blocks start at leaders:
the entry instruction, every in-stream jump or handler target, the fallthrough
after a conditional, unconditional or exit transfer, and in-stream protected
interval boundaries (start and end). That no block spans protected and unprotected
code is a property of extraction-supplied evidence, whose boundaries fall on
instruction offsets (or past the stream): a boundary between instructions names no
leader offset, so it lies inside its containing block instead of splitting it.
Block edges carry the evidence edge they came from -- kind, polarity, exit kind,
interval identity and back-edge flag -- unchanged.

This module assigns no semantic region ownership. Whether a jump is a ``break`` or a
``continue``, and which handler section belongs to which try, is #459's job, performed
from this graph and the evidence under it; accordingly no ``ExitKind.BREAK`` or
``ExitKind.CONTINUE`` is invented here. Nothing consumes the graph yet, so no
decompiler output changes. Shadow is not permanent by default: heuristic retirement
is the success criterion (#117 section 9) -- when region recovery (#459) consumes
this graph for a construct, the heuristic that construct previously relied on
(handler classification windows, merge-label and suppression sets) is deleted in the
same change, not merely re-hosted behind the graph.

Reachability is as written: dead handler copies the compiler emitted are reported
unreachable rather than dropped. An exception/cleanup transfer is modelled once per
protected interval, from the block containing the interval's start, not once per
protected instruction. An exit edge (target ``None``) and an edge whose target lies
outside the instruction stream are recorded with no target block; they contribute no
successor. For instructions at distinct offsets, input order does not matter:
instructions are read by offset and edges and intervals are canonicalised (intervals
into identity order, not offset order), so the debug dump is deterministic.
Instructions sharing an offset keep their relative order into extraction under
:func:`build_cfg`; :func:`cfg_from_evidence` reads offsets only, so duplicates there
collapse to the one offset.
"""
from bisect import bisect_right
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from ..instructions import BytecodeInstruction
from .evidence import (CodeEvidence, EdgeKind, EvidenceEdge, ExitKind, ProtectedInterval,
                       extract_evidence)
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
class ControlFlowGraph:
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
        for block in self.blocks:
            if offset in block.offsets:
                return block
        return None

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
        lines = [f"cfg blocks={len(self.blocks)} edges={len(self.edges)} entry={entry}"]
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
    return ControlFlowGraph(blocks, tuple(edges), canonical, 0)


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
