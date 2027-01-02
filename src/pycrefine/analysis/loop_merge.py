"""Rotated-header folding for loop recovery (#460), shadow only.

On rotated layouts a ``while`` condition is duplicated at the body
end, splitting one loop across two back-edge targets; folding the
pair back into one header is what keeps the inner loop a child and
the closing flow from reading as a ``continue``. See ``regions.py``
for the recovery contract and its known limits.
"""
from dataclasses import dataclass, replace
from typing import Dict, List, Optional, Set, Tuple

from .cfg import BlockEdge, ControlFlowGraph
from .evidence import EdgeKind
from .loop_dag import (_CoreUnion, _DagContext, _branch_targets,
                       _duplicated_equivalents, _join_block)
from .loop_shape import (_LoopShape, _condition_dag, _duplicated_dag,
                         _guard_header_fold, _natural_core,
                         _reachable_from)


@dataclass
class _MergeState:
    """Caches the fold search shares across folds.

    Each header's natural core, and each pair's fold verdict, are
    cached: rebuilding two cores and both DAG searches for every
    ordered pair after every fold is cubic on sequential rotated
    loops. A fold only changes the merged header's back-edges and
    removes the folded header from the header set, so only pairs
    naming either, or spanning the folded header (whose blocks
    could then join a condition DAG), are recomputed.
    Innermost-first order is unchanged.
    """

    graph: ControlFlowGraph
    by_header: Dict[int, List[BlockEdge]]
    dominators: Dict[int, Set[int]]
    cores: Dict[int, Set[int]]
    pair_shapes: Dict[Tuple[int, int], Optional[_LoopShape]]

    def core_of(self, header: int) -> Set[int]:
        if header not in self.cores:
            self.cores[header] = _natural_core(
                self.graph, header,
                [edge.source_block for edge in self.by_header[header]
                 if edge.source_block is not None])
        return self.cores[header]

    def invalidate(self, merged: int, folded: int) -> None:
        self.cores.pop(merged, None)
        self.cores.pop(folded, None)
        folded_offset = self.graph.blocks[folded].start_offset
        for pair in list(self.pair_shapes):
            offsets = [self.graph.blocks[item].start_offset
                       for item in pair]
            if merged in pair or folded in pair \
                    or min(offsets) < folded_offset < max(offsets):
                del self.pair_shapes[pair]


def _frontier_entries(state: _MergeState, header: int) -> Set[int]:
    """Body-entry candidates the condition frontier reaches.

    Branch/join blocks dominated by ``header``, stopping at the
    first header on each arm: exactly the walk ``_condition_dag``
    can take, so no genuine pair is missed, and sequential loops
    generate one pair each instead of every ordered pair.
    """
    graph, dominators = state.graph, state.dominators
    frontier = {header}
    work = [header]
    entries = set()
    while work:
        identity = work.pop()
        targets = _branch_targets(graph, identity) \
            or list(graph.blocks[identity].successors)
        for target in targets:
            if target == header or target in frontier:
                continue
            if target in state.by_header:
                entries.add(target)
            elif header in dominators.get(target, ()) \
                    and graph.blocks[target].start_offset \
                    > graph.blocks[header].start_offset \
                    and (len(_branch_targets(graph, target)) == 2
                         or _join_block(graph, target)):
                frontier.add(target)
                work.append(target)
    return entries


def _pair_shape(state: _MergeState, header: int,
                body_entry: int) -> Optional[_LoopShape]:
    """The fold shape for one header pair, cached across folds."""
    pair = (header, body_entry)
    if pair not in state.pair_shapes:
        ctx = _DagContext(
            state.graph, state.dominators, set(state.by_header),
            _CoreUnion(state.core_of(header),
                       state.core_of(body_entry)))
        dag = _condition_dag(ctx, header, body_entry)
        shape = None
        if dag is not None:
            blocks, fallthrough = dag
            equivalents = _duplicated_equivalents(
                ctx, body_entry, fallthrough,
                state.by_header[body_entry])
            duplicated = _duplicated_dag(
                replace(ctx, equivalents=equivalents), body_entry,
                fallthrough, state.by_header[body_entry], True)
            if duplicated is not None:
                dup_blocks, dup_stubs, _used = duplicated
                shape = _LoopShape(
                    tuple(sorted(blocks)), body_entry, fallthrough,
                    tuple(sorted(dup_blocks)),
                    tuple(sorted(dup_stubs)),
                    tuple(sorted(equivalents)))
        state.pair_shapes[pair] = shape
    return state.pair_shapes[pair]


