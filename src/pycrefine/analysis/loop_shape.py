"""Condition/duplicated DAG recognition for loop recovery (#460), shadow only.

A rotated ``while`` duplicates its condition at the body end: the condition
DAG branches from the header to the body entry and the fallthrough after
the body, and the duplicated DAG mirrors it, jumping back to the body
entry. Recognising both DAGs is what folds the two headers into one loop
without folding a genuine inner loop away. See ``regions.py`` for the
recovery contract and its known limits.
"""
from dataclasses import dataclass
from typing import AbstractSet, Dict, List, Optional, Sequence, Set, Tuple

from .cfg import BlockEdge, ControlFlowGraph
from .evidence import EdgeKind


def _reachable_from(graph: ControlFlowGraph, header: int,
                    seeds: Set[int],
                    barriers: AbstractSet[int] = frozenset()) -> Set[int]:
    """Blocks reachable from ``seeds`` without passing the header or a barrier.

    Barriers are the header's strict dominators: post-loop code inside an
    outer loop reaches this header again through the outer header, and that
    path must not mark the loop's own body as post-loop code.
    """
    seen = {seed for seed in seeds if seed != header and seed not in barriers}
    work = list(seen)
    while work:
        identity = work.pop()
        for successor in graph.blocks[identity].successors:
            if successor != header and successor not in barriers \
                    and successor not in seen:
                seen.add(successor)
                work.append(successor)
    return seen

@dataclass(frozen=True)
class _LoopShape:
    """A while/for condition DAG and its duplicated body-end copy.

    ``condition_blocks`` branch only to each other, ``body_entry`` or
    ``fallthrough_block`` (the ``else`` clause or the code after the loop);
    a rotated ``while`` duplicates that DAG at the body end in
    ``duplicated_blocks``, whose jumps back to ``body_entry`` (directly or
    through ``duplicated_stubs``) are the closing flow, not continues. A
    rotated loop with no continue to the condition block recovers with the
    body entry as header and no condition blocks of its own.
    """

    condition_blocks: Tuple[int, ...]
    body_entry: int
    fallthrough_block: int
    duplicated_blocks: Tuple[int, ...] = ()
    duplicated_stubs: Tuple[int, ...] = ()


def _branch_targets(graph: ControlFlowGraph, identity: int) -> List[int]:
    """The two targets of a conditional branch and its companion edge."""
    return [edge.target_block for edge in graph.edges
            if edge.source_block == identity and edge.polarity is not None
            and edge.target_block is not None
            and edge.kind in (EdgeKind.NORMAL, EdgeKind.CONDITIONAL)]


def _natural_core(graph: ControlFlowGraph, header: int,
                  back_sources: Sequence[int]) -> Set[int]:
    """The natural loop alone: header plus blocks reaching a back-edge."""
    body = {header}
    work = [source for source in back_sources if source != header]
    while work:
        identity = work.pop()
        if identity in body or not graph.blocks[identity].reachable:
            continue
        body.add(identity)
        work.extend(graph.blocks[identity].predecessors)
    return body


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
        work.extend(edge.target_block for edge in graph.edges
                    if edge.source_block == identity
                    and edge.target_block is not None
                    and edge.kind in (EdgeKind.NORMAL,
                                      EdgeKind.CONDITIONAL))
    return seen


