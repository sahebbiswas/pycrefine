"""Folded non-finite float constants are spelled as float(...) calls, not bare names (#390)."""
import ast
import math
import unittest

from .test_helpers import decompile


def _namespace(code):
    namespace = {}
    exec(compile(code, "<t>", "exec"), namespace)  # pylint: disable=exec-used
    return namespace


class TestNonfiniteConstants(unittest.TestCase):
    """repr() of inf/-inf/nan is a bare name, so the constant renderer must spell
    non-finite floats (and complex values with a non-finite part) as float()/
    complex() calls, or the reconstructed source raises NameError when run."""

    def assert_rebuilt(self, source):
        out = decompile(source)
        ast.parse(out)
        return out, _namespace(out)["f"]

    def test_positive_infinity(self):
        out, f = self.assert_rebuilt("def f():\n    return 1e308 * 10\n")
        self.assertIn("float('inf')", out)
        self.assertEqual(f(), math.inf)

    def test_negative_infinity_in_tuple(self):
        out, f = self.assert_rebuilt("def f():\n    return (1, -1e308 * 10)\n")
        self.assertIn("float('-inf')", out)
        self.assertEqual(f(), (1, -math.inf))

    def test_nan(self):
        out, f = self.assert_rebuilt("def f():\n    return 1e308 * 10 - 1e308 * 10\n")
        # CPython folds inf - inf to a negative NaN; the sign must survive.
        self.assertIn("float('-nan')", out)
        self.assertTrue(math.isnan(f()))
        self.assertEqual(math.copysign(1.0, f()), -1.0)

    def test_negative_nan_sign_preserved(self):
        # Both NaN signs must survive rendering (folding produces -nan; a
        # .pyc can carry either).
        from pycrefine.instructions import _const_repr  # pylint: disable=import-outside-toplevel
        neg_nan = math.copysign(float("nan"), -1.0)
        self.assertEqual(_const_repr(neg_nan), "float('-nan')")
        rebuilt = eval(_const_repr(neg_nan))  # pylint: disable=eval-used
        self.assertEqual(math.copysign(1.0, rebuilt), -1.0)

    def test_complex_with_infinite_part(self):
        _out, f = self.assert_rebuilt("def f():\n    return 1e308 * 10 + 1j\n")
        self.assertEqual(f(), complex(math.inf, 1.0))

    def test_infinity_as_dict_key(self):
        _out, f = self.assert_rebuilt("def f():\n    return {1e308 * 10: 'a', 2: 'b'}\n")
        self.assertEqual(f(), {math.inf: "a", 2: "b"})

    def test_infinity_in_frozenset(self):
        _out, f = self.assert_rebuilt("def f(x):\n    return x in {1e308 * 10, 1}\n")
        self.assertTrue(f(1))
        self.assertTrue(f(math.inf))
        self.assertFalse(f(2))

    def test_infinity_as_default(self):
        _out, f = self.assert_rebuilt("def f(x=1e308 * 10):\n    return x\n")
        self.assertEqual(f(), math.inf)

    def test_finite_floats_unchanged(self):
        out, f = self.assert_rebuilt("def f():\n    return (1.5, -0.0)\n")
        self.assertIn("(1.5, -0.0)", out)
        self.assertEqual(f(), (1.5, -0.0))


if __name__ == "__main__":
    unittest.main()
