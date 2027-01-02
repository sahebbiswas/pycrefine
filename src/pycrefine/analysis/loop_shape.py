"""Condition/duplicated DAG recognition for loop recovery (#460), shadow only.

A rotated ``while`` duplicates its condition at the body end: the condition
DAG branches from the header to the body entry and the fallthrough after
the body, and the duplicated DAG mirrors it, jumping back to the body
entry. Recognising both DAGs is what folds the two headers into one loop
without folding a genuine inner loop away. See ``regions.py`` for the
recovery contract and its known limits.
"""
from dataclasses import dataclass, replace
from typing import AbstractSet, Dict, List, Optional, Sequence, Set, Tuple

from .cfg import BlockEdge, ControlFlowGraph
from .evidence import EdgeKind
from .loop_dag import (_DagContext, _branch_line, _branch_targets,
                       _chained_pop_join, _chained_pop_target,
                       _condition_ancestors,
                       _crosses_wrapper_interval, _dag_reaches_both,
                       _duplicated_equivalents, _duplicated_flow,
                       _duplicated_fallthroughs,
                       _fallthrough_equivalents, _header_ancestors,
                       _inside_body_span, _join_block, _join_to,
                       _normal_reachable, _pure_return_copy)
from .loop_condition import _walk_condition_dag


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

