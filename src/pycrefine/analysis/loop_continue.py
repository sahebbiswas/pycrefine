"""Explicit-continue recognition for loop recovery (#460), shadow only.

A ``continue`` is recognised by its guard witness: the guard's other
branch reaches remaining body work by normal flow, and the guard arm
itself reaches the jumping block by normal flow. Work written before
the ``continue`` in its arm merges into the jumping block; the CFG's
explicit-jump line signal (the jump starts on a later line than the
work) separates that arm from an ``if``/``else`` branch-end arm, whose
body-end jump sits on the work's line and whose CFG is otherwise the
same. The cleanup copies of
a terminal return arm fail the second half, however many ``with`` layers
deep and whatever work the guard's else arm holds, because they jump
back only on the suppressed-exception path; they read as body-end flow.
See ``regions.py`` for the recovery contract and its known limits.
"""
from dataclasses import dataclass
from typing import AbstractSet, Dict, List, Optional, Set, Tuple

from .cfg import BlockEdge, ControlFlowGraph
from .evidence import EdgeKind
from .loop_shape import _LoopShape, _branch_targets, _reachable_from


@dataclass(frozen=True)
class _LoopContext:  # pylint: disable=too-many-instance-attributes
    """One loop's graph, header, body, shape and classification sets."""

    graph: ControlFlowGraph
    header: int
    body: Set[int]
    shape: Optional[_LoopShape]
    dominators: Dict[int, Set[int]]
    copy_blocks: AbstractSet[int] = frozenset()
    handler_entries: AbstractSet[int] = frozenset()
    # Cleanup-copy entries, shared across every loop of one
    # recovery: they are a function of the graph alone, and
    # recomputing them per back-edge made sequential child
    # loops quadratic in their count.
    copy_entries: Optional[Set[int]] = None


@dataclass
class _EntryFrame:
    """One _entry_guarded walk frame: block, incoming edges, progress."""

    identity: int
    edges: List[BlockEdge]
    index: int = 0
    guarded: bool = False


@dataclass
class _ThroughFrame:
    """One _through_entry walk frame: block, incoming edges, progress."""

    identity: int
    edges: List[BlockEdge]
    index: int = 0


def _incoming(graph: ControlFlowGraph, identity: int,
              kinds: Tuple[EdgeKind, ...]) -> List[BlockEdge]:
    return [edge for edge in graph.incoming_edges(identity)
            if edge.kind in kinds]


def _entry_guarded(graph: ControlFlowGraph, entries: Set[int], identity: int,
                   visiting: Set[int]) -> Tuple[bool, bool]:
    """All paths into a copy entry come from a guard (through stubs and
    earlier cleanup copies, for a continue through two layers).

    Iterative: a sequential body can chain copy entries and stubs
    through hundreds of earlier loops, past the recursion limit.
    A finished frame reports ``(ok, guarded)`` to its parent, and
    a failure unwinds the whole walk at once, as the recursive
    form did.
    """
    stack: List[_EntryFrame] = []
    result: Optional[Tuple[bool, bool]] = None
    current: Optional[int] = identity
    while True:
        if current is not None:
            if current in visiting:
                return False, False
            edges = _incoming(graph, current,
                              (EdgeKind.NORMAL, EdgeKind.CONDITIONAL))
            if not edges:
                return False, False
            visiting.add(current)
            stack.append(_EntryFrame(current, edges))
            current = None
            continue
        frame = stack[-1]
        if result is not None:
            ok, guarded_there = result
            result = None
            if not ok:
                return False, False
            frame.guarded = frame.guarded or guarded_there
        if frame.index >= len(frame.edges):
            visiting.discard(frame.identity)
            result = (True, frame.guarded)
            stack.pop()
            if not stack:
                return result
            current = None
            continue
        edge = frame.edges[frame.index]
        frame.index += 1
        if edge.polarity is not None:
            frame.guarded = True
            continue
        source = edge.source_block
        if source is None:
            return False, False
        stub = len(graph.blocks[source].offsets) <= 2 \
            and graph.blocks[source].successors == (frame.identity,)
        if not stub and source not in entries:
            return False, False
        # A stub's own incoming is checked the same way; an earlier
        # copy must itself be guard-entered.
        current = source


