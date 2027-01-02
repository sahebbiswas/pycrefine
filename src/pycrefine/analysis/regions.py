"""Structured region recovery over the CFG (#459), shadow only: loops first (#460).

Build/test order is ``LoopRegion`` before ``TryRegion`` (#459 section 4); emission
migration keeps try/handler priority once both exist. This module recovers loop
identity from back-edges and their header -- never from NOP heads, alias heads or
loop-end scans, the heuristics ``LoopRegion`` is named to retire when emission
migrates. Nothing consumes the result yet, so no decompiler output changes, and
shadow agreement alone is not migration: the named heuristics are deleted in the
change that takes over loop emission, per the heuristic-retirement criterion
(#117 section 9).

A loop is a natural loop: a header block targeted by a reachable back-edge, plus
every reachable block that can reach a back-edge source without passing the
header. Nested loops are separate regions because they have separate back-edges,
even with no statement between their heads. Exit edges leaving the body are
classified here, where ownership lives: ``break`` (to outside, skipping the
``else``), ``continue`` (a back-edge that is not the body's closing fallthrough),
``fallthrough`` (the header's own exit, into ``else`` or past the loop), and the
evidence's ``return``/``raise``/``reraise``, which stay distinct. Exception and
cleanup transfers are not classified here; handler ownership is ``TryRegion``'s
(#461), and an edge serving a protected interval inside a loop is not a loop exit.

Known limits, stated rather than guessed around, each tracked separately
(#532, #534, #536, #539, #540, #541) before emission migration. A rotated
``while`` is recognised structurally: a condition DAG (compound ``and`` /
``or`` conditions included) from the header to the body entry and the
fallthrough after the body, mirrored by a duplicated DAG at the body end
jumping back to the body entry; the two headers fold into one loop only
when every back-edge to the body entry comes from that duplicated DAG or
is an inner loop's explicit ``continue`` to the shared condition, so
a genuine inner header is not folded away. An explicit ``continue`` is
recognised by its guard witness -- the guard's other branch reaches remaining
body work flowing back to the header, or only an exit guard after an explicit
stub jumping on a later line than its guard -- so the cleanup copies of a
terminal return arm, however many ``with`` layers deep, are body-end flow, not
a continue, even when the guard's else arm holds the remaining work: the arm
must also reach the jumping block by normal flow, which a terminal arm's
copies do only on the suppressed-exception path. An else-arm ``continue``
threaded into its guard on the SETUP layout is named by the dead jump stub
that threading leaves before the remaining work. Work before an explicit
``continue`` is named by the jump's own line, later than the work's, where a
branch-end arm's jump sits on the work's line; branching work before a
``break`` is named by the pop stub inside the would-be terminal region, not
only at its entry. A guard is not a condition DAG: its arm sits before the
remaining body where a genuine fallthrough sits after it, a duplicated
condition is entered from a preheader condition, and an else-arm ``break``
threaded to the tail is named by the ``while True`` head marker or the dead
jump stub threading leaves, a compound chain's later blocks branching on its
first block's line where a guard after a genuine condition branches later; a
later break guard reaches the same tail from after the dead stub, where a
genuine condition's else-break guard sits before it, and a final break
guard's ``NOP``-only arm falling into the tail is not a return arm. A
``while True`` guard header folds with its pass-through header (either arm
continuing, a compound/cleanup continue guard, or one after an inner loop),
so it recovers as one loop rather than a phantom child -- except a
continue guard wrapped in a ``with`` (the ``with`` outside the guard,
where a ``with`` inside the guard's arm folds), which recovers a phantom
child on 3.10-3.13, the validator flagging the crossing bodies some
spellings produce -- and its break /
return arms through cleanup are exits: the inline cleanup copy jumps to the
merge tail, and a break threaded straight to that tail is named by the tail
starting at least two lines past the guard, the ``break`` statement sitting
between. An inner loop first or only in the outer body is not that
guard: its header has a condition/duplicated shape of its own, its
fallthrough arm holds the remaining outer work and closing jump or
exits straight to the outer header through stubs on the condition's
line (a separate stub per condition copy, one merge), and that exit
flow closing the outer iteration is neither a ``break`` nor an outer
``continue``, where a break/continue stub jumps on its own later line.
The same ownership holds for an inner loop last in a ``try``/``with``/
``finally`` wrapper, an ``if`` arm or after a sequential sibling: its
exit landing chain -- cleanup/pop stubs and single-successor cleanup
work to the closing stub, or the wrapper's ``else``/cleanup work block
whose jump closes the iteration -- and the guard/condition before it
branching to a body-end stub on its own line bind the child, inventing
no outer ``continue``, including where that guard is merged into the
``while True`` header itself (3.14/3.15) and the arm holds a
``try``/``with`` setup chain; a
``try`` wrapping the inner loop starts in its condition, so its
handler and ``else`` are outer body code and a handler ``break`` is
the outer loop's, not an inner ``break`` or loop ``else`` -- also
where an inner ``with``/``try``/``finally`` splits that enclosing
interval into fragments starting inside the inner body, every
fragment sharing the handler target the enclosing fragment names.
An inner ``else`` clause continuing the outer loop from inside
such a wrapper keeps that ``continue`` where remaining outer work
after (or inside) the wrapper is what its jump back skips and the
inner ``break`` reaches through the wrapper cleanup -- bare, work
before it, or under a guard, in a ``with``, ``finally`` or
``except`` wrapper, nested wrappers and sequential children
included, and under a ``while`` outer where that work merges into
the duplicated condition block -- where a branching clause in the
same wrapper falls through the cleanup to that work and stays
closing flow. The same witness covers a ``return``/``raise`` tail
inside the wrapper in place of that work, and a nested loop in
the clause before its ``continue`` -- carrying its own ``break``,
and work in its own ``else``, included -- whose fallthrough
landing is the jump the remaining work names, however the cleanup
splits that jump from any guard. A guard ``continue`` in the
clause with work after it is named by its stub sitting before
that work, which flows on to the merge the inner ``break``
reaches: a tail ``continue`` merged with that landing is code
the jump skips, where a branching clause closing the iteration
branches to its merge stub after the work, or its work jumps
straight back with nothing past it. With no ``break`` in the
child there is no such witness -- the work after the clause is
dead and may be optimised away -- so work before an explicit
``continue`` there is named by the jump's own later line, and a
bare one by that line on 3.12+ alone.
A guard after a child loop is outer body code the same way: its
work-before-``continue`` arm and its cleanup copy carry explicit
jump evidence the child's exit landing chain stops at, a bare arm
spelled on the guard's line (``if q(): continue``) is named by
its stub sitting before the remaining work the guard's other
branch reaches, where a body-end stub sits after the arm it
closes, and an inner ``else`` clause holding that cleanup copy
(``else: try: continue finally: clean()``) keeps the outer
``continue``, its guard being the inner header whose other branch
is the inner body -- work before the copy on the ``try`` line
itself leaving only one marker line, that clause is named by the
inner ``break`` reaching the remaining work its jump back skips.
An inner
``while`` continue guard under a ``while``/``while True`` outer jumps
to the condition block the outer header shares -- the first block of
a compound condition DAG, whose later blocks branch to the body entry
and the fallthrough merge -- and that back-edge is the inner loop's
``continue`` (its exit still targets the inner header), not a
``break`` with a spurious ``else``, whether the arm is a bare stub,
work before the ``continue`` or a cleanup copy; a nested ``while
True`` head marker behind a separate outer pass-through likewise
names the inner loop, its break stub jumping to the outer header
exactly as a continue stub does. An inner
``else: continue`` threaded to the outer header jumps on the
``continue`` line -- a threaded-tail stub, or the dead stub SETUP
threading leaves -- and keeps the outer ``continue`` under
``while``/``while True`` outers, where the inner fallthrough stub
jumps on the condition's line.
A compound guard spanning lines is guard-only by its operand
lines, the jump carrying the statement's opening line behind its later
operands, where body work before a duplicated condition steps back to the
condition's line; an ``or`` guard chain merged into the header branches
back to it and is not a condition DAG, whose next block never does. An arm
holding an inner loop, an ``assert`` or a ``try`` before its ``break`` is
body code up to the break merge -- the inner loop a child, the raise an
exit, the post-loop tail outside -- where a following loop a break guard
threads straight to sits after the closing jump and fallthrough seed the
arm entry precedes. Handler discovery repeats as the body expands, so a
terminal or break arm holding a ``try`` claims its handler once the arm is body code, with the
handler's break copy merged into the tail pruned back out as the merge. What remains
indistinguishable: a bare ``continue`` as the body's last statement (body-end flow on every
layout), a guarded one as the last statement (body-end in a ``for`` loop and on non-rotated
layouts, a continue on rotated layouts), a ``continue`` on its guard's line with only an exit
guard after it, a ``continue`` whose other arm breaks, leaving the remaining work unreachable, a
guard whose arm is the last statement (``if x: g()`` is the same CFG as ``if not x: continue;
g()`` on some layouts), work and ``continue`` on one line (``if x: g(); continue``, whose jump
sits on the work's line like a branch-end arm's), a ``pass`` arm in an ``except`` wrapper with no
work after the branch on 3.13+ -- ``if``/``else``, no-``else``, or a second match arm after a
capture pattern (threaded back exactly as a ``continue`` stub; 3.11/3.12 merge), a one-line
arm ``continue`` over work inside the wrapper on 3.11+ (the same CFG and lines as a one-line work
arm beside a two-statement sibling, so it reads as closing flow), and a conditional branch out of
the body to the loop's merge, reported as ``break`` whether the source spelled ``break`` or a
guard the compiler lowered to the same edge. Where the compiler threads ``break`` straight to the
following tail, that exit can still read as ``return`` on some layouts (#534) -- the loop-``else``
terminal variants, one-line break, semicolon tail and work before the break included, are
distinguished by the CFG's pop-stub line signal, but a ``while`` break, a break with no ``else``
and a break threaded through cleanup have no such marker; a ``while True`` break threaded to an
implicit or bare tail likewise
reads as ``return`` on some layouts, the tail carrying no work to name it. A
``while True`` guard whose ``else`` arm returns with no work after it reads
as fallthrough on the SETUP layout, the arm sitting where a condition's
fallthrough would; an ``or`` break guard with work after it likewise reads
as fallthrough plus break there, its second block branching to the
remaining work like a condition's, and an arm holding an ``assert``, a
``try`` or a ``with`` before its ``break``, with remaining work after it
(and an ``assert`` arm even without it) and a bare ``return`` tail,
invents an ``else`` on 3.10 and 3.12-3.15, the bare tail sitting where
an ``else`` clause would; only a tail whose work spans enough lines
past the break pop names the merge and reads correctly -- a short tail
can still invent the ``else`` -- as does the bare tail on 3.9/3.11. Comprehensions inlined on 3.12+, ``SEND`` delegation loops
and ``async for`` also carry back-edges and can recover as loops or extra
nesting, since the evidence vocabulary does not yet name them (#532); an
explicit ``continue`` in an except clause is not reported, being
indistinguishable from the handler's fallthrough jump back (#536), and a
``continue`` written inside a ``finally`` body is not reliably distinguished
either; a loop inside a ``finally`` body recovers once per cleanup copy
(#539); loops sharing one header block, or with no distinct outer
back-edge at all -- a ``while True`` whose first body statement
is an inner ``while`` on 3.9, and on 3.9 a nested ``while True``
with an inner ``break`` whenever the inner loop is the outer
body's first or last statement: work before it with the inner loop
last merges, as does no work before it with outer work or an outer
break guard after it and a following tail, and only work on both
sides of the inner loop separates the pair; with a ``continue``
guard beside the ``break``, work before the inner loop and the
inner loop last, the merged tree is one the validator itself
flags. A nested ``while True`` with no ``break`` (plain, ``continue`` or
``return`` inner body, in any position, on every layout: the outer
iteration never repeats, so only the inner loop carries a
back-edge), a nested ``while True`` whose inner ``break`` sits
beside a ``continue`` with no statement before the inner loop on
3.10-3.13, a triple-nested ``while True`` break, a ``while True``
sequential ``while`` then ``for`` on 3.9, and a nested rotated
``while`` whose inner condition is the outer body entry -- recover
with merged or shifted identity (#540); ``else: pass`` with a break
reads as no ``else`` on 3.9, where the clause optimises away entirely, and an
``else`` that continues an outer loop reads as no ``else`` on some
layouts. With no outer work after the inner loop for that
``continue`` to skip, work before it still reads as a ``continue``
on every layout, and a bare one on 3.12+, the jump carrying its
own later line; the other spellings read as closing flow in a
``for`` outer -- under a guard, in a ``with``, in a
``try``/``except``, or through a ``finally`` cleanup copy, whose
jump back is exactly the copy of a clause merely closing the
iteration, branching clause, branching ``finally`` and guard in
the clause included -- and under a ``while`` outer the rotated
layout keeps that ``continue`` on 3.10-3.13 in each of those
spellings and reads it as closing flow on 3.9 and 3.14/3.15, where
a branching or ``finally``-pass closing clause invents no
``continue`` on any layout. A wrapper around the inner loop with
that ``else`` ``continue`` last inside it reads differently
again: a ``with`` or ``finally`` wrapper keeps the ``continue``
on every layout under either outer, where an ``except`` wrapper
reads as closing flow under a ``for`` outer on every layout --
a guard ``continue`` with work after it in the clause excepted,
named by its stub before that work -- and under a ``while``
outer keeps it only for a bare ``continue`` on 3.10-3.12, work
before it on 3.10, and a guard on 3.10-3.13. A branching
clause on an inner loop with no ``break`` exit reads the other way,
as the guard-after-a-child ``continue`` its CFG also spells.
Shapes with no reachable back-edge recover no loop (#541): an outer loop
whose inner loop's ``else`` breaks out of it vanishes, only the inner loop
recovering. Identity is claimed only for shapes tests assert on every layout.

The semantic-identity harness skeleton (#464) is :func:`semantic_signature`: a
nested tuple of region shape and exit kinds with no offsets, block identities or
interval identities, so the same source compiled on 3.9-3.15 is asserted against
one expected signature per shape in CI. Identity assertions activate per layer
as each region type lands; this layer asserts loops.
"""
from collections import Counter
from dataclasses import dataclass, replace
from typing import (AbstractSet, Dict, Iterator, List, Optional, Sequence,
                    Set, Tuple)

