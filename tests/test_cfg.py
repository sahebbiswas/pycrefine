"""Explicit CFG over version-neutral evidence (#81, shadow).

The same source is compiled by the running interpreter, so the suite on each of
3.9-3.15 checks that layout: SETUP_* intervals on 3.9/3.10, exception-table
intervals on 3.11+, cold handlers on 3.14/3.15. Assertions are on the block/edge
vocabulary (leaders, edge kinds, polarity, interval identity, reachability), never
on raw offsets except where a leader is defined by one, so they state the
cross-layout contract region recovery (#459) will consume. Shapes the compiler
will not emit (an empty stream, a target outside it, a self-loop block) are built
from synthetic evidence instead.
"""
import dataclasses
import dis
import unittest

from pycrefine.analysis import (CodeEvidence, EdgeKind, EvidenceEdge, ExitKind,
                                IntervalSource, ProtectedInterval, build_cfg,
                                cfg_from_evidence, extract_evidence, parse_exception_table)
from pycrefine.instructions import BytecodeInstruction


def _line(ins):
    # BytecodeInstruction.starts_line is a line number; dis reports a bool
    # flag there on 3.13+.
    if isinstance(ins.starts_line, bool):
        # Match production normalisation (decompiler/base.py): a false flag
        # is not a line start; a true flag's number is in line_number.
        return getattr(ins, "line_number", None) if ins.starts_line else None
    return ins.starts_line


def _instrs(source):
    code = compile(source, "<t>", "exec")
    fn = next(c for c in code.co_consts if hasattr(c, "co_code"))
    instrs = [BytecodeInstruction(i.opcode, i.opname, i.arg, i.argval,
                                  i.offset, _line(i), i.is_jump_target)
              for i in dis.get_instructions(fn)]
    table = getattr(fn, "co_exceptiontable", b"")
    return instrs, parse_exception_table(table) if table else ()


def _cfg(source):
    instrs, entries = _instrs(source)
    return build_cfg(instrs, entries), instrs


def _synthetic(offsets, edges, intervals=()):
    instrs = [BytecodeInstruction(0, "NOP", None, None, offset, None, False)
              for offset in offsets]
    return cfg_from_evidence(instrs, CodeEvidence(tuple(intervals), tuple(edges)))


class _CfgAssertions(unittest.TestCase):
    """Invariants every graph must satisfy, whatever layout produced it."""

    def assert_graph_invariants(self, graph, instrs):
        # Blocks partition the instruction offsets, in order, entry first.
        self.assertEqual([offset for block in graph.blocks for offset in block.offsets],
                         sorted({ins.offset for ins in instrs}))
        self.assertEqual([block.identity for block in graph.blocks],
                         list(range(len(graph.blocks))))
        if graph.blocks:
            self.assertEqual(graph.entry_block, 0)
            self.assertTrue(graph.blocks[0].reachable)
        # Predecessors and successors agree with each other and with the edges.
        for block in graph.blocks:
            self.assertEqual(graph.predecessors(block.identity), block.predecessors)
            self.assertEqual(graph.successors(block.identity), block.successors)
            for successor in block.successors:
                self.assertIn(block.identity, graph.blocks[successor].predecessors)
            for predecessor in block.predecessors:
                self.assertIn(block.identity, graph.blocks[predecessor].successors)
            self.assertEqual(block.reachable, block in graph.reachable_blocks())
        for edge in graph.edges:
            if edge.connects_blocks:
                self.assertIn(edge.target_block, graph.successors(edge.source_block))
                self.assertIn(edge.source_block, graph.predecessors(edge.target_block))
            else:
                # Exit and external edges are recorded, never successors.
                self.assertIsNone(edge.target_block)
        # Ownership is #459's job: the graph never names a break or a continue.
        self.assertNotIn(ExitKind.BREAK, {edge.exit_kind for edge in graph.edges})
        self.assertNotIn(ExitKind.CONTINUE, {edge.exit_kind for edge in graph.edges})


