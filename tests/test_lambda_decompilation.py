import ast
import copy
import unittest
import pycrefine

def decompile(src: str) -> str:
    import tempfile, py_compile, os
    with tempfile.NamedTemporaryFile(suffix=".py", mode="w", delete=False) as f:
        f.write(src)
        sp = f.name
    pp = sp + "c"
    py_compile.compile(sp, cfile=pp, doraise=True)
    decompiler = pycrefine.get_decompiler(pp)
    out = decompiler.decompile()
    os.unlink(sp)
    os.unlink(pp)
    return out

class TestLambdaDecompilation(unittest.TestCase):
    def test_lambda_in_re_sub_not_leaked(self):
        # This is the negative case where it used to produce `def <lambda>`
        src = """import re\ndef fix(text):\n    text = re.sub(\n        r"([ \\t]*)([A-Za-z_][A-Za-z0-9_.]*)\\s*=\\s*\\('(func|class)',[^\\n]*",\n        lambda m: (\n            f"{m.group(1)}# <{'genexpr/lambda' if m.group(3) == 'func' else 'class'}"\n            f" \\u2014 not reconstructable>\\n{m.group(1)}{m.group(2)} = None"\n        ),\n        text,\n    )\n"""
        out = decompile(src)
        self.assertNotIn("def <lambda>", out)
        self.assertNotIn("('func'", out)
        self.assertIn("lambda m:", out)
        
    def test_lambda_simple(self):
        src = "a = lambda x: x + 1\n"
        out = decompile(src)
        self.assertNotIn("def <lambda>", out)
        self.assertNotIn("('func'", out)
        self.assertIn("lambda x: x + 1", out)

    def test_lambda_no_args(self):
        src = "a = lambda: 42\n"
        out = decompile(src)
        self.assertNotIn("def <lambda>", out)
        self.assertNotIn("('func'", out)
        self.assertIn("lambda: 42", out)

    def test_lambda_multiline_string_return(self):
        src = "a = lambda m: (\n    f'line1'\n    f'line2'\n)\n"
        out = decompile(src)
        self.assertNotIn("def <lambda>", out)
        self.assertNotIn("('func'", out)
        self.assertIn("lambda m:", out)

    def test_lambda_immediately_called(self):
        src = "a = (lambda x: x + 1)(2)\n"
        out = decompile(src)
        self.assertNotIn("def <lambda>", out)
        self.assertNotIn("('func'", out)
        self.assertIn("(lambda x: x + 1)", out)

    def test_lambda_in_list(self):
        src = "a = [lambda x: x + 1, lambda y: y - 1]\n"
        out = decompile(src)
        self.assertNotIn("def <lambda>", out)
        self.assertNotIn("('func'", out)
        self.assertIn("lambda x: x + 1", out)
        self.assertIn("lambda y: y - 1", out)

    def test_lambda_attribute_access(self):
        src = "a = (lambda x: x + 1).__name__\n"
        out = decompile(src)
        self.assertNotIn("def <lambda>", out)
        self.assertNotIn("('func'", out)
        self.assertIn("(lambda x: x + 1)", out)