from .cfg import (BlockEdge, ControlFlowGraph, _can_reach_header, _dominators,
                  _reraise_only)
from .evidence import EdgeKind, ExitKind
from .loop_arm import (_break_arm_entry, _break_arm_region, _handler_break_copy,
                       _sequential_break_copy, _terminal_region, _terminal_skip)
from .loop_child import (_HeaderEdges, _child_exit_blocks,
                         _share_inner_continue_edges)
from .loop_continue import _LoopContext, _copy_entries
from .loop_exits import (LoopExit, _claimed_handler_entries, _classify_exits,
                         _fallthrough_targets, _has_orelse)
from .loop_dag import _DagContext, _branch_targets, _duplicated_equivalents
from .loop_shape import (_LoopShape, _condition_dag, _condition_shape,
                         _duplicated_dag, _duplicated_shape,
                         _guard_header_fold, _natural_core, _reachable_from)

__all__ = ["LoopExit", "LoopRegion", "RegionTree", "recover_loop_regions",
           "semantic_signature", "validate_loop_regions"]


@dataclass(frozen=True)
class LoopRegion:  # pylint: disable=too-many-instance-attributes
    """One recovered loop: header, body blocks, exits and nested loops.

    ``identity`` is canonical order by header offset within one code object;
    it is not part of the semantic signature. ``body_blocks`` includes the
    header. ``has_orelse`` records a fallthrough exit the break chain cannot
    reach, which is where an ``else`` clause sits.
    """

    identity: int
    header_block: int
    body_blocks: Tuple[int, ...]
    back_edges: Tuple[BlockEdge, ...]
    exits: Tuple[LoopExit, ...]
    has_orelse: bool
    parent: Optional[int]
    children: Tuple[int, ...]

    def exit_kinds(self) -> Tuple[ExitKind, ...]:
        """The distinct exit kinds present, in vocabulary order."""
        present = {exit_.kind for exit_ in self.exits}
        return tuple(kind for kind in ExitKind if kind in present)