@dataclass
class _ThroughWalk:
    """State of one _through_entry predecessor walk."""

    graph: ControlFlowGraph
    entries: Set[int]
    visiting: Set[int]
    memo: Dict[int, bool]
    stack: List[_ThroughFrame]


def _enter_through_block(walk: _ThroughWalk,
                         current: int) -> Optional[bool]:
    """Begin evaluating ``current``; its result, or ``None`` to walk.

    A memoised block, a guard-entered copy entry and a block
    already being evaluated (a cycle avoiding an entry) are
    decided at once; anything else pushes a predecessor frame.
    An entry that is not guard-entered is a later cleanup layer
    entered from an earlier copy's descendant blocks, so the
    walk continues back to the entry the guard branches to.
    Exception/cleanup transfers count as predecessors: a try
    inside the finally copy reaches its handler by transfer, and
    that handler is copy code when the protected block is.
    """
    if current in walk.memo:
        return walk.memo[current]
    if current in walk.entries:
        ok, guarded = _entry_guarded(walk.graph, walk.entries,
                                     current, set())
        if ok and guarded:
            walk.memo[current] = True
            return True
    if current in walk.visiting:
        return False
    edges = _incoming(walk.graph, current,
                      (EdgeKind.NORMAL, EdgeKind.CONDITIONAL,
                       EdgeKind.EXCEPTION, EdgeKind.CLEANUP))
    walk.visiting.add(current)
    walk.stack.append(_ThroughFrame(current, edges))
    return None


def _through_entry(graph: ControlFlowGraph, entries: Set[int], identity: int,
                   visiting: Set[int],
                   memo: Optional[Dict[int, bool]] = None) -> bool:
    """Every path into ``identity`` passes a guard-entered copy entry.

    Each block's predecessor subgraph is evaluated once and memoised:
    a cleanup copy holding sequential conditionals merges and
    re-branches, so walking every path back through it is exponential
    in the number of conditionals. A cycle that avoids a
    guard-entered entry fails, as it did unmemoised: a block whose
    evaluation reaches a block already being evaluated has a path
    that loops without passing an entry, and that failure is the
    block's own result, so memoising it is sound. Iterative, with
    the visiting set mutated rather than copied per predecessor:
    sequential loops chain predecessors through every earlier
    loop, so recursion (and copying the visiting set at each
    step) made recovery fail or crawl on long bodies. Evaluation
    order and short-circuiting match the recursive form, so the
    memoised results are the same.
    """
    if memo is None:
        memo = {}
    walk = _ThroughWalk(graph, entries, visiting, memo, [])
    stack = walk.stack
    result: Optional[bool] = None
    current: Optional[int] = identity
    while True:
        if current is not None:
            result = _enter_through_block(walk, current)
            current = None
            if result is not None and not stack:
                return result
            continue
        frame = stack[-1]
        if result is not None and not result:
            # A predecessor failed: this block fails without
            # evaluating its remaining predecessors.
            memo[frame.identity] = False
            visiting.discard(frame.identity)
            stack.pop()
            if not stack:
                return False
            continue
        result = None
        if frame.index >= len(frame.edges):
            # Every predecessor passed; no predecessors at all
            # fails, as the recursive form's ``bool(edges)`` did.
            outcome = bool(frame.edges)
            memo[frame.identity] = outcome
            visiting.discard(frame.identity)
            stack.pop()
            result = outcome
            if not stack:
                return result
            continue
        edge = frame.edges[frame.index]
        frame.index += 1
        if edge.source_block is None:
            memo[frame.identity] = False
            visiting.discard(frame.identity)
            stack.pop()
            result = False
            if not stack:
                return False
            continue
        # Every predecessor must itself be copy code: a guard
        # branch straight here fails because the guard block is
        # not, while a conditional inside the copy (a conditional
        # finally body, a handler match) branches from copy code
        # and stays copy code.
        current = edge.source_block


