"""Normalise 3.15's virtual iterators for loops and comprehensions (#415).

3.15's ``GET_ITER`` takes an argument and a loop keeps two stack items for
its iterator (the iterator and a NULL, or the object and an index) where
3.14 kept one. The decompiler's stack model keeps the iterable as one item,
so the shapes that count stack slots are spelled the 3.14 way here, early,
the way the common constants are (#414):

- A comprehension's accumulator sits below two items per enclosing
  comprehension loop, so ``LIST_APPEND``/``SET_ADD``/``MAP_ADD`` reach
  ``2 * loops + 1`` deep (3, 5, 7, ...) where 3.14 reached ``loops + 1``.
  An append at depth 1 builds a display inside the element and is left
  alone.
- Leaving a loop drops both iterator items where 3.14 dropped one:
  ``SWAP 3; POP_TOP; POP_TOP`` per loop crossed with a return value on
  top, and a run of pops after ``POP_EXCEPT``, the ``except ... as name``
  cleanup, or a ``with`` exit call.
- A generator expression loads its iterable and calls ``GET_ITER`` inside
  its own code object, before ``RETURN_GENERATOR``, where 3.14's caller
  called ``GET_ITER`` and the body loaded the ``.0`` parameter after
  ``RETURN_GENERATOR``. The prologue is rewritten to the 3.14 order so the
  iterable is on the stack for the loop head.

The delegated forms (``yield from`` and ``await``, whose ``SEND`` loop also
keeps two items) are #416 and are not touched here.
"""
from dataclasses import replace
from typing import List

from ..instructions import BytecodeInstruction

_ACCUMULATORS = ("LIST_APPEND", "SET_ADD", "MAP_ADD")


def _genexpr_prologue(body: List[BytecodeInstruction]) -> List[BytecodeInstruction]:
    """Rewrite a 3.15 ``<genexpr>`` prologue to the 3.14 order, in place in the list.

    ``LOAD_FAST .0; GET_ITER arg; RETURN_GENERATOR; POP_TOP`` becomes
    ``NOP; NOP; RETURN_GENERATOR; LOAD_FAST .0``: the offsets stay where
    they were, and the iterable ends up on the stack for ``FOR_ITER``.
    The ``GET_ITER`` argument is not read: a loop writes 0 and a delegated
    iterator 1 in the file, and the interpreter may rewrite either on load
    (2/3), so every value is accepted.
    """
    for k in range(len(body) - 3):
        load, get_iter, ret, pop = body[k:k + 4]
        if (load.opname == "LOAD_FAST" and load.argval == ".0"
                and get_iter.opname == "GET_ITER"
                and ret.opname == "RETURN_GENERATOR"
                and pop.opname == "POP_TOP"):
            body[k] = replace(load, opname="NOP", opcode=-1, arg=None, argval=None, argrepr="")
            body[k + 1] = replace(get_iter, opname="NOP", opcode=-1, arg=None,
                                  argval=None, argrepr="")
            body[k + 3] = replace(pop, opname="LOAD_FAST", opcode=-1, arg=load.arg,
                                  argval=".0", argrepr=".0")
            break
    return body


def normalise_virtual_iterators(body: List[BytecodeInstruction]) -> List[BytecodeInstruction]:
    """
    Spell 3.15's two-item iteration stack the one-item way the decompiler models.

    Accumulator depths above 1 count two slots per comprehension loop and
    are halved back (3 -> 2, 5 -> 3, ...); a ``<genexpr>`` prologue is put
    in the 3.14 order. Everything else is returned as it is.
    """
    body = _exit_cleanups(body)
    out: List[BytecodeInstruction] = []
    for ins in body:
        if ins.opname in _ACCUMULATORS and isinstance(ins.arg, int) and ins.arg > 1:
            out.append(replace(ins, arg=(ins.arg + 1) // 2))
        else:
            out.append(ins)
    return _genexpr_prologue(out)


def _exit_cleanups(body: List[BytecodeInstruction]) -> List[BytecodeInstruction]:
    """Spell the drop of a loop's two iterator items as the one-item drop.

    ``SWAP 3; POP_TOP; POP_TOP`` (a return value swapped over the pair, then
    both dropped) becomes ``SWAP 2; POP_TOP``, once per loop crossed. A run
    of pops after ``POP_EXCEPT`` drops the iterator pair of each loop a
    ``break`` in the clause crosses, so it halves. The same pair follows the
    ``except ... as name`` cleanup (``DELETE_FAST`` and friends) and the
    ``__exit__`` call of a ``with`` the clause leaves through, where one pop
    of the run is the extra iterator item. A longer run after ``POP_EXCEPT``
    that is not pairs of pops drops more than iterators and is left alone.
    """
    out = list(body)
    drop = set()
    k = 0
    while k < len(out):
        ins = out[k]
        if (ins.opname == "SWAP" and ins.arg == 3 and k + 2 < len(out)
                and out[k + 1].opname == out[k + 2].opname == "POP_TOP"):
            out[k] = replace(ins, arg=2, argval=2, argrepr="")
            drop.add(k + 2)
            k += 3
            continue
        if ins.opname == "POP_TOP":
            run = 0
            while k + run < len(out) and out[k + run].opname == "POP_TOP":
                run += 1
            before = out[k - 1] if k else None
            if before is not None and before.opname == "POP_EXCEPT" and run % 2 == 0:
                drop.update(range(k + run // 2, k + run))
            elif before is not None and run >= 2 and _after_cleanup(out, k):
                drop.add(k + run - 1)
            k += run
            continue
        k += 1
    return [ins for n, ins in enumerate(out) if n not in drop]


def _after_cleanup(body: List[BytecodeInstruction], k: int) -> bool:
    """True if the pops at *k* follow an ``except ... as name`` cleanup or a ``with`` exit call."""
    before = body[k - 1]
    if before.opname.startswith("DELETE_"):
        return True
    # The __exit__ call of a `with` is called with (None, None, None).
    return (before.opname == "CALL" and before.arg == 3 and k >= 4
            and all(x.opname == "LOAD_CONST" and x.argval is None for x in body[k - 4:k - 1]))
