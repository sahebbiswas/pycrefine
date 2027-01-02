"""Terminal/break arm recognition for loop recovery (#460), shadow only.

A guarded arm that never reaches a back-edge source -- a return/raise
through cleanup, an inner loop, assert or try before its ``break``, a
handler break copy merged with the tail -- is body code up to its
merge. Recognising those arms is what keeps the inner loop a child,
the raise an exit and the post-loop tail outside. See ``regions.py``
for the recovery contract and its known limits.
"""
from dataclasses import dataclass
from typing import List, Optional, Sequence, Set, Tuple

from .cfg import BlockEdge, ControlFlowGraph
from .evidence import EdgeKind, ExitKind
from .loop_dag import _branch_line


def _pure_exit_stub(graph: ControlFlowGraph, identity: int) -> bool:
    """Whether a block is only a return/raise stub (value already computed).

    A pop stub carrying a threaded tail (``k(); return 2`` merged into the
    pop's block) is merge code, not a pure exit stub.
    """
    return len(graph.blocks[identity].offsets) <= 3 and any(
        edge.is_exit
        and edge.exit_kind in (ExitKind.RETURN, ExitKind.RAISE)
        for edge in graph.outgoing_edges(identity))


def _cleanup_jump_out(graph: ControlFlowGraph, region: Set[int]) -> bool:
    """Whether a block in ``region`` jumps on to merge-like code.

    That is a break passing through finally/with cleanup to the merge (the
    code after the loop, which then returns), not a terminal branch: the
    inline cleanup copy a guard arm holds (``try: break`` / ``finally:
    cleanup()`` as the first body statement) is not an interval-end
    entry, so the jump to the tail is the signal, wherever in the
    region it sits. A return/raise through cleanup instead ends in
    the copy, falls through sequentially into the next cleanup copy,
    or jumps to a pure exit stub or the next cleanup copy; those
    jumps do not reject the region.
    """
    interval_ends = {interval.end for interval in graph.intervals}
    for identity in sorted(region):
        for edge in graph.outgoing_edges(identity):
            if edge.target_block not in region:
                continue
            if edge.kind is not EdgeKind.NORMAL or edge.polarity is not None \
                    or edge.target_block == identity + 1:
                continue
            target = edge.target_block
            if graph.blocks[target].start_offset in interval_ends \
                    or _pure_exit_stub(graph, target):
                continue  # the next cleanup copy, or the return/raise stub
            predecessors = graph.blocks[target].predecessors
            if len(predecessors) >= 2 and all(
                    predecessor in region for predecessor in predecessors) \
                    and target - 1 in predecessors:
                continue  # a join of the arm's own branches (a ternary
                # work arm joining at its store/return, sequentially
                # after one arm), not the merge tail both cleanup arms
                # jump to
            return True
    return False


def _arm_exit(graph: ControlFlowGraph, edge: BlockEdge) -> bool:
    return edge.exit_kind in (ExitKind.RETURN, ExitKind.RAISE) or (
        edge.exit_kind is ExitKind.RERAISE
        and edge.source_block in graph.bare_raise_blocks)


def _terminal_region(graph: ControlFlowGraph, target: int,
                     forbidden: Set[int],
                     allow_pop_entry: bool = False) -> Optional[Set[int]]:
    """The return/raise branch region at ``target``, or ``None``.

    A branch out of the body whose every path leaves the code object --
    ``return 1 if y else 2``, a raise arm, a cleanup copy ending in
    ``return`` -- is body code however many blocks it spans and whether
    the guard sits in the header block. A region reaching the merge, the
    header or body code is not terminal: that is a break or body flow.
    """
    region: Set[int] = set()
    work = [target]
    exits = False
    while work:
        identity = work.pop()
        if identity in region:
            continue
        if identity in forbidden or not graph.blocks[identity].reachable:
            return None
        region.add(identity)
        leaves = True
        for edge in graph.outgoing_edges(identity):
            if edge.kind in (EdgeKind.EXCEPTION, EdgeKind.CLEANUP):
                continue  # handler ownership is TryRegion's (#461)
            if edge.is_exit:
                if _arm_exit(graph, edge):
                    exits = True
                continue
            if edge.target_block is None:
                return None
            leaves = False
            work.append(edge.target_block)
        if leaves and not any(
                edge.is_exit and _arm_exit(graph, edge)
                for edge in graph.outgoing_edges(identity)):
            return None  # a leaf that only re-raises is a handler wrapper
    if not exits or _cleanup_jump_out(graph, region):
        return None
    if any(identity in graph.pop_stub_blocks
           and not (allow_pop_entry and identity == target)
           for identity in region):
        # Branching work before a break duplicates the threaded tail
        # into each arm (or joins at the pop): the pop stub inside
        # the region is the break's iterator pop beside the tail,
        # not a return arm. A return arm's pop shares the return's
        # line and is not a pop stub.
        return None
    return region