class TestLambdaConditionalBody(unittest.TestCase):
    """A conditional expression as a lambda body (#386).

    The body decompiles as an if/return chain; splicing the first return into
    the lambda left the rest stranded as statements (invalid syntax), and an
    ``else None`` arm was dropped outright (silently wrong).
    """

    def assert_same(self, src, *argsets):
        out = decompile(src)
        ast.parse(out)
        original, rebuilt = {}, {}
        exec(compile(src, "<t>", "exec"), original)  # pylint: disable=exec-used
        exec(compile(out, "<t>", "exec"), rebuilt)  # pylint: disable=exec-used
        for args in argsets:
            self.assertEqual(rebuilt["f"](*copy.deepcopy(args)),
                             original["f"](*copy.deepcopy(args)), out)
        return out

    def test_conditional_body(self):
        src = ("def f(x, log):\n"
               "    g = lambda v: 'a' if v else 'b'\n"
               "    return g(x)\n")
        out = self.assert_same(src, (1, []), (0, []))
        self.assertIn("'a' if v else 'b'", out)  # parenthesised except on 3.11

    def test_conditional_sorted_key(self):
        src = ("def f(x, log):\n"
               "    return sorted(x, key=lambda v: -v if v % 2 else v)\n")
        self.assert_same(src, ([3, 2, 5, 4], []), ([], []))

    def test_chained_conditional_body(self):
        # Each input selects a different arm, so a fold that drops the nested
        # conditional ('a' if v < 0 else 'c') fails on v=2.
        src = ("def f(x, log):\n"
               "    g = lambda v: 'a' if v < 0 else 'b' if v > 1 else 'c'\n"
               "    return g(x)\n")
        self.assert_same(src, (-1, []), (2, []), (0, []))

    def test_parenthesised_arm_with_same_else(self):
        # The shared else tail decompiles as a duplicated return (or a nested
        # fallthrough) on most versions; the fold must keep it as the else arm
        # of both conditionals instead of stranding it as statements.
        src = ("def f(x, log):\n"
               "    g = lambda a, b: (1 if b else 2) if a else 2\n"
               "    return g(1, 1), g(1, 0), g(0, 1), g(0, 0)\n")
        self.assert_same(src, (0, []))

    def test_nested_fallthrough_keeps_enclosing_continuation(self):
        # Helper-level: this exact statement shape is what a nested conditional
        # with a shared tail reduces to; the inner missing branch is the
        # enclosing return, not an implicit None.
        from pycrefine.instructions import _lambda_conditional_expression  # pylint: disable=import-outside-toplevel
        body = ("def <lambda>(a, b):\n"
                "    if a:\n"
                "        if b:\n"
                "            return 1\n"
                "    return 2\n")
        expr = _lambda_conditional_expression(body)
        self.assertIsNotNone(expr)
        for a in (0, 1):
            for b in (0, 1):
                self.assertEqual(eval(expr, {"a": a, "b": b}),  # pylint: disable=eval-used
                                 1 if a and b else 2)

    def test_arm_segment_with_leading_parenthesis_is_wrapped(self):
        # Helper-level: "(a + b) if t else c" starts with a parenthesis that
        # groups only the first subexpression; splicing it in unwrapped as an
        # arm or test would capture part of it (or not parse at all).
        from pycrefine.instructions import _lambda_arm_text  # pylint: disable=import-outside-toplevel
        for src in ("return (a + b) if t else c",):
            node = ast.parse(src).body[0].value
            text = _lambda_arm_text(src, node)
            self.assertEqual(text, "((a + b) if t else c)")
            for env in ({"a": 1, "b": 2, "t": 1, "c": 9, "u": 0, "d": 7},
                        {"a": 1, "b": 2, "t": 0, "c": 9, "u": 1, "d": 7},
                        {"a": 1, "b": 2, "t": 0, "c": 9, "u": 0, "d": 7}):
                self.assertEqual(eval(f"{text} if u else d", dict(env)),  # pylint: disable=eval-used
                                 ((env["a"] + env["b"]) if env["t"] else env["c"])
                                 if env["u"] else env["d"])

    def test_parenthesised_conditional_arm(self):
        src = ("def f(x, log):\n"
               "    g = lambda v: ('a' if v else 'b') if v > 1 else 'c'\n"
               "    return g(x)\n")
        self.assert_same(src, (2, []), (1, []), (0, []))

    def test_conditional_inside_larger_expression(self):
        src = ("def f(x, log):\n"
               "    g = lambda v: ('a' if v else 'bb') + '!'\n"
               "    h = lambda v: len('a' if v else 'bb')\n"
               "    return g(x), h(x)\n")
        self.assert_same(src, (1, []), (0, []))

    def test_else_none_arm_is_kept(self):
        src = ("def f(x, log):\n"
               "    g = lambda v: v[0] if v else None\n"
               "    return g(x)\n")
        out = self.assert_same(src, ([7], []), ([], []))
        self.assertIn("else None", out)

    def test_none_arm_and_default_parameter(self):
        src = ("def f(x, log):\n"
               "    g = lambda v=1: None if v else 'b'\n"
               "    return g(x), g()\n")
        self.assert_same(src, (1, []), (0, []))

    def test_immediately_called_conditional_lambda(self):
        src = ("def f(x, log):\n"
               "    return (lambda v: 'a' if v else 'b')(x)\n")
        self.assert_same(src, (1, []), (0, []))

    def test_lambda_arm_stays_parenthesised(self):
        src = ("def f(x, log):\n"
               "    g = lambda v: (lambda: 1) if v else (lambda: 2)\n"
               "    return g(x)()\n")
        self.assert_same(src, (1, []), (0, []))
