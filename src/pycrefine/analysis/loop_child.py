"""Child-loop ownership inside an outer loop body (#460), shadow only.

An inner loop's exit, closing and continue flow landing on the outer
header or body entry binds the inner loop first: a child exit stub
closing the outer iteration is neither an outer ``break`` nor an
outer ``continue``, an inner continue guard jumping to a condition
block the outer header shares is the inner loop's ``continue``, an
inner ``else: continue`` threaded to the outer header keeps the
outer ``continue``, and a bare continue guard after the child
keeps its stub where it sits before the remaining work. See
``regions.py`` for the recovery contract.
"""
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from .cfg import BlockEdge, ControlFlowGraph
from .evidence import EdgeKind
from .loop_dag import _DagContext, _branch_targets, _fallthrough_equivalents
from .loop_shape import (_LoopShape, _continue_arm_guard,
                         _explicit_continue_source, _natural_core)


@dataclass(frozen=True)
class _HeaderEdges:
    """Back-edges grouped by header and by raw target, with shapes."""

    by_header: Dict[int, List[BlockEdge]]
    by_target: Dict[int, List[BlockEdge]]
    shapes: Dict[int, _LoopShape]
    dominators: Dict[int, Set[int]]


def _share_inner_continue_edges(
        graph: ControlFlowGraph, headers: List[int],
        edges: _HeaderEdges) -> None:
    """Assign an inner ``continue`` to the inner loop it continues.

    A rotated inner ``while`` whose condition block is also the
    outer loop's header/body entry recovers by its body entry, and
    its explicit ``continue`` jumps to that shared condition block:
    grouped by target alone it is the outer loop's back-edge, and
    the guard edge into its stub then reads as an inner ``break``
    (with a spurious ``else`` where the stub lands past the
    fallthrough merge). The stub jumps on the ``continue`` line,
    later than its guard in the inner core, where the outer closing
    flow and the inner fallthrough stub jump on a loop line; that
    stub's back-edge is therefore also the inner loop's, shared
    with the outer header it targets.
    """
    for header in headers:
        shape = edges.shapes.get(header)
        if shape is None or shape.condition_blocks \
                or not shape.duplicated_blocks:
            continue
        core = _natural_core(
            graph, header,
            [edge.source_block for edge in edges.by_header[header]
             if edge.source_block is not None])
        ctx = _DagContext(graph, edges.dominators,
                          set(edges.by_header), core)
        equivalents = _fallthrough_equivalents(
            ctx, header, shape.fallthrough_block)
        # The condition DAG may span several blocks (``while w()
        # and e():`` / ``while w() or e():``): the continue jumps
        # to its first block, not the last one branching to the
        # body entry. Walk the DAG backwards from the body entry:
        # a condition block branches only to the body entry, the
        # fallthrough merge or another condition block, where the
        # outer condition branches to the first inner block and
        # its own fallthrough, outside that set.
        conditions: Set[int] = set()
        changed = True
        while changed:
            changed = False
            for block in graph.blocks:
                identity = block.identity
                if identity in conditions or identity == header \
                        or identity in core:
                    continue
                targets = _branch_targets(graph, identity)
                if len(targets) != 2 or not set(targets) <= \
                        conditions | equivalents | {header}:
                    continue
                if not set(targets) & (conditions | {header}):
                    continue
                conditions.add(identity)
                changed = True
        for condition in conditions:
            for edge in edges.by_target.get(condition, []):
                if _is_inner_continue_edge(graph, core, shape, edge) \
                        and edge not in edges.by_header[header]:
                    edges.by_header[header].append(edge)


def _is_inner_continue_edge(graph: ControlFlowGraph, core: Set[int],
                            shape: _LoopShape, edge: BlockEdge) -> bool:
    """An explicit continue arm from a guard in the inner core.

    The arm may carry work before the ``continue`` or pass
    through a cleanup copy, not only a bare stub; its guard is
    inner body code, not the duplicated condition (whose
    else-continue arm is the outer loop's).
    """
    source = edge.source_block
    if source is None or source in core \
            or not _explicit_continue_source(graph, source):
        return False
    guard = _continue_arm_guard(graph, source)
    return guard is not None and guard in core \
        and guard not in shape.duplicated_blocks