@dataclass(frozen=True)
class RegionTree:
    """The recovered regions of one code object; loops only in this layer."""

    loops: Tuple[LoopRegion, ...]
    roots: Tuple[int, ...]

    def loop(self, identity: int) -> LoopRegion:
        """The loop with ``identity``, or raise ``IndexError``."""
        if not 0 <= identity < len(self.loops):
            raise IndexError(f"no loop {identity!r} in a tree of {len(self.loops)} loops")
        return self.loops[identity]


def _outgoing_from(graph: ControlFlowGraph, sources: AbstractSet[int]
                   ) -> Iterator[BlockEdge]:
    """Outgoing edges of ``sources`` in block order, via the index."""
    for identity in sorted(sources):
        yield from graph.outgoing_edges(identity)


def _handler_blocks(graph: ControlFlowGraph, header: int, body: Set[int],
                    dominators: Dict[int, Set[int]],
                    shape: Optional[_LoopShape] = None) -> Set[int]:
    """Blocks dominated by a handler entry this loop owns.

    A break/return written in an except clause is a loop exit, so handler
    code is body code. When the handler exit is the loop's only exit, the
    handler entry also dominates the merge and everything after it; the
    caller prunes that post-loop tail back out. Which handlers this
    loop owns -- a ``try`` inside the body, never the enclosing
    ``try`` wrapping it, whose split interval fragments starting in
    the body would otherwise claim its handler here -- is
    :func:`_claimed_handler_entries`.
    """
    handler_blocks: Set[int] = set()
    for entry in _claimed_handler_entries(graph, header, body, shape,
                                          dominators):
        handler_blocks.update(block.identity for block in graph.blocks
                              if entry in dominators.get(block.identity, ()))
    return handler_blocks