def _dead_break_stub(graph: ControlFlowGraph, target: int,
                     allowed_sources: AbstractSet[int]) -> bool:
    """Whether a dead jump stub names a break threaded to ``target``.

    On the SETUP layout an else-arm ``break`` guard threads straight
    to the tail, leaving its jump stub dead before the remaining
    body. When every reachable edge to the target comes from the
    would-be condition DAG, that DAG is the guard chain and the
    target is its break tail, not a fallthrough. A genuine condition
    with an else-break guard inside has a second reachable edge to
    the tail from the guard, outside the condition DAG. A compound
    guard chain truncated at its first block is the same shape as
    that genuine condition plus guard; the chain's later blocks
    branch on the first block's line, where a guard after a genuine
    condition branches on a later line, so the allowed sources
    extend along the same-line chain from the would-be DAG. An edge
    to the target from after the dead stub is a later break guard
    in the remaining body (``else: break`` then ``if c: break``),
    not the condition or the else-break guard itself, whose guard
    sits before the work and the stub it leaves; it does not make
    the target a fallthrough either.
    """
    dead = [stub for stub in graph.jump_stub_blocks
            if not graph.blocks[stub].reachable
            and graph.blocks[stub].successors == (target,)]
    if not dead:
        return False
    dead_offset = min(graph.blocks[stub].start_offset for stub in dead)
    allowed = set(allowed_sources)
    changed = True
    while changed:
        changed = False
        for identity in graph.same_line_branch_blocks:
            if identity not in allowed and any(
                    edge.source_block in allowed
                    and edge.target_block == identity
                    and edge.polarity is not None
                    for edge in graph.edges):
                allowed.add(identity)
                changed = True
    return all(edge.source_block in allowed
               or graph.blocks[edge.source_block].start_offset > dead_offset
               for edge in graph.edges
               if edge.target_block == target
               and edge.source_block is not None
               and graph.blocks[edge.source_block].reachable
               and edge.kind in (EdgeKind.NORMAL, EdgeKind.CONDITIONAL))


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


@dataclass(frozen=True)
class _DagContext:
    """Graph, dominators, loop headers and natural core for DAG searches."""

    graph: ControlFlowGraph
    dominators: Dict[int, Set[int]]
    headers: AbstractSet[int]
    core: Set[int]


def _dag_reaches_both(graph: ControlFlowGraph, blocks: AbstractSet[int],
                      exits: Tuple[int, int],
                      stubs: AbstractSet[int] = frozenset(),
                      start: Optional[int] = None) -> bool:
    """Every DAG block can reach both exits, staying inside the DAG.

    With ``start``, only the start must reach both and every block must
    reach an exit: a condition join block (try-entry NOP) reaches only
    the body.
    """
    body_entry, fallthrough = exits
    can_body = {body_entry}
    can_fall = {fallthrough}
    changed = True
    while changed:
        changed = False
        for identity in blocks | stubs:
            targets = graph.blocks[identity].successors \
                if identity in stubs else _branch_targets(graph, identity) \
                or graph.blocks[identity].successors
            if identity not in can_body \
                    and any(target in can_body for target in targets):
                can_body.add(identity)
                changed = True
            if identity not in can_fall \
                    and any(target in can_fall for target in targets):
                can_fall.add(identity)
                changed = True
    if start is not None:
        return start in can_body and start in can_fall \
            and blocks <= can_body | can_fall
    return blocks <= can_body and blocks <= can_fall


def _is_condition_block(ctx: _DagContext, start: int, target: int,
                        body_offset: int) -> bool:
    """Whether ``target`` can be a further condition/join DAG block."""
    graph = ctx.graph
    if target not in ctx.core or target in ctx.headers \
            or graph.blocks[target].start_offset >= body_offset \
            or start not in ctx.dominators.get(target, ()):
        return False
    if len(_branch_targets(graph, target)) == 2:
        return True
    successors = graph.blocks[target].successors
    return len(successors) == 1 \
        and target not in graph.jump_stub_blocks \
        and target not in graph.pop_stub_blocks \
        and graph.blocks[successors[0]].start_offset \
        > graph.blocks[target].start_offset


def _preheader_witness(graph: ControlFlowGraph, header: int,
                       fallthrough: int, core: AbstractSet[int]) -> bool:
    """A condition block outside the core branching to header/fallthrough."""
    return any(predecessor not in core
               and set(_branch_targets(graph, predecessor))
               == {header, fallthrough}
               for predecessor in graph.blocks[header].predecessors)