@dataclass
class _ChildState:  # pylint: disable=too-many-instance-attributes
    """Child blocks and exit landings accumulated inside one body."""

    graph: ControlFlowGraph
    header: int
    body: Set[int]
    dominators: Dict[int, Set[int]] = field(default_factory=dict)
    child_blocks: Set[int] = field(default_factory=set)
    exit_landings: Set[int] = field(default_factory=set)
    bodies: Set[int] = field(default_factory=set)
    # Blocks of a clause a structural witness (explicit jump
    # line, guard arm, skipped work) named a genuine ``else``
    # ``continue``: later chain/guard binding must not re-bind
    # them through a ``break`` landing, or that ``continue`` is
    # lost exactly where the witness found it.
    genuine_blocks: Set[int] = field(default_factory=set)
    stubs: Set[int] = field(init=False)

    def __post_init__(self) -> None:
        # Built once: rebuilding it per visited block made the
        # remaining-work walk cubic in sequential child loops.
        graph = self.graph
        self.stubs = set(graph.jump_stub_blocks) \
            | set(graph.pop_stub_blocks) | set(graph.cleanup_blocks)


def _break_flow(state: _ChildState, child_body: Set[int],
                source: int, target: int,
                shape: Optional[_LoopShape]
                ) -> Tuple[bool, bool, bool, bool]:
    """``(merge, remaining, exit_tail, break_exit)`` for break flow.

    Flow from the header's other branch (the child body, through
    its ``break``) either reaches the fallthrough landing itself
    -- the landing is the merge with the remaining outer code,
    a guard or work block after the child, not an ``else``
    clause -- or reaches a non-stub block in this body after the
    landing, outside the child body: remaining work, an exit
    guard or a following loop an ``else`` jump back to this
    header would skip, so that jump is a ``continue``. Reaching
    the landing from the child header or its duplicated
    condition is the fallthrough itself, not the merge. The
    walk stops at the first such block -- the break landing
    itself, or the work its stub chain leads to -- rather than
    traversing every following loop, so sequential child loops
    stay linear in their own bodies.
    """
    graph = state.graph
    fallthrough_sources = {source}
    if shape is not None:
        fallthrough_sources.update(shape.condition_blocks)
        fallthrough_sources.update(shape.duplicated_blocks)
    seen: Set[int] = set()
    break_exit = False
    work = [(other, source) for other in _branch_targets(graph, source)
            if other != target]
    while work:
        identity, predecessor = work.pop()
        if identity == target:
            if predecessor not in fallthrough_sources:
                return True, False, False, True
            continue
        if identity in seen or identity == state.header:
            if identity == state.header \
                    and predecessor in child_body:
                break_exit = True
            continue
        seen.add(identity)
        if identity not in child_body:
            # Flow leaving the child body other than by the
            # fallthrough landing: a ``break`` exit, without
            # which a branching landing is remaining outer code
            # (a guard after the child) rather than a clause.
            break_exit = True
        remaining_block = identity in state.body \
            and graph.blocks[identity].start_offset \
            > graph.blocks[target].start_offset
        if identity not in child_body \
                and identity not in state.stubs \
                and (remaining_block
                     or not graph.blocks[identity].successors) \
                and not (len(graph.blocks[identity].offsets) <= 2
                         and graph.blocks[identity].successors
                         == (state.header,)):
            # A closing stub carrying an EXTENDED_ARG is not in
            # the stub sets, but it is not remaining work either.
            # An exit tail (``return``/``raise`` after the clause,
            # inside a wrapper) sits outside the natural body, yet
            # the break reaching it is the same witness: the
            # clause jump back skips that tail.
            return False, identity in state.body, True, break_exit
        # A break through a wrapper reaches its tail by a
        # cleanup transfer from its pop stub (the ``raise``
        # tail's cleanup copy, or its handler entry where the
        # tail is a ``raise`` inside an ``except`` wrapper),
        # where a cleanup copy inside the child body is not
        # break flow.
        work.extend((edge.target_block, identity)
                    for edge in graph.outgoing_edges(identity)
                    if edge.target_block is not None
                    and (edge.kind in (EdgeKind.NORMAL,
                                       EdgeKind.CONDITIONAL,
                                       EdgeKind.BACK)
                         or (edge.kind in (EdgeKind.CLEANUP,
                                           EdgeKind.EXCEPTION)
                             and identity not in child_body)))
    return False, False, False, break_exit


