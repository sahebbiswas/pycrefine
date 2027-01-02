"""Shared DAG context and fallthrough-merge equivalence (#460), shadow only.

A condition DAG's arms can name the same fallthrough merge through
different blocks: jump stubs to an outer header, a stub to the tail
beside an arm branching straight there, and the tail copies a
duplicated ternary condition's arms each thread to. These helpers
name that equivalence so shape recognition, exit classification and
post-loop seeding all treat the copies as one merge.
"""
from dataclasses import dataclass
from typing import (AbstractSet, Dict, Iterator, List, Optional,
                    Sequence, Set, Tuple)

from .cfg import BlockEdge, ControlFlowGraph
from .evidence import EdgeKind, ExitKind


class _CoreUnion(AbstractSet[int]):
    """Two natural cores as one membership set, without copying.

    Building the union set for every header pair is cubic on
    sequential rotated loops, whose cores each reach back through
    every earlier loop; membership is all the DAG searches read.
    """

    def __init__(self, first: AbstractSet[int],
                 second: AbstractSet[int]) -> None:
        self._first = first
        self._second = second

    def __contains__(self, identity: object) -> bool:
        return identity in self._first or identity in self._second

    def __iter__(self) -> Iterator[int]:
        return iter(dict.fromkeys([*self._first, *self._second]))

    def __len__(self) -> int:
        return len(set(self._first) | set(self._second))


@dataclass(frozen=True)
class _DagContext:
    """Graph, dominators, loop headers and natural core for DAG searches."""

    graph: ControlFlowGraph
    dominators: Dict[int, Set[int]]
    headers: AbstractSet[int]
    core: AbstractSet[int]
    equivalents: Optional[AbstractSet[int]] = None


def _branch_targets(graph: ControlFlowGraph, identity: int) -> List[int]:
    """The two targets of a conditional branch and its companion edge."""
    return [edge.target_block for edge in graph.outgoing_edges(identity)
            if edge.polarity is not None
            and edge.target_block is not None
            and edge.kind in (EdgeKind.NORMAL, EdgeKind.CONDITIONAL)]


def _branch_line(graph: ControlFlowGraph, identity: int) -> Optional[int]:
    """A block's conditional-branch line, where the graph names it."""
    if 0 <= identity < len(graph.branch_lines):
        return graph.branch_lines[identity]
    return None

def _pure_return_copy(graph: ControlFlowGraph, identity: int) -> bool:
    """Whether a block is only a return stub (value already computed).

    A tail-less loop's fallthrough is the implicit ``return None``
    copy each condition arm threads to, a pop plus that return on
    a chained arm; a return arm computing its value, or carrying
    work before the return, is a longer block.
    """
    return len(graph.blocks[identity].offsets) <= 3 \
        and not graph.blocks[identity].successors \
        and any(edge.is_exit and edge.exit_kind is ExitKind.RETURN
                for edge in graph.outgoing_edges(identity))


def _chained_pop_join(graph: ControlFlowGraph, target: int,
                      source: int, destination: int) -> bool:
    """Whether ``target`` is a chained arm's pop joining ``destination``.

    The leftover operand pops before the merge the other arm
    names: the tail on the non-negated arm, the body entry on
    the negated arm (``while not (0 < x < 5)``), where the pop
    is body-entry flow, not a break stub. The guard branches on
    to the next condition block on the same line, where a break
    pop's guard branches to remaining body work.
    """
    return target in graph.pop_stub_blocks \
        and graph.blocks[target].successors == (destination,) \
        and any(other != target
                and other in graph.same_line_branch_blocks
                for other in _branch_targets(graph, source))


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


def _normal_reachable(graph: ControlFlowGraph, start: int,
                      barriers: AbstractSet[int]) -> Set[int]:
    """Blocks reached from ``start`` by normal/conditional flow alone.

    Exception and cleanup transfers do not count: a handler or cleanup
    copy placed after the loop tail is cold code, not remaining body
    work after a guard arm.
    """
    seen: Set[int] = set()
    work = [start]
    while work:
        identity = work.pop()
        if identity in seen or (identity in barriers and identity != start):
            continue
        seen.add(identity)
        work.extend(edge.target_block
                    for edge in graph.outgoing_edges(identity)
                    if edge.target_block is not None
                    and edge.kind in (EdgeKind.NORMAL,
                                      EdgeKind.CONDITIONAL))
    return seen


