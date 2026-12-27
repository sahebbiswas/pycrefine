"""Normalise 3.15's virtual iterators for loops and comprehensions (#415).

3.15's ``GET_ITER`` takes an argument and a loop keeps two stack items for
its iterator (the iterator and a NULL, or the object and an index) where
3.14 kept one. The decompiler's stack model keeps the iterable as one item,
so the shapes that count stack slots are spelled the 3.14 way here, early,
the way the common constants are (#414):

- A comprehension's accumulator sits below two items per plain
  comprehension loop and one per ``async for`` clause (whose iterator is
  one item in both versions), so ``LIST_APPEND``/``SET_ADD``/``MAP_ADD``
  reach deeper by the number of plain clauses where 3.14 reached
  ``loops + 1``. The unpacking element of a 3.15 comprehension (PEP 798,
  #418) accumulates the same way with ``LIST_EXTEND``/``SET_UPDATE``/
  ``DICT_UPDATE``. An append or extend at depth 1 builds a display inside
  the element and is left alone.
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
keeps two items) are spelled the 3.14 way by
``normalise_delegated_virtual_iterators`` (#416): a delegated ``GET_ITER``
(odd argument: 1 in the file, 3 as loaded) is ``GET_YIELD_FROM_ITER``, and
an ``await``/``async for`` pushes a NULL under the sent value where 3.14
sent from a one-item stack, so that ``PUSH_NULL`` goes.
"""
from dataclasses import replace
from typing import List

from ..instructions import BytecodeInstruction

_ACCUMULATORS = ("LIST_APPEND", "SET_ADD", "MAP_ADD",
                 "LIST_EXTEND", "SET_UPDATE", "DICT_UPDATE")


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

    Accumulator depths above 1 count two slots per plain comprehension
    loop (one per ``async for`` clause) and lose the plain count back
    (3 -> 2 for one plain loop, 2 unchanged for one async clause); a
    ``<genexpr>`` prologue is put in the 3.14 order. Everything else is returned as it is.
    """
    body = _exit_cleanups(body)
    out: List[BytecodeInstruction] = []
    # Plain-clause counts of the comprehensions whose accumulator append is
    # still to come, innermost last. A comprehension is the BUILD_* 0 after
    # the saved-variable swaps; its one accumulator append closes it, so a
    # nested comprehension in the element or a clause iterable is counted
    # (and closed) inside its own entry.
    plain_clauses: List[int] = []
    for k, ins in enumerate(body):
        if (ins.opname in ("BUILD_LIST", "BUILD_SET", "BUILD_MAP") and not ins.arg
                and k >= 2 and body[k - 1].opname == "SWAP"
                and body[k - 2].opname in ("LOAD_FAST_AND_CLEAR", "MAKE_CELL")):
            plain_clauses.append(0)
        elif ins.opname == "FOR_ITER" and plain_clauses:
            plain_clauses[-1] += 1
        if ins.opname in _ACCUMULATORS and isinstance(ins.arg, int) and ins.arg > 1:
            if plain_clauses:
                out.append(replace(ins, arg=ins.arg - plain_clauses.pop()))
            else:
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


def normalise_delegated_virtual_iterators(body: List[BytecodeInstruction]) -> List[BytecodeInstruction]:
    """
    Spell 3.15's delegated iteration the one-item way the decompiler models.

    ``GET_ITER`` with an odd argument (1 in the file, 3 once loaded) starts a
    ``yield from`` and becomes ``GET_YIELD_FROM_ITER``; the even arguments
    (0/2) start a plain loop and are left for ``normalise_virtual_iterators``.
    An ``await`` or ``async for`` writes ``GET_AWAITABLE``/``GET_ANEXT``,
    ``PUSH_NULL``, ``LOAD_CONST None``, ``SEND`` where 3.14 had no
    ``PUSH_NULL``; dropping it puts the sent value back where the fold
    expects it. A ``PUSH_NULL`` anywhere else (a call's NULL slot) stays.
    """
    body = _async_genexpr_prologue(body)
    out: List[BytecodeInstruction] = []
    for k, ins in enumerate(body):
        if ins.opname == "GET_ITER" and isinstance(ins.arg, int) and ins.arg % 2 == 1:
            out.append(replace(ins, opname="GET_YIELD_FROM_ITER", opcode=-1,
                               arg=None, argval=None, argrepr=""))
            continue
        if ins.opname == "PUSH_NULL" and _is_sent_null(body, k, out):
            continue
        out.append(ins)
    return out


def _is_sent_null(body: List[BytecodeInstruction], k: int,
                  out: List[BytecodeInstruction]) -> bool:
    """True if the ``PUSH_NULL`` at *k* is the NULL under an await's sent value."""
    if not out or out[-1].opname not in ("GET_AWAITABLE", "GET_ANEXT"):
        return False
    if k + 2 >= len(body):
        return False
    sent, send = body[k + 1], body[k + 2]
    return sent.opname == "LOAD_CONST" and sent.argval is None and send.opname == "SEND"


def _async_genexpr_prologue(body: List[BytecodeInstruction]) -> List[BytecodeInstruction]:
    """Rewrite a 3.15 async ``<genexpr>`` prologue to the 3.14 order.

    ``LOAD_FAST_BORROW .0; GET_AITER; RETURN_GENERATOR; POP_TOP; RESUME``
    becomes ``NOP; NOP; RETURN_GENERATOR; POP_TOP; RESUME; LOAD_FAST .0;
    GET_AITER``: 3.14's caller called ``GET_AITER`` and the body loaded
    ``.0`` after ``RETURN_GENERATOR``, so the async iterator is on the
    stack for ``GET_ANEXT`` either way. The inserted pair takes the odd
    offsets between ``POP_TOP``/``RESUME`` and what follows, which no jump
    or table entry names.
    """
    out = list(body)
    for k in range(len(out) - 4):
        load, get_aiter, ret, pop, resume = out[k:k + 5]
        tail = (get_aiter.opname, ret.opname, pop.opname, resume.opname)
        if (load.opname in ("LOAD_FAST", "LOAD_FAST_BORROW") and load.argval == ".0"
                and tail == ("GET_AITER", "RETURN_GENERATOR", "POP_TOP", "RESUME")):
            out[k] = replace(load, opname="NOP", opcode=-1, arg=None, argval=None, argrepr="")
            out[k + 1] = replace(get_aiter, opname="NOP", opcode=-1, arg=None,
                                 argval=None, argrepr="")
            out[k + 5:k + 5] = [
                replace(load, opname="LOAD_FAST", opcode=-1, offset=pop.offset + 1),
                replace(get_aiter, opcode=-1, offset=resume.offset + 1),
            ]
            break
    return out