def _closing_region(state: _ChildState, child_body: Set[int],
                    source: int, target: int,
                    shape: Optional[_LoopShape]) -> Optional[Set[int]]:
    """The ``else`` clause region closing this iteration, if it binds.

    The clause (or the code after the child, where there is no
    ``else``) holding a ``try``/``with`` wrapper, a guard, or a
    branch in its ``finally`` spans several blocks, branching
    and merging before it closes the iteration or falls through
    to the remaining outer work. Its blocks are the ones the
    fallthrough landing dominates -- remaining work the inner
    ``break`` also reaches is not dominated by the landing, so
    the walk stops at that merge -- plus a shared closing stub
    a branch arm jumps through. Exception and cleanup transfers
    count, so a handler inside the clause is clause code, where
    an enclosing handler the landing does not dominate stops
    the walk. The region binds the child whole, cleanup copy
    included, unless a block in it jumps back to this header
    while the inner ``break`` reaches remaining outer work (or,
    for a branching clause, a ``return``/``raise`` tail inside a
    wrapper) that jump skips, the jump carries its own later
    line, a guard arm's stub sits before the clause work it
    skips, or it skips the earliest work after it: that jump is
    a genuine ``else`` ``continue``, however it is spelled -- a
    nested loop in the clause and a child with no ``break``
    included. With no such witness the clause closing the
    iteration is indistinguishable from an ``else`` ``continue``
    with nothing after the child loop -- under a guard, in a
    ``with``, in a ``try``/``except``, or through a ``finally``
    cleanup copy, whose jump back is exactly the copy of
    ``try: pass``/``work()`` -- so it reads as closing flow. A genuine clause ``continue``
    is returned as the empty region: the caller must
    bind nothing, not even the landing, or the exit chain would
    re-bind the clause through the wrapper's cleanup copy -- a
    ``with``/``finally``/``except`` around the child merges that
    copy into a work block carrying no explicit-jump marker, so
    the chain walk cannot stop there the way it stops at a bare
    ``continue`` stub, and the outer ``continue`` the remaining
    work distinguishes is lost. A clause a structural witness
    names (explicit jump line, guard arm, skipped work) is also
    recorded in ``genuine_blocks``, so no later chain or guard
    binding re-binds it through a ``break`` landing either.
    """
    graph = state.graph
    if target not in state.dominators:
        return None
    region: Set[int] = set()
    work = [target]
    while work:
        identity = work.pop()
        if identity in region or identity == state.header \
                or identity not in state.body \
                or (identity != target and identity in child_body):
            continue
        if identity != target \
                and target not in state.dominators.get(identity, ()):
            # The merge with the break flow: remaining work keeps
            # its own ownership, but a shared closing stub an arm
            # jumps through binds with the clause it closes.
            if identity in state.stubs \
                    and graph.blocks[identity].successors \
                    == (state.header,):
                region.add(identity)
            continue
        region.add(identity)
        work.extend(edge.target_block
                    for edge in graph.outgoing_edges(identity)
                    if edge.target_block is not None
                    and edge.kind in (EdgeKind.NORMAL,
                                      EdgeKind.CONDITIONAL,
                                      EdgeKind.BACK,
                                      EdgeKind.EXCEPTION,
                                      EdgeKind.CLEANUP))
    if not region:
        return None
    jumps_back = any(
        edge.target_block == state.header
        and edge.kind in (EdgeKind.NORMAL, EdgeKind.CONDITIONAL,
                          EdgeKind.BACK)
        for identity in region
        for edge in graph.outgoing_edges(identity))
    merge, remaining, exit_tail, break_exit = _break_flow(
        state, child_body, source, target, shape)
    if not break_exit and any(
            len(_branch_targets(graph, identity)) == 2
            for identity in region):
        # A branching landing with no ``break`` exit from the
        # child is remaining outer code -- a guard after the
        # child whose stub is its ``continue`` -- not a clause
        # closing the iteration; a single-successor cleanup
        # chain binds either way.
        return None
    if merge and region != {target}:
        # The landing is remaining outer code, not a clause: a
        # guard after the child and its ``continue`` stub keep
        # their own ownership. A lone closing block (the stub, or
        # the last work block jumping back) still binds.
        return None
    branching = any(len(_branch_targets(graph, identity)) == 2
                    for identity in region)
    structural = _explicit_jump_back(state, region) \
        or _guard_continue_arm(state, region) \
        or _skips_earliest_work(state, child_body, region) \
        or (bool(region & (state.bodies - child_body))
            and (remaining or exit_tail))
    # A nested loop in the clause whose jump back skips the
    # remaining work (or exit tail) the inner ``break`` reaches
    # is structural the same way, in a wrapper or before a
    # sequential sibling alike: the earliest-work witness alone
    # misses both, the wrapper cleanup copy merging the jump
    # into a work block and the sibling's setup sitting between
    # the clause and that work.
    genuine = remaining or (exit_tail and branching) or structural
    if jumps_back and genuine:
        if structural:
            state.genuine_blocks.update(region)
        return set()  # genuine else continue: bind nothing
    return region


def _explicit_jump_back(state: _ChildState, region: Set[int]) -> bool:
    """A jump back in the region on its own later line.

    Work before an explicit ``continue`` (or a bare one on the
    layouts that mark it) carries that evidence in the jumping
    block itself, where a clause merely closing the iteration
    jumps on the work's line and a cleanup copy carries only
    the cleanup markers. It needs no remaining-work witness:
    with no ``break`` in the child the work after the clause
    is dead and may be optimised away entirely, so the break
    flow reaches nothing, yet the jump is still the outer
    ``continue`` -- as it is for a nested loop in the clause,
    whose own fallthrough landing is that jump.
    """
    graph = state.graph
    return any(identity in graph.explicit_jump_blocks
               and graph.blocks[identity].successors
               == (state.header,)
               for identity in region)