def _inside_body_span(graph: ControlFlowGraph, start: int, target: int,
                      body: AbstractSet[int],
                      barriers: AbstractSet[int] = frozenset()) -> bool:
    """Whether ``target`` sits before remaining body work, not after it.

    A genuine fallthrough (``else`` clause or tail) sits after every
    body block normal flow reaches from the body entry. A guard arm --
    an else-arm ``break`` stub, a return arm, a continue stub -- sits
    before the remaining body and the closing jump, however the guard
    is spelled. Break stubs and the tail they jump to are not body
    blocks, so a genuine ``else`` before the tail is not caught.
    """
    reachable = _normal_reachable(graph, start, barriers | {target})
    return any(identity in body
               and graph.blocks[identity].start_offset
               > graph.blocks[target].start_offset
               for identity in reachable)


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
        # A chained comparison's leftover-operand pop
        # (``while 0 < x < 5``: the first comparison's false arm
        # pops before the tail the second arm names directly)
        # names the same merge. A break pop to that tail does
        # not: its guard's other arm is body work, where the
        # chained pop's guard branches on to the next condition
        # block on the same line (or is that next block itself,
        # in the duplicated copy).
        def chained_pop(identity: int) -> bool:
            if identity not in graph.pop_stub_blocks:
                return False
            for predecessor in graph.blocks[identity].predecessors:
                targets = _branch_targets(graph, predecessor)
                if identity in targets and (
                        predecessor in graph.comparison_chain_blocks
                        or any(parent in graph.comparison_chain_blocks
                               and _branch_line(graph, parent)
                               == _branch_line(graph, predecessor)
                               for parent in graph.blocks[predecessor].predecessors)):
                    return True
            return False

        return {predecessor
                for predecessor in graph.blocks[target].predecessors
                if graph.blocks[predecessor].reachable
                and (_join_block(graph, predecessor)
                     or chained_pop(predecessor))
                and graph.blocks[predecessor].successors == (target,)}

    if fallthrough in graph.pop_stub_blocks \
            and len(graph.blocks[fallthrough].successors) == 1:
        successor = graph.blocks[fallthrough].successors[0]
        if successor != body_entry \
                and fallthrough in stubs_to(successor):
            return {fallthrough, successor} | stubs_to(successor)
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


@dataclass
class _EquivalentsContext:
    """State the duplicated-equivalents search shares across its arms.

    ``branch_lines`` is the condition's branch-line set, read from
    the initial condition chain and the duplicated candidates
    behind closing back-edges: a multiline condition's blocks
    branch on each operand's line, in both copies, where a guard
    in the body branches after that span however same-line its
    later blocks are, so its return arm is no fallthrough copy.
    A guard written on the condition's closing line branches
    inside the span; the other witnesses separate that guard.
    ``initial_lines`` is the initial chain's share of that set
    alone: a candidate behind a back-edge names its own line
    in the union, so membership there cannot witness that the
    candidate is duplicated flow rather than a guard whose
    closing stub jumps back -- the initial chain naming its
    line can.
    """

    ctx: _DagContext
    body_entry: int
    core_max: int
    span_cache: Dict[int, bool]
    branch_lines: AbstractSet[int] = frozenset()
    initial_lines: AbstractSet[int] = frozenset()


def _condition_line(eq: _EquivalentsContext, identity: int) -> bool:
    """Whether a block branches on a condition line, where named."""
    line = _branch_line(eq.ctx.graph, identity)
    return line is None or not eq.branch_lines \
        or line in eq.branch_lines


def _chained_pop_target(graph: ControlFlowGraph, target: int,
                        source: Optional[int]) -> bool:
    """Whether ``target`` is a chained arm's pop into its tail copy.

    A chained comparison's first arm pops into its own copy of
    the tail return, before the body: its guard branches on to
    the next condition block on the same line, where an inner
    return arm's guard branches to body work. Tail-less, the
    pop merges with the implicit return into one pure return
    copy, which is no longer a pop stub.
    """
    return (target in graph.pop_stub_blocks
            or _pure_return_copy(graph, target)) \
        and not graph.blocks[target].successors \
        and source is not None \
        and any(other != target
                and other in graph.same_line_branch_blocks
                for other in _branch_targets(graph, source))