def _copy_entries(graph: ControlFlowGraph) -> Set[int]:
    """Cleanup-copy entry blocks: those starting at an interval end."""
    interval_ends = {interval.end for interval in graph.intervals}
    return {block.identity for block in graph.blocks
            if block.start_offset in interval_ends}


def _guarded_cleanup_copy(graph: ControlFlowGraph, source_block: int,
                          entries: Optional[Set[int]] = None) -> bool:
    """Whether ``source_block`` is a cleanup copy a guard branches straight to.

    A ``continue`` through ``finally``/``with`` cleanup jumps back from the
    duplicated cleanup copy, however many layers or blocks that copy spans:
    the copy starts at an interval end, every path into that entry (through
    a ``NOT_TAKEN`` stub where the layout emits one, or through an earlier
    cleanup copy for a second layer) is a guard branch, and every path into
    the jumping block passes such an entry. A branch-end arm carrying body
    code starts inside its interval, and the shared cleanup copy both arms
    flow into is entered from body code, not from a guard.
    """
    if entries is None:
        entries = _copy_entries(graph)
    return _through_entry(graph, entries, source_block, set())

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


def _guard_alternatives(graph: ControlFlowGraph, source: int, body: Set[int],
                        dominators: Dict[int, Set[int]]
                        ) -> List[Tuple[int, int, int]]:
    """(guard, arm, other) for guards whose arm dominates ``source``.

    Innermost guard first. The arm is the branch target that dominates the
    back-edge source (the continue stub itself, a cleanup copy entry, or
    the arm entry of an inline cleanup chain); the other target is where
    flow goes when the continue is not taken.
    """
    alternatives = []
    for guard in body:
        if guard == source or guard not in dominators.get(source, ()):
            continue
        targets = _branch_targets(graph, guard)
        if len(targets) != 2:
            continue
        for arm, other in ((targets[0], targets[1]),
                           (targets[1], targets[0])):
            if arm in dominators.get(source, ()) and other in body:
                alternatives.append((guard, arm, other))
    alternatives.sort(
        key=lambda item: (len(dominators.get(item[0], ())),
                          graph.blocks[item[0]].start_offset),
        reverse=True)
    return alternatives


def _is_work_block(ctx: _LoopContext, identity: int, other: int,
                   arm: Optional[int]) -> bool:
    """Whether ``identity`` is remaining body work, not cleanup/condition."""
    graph = ctx.graph
    shape = ctx.shape
    excluded = set(graph.jump_stub_blocks) | set(graph.pop_stub_blocks) \
        | set(graph.cleanup_blocks)
    if shape is not None:
        excluded |= set(shape.condition_blocks)
        if identity != other:
            # A duplicated condition carrying remaining work merged
            # before it (``h()`` then the condition re-test, one
            # block) is that work: its operand lines step back to
            # the loop line, so it is not guard-only, or it is a
            # work branch. A pure duplicated condition is
            # guard-only with no work branch and stays excluded,
            # so the condition alone is never the witness.
            excluded |= {block for block in shape.duplicated_blocks
                         if block in graph.guard_only_blocks
                         and block not in graph.work_branch_blocks}
            excluded |= set(ctx.copy_blocks)
    dominated = ctx.dominators.get(identity, ())
    if identity in excluded or (arm is not None and arm in dominated) \
            or any(entry in dominated for entry in ctx.handler_entries):
        return False
    return len(graph.blocks[identity].offsets) > 2 \
        or len(_branch_targets(graph, identity)) == 2


def _normally_reaches(ctx: _LoopContext, start: int, target: int,
                      allow_back: bool = False) -> bool:
    """Whether ``target`` is reached from ``start`` by normal flow.

    Exception/cleanup transfers do not count, and the header is not
    passed through: the cleanup copies of a terminal return arm are
    reached only on the suppressed-exception path, so their jump back
    is body-end flow however much work the guard's other branch holds,
    where a genuine ``continue`` through cleanup is reached from its
    guard arm by the flow the continue itself takes.
    """
    seen: Set[int] = set()
    work = [start]
    while work:
        identity = work.pop()
        if identity == target:
            return True
        if identity in seen or identity == ctx.header:
            continue
        seen.add(identity)
        work.extend(edge.target_block
                    for edge in ctx.graph.outgoing_edges(identity)
                    if edge.target_block is not None
                    and (edge.kind in (EdgeKind.NORMAL, EdgeKind.CONDITIONAL)
                         or (allow_back and edge.kind is EdgeKind.BACK)))
    return False