def _guard_continue_arm(state: _ChildState, region: Set[int]) -> bool:
    """A guard in the region whose arm jumps back before its work.

    ``else: if q(): continue`` then ``work()``: the guard branches
    to a stub chain jumping to this header, sitting before the
    work its other branch reaches, and that work flows on to a
    merge the inner ``break`` (or a handler exit, or remaining
    outer work) also reaches -- code after the clause the jump
    skips, a tail ``continue`` merged with the ``break`` landing
    included, however the clause is wrapped. A branching clause
    merely closing the iteration is the same guard and stub
    before its work on some layouts (``if q(): work()`` last in
    the clause, the work jumping straight back), but there the
    work flows nowhere past itself; the inverted spelling
    branches to a merge stub after the work, a guard with no
    work after it branches to two stubs, and a cleanup copy arm
    whose other branch is only the merge -- each keeps the
    closing reading.
    """
    graph = state.graph
    for identity in region:
        targets = _branch_targets(graph, identity)
        if len(targets) != 2:
            continue
        for stub, other in ((targets[0], targets[1]),
                            (targets[1], targets[0])):
            if other in state.stubs \
                    or graph.blocks[other].successors == (state.header,) \
                    or (len(graph.blocks[other].offsets) <= 2
                        and len(_branch_targets(graph, other)) != 2):
                continue  # the other arm is no work flowing past itself
            chain = stub
            seen: Set[int] = set()
            while chain not in seen \
                    and graph.blocks[chain].successors != (state.header,):
                seen.add(chain)
                successors = graph.blocks[chain].successors
                if len(successors) != 1 or len(
                        graph.blocks[chain].offsets) > 2:
                    break
                chain = successors[0]
            seen.add(chain)
            if graph.blocks[chain].successors != (state.header,) \
                    or len(graph.blocks[chain].offsets) > 2 \
                    or graph.blocks[chain].start_offset \
                    >= graph.blocks[other].start_offset \
                    or any(predecessor not in seen | {identity}
                           and not (predecessor in region
                                    and len(_branch_targets(
                                        graph, predecessor)) == 2)
                           for block in seen
                           for predecessor
                           in graph.blocks[block].predecessors):
                # A compound guard chain shares the stub; a merge
                # stub also has the clause work flowing into it.
                continue
            # The work arm flows to a merge with a predecessor
            # outside the clause: code after the clause (the
            # ``break`` landing, remaining work, a tail) that
            # the guard jump skips, where work last in a closing
            # clause flows only back to this header.
            flow: Set[int] = set()
            work = [other]
            while work:
                block = work.pop()
                if block in flow or block == state.header:
                    continue
                flow.add(block)
                if any(predecessor not in region
                       for predecessor in graph.blocks[block].predecessors):
                    return True
                if block != other and block in state.stubs \
                        and graph.blocks[block].successors == (state.header,) \
                        and [edge.target_block
                             for edge in graph.outgoing_edges(other)
                             if edge.kind in (EdgeKind.NORMAL,
                                              EdgeKind.CONDITIONAL,
                                              EdgeKind.BACK)] == [block]:
                    # The work arm flows straight to its merge
                    # stub, where a closing clause's guard
                    # branches to that stub itself, after the work.
                    return True
                work.extend(
                    edge.target_block
                    for edge in graph.outgoing_edges(block)
                    if edge.target_block is not None
                    and edge.kind in (EdgeKind.NORMAL,
                                      EdgeKind.CONDITIONAL,
                                      EdgeKind.BACK))
    return False


