"""Child-loop ownership inside an outer loop body (#460), shadow only.

An inner loop's exit, closing and continue flow landing on the outer
header or body entry binds the inner loop first: a child exit stub
closing the outer iteration is neither an outer ``break`` nor an
outer ``continue``, an inner continue guard jumping to a condition
block the outer header shares is the inner loop's ``continue``, and
an inner ``else: continue`` threaded to the outer header keeps the
outer ``continue``. See ``regions.py`` for the recovery contract.
"""
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from .cfg import BlockEdge, ControlFlowGraph
from .evidence import EdgeKind
from .loop_shape import (_DagContext, _LoopShape, _branch_targets,
                         _continue_arm_guard, _explicit_continue_source,
                         _fallthrough_equivalents, _natural_core)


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
class _ChildState:
    """Child blocks and exit landings accumulated inside one body."""

    graph: ControlFlowGraph
    header: int
    body: Set[int]
    child_blocks: Set[int] = field(default_factory=set)
    exit_landings: Set[int] = field(default_factory=set)

    @property
    def stubs(self) -> Set[int]:
        graph = self.graph
        return set(graph.jump_stub_blocks) | set(graph.pop_stub_blocks) \
            | set(graph.cleanup_blocks)


def _child_exit_blocks(
        graph: ControlFlowGraph, header: int, body: Set[int],
        children: Dict[int, Tuple[Set[int], Optional[_LoopShape]]]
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
    does not carry.
    """
    state = _ChildState(graph, header, body)
    for other, (child_body, shape) in children.items():
        if other == header or other not in body \
                or not child_body <= body:
            continue
        state.child_blocks.update(child_body)
        for edge in graph.edges:
            target = edge.target_block
            if edge.source_block not in child_body or target is None \
                    or target in child_body \
                    or edge.kind in (EdgeKind.EXCEPTION, EdgeKind.CLEANUP):
                continue
            if _is_else_continue(state, other, shape, edge):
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
    """
    graph, target, source = state.graph, edge.target_block, edge.source_block
    if shape is None or target is None or source is None \
            or graph.blocks[target].successors != (state.header,):
        return False
    explicit = target in graph.explicit_jump_blocks \
        and target not in graph.jump_stub_blocks
    threaded = target in graph.threaded_tail_blocks \
        and target in graph.jump_stub_blocks
    if not (explicit or threaded):
        return False
    if source == other or other in _branch_targets(graph, source):
        return True
    return shape is not None and source in \
        shape.duplicated_blocks + shape.condition_blocks


def _extend_exit_chain(state: _ChildState, identity: int) -> bool:
    """Follow one exit landing chain step; whether anything was added.

    An inner loop last in a wrapper exits through cleanup/pop stubs
    to the closing stub, or to the wrapper's else/cleanup work
    block whose jump closes the iteration, each binding the child,
    where a genuine continue stub after remaining work jumps on its
    own later line and its predecessor is work outside the child.
    """
    graph, header = state.graph, state.header
    changed = False
    for successor in graph.blocks[identity].successors:
        if successor not in state.body - state.child_blocks - {header} \
                or successor in graph.later_line_jump_stub_blocks \
                or successor in graph.threaded_tail_blocks:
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


def _guard_before_child(state: _ChildState, identity: int) -> bool:
    """Bind a guard/condition before a child and its body-end stub.

    An ``if`` arm, or a sequential inner condition merged with the
    previous child's cleanup, branches to the child through its
    setup chain and to a body-end stub beside it on the guard's
    line: that stub closes the iteration when the arm is not taken,
    it is not a continue, whose stub jumps on the continue's later
    line.
    """
    graph, header = state.graph, state.header
    targets = _branch_targets(graph, identity)
    if len(targets) != 2:
        return False
    arms = [target for target in targets
            if target in graph.jump_stub_blocks
            and target not in graph.later_line_jump_stub_blocks
            and target not in graph.threaded_tail_blocks
            and graph.blocks[target].successors == (header,)]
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
        normal = [edge.target_block for edge in graph.edges
                  if edge.source_block == identity
                  and edge.target_block is not None
                  and edge.kind is EdgeKind.NORMAL
                  and edge.polarity is None]
        if len(normal) != 1:
            return None
        chain.add(identity)
        identity = normal[0]
    return chain
