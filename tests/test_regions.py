"""LoopRegion recovery (#460) and semantic-identity harness skeleton (#464).

The same source is compiled by the running interpreter, so the suite on each
of 3.9-3.15 checks that layout against one expected semantic signature per
shape: region nesting, orelse presence and exit kinds, with no offsets or
block identities. That is the cross-layout identity contract -- identity on
raw offsets would fail everywhere by construction. Shapes whose exit kinds
the compiler optimises layout-dependently (a rotated ``while`` whose break
lowers straight to the following return) assert recovery and invariants only,
as documented in ``analysis/regions.py``.
"""
import dataclasses
import dis
import sys
import unittest

from pycrefine.analysis import (EdgeKind, ExitKind, LoopExit, RegionTree,
                                build_cfg, parse_exception_table,
                                recover_loop_regions, semantic_signature,
                                validate_loop_regions)
from pycrefine.instructions import BytecodeInstruction


def _line(ins):
    # BytecodeInstruction.starts_line is a line number; dis reports a bool
    # flag there on 3.13+.
    if isinstance(ins.starts_line, bool):
        # Match production normalisation (decompiler/base.py): a false flag
        # is not a line start; a true flag's number is in line_number.
        return getattr(ins, "line_number", None) if ins.starts_line else None
    return ins.starts_line


def _tree(source):
    code = compile(source, "<t>", "exec")
    fn = next(c for c in code.co_consts if hasattr(c, "co_code"))
    instrs = [BytecodeInstruction(i.opcode, i.opname, i.arg, i.argval,
                                  i.offset, _line(i), i.is_jump_target)
              for i in dis.get_instructions(fn)]
    table = getattr(fn, "co_exceptiontable", b"")
    graph = build_cfg(instrs, parse_exception_table(table) if table else ())
    tree = recover_loop_regions(graph)
    return graph, tree


