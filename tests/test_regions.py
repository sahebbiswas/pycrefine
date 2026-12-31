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
import dis
import unittest

from pycrefine.analysis import (ExitKind, build_cfg, parse_exception_table,
                                recover_loop_regions, semantic_signature,
                                validate_loop_regions)
from pycrefine.instructions import BytecodeInstruction


def _tree(source):
    code = compile(source, "<t>", "exec")
    fn = next(c for c in code.co_consts if hasattr(c, "co_code"))
    instrs = [BytecodeInstruction(i.opcode, i.opname, i.arg, i.argval, i.offset,
                                  i.starts_line, i.is_jump_target)
              for i in dis.get_instructions(fn)]
    table = getattr(fn, "co_exceptiontable", b"")
    graph = build_cfg(instrs, parse_exception_table(table) if table else ())
    tree = recover_loop_regions(graph)
    return graph, tree


# One expected signature per shape, asserted on every layout in CI.
_SIGNATURES = {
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
    "no_loop": (
        "def f(a):\n    if a:\n        return 1\n    return 2\n",
        ()),
}


class TestLoopRegionIdentity(unittest.TestCase):

    def test_semantic_signature_is_layout_independent(self):
        for name, (source, expected) in _SIGNATURES.items():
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


if __name__ == "__main__":
    unittest.main()