def _pattern_pop_copies(graph: ControlFlowGraph, target: int) -> bool:
    """Whether another alternative holds a paired pop-and-exit copy."""
    kinds = {item.exit_kind for item in graph.outgoing_edges(target)
             if item.is_exit}
    return any(identity != target
               and not graph.blocks[identity].successors
               and kinds & {item.exit_kind
                            for item in graph.outgoing_edges(identity)
                            if item.is_exit}
               and any(pred in graph.same_line_branch_blocks
                       or any(other in graph.same_line_branch_blocks
                              for other in (
                                  item.target_block
                                  for item in graph.outgoing_edges(pred)
                                  if item.polarity is not None))
                       for pred in graph.blocks[identity].predecessors)
               for identity in graph.pop_stub_blocks)


def _condition_arm_join(graph: ControlFlowGraph, target: int,
                        source: int, post_loop: Set[int]) -> Optional[int]:
    """Return the arm entry shared by successful branches on one line."""
    arm = graph.blocks[target].successors[0]
    predecessors = graph.blocks[arm].predecessors
    if arm in post_loop or len(predecessors) < 2:
        return None
    line = _branch_line(graph, source)
    for predecessor in predecessors:
        if predecessor in graph.jump_stub_blocks:
            continue
        if _branch_line(graph, predecessor) == line and line is not None:
            continue
        if predecessor in graph.marker_blocks and line is not None and all(
                _branch_line(graph, parent) == line
                for parent in graph.blocks[predecessor].predecessors):
            continue
        return None
    return arm


def _joined_arm(graph: ControlFlowGraph, target: int,
                         source: int, forbidden: Set[int],
                         post_loop: Set[int]) -> Optional[Set[int]]:
    """Recover a terminal arm or a child loop through a condition join."""
    jump_join = target in graph.jump_stub_blocks \
        and target not in graph.later_line_jump_stub_blocks \
        and target not in graph.threaded_tail_blocks
    comparison_pop = target in graph.pop_stub_blocks \
        and source in graph.comparison_chain_blocks
    if not (comparison_pop or jump_join) or len(graph.blocks[target].successors) != 1:
        return None
    comparison_jump = jump_join and any(
        parent in graph.comparison_chain_blocks
        and _branch_line(graph, parent) == _branch_line(graph, source)
        for parent in graph.blocks[source].predecessors)
    arm = graph.blocks[target].successors[0] if comparison_pop or comparison_jump \
        else _condition_arm_join(graph, target, source, post_loop)
    if arm is None:
        return None
    region = _terminal_region(graph, arm, forbidden | {target},
                              allow_pop_entry=not comparison_jump)
    if region is None and jump_join and not comparison_jump:
        region = _joined_child_arm(graph, arm, forbidden | {target}, post_loop)
    return None if region is None else region | {target}


def _joined_child_arm(graph: ControlFlowGraph, arm: int, forbidden: Set[int],
                      post_loop: Set[int]) -> Optional[Set[int]]:
    """A shared subject pop followed by a loop that cannot return to the core."""
    successors = graph.blocks[arm].successors
    if arm in forbidden or arm not in graph.stack_stub_blocks or len(successors) != 1:
        return None
    region = _break_arm_region(graph, successors[0], forbidden | {arm}, post_loop, set())
    if region is None or not any(
            edge.is_back and edge.target_block in region
            for block in region for edge in graph.outgoing_edges(block)):
        return None
    return region | {arm}


def _protected_pop_return(graph: ControlFlowGraph, target: int,
                          forbidden: Set[int]) -> Optional[Set[int]]:
    """An exception boundary splits iterator cleanup from its return copy."""
    block = graph.blocks[target]
    if target not in graph.pop_stub_blocks or target not in graph.stack_stub_blocks \
            or len(block.successors) != 1:
        return None
    successor = block.successors[0]
    if successor != target + 1 or not any(
            interval.end in (block.start_offset, graph.blocks[successor].start_offset)
            for interval in graph.intervals):
        return None
    lines = graph.max_block_lines[target:successor + 1]
    if len(lines) != 2 or lines[0] is None or lines[0] != lines[1]:
        return None
    if not any(edge.exit_kind is ExitKind.RETURN for edge in graph.outgoing_edges(successor)):
        return None
    return _terminal_region(graph, target, forbidden, allow_pop_entry=True)


