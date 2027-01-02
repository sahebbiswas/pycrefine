"""Loop exit classification for region recovery (#460), shadow only.

Exit edges leaving a loop body are classified where ownership lives:
``break`` (to outside, skipping the ``else``), ``continue`` (a
back-edge that is not the body's closing fallthrough), ``fallthrough``
(the header's own exit, into ``else`` or past the loop -- including an
inner loop exiting straight to its outer header), and the evidence's
``return``/``raise``/``reraise``. See ``regions.py`` for the recovery
contract and its known limits.
"""
from dataclasses import dataclass
from typing import AbstractSet, Dict, List, Optional, Sequence, Set, Tuple

from .cfg import BlockEdge, ControlFlowGraph, _dominators
from .evidence import EdgeKind, ExitKind
from .loop_continue import _LoopContext, _is_continue
from .loop_dag import (_DagContext, _branch_line, _branch_targets,
                       _fallthrough_equivalents, _join_block)
from .loop_shape import (_LoopShape, _cleanup_copy_blocks,
                         _dead_break_stub, _inside_body_span,
                         _reachable_from)


@dataclass(frozen=True)
class LoopExit:
    """One classified exit from a loop body.

    ``target_block`` is ``None`` for exits leaving the code object
    (return/raise/reraise); for ``continue`` it is the header block,
    although the edge itself may jump to a shared condition block
    branching to that header.
    """

    kind: ExitKind
    source_block: int
    target_block: Optional[int]
    edge: BlockEdge


@dataclass(frozen=True)
class _EnclosingContext:
    """What names an interval start enclosing rather than body code."""

    condition: Set[int]
    strict_dominators: Set[int]
    at_header: bool


def _enclosing_start(graph: ControlFlowGraph, header: int, start: int,
                     interval_start: int,
                     ctx: _EnclosingContext) -> bool:
    """Whether an interval start is enclosing, not body, code."""
    return start in ctx.condition or start in ctx.strict_dominators or (
        ctx.at_header and start == header
        and interval_start == graph.blocks[header].start_offset)


def _claimed_handler_entries(
        graph: ControlFlowGraph, header: int, body: Set[int],
        shape: Optional[_LoopShape],
        dominators: Dict[int, Set[int]]) -> Set[int]:
    """Handler entries this loop owns, from its protected intervals.

    A ``try`` inside the body starts at the body entry or later, so
    its handler is body code and a break/return written there is
    this loop's exit. A ``try`` wrapping the loop is the enclosing
    loop's body code instead: its interval starts in the condition
    DAG, or in a setup block strictly dominating the header, and
    the compiler splits that one interval around every inner
    ``with``/``try``/``finally`` into fragments sharing the handler
    target, the later fragments starting inside this body. Claiming
    a later fragment alone would give this loop the enclosing
    handler's break and a spurious ``else``; so a handler target
    with any enclosing fragment is never claimed here, however
    many fragments start in the body. A genuine inner handler's
    fragments start in the body or in the handler itself, neither
    of which strictly dominates the header.
    """
    condition = set(shape.condition_blocks) | set(shape.duplicated_blocks) \
        if shape is not None else set()
    strict_dominators = dominators.get(header, set()) - {header}
    # A ``try`` wrapping a shape-less ``while True`` starts its
    # protected interval at the header instruction itself, which
    # neither the condition set nor the strict dominators name.
    # A one-line try in the body can start there too. Look for
    # a protected loop marker or a protected closing edge.
    closing_offsets = {edge.source_offset for edge in graph.incoming_edges(header)
                       if edge.is_back and edge.source_block in body}
    at_header = shape is None
    protected_closings = {
        interval.handler_target for interval in graph.intervals
        if at_header and (header in graph.head_marker_blocks
                          or any(interval.start <= offset < interval.end
                                 for offset in closing_offsets))}
    enclosing = set()
    for interval in graph.intervals:
        start = graph.block_at(interval.start)
        if start is not None and _enclosing_start(
                graph, header, start.identity, interval.start,
                _EnclosingContext(condition, strict_dominators,
                                  interval.handler_target in protected_closings)):
            enclosing.add(interval.handler_target)
    entries = set()
    for interval in graph.intervals:
        if interval.handler_target in enclosing:
            continue
        start = graph.block_at(interval.start)
        entry = graph.block_at(interval.handler_target)
        if start is not None and entry is not None \
                and start.identity in body \
                and start.identity not in condition:
            entries.add(entry.identity)
    return entries