def _merge_target(eq: _EquivalentsContext, target: int,
                  source: Optional[int] = None) -> bool:
    """Whether a widened target names the fallthrough merge.

    The merge sits after the body: a tail copy does, an inner
    loop's return/raise arm sits before the remaining body and
    the closing jump, and widening to it folds the inner header
    into the outer loop and loses the terminal exit. The
    tail-less rotated ``while``'s duplicated return copy sits
    after the whole core, so it stays widened. A threaded tail
    copy (the duplicated condition's arm threading straight to
    a copy of the post-loop tail, sitting before the duplicated
    blocks that follow it in offset order) is that merge too;
    an inner return arm starts on the line after its guard and
    is no tail.
    """
    graph = eq.ctx.graph
    if source is not None and source in graph.guard_only_blocks \
            and eq.body_entry in graph.blocks[source].predecessors \
            and target not in graph.threaded_tail_blocks:
        # A guard entered straight from the body entry is an
        # inner loop's first guard, not the duplicated condition
        # at the body end (whose block holds the body work, or
        # is entered from it): its terminal arm is inner body
        # code however late it sits in offset order, after the
        # closing stub.
        return False
    if target not in eq.span_cache:
        eq.span_cache[target] = _inside_body_span(
            graph, eq.body_entry, target, eq.ctx.core)
    if graph.blocks[target].start_offset > eq.core_max \
            or target in graph.threaded_tail_blocks \
            or not eq.span_cache[target]:
        return True
    return _chained_pop_target(graph, target, source)


def _widen(eq: _EquivalentsContext, equivalents: Set[int],
           source: int) -> None:
    """Add ``source``'s merge targets and their equivalents."""
    ctx = eq.ctx
    for target in _branch_targets(ctx.graph, source):
        if target not in ctx.core and target != eq.body_entry \
                and _merge_target(eq, target, source):
            equivalents.add(target)
            equivalents |= _fallthrough_equivalents(
                ctx, eq.body_entry, target)


def _back_edge_equivalents(eq: _EquivalentsContext,
                           equivalents: Set[int],
                           back_edges: Sequence[BlockEdge]) -> None:
    """Widen from each duplicated candidate behind a back-edge."""
    graph = eq.ctx.graph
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
        _widen(eq, equivalents, candidate)


def _condition_ancestors(ctx: _DagContext, body_entry: int) -> Set[int]:
    """The initial condition chain behind the body entry.

    Join stubs, then each branch block entered from the previous
    condition block, all before the body: a chained arm joins
    the next condition block through a jump stub, and the chain
    continues through that stub to the comparison before it.
    Its arms name the same merge copies the duplicated arms do:
    a constant arm's duplicated exit threads to one tail copy,
    the initial arm branches to another, and neither names the
    other.
    """
    graph = ctx.graph
    ancestors = _header_ancestors(ctx, body_entry)
    work = list(ancestors | {body_entry})
    seen = set(work)
    while work:
        identity = work.pop()
        if identity in ctx.headers and identity != body_entry:
            continue  # the condition header itself; code before it
            # (a previous sequential loop's duplicated condition
            # branching to this header as its fallthrough) is not
            # this loop's condition chain
        for predecessor in graph.blocks[identity].predecessors:
            if predecessor in seen \
                    or graph.blocks[predecessor].start_offset \
                    >= graph.blocks[body_entry].start_offset \
                    or identity not in _branch_targets(graph, predecessor) \
                    and not _join_to(graph, predecessor, body_entry) \
                    and not (_join_block(graph, predecessor)
                             and graph.blocks[predecessor].successors
                             == (identity,)):
                continue
            seen.add(predecessor)
            ancestors.add(predecessor)
            work.append(predecessor)
    return ancestors


def _chained_pop_equivalents(eq: _EquivalentsContext) -> Set[int]:
    """Duplicated chained arms' pop copies of the tail (3.12).

    The copy sits before the duplicated blocks that follow it,
    named by its source branching on to the next duplicated
    block on the same line, where a break arm's guard branches
    to remaining work.
    """
    ctx, graph = eq.ctx, eq.ctx.graph
    found = set()
    for identity in ctx.core:
        if graph.blocks[identity].start_offset \
                < graph.blocks[eq.body_entry].start_offset:
            continue
        for target in _branch_targets(graph, identity):
            if target not in ctx.core and target != eq.body_entry \
                    and identity in graph.same_line_branch_blocks \
                    and _chained_pop_target(graph, target, identity):
                found.add(target)
    return found