def _fallthrough_is_genuine(ctx: _DagContext, start: int, body_entry: int,
                            blocks: Set[int],
                            fallthrough: Optional[int]) -> bool:
    """Whether a candidate fallthrough sits after the body, not in it."""
    graph = ctx.graph
    if fallthrough is None or fallthrough in ctx.core:
        return False
    body_offset = graph.blocks[body_entry].start_offset
    if graph.blocks[fallthrough].start_offset <= body_offset:
        return False
    if any(graph.blocks[block].start_offset >= body_offset
           for block in blocks):
        return False
    if _inside_body_span(graph, body_entry, fallthrough, ctx.core, {start}):
        return False
    if _dead_break_stub(graph, fallthrough, blocks):
        return False
    return _dag_reaches_both(graph, blocks, (body_entry, fallthrough),
                             start=start)


def _condition_dag(ctx: _DagContext, start: int, body_entry: int
                   ) -> Optional[Tuple[Set[int], int]]:
    """The condition DAG from ``start`` to ``body_entry``/fallthrough.

    Compound conditions (``while c() and d():``, ``while c() or d():``,
    mixed forms) are a DAG of branch blocks between the header and the
    body entry, every block reaching both the body and the fallthrough
    (``else`` or tail, which sits after the body in offset order). A body
    guard is not a condition block: its arm stub or terminal block sits
    before the remaining body, so it cannot be the fallthrough, and a
    guard chain reaches a second outside target besides the fallthrough.
    """
    graph = ctx.graph
    if start == body_entry or body_entry not in ctx.core \
            or start in graph.head_marker_blocks \
            or start not in ctx.dominators.get(body_entry, ()):
        return None
    walked = _walk_condition_dag(ctx, start, body_entry)
    if walked is None:
        return None
    blocks, fallthrough = walked
    if not _fallthrough_is_genuine(ctx, start, body_entry, blocks,
                                   fallthrough):
        return None
    assert fallthrough is not None
    if start not in graph.guard_only_blocks \
            and _preheader_witness(graph, start, fallthrough, ctx.core):
        # The start block holds body work before a duplicated
        # condition (its lines go back to the loop line), entered
        # from the genuine condition DAG branching to it and the
        # fallthrough: it is the body entry, not a condition block,
        # and the next duplicated block is not the body entry. A
        # ``for`` header is not guard-only either, but its setup
        # predecessor does not branch to the fallthrough.
        return None
    return blocks, fallthrough


def _walk_condition_dag(ctx: _DagContext, start: int, body_entry: int
                        ) -> Optional[Tuple[Set[int], Optional[int]]]:
    """Walk branch blocks from ``start``, naming body/fallthrough exits."""
    graph = ctx.graph
    blocks = {start}
    work = [start]
    fallthrough: Optional[int] = None
    body_offset = graph.blocks[body_entry].start_offset
    while work:
        identity = work.pop()
        targets = _branch_targets(graph, identity)
        if not targets:
            # A join block between condition and body (the try-entry NOP
            # one arm of an ``or`` condition falls through, where the
            # other arm jumps straight to the body entry).
            targets = list(graph.blocks[identity].successors)
        # A block branching back to the header is a body guard (an
        # else-arm continue threaded into it), not a further condition
        # block: a condition DAG branches only to the body entry, the
        # fallthrough, or another condition block.
        branching_back = identity != start and start in targets
        if len(targets) not in (1, 2) or len(set(targets)) != len(targets) \
                or (identity == start and len(targets) != 2) \
                or branching_back:
            return None
        for target in targets:
            if target == body_entry:
                continue
            if target in blocks:
                if len(_branch_targets(graph, identity)) != 2 \
                        and graph.blocks[target].start_offset \
                        < graph.blocks[identity].start_offset:
                    return None  # a join block jumping back into the
                    # condition is a continue stub, not condition flow
                continue
            if _is_condition_block(ctx, start, target, body_offset):
                blocks.add(target)
                work.append(target)
            elif fallthrough is None or fallthrough == target:
                fallthrough = target
            else:
                return None
    return blocks, fallthrough


