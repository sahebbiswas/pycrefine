"""The exits of a `try` body (POP_BLOCK on 3.9 and 3.10): continue, break and return from a loop inside a `try`.

Each shape is decompiled and run against the original, on every Python the suite runs on.
"""
import ast
import copy
import sys
import unittest

from .test_helpers import decompile


def _outcome(function, args):
    try:
        return ("value", function(*args))
    except Exception as exc:  # pylint: disable=broad-except
        return ("raised", type(exc).__name__)


def _namespace(code):
    namespace = {}
    exec(compile(code, "<t>", "exec"), namespace)  # pylint: disable=exec-used
    return namespace


class _FlakyLen:
    """Sized once, then TypeError; subscripting raises IndexError.

    Reaches a `len(xs)` handler nested in a clause: the first length
    check succeeds, `xs[0]` takes the IndexError clause, and the
    clause's own length check raises the TypeError it handles (#451).
    """

    def __init__(self):
        self.calls = 0

    def __len__(self):
        self.calls += 1
        if self.calls > 1:
            raise TypeError
        return 1

    def __getitem__(self, index):
        raise IndexError


class TestTryExits(unittest.TestCase):

    def assert_same(self, body, *calls):
        source = "def f(xs, stop):\n" + body
        out = decompile(source)
        ast.parse(out)
        original, rebuilt = _namespace(source), _namespace(out)
        for args in calls:
            # Deep copies: sharing args would let the rebuilt call mutate the
            # original's input, and a body returning xs would compare xs to itself.
            self.assertEqual(_outcome(rebuilt["f"], copy.deepcopy(args)), _outcome(original["f"], copy.deepcopy(args)), f"{args}\n{out}")
        return out

    def test_continue_in_a_try(self):
        self.assert_same("    out = []\n    for x in xs:\n        try:\n            if x == stop:\n                continue\n"
                         "            out.append(10 // x)\n        except ZeroDivisionError:\n            out.append(-1)\n    return out\n",
                         ([1, 2, 0, 5], 2), ([0], 9))

    def test_break_in_a_try(self):
        self.assert_same("    out = []\n    for x in xs:\n        try:\n            if x == stop:\n                break\n"
                         "            out.append(10 // x)\n        except ZeroDivisionError:\n            out.append(-1)\n    return out\n",
                         ([1, 2, 0, 5], 2), ([1, 0, 3], 9))

    def test_try_else_and_finally(self):
        self.assert_same("    out = []\n    try:\n        out.append(10 // stop)\n    except ZeroDivisionError:\n"
                         "        out.append('zero')\n    else:\n        out.append('else')\n    finally:\n"
                         "        out.append('finally')\n    return out\n", ([], 2), ([], 0))

    def test_except_clauses_of_every_shape(self):
        body = ("    out = []\n    try:\n        out.append(10 // stop)\n        out.append(xs[stop])\n"
                "    except ZeroDivisionError as err:\n        out.append(type(err).__name__)\n"
                "    except (IndexError, KeyError):\n        out.append('index')\n    return out\n")
        self.assert_same(body, ([1, 2], 0), ([1, 2], 5), ([1, 2], 1), (None, 1))

    def test_a_bare_except(self):
        self.assert_same("    out = []\n    try:\n        out.append(xs[stop])\n    except:\n        out.append('other')\n"
                         "    return out\n", ([1, 2], 1), ([1, 2], 5), (None, 1))

    def test_try_finally_in_a_loop(self):
        self.assert_same("    out = []\n    for x in xs:\n        try:\n            if x == stop:\n                continue\n"
                         "            out.append(x)\n        finally:\n            out.append('f')\n    return out\n",
                         ([1, 2, 3], 2), ([], 0))

    def test_handler_that_returns_or_raises(self):
        body = ("    try:\n        return 10 // stop\n    except ZeroDivisionError:\n        return -1\n")
        self.assert_same(body, ([], 2), ([], 0))
        self.assert_same("    try:\n        return xs[stop]\n    except IndexError as err:\n        raise ValueError('no') from err\n",
                         ([1, 2], 1), ([1, 2], 7))

    def _clause(self, middle, tail="        out.append('end')\n"):
        return ("    out = []\n    for x in xs:\n        try:\n            out.append(10 // x)\n"
                "        except ZeroDivisionError:\n" + middle + tail + "    return out\n")

    def test_if_ending_in_continue_inside_an_except_clause(self):
        calls = (([1, 2, 5], 0), ([0, 1, 0, 2], 0), ([0, 0], 0), ([], 0), ([0, 5, 0], 0))
        self.assert_same(self._clause("            if len(out) > 1:\n                continue\n"
                                      "            out.append('z')\n            continue\n"), *calls)
        self.assert_same(self._clause("            if len(out) > 1:\n                continue\n"
                                      "            out.append('z')\n"), *calls)
        self.assert_same(self._clause("            if len(out) > 1:\n                continue\n"
                                      "            if len(out) > 0:\n                continue\n"
                                      "            out.append('z')\n            continue\n"), *calls)

    def test_if_ending_in_break_or_return_inside_an_except_clause(self):
        calls = (([1, 2, 5], 0), ([0, 1, 0, 2], 0), ([0, 0], 0), ([], 0), ([0, 5, 0], 0))
        for exit_ in ("break", "return out"):
            self.assert_same(self._clause("            if len(out) > 1:\n                " + exit_ + "\n"
                                          "            out.append('z')\n            continue\n"), *calls)

    def test_continue_ending_an_if_followed_by_another_handler(self):
        self.assert_same("    out = []\n    for x in xs:\n        try:\n            out.append(10 // x)\n"
                         "        except ZeroDivisionError:\n            if len(out) > 1:\n                continue\n"
                         "            out.append('z')\n            continue\n        except ValueError:\n            break\n"
                         "        out.append('end')\n    return out\n", ([1, 2, 5], 0), ([0, 1, 0, 2], 0), ([0, 0], 0))

    def test_if_ending_in_break_out_of_an_inner_loop_inside_an_except_clause(self):
        self.assert_same("    out = []\n    n = 0\n    while n < 3:\n        n += 1\n        m = 0\n        while m < 2:\n            m += 1\n"
                         "            try:\n                out.append(10 // xs[m - 1])\n            except ZeroDivisionError:\n"
                         "                if len(out) > 1:\n                    break\n                out.append('z')\n                continue\n"
                         "            out.append('end')\n        out.append('e')\n    return out\n",
                         ([1, 2, 5], 0), ([0, 1, 0, 2], 0), ([0, 0], 0), ([0, 0, 0], 0))

    def test_if_ending_in_break_when_the_inner_loop_ends_the_outer_body(self):
        head = ("    out = []\n    n = 0\n    while n < 3:\n        n += 1\n        m = 0\n        while m < 2:\n            m += 1\n"
                "            try:\n                out.append(10 // xs[m - 1])\n            except ZeroDivisionError:\n"
                "                if len(out) > 1:\n                    break\n                out.append('z')\n")
        calls = (([1, 2, 5], 0), ([0, 1, 0, 2], 0), ([0, 0], 0), ([0, 0, 0], 0), ([2, 0], 0))
        self.assert_same(head + "                continue\n            out.append('end')\n    return out\n", *calls)
        self.assert_same(head + "    return out\n", *calls)

    def test_if_ending_in_break_when_a_while_ends_a_for_body(self):
        # The break is threaded straight to the FOR_ITER head; it is not a continue.
        self.assert_same("    out = []\n    for n in range(3):\n        m = 0\n        while m < 2:\n            m += 1\n"
                         "            try:\n                out.append(10 // xs[m - 1])\n            except ZeroDivisionError:\n"
                         "                if len(out) > 1:\n                    break\n                out.append('z')\n                continue\n"
                         "            out.append('end')\n    return out\n",
                         ([1, 2, 5], 0), ([0, 1, 0, 2], 0), ([0, 0], 0), ([0, 0, 0], 0))

    def test_early_continue_before_a_try_that_ends_the_body(self):
        # No closing back-edge: the body ends in the try/except, so the
        # handler's `continue` is the loop's end, not the early `continue`.
        self.assert_same("    m = 0\n    while m < 3:\n        m += 1\n"
                         "        if m == 1:\n            continue\n"
                         "        try:\n            return xs[0]\n"
                         "        except IndexError:\n"
                         "            if m > 1:\n                break\n"
                         "            continue\n    return 0\n",
                         ([5], 0), ([], 0))

    def test_try_ending_a_while_condition_body(self):
        # The try is the last statement of the body and ends in `break`:
        # its handlers belong where the loop ends, not after the code
        # that follows the loop.
        self.assert_same("    out = []\n    m = 0\n    while m < 3:\n"
                         "        try:\n            m += 1\n"
                         "            if m == 1:\n                raise IndexError\n"
                         "            out.append(m)\n"
                         "            if m > 0:\n                break\n"
                         "        except IndexError:\n            continue\n"
                         "    out.append('end')\n    return out\n",
                         ([5], 0), ([], 0))

    def test_handler_break_in_a_while_true_opening_with_a_try(self):
        self.assert_same("    out = []\n    for n in range(2):\n        m = 0\n"
                         "        while True:\n            try:\n                m += 1\n"
                         "                if m == 1:\n                    raise IndexError\n"
                         "                out.append(m)\n"
                         "                if m > 0:\n                    break\n"
                         "            except IndexError:\n                break\n"
                         "        out.append('end')\n    return out\n",
                         ([5], 0), ([], 0))

    def test_statement_before_an_early_continue_before_a_try(self):
        # The `continue` ends an `if` with a statement in it, and the body
        # goes on into the try/except: it is not the loop's closing edge.
        self.assert_same("    m = 0\n    while m < 3:\n        m += 1\n"
                         "        if m == 1:\n            m += 10\n            continue\n"
                         "        try:\n            return xs[0]\n"
                         "        except IndexError:\n"
                         "            if m > 1:\n                break\n"
                         "            continue\n    return 0\n",
                         ([5], 0), ([], 0))

    def test_continue_in_the_else_before_a_try(self):
        self.assert_same("    m = 0\n    while m < 3:\n        m += 1\n"
                         "        if m != 1:\n"
                         "            try:\n                return xs[0]\n"
                         "            except IndexError:\n"
                         "                if m > 1:\n                    break\n"
                         "                continue\n"
                         "        else:\n            continue\n    return 0\n",
                         ([5], 0), ([], 0))

    def test_handler_continue_in_a_while_true_opening_with_a_try(self):
        # The loop is recorded under both NOP heads (the `while True:` and
        # the `try`); the handler's `continue` to the first is not a
        # threaded `break` out of the second.
        self.assert_same("    out = []\n    for n in range(2):\n        m = 0\n"
                         "        while True:\n            try:\n                m += 1\n"
                         "                if m == 1:\n                    raise IndexError\n"
                         "                out.append(m)\n"
                         "                if m > 0:\n                    break\n"
                         "            except IndexError:\n                continue\n"
                         "        out.append('end')\n    return out\n",
                         ([], 0))

    def test_nested_while_true_loops_are_not_one_loop(self):
        # Only trivial ops separate the two loop heads, as they separate
        # the twin heads of a `while True:` opening with a `try`; without
        # a try the heads are distinct nested loops, and merging them
        # loses the inner `break` (#444, #449).
        # The `pop` bounds the merged-loop output, which would otherwise
        # append for ever instead of failing the comparison.
        self.assert_same("    out = []\n    m = 0\n    while True:\n        pass\n"
                         "        while True:\n            m += 1\n"
                         "            out.append(xs.pop())\n"
                         "            if m >= 2:\n                break\n"
                         "        if stop:\n            break\n"
                         "        stop = 1\n    out.append('end')\n    return out\n",
                         ([1, 2, 3, 4, 5], 0), ([1, 2, 3], 1))

    def test_nested_while_true_opening_with_a_try_is_not_one_loop(self):
        # The inner loop opens with a `try`, so its `try` NOP follows the
        # outer head with only trivial ops between, and the inner loop
        # NOP between them is not a registered head: the heads are two
        # loops, not the twin heads of one `while True:` opening with a
        # `try`, and merging them loses the inner `break`s (#444). The
        # counter bounds the merged-loop output, which would otherwise
        # pop for ever (#449).
        self.assert_same("    out = []\n    m = 0\n    while True:\n        pass\n"
                         "        while True:\n"
                         "            try:\n"
                         "                m += 1\n"
                         "                if m > 10:\n"
                         "                    return out\n"
                         "                out.append(xs.pop())\n"
                         "                if xs:\n"
                         "                    break\n"
                         "            except IndexError:\n"
                         "                break\n"
                         "        if stop:\n            break\n"
                         "        stop = 1\n    out.append('end')\n    return out\n",
                         ([1, 2, 3, 4], 0), ([1, 2, 3], 1), ([], 0))

    def test_nested_while_true_opening_with_a_try_without_a_pass(self):
        # Without the `pass`, the outer closing back-edge targets the
        # inner loop NOP directly and the outer head is never
        # registered, so the two loops merged on 3.9-3.13 and the
        # handler `continue` rendered as a `break` (#449). The counter
        # bounds the merged-loop output.
        self.assert_same("    out = []\n    m = 0\n    while True:\n"
                         "        while True:\n"
                         "            try:\n"
                         "                m += 1\n"
                         "                if m > 10:\n"
                         "                    return out\n"
                         "                out.append(xs.pop())\n"
                         "                if xs:\n"
                         "                    break\n"
                         "            except IndexError:\n"
                         "                continue\n"
                         "        if stop:\n            break\n"
                         "        stop = 1\n    out.append('end')\n    return out\n",
                         ([1, 2, 3, 4], 0), ([1, 2, 3], 1), ([], 0))

    def test_pass_before_a_try_in_a_while_true_with_a_tail(self):
        # The leading `pass` NOP registers as a second head, so the
        # handler `continue` is misread as a threaded `break` (3.10/3.11)
        # or the tail after the try is swallowed by it (3.12-3.15) (#449).
        # 3.9 is correct.
        self.assert_same("    out = []\n    while True:\n        pass\n"
                         "        try:\n"
                         "            out.append(xs.pop())\n"
                         "            if xs:\n"
                         "                break\n"
                         "        except IndexError:\n"
                         "            xs.extend([7, 8])\n"
                         "            continue\n"
                         "        out.append('t')\n"
                         "    out.append('end')\n    return out\n",
                         ([], 0), ([1, 2, 3, 4], 0), ([1], 0))

    def test_statement_after_a_try_in_a_while_true(self):
        # A statement after the try, before the closing back-edge: on
        # 3.14/3.15 the tail and the code after the loop are emitted
        # inside the try, so the `break` skips both (#449). 3.9-3.13
        # are correct.
        self.assert_same("    out = []\n    while True:\n"
                         "        try:\n"
                         "            out.append(xs.pop())\n"
                         "            if xs:\n"
                         "                break\n"
                         "        except IndexError:\n"
                         "            continue\n"
                         "        out.append('tail')\n"
                         "    out.append('end')\n    return out\n",
                         ([1, 2, 3], 0), ([1, 2], 0))

    def test_statement_before_a_try_in_a_while_true_handler_continue(self):
        # A statement before the try registers the loop under its NOP and
        # its first body instruction; the handler `continue` targets the
        # NOP and must not render as a `break` (#444).
        self.assert_same("    n = 0\n    while True:\n"
                         "        n += 1\n"
                         "        if n > 20:\n"
                         "            return n\n"
                         "        try:\n"
                         "            xs.append(10 // (n % 3))\n"
                         "        except ZeroDivisionError:\n"
                         "            continue\n",
                         ([], 0), ([1], 0))

    def test_long_for_body_with_a_try_ending_in_a_break(self):
        # A long `for` body registers the FOR_ITER's EXTENDED_ARG prefix
        # as a head; it is the enclosing `for`, not an inner `while`, so
        # the code after the loop stays outside it (#444).
        self.assert_same("    out = []\n    for x in xs:\n"
                         "        if x < 0:\n"
                         "            continue\n"
                         "        try:\n"
                         "            out.append(0); out.append(1); out.append(2); out.append(3)\n"
                         "            out.append(4); out.append(5); out.append(6); out.append(7)\n"
                         "            out.append(10 // x)\n"
                         "            if x % 2:\n"
                         "                break\n"
                         "            out.append('last')\n"
                         "        except ZeroDivisionError:\n"
                         "            out.append('zero')\n"
                         "    out.append('end')\n    return out\n",
                         ([], 0), ([1], 0), ([0, 2], 0), ([-1, 3], 0))

    def test_statement_after_a_try_with_a_comparison_break(self):
        # The break condition is a comparison: its integer operand is not
        # a jump target, so it must not block keeping the while block
        # open until the handler `continue` on 3.12/3.13. On 3.14/3.15
        # this is the statement-after-a-try shape above (#449).
        self.assert_same("    out = []\n    while True:\n"
                         "        try:\n"
                         "            out.append(xs.pop())\n"
                         "            if len(xs) > 0:\n"
                         "                break\n"
                         "        except IndexError:\n"
                         "            continue\n"
                         "        out.append('tail')\n"
                         "    out.append('end')\n    return out\n",
                         ([1, 2, 3], 0), ([1, 2], 0))

    def test_retry_loop_conditional_break_before_the_raising_statement(self):
        # The try's sole loop exit is a conditional `break` before the
        # raising statement, handler `continue`, with a tail after the
        # try: extending the while block to the handler jump loses the
        # break on 3.12/3.13. 3.9 is wrong before this change (#449).
        self.assert_same("    out = []\n    m = 0\n    while True:\n"
                         "        try:\n"
                         "            m += 1\n"
                         "            if m > 5:\n"
                         "                break\n"
                         "            out.append(xs.pop())\n"
                         "        except IndexError:\n"
                         "            continue\n"
                         "        out.append('tail')\n"
                         "    out.append('end')\n    return out\n",
                         ([1, 2, 3], 0), ([], 0))

    def test_retry_loop_pass_after_the_break_if(self):
        # A `pass` after the conditional break puts a NOP after the break
        # jump, as the tail shape's merge does; the fall-through is still
        # inside the protected try body, so the break must survive on
        # 3.12/3.13. 3.9 is the retry-loop gap above (#449).
        self.assert_same("    out = []\n    m = 0\n    while True:\n"
                         "        try:\n"
                         "            m += 1\n"
                         "            if m > 5:\n"
                         "                break\n"
                         "            pass\n"
                         "            out.append(xs.pop())\n"
                         "        except IndexError:\n"
                         "            continue\n"
                         "        out.append('tail')\n"
                         "    out.append('end')\n    return out\n",
                         ([1, 2, 3], 0), ([], 0))

    def test_statement_after_a_try_inside_an_outer_try(self):
        # The merge NOP after the break is protected by the outer try,
        # not the handler-continue try, so it must not read as a retry
        # loop's mid-try break on 3.12/3.13 (#444, #449).
        self.assert_same("    out = []\n    try:\n        while True:\n"
                         "            try:\n"
                         "                out.append(xs.pop())\n"
                         "                if xs:\n"
                         "                    break\n"
                         "            except IndexError:\n"
                         "                continue\n"
                         "            out.append('tail')\n"
                         "        out.append('end')\n"
                         "    except IndexError:\n"
                         "        out.append('outer')\n"
                         "    return out\n",
                         ([1, 2, 3], 0), ([1, 2], 0))

    def test_retry_loop_pass_then_inner_try_reraise(self):
        # The raising statement sits in a nested try that re-raises to
        # the handler continue: that renders through the extended while
        # block on 3.12/3.13, not the retry loop's shorter end (#444).
        # 3.9/3.10 and 3.14/3.15 are wrong (#449).
        self.assert_same("    out = []\n    m = 0\n    while True:\n"
                         "        try:\n"
                         "            m += 1\n"
                         "            if m > 5:\n"
                         "                break\n"
                         "            pass\n"
                         "            try:\n"
                         "                out.append(xs.pop())\n"
                         "            except IndexError:\n"
                         "                out.append('inner')\n"
                         "                raise\n"
                         "        except IndexError:\n"
                         "            continue\n"
                         "        out.append('tail')\n"
                         "    out.append('end')\n    return out\n",
                         ([1, 2, 3], 0), ([], 0))

    def test_statement_after_a_try_handler_continue_taken(self):
        # The handler extends the list and continues, so a later pass
        # breaks: the extending pass is lost on 3.12-3.15 (#449).
        # 3.9-3.11 are correct.
        self.assert_same("    out = []\n    while True:\n"
                         "        try:\n"
                         "            out.append(xs.pop())\n"
                         "            if xs:\n"
                         "                break\n"
                         "        except IndexError:\n"
                         "            xs.extend([7, 8])\n"
                         "            continue\n"
                         "        out.append('tail')\n"
                         "    out.append('end')\n    return out\n",
                         ([1], 0), ([1, 2, 3], 0))

    def test_longer_for_body_with_a_try_ending_in_a_break(self):
        # As test_long_for_body_with_a_try_ending_in_a_break, but a
        # longer body renders a duplicate except clause on 3.12-3.15
        # (#449). 3.9-3.11 are correct.
        self.assert_same("    out = []\n    for x in xs:\n"
                         "        if x < 0:\n"
                         "            continue\n"
                         "        try:\n"
                         "            out.append(0); out.append(1); out.append(2); out.append(3)\n"
                         "            out.append(4); out.append(5); out.append(6); out.append(7)\n"
                         "            out.append(8); out.append(9); out.append(10); out.append(11)\n"
                         "            out.append(10 // x)\n"
                         "            if x % 2:\n"
                         "                break\n"
                         "            out.append('last')\n"
                         "        except ZeroDivisionError:\n"
                         "            out.append('zero')\n"
                         "    out.append('end')\n    return out\n",
                         ([], 0), ([1], 0), ([0, 2], 0))

    def test_for_try_with_a_tail_after_the_try(self):
        # A statement after the try in a `for` body is dropped on the
        # handler path on 3.12-3.15 and the return is lost on 3.11
        # (#449). 3.9/3.10 are correct.
        self.assert_same("    out = []\n    for x in xs:\n"
                         "        try:\n"
                         "            out.append(10 // x)\n"
                         "            if x % 2:\n"
                         "                break\n"
                         "        except ZeroDivisionError:\n"
                         "            out.append('zero')\n"
                         "        out.append('tail')\n"
                         "    out.append('end')\n    return out\n",
                         ([0, 2], 0), ([1], 0), ([], 0))

    def test_while_in_a_for_break_after_the_try(self):
        # A `while True:` in a `for`, breaking after the try: the tail
        # after the while is dropped on the handler path on 3.12-3.15
        # (#449). 3.9-3.11 are correct.
        self.assert_same("    out = []\n    for x in xs:\n"
                         "        while True:\n"
                         "            try:\n"
                         "                out.append(10 // x)\n"
                         "                if x % 2:\n"
                         "                    break\n"
                         "            except ZeroDivisionError:\n"
                         "                out.append('zero')\n"
                         "                break\n"
                         "            break\n"
                         "        out.append('tail')\n"
                         "    out.append('end')\n    return out\n",
                         ([2], 0), ([0], 0), ([1], 0))

    def test_nested_while_true_inner_statement_then_try(self):
        # Nested loops with no statement between them, the inner opening
        # with a statement then a try: the handler `continue` rendered
        # as a `break` on 3.10-3.13 and 3.9 rendered invalid syntax
        # (#449).
        self.assert_same("    out = []\n    m = 0\n    while True:\n"
                         "        while True:\n"
                         "            m += 1\n"
                         "            if m > 10:\n"
                         "                return out\n"
                         "            try:\n"
                         "                out.append(xs.pop())\n"
                         "                if xs:\n"
                         "                    break\n"
                         "            except IndexError:\n"
                         "                continue\n"
                         "        if stop:\n"
                         "            break\n"
                         "        stop = 1\n"
                         "    out.append('end')\n    return out\n",
                         ([], 0), ([1, 2, 3, 4], 0))

    def test_while_true_opening_with_a_try_inside_a_try(self):
        # A `while True:` opening with a `try` nested in the `try` of an
        # outer `while True:`: the code after the outer loop was emitted
        # inside the outer `try` on 3.12-3.15, so the first pass returned
        # instead of looping (#449).
        self.assert_same("    out = []\n    while True:\n"
                         "        try:\n"
                         "            while True:\n"
                         "                try:\n"
                         "                    out.append(xs.pop())\n"
                         "                    if xs:\n"
                         "                        break\n"
                         "                except IndexError:\n"
                         "                    break\n"
                         "            if stop:\n"
                         "                break\n"
                         "            stop = 1\n"
                         "        except IndexError:\n"
                         "            break\n"
                         "    out.append('end')\n    return out\n",
                         ([1, 2, 3, 4], 0), ([1, 2, 3], 1), ([], 0))

    def test_else_continue_with_a_tail_after_the_if(self):
        # The `else: continue` skips the tail; the try's handler rejoins
        # at the tail (#449).
        self.assert_same("    out = []\n    m = 0\n    while m < 3:\n        m += 1\n"
                         "        if m != 1:\n            try:\n                out.append(xs[0])\n"
                         "            except IndexError:\n                out.append('err')\n"
                         "        else:\n            continue\n"
                         "        out.append('tail')\n    return out\n",
                         ([5], 0), ([], 0))

    def test_multi_except_with_a_sole_handler_back_edge(self):
        # The handler `continue` is the loop's only back-edge: the guard
        # must still register, and the second clause stays in the try
        # (#449).
        self.assert_same("    m = 0\n    while m < 3:\n        m += 1\n"
                         "        try:\n            return xs[0]\n"
                         "        except IndexError:\n            continue\n"
                         "        except KeyError:\n            break\n    return 0\n",
                         ([5], 0), ([], 0))

    def test_try_except_finally_ending_a_while_true_in_a_for(self):
        self.assert_same("    out = []\n    for n in range(2):\n        m = 0\n"
                         "        while True:\n            try:\n                m += 1\n"
                         "                if m == 1:\n                    raise IndexError\n"
                         "                out.append(m)\n"
                         "                if m > 0:\n                    break\n"
                         "            except IndexError:\n                continue\n"
                         "            finally:\n                out.append('fin')\n"
                         "        out.append('end')\n    return out\n",
                         ([], 0))

    def test_while_else_with_a_try_ending_the_body(self):
        # The break jumps past the `else:` clause; on 3.9 it must still
        # read as a break (#449).
        self.assert_same("    out = []\n    m = 0\n    while m < 3:\n"
                         "        try:\n            m += 1\n"
                         "            if m == 1:\n                raise IndexError\n"
                         "            out.append(m)\n"
                         "            if m > 1:\n                break\n"
                         "        except IndexError:\n            continue\n"
                         "    else:\n        out.append('else')\n"
                         "    out.append('end')\n    return out\n",
                         ([], 0))

    def test_nested_while_true_loops_without_a_try(self):
        # No statement and no try between the heads: still two loops
        # (#449).
        self.assert_same("    out = []\n    while True:\n        while True:\n"
                         "            out.append(xs.pop())\n"
                         "            if xs:\n                break\n"
                         "        out.append('tail')\n"
                         "        if len(out) > 2:\n            break\n"
                         "    out.append('end')\n    return out\n",
                         ([1, 2, 3], 0))

    def test_nested_while_true_loops_inside_a_try(self):
        # The clause belongs to the try around the loops, so its jump to
        # the code after the try is a rejoin, not a `break` (#449).
        self.assert_same("    out = []\n    try:\n        while True:\n"
                         "            while True:\n"
                         "                out.append(xs.pop())\n"
                         "                if xs:\n                    break\n"
                         "            out.append('tail')\n"
                         "            if len(out) > 2:\n                break\n"
                         "    except IndexError:\n        out.append('err')\n"
                         "    out.append('end')\n    return out\n",
                         ([1, 2, 3], 0), ([], 0))

    def test_multi_except_second_clause_falls_through(self):
        # The second clause rejoins the loop condition instead of
        # breaking: both clauses stay in the try (#449).
        self.assert_same("    out = []\n    m = 0\n    while m < 3:\n        m += 1\n"
                         "        try:\n            return xs[0]\n"
                         "        except IndexError:\n            continue\n"
                         "        except KeyError:\n            out.append('k')\n"
                         "    return out\n",
                         ([5], 0), ([], 0), ({}, 0))
        self.assert_same("    out = []\n    m = 0\n    while m < 3:\n        m += 1\n"
                         "        try:\n            return xs[0]\n"
                         "        except IndexError:\n            continue\n"
                         "        except KeyError:\n            raise\n"
                         "    return 0\n",
                         ([5], 0), ([], 0), ({}, 0))

    def test_earlier_try_before_a_multi_except_loop(self):
        # An earlier try's cold handler sits right after the loop-exit
        # return: it must not be taken for the loop's own handler, or
        # the return lands between the loop's clauses (#451). The
        # break/continue form renders invalid syntax on 3.9 (#449).
        self.assert_same("    try:\n        len(xs)\n    except ValueError:\n        pass\n"
                         "    m = 0\n    while m < 3:\n        m += 1\n"
                         "        try:\n            return xs[0]\n"
                         "        except IndexError:\n            break\n"
                         "        except KeyError:\n            continue\n"
                         "    return 0\n",
                         ([5], 0), ([], 0), ({}, 0))

    def test_earlier_try_before_a_fallthrough_clause(self):
        # As above, with the second clause falling through to the
        # copied loop condition instead of leaving (#451).
        self.assert_same("    try:\n        len(xs)\n    except ValueError:\n        pass\n"
                         "    out = []\n    m = 0\n    while m < 3:\n        m += 1\n"
                         "        try:\n            return xs[0]\n"
                         "        except IndexError:\n            continue\n"
                         "        except KeyError:\n            out.append('k')\n"
                         "    return out\n",
                         ([5], 0), ([], 0), ({}, 0))

    def test_earlier_except_finally_before_a_multi_except_loop(self):
        # The earlier try's finally re-raise handler is not a clause
        # handler: resolving to it misplaces the exit return (#451).
        # 3.9 renders invalid syntax (#449).
        self.assert_same("    try:\n        len(xs)\n    except ValueError:\n        pass\n"
                         "    finally:\n        pass\n"
                         "    m = 0\n    while m < 3:\n        m += 1\n"
                         "        try:\n            return xs[0]\n"
                         "        except IndexError:\n            break\n"
                         "        except KeyError:\n            continue\n"
                         "    return 0\n",
                         ([5], 0), ([], 0), ({}, 0))

    def test_inner_try_inside_the_loop_try(self):
        # The inner try shares the loop try's body start, so its
        # handler precedes the loop's own in the cold table (#451).
        # 3.9 renders invalid syntax (#449).
        self.assert_same("    try:\n        len(xs)\n    except ValueError:\n        pass\n"
                         "    m = 0\n    while m < 3:\n        m += 1\n"
                         "        try:\n            try:\n                return xs[0]\n"
                         "            except TypeError:\n                return 8\n"
                         "        except IndexError:\n            break\n"
                         "        except KeyError:\n            continue\n"
                         "    return 0\n",
                         ([5], 0), ([], 0), ({}, 0), (None, 0), (set(), 0))

    def test_inner_except_finally_inside_the_loop_try(self):
        # The inner finally re-raise handler sits between the inner
        # and outer clause handlers in the cold table (#451).
        # 3.9/3.10 are wrong (#449).
        self.assert_same("    try:\n        len(xs)\n    except ValueError:\n        pass\n"
                         "    m = 0\n    while m < 3:\n        m += 1\n"
                         "        try:\n            try:\n                return xs[0]\n"
                         "            except TypeError:\n                return 8\n"
                         "            finally:\n                pass\n"
                         "        except IndexError:\n            break\n"
                         "        except KeyError:\n            continue\n"
                         "    return 0\n",
                         ([5], 0), ([], 0), ({}, 0), (None, 0), (set(), 0))

    def test_earlier_try_inside_the_loop(self):
        # A try before the loop's try, inside the loop: its handler
        # is not the loop's own. 3.9-3.12 are wrong (#449).
        self.assert_same("    m = 0\n    while m < 3:\n        m += 1\n"
                         "        try:\n            len(xs)\n"
                         "        except ValueError:\n            pass\n"
                         "        try:\n            return xs[0]\n"
                         "        except IndexError:\n            break\n"
                         "        except KeyError:\n            continue\n"
                         "    return 0\n",
                         ([5], 0), ([], 0), ({}, 0))

    def test_enclosing_try_around_the_loop(self):
        # Past the loop's own handler lies the enclosing try's
        # clause: the exit return must not be relocated past it.
        # 3.9 renders invalid syntax (#449).
        self.assert_same("    try:\n        len(xs)\n    except ValueError:\n        pass\n"
                         "    m = 0\n    try:\n        while m < 3:\n            m += 1\n"
                         "            try:\n                return xs[0]\n"
                         "            except IndexError:\n                break\n"
                         "            except KeyError:\n                continue\n"
                         "        return 0\n"
                         "    except TypeError:\n        return 7\n",
                         ([5], 0), ([], 0), ({}, 0), (None, 0), (set(), 0))

    def test_enclosing_try_with_a_fallthrough_clause(self):
        # No clause jumps back, so the chain must not advance to
        # the enclosing handler on its protected range alone (#451).
        # 3.9 renders invalid syntax (#449).
        self.assert_same("    try:\n        len(xs)\n    except ValueError:\n        pass\n"
                         "    out = []\n    m = 0\n    try:\n        while m < 3:\n            m += 1\n"
                         "            try:\n                return xs[0]\n"
                         "            except IndexError:\n                break\n"
                         "            except KeyError:\n                out.append('k')\n"
                         "        out.append('done')\n"
                         "    except TypeError:\n        out.append('te')\n"
                         "    return out\n",
                         ([5], 0), ([], 0), ({}, 0), (None, 0), (set(), 0))

    def test_try_inside_a_loop_clause(self):
        # A try embedded in a clause re-raises before the clauses
        # end; the exit return belongs after all of them (#451).
        # 3.9 renders invalid syntax (#449).
        self.assert_same("    try:\n        len(xs)\n    except ValueError:\n        pass\n"
                         "    out = []\n    m = 0\n    while m < 3:\n        m += 1\n"
                         "        try:\n            return xs[0]\n"
                         "        except IndexError:\n            try:\n                len(xs)\n"
                         "            except TypeError:\n                out.append('ct')\n"
                         "            break\n"
                         "        except KeyError:\n            continue\n"
                         "    return out\n",
                         ([5], 0), ([], 0), ({}, 0), (None, 0), (set(), 0), (_FlakyLen(), 0))

    def test_clause_try_inside_an_enclosing_try(self):
        # The clause break jumps back to the exit block from inside
        # the clauses; that is not the condition trampoline (#451).
        # 3.9 renders invalid syntax; 3.12+ drop the clause break
        # when the clause's own handler runs (#449).
        self.assert_same("    try:\n        len(xs)\n    except ValueError:\n        pass\n"
                         "    out = []\n    m = 0\n    try:\n        while m < 3:\n            m += 1\n"
                         "            try:\n                return xs[0]\n"
                         "            except IndexError:\n                try:\n                    len(xs)\n"
                         "                except TypeError:\n                    out.append('ct')\n"
                         "                break\n"
                         "            except KeyError:\n                continue\n"
                         "        out.append('done')\n"
                         "    except TypeError:\n        out.append('te')\n"
                         "    return out\n",
                         ([5], 0), ([], 0), ({}, 0), (None, 0), (set(), 0), (_FlakyLen(), 0))

    def test_inner_fallthrough_try_inside_an_enclosing_try(self):
        # The enclosing handler also protects ranges inside the
        # loop; its earliest range starts before the guard (#451).
        # 3.10/3.11 render invalid syntax (#449).
        self.assert_same("    try:\n        len(xs)\n    except ValueError:\n        pass\n"
                         "    try:\n        out = []\n        m = 0\n        while m < 3:\n            m += 1\n"
                         "            try:\n                try:\n                    out.append(xs[0])\n"
                         "                except TypeError:\n                    out.append('it')\n"
                         "            except IndexError:\n                break\n"
                         "            except KeyError:\n                continue\n"
                         "            out.append('done')\n"
                         "    except TypeError:\n        out.append('te')\n"
                         "    return out\n",
                         ([5], 0), ([], 0), ({}, 0), (None, 0), (set(), 0))

    def test_earlier_try_adjacent_to_the_loop(self):
        # No statement between the earlier try and the loop: its
        # merge label is the loop head. 3.9 renders invalid syntax
        # (#449).
        self.assert_same("    m = 0\n    try:\n        len(xs)\n"
                         "    except ValueError:\n        pass\n"
                         "    while m < 3:\n        m += 1\n"
                         "        try:\n            return xs[0]\n"
                         "        except IndexError:\n            break\n"
                         "        except KeyError:\n            continue\n"
                         "    return 0\n",
                         ([5], 0), ([], 0), ({}, 0), (None, 0))

    def test_try_immediately_before_a_while_true_loop(self):
        # The clauses rejoin at the loop head itself: that jump is the
        # try's merge, not an `except: continue` (#451). The handler
        # runs when stop is absent, so n starts from 10 there.
        self.assert_same("    n = 0\n    try:\n        xs.remove(stop)\n"
                         "    except ValueError:\n        n = 10\n"
                         "    while True:\n        n += 1\n"
                         "        if n >= 3:\n            break\n    return n\n",
                         ([9], 9), ([1], 9))
        self.assert_same("    n = 0\n    try:\n        xs.remove(stop)\n"
                         "    except ValueError:\n        n = 10\n"
                         "    except TypeError:\n        n = 20\n"
                         "    while n < 3:\n        n += 1\n    return n\n",
                         ([9], 9), ([1], 9), (None, 9), ({9}, []))

    def test_try_before_a_while_true_loop_inside_a_for(self):
        # As above, nested: the clause must not become a `continue` of
        # the for, which would skip the append after the while (#451).
        self.assert_same("    out = []\n    for i in range(2):\n        n = 0\n"
                         "        try:\n            xs.remove(stop)\n"
                         "        except ValueError:\n            n = 10\n"
                         "        while True:\n            n += 1\n"
                         "            if n >= 3:\n                break\n"
                         "        out.append(n)\n    return out\n",
                         ([9, 9], 9), ([1], 9))

    def test_return_in_a_try_with_a_tail_in_a_for(self):
        # The body returns, so only the clause jumps to the tail: the
        # tail is after the try, not inside it (#451).
        self.assert_same("    out = []\n    for x in xs:\n        try:\n"
                         "            return 10 // x\n"
                         "        except ZeroDivisionError:\n            out.append('h')\n"
                         "        out.append('t')\n    return out\n",
                         ([0], 0), ([2], 0), ([0, 2], 0))
        self.assert_same("    out = []\n    for x in xs:\n        try:\n"
                         "            return 10 // x\n"
                         "        except ZeroDivisionError:\n            out.append('h')\n"
                         "        except ValueError:\n            out.append('v')\n"
                         "        out.append('t')\n    return out\n",
                         ([0], 0), ([2], 0))

    def test_preceding_clause_with_a_nested_try_before_a_while_true(self):
        # The preceding clause's nested handler sits between the outer
        # handler and its exit jump to the loop head; resolving the nearest
        # handler rejects the rejoin (#451).
        self.assert_same("    n = 0\n    try:\n        xs[0]\n"
                         "    except IndexError:\n        try:\n            xs[1]\n"
                         "        except IndexError:\n            pass\n"
                         "    while True:\n        n += 1\n        try:\n            xs[0]\n"
                         "        except IndexError:\n            if n >= 3:\n                break\n"
                         "    return n\n",
                         ([], 0))

        for outer, inner in (("except IndexError as err:", "except IndexError:"),
                             ("except IndexError:", "except IndexError as err:")):
            self.assert_same("    n = 0\n    try:\n        xs[0]\n"
                             "    " + outer + "\n        try:\n            xs[1]\n"
                             "        " + inner + "\n            pass\n"
                             "    while True:\n        n += 1\n        try:\n            xs[0]\n"
                             "        except IndexError:\n            if n >= 3:\n                break\n"
                             "    return n\n",
                             ([], 0))

    def test_bare_except_before_a_while_true(self):
        # A first or only bare `except:` has no re-raise bounding its
        # clauses; treating its span as unbounded let the stale handler
        # claim the loop's closing jump, so the loop body rebuilt at the
        # header's indentation on 3.10/3.11 (#451). The nested form was
        # also invalid on 3.12.
        self.assert_same("    n = 0\n    try:\n        xs[0]\n"
                         "    except:\n        pass\n"
                         "    while True:\n        n += 1\n        try:\n            xs[0]\n"
                         "        except IndexError:\n            if n >= 3:\n                break\n"
                         "    return n\n",
                         ([], 0))
        self.assert_same("    n = 0\n    try:\n        xs[0]\n"
                         "    except IndexError:\n        try:\n            xs[0]\n"
                         "        except:\n            pass\n"
                         "    while True:\n        n += 1\n        try:\n            xs[0]\n"
                         "        except IndexError:\n            if n >= 3:\n                break\n"
                         "    return n\n",
                         ([], 0))
        self.assert_same("    n = 0\n    try:\n        xs[0]\n"
                         "    except:\n        pass\n"
                         "    else:\n        n = 1\n"
                         "    while True:\n        n += 1\n        try:\n            xs[0]\n"
                         "        except IndexError:\n            if n >= 4:\n                break\n"
                         "    return n\n",
                         ([], 0))

    def test_bare_except_inside_a_while_true(self):
        # Invalid syntax on 3.9, the loop is lost on 3.10 (#449).
        self.assert_same("    n = 0\n    while True:\n        n += 1\n        try:\n"
                         "            xs[0]\n"
                         "        except:\n            if n >= 3:\n                break\n"
                         "    return n\n",
                         ([], 0))

    def test_bare_except_before_a_loop_inside_a_clause(self):
        # The loop inside the clause rebuilds wrongly on every version (#449).
        self.assert_same("    n = 0\n    try:\n        xs[0]\n"
                         "    except IndexError:\n        try:\n            xs[0]\n"
                         "        except:\n            pass\n"
                         "        while True:\n            n += 1\n            try:\n"
                         "                xs[0]\n"
                         "            except IndexError:\n"
                         "                if n >= 3:\n                    break\n"
                         "    return n\n",
                         ([], 0), ([1], 0))

    def test_bare_except_return_before_a_while_true(self):
        # The loop is absorbed into the try/else on 3.12-3.15, invalid
        # syntax on 3.14/3.15; a non-empty xs hangs the rebuilt loop on
        # 3.12/3.13, so only the raising input is run here (#449).
        self.assert_same("    n = 0\n    try:\n        xs[0]\n"
                         "    except:\n        return -1\n"
                         "    while True:\n        n += 1\n"
                         "        if n >= 3:\n            break\n"
                         "    return n\n",
                         ([], 0))

    def test_clause_with_a_nested_finally_and_a_tail(self):
        # The nested finally's re-raise is not the outer clauses' end, so
        # the tail after the try is not inside it (#451).
        self.assert_same("    out = []\n    for x in xs:\n        try:\n"
                         "            return 10 // x\n"
                         "        except ZeroDivisionError:\n            try:\n"
                         "                out.append('h')\n            finally:\n"
                         "                out.append('inner')\n"
                         "        out.append('t')\n    return out\n",
                         ([0], 0), ([2], 0))

    def test_break_clause_beside_a_fallthrough_clause_at_a_while_end(self):
        # 3.9 writes a `continue` between the clauses (#449); 3.12/3.13
        # rendered the break clause as `pass` (#451).
        self.assert_same("    out = []\n    while xs:\n        x = xs.pop()\n"
                         "        try:\n            return 10 // x\n"
                         "        except ZeroDivisionError:\n            break\n"
                         "        except ValueError:\n            out.append('h')\n"
                         "    return out\n",
                         ([2, 0], 1), ([0, 2], 1))

    def test_clause_rejoin_at_a_following_while_true_loop(self):
        # A forward clause-exit jump to the following loop's head is the
        # try's rejoin, not a `continue` (#451).
        self.assert_same("    out = []\n    for x in xs:\n        try:\n"
                         "            for y in (x, 2):\n                return 10 // y\n"
                         "        except ZeroDivisionError:\n            pass\n"
                         "        while True:\n            out.append('w')\n"
                         "            if len(out) > 4:\n                break\n"
                         "        out.append('z')\n    return out\n",
                         ([0], 0), ([2], 0))

    def test_break_clause_with_a_post_loop_tail(self):
        # The break clause renders as `pass` on 3.12-3.15, invalid syntax on 3.9 (#449).
        self.assert_same("    out = []\n    while xs:\n        x = xs.pop()\n"
                         "        try:\n            return 10 // x\n"
                         "        except ZeroDivisionError:\n            break\n"
                         "        except ValueError:\n            out.append('h')\n"
                         "    out.append('end')\n    return out\n",
                         ([2, 0], 1), ([0, 2], 1))

    def test_clause_with_nested_except_finally_and_a_tail(self):
        # The tail is misplaced on 3.10/3.11 (#449).
        self.assert_same("    out = []\n    for x in xs:\n        try:\n"
                         "            return 10 // x\n"
                         "        except ZeroDivisionError:\n            try:\n"
                         "                out.append('h')\n"
                         "            except ValueError:\n                out.append('v')\n"
                         "            finally:\n                out.append('inner')\n"
                         "        out.append('t')\n    return out\n",
                         ([0], 0), ([2], 0))

    def test_break_clause_rejoin_at_a_following_while_true_loop(self):
        # A forward clause-exit jump to the following loop's head (#451).
        self.assert_same("    out = []\n    for x in xs:\n        try:\n"
                         "            for y in (x, 2):\n                return 10 // y\n"
                         "        except ZeroDivisionError:\n            break\n"
                         "        while True:\n            out.append('w')\n"
                         "            if len(out) > 4:\n                break\n"
                         "        out.append('z')\n    return out\n",
                         ([0], 0), ([2], 0))

    def test_inner_clause_break_in_a_while_with_a_tail(self):
        # The inner clause's break is lost on 3.10/3.11 (#449).
        self.assert_same("    out = []\n    n = 0\n    while n < 3:\n        n += 1\n"
                         "        try:\n            out.append(xs[0])\n"
                         "        except IndexError:\n            try:\n"
                         "                out.append(xs[1])\n"
                         "            except IndexError:\n                break\n"
                         "        out.append('t')\n    return out\n",
                         ([], 0), ([5], 0), ([5, 6], 0))

    def test_raise_in_a_try_with_a_tail_in_a_for(self):
        self.assert_same("    out = []\n    for x in xs:\n        try:\n"
                         "            raise ZeroDivisionError\n"
                         "        except ZeroDivisionError:\n            out.append('h')\n"
                         "        out.append('t')\n    return out\n",
                         ([0], 0), ([2], 0))

    def test_earlier_try_before_continue_and_raise_clauses(self):
        # 3.12-3.15 emit the exit return between the clauses (#449).
        self.assert_same("    try:\n        len(xs)\n    except ValueError:\n        pass\n"
                         "    m = 0\n    while m < 3:\n        m += 1\n"
                         "        try:\n            return xs[0]\n"
                         "        except IndexError:\n            continue\n"
                         "        except KeyError:\n            raise\n"
                         "    return 0\n",
                         ([5], 0), ([], 0), ({}, 0), (None, 0))

    @unittest.skipIf(sys.version_info < (3, 11), "except* needs 3.11+")
    def test_enclosing_except_star(self):
        # 3.11 and 3.12-3.15 drop the enclosing except* clause (#449).
        self.assert_same("    try:\n        len(xs)\n    except ValueError:\n        pass\n"
                         "    out = []\n    m = 0\n    try:\n        while m < 3:\n            m += 1\n"
                         "            try:\n                return xs[0]\n"
                         "            except IndexError:\n                break\n"
                         "            except KeyError:\n                out.append('k')\n"
                         "        out.append('done')\n"
                         "    except* TypeError:\n        out.append('te')\n"
                         "    return out\n",
                         ([5], 0), ([], 0), ({}, 0), (None, 0), (set(), 0))

    def test_earlier_try_before_a_tuple_clause_loop(self):
        # A tuple of three exception types puts the match past a
        # short handler-prefix window: skipping that handler placed
        # the exit return between the clauses on 3.12+ (#451).
        self.assert_same("    try:\n        len(xs)\n    except ValueError:\n        pass\n"
                         "    m = 0\n    while m < 3:\n        m += 1\n"
                         "        try:\n            return xs[0]\n"
                         "        except (IndexError, ValueError, ZeroDivisionError):\n"
                         "            continue\n"
                         "        except KeyError:\n            pass\n"
                         "    return 0\n",
                         ([5], 0), ([], 0), ({}, 0), (None, 0))
        self.assert_same("    try:\n        len(xs)\n    except ValueError:\n        pass\n"
                         "    out = []\n    m = 0\n    while m < 3:\n        m += 1\n"
                         "        try:\n            return xs[0]\n"
                         "        except (IndexError, ValueError, ZeroDivisionError):\n"
                         "            out.append('i')\n"
                         "        except KeyError:\n            continue\n"
                         "    return out\n",
                         ([5], 0), ([], 0), ({}, 0))

    def test_earlier_try_before_an_expression_clause_loop(self):
        # The clause type is an expression (subscript, call, union):
        # its prefix ops are part of the handler, not a boundary
        # before the match (#451). 3.9 renders invalid syntax (#449).
        for clause in ("(IndexError, ValueError)[0]", "[IndexError].pop()",
                       "IndexError | ValueError"):
            self.assert_same("    try:\n        len(xs)\n    except ValueError:\n        pass\n"
                             "    m = 0\n    while m < 3:\n        m += 1\n"
                             "        try:\n            return xs[0]\n"
                             f"        except {clause}:\n            continue\n"
                             "        except KeyError:\n            pass\n"
                             "    return 0\n",
                             ([5], 0), ([], 0), ({}, 0))

    def test_break_if_inside_a_try_with_a_pass_finally(self):
        # The break-if's NOP at the body end is inside the still-open
        # `if`, not the normal continuation: taking it for the merge
        # wrote the clauses inside the `if` on 3.12+ (#451).
        # 3.9 renders invalid syntax (#449).
        self.assert_same("    out = []\n    for x in xs:\n        try:\n"
                         "            out.append(x)\n            if x:\n                break\n"
                         "        except ValueError:\n            break\n"
                         "        finally:\n            pass\n"
                         "    out.append('end')\n    return out\n",
                         ([0, 0, 1, 2], 0), ([], 0), ([1], 0))
        self.assert_same("    out = []\n    for x in xs:\n        try:\n"
                         "            out.append(x)\n            if x > 0:\n"
                         "                if x > 1:\n                    break\n"
                         "        except ValueError:\n            break\n"
                         "        finally:\n            pass\n"
                         "    out.append('end')\n    return out\n",
                         ([0, 1, 2], 0), ([0], 0))

    def test_break_if_inside_a_try_in_a_while_with_a_pass_finally(self):
        # 3.9 loses the second iteration (#449).
        self.assert_same("    out = []\n    m = 0\n    while m < 3:\n        m += 1\n"
                         "        try:\n            out.append(m)\n"
                         "            if m == 2:\n                break\n"
                         "        except ValueError:\n            break\n"
                         "        finally:\n            pass\n"
                         "    out.append('end')\n    return out\n",
                         ([], 0))

    def test_continue_if_inside_a_try_with_a_pass_finally_and_a_tail(self):
        # 3.9 renders invalid syntax (#449).
        self.assert_same("    out = []\n    for x in xs:\n        try:\n"
                         "            out.append(x)\n            if x:\n                continue\n"
                         "        except ValueError:\n            break\n"
                         "        finally:\n            pass\n"
                         "        out.append('tail')\n"
                         "    out.append('end')\n    return out\n",
                         ([0, 1, 0], 0), ([], 0))

    def test_if_body_ending_in_try_except_with_an_else(self):
        # The jump after the handler separates the branches on 3.9:
        # suppressing it ran the else body for every item (#451).
        # 3.10+ lose the else body (#449).
        self.assert_same("    out = []\n    for x in xs:\n        if x:\n"
                         "            try:\n                out.append('g')\n"
                         "                if x == 2:\n                    raise ValueError\n"
                         "            except ValueError:\n                out.append('h')\n"
                         "        else:\n            out.append('k')\n"
                         "    return out\n",
                         ([0, 1, 2], 0), ([1], 0), ([0], 0))

    def test_elif_continue_else_in_a_while_true(self):
        # A branch rejoining before the break-if is not a second
        # loop head on 3.9: splitting the loop absorbed the break
        # and hung (#451). The try form rejoins at its POP_BLOCK.
        self.assert_same("    out = []\n    n = 0\n    while True:\n        n += 1\n"
                         "        if n == 1:\n            out.append('a')\n"
                         "        elif n == 2:\n            continue\n"
                         "        else:\n            out.append('b')\n"
                         "        if n >= 3:\n            break\n"
                         "    out.append('after')\n    return out\n",
                         ([], 0))
        self.assert_same("    out = []\n    n = 0\n    while True:\n        n += 1\n"
                         "        try:\n"
                         "            if n == 1:\n                out.append('a')\n"
                         "            elif n == 2:\n                continue\n"
                         "            else:\n                out.append('b')\n"
                         "        except ValueError:\n            out.append('z')\n"
                         "        if n >= 3:\n            break\n"
                         "    out.append('after')\n    return out\n",
                         ([], 0))

    def test_earlier_try_before_a_retry_loop(self):
        # The earlier try records a merge before the loop; only a
        # merge inside the loop may shorten its block, or the tail
        # and post-loop code stay inside the outer try (#451).
        # 3.9/3.10 and 3.14/3.15 are wrong as without it (#449).
        self.assert_same("    try:\n        len(xs)\n    except ValueError:\n        pass\n"
                         "    out = []\n    m = 0\n    while True:\n"
                         "        try:\n            m += 1\n"
                         "            if m > 5:\n                break\n            pass\n"
                         "            try:\n                out.append(xs.pop())\n"
                         "            except IndexError:\n                out.append('inner')\n"
                         "                raise\n"
                         "        except IndexError:\n            continue\n"
                         "        out.append('tail')\n"
                         "    out.append('end')\n    return out\n",
                         ([1, 2, 3], 0), ([], 0))

    def test_multiline_finally_handler_continue(self):
        # The handler continue runs a two-line finally copy: that
        # jump is not a second loop-closing back-edge (#451).
        self.assert_same("    out = []\n    n = 0\n    while True:\n        n += 1\n"
                         "        try:\n            if n == 2:\n                break\n"
                         "        except ValueError:\n            continue\n"
                         "        finally:\n            out.append(3)\n            out.append(4)\n"
                         "    return out\n",
                         ([], 0))

    def test_handler_continue_through_finally_with_a_tail(self):
        # The clause `continue` runs the finally copy, then jumps back:
        # the tail after the try must not run on that pass (#449).
        self.assert_same("    out = []\n    while True:\n        try:\n"
                         "            out.append(xs.pop())\n"
                         "            if xs:\n                break\n"
                         "        except IndexError:\n"
                         "            xs.extend([7, 8])\n            continue\n"
                         "        finally:\n            out.append('fin')\n"
                         "        out.append('tail')\n"
                         "    out.append('end')\n    return out\n",
                         ([1], 0), ([1, 2], 0))
        self.assert_same("    out = []\n    for x in xs:\n        try:\n"
                         "            out.append(10 // x)\n"
                         "        except ZeroDivisionError:\n            continue\n"
                         "        finally:\n            out.append('fin')\n"
                         "        out.append('tail')\n"
                         "    out.append('end')\n    return out\n",
                         ([2, 0, 5], 0), ([0], 0))

    def test_handler_break_through_finally_with_a_tail(self):
        # The clause `break` runs the finally copy, then jumps past
        # the tail: dropping it hangs the loop (#449).
        self.assert_same("    out = []\n    while True:\n        try:\n"
                         "            out.append(xs.pop())\n"
                         "            if xs:\n                break\n"
                         "        except IndexError:\n            break\n"
                         "        finally:\n            out.append('fin')\n"
                         "        out.append('tail')\n"
                         "    out.append('end')\n    return out\n",
                         ([1], 0), ([], 0))

    def test_retry_loop_without_a_tail(self):
        # No statement after the try: the handler-continue pass must
        # still run, and the code after the loop stays outside (#449).
        self.assert_same("    out = []\n    while True:\n        try:\n"
                         "            out.append(xs.pop())\n"
                         "            if xs:\n                break\n"
                         "        except IndexError:\n"
                         "            xs.extend([7, 8])\n            continue\n"
                         "    out.append('end')\n    return out\n",
                         ([1], 0), ([1, 2], 0))

    def test_multi_except_break_then_continue(self):
        # 3.9 renders invalid syntax (#449).
        self.assert_same("    out = []\n    m = 0\n    while m < 3:\n        m += 1\n"
                         "        try:\n            return xs[0]\n"
                         "        except IndexError:\n            break\n"
                         "        except KeyError:\n            continue\n"
                         "    return 0\n",
                         ([5], 0), ([], 0))

    def test_nested_while_true_tail_after_try_break(self):
        # 3.9-3.11 render invalid syntax (#449).
        self.assert_same("    out = []\n    while True:\n        while True:\n"
                         "            try:\n                out.append(xs.pop())\n"
                         "                if xs:\n                    break\n"
                         "            except IndexError:\n                break\n"
                         "            out.append('itail')\n            break\n"
                         "        out.append('otail')\n        break\n"
                         "    out.append('end')\n    return out\n",
                         ([1, 2], 0), ([], 0))

    def test_triple_nested_while_true_loops(self):
        # 3.9 merges the three heads into two loops (#449).
        self.assert_same("    out = []\n    while True:\n        while True:\n"
                         "            while True:\n"
                         "                out.append(xs.pop())\n"
                         "                if xs:\n                    break\n"
                         "            out.append('t1')\n"
                         "            if len(out) > 2:\n                break\n"
                         "        out.append('t2')\n"
                         "        if len(out) > 3:\n            break\n"
                         "    out.append('end')\n    return out\n",
                         ([1, 2, 3, 4, 5], 0))

    def test_except_type_expression_not_starting_with_a_load(self):
        # `except (0, E)[1]:` emitted a bare `except:` before the typed
        # clause, which does not compile (#451).
        self.assert_same("    try:\n        pass\n    except (0, IndexError)[1]:\n        pass\n    return 7\n",
                         ([], 0))
        self.assert_same("    out = []\n    try:\n        out.append(xs[0])\n"
                         "    except (0, IndexError)[1]:\n        out.append('h')\n    return out\n",
                         ([5], 0), ([], 0))
        self.assert_same("    out = []\n    try:\n        out.append(xs[0])\n"
                         "    except (0, IndexError)[1] as e:\n        out.append(type(e).__name__)\n    return out\n",
                         ([5], 0), ([], 0))
        # A bare clause in the same position stays bare.
        self.assert_same("    try:\n        pass\n    except:\n        pass\n    return 7\n",
                         ([], 0))
        # The same recognition for the other expression forms a clause type
        # can take: a dict/set display, a starred tuple, a call.
        for clause in ("{1: IndexError}[1]", "{IndexError}.pop()", "(*xs[1:],)",
                       "(*(0, IndexError)[1:],)", "(lambda: IndexError)()",
                       "next(e for e in (IndexError,))",
                       "(lambda *a, **k: IndexError)(1, x=2)",
                       "(*(IndexError,), KeyError)"):
            # xs[stop] with stop=2 raises while xs[1:] still holds the
            # type, so the starred-tuple handler is actually reached.
            self.assert_same("    out = []\n    try:\n        out.append(xs[stop])\n"
                             f"    except {clause}:\n        out.append('h')\n    return out\n",
                             ([5, IndexError], 0), ([5, IndexError], 2), ([], 0))

    def test_except_type_jump_expression(self):
        # A clause type whose expression contains a jump or a store is not
        # recognised as a typed clause (#449).
        for clause in ("(IndexError if stop else KeyError)", "(e := (0, IndexError)[1])",
                       "IndexError or KeyError", "[IndexError for _ in (1,)][0]"):
            self.assert_same("    out = []\n    try:\n        out.append(xs[0])\n"
                             f"    except {clause}:\n        out.append('h')\n    return out\n",
                             ([5], 0), ([], 0), ([], 1))

    @unittest.skipIf(sys.version_info < (3, 11), "except* needs 3.11+")
    def test_empty_try_except_star(self):
        # The unreachable `except*` of a `try: pass` replayed as a bare
        # `except:` with `yield ?`, which does not compile (#451).
        self.assert_same("    try:\n        pass\n    except* ValueError:\n        pass\n    return 7\n",
                         ([], 0))
        self.assert_same("    try:\n        pass\n    except* ValueError as eg:\n        pass\n    return 7\n",
                         ([], 0))

    def test_return_through_a_finally_copy_in_a_while(self):
        # The finally copy separates the protected range from the
        # body's return, so the handler's continue was not recognised
        # as the loop's only back-edge (#451).
        self.assert_same("    out = []\n    n = 0\n    while n < 3:\n        n += 1\n"
                         "        try:\n            return xs[n - 1]\n"
                         "        except IndexError:\n            continue\n"
                         "        finally:\n            out.append('f')\n            out.append('g')\n"
                         "    out.append('end')\n    return out\n",
                         ([], 0), ([9], 0))

    def test_conditional_return_through_a_finally_copy(self):
        # A conditional return in the try body must not move the merge
        # past the finally copy the fallthrough path runs (#451).
        self.assert_same("    out = []\n    n = 0\n    while n < 3:\n        n += 1\n"
                         "        try:\n            if xs:\n                return xs[0]\n"
                         "            out.append('no')\n"
                         "        except IndexError:\n            continue\n"
                         "        finally:\n            out.append('f')\n            out.append('g')\n"
                         "        out.append('tail')\n    return out\n",
                         ([], 0), ([9], 0))

    def test_return_through_a_finally_copy_handler_breaks(self):
        # The handler-break form lost the finally body on 3.12-3.15:
        # the exit-only finally merge stayed in the except-only set,
        # so the finally body was skipped (#449, #451).
        self.assert_same("    out = []\n    n = 0\n    while n < 3:\n        n += 1\n"
                         "        try:\n            return xs[n - 1]\n"
                         "        except IndexError:\n            break\n"
                         "        finally:\n            out.append('f')\n            out.append('g')\n"
                         "    out.append('end')\n    return out\n",
                         ([], 0), ([9], 0))
        self.assert_same("    out = []\n    while xs:\n"
                         "        try:\n            return out\n"
                         "        except IndexError:\n            break\n"
                         "        finally:\n            out.append('f')\n"
                         "    out.append('end')\n    return out\n",
                         ([1], 0), ([], 0))

    def test_conditional_break_before_a_try_returning_through_finally(self):
        # The break guard's fall-through is the try entry, so the
        # protected body itself was taken for the loop-exit block:
        # invalid syntax on 3.10/3.11, and the break rendered as
        # pass/else on 3.12-3.15 (#451).
        self.assert_same("    out = []\n    n = 0\n    while n < 3:\n        n += 1\n"
                         "        if n == stop:\n            break\n"
                         "        try:\n            return xs[n - 1]\n"
                         "        except IndexError:\n            continue\n"
                         "        finally:\n            out.append('f')\n            out.append('g')\n"
                         "    out.append('end')\n    return out\n",
                         ([], 0), ([9], 0), ([9], 1), ([], 1))
        self.assert_same("    out = []\n    n = 0\n    while n < 3:\n        n += 1\n"
                         "        if n == stop:\n            break\n"
                         "        out.append('pre')\n"
                         "        try:\n            return xs[n - 1]\n"
                         "        except IndexError:\n            continue\n"
                         "        finally:\n            out.append('f')\n            out.append('g')\n"
                         "    out.append('end')\n    return out\n",
                         ([], 0), ([9], 0), ([9], 1))

    def test_sequential_trys_sharing_a_loop_exit(self):
        # Two sequential try/except/finally statements whose handlers
        # both break to the same loop exit, the second returning
        # through its finally copy: the while renders as an if and
        # the breaks as pass on 3.11-3.15 (#449).
        self.assert_same("    out = []\n    n = 0\n    while n < 3:\n        n += 1\n"
                         "        try:\n            out.append(xs[n - 1])\n"
                         "        except IndexError:\n            break\n"
                         "        finally:\n            out.append('f1')\n"
                         "        try:\n            return out\n"
                         "        except IndexError:\n            break\n"
                         "        finally:\n            out.append('f2')\n"
                         "    out.append('end')\n    return out\n",
                         ([], 0), ([9], 0))

    def test_sequential_trys_first_handler_has_a_nested_try(self):
        # The first handler's nested try emits a PUSH_EXC_INFO before
        # its break jump; bounding the shared-merge scan there missed
        # the sharing and rendered the second finally on the first
        # handler's exit (3.12-3.15, #451).  3.10/3.11 already
        # rendered the sequential shape wrong (#449).
        self.assert_same("    out = []\n    n = 0\n    while n < 3:\n        n += 1\n"
                         "        try:\n            out.append(xs[n - 1])\n"
                         "        except IndexError:\n"
                         "            try:\n                out.append('nh')\n"
                         "            except ValueError:\n                out.append('nv')\n"
                         "            break\n"
                         "        finally:\n            out.append('f1')\n"
                         "        try:\n            return xs[n - 1]\n"
                         "        except IndexError:\n            break\n"
                         "        finally:\n            out.append('f2')\n"
                         "    out.append('end')\n    return out\n",
                         ([], 0), ([9], 0))

    def test_sequential_trys_conditional_break_in_first_finally(self):
        # The conditional break in the first finally reaches the
        # shared merge through its finally-copy wrapper jump, not
        # its handler clause: counting that jump as sharing
        # suppressed the second finally on 3.12-3.15 (#451).  3.9
        # renders a duplicated finally inside the break (#449).
        self.assert_same("    out = []\n    n = 0\n    while n < 3:\n        n += 1\n"
                         "        try:\n            out.append(xs[n - 1])\n"
                         "        except IndexError:\n            out.append('h1')\n"
                         "        finally:\n            out.append('f1')\n"
                         "            if n == stop:\n                break\n"
                         "        try:\n            return xs[n - 1]\n"
                         "        except IndexError:\n            break\n"
                         "        finally:\n            out.append('f2')\n"
                         "    out.append('end')\n    return out\n",
                         ([], 0), ([9], 0), ([9], 1), ([], 1))

    def test_empty_finally_handler_continue_with_a_tail(self):
        # An empty finally with a handler continue and a tail after
        # the try renders invalid syntax or loses the tail (#449).
        self.assert_same("    out = []\n    try:\n        for x in xs:\n"
                         "            try:\n                out.append(1 // x)\n"
                         "            except ZeroDivisionError:\n                continue\n"
                         "            finally:\n                pass\n"
                         "            out.append('tail')\n"
                         "    except ValueError:\n        pass\n    return out\n",
                         ([0, 2], 0), ([2], 0))

    def test_empty_finally_in_a_for_inside_a_try(self):
        # The empty finally's epilogue NOP opened another try, leaving
        # the outer try without a clause (#451); 3.9/3.10 still do.
        self.assert_same("    out = []\n    try:\n        for x in xs:\n"
                         "            try:\n                return 1 // x\n"
                         "            except ZeroDivisionError:\n                out.append('h')\n"
                         "            finally:\n                pass\n"
                         "    except ValueError:\n        pass\n    return out\n",
                         ([0, 0], 0), ([2], 0))

    def test_nested_try_rejoin_in_a_while_true(self):
        # 3.9 read the inner try's rejoin as a second loop's exit and
        # emitted two nested loops (#451); 3.12-3.15 put the tail after
        # the outer try inside it (#449).
        self.assert_same("    out = []\n    n = 0\n    while True:\n        n += 1\n"
                         "        if n > 8:\n            return out\n"
                         "        try:\n            if n == 1:\n                try:\n                    out.append(xs[0])\n"
                         "                except IndexError:\n                    out.append('h')\n"
                         "            else:\n                continue\n"
                         "        except ValueError:\n            out.append('v')\n"
                         "        if n >= 3:\n            break\n"
                         "    out.append('end')\n    return out\n",
                         ([], 0), ([5], 0))

    @unittest.skipIf(sys.version_info < (3, 11), "except* needs 3.11+")
    def test_empty_try_except_star_binding_is_local(self):
        # Dropping the unreachable `except*` loses the locality of its
        # binding: `eg` reads as a global instead of unbound (#388).
        self.assert_same("    try:\n        pass\n    except* ValueError as eg:\n        pass\n    return eg\n",
                         ([], 0))

    def test_break_in_a_clause_of_a_try_in_a_nested_while_true(self):
        # The inner loop merges into the outer one, losing the clause's
        # break (#449).
        self.assert_same("    out = []\n    n = 0\n    while True:\n        while True:\n"
                         "            n += 1\n            if n > 8:\n                return out\n"
                         "            try:\n                out.append(xs[0])\n"
                         "            except IndexError:\n                break\n"
                         "            out.append('i')\n"
                         "        out.append('o')\n        break\n"
                         "    out.append('end')\n    return out\n",
                         ([5], 0), ([], 0))

    def test_nested_try_rejoin_with_a_finally(self):
        # The finally form of the nested-try rejoin: the tail after the
        # outer try is put inside it (#449).
        self.assert_same("    out = []\n    n = 0\n    while True:\n        n += 1\n"
                         "        if n > 8:\n            return out\n"
                         "        try:\n            if n == 1:\n                try:\n                    out.append(xs[0])\n"
                         "                except IndexError:\n                    out.append('h')\n"
                         "            else:\n                continue\n"
                         "        finally:\n            out.append('fin')\n"
                         "        if n >= 3:\n            break\n"
                         "    out.append('end')\n    return out\n",
                         ([], 0), ([5], 0))

    def test_inner_try_exits_in_a_loop_inside_a_clause(self):
        # The inner try's unwinding clean-up closed the enclosing
        # clause, dedenting the code after the loop out of it (and
        # out of the function) on 3.12-3.15 (#451); 3.9 still puts
        # the inner clauses at the outer try's level (#449).
        for clause in ("                break\n", "                continue\n",
                       "                out.append('z')\n"):
            self.assert_same("    out = []\n    try:\n        out.append(xs[stop])\n"
                             "    except IndexError:\n        for x in xs:\n"
                             "            try:\n                out.append(10 // x)\n"
                             "            except ZeroDivisionError:\n" + clause +
                             "        out.append('done')\n    return out\n",
                             ([1, 0, 2], 5), ([1, 2], 0), ([], 0))

    def test_inner_try_break_in_a_while_inside_a_clause(self):
        # 3.10/3.11 emit a second break after the loop (#449).
        self.assert_same("    out = []\n    try:\n        out.append(xs[stop])\n"
                         "    except IndexError:\n        while xs:\n"
                         "            x = xs[0]\n            xs = xs[1:]\n"
                         "            try:\n                out.append(10 // x)\n"
                         "            except ZeroDivisionError:\n                break\n"
                         "        out.append('done')\n    return out\n",
                         ([1, 0, 2], 5), ([1, 2], 0), ([], 0))

    def test_inner_try_break_inside_a_clause_with_a_finally(self):
        # 3.10/3.11 attach the inner clauses to the outer try (#449).
        self.assert_same("    out = []\n    try:\n        out.append(xs[stop])\n"
                         "    except IndexError:\n        for x in xs:\n"
                         "            try:\n                out.append(10 // x)\n"
                         "            except ZeroDivisionError:\n                break\n"
                         "        out.append('done')\n"
                         "    finally:\n        out.append('fin')\n    return out\n",
                         ([1, 0, 2], 5), ([1, 2], 0), ([], 0))

    def test_inner_try_return_inside_a_clause(self):
        # A return in the inner clause is lost, and the code after
        # the inner try dedents out of the enclosing clause (#449).
        self.assert_same("    out = []\n    try:\n        out.append(xs[stop])\n"
                         "    except IndexError:\n        for x in xs:\n"
                         "            try:\n                out.append(10 // x)\n"
                         "            except ZeroDivisionError:\n                return out\n"
                         "        out.append('done')\n    return out\n",
                         ([1, 0, 2], 5), ([1, 2], 0), ([], 0))

    def test_guarded_outer_loop_with_an_inner_while_true(self):
        # The guarded outer head was registered as a canonical
        # while-True head, giving the inner loop the outer end and
        # losing its break on 3.10-3.13 (#451).
        self.assert_same("    n = 0\n    while n < 3:\n        while True:\n"
                         "            n += 1\n            if n > 4:\n                return n\n"
                         "            if n >= 2:\n                break\n    return n\n",
                         ([], 0))

    def test_post_loop_try_after_a_loop_try(self):
        # The post-loop try body was taken as the loop-exit block and
        # relocated past the loop's handlers, attaching its clause
        # to the loop's try on 3.12/3.13 (#451).
        for tail in ("", "        out.append('t')\n"):
            self.assert_same("    out = []\n    n = 0\n    while n < 3:\n"
                             "        n += 1\n        try:\n"
                             "            out.append(xs[n - 1])\n"
                             "        except IndexError:\n            continue\n" + tail +
                             "    try:\n        out.append(xs[5])\n"
                             "    except IndexError:\n        out.append('z')\n"
                             "    return out\n",
                             ([], 0), ([1, 2, 3], 0))

    def test_guarded_outer_inner_try_break_with_a_tail(self):
        # The inner handler break exits the guarded outer loop too,
        # losing its remaining iterations (#449).
        self.assert_same("    out = []\n    n = 0\n    while n < 3:\n"
                         "        while True:\n            n += 1\n"
                         "            try:\n                out.append(xs[n])\n"
                         "            except IndexError:\n                break\n"
                         "        out.append('o')\n    return out\n",
                         ([1, 2], 0), ([], 0), ([1, 2, 3, 4], 0))

    def test_while_true_try_then_a_post_loop_try(self):
        # A while-True loop ending in try/except: continue, followed
        # by a post-loop try, loses loop iterations (#449).
        self.assert_same("    out = []\n    n = 0\n    while True:\n"
                         "        n += 1\n        if n > 3:\n            break\n"
                         "        try:\n            out.append(xs[n - 1])\n"
                         "        except IndexError:\n            continue\n"
                         "    try:\n        out.append(xs[5])\n"
                         "    except IndexError:\n        out.append('z')\n"
                         "    return out\n",
                         ([1, 2, 3], 0), ([], 0))

    def test_inner_try_break_last_in_a_clause(self):
        # With no clause code after the loop, the inner handler
        # break renders as pass and the return duplicates (#449).
        self.assert_same("    out = []\n    try:\n        out.append(xs[stop])\n"
                         "    except IndexError:\n        for x in xs:\n"
                         "            try:\n                out.append(10 // x)\n"
                         "            except ZeroDivisionError:\n                break\n"
                         "    return out\n",
                         ([1, 0, 2], 5), ([1, 2], 0), ([], 0))

    def test_inner_try_in_a_finally(self):
        # A loop try inside a finally renders invalid syntax (#449).
        self.assert_same("    out = []\n    try:\n        out.append(xs[stop])\n"
                         "    except IndexError:\n        out.append('h')\n"
                         "    finally:\n        for x in xs:\n"
                         "            try:\n                out.append(10 // x)\n"
                         "            except ZeroDivisionError:\n                break\n"
                         "        out.append('findone')\n    return out\n",
                         ([1, 0, 2], 5), ([1, 2], 0), ([], 0))

    def test_inner_except_finally_break_in_a_clause(self):
        # An inner except/finally handler break inside a clause
        # renders invalid syntax (#449).
        self.assert_same("    out = []\n    try:\n        out.append(xs[stop])\n"
                         "    except IndexError:\n        for x in xs:\n"
                         "            try:\n                out.append(10 // x)\n"
                         "            except ZeroDivisionError:\n                break\n"
                         "            finally:\n                out.append('ifin')\n"
                         "        out.append('done')\n    return out\n",
                         ([1, 0, 2], 5), ([1, 2], 0), ([], 0))

    def _nested_finally(self, clause, handlers=""):
        return ("    try:\n        if stop == 1:\n            raise ValueError\n        if stop == 2:\n            raise KeyError\n"
                "    except ValueError:\n" + clause + handlers +
                "    finally:\n        xs.append('outer')\n        xs.append('after')\n    return xs\n")

    @unittest.skipIf(sys.version_info[:2] == (3, 10), "3.10 rebuilds the nested finally wrongly (#378)")
    def test_finally_inside_a_clause_of_a_try_with_a_finally(self):
        calls = (([], 0), ([], 1), ([], 2))
        inner = "        try:\n            xs.append('inner')\n        finally:\n            xs.append('nested')\n"
        self.assert_same(self._nested_finally(inner), *calls)
        self.assert_same(self._nested_finally(inner + "        xs.append('tail')\n"), *calls)
        self.assert_same(self._nested_finally(inner, "    except KeyError:\n        xs.append('key')\n"), *calls)

    @unittest.skipIf(sys.version_info[:2] == (3, 10), "3.10 rebuilds the nested finally wrongly (#378)")
    def test_finally_inside_a_clause_whose_body_always_raises(self):
        raising = "        try:\n            xs.append('inner')\n            raise KeyError\n        finally:\n            xs.append('nested')\n"
        self.assert_same(self._nested_finally(raising), ([], 0), ([], 1), ([], 2))


if __name__ == "__main__":
    unittest.main()
