"""Explicit-continue recognition for loop recovery (#460), shadow only.

A ``continue`` is recognised by its guard witness: the guard's other branch
reaches remaining body work by normal flow, and the guard arm itself reaches
the jumping block by normal flow. Work written before the ``continue`` in its
arm merges into the jumping block; the CFG's explicit-jump line signal (the
jump starts on a later line than the work) separates that arm from an
``if``/``else`` branch-end arm, whose body-end jump sits on the work's line
and whose CFG is otherwise the same. The cleanup copies of a terminal return
arm fail the second half, however many ``with`` layers deep and whatever work
the guard's else arm holds, because they jump back only on the
suppressed-exception path; they read as body-end flow. See ``regions.py`` for
the recovery contract and its known limits.
"""
from dataclasses import dataclass
from typing import AbstractSet, Dict, List, Optional, Set, Tuple

from .cfg import BlockEdge, ControlFlowGraph
from .evidence import EdgeKind
from .loop_dag import (_branch_line, _branch_targets, _ternary_arm_stub,
                       _ternary_join_witness)
from .loop_shape import (_LoopShape, _copy_entries, _join_stub_chain,
                         _reachable_from)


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
    # Child loop bodies and their exit landings in this body: a
    # bare explicit continue stub reached from that landing (or
    # work after it) is outer code, where the landing chain
    # itself closing the iteration carries no explicit stub.
    child_blocks: AbstractSet[int] = frozenset()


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
        source = edge.source_block
        # Iterator exhaustion enters shared cleanup.
        if source is None or source in graph.for_iter_blocks:
            return False, False
        if edge.polarity is not None:
            frame.guarded = True
            continue
        # A match capture can feed a separate SETUP-layout continue stub.
        capture = source in graph.unpack_blocks and frame.identity in graph.stack_stub_blocks
        stub = (capture or source in graph.stack_stub_blocks) and (
            len(graph.blocks[source].offsets) <= 2
            and graph.blocks[source].successors == (frame.identity,))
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

def _dag_arm(graph: ControlFlowGraph, source: int, arm: int, other: int,
             join_stubs: Set[int]) -> bool:
    """A ternary guard arm joining the continue stub through its stub."""
    if arm not in graph.same_line_branch_blocks:
        return False
    if other not in graph.same_line_branch_blocks \
            and other not in join_stubs:
        return False
    return any(target in join_stubs or target == source
               for target in _branch_targets(graph, arm))


def _guard_alternatives(graph: ControlFlowGraph, source: int, body: Set[int],
                        dominators: Dict[int, Set[int]],
                        join_reaching: Set[int]
                        ) -> List[Tuple[int, int, int]]:
    """(guard, arm, other) for guards whose arm dominates ``source``.

    Innermost guard first. The arm is the branch target that dominates the
    back-edge source (the continue stub itself, a cleanup copy entry, or
    the arm entry of an inline cleanup chain); the other target is where
    flow goes when the continue is not taken. A compound guard's
    continue stub is a join no single arm dominates -- an or-pattern
    case, a chained comparison's else arm: there the arm is a jump/pop
    stub chain into the source from a guard that does dominate it, or
    an arm reaching that join by normal flow (a compound or-pattern
    case checks each alternative in its own guard blocks and joins
    their success blocks into the jumping block, so the match entry
    dominates it but neither target does, and the failure path pops
    the subject into the remaining work), and the other target is
    the rest of the guard DAG reaching the work the continue skips.
    That reaching arm is evidence only for a non-closing jump, or
    for a closing jump whose stub is itself explicit
    (``join_reaching`` is empty for a plain closing edge): an arm
    merely reaching a plain closing jump is body-end flow, as an
    inner loop's else branch closing inside a wrapper is. A ternary
    guard's arm is itself a branch block joining the continue stub
    through its own stub.
    """
    join_stubs = _join_stub_chain(graph, source)
    alternatives = []
    for guard in body:
        if guard == source or guard not in dominators.get(source, ()):
            continue
        targets = _branch_targets(graph, guard)
        if len(targets) != 2:
            continue
        for arm, other in ((targets[0], targets[1]),
                           (targets[1], targets[0])):
            if other in body and (arm in dominators.get(source, ())
                                  or arm in join_stubs
                                  or arm in join_reaching
                                  or _dag_arm(graph, source, arm, other,
                                              join_stubs)):
                alternatives.append((guard, arm, other))
    alternatives.sort(
        key=lambda item: (len(dominators.get(item[0], ())),
                          graph.blocks[item[0]].start_offset),
        reverse=True)
    return alternatives