def _outer_fallthrough(graph: ControlFlowGraph, header: int, target: int,
                       dominators: Dict[int, Set[int]]) -> bool:
    """Whether ``target`` is an inner loop's fallthrough to its outer loop.

    An inner loop that is the outer body's only/last statement exits
    straight to the outer header, or through a jump stub on the inner
    condition's line placed before the inner body work on rotated
    layouts: neither sits after the body, so the body-span test alone
    reads that exit as a break. A break/continue stub jumps on its
    own later line (a later-line or threaded-tail stub), where the
    fallthrough stub jumps on the condition's line; the outer header
    may be a ``while True`` pass-through or outer body work that
    does not branch, and the stub's line separates the two.
    """
    strict = dominators.get(header, set()) - {header}
    if target in strict:
        return True
    if target in graph.jump_stub_blocks + graph.pop_stub_blocks \
            and target not in graph.later_line_jump_stub_blocks \
            and target not in graph.threaded_tail_blocks:
        successors = graph.blocks[target].successors
        return len(successors) == 1 and successors[0] in strict
    return False


def _is_fallthrough_target(ctx: _LoopContext, predecessors: Set[int],
                           target: int, chain_only: bool) -> bool:
    """Whether ``target`` is a fallthrough, not a guard arm/tail.

    A same-line condition-chain block (``chain_only``) sources a
    fallthrough only to the outer header; any other candidate
    target inside the body span is a guard arm, and a dead break
    stub's target is the break tail.
    """
    graph, header = ctx.graph, ctx.header
    if _outer_fallthrough(graph, header, target, ctx.dominators):
        return True
    return not chain_only \
        and not _inside_body_span(graph, header, target, ctx.body) \
        and not _dead_break_stub(graph, target, {header} | predecessors)


def _fallthrough_targets(graph: ControlFlowGraph, header: int,
                         body: Set[int],
                         dominators: Optional[Dict[int, Set[int]]] = None
                         ) -> Set[int]:
    """The header's exit targets, plus a rotated while's preheader exit.

    A target inside the body is not a fallthrough: a ``while True`` head
    merged with its first guard branches conditionally into the body
    arm, and seeding the post-loop tail there would prune the arm's
    terminal blocks out of the body and read them as breaks.
    """
    if dominators is None:
        dominators = _dominators(graph)
    # A while-True guard header branches to a stub straight back to
    # itself (the continue arm, or the closing stub beside a terminal
    # arm) and to the other arm; that other arm is remaining body or
    # a break/terminal arm, not the loop's fallthrough. A rotated
    # inner condition header branches to a stub back to itself (the
    # body entry, the body work merged into the header) and to its
    # fallthrough stub to the outer header; that second stub is what
    # separates it from a guard header.
    header_edges = graph.outgoing_edges(header)
    guard_header = any(
        edge.target_block is not None
        and edge.polarity is not None
        and (edge.target_block == header
             or (edge.target_block in graph.jump_stub_blocks
                 and graph.blocks[edge.target_block].successors == (header,)))
        for edge in header_edges) and not any(
        edge.target_block is not None
        and edge.polarity is not None
        and edge.target_block not in body
        and _outer_fallthrough(graph, header, edge.target_block, dominators)
        for edge in header_edges)
    if not guard_header:
        # A compound ``or`` guard merged into the header branches
        # to its arm from the first block and back to the header
        # from the chain's later blocks, which branch on the
        # first block's line; a genuine condition chain branches
        # to the body entry and the fallthrough, never back.
        chain = {header}
        changed = True
        while changed:
            changed = False
            for identity in sorted(chain):
                for edge in graph.outgoing_edges(identity):
                    if edge.target_block in graph.same_line_branch_blocks \
                            and edge.target_block not in chain \
                            and edge.polarity is not None:
                        chain.add(edge.target_block)
                        changed = True
        guard_header = any(
            edge.target_block == header
            and edge.polarity is not None
            for identity in chain - {header}
            for edge in graph.outgoing_edges(identity))
    if guard_header or header in graph.head_marker_blocks:
        return set()
    # An else-arm break/return guard merged into the header branches
    # conditionally to its arm before the remaining body; that arm is
    # a break/return exit, not the fallthrough after the body. An
    # inner loop's fallthrough to the outer header sits before the
    # remaining body too, and is named by _outer_fallthrough instead.
    # Only the header, a preheader predecessor outside the body, or
    # a same-line condition-chain block can source a fallthrough, so
    # only their outgoing edges are candidates: scanning every
    # conditional edge in the function and running the body-span
    # walk for each is cubic on sequential inner loops. The cheap
    # source test comes first, and the per-target walks are cached
    # within the call, as several candidate edges share a target.
    predecessors = {pred for pred in graph.blocks[header].predecessors
                    if pred not in body}
    sources = {header} | predecessors \
        | set(graph.same_line_branch_blocks)
    eligible = {header} | predecessors
    verdicts: Dict[Tuple[int, bool], bool] = {}
    targets: Set[int] = set()
    for source in sorted(sources):
        for edge in graph.outgoing_edges(source):
            target = edge.target_block
            if edge.polarity is None \
                    or edge.kind not in (EdgeKind.NORMAL,
                                         EdgeKind.CONDITIONAL) \
                    or target is None or target == header \
                    or target in body:
                continue
            key = (target, source not in eligible)
            if key not in verdicts:
                verdicts[key] = _is_fallthrough_target(
                    _LoopContext(graph, header, body, None, dominators),
                    predecessors, target, key[1])
            if verdicts[key]:
                targets.add(target)
    return targets