def _condition_shape(ctx: _DagContext, header: int) -> Optional[_LoopShape]:
    """The condition shape of a for/while header, or ``None``.

    The body entry is a branch target inside the natural core; the shape
    with the largest condition DAG wins, so ``while c() and d():`` reads
    the second condition block as condition, not as the body entry. A
    ``while True`` guard header has no shape: its outside target is the
    break/return arm before the remaining body, not a fallthrough after
    it.
    """
    graph = ctx.graph
    candidates = {target for identity in ctx.core
                  if header in ctx.dominators.get(identity, ())
                  for target in _branch_targets(graph, identity)
                  if target in ctx.core and target != header
                  and graph.blocks[target].start_offset
                  > graph.blocks[header].start_offset
                  # A jump stub straight back to the header is a
                  # while-True guard's continue arm (or its closing
                  # stub beside a terminal arm), not a condition's
                  # body entry: reading the guard as the condition
                  # makes the remaining body / terminal arm the
                  # fallthrough.
                  and not (target in graph.jump_stub_blocks
                           and graph.blocks[target].successors == (header,))}
    best: Optional[_LoopShape] = None
    for body_entry in candidates:
        dag = _condition_dag(ctx, header, body_entry)
        if dag is None:
            continue
        blocks, fallthrough = dag
        shape = _LoopShape(tuple(sorted(blocks)), body_entry, fallthrough)
        if best is None or (len(blocks), -body_entry) > (
                len(best.condition_blocks), -best.body_entry):
            best = shape
    return best


def _duplicated_candidate(ctx: _DagContext, edge: BlockEdge,
                          body_entry: int, fallthrough: int
                          ) -> Optional[Tuple[int, Optional[int]]]:
    """The duplicated-DAG block a back-edge comes from, and its stub."""
    graph = ctx.graph
    source = edge.source_block
    if source is None:
        return None
    stub: Optional[int] = None
    candidate = source
    if source in graph.jump_stub_blocks:
        predecessors = graph.blocks[source].predecessors
        if len(predecessors) != 1:
            return None
        candidate = predecessors[0]
        stub = source
    body_offset = graph.blocks[body_entry].start_offset
    fall_offset = graph.blocks[fallthrough].start_offset
    targets = _branch_targets(graph, candidate)
    if len(targets) != 2 or not all(
            target in (body_entry, fallthrough)
            or (target in graph.jump_stub_blocks
                and graph.blocks[target].successors == (body_entry,))
            or (target in ctx.core
                and body_offset < graph.blocks[target].start_offset
                < fall_offset
                and len(_branch_targets(graph, target)) == 2)
            for target in targets):
        return None
    return candidate, stub