class TestBlocksAndBranches(_CfgAssertions):

    def test_straight_line_code_is_one_block_with_a_recorded_exit(self):
        graph, instrs = _cfg("def f():\n    x = 1\n    y = 2\n    return x + y\n")
        self.assert_graph_invariants(graph, instrs)
        self.assertEqual(len(graph.blocks), 1)
        exits = graph.edges_of(EdgeKind.EXIT)
        self.assertEqual([edge.exit_kind for edge in exits], [ExitKind.RETURN])
        self.assertTrue(exits[0].is_exit)
        self.assertEqual(graph.successors(0), ())

    def test_nested_branches_split_at_targets_and_fallthroughs(self):
        graph, instrs = _cfg(
            "def f(a, b):\n    if a:\n        if b:\n            return 1\n"
            "        return 2\n    elif b:\n        return 3\n    return 4\n")
        self.assert_graph_invariants(graph, instrs)
        conditionals = graph.edges_of(EdgeKind.CONDITIONAL)
        # The outer if, the inner if and the elif each branch, on every layout.
        self.assertGreaterEqual(len({edge.source_block for edge in conditionals}), 3)
        self.assertTrue(all(edge.polarity in (True, False) for edge in conditionals))
        starts = {block.start_offset for block in graph.blocks}
        for edge in conditionals:
            # A jump target is a leader, and so is the fallthrough after the jump:
            # the companion edge carries the opposite polarity into that block.
            self.assertIn(edge.target_offset, starts)
            companions = [other for other in graph.edges
                          if other.source_offset == edge.source_offset
                          and other.kind is EdgeKind.NORMAL
                          and other.polarity is not None]
            self.assertEqual(len(companions), 1)
            self.assertIs(companions[0].polarity, not edge.polarity)
            self.assertIn(companions[0].target_offset, starts)
        self.assertEqual(graph.unreachable_blocks(), ())

    def test_a_loop_yields_back_edges_to_a_leader(self):
        graph, instrs = _cfg(
            "def f(xs):\n    for x in xs:\n        if x:\n            continue\n"
            "    while xs:\n        xs = xs[1:]\n    return xs\n")
        self.assert_graph_invariants(graph, instrs)
        backs = [edge for edge in graph.edges if edge.is_back]
        self.assertTrue(backs)
        # is_back alone would be satisfied by a backward conditional on layouts
        # that emit one; the unconditional BACK kind itself must be present.
        self.assertTrue(graph.edges_of(EdgeKind.BACK))
        starts = {block.start_offset for block in graph.blocks}
        for edge in backs:
            self.assertIn(edge.target_offset, starts)
            self.assertLessEqual(edge.target_block, edge.source_block)
            self.assertTrue(graph.blocks[edge.target_block].reachable)
        # The for-loop exit is the conditional's false outcome, on every layout.
        self.assertIn(False, {edge.polarity
                              for edge in graph.edges_of(EdgeKind.CONDITIONAL)})

    def test_raise_and_reraise_exits_are_recorded_not_successors(self):
        graph, instrs = _cfg(
            "def f():\n    try:\n        g()\n    except ValueError:\n        raise\n"
            "    raise RuntimeError('x')\n")
        self.assert_graph_invariants(graph, instrs)
        exit_kinds = {edge.exit_kind for edge in graph.edges_of(EdgeKind.EXIT)}
        self.assertIn(ExitKind.RAISE, exit_kinds)
        self.assertIn(ExitKind.RERAISE, exit_kinds)
        for edge in graph.edges_of(EdgeKind.EXIT):
            self.assertIsNone(edge.target_offset)
            self.assertIsNone(edge.target_block)


class TestExceptionAndCleanupEdges(_CfgAssertions):

    def assert_transfer_edges(self, graph, kind):
        transfers = graph.edges_of(kind)
        self.assertTrue(transfers)
        by_identity = {interval.identity: interval for interval in graph.intervals}
        for edge in transfers:
            interval = by_identity[edge.interval_identity]
            # The transfer leaves the interval-start block, which starts at the
            # interval, and lands on the handler block, which starts at the target.
            self.assertEqual(graph.blocks[edge.source_block].start_offset, interval.start)
            self.assertEqual(graph.blocks[edge.target_block].start_offset,
                             interval.handler_target)
            self.assertTrue(graph.blocks[edge.target_block].reachable)
            self.assertIsNone(edge.exit_kind)
        return transfers

    def test_try_except_yields_an_exception_edge_per_interval(self):
        graph, instrs = _cfg(
            "def f():\n    try:\n        g()\n    except ValueError:\n        h()\n"
            "    return 1\n")
        self.assert_graph_invariants(graph, instrs)
        transfers = self.assert_transfer_edges(graph, EdgeKind.EXCEPTION)
        # Every interval's transfer is present exactly once, by identity.
        served = [edge.interval_identity
                  for edge in graph.edges_of(EdgeKind.EXCEPTION)
                  + graph.edges_of(EdgeKind.CLEANUP)]
        self.assertEqual(sorted(served),
                         sorted(interval.identity for interval in graph.intervals))
        self.assertTrue(transfers)

    def test_try_finally_yields_cleanup_edges(self):
        graph, instrs = _cfg(
            "def f():\n    try:\n        g()\n    finally:\n        h()\n    return 1\n")
        self.assert_graph_invariants(graph, instrs)
        self.assert_transfer_edges(graph, EdgeKind.CLEANUP)
        self.assertIn(ExitKind.RERAISE,
                      {edge.exit_kind for edge in graph.edges_of(EdgeKind.EXIT)})

    def test_a_with_statement_yields_cleanup_edges(self):
        graph, instrs = _cfg("def f():\n    with g() as x:\n        h(x)\n")
        self.assert_graph_invariants(graph, instrs)
        self.assert_transfer_edges(graph, EdgeKind.CLEANUP)

    def test_no_block_spans_a_protected_interval_boundary(self):
        graph, instrs = _cfg(
            "def f(c):\n    try:\n        if c:\n            return 1\n"
            "        g()\n    except ValueError:\n        h()\n"
            "    finally:\n        i()\n")
        self.assert_graph_invariants(graph, instrs)
        in_stream = {ins.offset for ins in instrs}
        for interval in graph.intervals:
            for boundary in (interval.start, interval.end):
                if boundary not in in_stream:
                    continue
                for block in graph.blocks:
                    self.assertFalse(any(offset < boundary for offset in block.offsets)
                                     and any(offset >= boundary
                                             for offset in block.offsets),
                                     (interval, boundary, block))

    def test_cross_layout_vocabulary_is_the_same_for_each_construct(self):
        # The assertions themselves are the identity claim: the same edge and exit
        # vocabulary must appear whichever layout compiled the source.
        cases = [
            ("def f():\n    try:\n        g()\n    except ValueError:\n        h()\n",
             {EdgeKind.EXCEPTION}, set()),
            ("def f():\n    try:\n        g()\n    finally:\n        h()\n",
             {EdgeKind.CLEANUP}, {ExitKind.RERAISE}),
            ("def f():\n    with g() as x:\n        h(x)\n",
             {EdgeKind.CLEANUP}, set()),
            ("def f(xs):\n    for x in xs:\n        g(x)\n    return xs\n",
             {EdgeKind.CONDITIONAL}, {ExitKind.RETURN}),
        ]
        for source, kinds, exit_kinds in cases:
            graph, instrs = _cfg(source)
            self.assert_graph_invariants(graph, instrs)
            self.assertTrue(kinds <= {edge.kind for edge in graph.edges}, source)
            self.assertTrue(exit_kinds <= {edge.exit_kind for edge in graph.edges}, source)


