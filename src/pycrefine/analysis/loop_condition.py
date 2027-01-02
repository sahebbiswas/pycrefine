"""Condition DAG walk for loop recovery (#460), shadow only.

Walking the initial condition DAG from a header to its body entry
and fallthrough, naming which further blocks are condition flow
and which outside targets name the one fallthrough merge. See
``loop_dag.py`` for the shared DAG context and equivalents, and
``regions.py`` for the recovery contract.
"""
from typing import AbstractSet, List, Optional, Set, Tuple

from .cfg import ControlFlowGraph
from .loop_dag import (_DagContext, _branch_line, _branch_targets,
                       _chained_pop_join, _condition_ancestors,
                       _fallthrough_equivalents, _inside_body_span,
                       _join_block, _join_to, _pure_return_copy)



def _is_condition_block(ctx: _DagContext, start: int, target: int,
                        body_offset: int,
                        condition_lines: AbstractSet[int] = frozenset()
                        ) -> bool:
    """Whether ``target`` can be a further condition/join DAG block.

    The condition statement's blocks branch on its span of
    lines, the initial chain behind the body entry naming the
    set: each operand's line in a multiline condition, a
    ternary arm branching on an earlier line than its test
    behind its join stub included. A guard in the body
    branches after that span, or on its closing line where
    the body suite shares it; the walk's merge rules separate
    that guard, whose arm sits before the remaining body
    where a condition arm's fallthrough copy sits after it.
    Where either line is unnamed, the same-line chain and a
    join entry with no branch predecessor are the witnesses
    left.
    """
    graph = ctx.graph
    if target not in ctx.core or target in ctx.headers \
            or graph.blocks[target].start_offset >= body_offset \
            or start not in ctx.dominators.get(target, ()):
        return False
    if len(_branch_targets(graph, target)) == 2:
        return _branch_condition_block(ctx, start, target,
                                       condition_lines)
    successors = graph.blocks[target].successors
    if len(successors) != 1 \
            or graph.blocks[successors[0]].start_offset \
            <= graph.blocks[target].start_offset:
        return False
    if _join_block(graph, target):
        return True
    # A chained comparison in an ``or`` condition pops its
    # leftover operand into the next condition block
    # (``while 0 < x < 5 or d():``): that pop is a condition
    # join, named by its guard branching on to the next
    # condition block on the same line, where a break pop
    # jumps to the merge and its guard's other arm is work.
    return target in graph.pop_stub_blocks \
        and len(_branch_targets(graph, successors[0])) == 2 \
        and any(target in _branch_targets(graph, predecessor)
                and (predecessor in graph.same_line_branch_blocks
                     or any(other != target
                            and other in graph.same_line_branch_blocks
                            for other in _branch_targets(
                                graph, predecessor)))
                for predecessor in graph.blocks[target].predecessors)


def _threaded_tail_copy(graph: ControlFlowGraph, identity: int,
                        target: int, fallthrough: int,
                        body_entry: int) -> bool:
    """Whether ``target`` is a threaded tail copy of ``fallthrough``."""
    return identity in graph.same_line_branch_blocks \
        and target in graph.threaded_tail_blocks \
        and fallthrough in graph.pop_stub_blocks \
        and not graph.blocks[fallthrough].successors \
        and any(other != target and _join_to(graph, other, body_entry)
                for other in _branch_targets(graph, identity))


def _dag_targets(graph: ControlFlowGraph, start: int,
                 identity: int) -> Optional[List[int]]:
    """One condition block's targets, or ``None`` if not condition flow.

    A join block between condition and body (the try-entry NOP
    one arm of an ``or`` condition falls through, where the other
    arm jumps straight to the body entry) targets its successor.
    A block branching back to the header is a body guard (an
    else-arm continue threaded into it), not a further condition
    block: a condition DAG branches only to the body entry, the
    fallthrough, or another condition block.
    """
    targets = _branch_targets(graph, identity)
    if not targets:
        targets = list(graph.blocks[identity].successors)
    if len(targets) not in (1, 2) or len(set(targets)) != len(targets):
        return None
    if identity == start and len(targets) != 2:
        return None
    if identity != start and start in targets:
        return None
    return targets