def _duplicated_dag(ctx: _DagContext, body_entry: int, fallthrough: int,
                    back_edges: Sequence[BlockEdge], require_all: bool
                    ) -> Optional[Tuple[Set[int], Set[int],
                                        Tuple[BlockEdge, ...]]]:
    """The duplicated condition DAG jumping back to ``body_entry``.

    Its blocks mirror the condition DAG at the body end: each branches
    only to another duplicated block, the body entry (directly or through
    a jump stub) or the fallthrough, and reaches both exits. With
    ``require_all`` every back-edge to the body entry must come from the
    DAG, which is what separates a rotated loop's body entry from a
    genuine inner loop header (whose closing/continue back-edges come
    from inner body code, not from a duplicated outer condition).
    Without it, the DAG subset is still recognised where the body entry
    is also an inner loop's condition block, so the outer loop keeps its
    closing flow while the inner loop keeps its own back-edges.
    """
    graph = ctx.graph
    body_offset = graph.blocks[body_entry].start_offset
    fall_offset = graph.blocks[fallthrough].start_offset
    blocks: Set[int] = set()
    stubs: Set[int] = set()
    used: List[BlockEdge] = []
    for edge in back_edges:
        found = _duplicated_candidate(ctx, edge, body_entry, fallthrough)
        if found is None:
            if require_all:
                return None
            continue
        candidate, stub = found
        blocks.add(candidate)
        if stub is not None:
            stubs.add(stub)
        used.append(edge)
    if not blocks or (require_all and len(used) != len(back_edges)):
        return None
    work = list(blocks)
    while work:
        identity = work.pop()
        for predecessor in graph.blocks[identity].predecessors:
            if predecessor in blocks or predecessor == body_entry:
                continue
            targets = _branch_targets(graph, predecessor)
            if len(targets) == 2 \
                    and set(targets) <= blocks | {body_entry, fallthrough} \
                    | stubs \
                    and body_offset < graph.blocks[predecessor].start_offset \
                    < fall_offset \
                    and body_entry in ctx.dominators.get(predecessor, ()):
                blocks.add(predecessor)
                work.append(predecessor)
    if body_entry not in blocks \
            and body_entry not in graph.guard_only_blocks \
            and fallthrough in _branch_targets(graph, body_entry) \
            and any(target in blocks | stubs
                    for target in _branch_targets(graph, body_entry)):
        # The body entry holds body work plus the first duplicated
        # condition block (``while c() and d(): g()``): its branch to
        # the fallthrough is duplicated-condition flow, not a break
        # guard in the body branching to the same tail.
        blocks.add(body_entry)
    if any(not (block == body_entry
                or body_offset < graph.blocks[block].start_offset < fall_offset)
           or not set(_branch_targets(graph, block))
           <= blocks | {body_entry, fallthrough} | stubs
           for block in blocks) \
            or _inside_body_span(graph, body_entry, fallthrough, ctx.core) \
            or not _dag_reaches_both(graph, blocks,
                                     (body_entry, fallthrough), stubs):
        return None
    return blocks, stubs, tuple(used)


def _duplicated_shape(ctx: _DagContext, header: int,
                      back_edges: Sequence[BlockEdge]
                      ) -> Optional[_LoopShape]:
    """The shape of a rotated while recovering by its body entry alone."""
    graph = ctx.graph
    fallthroughs: Set[int] = set()
    for edge in back_edges:
        source = edge.source_block
        if source is None:
            return None
        candidate = source
        if source in graph.jump_stub_blocks:
            predecessors = graph.blocks[source].predecessors
            if len(predecessors) != 1:
                return None
            candidate = predecessors[0]
        fallthroughs.update(
            target for target in _branch_targets(graph, candidate)
            if target not in ctx.core and target != header)
    if len(fallthroughs) != 1:
        return None
    fallthrough = fallthroughs.pop()
    duplicated = _duplicated_dag(ctx, header, fallthrough, back_edges, True)
    if duplicated is None:
        return None
    blocks, stubs, _used = duplicated
    # The header itself branching to a stub back and an outside arm is
    # a while-True guard header, not a duplicated condition at the
    # body end. A rotated while's body entry is also entered from its
    # condition DAG, whose last block branches to the body entry and
    # the fallthrough; without that preheader witness the DAG at the
    # body end is a guard chain (a compound continue guard plus a
    # break guard, say) whose break arm sits where a duplicated
    # condition's fallthrough would, not a duplicated condition.
    if (header in blocks and header in graph.guard_only_blocks) \
            or not _preheader_witness(graph, header, fallthrough, ctx.core):
        return None
    return _LoopShape((), header, fallthrough, tuple(sorted(blocks)),
                      tuple(sorted(stubs)))


def _continue_witness(graph: ControlFlowGraph, header: int, entry: int,
                      core: Set[int], back_sources: Set[int]) -> bool:
    """A guard in the entry core continuing to the pass-through header."""
    for guard in core:
        targets = _branch_targets(graph, guard)
        if len(targets) != 2:
            continue
        for arm, other in ((targets[0], targets[1]),
                           (targets[1], targets[0])):
            if other in core and _normal_reachable(
                    graph, arm, {header, entry}) & back_sources:
                return True
    return False