def _merge_seeds(ctx: _LoopContext, handler_blocks: Set[int]) -> Set[int]:
    """First post-loop blocks: the fallthrough target and handler break merges.

    A handler break jumps (through any cleanup copy, whose entry is an
    interval end and is body code, not the merge) to the merge. That jump
    target seeds the post-loop tail even when the handler entry dominates
    it, which is what stops a following loop being recovered as a child.
    A jump to a handler-internal merge that dominates the true merge, or
    to a block that flows back to the header, is handler code, not a seed.
    """
    graph, header, body, shape = ctx.graph, ctx.header, ctx.body, ctx.shape
    dominators = ctx.dominators
    seeds = ({shape.fallthrough_block} | set(shape.fallthrough_equivalents)
             if shape is not None
             else _fallthrough_targets(graph, header, body, dominators))
    barriers = dominators.get(header, set()) - {header}
    interval_ends = set()
    for interval in graph.intervals:
        start = graph.block_at(interval.start)
        if start is not None and start.identity in body | handler_blocks:
            interval_ends.add(interval.end)
    candidates: Set[int] = set()
    exit_candidates: Set[int] = set()
    for edge in _outgoing_from(graph, handler_blocks):
        assert edge.source_block is not None
        if edge.target_block is None \
                or edge.target_block in body \
                or edge.target_block == header:
            continue
        if _handler_break_copy(graph, edge):
            candidates.add(edge.target_block)
            exit_candidates.add(edge.target_block)
            continue
        if edge.kind is not EdgeKind.NORMAL or edge.polarity is not None:
            continue
        sequential_copy = _sequential_break_copy(graph, edge, seeds)
        if edge.target_block == edge.source_block + 1 \
                and not sequential_copy:
            continue  # only a non-sequential unconditional jump can be
            # a break, or handler work falling through sequentially
            # into the break pop merged with the tail's return, past
            # the fallthrough/else seed: that copy is the merge, not
            # a handler return arm, although it sits at the handler
            # interval's end like a cleanup copy
        if not sequential_copy \
                and graph.blocks[edge.target_block].start_offset \
                in interval_ends:
            continue  # a cleanup copy the break/return passes through
        if _can_reach_header(graph, edge.target_block, header, barriers):
            continue  # handler fallthrough flow back to the header
        if _reraise_only(graph, edge.target_block):
            continue  # the handler wrapper's re-raise leaf is not the merge;
            # seeding it would prune it from the body and read the jump to
            # it as a break (conditional finally / try inside finally, 3.9)
        candidates.add(edge.target_block)
        if edge.source_block in graph.pop_stub_blocks or \
                graph.blocks[edge.source_block].start_offset in interval_ends:
            exit_candidates.add(edge.target_block)
    if exit_candidates:
        # A handler break leaves through its pop stub (``POP_EXCEPT`` and a
        # jump) or a cleanup copy (break through with/finally inside the
        # handler); that jump's target is the merge. Downstream jumps in
        # the code after the loop (a wrapped following loop's cleanup, a
        # following loop-else merge) are exit candidates too, but the merge
        # dominates them, so only undominated exit candidates seed: keeping
        # the tail instead would recover the following loop as a child.
        # Handler-internal merges are jumped to from arm code, not from a
        # stub or cleanup copy, so they drop out here as well. Sequential
        # handler-break loops seed at the first merge, whose reachable tail
        # covers the rest.
        # A break through a finally copy inside the handler jumps from
        # copy code that is neither stub nor interval-end entry on the
        # SETUP layout; its merge is still the single-predecessor candidate
        # dominating the downstream exit candidates. A handler-internal
        # merge has several predecessors (both arms), so it does not
        # qualify and the exit candidate after it seeds instead.
        single = {candidate for candidate in candidates
                  if len(graph.blocks[candidate].predecessors) == 1
                  and any(candidate in dominators.get(other, ())
                          for other in exit_candidates)}
        pool = exit_candidates | single
        seeds.update(candidate for candidate in pool
                     if not any(other != candidate
                                and other in dominators.get(candidate, ())
                                for other in pool))
        return seeds
    seeds.update(candidate for candidate in candidates
                 if not any(other != candidate
                            and candidate in dominators.get(other, ())
                            for other in candidates))
    return seeds