def _skips_earliest_work(state: _ChildState, child_body: Set[int],
                         region: Set[int]) -> bool:
    """Whether the region's jump back skips the next work block.

    The earliest work block after the region, in this body or
    dead after a bare ``continue`` the compiler kept as a jump
    back to the header, that no region block leads into: the
    remaining work a nested loop in the clause, or a clause
    with no ``break`` witness, jumps over. Only the earliest
    such block counts -- where it flows from the region (the
    next sequential loop, a handler, the work a branching
    clause falls through to) the clause is closing flow, and
    later work belongs to that flow, not to this jump.
    """
    graph = state.graph
    if not any(identity in graph.jump_stub_blocks
               or identity in graph.threaded_tail_blocks
               or identity in graph.explicit_jump_blocks
               for identity in region
               if graph.blocks[identity].successors
               == (state.header,)):
        # A work/cleanup block closing the iteration is not a
        # ``continue`` stub; the handler work after it in offset
        # order is not work its jump skips.
        return False
    after = max(graph.blocks[identity].start_offset
                for identity in region)
    # A nested loop in the clause before its ``continue`` also
    # skips a terminal tail after the clause (``return``/``raise``
    # or the work a tail ``break`` threads to): that tail sits
    # outside this body with no successors, where a branching
    # clause's merge stub before the same tail is closing flow,
    # so the exit candidate counts only with that nested body
    # in the region.
    nested = bool(region & (state.bodies - child_body))
    candidates = [block for block in graph.blocks
                  if block.start_offset > after
                  and block.identity not in region | child_body
                  and block.identity != state.header
                  and block.identity not in state.stubs
                  and (block.identity in state.body
                       or block.successors == (state.header,)
                       or (nested and not block.successors))
                  and not (block.identity in graph.guard_only_blocks
                           and block.identity
                           not in graph.work_branch_blocks)
                  and (len(block.offsets) > 2
                       or len(_branch_targets(graph,
                                              block.identity)) == 2)]
    if not candidates:
        return False
    earliest = min(candidates, key=lambda block: block.start_offset)
    if set(earliest.predecessors) & region:
        return False
    # The skipped work is reached by the child's ``break``
    # (through its pop stub) or is dead code after the jump;
    # handler work after a wrapper is neither.
    normal = {predecessor for predecessor in earliest.predecessors
              if any(edge.target_block == earliest.identity
                     and edge.kind in (EdgeKind.NORMAL,
                                       EdgeKind.CONDITIONAL,
                                       EdgeKind.BACK)
                     for edge in graph.outgoing_edges(predecessor))}
    return not earliest.predecessors or any(
        predecessor in child_body
        or predecessor in graph.pop_stub_blocks
        for predecessor in normal)


def _bind_fallthrough(state: _ChildState, child_body: Set[int],
                      shape: Optional[_LoopShape],
                      edge: BlockEdge) -> bool:
    """Bind a child's fallthrough clause; whether the edge is handled.

    The closing region binds whole unless it is a genuine
    ``else`` ``continue`` (the empty region) or a block an
    earlier structural witness already named genuine.
    """
    target = edge.target_block
    if shape is None or target != shape.fallthrough_block \
            or edge.source_block is None or target is None:
        return False
    region = _closing_region(state, child_body, edge.source_block,
                             target, shape)
    if region:
        state.child_blocks.update(region - state.genuine_blocks)
        if target not in state.genuine_blocks:
            state.exit_landings.add(target)
    return region is not None


def _child_exit_blocks(
        graph: ControlFlowGraph, header: int, body: Set[int],
        children: Dict[int, Tuple[Set[int], Optional[_LoopShape]]],
        dominators: Dict[int, Set[int]]
) -> Set[int]:
    """Child loop bodies and exit landings inside ``body``.

    A child loop's break/fallthrough flow closing this iteration
    binds the child, however guard-like its witness reads here. A
    rotated child's initial condition sits in this body, outside the
    child's: its fallthrough stub to this header is child exit flow
    too, named by the condition chain branching to the child
    header/body and to that stub on the condition's line, where a
    continue/break stub jumps on its own later line. An ``else``
    clause continuing this loop is the exception: its block jumps
    back on the ``continue`` line, explicit-jump evidence a
    fallthrough arm holding remaining work and the closing jump
    does not carry. That evidence counts only where the jump
    skips remaining outer code: an ``else`` clause closing the
    iteration with nothing after the child loop -- branching
    clause, ``finally`` branch and guard in the clause included
    -- binds the child whole, cleanup copy included, rather
    than inventing that ``continue``.
    """
    state = _ChildState(graph, header, body, dominators)
    # Every child body is known up front: a clause holding a
    # nested loop is named by that loop's body sitting in the
    # clause region, before the nested child itself is processed.
    state.bodies.update(
        block for other, (child_body, _shape) in children.items()
        if other != header and other in body and child_body <= body
        for block in child_body)
    for other, (child_body, shape) in children.items():
        if other == header or other not in body \
                or not child_body <= body:
            continue
        state.child_blocks.update(child_body)
        state.bodies.update(child_body)
        for identity in sorted(child_body):
            for edge in graph.outgoing_edges(identity):
                target = edge.target_block
                if target is None or target in child_body \
                        or edge.kind in (EdgeKind.EXCEPTION,
                                         EdgeKind.CLEANUP):
                    continue
                if _bind_fallthrough(state, child_body, shape, edge):
                    continue
                if target in state.genuine_blocks \
                        or _is_else_continue(state, other, shape, edge):
                    continue
                # A bare continue after a child loop is the stub
                # its break stub lands on, jumping to this header
                # on the continue's own later line; after a
                # finally wrapper it merges into the cleanup
                # block instead, carrying explicit-jump evidence.
                # The same landing closing the iteration jumps
                # on a loop/cleanup line, and flowing to
                # remaining work lands on that work; an else
                # clause's continue stub/cleanup copy is reached
                # from the child header, not a break stub.
                if (target in graph.explicit_jump_blocks
                        or target in graph.later_line_jump_stub_blocks) \
                        and graph.blocks[target].successors == (header,) \
                        and (edge.source_block in graph.jump_stub_blocks
                             or edge.source_block in graph.pop_stub_blocks):
                    state.genuine_blocks.add(target)
                    continue
                state.child_blocks.add(target)
                state.exit_landings.add(target)
    changed = True
    while changed:
        changed = False
        for identity in body:
            if identity in state.child_blocks:
                changed = _extend_exit_chain(state, identity) or changed
            changed = _guard_before_child(state, identity) or changed
    return state.child_blocks