def _normally_reaching(ctx: _LoopContext, target: int) -> Set[int]:
    """Blocks reaching ``target`` by normal flow, header not passed.

    The reverse walk of :func:`_normally_reaches`, computed once
    for every guard alternative of one jumping block: a body of
    sequential guarded ``continue`` arms has an alternative per
    earlier guard, and walking forward from each arm to the stub
    is cubic in their count.
    """
    seen = {target}
    work = [target]
    while work:
        identity = work.pop()
        for edge in ctx.graph.incoming_edges(identity):
            source = edge.source_block
            if source is None or source in seen \
                    or source == ctx.header \
                    or edge.kind not in (EdgeKind.NORMAL,
                                         EdgeKind.CONDITIONAL):
                continue
            seen.add(source)
            work.append(source)
    return seen


def _reaches_header_flow(ctx: _LoopContext, start: int) -> bool:
    """Whether body flow from ``start`` reaches the header again.

    Normal, conditional and back edges inside the body count; leaving
    the body does not. Work in an exiting guard arm (``h(); break``
    as the last statement) flows to the tail, not back to the header,
    where remaining work flows on to the closing jump.
    """
    graph, body, header, shape = ctx.graph, ctx.body, ctx.header, ctx.shape
    seen: Set[int] = set()
    work = [start]
    while work:
        identity = work.pop()
        if identity in seen or identity not in body:
            continue
        seen.add(identity)
        for edge in graph.outgoing_edges(identity):
            if edge.target_block is None \
                    or edge.kind in (EdgeKind.EXCEPTION, EdgeKind.CLEANUP):
                continue
            if edge.target_block == header or (shape is not None and (
                    edge.target_block == shape.body_entry
                    or edge.target_block in shape.condition_blocks)):
                return True
            if edge.target_block in body and edge.target_block not in seen:
                work.append(edge.target_block)
    return False


def _reaches_remaining_work(ctx: _LoopContext, other: int,
                            arm: Optional[int],
                            explicit: bool = False,
                            source: Optional[int] = None) -> bool:
    """Whether the guard's other branch reaches work the continue skips.

    Remaining work is reached by normal flow (not exception/cleanup
    transfer) and flows back to the header: a work block outside the
    continue arm that reaches the closing jump. A guard chain whose
    arm exits as the body's last statement (compound/nested
    ``break``/``return`` with no work after it) reaches only its own
    exit arm and the body-end stub beside it on the inverted layout;
    that exit-only reach is a witness only where the jumping stub is
    explicit -- its jump on a later line than its guard, work before
    it, or a cleanup copy -- which separates a genuine continue
    guard with only an exit guard after it from that body-end stub.
    A terminal arm (``return`` through nested ``with`` layers, as
    the body's last statement) reaches the header only through
    cleanup copies on the suppressed-exception path, so the guard
    stub beside it is body-end flow, not a continue.
    """
    graph, body, header, shape = ctx.graph, ctx.body, ctx.header, ctx.shape
    seen: Set[int] = set()
    work = [other]
    reaches_header = False
    while work:
        identity = work.pop()
        if identity in seen:
            continue
        seen.add(identity)
        for edge in graph.outgoing_edges(identity):
            if edge.target_block is None \
                    or edge.kind in (EdgeKind.EXCEPTION, EdgeKind.CLEANUP):
                continue
            if edge.target_block == header or (shape is not None and (
                    edge.target_block == shape.body_entry
                    or edge.target_block in shape.condition_blocks)):
                reaches_header = True
            elif edge.target_block not in seen:
                work.append(edge.target_block)
    # Remaining work sits after the jumping stub in offset order; work
    # before it (an inner loop's body, reached through that loop's
    # header as a would-be guard) is work already done, not skipped.
    # A guard block holding earlier work merged before its branch is
    # remaining work; a pure guard block is only an exit guard.
    if any((identity not in graph.guard_only_blocks
            or identity in graph.work_branch_blocks)
           and (source is None
                or graph.blocks[identity].start_offset
                > graph.blocks[source].start_offset)
           and _is_work_block(ctx, identity, other, arm)
           and _reaches_header_flow(ctx, identity)
           for identity in seen & body):
        return True  # remaining work flowing on to the closing jump
    if not explicit:
        return False
    fallthrough = shape.fallthrough_block if shape is not None else None
    if any(identity not in body and identity != fallthrough
           for identity in seen):
        return True  # a break merge or other post-loop code
    if not reaches_header:
        return False
    return any(_is_work_block(ctx, identity, other, arm)
               for identity in seen & body)