def _natural_body(graph: ControlFlowGraph, header: int,
                  back_sources: Sequence[int], dominators: Dict[int, Set[int]],
                  shape: Optional[_LoopShape] = None) -> Set[int]:
    """The loop body: natural loop, handler code and guarded arms.

    Reverse reachability from the back-edge sources gives the natural loop,
    but a ``return``/``raise`` branch inside the body never reaches a
    back-edge source, an arm holding an inner loop or an ``assert``
    before its ``break`` reaches only the break merge, and handler
    code is reached by exception transfer; all are added below, with
    the post-loop tail the handler entry may dominate pruned back
    out. Discovery repeats as the body expands: a terminal or break
    arm holding a ``try`` claims its handler only once the arm is
    body code, and that handler's own arms then expand the same way.
    """
    body = _natural_core(graph, header, back_sources)
    barriers = dominators.get(header, set()) - {header}
    interval_starts = {interval.start for interval in graph.intervals}
    terminal_added: Set[int] = set()
    arm_added: Set[int] = set()
    while True:
        handler_blocks = _handler_blocks(graph, header, body, dominators,
                                         shape)
        seeds = _merge_seeds(
            _LoopContext(graph, header, body, shape, dominators),
            handler_blocks)
        post_loop = _reachable_from(graph, header, seeds, barriers)
        added = handler_blocks - post_loop - body
        body.update(added)
        # Terminal branches: a guarded return/raise arm, from the
        # header block or any body/handler block, spanning as many
        # blocks as it needs. A jump stub straight to the merge is
        # a break, not a terminal branch; where the compiler threads
        # that break to the following return block the two are the
        # same shape and the exit can read as return (#534).
        changed = True
        while changed:
            changed = False
            for edge in _outgoing_from(graph, body):
                if edge.target_block is None:
                    continue
                # A guarded arm branches to the terminal region; a
                # return/raise through with/finally/try-else cleanup
                # instead falls through unconditionally from body
                # code into the cleanup copy that ends in the exit,
                # so unconditional edges count too. The post-loop
                # tail is forbidden either way, which is what stops
                # body flow into the merge reading as a terminal
                # branch.
                if _terminal_skip(graph, edge, arm_added,
                                  interval_starts, back_sources):
                    continue
                if edge.kind not in (EdgeKind.NORMAL,
                                     EdgeKind.CONDITIONAL) \
                        or edge.target_block in body \
                        or edge.target_block in post_loop:
                    continue
                region = _terminal_region(
                    graph, edge.target_block,
                    (body - terminal_added - arm_added) | post_loop
                    | barriers | {header})
                if region is not None:
                    # Arms sharing one cleanup copy (a ternary return
                    # through with) reach a block an earlier arm
                    # already added; that block is terminal code, not
                    # the body flow the forbidden set exists to keep
                    # out.
                    added.update(region - body)
                    terminal_added.update(region)
                    body.update(region)
                    changed = True
        # Break arms: a guard branch into an arm holding an inner
        # loop, an assert/raise or a try before its break. The arm
        # entry sits before the closing jump, the fallthrough seed
        # or the dead closing stub the layout leaves at the body
        # end; a following loop a break guard threads straight to
        # sits after all three and is not an arm.
        boundary = max(
            [graph.blocks[source].start_offset for source in back_sources]
            + [graph.blocks[seed].start_offset for seed in seeds]
            + [graph.blocks[stub].start_offset
               for stub in graph.jump_stub_blocks
               if not graph.blocks[stub].reachable
               and graph.blocks[stub].successors == (header,)],
            default=-1)
        for edge in _outgoing_from(graph, body):
            if not _break_arm_entry(graph, edge, body, post_loop,
                                    boundary):
                continue
            assert edge.target_block is not None
            region = _break_arm_region(
                graph, edge.target_block,
                (body - terminal_added - arm_added) | barriers | {header},
                post_loop, terminal_added | arm_added)
            if region is not None:
                added.update(region - body)
                arm_added.update(region)
                body.update(region)
        if not added:
            return body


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
    while True:
        guard_fold = _guard_header_fold(graph, by_header, dominators)
        if guard_fold is not None:
            header, guard = guard_fold
            by_header[header].extend(by_header.pop(guard))
            shapes.pop(guard, None)
            continue
        candidates = []
        for header in by_header:
            for body_entry in by_header:
                if body_entry == header:
                    continue
                core = _natural_core(
                    graph, header,
                    [edge.source_block for edge in by_header[header]
                     if edge.source_block is not None]) | _natural_core(
                    graph, body_entry,
                    [edge.source_block for edge in by_header[body_entry]
                     if edge.source_block is not None])
                ctx = _DagContext(graph, dominators, set(by_header), core)
                dag = _condition_dag(ctx, header, body_entry)
                if dag is None:
                    continue
                blocks, fallthrough = dag
                equivalents = _duplicated_equivalents(
                    ctx, body_entry, fallthrough, by_header[body_entry])
                duplicated = _duplicated_dag(
                    replace(ctx, equivalents=equivalents), body_entry,
                    fallthrough, by_header[body_entry], True)
                if duplicated is None:
                    continue
                dup_blocks, dup_stubs, _used = duplicated
                shape = _LoopShape(
                    tuple(sorted(blocks)), body_entry, fallthrough,
                    tuple(sorted(dup_blocks)), tuple(sorted(dup_stubs)),
                    tuple(sorted(equivalents)))
                candidates.append((graph.blocks[header].start_offset,
                                   header, body_entry, shape))
        if not candidates:
            return shapes
        _offset, header, body_entry, shape = max(candidates)
        by_header[header].extend(by_header.pop(body_entry))
        shapes[header] = shape
        shapes.pop(body_entry, None)


