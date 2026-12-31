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


def _instrs(source):
    code = compile(source, "<t>", "exec")
    fn = next(c for c in code.co_consts if hasattr(c, "co_code"))
    instrs = [BytecodeInstruction(i.opcode, i.opname, i.arg, i.argval, i.offset,
                                  i.starts_line, i.is_jump_target)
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
        self.assertEqual(graph.dump(), "cfg blocks=0 edges=0 entry=-")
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
            "cfg blocks=2 edges=4 entry=0",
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


if __name__ == "__main__":
    unittest.main()
