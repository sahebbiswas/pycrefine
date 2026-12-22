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
        src = ("def f(x, log):\n"
               "    g = lambda v: 'a' if v else 'b' if v > 1 else 'c'\n"
               "    return g(x)\n")
        self.assert_same(src, (1, []), (2, []), (0, []))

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