def _terminal_only(ctx: _LoopContext, other: int) -> bool:
    """Whether a guard arm only returns/raises or jumps back via cleanup."""
    graph, body, header, shape = ctx.graph, ctx.body, ctx.header, ctx.shape
    barriers = ctx.dominators.get(header, set()) - {header}
    reachable = _reachable_from(graph, header, {other}, barriers)
    fallthrough = shape.fallthrough_block if shape is not None else None
    if any(identity not in body and identity != fallthrough
           for identity in reachable):
        return False
    return not any(
        identity in body and identity not in ctx.copy_blocks
        and identity not in graph.jump_stub_blocks
        and identity not in graph.pop_stub_blocks
        and any(edge.is_back and edge.target_block == header
                for edge in graph.outgoing_edges(identity))
        for identity in reachable)


def _conditional_continue(ctx: _LoopContext, source: int) -> bool:
    """Whether a guard branching straight to the header is a continue.

    On the SETUP layout an else-arm ``continue`` is threaded into the
    guard, leaving its jump stub dead between the other arm and the
    remaining work. That dead stub is the evidence separating it from
    a guard whose work arm is the body's last statement, whose
    reachable CFG is the same; without the stub, or with no work after
    it, the branch is body-end flow.
    """
    if source not in ctx.body or (
            ctx.shape is not None and source in ctx.shape.condition_blocks
            + ctx.shape.duplicated_blocks):
        return False
    targets = _branch_targets(ctx.graph, source)
    if len(targets) != 2 or ctx.header not in targets:
        return False
    other = targets[0] if targets[1] == ctx.header else targets[1]
    if other not in ctx.body:
        return False
    for stub in ctx.graph.jump_stub_blocks:
        block = ctx.graph.blocks[stub]
        if block.reachable or block.successors != (ctx.header,) \
                or block.start_offset < ctx.graph.blocks[source].start_offset:
            continue
        seen: Set[int] = set()
        work = [other]
        while work:
            identity = work.pop()
            if identity in seen or identity == ctx.header:
                continue
            seen.add(identity)
            work.extend(
                successor.target_block
                for successor in ctx.graph.outgoing_edges(identity)
                if successor.target_block is not None
                and successor.kind in (EdgeKind.NORMAL,
                                       EdgeKind.CONDITIONAL))
        if any(identity in ctx.body and identity != other
               and ctx.graph.blocks[identity].start_offset
               > block.start_offset
               and _is_work_block(ctx, identity, other, None)
               for identity in seen):
            return True
        # The guard's other branch may itself be terminal (an assert
        # guard branching to the header or its raise arm, threaded
        # on the SETUP layout): the remaining work is then the outer
        # guard's other branch, after the dead stub and not dominated
        # by this guard.
        if any(identity in ctx.body
               and ctx.graph.blocks[identity].start_offset
               > block.start_offset
               and source not in ctx.dominators.get(identity, ())
               and _is_work_block(ctx, identity, other, None)
               and _normally_reaches(ctx, identity, ctx.header,
                                     allow_back=True)
               for identity in ctx.body):
            return True
    return False


