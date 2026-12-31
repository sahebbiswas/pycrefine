"""
The decompiler's working state, declared in one place.

A decompiler instance used to grow attributes in several methods (the prescans created
their results as they ran), and every sub-decompiler copied an ad-hoc subset by hand. The
state is now three small objects, each with all of its fields declared here:

``PrescanState``
    What the analysis passes found before emission starts: offsets to suppress, jump
    classifications, where blocks start and end. Written by the ``_prescan_*`` passes;
    read while replaying instructions.

``EmissionState``
    Bookkeeping that changes while instructions are replayed: open except headers, text
    deferred until a merge label, names bound by ``except ... as``.

``DocState``
    Where a docstring was found and how many output lines it took.

A sub-decompiler that renders part of the code (an except handler, say) starts from fresh
state and receives exactly what the ``for_handler_section`` methods below hand over.
``tests/test_state.py`` pins that list.
"""
from dataclasses import dataclass, field, fields
from typing import Any, Dict, List, Optional, Set, Tuple


# These are deliberate data holders: one field per fact, grouped by who writes it.
@dataclass
class PrescanState:  # pylint: disable=too-many-instance-attributes
    # --- while loops (_prescan_while_loops) --------------------------------------------
    inverted_guards: Dict[int, int] = field(default_factory=dict)    # guard offset -> body start, for a while loop that leaves by jumping back to an enclosing loop
    relocated_exits: Dict[int, List[int]] = field(default_factory=dict)  # offset where a loop ends -> offsets of the exit block (a `return`) the compiler placed inside it
    after_with: Dict[int, List[List[int]]] = field(default_factory=dict)  # end offset of a with block -> offsets of the code that only its exit handler reaches
    relocated_suppress: Set[int] = field(default_factory=set)        # offsets of exit blocks emitted after their loop instead of in place
    loop_exit_jumps: Set[int] = field(default_factory=set)          # jumps back to an enclosing loop that only leave a while loop
    while_body_offsets: Set[int] = field(default_factory=set)       # where a while body starts, to drop the repeated condition
    while_header_targets: Dict[int, int] = field(default_factory=dict)  # body start -> guard POP_JUMP offset
    while_true_loop_nops: Set[int] = field(default_factory=set)     # 3.10-3.13: canonical loop NOP of a while-True whose closing edge targets the instruction after it
    duplicate_while_ends: Dict[int, List[int]] = field(default_factory=dict)  # 3.9: shared head -> ends of the nested while-True loops headed there, outermost first
    while_true_ends: Set[int] = field(default_factory=set)          # end offsets of while-True loops
    inner_back_jumps: Dict[int, int] = field(default_factory=dict)  # inner back-jump -> the back-edge that closes the loop
    loop_ends: Dict[int, int] = field(default_factory=dict)  # loop head -> offset past its closing back-edge (a cache of `_loop_end_after`, reset with `inner_back_jumps`)
    dup_guard_exits: Set[int] = field(default_factory=set)          # exit targets of suppressed bottom-of-loop condition copies, and (3.10/3.11) the repeated implicit return after one
    for_iter_targets: Set[int] = field(default_factory=set)         # jump targets of FOR_ITER (3.9 break detection)
    # --- `and` / `or` as values (_prescan_value_boolops) -------------------------------
    boolop_or_pop: Dict[int, Any] = field(default_factory=dict)     # 3.9-3.10: offset -> (op, target) for *_OR_POP jumps
    boolop_copy: Dict[int, Any] = field(default_factory=dict)       # 3.12+: COPY offset -> (op, target, resume offset)
    boolop_groups: Dict[int, Any] = field(default_factory=dict)     # 3.9-3.10: plain POP_JUMP offset -> (op, target)
    # --- conditional expressions and compound conditions -------------------------------
    ternary_jumps: Dict[int, Any] = field(default_factory=dict)     # jump offset -> how to render the conditional expression
    chain_values: Dict[int, Tuple[List[str], list, int]] = field(default_factory=dict)  # 3.12+: chained comparison used as a value
    ternary_suppress: Set[int] = field(default_factory=set)         # instruction offsets a ternary already covers
    compound_cond_map: Dict[int, str] = field(default_factory=dict)  # controlling offset -> combined condition text
    compound_suppress: Set[int] = field(default_factory=set)        # instruction offsets a compound condition already covers
    # --- try / except / finally / with (_prescan_try_structure) ------------------------
    try_nop_offsets: Set[int] = field(default_factory=set)          # NOPs that mark where a try starts
    nop_to_push_exc: Dict[int, int] = field(default_factory=dict)   # try NOP -> its PUSH_EXC_INFO
    nop_to_finally_merge: Dict[int, int] = field(default_factory=dict)  # try NOP -> finally start, for try/finally without except
    suppress_push_exc_offsets: Set[int] = field(default_factory=set)  # PUSH_EXC_INFO that opens a handler rendered elsewhere
    push_exc_to_finally_merge: Dict[int, List[int]] = field(default_factory=dict)  # merge offset -> handler entry points that rejoin there
    finally_merge_offsets: Set[int] = field(default_factory=set)    # merge labels where deferred finally/except text is emitted
    except_only_merge_offsets: Set[int] = field(default_factory=set)
    outer_handlers: Set[int] = field(default_factory=set)           # handlers of a try whose body is only another try
    outer_finally_merges: Set[int] = field(default_factory=set)     # merge labels whose `finally` belongs to the try around the one that has the handlers
    finally_body_suppress: Set[int] = field(default_factory=set)
    finally_targets: Set[int] = field(default_factory=set)          # 3.9
    finally_from_handler: Dict[int, int] = field(default_factory=dict)  # 3.9: handler offset -> its RERAISE
    handler_section_suppress: Set[int] = field(default_factory=set)
    wrapper_body_suppress: Set[int] = field(default_factory=set)    # re-raise and with-exit wrappers
    exc_handler_jump_offsets: Set[int] = field(default_factory=set)  # jumps that leave a handler
    exc_handler_continue_offsets: Set[int] = field(default_factory=set)  # ... and those that are a `continue`
    exc_handler_break_offsets: Set[int] = field(default_factory=set)  # ... and those that are a `break` out of a `while`
    handlers_in_clauses: Set[int] = field(default_factory=set)      # handlers of a try written inside an except clause (3.12+)
    exc_cleanup_offsets: Set[int] = field(default_factory=set)      # compiler-generated `e = None; del e`
    header_indent_by_cleanup: Dict[int, int] = field(default_factory=dict)
    bare_clause_entries: Set[int] = field(default_factory=set)      # the POP_TOP that opens a bare `except:` clause, reached when the clause before it does not match
    handler_return_close: Set[int] = field(default_factory=set)     # returns that end an except clause
    explicit_returns: Set[int] = field(default_factory=set)         # `return None` that is in the source
    empty_try_handlers: Dict[int, Any] = field(default_factory=dict)  # try NOP -> handler of a `try: pass`
    empty_try_skip: Set[int] = field(default_factory=set)           # NOPs of such a statement
    else_starts: Dict[int, int] = field(default_factory=dict)       # else start offset -> else end offset
    try_else: Dict[int, int] = field(default_factory=dict)          # 3.11+: where a try's else clause starts -> where it ends
    try_else_handlers: Dict[int, int] = field(default_factory=dict)  # 3.11+: where a try's else clause starts -> the offset of that try's first handler
    exit_only_finally: Dict[int, int] = field(default_factory=dict)  # 3.11+: try/except/finally nothing leaves normally: handlers start -> its re-raise handler
    with_exit_suppress_offsets: Set[int] = field(default_factory=set)  # with-exit epilogue instructions
    with_exit_suppress: Set[int] = field(default_factory=set)       # 3.14
    with_body_end: Dict[int, int] = field(default_factory=dict)     # first protected offset of a with body -> where it ends
    with_exit_owner: Dict[int, int] = field(default_factory=dict)   # POP_TOP of an inlined __exit__ call -> its with's body start

    def for_handler_section(self) -> "PrescanState":
        """
        The analysis a sub-decompiler of an except handler starts from: empty, except for
        what describes the code around the handler (how handlers are left, where while
        loops start, which copies of their conditions are suppressed), which it shares with its parent.
        """
        state = PrescanState()
        state.exc_handler_jump_offsets = self.exc_handler_jump_offsets
        state.exc_handler_continue_offsets = self.exc_handler_continue_offsets
        state.exc_handler_break_offsets = self.exc_handler_break_offsets
        state.handlers_in_clauses = self.handlers_in_clauses
        state.bare_clause_entries = self.bare_clause_entries
        state.while_header_targets = self.while_header_targets
        state.while_true_loop_nops = self.while_true_loop_nops
        state.duplicate_while_ends = self.duplicate_while_ends
        state.while_body_offsets = self.while_body_offsets
        state.dup_guard_exits = self.dup_guard_exits
        state.with_exit_suppress_offsets = self.with_exit_suppress_offsets
        state.with_body_end = self.with_body_end
        state.with_exit_owner = self.with_exit_owner
        return state