def _ancestor_equivalents(eq: _EquivalentsContext,
                          equivalents: Set[int],
                          ancestors: Set[int]) -> None:
    """Widen from the initial condition chain's arms."""
    ctx, graph = eq.ctx, eq.ctx.graph
    for ancestor in ancestors:
        for target in _branch_targets(graph, ancestor):
            if target in ctx.core or target == eq.body_entry \
                    or not _merge_target(eq, target, ancestor) \
                    or _join_to(graph, target, eq.body_entry) \
                    or any(_join_to(graph, inner, eq.body_entry)
                           for inner in _branch_targets(graph, target)):
                continue
            equivalents.add(target)
            equivalents |= _fallthrough_equivalents(
                ctx, eq.body_entry, target)


def _join_to_known(graph: ControlFlowGraph, known: Set[int],
                   target: int) -> bool:
    """A join stub to a known duplicated block.

    Not merely to the body entry: an inner guard's closing stub
    jumps to its header, and its return arm is no duplicated
    fallthrough copy.
    """
    return _join_block(graph, target) \
        and graph.blocks[target].successors[0] in known


def _widen_duplicated(eq: _EquivalentsContext, known: Set[int],
                      equivalents: Set[int], source: int) -> bool:
    """Widen equivalents by one duplicated arm's return copy."""
    ctx, graph, body_entry = eq.ctx, eq.ctx.graph, eq.body_entry
    changed = False
    targets = _branch_targets(graph, source)
    for target in targets:
        if target in equivalents or target in ctx.core \
                or target == body_entry \
                or not _pure_return_copy(graph, target):
            continue
        if _duplicated_other_witness(eq, known, source, target,
                                     targets) \
                and _duplicated_source_witness(eq, known, source):
            equivalents.add(target)
            equivalents.update(_fallthrough_equivalents(
                ctx, body_entry, target))
            changed = True
    return changed


def _duplicated_flow(graph: ControlFlowGraph, known: Set[int],
                     body_entry: int,
                     condition_lines: AbstractSet[int] = frozenset()
                     ) -> Set[int]:
    """Known blocks a duplicated arm may branch to as duplicated flow.

    A known work block holding the last body work plus the first
    duplicated condition is branched to by the guard before that
    work, not by a duplicated block: duplicated flow branches to
    the body entry, a guard-only duplicated block or a join stub.
    A chained comparison's later duplicated block is no guard-only
    block -- its operand sits on a later line than the comparison
    carrying the statement's opening line -- but it branches on a
    condition line, where the work block's guard branches after
    the span; the source witnesses separate a closing-line guard.
    """
    return {identity for identity in known
            if identity == body_entry
            or identity in graph.guard_only_blocks
            or _join_block(graph, identity)
            or _branch_line(graph, identity) in condition_lines}


def _recognise_duplicated(eq: _EquivalentsContext, known: Set[int],
                          equivalents: Set[int],
                          identity: int) -> bool:
    """Add ``identity`` to the known duplicated blocks, if it is one."""
    graph, body_entry = eq.ctx.graph, eq.body_entry
    if not _condition_line(eq, identity):
        return False  # a guard chain branches after the condition
        # span, where every duplicated block branches on a
        # condition line
    flow = _duplicated_flow(graph, known, body_entry,
                            eq.branch_lines)
    targets = _branch_targets(graph, identity)
    if not targets:
        successors = graph.blocks[identity].successors
        recognised = len(successors) == 1 and _join_block(
            graph, identity) and successors[0] in flow | {body_entry}
    else:
        recognised = all(
            target in flow | {body_entry} | equivalents
            or _join_to_known(graph, flow, target)
            or _chained_pop_join(graph, target, identity, body_entry)
            for target in targets)
    if recognised:
        known.add(identity)
    return recognised


