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
(#532, #534, #536) before emission migration: a ``continue`` written as the body's last statement
or after another statement in its guard block is not reliably distinguished
from body-end flow; a conditional branch out of the body to the loop's merge
is reported as ``break`` whether the source spelled ``break`` or a guard the
compiler lowered to the same edge; where the compiler threads ``break``
straight to the following ``return`` block, that exit can read as ``return``
on some layouts; a rotated ``while`` (3.12+ duplicates the condition at the
body end) recovers with the body entry as header; comprehensions inlined on
3.12+, ``SEND`` delegation loops and ``async for`` also carry back-edges and
can recover as loops or extra nesting, since the evidence vocabulary does not
yet name them; an explicit ``continue`` in an except clause is not reported,
being indistinguishable from the handler's fallthrough jump back (#536). Shapes with no reachable back-edge recover no loop. Identity
is claimed only for the shapes the tests assert on every layout.

The semantic-identity harness skeleton (#464) is :func:`semantic_signature`: a
nested tuple of region shape and exit kinds with no offsets, block identities or
interval identities, so the same source compiled on 3.9-3.15 is asserted against
one expected signature per shape in CI. Identity assertions activate per layer
as each region type lands; this layer asserts loops.
"""
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Set, Tuple

from .cfg import BlockEdge, ControlFlowGraph
from .evidence import EdgeKind, ExitKind


@dataclass(frozen=True)
class LoopExit:
    """One classified exit from a loop body.

    ``target_block`` is ``None`` for exits leaving the code object
    (return/raise/reraise); for ``continue`` it is the header block.
    """

    kind: ExitKind
    source_block: int
    target_block: Optional[int]
    edge: BlockEdge


@dataclass(frozen=True)
class LoopRegion:  # pylint: disable=too-many-instance-attributes
    """One recovered loop: header, body blocks, exits and nested loops.

    ``identity`` is canonical order by header offset within one code object;
    it is not part of the semantic signature. ``body_blocks`` includes the
    header. ``has_orelse`` records a header exit distinct from every break
    target, which is where an ``else`` clause sits.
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


def _dominators(graph: ControlFlowGraph) -> Dict[int, Set[int]]:
    """Dominator sets of reachable blocks, by iterative intersection."""
    reachable = [block.identity for block in graph.blocks if block.reachable]
    dominators = {identity: set(reachable) for identity in reachable}
    if graph.entry_block is not None:
        dominators[graph.entry_block] = {graph.entry_block}
    changed = True
    while changed:
        changed = False
        for identity in reachable:
            if identity == graph.entry_block:
                continue
            predecessors = [pred for pred in graph.blocks[identity].predecessors
                            if pred in dominators]
            if not predecessors:
                continue
            new = set.intersection(*(dominators[pred] for pred in predecessors))
            new.add(identity)
            if new != dominators[identity]:
                dominators[identity] = new
                changed = True
    return dominators

def _postdominators(graph: ControlFlowGraph) -> Dict[int, Set[int]]:
    """Post-dominator sets over non-reraise paths, with a virtual exit.

    Cleanup transfers and bare re-raises are ignored: a handler's re-raise
    path bypasses the loop merge, but it is not a loop exit, and counting it
    would stop the merge post-dominating the header when a handler break is
    the loop's only real exit.
    """
    reraise_only = {edge.source_block for edge in graph.edges
                    if edge.exit_kind is ExitKind.RERAISE
                    and edge.source_block is not None}
    reachable = [block.identity for block in graph.blocks
                 if block.reachable and block.identity not in reraise_only]
    successors = {identity: {edge.target_block for edge in graph.edges
                             if edge.source_block == identity
                             and edge.target_block is not None
                             and edge.kind is not EdgeKind.CLEANUP
                             and edge.target_block not in reraise_only}
                  for identity in reachable}
    exit_id = len(graph.blocks)
    post = {identity: set(reachable) | {exit_id} for identity in reachable}
    changed = True
    while changed:
        changed = False
        for identity in reversed(reachable):
            succ = [post[succ] for succ in successors[identity] if succ in post]
            new = set.intersection(*succ) if succ else {exit_id}
            new.add(identity)
            if new != post[identity]:
                post[identity] = new
                changed = True
    return post

def _natural_body(graph: ControlFlowGraph, header: int,
                  back_sources: Sequence[int],
                  dominators: Dict[int, Set[int]],
                  postdominators: Dict[int, Set[int]]) -> Set[int]:
    """The loop body: natural loop plus exit branches the header dominates.

    Reverse reachability from the back-edge sources gives the natural loop, but
    a ``return``/``raise`` branch inside the body never reaches a back-edge
    source; the terminal-branch expansion below adds those. No offset window
    is used: a handler jump back from a cold offset would otherwise swallow
    the post-loop merge and any following loop.
    """
    body = {header}
    work = [source for source in back_sources if source != header]
    while work:
        identity = work.pop()
        if identity in body or not graph.blocks[identity].reachable:
            continue
        body.add(identity)
        work.extend(graph.blocks[identity].predecessors)
    # Handler sections of intervals starting in the body are body code: a
    # break/return written in an except clause is a loop exit. But when the
    # handler break is the loop's only exit, the handler entry dominates the
    # merge and everything after it; blocks reachable from a handler exit
    # target outside the natural body are post-loop code, not handler code.
    handler_blocks: Set[int] = set()
    for interval in graph.intervals:
        start = graph.block_at(interval.start)
        entry = graph.block_at(interval.handler_target)
        if start is None or entry is None or start.identity not in body:
            continue
        handler_blocks.update(
            block.identity for block in graph.blocks
            if entry.identity in dominators.get(block.identity, ()))
    exit_targets = {edge.target_block for edge in graph.edges
                    if edge.source_block in handler_blocks
                    and edge.target_block is not None
                    and edge.target_block not in body
                    and edge.target_block not in handler_blocks}
    merge_reachable = _reachable_from(graph, header, exit_targets)
    # Blocks post-dominating the header are the merge and beyond, however
    # completely the handler entry dominates them.
    postdominating = postdominators.get(header, set()) - {header}
    merge_reachable.update(postdominating)
    body.update(handler_blocks - merge_reachable)
    # Handler blocks on the only exit path post-dominate the header too, but
    # they are handler code (the break jump itself); only the terminal merge
    # block they jump to is post-loop code.
    body.update(block for block in handler_blocks & postdominating
                if graph.blocks[block].successors)
    # A return/raise branch may sit past the closing jump (the compiler places
    # it after the body on some layouts); it is body code when a branch from
    # the body reaches it, unlike a break target, which is the merge. Seed
    # the merge from every loop-exit target: header and preheader conditionals
    # and handler exit targets.
    fallthrough_targets = {edge.target_block for edge in graph.edges
                           if edge.kind is EdgeKind.CONDITIONAL
                           and edge.target_block is not None
                           and edge.target_block != header
                           and (edge.source_block == header
                                or (edge.source_block in
                                    graph.blocks[header].predecessors
                                    and edge.source_block not in body))}
    merge_reachable.update(_reachable_from(graph, header, fallthrough_targets))
    for edge in graph.edges:
        if _is_exit_branch(graph, edge, header, body, merge_reachable):
            body.add(edge.target_block)  # type: ignore[arg-type]
    return body


def _reachable_from(graph: ControlFlowGraph, header: int,
                    seeds: Set[int]) -> Set[int]:
    """Blocks reachable from ``seeds`` without passing the loop header."""
    seen = set(seeds)
    work = list(seeds)
    while work:
        identity = work.pop()
        for successor in graph.blocks[identity].successors:
            if successor != header and successor not in seen:
                seen.add(successor)
                work.append(successor)
    return seen

def _is_exit_branch(graph: ControlFlowGraph, edge: BlockEdge, header: int,
                    body: Set[int], merge_reachable: Set[int]) -> bool:
    if edge.source_block not in body or edge.source_block == header:
        return False
    if edge.target_block is None or edge.target_block in body:
        return False
    if edge.target_block in merge_reachable:
        return False
    if edge.kind is not EdgeKind.CONDITIONAL and edge.polarity is None:
        return False
    return not graph.blocks[edge.target_block].successors


def _closing_back_edge(back_edges: Sequence[BlockEdge]) -> Optional[BlockEdge]:
    """The body's closing fallthrough: the last unconditional back-edge.

    An explicit ``continue`` under a guard jumps back from earlier in the body;
    the closing jump is the final one. A ``continue`` written as the body's
    last statement is that final jump and is indistinguishable from closing.
    """
    if not back_edges:
        return None
    return max(back_edges, key=lambda edge: edge.source_offset)


def _is_continue(graph: ControlFlowGraph, edge: BlockEdge,
                 closing: Optional[BlockEdge]) -> bool:
    """Whether a back-edge is an explicit continue rather than body-end flow.

    The closing edge may be a conditional guard lowered straight to the
    header at the body end. Branch-end jumps back (both arms of an ``if`` in the
    body jumping to the header) carry body code in their source block; an
    explicit ``continue`` under a guard is a block holding only the jump and
    its stack cleanup. A
    conditional back-edge is a guard the compiler lowered straight to the
    header, not a continue statement.
    """
    if edge is closing or edge.kind is not EdgeKind.BACK:
        return False
    return edge.source_block is not None and \
        len(graph.blocks[edge.source_block].offsets) <= 3


def _has_orelse(graph: ControlFlowGraph, exits: Sequence[LoopExit]) -> bool:
    break_targets = {exit_.target_block for exit_ in exits
                     if exit_.kind is ExitKind.BREAK}
    if not break_targets:
        return False
    merge = set(break_targets)
    for break_target in break_targets:
        if break_target is not None:
            merge.update(graph.blocks[break_target].successors)
    for exit_ in exits:
        if exit_.kind is not ExitKind.FALLTHROUGH \
                or exit_.target_block in merge \
                or exit_.target_block is None:
            continue
        target = graph.blocks[exit_.target_block]
        # A bare cleanup block (END_FOR and friends) falling into the break
        # merge is not an else clause; without a break, an else clause is
        # indistinguishable from the code after the loop.
        if not (len(target.offsets) <= 2 and set(target.successors) <= merge):
            return True
    return False


def _classify_edge(edge: BlockEdge, body: Set[int],
                   fallthrough_targets: Set[int],
                   source_in_handler: bool) -> Optional[LoopExit]:
    if edge.source_block is None or edge.source_block not in body:
        return None
    if edge.kind in (EdgeKind.EXCEPTION, EdgeKind.CLEANUP):
        return None  # handler ownership is TryRegion's (#461), not a loop exit
    if source_in_handler and edge.exit_kind is ExitKind.RERAISE:
        return None  # the handler's own re-raise is TryRegion's (#461); a
        # break/continue/return/raise written in the handler is a loop exit
    if edge.is_exit:
        return LoopExit(edge.exit_kind, edge.source_block, None, edge) \
            if edge.exit_kind is not None else None
    if edge.target_block is None or edge.target_block in body:
        return None
    if edge.is_back:
        kind = ExitKind.BREAK
    elif edge.target_block in fallthrough_targets and (
            edge.kind is EdgeKind.CONDITIONAL or edge.polarity is not None):
        # The header's own exit, or a rotated while's duplicated condition
        # at the body end exiting to the same target.
        kind = ExitKind.FALLTHROUGH
    else:
        kind = ExitKind.BREAK
    return LoopExit(kind, edge.source_block, edge.target_block, edge)


def _classify_exits(graph: ControlFlowGraph, header: int, body: Set[int],
                    back_edges: Sequence[BlockEdge],
                    dominators: Dict[int, Set[int]]) -> Tuple[LoopExit, ...]:
    """Classify every edge leaving the body, plus non-closing back-edges."""
    exits: List[LoopExit] = []
    handler_entries = set()
    for interval in graph.intervals:
        start = graph.block_at(interval.start)
        entry = graph.block_at(interval.handler_target)
        if start is not None and entry is not None and start.identity in body:
            handler_entries.add(entry.identity)

    def in_handler(identity: Optional[int]) -> bool:
        return identity is not None and any(
            entry in dominators.get(identity, ()) for entry in handler_entries)

    closing = _closing_back_edge(
        [edge for edge in back_edges if not in_handler(edge.source_block)])
    for edge in back_edges:
        if in_handler(edge.source_block):
            continue  # handler fallthrough jump back, not a continue statement
        if edge.source_block is not None and _is_continue(graph, edge, closing):
            exits.append(LoopExit(ExitKind.CONTINUE, edge.source_block, header, edge))

    # The header's exit, plus a rotated while's preheader condition exiting
    # to the same merge from just outside the body.
    fallthrough_targets = {edge.target_block for edge in graph.edges
                           if edge.kind is EdgeKind.CONDITIONAL
                           and edge.target_block is not None
                           and edge.target_block != header
                           and (edge.source_block == header
                                or (edge.source_block in
                                    graph.blocks[header].predecessors
                                    and edge.source_block not in body))}
    for edge in graph.edges:
        # A handler break block may post-dominate the header and so sit
        # outside the body; its jump to the merge is still the break exit.
        if edge.source_block not in body and not (
                in_handler(edge.source_block) and edge.target_block is not None):
            continue
        classified = _classify_edge(edge, body | {edge.source_block or -1},
                                    fallthrough_targets,
                                    in_handler(edge.source_block))
        if classified is not None:
            exits.append(classified)
    exits.sort(key=lambda exit_: (exit_.kind.value, exit_.source_block,
                                  -1 if exit_.target_block is None else exit_.target_block))
    return tuple(exits)


def recover_loop_regions(graph: ControlFlowGraph) -> RegionTree:
    """Recover the loop regions of one code object from its CFG. Pure.

    Identity comes from back-edges alone: reachable edges whose target lies
    behind their source, grouped by header block. Dead back-edge copies the
    compiler emitted (unreachable sources) recover nothing.
    """
    dominators = _dominators(graph)
    postdominators = _postdominators(graph)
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
    headers = sorted(by_header,
                     key=lambda header: graph.blocks[header].start_offset)
    bodies = {header: _natural_body(
        graph, header,
        [edge.source_block for edge in by_header[header]
         if edge.source_block is not None], dominators, postdominators)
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
    loops = []
    for header in headers:
        body = bodies[header]
        exits = _classify_exits(graph, header, body, by_header[header], dominators)
        has_orelse = _has_orelse(graph, exits)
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


def _validate_loop(graph: ControlFlowGraph, tree: RegionTree,
                   loop: LoopRegion) -> List[str]:
    problems: List[str] = []
    body = set(loop.body_blocks)
    if not 0 <= loop.header_block < len(graph.blocks):
        problems.append(f"loop {loop.identity}: header outside graph")
    if loop.header_block not in body:
        problems.append(f"loop {loop.identity}: header outside body")
    for edge in loop.back_edges:
        if edge.target_block != loop.header_block:
            problems.append(f"loop {loop.identity}: back-edge misses header")
        if edge.source_block not in body:
            problems.append(f"loop {loop.identity}: back-edge source outside body")
    for exit_ in loop.exits:
        if exit_.source_block not in body:
            problems.append(f"loop {loop.identity}: exit source outside body")
        if exit_.kind is ExitKind.BREAK and exit_.target_block in body:
            problems.append(f"loop {loop.identity}: break target inside body")
    for child in loop.children:
        if not 0 <= child < len(tree.loops):
            problems.append(f"loop {loop.identity}: child {child} out of range")
            continue
        child_loop = tree.loops[child]
        if child_loop.parent != loop.identity:
            problems.append(f"loop {child}: parent link disagrees")
        if not set(child_loop.body_blocks) <= body:
            problems.append(f"loop {child}: body escapes parent {loop.identity}")
    return problems


def validate_loop_regions(graph: ControlFlowGraph,
                          tree: RegionTree) -> Tuple[str, ...]:
    """Invariant violations in a recovered tree, empty when it is sound.

    Checks the #459 invariants this layer owns: headers inside their bodies,
    back-edges targeting their header from inside the body, children contained
    in parents, sibling bodies disjoint or properly nested, exits leaving from
    inside the body, parent links acyclic and roots covering every loop.
    Violations are reported, never silently repaired.
    """
    problems: List[str] = []
    for index, loop in enumerate(tree.loops):
        if loop.identity != index:
            problems.append(f"loop {loop.identity}: identity is not its index")
        problems.extend(_validate_loop(graph, tree, loop))
        seen = {loop.identity}
        parent = loop.parent
        while parent is not None:
            if parent in seen or not 0 <= parent < len(tree.loops):
                problems.append(f"loop {loop.identity}: parent cycle or range")
                break
            seen.add(parent)
            parent = tree.loops[parent].parent
    if set(tree.roots) != {loop.identity for loop in tree.loops
                           if loop.parent is None}:
        problems.append("roots do not cover the parentless loops")
    for first in tree.loops:
        for second in tree.loops:
            if first.identity >= second.identity:
                continue
            overlap = set(first.body_blocks) & set(second.body_blocks)
            if overlap and not (set(first.body_blocks) <= set(second.body_blocks)
                                or set(second.body_blocks) <= set(first.body_blocks)):
                problems.append(
                    f"loops {first.identity} and {second.identity}: bodies cross")
    return tuple(problems)
