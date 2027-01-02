"""Line/opcode signals for the CFG (#81), shadow only.

The graph records a handful of opcode/line facts region recovery
cannot read from edges alone: which blocks branch or jump on
which line, which hold a ``FOR_ITER``, and each block's latest
instruction line. See ``cfg.py`` for the graph contract.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Dict, List, Optional, Sequence, Set, Tuple

if TYPE_CHECKING:
    from ..instructions import BytecodeInstruction
    from .cfg import BasicBlock, BlockEdge


_STUB_TAIL_OPS = frozenset({
    "JUMP_FORWARD", "JUMP_BACKWARD", "JUMP_BACKWARD_NO_INTERRUPT",
    "JUMP_ABSOLUTE", "BREAK_LOOP", "CONTINUE_LOOP", "RERAISE"})
_STUB_FILLER_OPS = frozenset({"NOT_TAKEN", "CACHE", "EXTENDED_ARG"})  # not work


def _record_line(lines: Dict[int, Optional[int]], identity: int,
                 line: Optional[int]) -> None:
    """Record a branch line, ``None`` where branches disagree."""
    if identity in lines and lines[identity] != line:
        lines[identity] = None
    else:
        lines.setdefault(identity, line)


def _line_signals(blocks: Tuple[BasicBlock, ...], edges: Sequence[BlockEdge],
                  jump_stub_blocks: Tuple[int, ...],
                  opnames_at: Dict[int, Set[str]],
                  lines_at: Dict[int, Set[Optional[int]]]
                  ) -> Tuple[Tuple[int, ...], Tuple[int, ...], Tuple[int, ...],
                             Tuple[Optional[int], ...],
                             Tuple[Optional[int], ...],
                             Tuple[int, ...],
                             Tuple[Optional[int], ...]]:
    """Same-line branch chain blocks, later-line stubs, work branches.

    A compound guard branches from several blocks on one line; a guard
    after a genuine condition branches on a later line. An explicit
    ``continue`` stub jumps later than its guard and any arm work before
    it; a branch-end arm stub jumps on the loop line. An ambiguous
    offset (two names, or disagreeing lines) names neither. The fourth
    result is every block's conditional-branch line by identity,
    ``FOR_ITER`` included, so a ``for`` header's line is known too;
    the fifth is every block's unconditional-jump line, the sixth
    the blocks holding a ``FOR_ITER``, the seventh every block's
    latest instruction line.
    """
    branch_lines: Dict[int, Optional[int]] = {}
    all_branch_lines: Dict[int, Optional[int]] = {}
    jump_lines: Dict[int, Optional[int]] = {}
    for_iter: Set[int] = set()
    block_lines: Dict[int, Set[int]] = {}
    marker_lines: Dict[int, Set[int]] = {}  # NOP marker lines per block
    for block in blocks:
        for offset in block.offsets:
            named = opnames_at[offset] - _STUB_FILLER_OPS
            if len(named) != 1:
                continue
            name = next(iter(named))
            lines = lines_at[offset]
            line = next(iter(lines)) if len(lines) == 1 else None
            if line is not None and name not in {"NOP", "RESUME"}:
                block_lines.setdefault(block.identity, set()).add(line)
            elif line is not None and name == "NOP":
                marker_lines.setdefault(block.identity, set()).add(line)
            if name.startswith("POP_JUMP"):
                _record_line(branch_lines, block.identity, line)
            if name.startswith(("POP_JUMP", "JUMP_IF")) \
                    or name in {"FOR_ITER", "SEND"}:
                _record_line(all_branch_lines, block.identity, line)
            if name in _STUB_TAIL_OPS - {"RERAISE"}:
                jump_lines[block.identity] = line
            if name == "FOR_ITER":
                for_iter.add(block.identity)
    same_line = {edge.target_block for edge in edges
                 if edge.evidence.polarity is not None
                 and edge.source_block is not None and edge.target_block is not None
                 and edge.source_block != edge.target_block
                 and branch_lines.get(edge.source_block) is not None
                 and branch_lines.get(edge.source_block)
                 == branch_lines.get(edge.target_block)}
    later_line = set()
    for stub in jump_stub_blocks:
        jump_line = jump_lines.get(stub)
        guard_lines = [branch_lines[edge.source_block] for edge in edges
                       if edge.target_block == stub
                       and edge.evidence.polarity is not None
                       and edge.source_block is not None and edge.source_block != stub
                       and branch_lines.get(edge.source_block) is not None]
        # A marker-only predecessor (``case _:`` NOP) names the
        # arm's opening line where no guard reaches the stub.
        predecessor_lines = [max(block_lines.get(pred) or marker_lines[pred])
                             for pred in blocks[stub].predecessors if pred != stub
                             and (block_lines.get(pred) or marker_lines.get(pred))]
        if jump_line is not None and any(
                lines and all(line is not None and line < jump_line for line in lines)
                for lines in (guard_lines, predecessor_lines)):
            later_line.add(stub)
    work_branch = {identity for identity, branch_line in branch_lines.items()
                   if branch_line is not None
                   and any(line < branch_line
                           for line in block_lines.get(identity, ()))}
    return (tuple(sorted(same_line)), tuple(sorted(later_line)),
            tuple(sorted(work_branch)),
            tuple(all_branch_lines.get(block.identity)
                  for block in blocks),
            tuple(jump_lines.get(block.identity) for block in blocks),
            tuple(sorted(for_iter)),
            tuple(max(block_lines[block.identity])
                  if block_lines.get(block.identity) else None
                  for block in blocks))


_InstructionSignature = Tuple[str, Optional[int], Optional[int]]
_TerminalSignature = Optional[Tuple[_InstructionSignature, ...]]
_TerminalSignatures = Tuple[_TerminalSignature, ...]


def _terminal_signatures(instrs: Sequence[BytecodeInstruction],
                         blocks: Sequence[BasicBlock],
                         edges: Sequence[BlockEdge]) -> _TerminalSignatures:
    """Compare terminal copies using unambiguous instructions at each offset."""
    by_offset: Dict[int, Set[_InstructionSignature]] = {}
    for ins in instrs:
        if ins.opname not in _STUB_FILLER_OPS:
            by_offset.setdefault(ins.offset, set()).add(
                (ins.opname, ins.arg, ins.starts_line))
    terminal_offsets = {edge.source_offset for edge in edges if edge.is_exit}
    signatures: List[_TerminalSignature] = []
    for block in blocks:
        entries = [by_offset[offset] for offset in block.offsets if offset in by_offset]
        if block.end_offset not in terminal_offsets or any(len(entry) > 1 for entry in entries):
            signatures.append(None)
            continue
        signatures.append(tuple(instruction for entry in entries for instruction in entry
                                if instruction[0] not in {"END_FOR", "POP_ITER", "POP_TOP", "NOP"}))
    return tuple(signatures)
