"""3.15's extended LOAD_COMMON_CONSTANT table (#414).

3.15 loads ``None``, ``''``, ``True``, ``False`` and ``-1`` with
``LOAD_COMMON_CONSTANT`` where 3.14 wrote ``LOAD_CONST``, and adds ``list``
and ``set`` to the builtin entries. The literal entries are normalised to a
synthetic ``LOAD_CONST`` so the with/try prescans that pattern-match
``LOAD_CONST None`` keep firing. These shapes decompile the same way on
every version; on 3.15 they failed before the normalisation (the ``with``
repro came out as ``fh = open('a')(open('a'))``).
"""
import sys
import unittest

from pycrefine.instructions import BytecodeInstruction
from .test_helpers import assert_contains, decompile


def _ins(opname, arg, argval, offset=0):
    return BytecodeInstruction(80, opname, arg, argval, offset, 3, False)


class TestNormaliseCommonConstants(unittest.TestCase):
    def test_literal_entries_become_load_const(self):
        from pycrefine.analysis import normalise_common_constants

        body = [_ins("LOAD_COMMON_CONSTANT", 7, None, 0),
                _ins("LOAD_COMMON_CONSTANT", 8, "", 2),
                _ins("LOAD_COMMON_CONSTANT", 9, True, 4),
                _ins("LOAD_COMMON_CONSTANT", 10, False, 6),
                _ins("LOAD_COMMON_CONSTANT", 11, -1, 8)]
        out = normalise_common_constants(body)
        self.assertEqual([(i.opname, i.arg, i.argval, i.offset) for i in out],
                         [("LOAD_CONST", None, None, 0), ("LOAD_CONST", None, "", 2),
                          ("LOAD_CONST", None, True, 4), ("LOAD_CONST", None, False, 6),
                          ("LOAD_CONST", None, -1, 8)])

    def test_builtin_entries_and_other_instructions_are_left_alone(self):
        from pycrefine.analysis import normalise_common_constants

        body = [_ins("LOAD_COMMON_CONSTANT", 4, any, 0),
                _ins("LOAD_COMMON_CONSTANT", 5, list, 2),
                _ins("LOAD_COMMON_CONSTANT", 6, set, 4),
                _ins("LOAD_FAST", 0, "x", 6)]
        self.assertEqual(normalise_common_constants(body), body)

    def test_the_input_is_left_alone(self):
        from pycrefine.analysis import normalise_common_constants

        body = [_ins("LOAD_COMMON_CONSTANT", 7, None)]
        normalise_common_constants(body)
        self.assertEqual(body[0].opname, "LOAD_COMMON_CONSTANT")


class TestCommonConstantShapes(unittest.TestCase):
    def test_with_block_round_trips(self):
        out = decompile("def f():\n    with open('a') as fh:\n        return fh.read()\n")
        assert_contains(out, "with open('a') as fh:", "return fh.read()")
        self.assertNotIn("(None, None, None)", out)

    def test_try_except_finally_round_trips(self):
        out = decompile(
            "def t():\n    try:\n        x = 1\n    except ValueError:\n        x = 2\n"
            "    finally:\n        y = 3\n    return x, y\n")
        assert_contains(out, "try:", "except ValueError:", "finally:", "return (x, y)")

    def test_literal_values_round_trip(self):
        out = decompile("def g():\n    return None, True, False, '', -1\n")
        assert_contains(out, "return (None, True, False, '', -1)")

    def test_import_fromlist_round_trips(self):
        out = decompile("def h():\n    import os.path\n    from os import path\n    return os, path\n")
        assert_contains(out, "import os.path", "from os import path")

    @unittest.skipUnless(sys.version_info[:2] in ((3, 14), (3, 15)),
                         "LOAD_COMMON_CONSTANT table of 3.14/3.15")
    def test_common_constant_names_match_cpython(self):
        import opcode

        from pycrefine.analysis import COMMON_CONSTANT_NAMES, COMMON_CONSTANT_VALUES

        table = getattr(opcode, "_common_constants", ())
        names = [getattr(c, "__name__", None) for c in table]
        self.assertEqual(tuple(names[:len(COMMON_CONSTANT_NAMES)]),
                         COMMON_CONSTANT_NAMES[:len(names)])
        if sys.version_info[:2] == (3, 15):
            self.assertEqual(len(table), 12)
            for index, value in COMMON_CONSTANT_VALUES.items():
                if value is None or isinstance(value, bool):
                    self.assertIs(table[index], value)
                else:
                    self.assertEqual(table[index], value)


if __name__ == "__main__":
    unittest.main()