def _is_work_block(ctx: _LoopContext, identity: int, other: int,
                   arm: Optional[int], allow_copy: bool = False) -> bool:
    """Whether ``identity`` is remaining body work, not cleanup/condition."""
    graph = ctx.graph
    shape = ctx.shape
    # A pop stub holding more than the pop and a jump carries work
    # merged after the pop: a capture-bearing match case's failure
    # path pops the subject into the wildcard arm and the remaining
    # body work in one block, and that work is the witness.
    excluded = set(graph.jump_stub_blocks) | set(graph.cleanup_blocks) \
        | {block for block in graph.pop_stub_blocks
           if len(graph.blocks[block].offsets) <= 2}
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
            if not allow_copy:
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


def _reaches_remaining_work(ctx: _LoopContext,
                            alternative: Tuple[int, int, int],
                            explicit: bool = False,
                            source: Optional[int] = None,
                            downstream: Optional[AbstractSet[int]] = None
                            ) -> bool:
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
    guard, arm, other = alternative
    # Downstream work sits past the branch join: reached from
    # ``other`` without passing a block reaching the stub,
    # dominated by no sibling entry and not by the guard,
    # which dominates sibling work a ternary's arms both
    # reach and a break arm's tail. A genuine continue over
    # guard-dominated join work is named by its stub.
    reaching_source = _normally_reaching(ctx, source) \
        if downstream is not None and source is not None else set()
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
            elif edge.target_block not in seen \
                    and edge.target_block not in reaching_source:
                work.append(edge.target_block)
    # Remaining work sits after the jumping stub in offset order; work
    # before it (an inner loop's body, reached through that loop's
    # header as a would-be guard) is work already done, not skipped.
    # A guard block holding earlier work merged before its branch is
    # remaining work; a pure guard block is only an exit guard.
    def downstream_witness(identity: int) -> bool:
        dominated = ctx.dominators.get(identity, ())
        return downstream is None or (identity != other
                                      and guard not in dominated
                                      and other not in dominated
                                      and not any(entry in dominated
                                                  for entry in downstream))

    if any((identity not in graph.guard_only_blocks
            or identity in graph.work_branch_blocks)
           and (source is None
                or graph.blocks[identity].start_offset
                > graph.blocks[source].start_offset)
           and downstream_witness(identity)
           and _is_work_block(ctx, identity, other, arm)
           and _reaches_header_flow(ctx, identity)
           for identity in seen & body):
        return True  # remaining work flowing on to the closing jump
    if not explicit:
        return False
    fallthrough = shape.fallthrough_block if shape is not None else None
    # Post-loop code is an exit witness, not downstream work:
    # a break second arm reaches the tail however the first
    # arm ends; a genuine continue beside it is explicit.
    if downstream is None and any(
            identity not in body and identity != fallthrough
            and downstream_witness(identity)
            for identity in seen):
        return True  # a break merge or other post-loop code
    if not reaches_header:
        return False
    # An explicit stub's sibling witness may carry the
    # cleanup-copy descendant label (cold-handler layout: arm
    # work downstream of interval-end markers); the explicit
    # stub, not the label, separates it from fallthrough work.
    return any(downstream_witness(identity)
               and _is_work_block(ctx, identity, other, arm,
                                  allow_copy=explicit)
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
         and _reaches_remaining_work(ctx, (guard, arm, other), explicit=True))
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