def _condition_join_exit(graph: ControlFlowGraph, target: int,
                         break_reachable: Set[int]) -> bool:
    """A condition arm's join stub into the merge the break reaches."""
    return (target in graph.jump_stub_blocks
            and _join_block(graph, target)
            or target in graph.pop_stub_blocks) \
        and len(graph.blocks[target].successors) == 1 \
        and graph.blocks[target].successors[0] in break_reachable


def _cleanup_stub_terminals(graph: ControlFlowGraph, start: int) -> Set[int]:
    """Where an END_FOR cleanup stub's own flow lands.

    Through any handler pop stub; the wrapper re-raise is not
    where the stub's own flow lands.
    """
    terminal: Set[int] = set()
    work = [start]
    seen: Set[int] = set()
    while work:
        identity = work.pop()
        if identity in seen:
            continue
        seen.add(identity)
        for edge in graph.outgoing_edges(identity):
            if edge.target_block is None or edge.kind in (
                    EdgeKind.EXCEPTION, EdgeKind.CLEANUP):
                continue
            successor = edge.target_block
            if successor in graph.cleanup_blocks \
                    or successor in graph.pop_stub_blocks:
                work.append(successor)
            else:
                terminal.add(successor)
    return terminal


def _has_orelse(graph: ControlFlowGraph, header: int,
                exits: Sequence[LoopExit],
                dominators: Dict[int, Set[int]]) -> bool:
    """Whether the fallthrough exit lands in an ``else`` clause.

    The break chain -- through any ``finally``/``with`` cleanup copy --
    reaches the merge, skipping the ``else``; so an ``else`` is a
    fallthrough target the break chain cannot reach, however short its
    body. The one fallthrough target that is not an ``else`` on that
    evidence is the bare ``END_FOR`` cleanup stub falling into the merge,
    which the CFG names in ``cleanup_blocks``: a short ``else`` body and
    that stub are the same CFG shape. Without a break, an ``else`` clause
    is indistinguishable from the code after the loop.
    """
    break_targets = {exit_.target_block for exit_ in exits
                     if exit_.kind is ExitKind.BREAK
                     and exit_.target_block is not None}
    if not break_targets:
        return False
    barriers = dominators.get(header, set()) - {header}
    break_reachable = _reachable_from(graph, header, break_targets, barriers)
    for exit_ in exits:
        if exit_.kind is not ExitKind.FALLTHROUGH \
                or exit_.target_block is None \
                or exit_.target_block in break_reachable \
                or exit_.target_block in barriers:
            continue  # the outer header itself, not an else clause
        if _condition_join_exit(graph, exit_.target_block,
                                break_reachable):
            continue  # not an else clause
        target = graph.blocks[exit_.target_block]
        signatures = graph.terminal_copy_signatures
        if header in graph.for_iter_blocks and signatures \
                and signatures[target.identity] \
                and any(signatures[other] == signatures[target.identity]
                        for other in break_targets
                        if other in graph.pop_stub_blocks):
            continue  # the iterator pop and exhaustion duplicate the tail
        if exit_.target_block in graph.cleanup_blocks and \
                _cleanup_stub_terminals(graph, exit_.target_block) \
                <= break_reachable | barriers | {header}:
            continue  # the END_FOR stub to the merge or back to an
            # outer header: an inner loop with no else of its own
        if len(target.offsets) <= 3 and set(target.successors) \
                and set(target.successors) <= barriers | {header}:
            continue  # a bare jump stub back to an outer header (an inner
            # loop with no else; an else continuing the outer loop is the
            # same shape and reads as no else)
        return True
    return False