def _same_line_condition(graph: ControlFlowGraph, source: int) -> bool:
    """Find a same-line branch predecessor across fallthrough markers."""
    line = _branch_line(graph, source)
    if line is None:
        return False
    pending = [source]
    seen = set()
    while pending:
        block = pending.pop()
        if block in seen:
            continue
        seen.add(block)
        for edge in graph.incoming_edges(block):
            predecessor = edge.source_block
            if predecessor is None or edge.kind not in (EdgeKind.NORMAL, EdgeKind.CONDITIONAL):
                continue
            if _branch_line(graph, predecessor) == line:
                return True
            if predecessor in graph.marker_blocks:
                pending.append(predecessor)
    return False


def _condition_arm_region(graph: ControlFlowGraph, edge: BlockEdge,
                             forbidden: Set[int],
                             post_loop: Set[int]) -> Optional[Set[int]]:
    """Recover an arm entered through comparison, ternary or pattern stubs.

    ``case 1 | 2: return 2`` emits a forward jump stub from each
    successful alternative to the shared arm, whose subject pop
    merges into the arm block; on some layouts each alternative
    instead holds its own pop-and-raise copy. The stubs are
    arm-entry flow on the match line, not break stubs: the shared
    arm is entered only through several such stubs, and the
    copies come in pairs from the same-line pattern chain. A
    break stub jumps on its own later line to the merge the
    fallthrough seed reaches, and is neither.
    """
    source, target = edge.source_block, edge.target_block
    if source is None or target is None or target in post_loop \
            or edge.polarity is None:
        return None
    targets = [item.target_block for item in graph.outgoing_edges(source)
               if item.polarity is not None
               and item.target_block is not None]
    protected_return = _protected_pop_return(graph, target, forbidden)
    if protected_return is not None or not (
            source in graph.same_line_branch_blocks
            or _same_line_condition(graph, source)
            or any(other != target
                   and other in graph.same_line_branch_blocks
                   for other in targets)):
        return protected_return
    if graph.blocks[target].successors:
        return _joined_arm(graph, target, source, forbidden, post_loop)
    if target in graph.pop_stub_blocks \
            and source in graph.guard_only_blocks \
            and not graph.blocks[target].successors \
            and _terminal_exit(graph.outgoing_edges(target)):
        if source not in graph.comparison_chain_blocks \
                and not _pattern_pop_copies(graph, target):
            return None
        return _terminal_region(graph, target, forbidden,
                                allow_pop_entry=True)
    return None


def _threaded_tail_skip(graph: ControlFlowGraph, edge: BlockEdge,
                        back_sources: Sequence[int]) -> bool:
    """Whether a branch target is the tail a break guard threads to.

    The tail sits after the closing back-edge source; a short exit
    block a guard-only branch reaches is a return arm (a try/except
    arm whose return starts two lines past its guard), not a tail.
    """
    if edge.target_block not in graph.threaded_tail_blocks:
        return False
    target = graph.blocks[edge.target_block]
    if target.start_offset <= max(
            (graph.blocks[source].start_offset for source in back_sources),
            default=-1):
        return False
    return edge.source_block not in graph.guard_only_blocks \
        or len(target.offsets) > 4 or bool(target.successors)


def _terminal_exit(edges: Sequence[BlockEdge]) -> bool:
    """Whether any edge is a return/raise exit."""
    return any(edge.is_exit and edge.exit_kind
               in (ExitKind.RETURN, ExitKind.RAISE) for edge in edges)


@dataclass(frozen=True)
class _ArmContext:
    """The sets a break-arm traversal reads: graph, forbidden body
    flow, post-loop merge, already-owned arms and stub blocks."""

    graph: ControlFlowGraph
    forbidden: Set[int]
    post_loop: Set[int]
    allowed: Set[int]
    stubs: Set[int]


