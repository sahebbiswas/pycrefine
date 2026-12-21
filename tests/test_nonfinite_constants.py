"""Folded non-finite float constants are spelled executably, not as bare names (#390)."""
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
    infinities as 1e400/-1e400 literals and NaN (and complex values with a
    non-finite part) as float()/complex() calls, or the reconstructed source
    raises NameError when run."""

    def assert_rebuilt(self, source):
        out = decompile(source)
        ast.parse(out)
        return out, _namespace(out)["f"]

    def test_positive_infinity(self):
        out, f = self.assert_rebuilt("def f():\n    return 1e308 * 10\n")
        self.assertIn("return 1e400", out)
        self.assertNotIn("float('inf')", out)
        self.assertEqual(f(), math.inf)

    def test_negative_infinity_in_tuple(self):
        out, f = self.assert_rebuilt("def f():\n    return (1, -1e308 * 10)\n")
        self.assertIn("(1, -1e400)", out)
        self.assertNotIn("float('-inf')", out)
        self.assertEqual(f(), (1, -math.inf))

    def test_infinity_does_not_resolve_float_through_user_binding(self):
        # The literal spelling needs no builtin name, so a parameter called
        # float cannot hijack (or break) the reconstructed constant.
        out, f = self.assert_rebuilt("def f(float, inf):\n    return 1e400\n")
        self.assertIn("return 1e400", out)
        self.assertNotIn("float('inf')", out)
        self.assertEqual(f(None, math.inf), math.inf)

    def test_nan(self):
        source = "def f():\n    return 1e308 * 10 - 1e308 * 10\n"
        # The sign CPython folds inf - inf to is host-dependent, so derive the
        # expectation from this host's folded constant; whatever sign it has,
        # the spelling must preserve it.
        code = compile(source, "<t>", "exec")
        func = next(c for c in code.co_consts if hasattr(c, "co_consts"))
        folded = [c for c in func.co_consts if isinstance(c, float) and math.isnan(c)]
        self.assertEqual(len(folded), 1)
        sign = math.copysign(1.0, folded[0])
        out, f = self.assert_rebuilt(source)
        self.assertIn("float('-nan')" if sign < 0 else "float('nan')", out)
        self.assertTrue(math.isnan(f()))
        self.assertEqual(math.copysign(1.0, f()), sign)

    def test_negative_nan_sign_preserved(self):
        # Both NaN signs must survive rendering (folding produces -nan; a
        # .pyc can carry either).
        from pycrefine.instructions import _const_repr  # pylint: disable=import-outside-toplevel
        neg_nan = math.copysign(float("nan"), -1.0)
        self.assertEqual(_const_repr(neg_nan), "float('-nan')")
        rebuilt = eval(_const_repr(neg_nan))  # pylint: disable=eval-used
        self.assertEqual(math.copysign(1.0, rebuilt), -1.0)

    def test_complex_with_infinite_part(self):
        out, f = self.assert_rebuilt("def f():\n    return 1e308 * 10 + 1j\n")
        self.assertIn("complex(1e400, 1.0)", out)
        self.assertEqual(f(), complex(math.inf, 1.0))

    def test_infinity_as_dict_key(self):
        out, f = self.assert_rebuilt("def f():\n    return {1e308 * 10: 'a', 2: 'b'}\n")
        self.assertIn("{1e400: 'a', 2: 'b'}", out)
        self.assertEqual(f(), {math.inf: "a", 2: "b"})

    def test_complex_infinity_as_dict_key(self):
        # The key tuple is not literal-evaluable, so this also pins that the
        # ast fallback keeps the rendered 1e400 spelling (ast.unparse would
        # respell it 1e309).
        out, f = self.assert_rebuilt("def f():\n    return {1e308 * 10 + 1j: 'a', 2: 'b'}\n")
        self.assertIn("{complex(1e400, 1.0): 'a', 2: 'b'}", out)
        self.assertEqual(f(), {complex(math.inf, 1.0): "a", 2: "b"})

    def test_infinity_in_frozenset(self):
        out, f = self.assert_rebuilt("def f(x):\n    return x in {1e308 * 10, 1}\n")
        self.assertIn("frozenset({1, 1e400})", out)
        self.assertTrue(f(1))
        self.assertTrue(f(math.inf))
        self.assertFalse(f(2))

    def test_infinity_as_default(self):
        out, f = self.assert_rebuilt("def f(x=1e308 * 10):\n    return x\n")
        self.assertIn("def f(x=1e400):", out)
        self.assertEqual(f(), math.inf)

    def test_finite_floats_unchanged(self):
        out, f = self.assert_rebuilt("def f():\n    return (1.5, -0.0)\n")
        self.assertIn("(1.5, -0.0)", out)
        self.assertEqual(f(), (1.5, -0.0))


if __name__ == "__main__":
    unittest.main()