def _work_predecessor(graph: ControlFlowGraph, source: int) -> bool:
    """Whether a work-carrying arm block flows into ``source``:
    a branch-end arm's work, where a genuine stub is entered
    from its guard, a pop stub or a capture store."""
    return any(len(graph.blocks[pred].offsets) > 2
               and pred not in graph.guard_only_blocks
               for pred in graph.blocks[source].predecessors)


def _closing_continue(ctx: _LoopContext, source: int, stub: bool,
                      copy: bool) -> bool:
    """Whether the closing jump itself is an explicit continue.

    A second arm's ``continue`` with no work after the wrapper is
    the last back-edge, so it is the closing edge; only its
    explicit stub -- a later jump line at the wrapper's interval
    end, a threaded jump line, or a cleanup copy a guard branches
    straight to -- separates it from the closing merge both arms
    flow into (work after the wrapper, a capture arm's cleanup
    merge), whose cleanup-chain label alone invented a continue.
    A later jump line elsewhere is not evidence: a conditional
    ``finally`` copy's arm stub jumps back after its arm work,
    its inferred jump line carried from the other arm's work.
    The closing merge's jump line is inferred the same way,
    later than its guards, with a work predecessor. A ``pass``
    arm there is the same stub and reads as that continue.
    """
    graph = ctx.graph
    copy_entries = ctx.copy_entries \
        if ctx.copy_entries is not None else _copy_entries(graph)
    return copy or (source in copy_entries
                    and source in graph.later_line_jump_stub_blocks
                    and not (len(graph.blocks[source].predecessors) > 1
                             and _work_predecessor(graph, source))) \
        or (stub and source in graph.threaded_tail_blocks)


def _bare_continue_after_child(
        ctx: _LoopContext, source: int,
        alternatives: List[Tuple[int, int, int]],
        explicit_stub: bool, stub: bool) -> bool:
    """Whether ``source`` is a bare continue after a child loop.

    Bare, or with work before it, it has no guard witness: the work after it
    is dead. Its stub is explicit -- jumping on the continue's own later
    line, later than every line in its predecessor blocks -- and reached from
    the child's exit landing chain, where that chain closing the iteration
    carries no explicit stub, an else clause's branch work merging into the
    closing stub jumps on that work's line, a guard arm's stub is reached
    from its guard, and a bare continue as a simple body's last statement is
    reached from ordinary work no child landing bound. A guard in the child's
    else clause branching straight to the stub, its other branch's work
    merging into it, is child flow too, where an outer guard's other branch
    is remaining work reaching the closing stub, not this one; that merge
    work (or handler flow) is a predecessor, where an else clause's guard arm
    cleanup copy jumping back separately leaves the closing stub reached only
    from the break stub and guard.
    """
    graph, body = ctx.graph, ctx.body
    if not (explicit_stub or source in graph.explicit_jump_blocks) \
            or not (stub or source in graph.explicit_jump_blocks):
        return False
    predecessors = [predecessor
                    for predecessor in graph.blocks[source].predecessors
                    if graph.blocks[predecessor].reachable]
    if not any(predecessor in ctx.child_blocks
               for predecessor in predecessors):
        return False

    def child_merge(guard: int, other: int) -> bool:
        return guard in ctx.child_blocks or (
            guard in body and _normally_reaches(ctx, other, source))

    if not all(child_merge(guard, other)
               for guard, _arm, other in alternatives):
        return False
    jump_line = graph.jump_lines[source] \
        if source < len(graph.jump_lines) else None
    if jump_line is not None:
        for predecessor in predecessors:
            latest = graph.max_block_lines[predecessor] \
                if predecessor < len(graph.max_block_lines) else None
            if latest is not None and latest >= jump_line:
                return False
    branch_predecessors = [predecessor for predecessor in predecessors
                           if _branch_targets(graph, predecessor)]
    if branch_predecessors and not any(
            not _branch_targets(graph, predecessor)
            and predecessor not in graph.jump_stub_blocks
            and predecessor not in graph.pop_stub_blocks
            for predecessor in predecessors):
        return False
    return not any(
        not child_merge(predecessor,
                        next((target for target in
                              _branch_targets(graph, predecessor)
                              if target != source), predecessor))
        for predecessor in branch_predecessors)