def _walk_condition_dag(ctx: _DagContext, start: int, body_entry: int
                        ) -> Optional[Tuple[Set[int], Optional[int]]]:
    """Walk branch blocks from ``start``, naming body/fallthrough exits."""
    graph = ctx.graph
    condition_lines = {line for ancestor
                       in _condition_ancestors(ctx, body_entry)
                       if (line := _branch_line(graph, ancestor))
                       is not None}
    if (start_line := _branch_line(graph, start)) is not None:
        condition_lines.add(start_line)
    blocks = {start}
    work = [start]
    fallthrough: Optional[int] = None
    body_offset = graph.blocks[body_entry].start_offset
    while work:
        identity = work.pop()
        targets = _dag_targets(graph, start, identity)
        if targets is None:
            return None
        for target in targets:
            if target == body_entry \
                    or _chained_pop_join(graph, target, identity,
                                         body_entry):
                # The negated chained arm pops the leftover
                # operand into the body entry, as the jump arm
                # joins it; neither is a fallthrough.
                continue
            if target in blocks:
                if len(_branch_targets(graph, identity)) != 2 \
                        and graph.blocks[target].start_offset \
                        < graph.blocks[identity].start_offset:
                    return None  # a join block jumping back into the
                    # condition is a continue stub, not condition flow
                continue
            if _is_condition_block(ctx, start, target, body_offset,
                                   condition_lines):
                blocks.add(target)
                work.append(target)
            else:
                ok, fallthrough = _merge_fallthrough(
                    ctx, identity, target, body_entry, fallthrough)
                if not ok:
                    return None
    return blocks, fallthrough


def _merge_fallthrough(ctx: _DagContext, identity: int, target: int,
                       body_entry: int,
                       fallthrough: Optional[int]
                       ) -> Tuple[bool, Optional[int]]:
    """Whether ``target`` names the walk's fallthrough merge.

    Returns ``(ok, fallthrough)``: a compound condition's second
    stub to the same outer header is the same merge, not a guard
    chain's second outside target; tail-less, each arm's copy of
    the implicit return is the one merge, a copy carrying its
    operand's line where a guard's return arm carries a line
    after the condition span and before the tail, however the
    guard's own line sits in that span; one arm threading
    straight to a copy of the tail beside another naming the tail
    itself is one merge, the copy carrying the tail's line.
    """
    graph = ctx.graph
    if fallthrough is None or fallthrough == target \
            or target in _fallthrough_equivalents(
                ctx, body_entry, fallthrough):
        return True, target if fallthrough is None else fallthrough
    if _pure_copy_merge(ctx, identity, target, body_entry,
                        fallthrough):
        return True, fallthrough
    if _threaded_tail_copy(graph, identity, target, fallthrough,
                           body_entry):
        if graph.blocks[target].start_offset \
                > graph.blocks[fallthrough].start_offset:
            fallthrough = target
        return True, fallthrough
    return False, fallthrough


def _unnamed_line_witness(graph: ControlFlowGraph, target: int) -> bool:
    """Same-line chain, or a join entry with no branch predecessor."""
    return target in graph.same_line_branch_blocks \
        or not any(len(_branch_targets(graph, predecessor)) == 2
                   for predecessor
                   in graph.blocks[target].predecessors)


def _pure_copy_merge(ctx: _DagContext, identity: int, target: int,
                     body_entry: int, fallthrough: int) -> bool:
    """Whether two pure return copies name the one fallthrough merge.

    A tail-less operand's copy carries the operand's line; a
    one-line guard's return arm carries its guard's line exactly
    the same way, but the arm sits inside the body span, before
    the remaining work, where that copy sits after the body.
    A multiline ternary's arms carry lines either side of its
    test, so the second copy named can carry an earlier line
    than the first. That earlier-line copy merges only where
    the first copy likewise carries its source's branch line:
    a return guard absorbed as a would-be condition block
    names its arm first, and that arm carries the return's
    line, not the guard's, however the genuine copy after it
    carries its operand's line.
    """
    graph = ctx.graph
    if not (_pure_return_copy(graph, target)
            and _pure_return_copy(graph, fallthrough)):
        return False

    def copy_line(block: int) -> Optional[int]:
        if block < len(graph.max_block_lines):
            return graph.max_block_lines[block]
        return None

    target_line = copy_line(target)
    fallthrough_line = copy_line(fallthrough)
    if target_line is None or fallthrough_line is None \
            or target_line == fallthrough_line:
        return True
    return target_line == _branch_line(graph, identity) \
        and not _inside_body_span(graph, body_entry, target, ctx.core) \
        and (fallthrough_line < target_line
             or any(_branch_line(graph, predecessor)
                    == fallthrough_line
                    for predecessor
                    in graph.blocks[fallthrough].predecessors))


def _branch_condition_block(ctx: _DagContext, start: int, target: int,
                            condition_lines: AbstractSet[int]
                            ) -> bool:
    """Whether a branch block branches on a condition-span line."""
    graph = ctx.graph
    if start in graph.for_iter_blocks:
        return False  # a for header's DAG is the FOR_ITER alone;
        # a branch block after it is a body guard, however its
        # line sits after the for line
    start_line = _branch_line(graph, start)
    target_line = _branch_line(graph, target)
    if start_line is not None and target_line is not None:
        return target_line in condition_lines \
            or target_line >= start_line
    return _unnamed_line_witness(graph, target)