def _copy_entries(graph: ControlFlowGraph) -> Set[int]:
    """Cleanup-copy entry blocks: those starting at an interval end."""
    interval_ends = {interval.end for interval in graph.intervals}
    return {block.identity for block in graph.blocks
            if block.start_offset in interval_ends}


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
    ``fallthrough_equivalents`` names every block that is the same
    fallthrough merge: join stubs to it, and the tail copies a
    duplicated ternary condition's arms each thread to.
    """

    condition_blocks: Tuple[int, ...]
    body_entry: int
    fallthrough_block: int
    duplicated_blocks: Tuple[int, ...] = ()
    duplicated_stubs: Tuple[int, ...] = ()
    fallthrough_equivalents: Tuple[int, ...] = ()


def _cleanup_copy_blocks(graph: ControlFlowGraph, body: Set[int],
                         shape: Optional[_LoopShape] = None) -> Set[int]:
    """Cleanup-copy blocks in the body: interval-end entries and descendants.

    Descendants are forward in offset order and outside the condition and
    duplicated-condition DAGs: a copy jumping back to the header does not
    make the whole body copy code.
    """
    interval_ends = {interval.end for interval in graph.intervals}
    excluded = set(shape.condition_blocks) | set(shape.duplicated_blocks) \
        | {shape.body_entry} if shape is not None else set()
    excluded |= set(graph.jump_stub_blocks) | set(graph.pop_stub_blocks) \
        | set(graph.cleanup_blocks)
    copy_blocks = {identity for identity in body - excluded
                   if graph.blocks[identity].start_offset in interval_ends}
    work = list(copy_blocks)
    while work:
        identity = work.pop()
        for edge in graph.outgoing_edges(identity):
            if edge.target_block in body - excluded \
                    and edge.kind in (EdgeKind.NORMAL, EdgeKind.CONDITIONAL) \
                    and graph.blocks[edge.target_block].start_offset \
                    > graph.blocks[identity].start_offset \
                    and edge.target_block not in copy_blocks:
                copy_blocks.add(edge.target_block)
                work.append(edge.target_block)
    return copy_blocks


def _join_stub_chain(graph: ControlFlowGraph, source: int) -> Set[int]:
    """Jump/pop/marker stubs joining into ``source``, transitively."""
    join_stubs: Set[int] = set()
    work = [source]
    while work:
        identity = work.pop()
        for predecessor in graph.blocks[identity].predecessors:
            if predecessor in join_stubs or predecessor == source:
                continue
            stub = predecessor in graph.jump_stub_blocks \
                or predecessor in graph.pop_stub_blocks \
                or (len(graph.blocks[predecessor].offsets) == 1
                    and _join_block(graph, predecessor))
            if stub and graph.blocks[predecessor].successors == (identity,):
                join_stubs.add(predecessor)
                work.append(predecessor)
    return join_stubs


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
                    and edge.polarity is not None
                    for edge in graph.incoming_edges(identity)):
                allowed.add(identity)
                changed = True
    return all(edge.source_block in allowed
               or graph.blocks[edge.source_block].start_offset > dead_offset
               for edge in graph.incoming_edges(target)
               if edge.source_block is not None
               and graph.blocks[edge.source_block].reachable
               and edge.kind in (EdgeKind.NORMAL, EdgeKind.CONDITIONAL))


    # A forward jump stub on the condition's line is a condition
    # join (a ternary arm jumping to the body entry the other arm
    # falls into); a stub back to the header fails the
    # forward-offset test, and a break stub jumps on its own later
    # line. Ordinary single-successor body work (a
    # ``with`` setup, a guarded arm's work) is not a join either:
    # absorbing it into the condition DAG leaves the wrapper's
    # handler outside the body, reading as a break.


def _preheader_witness(ctx: _DagContext, header: int,
                       fallthrough: int,
                       equivalents: Optional[AbstractSet[int]] = None
                       ) -> bool:
    """A condition block outside the core branching to header/fallthrough.

    The initial condition's fallthrough stub and the duplicated
    condition's are distinct blocks to the same outer header; either
    names the witness.
    """
    graph = ctx.graph
    if equivalents is None:
        equivalents = _fallthrough_equivalents(ctx, header, fallthrough)
    return any(len(_branch_targets(graph, predecessor)) == 2
               and any(_join_to(graph, target, header)
                       for target in _branch_targets(graph, predecessor))
               and any(target in equivalents
                       # Tail-less, each condition arm threads to
                       # its own copy of the implicit return: the
                       # preheader arm's copy names the same merge
                       # as the duplicated arm's, where a guard
                       # before the loop branches to its return
                       # arm from a block off the condition's line.
                       or (predecessor in graph.same_line_branch_blocks
                           and _pure_return_copy(graph, target)
                           and _pure_return_copy(graph, fallthrough))
                       for target in _branch_targets(graph, predecessor))
               for predecessor in _header_ancestors(ctx, header))


def _outer_stub_fallthrough(ctx: _DagContext, start: int,
                            fallthrough: int) -> bool:
    """An inner condition stub exiting straight to the outer header.

    Its stub sits before the body work on rotated layouts and jumps
    on the condition's line, where an else-arm ``continue`` threaded
    to that header jumps on its own later line (a later-line or
    threaded-tail stub): the outer header may be a ``while True``
    pass-through that does not branch, and the stub's line, not the
    header's shape, separates the two.
    """
    graph = ctx.graph
    if fallthrough not in graph.jump_stub_blocks \
            or fallthrough in graph.later_line_jump_stub_blocks \
            or fallthrough in graph.threaded_tail_blocks:
        return False
    successors = graph.blocks[fallthrough].successors
    return len(successors) == 1 \
        and successors[0] in ctx.dominators.get(start, ()) \
        and successors[0] != start


def _fallthrough_is_genuine(ctx: _DagContext, start: int, body_entry: int,
                            blocks: Set[int],
                            fallthrough: Optional[int]) -> bool:
    """Whether a candidate fallthrough sits after the body, not in it."""
    graph = ctx.graph
    if fallthrough is None or fallthrough in ctx.core:
        return False
    body_offset = graph.blocks[body_entry].start_offset
    if (_outer_stub_fallthrough(ctx, start, fallthrough)
            or (fallthrough != start
                and fallthrough in ctx.dominators.get(start, ()))) \
            and all(graph.blocks[block].start_offset < body_offset
                    for block in blocks):
        # An inner condition exiting straight to its outer header
        # (through a stub on the condition's line, or directly on
        # the SETUP layout where the outer body work is the header):
        # that header dominates the condition and sits before the
        # body in offset order, where a guard arm sits after its
        # guard and dominates nothing outside itself.
        return _dag_reaches_both(graph, blocks,
                                 (body_entry, {fallthrough}),
                                 start=start)
    # The fallthrough may be named by a jump stub before the body
    # (a ternary arm's constant-false exit) whose tail sits after
    # it; judge the merge by its equivalents, not the stub alone.
    equivalents = _fallthrough_equivalents(ctx, body_entry, fallthrough)
    if _pure_return_copy(graph, fallthrough):
        # Tail-less compound/chained/ternary condition: every arm
        # threads to its own copy of the implicit return, before
        # and after the body in offset order; the copies are one
        # merge, judged by the copy after the body. A guard
        # chain's return arms all sit before the remaining body,
        # inside its span, so they still name no fallthrough.
        equivalents |= {target for block in blocks
                        for target in _branch_targets(graph, block)
                        if target not in ctx.core
                        and _pure_return_copy(graph, target)}
    if any(graph.blocks[block].start_offset >= body_offset
           for block in blocks) \
            or not any(candidate not in ctx.core
                       and graph.blocks[candidate].start_offset > body_offset
                       and not _inside_body_span(
                           graph, body_entry, candidate, ctx.core, {start})
                       and not _dead_break_stub(graph, candidate, blocks)
                       for candidate in equivalents):
        return False
    return _dag_reaches_both(graph, blocks, (body_entry, equivalents),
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
    if body_entry in graph.same_line_branch_blocks \
            and start in _branch_targets(graph, body_entry):
        # The would-be body entry is the next block of the same
        # compound statement as the start, branching back to it:
        # an ``or`` guard chain merged into a ``while True`` header
        # (``if c or c: return``), whose arm is not a fallthrough
        # and whose second block is not a body entry. A genuine
        # condition's next block branches to the body entry and
        # the fallthrough, never back to the header.
        return None
    walked = _walk_condition_dag(ctx, start, body_entry)
    if walked is None:
        return None
    blocks, fallthrough = walked
    if _crosses_wrapper_interval(graph, start, blocks) \
            or not _fallthrough_is_genuine(ctx, start, body_entry,
                                           blocks, fallthrough):
        return None
    assert fallthrough is not None
    if start not in graph.guard_only_blocks \
            and _preheader_witness(ctx, start, fallthrough):
        # The start block holds body work before a duplicated
        # condition (its lines go back to the loop line), entered
        # from the genuine condition DAG branching to it and the
        # fallthrough: it is the body entry, not a condition block,
        # and the next duplicated block is not the body entry. A
        # ``for`` header is not guard-only either, but its setup
        # predecessor does not branch to the fallthrough.
        return None
    return blocks, fallthrough


def _condition_shape(ctx: _DagContext, header: int) -> Optional[_LoopShape]:
    """The condition shape of a for/while header, or ``None``.

    The body entry is a branch target inside the natural core, or the
    block a branch target's forward jump/join chain lands on: a
    ternary condition's arms both reach the body through intervening
    unconditional blocks, so the body entry itself is no branch
    target. The shape with the largest condition DAG wins, so
    ``while c() and d():`` reads the second condition block as
    condition, not as the body entry. A ``while True`` guard header
    has no shape: its outside target is the break/return arm before
    the remaining body, not a fallthrough after it.
    """
    graph = ctx.graph
    candidates = set()
    for identity in ctx.core:
        if header not in ctx.dominators.get(identity, ()):
            continue
        for target in _branch_targets(graph, identity):
            # Follow the forward jump/join chain from the branch
            # target: each block on it, and where it lands, is a
            # body-entry candidate.
            seen = set()
            while target in ctx.core and target != header \
                    and target not in seen \
                    and graph.blocks[target].start_offset \
                    > graph.blocks[header].start_offset:
                seen.add(target)
                # A jump stub straight back to the header is a
                # while-True guard's continue arm (or its closing
                # stub beside a terminal arm), not a condition's
                # body entry: reading the guard as the condition
                # makes the remaining body / terminal arm the
                # fallthrough.
                if not (target in graph.jump_stub_blocks
                        and graph.blocks[target].successors == (header,)):
                    candidates.add(target)
                successors = graph.blocks[target].successors
                if len(successors) != 1 \
                        or graph.blocks[successors[0]].start_offset \
                        <= graph.blocks[target].start_offset \
                        or not _join_block(graph, target):
                    # Only a verified join block is condition flow
                    # the chain may pass through: following ordinary
                    # body work (a ``with`` setup into its guarded
                    # body) lets the largest-DAG selection absorb
                    # that work into the condition, leaving the
                    # wrapper's handler outside the body to read as
                    # a break with a spurious ``else``.
                    break
                target = successors[0]
    best: Optional[_LoopShape] = None
    for body_entry in candidates:
        dag = _condition_dag(ctx, header, body_entry)
        if dag is None:
            continue
        blocks, fallthrough = dag
        equivalents = _fallthrough_equivalents(
            ctx, body_entry, fallthrough)
        if _pure_return_copy(graph, fallthrough):
            equivalents |= {target for block in blocks
                            for target in _branch_targets(graph, block)
                            if target not in ctx.core
                            and _pure_return_copy(graph, target)}
        shape = _LoopShape(
            tuple(sorted(blocks)), body_entry, fallthrough,
            fallthrough_equivalents=tuple(sorted(equivalents)))
        if best is None or (len(blocks), -body_entry) > (
                len(best.condition_blocks), -best.body_entry):
            best = shape
    return best


def _continue_arm_guard(graph: ControlFlowGraph,
                        source: int) -> Optional[int]:
    """The guard whose arm reaches ``source`` by a single-successor chain.

    A bare continue stub is the arm itself; work before the
    ``continue``, or a ``try``/``with``/``finally`` cleanup copy
    the guard branches to, sits between guard and jump in blocks
    with one predecessor each. A merge with several predecessors
    (the fallthrough merge, a handler join) names no single guard.
    """
    identity = source
    seen = set()
    while identity not in seen:
        seen.add(identity)
        predecessors = graph.blocks[identity].predecessors
        if len(predecessors) != 1:
            return None
        predecessor = predecessors[0]
        if len(_branch_targets(graph, predecessor)) == 2:
            return predecessor if identity in _branch_targets(
                graph, predecessor) else None
        identity = predecessor
    return None


def _explicit_continue_source(graph: ControlFlowGraph, source: int) -> bool:
    """Whether ``source`` jumps back on a ``continue``'s own evidence.

    A later-line/threaded stub, work before the jump, a cleanup
    copy (interval-end entry, cleanup jump, pop stub): where the
    closing and fallthrough stubs jump on a loop line and carry
    none of these.
    """
    interval_ends = {interval.end for interval in graph.intervals}
    return source in graph.later_line_jump_stub_blocks \
        or source in graph.threaded_tail_blocks \
        or source in graph.explicit_jump_blocks \
        or source in graph.cleanup_jump_blocks \
        or source in graph.pop_stub_blocks \
        or graph.blocks[source].start_offset in interval_ends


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
        if source in graph.later_line_jump_stub_blocks \
                or source in graph.threaded_tail_blocks:
            return None  # an explicit continue stub jumping to the
            # condition block, not the duplicated condition's closing
            # stub on the condition's line: the guard before it is
            # inner body code, not a duplicated condition block
        predecessors = graph.blocks[source].predecessors
        if len(predecessors) != 1:
            return None
        candidate = predecessors[0]
        stub = source
    elif source in graph.pop_stub_blocks:
        # The negated chained arm's pop stub jumps back to the
        # body entry; the duplicated block before it is the
        # candidate, the pop its closing stub, as a jump stub
        # is on the non-negated arm. A handler pop jumping back
        # is a continue copy, named by no same-line chain.
        predecessors = graph.blocks[source].predecessors
        if not predecessors or not all(
                _chained_pop_join(graph, source, predecessor,
                                  body_entry)
                for predecessor in predecessors):
            return None
        # A longer chain shares one pop stub between its
        # negated arms; any arm is the candidate, the others
        # join the duplicated DAG by predecessor expansion.
        candidate = predecessors[0]
        stub = source
    body_offset = graph.blocks[body_entry].start_offset
    fall_offset = graph.blocks[fallthrough].start_offset
    equivalents = ctx.equivalents if ctx.equivalents is not None \
        else _fallthrough_equivalents(ctx, body_entry, fallthrough)
    targets = _branch_targets(graph, candidate)
    if len(targets) != 2 or not all(
            target == body_entry or target in equivalents
            or _chained_pop_join(graph, target, candidate, body_entry)
            or (target in graph.jump_stub_blocks
                and graph.blocks[target].successors == (body_entry,))
            or (target in ctx.core
                and body_offset < graph.blocks[target].start_offset
                and (graph.blocks[target].start_offset < fall_offset
                     or len(equivalents) > 1)
                and (len(_branch_targets(graph, target)) == 2
                     # A join block into the next duplicated block
                     # (a ternary arm joining the ``or`` operand).
                     or (_join_block(graph, target)
                         and graph.blocks[
                             graph.blocks[target].successors[0]
                         ].start_offset
                         > graph.blocks[target].start_offset)))
            for target in targets):
        return None
    return candidate, stub


def _inner_continue_back_edge(ctx: _DagContext, edge: BlockEdge,
                              body_entry: int) -> bool:
    """An inner loop's explicit ``continue`` to the shared condition.

    It is not duplicated-condition flow, so it does not stop the
    outer rotated headers folding: its guard sits inside a
    genuine inner header after the body entry, where an outer
    continue guard after the inner loop is dominated by the body
    entry alone and a genuine inner header's own closing edge
    carries no explicit-continue evidence.
    """
    graph = ctx.graph
    source = edge.source_block
    if source is None or not _explicit_continue_source(graph, source):
        return False
    guard = _continue_arm_guard(graph, source)
    if guard is None:
        return False
    body_offset = graph.blocks[body_entry].start_offset
    return any(header != body_entry
               and graph.blocks[header].start_offset > body_offset
               and header in ctx.dominators.get(guard, ())
               for header in ctx.headers)


def _duplicated_join_stubs(ctx: _DagContext, blocks: Set[int],
                           stubs: Set[int], equivalents: Set[int],
                           body_entry: int) -> Set[int]:
    """Join blocks a duplicated block branches through.

    A ternary arm joins the next duplicated block, the body entry
    or the fallthrough through an unconditional block; that block
    is a duplicated stub, not body work.
    """
    graph = ctx.graph
    found = set(stubs)
    changed = True
    while changed:
        changed = False
        for identity in blocks:
            for target in _branch_targets(graph, identity):
                if target not in blocks | found | equivalents \
                        and target != body_entry \
                        and (_join_block(graph, target)
                             and graph.blocks[target].successors[0] \
                             in blocks | found | equivalents
                             | {body_entry}
                             or _chained_pop_join(
                                 graph, target, identity, body_entry)):
                    found.add(target)
                    changed = True
    return found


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
    equivalents = set(ctx.equivalents) if ctx.equivalents is not None \
        else _fallthrough_equivalents(ctx, body_entry, fallthrough)
    blocks: Set[int] = set()
    stubs: Set[int] = set()
    used: List[BlockEdge] = []
    allowed = 0
    for edge in back_edges:
        found = _duplicated_candidate(
            replace(ctx, equivalents=equivalents), edge, body_entry,
            fallthrough)
        if found is None:
            if require_all and not _inner_continue_back_edge(
                    ctx, edge, body_entry):
                return None
            allowed += 1
            continue
        candidate, stub = found
        blocks.add(candidate)
        if stub is not None:
            stubs.add(stub)
        used.append(edge)
    if not blocks or (require_all
                      and len(used) + allowed != len(back_edges)):
        return None
    # The condition's branch-line set, initial and duplicated: a
    # closing candidate alone names only the last operand's line
    # of a multiline condition, where the initial chain behind
    # the body entry names the whole span.
    candidate_lines = {line for block in blocks
                       | _condition_ancestors(ctx, body_entry)
                       if (line := _branch_line(graph, block)) is not None}
    work = list(blocks)
    while work:
        identity = work.pop()
        for predecessor in graph.blocks[identity].predecessors:
            if predecessor in blocks or predecessor == body_entry:
                continue
            targets = _branch_targets(graph, predecessor)
            offset = graph.blocks[predecessor].start_offset
            in_span = body_offset < offset \
                and (offset < fall_offset or len(equivalents) > 1)
            if not targets and in_span \
                    and predecessor not in stubs \
                    and _join_block(graph, predecessor) \
                    and graph.blocks[predecessor].successors \
                    == (identity,):
                # A chained arm joins the next duplicated block
                # through a jump stub; expansion continues
                # through it to the arm before the stub.
                stubs.add(predecessor)
                work.append(predecessor)
                continue
            # A guard before the remaining work branches into the
            # known work block after the condition span; a
            # duplicated block branches on a condition line to
            # duplicated flow, the body entry, equivalents or
            # stubs. A guard on the closing line branches inside
            # the span; its targets separate it.
            flow = _duplicated_flow(graph, blocks, body_entry,
                                    candidate_lines)
            line = _branch_line(graph, predecessor)
            flow_allowed = flow | {body_entry} | equivalents | stubs
            line_ok = not candidate_lines or line is None \
                or line in candidate_lines
            if len(targets) == 2 and in_span and line_ok \
                    and all(target in flow_allowed
                            or _chained_pop_target(
                                graph, target, predecessor)
                            for target in targets) \
                    and body_entry in ctx.dominators.get(predecessor, ()):
                blocks.add(predecessor)
                work.append(predecessor)
    if body_entry not in blocks \
            and body_entry not in graph.guard_only_blocks \
            and any(target in equivalents
                    or _chained_pop_join(graph, target, body_entry,
                                         body_entry)
                    for target in _branch_targets(graph, body_entry)) \
            and any(target in blocks | stubs
                    for target in _branch_targets(graph, body_entry)):
        # The body entry holds body work plus the first duplicated
        # condition block (``while c() and d(): g()``): its branch to
        # the fallthrough is duplicated-condition flow, not a break
        # guard in the body branching to the same tail.
        blocks.add(body_entry)
    stubs |= _duplicated_join_stubs(ctx, blocks, stubs, equivalents,
                                    body_entry)
    in_span = all(
        block == body_entry
        or (body_offset < graph.blocks[block].start_offset
            and (graph.blocks[block].start_offset < fall_offset
                 or len(equivalents) > 1))
        for block in blocks)
    targets_inside = all(
        set(_branch_targets(graph, block))
        <= blocks | {body_entry} | equivalents | stubs
        for block in blocks)
    if not in_span or not targets_inside \
            or (len(equivalents) == 1
                and _inside_body_span(graph, body_entry, fallthrough,
                                      ctx.core)) \
            or not _dag_reaches_both(graph, blocks,
                                     (body_entry, equivalents), stubs):
        return None
    return blocks, stubs, tuple(used)


def _duplicated_shape(ctx: _DagContext, header: int,
                      back_edges: Sequence[BlockEdge]
                      ) -> Optional[_LoopShape]:
    """The shape of a rotated while recovering by its body entry alone."""
    graph = ctx.graph
    if header in graph.head_marker_blocks:
        # A ``while True`` head merged with its first guard has
        # no duplicated condition; its guard chain is body code,
        # however the enclosing loop's condition witnesses it.
        return None
    fallthroughs = _duplicated_fallthroughs(ctx, header, back_edges)
    if not fallthroughs:
        return None
    # Distinct stubs to the same outer header are one merge, and a
    # duplicated ternary condition's arms each thread to their own
    # copy of the tail; every fallthrough target the duplicated
    # candidates name is that one merge, the latest its canonical
    # block. The DAG validation and preheader witness below are
    # what separate that from a guard chain's distinct exits.
    fallthrough = max(fallthroughs,
                      key=lambda block: graph.blocks[block].start_offset)
    equivalents = set(fallthroughs) | _duplicated_equivalents(
        ctx, header, fallthrough, back_edges)
    duplicated = _duplicated_dag(replace(ctx, equivalents=equivalents),
                                 header, fallthrough, back_edges, False)
    blocks, stubs, used = duplicated if duplicated is not None \
        else (set(), set(), [])
    if duplicated is None or any(edge not in used
           and not (edge.source_block in graph.jump_stub_blocks and (
               edge.source_block in graph.later_line_jump_stub_blocks
               or edge.source_block in graph.threaded_tail_blocks))
           for edge in back_edges):
        return None  # a back-edge the DAG does not explain is only
        # sound as an inner loop's explicit continue to this shared
        # condition block; any other unexplained back-edge means
        # the header is a genuine inner header, not a body entry
    # The header itself branching to a stub back and an outside arm is
    # a while-True guard header, not a duplicated condition at the
    # body end. A rotated while's body entry is also entered from its
    # condition DAG, whose last block branches to the body entry and
    # the fallthrough; without that preheader witness the DAG at the
    # body end is a guard chain (a compound continue guard plus a
    # break guard, say) whose break arm sits where a duplicated
    # condition's fallthrough would, not a duplicated condition.
    if (header in blocks and header in graph.guard_only_blocks) \
            or not _preheader_witness(ctx, header, fallthrough,
                                      equivalents):
        return None
    return _LoopShape((), header, fallthrough, tuple(sorted(blocks)),
                      tuple(sorted(stubs)),
                      tuple(sorted(equivalents)))


def _continue_witness(ctx: _DagContext, header: int, entry: int,
                      back_sources: Set[int]) -> bool:
    """A guard or handler in the entry core continues to the pass-through."""
    graph, core = ctx.graph, ctx.core
    interval_ends = {interval.end for interval in graph.intervals}
    for interval in graph.intervals:
        start = graph.block_at(interval.start)
        handler = graph.block_at(interval.handler_target)
        if start is not None and start.identity in core and handler is not None \
                and any(handler.identity in ctx.dominators.get(source, ())
                        for source in back_sources):
            return True
    for guard in core:
        targets = _branch_targets(graph, guard)
        if len(targets) != 2:
            continue
        for arm, other in ((targets[0], targets[1]),
                           (targets[1], targets[0])):
            if other not in core:
                continue
            reachable = _normal_reachable(graph, arm, {header, entry})
            if not reachable & back_sources:
                continue
            # A genuine inner condition in the entry core branches
            # to its fallthrough stub on the condition's line; a
            # continue arm jumps on its own later line, after its
            # work, or through a cleanup copy (an interval-end
            # entry, pop stub or cleanup jump on the way back).
            if any(identity in graph.later_line_jump_stub_blocks
                   or identity in graph.threaded_tail_blocks
                   or identity in graph.cleanup_jump_blocks
                   or identity in graph.pop_stub_blocks
                   or graph.blocks[identity].start_offset in interval_ends
                   or (identity in graph.explicit_jump_blocks
                       and identity not in graph.jump_stub_blocks)
                   for identity in reachable):
                return True
    return False


def _remaining_work_exit(graph: ControlFlowGraph, header: int, entry: int,
                         core: Set[int],
                         closing_sources: Set[int]) -> bool:
    """An exit from the entry core landing on outer remaining work."""
    for identity in sorted(core):
        for edge in graph.outgoing_edges(identity):
            if edge.target_block is None \
                    or edge.target_block in core \
                    or edge.target_block in (header, entry) \
                    or edge.kind not in (EdgeKind.NORMAL,
                                          EdgeKind.CONDITIONAL):
                continue
            target = edge.target_block
            successors = graph.blocks[target].successors
            if len(successors) == 1 and (
                    target in graph.pop_stub_blocks or target in graph.jump_stub_blocks
            ) and successors[0] in graph.later_line_jump_stub_blocks:
                successors = graph.blocks[successors[0]].successors
            if successors == (header,):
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

    A compound guard or handler can jump to a pass-through header
    while the closing edge targets the body entry. The entry must
    lack a loop condition of its own, and its core must reach the
    pass-through on the continue path alone.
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
        if entry in graph.head_marker_blocks:
            continue  # a nested ``while True`` head merged with its
            # first guard, behind a separate outer pass-through (see
            # _guard_header_fold): its break stub jumps to the outer
            # header exactly as a continue stub does, and the guard
            # witness below would fold the inner loop away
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
        if not back_sources or not _continue_witness(ctx, header, entry, back_sources):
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
        if guard in graph.head_marker_blocks:
            continue  # a nested ``while True`` head merged with its
            # first guard, behind a separate outer pass-through: its
            # break stub jumps to the outer header on a later line
            # exactly as a continue stub does, but the head marker
            # names the inner loop, where a genuine continue guard
            # first in a ``while True`` merges with that loop's own
            # head and leaves no separate pass-through before it
        targets = _branch_targets(graph, guard)
        if len(targets) != 2:
            continue
        # A genuine inner loop first in the body branches the same
        # way: its fallthrough arm holds the remaining outer work
        # and the closing jump back to the pass-through header.
        # That header has a condition/duplicated shape of its own,
        # where a continue guard's arm sits before the remaining
        # body and names no fallthrough after it.
        core = _natural_core(
            graph, guard,
            [edge.source_block for edge in by_header[guard]
             if edge.source_block is not None])
        ctx = _DagContext(graph, dominators, set(by_header), core)
        if _condition_shape(ctx, guard) is not None \
                or _duplicated_shape(ctx, guard, by_header[guard]) \
                is not None:
            continue
        for arm, other in ((targets[0], targets[1]),
                           (targets[1], targets[0])):
            # One guard arm is a continue (either arm: ``if c:
            # continue`` or ``else: continue``) jumping straight
            # back to the pass-through header, by a stub,
            # work-then-continue block or cleanup copy whose only
            # successor is the header; the other arm is the
            # remaining body or a terminal/break arm. A genuine
            # inner header's fallthrough arm reaches the outer
            # header directly too, through the remaining work and
            # closing jump or a stub on the inner condition's line;
            # a continue arm jumps on its own later line, after its
            # work, or through cleanup.
            if graph.blocks[arm].successors != (header,):
                continue
            if arm not in graph.later_line_jump_stub_blocks \
                    and not (arm in graph.explicit_jump_blocks
                             and arm not in graph.jump_stub_blocks) \
                    and arm not in graph.cleanup_jump_blocks:
                continue
            if not any(edge.source_block == arm
                       for edge in by_header[header]):
                continue
            if any(edge.source_block == arm
                   for edge in by_header[guard]):
                continue
            return header, guard
    return _body_entry_fold(graph, by_header, dominators)


def _attach_duplicated(ctx: _DagContext, header: int,
                       shape: _LoopShape,
                       by_header: Dict[int, List[BlockEdge]],
                       by_target: Dict[int, List[BlockEdge]]
                       ) -> _LoopShape:
    """Attach a condition shape's duplicated closing DAG.

    A rotated outer loop whose body entry is an inner loop's
    condition block keeps its duplicated closing flow: those
    back-edges target the body entry, which is also the inner
    header, so they are assigned to both loops. Where no
    duplicated DAG attaches, a rotated body entry holding the
    work plus the first duplicated blocks can itself read as a
    condition DAG to the last duplicated block, tail-less copies
    and all, where the preheader witness does not name it (an
    ``and`` operand entered through a join stub); a duplicated
    shape for the header is then the stronger evidence: this
    header is the body entry, not a condition.
    """
    graph = ctx.graph
    entry_core = _natural_core(
        graph, shape.body_entry,
        [edge.source_block
         for edge in by_target.get(shape.body_entry, [])
         if edge.source_block is not None])
    dup_ctx = _DagContext(graph, ctx.dominators, ctx.headers,
                          ctx.core | entry_core)
    equivalents = set(shape.fallthrough_equivalents) | \
        _duplicated_equivalents(
            dup_ctx, shape.body_entry, shape.fallthrough_block,
            by_target.get(shape.body_entry, []))
    duplicated = _duplicated_dag(
        replace(dup_ctx, equivalents=equivalents), shape.body_entry,
        shape.fallthrough_block,
        by_target.get(shape.body_entry, []), False)
    if duplicated is not None:
        dup_blocks, dup_stubs, used = duplicated
        by_header[header].extend(
            edge for edge in used if edge not in by_header[header])
        return _LoopShape(
            shape.condition_blocks, shape.body_entry,
            shape.fallthrough_block, tuple(sorted(dup_blocks)),
            tuple(sorted(dup_stubs)), tuple(sorted(equivalents)))
    dup_shape = _duplicated_shape(ctx, header, by_header[header]) \
        if _pure_return_copy(graph, shape.fallthrough_block) \
        and any(target == header
                or graph.blocks[target].successors == (header,)
                for target in _branch_targets(
                    graph, shape.body_entry)) else None
    if dup_shape is not None and dup_shape.duplicated_blocks:
        return dup_shape
    return shape