def _duplicated_other_witness(eq: _EquivalentsContext,
                              known: Set[int], source: int,
                              target: int,
                              targets: List[int]) -> bool:
    """The duplicated arm's other target names known duplicated flow.

    A join stub to a known duplicated block counts, not merely
    to the body entry: an inner guard's closing stub jumps to
    its header, and its return arm is no duplicated fallthrough
    copy. Branching to the known work block holding the last
    body work, or to a body entry the source sits before, is the
    guard before that work branching into it, not duplicated
    flow: a duplicated block branches to the body entry from
    after the body work, or is the body entry's own work block.
    """
    graph, body_entry = eq.ctx.graph, eq.body_entry
    flow = _duplicated_flow(graph, known, body_entry,
                            eq.branch_lines)
    after_body = graph.blocks[source].start_offset \
        >= graph.blocks[body_entry].start_offset
    return any(other != target
               and (other in flow
                    or (other == body_entry and after_body)
                    or _join_to_known(graph, flow, other)
                    or (source in graph.same_line_branch_blocks
                        and after_body
                        and _join_block(graph, other)
                        and graph.blocks[other].successors[0]
                        == body_entry))
               and (other == body_entry
                    or len(_branch_targets(graph, other)) == 2
                    or _join_block(graph, other))
               for other in targets)


def _duplicated_source_witness(eq: _EquivalentsContext,
                               known: Set[int], source: int) -> bool:
    """The widening source is duplicated flow, not a body guard.

    A compound guard's later blocks are same-line branch blocks
    exactly as a compound duplicated condition's are; the guard
    chain branches after the condition span, the duplicated
    condition on a condition line. A guard on the closing line
    branches inside the span and is separated by the other
    witnesses, not by its line. A multiline duplicated
    condition's earlier blocks branch on their own operand's
    line, so they are no same-line branch blocks -- only the
    last block shares its predecessor's line -- yet each
    branches on a line the initial chain names, where a guard
    chain after the span does not; initial-line membership is
    the witness, not same-line branching. The union set cannot
    witness it: a guard behind a back-edge names its own line
    there, exactly as a duplicated candidate does.
    """
    graph, body_entry = eq.ctx.graph, eq.body_entry
    if not _condition_line(eq, source):
        return False
    return _branch_line(graph, source) in eq.initial_lines \
        or source in graph.same_line_branch_blocks \
        or source not in graph.guard_only_blocks \
        or (source in known and any(
            predecessor != body_entry
            and predecessor not in graph.guard_only_blocks
            and len(graph.blocks[predecessor].offsets) > 2
            for predecessor in graph.blocks[source].predecessors))


def _duplicated_block_equivalents(eq: _EquivalentsContext,
                                  equivalents: Set[int],
                                  back_edges: Sequence[BlockEdge]
                                  ) -> None:
    """Return copies named by the duplicated DAG's own blocks.

    Tail-less, every duplicated arm threads to its own copy of
    the implicit return: the last duplicated block behind a
    back-edge, a ternary arm branching straight back to the
    body entry, the first duplicated block in the body entry
    or in the work block behind a continue guard, and each
    compound/chained block between them, joined through join
    stubs. Widening only from the blocks behind back-edges
    misses the earlier arms, leaving their copies in the body
    as return exits and the headers unfolded. The duplicated
    blocks are recognised by fixpoint from the back-edge
    candidates: a block whose arms name only known duplicated
    blocks, the body entry, equivalents and join stubs to
    them, dominated by the body entry. A guard arm's return
    copy is not widened: its other arm is remaining work, not
    a known duplicated block, a join stub to one or the body
    entry, however the guard is spelled.
    """
    ctx, graph, body_entry = eq.ctx, eq.ctx.graph, eq.body_entry
    known: Set[int] = set()
    for edge in back_edges:
        source = edge.source_block
        if source is None:
            continue
        if source in graph.jump_stub_blocks \
                or source in graph.pop_stub_blocks:
            known.update(graph.blocks[source].predecessors)
        else:
            known.add(source)
    body_offset = graph.blocks[body_entry].start_offset
    changed = True
    while changed:
        changed = False
        for source in sorted(known):
            changed = _widen_duplicated(
                eq, known, equivalents, source) or changed
        for identity in sorted(ctx.core):
            if identity in known \
                    or graph.blocks[identity].start_offset \
                    < body_offset \
                    or body_entry not in ctx.dominators.get(
                        identity, ()):
                continue
            changed = _widen_duplicated(
                eq, known, equivalents, identity) or changed
            if _recognise_duplicated(eq, known, equivalents,
                                     identity):
                changed = True