def _fallthrough_source(ctx: _LoopContext, edge: BlockEdge) -> bool:
    """Whether ``edge`` comes from the condition, not a body guard.

    Branching body work on a multiline condition's closing
    line is absorbed with the first duplicated block as the
    shape's condition DAG, leaving the last duplicated block
    as its body entry: that block branches on a condition
    line, where a break guard in the body branches after the
    condition span (a guard cannot share the closing line --
    the suite there is simple statements only), and it is no
    same-line branch block, its predecessor branching on the
    condition's first line. Condition-line membership is the
    witness, not same-line branching.
    """
    shape = ctx.shape
    if edge.source_block == ctx.header \
            or (shape is None and not edge.is_back):
        return True
    if shape is None or edge.source_block is None:
        return False
    if edge.source_block in shape.condition_blocks \
            + shape.duplicated_blocks:
        return True
    condition_lines = {line for block in shape.condition_blocks
                       + shape.duplicated_blocks
                       if (line := _branch_line(ctx.graph, block))
                       is not None}
    return _branch_line(ctx.graph, edge.source_block) \
        in condition_lines


def _classify_edge(ctx: _LoopContext, edge: BlockEdge,
                   fallthrough_targets: Set[int],
                   source_in_handler: bool) -> Optional[LoopExit]:
    body = ctx.body
    if edge.source_block is None or edge.source_block not in body:
        return None
    if edge.kind in (EdgeKind.EXCEPTION, EdgeKind.CLEANUP):
        return None  # handler ownership is TryRegion's (#461), not a loop exit
    if source_in_handler and edge.exit_kind is ExitKind.RERAISE \
            and edge.source_block not in ctx.graph.bare_raise_blocks:
        return None  # the handler's own re-raise is TryRegion's (#461); a
        # break/continue/return/raise written in the handler is a loop exit
    if edge.is_exit:
        return LoopExit(edge.exit_kind, edge.source_block, None, edge) \
            if edge.exit_kind is not None else None
    if edge.target_block is None or edge.target_block in body:
        return None
    if edge.target_block in fallthrough_targets \
            and edge.polarity is not None \
            and _fallthrough_source(ctx, edge):
        # The header's own exit -- a back edge when it lands on the
        # outer header -- or a rotated while's duplicated condition
        # at the body end exiting to the same target. A guard in the
        # body branching back to that same target is a break
        # threaded straight to the outer header/tail merge, not a
        # second fallthrough.
        kind = ExitKind.FALLTHROUGH
    else:
        kind = ExitKind.BREAK
    return LoopExit(kind, edge.source_block, edge.target_block, edge)


def _closing_back_edge(back_edges: Sequence[BlockEdge]) -> Optional[BlockEdge]:
    """The body's closing fallthrough: the last unconditional back-edge.

    An explicit ``continue`` under a guard jumps back from earlier in the body;
    the closing jump is the final one. A ``continue`` written as the body's
    last statement is that final jump and is indistinguishable from closing.
    """
    if not back_edges:
        return None
    return max(back_edges, key=lambda edge: edge.source_offset)