def _is_else_continue(state: _ChildState, other: int,
                      shape: Optional[_LoopShape],
                      edge: BlockEdge) -> bool:
    """An else clause continuing the outer loop, not child exit flow.

    The stub is reached from the child header or its duplicated
    condition (branching back to the child header), and jumps on
    the continue line, where a fallthrough stub jumps on the
    condition's line and a break stub is reached from a body guard.
    A cleanup copy of the ``continue`` (``else: try: continue``
    ``finally: clean()``) carries the try/exit statement markers
    instead of a later jump line, and is the same evidence: an
    ``else`` clause merely holding cleanup work jumps to the
    remaining outer work, or closes on the loop line with no
    exit marker inside it. Work before that copy on the ``try``
    line itself (``work()`` then ``try: continue``) leaves only
    one marker line, so no marker evidence survives; the clause
    is then named structurally, by the inner ``break`` reaching
    remaining outer work the else jump back skips, where an
    ``else`` clause merely closing the iteration has no such
    work after it and its break lands on the header or the
    closing stub.
    """
    graph, target, source = state.graph, edge.target_block, edge.source_block
    if shape is None or target is None or source is None \
            or graph.blocks[target].successors != (state.header,):
        return False
    if not (source == other or other in _branch_targets(graph, source)
            or source in shape.duplicated_blocks + shape.condition_blocks):
        return False
    explicit = (target in graph.explicit_jump_blocks
                or target in graph.cleanup_jump_blocks) \
        and target not in graph.jump_stub_blocks
    threaded = target in graph.threaded_tail_blocks \
        and target in graph.jump_stub_blocks
    return explicit or threaded or (
        target not in graph.jump_stub_blocks
        and _else_skips_remaining_work(state, source, target))


def _is_remaining_work(state: _ChildState, identity: int,
                       after_offset: int) -> bool:
    """Whether ``identity`` is work after ``after_offset`` in this body.

    Outside every child body, not a stub, and not a pure guard or
    condition block: the work a ``continue`` jump back skips.
    """
    graph = state.graph
    if identity not in state.body - state.bodies \
            or identity in state.stubs:
        return False
    if graph.blocks[identity].start_offset <= after_offset:
        return False
    if identity in graph.guard_only_blocks \
            and identity not in graph.work_branch_blocks:
        return False
    return len(graph.blocks[identity].offsets) > 2 \
        or len(_branch_targets(graph, identity)) == 2


def _else_skips_remaining_work(state: _ChildState, source: int,
                               target: int) -> bool:
    """Whether the inner body reaches work the else jump back skips.

    Flow from the header's other branch (the inner body) that
    reaches a work block in this body, outside every child body
    and after the else block, without passing the else block or
    this header: that work is what a ``break`` lands on and the
    else clause's jump back to the header skips, so the jump is
    a ``continue`` however it is spelled.
    """
    graph = state.graph
    seen: Set[int] = set()
    work = [other for other in _branch_targets(graph, source)
            if other != target]
    while work:
        identity = work.pop()
        if identity in seen or identity in (target, state.header):
            continue
        seen.add(identity)
        if _is_remaining_work(state, identity,
                              graph.blocks[target].start_offset):
            return True
        work.extend(edge.target_block
                    for edge in graph.outgoing_edges(identity)
                    if edge.target_block is not None
                    and edge.kind in (EdgeKind.NORMAL,
                                      EdgeKind.CONDITIONAL,
                                      EdgeKind.BACK))
    return False