def _remaining_work_exit(graph: ControlFlowGraph, header: int, entry: int,
                         core: Set[int],
                         closing_sources: Set[int]) -> bool:
    """An exit from the entry core landing on outer remaining work."""
    for edge in graph.edges:
        if edge.source_block not in core or edge.target_block is None \
                or edge.target_block in core \
                or edge.target_block in (header, entry) \
                or edge.kind not in (EdgeKind.NORMAL, EdgeKind.CONDITIONAL):
            continue
        if graph.blocks[edge.target_block].successors == (header,):
            continue  # the continue arm itself
        if _normal_reachable(graph, edge.target_block,
                             {header, entry}) & closing_sources:
            return True
    return False


def _body_entry_fold(graph: ControlFlowGraph,
                     by_header: Dict[int, List[BlockEdge]],
                     dominators: Dict[int, Set[int]]
                     ) -> Optional[Tuple[int, int]]:
    """A pass-through header + body-entry header pair, or ``None``.

    A ``while True`` whose continue guard is compound, goes through
    cleanup, or sits after an inner loop splits into a pass-through
    header the continue jumps to and a body-entry header (the guard
    DAG's first block, the inner loop's setup block, work merged with
    the guard) the closing jump targets. The pair is one loop when
    the body entry has no genuine condition/duplicated shape of its
    own, a guard inside its core continues to the pass-through header
    with remaining body work on its other arm, and no exit from its
    core lands on remaining work after an inner loop: a genuine inner
    header has that shape, or its fallthrough/break exit reaches the
    outer remaining work and its own closing flow, and the outer
    continue guard sits outside its core.
    """
    for header in by_header:
        if _branch_targets(graph, header):
            continue
        successors = graph.blocks[header].successors
        if len(successors) != 1:
            continue
        entry = successors[0]
        if entry not in by_header or entry == header:
            continue
        core = _natural_core(
            graph, entry,
            [edge.source_block for edge in by_header[entry]
             if edge.source_block is not None])
        ctx = _DagContext(graph, dominators, set(by_header), core)
        if _condition_shape(ctx, entry) is not None \
                or _duplicated_shape(ctx, entry, by_header[entry]) \
                is not None:
            continue
        back_sources = {edge.source_block for edge in by_header[header]
                        if edge.source_block is not None}
        if not back_sources or not _continue_witness(
                graph, header, entry, core, back_sources):
            continue
        closing_sources = back_sources | {
            edge.source_block for edge in by_header[entry]
            if edge.source_block is not None}
        if not _remaining_work_exit(graph, header, entry, core,
                                    closing_sources):
            return header, entry
    return None


def _guard_header_fold(graph: ControlFlowGraph,
                       by_header: Dict[int, List[BlockEdge]],
                       dominators: Dict[int, Set[int]]
                       ) -> Optional[Tuple[int, int]]:
    """A pass-through header + continue-guard header pair, or ``None``."""
    for header in by_header:
        if _branch_targets(graph, header):
            continue  # a condition header, not a pass-through
        successors = graph.blocks[header].successors
        if len(successors) != 1:
            continue
        guard = successors[0]
        if guard not in by_header or guard == header:
            continue
        targets = _branch_targets(graph, guard)
        if len(targets) != 2:
            continue
        for arm, other in ((targets[0], targets[1]),
                           (targets[1], targets[0])):
            # One guard arm is a continue (either arm: ``if c:
            # continue`` or ``else: continue``) jumping straight
            # back to the pass-through header, by a stub,
            # work-then-continue block or cleanup copy whose only
            # successor is the header; the other arm is the
            # remaining body or a terminal/break arm. A genuine
            # inner header's arms reach its own closing jump or the
            # remaining body, never the outer header directly.
            if graph.blocks[arm].successors != (header,):
                continue
            if not any(edge.source_block == arm
                       for edge in by_header[header]):
                continue
            if any(edge.source_block == arm
                   for edge in by_header[guard]):
                continue
            return header, guard
    return _body_entry_fold(graph, by_header, dominators)