def _dead_bare_continue(ctx: _LoopContext,
                        closing: Optional[BlockEdge],
                        child_blocks: AbstractSet[int],
                        handler_entries: AbstractSet[int]) -> bool:
    """Whether a dead stub names a bare continue after a child.

    On the SETUP layout a bare ``continue`` after a child loop
    (bare, or last in a try/with/finally wrapper) threads into
    the child's exit landing: the landing block itself jumps
    back, and the continue's own jump stub -- or the work after
    it -- is left dead after the handler, on a line later than
    every reachable body block's branch/jump line. The same
    landing closing the iteration leaves only the handler's
    dead copy, on the handler/cleanup line itself. Dead code
    after a terminal arm is separated by the body shape: here
    nothing but setup before the child sits outside the child
    and its handler, and handler flow itself jumps back where
    a handler is present (a handler returning, with dead work
    after it, does not).
    """
    graph, header, body = ctx.graph, ctx.header, ctx.body
    if closing is None or closing.source_block is None \
            or closing.source_block not in child_blocks \
            or not child_blocks \
            or graph.blocks[closing.source_block].successors != (header,):
        return False  # the landing block itself jumps back; a guard
        # or inner header branching back is closing flow, and the
        # dead stub after it names its break/return arm
    closing_source = closing.source_block
    # A handler copy of the continue jumps on the continue line
    # itself; it is not reachable body code naming a later line.
    lines = [line for identity in body
             if graph.blocks[identity].reachable
             and not ((identity in ctx.copy_blocks
                       or identity in graph.explicit_jump_blocks)
                      and any(entry in ctx.dominators.get(identity, ())
                              for entry in handler_entries))
             for line in (graph.branch_lines[identity]
                          if identity < len(graph.branch_lines) else None,
                          graph.jump_lines[identity]
                          if identity < len(graph.jump_lines) else None)
             if line is not None]
    if not lines:
        return False
    dead = []
    for block in graph.blocks:
        jump_line = graph.jump_lines[block.identity] \
            if block.identity < len(graph.jump_lines) else None
        if not block.reachable and block.successors == (header,) \
                and jump_line is not None and jump_line > max(lines) \
                and block.start_offset \
                > graph.blocks[closing_source].start_offset:
            dead.append(block)
    if not dead:
        return False
    first_child = min(graph.blocks[identity].start_offset
                      for identity in child_blocks)
    for identity in body:
        if identity == header or identity in child_blocks \
                or not graph.blocks[identity].reachable:
            continue
        if any(entry in ctx.dominators.get(identity, ())
               for entry in handler_entries):
            continue
        if graph.blocks[identity].start_offset > first_child:
            return False  # outer code after the child: its dead
            # code is not a bare continue's stub
    # A finally handler entry is its cleanup copy, branching
    # nowhere and jumping to the reraise, not back; an except/
    # with handler branches, and its flow jumps back where the
    # wrapper falls through to the continue.
    if any(_branch_targets(graph, entry)
           for entry in handler_entries & body):
        return any(graph.blocks[identity].reachable
                   and header in graph.blocks[identity].successors
                   and any(entry in ctx.dominators.get(identity, ())
                           for entry in handler_entries)
                   for identity in body)
    return True