def _is_continue(ctx: _LoopContext, edge: BlockEdge,
                 closing: Optional[BlockEdge]) -> bool:
    """Whether a back-edge is an explicit continue rather than body-end flow.

    A guard's continue stub can be a bare jump, a duplicated cleanup
    copy or an inline cleanup chain. Its other branch reaches work it
    skips. A conditional back-edge needs a dead jump stub to identify
    the threaded else-arm continue on SETUP layouts.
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
        or source in graph.pop_stub_blocks \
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
    # Reaching-arm alternatives are withheld for a plain closing
    # jump (body-end flow), but not for an explicit closing stub:
    # a second arm's ``continue`` with no work after the wrapper
    # is the closing edge, and a literal pattern's failure paths
    # split around the wildcard entry, so no dominating guard has
    # a dominating arm; the reaching arm plus first-arm witness
    # is the guard evidence, the explicit stub the separator.
    explicit_stub = work_arm or copy \
        or source in graph.later_line_jump_stub_blocks \
        or (stub and source in graph.threaded_tail_blocks)
    alternatives = [alternative for alternative in
                    _guard_alternatives(
                        graph, source, body, ctx.dominators,
                        reaching if edge is not closing or explicit_stub
                        else set())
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
            and _reaches_remaining_work(ctx, (guard, arm, other), False, source)
            and guard != header
            and _else_clause_arm(ctx, guard, arm, other)
            for guard, arm, other in alternatives):
        work_arm = True
    # Short closing branches in or after shared protected code can
    # carry the guard's line, even when the sibling arm does work.
    jump_line = graph.jump_lines[source] if source < len(graph.jump_lines) else None
    protected_header = header in graph.head_marker_blocks and any(
        interval.start == graph.blocks[header].start_offset for interval in graph.intervals)
    branch_end_stub = not explicit_stub and stub and jump_line is not None and any(
        arm == source and _branch_line(graph, guard) == jump_line
        and (protected_header or (ctx.child_blocks and guard in ctx.copy_blocks))
        for guard, arm, _other in alternatives)
    if _bare_continue_after_child(ctx, source, alternatives,
                                  explicit_stub, stub):
        return True
    stub_like = (copy or cleanup_chain or stub or work_arm) and source not in ctx.child_blocks
    branch_end_arm = branch_end_stub or (not (copy or stub or work_arm) and any(
        arm == source for _guard, arm, _other in alternatives))
    cleanup_stub = source in graph.cleanup_blocks and not copy
    if not stub_like or cleanup_stub \
            or _ternary_arm_stub(graph, source, alternatives) \
            or not alternatives or branch_end_arm:
        return False  # not a continue stub, an inner loop's END_FOR
        # fallthrough stub jumping to this header, a ternary guard
        # arm's body-end stub, no guard witness, or a branch-end
        # arm block carrying body code (a conditional finally arm
        # merging back to the header), not an inline cleanup chain
        # at the end of the arm. A pop stub alone does not
        # disqualify: a match case arm pops the copied subject
        # before its continue, and a child loop's iterator-pop
        # break stub is already excluded by the caller as
        # child-owned flow, however it is spelled.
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
    witness = any(_reaches_remaining_work(ctx, alternative, explicit,
                                         source)
                  for alternative in alternatives)
    if witness and alternatives and _ternary_join_witness(
            graph, source, alternatives, reaching, any(
                _reaches_remaining_work(ctx, alternative, False,
                                       source)
                for alternative in alternatives)):
        witness = False
    # A branch arm ending a wrapper jumps back from its
    # interval end beside the other arm's closing jump: that
    # is closing flow (a match with no wildcard, whose failure
    # stub is the closing jump; a break second arm, whose
    # tail is the other arm's exit reach). Sibling work is no
    # witness; downstream work, or a strongly explicit stub,
    # keeps a genuine continue. A later line alone is not
    # strong: the closing merge's inferred line is later.
    blocked = False
    copy_entries = ctx.copy_entries \
        if ctx.copy_entries is not None else _copy_entries(graph)
    entry_ok, entry_guarded = _entry_guarded(graph, copy_entries,
                                             source, set())
    # A cleanup-chain stub neither jump nor pop stub is the
    # SETUP ``POP_BLOCK`` jump on the continue line (3.10).
    # A cleanup copy carrying the finally body jumps back
    # past the interval end; the closing work block after a
    # wrapper is separated by its in-body witness work.
    copy_strong = copy and not _work_predecessor(graph, source) and (
        stub or source in copy_entries or any(
            _reaches_remaining_work(ctx, alt, False, source)
            for alt in alternatives))
    strong_explicit = work_arm \
        or (source in graph.later_line_jump_stub_blocks
            and not (len(graph.blocks[source].predecessors) > 1
                     and _work_predecessor(graph, source))) \
        or (stub and source in graph.threaded_tail_blocks) \
        or (entry_ok and entry_guarded) \
        or copy_strong \
        or (copy and source in graph.later_line_jump_stub_blocks) \
        or (edge is not closing and cleanup_chain
            and source not in graph.jump_stub_blocks
            and source not in graph.pop_stub_blocks)
    if (source in copy_entries or copy) and (edge is not closing
            or len(graph.blocks[source].predecessors) > 1
            or not strong_explicit):
        sibling_entries = {other for _guard, _arm, other in alternatives}
        downstream = any(_reaches_remaining_work(
            ctx, alt, explicit, source, downstream=sibling_entries)
            for alt in alternatives)
        # Downstream work does not rescue a fallthrough arm:
        # its work flows into that work through the merge.
        if downstream and not strong_explicit \
                and _work_predecessor(graph, source):
            downstream = False
        if not downstream:
            # An inner loop's ``else`` arm jumping over work
            # after that loop: the witness is reached from the
            # inner body through its break landing, a path that
            # also loops back to the arm, so the path restriction
            # above blocks it. The else-clause arm dominating
            # the stub names it instead.
            downstream = any(
                arm in ctx.dominators.get(source, ())
                and _else_clause_arm(ctx, _guard, arm, other)
                and any(identity != other
                        and graph.blocks[identity].start_offset
                        > graph.blocks[source].start_offset
                        and _is_work_block(ctx, identity, other, arm)
                        and _reaches_header_flow(ctx, identity)
                        and _normally_reaches(ctx, other, identity)
                        for identity in body)
                for _guard, arm, other in alternatives)
        blocked = not downstream and not strong_explicit
    # A guarded ``continue`` ending a wrapper with no sibling
    # witness (``if x: continue``, no ``else``) is named by
    # its explicit stub at the interval end, entered from its
    # guard alone; work/``pass`` merge into the closing stub,
    # except ``pass`` on 3.13+, threaded back as a continue.
    if not witness and strong_explicit and source in copy_entries \
            and len(graph.blocks[source].predecessors) == 1 \
            and any(arm in ctx.dominators.get(source, ())
                    for _guard, arm, _other in alternatives):
        witness = True
    exit_only = not witness and not explicit and any(
        _reaches_remaining_work(ctx, alternative, True, source)
        for alternative in alternatives)
    if blocked or work_arm or witness or edge is closing or exit_only:
        # An exit-only plain stub is the body-end stub beside an
        # exiting guard chain: witness is false, so this is False.
        return not blocked and (_work_arm_continue(
            ctx, source, alternatives, witness)
            if work_arm else witness and (
                edge is not closing
                or _closing_continue(ctx, source, stub, copy)))
    _guard, _arm, other = alternatives[0]
    both_jump_back = other in graph.jump_stub_blocks \
        and graph.blocks[other].successors == (header,)
    return not both_jump_back and not _terminal_only(ctx, other)