@dataclass
class EmissionState:  # pylint: disable=too-many-instance-attributes
    except_header_indents: List[int] = field(default_factory=list)  # indent levels of the except headers being emitted
    except_end_offsets: List[int] = field(default_factory=list)     # end offsets of exception regions
    with_header_slots: List[int] = field(default_factory=list)      # positions in except_header_indents that a `with` recorded
    exc_as_store_offset: int = -1                                   # the `as e` STORE to skip
    exc_bound_names: Set[str] = field(default_factory=set)          # every name bound by `except ... as`
    deferred_finally_lines: Dict[int, List[str]] = field(default_factory=dict)  # merge offset -> rendered finally body
    deferred_except_lines: Dict[int, List[str]] = field(default_factory=dict)   # merge offset -> rendered handler
    deferred_outer_except_lines: Dict[int, List[str]] = field(default_factory=dict)  # merge offset -> handlers of the try around the one that rejoins there
    relocated_indent: Dict[int, int] = field(default_factory=dict)  # end offset of a loop with a relocated exit block -> indent of its header
    pending_finally_merge: Optional[int] = None                     # merge offset awaiting emission
    boolop_pending: List[Any] = field(default_factory=list)         # operators opened but not yet joined
    else_stack_snapshots: Dict[int, List[Any]] = field(default_factory=dict)  # second arm's offset -> stack to restore
    open_with_sentinels: List[Any] = field(default_factory=list)    # 3.14: (body end, body start) of open with bodies
    annotations: List[Any] = field(default_factory=list)            # 3.14: (number or None, name, text) of this body's annotations
    annotation_marks: List[Any] = field(default_factory=list)       # 3.14 class: (number, line index, indent) of annotations that ran before `__annotate__` was seen
    pei_indents: Dict[int, int] = field(default_factory=dict)
    pending_else: List[Tuple[int, List[str]]] = field(default_factory=list)  # (indent of the try, rendered else clause) waiting for its handlers
    finally_wrapper_indent: Dict[int, int] = field(default_factory=dict)  # 3.9
    next_clause_indent: Dict[int, int] = field(default_factory=dict)  # 3.9: entry of the next except clause -> indent of its header, as the clause before it wrote it
    kw_names: Any = ()                                              # keyword names of the call being built
    tuple_assign: Optional[Tuple[int, bool, int]] = None            # open tuple assignment: (index in `reconstructed` of its first line, whether the stores run in reverse, index in `instructions` of its last store)

    def for_handler_section(self) -> "EmissionState":
        """A handler's sub-decompiler starts at indent level 0 with nothing open."""
        state = EmissionState()
        state.except_header_indents = [0]
        return state


@dataclass
class DocState:
    doc_load_offset: Optional[int] = None                           # LOAD_CONST of a module/class docstring
    class_doc_store_offsets: Dict[int, str] = field(default_factory=dict)  # STORE_NAME __doc__ of a class docstring
    doc_line_count: int = 0                                         # output lines the docstring takes


# Which state object holds each field; used by the tools that rename and check references.
FIELD_OWNER: Dict[str, str] = {f.name: group for group, cls in
                               (("prescan", PrescanState), ("emit", EmissionState), ("doc", DocState))
                               for f in fields(cls)}