# One expected signature per shape, asserted on every layout in CI.
_SIGNATURES = {
    "for_continue_skips_caught_raise_handler": (
        "def f(xs):\n"
        "    for x in xs:\n"
        "        try:\n"
        "            if x:\n"
        "                continue\n"
        "            else:\n"
        "                raise ValueError()\n"
        "        except ValueError:\n"
        "            h()\n"
        "        finally:\n"
        "            clean()\n"
        "        after()\n"
        "    return 0\n",
        (("loop", False, ("fallthrough", "continue", "raise"), ()),)),
    "for_return_through_protected_iterator_pop": (
        "def f(xs):\n"
        "    try:\n"
        "        for x in xs:\n"
        "            if x:\n"
        "                return 1\n"
        "            work()\n"
        "    except ValueError:\n"
        "        h()\n"
        "    tail()\n"
        "    return 0\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "while_ternary_finally_condition_markers": (
        "def f(x):\n"
        "    while q():\n"
        "        try:\n"
        "            if q() if x else h():\n"
        "                return 1\n"
        "            work()\n"
        "        finally:\n"
        "            clean()\n"
        "        after()\n"
        "    tail()\n"
        "    return 0\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "for_finally_raise_arm_and_normal_closing": (
        "def f(xs):\n    for x in xs:\n        try:\n"
        "            if x: raise ValueError()\n        finally:\n"
        "            clean()\n        work()\n    return 1\n",
        (("loop", False, ("fallthrough", "raise"), ()),)),
    "for_inline_finally_return_marker": (
        "def f(xs):\n"
        "    for x in xs:\n"
        "        try:\n"
        "            if x: return 1\n"
        "        finally:\n"
        "            clean()\n"
        "        work()\n"
        "    tail()\n"
        "    return 0\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "for_negated_chain_raise_copy": (
        "def f(xs):\n"
        "    for x in xs:\n"
        "        if not (0 < x < 5):\n"
        "            raise ValueError()\n"
        "        work()\n"
        "    tail()\n"
        "    return 0\n",
        (("loop", False, ("fallthrough", "raise"), ()),)),
    "for_ternary_return_with_fallthrough_join": (
        "def f(xs):\n"
        "    for x in xs:\n"
        "        with cm():\n"
        "            if q() if x else h():\n"
        "                return 1\n"
        "        work()\n"
        "    tail()\n"
        "    return 0\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "for_short_circuit_assignment_finally": (
        "def f(xs, p, q):\n"
        "    for x in xs:\n"
        "        try:\n"
        "            a = p and q\n"
        "        finally:\n"
        "            clean()\n"
        "        after()\n"
        "    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "for_chained_comparison_return_arm": (
        "def f(xs):\n"
        "    for x in xs:\n"
        "        if 0 < x < 5:\n"
        "            return 1\n"
        "        g()\n"
        "    z()\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "for_negated_chained_comparison_return_arm": (
        "def f(xs):\n    for x in xs:\n        if not (0 < x < 5):\n"
        "            return 1\n        g()\n    z()\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "for_child_exhaustion_shared_finally": (
        "def f(xs, ys):\n"
        "    for x in xs:\n"
        "        try:\n"
        "            for y in ys:\n"
        "                if y:\n"
        "                    break\n"
        "        finally:\n"
        "            clean()\n"
        "        if q():\n"
        "            work()\n"
        "    return 1\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough", "break"), ()),)),)),
    "for_compound_guard_break": (
        "def f(xs, a, b):\n"
        "    for x in xs:\n"
        "        if a and b:\n"
        "            break\n"
        "        g()\n"
        "    z()\n",
        (("loop", False, ("fallthrough", "break"), ()),)),
    "while_true_one_line_try_return_handler": (
        "def f():\n"
        "    while True:\n"
        "        try: g()\n"
        "        except ValueError: return 1\n",
        (("loop", False, ("return",), ()),)),
    "for_child_else_blank_line_closing": (
        "def f(xs, ys):\n"
        "    for x in xs:\n"
        "        for y in ys:\n"
        "            if y:\n"
        "                break\n"
        "        else:\n"
        "            if q():\n"
        "\n"
        "                work()\n"
        "    return 1\n",
        (("loop", False, ("fallthrough",),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    # Header identity is stable; handler continue classification is tracked in #536.
    "while_true_except_continue_header_fold": (
        "def f(x, g):\n"
        "    while True:\n"
        "        try:\n"
        "            v = next(x)\n"
        "        except StopIteration:\n"
        "            continue\n"
        "        g(v)\n",
        (("loop", False, (), ()),)),
    "while_true_negated_chain_continue": (
        "def f(a, g):\n"
        "    while True:\n"
        "        if not 1 < a() < 9:\n"
        "            continue\n"
        "        g()\n",
        (("loop", False, ("continue",), ()),)),
    "for_child_nonterminating_try_wrapper": (
        "def f(xs):\n"
        "    for x in xs:\n"
        "        try:\n"
        "            while True:\n"
        "                if c():\n"
        "                    work()\n"
        "        except ValueError:\n"
        "            h()\n"
        "        k()\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, (), ()),)),)),
    "while_true_child_multiline_raise": (
        "def f(t, x, a, p, E):\n"
        "    while 1:\n"
        "        if not t:\n"
        "            x()\n"
        "        while 1:\n"
        "            if a():\n"
        "                if p:\n"
        "                    break\n"
        "            else:\n"
        "                raise E('x',\n"
        "                    t)\n",
        (("loop", False, ("raise",),
          (("loop", False, ("break", "raise"), ()),)),)),
    "for_in_handler_explicit_bare_raise": (
        "def f(xs):\n"
        "    try:\n"
        "        g()\n"
        "    except ValueError:\n"
        "        for x in xs:\n"
        "            if x: raise\n"
        "            work()\n"
        "    tail()\n"
        "    return 0\n",
        (("loop", False, ("fallthrough", "reraise"), ()),)),
    "for_compound_call_guard_break": (
        "def f(xs):\n"
        "    for x in xs:\n"
        "        if q() and h():\n"
        "            break\n"
        "        work()\n"
        "    tail()\n",
        (("loop", False, ("fallthrough", "break"), ()),)),
    "for_plain": (
        "def f(xs):\n    for x in xs:\n        g(x)\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "for_break_continue_else": (
        "def f(xs):\n    for x in xs:\n        if x == 1:\n            continue\n"
        "        if x == 2:\n            break\n    else:\n        g()\n    h()\n    x = 1\n    return x\n",
        (("loop", True, ("fallthrough", "break", "continue"), ()),)),
    "while_true_break": (
        "def f():\n    while True:\n        if g():\n            break\n"
        "        h()\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break",), ()),)),
    "nested_no_statement_between_heads": (
        "def f(xs, ys):\n    for x in xs:\n        for y in ys:\n"
        "            g(x, y)\n    return 1\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough",), ()),)),)),
    "sequential_loops": (
        "def f(xs):\n    for x in xs:\n        g(x)\n"
        "    while xs:\n        xs = xs[1:]\n    return xs\n",
        (("loop", False, ("fallthrough",), ()),
         ("loop", False, ("fallthrough",), ()))),
    "if_else_in_loop": (
        "def f(xs):\n    for x in xs:\n        if x:\n            g()\n"
        "        else:\n            h()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "return_in_loop": (
        "def f(xs):\n    for x in xs:\n        if x:\n            return x\n"
        "    return None\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "raise_in_loop": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            raise ValueError(x)\n    return 1\n",
        (("loop", False, ("fallthrough", "raise"), ()),)),
    "for_break_no_else": (
        "def f(xs):\n    for x in xs:\n        if x:\n            break\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "break"), ()),)),
    "except_break": (
        "def f(xs):\n    for x in xs:\n        try:\n            g(x)\n"
        "        except ValueError:\n            break\n    k()\n    x = 1\n"
        "    return x\n",
        (("loop", False, ("fallthrough", "break"), ()),)),
    "while_true_except_break": (
        "def f():\n    while True:\n        try:\n            g()\n"
        "        except ValueError:\n            break\n    k()\n    x = 1\n"
        "    return x\n",
        (("loop", False, ("break",), ()),)),
    "while_except_fallthrough": (
        "def f(c):\n    while c():\n        try:\n            g()\n"
        "        except ValueError:\n            h()\n    k()\n    x = 1\n"
        "    return x\n",
        (("loop", False, ("fallthrough",), ()),)),
    "for_except_break_else": (
        "def f(xs):\n    for x in xs:\n        try:\n            g(x)\n"
        "        except ValueError:\n            break\n    else:\n"
        "        h()\n    k()\n    x = 1\n    return x\n",
        (("loop", True, ("fallthrough", "break"), ()),)),

    "handler_return": (
        "def f():\n    while True:\n        try:\n            g()\n"
        "        except ValueError:\n            return 1\n",
        (("loop", False, ("return",), ()),)),
    "handler_raise": (
        "def f():\n    while True:\n        try:\n            g()\n"
        "        except ValueError:\n            raise ValueError(1)\n",
        (("loop", False, ("raise",), ()),)),
    # A blank line (or handler work, or an inner handler) before a
    # handler raise puts it two-plus lines past the match pops, the
    # line gap a handler break copy's tail has; the raise carries no
    # POP_EXCEPT, so it is not that copy and no break is invented.
    "handler_raise_blank_line": (
        "def f():\n    while True:\n        try:\n            g()\n"
        "        except ValueError:\n\n            raise ValueError(1)\n",
        (("loop", False, ("raise",), ()),)),
    "handler_work_raise_blank_line": (
        "def f():\n    while True:\n        try:\n            g()\n"
        "        except ValueError:\n            h()\n\n"
        "            raise ValueError(1)\n",
        (("loop", False, ("raise",), ()),)),
    "for_handler_raise_blank_line": (
        "def f(xs):\n    for x in xs:\n        try:\n            g(x)\n"
        "        except ValueError:\n\n            raise ValueError(1)\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "raise"), ()),)),
    "inner_handler_raise_blank_line": (
        "def f():\n    while True:\n        try:\n            g()\n"
        "        except ValueError:\n            try:\n                h()\n"
        "            except TypeError:\n\n                raise ValueError(1)\n",
        (("loop", False, ("raise",), ()),)),
    # The genuine copies the gap names, POP_EXCEPT and all, stay
    # merges: handler break through finally/with, and a raising tail.
    "handler_break_finally_else": (
        "def f(xs):\n    for x in xs:\n        try:\n            g(x)\n"
        "        except ValueError:\n            try:\n                break\n"
        "            finally:\n                cleanup()\n    else:\n"
        "        return 1\n    return 2\n",
        (("loop", True, ("fallthrough", "break"), ()),)),
    "handler_break_with_else": (
        "def f(xs):\n    for x in xs:\n        try:\n            g(x)\n"
        "        except ValueError:\n            with m():\n                break\n"
        "    else:\n        return 1\n    return 2\n",
        (("loop", True, ("fallthrough", "break"), ()),)),
    "handler_break_else_raise_tail": (
        "def f(xs):\n    for x in xs:\n        try:\n            g(x)\n"
        "        except ValueError:\n            break\n    else:\n"
        "        return 1\n    raise TypeError()\n",
        (("loop", True, ("fallthrough", "break"), ()),)),
    "handler_break_then_for": (
        "def f(xs):\n    while True:\n        try:\n            g()\n"
        "        except ValueError:\n            break\n"
        "    for x in xs:\n        h(x)\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break",), ()),
         ("loop", False, ("fallthrough",), ()))),
    "header_return": (
        "def f():\n    while True:\n        if g():\n            return 1\n"
        "        h()\n",
        (("loop", False, ("return",), ()),)),
    "header_raise": (
        "def f():\n    while True:\n        if g():\n            raise ValueError(1)\n"
        "        h()\n",
        (("loop", False, ("raise",), ()),)),
    "multiblock_return": (
        "def f(xs, y):\n    for x in xs:\n        if x:\n"
        "            return 1 if y else 2\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "break_with_no_else": (
        "def f(xs):\n    for x in xs:\n        with cm():\n"
        "            if x:\n                break\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "break"), ()),)),
    "break_finally_no_else": (
        "def f(xs):\n    for x in xs:\n        try:\n"
        "            if x:\n                break\n"
        "        finally:\n            cleanup()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "break"), ()),)),
    "break_with_else": (
        "def f(xs):\n    for x in xs:\n        with cm():\n"
        "            if x:\n                break\n"
        "    else:\n        h()\n    k()\n    x = 1\n    return x\n",
        (("loop", True, ("fallthrough", "break"), ()),)),
    "short_else_for": (
        "def f(xs):\n    for x in xs:\n        if x:\n            break\n"
        "    else:\n        y = 1\n    k()\n    x = 1\n    return x\n",
        (("loop", True, ("fallthrough", "break"), ()),)),
    "short_else_while": (
        "def f(c):\n    while c():\n        if c():\n            break\n"
        "    else:\n        y = 1\n    k()\n    x = 1\n    return x\n",
        (("loop", True, ("fallthrough", "break"), ()),)),
    "continue_finally": (
        "def f(xs):\n    for x in xs:\n        try:\n"
        "            if x:\n                continue\n            g(x)\n"
        "        finally:\n            a()\n            b()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "continue_with": (
        "def f(xs):\n    for x in xs:\n        with cm():\n"
        "            if x:\n                continue\n            g(x)\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "break_finally_while_true": (
        "def f():\n    while True:\n        try:\n"
        "            if g():\n                break\n            h()\n"
        "        finally:\n            cleanup()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break",), ()),)),

    # Fix round 2 (PR #538 review): terminal arms through cleanup, handler
    # break merges, two-layer cleanup continues, loop-else terminal bodies
    # and inner-loop orelse. One signature per shape on every layout.
    "return_with": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            with cm():\n                return 1\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "return_nested_with": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            with a():\n                with b():\n"
        "                    return 1\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "return_with_finally": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            try:\n                with cm():\n"
        "                    return 1\n            finally:\n"
        "                cleanup()\n        g(x)\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "return_finally_with": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            with cm():\n                try:\n"
        "                    return 1\n                finally:\n"
        "                    cleanup()\n        g(x)\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "try_else_return_in_loop": (
        "def f(xs):\n    for x in xs:\n        try:\n"
        "            g(x)\n        except ValueError:\n"
        "            h()\n        else:\n            return 1\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "try_except_return_arm": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            try:\n                return 1\n"
        "            except ValueError:\n                return 2\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "return_ternary_with": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            with cm():\n                return 1 if x else 2\n"
        "        g(x)\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "return_conditional_finally": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            try:\n                return 1\n"
        "            finally:\n                if x:\n"
        "                    a()\n                else:\n"
        "                    b()\n        g(x)\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "break_conditional_finally_while_true": (
        "def f(c):\n    while True:\n        try:\n"
        "            if c:\n                break\n            g()\n"
        "        finally:\n            if c:\n                a()\n"
        "            else:\n                b()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break",), ()),)),
    "handler_break_with_for": (
        "def f(xs):\n    while True:\n        try:\n"
        "            g()\n        except ValueError:\n"
        "            break\n    with cm():\n        for x in xs:\n"
        "            h(x)\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break",), ()),
         ("loop", False, ("fallthrough",), ()))),
    "handler_break_try_for": (
        "def f(xs):\n    while True:\n        try:\n"
        "            g()\n        except ValueError:\n"
        "            break\n    try:\n        for x in xs:\n"
        "            h(x)\n    except ValueError:\n        h2()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break",), ()),
         ("loop", False, ("fallthrough",), ()))),
    "handler_break_for_else": (
        "def f(xs):\n    while True:\n        try:\n"
        "            g()\n        except ValueError:\n"
        "            break\n    for x in xs:\n        if x:\n"
        "            break\n    else:\n        h()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break",), ()),
         ("loop", True, ("fallthrough", "break"), ()))),
    "sequential_handler_break_loops": (
        "def f(xs):\n    while True:\n        try:\n"
        "            g()\n        except ValueError:\n"
        "            break\n    while True:\n        try:\n"
        "            g()\n        except ValueError:\n"
        "            break\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break",), ()),
         ("loop", False, ("break",), ()))),
    "conditional_handler_break_for": (
        "def f(xs, c):\n    while True:\n        try:\n"
        "            g()\n        except ValueError:\n"
        "            if c:\n                break\n"
        "            return 1\n    for x in xs:\n        h(x)\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break", "return"), ()),
         ("loop", False, ("fallthrough",), ()))),
    "handler_break_through_with_wrapped_for": (
        "def f(xs):\n    while True:\n        try:\n"
        "            g()\n        except ValueError:\n"
        "            with cm():\n                break\n"
        "    with cm2():\n        for x in xs:\n            h(x)\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break",), ()),
         ("loop", False, ("fallthrough",), ()))),
    "handler_break_through_finally_wrapped_for": (
        "def f(xs):\n    while True:\n        try:\n"
        "            g()\n        except ValueError:\n"
        "            try:\n                break\n"
        "            finally:\n                cleanup()\n"
        "    with cm():\n        for x in xs:\n            h(x)\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break",), ()),
         ("loop", False, ("fallthrough",), ()))),
    "handler_child_loop_then_sibling": (
        "def f(xs, ys):\n    while True:\n        try:\n"
        "            g()\n        except ValueError:\n"
        "            for y in ys:\n                h(y)\n"
        "            break\n    for x in xs:\n        h(x)\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break",),
          (("loop", False, ("fallthrough",), ()),)),
         ("loop", False, ("fallthrough",), ()))),
    "continue_with_finally": (
        "def f(xs):\n    for x in xs:\n        with cm():\n"
        "            try:\n                if x:\n"
        "                    continue\n                g(x)\n"
        "            finally:\n                cleanup()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "continue_finally_with": (
        "def f(xs):\n    for x in xs:\n        try:\n"
        "            with cm():\n                if x:\n"
        "                    continue\n                g(x)\n"
        "        finally:\n            cleanup()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "continue_two_finally": (
        "def f(xs):\n    for x in xs:\n        try:\n"
        "            try:\n                if x:\n"
        "                    continue\n                g(x)\n"
        "            finally:\n                a()\n"
        "        finally:\n            b()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "continue_two_with": (
        "def f(xs):\n    for x in xs:\n        with a():\n"
        "            with b():\n                if x:\n"
        "                    continue\n                g(x)\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "continue_conditional_finally": (
        "def f(xs):\n    for x in xs:\n        try:\n"
        "            if x:\n                continue\n"
        "            g(x)\n        finally:\n"
        "            if g():\n                a()\n"
        "            else:\n                b()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "continue_try_in_finally": (
        "def f(xs):\n    for x in xs:\n        try:\n"
        "            if x:\n                continue\n"
        "            g(x)\n        finally:\n"
        "            try:\n                a()\n"
        "            except ValueError:\n                b()\n"
        "            c2()\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "while_finally_continue": (
        "def f(c):\n    while c():\n        try:\n"
        "            if c():\n                continue\n"
        "            g()\n        finally:\n            cleanup()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "else_return": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            break\n    else:\n        return 1\n"
        "    return 2\n",
        (("loop", True, ("fallthrough", "break"), ()),)),
    "else_return_long_tail": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            break\n    else:\n        return 1\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", True, ("fallthrough", "break"), ()),)),
    "else_raise": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            break\n    else:\n"
        "        raise ValueError(1)\n    return 2\n",
        (("loop", True, ("fallthrough", "break"), ()),)),
    "return_arm_else_return": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            return 2\n    else:\n        return 1\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "inner_break_outer_else": (
        "def f(xs, ys):\n    for x in xs:\n        for y in ys:\n"
        "            if y:\n                break\n"
        "    else:\n        h()\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough", "break"), ()),)),)),
    "inner_break_in_except": (
        "def f(xs, ys):\n    for x in xs:\n        try:\n"
        "            g(x)\n        except ValueError:\n"
        "            for y in ys:\n                if y:\n"
        "                    break\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough", "break"), ()),)),)),
    "return_three_with_last": (
        # Terminal return through three with layers as the last body
        # statement: the body-end cleanup copies jumping back to the
        # header are closing flow, not a continue (PR #538 round 3).
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            with a():\n                with b():\n"
        "                    with c():\n                        return 1\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "continue_three_with_arm_then_g": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            with a():\n                with b():\n"
        "                    with c():\n                        continue\n"
        "        g(x)\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "else_return_one_line_break": (
        # The break pop does not start its line; the else-terminal line
        # signal must still read break + orelse (PR #538 round 3).
        "def f(xs):\n    for x in xs:\n        if x: break\n"
        "    else: return 1\n    return 2\n",
        (("loop", True, ("fallthrough", "break"), ()),)),
    "else_return_semicolon_tail": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            break\n    else:\n        return 1\n"
        "    k(); return 2\n",
        (("loop", True, ("fallthrough", "break"), ()),)),
    "rotated_while_continue": (
        # Rotated layouts duplicate the condition at the body end; that
        # is one loop, not a phantom child (PR #538 round 3).
        "def f(c):\n    while c():\n        if c():\n"
        "            continue\n        g()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "rotated_while_and_finally_continue": (
        "def f(c, d):\n    while c() and d():\n        try:\n"
        "            if c():\n                continue\n            g()\n"
        "        finally:\n            cleanup()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "rotated_while_or_finally_continue": (
        "def f(c, d):\n    while c() or d():\n        try:\n"
        "            if c():\n                continue\n            g()\n"
        "        finally:\n            cleanup()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "while_or_plain": (
        "def f(c, d):\n    while c() or d():\n        g()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",), ()),)),
    "nested_rotated_outer_continue": (
        "def f(c, d):\n    while c():\n        if c():\n"
        "            continue\n        while d():\n            if d():\n"
        "                break\n            g()\n        h()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", False, ("fallthrough", "break"), ()),)),)),
    # Fix round 4 (PR #538 re-review): guard-witness and pop-stub
    # blockers. A terminal arm whose else arm holds work invents no
    # continue, an else-arm continue is found on every layout (the
    # SETUP layout threads it into the guard, leaving a dead stub),
    # a while-True terminal last statement is only a return, and work
    # before a break does not defeat the pop-stub line signal.
    "terminal_else_work_for": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            with a():\n                with b():\n"
        "                    with c():\n                        return 1\n"
        "        else:\n            g(x)\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "terminal_else_work_while": (
        "def f(c):\n    while c():\n        if c():\n"
        "            with a():\n                with b():\n"
        "                    with c():\n                        return 1\n"
        "        else:\n            g()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "continue_else_for": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            g(x)\n        else:\n            continue\n"
        "        h(x)\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "continue_else_while": (
        "def f(c):\n    while c():\n        if c():\n"
        "            g()\n        else:\n            continue\n"
        "        h()\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "continue_else_nested_arm_then_work": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            if x:\n                g(x)\n            else:\n"
        "                h(x)\n        else:\n            continue\n"
        "        k(x)\n    m()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "while_true_terminal_last": (
        "def f(c):\n    while True:\n        if c:\n"
        "            with a():\n                with b():\n"
        "                    with c():\n                        return 1\n",
        (("loop", False, ("return",), ()),)),
    "break_work_else_return": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            g()\n            break\n    else:\n"
        "        return 1\n    return 2\n",
        (("loop", True, ("fallthrough", "break"), ()),)),
    "break_assign_else_return": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            y = 1\n            break\n    else:\n"
        "        return 1\n    return 2\n",
        (("loop", True, ("fallthrough", "break"), ()),)),
    "break_assign_semicolon_else_return": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            y = 1; break\n    else:\n"
        "        return 1\n    return 2\n",
        (("loop", True, ("fallthrough", "break"), ()),)),
    "break_semicolon_else_return": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            g(); break\n    else:\n"
        "        return 1\n    return 2\n",
        (("loop", True, ("fallthrough", "break"), ()),)),
    "break_work_else_return_long_tail": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            g()\n            break\n    else:\n"
        "        return 1\n    k(); return 2\n",
        (("loop", True, ("fallthrough", "break"), ()),)),
    "break_work_else_return_tail_work": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            g()\n            break\n    else:\n"
        "        return 1\n    k()\n    x = 1\n    return x\n",
        (("loop", True, ("fallthrough", "break"), ()),)),
    "return_arm_blank_lines_else": (
        # The expression pop beside the iterator pop, lines before the
        # return, is not a break: no break, so the else is not named.
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            g()\n\n\n            return 1\n    else:\n"
        "        return 2\n    return 3\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "continue_last_for": (
        # A continue as the last body statement is indistinguishable
        # from body-end flow and reads as closing (documented limit).
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            continue\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",), ()),)),
    # Fix round 5 (PR #538 re-review): work before a continue, branching
    # work before a break, and the while-True guard header. The explicit
    # jump's line separates work-then-continue from a branch-end arm;
    # branching work's pop stub is inside the would-be terminal region,
    # not at its entry; a guard header folds with its pass-through
    # header instead of recovering as a phantom child, and its break /
    # return arms through cleanup are exits, not fallthrough.
    "work_before_continue_for": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            g()\n            continue\n        h(x)\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "work_before_continue_while": (
        "def f(c):\n    while c():\n        if c():\n"
        "            g()\n            continue\n        h()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "assign_before_continue_for": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            y = 1\n            continue\n        h(x)\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "assert_before_continue_for": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            assert x\n            continue\n        h(x)\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue", "raise"), ()),)),
    "work_before_continue_else_arm": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            g(x)\n        else:\n            h(x)\n"
        "            continue\n        k(x)\n"
        "    m()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "work_before_continue_while_true": (
        "def f(c):\n    while True:\n        if c:\n"
        "            g()\n            continue\n        h()\n"
        "        if c:\n            break\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break", "continue"), ()),)),
    "branching_work_before_break_ternary_else_return": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            y = 1 if x else 2\n            break\n"
        "    else:\n        return 1\n    return 2\n",
        (("loop", True, ("fallthrough", "break"), ()),)),
    "branching_work_before_break_and_else_return": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            y = x and g()\n            break\n"
        "    else:\n        return 1\n    return 2\n",
        (("loop", True, ("fallthrough", "break"), ()),)),
    "branching_work_before_break_if_else_return": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            if g():\n                h()\n            break\n"
        "    else:\n        return 1\n    return 2\n",
        (("loop", True, ("fallthrough", "break"), ()),)),
    "assert_before_break_else_return": (
        # The assertion is on ``y``, not the guard's ``x``, so the
        # raise is a real exit of the arm, not a dead one.
        "def f(xs, y):\n    for x in xs:\n        if x:\n"
        "            assert y\n            break\n"
        "    else:\n        return 1\n    return 2\n",
        (("loop", True, ("fallthrough", "break", "raise"), ()),)),
    "branching_work_before_return_ternary_else_return": (
        # The return sibling: the same branching work, then return,
        # invents no break and names no else.
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            y = 1 if x else 2\n            return 2\n"
        "    else:\n        return 1\n    return 3\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "assert_before_return_else_return": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            assert x\n            return 2\n"
        "    else:\n        return 1\n    return 3\n",
        (("loop", False, ("fallthrough", "return", "raise"), ()),)),
    "while_true_continue_guard_break_guard": (
        "def f(c):\n    while True:\n        if c:\n"
        "            continue\n        g()\n        if c:\n"
        "            break\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break", "continue"), ()),)),
    "while_true_continue_else_work": (
        "def f(c):\n    while True:\n        if c:\n"
        "            g()\n        else:\n            continue\n"
        "        h()\n    k()\n",
        (("loop", False, ("continue",), ()),)),
    "while_true_try_break_finally_guard": (
        "def f(c):\n    while True:\n        if c:\n"
        "            try:\n                break\n"
        "            finally:\n                cleanup()\n        g()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break",), ()),)),
    "while_true_try_return_finally_guard_nothing_after": (
        "def f(c):\n    while True:\n        if c:\n"
        "            try:\n                return 1\n"
        "            finally:\n                cleanup()\n",
        (("loop", False, ("return",), ()),)),
    "while_true_try_continue_finally_guard_break_guard": (
        "def f(c):\n    while True:\n        if c:\n"
        "            try:\n                continue\n"
        "            finally:\n                cleanup()\n        g()\n"
        "        if c:\n            break\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break", "continue"), ()),)),
    # Fix round 6 (PR #538 re-review): a guard is not a condition DAG.
    # An inner loop first with a break guard and no work after it, and
    # an else-arm break guard, read as fallthrough on every layout;
    # compound/nested/with continue guards recovered as a phantom
    # child or fallthrough. Genuine duplicated conditions (plain and
    # with a continue) and a genuine inner loop before an outer
    # continue keep their identity.
    "inner_loop_first_break_guard_no_work_after": (
        "def f(c, xs):\n    while True:\n        for x in xs:\n"
        "            g(x)\n        if c:\n            break\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break",),
          (("loop", False, ("fallthrough",), ()),)),)),
    "while_true_else_break_work_after": (
        "def f(c):\n    while True:\n        if c:\n            g()\n"
        "        else:\n            break\n        h()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break",), ()),)),
    "while_true_else_break_no_work_after": (
        "def f(c):\n    while True:\n        if c:\n            g()\n"
        "        else:\n            break\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break",), ()),)),
    "while_true_else_return_work_after": (
        "def f(c):\n    while True:\n        if c:\n            g()\n"
        "        else:\n            return 1\n        h()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("return",), ()),)),
    "compound_continue_guard_first": (
        "def f(c):\n    while True:\n        if c and c:\n"
        "            continue\n        g()\n        if c:\n"
        "            break\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break", "continue"), ()),)),
    "nested_continue_guard_first": (
        "def f(c):\n    while True:\n        if c:\n"
        "            if c:\n                continue\n        g()\n"
        "        if c:\n            break\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break", "continue"), ()),)),
    "compound_continue_guard_work_first": (
        "def f(c):\n    while True:\n        pre()\n"
        "        if c and c:\n            continue\n        g()\n"
        "        if c:\n            break\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break", "continue"), ()),)),
    "with_continue_guard_first": (
        "def f(c):\n    while True:\n        if c:\n"
        "            with cm():\n                continue\n        g()\n"
        "        if c:\n            break\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break", "continue"), ()),)),
    "inner_loop_first_continue_guard": (
        "def f(c, xs):\n    while True:\n        for x in xs:\n"
        "            g(x)\n        if c:\n            continue\n"
        "        h()\n        if c:\n            break\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break", "continue"),
          (("loop", False, ("fallthrough",), ()),)),)),
    "while_and_plain": (
        "def f(c, d):\n    while c() and d():\n        g()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",), ()),)),
    "while_and_continue": (
        "def f(c, d):\n    while c() and d():\n        if c():\n"
        "            continue\n        g()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "while_or_continue": (
        "def f(c, d):\n    while c() or d():\n        if c():\n"
        "            continue\n        g()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "while_else_break_guard": (
        "def f(c):\n    while c():\n        if c():\n"
        "            g()\n        else:\n            break\n        h()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "break"), ()),)),
    # Fix round 7 (PR #538 re-review): compound guard siblings. A
    # compound else-arm break guard in a while-True loop invented a
    # fallthrough on the SETUP layout, its first block reading as a
    # condition and its second as the guard; an inner loop first with
    # a compound/nested break or return guard and no work after it
    # invented a continue on the inverted layout, the body-end stub
    # beside the guard chain witnessing on its own exit arm. A
    # genuine condition with an else-break guard, and a genuine
    # continue guard with only a break guard after it, keep theirs.
    "while_true_compound_else_break_work_after": (
        "def f(c):\n    while True:\n        if c and c:\n"
        "            g()\n        else:\n            break\n        h()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break",), ()),)),
    "while_true_compound_else_break_no_work_after": (
        "def f(c):\n    while True:\n        if c and c:\n"
        "            g()\n        else:\n            break\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break",), ()),)),
    "while_and_else_break_guard": (
        "def f(c, d):\n    while c() and d():\n        if c():\n"
        "            g()\n        else:\n            break\n        h()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "break"), ()),)),
    "inner_loop_first_compound_break_guard_no_work_after": (
        "def f(c, xs):\n    while True:\n        for x in xs:\n"
        "            g(x)\n        if c and c:\n            break\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break",),
          (("loop", False, ("fallthrough",), ()),)),)),
    "inner_loop_first_nested_break_guard_no_work_after": (
        "def f(c, xs):\n    while True:\n        for x in xs:\n"
        "            g(x)\n        if c:\n            if c:\n"
        "                break\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break",),
          (("loop", False, ("fallthrough",), ()),)),)),
    "inner_loop_first_compound_return_guard_no_work_after": (
        "def f(c, xs):\n    while True:\n        for x in xs:\n"
        "            g(x)\n        if c and c:\n            return 1\n",
        (("loop", False, ("return",),
          (("loop", False, ("fallthrough",), ()),)),)),
    "inner_loop_first_nested_return_guard_no_work_after": (
        "def f(c, xs):\n    while True:\n        for x in xs:\n"
        "            g(x)\n        if c:\n            if c:\n"
        "                return 1\n",
        (("loop", False, ("return",),
          (("loop", False, ("fallthrough",), ()),)),)),
    "continue_guard_then_break_guard_only": (
        "def f(c):\n    while True:\n        if c:\n"
        "            continue\n        if c:\n            break\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break", "continue"), ()),)),
    "compound_continue_guard_then_break_guard": (
        "def f(c):\n    while True:\n        if c and c:\n"
        "            continue\n        if c:\n            break\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break", "continue"), ()),)),
    # Fix round 8 (PR #538 re-review): an else-break guard followed
    # by a break guard. The later guard reaching the same tail
    # defeated the dead-stub signal on the SETUP layout, inventing
    # a fallthrough, and with no work after it its arm is only the
    # break's NOP marker falling into the tail on the cold-handler
    # layouts, read as a return arm holding the tail. Plain and
    # compound/nested/else-arm second guards, and two plain break
    # guards, are the same chain; a genuine condition with the
    # same guards inside keeps its fallthrough.
    "while_true_else_break_then_break_guard_work_after": (
        "def f(c):\n    while True:\n        if c:\n            g()\n"
        "        else:\n            break\n        if c:\n"
        "            break\n        h()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break",), ()),)),
    "while_true_else_break_then_break_guard_no_work_after": (
        "def f(c):\n    while True:\n        if c:\n            g()\n"
        "        else:\n            break\n        if c:\n"
        "            break\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break",), ()),)),
    "while_true_compound_else_break_then_break_guard_no_work": (
        "def f(c):\n    while True:\n        if c and c:\n"
        "            g()\n        else:\n            break\n"
        "        if c:\n            break\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break",), ()),)),
    "while_true_else_break_then_compound_break_guard_work": (
        "def f(c):\n    while True:\n        if c:\n            g()\n"
        "        else:\n            break\n        if c and c:\n"
        "            break\n        h()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break",), ()),)),
    "while_true_else_break_then_compound_break_guard_no_work": (
        "def f(c):\n    while True:\n        if c:\n            g()\n"
        "        else:\n            break\n        if c and c:\n"
        "            break\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break",), ()),)),
    "while_true_else_break_then_nested_break_guard_no_work": (
        "def f(c):\n    while True:\n        if c:\n            g()\n"
        "        else:\n            break\n        if c:\n"
        "            if c:\n                break\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break",), ()),)),
    "while_true_else_break_then_else_break_work_after": (
        "def f(c):\n    while True:\n        if c:\n            g()\n"
        "        else:\n            break\n        if c:\n"
        "            h()\n        else:\n            break\n        i()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break",), ()),)),
    "while_true_else_break_then_else_break_no_work_after": (
        "def f(c):\n    while True:\n        if c:\n            g()\n"
        "        else:\n            break\n        if c:\n"
        "            h()\n        else:\n            break\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break",), ()),)),
    "while_true_two_break_guards_no_work_after": (
        "def f(c):\n    while True:\n        if c:\n"
        "            break\n        if c:\n            break\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break",), ()),)),
    "while_else_break_then_break_guard_work_after": (
        "def f(c):\n    while c():\n        if c():\n            g()\n"
        "        else:\n            break\n        if c():\n"
        "            break\n        h()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "break"), ()),)),
    "while_else_break_then_break_guard_no_work_after": (
        "def f(c):\n    while c():\n        if c():\n            g()\n"
        "        else:\n            break\n        if c():\n"
        "            break\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "break"), ()),)),
    # Fix round 9 (PR #538 re-review): a multiline compound guard's
    # jump carries the statement's opening line, behind its second
    # operand, and an ``or`` guard chain merged into the header is
    # not a condition; an arm holding an inner loop, an assert or a
    # try before its break is body code up to the break merge, so
    # the inner loop is a child and the raise survives; and handler
    # discovery repeats as the body expands, so a terminal arm's
    # handler raise is claimed on every layout.
    "multiline_and_guard_return": (
        "def f(c):\n    while True:\n        if (c\n"
        "                and c):\n            return 1\n",
        (("loop", False, ("return",), ()),)),
    "multiline_or_guard_return": (
        "def f(c):\n    while True:\n        if (c\n"
        "                or c):\n            return 1\n",
        (("loop", False, ("return",), ()),)),
    "multiline_and_guard_calls_return": (
        "def f(c):\n    while True:\n        if (c()\n"
        "                and c()):\n            return 1\n",
        (("loop", False, ("return",), ()),)),
    "multiline_and_guard_raise": (
        "def f(c):\n    while True:\n        if (c\n"
        "                and c):\n            raise ValueError(1)\n",
        (("loop", False, ("raise",), ()),)),
    "or_guard_return": (
        "def f(c):\n    while True:\n        if c or c:\n"
        "            return 1\n",
        (("loop", False, ("return",), ()),)),
    # A plain/compound return guard with work after it branches
    # on its own later line, where condition and duplicated-
    # condition blocks branch on the loop line: widened
    # fallthrough equivalents must not absorb the genuine return
    # arm as a further condition block or duplicated flow, in
    # either outer, with an else arm or work before it, with a
    # bare or work tail, or tail-less under a compound condition.
    "plain_return_guard_for_work_after": (
        "def f(xs, a):\n    for i in xs:\n        if a:\n"
        "            return 1\n        g()\n    return 2\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "plain_return_guard_while_work_after": (
        "def f(x, a):\n    while x:\n        if a:\n"
        "            return 1\n        g()\n    return 2\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "compound_or_return_guard_for_bare_tail": (
        "def f(xs, a, b):\n    for i in xs:\n        if a or b:\n"
        "            return 1\n        g()\n    return 2\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "compound_and_return_guard_for_bare_tail": (
        "def f(xs, a, b):\n    for i in xs:\n        if a and b:\n"
        "            return 1\n        g()\n    return 2\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "compound_or_return_guard_while_work_tail": (
        "def f(x, a, b):\n    while x:\n        if a or b:\n"
        "            return 1\n        g()\n    k()\n    x = 1\n"
        "    return x\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "compound_and_return_guard_while_work_tail": (
        "def f(x, a, b):\n    while x:\n        if a and b:\n"
        "            return 1\n        g()\n    k()\n    x = 1\n"
        "    return x\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "compound_or_return_guard_while_bare_tail": (
        "def f(x, a, b):\n    while x:\n        if a or b:\n"
        "            return 1\n        g()\n    return 2\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "compound_and_return_guard_while_bare_tail": (
        "def f(x, a, b):\n    while x:\n        if a and b:\n"
        "            return 1\n        g()\n    return 2\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "plain_return_guard_else_arm_work_after": (
        "def f(xs, a):\n    for i in xs:\n        if a:\n"
        "            return 1\n        else:\n            g()\n"
        "        h()\n    return 2\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "compound_return_guard_work_before": (
        "def f(xs, a, b):\n    for i in xs:\n        h()\n"
        "        if a or b:\n            return 1\n        g()\n"
        "    return 2\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "tail_less_or_condition_return_guard": (
        "def f(x, y):\n    while x or y:\n        if x:\n"
        "            return 1\n        g()\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "tail_less_and_condition_return_none_guard": (
        "def f(x, y):\n    while x and y:\n        if x:\n"
        "            return None\n        g()\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "arm_inner_loop_break_else": (
        "def f(xs, ys):\n    for x in xs:\n        if x:\n"
        "            for y in ys:\n                h(y)\n"
        "            break\n    else:\n        return 1\n    return 2\n",
        (("loop", True, ("fallthrough", "break"),
          (("loop", False, ("fallthrough",), ()),)),)),
    "arm_inner_loop_break_no_else": (
        "def f(xs, ys):\n    for x in xs:\n        if x:\n"
        "            for y in ys:\n                g(y)\n"
        "            break\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "break"),
          (("loop", False, ("fallthrough",), ()),)),)),
    "arm_assert_inner_loop_break_else": (
        "def f(xs, ys, y):\n    for x in xs:\n        if x:\n"
        "            assert y\n            for z in ys:\n"
        "                h(z)\n            break\n"
        "    else:\n        return 1\n    return 2\n",
        (("loop", True, ("fallthrough", "break", "raise"),
          (("loop", False, ("fallthrough",), ()),)),)),
    "arm_inner_loop_assert_break_else": (
        "def f(xs, ys, y):\n    for x in xs:\n        if x:\n"
        "            for z in ys:\n                h(z)\n"
        "            assert y\n            break\n"
        "    else:\n        return 1\n    return 2\n",
        (("loop", True, ("fallthrough", "break", "raise"),
          (("loop", False, ("fallthrough",), ()),)),)),
    "arm_inner_loop_break_while_true": (
        "def f(c, xs):\n    while True:\n        if c:\n"
        "            for x in xs:\n                h(x)\n"
        "            break\n        g()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("break",),
          (("loop", False, ("fallthrough",), ()),)),)),
    "else_arm_inner_loop_break": (
        "def f(xs, ys):\n    for x in xs:\n        if x:\n"
        "            g(x)\n        else:\n"
        "            for z in ys:\n                h(z)\n"
        "            break\n    else:\n        return 1\n    return 2\n",
        (("loop", True, ("fallthrough", "break"),
          (("loop", False, ("fallthrough",), ()),)),)),
    "arm_try_raise_handler_break_else": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            try:\n                g()\n"
        "            except ValueError:\n"
        "                raise TypeError()\n            break\n"
        "    else:\n        return 1\n    return 2\n",
        (("loop", True, ("fallthrough", "break", "raise"), ()),)),
    "handler_terminal_arm": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            try:\n                return g()\n"
        "            except ValueError:\n"
        "                raise TypeError()\n    return 0\n",
        (("loop", False, ("fallthrough", "return", "raise"), ()),)),
    "handler_terminal_arm_work_after": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            try:\n                return g()\n"
        "            except ValueError:\n"
        "                raise TypeError()\n        h(x)\n"
        "    return 0\n",
        (("loop", False, ("fallthrough", "return", "raise"), ()),)),
    # The handler/cleanup break copy merged with the tail is the
    # merge, not a handler return: on the SETUP layout the match
    # branches straight to it, and claiming it added a return exit
    # the source does not have (with/try-else arm, 3.10). A handler
    # return's pops sit on the return's line and stay claimed.
    "with_arm_break_else": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            with m():\n                g()\n"
        "            break\n    else:\n        return 1\n    return 2\n",
        (("loop", True, ("fallthrough", "break"), ()),)),
    "try_else_arm_break_else": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            try:\n                g()\n"
        "            except ValueError:\n                h()\n"
        "            else:\n                q()\n            break\n"
        "    else:\n        return 1\n    return 2\n",
        (("loop", True, ("fallthrough", "break"), ()),)),
    "handler_work_break_else": (
        "def f(xs):\n    for x in xs:\n        try:\n"
        "            g(x)\n        except ValueError:\n"
        "            h()\n            break\n"
        "    else:\n        return 1\n    return 2\n",
        (("loop", True, ("fallthrough", "break"), ()),)),
    "arm_handler_return_break_else": (
        "def f(xs):\n    for x in xs:\n        if x:\n"
        "            try:\n                g()\n"
        "            except ValueError:\n                h()\n"
        "                return 1\n            break\n"
        "    else:\n        return 2\n    return 3\n",
        (("loop", True, ("fallthrough", "break", "return"), ()),)),
    # Fix round 10 (PR #538 re-review): an inner loop first/only in
    # the outer body. Its fallthrough arm holds the remaining outer
    # work and closing jump, or exits straight to the outer header
    # through stubs on the condition's line; neither is a continue
    # guard to fold away, a break, or an outer continue.
    "while_true_inner_for_work_after": (
        "def f(xs):\n    while True:\n        for x in xs:\n"
        "            k()\n        g()\n",
        (("loop", False, (),
          (("loop", False, ("fallthrough",), ()),)),)),
    "while_true_inner_for_break_work_after": (
        "def f(xs):\n    while True:\n        for x in xs:\n"
        "            if c():\n                break\n        g()\n",
        (("loop", False, (),
          (("loop", False, ("fallthrough", "break"), ()),)),)),
    "while_true_inner_for_only": (
        "def f(xs):\n    while True:\n        for x in xs:\n"
        "            k()\n",
        (("loop", False, (),
          (("loop", False, ("fallthrough",), ()),)),)),
    "while_true_inner_for_continue_work_after": (
        "def f(xs):\n    while True:\n        for x in xs:\n"
        "            if c():\n                continue\n"
        "            k()\n        g()\n",
        (("loop", False, (),
          (("loop", False, ("fallthrough", "continue"), ()),)),)),
    "while_true_work_inner_for_work_after": (
        "def f(xs):\n    while True:\n        pre()\n"
        "        for x in xs:\n            k()\n        g()\n",
        (("loop", False, (),
          (("loop", False, ("fallthrough",), ()),)),)),
    "for_inner_while_only": (
        "def f(xs):\n    for x in xs:\n        while w():\n"
        "            g()\n    h()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough",), ()),)),)),
    "for_inner_while_break_only": (
        "def f(xs):\n    for x in xs:\n        while w():\n"
        "            if c():\n                break\n"
        "    h()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough", "break"), ()),)),)),
    "for_inner_while_continue_only": (
        "def f(xs):\n    for x in xs:\n        while w():\n"
        "            if c():\n                continue\n"
        "            g()\n    h()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough", "continue"), ()),)),)),
    "for_inner_while_else": (
        "def f(xs):\n    for x in xs:\n        while w():\n"
        "            if c():\n                break\n"
        "        else:\n            k()\n"
        "    h()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "for_inner_while_and_only": (
        "def f(xs):\n    for x in xs:\n        while w() and d():\n"
        "            g()\n    h()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough",), ()),)),)),
    "for_inner_while_or_only": (
        "def f(xs):\n    for x in xs:\n        while w() or d():\n"
        "            g()\n    h()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough",), ()),)),)),
    "for_inner_while_return_only": (
        "def f(xs):\n    for x in xs:\n        while w():\n"
        "            if c():\n                return 1\n"
        "            g()\n    h()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "return"),
          (("loop", False, ("fallthrough", "return"), ()),)),)),
    "while_inner_while_only": (
        "def f():\n    while c():\n        while w():\n"
        "            g()\n    h()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough",), ()),)),)),
    "for_inner_for_break_only": (
        "def f(xs, ys):\n    for x in xs:\n        for y in ys:\n"
        "            if c():\n                break\n"
        "    h()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough", "break"), ()),)),)),
    "outer_continue_after_inner_while": (
        "def f(xs):\n    for x in xs:\n        while w():\n"
        "            g()\n        if c():\n            continue\n"
        "        k()\n    h()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", False, ("fallthrough",), ()),)),)),
    "while_true_continue_after_inner_for": (
        "def f(xs, c):\n    while True:\n        for x in xs:\n"
        "            k()\n        if c:\n            continue\n"
        "        g()\n        if c:\n            break\n"
        "    h()\n    x = 1\n    return x\n",
        (("loop", False, ("break", "continue"),
          (("loop", False, ("fallthrough",), ()),)),)),
    "inner_else_continue_outer": (
        # The else clause reads as no else (documented limit), but
        # its continue is still the outer loop's exit.
        "def f(xs, ys):\n    for x in xs:\n        for y in ys:\n"
        "            if c():\n                break\n"
        "        else:\n            continue\n        k()\n"
        "    h()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", False, ("fallthrough", "break"), ()),)),)),
    # Fix round 11 (PR #538 pre-push re-review): an inner loop's
    # exit/closing/continue flow landing on the outer header or
    # body entry binds the inner loop first. A while-True outer
    # whose body entry is an inner while condition does not fold
    # the inner loop away; an inner continue guard under a
    # while/while-True outer is the inner loop's continue, not a
    # break; an inner loop last in a wrapper, an if arm or after a
    # sequential sibling invents no outer continue or inner break;
    # and an inner else-continue keeps the outer continue under
    # while/while-True outers. The 3.9 shared-header spellings of
    # the while-True shapes (no statement before the inner loop)
    # remain the documented #540 limit, so those shapes carry a
    # statement before the inner loop.
    "while_true_pre_inner_while_break_only": (
        "def f():\n    while True:\n        pre()\n"
        "        while w():\n            if c():\n                break\n",
        (("loop", False, (),
          (("loop", False, ("fallthrough", "break"), ()),)),)),
    "while_true_pre_inner_while_plain_only": (
        "def f():\n    while True:\n        pre()\n"
        "        while w():\n            g()\n",
        (("loop", False, (),
          (("loop", False, ("fallthrough",), ()),)),)),
    "while_true_pre_inner_while_else_break_only": (
        "def f():\n    while True:\n        pre()\n"
        "        while w():\n            if c():\n                break\n"
        "        else:\n            k()\n",
        (("loop", False, (),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "while_inner_while_continue": (
        "def f():\n    while c():\n        while w():\n"
        "            if d():\n                continue\n            g()\n"
        "    h()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough", "continue"), ()),)),)),
    "while_true_pre_inner_while_continue_only": (
        "def f():\n    while True:\n        pre()\n"
        "        while w():\n            if d():\n                continue\n"
        "            g()\n",
        (("loop", False, (),
          (("loop", False, ("fallthrough", "continue"), ()),)),)),
    "for_inner_while_and_continue": (
        "def f(xs):\n    for x in xs:\n        while w() and e():\n"
        "            if d():\n                continue\n            g()\n"
        "    h()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough", "continue"), ()),)),)),
    "for_try_inner_while_last": (
        "def f(xs):\n    for x in xs:\n        try:\n"
        "            while w():\n                g()\n"
        "        except ValueError:\n            h()\n"
        "    h()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough",), ()),)),)),
    "for_try_inner_for_last": (
        "def f(xs, ys):\n    for x in xs:\n        try:\n"
        "            for y in ys:\n                g(y)\n"
        "        except ValueError:\n            h()\n"
        "    h()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough",), ()),)),)),
    "while_true_try_inner_for_last": (
        "def f(ys):\n    while True:\n        try:\n"
        "            for y in ys:\n                g(y)\n"
        "        except ValueError:\n            h()\n",
        (("loop", False, (),
          (("loop", False, ("fallthrough",), ()),)),)),
    "for_with_inner_for_last": (
        "def f(xs, ys):\n    for x in xs:\n        with cm():\n"
        "            for y in ys:\n                g(y)\n"
        "    h()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough",), ()),)),)),
    "for_if_arm_inner_for_last": (
        "def f(xs, ys):\n    for x in xs:\n        if c():\n"
        "            for y in ys:\n                g(y)\n"
        "    h()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough",), ()),)),)),
    "for_sequential_for_while_last": (
        "def f(xs, ys):\n    for x in xs:\n        for y in ys:\n"
        "            g(y)\n        while w():\n            h()\n"
        "    h()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough",), ()),
           ("loop", False, ("fallthrough",), ()))),)),
    "for_inner_for_with_break_last": (
        "def f(xs, ys):\n    for x in xs:\n        for y in ys:\n"
        "            with cm():\n                if c():\n"
        "                    break\n"
        "    h()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough", "break"), ()),)),)),
    "for_finally_inner_while_break_last": (
        "def f(xs):\n    for x in xs:\n        try:\n"
        "            while w():\n                if c():\n"
        "                    break\n        finally:\n"
        "            cleanup()\n    h()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough", "break"), ()),)),)),
    "for_try_else_inner_while_last": (
        "def f(xs):\n    for x in xs:\n        try:\n"
        "            while w():\n                g()\n"
        "        except ValueError:\n            h()\n"
        "        else:\n            k()\n"
        "    h()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough",), ()),)),)),
    "while_true_inner_for_else_continue": (
        "def f(xs):\n    while True:\n        for x in xs:\n"
        "            if c():\n                break\n"
        "        else:\n            continue\n        g()\n"
        "        if c():\n            break\n"
        "    h()\n    x = 1\n    return x\n",
        (("loop", False, ("break", "continue"),
          (("loop", False, ("fallthrough", "break"), ()),)),)),
    "while_inner_for_else_continue": (
        "def f(xs):\n    while c():\n        for x in xs:\n"
        "            if d():\n                break\n"
        "        else:\n            continue\n        g()\n"
        "    h()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", False, ("fallthrough", "break"), ()),)),)),
    "while_true_pre_inner_while_else_continue": (
        "def f():\n    while True:\n        pre()\n"
        "        while w():\n            if c():\n                break\n"
        "        else:\n            continue\n        g()\n"
        "        if c():\n            break\n"
        "    h()\n    x = 1\n    return x\n",
        (("loop", False, ("break", "continue"),
          (("loop", False, ("fallthrough", "break"), ()),)),)),
    # A handler break around an inner loop is the outer loop's
    # break, kept as break, not claimed by the inner loop.
    "for_try_inner_while_except_break": (
        "def f(xs):\n    for x in xs:\n        try:\n"
        "            while w():\n                g()\n"
        "        except ValueError:\n            break\n"
        "        post()\n    h()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "break"),
          (("loop", False, ("fallthrough",), ()),)),)),
    "while_true_try_inner_for_except_break": (
        "def f(ys):\n    while True:\n        try:\n"
        "            for y in ys:\n                g(y)\n"
        "        except ValueError:\n            break\n"
        "        post()\n    h()\n    x = 1\n    return x\n",
        (("loop", False, ("break",),
          (("loop", False, ("fallthrough",), ()),)),)),
    # Fix round 3 (PR #538 re-review): a compound inner condition's
    # continue jumps to its first condition block, not the body
    # entry, under while/while-True outers too; an inner loop last
    # in an if arm under a while-True head merged with its guard
    # invents no outer continue. One signature per shape on every
    # layout; the nested while-True break shapes below are the
    # 3.9 shared-header limit and carry their own test.
    "while_inner_while_and_continue": (
        "def f():\n    while c():\n        while w() and e():\n"
        "            if d():\n                continue\n            g()\n"
        "    h()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough", "continue"), ()),)),)),
    "while_inner_while_or_continue_break": (
        "def f():\n    while c():\n        while w() or e():\n"
        "            if d():\n                continue\n"
        "            if q():\n                break\n            g()\n"
        "    h()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough", "break", "continue"), ()),)),)),
    "while_true_pre_inner_while_and_continue": (
        "def f():\n    while True:\n        pre()\n"
        "        while w() and e():\n"
        "            if d():\n                continue\n            g()\n",
        (("loop", False, (),
          (("loop", False, ("fallthrough", "continue"), ()),)),)),
    "while_inner_while_and_work_continue": (
        "def f():\n    while c():\n        while w() and e():\n"
        "            if d():\n                g()\n                continue\n"
        "            post()\n    h()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough", "continue"), ()),)),)),
    "while_inner_while_and_try_continue": (
        "def f():\n    while c():\n        while w() and e():\n"
        "            try:\n                if d():\n"
        "                    continue\n"
        "            except ValueError:\n                h()\n"
        "            g()\n    h()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough", "continue"), ()),)),)),
    "while_inner_while_and_finally_continue": (
        "def f():\n    while c():\n        while w() and e():\n"
        "            try:\n                if d():\n"
        "                    continue\n            finally:\n"
        "                cleanup()\n            g()\n"
        "    h()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough", "continue"), ()),)),)),
    "while_inner_while_and_with_continue": (
        "def f():\n    while c():\n        while w() and e():\n"
        "            with cm():\n                if d():\n"
        "                    continue\n            g()\n"
        "    h()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough", "continue"), ()),)),)),
    "while_inner_while_and_continue_outer_continue": (
        "def f():\n    while c():\n        while w() and e():\n"
        "            if d():\n                continue\n            g()\n"
        "        if q():\n            continue\n        post()\n"
        "    h()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", False, ("fallthrough", "continue"), ()),)),)),
    "while_true_if_arm_inner_for_last": (
        "def f(ys):\n    while True:\n        if c():\n"
        "            for y in ys:\n                g(y)\n",
        (("loop", False, (),
          (("loop", False, ("fallthrough",), ()),)),)),
    "while_true_pre_if_arm_inner_while_continue_last": (
        "def f():\n    while True:\n        pre()\n"
        "        if c():\n            while w():\n"
        "                if d():\n                    continue\n"
        "                g()\n",
        (("loop", False, (),
          (("loop", False, ("fallthrough", "continue"), ()),)),)),
    "while_true_if_arm_try_inner_for_last": (
        "def f(ys):\n    while True:\n        if c():\n"
        "            try:\n                for y in ys:\n"
        "                    g(y)\n"
        "            except ValueError:\n                h()\n",
        (("loop", False, (),
          (("loop", False, ("fallthrough",), ()),)),)),
    "while_true_if_arm_with_inner_for_last": (
        "def f(ys):\n    while True:\n        if c():\n"
        "            with cm():\n                for y in ys:\n"
        "                    g(y)\n",
        (("loop", False, (),
          (("loop", False, ("fallthrough",), ()),)),)),
    # PR #538 re-review: a child ``else`` cleanup continue, a guard
    # after a child whose arm carries work/cleanup before its
    # continue, and an enclosing handler whose interval the inner
    # cleanup splits. One signature per shape on every layout.
    "inner_else_try_finally_continue": (
        "def f(xs, ys):\n    for x in xs:\n        for y in ys:\n"
        "            if y:\n                break\n        else:\n"
        "            try:\n                continue\n"
        "            finally:\n                clean()\n        post()\n"
        "    return 1\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    # An ``else`` clause closing the iteration with nothing after
    # the inner loop: the cleanup copy of ``try: pass``/``work()``
    # in a ``finally`` jumps back exactly as the copy of
    # ``try: continue`` does, so with no remaining outer work to
    # skip it reads as closing flow, not an outer ``continue``
    # (the genuine clause above keeps its ``continue`` by the
    # ``post()`` it skips).
    "inner_else_try_finally_pass_last": (
        "def f(xs, ys):\n    for x in xs:\n        for y in ys:\n"
        "            if y:\n                break\n        else:\n"
        "            try:\n                pass\n"
        "            finally:\n                clean()\n"
        "    return 1\n",
        (("loop", False, ("fallthrough",),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "inner_else_try_finally_work_last": (
        "def f(xs, ys):\n    for x in xs:\n        for y in ys:\n"
        "            if y:\n                break\n        else:\n"
        "            try:\n                work()\n"
        "            finally:\n                clean()\n"
        "    return 1\n",
        (("loop", False, ("fallthrough",),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "inner_else_guard_try_finally_continue": (
        "def f(xs, ys):\n    for x in xs:\n        for y in ys:\n"
        "            if y:\n                break\n        else:\n"
        "            if q():\n                try:\n"
        "                    continue\n                finally:\n"
        "                    clean()\n        post()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    # A branching ``else`` clause closing the iteration with
    # nothing after the inner loop binds whole, however the
    # branch is spelled: the cleanup copy's jump back is not an
    # outer ``continue`` where no remaining work is skipped, and
    # a guard in the clause after the cleanup is clause code.
    # The genuine clause above keeps its ``continue`` by the
    # ``post()`` it skips; two sequential such clauses and a
    # triple-nested one with work after it keep theirs too, as
    # does a guard ``continue`` after a closing clause.
    "inner_else_guard_try_finally_pass_last": (
        "def f(xs, ys):\n    for x in xs:\n        for y in ys:\n"
        "            if y:\n                break\n        else:\n"
        "            if q():\n                try:\n"
        "                    pass\n                finally:\n"
        "                    clean()\n    return 1\n",
        (("loop", False, ("fallthrough",),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "inner_else_try_finally_branch_last": (
        "def f(xs, ys):\n    for x in xs:\n        for y in ys:\n"
        "            if y:\n                break\n        else:\n"
        "            try:\n                pass\n"
        "            finally:\n                if q():\n"
        "                    clean()\n    return 1\n",
        (("loop", False, ("fallthrough",),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "inner_else_guard_try_finally_else_last": (
        "def f(xs, ys):\n    for x in xs:\n        for y in ys:\n"
        "            if y:\n                break\n        else:\n"
        "            if q():\n                try:\n"
        "                    pass\n                finally:\n"
        "                    clean()\n            else:\n"
        "                h()\n    return 1\n",
        (("loop", False, ("fallthrough",),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "inner_else_try_finally_guard_work_last": (
        "def f(xs, ys):\n    for x in xs:\n        for y in ys:\n"
        "            if y:\n                break\n        else:\n"
        "            try:\n                pass\n"
        "            finally:\n                clean()\n"
        "            if q():\n                post()\n"
        "    return 1\n",
        (("loop", False, ("fallthrough",),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "inner_else_branch_work_last": (
        "def f(xs, ys):\n    for x in xs:\n        for y in ys:\n"
        "            if y:\n                break\n        else:\n"
        "            if q():\n                work()\n"
        "    return 1\n",
        (("loop", False, ("fallthrough",),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "inner_else_branch_with_last": (
        "def f(xs, ys):\n    for x in xs:\n        for y in ys:\n"
        "            if y:\n                break\n        else:\n"
        "            if q():\n                with cm():\n"
        "                    work()\n    return 1\n",
        (("loop", False, ("fallthrough",),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "inner_else_branch_try_except_last": (
        "def f(xs, ys):\n    for x in xs:\n        for y in ys:\n"
        "            if y:\n                break\n        else:\n"
        "            if q():\n                try:\n"
        "                    work()\n"
        "                except ValueError:\n"
        "                    h()\n    return 1\n",
        (("loop", False, ("fallthrough",),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "inner_else_nested_guard_try_finally_last": (
        "def f(xs, ys):\n    for x in xs:\n        for y in ys:\n"
        "            if y:\n                break\n        else:\n"
        "            if q():\n                if r():\n"
        "                    try:\n                        pass\n"
        "                    finally:\n"
        "                        clean()\n    return 1\n",
        (("loop", False, ("fallthrough",),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "inner_else_guard_return_try_finally_last": (
        "def f(xs, ys):\n    for x in xs:\n        for y in ys:\n"
        "            if y:\n                break\n        else:\n"
        "            if q():\n                return 9\n"
        "            try:\n                pass\n"
        "            finally:\n                clean()\n"
        "    return 1\n",
        (("loop", False, ("fallthrough", "return"),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "two_sequential_else_try_finally_continue": (
        "def f(xs, ys):\n    for x in xs:\n        for y in ys:\n"
        "            if y:\n                break\n        else:\n"
        "            try:\n                continue\n"
        "            finally:\n                clean()\n"
        "        for z in ys:\n            if z:\n"
        "                break\n        else:\n"
        "            try:\n                continue\n"
        "            finally:\n                clean()\n"
        "        post()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),
           ("loop", True, ("fallthrough", "break"), ()))),)),
    "triple_nested_else_try_finally_continue": (
        "def f(xs, ys, zs):\n    for x in xs:\n"
        "        for y in ys:\n            for z in zs:\n"
        "                if z:\n                    break\n"
        "            else:\n                try:\n"
        "                    continue\n"
        "                finally:\n"
        "                    clean()\n            post()\n"
        "    return 1\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough", "continue"),
            (("loop", True, ("fallthrough", "break"), ()),)),)),)),
    "inner_else_try_finally_pass_guard_continue": (
        "def f(xs, ys):\n    for x in xs:\n        for y in ys:\n"
        "            if y:\n                break\n        else:\n"
        "            try:\n                pass\n"
        "            finally:\n                clean()\n"
        "        if q():\n            continue\n"
        "        post()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "child_then_guard_work_continue": (
        "def f(xs, ys):\n    for x in xs:\n        for y in ys:\n"
        "            g(y)\n        if q():\n            work()\n"
        "            continue\n        post()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", False, ("fallthrough",), ()),)),)),
    "child_then_guard_try_finally_continue": (
        "def f(xs, ys):\n    for x in xs:\n        for y in ys:\n"
        "            g(y)\n        if q():\n            try:\n"
        "                continue\n            finally:\n"
        "                clean()\n        post()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", False, ("fallthrough",), ()),)),)),
    "while_inner_else_try_finally_continue": (
        "def f(xs):\n    for x in xs:\n        while c():\n"
        "            if q():\n                break\n            g()\n"
        "        else:\n            try:\n                continue\n"
        "            finally:\n                clean()\n        post()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "while_outer_inner_else_try_finally_continue": (
        "def f():\n    while c():\n        for y in ys:\n"
        "            if y:\n                break\n        else:\n"
        "            try:\n                continue\n"
        "            finally:\n                clean()\n        post()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    # A bare guard spelled on one line after a child: its stub
    # jumps on the guard's line, with no later-line evidence, but
    # sits before the remaining work the other branch reaches.
    "child_then_bare_guard_continue": (
        "def f(xs, ys):\n    for x in xs:\n        for y in ys:\n"
        "            g(y)\n        if q(): continue\n        post()\n"
        "    return 1\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", False, ("fallthrough",), ()),)),)),
    "pre_child_bare_guard_continue": (
        "def f(xs, ys):\n    for x in xs:\n        pre()\n"
        "        for y in ys:\n            g(y)\n"
        "        if q(): continue\n        post()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", False, ("fallthrough",), ()),)),)),
    "while_child_bare_guard_continue": (
        "def f(xs):\n    for x in xs:\n        while c():\n"
        "            g()\n        if q(): continue\n        post()\n"
        "    return 1\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", False, ("fallthrough",), ()),)),)),
    "inner_else_work_bare_guard_continue": (
        "def f(xs, ys):\n    for x in xs:\n        for y in ys:\n"
        "            g(y)\n        else:\n            h()\n"
        "        if q(): continue\n        post()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", False, ("fallthrough",), ()),)),)),
    "child_break_bare_guard_continue": (
        "def f(xs, ys):\n    for x in xs:\n        for y in ys:\n"
        "            if y:\n                break\n            g(y)\n"
        "        if q(): continue\n        post()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", False, ("fallthrough", "break"), ()),)),)),
    # Work before an inner ``else`` cleanup continue spelled on
    # the ``try`` line: one marker line, so the clause is named
    # by the break reaching the work its jump back skips.
    "inner_else_work_try_finally_continue": (
        "def f(xs, ys):\n    for x in xs:\n        for y in ys:\n"
        "            if y: break\n        else:\n            work()\n"
        "            try: continue\n            finally: clean()\n"
        "        post()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "child_wrapper_then_guard_work_continue": (
        "def f(xs, ys):\n    for x in xs:\n        with cm():\n"
        "            for y in ys:\n                g(y)\n"
        "        if q():\n            work()\n            continue\n"
        "        post()\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", False, ("fallthrough",), ()),)),)),
    "enclosing_handler_inner_while_with_continue": (
        "def f(xs):\n    for x in xs:\n        try:\n"
        "            while c():\n                if d():\n"
        "                    with cm():\n                        continue\n"
        "                g()\n        except ValueError:\n"
        "            break\n        post()\n    k()\n    x = 1\n"
        "    return x\n",
        (("loop", False, ("fallthrough", "break"),
          (("loop", False, ("fallthrough", "continue"), ()),)),)),
    "enclosing_handler_inner_for_with_continue": (
        "def f(xs, ys):\n    for x in xs:\n        try:\n"
        "            for y in ys:\n                if d():\n"
        "                    with cm():\n                        continue\n"
        "                g(y)\n        except ValueError:\n"
        "            break\n        post()\n    k()\n    x = 1\n"
        "    return x\n",
        (("loop", False, ("fallthrough", "break"),
          (("loop", False, ("fallthrough", "continue"), ()),)),)),
    "enclosing_handler_inner_finally_continue": (
        "def f(xs):\n    for x in xs:\n        try:\n"
        "            while c():\n                if d():\n"
        "                    try:\n                        continue\n"
        "                    finally:\n                        clean()\n"
        "                g()\n        except ValueError:\n"
        "            break\n        post()\n    k()\n    x = 1\n"
        "    return x\n",
        (("loop", False, ("fallthrough", "break"),
          (("loop", False, ("fallthrough", "continue"), ()),)),)),
    "enclosing_handler_inner_try_continue": (
        "def f(xs):\n    for x in xs:\n        try:\n"
        "            while c():\n                if d():\n"
        "                    try:\n                        continue\n"
        "                    except TypeError:\n"
        "                        h()\n                g()\n"
        "        except ValueError:\n            break\n"
        "        post()\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "break"),
          (("loop", False, ("fallthrough", "continue"), ()),)),)),
    "enclosing_handler_return_inner_with_continue": (
        "def f(xs):\n    for x in xs:\n        try:\n"
        "            while c():\n                if d():\n"
        "                    with cm():\n                        continue\n"
        "                g()\n        except ValueError:\n"
        "            return 9\n        post()\n    k()\n    x = 1\n"
        "    return x\n",
        (("loop", False, ("fallthrough", "return"),
          (("loop", False, ("fallthrough", "continue"), ()),)),)),
    # Fix round 3 (PR #538 re-review): an inner ``else`` clause
    # continuing the outer loop from inside a ``with``/``finally``/
    # ``except`` wrapper, with remaining outer work after (or
    # inside) the wrapper that the ``continue`` skips and the
    # inner ``break`` reaches through the wrapper cleanup. The
    # clause binds nothing: binding its landing re-bound it
    # through the cleanup copy merged into a work block, losing
    # the outer ``continue``. A branching clause in the same
    # wrapper falls through the cleanup to that work and stays
    # closing flow, inventing no ``continue``.
    "wrapper_with_else_continue": (
        "def f(xs, ys):\n    for x in xs:\n        with cm():\n"
        "            for y in ys:\n                if y:\n"
        "                    break\n            else:\n"
        "                continue\n        h()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "wrapper_with_else_work_continue": (
        "def f(xs, ys):\n    for x in xs:\n        with cm():\n"
        "            for y in ys:\n                if y:\n"
        "                    break\n            else:\n"
        "                work()\n                continue\n"
        "        h()\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "wrapper_with_else_guard_continue": (
        "def f(xs, ys):\n    for x in xs:\n        with cm():\n"
        "            for y in ys:\n                if y:\n"
        "                    break\n            else:\n"
        "                if q():\n                    continue\n"
        "        h()\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "wrapper_with_else_work_continue_inside": (
        "def f(xs, ys):\n    for x in xs:\n        with cm():\n"
        "            for y in ys:\n                if y:\n"
        "                    break\n            else:\n"
        "                work()\n                continue\n"
        "            h()\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "wrapper_finally_else_continue": (
        "def f(xs, ys):\n    for x in xs:\n        try:\n"
        "            for y in ys:\n                if y:\n"
        "                    break\n            else:\n"
        "                continue\n        finally:\n"
        "            clean()\n        h()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "wrapper_finally_else_work_continue": (
        "def f(xs, ys):\n    for x in xs:\n        try:\n"
        "            for y in ys:\n                if y:\n"
        "                    break\n            else:\n"
        "                work()\n                continue\n"
        "        finally:\n            clean()\n        h()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "wrapper_finally_else_guard_continue_inside": (
        "def f(xs, ys):\n    for x in xs:\n        try:\n"
        "            for y in ys:\n                if y:\n"
        "                    break\n            else:\n"
        "                if q():\n                    continue\n"
        "            h()\n        finally:\n"
        "            clean()\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "wrapper_except_else_work_continue": (
        "def f(xs, ys):\n    for x in xs:\n        try:\n"
        "            for y in ys:\n                if y:\n"
        "                    break\n            else:\n"
        "                work()\n                continue\n"
        "        except ValueError:\n            e()\n"
        "        h()\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "wrapper_except_else_work_continue_inside": (
        "def f(xs, ys):\n    for x in xs:\n        try:\n"
        "            for y in ys:\n                if y:\n"
        "                    break\n            else:\n"
        "                work()\n                continue\n"
        "            h()\n        except ValueError:\n"
        "            e()\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "wrapper_except_else_guard_continue": (
        "def f(xs, ys):\n    for x in xs:\n        try:\n"
        "            for y in ys:\n                if y:\n"
        "                    break\n            else:\n"
        "                if q():\n                    continue\n"
        "        except ValueError:\n            e()\n"
        "        h()\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "wrapper_with_else_branch_closing": (
        "def f(xs, ys):\n    for x in xs:\n        with cm():\n"
        "            for y in ys:\n                if y:\n"
        "                    break\n            else:\n"
        "                if q():\n                    work()\n"
        "        h()\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "wrapper_finally_else_branch_closing": (
        "def f(xs, ys):\n    for x in xs:\n        try:\n"
        "            for y in ys:\n                if y:\n"
        "                    break\n            else:\n"
        "                if q():\n                    work()\n"
        "        finally:\n            clean()\n        h()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "wrapper_except_else_branch_closing_inside": (
        "def f(xs, ys):\n    for x in xs:\n        try:\n"
        "            for y in ys:\n                if y:\n"
        "                    break\n            else:\n"
        "                if q():\n                    work()\n"
        "            h()\n        except ValueError:\n"
        "            e()\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "nested_wrapper_else_work_continue": (
        "def f(xs, ys):\n    for x in xs:\n        with cm():\n"
        "            try:\n                for y in ys:\n"
        "                    if y:\n                        break\n"
        "                else:\n                    work()\n"
        "                    continue\n            finally:\n"
        "                clean()\n        h()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "while_inner_wrapper_else_work_continue": (
        "def f(xs, ys):\n    for x in xs:\n        with cm():\n"
        "            while w():\n                if q():\n"
        "                    break\n                g()\n"
        "            else:\n                work()\n"
        "                continue\n        h()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    # The remaining work merges into the duplicated condition
    # block under a while outer; that block is the witness, not
    # the pure condition.
    "while_outer_except_else_work_continue": (
        "def f(xs, ys):\n    while c():\n        try:\n"
        "            for y in ys:\n                if y:\n"
        "                    break\n            else:\n"
        "                work()\n                continue\n"
        "        except ValueError:\n            e()\n"
        "        h()\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "sequential_wrapper_else_continue": (
        "def f(xs, ys):\n    for x in xs:\n        with cm():\n"
        "            for y in ys:\n                if y:\n"
        "                    break\n            else:\n"
        "                work()\n                continue\n"
        "        with cm():\n            for y in ys:\n"
        "                if y:\n                    break\n"
        "            else:\n                continue\n"
        "        h()\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),
           ("loop", True, ("fallthrough", "break"), ()))),)),
    "wrapper_else_try_finally_continue": (
        "def f(xs, ys):\n    for x in xs:\n        with cm():\n"
        "            for y in ys:\n                if y:\n"
        "                    break\n            else:\n"
        "                try:\n                    continue\n"
        "                finally:\n                    clean()\n"
        "        h()\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "wrapper_else_try_finally_pass_closing": (
        "def f(xs, ys):\n    for x in xs:\n        with cm():\n"
        "            for y in ys:\n                if y:\n"
        "                    break\n            else:\n"
        "                try:\n                    pass\n"
        "                finally:\n                    clean()\n"
        "        h()\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "handler_break_wrapper_else_work_continue": (
        "def f(xs, ys):\n    for x in xs:\n        try:\n"
        "            for y in ys:\n                if y:\n"
        "                    break\n            else:\n"
        "                work()\n                continue\n"
        "            h()\n        except ValueError:\n"
        "            break\n        post()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "break", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    # Fix round 4 (PR #538 re-review): a nested loop in the
    # ``else`` clause before its ``continue``, and an ``else``
    # ``continue`` on a child with no ``break`` (the work after
    # it is dead and may be optimised away, so no break flow
    # witnesses the jump; the explicit jump line does). The
    # bare no-break spelling reads the same only on 3.12+,
    # where the jump is marked; see the layout test below.
    "nested_loop_in_else_continue": (
        "def f(xs, ys, zs):\n    for x in xs:\n"
        "        for y in ys:\n            if y:\n"
        "                break\n        else:\n"
        "            for z in zs:\n                g(z)\n"
        "            continue\n        h()\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),
           ("loop", False, ("fallthrough",), ()))),)),
    "no_break_else_work_continue": (
        "def f(xs, ys):\n    for x in xs:\n"
        "        for y in ys:\n            g(y)\n"
        "        else:\n            work()\n"
        "            continue\n        h()\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", False, ("fallthrough",), ()),)),)),
    # Fix round 12 (PR #538 re-review): a nested loop in the
    # ``else`` clause carrying its own ``break`` before the
    # clause ``continue`` (the ``END_FOR`` cleanup splits the
    # continue stub from any guard on 3.12+, so the exit chain
    # re-bound it through the nested ``break`` landing), and a
    # guard ``continue`` in an ``except`` wrapper's clause with
    # work after it and a tail ``continue`` merged with the
    # inner ``break`` landing (the guard arm's stub sits before
    # the work it skips, where a branching clause closing the
    # iteration branches to its merge stub after the work, or
    # its work jumps straight back with nothing past it). The
    # same guard clause unwrapped, compound and ``or`` guards,
    # and a nested loop whose own ``else`` holds work before
    # the clause ``continue`` keep theirs; the inverted
    # branching clause invents none.
    "nested_loop_break_in_else_continue": (
        "def f(xs, ys, zs):\n    for x in xs:\n"
        "        for y in ys:\n            if y: break\n"
        "        else:\n            for z in zs:\n"
        "                if z: break\n            continue\n"
        "        h(); work2()\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),
           ("loop", False, ("fallthrough", "break"), ()))),)),
    "nested_loop_break_else_in_else_continue": (
        "def f(xs, ys, zs):\n    for x in xs:\n"
        "        for y in ys:\n            if y: break\n"
        "        else:\n            for z in zs:\n"
        "                if z: break\n            else:\n"
        "                g()\n            continue\n"
        "        h(); work2()\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),
           ("loop", True, ("fallthrough", "break"), ()))),)),
    "nested_loop_break_in_else_continue_sequential": (
        "def f(xs, ys, zs, ws):\n    for x in xs:\n"
        "        for y in ys:\n            if y: break\n"
        "        else:\n            for z in zs:\n"
        "                if z: break\n            continue\n"
        "        for w in ws:\n            if w: break\n"
        "        h(); work2()\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),
           ("loop", False, ("fallthrough", "break"), ()),
           ("loop", False, ("fallthrough", "break"), ()))),)),
    "wrapper_except_nested_loop_break_in_else_continue": (
        "def f(xs, ys, zs):\n    for x in xs:\n        try:\n"
        "            for y in ys:\n                if y: break\n"
        "            else:\n                for z in zs:\n"
        "                    if z: break\n"
        "                continue\n"
        "        except ValueError:\n            clean()\n"
        "        h(); work2()\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),
           ("loop", False, ("fallthrough", "break"), ()))),)),
    "wrapper_except_else_guard_work_continue_tail": (
        "def f(xs, ys):\n    for x in xs:\n        try:\n"
        "            for y in ys:\n                if y: break\n"
        "            else:\n                if q(): continue\n"
        "                work()\n        except ValueError:\n"
        "            clean()\n        continue\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "wrapper_except_else_guard_work_continue": (
        "def f(xs, ys):\n    for x in xs:\n        try:\n"
        "            for y in ys:\n                if y: break\n"
        "            else:\n                if q(): continue\n"
        "                work()\n        except ValueError:\n"
        "            clean()\n        h()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "wrapper_except_else_compound_guard_work_continue_tail": (
        "def f(xs, ys):\n    for x in xs:\n        try:\n"
        "            for y in ys:\n                if y: break\n"
        "            else:\n"
        "                if q() and r(): continue\n"
        "                work()\n        except ValueError:\n"
        "            clean()\n        continue\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "wrapper_except_else_or_guard_work_continue_tail": (
        "def f(xs, ys):\n    for x in xs:\n        try:\n"
        "            for y in ys:\n                if y: break\n"
        "            else:\n"
        "                if q() or r(): continue\n"
        "                work()\n        except ValueError:\n"
        "            clean()\n        continue\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    "else_guard_work_continue_remaining": (
        "def f(xs, ys):\n    for x in xs:\n"
        "        for y in ys:\n            if y: break\n"
        "        else:\n            if q(): continue\n"
        "            work()\n        h()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    # A bare continue after the wrapper, last in the body: its
    # stub jumps on the continue line from the child's break
    # landing, where the else clause's inverted branch merges
    # into it and closing flow jumps on a loop line.
    "wrapper_except_else_inverted_branch_closing_tail": (
        "def f(xs, ys):\n    for x in xs:\n        try:\n"
        "            for y in ys:\n                if y: break\n"
        "            else:\n                if not q(): work()\n"
        "        except ValueError:\n            clean()\n"
        "        continue\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", True, ("fallthrough", "break"), ()),)),)),
    # A ternary condition's arms reach the body through join
    # blocks, so the body entry is no branch target; on rotated
    # layouts the duplicated arms thread to tail copies/stubs.
    "ternary_while_condition": (
        "def f():\n    while (g() if q() else h()):\n"
        "        work()\n    tail()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    # A wrapper around a ternary/compound condition splits its
    # protected interval into fragments around the condition
    # arms on some layouts; a fragment sharing the header
    # interval's handler and depth is the same wrapper, not a
    # wrapper inside the body crossing the condition DAG, so
    # the fallthrough survives and no break/return is invented.
    "try_ternary_while_handler_tail": (
        "def f(x):\n    try:\n        while (a() if x else b()):\n"
        "            g()\n    except ValueError:\n        h()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",), ()),)),
    "try_ternary_while_handler_bare": (
        "def f(x):\n    try:\n        while (a() if x else b()):\n"
        "            g()\n    except ValueError:\n        h()\n"
        "    return 2\n",
        (("loop", False, ("fallthrough",), ()),)),
    "with_ternary_while_bare_tail": (
        "def f(x):\n    with m():\n        while (a() if x else b()):\n"
        "            g()\n    return 2\n",
        (("loop", False, ("fallthrough",), ()),)),
    "try_and_while_handler_bare": (
        "def f(x, y):\n    try:\n        while x and y:\n"
        "            g()\n    except ValueError:\n        h()\n"
        "    return 2\n",
        (("loop", False, ("fallthrough",), ()),)),
    "try_or_while_handler_bare": (
        "def f(x, y):\n    try:\n        while x or y:\n"
        "            g()\n    except ValueError:\n        h()\n"
        "    return 2\n",
        (("loop", False, ("fallthrough",), ()),)),
    "with_and_while_work_tail": (
        "def f(x, y):\n    with m():\n        while x and y:\n"
        "            g()\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",), ()),)),
    # A finally wrapper around an inner loop that never exits
    # normally leaves no reachable outer back-edge; the
    # FOR_ITER header and the interval separating it from the
    # inner header still name the outer loop. A bare continue
    # after a child loop, bare or last in a try/with/finally
    # wrapper, jumps on its own later line from the child's
    # exit landing (or leaves its dead stub there on the SETUP
    # layout), where that landing closing the iteration jumps
    # on a loop/cleanup line.
    "for_finally_inner_while_true_no_break": (
        "def f(xs):\n    for i in xs:\n        try:\n"
        "            while True:\n                g()\n"
        "        finally:\n            cleanup()\n        k()\n"
        "    return 2\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, (), ()),)),)),
    "for_try_inner_while_true_bare_continue": (
        "def f(xs, a):\n    for i in xs:\n        try:\n"
        "            while True:\n                if a:\n"
        "                    break\n                g()\n"
        "        except ValueError:\n            h()\n"
        "        continue\n        k()\n    return 2\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", False, ("break",), ()),)),)),
    "for_with_inner_while_true_bare_continue": (
        "def f(xs, a):\n    for i in xs:\n        with m():\n"
        "            while True:\n                if a:\n"
        "                    break\n                g()\n"
        "        continue\n        k()\n    return 2\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", False, ("break",), ()),)),)),
    "for_finally_inner_while_true_bare_continue": (
        "def f(xs, a):\n    for i in xs:\n        try:\n"
        "            while True:\n                if a:\n"
        "                    break\n                g()\n"
        "        finally:\n            cleanup()\n"
        "        continue\n        k()\n    return 2\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", False, ("break",), ()),)),)),
    "for_inner_while_true_bare_continue": (
        "def f(xs, a):\n    for i in xs:\n        while True:\n"
        "            if a:\n                break\n            g()\n"
        "        continue\n        k()\n    return 2\n",
        (("loop", False, ("fallthrough", "continue"),
          (("loop", False, ("break",), ()),)),)),
    "ternary_while_continue": (
        "def f():\n    while (g() if q() else h()):\n        if r():\n"
        "            continue\n        work()\n    tail()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "ternary_while_nested": (
        "def f():\n    while (g() if q() else (h() if r() else k())):\n"
        "        work()\n    tail()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "ternary_while_const_true": (
        "def f():\n    while (g() if q() else True):\n"
        "        work()\n    tail()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "ternary_while_const_false": (
        "def f():\n    while (g() if q() else False):\n"
        "        work()\n    tail()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "ternary_while_or": (
        "def f():\n    while (g() if q() else h()) or d():\n"
        "        work()\n    tail()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "ternary_while_and_arm": (
        "def f():\n    while ((g() and d()) if q() else h()):\n"
        "        work()\n    tail()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "ternary_while_inner_for": (
        "def f(xs):\n    while (g() if q() else h()):\n        for x in xs:\n"
        "            p(x)\n        work()\n    tail()\n    return 1\n",
        (("loop", False, ("fallthrough",), (("loop", False, ("fallthrough",), ()),)),)),
    "ternary_while_in_for": (
        "def f(xs):\n    for x in xs:\n        while (g() if q() else h()):\n"
        "            work()\n        k()\n    return 1\n",
        (("loop", False, ("fallthrough",), (("loop", False, ("fallthrough",), ()),)),)),
    "ternary_if_continue_guard": (
        "def f(xs):\n    for x in xs:\n        if (g() if q() else h()):\n"
        "            continue\n        work()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "ternary_if_in_while": (
        "def f():\n    while a():\n        if (g() if q() else h()):\n"
        "            work()\n    tail()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "chained_compare_else_continue": (
        "def f(xs):\n    for x in xs:\n        if 1 < x < 3:\n            g()\n"
        "        else:\n            continue\n        h()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "ternary_if_else_continue": (
        "def f(xs):\n    for x in xs:\n"
        "        if (g() if q() else h()):\n            work()\n"
        "        else:\n            continue\n        h()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "ternary_if_const_true_continue": (
        "def f(xs):\n    for x in xs:\n"
        "        if (g() if q() else True):\n            continue\n"
        "        work()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "ternary_or_if_continue": (
        "def f(xs):\n    for x in xs:\n"
        "        if (g() if q() else h()) or d():\n            continue\n"
        "        work()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    # A branch arm merely falling through inside a try/except
    # wrapper jumps back from the wrapper's interval end beside
    # the sibling arm's closing jump (no work after), or flows
    # into the closing merge carrying the work after the
    # wrapper; neither is a continue, however the guard is
    # spelled. A genuine arm continue in the same wrapper is
    # the explicit stub on the continue line, first or second
    # arm, with no work after the wrapper. A ``pass`` arm with
    # no work after it is that same stub on the pass line on
    # 3.13+ and reads as the continue; the two spellings are
    # indistinguishable there.
    "chained_compare_except_fallthrough": (
        "def f(xs):\n    for x in xs:\n        try:\n"
        "            if 0 < x < 10:\n                work()\n"
        "            else:\n                other()\n"
        "        except ValueError:\n            e()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "if_pass_except_fallthrough_work_after": (
        "def f(xs):\n    for x in xs:\n        try:\n"
        "            if x:\n                pass\n"
        "            else:\n                other()\n"
        "        except ValueError:\n            e()\n        h()\n"
        "    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "if_continue_except_else_work": (
        "def f(xs):\n    for x in xs:\n        try:\n"
        "            if x:\n                continue\n"
        "            else:\n                other()\n"
        "        except ValueError:\n            e()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "if_work_except_else_continue": (
        "def f(xs):\n    for x in xs:\n        try:\n"
        "            if x:\n                work()\n"
        "            else:\n                continue\n"
        "        except ValueError:\n            e()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    # Fix round (PR #538 review): enclosing handler at a
    # shape-less header, guarded nonterminating child, call-valued
    # else terminal arms, tail-less rotated while, chained
    # comparisons, wrapper condition absorption and nested
    # terminal arms. One signature per shape on every layout.
    "enclosing_try_while_true_handler_for": (
        "def f(xs):\n    try:\n        while True:\n            g()\n"
        "    except ValueError:\n        for x in xs:\n            h(x)\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, (), ()),
         ("loop", False, ("fallthrough",), ()))),
    "guarded_infinite_inner": (
        "def f(xs):\n    for x in xs:\n        if q():\n"
        "            while True:\n                g()\n        h()\n"
        "    k()\n    y = 1\n    return y\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, (), ()),)),)),
    "else_return_call": (
        "def f(xs):\n    for x in xs:\n        if x:\n            g()\n"
        "        else:\n            return h()\n    return 2\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "else_return_ternary": (
        "def f(xs):\n    for x in xs:\n        if x:\n            g()\n"
        "        else:\n            return 1 if y else 2\n    return 2\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "else_raise_call": (
        "def f(xs):\n    for x in xs:\n        if x:\n            g()\n"
        "        else:\n            raise E(h())\n    return 2\n",
        (("loop", False, ("fallthrough", "raise"), ()),)),
    "tail_less_while_continue": (
        "def f(x):\n    while x:\n        if d():\n            continue\n"
        "        g()\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "tail_less_while": (
        "def f(x):\n    while x:\n        g()\n",
        (("loop", False, ("fallthrough",), ()),)),
    "chained_compare_while": (
        "def f(x):\n    while 0 < x < 5:\n        x = g(x)\n    z()\n",
        (("loop", False, ("fallthrough",), ()),)),
    "chained_compare_while_continue": (
        "def f(x):\n    while 0 < x < 5:\n        if d():\n"
        "            continue\n        x = g(x)\n    z()\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "chained_compare_while_and": (
        "def f(x):\n    while 0 < x < 5 and d():\n        x = g(x)\n"
        "    z()\n",
        (("loop", False, ("fallthrough",), ()),)),
    "chained_compare_while_or": (
        "def f(x):\n    while 0 < x < 5 or d():\n        x = g(x)\n"
        "    z()\n",
        (("loop", False, ("fallthrough",), ()),)),
    "with_if_in_for": (
        "def f(xs):\n    for x in xs:\n        with cm():\n"
        "            if x:\n                g()\n        work()\n"
        "    tail()\n",
        (("loop", False, ("fallthrough",), ()),)),
    "with_if_else_in_for": (
        "def f(xs):\n    for x in xs:\n        with cm():\n"
        "            if c():\n                g()\n            else:\n"
        "                h()\n    tail()\n",
        (("loop", False, ("fallthrough",), ()),)),
    "nested_for_return": (
        "def f(a, b, c):\n    for i in a:\n        for j in b:\n"
        "            if c:\n                return 1\n",
        (("loop", False, ("fallthrough", "return"),
          (("loop", False, ("fallthrough", "return"), ()),)),)),
    "nested_for_raise": (
        "def f(a, b, c):\n    for i in a:\n        for j in b:\n"
        "            if c:\n                raise E\n",
        (("loop", False, ("fallthrough", "raise"),
          (("loop", False, ("fallthrough", "raise"), ()),)),)),
    "nested_inner_while_return": (
        "def f(a, c):\n    for i in a:\n        while c:\n"
        "            if c:\n                return 1\n",
        (("loop", False, ("fallthrough", "return"),
          (("loop", False, ("fallthrough", "return"), ()),)),)),
    # Fix round 2 (PR #538 pre-push review): negated chained
    # comparisons, tail-less compound/chained/ternary
    # conditions, wrapper ternary joins absorbed as condition,
    # and an enclosing wrapper at a shape-less inner header
    # nested in an outer loop. One signature per shape on
    # every layout.
    "not_chained_compare_while": (
        "def f(x):\n    while not (0 < x < 5):\n"
        "        x = g(x)\n    k()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "not_chained_compare_while_continue": (
        "def f(x):\n    while not (0 < x < 5):\n"
        "        if x == 9:\n            continue\n"
        "        x = g(x)\n    k()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "not_chained_compare_long_while": (
        "def f(x):\n    while not (0 < x < 5 < 10):\n"
        "        x = g(x)\n    k()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "not_chained_compare_and_while": (
        "def f(x):\n    while not (0 < x < 5) and d():\n"
        "        x = g(x)\n    k()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "tail_less_chained_compare_while": (
        "def f(x):\n    while 0 < x < 5:\n        x = g(x)\n",
        (("loop", False, ("fallthrough",), ()),)),
    "tail_less_chained_compare_while_continue": (
        "def f(x):\n    while 0 < x < 5:\n"
        "        if x == 9:\n            continue\n"
        "        x = g(x)\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "tail_less_and_while": (
        "def f(x, y):\n    while x and y:\n        g()\n",
        (("loop", False, ("fallthrough",), ()),)),
    "tail_less_and_while_continue": (
        "def f(x, y):\n    while x and y:\n"
        "        if x:\n            continue\n        g()\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "tail_less_or_while": (
        "def f(x, y):\n    while x or y:\n        g()\n",
        (("loop", False, ("fallthrough",), ()),)),
    "tail_less_ternary_while": (
        "def f(x):\n    while (a() if x else b()):\n        g()\n",
        (("loop", False, ("fallthrough",), ()),)),
    "tail_less_ternary_while_continue": (
        "def f(x):\n    while (a() if x else b()):\n"
        "        if x:\n            continue\n        g()\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "tail_less_chained_and_while": (
        "def f(x):\n    while 0 < x < 5 and d():\n"
        "        x = g(x)\n",
        (("loop", False, ("fallthrough",), ()),)),
    "tail_less_chained_or_while": (
        "def f(x):\n    while 0 < x < 5 or d():\n"
        "        x = g(x)\n",
        (("loop", False, ("fallthrough",), ()),)),
    # Fix round 4 (PR #538 re-review): a multiline while
    # condition. Its blocks branch on each operand's line, in
    # the initial chain and the duplicated copy alike, so
    # condition identity is that line set/span, not branch-line
    # equality with the first block: equality invented a break
    # (3.14/3.15 work-only, return guard on 3.12-3.15) and a
    # phantom child (continue guard, 3.12/3.13). A guard after
    # the span branches on a later line; a one-line guard, body
    # work on the closing line, and chained/ternary conditions
    # spelled over several lines are the same identity.
    "multiline_and_while_work_tail": (
        "def f(x, y):\n    while (x\n            and y):\n"
        "        g()\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",), ()),)),
    "multiline_or_while_work_tail": (
        "def f(x, y):\n    while (x\n            or y):\n"
        "        g()\n    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",), ()),)),
    "multiline_and_while_work_bare_tail": (
        "def f(x, y):\n    while (x\n            and y):\n"
        "        g()\n    return 2\n",
        (("loop", False, ("fallthrough",), ()),)),
    "multiline_or_while_work_bare_tail": (
        "def f(x, y):\n    while (x\n            or y):\n"
        "        g()\n    return 2\n",
        (("loop", False, ("fallthrough",), ()),)),
    "multiline_and_while_tail_less": (
        "def f(x, y):\n    while (x\n            and y):\n"
        "        g()\n",
        (("loop", False, ("fallthrough",), ()),)),
    "multiline_or_while_tail_less": (
        "def f(x, y):\n    while (x\n            or y):\n"
        "        g()\n",
        (("loop", False, ("fallthrough",), ()),)),
    "multiline_and_while_return_guard": (
        "def f(x, y, c):\n    while (x\n            and y):\n"
        "        if c:\n            return 1\n        g()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "multiline_or_while_return_guard": (
        "def f(x, y, c):\n    while (x\n            or y):\n"
        "        if c:\n            return 1\n        g()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "multiline_and_while_break_guard": (
        "def f(x, y, c):\n    while (x\n            and y):\n"
        "        if c:\n            break\n        g()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "break"), ()),)),
    "multiline_or_while_break_guard": (
        "def f(x, y, c):\n    while (x\n            or y):\n"
        "        if c:\n            break\n        g()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "break"), ()),)),
    "multiline_and_while_continue_guard": (
        "def f(x, y, c):\n    while (x\n            and y):\n"
        "        if c:\n            continue\n        g()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "multiline_or_while_continue_guard": (
        "def f(x, y, c):\n    while (x\n            or y):\n"
        "        if c:\n            continue\n        g()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "multiline_and_while_return_guard_tail_less": (
        "def f(x, y, c):\n    while (x\n            and y):\n"
        "        if c:\n            return 1\n        g()\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "multiline_or_while_continue_guard_tail_less": (
        "def f(x, y, c):\n    while (x\n            or y):\n"
        "        if c:\n            continue\n        g()\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "multiline_and_while_oneline_return_guard": (
        "def f(x, y, c):\n    while (x\n            and y):\n"
        "        if c: return 1\n        g()\n    return 2\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "multiline_and_while_body_on_closing_line": (
        "def f(x, y):\n    while (x and\n            y): g()\n"
        "    return 2\n",
        (("loop", False, ("fallthrough",), ()),)),
    "multiline_chained_while_continue": (
        "def f(x):\n    while (0 < x\n            < 5):\n"
        "        if x == 9:\n            continue\n"
        "        x = g(x)\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "multiline_chained_and_while_tail_less": (
        "def f(x):\n    while (0 < x\n            < 5 and d()):\n"
        "        x = g(x)\n",
        (("loop", False, ("fallthrough",), ()),)),
    "multiline_ternary_while_work": (
        "def f(x, y):\n    while (a()\n            if x else b()):\n"
        "        g()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "multiline_ternary_while_continue": (
        "def f(x, y, c):\n    while (a()\n            if x else b()):\n"
        "        if c:\n            continue\n        g()\n"
        "    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    # Fix round 5 (PR #538 re-review): the multiline line set
    # was still incomplete where a duplicated block branches
    # on a line only the initial chain names -- three or more
    # operands on their own lines, a ternary's boolop arms and
    # a mixed ``or``/``and`` tail-less (invented return,
    # fallthrough lost to a phantom child under a continue
    # guard, return-only), and branching body work on the
    # closing line, absorbed with the first duplicated block
    # so the last duplicated block read as a break guard
    # (3.12/3.13; single-line spellings were correct). The
    # closing-line suite is the whole body, so it has no
    # continue-guard spelling.
    "multiline_and3_while_tail_less": (
        "def f(x, y, z):\n    while (x\n            and y\n"
        "            and z):\n        g()\n",
        (("loop", False, ("fallthrough",), ()),)),
    "multiline_and3_while_continue_tail_less": (
        "def f(x, y, z, c):\n    while (x\n            and y\n"
        "            and z):\n        if c:\n            continue\n"
        "        g()\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "multiline_ternary_boolop_arms_while_tail_less": (
        "def f(x):\n    while (a() and b()\n"
        "            if x else c() or d()):\n        g()\n",
        (("loop", False, ("fallthrough",), ()),)),
    "multiline_ternary_boolop_arms_while_continue_tail_less": (
        "def f(x, c):\n    while (a() and b()\n"
        "            if x else c() or d()):\n        if c:\n"
        "            continue\n        g()\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "multiline_or_and_while_tail_less": (
        "def f(x, y, z):\n    while (x\n            or y and z):\n"
        "        g()\n",
        (("loop", False, ("fallthrough",), ()),)),
    "multiline_or_and_while_continue_tail_less": (
        "def f(x, y, z, c):\n    while (x\n            or y and z):\n"
        "        if c:\n            continue\n        g()\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "multiline_ternary_or_test_while_tail_less": (
        "def f(x, y):\n    while (a()\n            if x or y else b()):\n"
        "        g()\n",
        (("loop", False, ("fallthrough",), ()),)),
    "multiline_ternary_or_test_while_continue_tail_less": (
        "def f(x, y, c):\n    while (a()\n            if x or y else b()):\n"
        "        if c:\n            continue\n        g()\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "multiline_and_while_ternary_work_on_closing_line": (
        "def f(x, y, c):\n    while (x and\n"
        "            y): z = 1 if c else 2\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",), ()),)),
    "multiline_and_while_boolop_work_on_closing_line": (
        "def f(x, y, c, d):\n    while (x and\n"
        "            y): z = c and d\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",), ()),)),
    "multiline_and_while_semicolon_work_on_closing_line": (
        "def f(x, y, c):\n    while (x and\n"
        "            y): g(); z = 1 if c else 2\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough",), ()),)),
    "try_ternary_work_in_for": (
        "def f(xs):\n    for x in xs:\n        try:\n"
        "            y = 1 if c() else 2\n"
        "        except ValueError:\n            k()\n"
        "        work()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "with_ternary_work_in_for": (
        "def f(xs):\n    for x in xs:\n        with cm():\n"
        "            y = 1 if c() else 2\n"
        "        work()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "finally_ternary_work_in_for": (
        "def f(xs):\n    for x in xs:\n        try:\n"
        "            y = 1 if c() else 2\n"
        "        finally:\n            cleanup()\n"
        "        work()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "try_boolop_work_in_for": (
        "def f(xs):\n    for x in xs:\n        try:\n"
        "            y = c() and d()\n"
        "        except ValueError:\n            k()\n"
        "        work()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "while_try_ternary_work": (
        "def f(x):\n    while x:\n        try:\n"
        "            y = 1 if c() else 2\n"
        "        except ValueError:\n            k()\n"
        "        work()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "enclosing_try_inner_handler_for_in_for": (
        "def f(xs):\n    for x in xs:\n        try:\n"
        "            while True:\n                g()\n"
        "        except ValueError:\n"
        "            for y in xs:\n                h(y)\n"
        "        k()\n    return 1\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, (), ()),
           ("loop", False, ("fallthrough",), ()))),)),
    "enclosing_with_inner_in_for": (
        "def f(xs):\n    for x in xs:\n        with cm():\n"
        "            while True:\n                g()\n"
        "        k()\n    return 1\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, (), ()),)),)),
    "enclosing_try_guarded_inner_handler_for_in_for": (
        "def f(xs):\n    for x in xs:\n        try:\n"
        "            while True:\n"
        "                if g():\n                    break\n"
        "        except ValueError:\n"
        "            for y in xs:\n                h(y)\n"
        "        k()\n    return 1\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("break",), ()),
           ("loop", False, ("fallthrough",), ()))),)),
    "no_loop": (
        "def f(a):\n    if a:\n        return 1\n    return 2\n",
        ()),
}