def _arm_block_targets(ctx: _ArmContext, identity: int,
                       region: Set[int]
                       ) -> Optional[Tuple[List[int], bool, bool]]:
    """One arm block's successor targets, merge and terminal flags.

    ``None`` when the block flows into the remaining body or header,
    or only re-raises: body flow or a handler wrapper, not a break
    arm. A break stub's successor outside the region is the merge
    and stays outside; exception/cleanup transfers are ignored,
    handler ownership being claimed separately.
    """
    outgoing = ctx.graph.outgoing_edges(identity)
    targets: List[int] = []
    merge = False
    leaves = True
    for edge in outgoing:
        if edge.kind in (EdgeKind.EXCEPTION, EdgeKind.CLEANUP) \
                or edge.is_exit:
            continue
        if edge.target_block is None \
                or edge.target_block in ctx.forbidden - ctx.allowed:
            return None
        leaves = False
        if identity in ctx.stubs and edge.target_block not in region \
                and edge.target_block not in ctx.allowed \
                and edge.target_block not in ctx.post_loop:
            merge = True  # the break stub's merge stays outside
            continue
        targets.append(edge.target_block)
    if leaves and not _terminal_exit(outgoing):
        return None
    return targets, merge, _terminal_exit(outgoing)


def _break_arm_region(graph: ControlFlowGraph, target: int,
                      forbidden: Set[int], post_loop: Set[int],
                      allowed: Set[int]) -> Optional[Set[int]]:
    """The guarded arm at ``target`` ending in a ``break``, or ``None``.

    An arm holding an inner loop, an ``assert``/``raise`` or a ``try``
    before its ``break`` never reaches a back-edge source, so the
    natural loop alone leaves it outside the body: the inner loop
    recovers as a second root and the raise is lost. The arm is body
    code up to its break stub; the merge the stub jumps to (the tail
    after the loop, which may carry the tail's return in the stub
    block itself) stays outside. A region reaching the header, the
    remaining body or a barrier is body flow, not a break arm, and a
    plain work arm with no inner loop, terminal exit or protected
    interval needs no ownership expansion: its guard edge already
    reads as the break. A terminal arm through a ``try`` whose entry
    marker reads as a threaded tail is also accepted here, so the
    handler discovery that repeats as the body expands can claim
    its handler.
    """
    interval_starts = {interval.start for interval in graph.intervals}
    stubs = set(graph.pop_stub_blocks) | set(graph.jump_stub_blocks) \
        | set(graph.explicit_jump_blocks)
    region: Set[int] = set()
    work = [target]
    merge = False
    terminal = False
    while work:
        identity = work.pop()
        if identity in region:
            continue
        if identity in allowed or identity in post_loop:
            merge = True
            continue
        if identity in forbidden or not graph.blocks[identity].reachable:
            return None
        outgoing = graph.outgoing_edges(identity)
        if identity in stubs and not graph.blocks[identity].successors \
                and _terminal_exit(outgoing):
            # The break pop merged with the tail's return: the stub
            # is the merge, not arm code, and the break edge into it
            # is the exit.
            merge = True
            continue
        region.add(identity)
        outcome = _arm_block_targets(
            _ArmContext(graph, forbidden, post_loop, allowed, stubs),
            identity, region)
        if outcome is None:
            return None
        targets, block_merge, block_terminal = outcome
        merge = merge or block_merge
        terminal = terminal or block_terminal
        work.extend(targets)
    protected = any(offset in interval_starts
                    for identity in region
                    for offset in graph.blocks[identity].offsets)
    inner_loop = any(edge.is_back and edge.target_block in region
                     for identity in region
                     for edge in graph.outgoing_edges(identity))
    if not (terminal or protected or inner_loop):
        return None
    if not merge and not (terminal and protected) and not inner_loop:
        return None
    # A guarded nonterminating inner loop (``if q(): while True:
    # g()`` with remaining outer work) has no merge and no
    # terminal exit, but both loops carry back-edges: the arm is
    # enclosing body code, not a separate root inventing a break
    # and an ``else`` on the outer loop. The guard entry is what
    # separates it from an unconditional infinite child, which
    # eliminates the outer back-edge and never reaches here.
    return region


@dataclass(frozen=True)
class _SkipContext:
    """The sets a terminal-skip decision reads beside the edge."""

    arm_added: Set[int]
    interval_starts: Set[int]
    interval_ends: Set[int]
    back_sources: Sequence[int]
    post_loop: Optional[Set[int]] = None