def _work_arm_continue(ctx: _LoopContext, source: int,
                       alternatives: List[Tuple[int, int, int]],
                       witness: bool) -> bool:
    """Whether a work-carrying arm's jump back is an explicit continue.

    A work arm needs the witness outright: without remaining work the
    explicit jump is a continue as the body's last statement or a
    branch-end arm, both closing flow here. A cleanup-jump arm also
    needs its arm before the remaining work: the closing work block's
    jump back carries the loop line too, and its guard's other branch
    is the exit arm. The one arm after its guard's other branch that
    is still a continue is an inner loop's ``else`` clause holding
    the cleanup copy (``else: try: continue finally: clean()``):
    the guard is the inner header, its other branch is the inner
    body flowing back to a block branching to the arm again, and
    the witness is the outer work the continue skips, where a
    branch-end arm's other branch flows to the merge and no block
    it reaches branches back to the arm.
    """
    if source in ctx.graph.explicit_jump_blocks:
        return witness
    return any(
        (ctx.graph.blocks[arm].start_offset
         < ctx.graph.blocks[other].start_offset
         and _reaches_remaining_work(ctx, other, arm, explicit=True))
        or (witness and guard != ctx.header
            and _else_clause_arm(ctx, guard, arm, other))
        for guard, arm, other in alternatives)


def _else_clause_arm(ctx: _LoopContext, guard: int, arm: int,
                     other: int) -> bool:
    """Whether ``arm`` is an inner loop's ``else`` clause.

    The guard is the inner header (a ``for`` header, or a rotated
    ``while`` condition) branching to the ``else`` arm and the inner
    body; that body flows back to a block branching to the arm
    again -- the header itself, or the duplicated condition
    branching to the ``else`` clause and, directly or through its
    jump stub, back to the body entry. A branch-end arm's other
    branch flows to the merge, and no block it reaches branches
    back to the arm and the body entry.
    """
    seen: Set[int] = set()
    work = [other]
    while work:
        identity = work.pop()
        if identity in seen or identity == ctx.header:
            continue
        seen.add(identity)
        targets = _branch_targets(ctx.graph, identity)
        if arm in targets and (identity == guard or any(
                _normally_reaches(ctx, target, other, allow_back=True)
                for target in targets if target != arm)):
            return True
        work.extend(edge.target_block
                    for edge in ctx.graph.outgoing_edges(identity)
                    if edge.target_block is not None
                    and edge.kind in (EdgeKind.NORMAL,
                                      EdgeKind.CONDITIONAL,
                                      EdgeKind.BACK))
    return False


