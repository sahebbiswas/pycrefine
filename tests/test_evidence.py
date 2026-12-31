"""Version-neutral evidence extraction (#84 minimum slice, #120 pure pass).

The same source is compiled by the running interpreter, so the suite on each of
3.9-3.15 checks that layout: SETUP_* intervals on 3.9/3.10, exception-table
intervals on 3.11+, cold handlers on 3.14/3.15. Assertions are on the evidence
vocabulary (interval identity, edge kinds, polarity, exit kinds), never on raw
offsets, so they state the cross-layout contract #81/#459 consume.
"""
import dataclasses
import dis
import sys
import unittest

from pycrefine.analysis import (EdgeKind, ExitKind, IntervalSource, extract_evidence,
                                parse_exception_table)
from pycrefine.instructions import BytecodeInstruction


def _evidence(source):
    code = compile(source, "<t>", "exec")
    fn = next(c for c in code.co_consts if hasattr(c, "co_code"))
    instrs = [BytecodeInstruction(i.opcode, i.opname, i.arg, i.argval, i.offset,
                                  i.starts_line, i.is_jump_target)
              for i in dis.get_instructions(fn)]
    table = getattr(fn, "co_exceptiontable", b"")
    return extract_evidence(instrs, parse_exception_table(table) if table else ())