def _classify_exits(ctx: _LoopContext, back_edges: Sequence[BlockEdge],
                    child_blocks: AbstractSet[int] = frozenset()
                    ) -> Tuple[LoopExit, ...]:
    """Classify every edge leaving the body, plus non-closing back-edges."""
    graph, header, body, shape = ctx.graph, ctx.header, ctx.body, ctx.shape
    dominators = ctx.dominators
    exits: List[LoopExit] = []
    handler_entries = _claimed_handler_entries(
        graph, header, body, shape, dominators)

    def in_handler(identity: Optional[int]) -> bool:
        return identity is not None and any(
            entry in dominators.get(identity, ()) for entry in handler_entries)

    closing = _closing_back_edge(
        [edge for edge in back_edges if not in_handler(edge.source_block)])
    ctx = _LoopContext(graph, header, body, shape, dominators,
                       _cleanup_copy_blocks(graph, body, shape),
                       handler_entries, ctx.copy_entries, child_blocks)
    for edge in back_edges:
        if in_handler(edge.source_block):
            continue  # handler fallthrough jump back, not a continue statement
        if edge.source_block in child_blocks \
                and edge.kind is not EdgeKind.CONDITIONAL \
                and not (edge.source_block
                         in graph.later_line_jump_stub_blocks
                         and any(predecessor in child_blocks
                                 and (predecessor
                                      in graph.jump_stub_blocks
                                      or predecessor
                                      in graph.pop_stub_blocks)
                                 for predecessor in graph.blocks[
                                     edge.source_block].predecessors)
                         and any(not _branch_targets(graph, predecessor)
                                 and predecessor
                                 not in graph.jump_stub_blocks
                                 and predecessor
                                 not in graph.pop_stub_blocks
                                 for predecessor in graph.blocks[
                                     edge.source_block].predecessors
                                 if graph.blocks[predecessor].reachable)):
            continue  # a child loop's exit flow closing this iteration:
            # its break/fallthrough stub jumping to this header binds
            # the child, however guard-like its witness reads here.
            # A conditional edge straight from the child condition
            # to this header is the SETUP layout's threaded
            # else-continue, named by its dead jump stub and the
            # remaining work the other arm reaches; a plain child
            # fallthrough carries neither and reads closing.
        if edge.source_block is not None and _is_continue(ctx, edge, closing):
            exits.append(LoopExit(ExitKind.CONTINUE, edge.source_block, header, edge))
    if closing is not None and closing.source_block is not None \
            and not any(exit_.kind is ExitKind.CONTINUE for exit_ in exits) \
            and _dead_bare_continue(ctx, closing, child_blocks,
                                    handler_entries):
        exits.append(LoopExit(ExitKind.CONTINUE, closing.source_block,
                              header, closing))

    # A compound/duplicated condition exits through several stubs to
    # the same merge (an outer header, or a tail one arm names
    # directly and another through a stub); the shape names one,
    # its equivalents name the rest.
    fallthrough_targets = _fallthrough_targets(graph, header, body,
                                               dominators)
    if shape is not None:
        fallthrough_targets.update(shape.fallthrough_equivalents)
        fallthrough_targets.update(_fallthrough_equivalents(
            _DagContext(graph, dominators, frozenset(), body),
            shape.body_entry, shape.fallthrough_block))
    for identity in sorted(body):
        for edge in graph.outgoing_edges(identity):
            if edge in back_edges:
                continue  # back-edges are closing/continue flow,
                # already classified above; an inner continue to a
                # shared condition block outside the body is not
                # also a break
            classified = _classify_edge(ctx, edge, fallthrough_targets,
                                        in_handler(edge.source_block))
            if classified is not None:
                exits.append(classified)
    exits.sort(key=lambda exit_: (exit_.kind.value, exit_.source_block,
                                  -1 if exit_.target_block is None else exit_.target_block))
    return tuple(exits)


def _enclosing_inner_headers(ctx: _LoopContext,
                             headers: AbstractSet[int]) -> Set[int]:
    """Shape-less inner headers inside an enclosing try/with.

    Such an inner loop in this body never reaches this loop's
    back-edge source (it exits only through the handler, or not
    at all), and no terminal/break arm pattern names it: its
    header is body code by domination and unconditional entry
    from body code inside the wrapper interval (the try/with
    entry block), where a following sequential loop's header,
    though dominated by this condition header, is entered from
    its fallthrough, a break guard's branch or a handler break
    pop, and sits outside the wrapper interval.
    """
    graph, header, body, shape = ctx.graph, ctx.header, ctx.body, \
        ctx.shape
    return {edge.target_block
            for edge in graph.edges
            if edge.source_block is not None
            and edge.target_block is not None
            and edge.source_block in body
            and edge.target_block in headers
            and edge.target_block != header
            and edge.target_block not in body
            and edge.kind is EdgeKind.NORMAL
            and edge.polarity is None
            and edge.source_block != header
            and (shape is None or edge.source_block not in
                 shape.condition_blocks + shape.duplicated_blocks)
            and any(
                interval.start
                <= graph.blocks[edge.target_block].start_offset
                < interval.end
                and (graph.blocks[edge.source_block].start_offset
                     == interval.start
                     or (edge.source_block
                         not in graph.pop_stub_blocks
                         + graph.jump_stub_blocks
                         and interval.start
                         <= graph.blocks[edge.source_block]
                         .start_offset))
                for interval in graph.intervals)
            and header in ctx.dominators.get(edge.target_block, ())}