def _guard_continue_stub(state: _ChildState, identity: int,
                         successor: int) -> bool:
    """Whether ``successor`` is a guard's bare ``continue`` stub.

    The guard branches to the stub and to remaining work outside
    every child body, the stub sitting before that work in
    offset order: a one-line guard (``if q(): continue``) whose
    stub jumps on the guard's own line, so the later-line signal
    a multiline guard's stub carries is absent, yet the arm
    before the remaining work is the ``continue`` arm. A
    body-end stub beside a child arm sits after that arm's work
    and its other branch leads into the child body, and a
    rotated child's fallthrough stub branches from the child
    header to the child body, so neither is this stub.
    """
    graph = state.graph
    if successor not in graph.jump_stub_blocks \
            or graph.blocks[successor].successors != (state.header,):
        return False
    targets = _branch_targets(graph, identity)
    return successor in targets and any(
        other != successor and other in state.body - state.bodies
        and other != state.header
        and graph.blocks[successor].start_offset
        < graph.blocks[other].start_offset
        and _reaches_remaining_work(state, other, successor)
        for other in targets)


def _reaches_remaining_work(state: _ChildState, start: int,
                            stub: int) -> bool:
    """Whether flow from ``start`` reaches work the stub jump skips.

    A work block in this body, outside every child body and
    after the stub, reached without passing the stub or this
    header. The guard after a child reaches the remaining work
    directly; a continue guard before a child reaches it through
    the child it skips, where an ``if`` arm holding that child
    last reaches only the closing stub, and a condition chain
    reaches only its own fallthrough stubs.
    """
    graph = state.graph
    seen: Set[int] = set()
    work = [start]
    while work:
        identity = work.pop()
        if identity in seen or identity in (stub, state.header):
            continue
        seen.add(identity)
        if _is_remaining_work(state, identity,
                              graph.blocks[stub].start_offset):
            return True
        work.extend(edge.target_block
                    for edge in graph.outgoing_edges(identity)
                    if edge.target_block is not None
                    and edge.kind in (EdgeKind.NORMAL,
                                      EdgeKind.CONDITIONAL,
                                      EdgeKind.BACK))
    return False


def _clause_continue_stub(state: _ChildState, successor: int) -> bool:
    """Whether ``successor`` is a clause ``continue`` stub, not a merge.

    A jump stub to this header reached only through stubs (a
    nested loop's ``END_FOR`` cleanup and its ``break`` pop stub,
    say) that skips the earliest work after it: the clause jump
    back over remaining outer work. A merge stub the clause work
    itself flows into has that work among its predecessors and
    is closing flow, as is a stub with no work after it to skip.
    """
    graph = state.graph
    if successor not in graph.jump_stub_blocks \
            or graph.blocks[successor].successors != (state.header,) \
            or len(graph.blocks[successor].predecessors) < 2:
        # A lone stub after a ``break`` pop is that break's
        # landing before the clause, not the clause jump.
        return False
    if any(predecessor not in state.stubs
           and len(graph.blocks[predecessor].offsets) > 2
           for predecessor in graph.blocks[successor].predecessors):
        return False
    return _skips_earliest_work(state, state.bodies, {successor})


def _extend_exit_chain(state: _ChildState, identity: int) -> bool:
    """Follow one exit landing chain step; whether anything was added.

    An inner loop last in a wrapper exits through cleanup/pop stubs
    to the closing stub, or to the wrapper's else/cleanup work
    block whose jump closes the iteration, each binding the child,
    where a genuine continue stub after remaining work jumps on its
    own later line and its predecessor is work outside the child.
    That predecessor may be the guard after the child itself: the
    child's fallthrough landing is that guard, and its work arm
    (``work(); continue``) or cleanup copy (``try: continue``
    ``finally: clean()``) carries explicit-jump evidence a closing
    work block does not, so the chain stops at the guard and the
    arm keeps its outer ownership. A bare arm spelled on the
    guard's line (``if q(): continue``) carries no such line
    evidence, but its stub sits before the remaining work the
    guard's other branch reaches, where a body-end stub sits
    after the arm it closes, so the chain stops there too. The
    same holds for a clause ``continue`` stub a nested loop in
    the clause falls through to (its ``END_FOR`` cleanup split
    it from any guard on some layouts, so no line evidence
    survives): reached only through stubs, it sits before the
    remaining work the inner ``break`` reaches and its jump
    skips, where a merge stub the clause work also flows into
    sits after that work and binds as closing flow.
    """
    graph, header = state.graph, state.header
    explicit = set(graph.later_line_jump_stub_blocks) \
        | set(graph.threaded_tail_blocks) \
        | set(graph.explicit_jump_blocks) \
        | set(graph.cleanup_jump_blocks)
    changed = False
    for successor in graph.blocks[identity].successors:
        if successor not in state.body - state.child_blocks - {header} \
                or successor in state.genuine_blocks \
                or successor in explicit \
                or _guard_continue_stub(state, identity, successor) \
                or _clause_continue_stub(state, successor):
            continue
        closes = graph.blocks[successor].successors == (header,)
        stub_chain = successor in state.stubs and (
            identity in state.stubs or closes)
        work_close = closes and not _branch_targets(graph, successor) \
            and (identity in state.stubs
                 or identity in state.exit_landings)
        # A break through cleanup lands on a chain of
        # single-successor blocks (the copy, its work, the
        # closing stub) before the header; follow it from the
        # exit landing, where a branch (a following guard or
        # loop) stops the chain and keeps its own ownership.
        landing_chain = identity in state.exit_landings \
            and not _branch_targets(graph, successor) \
            and len(graph.blocks[successor].successors) == 1
        if stub_chain or work_close or landing_chain:
            state.child_blocks.add(successor)
            state.exit_landings.add(successor)
            changed = True
    return changed