# ``match`` needs 3.10+ to compile; a case arm pops the copied
# subject before its ``continue``, which is not iterator cleanup.
# A capture-bearing case's failure path pops the subject into the
# wildcard arm and remaining work in one block; that merged work
# is the continue's witness, however the pattern binds. A compound
# or-pattern as the first arm joins its alternatives' success stubs
# into the jumping block, so no single guard arm dominates it; the
# guard DAG reaching that join, with the failure path reaching the
# remaining work, is the witness, however the alternatives bind.
_MATCH_SIGNATURES = {
    "for_match_or_pattern_nonterminating_child": (
        "def f(xs):\n"
        "    for x in xs:\n"
        "        match x:\n"
        "            case 1 | 2:\n"
        "                while True:\n"
        "                    g()\n"
        "            case _:\n"
        "                h()\n"
        "        after()\n"
        "    return 0\n",
        (("loop", False, ("fallthrough",), (("loop", False, (), ()),)),)),
    "match_continue": (
        "def f(xs):\n    for x in xs:\n        match x:\n            case 1:\n                continue\n"
        "            case 2:\n                g()\n        h()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_or_pattern_continue": (
        "def f(xs):\n    for x in xs:\n        match x:\n            case 1 | 2:\n"
        "                continue\n            case 3:\n                g()\n        h()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_guard_continue": (
        "def f(xs):\n    for x in xs:\n        match x:\n            case 1 if q():\n"
        "                continue\n            case 2:\n                g()\n        h()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_sequence_continue": (
        "def f(xs):\n    for x in xs:\n        match x:\n            case [1]:\n                continue\n"
        "            case [2]:\n                g()\n        h()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_continue_while": (
        "def f():\n    while a():\n        match x:\n            case 1:\n                continue\n"
        "            case 2:\n                g()\n        h()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_continue_inner_for": (
        "def f(xs,ys):\n    for x in xs:\n        for y in ys:\n            match y:\n                case 1:\n"
        "                    continue\n                case 2:\n                    g()\n            h()\n        k()\n    return 1\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough", "continue"), ()),)),)),
    "match_work_before_continue": (
        "def f(xs):\n    for x in xs:\n        match x:\n            case 1:\n                g()\n"
        "                continue\n            case 2:\n                g()\n        h()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_sequence_capture_continue": (
        "def f(xs):\n    for x in xs:\n        match x:\n"
        "            case [a]:\n                continue\n"
        "            case _:\n                g()\n        h()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_sequence_literal_capture_continue": (
        "def f(xs):\n    for x in xs:\n        match x:\n"
        "            case [1, a]:\n                continue\n"
        "            case _:\n                g()\n        h()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_sequence_star_continue": (
        "def f(xs):\n    for x in xs:\n        match x:\n"
        "            case [a, *rest]:\n                continue\n"
        "            case _:\n                g()\n        h()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_mapping_literal_continue": (
        "def f(xs):\n    for x in xs:\n        match x:\n"
        "            case {'k': 1}:\n                continue\n"
        "            case _:\n                g()\n        h()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_mapping_capture_continue": (
        "def f(xs):\n    for x in xs:\n        match x:\n"
        "            case {'k': v}:\n                continue\n"
        "            case _:\n                g()\n        h()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_mapping_rest_continue": (
        "def f(xs):\n    for x in xs:\n        match x:\n"
        "            case {'k': v, **rest}:\n                continue\n"
        "            case _:\n                g()\n        h()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_class_keyword_capture_continue": (
        "def f(xs):\n    for x in xs:\n        match x:\n"
        "            case Point(x=a):\n                continue\n"
        "            case _:\n                g()\n        h()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_class_positional_capture_continue": (
        "def f(xs):\n    for x in xs:\n        match x:\n"
        "            case Point(a):\n                continue\n"
        "            case _:\n                g()\n        h()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_class_keyword_literal_continue": (
        "def f(xs):\n    for x in xs:\n        match x:\n"
        "            case Point(x=1):\n                continue\n"
        "            case _:\n                g()\n        h()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_as_literal_continue": (
        "def f(xs):\n    for x in xs:\n        match x:\n"
        "            case 1 as y:\n                continue\n"
        "            case _:\n                g()\n        h()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_as_sequence_continue": (
        "def f(xs):\n    for x in xs:\n        match x:\n"
        "            case [1] as y:\n                continue\n"
        "            case _:\n                g()\n        h()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_capture_work_before_continue": (
        "def f(xs):\n    for x in xs:\n        match x:\n"
        "            case [a]:\n                g()\n                continue\n"
        "            case _:\n                g()\n        h()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_sequence_or_pattern_continue": (
        "def f(xs):\n    for x in xs:\n        match x:\n"
        "            case [a, 1] | [a, 2]:\n                continue\n"
        "            case _:\n                g()\n        h()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_sequence_literal_or_pattern_continue": (
        "def f(xs):\n    for x in xs:\n        match x:\n"
        "            case [1] | [2]:\n                continue\n"
        "            case _:\n                g()\n        h()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_mapping_or_pattern_continue": (
        "def f(xs):\n    for x in xs:\n        match x:\n"
        "            case {'k': v} | {'j': v}:\n                continue\n"
        "            case _:\n                g()\n        h()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_class_or_pattern_continue": (
        "def f(xs):\n    for x in xs:\n        match x:\n"
        "            case Point(x=a) | Point(y=a):\n                continue\n"
        "            case _:\n                g()\n        h()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_or_pattern_work_before_continue": (
        "def f(xs):\n    for x in xs:\n        match x:\n"
        "            case [a, 1] | [a, 2]:\n                g()\n"
        "                continue\n"
        "            case _:\n                g()\n        h()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_or_pattern_continue_while": (
        "def f():\n    while a():\n        match x:\n"
        "            case [a, 1] | [a, 2]:\n                continue\n"
        "            case _:\n                g()\n        h()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_or_pattern_continue_inner_for": (
        "def f(xs,ys):\n    for x in xs:\n        for y in ys:\n"
        "            match y:\n"
        "                case [a, 1] | [a, 2]:\n"
        "                    continue\n"
        "                case _:\n                    g()\n            h()\n"
        "        k()\n    return 1\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough", "continue"), ()),)),)),
    "match_or_pattern_mixed_arms": (
        "def f(xs):\n    for x in xs:\n        match x:\n"
        "            case [a, 1] | [a, 2]:\n                continue\n"
        "            case [b]:\n                break\n"
        "            case _:\n                g()\n        h()\n    else:\n"
        "        k()\n    return 1\n",
        (("loop", True, ("fallthrough", "break", "continue"), ()),)),
    "match_or_pattern_fallthrough_only": (
        "def f(xs):\n    for x in xs:\n        match x:\n"
        "            case [a, 1] | [a, 2]:\n                g()\n"
        "            case _:\n                g()\n        h()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    # A compound or-pattern arm merely falling through inside a
    # try/except wrapper with no work after it jumps back from
    # the wrapper's interval end, beside the other arm's
    # closing jump and the handler fallthrough; that arm jump
    # is closing flow, not a continue, however the pattern
    # binds. The genuine first-arm continue inside the wrapper
    # with work after it keeps its continue.
    "match_sequence_or_pattern_except_fallthrough": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case [a, 1] | [a, 2]:\n                    work()\n"
        "                case _:\n                    other()\n"
        "        except ValueError:\n            e()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "match_sequence_literal_or_pattern_except_fallthrough": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case [1] | [2]:\n                    work()\n"
        "                case _:\n                    other()\n"
        "        except ValueError:\n            e()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "match_mapping_or_pattern_except_fallthrough": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case {'k': v} | {'j': v}:\n                    work()\n"
        "                case _:\n                    other()\n"
        "        except ValueError:\n            e()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "match_class_or_pattern_except_fallthrough": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case Point(x=a) | Point(y=a):\n"
        "                    work()\n"
        "                case _:\n                    other()\n"
        "        except ValueError:\n            e()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "match_sequence_or_pattern_except_continue": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case [a, 1] | [a, 2]:\n                    continue\n"
        "                case _:\n                    other()\n"
        "        except ValueError:\n            e()\n        h()\n"
        "    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    # The same sibling-only witness on the closing merge: a
    # capture-bearing arm falling through in a wrapper with no
    # work after it merges with the other arm into the
    # wrapper's cleanup/pop jump back, which is closing flow.
    "match_capture_except_fallthrough": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case [a]:\n                    work()\n"
        "                case _:\n                    other()\n"
        "        except ValueError:\n            e()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "match_capture_finally_fallthrough": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case [a]:\n                    work()\n"
        "                case _:\n                    other()\n"
        "        finally:\n            c()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "match_capture_with_fallthrough": (
        "def f(xs):\n    for x in xs:\n        with m():\n"
        "            match x:\n"
        "                case [a]:\n                    work()\n"
        "                case _:\n                    other()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "match_or_pattern_except_fallthrough_inner_else": (
        "def f(xs, ys):\n    for x in xs:\n        for y in ys:\n"
        "            g()\n        else:\n            try:\n"
        "                match x:\n"
        "                    case [a, 1] | [a, 2]:\n"
        "                        work()\n"
        "                    case _:\n"
        "                        other()\n"
        "            except ValueError:\n                e()\n"
        "    return 1\n",
        (("loop", False, ("fallthrough",),
          (("loop", False, ("fallthrough",), ()),)),)),
    # The same wrapper-arm family for non-or compound patterns:
    # a fallthrough arm (guarded or not) in a try/except wrapper
    # is closing flow with no work after the wrapper and with
    # work after it, the sibling arm being no downstream
    # witness however its failure stub reaches it; a genuine
    # continue is the explicit stub on the continue line --
    # first arm, second arm as the closing back-edge itself
    # (bare or after work), second arm over work inside the
    # wrapper after a compound or-pattern first arm, and work
    # before a literal or-pattern first arm, whose SETUP-layout
    # stub is a bare ``POP_BLOCK`` jump on the continue line.
    "match_mapping_except_fallthrough": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case {'k': v}:\n                    work()\n"
        "                case _:\n                    other()\n"
        "        except ValueError:\n            e()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "match_mapping_except_fallthrough_work_after": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case {'k': v}:\n                    work()\n"
        "                case _:\n                    other()\n"
        "        except ValueError:\n            e()\n        h()\n"
        "    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "match_mapping_literal_except_fallthrough": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case {'k': 1}:\n                    work()\n"
        "                case _:\n                    other()\n"
        "        except ValueError:\n            e()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "match_sequence_literal_except_fallthrough": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case [1]:\n                    work()\n"
        "                case _:\n                    other()\n"
        "        except ValueError:\n            e()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "match_as_sequence_except_fallthrough": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case [1] as y:\n                    work()\n"
        "                case _:\n                    other()\n"
        "        except ValueError:\n            e()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "match_literal_or_except_fallthrough_work_after": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case 1 | 2:\n                    work()\n"
        "                case _:\n                    other()\n"
        "        except ValueError:\n            e()\n        h()\n"
        "    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "match_guarded_mapping_except_fallthrough": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case {'k': v} if q():\n                    work()\n"
        "                case _:\n                    other()\n"
        "        except ValueError:\n            e()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "match_guarded_sequence_except_fallthrough": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case [a] if q():\n                    work()\n"
        "                case _:\n                    other()\n"
        "        except ValueError:\n            e()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "match_mapping_except_continue": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case {'k': v}:\n                    continue\n"
        "                case _:\n                    other()\n"
        "        except ValueError:\n            e()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_or_pattern_except_second_continue_work_inside": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case [a, 1] | [a, 2]:\n                    work()\n"
        "                case _:\n                    continue\n"
        "            h()\n"
        "        except ValueError:\n            e()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_mapping_or_except_second_continue_work_inside": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case {'k': v} | {'j': v}:\n                    work()\n"
        "                case _:\n                    continue\n"
        "            h()\n"
        "        except ValueError:\n            e()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_literal_or_except_work_before_continue": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case [1] | [2]:\n                    work()\n"
        "                    continue\n"
        "                case _:\n                    other()\n"
        "        except ValueError:\n            e()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_mapping_except_second_continue": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case {'k': v}:\n                    work()\n"
        "                case _:\n                    continue\n"
        "        except ValueError:\n            e()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_sequence_literal_except_second_continue": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case [1]:\n                    work()\n"
        "                case _:\n                    continue\n"
        "        except ValueError:\n            e()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_or_pattern_except_second_continue": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case [a, 1] | [a, 2]:\n                    work()\n"
        "                case _:\n                    continue\n"
        "        except ValueError:\n            e()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_except_second_work_before_continue": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case 1:\n                    work()\n"
        "                case _:\n                    work2()\n"
        "                    continue\n"
        "        except ValueError:\n            e()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    # Wrapper-arm family, remaining spellings: a match with no
    # wildcard (the failure stub is the closing jump beside
    # the first arm's, and a break first arm's sibling work is
    # no witness), a break second arm (the tail is the other
    # arm's exit reach, however the first arm binds, in a
    # finally/with wrapper for an or-pattern and in except for
    # capture/literal arms too, with work after the wrapper),
    # and a pass second arm after a capture first arm (the
    # arms merge into the closing stub on 3.11/3.12; on 3.13+
    # pass threads straight back exactly as continue does, so
    # those rows are in the layout test below). A genuine
    # continue in each place keeps its continue.
    "match_no_wildcard_except_fallthrough": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case 1:\n                    work()\n"
        "                case 2:\n                    other()\n"
        "        except ValueError:\n            e()\n    return 1\n",
        (("loop", False, ("fallthrough",), ()),)),
    "match_no_wildcard_except_break_fallthrough": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case 1:\n                    break\n"
        "                case 2:\n                    other()\n"
        "        except ValueError:\n            e()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "break"), ()),)),
    "match_no_wildcard_except_continue": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case 1:\n                    continue\n"
        "                case 2:\n                    other()\n"
        "        except ValueError:\n            e()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_no_wildcard_except_second_continue": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case 1:\n                    work()\n"
        "                case 2:\n                    continue\n"
        "        except ValueError:\n            e()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_or_pattern_finally_break_second": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case [1] | [2]:\n                    work()\n"
        "                case _:\n                    break\n"
        "        finally:\n            clean()\n        h()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "break"), ()),)),
    "match_or_pattern_with_break_second": (
        "def f(xs):\n    for x in xs:\n        with m():\n"
        "            match x:\n"
        "                case [1] | [2]:\n                    work()\n"
        "                case _:\n                    break\n        h()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "break"), ()),)),
    "match_or_pattern_finally_continue_break_second": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case [1] | [2]:\n                    continue\n"
        "                case _:\n                    break\n"
        "        finally:\n            clean()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "break", "continue"), ()),)),
    "match_capture_except_break_second": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case [y]:\n                    work()\n"
        "                case _:\n                    break\n"
        "        except ValueError:\n            e()\n        h()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "break"), ()),)),
    "match_literal_except_break_second": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case [1]:\n                    work()\n"
        "                case _:\n                    break\n"
        "        except ValueError:\n            e()\n        h()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "break"), ()),)),
    "match_capture_except_continue_break_second": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case [y]:\n                    continue\n"
        "                case _:\n                    break\n"
        "        except ValueError:\n            e()\n"
        "    k()\n    x = 1\n    return x\n",
        (("loop", False, ("fallthrough", "break", "continue"), ()),)),
    "match_capture_except_second_continue": (
        "def f(xs):\n    for x in xs:\n        try:\n            match x:\n"
        "                case [y]:\n                    work()\n"
        "                case _:\n                    continue\n"
        "        except ValueError:\n            e()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
    "match_or_pattern_return": (
        "def f(xs):\n    for x in xs:\n        match x:\n"
        "            case 1 | 2:\n                return 2\n"
        "            case _:\n                g()\n        h()\n"
        "    k()\n    y = 1\n    return y\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "match_or_pattern_raise": (
        "def f(xs):\n    for x in xs:\n        match x:\n"
        "            case 1 | 2:\n                raise ValueError()\n"
        "            case _:\n                g()\n        h()\n"
        "    k()\n    y = 1\n    return y\n",
        (("loop", False, ("fallthrough", "raise"), ()),)),
    "match_or_pattern_work_return": (
        "def f(xs):\n    for x in xs:\n        match x:\n"
        "            case 1 | 2:\n                g()\n"
        "                return 2\n            case _:\n"
        "                g()\n        h()\n    return 1\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "match_or_pattern_return_call": (
        "def f(xs):\n    for x in xs:\n        match x:\n"
        "            case 1 | 2:\n                return h()\n"
        "            case _:\n                g()\n        h()\n"
        "    return 1\n",
        (("loop", False, ("fallthrough", "return"), ()),)),
    "match_nested_continue": (
        "def f(xs):\n    for x in xs:\n        match x:\n            case 1:\n                match y:\n                    case 2:\n                        continue\n"
        "                    case 3:\n                        g()\n            case 4:\n                g()\n        h()\n    return 1\n",
        (("loop", False, ("fallthrough", "continue"), ()),)),
}



class TestLoopRegionIdentity(unittest.TestCase):

    def test_semantic_signature_is_layout_independent(self):
        for name, (source, expected) in _SIGNATURES.items():
            with self.subTest(shape=name):
                graph, tree = _tree(source)
                self.assertEqual(validate_loop_regions(graph, tree), ())
                self.assertEqual(semantic_signature(tree), expected)

    @unittest.skipIf(sys.version_info < (3, 10),
                     "match statements need Python 3.10+")
    def test_match_continue_signature_is_layout_independent(self):
        for name, (source, expected) in _MATCH_SIGNATURES.items():
            with self.subTest(shape=name):
                graph, tree = _tree(source)
                self.assertEqual(validate_loop_regions(graph, tree), ())
                self.assertEqual(semantic_signature(tree), expected)

    def test_nested_loops_are_two_regions_from_two_back_edges(self):
        graph, tree = _tree(_SIGNATURES["nested_no_statement_between_heads"][0])
        self.assertEqual(len(tree.loops), 2)
        outer, inner = tree.loops
        self.assertEqual(tree.roots, (outer.identity,))
        self.assertEqual(outer.children, (inner.identity,))
        self.assertEqual(inner.parent, outer.identity)
        self.assertTrue(set(inner.body_blocks) < set(outer.body_blocks))
        self.assertNotEqual(outer.header_block, inner.header_block)

    def test_break_skips_orelse_and_continue_targets_header(self):
        graph, tree = _tree(_SIGNATURES["for_break_continue_else"][0])
        loop = tree.loops[0]
        self.assertTrue(loop.has_orelse)
        by_kind = {}
        for exit_ in loop.exits:
            by_kind.setdefault(exit_.kind, []).append(exit_)
        self.assertIn(ExitKind.BREAK, by_kind)
        self.assertIn(ExitKind.CONTINUE, by_kind)
        self.assertIn(ExitKind.FALLTHROUGH, by_kind)
        for exit_ in by_kind[ExitKind.CONTINUE]:
            self.assertEqual(exit_.target_block, loop.header_block)
        break_targets = {exit_.target_block for exit_ in by_kind[ExitKind.BREAK]}
        fallthrough_targets = {exit_.target_block
                               for exit_ in by_kind[ExitKind.FALLTHROUGH]}
        self.assertTrue(break_targets.isdisjoint(fallthrough_targets))

    def test_rotated_while_recovers_a_sound_loop(self):
        # Exit kinds here are layout-dependent (documented limit); recovery
        # and invariants are not.
        graph, tree = _tree(
            "def f(c):\n    while c():\n        if c():\n            break\n"
            "        g()\n    else:\n        h()\n    return 1\n")
        self.assertEqual(len(tree.loops), 1)
        self.assertEqual(validate_loop_regions(graph, tree), ())

    def test_try_inside_loop_is_not_a_loop_exit(self):
        # Exception/cleanup transfers belong to TryRegion (#461); they must
        # not surface as loop exits in this layer.
        graph, tree = _tree(
            "def f(xs):\n    for x in xs:\n        try:\n            g(x)\n"
            "        except ValueError:\n            h()\n    return 1\n")
        self.assertEqual(len(tree.loops), 1)
        self.assertEqual(validate_loop_regions(graph, tree), ())
        self.assertNotIn(ExitKind.RERAISE, tree.loops[0].exit_kinds())
        self.assertNotIn(ExitKind.CONTINUE, tree.loops[0].exit_kinds())

    def test_validate_checks_parent_child_and_root_traversal(self):
        graph, tree = _tree(_SIGNATURES["nested_no_statement_between_heads"][0])
        outer, inner = tree.loops
        # Parent link without the matching child link: traversal from the
        # roots then never reaches the inner loop.
        unlisted = RegionTree(
            (dataclasses.replace(outer, children=()), inner), tree.roots)
        problems = validate_loop_regions(graph, unlisted)
        self.assertTrue(any("parent does not list" in problem
                            for problem in problems), problems)
        self.assertTrue(any("root traversal does not cover" in problem
                            for problem in problems), problems)
        # Child link without the matching parent link.
        orphaned = RegionTree(
            (outer, dataclasses.replace(inner, parent=None)), tree.roots)
        problems = validate_loop_regions(graph, orphaned)
        self.assertTrue(any("parent link disagrees" in problem
                            for problem in problems), problems)
        # A duplicated root reaches its loop twice.
        duplicated = RegionTree(tree.loops, tree.roots + tree.roots)
        problems = validate_loop_regions(graph, duplicated)
        self.assertTrue(any("roots do not cover" in problem
                            for problem in problems), problems)
        self.assertTrue(any("twice" in problem for problem in problems),
                        problems)


    def test_validate_checks_containment_against_parent_links(self):
        # Body containment must agree with the links: a nested loop
        # disconnected from its parent and listed as a root, or
        # linked to its grandparent skipping the containing loop,
        # is malformed however consistent the links are among
        # themselves, and identical bodies contain each other
        # without either being the parent.
        graph, tree = _tree(_SIGNATURES["nested_no_statement_between_heads"][0])
        outer, inner = tree.loops
        disconnected = RegionTree(
            (dataclasses.replace(outer, children=()),
             dataclasses.replace(inner, parent=None)),
            (outer.identity, inner.identity))
        problems = validate_loop_regions(graph, disconnected)
        self.assertTrue(any("innermost containing" in problem
                            for problem in problems), problems)
        identical = RegionTree(
            (outer, dataclasses.replace(
                inner, body_blocks=outer.body_blocks)), tree.roots)
        problems = validate_loop_regions(graph, identical)
        self.assertTrue(any("bodies are identical" in problem
                            for problem in problems), problems)
        graph, tree = _tree(
            "def f(xs, ys, zs):\n    for x in xs:\n"
            "        for y in ys:\n            for z in zs:\n"
            "                g(z)\n    return 1\n")
        outer, middle, inner = tree.loops
        skipped = RegionTree(
            (dataclasses.replace(
                outer, children=(middle.identity, inner.identity)),
             dataclasses.replace(middle, children=()),
             dataclasses.replace(inner, parent=outer.identity)),
            tree.roots)
        problems = validate_loop_regions(graph, skipped)
        self.assertTrue(any("innermost containing" in problem
                            for problem in problems), problems)

    def test_validate_checks_exit_targets(self):
        graph, tree = _tree(_SIGNATURES["for_break_continue_else"][0])
        loop = tree.loops[0]
        edge = loop.exits[0].edge
        bad = [
            (ExitKind.BREAK, None, "break target outside graph"),
            (ExitKind.BREAK, 999, "break target outside graph"),
            (ExitKind.CONTINUE, 999, "continue misses header"),
            (ExitKind.CONTINUE, loop.body_blocks[-1], "continue misses header"),
            (ExitKind.FALLTHROUGH, loop.header_block,
             "fallthrough target inside body"),
            (ExitKind.FALLTHROUGH, None, "fallthrough target outside graph"),
            (ExitKind.RETURN, loop.header_block, "return target not None"),
        ]
        for kind, target, problem in bad:
            with self.subTest(kind=kind, target=target):
                broken = RegionTree(
                    (dataclasses.replace(
                        loop, exits=(LoopExit(kind, loop.header_block,
                                              target, edge),)),),
                    tree.roots)
                problems = validate_loop_regions(graph, broken)
                self.assertTrue(any(problem in item for item in problems),
                                problems)

    def test_validate_reports_out_of_graph_back_edge_and_header(self):
        # A fabricated back-edge target (or header) outside the graph
        # is a diagnostic, never an IndexError from the shared-
        # condition walk indexing graph.blocks[target]; a negative
        # target must not wrap to the last block either.
        graph, tree = _tree(_SIGNATURES["for_break_continue_else"][0])
        loop = tree.loops[0]
        for target in (999, -1):
            with self.subTest(target=target):
                edge = dataclasses.replace(loop.back_edges[0],
                                           target_block=target)
                broken = RegionTree(
                    (dataclasses.replace(
                        loop, back_edges=(edge,) + loop.back_edges[1:]),),
                    tree.roots)
                problems = validate_loop_regions(graph, broken)
                self.assertTrue(
                    any("back-edge misses header" in item
                        for item in problems), problems)
        # The same bound on the header side, reached through a
        # continue exit naming the fabricated header.
        continue_exit = next(exit_ for exit_ in loop.exits
                             if exit_.kind is ExitKind.CONTINUE)
        broken = RegionTree(
            (dataclasses.replace(
                loop, header_block=999,
                exits=(dataclasses.replace(continue_exit,
                                           target_block=999),)),),
            tree.roots)
        problems = validate_loop_regions(graph, broken)
        self.assertTrue(any("header outside graph" in item
                            for item in problems), problems)
        self.assertTrue(any("exit edge does not match" in item
                            for item in problems), problems)

    def test_validate_rejects_forward_edge_as_back_edge(self):
        # A forward edge whose endpoints both sit in the body is body
        # flow, not a back edge; the rotated closing edge it must not
        # be confused with is a genuine back edge to the body entry.
        graph, tree = _tree(_SIGNATURES["for_break_continue_else"][0])
        loop = tree.loops[0]
        forward = next(
            edge for edge in graph.edges
            if not edge.is_back and not edge.is_exit
            and edge.source_block in loop.body_blocks
            and edge.target_block in loop.body_blocks)
        broken = RegionTree(
            (dataclasses.replace(loop, back_edges=(forward,)),),
            tree.roots)
        problems = validate_loop_regions(graph, broken)
        self.assertTrue(
            any("back-edge is not a back edge" in item
                for item in problems), problems)

    def test_validate_checks_header_and_back_edges_against_shape(self):
        # Substituting the inner loop's back-edges or header for the
        # outer loop's keeps every endpoint inside the outer body, so
        # only the CFG loop shape rejects it: a non-header target is
        # sound only as a folded shape's verified body entry.
        graph, tree = _tree(_SIGNATURES["nested_no_statement_between_heads"][0])
        outer, inner = tree.loops
        broken_trees = [
            RegionTree((dataclasses.replace(
                outer, back_edges=inner.back_edges), inner), tree.roots),
            RegionTree((dataclasses.replace(
                outer, header_block=inner.header_block), inner), tree.roots),
            RegionTree((dataclasses.replace(
                outer, back_edges=outer.back_edges + inner.back_edges),
                inner), tree.roots),
            RegionTree((dataclasses.replace(outer, back_edges=()), inner),
                       tree.roots),
            RegionTree((dataclasses.replace(
                outer, back_edges=outer.back_edges * 2), inner), tree.roots),
        ]
        for broken in broken_trees:
            problems = validate_loop_regions(graph, broken)
            self.assertTrue(
                any("CFG loop" in item for item in problems), problems)
        # An exit fabricated around an unrelated edge is rejected too.
        outside = next(block.identity for block in graph.blocks
                       if block.identity not in outer.body_blocks)
        fabricated = RegionTree(
            (dataclasses.replace(
                outer, exits=(LoopExit(ExitKind.BREAK, outer.header_block,
                                       outside, outer.back_edges[0]),)),
             inner), tree.roots)
        problems = validate_loop_regions(graph, fabricated)
        self.assertTrue(
            any("exit edge does not match" in item for item in problems),
            problems)

    @unittest.skipUnless(sys.version_info[:2] == (3, 9),
                         "the inner condition's conditional fallthrough "
                         "straight to the outer header is the 3.9 layout; "
                         "on rotated layouts the edge to the shared "
                         "condition is a genuine continue back jump")
    def test_validate_rejects_fallthrough_as_inner_continue(self):
        # The inner while's condition branches conditionally to the
        # outer header when it fails, closing the outer iteration.
        # That edge is a back edge by offset and the outer header
        # branches onward to the inner header, so a shared-condition
        # check alone accepts it fabricated as an inner continue;
        # a genuine shared-condition continue is the unconditional
        # back jump, never the conditional fallthrough.
        graph, tree = _tree(_SIGNATURES["while_inner_while_only"][0])
        outer, inner = tree.loops
        fallthrough = next(
            edge for edge in graph.edges
            if edge.source_block == inner.header_block
            and edge.target_block == outer.header_block
            and edge.kind is EdgeKind.CONDITIONAL)
        self.assertTrue(fallthrough.is_back)
        fabricated = RegionTree(
            (outer, dataclasses.replace(
                inner, exits=inner.exits + (
                    LoopExit(ExitKind.CONTINUE, fallthrough.source_block,
                             inner.header_block, fallthrough),))),
            tree.roots)
        problems = validate_loop_regions(graph, fabricated)
        self.assertTrue(
            any("exit edge does not match" in item for item in problems),
            problems)

    def test_validate_accepts_rotated_while_closing_to_body_entry(self):
        # The valid rotated shape the shape check must not reject: a
        # continue to the condition header plus closing flow to the
        # body entry on rotated layouts, both naming one loop.
        graph, tree = _tree(
            "def f(c):\n    while c():\n        if c():\n"
            "            continue\n        g()\n    k()\n    return 1\n")
        self.assertEqual(len(tree.loops), 1)
        self.assertEqual(validate_loop_regions(graph, tree), ())
        self.assertEqual(semantic_signature(tree),
                         (("loop", False, ("fallthrough", "continue"), ()),))

    def test_extended_arg_continue_stub(self):
        # A long body makes the guarded continue's backward jump
        # need EXTENDED_ARG on some layouts; the prefix is not
        # work, so the block is still a jump stub and the
        # continue exit is reported on every layout.
        source = ("def f(xs):\n    for x in xs:\n"
                  + "        work()\n" * 30
                  + "        if x:\n            continue\n"
                  "        tail()\n    k()\n    y = 1\n"
                  "    return y\n")
        graph, tree = _tree(source)
        self.assertEqual(validate_loop_regions(graph, tree), ())
        self.assertEqual(semantic_signature(tree),
                         (("loop", False,
                           ("fallthrough", "continue"), ()),))

    def test_guarded_continue_through_finally_is_not_exponential(self):
        # Sequential conditionals in a finally copy merge and
        # re-branch; walking every predecessor path back to the
        # guard-entered entry is exponential in their count (16 of
        # them took ~200k evaluations), so each block's predecessor
        # subgraph is evaluated once and the visit count stays
        # linear in the graph size.
        from pycrefine.analysis import loop_continue
        count = 16
        source = ("def f(xs, " + ", ".join(f"y{i}" for i in range(count))
                  + "):\n    for x in xs:\n        try:\n"
                  "            if x:\n                continue\n"
                  "        finally:\n"
                  + "".join(f"            if y{i}:\n"
                            f"                a{i}()\n"
                            for i in range(count))
                  + "    return 1\n")
        # Count predecessor-block visits, not walk invocations:
        # the iterative walk enters each block through
        # _enter_through_block, so disabling the memo shows up
        # here as an exponential visit count where counting
        # _through_entry calls alone stayed at two.
        original = loop_continue._enter_through_block
        calls = []

        def counting(*args, **kwargs):
            calls.append(1)
            return original(*args, **kwargs)

        loop_continue._enter_through_block = counting
        try:
            graph, tree = _tree(source)
        finally:
            loop_continue._enter_through_block = original
        self.assertEqual(semantic_signature(tree),
                         (("loop", False, ("fallthrough", "continue"), ()),))
        self.assertLessEqual(len(calls), 4 * len(graph.blocks))

    def test_sequential_loops_and_guards_are_not_cubic(self):
        # Sequential inner loops: fallthrough candidates are the
        # header/preheader/same-line sources alone, so the
        # body-span walk runs once per loop, not once per
        # conditional edge in the function per loop (40 inner
        # loops took ~5k walks, seconds of recovery). Sequential
        # guarded continue arms: guard alternatives share one
        # reverse reachability walk per jumping block, not a
        # forward walk per earlier guard (80 arms took ~3k walks).
        # Adjacency is indexed by source/target block, so neither
        # walk scans every edge per visited block. Sequential
        # rotated ``while`` loops with a continue guard: header
        # cores and pair verdicts are cached across folds and
        # only condition-frontier pairs are tried, so core
        # building stays linear where rescanning every header
        # pair after each fold took ~300k core builds at 40
        # loops. Sequential conditionals in one body: the DAG
        # reachability check propagates through a worklist
        # instead of rescanning the complete DAG per step,
        # counted by block visits inside the check below --
        # counting its calls cannot tell the two apart.
        # Call counts, not wall clock, bound the traversal.
        from pycrefine.analysis import (loop_continue, loop_dag,
                                        loop_exits, loop_merge,
                                        loop_shape)
        cases = [
            (loop_exits, "_inside_body_span",
             "def f(xs, ys, a):\n    for x in xs:\n"
             + "".join("        for y in ys:\n            if a:\n"
                       "                break\n            h()\n"
                       for _ in range(40))
             + "    return 1\n"),
            (loop_merge, "_natural_core",
             "def f(x):\n"
             + "".join("    while x:\n        if d():\n"
                       "            continue\n        g()\n"
                       for _ in range(40))
             + "    z()\n"),
            (loop_continue, "_normally_reaches",
             "def f(xs):\n    for x in xs:\n"
             + "".join(f"        if c{i}():\n            continue\n"
                       for i in range(80))
             + "        post()\n    return 1\n"),
        ]
        for module, name, source in cases:
            with self.subTest(walk=name):
                original = getattr(module, name)
                calls = []

                def counting(*args, **kwargs):
                    calls.append(1)
                    return original(*args, **kwargs)

                setattr(module, name, counting)
                try:
                    graph, tree = _tree(source)
                finally:
                    setattr(module, name, original)
                self.assertEqual(validate_loop_regions(graph, tree), ())
                self.assertLessEqual(len(calls), len(graph.blocks))
        # A compound condition's DAG reachability: each block
        # is visited once per exit by the worklist, where
        # rescanning the DAG per propagation step visits it
        # once per step -- quadratic in the DAG size per call.
        # Count block visits inside _dag_reaches_both, per
        # call, not the calls themselves.
        visits = []
        original_visit = loop_dag._dag_block_predecessors
        original_reaches = loop_dag._dag_reaches_both

        def counting_visit(*args, **kwargs):
            visits.append(1)
            return original_visit(*args, **kwargs)

        def counting_reaches(graph, blocks, exits, stubs=frozenset(),
                             start=None):
            before = len(visits)
            result = original_reaches(graph, blocks, exits, stubs,
                                      start)
            # Two exits, each block visited once per exit,
            # plus the exit seeds themselves.
            self.assertLessEqual(
                len(visits) - before,
                2 * (len(blocks) + len(stubs) + len(exits[1]) + 1))
            return result

        loop_dag._dag_block_predecessors = counting_visit
        loop_dag._dag_reaches_both = counting_reaches
        loop_shape._dag_reaches_both = counting_reaches
        try:
            graph, tree = _tree(
                "def f():\n    while "
                + " and ".join(f"a{i}()" for i in range(80))
                + ":\n        g()\n    z()\n")
        finally:
            loop_dag._dag_block_predecessors = original_visit
            loop_dag._dag_reaches_both = original_reaches
            loop_shape._dag_reaches_both = original_reaches
        self.assertEqual(validate_loop_regions(graph, tree), ())
        self.assertEqual(semantic_signature(tree),
                         (("loop", False, ("fallthrough",), ()),))
        self.assertTrue(visits)

    def test_sequential_else_try_loops_stay_bounded(self):
        # Sequential inner loops each closing with an ``else``
        # ``try``/``finally``: the closing-region walk stops at
        # the break landing's first remaining work instead of
        # traversing every following loop (and rebuilding the
        # stub set per visited block), interval lookups are
        # indexed instead of scanning every block, and the
        # cleanup-copy predecessor walk is iterative with a
        # shared memo, so 160 of them recover instead of hitting
        # the recursion limit. Call counts, not wall clock, bound
        # the walks: one closing-region walk per child loop and
        # one predecessor walk per back-edge.
        from pycrefine.analysis import loop_child, loop_continue
        count = 160
        source = ("def f(xs, ys):\n    for x in xs:\n"
                  + "".join(
                      "        for y in ys:\n            if y:\n"
                      "                break\n        else:\n"
                      "            try:\n                pass\n"
                      "            finally:\n"
                      "                clean()\n"
                      for _ in range(count))
                  + "    return 1\n")
        calls = {"_closing_region": 0, "_through_entry": 0}
        originals = {}
        for module, name in ((loop_child, "_closing_region"),
                             (loop_continue, "_through_entry")):
            originals[name] = getattr(module, name)

            def counting(*args, _name=name, **kwargs):
                calls[_name] += 1
                return originals[_name](*args, **kwargs)

            setattr(module, name, counting)
        try:
            graph, tree = _tree(source)
        finally:
            for module, name in ((loop_child, "_closing_region"),
                                 (loop_continue, "_through_entry")):
                setattr(module, name, originals[name])
        self.assertEqual(validate_loop_regions(graph, tree), ())
        self.assertEqual(len(tree.loops), count + 1)
        self.assertEqual(tree.loops[0].exit_kinds(),
                         (ExitKind.FALLTHROUGH,))
        for name, seen in calls.items():
            with self.subTest(walk=name):
                self.assertLessEqual(seen, len(graph.blocks))

    @unittest.skipIf(sys.version_info[:2] == (3, 9),
                     "3.9 shared-header limit (#540): a while-True "
                     "whose first/only statement is an inner while "
                     "shares one header block")
    def test_nested_while_true_break_is_two_loops(self):
        # The inner head marker behind a separate outer
        # pass-through names the inner loop: its break stub jumps
        # to the outer header exactly as a continue stub does, but
        # folding the pair invents that continue and loses the
        # inner break (and the validator flags the folded tree
        # where the break arm carries work or cleanup).
        cases = {
            "break_work_after": (
                "def f():\n    while True:\n        while True:\n"
                "            if c():\n                break\n"
                "            post()\n",
                (("loop", False, (),
                  (("loop", False, ("break",), ()),)),)),
            "pre_break_work_after": (
                "def f():\n    while True:\n        pre()\n"
                "        while True:\n"
                "            if c():\n                break\n"
                "            post()\n",
                (("loop", False, (),
                  (("loop", False, ("break",), ()),)),)),
            "break_only": (
                "def f():\n    while True:\n        while True:\n"
                "            if c():\n                break\n",
                (("loop", False, (),
                  (("loop", False, ("break",), ()),)),)),
            "work_before_break": (
                "def f():\n    while True:\n        while True:\n"
                "            if c():\n                g()\n"
                "                break\n            post()\n",
                (("loop", False, (),
                  (("loop", False, ("break",), ()),)),)),
            "break_through_with": (
                "def f():\n    while True:\n        while True:\n"
                "            with cm():\n"
                "                if c():\n                    break\n"
                "            post()\n",
                (("loop", False, (),
                  (("loop", False, ("break",), ()),)),)),
            "inner_compound_continue_only": (
                "def f():\n    while True:\n"
                "        while w() and e():\n"
                "            if d():\n                continue\n"
                "            g()\n",
                (("loop", False, (),
                  (("loop", False, ("fallthrough", "continue"), ()),)),)),
        }
        for name, (source, expected) in cases.items():
            with self.subTest(shape=name):
                graph, tree = _tree(source)
                self.assertEqual(validate_loop_regions(graph, tree), ())
                self.assertEqual(semantic_signature(tree), expected)


    def test_else_pass_orelse_limit_is_documented_by_layout(self):
        # else: pass with a break: on 3.9 the clause optimises away
        # entirely and is indistinguishable from no else; other layouts
        # retain a jump/NOP marker and has_orelse reads True. Documented
        # in analysis/regions.py; this locks the known limit per layout.
        graph, tree = _tree(
            "def f(xs):\n    for x in xs:\n        if x:\n"
            "            break\n    else:\n        pass\n"
            "    k()\n    x = 1\n    return x\n")
        self.assertEqual(validate_loop_regions(graph, tree), ())
        self.assertEqual(tree.loops[0].has_orelse,
                         sys.version_info[:2] != (3, 9))

    def test_no_break_else_bare_continue_by_layout(self):
        # A bare else continue on a child with no break: the
        # jump carries explicit-line evidence on 3.9 (a
        # threaded stub on the continue line) and 3.12+ and
        # reads as the outer continue, although it is the
        # closing back-edge; on 3.10/3.11 it is a plain jump
        # stub closing the iteration, the work after it dead,
        # so it reads as closing flow. The clause itself is no
        # else on every layout (a child with no break always
        # falls through to it), so no uniform signature covers
        # this spelling.
        graph, tree = _tree(
            "def f(xs, ys):\n    for x in xs:\n"
            "        for y in ys:\n            g(y)\n"
            "        else:\n            continue\n"
            "        h()\n")
        self.assertEqual(validate_loop_regions(graph, tree), ())
        expected = (("fallthrough", "continue")
                    if sys.version_info[:2] not in ((3, 10), (3, 11))
                    else ("fallthrough",))
        self.assertEqual(semantic_signature(tree),
                         (("loop", False, expected,
                           (("loop", False, ("fallthrough",),
                             ()),)),))


    def test_wrapper_arm_branch_by_layout(self):
        # A branch arm merely falling through in an except
        # wrapper with no work after it is closing flow, and a
        # genuine arm continue keeps its continue: a ternary
        # condition's arms both reach the sibling work, so no
        # sibling entry dominates it, and an if with no else
        # has no sibling work to witness its continue, which
        # its explicit stub at the wrapper's interval end
        # names. A pass arm there merges into the closing stub
        # on 3.11/3.12 and reads as closing flow; on 3.13+ it
        # threads straight back on the pass line, exactly a
        # continue arm's stub, and reads as that continue, as
        # a pass second arm after a capture pattern does. The
        # work arm merely falling through reads as fallthrough
        # on every layout: the condition search no longer
        # absorbs the wrapper body into a condition DAG, which
        # on 3.10 also invented a break and else for the pass
        # arm; it now merges into the closing stub as on
        # 3.11/3.12.
        def wrap(body):
            return ("def f(xs):\n    for x in xs:\n        try:\n"
                    + body
                    + "        except ValueError:\n            e()\n"
                    "    return 1\n")
        fallthrough = (("loop", False, ("fallthrough",), ()),)
        cont = (("loop", False, ("fallthrough", "continue"), ()),)
        if sys.version_info[:2] == (3, 9):
            pass_expected = cont
        elif sys.version_info[:2] in ((3, 10), (3, 11), (3, 12)):
            pass_expected = fallthrough
        else:
            pass_expected = cont
        cases = {
            "ternary_if_fallthrough": (
                wrap("            if (g() if q() else h()):\n"
                     "                work()\n"
                     "            else:\n                other()\n"),
                fallthrough),
            "ternary_if_continue": (
                wrap("            if (g() if q() else h()):\n"
                     "                continue\n"
                     "            else:\n                other()\n"),
                cont),
            "ternary_if_else_continue": (
                wrap("            if (g() if q() else h()):\n"
                     "                work()\n"
                     "            else:\n                continue\n"),
                cont),
            "if_no_else_fallthrough": (
                wrap("            if x:\n                work()\n"),
                fallthrough),
            "if_no_else_continue": (
                wrap("            if x:\n                continue\n"),
                cont),
            "if_no_else_pass": (
                wrap("            if x:\n                pass\n"),
                pass_expected),
        }
        if sys.version_info >= (3, 10):
            # A pass second arm after a capture first arm: the
            # arms merge into the closing stub on 3.11/3.12;
            # on 3.13+ pass is the continue stub itself.
            cases["match_capture_pass_second"] = (
                wrap("            match x:\n"
                     "                case [y]:\n"
                     "                    work()\n"
                     "                case _:\n"
                     "                    pass\n"),
                cont if sys.version_info >= (3, 13)
                else (("loop", False, ("fallthrough",), ()),))
        for name, (source, expected) in cases.items():
            with self.subTest(shape=name):
                graph, tree = _tree(source)
                self.assertEqual(validate_loop_regions(graph, tree), ())
                self.assertEqual(semantic_signature(tree), expected)


if __name__ == "__main__":
    unittest.main()