def _condition_branch_lines(ctx: _DagContext, body_entry: int,
                            back_edges: Sequence[BlockEdge]
                            ) -> Set[int]:
    """The condition's branch-line set: initial and duplicated.

    The initial chain behind the body entry and the candidates
    behind closing back-edges (not an explicit continue stub,
    whose guard branches on the guard's line) branch on the
    same lines: one line for a single-line condition, each
    operand's line for a multiline one. Either copy alone can
    name only part of the span -- a closing candidate is the
    last duplicated block, an initial chain entered through a
    join stub can miss an arm -- so the identity is the union.
    """
    graph = ctx.graph
    lines = {line for ancestor in _condition_ancestors(ctx, body_entry)
             if (line := _branch_line(graph, ancestor)) is not None}
    for edge in back_edges:
        source = edge.source_block
        if source is None:
            continue
        candidates = [source]
        if source in graph.jump_stub_blocks:
            if source in graph.later_line_jump_stub_blocks \
                    or source in graph.threaded_tail_blocks:
                continue
            predecessors = graph.blocks[source].predecessors
            if len(predecessors) != 1:
                continue
            candidates = list(predecessors)
        elif source in graph.pop_stub_blocks:
            candidates = list(graph.blocks[source].predecessors)
        lines.update(line for candidate in candidates
                     if (line := _branch_line(graph, candidate))
                     is not None)
    return lines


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
    ancestors = _condition_ancestors(ctx, body_entry)
    initial_lines = {line for ancestor in ancestors
                     if (line := _branch_line(graph, ancestor))
                     is not None}
    eq = _EquivalentsContext(
        ctx, body_entry,
        max((graph.blocks[block].start_offset for block in ctx.core),
            default=-1), {},
        _condition_branch_lines(ctx, body_entry, back_edges),
        initial_lines)
    _back_edge_equivalents(eq, equivalents, back_edges)
    _duplicated_block_equivalents(eq, equivalents, back_edges)
    equivalents |= _chained_pop_equivalents(eq)
    _ancestor_equivalents(eq, equivalents, ancestors)
    return equivalents


def _dag_block_predecessors(predecessors: Dict[int, List[int]],
                            identity: int) -> List[int]:
    """One DAG block's reverse dependencies, visited once per walk.

    The worklist in :func:`_dag_reaches_both` enters each block
    through here, so a rescan-per-step implementation visits
    blocks quadratically in the DAG size where the worklist
    visits each once per exit; the perf test counts these
    visits, as counting ``_dag_reaches_both`` calls alone
    cannot tell the two apart.
    """
    return predecessors.get(identity, [])


def _dag_reaches_both(graph: ControlFlowGraph, blocks: AbstractSet[int],
                      exits: Tuple[int, AbstractSet[int]],
                      stubs: AbstractSet[int] = frozenset(),
                      start: Optional[int] = None) -> bool:
    """Every DAG block can reach both exits, staying inside the DAG.

    With ``start``, only the start must reach both and every block must
    reach an exit: a condition join block (try-entry NOP) reaches only
    the body.
    """
    body_entry, fallthrough = exits
    # Reverse dependencies once, then a worklist per exit: rescanning
    # the whole DAG per propagation step is cubic on a body of
    # sequential conditionals, whose forward chains advance only a
    # little per scan.
    predecessors: Dict[int, List[int]] = {}
    for identity in blocks | stubs:
        targets = graph.blocks[identity].successors \
            if identity in stubs else _branch_targets(graph, identity) \
            or graph.blocks[identity].successors
        for target in targets:
            predecessors.setdefault(target, []).append(identity)

    def reaching(seeds: Set[int]) -> Set[int]:
        reached = set(seeds)
        work = list(seeds)
        while work:
            identity = work.pop()
            for predecessor in _dag_block_predecessors(
                    predecessors, identity):
                if predecessor not in reached:
                    reached.add(predecessor)
                    work.append(predecessor)
        return reached

    can_body = reaching({body_entry})
    can_fall = reaching(set(fallthrough))
    if start is not None:
        return start in can_body and start in can_fall \
            and blocks <= can_body | can_fall
    return blocks <= can_body and blocks <= can_fall


