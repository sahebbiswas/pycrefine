"""Shared DAG context and fallthrough-merge equivalence (#460), shadow only.

A condition DAG's arms can name the same fallthrough merge through
different blocks: jump stubs to an outer header, a stub to the tail
beside an arm branching straight there, and the tail copies a
duplicated ternary condition's arms each thread to. These helpers
name that equivalence so shape recognition, exit classification and
post-loop seeding all treat the copies as one merge.
"""
from dataclasses import dataclass
from typing import AbstractSet, Dict, List, Optional, Sequence, Set

from .cfg import BlockEdge, ControlFlowGraph
from .evidence import EdgeKind


@dataclass(frozen=True)
class _DagContext:
    """Graph, dominators, loop headers and natural core for DAG searches."""

    graph: ControlFlowGraph
    dominators: Dict[int, Set[int]]
    headers: AbstractSet[int]
    core: Set[int]
    equivalents: Optional[AbstractSet[int]] = None


def _branch_targets(graph: ControlFlowGraph, identity: int) -> List[int]:
    """The two targets of a conditional branch and its companion edge."""
    return [edge.target_block for edge in graph.outgoing_edges(identity)
            if edge.polarity is not None
            and edge.target_block is not None
            and edge.kind in (EdgeKind.NORMAL, EdgeKind.CONDITIONAL)]


def _join_block(graph: ControlFlowGraph, identity: int) -> bool:
    """A forward jump/join block: condition flow, not work or cleanup.

    A jump stub on the condition's line, or a bare marker block
    (NOP / NOT_TAKEN) condition arms join through. A break or
    continue stub jumps on its own later line, and a pop stub is
    iterator/exception cleanup; neither is condition flow.
    """
    return len(graph.blocks[identity].successors) == 1 \
        and len(graph.blocks[identity].offsets) <= 2 \
        and identity not in graph.pop_stub_blocks \
        and not (identity in graph.jump_stub_blocks
                 and (identity in graph.later_line_jump_stub_blocks
                      or identity in graph.threaded_tail_blocks))


def _fallthrough_equivalents(ctx: _DagContext, body_entry: int,
                             fallthrough: int) -> Set[int]:
    """Blocks naming the same fallthrough merge as ``fallthrough``.

    An inner loop exiting to its outer header gets a separate jump
    stub per condition copy (initial, duplicated, compound chain),
    each on the condition's line; they are one merge. A ternary
    condition's arms likewise exit through a jump stub to the tail
    beside the arm branching straight there, and a duplicated
    condition's arm exits through a stub to the tail the other arm
    names directly. A break or continue stub jumps on its own
    later line and is not part of the merge.
    """
    graph = ctx.graph

    def stubs_to(target: int) -> Set[int]:
        # Predecessors only: scanning every block here made
        # sequential-loop bodies quadratic in their block count.
        return {predecessor
                for predecessor in graph.blocks[target].predecessors
                if graph.blocks[predecessor].reachable
                and _join_block(graph, predecessor)
                and graph.blocks[predecessor].successors == (target,)}

    if not _join_block(graph, fallthrough):
        return {fallthrough} | stubs_to(fallthrough)
    successors = graph.blocks[fallthrough].successors
    if successors[0] == body_entry:
        return {fallthrough}
    if successors[0] in ctx.dominators.get(body_entry, ()):
        # Stubs to the same outer header; the header itself is not
        # a fallthrough target.
        return stubs_to(successors[0]) | {fallthrough}
    return {fallthrough, successors[0]} | stubs_to(successors[0])


def _join_to(graph: ControlFlowGraph, identity: int, header: int) -> bool:
    """Whether ``identity`` reaches ``header`` through join blocks."""
    seen = set()
    while identity != header and identity not in seen:
        seen.add(identity)
        if not _join_block(graph, identity):
            return False
        identity = graph.blocks[identity].successors[0]
    return identity == header


def _header_ancestors(ctx: _DagContext, header: int) -> Set[int]:
    """Blocks entering ``header`` directly or through a join stub.

    A ternary condition's arms join before the body entry, so no
    initial condition block branches straight to it; the branch
    blocks behind those join stubs are the initial condition.
    """
    graph = ctx.graph
    ancestors = set()
    work = list(graph.blocks[header].predecessors)
    while work:
        identity = work.pop()
        if identity in ancestors or identity in ctx.core:
            continue
        ancestors.add(identity)
        if _join_to(graph, identity, header):
            work.extend(graph.blocks[identity].predecessors)
    return ancestors


def _duplicated_equivalents(ctx: _DagContext, body_entry: int,
                            fallthrough: int,
                            back_edges: Sequence[BlockEdge]) -> Set[int]:
    """Every fallthrough-merge block the duplicated candidates name.

    A duplicated ternary condition's arms each thread to their own
    copy of the tail, beside the copy the initial condition names;
    all are the one fallthrough merge.
    """
    graph = ctx.graph
    equivalents = _fallthrough_equivalents(ctx, body_entry, fallthrough)
    for edge in back_edges:
        source = edge.source_block
        if source is None:
            continue
        candidate = source
        if source in graph.jump_stub_blocks:
            if source in graph.later_line_jump_stub_blocks \
                    or source in graph.threaded_tail_blocks:
                continue
            predecessors = graph.blocks[source].predecessors
            if len(predecessors) != 1:
                continue
            candidate = predecessors[0]
        for target in _branch_targets(graph, candidate):
            if target not in ctx.core and target != body_entry:
                equivalents.add(target)
                equivalents |= _fallthrough_equivalents(
                    ctx, body_entry, target)
    # The initial condition's own exit copy: a constant arm's
    # duplicated exit threads to one tail copy, the initial arm
    # branches to another, and neither names the other.
    for ancestor in _header_ancestors(ctx, body_entry):
        for target in _branch_targets(graph, ancestor):
            if target in ctx.core or target == body_entry \
                    or _join_to(graph, target, body_entry) \
                    or any(_join_to(graph, inner, body_entry)
                           for inner in _branch_targets(graph, target)):
                continue
            equivalents.add(target)
            equivalents |= _fallthrough_equivalents(
                ctx, body_entry, target)
    return equivalents