class TestSyntheticShapes(_CfgAssertions):
    """Shapes extraction can describe but the compiler will not emit on request."""

    def test_an_empty_instruction_list_is_an_empty_graph(self):
        graph = build_cfg([])
        self.assertEqual(graph.blocks, ())
        self.assertEqual(graph.edges, ())
        self.assertIsNone(graph.entry_block)
        self.assertEqual(graph.dump(),
                         "cfg blocks=0 edges=0 entry=- cleanup=- "
                         "pop_stubs=- jump_stubs=- explicit_jumps=- "
                         "cleanup_jumps=- threaded_tails=- guard_only=- "
                         "head_markers=- same_line_branches=- "
                         "later_line_jump_stubs=- work_branches=- break_copies=- "
                         "branch_lines=- jump_lines=- for_iter=- max_block_lines=-")
        # Evidence recorded against no stream keeps its edges, blockless.
        recorded = cfg_from_evidence(
            [], CodeEvidence((), (EvidenceEdge(0, None, EdgeKind.EXIT,
                                               exit_kind=ExitKind.RETURN),)))
        self.assertEqual(len(recorded.edges), 1)
        self.assertIsNone(recorded.edges[0].source_block)
        self.assertTrue(recorded.edges[0].is_exit)

    def test_a_target_outside_the_stream_is_recorded_not_a_successor(self):
        graph = _synthetic([0, 2, 4], [
            EvidenceEdge(0, 999, EdgeKind.NORMAL),          # unconditional, outside
            EvidenceEdge(2, None, EdgeKind.EXIT, exit_kind=ExitKind.RETURN),
            EvidenceEdge(4, 0, EdgeKind.BACK, is_back=True),
        ])
        external = [edge for edge in graph.edges if edge.is_external]
        self.assertEqual(len(external), 1)
        self.assertEqual(external[0].target_offset, 999)
        self.assertIsNone(external[0].target_block)
        self.assertNotIn(999, graph.successors(external[0].source_block))
        # The fallthrough after the outside jump and after the exit are leaders.
        self.assertEqual([block.offsets for block in graph.blocks], [(0,), (2,), (4,)])

    def test_a_conditional_target_is_a_leader_by_that_rule_alone(self):
        # Offset 6 is no other kind of leader: not the entry, not an interval
        # boundary or handler target (there are no intervals), and not a
        # transfer fallthrough (the conditional's fallthrough is 2, and the
        # only exit is last). Compiled code masks this rule, because a
        # conditional target there is usually also reached some other way;
        # here removing CONDITIONAL from the target-leader rule merges
        # (2, 4) and (6, 8) into one block and fails this test.
        graph = _synthetic([0, 2, 4, 6, 8], [
            EvidenceEdge(0, 6, EdgeKind.CONDITIONAL, polarity=False),
            EvidenceEdge(0, 2, EdgeKind.NORMAL, polarity=True),
            EvidenceEdge(8, None, EdgeKind.EXIT, exit_kind=ExitKind.RETURN),
        ])
        self.assertEqual([block.offsets for block in graph.blocks],
                         [(0,), (2, 4), (6, 8)])
        conditional = graph.edges_of(EdgeKind.CONDITIONAL)[0]
        self.assertEqual(graph.blocks[conditional.target_block].start_offset, 6)

    def test_an_unreachable_block_is_reported_as_written(self):
        graph = _synthetic([0, 2, 4, 6], [
            EvidenceEdge(0, 2, EdgeKind.NORMAL),
            EvidenceEdge(2, None, EdgeKind.EXIT, exit_kind=ExitKind.RETURN),
            EvidenceEdge(4, 6, EdgeKind.NORMAL),
            EvidenceEdge(6, None, EdgeKind.EXIT, exit_kind=ExitKind.RAISE),
        ])
        # Plain fallthrough targets are not leaders; the fallthrough after the
        # first exit is, so the dead run is its own block.
        self.assertEqual([block.offsets for block in graph.reachable_blocks()],
                         [(0, 2)])
        self.assertEqual([block.offsets for block in graph.unreachable_blocks()],
                         [(4, 6)])

    def test_a_self_loop_edge_is_kept_and_lists_the_block_twice(self):
        graph = _synthetic([0, 2], [
            EvidenceEdge(0, 2, EdgeKind.NORMAL),
            EvidenceEdge(2, 0, EdgeKind.CONDITIONAL, polarity=True, is_back=True),
            EvidenceEdge(2, 2, EdgeKind.NORMAL, polarity=False),
        ])
        # The companion fallthrough target is the jump itself, already in the
        # block, so the block stays whole and both transfers are self-edges.
        self.assertEqual(len(graph.blocks), 1)
        self.assertEqual(graph.successors(0), (0,))
        self.assertEqual(graph.predecessors(0), (0,))
        self.assertTrue(any(edge.is_back and edge.source_block == edge.target_block == 0
                            for edge in graph.edges))

    def test_an_interval_start_between_instructions_uses_its_block(self):
        interval = ProtectedInterval(0, 3, 6, 6, 0, False, IntervalSource.EXCEPTION_TABLE)
        graph = _synthetic([0, 2, 4, 6], [
            EvidenceEdge(0, 2, EdgeKind.CONDITIONAL, polarity=False),
            EvidenceEdge(0, 2, EdgeKind.NORMAL, polarity=True),
            EvidenceEdge(2, 4, EdgeKind.NORMAL),
            EvidenceEdge(3, 6, EdgeKind.EXCEPTION, interval_identity=0),
            EvidenceEdge(4, 6, EdgeKind.NORMAL),
            EvidenceEdge(6, None, EdgeKind.EXIT, exit_kind=ExitKind.RERAISE),
        ], intervals=[interval])
        transfer = graph.edges_of(EdgeKind.EXCEPTION)[0]
        self.assertEqual(graph.blocks[transfer.source_block].offsets, (2, 4))
        self.assertEqual(graph.blocks[transfer.target_block].start_offset, 6)

    def test_an_unknown_block_identity_is_an_error(self):
        graph = _synthetic([0], [EvidenceEdge(0, None, EdgeKind.EXIT,
                                              exit_kind=ExitKind.RETURN)])
        with self.assertRaises(IndexError):
            graph.successors(1)
        with self.assertRaises(IndexError):
            graph.predecessors(-1)
        self.assertIsNone(graph.block_at(999))


