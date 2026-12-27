"""Normalise 3.15's extended ``LOAD_COMMON_CONSTANT`` table (#414).

CPython 3.14 introduced ``LOAD_COMMON_CONSTANT`` for five builtins
(``AssertionError``, ``NotImplementedError``, ``tuple``, ``all``, ``any``).
3.15 grew the table to twelve, adding ``list`` and ``set`` and the literal
values ``None``, ``''``, ``True``, ``False`` and ``-1``, and the compiler now
emits it where 3.14 emitted ``LOAD_CONST``: function epilogues, the
``(None, None, None)`` of a ``with`` exit, the fromlist of an import, and so
on. The prescans pattern-match those shapes as ``LOAD_CONST None``, so the
literal entries are rewritten to a synthetic ``LOAD_CONST`` carrying the
value, early, the way superinstructions are split.

The builtin entries stay as they are: ``any``/``all``/``tuple`` (3.14) and
``list``/``set`` (3.15) over a generator are inlined behind a guard that
compares the loaded name against the common constant, and
``_fold_inlined_builtin_calls`` reads that shape.
"""
from typing import Any, Dict, List

from ..instructions import BytecodeInstruction

# The builtin entries of CPython's LOAD_COMMON_CONSTANT table
# (opcode._common_constants), by name, so bytecode can be read on another
# interpreter whose ``dis`` cannot resolve the constant itself: the first five
# are 3.14's table, ``list`` and ``set`` join in 3.15. tests/test_basic.py
# (TestInlinedBuiltinCalls) checks them against the running interpreter's
# table, so a reordering in CPython fails the suite instead of passing silently.
COMMON_CONSTANT_NAMES = ("AssertionError", "NotImplementedError", "tuple", "all", "any",
                         "list", "set")

# The literal entries 3.15 added, by their index in the table.
COMMON_CONSTANT_VALUES: Dict[int, Any] = {7: None, 8: "", 9: True, 10: False, 11: -1}


def normalise_common_constants(body: List[BytecodeInstruction]) -> List[BytecodeInstruction]:
    """
    Rewrite the literal ``LOAD_COMMON_CONSTANT`` entries (3.15) as ``LOAD_CONST``.

    The synthetic instruction keeps the offset, line and jump-target flag of
    the original, carries the literal as its ``argval`` and no ``arg`` (it
    indexes no ``co_consts`` entry). Builtin entries and every other
    instruction are returned as they are.
    """
    out: List[BytecodeInstruction] = []
    for ins in body:
        if ins.opname == "LOAD_COMMON_CONSTANT" and ins.arg in COMMON_CONSTANT_VALUES:
            out.append(BytecodeInstruction(ins.opcode, "LOAD_CONST", None,
                                           COMMON_CONSTANT_VALUES[ins.arg], ins.offset,
                                           ins.starts_line, ins.is_jump_target,
                                           argrepr=repr(COMMON_CONSTANT_VALUES[ins.arg])))
        else:
            out.append(ins)
    return out