def _loop_headers_and_shapes(graph: ControlFlowGraph,
                             dominators: Dict[int, Set[int]]
                             ) -> Tuple[List[int], Dict[int, List[BlockEdge]],
                                        Dict[int, _LoopShape]]:
    """Loop headers, back-edges and shapes, from the CFG alone.

    Reachable back-edges grouped by header, rotated/guard headers
    folded into their loop, a rotated outer loop's duplicated
    closing edges shared with the inner header they target, and an
    inner continue edge to a shared condition block shared with
    the inner loop it continues.
    Recovery and validation both read this: a non-header back-edge
    target is sound only as a folded shape's verified body entry.
    """
    by_header: Dict[int, List[BlockEdge]] = {}
    for edge in graph.edges:
        if not edge.is_back or not edge.connects_blocks:
            continue
        if edge.kind in (EdgeKind.EXCEPTION, EdgeKind.CLEANUP):
            continue
        if edge.source_block is None or edge.target_block is None:
            continue
        if not graph.blocks[edge.source_block].reachable:
            continue
        if edge.target_block not in dominators.get(edge.source_block, ()):
            continue  # a jump back to a merge the header does not dominate
            # (handler cleanup to post-loop code) is not a loop back-edge
        by_header.setdefault(edge.target_block, []).append(edge)
    by_target = {header: list(edges) for header, edges in by_header.items()}
    shapes = _merge_rotated_headers(graph, by_header, dominators)
    headers = sorted(by_header,
                     key=lambda header: graph.blocks[header].start_offset)
    for header in headers:
        if header in shapes:
            continue
        core = _natural_core(
            graph, header,
            [edge.source_block for edge in by_header[header]
             if edge.source_block is not None])
        ctx = _DagContext(graph, dominators, set(by_header), core)
        shape = _condition_shape(ctx, header)
        if shape is not None:
            # A rotated outer loop whose body entry is an inner loop's
            # condition block keeps its duplicated closing flow: those
            # back-edges target the body entry, which is also the inner
            # header, so they are assigned to both loops.
            entry_core = _natural_core(
                graph, shape.body_entry,
                [edge.source_block
                 for edge in by_target.get(shape.body_entry, [])
                 if edge.source_block is not None])
            dup_ctx = _DagContext(graph, dominators, set(by_header),
                                  core | entry_core)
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
                shape = _LoopShape(
                    shape.condition_blocks, shape.body_entry,
                    shape.fallthrough_block, tuple(sorted(dup_blocks)),
                    tuple(sorted(dup_stubs)), tuple(sorted(equivalents)))
                by_header[header].extend(
                    edge for edge in used if edge not in by_header[header])
            shapes[header] = shape
            continue
        shape = _duplicated_shape(ctx, header, by_header[header])
        if shape is not None:
            shapes[header] = shape
    _share_inner_continue_edges(
        graph, headers,
        _HeaderEdges(by_header, by_target, shapes, dominators))
    return headers, by_header, shapes


def recover_loop_regions(graph: ControlFlowGraph) -> RegionTree:
    """Recover the loop regions of one code object from its CFG. Pure.

    Dead back-edge copies (unreachable sources) recover nothing.
    """
    dominators = _dominators(graph)
    headers, by_header, shapes = _loop_headers_and_shapes(graph, dominators)
    bodies = {header: _natural_body(
        graph, header,
        [edge.source_block for edge in by_header[header]
         if edge.source_block is not None], dominators, shapes.get(header))
        for header in headers}
    identity_of = {header: identity for identity, header in enumerate(headers)}

    def parent_of(header: int) -> Optional[int]:
        containers = [other for other in headers
                      if other != header and header in bodies[other]
                      and bodies[header] <= bodies[other]]
        if not containers:
            return None
        innermost = min(containers, key=lambda other: len(bodies[other]))
        return identity_of[innermost]

    parents = {header: parent_of(header) for header in headers}
    copy_entries = _copy_entries(graph)
    loops = []
    for header in headers:
        body = bodies[header]
        child_blocks = _child_exit_blocks(
            graph, header, body,
            {other: (bodies[other], shapes.get(other))
             for other in headers}, dominators)
        exits = _classify_exits(
            _LoopContext(graph, header, body, shapes.get(header),
                         dominators, copy_entries=copy_entries),
            by_header[header], frozenset(child_blocks))
        has_orelse = _has_orelse(graph, header, exits, dominators)
        children = tuple(identity_of[other] for other in headers
                         if parents[other] == identity_of[header])
        loops.append(LoopRegion(identity_of[header], header, tuple(sorted(body)),
                                tuple(by_header[header]), exits, has_orelse,
                                parents[header], children))
    roots = tuple(loop.identity for loop in loops if loop.parent is None)
    return RegionTree(tuple(loops), roots)


LoopSignature = Tuple[str, bool, Tuple[str, ...], Tuple["LoopSignature", ...]]


def semantic_signature(tree: RegionTree) -> Tuple[LoopSignature, ...]:
    """The offset-free semantic shape of a region tree (#464 harness skeleton).

    Nested tuples of ``("loop", has_orelse, exit_kinds, children)`` in source
    order. No offsets, block identities or interval identities appear, so one
    expected signature asserts the same source on every layout, 3.9-3.15.
    """

    def loop_signature(identity: int) -> LoopSignature:
        loop = tree.loop(identity)
        return ("loop", loop.has_orelse,
                tuple(kind.value for kind in loop.exit_kinds()),
                tuple(loop_signature(child) for child in loop.children))

    return tuple(loop_signature(root) for root in tree.roots)