class TestDeterminismAndPurity(_CfgAssertions):

    SOURCE = ("def f(xs):\n    try:\n        for x in xs:\n            if x:\n"
              "                break\n    except ValueError:\n        h()\n"
              "    finally:\n        i()\n    return xs\n")

    def test_the_dump_is_deterministic_and_input_order_independent(self):
        instrs, entries = _instrs(self.SOURCE)
        graph = build_cfg(instrs, entries)
        self.assert_graph_invariants(graph, instrs)
        self.assertEqual(graph.dump(), build_cfg(instrs, entries).dump())
        self.assertEqual(build_cfg(list(reversed(instrs)), entries), graph)
        evidence = extract_evidence(instrs, entries)
        shuffled = cfg_from_evidence(list(reversed(instrs)), CodeEvidence(
            tuple(reversed(evidence.intervals)), tuple(reversed(evidence.edges))))
        self.assertEqual(shuffled, graph)
        self.assertEqual(shuffled.dump(), graph.dump())
        # Block lines come in identity order, then edges, then intervals.
        lines = graph.dump().splitlines()
        self.assertTrue(lines[0].startswith("cfg blocks=%d " % len(graph.blocks)))
        block_lines = [line for line in lines if line.startswith("block ")]
        self.assertEqual([int(line.split()[1]) for line in block_lines],
                         list(range(len(graph.blocks))))

    def test_the_dump_spells_out_a_small_graph(self):
        graph = _synthetic([0, 2], [
            EvidenceEdge(0, 2, EdgeKind.CONDITIONAL, polarity=False),
            EvidenceEdge(0, 2, EdgeKind.NORMAL, polarity=True),
            EvidenceEdge(2, None, EdgeKind.EXIT, exit_kind=ExitKind.RETURN),
            EvidenceEdge(2, 999, EdgeKind.NORMAL),
        ])
        self.assertEqual(graph.dump(), "\n".join([
            "cfg blocks=2 edges=4 entry=0 cleanup=- pop_stubs=- jump_stubs=- "
            "explicit_jumps=- cleanup_jumps=- threaded_tails=- guard_only=- "
            "head_markers=- same_line_branches=- later_line_jump_stubs=- "
            "work_branches=- break_copies=- branch_lines=-,- jump_lines=-,- for_iter=- max_block_lines=-,-",
            "block 0 offsets=0 reachable=yes predecessors=- successors=1",
            "block 1 offsets=2 reachable=yes predecessors=0 successors=-",
            "edge 0->1 kind=conditional polarity=false exit_kind=- interval=- "
            "back=no source_offset=0 target_offset=2",
            "edge 0->1 kind=normal polarity=true exit_kind=- interval=- "
            "back=no source_offset=0 target_offset=2",
            "edge 1->exit kind=exit polarity=- exit_kind=return interval=- "
            "back=no source_offset=2 target_offset=-",
            "edge 1->external kind=normal polarity=- exit_kind=- interval=- "
            "back=no source_offset=2 target_offset=999",
        ]))

    def test_the_graph_is_frozen_and_building_is_pure(self):
        instrs, entries = _instrs(self.SOURCE)
        before = list(instrs)
        graph = build_cfg(instrs, entries)
        self.assertEqual(instrs, before)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            graph.blocks = ()  # type: ignore[misc]
        with self.assertRaises(dataclasses.FrozenInstanceError):
            graph.blocks[0].reachable = False  # type: ignore[misc]


    def test_adjacency_index_matches_filtered_edge_scans(self):
        # Outgoing/incoming buckets keep canonical edge order, so
        # they return exactly what filtering ``edges`` by source or
        # target returned; an identity outside the graph has no
        # edges rather than wrapping or raising.
        instrs, entries = _instrs(self.SOURCE)
        graph = build_cfg(instrs, entries)
        for block in graph.blocks:
            self.assertEqual(
                graph.outgoing_edges(block.identity),
                tuple(edge for edge in graph.edges
                      if edge.source_block == block.identity))
            self.assertEqual(
                graph.incoming_edges(block.identity),
                tuple(edge for edge in graph.edges
                      if edge.target_block == block.identity))
        self.assertEqual(graph.outgoing_edges(len(graph.blocks)), ())
        self.assertEqual(graph.incoming_edges(-1), ())

    def test_stub_blocks_name_cleanup_pop_and_jump_stubs(self):
        # Synthetic opnames/lines: a break threaded to a following return
        # (pop and return on different lines) is a pop stub; a return arm
        # popping the iterator on its own line is not. END_FOR cleanup and
        # a bare jump stub are named separately, and the dump spells all
        # three sets out.
        def instr(offset, opname, line):
            return BytecodeInstruction(0, opname, None, None, offset, line,
                                       False)

        instrs = [
            instr(0, "POP_TOP", 4), instr(2, "RETURN_CONST", 7),
            instr(4, "POP_TOP", 4), instr(6, "RETURN_CONST", 4),
            instr(8, "END_FOR", 2),
            instr(12, "JUMP_FORWARD", 4), instr(14, "RETURN_CONST", 5),
        ]
        edges = [
            EvidenceEdge(0, None, EdgeKind.EXIT, exit_kind=ExitKind.RETURN),
            EvidenceEdge(4, None, EdgeKind.EXIT, exit_kind=ExitKind.RETURN),
            EvidenceEdge(4, 8, EdgeKind.CONDITIONAL, polarity=False),
            EvidenceEdge(8, 12, EdgeKind.CONDITIONAL, polarity=False),
            EvidenceEdge(12, 0, EdgeKind.NORMAL),
            EvidenceEdge(14, None, EdgeKind.EXIT, exit_kind=ExitKind.RETURN),
        ]
        graph = cfg_from_evidence(instrs, CodeEvidence((), tuple(edges)))
        by_start = {block.start_offset: block.identity
                    for block in graph.blocks}
        self.assertEqual(graph.pop_stub_blocks, (by_start[0],))
        self.assertEqual(graph.cleanup_blocks, (by_start[8],))
        self.assertEqual(graph.jump_stub_blocks, (by_start[12],))
        first = graph.dump().splitlines()[0]
        self.assertIn("cleanup=%d" % by_start[8], first)
        self.assertIn("pop_stubs=%d" % by_start[0], first)
        self.assertIn("jump_stubs=%d" % by_start[12], first)

    def test_pop_stub_line_signal_covers_one_line_break_and_semicolon_tail(self):
        # PR #538 round 3: a one-line ``if x: break`` pop does not start
        # its line, and a semicolon tail merges into the pop block; both
        # are pop stubs when entered from the guard branch. A try/else
        # return arm entered by plain fallthrough, whose pop is
        # attributed to the ``else:`` line, is not.
        def instr(offset, opname, line):
            return BytecodeInstruction(0, opname, None, None, offset, line,
                                       False)

        instrs = [
            instr(0, "LOAD_FAST", 3), instr(2, "POP_JUMP_IF_FALSE", None),
            instr(4, "POP_TOP", None), instr(6, "LOAD_CONST", 5),
            instr(8, "RETURN_VALUE", None),
            instr(10, "POP_TOP", 4), instr(12, "LOAD_GLOBAL", 7),
            instr(14, "CALL", None), instr(16, "POP_TOP", None),
            instr(18, "LOAD_CONST", None), instr(20, "RETURN_VALUE", None),
            instr(22, "CALL", 6), instr(24, "POP_TOP", None),
            instr(26, "POP_BLOCK", 7), instr(28, "POP_TOP", None),
            instr(30, "LOAD_CONST", 8), instr(32, "RETURN_VALUE", None),
            instr(34, "RERAISE", 7),
        ]
        edges = [
            EvidenceEdge(2, 10, EdgeKind.CONDITIONAL, polarity=False),
            EvidenceEdge(2, 4, EdgeKind.NORMAL, polarity=True),
            EvidenceEdge(8, None, EdgeKind.EXIT, exit_kind=ExitKind.RETURN),
            EvidenceEdge(20, None, EdgeKind.EXIT, exit_kind=ExitKind.RETURN),
            EvidenceEdge(22, 34, EdgeKind.EXCEPTION, interval_identity=0),
            EvidenceEdge(24, 26, EdgeKind.NORMAL),
            EvidenceEdge(32, None, EdgeKind.EXIT, exit_kind=ExitKind.RETURN),
            EvidenceEdge(34, None, EdgeKind.EXIT, exit_kind=ExitKind.RERAISE),
        ]
        interval = ProtectedInterval(0, 22, 26, 34, 0, False,
                                     IntervalSource.SETUP)
        graph = cfg_from_evidence(instrs, CodeEvidence((interval,),
                                                       tuple(edges)))
        by_start = {block.start_offset: block.identity
                    for block in graph.blocks}
        self.assertEqual(graph.pop_stub_blocks,
                         (by_start[4], by_start[10]))

    def test_pop_stub_line_signal_covers_work_before_break(self):
        # PR #538 round 4: work in the break arm merges into the
        # threaded block, so the iterator pop sits mid-block -- after
        # a call's pop, after a store, or before a jump to the merge.
        # An expression statement's pop before a later return arm is
        # not a break stub.
        def instr(offset, opname, line):
            return BytecodeInstruction(0, opname, None, None, offset, line,
                                       False)

        instrs = [
            # g(); break, threaded to return 2 past the else clause.
            instr(0, "LOAD_GLOBAL", 4), instr(2, "CALL", None),
            instr(4, "POP_TOP", None), instr(6, "POP_TOP", 5),
            instr(8, "RETURN_CONST", 8),
            # y = 1; break, jumping to a separate merge block.
            instr(10, "LOAD_CONST", 4), instr(12, "STORE_FAST", None),
            instr(14, "POP_TOP", None), instr(16, "JUMP_FORWARD", None),
            instr(18, "RETURN_CONST", 8),
            # g(), blank lines, return 1: the expression pop beside
            # the iterator pop is not a break.
            instr(20, "LOAD_GLOBAL", 4), instr(22, "CALL", None),
            instr(24, "POP_TOP", None), instr(26, "POP_TOP", 7),
            instr(28, "RETURN_CONST", None),
        ]
        edges = [
            EvidenceEdge(8, None, EdgeKind.EXIT, exit_kind=ExitKind.RETURN),
            EvidenceEdge(8, 10, EdgeKind.CONDITIONAL, polarity=False),
            EvidenceEdge(16, 18, EdgeKind.NORMAL),
            EvidenceEdge(16, 20, EdgeKind.CONDITIONAL, polarity=False),
            EvidenceEdge(18, None, EdgeKind.EXIT, exit_kind=ExitKind.RETURN),
            EvidenceEdge(28, None, EdgeKind.EXIT, exit_kind=ExitKind.RETURN),
        ]
        graph = cfg_from_evidence(instrs, CodeEvidence((), tuple(edges)))
        by_start = {block.start_offset: block.identity
                    for block in graph.blocks}
        self.assertEqual(graph.pop_stub_blocks,
                         (by_start[0], by_start[10]))

    def test_round5_line_signals_name_explicit_cleanup_threaded_guard(self):
        # PR #538 round 5: work then an explicit continue (jump on a
        # later line than the work) vs a branch-end arm (jump on the
        # work's line); an inline finally copy (try and exit markers
        # on distinct lines, then cleanup work and the jump); a break
        # threaded to a tail two lines past its guard vs a return arm
        # on the next line; and a guard-only branch block vs body
        # work before a duplicated condition, whose line goes back.
        def instr(offset, opname, line):
            return BytecodeInstruction(0, opname, None, None, offset, line,
                                       False)

        instrs = [
            instr(0, "LOAD_FAST", 3), instr(2, "POP_JUMP_IF_FALSE", None),
            instr(4, "LOAD_GLOBAL", 4), instr(6, "CALL", None),
            instr(8, "POP_TOP", None), instr(10, "JUMP_BACKWARD", 5),
            instr(12, "LOAD_GLOBAL", 6), instr(14, "CALL", None),
            instr(16, "POP_TOP", None), instr(18, "JUMP_BACKWARD", None),
            instr(20, "NOP", 4), instr(22, "NOP", 6),
            instr(24, "LOAD_GLOBAL", 7), instr(26, "CALL", None),
            instr(28, "POP_TOP", None), instr(30, "JUMP_BACKWARD", 4),
            instr(32, "LOAD_FAST", 6), instr(34, "POP_JUMP_IF_FALSE", None),
            instr(36, "LOAD_GLOBAL", 8), instr(38, "CALL", None),
            instr(40, "POP_TOP", None), instr(42, "RETURN_CONST", None),
            instr(44, "RETURN_CONST", 7),
            instr(46, "LOAD_CONST", 5), instr(48, "STORE_FAST", None),
            instr(50, "LOAD_FAST", 4),
            instr(52, "POP_JUMP_IF_FALSE", None),
            instr(54, "RETURN_CONST", 9),
        ]
        edges = [
            EvidenceEdge(2, 12, EdgeKind.CONDITIONAL, polarity=False),
            EvidenceEdge(2, 4, EdgeKind.NORMAL, polarity=True),
            EvidenceEdge(10, 0, EdgeKind.BACK),
            EvidenceEdge(18, 0, EdgeKind.BACK),
            EvidenceEdge(18, 20, EdgeKind.CONDITIONAL, polarity=False),
            EvidenceEdge(30, 0, EdgeKind.BACK),
            EvidenceEdge(30, 32, EdgeKind.CONDITIONAL, polarity=False),
            EvidenceEdge(34, 44, EdgeKind.CONDITIONAL, polarity=False),
            EvidenceEdge(34, 36, EdgeKind.NORMAL, polarity=True),
            EvidenceEdge(42, None, EdgeKind.EXIT, exit_kind=ExitKind.RETURN),
            EvidenceEdge(44, None, EdgeKind.EXIT, exit_kind=ExitKind.RETURN),
            EvidenceEdge(44, 46, EdgeKind.CONDITIONAL, polarity=False),
            EvidenceEdge(52, 54, EdgeKind.CONDITIONAL, polarity=False),
            EvidenceEdge(52, 54, EdgeKind.NORMAL, polarity=True),
            EvidenceEdge(54, None, EdgeKind.EXIT, exit_kind=ExitKind.RETURN),
        ]
        graph = cfg_from_evidence(instrs, CodeEvidence((), tuple(edges)))
        by_start = {block.start_offset: block.identity
                    for block in graph.blocks}
        self.assertEqual(graph.explicit_jump_blocks, (by_start[4],))
        self.assertEqual(graph.cleanup_jump_blocks, (by_start[20],))
        self.assertIn(by_start[36], graph.threaded_tail_blocks)
        self.assertNotIn(by_start[44], graph.threaded_tail_blocks)
        self.assertIn(by_start[0], graph.guard_only_blocks)
        self.assertIn(by_start[32], graph.guard_only_blocks)
        self.assertNotIn(by_start[46], graph.guard_only_blocks)
        first = graph.dump().splitlines()[0]
        self.assertIn("explicit_jumps=%d" % by_start[4], first)
        self.assertIn("cleanup_jumps=%d" % by_start[20], first)
        self.assertIn("threaded_tails=", first)
        self.assertIn("guard_only=", first)

    def test_round7_line_signals_name_guard_chain_and_explicit_stub(self):
        # PR #538 round 7: a compound guard chain's second block
        # branches on the first block's line; an explicit continue
        # stub jumps on a later line than its guard, where the
        # body-end stub beside an exiting guard jumps on the guard's
        # line; and work merged before a guard holds an earlier
        # statement line than the branch, where a pure guard does not.
        def instr(offset, opname, line):
            return BytecodeInstruction(0, opname, None, None, offset, line,
                                       False)

        instrs = [
            instr(0, "LOAD_FAST", 3), instr(2, "POP_JUMP_IF_FALSE", None),
            instr(4, "LOAD_FAST", 3), instr(6, "POP_JUMP_IF_FALSE", None),
            instr(8, "LOAD_GLOBAL", 4), instr(10, "JUMP_BACKWARD", None),
            instr(12, "LOAD_GLOBAL", 6), instr(14, "RETURN_VALUE", None),
            instr(16, "LOAD_FAST", 7), instr(18, "POP_JUMP_IF_FALSE", None),
            instr(20, "JUMP_BACKWARD", 8),
            instr(22, "LOAD_GLOBAL", 9), instr(24, "POP_TOP", None),
            instr(26, "LOAD_FAST", 10), instr(28, "POP_JUMP_IF_TRUE", None),
            instr(30, "JUMP_BACKWARD", 10),
            instr(32, "LOAD_GLOBAL", 12), instr(34, "RETURN_VALUE", None),
            instr(36, "LOAD_GLOBAL", 13), instr(38, "CALL", None),
            instr(40, "POP_TOP", None), instr(42, "LOAD_FAST", 14),
            instr(44, "POP_JUMP_IF_FALSE", None),
            instr(46, "RETURN_CONST", 15), instr(48, "RETURN_CONST", 16),
        ]
        edges = [
            EvidenceEdge(2, 12, EdgeKind.CONDITIONAL, polarity=False),
            EvidenceEdge(2, 4, EdgeKind.NORMAL, polarity=True),
            EvidenceEdge(6, 12, EdgeKind.CONDITIONAL, polarity=False),
            EvidenceEdge(6, 8, EdgeKind.NORMAL, polarity=True),
            EvidenceEdge(10, 0, EdgeKind.BACK),
            EvidenceEdge(14, None, EdgeKind.EXIT, exit_kind=ExitKind.RETURN),
            EvidenceEdge(18, 22, EdgeKind.CONDITIONAL, polarity=False),
            EvidenceEdge(18, 20, EdgeKind.NORMAL, polarity=True),
            EvidenceEdge(20, 0, EdgeKind.BACK),
            EvidenceEdge(28, 32, EdgeKind.CONDITIONAL, polarity=True),
            EvidenceEdge(28, 30, EdgeKind.NORMAL, polarity=False),
            EvidenceEdge(30, 0, EdgeKind.BACK),
            EvidenceEdge(34, None, EdgeKind.EXIT, exit_kind=ExitKind.RETURN),
            EvidenceEdge(44, 48, EdgeKind.CONDITIONAL, polarity=False),
            EvidenceEdge(44, 46, EdgeKind.NORMAL, polarity=True),
            EvidenceEdge(46, None, EdgeKind.EXIT, exit_kind=ExitKind.RETURN),
            EvidenceEdge(48, None, EdgeKind.EXIT, exit_kind=ExitKind.RETURN),
        ]
        graph = cfg_from_evidence(instrs, CodeEvidence((), tuple(edges)))
        by_start = {block.start_offset: block.identity
                    for block in graph.blocks}
        self.assertEqual(graph.same_line_branch_blocks, (by_start[4],))
        self.assertEqual(graph.later_line_jump_stub_blocks, (by_start[20],))
        self.assertEqual(graph.work_branch_blocks,
                         (by_start[22], by_start[36]))
        # Branch lines by identity: the compound chain branches on
        # line 3, the guards after it on their own lines.
        self.assertEqual(graph.branch_lines[by_start[0]], 3)
        self.assertEqual(graph.branch_lines[by_start[4]], 3)
        self.assertEqual(graph.branch_lines[by_start[16]], 7)
        self.assertEqual(graph.branch_lines[by_start[22]], 10)
        self.assertEqual(graph.branch_lines[by_start[36]], 14)
        self.assertIsNone(graph.branch_lines[by_start[8]])
        # Jump lines and latest block lines by identity: the
        # explicit stub jumps on line 8, later than its guard's
        # block; the work-before-guard block's latest line is
        # its branch line. No FOR_ITER here.
        self.assertEqual(graph.jump_lines[by_start[20]], 8)
        self.assertEqual(graph.max_block_lines[by_start[16]], 7)
        self.assertEqual(graph.max_block_lines[by_start[22]], 10)
        self.assertEqual(graph.for_iter_blocks, ())
        first = graph.dump().splitlines()[0]
        self.assertIn("same_line_branches=%d" % by_start[4], first)
        self.assertIn("later_line_jump_stubs=%d" % by_start[20], first)
        self.assertIn("work_branches=%d,%d" % (by_start[22], by_start[36]),
                      first)

    def test_round9_line_signals_name_multiline_guard_and_pop_gap(self):
        # PR #538 round 9: a multiline compound guard's second
        # operand sits on a later line than the jump, which carries
        # the statement's opening line, so guard-only reads operand
        # lines and excludes the jump; body work before a duplicated
        # condition still steps back to the condition's line and is
        # not guard-only. A pop merged with code two or more lines
        # later (a loop-else clause sits between break pop and tail)
        # stays a pop stub however it is entered, where a pop whose
        # tail is the next line (a try/else return) is excluded when
        # fallthrough-entered.
        def instr(offset, opname, line):
            return BytecodeInstruction(0, opname, None, None, offset, line,
                                       False)

        instrs = [
            instr(0, "LOAD_FAST", 3), instr(2, "POP_JUMP_IF_FALSE", 3),
            instr(4, "LOAD_FAST", 4), instr(6, "POP_JUMP_IF_FALSE", 3),
            instr(8, "RETURN_CONST", 5),
            instr(10, "LOAD_CONST", 6), instr(12, "STORE_FAST", 6),
            instr(14, "LOAD_FAST", 5), instr(16, "POP_JUMP_IF_FALSE", 6),
            instr(18, "RETURN_CONST", 7), instr(20, "RETURN_CONST", 8),
        ]
        edges = [
            EvidenceEdge(2, 10, EdgeKind.CONDITIONAL, polarity=False),
            EvidenceEdge(2, 4, EdgeKind.NORMAL, polarity=True),
            EvidenceEdge(6, 20, EdgeKind.CONDITIONAL, polarity=False),
            EvidenceEdge(6, 8, EdgeKind.NORMAL, polarity=True),
            EvidenceEdge(8, None, EdgeKind.EXIT, exit_kind=ExitKind.RETURN),
            EvidenceEdge(16, 20, EdgeKind.CONDITIONAL, polarity=False),
            EvidenceEdge(16, 18, EdgeKind.NORMAL, polarity=True),
            EvidenceEdge(18, None, EdgeKind.EXIT, exit_kind=ExitKind.RETURN),
            EvidenceEdge(20, None, EdgeKind.EXIT, exit_kind=ExitKind.RETURN),
        ]
        graph = cfg_from_evidence(instrs, CodeEvidence((), tuple(edges)))
        by_start = {block.start_offset: block.identity
                    for block in graph.blocks}
        self.assertEqual(graph.guard_only_blocks,
                         (by_start[0], by_start[4]))

        instrs = [
            instr(0, "LOAD_FAST", 2), instr(2, "POP_JUMP_IF_FALSE", 2),
            instr(4, "POP_EXCEPT", 3), instr(6, "LOAD_CONST", 6),
            instr(8, "RETURN_VALUE", 6),
            instr(10, "POP_TOP", 7), instr(12, "LOAD_CONST", 8),
            instr(14, "RETURN_VALUE", 8),
        ]
        edges = [
            EvidenceEdge(2, 4, EdgeKind.NORMAL, polarity=True),
            EvidenceEdge(2, 8, EdgeKind.CONDITIONAL, polarity=False),
            EvidenceEdge(8, None, EdgeKind.EXIT, exit_kind=ExitKind.RETURN),
            EvidenceEdge(8, 10, EdgeKind.NORMAL),
            EvidenceEdge(14, None, EdgeKind.EXIT, exit_kind=ExitKind.RETURN),
        ]
        graph = cfg_from_evidence(instrs, CodeEvidence((), tuple(edges)))
        by_start = {block.start_offset: block.identity
                    for block in graph.blocks}
        self.assertEqual(graph.pop_stub_blocks, (by_start[4],))
        # The same gap names the break copy: a handler return's pops
        # sit on the return's line, a break copy's handler-exit pop
        # at least two lines before the tail merged into its block.
        self.assertEqual(graph.break_copy_blocks, (by_start[4],))

        # The gap without handler-exit evidence is a handler raise
        # after a blank line, whose match pops carry no POP_EXCEPT:
        # still a pop stub, not a break copy.
        instrs[2] = instr(4, "POP_TOP", 3)
        graph = cfg_from_evidence(instrs, CodeEvidence((), tuple(edges)))
        by_start = {block.start_offset: block.identity
                    for block in graph.blocks}
        self.assertEqual(graph.pop_stub_blocks, (by_start[4],))
        self.assertEqual(graph.break_copy_blocks, ())

    def test_duplicate_offsets_classify_stubs_order_independently(self):
        # A cache entry sharing the END_FOR offset must not change the
        # classification however the duplicates are ordered.
        def instr(offset, opname):
            return BytecodeInstruction(0, opname, None, None, offset, 2,
                                       False)

        edges = [EvidenceEdge(0, 4, EdgeKind.NORMAL),
                 EvidenceEdge(4, None, EdgeKind.EXIT,
                              exit_kind=ExitKind.RETURN)]
        forward = [instr(0, "END_FOR"), instr(0, "CACHE"),
                   instr(2, "POP_ITER"), instr(4, "RETURN_CONST")]
        backward = list(reversed(forward))
        graphs = [cfg_from_evidence(items, CodeEvidence((), tuple(edges)))
                  for items in (forward, backward)]
        self.assertEqual(graphs[0], graphs[1])
        self.assertEqual(len(graphs[0].cleanup_blocks), 1)


    def test_terminal_signatures_preserve_unique_real_instructions(self):
        def instr(offset, opname, arg=None):
            return BytecodeInstruction(0, opname, arg, arg, offset, 2, False)

        evidence = CodeEvidence((), (EvidenceEdge(
            2, None, EdgeKind.EXIT, exit_kind=ExitKind.RETURN),))
        instructions = [instr(0, "LOAD_CONST", 1), instr(0, "CACHE"),
                        instr(2, "RETURN_VALUE")]
        for order in (instructions, list(reversed(instructions))):
            graph = cfg_from_evidence(order, evidence)
            self.assertEqual(graph.terminal_copy_signatures,
                             ((("LOAD_CONST", 1, 2), ("RETURN_VALUE", None, 2)),))

        ambiguous = instructions + [instr(0, "LOAD_CONST", 2)]
        for order in (ambiguous, list(reversed(ambiguous))):
            self.assertEqual(cfg_from_evidence(order, evidence).terminal_copy_signatures,
                             (None,))



if __name__ == "__main__":
    unittest.main()