def _is_continue(ctx: _LoopContext, edge: BlockEdge,
                 closing: Optional[BlockEdge]) -> bool:
    """Whether a back-edge is an explicit continue rather than body-end flow.

    An explicit ``continue`` under a guard jumps back from a bare jump
    stub, from the duplicated ``finally``/``with`` cleanup copy the guard
    branches straight to, or from an inline cleanup chain at the end of
    the guard arm (``with`` layers inside the arm, then ``continue``);
    in each case the guard's other branch reaches remaining body work
    the continue skips. Body-end flow has no such remaining work: the
    guard stub beside a terminal return arm, and the cleanup copies of
    that arm jumping back however many layers deep, are closing flow.
    Branch-end arm blocks carrying body code (an assignment arm, a call
    arm) are not continue stubs. A conditional back-edge is a guard the
    compiler lowered straight to the header; it is a continue only where
    the dead jump stub the threading left behind names an else-arm
    ``continue`` with remaining work after it (the SETUP layout).
    """
    graph, body, header, shape = ctx.graph, ctx.body, ctx.header, ctx.shape
    source = edge.source_block
    if source is not None and edge.kind is EdgeKind.CONDITIONAL:
        return _conditional_continue(ctx, source)
    if source is None or edge.kind is not EdgeKind.BACK or (
            shape is not None and source in shape.duplicated_blocks
            + shape.duplicated_stubs):
        return False  # not a back-edge, or the duplicated condition's
        # closing jump

    copy = _guarded_cleanup_copy(graph, source, ctx.copy_entries)
    cleanup_chain = source in ctx.copy_blocks
    stub = source in graph.jump_stub_blocks \
        or len(graph.blocks[source].offsets) <= 2
    # Work before an explicit continue: the jumping block carries the
    # arm work, and only the explicit-jump line signal separates it
    # from a branch-end arm. A cleanup copy jumping back is not this:
    # its jump line is the cleanup's, and the guard-witness rules for
    # copies below already name a genuine continue through cleanup.
    # The copy-descendant label alone does not demote the arm: a
    # guard after a child loop's wrapper sits downstream of the
    # wrapper's cleanup entry, so its work/cleanup arm is a copy
    # descendant by offset flow, yet the arm is the guard's own
    # statement and its explicit jump is the continue evidence.
    work_arm = (source in graph.explicit_jump_blocks
                or source in graph.cleanup_jump_blocks) \
        and not copy
    # The guard arm must reach the jumping block by normal flow: a
    # terminal arm's cleanup copies jump back only on the
    # suppressed-exception path, and the work on the guard's other
    # branch (an else arm) is not work a continue skips.
    reaching = _normally_reaching(ctx, source)
    alternatives = [alternative for alternative in
                    _guard_alternatives(graph, source, body, ctx.dominators)
                    if alternative[1] in reaching]
    # An inner ``else`` arm jumping straight back while the inner
    # break reaches remaining work is a continue however the arm
    # is spelled: work before a one-line cleanup copy
    # (``work()`` then ``try: continue``) leaves a single marker
    # line, so neither line signal names it, but an else clause
    # merely closing the iteration falls through to that work
    # instead of jumping over it.
    if not work_arm and not copy and alternatives and any(
            arm == source
            and source not in graph.jump_stub_blocks
            and _reaches_remaining_work(ctx, other, arm, False, source)
            and guard != header
            and _else_clause_arm(ctx, guard, arm, other)
            for guard, arm, other in alternatives):
        work_arm = True
    if not (copy or cleanup_chain or stub or work_arm) or (
            (source in graph.pop_stub_blocks
             or source in graph.cleanup_blocks) and not copy):
        return False  # not a continue stub, or an inner loop's
        # break/fallthrough stub jumping to this header; a continue does
        # not pop the iterator it resumes
    if not alternatives or (not (copy or stub or work_arm) and any(
            arm == source for _guard, arm, _other in alternatives)):
        return False  # no guard witness, or a branch-end arm block
        # carrying body code (a conditional finally arm merging back
        # to the header), not an inline cleanup chain at the end of
        # the arm
    # An explicit stub -- jump on a later line than its guard, work
    # before the jump, or a cleanup copy -- may witness on exit-only
    # reach (only an exit guard after it); a plain stub beside an
    # exiting guard chain may not, however the chain is spelled.
    explicit = work_arm or copy or cleanup_chain \
        or source in graph.later_line_jump_stub_blocks \
        or (stub and source in graph.threaded_tail_blocks)
    # An else-arm continue threaded straight to the outer header
    # jumps on the continue line, at least two lines past the inner
    # loop header guarding it: a threaded-tail stub, where the
    # inner fallthrough stub jumps on the loop line. Its remaining
    # work may be only the duplicated condition and exit guard.
    witness = any(_reaches_remaining_work(ctx, other, arm, explicit, source)
                  for _guard, arm, other in alternatives)
    exit_only = not witness and not explicit and any(
        _reaches_remaining_work(ctx, other, arm, True, source)
        for _guard, arm, other in alternatives)
    if work_arm or witness or edge is closing or exit_only:
        # An exit-only plain stub is the body-end stub beside an
        # exiting guard chain: witness is false, so this is False.
        return _work_arm_continue(ctx, source, alternatives, witness) \
            if work_arm else witness and (
                copy or cleanup_chain or edge is not closing)
    _guard, _arm, other = alternatives[0]
    both_jump_back = other in graph.jump_stub_blocks \
        and graph.blocks[other].successors == (header,)
    return not both_jump_back and not _terminal_only(ctx, other)
