"""The `else` clause of a `try` statement stays out of the protected body (#158, #162, #383)."""
import ast
import copy
import sys
import unittest

from .test_helpers import decompile


def _namespace(code):
    namespace = {}
    exec(compile(code, "<t>", "exec"), namespace)  # pylint: disable=exec-used
    return namespace


@unittest.skipIf(sys.version_info < (3, 11), "3.9 and 3.10 try/except is tracked separately")
class TestTryElse(unittest.TestCase):

    def assert_same_results(self, source, *calls):
        out = decompile(source)
        ast.parse(out)
        original, rebuilt = _namespace(source), _namespace(out)
        for call in calls:
            self.assertEqual(eval(call, rebuilt), eval(call, original), f"{call}\n{out}")  # pylint: disable=eval-used
        return out

    def test_error_in_else_is_not_caught(self):
        """An exception raised in the `else` clause must not reach the handler."""
        src = ("def t(f, g):\n    try:\n        f()\n    except KeyError:\n        return 'caught'\n"
               "    else:\n        g()\n    return 'done'\n"
               "def boom():\n    raise KeyError('x')\n"
               "def ok():\n    return None\n"
               "def run(f, g):\n    try:\n        return t(f, g)\n    except KeyError:\n        return 'escaped'\n")
        out = self.assert_same_results(src, "run(ok, ok)", "run(boom, ok)", "run(ok, boom)")
        if sys.version_info >= (3, 11):
            self.assertIn("else:", out)

    def test_else_then_more_code(self):
        src = ("def t(f, g, o):\n    try:\n        f()\n    except KeyError:\n        o.append('h')\n"
               "    else:\n        g()\n        o.append('e')\n    o.append('after')\n    return o\n"
               "def boom():\n    raise KeyError\n"
               "def ok():\n    pass\n")
        self.assert_same_results(src, "t(ok, ok, [])", "t(boom, ok, [])")

    def test_else_returns(self):
        src = ("def t(f, g):\n    try:\n        f()\n    except KeyError:\n        pass\n"
               "    else:\n        return g()\n    return 5\n"
               "def boom():\n    raise KeyError\n")
        self.assert_same_results(src, "t(lambda: 0, lambda: 7)", "t(boom, lambda: 7)")

    def test_store_in_body_then_else(self):
        src = ("def t(f, g):\n    try:\n        a = f()\n    except KeyError:\n        a = 0\n"
               "    else:\n        g(a)\n    return a\n"
               "def boom():\n    raise KeyError\n")
        self.assert_same_results(src, "t(lambda: 3, lambda a: None)", "t(boom, lambda a: None)")

    def test_two_handlers_and_finally(self):
        src = ("def t(f, g, o):\n    try:\n        f()\n    except KeyError:\n        o.append('k')\n"
               "    except ValueError:\n        o.append('v')\n    else:\n        g()\n"
               "        o.append('e')\n    finally:\n        o.append('f')\n    return o\n"
               "def k():\n    raise KeyError\n"
               "def v():\n    raise ValueError\n"
               "def ok():\n    pass\n")
        self.assert_same_results(src, "t(k, ok, [])", "t(v, ok, [])", "t(ok, ok, [])")

    def test_else_in_loop(self):
        src = ("def t(xs, o):\n    for x in xs:\n        try:\n            int(x)\n        except ValueError:\n"
               "            o.append('bad')\n            continue\n        else:\n            o.append(x)\n    return o\n")
        self.assert_same_results(src, "t(['1', 'a', '2'], [])")

    def assert_same_log(self, source, *args_list, expect_else=True):
        """Original and rebuilt `f(x, log)` agree, on independent deep copies of the arguments."""
        out = decompile(source)
        ast.parse(out)
        original, rebuilt = _namespace(source), _namespace(out)
        for args in args_list:
            outcomes = []
            for function in (rebuilt["f"], original["f"]):
                log = []
                try:
                    outcomes.append(("value", function(*copy.deepcopy(args), log), log))
                except Exception as exc:  # pylint: disable=broad-except
                    outcomes.append(("raised", type(exc).__name__, log))
            self.assertEqual(outcomes[0], outcomes[1], f"{args}\n{out}")
        if expect_else:
            self.assertIn("else:", out)
        return out

    def test_else_in_loop_with_conditional_return_in_try(self):
        """#383: the else body was emitted unconditionally after the except clause."""
        src = ("def f(x, log):\n    for i in range(3):\n        try:\n"
               "            if i == 1:\n                raise ValueError()\n"
               "            if i == 2:\n                return 'ret'\n"
               "            log.append(('try', i))\n"
               "        except ValueError:\n            log.append(('except', i))\n"
               "        else:\n            log.append(('else', i))\n"
               "        log.append(('after', i))\n    return 'done'\n")
        self.assert_same_log(src, (0,))

    def test_else_in_loop_handler_falls_through(self):
        """No exit at all: the loop exit jump landing past the clause hid the else (#383)."""
        src = ("def f(x, log):\n    for i in range(3):\n        try:\n"
               "            if i == 1:\n                raise ValueError()\n"
               "            log.append(('try', i))\n"
               "        except ValueError:\n            log.append(('except', i))\n"
               "        else:\n            log.append(('else', i))\n"
               "        log.append(('after', i))\n    return 'done'\n")
        self.assert_same_log(src, (0,))

    def test_else_in_loop_with_exits_in_else(self):
        for exit_ in ("return 'ret'", "break", "continue"):
            with self.subTest(exit=exit_):
                src = ("def f(x, log):\n    for i in range(3):\n        try:\n"
                       "            if i == 1:\n                raise ValueError()\n"
                       "            log.append(('try', i))\n"
                       "        except ValueError:\n            log.append(('except', i))\n"
                       f"        else:\n            if i == 2:\n                {exit_}\n"
                       "            log.append(('else', i))\n"
                       "        log.append(('after', i))\n"
                       "    log.append(('end', i))\n    return 'done'\n")
                self.assert_same_log(src, (0,))

    def test_else_in_loop_handler_leaves(self):
        # A handler that breaks makes the else clause redundant in the output (the
        # except path never reaches it), and it is not written; behaviour still matches.
        for exit_ in ("continue", "break", "return 'caught'"):
            with self.subTest(exit=exit_):
                src = ("def f(x, log):\n    for i in range(3):\n        try:\n"
                       "            if i == 1:\n                raise ValueError()\n"
                       "            log.append(('try', i))\n"
                       "        except ValueError:\n            log.append(('except', i))\n"
                       f"            {exit_}\n"
                       "        else:\n            log.append(('else', i))\n"
                       "        log.append(('after', i))\n"
                       "    log.append(('end', i))\n    return 'done'\n")
                self.assert_same_log(src, (0,), expect_else=exit_ != "break")

    def test_else_break_past_loop_else(self):
        """A break in the else clause jumps past the loop's own else clause.

        The FOR_ITER target is the loop-else clause, not the break destination,
        so the break was lost and the loop-else ran anyway.
        """
        src = ("def f(xs, stop, log):\n    for x in xs:\n        try:\n            int(x)\n"
               "        except ValueError:\n            log.append('caught')\n"
               "        else:\n            if stop:\n                break\n"
               "            log.append('else')\n"
               "        log.append('after')\n    else:\n        log.append('exhausted')\n"
               "    log.append('done')\n    return log\n")
        self.assert_same_log(src, ([1], True), ([1], False), (['a'], True),
                             ([], True), (['a', 1], True))

    @unittest.skipIf(sys.version_info >= (3, 14),
                     "3.14 does not set this else clause aside at all (pre-existing, also on main)")
    def test_else_break_out_of_inner_while(self):
        """A break out of an inner while at the tail of a for body is threaded
        to the for head; it must not be rebuilt as a continue of the while."""
        src = ("def f(xs, stop, log):\n    for x in xs:\n        n = 0\n"
               "        while n < 2:\n            n += 1\n            try:\n"
               "                log.append(n)\n                int(x)\n"
               "            except ValueError:\n                log.append('caught')\n"
               "            else:\n                if stop:\n                    break\n"
               "                log.append('else')\n    return log\n")
        self.assert_same_log(src, ([1], True), ([1], False), (['a'], True))

    def test_else_if_else_in_inverted_guard_while(self):
        """An if/else at the tail of the else clause is not a break.

        An inner while that ends an outer loop body has an inverted guard:
        it jumps into the body, so its target is not the loop exit. Using
        that target as the bound for break destinations collected the
        if/else jump to the code after the try as a break destination,
        and the jump was rebuilt as a spurious `break` (3.13+).
        """
        # 3.12 does not set this else clause aside at all (pre-existing);
        # the behaviour still has to match.
        expect_else = sys.version_info[:2] != (3, 12)
        src = ("def f(xs, log):\n    for x in xs:\n        n = x\n"
               "        while n > 0:\n            n -= 1\n"
               "            try:\n                int('1')\n"
               "            except ValueError:\n                log.append('bad')\n"
               "            else:\n                if n == 1:\n"
               "                    log.append('one')\n"
               "                else:\n                    log.append('other')\n"
               "            log.append(n)\n    return log\n")
        self.assert_same_log(src, ([3, 2],), ([1],), ([],), expect_else=expect_else)
        src = ("def f(xs, log):\n    i = 0\n    while i < len(xs):\n"
               "        n = xs[i]\n        i += 1\n"
               "        while n > 0:\n            n -= 1\n"
               "            try:\n                int('1')\n"
               "            except ValueError:\n                log.append('bad')\n"
               "            else:\n                if n == 1:\n"
               "                    log.append('one')\n"
               "                else:\n                    log.append('other')\n"
               "            log.append(n)\n    return log\n")
        self.assert_same_log(src, ([3, 2],), ([1],), ([],), expect_else=expect_else)

    def test_else_real_break_in_inner_while_still_breaks(self):
        """Limiting break destinations must not lose a real break in the else."""
        src = ("def f(xs, log):\n    for x in xs:\n        n = x\n"
               "        while n > 0:\n            n -= 1\n"
               "            try:\n                int('1')\n"
               "            except ValueError:\n                log.append('bad')\n"
               "            else:\n                if n == 1:\n"
               "                    break\n"
               "                log.append('other')\n"
               "            log.append(n)\n"
               "        log.append('after')\n    return log\n")
        self.assert_same_log(src, ([3, 2],), ([1],), ([],))

    def test_else_under_enclosing_if(self):
        """The enclosing `if` jump landing past the clause hid the else the same way (#383)."""
        src = ("def f(x, log):\n    if x:\n        try:\n"
               "            if x == 1:\n                raise ValueError()\n"
               "            log.append(('try', x))\n"
               "        except ValueError:\n            log.append(('except', x))\n"
               "        else:\n            log.append(('else', x))\n"
               "        log.append(('after', x))\n    return 'done'\n")
        self.assert_same_log(src, (0,), (1,), (2,))

    def test_try_without_else_is_unchanged(self):
        src = ("def t(f):\n    try:\n        f()\n    except KeyError:\n        return 1\n    return 2\n"
               "def boom():\n    raise KeyError\n")
        self.assert_same_results(src, "t(lambda: 0)", "t(boom)")


if __name__ == "__main__":
    unittest.main()