class TestEvidenceVocabulary(unittest.TestCase):

    def test_a_try_yields_protected_intervals_with_identity(self):
        evidence = _evidence("def f():\n    try:\n        g()\n    except ValueError:\n        h()\n")
        self.assertTrue(evidence.intervals)
        identities = [interval.identity for interval in evidence.intervals]
        self.assertEqual(identities, list(range(len(identities))))
        expected = IntervalSource.EXCEPTION_TABLE if sys.version_info >= (3, 11) \
            else IntervalSource.SETUP
        self.assertTrue(all(i.source is expected for i in evidence.intervals))
        self.assertTrue(all(i.start < i.end for i in evidence.intervals))
        transfers = evidence.edges_of(EdgeKind.EXCEPTION) + evidence.edges_of(EdgeKind.CLEANUP)
        self.assertEqual({e.interval_identity for e in transfers}, set(identities))

    def test_explicit_raise_and_bare_raise_are_distinct_exit_kinds(self):
        evidence = _evidence(
            "def f():\n    try:\n        g()\n    except ValueError:\n        raise\n"
            "    raise RuntimeError('x')\n")
        self.assertIn(ExitKind.RAISE, evidence.exit_kinds())
        self.assertIn(ExitKind.RERAISE, evidence.exit_kinds())
        for edge in evidence.edges_of(EdgeKind.EXIT):
            self.assertIsNone(edge.target_offset)

    def test_a_finally_cleanup_serves_the_reraise_path(self):
        evidence = _evidence(
            "def f():\n    try:\n        g()\n    finally:\n        h()\n    return 1\n")
        self.assertIn(ExitKind.RETURN, evidence.exit_kinds())
        self.assertIn(ExitKind.RERAISE, evidence.exit_kinds())
        cleanups = evidence.edges_of(EdgeKind.CLEANUP)
        self.assertTrue(cleanups)  # every layout, SETUP_* included
        # The transfer carries no exit kind: cleanup may suppress, return or
        # raise instead; the handler's RERAISE instruction is its own exit edge.
        self.assertTrue(all(e.exit_kind is None for e in cleanups))

    def test_a_loop_yields_a_back_edge_and_conditional_polarity(self):
        evidence = _evidence(
            "def f(xs):\n    for x in xs:\n        if x:\n            continue\n    return xs\n")
        backs = [e for e in evidence.edges if e.is_back]
        self.assertTrue(backs)
        conditionals = evidence.edges_of(EdgeKind.CONDITIONAL)
        self.assertTrue(conditionals)
        self.assertTrue(all(e.polarity in (True, False) for e in conditionals))

    def test_break_and_continue_are_not_assigned_here(self):
        # Ownership is #459's job: a jump out of a loop is evidence, its
        # source-level name is not, so extraction never emits these kinds.
        evidence = _evidence(
            "def f(xs):\n    for x in xs:\n        if x:\n            break\n        continue\n")
        self.assertNotIn(ExitKind.BREAK, evidence.exit_kinds())
        self.assertNotIn(ExitKind.CONTINUE, evidence.exit_kinds())

    def test_is_none_and_is_not_none_are_conditional_edges(self):
        evidence = _evidence(
            "def f(x):\n    while x is not None:\n        x = g(x)\n"
            "    if x is None:\n        return 1\n    if x is not None:\n        return 2\n    return 3\n")
        conditionals = evidence.edges_of(EdgeKind.CONDITIONAL)
        self.assertGreaterEqual(len(conditionals), 2)
        self.assertTrue(all(e.polarity in (True, False) for e in conditionals))
        companions = [e for e in evidence.edges_of(EdgeKind.NORMAL) if e.polarity is not None]
        self.assertTrue(companions)
        self.assertNotIn(ExitKind.FALLTHROUGH, evidence.exit_kinds())

    def test_a_with_statement_yields_a_cleanup_interval(self):
        evidence = _evidence("def f():\n    with g() as x:\n        h(x)\n")
        self.assertTrue(evidence.intervals)
        self.assertTrue(evidence.edges_of(EdgeKind.CLEANUP))

    @unittest.skipIf(sys.version_info < (3, 11), "except* is 3.11+")
    def test_an_except_star_handler_is_not_cleanup(self):
        # A long type tuple puts CHECK_EG_MATCH beyond any fixed window; the
        # transfer for the protected body itself must be EXCEPTION, selected
        # by interval identity, not any EXCEPTION edge from a wrapper.
        types = ", ".join("E%d" % i for i in range(14))
        evidence = _evidence(
            "def f():\n    try:\n        g()\n    except* (%s):\n        h()\n" % types)
        body = min(evidence.intervals, key=lambda interval: interval.start)
        transfer = next(e for e in evidence.edges if e.interval_identity == body.identity)
        self.assertIs(transfer.kind, EdgeKind.EXCEPTION)

    def test_nested_try_depth_is_the_layout_stack_depth(self):
        # Depth is handler stack depth as encoded, not source nesting: the
        # table gives the inner body only its innermost handler (depth 0),
        # while the SETUP block stack nests it inside the outer block (1).
        evidence = _evidence(
            "def f():\n    try:\n        try:\n            g()\n"
            "        except ValueError:\n            h()\n"
            "    except TypeError:\n        i()\n")
        # The inner body by identity, not by depth: it transfers to the
        # first handler entry (the inner except), on every layout.
        inner_target = min(i.handler_target for i in evidence.intervals)
        body = min((i for i in evidence.intervals
                    if i.handler_target == inner_target),
                   key=lambda interval: interval.start)
        if sys.version_info >= (3, 11):
            self.assertEqual(body.depth, 0)
            self.assertTrue(any(i.depth >= 1 for i in evidence.intervals))
        else:
            self.assertEqual(body.depth, 1)

    def test_a_conditional_type_expression_is_not_cleanup(self):
        # The type expression jumps inside the handler prologue; following it
        # to the match op must not stop at that jump, on any layout.
        for clause in ("except (ValueError if c else TypeError):",
                       "except c and ValueError:"):
            evidence = _evidence(
                "def f(c):\n    try:\n        g()\n    %s\n        h()\n" % clause)
            body = min(evidence.intervals, key=lambda interval: interval.start)
            transfer = next(e for e in evidence.edges
                            if e.interval_identity == body.identity)
            self.assertIs(transfer.kind, EdgeKind.EXCEPTION, clause)

    @unittest.skipIf(sys.version_info < (3, 11), "except* is 3.11+")
    def test_a_conditional_except_star_type_is_not_cleanup(self):
        evidence = _evidence(
            "def f(c):\n    try:\n        g()\n"
            "    except* (ValueError if c else TypeError):\n        h()\n")
        body = min(evidence.intervals, key=lambda interval: interval.start)
        transfer = next(e for e in evidence.edges if e.interval_identity == body.identity)
        self.assertIs(transfer.kind, EdgeKind.EXCEPTION)

    def test_a_bare_except_handler_is_not_cleanup(self):
        evidence = _evidence("def f():\n    try:\n        g()\n    except:\n        h()\n")
        body = min(evidence.intervals, key=lambda interval: interval.start)
        transfer = next(e for e in evidence.edges if e.interval_identity == body.identity)
        self.assertIs(transfer.kind, EdgeKind.EXCEPTION)

    def test_a_finally_containing_a_typed_except_is_cleanup(self):
        evidence = _evidence(
            "def f():\n    try:\n        g()\n    finally:\n"
            "        try:\n            h()\n        except ValueError:\n            i()\n")
        body = min(evidence.intervals, key=lambda interval: interval.start)
        transfer = next(e for e in evidence.edges if e.interval_identity == body.identity)
        self.assertIs(transfer.kind, EdgeKind.CLEANUP)
        self.assertIsNone(transfer.exit_kind)

    def test_a_branch_exit_splits_the_protected_range(self):
        # On the SETUP layout the return branch pops the block while the
        # other branch is still protected: two ranges, neither covering the
        # return epilogue. The table layout encodes the same split.
        source = ("def f(c):\n    try:\n        if c:\n            return 1\n"
                  "        g()\n    except ValueError:\n        h()\n")
        evidence = _evidence(source)
        body = [i for i in evidence.intervals
                if i.handler_target == min(evidence.intervals,
                                           key=lambda interval: interval.start).handler_target]
        self.assertGreaterEqual(len(body), 2)
        self.assertTrue(all(i.start < i.end for i in body))
        # Coverage, not just shape: g() stays protected, the branch
        # return epilogue is covered by no range serving this handler.
        code = compile(source, "<t>", "exec")
        fn = next(c for c in code.co_consts if hasattr(c, "co_code"))
        instrs = list(dis.get_instructions(fn))
        g_offset = next(i.offset for i in instrs
                        if i.opname.startswith("LOAD_") and i.argval == "g")
        return_offset = next(i.offset for i in instrs
                             if i.opname.startswith("RETURN"))
        self.assertTrue(any(i.start <= g_offset < i.end for i in body))
        self.assertFalse(any(i.start <= return_offset < i.end for i in body))

    def test_a_loop_inside_a_try_keeps_following_code_protected(self):
        source = ("def f(xs):\n    try:\n        for x in xs:\n"
                  "            g(x)\n        h()\n"
                  "    except ValueError:\n        i()\n")
        evidence = _evidence(source)
        body = min(evidence.intervals, key=lambda interval: interval.start)
        transfer = next(e for e in evidence.edges if e.interval_identity == body.identity)
        self.assertIs(transfer.kind, EdgeKind.EXCEPTION)
        self.assertEqual(transfer.target_offset, body.handler_target)
        # The interval must actually cover the code after the loop, not
        # merely classify its handler: truncating it at the loop exit
        # would leave h() unprotected while the assertions above pass.
        code = compile(source, "<t>", "exec")
        fn = next(c for c in code.co_consts if hasattr(c, "co_code"))
        h_offset = next(i.offset for i in dis.get_instructions(fn)
                        if i.opname.startswith("LOAD_") and i.argval == "h")
        # Split ranges group by handler_target; some range serving this
        # handler must cover h().
        self.assertTrue(any(i.start <= h_offset < i.end
                            for i in evidence.intervals
                            if i.handler_target == body.handler_target))

    def test_a_dedicated_assertion_load_is_not_cleanup(self):
        # LOAD_ASSERTION_ERROR (3.9-3.13) and LOAD_COMMON_CONSTANT (3.14+,
        # AssertionError/NotImplementedError in its table) can carry a
        # clause type; a handler whose type load is one of them is a real
        # except, not cleanup. The compiler spells the load LOAD_GLOBAL in
        # a handler today, so rewrite that one instruction in the raw
        # stream evidence consumes.
        source = ("def f():\n    try:\n        g()\n"
                  "    except AssertionError:\n        h()\n")
        code = compile(source, "<t>", "exec")
        fn = next(c for c in code.co_consts if hasattr(c, "co_code"))
        instrs = [BytecodeInstruction(i.opcode, i.opname, i.arg, i.argval,
                                      i.offset, i.starts_line, i.is_jump_target)
                  for i in dis.get_instructions(fn)]
        for opname in ("LOAD_ASSERTION_ERROR", "LOAD_COMMON_CONSTANT"):
            rewritten = [dataclasses.replace(ins, opname=opname)
                         if ins.opname in ("LOAD_GLOBAL", "LOAD_NAME")
                         and ins.argval == "AssertionError" else ins
                         for ins in instrs]
            table = getattr(fn, "co_exceptiontable", b"")
            evidence = extract_evidence(
                rewritten, parse_exception_table(table) if table else ())
            body = min(evidence.intervals, key=lambda interval: interval.start)
            transfer = next(e for e in evidence.edges
                            if e.interval_identity == body.identity)
            self.assertIs(transfer.kind, EdgeKind.EXCEPTION, opname)

    def test_evidence_is_frozen_and_extraction_is_pure(self):
        source = "def f():\n    try:\n        g()\n    except ValueError:\n        raise\n"
        first, second = _evidence(source), _evidence(source)
        self.assertEqual(first, second)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            first.intervals = ()  # type: ignore[misc]


if __name__ == "__main__":
    unittest.main()