def _ternary_arm_stub(graph: ControlFlowGraph, source: int,
                      alternatives: List[Tuple[int, int, int]]) -> bool:
    """A ternary guard arm's body-end stub, not a continue stub.

    The arm guard is a later block of the ternary statement (both
    arms are same-line branch blocks behind its first block), and
    the stub jumps on the guard's line, where a continue stub jumps
    on the continue's later line; a one-line compound continue's
    guard sits behind a block whose other target is the work, not
    a second arm.
    """
    if source not in graph.jump_stub_blocks \
            or source in graph.later_line_jump_stub_blocks \
            or source in graph.threaded_tail_blocks:
        return False
    for guard, arm, _other in alternatives:
        if arm != source or guard not in graph.same_line_branch_blocks:
            continue
        for predecessor in graph.blocks[guard].predecessors:
            targets = _branch_targets(graph, predecessor)
            if len(targets) == 2 and all(
                    target in graph.same_line_branch_blocks
                    for target in targets):
                return True
    return False

def _crosses_wrapper_interval(graph: ControlFlowGraph, start: int,
                              blocks: Set[int]) -> bool:
    """A DAG block inside a wrapper interval the start is outside.

    A wrapper's body work absorbed as condition: a ternary (or
    boolop) assignment inside a try/with in the body joins through
    join blocks exactly as a ternary condition does, so the largest
    DAG absorbs it and the wrapper's handler, outside that body,
    reads as a break (or its cleanup copy as a continue). A genuine
    condition sits in no interval the header is outside: an
    enclosing try/with covers the header too. That wrapper's
    interval can arrive split into fragments around the condition
    arms (3.14), each fragment sharing the handler target and
    depth of the fragment covering the header; a block inside a
    sibling fragment is inside the same wrapper, not across it,
    where a wrapper inside the body names a handler the header's
    own intervals do not.
    """
    start_offset = graph.blocks[start].start_offset
    own = {(interval.handler_target, interval.depth)
           for interval in graph.intervals
           if interval.start <= start_offset < interval.end}
    return any(interval.start <= graph.blocks[block].start_offset
               < interval.end
               and not interval.start <= start_offset < interval.end
               and (interval.handler_target, interval.depth) not in own
               for block in blocks - {start}
               for interval in graph.intervals)


def _duplicated_fallthroughs(ctx: _DagContext, header: int,
                             back_edges: Sequence[BlockEdge]
                             ) -> Optional[Set[int]]:
    """Fallthrough targets the duplicated candidates name.

    ``None`` when a back-edge source is no duplicated candidate
    at all. An inner continue stub is not duplicated flow.
    """
    graph = ctx.graph
    fallthroughs: Set[int] = set()
    for edge in back_edges:
        source = edge.source_block
        if source is None:
            return None
        if source in graph.jump_stub_blocks and (
                source in graph.later_line_jump_stub_blocks
                or source in graph.threaded_tail_blocks):
            continue
        candidates = [source]
        if source in graph.jump_stub_blocks \
                or source in graph.pop_stub_blocks:
            predecessors = graph.blocks[source].predecessors
            if not predecessors or (source in graph.jump_stub_blocks
                                    and len(predecessors) != 1):
                return None
            candidates = list(predecessors)
        for candidate in candidates:
            fallthroughs.update(
                target for target in _branch_targets(graph, candidate)
                if target not in ctx.core and target != header
                and not _chained_pop_join(graph, target, candidate,
                                          header))
    return fallthroughs


def _ternary_join_witness(graph: ControlFlowGraph, source: int,
                          alternatives: List[Tuple[int, int, int]],
                          reaching: Set[int],
                          non_explicit_witness: bool) -> bool:
    """Both ternary arms reaching the joining work block.

    A ternary join inside a wrapper: both arms reach the work
    after the wrapper, whose closing jump the handler/cleanup
    copy label marks explicit, so the join work reads as
    exit-only remaining work. Neither arm is the jumping block
    and no arm reaches work the other skips; a genuine continue
    arm is the jumping block or its cleanup entry, and its other
    branch reaches the remaining work or closing flow, not the
    continue copy itself.
    """
    return source not in graph.jump_stub_blocks \
        and source not in graph.pop_stub_blocks and all(
            arm != source and arm in reaching and other in reaching
            for _guard, arm, other in alternatives) and any(
            join != source and join in reaching
            and {arm, other} <= set(graph.blocks[join].predecessors)
            for _guard, arm, other in alternatives
            for join in reaching) and not non_explicit_witness