def _terminal_skip(graph: ControlFlowGraph, edge: BlockEdge,
                   ctx: _SkipContext) -> bool:
    """Whether an edge into a would-be terminal region is a break.

    A break/handler stub target, the tail a break guard threads to,
    or the merge a break arm's or handler's pop stub falls into is
    not a return arm; a protected block's own pop-stub entry falling
    through to its return copy is one.
    """
    assert edge.source_block is not None and edge.target_block is not None
    stub_target = edge.target_block in graph.pop_stub_blocks \
        or edge.target_block in graph.jump_stub_blocks
    source_stub = edge.source_block in graph.jump_stub_blocks \
        or (edge.source_block in graph.pop_stub_blocks
            and graph.blocks[edge.source_block].start_offset
            not in ctx.interval_starts) \
        or (edge.source_block in ctx.arm_added
            and edge.source_block in graph.explicit_jump_blocks)
    if stub_target or source_stub:
        return True
    terminal_copy = graph.blocks[edge.target_block].start_offset in ctx.interval_ends \
        and _terminal_exit(graph.outgoing_edges(edge.target_block))
    if edge.target_block in graph.head_marker_blocks \
            and edge.target_block in graph.threaded_tail_blocks and not terminal_copy:
        return True  # the break marker before its threaded tail
        # copy, wherever in the body the guard sits
    if terminal_copy or not _threaded_tail_skip(graph, edge, ctx.back_sources):
        return False
    # A threaded-tail target the fallthrough seed already reaches
    # is the post-loop merge a break threads to. One it does not
    # reach, beside a separate fallthrough tail, is a terminal
    # arm in the body (``else: return h()``: the call makes the
    # block long enough to read as a tail, where ``return 1``
    # does not), and the terminal-region test decides it. With
    # no fallthrough seed at all (``while True``) the two are
    # the same shape and the tail reading stands (#534). A
    # head-marker target carries the break statement's own
    # marker before the tail copy, where a return arm's block
    # starts with the return expression.
    if not ctx.post_loop and edge.source_block in graph.head_marker_blocks \
            and any(item.exit_kind is ExitKind.RAISE
                    for item in graph.outgoing_edges(edge.target_block)) \
            and len(graph.blocks[edge.target_block].offsets) > 3 \
            and edge.target_block not in graph.head_marker_blocks:
        return False
    return not ctx.post_loop or edge.target_block in ctx.post_loop \
        or edge.target_block in graph.head_marker_blocks


def _break_arm_entry(graph: ControlFlowGraph, edge: BlockEdge,
                     body: Set[int], post_loop: Set[int],
                     boundary: int) -> bool:
    """Whether a guard edge enters a would-be break arm.

    The arm entry sits before the closing jump, the fallthrough
    seed or the dead closing stub the layout leaves at the body
    end; a following loop a break guard threads straight to sits
    after all three and is not an arm.
    """
    if edge.source_block not in body or edge.target_block is None \
            or edge.polarity is None:
        return False
    if edge.kind not in (EdgeKind.NORMAL, EdgeKind.CONDITIONAL):
        return False
    outside = edge.target_block in body \
        or edge.target_block in post_loop \
        or edge.target_block in graph.pop_stub_blocks \
        or edge.target_block in graph.jump_stub_blocks \
        or edge.target_block in graph.cleanup_blocks \
        or edge.target_block in graph.head_marker_blocks
    return not outside \
        and graph.blocks[edge.target_block].start_offset < boundary


def _handler_break_copy(graph: ControlFlowGraph, edge: BlockEdge) -> bool:
    """Whether a handler edge enters its break copy merged with the tail.

    The copy's break pop sits at least two lines before the tail
    code, where a handler return's pops sit on the return's line,
    and the CFG's break-copy signal requires the ``POP_EXCEPT`` a
    break leaving the handler carries: a handler raise after a
    blank line has the line gap but no handler exit, and is body
    code, not the merge. The copy is the merge, however the
    handler match branches to it (SETUP layout).
    """
    target = edge.target_block
    return target is not None \
        and target in graph.break_copy_blocks \
        and target in graph.pop_stub_blocks \
        and not graph.blocks[target].successors \
        and _terminal_exit(graph.outgoing_edges(target))


def _sequential_break_copy(graph: ControlFlowGraph, edge: BlockEdge,
                           seeds: Set[int]) -> bool:
    """Whether handler work falls through into the break pop + tail.

    The sequential copy sits past the fallthrough/else seed and at
    the handler interval's end like a cleanup copy; it is the
    merge, not a handler return arm.
    """
    target = edge.target_block
    return target is not None and edge.source_block is not None \
        and target == edge.source_block + 1 \
        and edge.source_block in graph.pop_stub_blocks \
        and target in graph.pop_stub_blocks \
        and not graph.blocks[target].successors \
        and _terminal_exit(graph.outgoing_edges(target)) \
        and all(graph.blocks[target].start_offset
                > graph.blocks[seed].start_offset for seed in seeds)