def _validate_links(tree: RegionTree, loop: LoopRegion) -> List[str]:
    """Parent/child link agreement for one loop, both directions."""
    problems: List[str] = []
    if len(set(loop.children)) != len(loop.children):
        problems.append(f"loop {loop.identity}: duplicate children")
    if loop.parent is not None and 0 <= loop.parent < len(tree.loops) \
            and loop.identity not in tree.loops[loop.parent].children:
        problems.append(f"loop {loop.identity}: parent does not list it as a child")
    return problems


def _shared_condition_target(graph: ControlFlowGraph, target: int, header: int
                             ) -> bool:
    """Whether ``target`` is a condition DAG block leading to ``header``.

    An inner continue jumps to the first block of a compound
    condition (``while w() and e():``), which branches to the next
    condition block and the fallthrough, not straight to the body
    entry header. The DAG blocks sit before the header in offset
    order and branch onward; a target that cannot reach the header
    through such blocks is not a shared condition.
    """
    if not 0 <= target < len(graph.blocks) \
            or not 0 <= header < len(graph.blocks):
        return False  # a fabricated target/header is a diagnostic in
        # the caller, never an index into the graph
    header_offset = graph.blocks[header].start_offset
    seen = set()
    work = [target]
    while work:
        identity = work.pop()
        if identity == header:
            return True
        if identity in seen or not 0 <= identity < len(graph.blocks) \
                or graph.blocks[identity].start_offset >= header_offset:
            continue
        seen.add(identity)
        targets = _branch_targets(graph, identity)
        if len(targets) != 2:
            continue
        work.extend(targets)
    return False


def _validate_loop(graph: ControlFlowGraph, tree: RegionTree, loop: LoopRegion,
                   shape_back_edges: Dict[int, List[BlockEdge]]) -> List[str]:
    problems: List[str] = []
    body = set(loop.body_blocks)
    if not 0 <= loop.header_block < len(graph.blocks):
        problems.append(f"loop {loop.identity}: header outside graph")
    if loop.header_block not in body:
        problems.append(f"loop {loop.identity}: header outside body")
    # Header/closing edges against the CFG shape: an inner loop's
    # header or back-edges substituted for the outer loop's, a
    # dropped closing edge or a duplicate all disagree with it.
    if loop.header_block not in shape_back_edges:
        problems.append(f"loop {loop.identity}: header is not a CFG loop header")
    elif Counter(loop.back_edges) != Counter(shape_back_edges[loop.header_block]):
        problems.append(f"loop {loop.identity}: back-edges do not match CFG loop shape")
    if len(body) != len(loop.body_blocks):
        problems.append(f"loop {loop.identity}: duplicate body blocks")
    if any(not 0 <= block < len(graph.blocks) for block in body):
        problems.append(f"loop {loop.identity}: body block outside graph")
    for edge in loop.back_edges:
        if not edge.is_back:
            problems.append(f"loop {loop.identity}: back-edge is not a back edge")
            # a forward edge between body blocks is body flow, however
            # its endpoints sit; a rotated while's closing edge is a
            # back edge to the body entry and passes this check
        if edge.target_block != loop.header_block \
                and edge.target_block not in body \
                and not (edge.target_block is not None
                         and _shared_condition_target(
                             graph, edge.target_block, loop.header_block)):
            problems.append(f"loop {loop.identity}: back-edge misses header")
            # a rotated while's closing edge targets the body entry, which
            # is in the body, and an inner continue targets the shared
            # condition DAG leading to the body entry; any other
            # non-header target is unsound
        if edge.source_block not in body:
            problems.append(f"loop {loop.identity}: back-edge source outside body")
    problems.extend(_validate_exits(graph, loop, body))
    problems.extend(_validate_links(tree, loop))
    problems.extend(_validate_children(tree, loop, body))
    return problems

def _exit_edge_matches(graph: ControlFlowGraph, loop: LoopRegion,
                       exit_: LoopExit) -> bool:
    """Whether the exit's edge is the graph edge it claims to be."""
    edge = exit_.edge
    if edge not in graph.outgoing_edges(exit_.source_block):
        return False
    if exit_.kind in (ExitKind.RETURN, ExitKind.RAISE, ExitKind.RERAISE):
        return edge.is_exit and edge.exit_kind is exit_.kind \
            and exit_.target_block is None
    if exit_.kind is ExitKind.CONTINUE:
        # The continue edge is a back edge; it may jump to the shared
        # condition DAG leading to the header, where the exit names
        # the header, but that jump is the unconditional back jump.
        # A conditional edge to a block before the header is not a
        # continue however far back it points: an inner condition's
        # fallthrough to the outer header (3.9) closes the outer
        # iteration, and the outer header branching onward to the
        # inner header does not make it a shared condition.
        return exit_.target_block == loop.header_block and edge.is_back \
            and (edge.target_block == loop.header_block
                 or (edge.kind is EdgeKind.BACK
                     and edge.target_block is not None
                     and _shared_condition_target(
                         graph, edge.target_block, loop.header_block)))
    return edge.target_block == exit_.target_block


