"""3.15's virtual iterators in loops and comprehensions (#415).

3.15's ``GET_ITER`` takes an argument and a loop keeps two stack items for
its iterator, so a comprehension's accumulator sits deeper, a generator
expression loads its iterable inside its own code object, and leaving a
loop drops both items. The normalisation spells those shapes the one-item
way. These shapes decompile the same way on every version; on 3.15 they
failed before it (a list comprehension came out as a ``for`` loop with a
``yield``). Delegated iteration (``await``/``yield from``) is #416.
"""
import ast
import copy
import unittest

from pycrefine.instructions import BytecodeInstruction
from .test_helpers import assert_contains, decompile


def _ins(opname, arg=None, argval=None, offset=0):
    return BytecodeInstruction(80, opname, arg, argval, offset, 3, False)


def _namespace(code):
    namespace = {}
    exec(compile(code, "<t>", "exec"), namespace)  # pylint: disable=exec-used
    return namespace


class TestNormaliseVirtualIterators(unittest.TestCase):
    def test_accumulator_depths_count_one_item_per_loop(self):
        from pycrefine.analysis import normalise_virtual_iterators

        body = [_ins("LIST_APPEND", 1, None, 0),      # a display in the element
                _ins("LIST_APPEND", 3, None, 2),      # one comprehension loop
                _ins("SET_ADD", 5, None, 4),          # two loops
                _ins("MAP_ADD", 7, None, 6)]          # three loops
        out = normalise_virtual_iterators(body)
        self.assertEqual([i.arg for i in out], [1, 2, 3, 4])

    def test_genexpr_prologue_accepts_every_get_iter_argument(self):
        # A loop writes 0 and a delegated iterator 1 in the file; the
        # interpreter may rewrite either on load (2/3). None is read.
        from pycrefine.analysis import normalise_virtual_iterators

        for arg in (0, 1, 2, 3):
            with self.subTest(arg=arg):
                body = [_ins("LOAD_FAST", 0, ".0", 0), _ins("GET_ITER", arg, arg, 2),
                        _ins("RETURN_GENERATOR", None, None, 4), _ins("POP_TOP", None, None, 6)]
                out = normalise_virtual_iterators(body)
                self.assertEqual([(i.opname, i.argval) for i in out],
                                 [("NOP", None), ("NOP", None),
                                  ("RETURN_GENERATOR", None), ("LOAD_FAST", ".0")])

    def test_loop_exit_cleanups_drop_one_item(self):
        from pycrefine.analysis import normalise_virtual_iterators

        body = [_ins("SWAP", 3, 3, 0), _ins("POP_TOP", None, None, 2),
                _ins("POP_TOP", None, None, 4), _ins("RETURN_VALUE", None, None, 6),
                _ins("POP_EXCEPT", None, None, 8), _ins("POP_TOP", None, None, 10),
                _ins("POP_TOP", None, None, 12), _ins("POP_TOP", None, None, 14),
                _ins("POP_TOP", None, None, 16)]
        out = normalise_virtual_iterators(body)
        self.assertEqual([(i.opname, i.arg) for i in out],
                         [("SWAP", 2), ("POP_TOP", None), ("RETURN_VALUE", None),
                          ("POP_EXCEPT", None), ("POP_TOP", None), ("POP_TOP", None)])

    def test_other_instructions_are_left_alone(self):
        from pycrefine.analysis import normalise_virtual_iterators

        body = [_ins("LOAD_FAST", 0, "xs", 0), _ins("GET_ITER", 0, 0, 2),
                _ins("FOR_ITER", 10, 10, 4), _ins("POP_TOP", None, None, 6)]
        self.assertEqual(normalise_virtual_iterators(body), body)


class TestVirtualIteratorShapes(unittest.TestCase):
    def assert_same(self, source, *calls):
        out = decompile(source)
        ast.parse(out)
        original, rebuilt = _namespace(source), _namespace(out)
        for call in calls:
            self.assertEqual(eval(call, rebuilt), eval(call, copy.deepcopy(original)),  # pylint: disable=eval-used
                             f"{call}\n{out}")
        return out

    def test_comprehensions_round_trip(self):
        self.assert_same("def f(xs):\n    return [x + 1 for x in xs]\n", "f([1, 2])", "f([])")
        self.assert_same("def f(xs):\n    return {x: x + 1 for x in xs}\n", "f([1, 2])")
        self.assert_same("def f(xs):\n    return {x + 1 for x in xs}\n", "f([1, 1, 2])")
        self.assert_same("def f(xs):\n    return [x for x in xs if x > 0]\n", "f([1, -1, 2])")
        self.assert_same("def f(rows):\n    return [y for r in rows for y in r if y]\n",
                         "f([[1, 0], [2]])")

    def test_generator_expressions_round_trip(self):
        out = self.assert_same("def f(xs):\n    return sum(x + 1 for x in xs)\n", "f([1, 2])")
        assert_contains(out, "for x in xs")
        self.assert_same("def f(xs):\n    return list(x for x in xs if x)\n", "f([1, 0, 2])")

    def test_return_and_break_from_loops(self):
        self.assert_same(
            "def f(xs, stop):\n    try:\n        for x in xs:\n            if x == stop:\n"
            "                return x\n    except TypeError:\n        return -1\n    return None\n",
            "f([1, 2], 2)", "f([1], 9)", "f(None, 1)")
        self.assert_same(
            "def f(xs):\n    out = []\n    for x in xs:\n        try:\n"
            "            out.append(10 // x)\n        except ZeroDivisionError as exc:\n"
            "            out.append(str(exc))\n            break\n"
            "    out.append('end')\n    return out\n",
            "f([1, 0, 5])", "f([1, 2])")


if __name__ == "__main__":
    unittest.main()