def _merge_rotated_headers(
        graph: ControlFlowGraph, by_header: Dict[int, List[BlockEdge]],
        dominators: Dict[int, Set[int]]) -> Dict[int, _LoopShape]:
    """Fold a rotated ``while``'s two headers into one loop, in place.

    On rotated layouts the condition is duplicated at the body end and the
    closing jump goes to the body entry, while a ``continue`` jumps to the
    condition block: two back-edge targets, one loop. The pair is
    recognised by the two DAGs -- the condition DAG from the header to the
    body entry and fallthrough, and the duplicated DAG at the body end
    jumping back to the body entry -- with every back-edge to the body
    entry coming from the duplicated DAG. A genuine inner loop header
    fails that last test: its closing and continue back-edges come from
    inner body code. The body entry may itself be a guard block, a try
    entry or an inner condition block; only the DAGs matter. Innermost
    pairs fold first, so nested rotated loops keep the inner loop's
    identity and the outer loop then reads its own duplicated closing
    flow through the inner condition block (see recover_loop_regions).
    Without a continue to the condition block there is only the body
    entry header and nothing to fold. Returns the folded loops' shapes.

    A ``while True`` whose first statement is a continue guard splits
    the same way on some layouts: a pass-through header block, the
    guard as a second header targeted by the closing jump, and the
    continue jumping to the pass-through header. That pair folds too,
    with no shape: the guard's arm (a stub, work then continue, or a
    cleanup copy) sits before the remaining body and jumps straight
    back to the pass-through header, where a genuine inner condition
    header's fallthrough stub sits after its body.
    """
    shapes: Dict[int, _LoopShape] = {}
    state = _MergeState(graph, by_header, dominators, {}, {})
    while True:
        guard_fold = _guard_header_fold(graph, by_header, dominators)
        if guard_fold is not None:
            header, guard = guard_fold
            by_header[header].extend(by_header.pop(guard))
            shapes.pop(guard, None)
            state.invalidate(header, guard)
            continue
        candidates = []
        for header in by_header:
            for body_entry in _frontier_entries(state, header):
                if header not in dominators.get(body_entry, ()):
                    continue  # a condition DAG header dominates its
                    # body entry; skip before building any core
                shape = _pair_shape(state, header, body_entry)
                if shape is not None:
                    candidates.append(
                        (graph.blocks[header].start_offset,
                         header, body_entry, shape))
        if not candidates:
            return shapes
        _offset, header, body_entry, shape = max(candidates)
        by_header[header].extend(by_header.pop(body_entry))
        shapes[header] = shape
        shapes.pop(body_entry, None)
        state.invalidate(header, body_entry)


def _synthesized_for_headers(graph: ControlFlowGraph,
                             by_header: Dict[int, List[BlockEdge]],
                             dominators: Dict[int, Set[int]]) -> List[int]:
    """For headers whose closing jump never survives, named by FOR_ITER.

    A ``for`` loop whose body is a finally wrapper around an
    inner loop that never exits normally (``while True: g()``,
    or only return/raise/continue guards) has no reachable
    back-edge: the remaining work and closing jump are dead or
    eliminated, and only the inner loop carries a back-edge.
    The ``FOR_ITER`` block still names the outer header, the
    protected interval separates it from the inner header it
    contains, and the finally handler's cleanup flow reaches
    neither the header nor the tail -- where a try/with handler
    falling through to the remaining work keeps the closing
    jump reachable and the header is already known, a plain
    nested ``while True`` has no interval separating the pair
    (the #540 limit), and a ``while``/``while True`` outer has
    no ``FOR_ITER`` separating it from an ``if`` arm or plain
    wrapper code.
    """
    synthesized = []
    for header in graph.for_iter_blocks:
        if header in by_header \
                or not graph.blocks[header].reachable:
            continue
        targets = _branch_targets(graph, header)
        if len(targets) != 2:
            continue
        body_entry, tail = sorted(
            targets, key=lambda target: graph.blocks[target].start_offset)
        if header not in dominators.get(body_entry, ()) \
                or graph.blocks[body_entry].start_offset \
                <= graph.blocks[header].start_offset:
            continue
        for interval in graph.intervals:
            if interval.start < graph.blocks[body_entry].start_offset \
                    or graph.blocks[header].start_offset >= interval.start:
                continue
            handler = graph.block_at(interval.handler_target)
            if handler is None \
                    or header not in dominators.get(handler.identity, ()):
                continue
            inner = [other for other in by_header
                     if other != header
                     and header in dominators.get(other, ())
                     and any(interval.start <= offset < interval.end
                             for offset in graph.blocks[other].offsets)]
            if not inner:
                continue
            interval_blocks = [block.identity for block in graph.blocks
                               if block.reachable and any(
                                   interval.start <= offset < interval.end
                                   for offset in block.offsets)]
            if any(edge.target_block in (header, tail)
                   and edge.kind in (EdgeKind.NORMAL,
                                     EdgeKind.CONDITIONAL, EdgeKind.BACK)
                   for identity in interval_blocks
                   for edge in graph.outgoing_edges(identity)):
                continue
            handler_flow = _reachable_from(
                graph, header, {handler.identity},
                dominators.get(header, set()) - {header})
            if tail in handler_flow or body_entry in handler_flow:
                continue
            synthesized.append(header)
            break
    return synthesized


def _synthesized_body(graph: ControlFlowGraph, header: int,
                      dominators: Dict[int, Set[int]]) -> Set[int]:
    """Body of a synthesized for header: dominated, not tail-reachable.

    No back-edge source seeds the natural body; the body is
    every reachable block the header dominates that the
    fallthrough tail cannot reach -- the wrapper setup, inner
    loop and finally cleanup -- where post-loop code, however
    dominated by the header, is reachable from the tail.
    """
    targets = _branch_targets(graph, header)
    tail = max(targets, key=lambda target: graph.blocks[target].start_offset)
    post_loop = _reachable_from(
        graph, header, {tail}, dominators.get(header, set()) - {header})
    return {header} | {block.identity for block in graph.blocks
                       if block.reachable
                       and header in dominators.get(block.identity, ())
                       and block.identity not in post_loop
                       and block.identity != tail}