def _validate_exits(graph: ControlFlowGraph, loop: LoopRegion,
                    body: Set[int]) -> List[str]:
    """Exit sources in the body; targets sound for the exit kind."""
    problems: List[str] = []
    for exit_ in loop.exits:
        if exit_.source_block not in body:
            problems.append(f"loop {loop.identity}: exit source outside body")
        if not _exit_edge_matches(graph, loop, exit_):
            problems.append(f"loop {loop.identity}: exit edge does not match exit")
        target = exit_.target_block
        if exit_.kind in (ExitKind.RETURN, ExitKind.RAISE, ExitKind.RERAISE):
            if target is not None:
                problems.append(
                    f"loop {loop.identity}: {exit_.kind.value} target not None")
        elif exit_.kind is ExitKind.CONTINUE:
            if target != loop.header_block:
                problems.append(f"loop {loop.identity}: continue misses header")
        elif target is None or not 0 <= target < len(graph.blocks):
            problems.append(
                f"loop {loop.identity}: {exit_.kind.value} target outside graph")
        elif target in body:
            problems.append(
                f"loop {loop.identity}: {exit_.kind.value} target inside body")
    return problems


def _validate_children(tree: RegionTree, loop: LoopRegion, body: Set[int]
                       ) -> List[str]:
    problems: List[str] = []
    for child in loop.children:
        if child == loop.identity:
            problems.append(f"loop {loop.identity}: child is itself")
        if not 0 <= child < len(tree.loops):
            problems.append(f"loop {loop.identity}: child {child} out of range")
            continue
        child_loop = tree.loops[child]
        if child_loop.parent != loop.identity:
            problems.append(f"loop {child}: parent link disagrees")
        if not set(child_loop.body_blocks) <= body:
            problems.append(f"loop {child}: body escapes parent {loop.identity}")
    return problems


def _validate_shape_coverage(graph: ControlFlowGraph, tree: RegionTree
                             ) -> Tuple[List[str], Dict[int, List[BlockEdge]]]:
    """Header-coverage problems and the shape's back-edges by header."""
    headers, shape_back_edges, _shapes = _loop_headers_and_shapes(
        graph, _dominators(graph))
    problems = [] if Counter(loop.header_block for loop in tree.loops) \
        == Counter(headers) else ["loops do not cover the CFG loop headers"]
    return problems, shape_back_edges


def _validate_containment(tree: RegionTree) -> List[str]:
    """Body containment agreeing with the parent links.

    A loop's parent is its innermost strict container: a nested
    loop listed as a root, or linked to a grandparent skipping the
    loop that contains it, disagrees with its body however well
    the links agree among themselves, and two loops with identical
    bodies contain each other without either being the parent.
    Bodies that overlap without nesting cross.
    """
    problems: List[str] = []
    bodies = [set(loop.body_blocks) for loop in tree.loops]
    by_body: Dict[AbstractSet[int], int] = {}
    for loop, body in zip(tree.loops, bodies):
        frozen = frozenset(body)
        if frozen in by_body:
            problems.append(f"loops {by_body[frozen]} and {loop.identity}: "
                            "bodies are identical")
        else:
            by_body[frozen] = loop.identity
        containers = [(other, other_body)
                      for other, other_body in zip(tree.loops, bodies)
                      if other is not loop and len(other_body) > len(body)
                      and loop.header_block in other_body
                      and body <= other_body]
        expected = min(containers, key=lambda item: (len(item[1]),
                                                     item[0].identity)
                       )[0].identity if containers else None
        if loop.parent != expected:
            problems.append(f"loop {loop.identity}: parent does not match "
                            "innermost containing loop")
    for index, (first, first_body) in enumerate(zip(tree.loops, bodies)):
        for second, second_body in zip(tree.loops[index + 1:],
                                       bodies[index + 1:]):
            if first_body & second_body and not (
                    first_body <= second_body
                    or second_body <= first_body):
                problems.append(f"loops {first.identity} and "
                                f"{second.identity}: bodies cross")
    return problems


def validate_loop_regions(graph: ControlFlowGraph, tree: RegionTree
                          ) -> Tuple[str, ...]:
    """Invariant violations in a recovered tree, empty when it is sound.

    Checks the #459 invariants this layer owns: headers and closing
    back-edges matching the CFG's loop shape, headers inside their
    bodies, children contained in parents, each parent the
    innermost loop containing its child (no identical bodies),
    sibling bodies disjoint or properly nested, exits on the
    graph edge they claim, parent/child links agreeing both ways,
    parent links acyclic, and root traversal reaching every loop
    once. Violations are reported, never silently repaired.
    """
    problems, shape_back_edges = _validate_shape_coverage(graph, tree)
    for index, loop in enumerate(tree.loops):
        if loop.identity != index:
            problems.append(f"loop {loop.identity}: identity is not its index")
        problems.extend(_validate_loop(graph, tree, loop, shape_back_edges))
        seen = {loop.identity}
        parent = loop.parent
        while parent is not None:
            if parent in seen or not 0 <= parent < len(tree.loops):
                problems.append(f"loop {loop.identity}: parent cycle or range")
                break
            seen.add(parent)
            parent = tree.loops[parent].parent
    if set(tree.roots) != {loop.identity for loop in tree.loops
                           if loop.parent is None} \
            or len(set(tree.roots)) != len(tree.roots):
        problems.append("roots do not cover the parentless loops")
    visited: List[int] = []
    work = list(tree.roots)
    while work:
        identity = work.pop()
        if not 0 <= identity < len(tree.loops) or identity in visited:
            problems.append("root traversal reaches a loop twice or out of range")
            continue
        visited.append(identity)
        work.extend(tree.loops[identity].children)
    if set(visited) != {loop.identity for loop in tree.loops}:
        problems.append("root traversal does not cover every loop")
    problems.extend(_validate_containment(tree))
    return tuple(problems)