def _guard_after_child_stub(state: _ChildState, identity: int,
                            target: int, targets: List[int]) -> bool:
    """Whether ``target`` is a continue stub of a guard after a child.

    The guard's other branch is remaining work, not a setup
    chain into a child: a guard before a child and an ``if`` arm
    holding a child both branch through setup blocks into the
    child body, and their body-end stub binds there, where the
    guard after a child branches to the work its ``continue``
    skips and that work leads only back to this header.
    """
    if not _guard_continue_stub(state, identity, target):
        return False
    # The setup chain must lead into a child body itself: work
    # flowing only to a bound exit landing (the merge stub a
    # ``break`` and a tail ``continue`` share) is remaining work
    # the guard's ``continue`` skips, not setup into the child,
    # however that landing was bound.
    return any(other != target and other not in state.bodies
               and not _setup_chain(state.graph, other,
                                    state.bodies, state.body)
               for other in targets)


def _guard_before_child(state: _ChildState, identity: int) -> bool:
    """Bind a guard/condition before a child and its body-end stub.

    An ``if`` arm, or a sequential inner condition merged with the
    previous child's cleanup, branches to the child through its
    setup chain and to a body-end stub beside it on the guard's
    line: that stub closes the iteration when the arm is not taken,
    it is not a continue, whose stub jumps on the continue's later
    line. The one-line continue guard after a child is the
    exception: its other branch is remaining work rather than a
    setup chain into a child, so its stub is not bound here.
    """
    graph, header = state.graph, state.header
    targets = _branch_targets(graph, identity)
    if identity in state.genuine_blocks or len(targets) != 2:
        return False  # a clause guard a structural witness named
    arms = [target for target in targets
            if target in graph.jump_stub_blocks
            and target not in state.genuine_blocks
            and target not in graph.later_line_jump_stub_blocks
            and target not in graph.threaded_tail_blocks
            and graph.blocks[target].successors == (header,)
            and not _guard_after_child_stub(state, identity, target,
                                           targets)]
    if not arms or (identity in state.child_blocks
                    and all(arm in state.child_blocks for arm in arms)):
        return False
    chains = []
    for target in targets:
        if target in arms:
            continue
        chain = _setup_chain(graph, target, state.child_blocks, state.body)
        if chain is None:
            return False
        chains.append(chain)
    if not chains:
        return False
    bound = set(arms)
    for chain in chains:
        bound.update(chain)
    if identity != state.header:
        bound.add(identity)
    if bound <= state.child_blocks:
        return False  # already bound; the header itself never is
    if identity != state.header:
        # The guard may be merged into the header itself (a
        # ``while True`` head plus its first ``if`` on 3.14/3.15,
        # the inner loop last in the arm): the body-end stub
        # beside the arm is closing flow, not a continue, whose
        # stub jumps on a later line and is not an arm here. The
        # header itself is not child code; its arm stub and the
        # setup chain to the child are.
        state.child_blocks.add(identity)
    state.child_blocks.update(arms)
    for chain in chains:
        state.child_blocks.update(chain)
    return True


def _setup_chain(graph: ControlFlowGraph, target: int,
                 child_blocks: Set[int], body: Set[int]
                 ) -> Optional[Set[int]]:
    """Setup blocks from ``target`` leading only to a child loop."""
    chain: Set[int] = set()
    identity = target
    while identity not in child_blocks:
        if identity not in body or identity in chain \
                or _branch_targets(graph, identity):
            return None
        # A try/with setup block also successors its handler by
        # exception/cleanup transfer; the setup chain follows
        # normal flow alone to the child.
        normal = [edge.target_block
                  for edge in graph.outgoing_edges(identity)
                  if edge.target_block is not None
                  and edge.kind is EdgeKind.NORMAL
                  and edge.polarity is None]
        if len(normal) != 1:
            return None
        chain.add(identity)
        identity = normal[0]
    return chain
