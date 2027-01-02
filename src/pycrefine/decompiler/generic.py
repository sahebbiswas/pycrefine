"""Version-independent decompiler: prescans, opcode handlers and block management."""
import ast
import keyword
import re
import types
from dataclasses import replace
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from .._constants import (
    _AUG_ASSIGN_MAP,
    _FILLER_OPS,
    _VALUE_OPS,
    _COMPOUND_EXPR_OPS,
    _COMPOUND_SKIP,
    _EXC_TYPE_EXPR_OPS,
    _GENERIC_SKIP_OPS,
    _INPLACE_ASSIGN_MAP,
    _IS_COMP_GEN_SKIP,
    _IS_COMP_GEN_STOP,
    _MAX_TERNARY_SEARCH_WINDOW,
    _MAX_TERNARY_SHORT_SEARCH_WINDOW,
    _MAX_WITH_EXIT_SEARCH_WINDOW,
    _NO_INDENT_TYPES,
    _NO_PASS_TYPES,
    _STATEMENT_BOUNDARY_OPS,
    _TERNARY_PURE,
    _TERNARY_SUB_OPS,
    _TERNARY_ARM_ENDS,
    _TERNARY_SKIP,
    _TERNARY_STORES,
    _TRY_HANDLER_EXIT_OPS,
    _TRY_LOOP_HEADS,
    _TRY_SKIP_NOP,
    _UNARY_SYMBOLS,
    _WHILE_TRIVIAL_OPS,
)
from ..codeobj import _is_code
from .base import DecompilerBase
from ..expr import (StackNULL, with_unknown_origin, _AwaitExpr, _YieldExpr, _BoolExpr, _ChainedUnknown, _ChainedValue, _CollectionAccumSentinel, _ConvertedValue, _FString,
                    _ConstantFrozenset, _FStringField, _HashedSetDisplay, _MergedDisplay, _TInterpolation, _TInterpolations, _UnpackAccessor, _unary_operand, is_unknown)
from ..diagnostics import (AMBIGUOUS_EXPRESSION, INTERNAL_ERROR, STACK_UNDERFLOW, UNKNOWN_CONTROL_FLOW,
                           UNSUPPORTED_OPCODE, UNSUPPORTED_VERSION_CONSTRUCT, DecompilationError)
from .state import DocState, EmissionState, PrescanState
from ..instructions import (BytecodeInstruction, _const_repr, _copy_signature, _is_anonymous_func_body,
                            _match_finally_copy, _render_func_tuple, _without_await_parentheses)
from ..analysis import (COMMON_CONSTANT_NAMES, COMMON_CONSTANT_VALUES, HandlerClassification, classify_handlers,
                        split_superinstructions)
from ..postprocess import _string_continuation_rows, collapse_chained_comparisons, post_process_source


# ---------------------------------------------------------------------------
# Generic decompiler (3.10–3.13 primary path)
# ---------------------------------------------------------------------------


# The builtin entries of CPython's LOAD_COMMON_CONSTANT table, by name
# (analysis.common_constants), so a 3.14/3.15 .pyc can be read on another
# interpreter. Only used when ``dis`` cannot resolve the constant itself.
_COMMON_CONSTANT_NAMES = COMMON_CONSTANT_NAMES
# Opcodes that bind or unbind a name: a handler containing one changes which names are local.
_NAME_BINDING_OPS = ("STORE_FAST", "STORE_NAME", "STORE_GLOBAL", "STORE_DEREF",
                     "DELETE_FAST", "DELETE_NAME", "DELETE_GLOBAL", "DELETE_DEREF")

def _owned_handlers(handler: int, entries: list) -> set:
    """
    *handler* and the handlers of everything nested in the code it protects: a try in a
    with body is protected by its own handler, whose code the with's handler protects.
    """
    owned = {handler}
    targets = {e.target for e in entries}
    grew = True
    while grew:
        inner = {t for t in targets - owned
                 if any(e.target in owned and e.start <= t < e.end for e in entries)}
        owned |= inner
        grew = bool(inner)
    return owned


_MAX_MEMBER_TARGET = 40    # the most instructions that load the object and key of an attribute or subscript target


def _unpack_shape(ins: Optional[BytecodeInstruction]) -> Optional[Tuple[int, Optional[int]]]:
    """
    ``(number of targets, index of the starred one or None)`` for an unpacking
    instruction: ``UNPACK_SEQUENCE n``, or ``UNPACK_EX`` with the count before the star
    in the low byte of its operand and the count after it in the high byte (#156).
    """
    if ins is None or not isinstance(ins.arg, int):
        return None
    if ins.opname == "UNPACK_SEQUENCE":
        return ins.arg, None
    if ins.opname == "UNPACK_EX":
        before, after = ins.arg & 0xFF, ins.arg >> 8
        return before + 1 + after, before
    return None


# Instructions that make up a value-context `and`/`or` inside an expression.
_BOOLOP_PARTS = frozenset(("JUMP_IF_TRUE_OR_POP", "JUMP_IF_FALSE_OR_POP", "COPY", "TO_BOOL",
                           "POP_JUMP_IF_TRUE", "POP_JUMP_IF_FALSE", "POP_TOP"))


# Constructs the backends do not rebuild yet, by the opcode that gives them away.
_UNSUPPORTED_CONSTRUCTS = {
    **dict.fromkeys(("MATCH_SEQUENCE", "MATCH_MAPPING", "MATCH_KEYS", "MATCH_CLASS", "GET_LEN"),
                    "match statements are not decompiled (issue #85)"),
    **dict.fromkeys(("GET_AWAITABLE", "GET_AITER", "GET_ANEXT", "END_ASYNC_FOR", "SEND", "END_SEND",
                     "CLEANUP_THROW", "BEFORE_ASYNC_WITH"),
                    "async for and async comprehensions are not decompiled (issue #85)"),
    **dict.fromkeys(("LOAD_FROM_DICT_OR_DEREF", "CALL_INTRINSIC_2"),
                    "type parameters (PEP 695) are not decompiled (issue #85)"),
}

class _CoroutineComprehension(str):
    """The text of an async list, set or dict comprehension that was just called (before 3.12): a coroutine."""


# `async def` functions (CO_COROUTINE, CO_ASYNC_GENERATOR): found by their flags when the function is made.
_CO_COROUTINE = 0x80
_CO_ASYNC_GENERATOR = 0x200

# Opcodes that reach `_op_unknown` and are correctly left out of the source: they set up
# generators and wide operands, or (3.10's `POP_BLOCK`) belong to block-based exception
# handling, which is reported once per code object by `_report_version_gaps`.
_AS_CLEANUP_LENGTH = 3   # LOAD_CONST None; STORE name; DELETE name
# The instructions that can end the clean-up of an `as` name (`e = None; del e`), before a loop's iterator is dropped.
_AS_CLEANUP_OPS = ("STORE_FAST", "DELETE_FAST", "STORE_NAME", "DELETE_NAME", "STORE_DEREF", "DELETE_DEREF",
                   "STORE_GLOBAL", "DELETE_GLOBAL")

# TRACE_RECORD (3.15) is tracing instrumentation the compiler may leave in a .pyc: no source.
_NO_SOURCE_OPS = frozenset(("RETURN_GENERATOR", "GEN_START", "EXTENDED_ARG", "LOAD_LOCALS", "POP_BLOCK",
                           "TRACE_RECORD"))


# Opcode name -> name of the handler method. Built once, merged per backend class by
# `DecompilerGeneric.__init_subclass__` (a backend adds `DISPATCH_OVERRIDES`).
_BASE_DISPATCH: Dict[str, str] = {
    # Loads
    "LOAD_CONST": "_op_load", "LOAD_NAME": "_op_load", "LOAD_FAST": "_op_load",
    "LOAD_GLOBAL": "_op_load", "LOAD_SMALL_INT": "_op_load", "LOAD_FAST_BORROW": "_op_load",
    "LOAD_CONST_BORROW": "_op_load", "LOAD_DEREF": "_op_load",
    "LOAD_FAST_BORROW_LOAD_FAST_BORROW": "_op_load", "LOAD_GLOBAL_MODULE": "_op_load",
    "LOAD_CLOSURE": "_op_load", "LOAD_CLASSDEREF": "_op_load", "LOAD_COMMON_CONSTANT": "_op_load",

    # Stores
    "STORE_NAME": "_op_store", "STORE_FAST": "_op_store", "STORE_GLOBAL": "_op_store",
    "STORE_DEREF": "_op_store",  # closure variable assignment (issue_2, Python 3.9 closures)
    "STORE_ATTR": "_op_store_attr", "STORE_SUBSCR": "_op_store_subscr",

    # Imports
    "IMPORT_NAME": "_op_import_name", "IMPORT_FROM": "_op_import_from",

    # Subscripts
    "BINARY_SLICE": "_op_binary_slice",
    "BINARY_OP": "_op_binary",
    "BINARY_SUBSCR": "_op_binary_subscr",

    # Exceptions
    "RAISE_VARARGS": "_op_raise_varargs", "PUSH_EXC_INFO": "_op_push_exc_info",
    "CHECK_EXC_MATCH": "_op_check_exc_match", "POP_EXCEPT": "_op_cleanup",
    "RERAISE": "_op_cleanup",
    "SETUP_FINALLY": "_op_setup_finally",
    "SETUP_WITH": "_op_setup_with", "BEFORE_WITH": "_op_before_with",
    "WITH_EXCEPT_START": "_op_with_except_start",

    # Functions
    "MAKE_FUNCTION": "_op_make_function", "SET_FUNCTION_ATTRIBUTE": "_op_set_function_attribute",

    # Returns
    "RETURN_VALUE": "_op_return_value", "RETURN_CONST": "_op_return_const",

    # Functions
    "CALL": "_op_call", "CALL_FUNCTION": "_op_call",
    "CALL_FUNCTION_KW": "_op_call", "CALL_FUNCTION_EX": "_op_call",
    "CALL_METHOD": "_op_call", "CALL_KW": "_op_call",
    "KW_NAMES": "_op_kw_names",
    "PUSH_NULL": "_op_push_null",

    # Pops
    "POP_TOP": "_op_pop_top",

    # Load build class
    "LOAD_BUILD_CLASS": "_op_load_build_class",

    # Stack manip
    "ROT_TWO": "_op_stack_manip", "ROT_THREE": "_op_stack_manip", "ROT_FOUR": "_op_stack_manip",
    "COPY": "_op_stack_manip", "SWAP": "_op_stack_manip",
    "DUP_TOP": "_op_dup_top", "DUP_TOP_TWO": "_op_dup_top",

    # Strings
    "FORMAT_VALUE": "_op_fstring", "FORMAT_SIMPLE": "_op_fstring", "FORMAT_WITH_SPEC": "_op_fstring",
    "CONVERT_VALUE": "_op_convert_value",
    "BUILD_STRING": "_op_build_string",
    "BUILD_INTERPOLATION": "_op_build_interpolation", "BUILD_TEMPLATE": "_op_build_template",

    # Jumps
    "JUMP_FORWARD": "_op_jump", "JUMP_BACKWARD": "_op_jump",
    "JUMP_ABSOLUTE": "_op_jump",
    "POP_JUMP_IF_FALSE": "_op_conditional_jump",
    "POP_JUMP_IF_TRUE": "_op_conditional_jump",
    "JUMP_IF_FALSE_OR_POP": "_op_jump_if_false_or_pop",
    "JUMP_IF_TRUE_OR_POP": "_op_jump_if_true_or_pop",
    "POP_JUMP_IF_NONE": "_op_conditional_jump",
    "POP_JUMP_IF_NOT_NONE": "_op_conditional_jump",
    # 3.11 spells the direction in the name of each conditional jump.
    "POP_JUMP_FORWARD_IF_FALSE": "_op_conditional_jump",
    "POP_JUMP_FORWARD_IF_TRUE": "_op_conditional_jump",
    "POP_JUMP_FORWARD_IF_NONE": "_op_conditional_jump",
    "POP_JUMP_FORWARD_IF_NOT_NONE": "_op_conditional_jump",
    "POP_JUMP_BACKWARD_IF_FALSE": "_op_conditional_jump",
    "POP_JUMP_BACKWARD_IF_TRUE": "_op_conditional_jump",
    "POP_JUMP_BACKWARD_IF_NONE": "_op_conditional_jump",
    "POP_JUMP_BACKWARD_IF_NOT_NONE": "_op_conditional_jump",
    "JUMP_IF_NOT_EXC_MATCH": "_op_jump_if_not_exc_match",

    # Unary operators
    "UNARY_NEGATIVE": "_op_unary", "UNARY_POSITIVE": "_op_unary",
    "UNARY_INVERT": "_op_unary", "UNARY_NOT": "_op_unary",
    "CALL_INTRINSIC_1": "_op_unary",   # 3.12+: unary plus is an intrinsic

    # Iteration
    "FOR_ITER": "_op_for_iter",

    # Collections
    "BUILD_TUPLE": "_op_build_collection", "BUILD_LIST": "_op_build_collection",
    "BUILD_SET": "_op_build_collection", "BUILD_MAP": "_op_build_map",
    "BUILD_SLICE": "_op_build_slice",
    "BUILD_CONST_KEY_MAP": "_op_build_const_key_map",
    "GET_ITER": "_op_no_op", "UNPACK_SEQUENCE": "_op_unpack_sequence",
    "UNPACK_EX": "_op_unpack_sequence",
    "LIST_APPEND": "_op_list_append",
    "LIST_TO_TUPLE": "_op_list_to_tuple", "LIST_EXTEND": "_op_list_extend", "DICT_MERGE": "_op_dict_merge",
    "DICT_UPDATE": "_op_dict_merge",
    "SET_ADD": "_op_set_add", "SET_UPDATE": "_op_set_update",
    "MAP_ADD": "_op_map_add",

    # Secondary loads
    "LOAD_ATTR": "_op_load_attr", "LOAD_METHOD": "_op_load_attr",
    "LOAD_SUPER_ATTR": "_op_load_super_attr",
    "LOAD_FROM_DICT_OR_GLOBALS": "_op_load_from_dict_or_globals",

    # Coroutines
    "YIELD_VALUE": "_op_yield_value",

    # Deletes
    "DELETE_NAME": "_op_delete", "DELETE_FAST": "_op_delete", "DELETE_GLOBAL": "_op_delete",
    "DELETE_DEREF": "_op_delete",
    "STORE_SLICE": "_op_store_slice",
    "DELETE_ATTR": "_op_delete_attr", "DELETE_SUBSCR": "_op_delete_subscr",

    # Error
    "LOAD_ASSERTION_ERROR": "_op_load_assertion_error",

    # Nops
    "RESUME": "_op_no_op", "PRECALL": "_op_no_op", "CACHE": "_op_no_op",
    "COPY_FREE_VARS": "_op_no_op", "NOT_TAKEN": "_op_no_op", "MAKE_CELL": "_op_no_op",
    "END_FOR": "_op_no_op", "POP_ITER": "_op_no_op", "ASYNC_GEN_WRAP": "_op_no_op", "YIELD_FROM": "_op_no_op", "YIELD_FROM_EXPR": "_op_yield_from", "AWAIT_EXPR": "_op_await",
    "NOP": "_op_nop",
    # Synthetic: the comprehension inliner builds this instruction itself (opcode -1).
    "INLINED_COMPREHENSION": "_op_inlined_comprehension",
}


# Set of opcode name fragments that are "stacksink" join-point operations:
# when a JUMP_FORWARD from the then-branch targets one of these, the ternary
# result is consumed by that op (not stored). We still recognise the ternary.
_STACKSINK_OPS = frozenset((
    "BINARY_OP", "BINARY_MODULO", "BINARY_ADD", "BINARY_SUBTRACT",
    "BINARY_MULTIPLY", "BINARY_TRUE_DIVIDE", "BINARY_FLOOR_DIVIDE",
    "BINARY_AND", "BINARY_OR", "BINARY_XOR", "BINARY_LSHIFT",
    "BINARY_RSHIFT", "BINARY_POWER", "BINARY_MATRIX_MULTIPLY",
    "CALL_FUNCTION", "CALL", "PRECALL", "CALL_METHOD", "CALL_FUNCTION_KW",
    "RETURN_VALUE", "RETURN_CONST", "YIELD_VALUE", "AWAIT_EXPR", "YIELD_FROM_EXPR",
    "BUILD_TUPLE", "BUILD_LIST", "BUILD_SET", "BUILD_MAP", "BUILD_CONST_KEY_MAP", "BUILD_STRING",
    "BUILD_SLICE",
    "LIST_APPEND", "SET_ADD", "MAP_ADD", "LIST_EXTEND", "SET_UPDATE", "DICT_UPDATE",
    "UNARY_NEGATIVE", "UNARY_POSITIVE", "UNARY_INVERT", "UNARY_NOT",
    "CALL_INTRINSIC_1", "TO_BOOL",
    "FORMAT_VALUE", "FORMAT_SIMPLE", "FORMAT_WITH_SPEC", "CONVERT_VALUE", "CALL_FUNCTION_EX", "CALL_KW",
    "COMPARE_OP", "IS_OP", "CONTAINS_OP", "BINARY_SUBSCR",
    # A conditional expression can join at the attribute it feeds
    # (del (a if c else b).attr, (a if c else b).attr), at a subscript
    # delete it keys (del a[b if c else d]), or at the COPY that tests it
    # for a following or/and ((a if c else b) or d).
    "DELETE_ATTR", "DELETE_SUBSCR", "LOAD_ATTR", "COPY",
))

class DecompilerGeneric(DecompilerBase):
    _DISPATCH: Dict[str, str] = _BASE_DISPATCH
    # A backend declares only what it adds or changes; the table is merged along the MRO
    # when the class is created, so no instance builds a table of its own.
    DISPATCH_OVERRIDES: Dict[str, str] = {}

    def __init_subclass__(cls, **kw):
        super().__init_subclass__(**kw)
        cls._DISPATCH = {**cls._DISPATCH, **cls.__dict__.get("DISPATCH_OVERRIDES", {})}

    def __init__(self, code_obj: types.CodeType, indent_level: int = 0, beautification_level: str = 'core', target_version: Optional[Tuple[int, int]] = None, strict: bool = False):
        """
        Initialize the decompiler state for generic Python bytecode reconstruction.

        ``stack`` is the LIFO of partial expressions (strings, or tuples for code and
        function objects) the renderer builds source from. Everything the analysis passes
        find and everything the replay keeps track of lives in the three state objects
        declared in ``state.py``: ``prescan``, ``emit`` and ``doc``.
        """
        super().__init__(code_obj, indent_level, beautification_level, target_version, strict)
        self.has_doc = False
        self.prescan = PrescanState()
        self.emit = EmissionState()
        self.doc = DocState()
        self._enclosing_locals: set = set()           # names bound in enclosing function scopes

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------

    def _function_docstring(self) -> Optional[str]:
        """
        The docstring of a function body, or None (#166).

        No instruction loads it. Up to 3.13 the compiler reserves ``co_consts[0]`` of
        every function for it (None when there is none); 3.14 drops that slot and sets
        ``CO_HAS_DOCSTRING`` (0x4000000) when ``co_consts[0]`` is the docstring.
        """
        code = self.code_obj
        is_function = bool(code.co_flags & 0x1)  # CO_OPTIMIZED: a function body
        if self.indent_level <= 0 or not is_function or code.co_name.startswith("<") or not code.co_consts:
            return None
        if self._supports("docstring_flag") and not code.co_flags & 0x4000000:
            return None
        first = code.co_consts[0]
        return first if isinstance(first, str) else None

    def _find_class_docstring(self) -> dict:
        """
        ``{offset of its STORE_NAME __doc__: text}`` for a class body's docstring: the
        first statement after the class preamble (``__module__``, ``__qualname__``, and
        on newer versions ``__firstlineno__`` and the ``__classdict__`` cell), a constant
        string stored to ``__doc__``.
        """
        if self.indent_level <= 0 or self.code_obj.co_flags & 0x1:
            return {}
        preamble = ("__module__", "__qualname__", "__firstlineno__", "__classdict__", "__type_params__",
                    ".type_params")
        instrs = [x for x in self.instructions
                  if x.opname not in ("RESUME", "NOP", "CACHE", "NOT_TAKEN", "MAKE_CELL", "COPY_FREE_VARS",
                                      "SETUP_ANNOTATIONS")]
        k = 0
        while (k + 1 < len(instrs) and instrs[k + 1].opname in ("STORE_NAME", "STORE_DEREF", "STORE_FAST")
               and instrs[k + 1].argval in preamble):
            k += 2
        if (k + 1 < len(instrs) and instrs[k].opname == "LOAD_CONST" and isinstance(instrs[k].argval, str)
                and instrs[k + 1].opname == "STORE_NAME" and instrs[k + 1].argval == "__doc__"):
            return {instrs[k + 1].offset: instrs[k].argval}
        return {}

    def _docstring_literal(self, doc: str) -> str:
        """
        Source text for the docstring *doc* that compiles back to exactly *doc*.

        A triple-quoted string keeps the text as written; when it cannot (the text has
        backslashes, carriage returns or other unprintable characters, or the quotes),
        ``repr`` does. 3.13+ strips the common indentation of a docstring's later lines
        when compiling, so for those the body indentation is put back, as in the source.
        """
        if not doc:
            return '""'
        text = doc
        if self._supports("dedented_docstrings") and "\n" in text and self.indent_level > 0:
            pad = "    " * self.indent_level
            first, *rest = text.split("\n")
            rest = [pad + ln if ln else "" for ln in rest]
            if rest and not rest[-1]:
                rest[-1] = pad  # the closing quotes' own line
            text = "\n".join([first] + rest)
        printable = all(c.isprintable() or c in "\n\t" for c in text)
        for quote in ('"""', "'''"):
            if printable and "\\" not in text and quote not in text and not text.endswith(quote[0]):
                return quote + text + quote
        return repr(doc)

    def _emit_docstring(self, doc: str) -> None:
        """Emit *doc* as the body's first statement; later lines are written as they are."""
        before = len(self.reconstructed)
        self._append_reconstructed(self._docstring_literal(doc))
        self.doc.doc_line_count = len(self.reconstructed) - before
        self.has_doc = True

    def module_docstring_literal(self) -> Optional[str]:
        """
        The rendered module docstring, or None, read from the first instructions
        before ``decompile()`` runs (#443). The CLI holds its stdout progress
        comments behind it until decompilation succeeds, so they cannot
        displace the docstring and a failure writes no source, then drops the
        same text from the reconstructed source. Only a module body qualifies:
        a constant string stored to ``__doc__`` as the first statement, the same
        shape ``decompile()`` recognises (including 3.15's ``LOAD_COMMON_CONSTANT``
        spelling of an empty docstring, before normalisation rewrites it).
        """
        if self.indent_level > 0 or self.code_obj.co_flags & 0x1:
            return None
        instrs = [ins for ins in self._native_instructions()
                  if ins.opname not in ("RESUME", "NOP", "CACHE", "NOT_TAKEN")]
        if len(instrs) < 2 or instrs[1].opname != "STORE_NAME" or instrs[1].argval != "__doc__":
            return None
        first = instrs[0]
        if first.opname == "LOAD_CONST" and isinstance(first.argval, str):
            return self._docstring_literal(first.argval)
        if first.opname == "LOAD_COMMON_CONSTANT":
            value = COMMON_CONSTANT_VALUES.get(first.arg)  # type: ignore[arg-type]
            if isinstance(value, str):
                return self._docstring_literal(value)
        return None

    def _scope_declarations(self) -> List[str]:
        """
        The `global` and `nonlocal` statements a function or class body needs (#155).

        They compile to no instruction of their own, only to how names are accessed: a body
        that assigns to or deletes a module-level name uses ``STORE_GLOBAL`` /
        ``DELETE_GLOBAL``, and one that assigns to or deletes a variable of an enclosing
        function uses ``STORE_DEREF`` / ``DELETE_DEREF`` on one of its free variables.
        Reads need no declaration unless an enclosing function binds the same name, in
        which case ``LOAD_GLOBAL`` needs ``global`` so recompiling does not capture the
        enclosing variable. Names are listed in order of first use. Module code and the
        bodies rendered inline (lambdas, comprehensions, handler replays at indent 0) get
        none: the module's own names are global already, and a comprehension's walrus
        target belongs to the scope it is written in.
        """
        code = self.code_obj
        if self.indent_level <= 0 or code.co_name.startswith("<"):
            return []
        freevars = set(code.co_freevars)
        enclosing = self._enclosing_locals
        globals_: List[str] = []
        nonlocals: List[str] = []
        for opname, name in self._scope_accesses():
            if not isinstance(name, str) or name.startswith("."):
                continue
            if (opname in ("STORE_GLOBAL", "DELETE_GLOBAL")
                    or (opname == "LOAD_GLOBAL" and name in enclosing)):
                if name not in globals_:
                    globals_.append(name)
            elif opname in ("STORE_DEREF", "DELETE_DEREF") and name in freevars:
                if name not in nonlocals:
                    nonlocals.append(name)
        lines = []
        if globals_:
            lines.append("global " + ", ".join(globals_))
        if nonlocals:
            lines.append("nonlocal " + ", ".join(nonlocals))
        return lines

    def _scope_accesses(self) -> List[Tuple[str, Any]]:
        """
        ``(opcode name, name)`` of every access this body makes to a name, in order. That includes
        the comprehensions written inside it: the target of a `:=` there belongs to this body, and
        the comprehension is its own code object before 3.12 and rebuilt inline from 3.12, so its
        accesses are read from the code as compiled, not from what is left after rebuilding.
        """
        accesses = [(ins.opname, ins.argval) for ins in self._compiled_instructions]
        outer_free = set(self.code_obj.co_freevars)
        # A comprehension inside a comprehension is its own code object too, and its `:=` target
        # also belongs to this body, so the walk goes down through every one of them.
        pending = list(reversed(self.code_obj.co_consts))
        while pending:
            const = pending.pop()
            if not _is_code(const) or const.co_name not in ("<listcomp>", "<setcomp>", "<dictcomp>", "<genexpr>"):
                continue
            inner = _pick_decompiler_class(self)(const, indent_level=1, beautification_level=self.beautification_level,
                                                 target_version=self.target_version)
            inner._disassemble()
            for ins in inner.instructions:
                if ins.opname in ("STORE_GLOBAL", "DELETE_GLOBAL") or (
                        ins.opname in ("STORE_DEREF", "DELETE_DEREF") and ins.argval in outer_free
                        and ins.argval not in const.co_cellvars):
                    accesses.append((ins.opname, ins.argval))
            pending.extend(reversed(const.co_consts))
        return accesses

    def _child_enclosing_locals(self) -> set:
        """Names bound in this or an enclosing function scope (``CO_OPTIMIZED`` = 0x01)."""
        enclosing = set(self._enclosing_locals)
        code = self.code_obj
        if code.co_flags & 0x01:
            enclosing.update(code.co_varnames)
            enclosing.update(code.co_cellvars)
            enclosing.update(code.co_freevars)
        return enclosing

    def _record_exc_cleanup_offsets(self, start_idx: int, as_name: str) -> None:
        """
        Record the ``STORE_*`` and ``DELETE_*`` offsets of the compiler-generated
        ``as_name = None; del as_name`` cleanup sequences for an ``except ... as``
        binding at *start_idx*, leaving user-written stores and deletes of *as_name*
        alone.
        """
        stores = ("STORE_NAME", "STORE_FAST", "STORE_DEREF", "STORE_GLOBAL")
        deletes = ("DELETE_NAME", "DELETE_FAST", "DELETE_DEREF", "DELETE_GLOBAL")
        seq = [ins for ins in self.instructions[start_idx:]
               if ins.opname not in ("NOP", "CACHE", "NOT_TAKEN")]
        for i in range(1, len(seq) - 2):
            load_i, store_i, del_i = seq[i], seq[i + 1], seq[i + 2]
            if ((load_i.opname, load_i.argval, store_i.argval, del_i.argval)
                    == ("LOAD_CONST", None, as_name, as_name)
                    and store_i.opname in stores and del_i.opname in deletes):
                next_op = seq[i + 3].opname if i + 3 < len(seq) else None
                if seq[i - 1].opname in ("POP_EXCEPT", "POP_BLOCK") or next_op == "RERAISE":
                    self.prescan.exc_cleanup_offsets.update((store_i.offset, del_i.offset))

    def _emit_scope_declarations(self) -> None:
        """Emit the body's `global`/`nonlocal` statements, after its docstring."""
        for line in self._scope_declarations():
            self._append_reconstructed(line)

    def _reachable_instructions(self, entries: list) -> List[bool]:
        """Which instructions control can reach, by fall-through, jumps and handlers."""
        instrs = self.instructions
        index_of = {x.offset: n for n, x in enumerate(instrs)}
        terminal = ("RETURN_VALUE", "RETURN_CONST", "RAISE_VARARGS", "RERAISE", "JUMP_FORWARD",
                    "JUMP_BACKWARD", "JUMP_BACKWARD_NO_INTERRUPT", "JUMP", "JUMP_NO_INTERRUPT")
        reached = [False] * len(instrs)
        todo = [0]
        handled: set = set()
        while todo:
            n = todo.pop()
            while n is not None and n < len(instrs) and not reached[n]:
                reached[n] = True
                ins = instrs[n]
                if "JUMP" in ins.opname or ins.opname in ("FOR_ITER", "SEND"):
                    todo.append(index_of.get(self._get_jump_target(ins), len(instrs)))
                for e in entries:
                    if e.start <= ins.offset < e.end and e.target not in handled:
                        handled.add(e.target)
                        todo.append(index_of.get(e.target, len(instrs)))
                n = None if ins.opname in terminal else n + 1
        return reached

    def _drop_unreachable_handlers(self) -> None:
        """
        Take out exception handlers that nothing can reach (3.11+, #167).

        ``try: pass`` protects no instruction, so no exception-table entry leads to its
        handlers, but the compiler still emits them; rendered in place they were an
        orphan ``except`` after the function's code. Such a handler, from its
        PUSH_EXC_INFO through the unreachable code after it, is removed from the
        instruction stream and rendered as ``try: pass`` with its clauses where the
        try statement's NOP is (``_empty_try_handlers``). When there are no line numbers
        to find that NOP, a handler that assigns or deletes names is rendered where it
        sat, after the code that can run: it never executes, but those names stay local
        to the function, as they were in the original. One that binds nothing is left
        out, which is equivalent: the try body cannot raise.
        """
        entries = self._exception_entries()
        instrs = self.instructions
        if not entries or not any(x.opname == "PUSH_EXC_INFO" for x in instrs):
            return
        reached = self._reachable_instructions(entries)
        regions: List[List[int]] = []
        n = 0
        while n < len(instrs):
            if not reached[n] and instrs[n].opname == "PUSH_EXC_INFO":
                regions.append([])
                while n < len(instrs) and not reached[n]:
                    regions[-1].append(n)
                    n += 1
            else:
                n += 1
        if not regions:
            return
        drop: Set[int] = set()
        for region in regions:
            if not self._starts_except_handler(region[0]) or self._starts_except_star_handler(region[0]):
                # The copy of a `finally` body for the exception path, not an `except`
                # clause. The body also sits in the stream once for the normal path, and
                # `try: pass` cannot raise, so the copy is simply not source code. An
                # `except*` clause of a `try: pass` is dropped the same way: it can
                # never run, and the replay below cannot render it (#388).
                drop.update(region)
                continue
            nops = self._empty_try_nops(region[0])
            copy = self._empty_try_finally_copy(nops) if nops is not None else None
            if nops is not None and copy is not None:
                # `try: pass` with `finally` is the finally body run once, and its
                # `except` clauses can never run; the body is already in the stream.
                self.prescan.empty_try_skip.update(instrs[k].offset for k in nops)
                drop.update(region)
                drop.update(copy)
                continue
            if nops is not None:
                anchor = instrs[nops[0]].offset
                self.prescan.empty_try_skip.update(instrs[k].offset for k in nops)
                drop.update(region)
            elif any(instrs[k].opname.startswith(_NAME_BINDING_OPS) for k in region):
                # The region's first instruction stays in the stream as the anchor.
                anchor = instrs[region[0]].offset
                self.prescan.empty_try_skip.add(anchor)
                drop.update(region[1:])
            else:
                drop.update(region)
                continue
            self.prescan.empty_try_handlers[anchor] = [instrs[k] for k in region]
        self.instructions = [x for k, x in enumerate(instrs) if k not in drop]

    _EXCEPT_TYPE_OPS = _EXC_TYPE_EXPR_OPS

    def _starts_except_handler(self, handler_idx: int) -> bool:
        """
        Whether the PUSH_EXC_INFO at *handler_idx* starts an `except` clause rather than
        the copy of a `finally` body: a bare `except:` pops the exception at once, and a
        typed one loads its types and matches them, before anything else runs.
        """
        instrs = self.instructions
        k = handler_idx + 1
        if k < len(instrs) and instrs[k].opname == "POP_TOP":
            return True
        while k < len(instrs) and instrs[k].opname in self._EXCEPT_TYPE_OPS:
            k += 1
        return k < len(instrs) and instrs[k].opname in (
            "CHECK_EXC_MATCH", "CHECK_EG_MATCH", "JUMP_IF_NOT_EXC_MATCH")

    def _starts_except_star_handler(self, handler_idx: int) -> bool:
        """Whether the PUSH_EXC_INFO at *handler_idx* starts an `except*` clause."""
        instrs = self.instructions
        k = handler_idx + 1
        while k < len(instrs) and instrs[k].opname in self._EXCEPT_TYPE_OPS:
            k += 1
        return k < len(instrs) and instrs[k].opname == "CHECK_EG_MATCH"

    def _empty_try_finally_copy(self, nops: Tuple[int, ...]) -> Optional[range]:
        """
        Indexes of the exception-path copy of the `finally` body that the exception table
        sends the empty try's NOPs to, with its cleanup; None if the try has no `finally`.
        """
        instrs = self.instructions
        by_offset = {x.offset: k for k, x in enumerate(instrs)}
        # 3.11 has no NOP for the `pass` body; the jump after the try's NOPs is the body.
        offsets = [instrs[k].offset for k in nops] + [instrs[k].offset for k in (nops[-1] + 1,) if k < len(instrs)]
        entries = self._exception_entries() or ()
        for entry in entries:
            if entry.depth != 0 or not any(entry.start <= off < entry.end for off in offsets):
                continue
            k = by_offset.get(entry.target)
            if k is None or instrs[k].opname != "PUSH_EXC_INFO" or self._starts_except_handler(k):
                continue
            cleanup = next((by_offset.get(e.target) for e in entries if e.start == entry.target), None)
            end = cleanup if cleanup is not None else k
            while end < len(instrs) and instrs[end].opname != "RERAISE":
                end += 1
            if cleanup is not None:
                while end < len(instrs) and not (instrs[end].opname == "RERAISE" and instrs[end].arg == 1):
                    end += 1
            return range(k, min(end + 1, len(instrs)))
        return None

    def _empty_try_nops(self, handler_idx: int) -> Optional[Tuple[int, ...]]:
        """
        Indexes of the NOPs of the `try` whose unreachable handler starts at
        *handler_idx*: the try's own line and, right after it, its `pass` body, the last
        NOP above the line of the first `except` clause.
        """
        instrs = self.instructions
        except_line = next((self._line_at(k) for k in range(handler_idx + 1, len(instrs))
                            if instrs[k].starts_line is not None), None)
        if except_line is None:
            return None
        nops = [k for k in range(handler_idx) if instrs[k].opname == "NOP"
                and instrs[k].starts_line is not None and instrs[k].starts_line < except_line]
        if not nops:
            return None
        body = nops[-1]
        return (body - 1, body) if body > 0 and instrs[body - 1].opname == "NOP" else (body,)

    def _emit_empty_try(self, offset: int) -> None:
        """Emit ``try: pass`` and the clauses of its unreachable handler."""
        region = self.prescan.empty_try_handlers.pop(offset)
        # The region left the instruction stream before the prescans ran: mark the
        # handlers' jumps back to a loop head (`except E: continue`) here.
        loop_heads = {x.offset for x in self.instructions if x.opname == "FOR_ITER"}
        loop_heads |= {self._get_jump_target(x) for x in self.instructions if self._is_backward_instruction(x)}
        for k, ins in enumerate(region):
            if (k and region[k - 1].opname == "POP_EXCEPT" and ins.opname.startswith("JUMP")
                    and self._get_jump_target(ins) in loop_heads):
                self.prescan.exc_handler_jump_offsets.add(ins.offset)
                self.prescan.exc_handler_continue_offsets.add(ins.offset)
        self._append_reconstructed("try:")
        self.indent_level += 1
        self._append_reconstructed("pass")
        self.indent_level -= 1
        for line in self._render_handler_section(region, 0):
            if line.strip():
                self._append_reconstructed(line)

    def _fold_inlined_builtin_calls(self) -> None:
        """
        Undo CPython 3.14's inlining of ``all``/``any``/``tuple`` over a generator
        (3.15 inlines ``list``/``set`` the same way).

        3.14 compiles ``any(x for x in xs)`` as a guard that checks the name is still the
        builtin, an inlined loop for that case, and the ordinary call as the fallback::

            LOAD_GLOBAL any; COPY 1; LOAD_COMMON_CONSTANT any; IS_OP 0
            POP_JUMP_IF_FALSE fallback; [NOT_TAKEN]; POP_TOP; <inlined loop ...>
            fallback: PUSH_NULL; <generator>; CALL 1

        Only the fallback is the source code, so the guard and the inlined loop are
        dropped and the call is decompiled as written.
        """
        instrs = self.instructions
        index_of = {ins.offset: n for n, ins in enumerate(instrs)}
        drop: set = set()
        for k, ins in enumerate(instrs):
            if ins.opname != "COPY" or ins.arg != 1 or k == 0 or k + 3 >= len(instrs):
                continue
            const, test, jump = instrs[k + 1], instrs[k + 2], instrs[k + 3]
            name = getattr(const.argval, "__name__", None)
            if name is None and isinstance(const.arg, int) and 0 <= const.arg < len(_COMMON_CONSTANT_NAMES):
                name = _COMMON_CONSTANT_NAMES[const.arg]
            guard = (const.opname, test.opname, test.arg, jump.opname)
            if guard != ("LOAD_COMMON_CONSTANT", "IS_OP", 0, "POP_JUMP_IF_FALSE") or name is None:
                continue
            loaded = instrs[k - 1]
            # The guard reloads the name the call uses (the builtin, or a shadowing local).
            if loaded.opname not in ("LOAD_GLOBAL", "LOAD_NAME", "LOAD_DEREF", "LOAD_FAST") \
                    or not isinstance(loaded.argval, str) or loaded.argval != name:
                continue
            end = index_of.get(self._get_jump_target(jump))
            if end is None or end <= k + 3 or instrs[end].opname != "PUSH_NULL":
                continue
            drop.update(range(k, end))
        if drop:
            self.instructions = [ins for n, ins in enumerate(instrs) if n not in drop]

    def _fold_yield_from(self) -> None:
        """
        Fold the loop that ``yield from`` or ``await`` compiles to into one YIELD_FROM_EXPR or AWAIT_EXPR instruction.

        3.9 and 3.10 write ``GET_YIELD_FROM_ITER; LOAD_CONST None; YIELD_FROM`` (``GET_AWAITABLE`` for an ``await``).
        3.11 and later send the values one by one::

            GET_YIELD_FROM_ITER; LOAD_CONST None
            head: SEND end; YIELD_VALUE; RESUME; JUMP_BACKWARD_NO_INTERRUPT head
            end: [END_SEND]

        and 3.12+ add a ``CLEANUP_THROW; JUMP_BACKWARD(_NO_INTERRUPT)`` handler after the function's code. None of
        that is a statement of its own: the loop's jumps would read as a `while`, and the handler as a jump back.
        """
        instrs = self.instructions
        drop: set = set()
        released: set = set()   # the jump targets the loop made
        index_at = {ins.offset: n for n, ins in enumerate(instrs)}
        for k, ins in enumerate(instrs):
            folded = self._fold_kind(k)
            if folded is None:
                continue
            found = self._yield_from_loop(k, index_at)
            if found is None:
                continue
            drop.update(found[0])
            released.update(found[1])
            if folded:
                instrs[k] = replace(ins, opname=folded, opcode=-1)
                continue
            drop.add(k)
            self._mark_async_with(k)
        if not drop:
            return
        for k, ins in enumerate(instrs):
            # the handler that lets the delegated generator be thrown into (3.12+)
            if ins.opname == "CLEANUP_THROW":
                drop.add(k)
                if k + 1 < len(instrs) and instrs[k + 1].opname.startswith("JUMP_BACKWARD"):
                    drop.add(k + 1)
        kept = [ins for n, ins in enumerate(instrs) if n not in drop]
        # (the table entries that forward a throw into the delegated generator go with their handlers)
        self._throw_handlers = {instrs[n].offset for n in drop if instrs[n].opname == "CLEANUP_THROW"}
        self._exception_entries_cache = False
        still_target = {self._get_jump_target(x) for x in kept if "JUMP" in x.opname or x.opname == "FOR_ITER"}
        for n, ins in enumerate(kept):
            if ins.offset in released and ins.offset not in still_target and ins.is_jump_target:
                kept[n] = replace(ins, is_jump_target=False)
        self.instructions = kept

    def _fold_async_for(self) -> None:
        """
        Read an `async for` as the `for` it is written like.

        ``GET_AITER`` starts the loop and ``GET_ANEXT`` plus its awaiting loop (folded into ANEXT_EXPR) takes the
        place of FOR_ITER; the exhausted iterator ends the loop through an exception, so ``END_ASYNC_FOR`` (the
        handler) stands where a `for` has its END_FOR (3.12+), or nothing (3.10, 3.11). The table entries that lead
        to it go with it.
        """
        self._move_async_for_ends()
        instrs = self.instructions
        ends = self._async_for_ends()
        # (the async iterator an async generator expression is called with: no loop of its own, just the iterable)
        for n, ins in enumerate(instrs[:-1]):
            if ins.opname == "GET_AITER" and instrs[n + 1].opname.startswith(("CALL", "PRECALL")):
                instrs[n] = replace(ins, opname="GET_ITER", opcode=-1)
        if not ends:
            return
        drop: Set[int] = set()
        for head, end in ends.items():
            ins, last = instrs[head], instrs[end]
            if not self._supports("cold_handlers"):
                if end + 1 >= len(instrs):
                    continue
                target = instrs[end + 1].offset
                instrs[end + 1] = replace(instrs[end + 1], is_jump_target=True)
                drop.add(end)
            else:
                target = last.offset
                instrs[end] = replace(last, opname="END_FOR", opcode=-1, arg=None, argval=None, argrepr="",
                                      is_jump_target=True)
            self._async_for_offsets.add(ins.offset)
            instrs[head] = replace(ins, opname="FOR_ITER", opcode=-1, arg=target, argval=target,
                                   argrepr=f"to {target}")
            self._throw_handlers.add(last.offset)
        for n, ins in enumerate(instrs):
            if ins.opname == "GET_AITER":
                instrs[n] = replace(ins, opname="GET_ITER", opcode=-1)
        self.instructions = [ins for n, ins in enumerate(instrs) if n not in drop]
        self._exception_entries_cache = False

    def _async_for_ends(self) -> Dict[int, int]:
        """
        ``{index of an ANEXT_EXPR: index of the END_ASYNC_FOR that ends its loop}``: the handler that the table
        entries around the ANEXT_EXPR lead to (3.11+), or the next unmatched one (3.10, where the loops nest in order).
        """
        instrs = self.instructions
        ends: Dict[int, int] = {}
        entries = self._exception_entries() if self._supports("exception_table") else None
        if entries is not None:
            index_at = {ins.offset: n for n, ins in enumerate(instrs)}
            for n, ins in enumerate(instrs):
                if ins.opname != "ANEXT_EXPR":
                    continue
                handler = next((index_at[e.target] for e in entries
                                if e.start <= ins.offset < e.end and e.target in index_at
                                and instrs[index_at[e.target]].opname == "END_ASYNC_FOR"), None)
                if handler is not None:
                    ends[n] = handler
            return ends
        stack: List[int] = []
        for n, ins in enumerate(instrs):
            if ins.opname == "ANEXT_EXPR":
                stack.append(n)
            elif ins.opname == "END_ASYNC_FOR" and stack:
                ends[stack.pop()] = n
        return ends

    def _move_async_for_ends(self) -> None:
        """
        Put each END_ASYNC_FOR right after the jump that ends the body of its loop.

        The compiler lays the handler out after the code that follows a loop that is the last thing in another
        loop's body (``for k in ks: async for x in xs: ...``): the handler and the jump back of the outer loop
        come after the outer loop's own end. A `for` ends where its body does, so the two instructions go there,
        and the offsets are numbered again.
        """
        moved = False
        for _ in range(len(self.instructions)):
            instrs = self.instructions
            target = None
            for head, end in sorted(self._async_for_ends().items(), key=lambda pair: pair[1]):
                back = max((n for n in range(head + 1, end)
                            if "JUMP" in instrs[n].opname and self._get_jump_target(instrs[n]) == instrs[head].offset),
                           default=None)
                if back is not None and back + 1 != end and not self._reached_from_body(head, back):
                    target = (back, end)
                    break
            if target is None:
                break
            back, end = target
            stop = self._async_for_tail_end(end)
            if stop is None:
                break
            self.instructions = instrs[:back + 1] + instrs[end:stop + 1] + instrs[back + 1:end] + instrs[stop + 1:]
            self._drop_jump_to_next(back + 1 + (stop - end))
            moved = True
        if moved:
            self._renumber_offsets()

    def _drop_jump_to_next(self, index: int) -> None:
        """Drop the jump at *index* if it only leads to the instruction after it; the jumps to it go on to there."""
        instrs = self.instructions
        jump = instrs[index]
        if (not jump.opname.startswith("JUMP") or index + 1 >= len(instrs)
                or self._get_jump_target(jump) != instrs[index + 1].offset):
            return
        target, after = jump.offset, instrs[index + 1].offset
        rest = [x for n, x in enumerate(instrs) if n != index]
        self.instructions = [replace(x, argval=after) if "JUMP" in x.opname and x.argval == target else x
                             for x in rest]
        at = {x.offset: n for n, x in enumerate(self.instructions)}
        if after in at and jump.is_jump_target:
            self.instructions[at[after]] = replace(self.instructions[at[after]], is_jump_target=True)

    def _async_for_tail_end(self, end: int) -> Optional[int]:
        """
        Index of the last instruction of the code that goes with the END_ASYNC_FOR at index *end*: up to the first
        jump or return, and on while a jump in it leads to the instruction that comes next.
        """
        instrs = self.instructions

        def ends_path(ins):
            return ins.opname in ("JUMP_FORWARD", "JUMP_BACKWARD", "JUMP_BACKWARD_NO_INTERRUPT", "JUMP_ABSOLUTE",
                                  "RERAISE", "RAISE_VARARGS") or ins.opname.startswith("RETURN")
        stop = end
        while stop < len(instrs):
            if ends_path(instrs[stop]):
                led_to = {self._get_jump_target(x) for x in instrs[end:stop + 1] if "JUMP" in x.opname}
                if stop + 1 < len(instrs) and instrs[stop + 1].offset in led_to:
                    stop += 1
                    continue
                return stop
            stop += 1
        return None

    def _reached_from_body(self, head: int, back: int) -> bool:
        """
        True if the code after the instruction at index *back* (the jump that ends a loop's body, whose head is at
        index *head*) is part of the body: a jump or an exception table entry from inside it leads there.
        """
        instrs = self.instructions
        first = instrs[back + 1].offset
        if any(self._get_jump_target(x) == first for x in instrs[head + 1:back + 1] if "JUMP" in x.opname):
            return True
        low, high = instrs[head].offset, instrs[back].offset
        return any(e.target == first and low <= e.start <= high for e in self._exception_entries() or ())

    def _renumber_offsets(self) -> None:
        """Number the instructions 0, 2, 4, ... in their present order, and carry every offset along."""
        old = [ins.offset for ins in self.instructions]
        new_of = {off: 2 * n for n, off in enumerate(old)}

        def at(off):
            return new_of.get(off, -1 - off)    # (an instruction that is gone)
        jumps = ("JUMP", "SEND")
        self.instructions = [
            replace(ins, offset=2 * n,
                    argval=at(ins.argval) if (any(j in ins.opname for j in jumps) or ins.opname == "FOR_ITER")
                    and isinstance(ins.argval, int) else ins.argval)
            for n, ins in enumerate(self.instructions)]
        self._throw_handlers = {at(off) for off in self._throw_handlers}
        self._async_with_offsets = {at(off) for off in self._async_with_offsets}
        self._async_for_offsets = {at(off) for off in self._async_for_offsets}
        self._offset_map = new_of
        if self._block_entries is not None:
            self._block_entries = self._remap_entries(self._block_entries)
        self._exception_entries_cache = False

    def _fold_kind(self, k: int) -> Optional[str]:
        """What the instruction at index *k* starts: AWAIT_EXPR, YIELD_FROM_EXPR, "" (an await of an `async with`), or None."""
        opname = self.instructions[k].opname
        if opname == "GET_YIELD_FROM_ITER":
            return "YIELD_FROM_EXPR"
        if opname == "GET_ANEXT" and self._supports("anext_opcode"):   # (3.9: not read, and reported)
            return "ANEXT_EXPR"
        if opname != "GET_AWAITABLE":
            return None
        return "" if self._awaits_in_with(k) else "AWAIT_EXPR"

    def _mark_async_with(self, k: int) -> None:
        """
        The awaits of an `async with` are no source: the entry's (the GET_AWAITABLE at index *k*) goes into its
        BEFORE_ASYNC_WITH, which then reads as the BEFORE_WITH of a `with` written with `async`; the exit's go altogether.
        """
        instrs = self.instructions
        before = instrs[k - 1]
        if before.opname == "BEFORE_ASYNC_WITH":
            instrs[k - 1] = replace(before, opname="BEFORE_WITH", opcode=-1)
            self._async_with_offsets.add(before.offset)
        elif self._is_async_with_preamble(k):
            # 3.14: COPY 1; LOAD_SPECIAL __aexit__; SWAP 2; SWAP 3; LOAD_SPECIAL __aenter__; CALL 0
            for n in (k - 5, k - 2):
                instrs[n] = replace(instrs[n], arg=instrs[n].arg - 2, argval=instrs[n].argval - 2)
            self._async_with_offsets.add(instrs[k - 6].offset)

    def _is_async_with_preamble(self, k: int) -> bool:
        """True if the GET_AWAITABLE at index *k* follows the 3.14 preamble of an `async with`."""
        window = self.instructions[k - 6:k] if k >= 6 else []
        return (len(window) == 6 and window[0].opname == "COPY" and window[0].arg == 1
                and window[1].opname == "LOAD_SPECIAL" and window[1].arg == 3
                and [(x.opname, x.arg) for x in window[2:4]] == [("SWAP", 2), ("SWAP", 3)]
                and window[4].opname == "LOAD_SPECIAL" and window[4].arg == 2
                and window[5].opname == "CALL" and window[5].arg == 0)

    def _awaits_in_with(self, k: int) -> bool:
        """True if the GET_AWAITABLE at index *k* awaits the entry or the exit of an `async with`, not an `await`."""
        instrs = self.instructions
        ins = instrs[k]
        if ins.arg in (1, 2) and self._supports("awaited_exit_args"):    # (where the awaited value comes from)
            return True
        before = instrs[k - 1].opname if k else ""
        if before in ("BEFORE_ASYNC_WITH", "WITH_EXCEPT_START"):
            return True
        if not self._supports("normalised_block_stack"):
            return False
        # 3.10: `LOAD_CONST None; DUP_TOP; DUP_TOP; CALL_FUNCTION 3` (read as three loads and a CALL 2 on 3.11's form)
        return k > 3 and ((before == "CALL_FUNCTION" and instrs[k - 1].arg == 3
                           and [x.opname for x in instrs[k - 4:k - 1]] == ["LOAD_CONST", "DUP_TOP", "DUP_TOP"])
                          or (before == "CALL" and [x.opname for x in instrs[k - 5:k - 2]] == ["LOAD_CONST"] * 3
                              and all(x.argval is None for x in instrs[k - 5:k - 2])))

    def _yield_from_loop(self, k: int, index_at: Dict[int, int]) -> Optional[Tuple[Set[int], Set[int]]]:
        """
        The instructions after the GET_YIELD_FROM_ITER at index *k* that `yield from` is made of (their
        indexes), and the offsets of the jump targets they made; or None when it is not a `yield from`.
        *index_at* maps an instruction's offset to its index.
        """
        instrs = self.instructions
        if k + 1 < len(instrs) and instrs[k + 1].opname == "SEND":
            # 3.16 alpha: no PUSH_NULL + sent None before SEND
            return self._send_loop(k + 1, index_at)
        if k + 2 >= len(instrs) or instrs[k + 1].opname != "LOAD_CONST" or instrs[k + 1].argval is not None:
            return None
        if instrs[k + 2].opname == "YIELD_FROM":          # 3.9, 3.10
            return {k + 1, k + 2}, set()
        if instrs[k + 2].opname != "SEND":                # 3.11+
            return None
        return self._send_loop(k + 2, index_at, gone_from=k + 1)

    def _send_loop(self, send_at: int, index_at: Dict[int, int],
                   gone_from: Optional[int] = None) -> Optional[Tuple[Set[int], Set[int]]]:
        """The SEND loop of a `yield from` whose SEND is at *send_at* (see `_yield_from_loop`)."""
        instrs = self.instructions
        second = instrs[send_at]
        end = index_at.get(self._get_jump_target(second))
        if end is None or end <= send_at:
            return None
        # (inside an exception handler the CLEANUP_THROW that catches a throw stays in line, before END_SEND)
        last = end - 2 if instrs[end - 1].opname == "CLEANUP_THROW" else end - 1
        if last <= send_at or instrs[last].opname != "JUMP_BACKWARD_NO_INTERRUPT":
            return None
        gone = set(range(send_at if gone_from is None else gone_from, end))
        released = {second.offset}
        if instrs[end].opname == "END_SEND":       # 3.12+: it leaves the value that was sent on
            gone.add(end)
            end += 1
        if end < len(instrs):
            released.add(instrs[end].offset)
        return gone, released

    def _first_body_offset(self) -> int:
        """Offset of the first instruction after the opening RESUME.

        That is 2 while RESUME is one code unit, and 4 on 3.15, whose RESUME
        carries a cache entry (#424).  A try (or `while True:`) that is the
        whole body opens with its NOP there, so the checks that used to spell
        the offset as 2 ask here instead.
        """
        instrs = self.instructions
        if len(instrs) > 1 and instrs[0].opname == "RESUME":
            return instrs[1].offset
        return 2

    @staticmethod
    def _report_progress(progress: Optional[Callable[[int], None]], stage: int) -> None:
        """Tell the CLI a pipeline stage completed, when it asked (#443)."""
        if progress is not None:
            progress(stage)

    def decompile(self, progress: Optional[Callable[[int], None]] = None) -> str:
        """
        Decompile the stored code object into a human-readable Python source string.

        Performs bytecode disassembly, structural prescans (loops, ternaries, compound conditions, try/except/finally), reconstructs source lines (including a module docstring when present), closes open blocks, suppresses redundant module-level trailing `return None` when appropriate, and runs post-processing to normalize imports, parentheses, and spacing.

        Returns:
            The reconstructed Python source as a single string, post-processed and ending with a single trailing newline.
        """
        self._disassemble()
        self.instructions = split_superinstructions(self.instructions)
        self._compiled_instructions = list(self.instructions)
        self._report_version_gaps()
        self._check_jump_targets()
        self._fold_yield_from()
        self._fold_async_for()
        self._collapse_inlined_comprehensions()
        self._report_async_comprehensions()
        self._fold_inlined_builtin_calls()
        self._report_progress(progress, 2)   # decoding instructions done (#443)
        self._prescan_bare_clauses()      # (before the handlers of a `try: pass` leave the stream)
        self._drop_unreachable_handlers()
        self.pc = 0
        self.blocks = []
        self.prescan.while_header_targets = {}
        self._prescan_while_loops()
        self.prescan.with_exit_suppress_offsets = set()
        self._prescan_with_exits()
        self._prescan_try_structure()
        self._prescan_ternaries()
        self._prescan_compound_conds()
        self._prescan_inverted_chains()
        self._prescan_value_boolops()

        # Docstring (#166). A function's lives in its constants (no instruction loads
        # it); a module's or class's is the first statement, stored to __doc__.
        self.has_doc = False
        self.doc.doc_load_offset = None
        doc = self._function_docstring()
        if doc is None:
            first = next((ins for ins in self.instructions
                          if ins.opname not in ("RESUME", "NOP", "CACHE", "NOT_TAKEN")), None)
            if first is not None and first.opname == "LOAD_CONST" and isinstance(first.argval, str):
                idx = self.instructions.index(first)
                nxt = self.instructions[idx + 1] if idx + 1 < len(self.instructions) else None
                if nxt is not None and nxt.opname == "STORE_NAME" and nxt.argval == "__doc__":
                    doc = first.argval
                    self.doc.doc_load_offset = first.offset
        if doc is not None:
            self._emit_docstring(doc)
            if self.indent_level == 0:
                self.reconstructed.append("")
        self.doc.class_doc_store_offsets = self._find_class_docstring() if doc is None else {}

        self._emit_scope_declarations()

        while self.pc < len(self.instructions):
            instr = self.instructions[self.pc]
            self.pc += 1
            self._decompile_step(instr)

        # Final block closure for anything spanning to the very end
        self._close_blocks(0x7fffffff)
        self._flush_pending_else()

        # Final cleanup: suppress redundant trailing 'return None' at the base indent
        if self.reconstructed:
            # Find last non-empty line
            last_idx = len(self.reconstructed) - 1
            while last_idx >= 0 and not self.reconstructed[last_idx].strip():
                last_idx -= 1

            if last_idx >= 0 and self.reconstructed[last_idx].strip() == "return None":
                line = self.reconstructed[last_idx]
                # FIX: Only suppress root-level 'return None'. Indented ones (inside if/with/etc)
                # are likely explicit and should be preserved.
                if not (line.startswith(" ") or line.startswith("\t")):
                    # Found a trailing return None at root level.
                    # We can safely remove it if there's other code.
                    # Anything besides the docstring (which may span several lines)?
                    doc_lines = self.doc.doc_line_count if self.has_doc else 0
                    has_others = any(self.reconstructed[i].strip() for i in range(doc_lines, last_idx))

                    if has_others or getattr(self, "has_doc", False):
                        self.reconstructed.pop(last_idx)
                    else:
                        indent = len(line) - len(line.lstrip())
                        self.reconstructed[last_idx] = line[:indent] + "pass"

        if self.indent_level > 0 and not any(str(line).strip() for line in self.reconstructed):
            # A body that compiles to nothing but the implicit return: `pass` or `...`
            # (#167). A lambda always returns a value, so it gets an explicit one.
            self._append_reconstructed("return None" if self.code_obj.co_name == "<lambda>" else "pass")

        raw_source = "\n".join(str(s) for s in self.reconstructed).rstrip()
        self._report_progress(progress, 3)   # reconstructing source done (#443)
        result = post_process_source(raw_source, beautification_level=self.beautification_level)
        self._report_progress(progress, 4)   # post-processing done (#443)
        return result

    def _decompile_step(self, instr: BytecodeInstruction) -> None:
        """Decompile one instruction of the main pass (``self.pc`` is already past it)."""
        self._current_instr = instr
        # Close any blocks whose end offset we have passed
        self._close_blocks(instr.offset)
        snapshot = self.emit.else_stack_snapshots.pop(instr.offset, None)
        if snapshot is not None:
            self.stack = list(snapshot)
        if self._boolop_step(instr):
            return
        if instr.offset in self.prescan.empty_try_skip:
            if instr.offset in self.prescan.empty_try_handlers:
                self._emit_empty_try(instr.offset)
            return
        if instr.offset in self.prescan.try_else:
            self._defer_try_else(instr)
            return
        self._handle_instruction(instr)
        # `self.pc` is already past `instr`, and tuple_assign[2] is the index of the last store
        # of the assignment: it is complete once `pc` has moved beyond that store.
        if self.emit.tuple_assign is not None and self.pc > self.emit.tuple_assign[2]:
            self._finish_tuple_assign()
        if instr.offset in self.prescan.handler_return_close:
            # The `return` that ends an except clause has been emitted inside it.
            self.prescan.handler_return_close.discard(instr.offset)
            self._close_except_clause()

    def _while_else_end(self, block_end: int) -> Optional[int]:
        """
        Where the `else` clause of the `while` loop that ends at *block_end* ends, or None.

        The loop's condition leaves it at *block_end*; a `break` in the body jumps past
        whatever follows there, and what follows is the `else` clause. Only jumps of the
        body count: the condition's own exits (and the copy of it below the body) may land
        on several copies of the same exit block.
        """
        guard = body_start = None
        for start, go in self.prescan.while_header_targets.items():
            ins = self._instruction_at(go) if go >= 0 else None
            if ins is not None and self._get_jump_target(ins) == block_end:
                guard, body_start = go, start
                break
        if guard is None:
            return None
        end = None
        threaded_break = False
        for ins in self.instructions:
            if ins.offset >= block_end:
                break
            if (ins.offset <= guard or ins.offset in self.prescan.while_body_offsets
                    or "JUMP" not in ins.opname or ins.offset in self.prescan.compound_suppress):
                continue
            target = self._get_jump_target(ins)
            if self._is_backward_instruction(ins):
                # A `break` the compiler threaded on to the head of the loop around this one
                threaded_break = threaded_break or (
                    ins.offset in self.prescan.inner_back_jumps and isinstance(target, int)
                    and self._is_threaded_break(ins.offset, target, body_start))
                continue
            if isinstance(target, int) and target > block_end and (end is None or target > end):
                end = target
        if threaded_break:
            # (the clause runs to the end of the branch the loop ends)
            past_everything = self.instructions[-1].offset + 2
            clipped = self._clip_else_end(block_end, past_everything if end is None else end)
            end = None if clipped == past_everything else clipped
        return end

    def _clip_else_end(self, start: int, else_end: int) -> int:
        """An `else:` that starts at *start* cannot run past the `if` or `else` branch it sits in."""
        if (self.blocks and self.blocks[-1][1] in ("if", "else") and isinstance(else_end, int)
                and start < self.blocks[-1][0] < else_end):
            return self.blocks[-1][0]
        return else_end

    def _is_break_to_enclosing_head(self, instr: BytecodeInstruction, prev: Optional[BytecodeInstruction],
                                    jump_target: int) -> bool:
        """*instr* drops the iterator of the innermost `for` loop and jumps back to the head of an enclosing loop."""
        if not self._is_iterator_drop(instr, prev):
            return False
        loop = next((b for b in reversed(self.blocks) if b[1] in ("for", "while")), None)
        return loop is not None and loop[1] == "for" and jump_target < self._for_start(loop[0])

    def _is_iterator_drop(self, jump: BytecodeInstruction, prev: Optional[BytecodeInstruction]) -> bool:
        """Whether *jump* is a backward jump right after the instruction that drops a `for` loop's iterator."""
        if prev is None or prev.opname not in ("POP_TOP", "POP_ITER"):
            return False
        return jump.opname == "JUMP_ABSOLUTE" or (jump.opname.startswith("JUMP_BACKWARD")
                                                 and self._supports("iterator_drop_uses_jump_backward"))

    def _for_start(self, loop_end: int) -> int:
        """Offset a jump back to the loop that ends at *loop_end* lands on (its FOR_ITER, or the EXTENDED_ARG before it), or -1."""
        instrs = self.instructions
        k = max((k for k, x in enumerate(instrs)
                 if x.opname == "FOR_ITER" and x.offset < loop_end and loop_end == self._get_jump_target(x)),
                default=-1)
        while k > 0 and instrs[k - 1].opname == "EXTENDED_ARG":
            k -= 1
        return instrs[k].offset if k >= 0 else -1

    def _break_to_enclosing_head(self, loop_start: int, loop_end: int) -> Optional[int]:
        """
        A `break` in a `for` loop that ends its enclosing loop's body jumps (after dropping the iterator)
        straight back to that loop's head. Returns the offset of the jump that closes the enclosing loop and ends
        the `else` clause, or None when the loop has no such `break`.
        """
        instrs = self.instructions
        for k, ins in enumerate(instrs):
            if ins.offset <= loop_start or ins.offset >= loop_end:
                continue
            if (k > 0 and self._is_iterator_drop(ins, instrs[k - 1])
                    and self._get_jump_target(ins) < loop_start):
                head = self._get_jump_target(ins)
                closing = next((x.offset for x in instrs if x.offset >= loop_end and x.opname == ins.opname
                                and self._get_jump_target(x) == head), None)
                return closing
        return None

    def _instruction_at(self, offset: int) -> Optional[BytecodeInstruction]:
        return next((ins for ins in self.instructions if ins.offset == offset), None)

    def _close_blocks(self, offset: int):
        """
        Close code blocks whose end offset is at or before the given bytecode offset.

        For each closed block this may append a minimal body line (`pass`) when the last
        non-blank reconstructed line is a block header (ends with ':') unless the block
        type suppresses that emission. The function also decreases the current
        indentation level for closed blocks except for block types that prevent
        indentation changes.

        Parameters:
            offset (int): Bytecode offset used to determine which blocks have ended.
        """

        while self.blocks and offset >= self.blocks[-1][0]:
            block_end, block_type = self.blocks.pop()

            has_else = False
            else_end = None
            # A `for` or `while` loop has an `else` clause when a jump from inside it (a
            # `break`) lands beyond the point where its condition or iterator runs out.
            if block_type == "for":
                # (only the jumps inside the loop: an enclosing loop's exit jump lands beyond this one too)
                loop_start = self._for_start(block_end)
                escape = self._break_to_enclosing_head(loop_start, block_end)
                if escape is not None:
                    # a `break` that jumps back to an enclosing loop's head: the clause runs up to the jump that closes it
                    else_end, has_else = escape, True
                for ins in self.instructions:
                    if ins.offset >= block_end:
                        break
                    if ins.offset > loop_start and "JUMP" in ins.opname:
                        target = self._get_jump_target(ins)
                        if target > block_end and not self._is_backward_instruction(ins):
                            if else_end is None or target > else_end:
                                else_end = target
                                has_else = True
            elif block_type == "while":
                else_end = self._while_else_end(block_end)
                has_else = else_end is not None

            if block_type not in _NO_PASS_TYPES:
                last_idx = len(self.reconstructed) - 1
                while last_idx >= 0 and not self.reconstructed[last_idx].strip():
                    last_idx -= 1
                if last_idx >= 0 and self.reconstructed[last_idx].strip().endswith(":"):
                    self._append_reconstructed("pass")

            if has_else and else_end is not None:
                real_else = False
                for ins in self.instructions:
                    if block_end <= ins.offset < else_end and not ins.opname.startswith("POP_") and not "NOP" in ins.opname and "END_FOR" not in ins.opname:
                        real_else = True
                        break
                if not real_else:
                    has_else = False

            if has_else and else_end is not None:
                self.indent_level -= 1
                self._append_reconstructed("else:")
                self.indent_level += 1
                # (a loop's `else:` cannot run past the `if` or `else` branch the loop ends: a `break`
                # jumps to the end of that whole chain, threaded past the branches that follow)
                else_end = self._clip_else_end(block_end, else_end)
                self.blocks.append((else_end, "else"))
            elif block_type not in _NO_INDENT_TYPES:
                self.indent_level -= 1
                self._close_with_block(block_type, block_end)
                # If this try_body has a deferred except-only handler (loop case),
                # emit it immediately — before outer loop blocks also pop at same offset.
                if block_type in ("try_body", "exc_cleanup"):
                    exc_only = self.prescan.except_only_merge_offsets
                    if block_end in exc_only:
                        exc_only.discard(block_end)
                        # Emitted here; the merge-label hook must not emit it again.
                        self.prescan.finally_merge_offsets.discard(block_end)
                        self._emit_deferred_finally(block_end, self.indent_level)
                    elif (block_end in self.prescan.finally_merge_offsets
                          and self.blocks and offset >= self.blocks[-1][0]):
                        # A try body that always raises or exits ends where an enclosing
                        # block (a loop) ends too: emit its finally before that one closes.
                        self.prescan.finally_merge_offsets.discard(block_end)
                        self._emit_deferred_finally(block_end, self.indent_level)

    # ------------------------------------------------------------------
    # Output helpers
    # ------------------------------------------------------------------

    def _append_reconstructed(self, line: str, indent_multiline: bool = False):
        """
        Append a reconstructed source line or block to the decompiler's output buffer with proper indentation and optional multi-line indentation.

        This method updates self.reconstructed in place. If `line` is empty it is ignored. When `line` begins a major top-level block header (starts with `def `, `class `, `if `, `for `, `while `, or `try:`) a blank line is inserted before it if the previous output line is not already blank. If `line` contains embedded newlines it is split on `\n`; when `indent_multiline` is True every produced line is prefixed with the current indentation, otherwise only the first line is indented. Empty lines are preserved.

        Parameters:
            line (str): Source text to append; may contain embedded newlines. An empty string is ignored.
            indent_multiline (bool): If True, apply indentation to every line produced by splitting `line`; if False, only the first line is indented.
        """
        if not line:
            return
        if self.emit.pending_else and line.strip() and not line.lstrip().startswith("except"):
            # a line at or outside the try's indent ends the try statement: its `else` comes first
            self._flush_pending_else(self.indent_level + (len(line) - len(line.lstrip())) // 4)
        # A clause header directly after another header at the same indent means
        # the earlier clause has an empty body (e.g. `except A: pass` then `except B:`).
        if line.startswith(("except", "elif ", "else:", "finally:")):
            prev = next((r for r in reversed(self.reconstructed) if r.strip()), None)
            if (prev is not None and prev.rstrip().endswith(":")
                    and prev.lstrip().startswith(("except", "elif ", "else:", "if ", "try:"))
                    and len(prev) - len(prev.lstrip()) == 4 * self.indent_level
                    and not (line.startswith("except") and prev.lstrip().startswith("try:"))):
                self.reconstructed.append("    " * (self.indent_level + 1) + "pass")
        # Blank line before major blocks (top-level only)
        if self.indent_level == 0 and line.startswith(("def ", "async def ", "class ", "if ", "for ", "while ", "try:")) and self.reconstructed:
            if self.reconstructed[-1] != "":
                self.reconstructed.append("")

        if "\n" in line:
            parts = line.split("\n")
            if indent_multiline:
                continuation = _string_continuation_rows(line)
                for row, l in enumerate(parts):
                    if row in continuation:
                        self.reconstructed.append(l)  # part of a string's value: leave it alone
                        continue
                    clean_l = l.strip()
                    if clean_l or l == "":
                        self.reconstructed.append("    " * self.indent_level + l)
                    else:
                        self.reconstructed.append("")
            else:
                for i, l in enumerate(parts):
                    if i == 0:
                        self.reconstructed.append("    " * self.indent_level + l)
                    else:
                        self.reconstructed.append(l)
        else:
            self.reconstructed.append("    " * self.indent_level + line)

    # ── tuple assignment (`a, b = b, a`) ─────────────────────────────────

    _ROTATION_SIZE = {"ROT_TWO": 2, "ROT_THREE": 3, "ROT_FOUR": 4}
    _STORE_OPS = ("STORE_FAST", "STORE_NAME", "STORE_GLOBAL", "STORE_DEREF", "STORE_ATTR", "STORE_SUBSCR",
                  "STORE_SLICE", "STORE_FAST_STORE_FAST")

    def _rotation_size(self, ins: BytecodeInstruction) -> int:
        if ins.opname == "SWAP":
            return int(ins.arg) if ins.arg is not None else 0
        return self._ROTATION_SIZE.get(ins.opname, 0)

    def _tuple_assign_size(self, instr: BytecodeInstruction) -> int:
        """
        The number of values a rotation arranges for a tuple assignment (0 if it is not one).

        Before 3.13 a tuple assignment rotates the values (`ROT_TWO`, `SWAP`) so that plain
        stores put each in its target. It is one when the rotations lead through the first
        target's operands (`x`, `0` of `x[0]`) to a store; a store right after the rotation is
        an augmented assignment's (`x[0] += 1`) unless it binds a name.

        *instr* is the rotation just handled, so `self.pc` (already past it) indexes the
        instruction after it, where the scan for further rotations starts.
        """
        instrs = self.instructions
        k = self.pc
        size = self._rotation_size(instr)
        while k < len(instrs) and (self._rotation_size(instrs[k]) or instrs[k].opname in ("NOP", "CACHE")):
            size = max(size, self._rotation_size(instrs[k]))
            k += 1
        first = k
        while k < len(instrs) and (instrs[k].opname.startswith("LOAD_")
                                   or instrs[k].opname in ("BINARY_SUBSCR", "BUILD_SLICE", "BINARY_SLICE", "CACHE", "NOP")
                                   or (instrs[k].opname == "BINARY_OP" and instrs[k].arg == 26)):
            k += 1
        if k >= len(instrs) or instrs[k].opname not in self._STORE_OPS:
            return 0
        if k == first and instrs[k].opname in ("STORE_ATTR", "STORE_SUBSCR"):
            return 0
        return size

    def _begin_tuple_assign(self, size: int, reverse: bool, start: int) -> None:
        """
        Start collecting the *size* stores of a tuple assignment, which begin at or after
        instruction index *start* (None unless they follow each other, with only the
        operands of their targets in between).
        """
        instrs = self.instructions
        if self.emit.tuple_assign is not None or size < 2:
            return
        done = 0
        for k in range(start, len(instrs)):
            op = instrs[k].opname
            if op in self._STORE_OPS:
                done += 2 if op == "STORE_FAST_STORE_FAST" else 1
                if done >= size:
                    self.emit.tuple_assign = (len(self.reconstructed), reverse, k)
                    return
            elif not (op.startswith("LOAD_") or op in ("BINARY_SUBSCR", "BUILD_SLICE", "BINARY_SLICE", "CACHE", "NOP") or self._rotation_size(instrs[k])
                      or (op == "BINARY_OP" and instrs[k].arg == 26)):
                return

    def _begin_name_batch(self) -> None:
        """
        3.11+ stores the values of `a, b = b, a` back to back, last target first, with
        nothing to rotate when every target is a name. Several name stores that find that
        many plain values waiting are one tuple assignment.
        """
        instrs = self.instructions
        start = self.pc - 1
        count = 0
        for ins in instrs[start:]:
            if ins.opname not in ("STORE_FAST", "STORE_NAME", "STORE_GLOBAL", "STORE_DEREF", "STORE_FAST_STORE_FAST"):
                break
            count += 2 if ins.opname == "STORE_FAST_STORE_FAST" else 1
        waiting = self.stack[-count:] if count else []
        plain = len(waiting) == count and all(type(v) is str or isinstance(v, (_HashedSetDisplay, _MergedDisplay, _BoolExpr, _FString, _FStringField)) for v in waiting)  # pylint: disable=unidiomatic-typecheck
        if count >= 2 and plain and not (start > 0 and instrs[start - 1].opname.startswith("UNPACK")):
            self._begin_tuple_assign(count, True, start)

    def _finish_tuple_assign(self) -> None:
        """
        Join the stores of a tuple assignment into one statement once all have been emitted.

        The stores run one after another, but the values were all computed before the first
        of them: `a = b` then `b = a` would lose the old `a`.
        """
        first, reverse, _ = self.emit.tuple_assign or (0, False, 0)
        self.emit.tuple_assign = None
        rows = self.reconstructed[first:]
        pairs = []
        for row in rows:
            text = row.strip()
            try:
                body = ast.parse(text).body
            except SyntaxError:
                return
            node = body[0] if len(body) == 1 else None
            if not (isinstance(node, ast.Assign) and len(node.targets) == 1):
                return
            value = ast.get_source_segment(text, node.value) or ""
            if isinstance(node.value, (ast.Lambda, ast.NamedExpr, ast.Yield, ast.YieldFrom, ast.Starred)):
                value = f"({value})"
            pairs.append((ast.get_source_segment(text, node.targets[0]) or "", value))
        if len(pairs) < 2:
            return
        if reverse:
            pairs.reverse()
        indent = rows[0][:len(rows[0]) - len(rows[0].lstrip())]
        targets = ", ".join(t for t, _ in pairs)
        values = ", ".join(v for _, v in pairs)
        self.reconstructed[first:] = [f"{indent}{targets} = {values}"]

    def _format_val(self, val):
        # Format slice objects as proper Python slice notation (e.g. slice(6, None, None) → '6:')
        """
        Format a constant value for insertion into reconstructed source.

        Converts values into a Python-syntax-friendly string: slices become Python slice notation like
        'start:stop' or 'start:stop:step' (omitting parts that are None), multiline strings are wrapped
        in triple quotes using the alternate quote style if the content contains triple double-quotes,
        repeated patterns in strings or bytes are shorthanded (e.g. '\x00' * 16),
        and all other values are represented using their `repr()`.

        Parameters:
            val: The constant value to format (e.g., slice, str, bytes, number, None, etc.).

        Returns:
            A string containing the value rendered in a form suitable for emitted Python source.
        """
        if isinstance(val, slice):
            start = '' if val.start is None else _const_repr(val.start)
            stop = '' if val.stop is None else _const_repr(val.stop)
            if val.step is None:
                return f'{start}:{stop}'
            step = '' if val.step is None else _const_repr(val.step)
            return f'{start}:{stop}:{step}'
        if self.beautification_level in ('core', 'aggressive') and isinstance(val, (str, bytes)):
            val_len = len(val)
            for pat_len in range(1, 5):
                if val_len >= pat_len * 2 and val_len % pat_len == 0:
                    pat = val[:pat_len]
                    repeat_count = val_len // pat_len
                    if val == pat * repeat_count:
                        shorthand = f"{repr(pat)} * {repeat_count}"
                        if len(shorthand) < len(repr(val)):
                            return shorthand
                        break
        if isinstance(val, str) and "\n" in val:
            # A triple-quoted literal keeps the text as written only when it
            # compiles back to exactly val, as in _docstring_literal: a raw
            # carriage return reads back as a newline (source newline
            # translation), a backslash escapes what follows (or the closing
            # quotes), a NUL cannot appear in source at all, and a trailing
            # quote merges with the closing delimiter. repr() escapes all
            # of those, so fall back to it (#406).
            printable = all(c.isprintable() or c in "\n\t" for c in val)
            for quote in ('"""', "'''"):
                if printable and "\\" not in val and quote not in val and not val.endswith(quote[0]):
                    return quote + val + quote
        return _const_repr(val)

    def _has_exception_handler(self) -> bool:
        """Return True if this code object has any exception handlers."""
        return any(ins.opname == "PUSH_EXC_INFO" for ins in self.instructions)

    def _find_push_exc_info_offset(self) -> int:
        """Return the bytecode offset of the first PUSH_EXC_INFO, or -1."""
        for ins in self.instructions:
            if ins.opname == "PUSH_EXC_INFO":
                return ins.offset
        return -1

    @staticmethod
    def _is_backward_jump(opname: str) -> bool:
        """True for any opcode that is always a backward loop jump.

        This covers JUMP_BACKWARD (3.11+) and any renamed variant.
        JUMP_ABSOLUTE is NOT included here because it can be either forward
        or backward; use _is_backward_instruction(instr) for that check.
        """
        return "JUMP_BACKWARD" in opname

    def _is_backward_instruction(self, instr: "BytecodeInstruction") -> bool:
        """True if *instr* is a backward jump (loop back-edge).

        Handles both:
          - JUMP_BACKWARD / JUMP_BACKWARD_NO_INTERRUPT (3.11+): always backward
          - JUMP_ABSOLUTE (3.9/3.10): backward only when target <= offset
        """
        if self._is_backward_jump(instr.opname):
            return True
        if instr.opname == "JUMP_ABSOLUTE":
            target = self._get_jump_target(instr)
            return isinstance(target, int) and target <= instr.offset
        return False

    def _is_conditional_back_jump(self, instr: "BytecodeInstruction") -> bool:
        """True for the conditional jump that closes a `while cond:` loop (3.10 and 3.11).

        Those versions end the loop body with a copy of the condition whose own jump goes
        back to the body (`POP_JUMP_IF_TRUE` on 3.10, `POP_JUMP_BACKWARD_IF_TRUE` on 3.11);
        3.12 and later copy the condition and then take an unconditional `JUMP_BACKWARD`.

        Other conditional jumps to an earlier offset (`if c: continue` jumps back to the
        loop's first test) are not that. The closing jump lands on the body, directly after
        the loop's guard: a conditional jump of the opposite sense that leaves the loop, and
        whose condition ends in the same instruction as this copy's does.
        """
        if not self._supports("loop_condition_copy"):
            return False
        if not (instr.opname.startswith("POP_JUMP") and "_IF_" in instr.opname):
            return False
        body = self._get_jump_target(instr)
        return isinstance(body, int) and 0 < body <= instr.offset and self._repeats_loop_guard(instr, body)

    def _repeats_loop_guard(self, instr: "BytecodeInstruction", body: int) -> bool:
        """
        True if the conditional jump *instr*, which goes back to *body*, repeats the test of
        the guard just before *body*: a conditional jump of the opposite sense that leaves
        the loop, whose condition ends in the same instruction as this copy's does.
        """
        position = {ins.offset: n for n, ins in enumerate(self.instructions)}
        at_body, at_instr = position.get(body), position.get(instr.offset)
        if at_body is None or at_instr is None or at_body < 2:
            return False
        guard = self.instructions[at_body - 1]
        exit_ = self._get_jump_target(guard)
        if not (guard.opname.startswith("POP_JUMP") and "_IF_" in guard.opname
                and isinstance(exit_, int) and exit_ > instr.offset):
            return False

        def sense(ins):
            return ins.opname.rsplit("_IF_", 1)[1]
        opposite = {"FALSE": "TRUE", "TRUE": "FALSE", "NONE": "NOT_NONE", "NOT_NONE": "NONE"}
        if opposite.get(sense(guard)) != sense(instr):
            return False
        last_of_copy, last_of_test = self.instructions[at_instr - 1], self.instructions[at_body - 2]
        return (last_of_copy.opname, last_of_copy.argval) == (last_of_test.opname, last_of_test.argval)

    def _has_jump_backward(self) -> bool:
        """Return True if the code contains any backward jump."""
        return any(self._is_backward_instruction(ins) for ins in self.instructions)

    def _is_null_sentinel(self, v: Any) -> bool:
        """Check if v is a NULL sentinel (None or StackNULL). 3.11+ only."""
        if not self._supports("null_sentinels"):
            return False
        if v is None: return True
        vs = str(v)
        return vs in ("NULL", "__SENTINEL_NULL__") or getattr(v, '__class__', None).__name__ == 'StackNULL'

    def _find_jump_backward_target(self) -> int:
        """Return the jump target of the first backward jump, or -1."""
        for ins in self.instructions:
            if self._is_backward_instruction(ins):
                return self._get_jump_target(ins)
        return -1

    _CHAIN_JUMPS = ("POP_JUMP_IF_FALSE", "POP_JUMP_FORWARD_IF_FALSE")
    _CHAIN_TESTS = ("COMPARE_OP", "IS_OP", "CONTAINS_OP")

    def _chain_link_at(self, i: int) -> Optional[int]:
        """
        Index just past the head of a link of a chained comparison used as a value (3.12+) that starts at
        index *i*: ``SWAP 2; COPY 2; COMPARE_OP; COPY 1; [TO_BOOL]; POP_JUMP_IF_FALSE; [NOT_TAKEN]; POP_TOP``.
        """
        instrs = self.instructions
        n = len(instrs)
        if i + 3 >= n or [x.opname for x in instrs[i:i + 4]] != ["SWAP", "COPY", "COMPARE_OP", "COPY"]:
            return None
        if instrs[i].arg != 2 or instrs[i + 1].arg != 2 or instrs[i + 3].arg != 1:
            return None
        k = i + 4
        while k < n and instrs[k].opname in ("TO_BOOL", "CACHE"):
            k += 1
        if k >= n or instrs[k].opname not in self._CHAIN_JUMPS:
            return None
        k += 1
        while k < n and instrs[k].opname in ("NOT_TAKEN", "CACHE"):
            k += 1
        if k < n and instrs[k].opname == "POP_TOP":
            return k + 1
        return None

    def _chain_operand_end(self, start: int) -> Optional[int]:
        """Index where the operand that starts at *start* ends: the next link or the comparison that ends the chain."""
        instrs = self.instructions
        depth = 0
        for m in range(start, len(instrs)):
            ins = instrs[m]
            if depth == 1 and (ins.opname == "COMPARE_OP" or self._chain_link_at(m) is not None):
                return m
            try:
                depth += self._stack_effect(ins)
            except (ValueError, TypeError):
                return None
            if depth < 0:
                return None
        return None

    def _parse_chain(self, i: int) -> Optional[Tuple[List[str], list, int, int]]:
        """
        The chained comparison whose first link starts at index *i*: ``(operators, operands after the second,
        index of the last comparison, offset the links jump to when one fails)``, or None.
        """
        instrs = self.instructions
        ops: List[str] = []
        operands: list = []
        fail_target = None
        j = i
        while True:
            after = self._chain_link_at(j)
            if after is None:
                return None
            ops.append(self._compare_symbol(instrs[j + 2]))
            jump = next(x for x in instrs[j + 4:after] if x.opname in self._CHAIN_JUMPS)
            target = self._get_jump_target(jump)
            if fail_target not in (None, target):
                return None
            fail_target = target
            m = self._chain_operand_end(after)
            if m is None:
                return None
            operands.append(list(instrs[after:m]))
            if instrs[m].opname == "COMPARE_OP" and self._chain_link_at(m) is None:
                ops.append(self._compare_symbol(instrs[m]))
                return ops, operands, m, fail_target
            j = m

    def _prescan_chained_comparison_values(self) -> None:
        """
        Find chained comparisons used as values (3.12+): ``x = a < b < c``, ``return a < b < c``.

        The links test each comparison and jump to a clean-up (``SWAP 2; POP_TOP``) when one fails. The
        chain is replaced by the expression, and so are the clean-up and the copy of the code after
        the chain that follows it. Without this, a conditional jump is written for every link.
        """
        self.prescan.chain_values = {}
        self._suppress_condition_chain_cleanups()
        if not self._supports("chain_comparison_values"):
            self._prescan_chain_cleanups()
            return
        instrs = self.instructions
        n = len(instrs)
        for i in range(n):
            if self._chain_link_at(i) is None or (i > 0 and self._chain_link_at(i - 1) is not None):
                continue
            chain = self._parse_chain(i)
            if chain is None:
                continue
            ops, operands, end, fail_target = chain
            t_idx = next((x for x, ins in enumerate(instrs) if ins.offset == fail_target), None)
            if t_idx is None or t_idx + 1 >= n or [x.opname for x in instrs[t_idx:t_idx + 2]] != ["SWAP", "POP_TOP"]:
                continue
            # the code after the chain is copied after the clean-up when it is short: it ends in a return
            tail_end = next((x for x in range(end + 1, n) if instrs[x].opname in ("RETURN_VALUE", "RETURN_CONST")), None)
            drop = {x.offset for x in instrs[t_idx:t_idx + 2]}
            if tail_end is not None:
                tail = instrs[end + 1:tail_end + 1]
                copy = instrs[t_idx + 2:t_idx + 2 + len(tail)]
                if [(x.opname, x.argval) for x in tail] == [(x.opname, x.argval) for x in copy]:
                    drop.update(x.offset for x in copy)
            self.prescan.chain_values[instrs[i].offset] = (ops, operands, end)
            self.prescan.ternary_suppress.update(drop)
            self.prescan.ternary_suppress.update(x.offset for x in instrs[i + 1:end + 1])

    def _suppress_condition_chain_cleanups(self) -> None:
        """
        3.10 and 3.12+: a link of a chained comparison used as a condition (`if a < b < c:`) that fails jumps to a
        `POP_TOP` which drops the middle operand it left on the stack, and the code after the `if` follows it
        (or is copied there, when it is a short `return`). That path is the same as the one the last link takes
        when it fails, so the jump is sent there and the clean-up and the copy are dropped. Left alone, the
        `POP_TOP` was written as an expression statement, and the copy as a second `return`.
        """
        instrs = self.instructions
        index = {ins.offset: k for k, ins in enumerate(instrs)}
        for k in range(3, len(instrs)):
            jump = instrs[k]
            if jump.opname != "POP_JUMP_IF_FALSE" or instrs[k - 1].opname not in self._CHAIN_TESTS or [
                    x.opname for x in instrs[k - 3:k - 1]] not in (["SWAP", "COPY"], ["DUP_TOP", "ROT_THREE"]):
                continue
            at = index.get(self._get_jump_target(jump))
            last = next((x for x in range(k + 1, len(instrs))
                         if instrs[x].opname == "POP_JUMP_IF_FALSE" and instrs[x - 1].opname in self._CHAIN_TESTS
                         and instrs[x - 2].opname not in ("COPY", "ROT_THREE")), None)
            if at is None or at == 0 or last is None or instrs[at].opname != "POP_TOP":
                continue
            final = self._get_jump_target(instrs[last])
            f_idx = index.get(final)
            if f_idx is None:
                continue
            drop = {instrs[at].offset}
            if instrs[at + 1].offset != final:
                size = next((n + 1 for n, x in enumerate(instrs[f_idx:]) if x.opname in ("RETURN_VALUE", "RETURN_CONST")), None)
                copy = instrs[at + 1:at + 1 + (size or 0)]
                if not size or [(x.opname, x.argval) for x in copy] != [(x.opname, x.argval) for x in instrs[f_idx:f_idx + size]]:
                    continue
                drop.update(x.offset for x in copy)
            jump.argval = final
            self.prescan.ternary_suppress.update(drop)

    def _prescan_chain_cleanups(self) -> None:
        """
        3.9-3.11: the failure path of a chained comparison used as a value drops the extra operand
        (``ROT_TWO`` / ``SWAP 2``, ``POP_TOP``), and a `return` of the chain is copied after it.
        The chain itself is written by the and/or code; the clean-up and the copy are suppressed.
        """
        instrs = self.instructions
        n = len(instrs)
        index = {ins.offset: k for k, ins in enumerate(instrs)}
        for k, jump in enumerate(instrs):
            if jump.opname != "JUMP_IF_FALSE_OR_POP" or k < 3:
                continue
            head = [x.opname for x in instrs[k - 3:k]]
            if not (head in (["DUP_TOP", "ROT_THREE", "COMPARE_OP"], ) or
                    (head[0] == "SWAP" and instrs[k - 3].arg == 2 and head[1:] == ["COPY", "COMPARE_OP"]
                     and instrs[k - 2].arg == 2)):
                continue
            t_idx = index.get(self._get_jump_target(jump))
            if t_idx is None or t_idx + 1 >= n or instrs[t_idx].opname not in ("ROT_TWO", "SWAP") \
                    or instrs[t_idx + 1].opname != "POP_TOP":
                continue
            drop = {instrs[t_idx].offset, instrs[t_idx + 1].offset}
            if instrs[t_idx - 1].opname in ("RETURN_VALUE", "RETURN_CONST"):
                compare = max((x for x in range(k + 1, t_idx) if instrs[x].opname == "COMPARE_OP"), default=None)
                if compare is not None:
                    tail = instrs[compare + 1:t_idx]
                    copy = instrs[t_idx + 2:t_idx + 2 + len(tail)]
                    if [(x.opname, x.argval) for x in tail] == [(x.opname, x.argval) for x in copy]:
                        drop.update(x.offset for x in copy)
            self.prescan.ternary_suppress.update(drop)

    def _compare_symbol(self, ins: BytecodeInstruction) -> str:
        """The operator text of a COMPARE_OP instruction (3.13+ writes ``bool(<)``)."""
        symbol = str(ins.argval)
        match = re.search(r"\(([^)]+)\)", symbol)
        return match.group(1) if match else symbol

    def _push_chained_comparison(self, start: BytecodeInstruction) -> None:
        """Replace the chained comparison that starts at *start* by the expression on the stack."""
        ops, operands, end = self.prescan.chain_values[start.offset]
        right = self._pop() if self.stack else self._unknown("chained comparison without operands")
        left = self._pop() if self.stack else self._unknown("chained comparison without operands")
        parts = [str(left), ops[0], str(right)]
        for op, operand in zip(ops[1:], operands):
            rendered = self._eval_branch_with_sub(operand) or self._eval_ternary_branch(operand)
            parts += [op, rendered]
        self.stack.append(" ".join(parts))
        self.pc = next((x for x, ins in enumerate(self.instructions) if ins.offset > self.instructions[end].offset),
                       len(self.instructions))

    def _prescan_ternaries(self) -> None:
        """
        Detect ternary (conditional) expressions encoded in the function bytecode and record them for later reconstruction.

        Populates two attributes used by the decompiler:
        - _ternary_jumps: dict mapping the offset of a conditional POP_JUMP_IF_* instruction to a tuple
          (store_name, then_instrs, else_instrs, is_true_jump, aug_op):
            - store_name (str): target variable name, or empty string when the ternary result is pushed
              for immediate consumption (no explicit store).
            - then_instrs / else_instrs (List[BytecodeInstruction]): instruction slices forming the
              true/false branch expressions (skip-list already removed).
            - is_true_jump (bool): True when the jump corresponds to the truthy branch (e.g., IF_TRUE).
            - aug_op (Optional[str]): augmented-assignment operator (e.g., "+=") when the ternary is
              part of an augmented-assignment pattern; otherwise None.
        - _ternary_suppress: set of instruction offsets that should be skipped during normal
          instruction processing because they belong to a recognized ternary pattern.

        Only high-level, reconstructible ternary patterns are recorded; instructions not matched remain unchanged.
        """

        self.prescan.ternary_jumps = {}
        self.prescan.ternary_suppress = set()
        self._prescan_chained_comparison_values()

        offset_to_idx = {ins.offset: i for i, ins in enumerate(self.instructions)}

        # Opcodes considered as ternary condition jumps (Python 3.9+):
        #  POP_JUMP_IF_FALSE / POP_JUMP_IF_TRUE (all versions)
        #  POP_JUMP_IF_NONE / POP_JUMP_IF_NOT_NONE (3.11+)
        _TERNARY_CJUMPS = (
            "POP_JUMP_IF_FALSE", "POP_JUMP_IF_TRUE",
            "POP_JUMP_IF_NONE", "POP_JUMP_IF_NOT_NONE",
        )
        for idx, ins in enumerate(self.instructions):
            if not self._is_compound_cjump(ins.opname):
                continue
            if ins.offset in self.prescan.ternary_suppress:
                continue  # an and/or inside a branch of a conditional already found
            jump_target = self._get_jump_target(ins)
            t_idx = offset_to_idx.get(jump_target)
            if t_idx is None or t_idx <= idx:
                continue  # backward jump

            # ── Collect then-branch instructions ─────────────────────────
            then_raw = self.instructions[idx + 1: t_idx]
            then_sig = [x for x in then_raw if x.opname not in _TERNARY_SKIP]

            if not then_sig:
                continue

            # Detect Pattern B: then-branch contains a forward jump that skips
            # the else-expression and lands directly at the STORE instruction.
            # On 3.12 this is JUMP_FORWARD; on 3.14 it may be a different opcode
            # (e.g. JUMP_FORWARD still, but with a different encoding).  Match any
            # opcode whose name contains "FORWARD" or "JUMP" (but not backward/IF).
            def _FWD_JUMP(op): return (
                "FORWARD" in op
                or (op == "JUMP" and "BACKWARD" not in op and "IF" not in op)
            )
            jf_in_then = [
                x for x in then_sig
                if _FWD_JUMP(x.opname) and "IF" not in x.opname
            ]
            if jf_in_then:
                self._ternary_with_jump(ins, t_idx, then_raw, then_sig, jf_in_then, offset_to_idx)
                continue  # done with this POP_JUMP_IF

            self._ternary_without_jump(ins, t_idx, then_raw, then_sig, offset_to_idx)


    def _ternary_with_jump(self, ins: BytecodeInstruction, t_idx: int, then_raw: list, then_sig: list,
                           jf_in_then: list, offset_to_idx: Dict[int, int]) -> None:
        """A ternary whose then-branch holds the forward jump over the else-branch: record it when it is an expression."""
        # Pattern B: then-branch contains a forward jump.
        # Two sub-variants:
        # B1 (3.12 standard):  then-EXPR  JUMP_FORWARD(store)  >> else-EXPR  >> STORE
        # B2 (3.14 possible):  then-EXPR  STORE  JUMP_FORWARD(after)  >> else-EXPR  >> STORE
        # Detect B2 first (then-STORE exists before the jump).
        jf = jf_in_then[-1]
        jf_pos = next(
            (i for i, x in enumerate(then_sig) if x.offset == jf.offset),
            None,
        )
        if jf_pos is None:
            return
        before_jf = then_sig[:jf_pos]

        then_stores_before_jf = [x for x in before_jf if x.opname in _TERNARY_STORES]

        if then_stores_before_jf:
            self._ternary_store_before_jump(ins, t_idx, then_raw, jf, before_jf, then_stores_before_jf, offset_to_idx)
            return

        # ── B1: no then-STORE before the jump ────────────────────
        store_target = self._get_jump_target(jf)
        if not self._branch_is_expression(before_jf, store_target):
            return

        st_idx = offset_to_idx.get(store_target)
        is_inplace = False

        if st_idx is not None:
            # Check the instruction AT st_idx or immediately BEFORE it.
            # Some bytecode patterns land on the INPLACE op, others land
            # directly on the STORE (meaning the INPLACE op is the last
            # instruction of the else branch).
            check_idxs = [st_idx]
            if st_idx > 0:
                check_idxs.insert(0, st_idx - 1)

            for c_idx in check_idxs:
                op = self.instructions[c_idx]
                if "INPLACE_" in op.opname:
                    is_inplace = True
                    if c_idx == st_idx:
                        st_idx += 1
                    break
                if op.opname == "BINARY_OP":
                    arg_val = op.arg
                    if arg_val is not None and 13 <= int(arg_val) <= 25:
                        is_inplace = True
                        if c_idx == st_idx:
                            st_idx += 1
                        break

        # ── B1 sub-case: join-point is a STORE (regular ternary) ──
        is_stacksink = False
        if st_idx is None or self.instructions[st_idx].opname not in _TERNARY_STORES:
            # Before giving up: check if the JUMP_FORWARD target is a
            # 'stacksink' joinpoint (CALL / BINARY_OP).  In that case
            # the ternary result is consumed by that op, not stored to
            # a variable.  We still push the ternary onto the stack.
            if (st_idx is not None
                    and (self.instructions[st_idx].opname in _STACKSINK_OPS
                         or self._loads_then_call(st_idx))):
                is_stacksink = True
                # else_raw = from t_idx up to (but NOT including) the join op
                else_end_ss = st_idx
                else_raw_ss = self.instructions[t_idx: else_end_ss]
                else_instrs_ss = [x for x in else_raw_ss
                                  if x.opname not in _TERNARY_SKIP]
                # Validate: the else branch is an expression (and/or allowed)
                if not self._branch_is_expression(else_instrs_ss, self.instructions[st_idx].offset):
                    is_stacksink = False
                if is_stacksink:
                    is_true_ss = "IF_TRUE" in ins.opname
                    # store_name="" signals a stacksink (push to stack, no explicit store)
                    self.prescan.ternary_jumps[ins.offset] = "", before_jf, else_instrs_ss, is_true_ss, None
                    for x in then_raw:
                        self.prescan.ternary_suppress.add(x.offset)
                    for x in else_instrs_ss:
                        self.prescan.ternary_suppress.add(x.offset)
                    # Do NOT suppress the join-point op itself
                    return

            if not is_stacksink:
                # Fall back: look for a downstream STORE
                st_idx = None
                for fi in range(t_idx, min(t_idx + _MAX_TERNARY_SEARCH_WINDOW,
                                           len(self.instructions))):
                    if self.instructions[fi].opname in _TERNARY_STORES:
                        st_idx = fi
                        break
        if st_idx is None:
            return

        else_end = st_idx - 1 if is_inplace else st_idx
        else_raw = self.instructions[t_idx: else_end]
        else_instrs = [x for x in else_raw if x.opname not in _TERNARY_SKIP]
        if st_idx >= len(self.instructions):
            return
        if not self._branch_is_expression(else_instrs, self.instructions[else_end].offset):
            return

        store_instr = self.instructions[st_idx]
        if store_instr.opname not in _TERNARY_STORES:
            return

        store_name = str(store_instr.argval)
        is_true = "IF_TRUE" in ins.opname

        # ── Augmented assignment detection (B1) ───────────────
        aug_op = None
        if before_jf and else_instrs:
            lt = before_jf[-1]
            le = else_instrs[-1]
            if lt.opname == "BINARY_OP" and le.opname == "BINARY_OP" and lt.arg == le.arg:
                aug_op = _AUG_ASSIGN_MAP.get(int(lt.arg) if lt.arg is not None else -1)
            if not aug_op and "INPLACE_" in lt.opname and lt.opname == le.opname:
                aug_op = _INPLACE_ASSIGN_MAP.get(lt.opname)
            if aug_op:
                if self._has_newline_const(before_jf + else_instrs):
                    return
                before_jf.pop()
                else_instrs.pop()

        if not aug_op and self._has_inplace(before_jf + else_instrs):
            return
        self.prescan.ternary_jumps[ins.offset] = store_name, before_jf, else_instrs, is_true, aug_op
        for x in then_raw:
            self.prescan.ternary_suppress.add(x.offset)
        for x in else_instrs:
            self.prescan.ternary_suppress.add(x.offset)

    def _ternary_store_before_jump(self, ins: BytecodeInstruction, t_idx: int, then_raw: list, jf,
                                   before_jf: list, then_stores_before_jf: list, offset_to_idx: Dict[int, int]) -> None:
        """The 3.14 shape: the then-branch stores its value, then jumps over the else-branch."""
        # ── B2: then-STORE is before the jump ────────────────
        then_s = then_stores_before_jf[-1]
        store_target = self._get_jump_target(jf)
        st_idx = offset_to_idx.get(store_target)
        # The JUMP_FORWARD may target the post-merge point AFTER the
        # shared else-STORE rather than the STORE itself (e.g. the
        # simple if/else assignment pattern: then-EXPR then-STORE
        # JUMP_FORWARD(merge)  >> else-EXPR  STORE  >> merge).
        # When the resolved offset is not a STORE, fall back to
        # scanning forward from t_idx to find the real STORE.
        if st_idx is not None and self.instructions[st_idx].opname not in _TERNARY_STORES:
            st_idx = None
        if st_idx is None:
            for fi in range(t_idx, min(t_idx + _MAX_TERNARY_SEARCH_WINDOW, len(self.instructions))):
                if self.instructions[fi].opname in _TERNARY_STORES:
                    st_idx = fi
                    break
        if st_idx is None:
            return
        store_instr = self.instructions[st_idx]
        if store_instr.opname not in _TERNARY_STORES:
            return
        if then_s.argval != store_instr.argval:
            return
        ts_pos = next(
            i for i, x in enumerate(before_jf)
            if x.offset == then_s.offset
        )
        actual_then_expr = [
            x for x in before_jf[:ts_pos] if x.opname not in _TERNARY_SKIP
        ]
        if not self._branch_is_expression(actual_then_expr, then_s.offset):
            return
        else_raw = self.instructions[t_idx: st_idx]
        else_instrs = [x for x in else_raw if x.opname not in _TERNARY_SKIP]
        if not self._branch_is_expression(else_instrs, store_instr.offset):
            return
        store_name = str(store_instr.argval)
        is_true = "IF_TRUE" in ins.opname

        # ── Augmented assignment detection (B2) ───────────────
        aug_op = None
        if actual_then_expr and else_instrs:
            lt = actual_then_expr[-1]
            le = else_instrs[-1]
            if lt.opname == "BINARY_OP" and le.opname == "BINARY_OP" and lt.arg == le.arg:
                aug_op = _AUG_ASSIGN_MAP.get(int(lt.arg) if lt.arg is not None else -1)
            if not aug_op and "INPLACE_" in lt.opname and lt.opname == le.opname:
                aug_op = _INPLACE_ASSIGN_MAP.get(lt.opname)
            if aug_op:
                # Heuristic: Avoid merging string concatenations containing newlines
                if self._has_newline_const(actual_then_expr + else_instrs):
                    return
                actual_then_expr.pop()
                else_instrs.pop()

        if not aug_op and self._has_inplace(actual_then_expr + else_instrs):
            return    # `x //= 2` calls __ifloordiv__ and may mutate: not the same as `x = x // 2`
        self.prescan.ternary_jumps[ins.offset] = store_name, actual_then_expr, else_instrs, is_true, aug_op
        for x in then_raw:
            self.prescan.ternary_suppress.add(x.offset)
        for x in else_instrs:
            self.prescan.ternary_suppress.add(x.offset)
        return

    def _tail_copy_expr_ok(self, expr: list) -> bool:
        """One value of its own: never dipping into the outer stack, finishing one deep.

        A statement arm that built part of the tail itself (`return f"a {n} b"`
        in an if/else) finishes deeper and is left as statements.
        """
        if not expr or any(self._is_compound_cjump(x.opname) for x in expr):
            return False  # an and/or arm is the boolop machinery's, not this fold's
        if any(x.opname in ("FORMAT_VALUE", "FORMAT_SIMPLE", "FORMAT_WITH_SPEC",
                            "CONVERT_VALUE") for x in expr):
            # A formatted fragment (`f"{a!r}"` as the whole arm) is an
            # _FStringField, not a plain value; the ternary renders it as
            # text and the replayed BUILD_STRING loses the field braces.
            return False
        if not self._branch_is_expression(expr, expr[-1].offset):
            return False
        depth = 0
        for x in expr:
            try:
                depth += self._stack_effect(x)
            except (ValueError, TypeError):
                return False
            if depth < 0:
                return False
        return depth == 1

    @staticmethod
    def _tail_copy_tail_ok(tail: list) -> bool:
        """Whether *tail* is a copied consumer tail that replays safely on a ternary."""
        # A store or jump in the tail is statements, not a copied tail. A
        # method tail loads a NULL+method pair off the arm value, and a
        # subscript tail (BINARY_OP 26 on 3.14+) binds tighter than the
        # ternary; replaying either on the ternary misbinds. A
        # LIST_TO_TUPLE tail replays as a shadowable `tuple(...)` lookup
        # once its operand is a ternary instead of a list display.
        blocked = ("LOAD_ATTR", "LOAD_METHOD", "GET_ATTR", "BINARY_SUBSCR",
                   "BINARY_SLICE", "LIST_TO_TUPLE")
        if any(x.opname not in _TERNARY_PURE and x.opname != "POP_TOP" for x in tail):
            return False
        if any(x.opname in blocked or (x.opname == "BINARY_OP" and x.arg == 26)
               or (x.opname == "CALL_INTRINSIC_1"
                   and "LIST_TO_TUPLE" in str(x.argrepr)) for x in tail):
            return False
        return any(x.opname in _STACKSINK_OPS for x in tail[:-1])

    def _tail_copy_else_sig(self, ins, t_idx: int, then_sig: list, offset_to_idx: Dict[int, int]):
        """The else arm's significant instructions, or None when this is not a copied tail.

        A compound test (`x if c or d else y`, #432) reaches the same arms
        from an earlier jump; folding only this jump would drop that clause,
        so the whole shape stays with the statement reconstruction.
        """
        then_start = then_sig[0].offset
        else_start = self.instructions[t_idx].offset
        idx = offset_to_idx[ins.offset]
        for prev in self.instructions[:idx]:
            if self._is_compound_cjump(prev.opname) and \
                    self._get_jump_target(prev) in (then_start, else_start):
                return None
        # The else arm ends at its first arm-end; anything past it is not ours.
        else_sig = []
        for x in self.instructions[t_idx:t_idx + _MAX_TERNARY_SEARCH_WINDOW]:
            if x.opname in _TERNARY_SKIP:
                continue
            else_sig.append(x)
            if x.opname in _TERNARY_ARM_ENDS:
                return else_sig
        return None

    def _ternary_tail_copy(self, ins: BytecodeInstruction, t_idx: int, then_raw: list, then_sig: list,
                           offset_to_idx: Dict[int, int]) -> None:
        """A ternary whose arms each carry a copy of the tail that consumes it (#427).

        3.10 and 3.12+ copy a short tail into both arms instead of joining:
        ``return f"{a} {x if c else y} {b}"`` compiles the conditional test
        with the earlier fields already on the stack, then each arm loads its
        value and repeats ``FORMAT_VALUE … BUILD_STRING … RETURN_VALUE``.
        The arms are an expression plus an identical tail, so record the
        ternary, suppress the whole then-arm and the else expression, and
        let the else tail replay once with the ternary on the stack.
        """
        if not then_sig or then_sig[-1].opname not in _TERNARY_ARM_ENDS:
            return
        else_sig = self._tail_copy_else_sig(ins, t_idx, then_sig, offset_to_idx)
        if else_sig is None:
            return

        # Longest identical tail first: the compiler copies from where the
        # conditional value is consumed, so the maximal common suffix is
        # the copied tail and what precedes it is each arm's expression.
        for tail_len in range(min(len(then_sig), len(else_sig)) - 1, 1, -1):
            then_expr, tail = then_sig[:-tail_len], then_sig[-tail_len:]
            else_expr, else_tail = else_sig[:-tail_len], else_sig[-tail_len:]
            if _copy_signature(tail) != _copy_signature(else_tail):
                continue
            if not self._tail_copy_tail_ok(tail):
                continue
            if not self._tail_copy_expr_ok(then_expr) or not self._tail_copy_expr_ok(else_expr):
                continue
            if self._has_inplace(then_expr + else_expr):
                continue
            is_true = "IF_TRUE" in ins.opname
            self.prescan.ternary_jumps[ins.offset] = "", then_expr, else_expr, is_true, None
            for x in then_raw:
                self.prescan.ternary_suppress.add(x.offset)
            for x in else_expr:
                self.prescan.ternary_suppress.add(x.offset)
            return

    def _ternary_without_jump(self, ins: BytecodeInstruction, t_idx: int, then_raw: list, then_sig: list,
                              offset_to_idx: Dict[int, int]) -> None:
        """A ternary with no jump in the then-branch: both arms store to the same name; record it when they are expressions."""
        # ── Pattern A: no JUMP_FORWARD ────────────────────────────────
        store_idxs = [i for i, x in enumerate(then_sig) if x.opname in _TERNARY_STORES]
        if len(store_idxs) != 1:
            self._ternary_tail_copy(ins, t_idx, then_raw, then_sig, offset_to_idx)
            return
        store_pos = store_idxs[0]
        then_store = then_sig[store_pos]
        before_store = then_sig[:store_pos]

        if not self._branch_is_expression(before_store, then_store.offset):
            return

        # Find the first STORE in the else-branch
        else_store = None
        for i in range(t_idx, min(t_idx + _MAX_TERNARY_SHORT_SEARCH_WINDOW, len(self.instructions))):
            xi = self.instructions[i]
            if xi.opname in _TERNARY_STORES:
                else_store = xi
                break
            if xi.opname not in _TERNARY_PURE and xi.opname not in _TERNARY_SUB_OPS \
                    and xi.opname not in _BOOLOP_PARTS:
                break

        if else_store is None or else_store.argval != then_store.argval:
            return

        es_idx = offset_to_idx[else_store.offset]
        # 3.12+ duplicates a short tail (`return y`) into both arms. Whatever follows
        # the then-store must be that same tail after the else-store; anything else
        # means the arms are separate statements, not one conditional expression.
        then_tail = [x for x in then_sig[store_pos + 1:] if x.opname not in ("NOP",)]
        else_tail = [x for x in self.instructions[es_idx + 1: es_idx + 1 + len(then_tail) * 2]
                     if x.opname not in _TERNARY_SKIP and x.opname != "NOP"][:len(then_tail)]
        if then_tail and _copy_signature(then_tail) != _copy_signature(else_tail):
            return
        if not then_tail or then_tail[-1].opname not in _TERNARY_ARM_ENDS:
            return  # the then-arm runs on into the else-store (`if c: y = 1` then `y = 2`): two statements
        if self._uses_outer_stack(before_store):
            return  # the arm finishes an expression begun before the test
        else_raw = self.instructions[t_idx: es_idx]
        else_instrs = [x for x in else_raw if x.opname not in _TERNARY_SKIP]
        if not self._branch_is_expression(else_instrs, else_store.offset):
            return

        store_name = str(then_store.argval)
        is_true = "IF_TRUE" in ins.opname

        # ── Augmented assignment detection (Pattern A) ───────────────
        aug_op = None
        if before_store and else_instrs:
            lt = before_store[-1]
            le = else_instrs[-1]
            if lt.opname == "BINARY_OP" and le.opname == "BINARY_OP" and lt.arg == le.arg:
                aug_op = _AUG_ASSIGN_MAP.get(int(lt.arg) if lt.arg is not None else -1)
            if not aug_op and "INPLACE_" in lt.opname and lt.opname == le.opname:
                aug_op = _INPLACE_ASSIGN_MAP.get(lt.opname)
            if aug_op:
                if self._has_newline_const(before_store + else_instrs):
                    return
                before_store.pop()
                else_instrs.pop()

        if not aug_op and self._has_inplace(before_store + else_instrs):
            return
        self.prescan.ternary_jumps[ins.offset] = store_name, before_store, else_instrs, is_true, aug_op
        for x in then_raw:
            self.prescan.ternary_suppress.add(x.offset)
        for x in else_instrs:
            self.prescan.ternary_suppress.add(x.offset)

    @staticmethod
    def _has_inplace(instrs: List[BytecodeInstruction]) -> bool:
        """Whether any instruction is an in-place operator (``x //= 2``), which is not the same as ``x = x // 2``."""
        return any(x.opname.startswith("INPLACE_") or (x.opname == "BINARY_OP" and x.arg is not None
                                                       and 13 <= int(x.arg) <= 25) for x in instrs)

    def _has_newline_const(self, instrs: List[BytecodeInstruction]) -> bool:
        """Heuristic: Return True if any instruction loads a string constant containing a literal newline."""
        return any("CONST" in x.opname and isinstance(x.argval, str) and "\n" in x.argval for x in instrs)

    def _format_fstring_part(self, p: str) -> str:
        """Unwrap a string fragment (which might be a literal) and escape it for inclusion in an f-string."""
        is_literal = False
        if p.startswith('"""') and p.endswith('"""') and len(p) >= 6:
            p = p[3:-3]
            is_literal = True
        elif p.startswith("'''") and p.endswith("'''") and len(p) >= 6:
            p = p[3:-3]
            is_literal = True
        elif len(p) >= 2 and p[0] == p[-1] and p[0] in ("'", '"'):
            p = p[1:-1]
            is_literal = True
            
        if is_literal:
            p = p.replace("{", "{{").replace("}", "}}")
            p = p.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
            p = p.replace('"', '\\"')
        return p

    def _match_augassign_store(self, left: str, instr_store: "BytecodeInstruction") -> bool:
        """Return True if *instr_store* writes back to the same target as *left*.

        Handles all store variants:
        - ``STORE_SUBSCR``: left must look like a subscript expression ``x[...]``.
        - All named stores (``STORE_FAST``, ``STORE_NAME``, ``STORE_GLOBAL``,
          ``STORE_ATTR``, ``STORE_DEREF``): store name must equal the last
          component of *left* (handles plain names and attribute chains).
        """
        if instr_store.opname in ("STORE_SUBSCR", "STORE_SLICE"):
            return "[" in left and left.endswith("]")
        store_name = str(instr_store.argval)
        left_tail = left.split(".")[-1]
        return store_name == left_tail or left == store_name or left.endswith("." + store_name)

    # ------------------------------------------------------------------
    # Compound boolean condition pre-scan
    # ------------------------------------------------------------------

    def _prescan_compound_conds(self) -> None:
        """Pre-scan for compound boolean conditions (and/or chains).

        Python compiles ``if A or B and C:`` into a sequence of conditional
        jumps that all share at most two distinct targets:

        * **body_target** – the first instruction of the if-body (where a
          short-circuit POP_JUMP_IF_TRUE lands, meaning "this clause is True,
          skip the rest and execute the body").
        * **end_target** – the instruction after the if-body (where a
          POP_JUMP_IF_FALSE lands, meaning "this clause is False, skip the
          body").

        The final (controlling) jump in the chain is always a
        POP_JUMP_IF_FALSE → end_target.  All earlier jumps are either:
          - POP_JUMP_IF_TRUE  → body_target  (short-circuit OR)
          - POP_JUMP_IF_FALSE → end_target   (short-circuit AND, same end)

        This method:
        1. Finds every consecutive run of POP_JUMP_IF_* instructions that all
           share the same end_target and optionally a shared body_target.
        2. Uses ``_eval_cond_expr`` to compute the expression string for each
           clause (the pure-expression instructions between adjacent jumps).
        3. Assembles the combined condition string using ``and``/``or``.
        4. Stores the result in ``_compound_cond_map[controlling_jump_offset]``.
        5. Adds all non-controlling intermediate instructions to
           ``_compound_suppress`` (so they are skipped during normal dispatch).
        """

        self.prescan.compound_cond_map = {}   # controlling_offset -> combined_cond_str
        self.prescan.compound_suppress = set()  # instruction offsets to skip

        instrs = self.instructions
        n = len(instrs)
        offset_to_idx = {ins.offset: i for i, ins in enumerate(instrs)}

        # Ternary jumps must not be touched here (they are pure expression nodes)
        ternary_offsets = set(self.prescan.ternary_jumps.keys())

        # The compiler copies a small exit block to every jump that reaches it, so the
        # exits of one condition can sit at different offsets (`while a and b:` ends in
        # a `return None` per jump). Blocks that are the same return are one target.
        canonical_return = self._canonical_return_blocks()

        i = 0
        while i < n:
            ins = instrs[i]
            # Only start a group at a brand-new POP_JUMP_IF_*
            if not self._is_compound_cjump(ins.opname):
                i += 1
                continue
            if ins.offset in ternary_offsets:
                i += 1
                continue

            # -----------------------------------------------------------
            # Gather the group: starting at index i, collect consecutive
            # conditional-jump instructions.  Between each pair of jumps the
            # only instructions allowed are pure expression builders.
            # -----------------------------------------------------------
            group = self._gather_compound_group(i, ternary_offsets)

            def get_logical_t(t_val):
                return self._logical_target(t_val, offset_to_idx, canonical_return)

            valid, body_target, end_target = self._trim_compound_group(group, get_logical_t)

            if not valid or len(group) < 2:
                i += 1
                continue

            # -----------------------------------------------------------
            # Build the combined condition string.
            # -----------------------------------------------------------
            parts = self._compound_parts(group, get_logical_t, body_target, end_target)
            combined, _, _ = self._assemble_compound(parts, group, 0, len(parts), end_target)

            # Register: controlling jump gets combined cond; all others are suppressed.
            # -----------------------------------------------------------
            controlling_idx, controlling_instr, _, _ = group[-1]
            self.prescan.compound_cond_map[controlling_instr.offset] = combined

            for _, ginstr, _, _ in group[:-1]:
                self.prescan.compound_suppress.add(ginstr.offset)

            i = controlling_idx + 1

    def _canonical_return_blocks(self) -> dict:
        """Offset of each small exit block (`return <const>`) -> the first block that is the same return."""
        instrs = self.instructions
        n = len(instrs)
        first_return_block: dict = {}
        canonical_return: dict = {}
        for k, ins_k in enumerate(instrs):
            if ins_k.opname == "RETURN_CONST":
                key = ("RETURN_CONST", type(ins_k.argval), repr(ins_k.argval))
            elif (ins_k.opname == "LOAD_CONST" and k + 1 < n
                    and instrs[k + 1].opname == "RETURN_VALUE"):
                key = ("LOAD_CONST+RETURN_VALUE", type(ins_k.argval), repr(ins_k.argval))
            else:
                continue
            canonical_return[ins_k.offset] = first_return_block.setdefault(key, ins_k.offset)
        return canonical_return

    def _gather_compound_group(self, i: int, ternary_offsets: set) -> list:
        """The run of conditional jumps that starts at index *i*: ``(jump index, jump, clause instructions, clause start)``."""
        instrs = self.instructions
        n = len(instrs)
        group: list = []   # list of (jump_instr_idx, jump_instr, expr_instrs_before_it)
        start_i = i
        # Scan backwards from the first jump to find the start of the
        # first clause's expression (stop at any non-_COMPOUND_EXPR_OPS instruction,
        # including a previous jump, RESUME, STORE, etc.).
        first_expr_start = i
        scan_back = i - 1
        while scan_back >= 0:
            bop = instrs[scan_back].opname
            if bop in _COMPOUND_SKIP:
                scan_back -= 1
                continue
            if bop in _COMPOUND_EXPR_OPS:
                first_expr_start = scan_back
                scan_back -= 1
            else:
                break  # hit a non-expression instruction

        prev_jump_end_idx = first_expr_start

        j = i
        while j < n:
            jinstr = instrs[j]
            is_cjump = self._is_compound_cjump(jinstr.opname)
            if jinstr.opname in _COMPOUND_SKIP:
                j += 1
                continue
            if is_cjump and jinstr.offset not in ternary_offsets:
                # Collect expression instructions since the previous jump
                expr_instrs = [
                    instrs[k] for k in range(prev_jump_end_idx, j)
                    if instrs[k].opname not in _COMPOUND_SKIP
                ]
                # All of them must be pure expression builders
                if not all(op.opname in _COMPOUND_EXPR_OPS for op in expr_instrs):
                    break  # not a clean chain
                # Start offset of this clause's expression
                expr_start_off = expr_instrs[0].offset if expr_instrs else jinstr.offset
                group.append((j, jinstr, expr_instrs, expr_start_off))
                prev_jump_end_idx = j + 1
                j += 1
                continue
            if jinstr.opname in _COMPOUND_EXPR_OPS:
                j += 1
                continue
            break  # something else → end of group
        return group

    def _logical_target(self, t_val: int, offset_to_idx: Dict[int, int], canonical_return: dict) -> int:
        """Where control really goes from *t_val*: past no-ops and through jumps, with copies of one exit as one."""
        instrs = self.instructions
        curr = t_val
        visited = set()
        while curr not in visited:
            visited.add(curr)
            idx = offset_to_idx.get(curr)
            if idx is None:
                break
            ins = instrs[idx]
            if ins.opname in getattr(self, "_GENERIC_SKIP_OPS", ("NOP", "RESUME", "CACHE")):
                curr = instrs[idx+1].offset
                continue
            if curr in canonical_return:
                return canonical_return[curr]
            if ins.opname == "POP_TOP":
                look = idx + 1
                while look < len(instrs) and instrs[look].opname in getattr(self, "_GENERIC_SKIP_OPS", ("NOP", "RESUME", "CACHE")):
                    look += 1
                if look < len(instrs) and instrs[look].opname in ("JUMP_FORWARD", "JUMP_ABSOLUTE"):
                    curr = self._get_jump_target(instrs[look])
                    continue
            break
        return curr

    def _trim_compound_group(self, group: list, get_logical_t) -> Tuple[bool, int, int]:
        """Drop jumps from the end of *group* until its targets form one condition: ``(valid, body_target, end_target)``."""
        instrs = self.instructions
        n = len(instrs)
        valid = False
        body_target = end_target = -1
        while len(group) >= 2:
            last_jump_idx = group[-1][0]
            body_target = -1
            for k in range(last_jump_idx + 1, n):
                if instrs[k].opname not in _COMPOUND_SKIP:
                    body_target = get_logical_t(instrs[k].offset)
                    break
            end_target = get_logical_t(self._get_jump_target(group[-1][1]))
            jump_starts = {get_logical_t(g[3]) for g in group}

            valid = True
            for (_, jinstr, _, _) in group:
                t = get_logical_t(self._get_jump_target(jinstr))
                if t == body_target:
                    pass
                elif t == end_target or t in jump_starts:
                    pass
                else:
                    valid = False
                    break
            if valid:
                break
            group.pop()
        return valid, body_target, end_target

    def _compound_parts(self, group: list, get_logical_t, body_target: int, end_target: int) -> list:
        """The text of each clause of a compound condition: ``(text, the jump after it is an or, its target)``."""
        parts: list = []  # list of (cond_str, is_or_connector, next_t)

        sub = _pick_decompiler_class(self)(self.code_obj, self.indent_level, self.beautification_level, target_version=self.target_version)
        self._share_diagnostics_with(sub)

        for _, jinstr, expr_instrs, _ in group:
            for xi in expr_instrs:
                sub._handle_instruction(xi)
            raw_expr = str(sub.stack.pop()) if sub.stack else str(sub._unknown("condition left no value on the stack"))

            t = get_logical_t(self._get_jump_target(jinstr))
            op = jinstr.opname
            is_success_type = "IF_TRUE" in op

            if t == body_target:
                is_or_jump = True
            elif t == end_target:
                is_or_jump = False
            else:
                is_or_jump = is_success_type

            if "IF_NONE" in op and "NOT" not in op:
                cond_str = f"{raw_expr} is None" if is_or_jump else f"{raw_expr} is not None"
            elif "IF_NOT_NONE" in op:
                cond_str = f"{raw_expr} is not None" if is_or_jump else f"{raw_expr} is None"
            elif "IF_TRUE" in op:
                cond_str = raw_expr if is_or_jump else f"not {raw_expr}"
            else:
                cond_str = f"not {raw_expr}" if is_or_jump else raw_expr

            parts.append((cond_str, is_or_jump, t))
        return parts

    def _join_flat(self, parts: list, s_idx: int, e_idx: int) -> tuple:
        """Linearly joins parts[s_idx:e_idx] without recursion."""
        comb = parts[s_idx][0]
        h_or = False
        for k in range(s_idx + 1, e_idx):
            c = "or" if parts[k-1][1] else "and"
            if c == "and" and h_or:
                comb = f"({comb})"
                h_or = False

            next_term = parts[k][0]
            chained = None
            if c == "and":
                chained = collapse_chained_comparisons(comb, next_term, self.beautification_level)
            if chained:
                comb = chained
            else:
                comb = f"{comb} {c} {next_term}"

            h_or = h_or or (c == "or")
        return comb, parts[e_idx-1][1], h_or

    def _assemble_compound(self, parts: list, group: list, start_idx: int, end_idx: int, context_exit: int) -> tuple:
        """Assemble parts[start_idx:end_idx]. Returns (expr, next_conn_is_or, has_top_level_or)."""
        if start_idx + 1 == end_idx:
            return parts[start_idx][0], parts[start_idx][1], False

        subs: list = []  # list of (expr, unit_is_or, has_or)
        i = start_idx
        while i < end_idx:
            curr_expr, curr_is_or, curr_target = parts[i]
            j = i + 1

            if curr_target < context_exit:
                # Deeper nesting detected.
                while j < end_idx and group[j][3] < curr_target:
                    j += 1
                sub_expr, sub_is_or, sub_has_or = self._assemble_compound(parts, group, i, j, curr_target)
                if sub_has_or:
                    sub_expr = f"({sub_expr})"
                    sub_has_or = False
                subs.append((sub_expr, sub_is_or, sub_has_or))
            else:
                # Shared-target grouping (non-recursive).
                while j < end_idx and parts[j][2] == curr_target:
                    j += 1
                if j > i + 1:
                    subs.append(self._join_flat(parts, i, j))
                else:
                    subs.append((curr_expr, curr_is_or, False))
            i = j

        combined = subs[0][0]
        has_or = subs[0][2]

        for k in range(1, len(subs)):
            next_expr, next_is_or, next_has_or = subs[k]
            conn = "or" if subs[k-1][1] else "and"

            if conn == "and" and has_or:
                combined = f"({combined})"
                has_or = False

            if conn == "and" and next_has_or:
                next_expr = f"({next_expr})"

            chained = None
            if conn == "and" and not has_or and not next_has_or:
                chained = collapse_chained_comparisons(combined, next_expr, self.beautification_level)
            if chained:
                combined = chained
            else:
                combined = f"{combined} {conn} {next_expr}"
            has_or = has_or or (conn == "or") or next_has_or

        return combined, subs[-1][1], has_or

    def _last_inverted_clause(self, jump_offset: int, loop_end: int) -> int:
        """
        3.14: the last conditional jump of a condition at the head of a loop that leaves by
        jumping back to an enclosing loop (`expr; POP_JUMP_IF_TRUE next; JUMP_BACKWARD head`
        per clause), or *jump_offset* when it is not one.
        """
        instrs = self.instructions
        index = {ins.offset: k for k, ins in enumerate(instrs)}
        k = index[jump_offset]
        last = k
        while True:
            pair = self._exit_pair_jump(k)
            j = (pair if pair is not None else k) + 1
            while j < len(instrs) and instrs[j].offset <= loop_end and (
                    instrs[j].opname in _COMPOUND_EXPR_OPS or instrs[j].opname in _COMPOUND_SKIP):
                j += 1
            clause = (j < len(instrs) and instrs[j].offset < loop_end and instrs[j].opname.startswith("POP_JUMP")
                      and "IF_TRUE" in instrs[j].opname)
            if clause and (pair is not None or self._exit_pair_jump(j) is not None):
                k = last = j
                continue
            break
        return instrs[last].offset

    def _is_clause_exit_jump(self, k: int, body_start: int) -> bool:
        """
        Whether the backward jump at *k*, in the copy of a loop condition below the body, is the
        second half of a clause: it leaves for an enclosing loop's head (after `IF_TRUE next`),
        or repeats the body (after an `or` clause's `IF_FALSE next`).
        """
        ins = self.instructions[k]
        if not self._is_backward_instruction(ins):
            return False
        window = range(max(k - 4, 0), k)
        target = self._get_jump_target(ins)
        if target < body_start:
            return any(self._exit_pair_jump(j) == k for j in window)
        return target == body_start and any(self._skips_jump_to(j, body_start) for j in window)

    def _skips_jump_to(self, k: int, head: int) -> bool:
        """Whether the conditional jump at *k* hops over a backward jump to *head* (`IF_FALSE next; JUMP_BACKWARD head`)."""
        instrs = self.instructions
        if not instrs[k].opname.startswith("POP_JUMP"):
            return False
        j = k + 1
        while j < len(instrs) and instrs[j].opname in _COMPOUND_SKIP:
            j += 1
        return (j + 1 < len(instrs) and self._is_backward_instruction(instrs[j])
                and self._get_jump_target(instrs[j]) == head
                and self._get_jump_target(instrs[k]) == instrs[j + 1].offset)

    def _exit_pair_jump(self, k: int) -> Optional[int]:
        """
        Index of the backward jump that follows the conditional jump at *k* when the two make
        one "go on, or leave the loop" step: `POP_JUMP_IF_TRUE next; JUMP_BACKWARD head`.
        """
        instrs = self.instructions
        if not (instrs[k].opname.startswith("POP_JUMP") and "IF_TRUE" in instrs[k].opname):
            return None
        j = k + 1
        while j < len(instrs) and instrs[j].opname in _COMPOUND_SKIP:
            j += 1
        if j < len(instrs) and self._is_backward_instruction(instrs[j]):
            return j
        return None

    def _inverted_chain(self, guard_idx: int):
        """
        The clauses of a `while a and b:` / `a or b` condition whose exit is a jump back to an
        enclosing loop's head (3.12+), as `[(jump index, first index of its expression, exit jump index)]`.

        Each clause is `expr; POP_JUMP_IF_TRUE t; JUMP_BACKWARD head` (go on at `t`, or leave) or,
        in an `or`, `expr; POP_JUMP_IF_TRUE body` (done, enter the body). The last clause is the
        guard itself.
        """
        instrs = self.instructions
        chain = []
        jump = guard_idx
        while True:
            start = jump
            while start > 0 and (instrs[start - 1].opname in _COMPOUND_EXPR_OPS
                                 or instrs[start - 1].opname in _COMPOUND_SKIP):
                start -= 1
            while instrs[start].opname in _COMPOUND_SKIP:
                start += 1
            chain.insert(0, (jump, start, self._exit_pair_jump(jump)))
            prev = start - 1
            while prev >= 0 and instrs[prev].opname in _COMPOUND_SKIP:
                prev -= 1
            if prev < 0:
                break
            if self._is_backward_instruction(instrs[prev]):
                pair = prev - 1
                while pair >= 0 and instrs[pair].opname in _COMPOUND_SKIP:
                    pair -= 1
                if pair >= 0 and self._exit_pair_jump(pair) == prev:
                    jump = pair
                    continue
            elif instrs[prev].opname.startswith("POP_JUMP") and "IF_TRUE" in instrs[prev].opname:
                jump = prev
                continue
            break
        return chain

    def _chain_target(self, jump: BytecodeInstruction, starts: list, body_entry: int):
        """Where *jump* of an inverted chain goes: "body", or the index of the clause that starts at its target."""
        target = self._get_jump_target(jump)
        if target == body_entry:
            return "body"
        return starts.index(target) if target in starts else None

    def _chain_condition(self, i: int, chain: list, exprs: list, targets: list):
        """
        `(text, is_or)` of the condition made by clauses *i* on of an inverted chain, or None
        for a shape that is not a plain `and` / `or` run.
        """
        on = targets[i]
        if on is None:
            return None
        if chain[i][2] is not None:  # leaves when false
            if on == "body":
                return (exprs[i], False) if i == len(chain) - 1 else None
            rest = self._chain_condition(on, chain, exprs, targets)
            if rest is None:
                return None
            return f"{exprs[i]} and {f'({rest[0]})' if rest[1] else rest[0]}", False
        if on != "body":
            return self._chain_or_group(i, on, chain, exprs, targets)
        rest = self._chain_condition(i + 1, chain, exprs, targets) if i + 1 < len(chain) else None
        return None if rest is None else (f"{exprs[i]} or {rest[0]}", True)

    def _chain_or_group(self, i: int, on: int, chain: list, exprs: list, targets: list):
        """`(a or b) and rest`: the clauses of the group all jump to where `rest` starts, the last one leaving otherwise."""
        last = next((m for m in range(i + 1, len(chain)) if chain[m][2] is not None), None)
        if last is None or targets[last] != on or last != on - 1 or any(targets[m] != on for m in range(i, last)):
            return None
        rest = self._chain_condition(on, chain, exprs, targets)
        if rest is None:
            return None
        return f"({' or '.join(exprs[i:last + 1])}) and {f'({rest[0]})' if rest[1] else rest[0]}", False

    def _prescan_inverted_chains(self) -> None:
        """
        3.12+: give a `while` whose condition has several clauses, and whose exit is a jump back
        to an enclosing loop's head, one combined condition.

        Every clause either jumps on (to the next clause or the body) or leaves by the jump after
        it, so the condition is read off the targets: a clause that jumps straight to the body is
        followed by `or`, one that leaves is followed by `and`.
        """
        instrs = self.instructions
        index = {ins.offset: k for k, ins in enumerate(instrs)}
        for guard, body_start in list(self.prescan.inverted_guards.items()):
            body_entry = self._get_jump_target(instrs[index[guard]])
            chain = self._inverted_chain(index[guard])
            if len(chain) < 2:
                continue
            starts = [instrs[start].offset for _, start, _ in chain]
            sub = _pick_decompiler_class(self)(self.code_obj, self.indent_level, self.beautification_level,
                                               target_version=self.target_version)
            self._share_diagnostics_with(sub)
            exprs = []
            for (jump, start, _) in chain:
                for xi in instrs[start:jump]:
                    if xi.opname not in _COMPOUND_SKIP:
                        sub._handle_instruction(xi)
                exprs.append(str(sub.stack.pop()) if sub.stack else None)
            if None in exprs:
                continue
            targets = [self._chain_target(instrs[jump], starts, body_entry) for jump, _, _ in chain]
            built = self._chain_condition(0, chain, exprs, targets)
            if built is None:
                continue
            self.prescan.compound_cond_map[instrs[chain[-1][0]].offset] = built[0]
            for jump, _, exit_jump in chain:
                if jump != chain[-1][0]:
                    self.prescan.compound_suppress.add(instrs[jump].offset)
                if exit_jump is not None:
                    self.prescan.loop_exit_jumps.add(instrs[exit_jump].offset)

    def _is_compound_cjump(self, opname: str) -> bool:
        """
        Identify conditional POP_JUMP_* opcode names that participate in compound boolean expressions.

        Parameters:
                opname (str): The opcode name to test (e.g., "POP_JUMP_IF_FALSE").

        Returns:
                True if `opname` is a POP_JUMP_* variant used for compound boolean conditions (`IF_FALSE`, `IF_TRUE`, `IF_NONE`, or `IF_NOT_NONE`), False otherwise.
        """
        return "POP_JUMP" in opname and (
            "IF_FALSE" in opname
            or "IF_TRUE" in opname
            or "IF_NONE" in opname
            or "IF_NOT_NONE" in opname
        )

    # ── PEP 709 inlined comprehensions (3.12+) ─────────────────────────

    # BUILD_* -> (open, close, element accumulator, unpacking accumulator,
    # unpacking star). The unpacking accumulator is 3.15's PEP 798 element
    # (``[*x for x in nested]``, ``{**x for x in nested}``, #418).
    _COMP_KINDS = {"BUILD_LIST": ("[", "]", "LIST_APPEND", "LIST_EXTEND", "*"),
                   "BUILD_SET": ("{", "}", "SET_ADD", "SET_UPDATE", "*"),
                   "BUILD_MAP": ("{", "}", "MAP_ADD", "DICT_UPDATE", "**")}
    _COMP_SKIP = ("NOP", "CACHE", "NOT_TAKEN", "TO_BOOL")

    def _collapse_inlined_comprehensions(self):
        """
        Replace each PEP 709 inlined comprehension with one synthetic
        INLINED_COMPREHENSION instruction carrying its rendered text.

        Since 3.12 list/set/dict comprehensions are compiled into the enclosing
        code object instead of a nested <listcomp> function::

            <iterable> GET_ITER
            LOAD_FAST_AND_CLEAR x ...      save the comprehension variables
            SWAP; BUILD_LIST 0; SWAP       (3.13 adds a second GET_ITER)
            FOR_ITER end
              <target> <filters / nested fors> <element> LIST_APPEND
              JUMP_BACKWARD
            end: END_FOR [POP_TOP | POP_ITER]
            SWAP; STORE_FAST x ...         restore the saved variables

        plus a cleanup handler (SWAP, POP_TOP, SWAP, STORE_FAST..., RERAISE)
        that the exception table points at. Both the comprehension and its
        handler are removed from the instruction stream. Shapes that are not
        fully recognised are left untouched. Innermost comprehensions are
        collapsed first, so nested ones render recursively.
        """
        instrs = self.instructions
        if not any(ins.opname == "LOAD_FAST_AND_CLEAR" for ins in instrs):
            return
        entries = self._exception_entries() or []
        i = len(instrs) - 1
        while i >= 0:
            if instrs[i].opname == "LOAD_FAST_AND_CLEAR" and not self._continues_save_run(i):
                match = self._match_inlined_comprehension(i)
                if match is not None:
                    end, rendered, consumer = match
                    first, last = instrs[i].offset, instrs[end].offset
                    synth = BytecodeInstruction(
                        opcode=-1, opname="INLINED_COMPREHENSION", arg=None,
                        argval=rendered, offset=first,
                        starts_line=instrs[i].starts_line,
                        is_jump_target=instrs[i].is_jump_target,
                        argrepr=rendered[0] + "..." + rendered[3],
                    )
                    instrs[i:end + 1] = [synth] + ([consumer] if consumer else [])
                    targets = {e.target for e in entries if first <= e.start <= last}
                    self._drop_comprehension_handlers(targets)
                    i = min(i, len(instrs) - 1)
            i -= 1

    def _report_async_comprehensions(self) -> None:
        """
        Report an inlined (3.12+) comprehension that awaits and was not rebuilt: its loop is written out as
        statements over temporaries, which is not what the source says. The ones that were rebuilt are gone by now.
        """
        if not self.code_obj.co_flags & (_CO_COROUTINE | _CO_ASYNC_GENERATOR):
            return
        first = next((self.instructions[n] for n in self._inlined_comprehension_starts()
                      if self._awaits_before_end(n)), None)
        if first is not None:
            self._report(UNSUPPORTED_VERSION_CONSTRUCT, "this async comprehension is not decompiled (issue #85)", first)

    def _inlined_comprehension_starts(self) -> List[int]:
        """Indexes of the LOAD_FAST_AND_CLEAR that open an inlined comprehension the collapse left alone."""
        return [n for n, ins in enumerate(self.instructions)
                if ins.opname == "LOAD_FAST_AND_CLEAR" and not self._continues_save_run(n)]

    def _awaits_before_end(self, start: int) -> bool:
        """True if an await or an async iteration comes between the instruction at *start* and the end of its loop."""
        for ins in self.instructions[start:]:
            if (ins.opname in ("GET_AITER", "GET_ANEXT", "GET_AWAITABLE", "SEND", "YIELD_FROM", "ANEXT_EXPR", "AWAIT_EXPR")
                    or ins.offset in self._async_for_offsets):    # (the awaiting loops are folded by now)
                return True
            if ins.opname in ("END_FOR", "END_ASYNC_FOR", "RETURN_VALUE", "RETURN_CONST"):
                return False
        return False

    def _continues_save_run(self, i: int) -> bool:
        """True if the LOAD_FAST_AND_CLEAR at *i* follows another one (`LOAD_FAST_AND_CLEAR x; MAKE_CELL x; ...`)."""
        instrs = self.instructions
        before = instrs[i - 1].opname if i > 0 else ""
        if before == "MAKE_CELL" and i > 1:
            before = instrs[i - 2].opname
        return before == "LOAD_FAST_AND_CLEAR"

    def _drop_comprehension_handlers(self, targets):
        """Remove the SWAP/POP_TOP/SWAP/STORE_FAST.../RERAISE cleanup blocks."""
        instrs = self.instructions
        for target in targets:
            idx = next((k for k, ins in enumerate(instrs) if ins.offset == target), None)
            if idx is None:
                continue
            k = idx
            while k < len(instrs) and instrs[k].opname in (
                    "SWAP", "POP_TOP", "STORE_FAST", "STORE_FAST_STORE_FAST"):
                k += 1
            if k < len(instrs) and instrs[k].opname == "RERAISE":
                del instrs[idx:k + 1]

    @staticmethod
    def _store_names(ins) -> Optional[List[str]]:
        if ins.opname in ("STORE_FAST", "STORE_DEREF", "STORE_NAME", "STORE_GLOBAL"):
            return [str(ins.argval)]
        if ins.opname == "STORE_FAST_STORE_FAST" and isinstance(ins.argval, (tuple, list)):
            return [str(n) for n in ins.argval]
        return None

    def _match_inlined_comprehension(self, start: int):
        """
        Match an inlined comprehension whose first LOAD_FAST_AND_CLEAR is at
        *start*. Returns (index of its last instruction, rendered parts) or
        None. Rendered parts are (open, element, clauses_after_iterable, close,
        first_target); the iterable itself is already on the stack. The third
        item is the instruction that consumes the result when the compiler
        moved it ahead of the restores (else None).
        """
        instrs = self.instructions
        n_ins = len(instrs)
        k = start
        saved: List[str] = []
        while k < n_ins and instrs[k].opname in ("LOAD_FAST_AND_CLEAR", "MAKE_CELL"):
            if instrs[k].opname == "LOAD_FAST_AND_CLEAR":     # (a loop variable a closure captures is a cell too)
                saved.append(str(instrs[k].argval))
            k += 1
        if not (k + 2 < n_ins and instrs[k].opname == "SWAP"
                and instrs[k + 1].opname in self._COMP_KINDS and not instrs[k + 1].arg
                and instrs[k + 2].opname == "SWAP"):
            return None
        open_, close, acc_op, unpack_op, star = self._COMP_KINDS[instrs[k + 1].opname]
        k += 3
        if k < n_ins and instrs[k].opname == "GET_ITER":   # 3.13
            k += 1
        if k >= n_ins or instrs[k].opname != "FOR_ITER":
            return None
        head = instrs[k]
        end_idx = next((j for j in range(k + 1, n_ins)
                        if instrs[j].offset == self._get_jump_target(head)), None)
        if end_idx is None or instrs[end_idx].opname != "END_FOR":
            return None
        body = instrs[k + 1:end_idx]

        # Restore sequence: [3.13+: POP_TOP | POP_ITER] then either SWAP (the result
        # stays on the stack) or, when the result is consumed at once, the
        # consuming store / POP_TOP -- followed by STORE_FAST of each saved name.
        j = end_idx + 1
        # 3.12's END_FOR pops the iterator itself; 3.13+ emit a separate pop.
        if (j < n_ins and self._supports("separate_iterator_pop")
                and instrs[j].opname in ("POP_TOP", "POP_ITER")):
            j += 1
        j = self._past_comprehension_handler(j)
        consumer = None
        if j < n_ins and instrs[j].opname == "SWAP":
            j += 1
        elif j < n_ins and (instrs[j].opname == "POP_TOP" or (
                self._store_names(instrs[j]) is not None
                and len(self._store_names(instrs[j])) == 1)):
            consumer = instrs[j]
            j += 1
        else:
            return None
        restored: List[str] = []
        while j < n_ins and len(restored) < len(saved):
            names = self._store_names(instrs[j])
            if names is None or instrs[j].opname not in ("STORE_FAST", "STORE_FAST_STORE_FAST"):
                break
            restored.extend(names)
            j += 1
        if sorted(restored) != sorted(saved):
            return None

        parsed = self._parse_comprehension_body(body, head, acc_op, unpack_op, star)
        if parsed is None:
            return None
        first_target, clauses, element, is_async = parsed
        return j - 1, (open_, element, clauses, close, first_target, "async for" if is_async else "for"), consumer

    def _past_comprehension_handler(self, j: int) -> int:
        """
        Index after the cleanup handler (`SWAP; POP_TOP; SWAP; STORE_FAST...; RERAISE`) that a jump at *j* skips,
        or *j*: an async comprehension ends with its `END_ASYNC_FOR`, so the compiler jumps over the handler.
        """
        instrs = self.instructions
        if j >= len(instrs) or instrs[j].opname != "JUMP_FORWARD":
            return j
        target = self._get_jump_target(instrs[j])
        end = next((n for n, ins in enumerate(instrs) if ins.offset == target), None)
        if end is None or end <= j + 1 or instrs[end - 1].opname != "RERAISE" or instrs[j + 1].opname != "SWAP":
            return j
        if [x.opname for x in instrs[j + 2:j + 4]] != ["POP_TOP", "SWAP"]:
            return j
        return end

    def _parse_comp_target(self, body: list, pos: int):
        """Parse a for-target (name or tuple unpacking). Returns (text, pos) or None."""
        pending: List[str] = []
        parsed = self._parse_store_target(body, pos, pending)
        return None if parsed is None or pending else (parsed[0], parsed[2])

    def _parse_store_target(self, body: list, pos: int, pending: Optional[List[str]] = None, members: bool = False):
        """
        Parse the assignment target that starts at ``body[pos]``.

        ``pos`` must point at the unpacking instruction (``UNPACK_SEQUENCE``/``UNPACK_EX``)
        or at the first STORE_* of a simple name target. The returned ``next_pos`` is the
        index of the first instruction *after* the entire target.

        A target is a name (``STORE_FAST``/``STORE_NAME``/``STORE_GLOBAL``/
        ``STORE_DEREF``), or an unpacking: ``UNPACK_SEQUENCE n`` followed by *n* targets,
        or ``UNPACK_EX`` for a starred one (#156), whose operand holds the number of
        targets before the star in its low byte and after it in the high byte, with the
        starred target in between. 3.13+'s ``STORE_FAST_STORE_FAST`` stores two names,
        which may belong to two consecutive targets; *pending* carries the second.

        With *members*, a target may also be an attribute or a subscript (``obj.attr``, ``obj[key]``): the
        loads of the object (and key) come before its store, and are read as an expression (#337). That is
        only for the targets of a `for` loop and a `with`, where nothing else can take them.

        Returns:
            ``(text, is_tuple, next_pos)``, or None when the code there is not a plain
            target (an attribute or subscript store, for example, unless *members*).
        """
        if pending is None:
            pending = []
        if pending:
            return pending.pop(0), False, pos
        while pos < len(body) and body[pos].opname in _GENERIC_SKIP_OPS:
            pos += 1
        ins = body[pos] if pos < len(body) else None
        names = self._store_names(ins) if ins is not None else None
        if names:
            pending.extend(names[1:])
            return names[0], False, pos + 1
        shape = _unpack_shape(ins)
        if shape is None:
            return self._parse_member_target(body, pos) if members else None
        count, star = shape
        parts: List[str] = []
        pos += 1
        for i in range(count):
            sub = self._parse_store_target(body, pos, pending, members)
            if sub is None:
                return None
            text, nested, pos = sub
            if nested:
                text = f"({text})"
            parts.append("*" + text if i == star else text)
        text = ", ".join(parts) + ("," if count == 1 else "")
        return text, True, pos

    def _parse_member_target(self, body: list, pos: int) -> Optional[Tuple[str, bool, int]]:
        """
        The attribute, subscript or slice target whose loads start at ``body[pos]``, as ``(text, False, next_pos)``, or None.

        The loads of the object (and of the key, or of the two ends of a slice) are followed by ``STORE_ATTR``,
        ``STORE_SUBSCR`` or, from 3.12, ``STORE_SLICE`` that takes the item.
        """
        stores = ("STORE_ATTR", "STORE_SUBSCR", "STORE_SLICE")
        k = pos
        while k < len(body) and k - pos < _MAX_MEMBER_TARGET and body[k].opname not in stores:
            op = body[k].opname
            if op.startswith(("STORE_", "UNPACK_", "DELETE_", "FOR_ITER", "RETURN_", "RAISE")) or "JUMP" in op:
                return None
            k += 1
        if k >= len(body) or k == pos or body[k].opname not in stores:
            return None
        store = body[k].opname
        parts = self._eval_comp_slice(body[pos:k], {"STORE_ATTR": 1, "STORE_SUBSCR": 2, "STORE_SLICE": 3}[store])
        if parts is None:
            return None
        receiver = self._receiver(parts[0])
        if store == "STORE_ATTR":
            text = f"{receiver}.{body[k].argval}"
        elif store == "STORE_SLICE":
            start, stop = ("" if str(part) == "None" else part for part in parts[1:])
            text = f"{receiver}[{start}:{stop}]"
        else:
            text = f"{receiver}[{parts[1]}]"
        return text, False, k + 1

    def _eval_comp_slice(self, instrs: list, count: int = 1, consumer=None) -> Optional[List[str]]:
        """
        Evaluate an instruction slice to *count* expressions. Jumps are allowed
        only when they stay inside the slice (conditional expressions), which
        the ternary prescan then reconstructs. *consumer* is the instruction
        that uses the values; the prescan sees it as context but it is not run.
        """
        if any(ins.opname in ("FOR_ITER", "RETURN_VALUE", "RETURN_CONST",
                              "RAISE_VARARGS", "RERAISE") for ins in instrs):
            return None
        offsets = {ins.offset for ins in instrs}
        end = consumer.offset if consumer is not None else (instrs[-1].offset + 2 if instrs else 0)
        has_jumps = False
        for ins in instrs:
            if "JUMP" in ins.opname:
                has_jumps = True
                if self._get_jump_target(ins) not in offsets and self._get_jump_target(ins) != end:
                    return None
        sub = _pick_decompiler_class(self)(self.code_obj, self.indent_level,
                                          self.beautification_level,
                                          target_version=self.target_version)
        # The slice is only a candidate: when it is rejected the caller reconstructs the
        # comprehension another way. So its reports are collected apart, and reach this
        # decompiler (and stop a strict run) only if the slice is the one that is used.
        sub.diagnostics = []
        try:
            run = [ins for ins in instrs if ins.opname not in self._COMP_SKIP]
            sub.instructions = run + ([consumer] if consumer is not None else [])
            if has_jumps:
                sub._prescan_ternaries()
            sub.pc = 0
            while sub.pc < len(run):
                ins = sub.instructions[sub.pc]
                sub.pc += 1
                sub._handle_instruction(ins)
        except (IndexError, KeyError, AttributeError, TypeError, ValueError) as exc:
            # The slice was not a plain expression, or the sub-decompiler failed on it. Either
            # way no expression comes out, so the caller keeps its own rendering.
            self._report(INTERNAL_ERROR, f"evaluating a comprehension slice failed: {type(exc).__name__}: {exc}")
            return None
        if sub.reconstructed or len(sub.stack) != count:
            return None
        for diagnostic in sub.diagnostics:
            if diagnostic not in self.diagnostics:
                self.diagnostics.append(diagnostic)
            if self.strict:
                raise DecompilationError(diagnostic)
        return [str(v) for v in sub.stack]

    def _parse_comprehension_body(self, body: list, head, acc_op: str, unpack_op: str, star: str):
        """
        Parse the loop body of an inlined comprehension into
        (first_target, clauses_text, element_text), or None.
        """
        body = list(body)
        heads = [head.offset]
        parsed = self._parse_comp_target(body, 0)
        if parsed is None:
            return None
        first_target, pos = parsed
        clauses: List[str] = []
        n = len(body)
        async_flags = [head.offset in self._async_for_offsets]

        def is_back_to_head(ins):
            return ins.opname.startswith("JUMP_BACKWARD") and self._get_jump_target(ins) == heads[-1]

        def filter_form(k):
            """'keep' / 'skip' when body[k] is a comprehension filter jump, else None."""
            target = self._get_jump_target(body[k])
            m = k + 1
            while m < n and body[m].opname in self._COMP_SKIP:
                m += 1
            if m + 1 < n and is_back_to_head(body[m]) and body[m + 1].offset == target:
                return "keep"
            if target == heads[-1] or any(is_back_to_head(x) and x.offset == target for x in body):
                return "skip"
            return None   # a jump inside an expression (e.g. a conditional expression)

        while pos < n:
            # Find the next control instruction from pos.
            k = pos
            while k < n and not (
                    (body[k].opname.startswith("POP_JUMP_IF") and filter_form(k))
                    # The comprehension's own append reaches below one iterator per loop; a
                    # shallower one builds a display inside the element (``[*xs, i]``).
                    or (body[k].opname in (acc_op, unpack_op)
                        and int(body[k].arg or 0) == len(heads) + 1)
                    or (body[k].opname == "GET_ITER" and k + 1 < n and body[k + 1].opname == "FOR_ITER")):
                k += 1
            if k >= n:
                return None
            ctl = body[k]
            if ctl.opname in (acc_op, unpack_op):
                vals = self._eval_comp_slice(body[pos:k], 2 if ctl.opname == "MAP_ADD" else 1, ctl)
                if vals is None:
                    return None
                if ctl.opname == unpack_op:
                    element = self._unpacked(star, _without_await_parentheses(vals[0]))
                elif acc_op == "MAP_ADD":
                    element = f"{vals[0]}: {vals[1]}"
                else:
                    element = _without_await_parentheses(vals[0])
                # The rest must be the back-jumps closing each nested loop.
                rest = [x for x in body[k + 1:] if x.opname not in self._COMP_SKIP]
                expect = list(reversed(heads))
                closing = []
                for x in rest:
                    if x.opname in ("END_FOR", "POP_TOP", "POP_ITER"):
                        continue
                    if not x.opname.startswith("JUMP_BACKWARD"):
                        return None
                    closing.append(self._get_jump_target(x))
                if closing != expect:
                    return None
                return first_target, "".join(clauses), element, async_flags[0]
            if ctl.opname == "GET_ITER":
                vals = self._eval_comp_slice(body[pos:k])
                if vals is None:
                    return None
                inner_head = body[k + 1]
                tgt = self._parse_comp_target(body, k + 2)
                if tgt is None:
                    return None
                clauses.append(f" {'async ' if inner_head.offset in self._async_for_offsets else ''}for {tgt[0]} in {vals[0]}")
                heads.append(inner_head.offset)
                pos = tgt[1]
                continue
            # Filter: cond POP_JUMP_IF_x  [NOT_TAKEN]  JUMP_BACKWARD head
            vals = self._eval_comp_slice(body[pos:k])
            if vals is None:
                return None
            cond = vals[0]
            target = self._get_jump_target(ctl)
            m = k + 1
            while m < n and body[m].opname in self._COMP_SKIP:
                m += 1
            op = ctl.opname
            jumps_when = {"POP_JUMP_IF_TRUE": f"{cond}", "POP_JUMP_IF_FALSE": f"not ({cond})",
                          "POP_JUMP_IF_NONE": f"{cond} is None",
                          "POP_JUMP_IF_NOT_NONE": f"{cond} is not None"}.get(op)
            if jumps_when is None:
                return None
            if (m < n and is_back_to_head(body[m]) and m + 1 < n
                    and body[m + 1].offset == target):
                # Jump skips the `continue` back-jump: the jump condition keeps the item.
                keep = jumps_when
                pos = m + 1
            elif target == heads[-1] or any(is_back_to_head(x) and x.offset == target for x in body):
                # Jump goes straight back to the loop head: it drops the item.
                keep = {"POP_JUMP_IF_TRUE": f"not ({cond})", "POP_JUMP_IF_FALSE": f"{cond}",
                        "POP_JUMP_IF_NONE": f"{cond} is not None",
                        "POP_JUMP_IF_NOT_NONE": f"{cond} is None"}[op]
                pos = k + 1
            else:
                return None
            keep = keep[5:-1] if keep.startswith("not (not ") and keep.endswith(")") else keep
            clauses.append(f" if {keep}")
        return None

    def _op_inlined_comprehension(self, instr: BytecodeInstruction):
        open_, element, clauses, close, target, keyword = instr.argval
        iterable = str(self._pop())
        self.stack.append(f"{open_}{element} {keyword} {target} in {iterable}{clauses}{close}")

    def _eval_cond_expr(self, instrs: list) -> str:
        """
        Constructs a boolean expression string from a sequence of bytecode instructions.

        Takes a list of bytecode instructions that form a pure boolean sub‑expression and reconstructs the equivalent Python condition as a single expression string.

        Parameters:
            instrs (list): Sequence of instruction objects (bytecode slice) that comprise the boolean sub-expression.

        Returns:
            str: The reconstructed boolean expression, or an UnknownExpression if it cannot be determined.
        """
        return self._eval_ternary_branch(instrs)

    _SHORT_CIRCUIT_WORDS = {"JUMP_IF_TRUE_OR_POP": "or", "JUMP_IF_FALSE_OR_POP": "and",
                            "POP_JUMP_IF_TRUE": "or", "POP_JUMP_IF_FALSE": "and",
                            "POP_JUMP_IF_NOT_NONE": "??"}

    def _short_circuit_at(self, instrs: list, i: int) -> Optional[Tuple[str, int, int]]:
        """
        Recognize a value-context `and`/`or` operator starting at ``instrs[i]``.

        3.9 spells it ``JUMP_IF_TRUE_OR_POP`` / ``JUMP_IF_FALSE_OR_POP``; 3.12+ spells it
        ``COPY 1; [TO_BOOL;] POP_JUMP_IF_TRUE/FALSE; [NOT_TAKEN;] POP_TOP``. Returns
        ``(word, target_offset, index_of_right_operand)`` or None.
        """
        ins = instrs[i]
        if ins.opname in ("JUMP_IF_TRUE_OR_POP", "JUMP_IF_FALSE_OR_POP"):
            return self._SHORT_CIRCUIT_WORDS[ins.opname], self._get_jump_target(ins), i + 1
        if ins.opname != "COPY" or ins.arg != 1:
            return None
        j = i + 1
        while j < len(instrs) and instrs[j].opname in ("TO_BOOL", "NOT_TAKEN", "CACHE"):
            j += 1
        if j >= len(instrs) or instrs[j].opname not in ("POP_JUMP_IF_TRUE", "POP_JUMP_IF_FALSE", "POP_JUMP_IF_NOT_NONE"):
            return None
        k = j + 1
        while k < len(instrs) and instrs[k].opname in ("NOT_TAKEN", "CACHE"):
            k += 1
        if k >= len(instrs) or instrs[k].opname != "POP_TOP":
            return None
        if instrs[j].opname == "POP_JUMP_IF_NOT_NONE" and not self._supports("none_coalescing"):
            return None
        return self._SHORT_CIRCUIT_WORDS[instrs[j].opname], self._get_jump_target(instrs[j]), k + 1

    def _guarded_boolop_at(self, instrs: list, i: int) -> Optional[Tuple[str, str, int, int, int]]:
        """
        Recognize ``X and Y or Z`` / ``X or Y and Z`` starting at ``instrs[i]``: when the
        first operator decides, X is discarded and evaluation continues at Z, while Y ends
        in the second operator, which jumps past Z. Two encodings:

        * 3.9-3.13: the first operator is a plain ``POP_JUMP_IF_FALSE/TRUE`` to Z;
        * 3.14: it is a full ``COPY 1 ...`` operator whose target is the ``POP_TOP`` it
          shares with the second operator, just before Z.

        Returns ``(first_word, second_word, y_start, unit_index, z_index)``, where
        ``unit_index`` is where Y's operator starts, or None.
        """
        ins = instrs[i]
        copy_unit = self._short_circuit_at(instrs, i) if ins.opname == "COPY" else None
        if copy_unit is not None:
            first, target, y_start = copy_unit
            pop_idx = next((n for n in range(y_start, len(instrs)) if instrs[n].offset == target), None)
            if pop_idx is None or instrs[pop_idx].opname != "POP_TOP":
                return None
            z_idx = pop_idx + 1
        elif ins.opname in ("POP_JUMP_IF_FALSE", "POP_JUMP_IF_TRUE"):
            target = self._get_jump_target(ins)
            z_idx = next((n for n in range(i + 1, len(instrs)) if instrs[n].offset == target), None)
            if z_idx is None:
                return None
            first = "and" if ins.opname == "POP_JUMP_IF_FALSE" else "or"
            y_start = i + 1
        else:
            return None
        for u in range(y_start, z_idx):
            found = self._short_circuit_at(instrs, u)
            if found is not None and found[2] == z_idx and found[0] != first:
                return first, found[0], y_start, u, z_idx
        return None

    def _branch_is_expression(self, seq: list, end_offset: int) -> bool:
        """
        True if *seq* (one branch of a conditional expression, ending where its value is
        consumed at *end_offset*) is a pure expression, value-context `and`/`or` included.
        """
        # (an arm of `s += a if c else b` ends in the in-place operator, which applies to the value loaded before the test)
        value_seq = seq[:-1] if seq and self._has_inplace(seq[-1:]) else seq
        if any(ins.opname in _TERNARY_SUB_OPS for ins in value_seq) and self._eval_branch_with_sub(value_seq) is None:
            return False        # the small evaluator does not know these opcodes: keep the statements

        def lands_in_branch(ins, target):
            return isinstance(target, int) and ins.offset < target <= end_offset

        i = 0
        ok = bool(seq)
        while ok and i < len(seq):
            guarded = self._guarded_boolop_at(seq, i)
            found = self._short_circuit_at(seq, i)
            if guarded is not None:
                _, _, y_start, unit, z_idx = guarded
                inner = self._short_circuit_at(seq, unit)
                ok = (inner is not None and lands_in_branch(seq[unit], inner[1])
                      and self._branch_is_expression(seq[y_start:unit], end_offset)
                      and self._branch_is_expression(seq[z_idx:], end_offset))
                break
            if found is not None:
                # an operator needs its right operand before the branch ends
                ok = lands_in_branch(seq[i], found[1]) and found[2] < len(seq)
                i = found[2]
            else:
                ok = seq[i].opname in _TERNARY_PURE or seq[i].opname in _TERNARY_SUB_OPS
                i += 1
        return ok

    def _uses_outer_stack(self, seq: list) -> bool:
        """
        True if evaluating *seq* would consume values pushed before it, i.e. the branch
        is the tail of a larger expression (`foo(1, a)` where `foo` and `1` were pushed
        before the test, or `(1, a)` where the `1` was) rather than an expression of its own.
        """
        depth = 0
        for ins in seq:
            try:
                depth += self._stack_effect(ins)
            except (ValueError, TypeError):
                continue
            if depth < 0:
                return True
        # a display built from an element pushed before the test (`(1, a)`) takes it without going below zero
        return (depth < 1 and bool(seq) and seq[-1].opname.startswith("BUILD_")
                and seq[-1].opname != "BUILD_INTERPOLATION")

    def _missing_operand(self, reason: str, instr: BytecodeInstruction):
        """
        An operand a branch evaluator needed that its stack does not have: record a stack
        underflow (an error in strict mode) and carry on with an UnknownExpression.
        """
        self._report(STACK_UNDERFLOW, reason, instr)
        return self._unknown(reason)

    def _has_operands(self, mini_stack: list, needed: int, instr: BytecodeInstruction) -> bool:
        """
        True if a branch evaluator's stack holds *needed* operands for *instr*. If not, record
        a stack underflow (an error in strict mode); the caller then leaves the stack as it is.
        """
        if len(mini_stack) >= needed:
            return True
        self._report(STACK_UNDERFLOW,
                     f"{instr.opname} needs {needed} operand(s) but the branch has {len(mini_stack)}", instr)
        return False

    def _unmapped_operator(self, reason: str, instr: BytecodeInstruction) -> str:
        """
        The text for an operator the tables do not know: record it (an error in strict
        mode) and render it as the placeholder text, because it ends up inside source text.
        """
        self._report(AMBIGUOUS_EXPRESSION, reason, instr)
        return str(self._unknown(reason))

    def _loads_then_call(self, index: int) -> bool:
        """
        True if the instructions from *index* are plain loads (the arguments, or the other operand) and then the
        call or operator that uses the value before them: the join of `(f if c else g)(1, 2)` or `(a if c else b) > 0`.
        """
        instrs = self.instructions
        loads = 0
        k = index
        quiet = _TERNARY_SKIP | {"KW_NAMES", "PUSH_NULL", "PRECALL"}
        while k < len(instrs) and (instrs[k].opname in quiet or instrs[k].opname.startswith("LOAD_")
                                   and instrs[k].opname not in ("LOAD_ATTR", "LOAD_METHOD", "LOAD_BUILD_CLASS")):
            loads += 0 if instrs[k].opname in quiet else 1
            k += 1
        if k + 1 < len(instrs) and instrs[k].opname == "TO_BOOL":
            k += 1
        # (a test after the loads leaves the value on the stack: `(a if c else b, a if d else c)`'s first element)
        return (k < len(instrs) and loads > 0 and (instrs[k].arg or 0) >= 0
                and (instrs[k].opname.startswith("POP_JUMP_") or instrs[k].opname in ("CALL", "CALL_FUNCTION", "CALL_METHOD", "CALL_KW", "CALL_FUNCTION_KW",
                                          "COMPARE_OP", "IS_OP", "CONTAINS_OP", "BINARY_SUBSCR", "BUILD_INTERPOLATION",
                                          "BUILD_TUPLE", "BUILD_LIST", "BUILD_SET", "BUILD_MAP", "BUILD_CONST_KEY_MAP",
                                          "BUILD_STRING", "BUILD_SLICE")
                     or (instrs[k].opname.startswith("BINARY_") and instrs[k].opname != "BINARY_OP")   # (3.9, 3.10)
                     or (instrs[k].opname == "BINARY_OP" and instrs[k].arg is not None and int(instrs[k].arg) < 13)))

    def _eval_branch_with_sub(self, instrs: list) -> Optional[str]:
        """
        The expression a branch of a conditional expression computes, rendered by a sub-decompiler
        over its instructions (every opcode the main decompiler knows), or None when it emits statements.
        """
        dec_class = _pick_decompiler_class(self)
        sub = dec_class.__new__(dec_class)
        DecompilerGeneric.__init__(sub, self.code_obj, indent_level=0, beautification_level=self.beautification_level,
                                   target_version=self.target_version)
        self._share_diagnostics_with(sub)
        sub.prescan = self.prescan.for_handler_section()
        sub.emit = self.emit.for_handler_section()
        sub._async_with_offsets = self._async_with_offsets
        sub._async_for_offsets = self._async_for_offsets
        sub._enclosing_locals = self._enclosing_locals
        sub.instructions = instrs
        sub.pc = 0
        sub._prescan_value_boolops()   # (an `and`/`or` in the branch is a value operator)
        while sub.pc < len(sub.instructions):
            instr = sub.instructions[sub.pc]
            sub.pc += 1
            sub._decompile_step(instr)
        # An operator that joins where the branch ends (its value is what the branch yields).
        while sub.emit.boolop_pending and sub.stack and not sub.emit.boolop_pending[-1][0].startswith("g"):
            kind, left, _ = sub.emit.boolop_pending.pop()
            sub.stack.append(_BoolExpr.join(kind, left, sub.stack.pop()))
        if any(line.strip() for line in sub.reconstructed) or len(sub.stack) != 1:
            return None
        return str(sub.stack[-1])

    def _eval_ternary_branch(self, instrs: list) -> str:
        if any(ins.opname in _TERNARY_SUB_OPS for ins in instrs):
            rendered = self._eval_branch_with_sub(instrs)
            if rendered is not None:
                return rendered
        mini_stack: list = []
        idx = 0
        while idx < len(instrs):
            guarded = self._guarded_boolop_at(instrs, idx) if mini_stack else None
            if guarded is not None:
                # `(X and Y) or Z` / `(X or Y) and Z`, with Z running to the end.
                first, second, y_start, unit, z_idx = guarded
                left = mini_stack.pop()
                middle = self._eval_ternary_branch(instrs[y_start:unit])
                right = self._eval_ternary_branch(instrs[z_idx:])
                mini_stack.append(f"(({left} {first} {middle}) {second} {right})")
                idx = len(instrs)
                continue
            found = self._short_circuit_at(instrs, idx)
            if found is not None and mini_stack:
                # `left and/or right`: the right operand runs up to the jump's target
                # (or to the end of the branch, where the operator's value is used).
                word, target, resume = found
                end = next((n for n in range(resume, len(instrs)) if instrs[n].offset >= target), len(instrs))
                left = mini_stack.pop()
                right = self._eval_ternary_branch(instrs[resume:end])
                mini_stack.append(f"({left} {word} {right})")
                idx = end
                continue
            ins = instrs[idx]
            idx += 1
            op = ins.opname
            if op in ("CACHE", "RESUME", "NOT_TAKEN", "COPY_FREE_VARS",
                      "PRECALL", "PUSH_NULL", "TO_BOOL",
                      "RETURN_CONST", "RETURN_VALUE"):
                continue
            self._eval_branch_op(ins, mini_stack)
        return str(mini_stack[-1]) if mini_stack else self._unknown("expression left no value on the stack")

    def _eval_branch_op(self, ins, mini_stack: list) -> None:
        """Apply one instruction of a ternary branch to the mini stack of rendered operands."""
        op = ins.opname
        if op == "LOAD_FAST_BORROW_LOAD_FAST_BORROW":
            if isinstance(ins.argval, (tuple, list)) and len(ins.argval) >= 2:
                mini_stack.append(str(ins.argval[0]))
                mini_stack.append(str(ins.argval[1]))
            return
        if op in ("LOAD_FAST", "LOAD_NAME", "LOAD_GLOBAL",
                  "LOAD_SMALL_INT", "LOAD_FAST_BORROW",
                  "LOAD_CONST_BORROW", "LOAD_DEREF",
                  "LOAD_GLOBAL_MODULE", "LOAD_CONST"):
            val = ins.argval
            if val is None and op == "LOAD_SMALL_INT":
                val = ins.arg
            if op == "LOAD_GLOBAL_MODULE" and isinstance(val, (list, tuple)) and val:
                val = val[0]
            if "CONST" in op or "SMALL_INT" in op:
                mini_stack.append(self._format_val(val))
            else:
                mini_stack.append(str(val))
        elif op in ("CONVERT_VALUE", "FORMAT_VALUE", "FORMAT_SIMPLE", "FORMAT_WITH_SPEC", "BUILD_STRING", "BUILD_CONST_KEY_MAP", "BUILD_MAP"):
            self._eval_branch_format_op(ins, mini_stack)
        elif op in ("GET_ATTR", "LOAD_ATTR", "LOAD_METHOD"):
            if self._has_operands(mini_stack, 1, ins):
                obj = mini_stack.pop()
                obj_str = self._wrap_negative_literal(obj)
                mini_stack.append(f"{obj_str}.{ins.argval}")
        elif op in ("CALL", "CALL_FUNCTION", "CALL_METHOD"):
            num = int(ins.arg) if ins.arg is not None else 0
            args = []
            for _ in range(num):
                args.insert(0, mini_stack.pop() if mini_stack else self._missing_operand("call argument missing", ins))
            func = mini_stack.pop() if mini_stack else self._missing_operand("callee missing", ins)
            if " + NULL" in str(func) or "|NULL" in str(func):
                func = str(func).split(" + ", maxsplit=1)[0].split("|")[0]
            mini_stack.append(f"{func}({', '.join(args)})")
        elif op == "COMPARE_OP":
            if self._has_operands(mini_stack, 2, ins):
                right, left = mini_stack.pop(), mini_stack.pop()
                op_sym = str(ins.argval)
                m = re.search(r"\(([^)]+)\)", op_sym)
                if m:
                    op_sym = m.group(1)
                mini_stack.append(f"{left} {op_sym} {right}")
        elif op == "BINARY_OP":
            if self._has_operands(mini_stack, 2, ins):
                right, left = mini_stack.pop(), mini_stack.pop()
                op_map = {0: "+", 1: "&", 2: "//", 3: "<<", 4: "@", 5: "*",
                          6: "%", 7: "|", 8: "**", 9: ">>", 10: "-", 11: "/", 12: "^",
                          26: "[]"}
                sym = op_map.get(int(ins.arg) if ins.arg is not None else -1)
                if sym is None:
                    sym = self._unmapped_operator(f"unknown binary operator ({ins.arg})", ins)
                if sym == "[]":
                    mini_stack.append(f"{left}[{right}]")
                else:
                    mini_stack.append(f"({left} {sym} {right})")
        elif op in ("IS_OP",):
            if self._has_operands(mini_stack, 2, ins):
                right, left = mini_stack.pop(), mini_stack.pop()
                sym = "is not" if bool(ins.arg) else "is"
                mini_stack.append(f"{left} {sym} {right}")
        elif op in ("CONTAINS_OP",):
            if self._has_operands(mini_stack, 2, ins):
                container, item = mini_stack.pop(), mini_stack.pop()
                sym = "not in" if bool(ins.arg) else "in"
                mini_stack.append(f"{item} {sym} {container}")
        elif op in _UNARY_SYMBOLS or (
                op == "CALL_INTRINSIC_1" and "UNARY_POSITIVE" in str(ins.argrepr)):
            if self._has_operands(mini_stack, 1, ins):
                symbol = _UNARY_SYMBOLS.get(op, "+")
                mini_stack.append(f"({symbol}{_unary_operand(mini_stack.pop())})")
        elif op == "BUILD_SLICE":
            # Python 3.9: BUILD_SLICE N pops stop,start (and optionally step)
            argc = ins.arg if ins.arg is not None else 2
            step = str(mini_stack.pop()) if (argc == 3 and mini_stack) else None
            stop = str(mini_stack.pop()) if mini_stack else 'None'
            start = str(mini_stack.pop()) if mini_stack else 'None'
            s = '' if start == 'None' else start
            e = '' if stop == 'None' else stop
            if step is None or step == 'None':
                mini_stack.append(f'{s}:{e}')
            else:
                mini_stack.append(f'{s}:{e}:{step}')
        elif op == "BINARY_SLICE":
            # Python 3.11+: pops stop, start, container
            if self._has_operands(mini_stack, 3, ins):
                stop, start, container = mini_stack.pop(), mini_stack.pop(), mini_stack.pop()
                s = "" if str(start) == "None" else str(start)
                e = "" if str(stop) == "None" else str(stop)
                mini_stack.append(f"{container}[{s}:{e}]")
        elif op == "BINARY_SUBSCR":
            if self._has_operands(mini_stack, 2, ins):
                key, obj = mini_stack.pop(), mini_stack.pop()
                # If key is a slice-notation string (from BUILD_SLICE), keep it as-is
                if isinstance(key, str) and ':' in key and not key.startswith("'"):
                    mini_stack.append(f"{obj}[{key}]")
                else:
                    mini_stack.append(f"{obj}[{key}]")
        elif op in (
            "BINARY_ADD", "BINARY_SUBTRACT", "BINARY_MULTIPLY",
            "BINARY_TRUE_DIVIDE", "BINARY_FLOOR_DIVIDE", "BINARY_MODULO",
            "BINARY_POWER", "BINARY_LSHIFT", "BINARY_RSHIFT",
            "BINARY_AND", "BINARY_OR", "BINARY_XOR", "BINARY_MATRIX_MULTIPLY",
        ):
            # Python 3.9 named binary opcodes
            _bin_map = {
                "BINARY_ADD": "+", "BINARY_SUBTRACT": "-",
                "BINARY_MULTIPLY": "*", "BINARY_TRUE_DIVIDE": "/",
                "BINARY_FLOOR_DIVIDE": "//", "BINARY_MODULO": "%",
                "BINARY_POWER": "**", "BINARY_LSHIFT": "<<",
                "BINARY_RSHIFT": ">>", "BINARY_AND": "&",
                "BINARY_OR": "|", "BINARY_XOR": "^",
                "BINARY_MATRIX_MULTIPLY": "@",
            }
            if self._has_operands(mini_stack, 2, ins):
                right, left = mini_stack.pop(), mini_stack.pop()
                sym = _bin_map.get(op)
                if sym is None:
                    sym = self._unmapped_operator(f"unknown binary operator ({op})", ins)
                l_s = str(left)
                r_s = str(right)
                # Add parens only when the left operand is a compound expression
                # (has spaces and is not already a parenthesised atom or string literal)

                def _needs_parens(s: str) -> bool:
                    if not s or s[0] in ("'", '"', "(", "[", "{"):
                        return False  # string literal or already wrapped
                    return " " in s and not s.startswith("(") and s.endswith(")")
                if _needs_parens(l_s):
                    l_s = f"({l_s})"
                mini_stack.append(f"{l_s} {sym} {r_s}")

    def _eval_branch_format_op(self, ins, mini_stack: list) -> None:
        """The f-string and container-building instructions of a ternary branch."""
        op = ins.opname
        if op == "CONVERT_VALUE":
            val = mini_stack.pop() if mini_stack else "{expr}"
            mini_stack.append(_ConvertedValue(str(val), self._FSTRING_CONVERSIONS.get(int(ins.arg or 0), "")))
        elif op in ("FORMAT_VALUE", "FORMAT_SIMPLE", "FORMAT_WITH_SPEC", "BUILD_STRING", "BUILD_CONST_KEY_MAP", "BUILD_MAP"):
            if op in ("FORMAT_VALUE", "FORMAT_SIMPLE", "FORMAT_WITH_SPEC"):
                flags = int(ins.arg) if ins.arg is not None else 0
                conversion = self._FSTRING_CONVERSIONS.get(flags & 0x03, "") if op == "FORMAT_VALUE" else ""
                spec = mini_stack.pop() if mini_stack and (op == "FORMAT_WITH_SPEC" or (op == "FORMAT_VALUE" and flags & 0x04)) else None
                val = mini_stack.pop() if mini_stack else "{expr}"
                if isinstance(val, _ConvertedValue):
                    conversion = val.conversion
                mini_stack.append(self._make_fstring_field(val, conversion, spec))
            elif op == "BUILD_STRING":
                count = int(ins.arg) if ins.arg is not None else 0
                parts = []
                for _ in range(count):
                    if mini_stack:
                        p_val = mini_stack.pop()
                        p = p_val.piece if isinstance(p_val, _FStringField) else self._format_fstring_part(str(p_val))
                        parts.insert(0, p)
                res = "".join(parts)
                quote = self._fstring_quote(res) if '"' in res or "\n" in res else '"'
                mini_stack.append(_FString(f"f{quote}{res}{quote}", res))
            elif op in ("BUILD_MAP", "BUILD_CONST_KEY_MAP"):
                count = int(ins.arg) if ins.arg is not None else 0
                pop_cnt = (count * 2) if op == "BUILD_MAP" else (count + 1)
                for _ in range(pop_cnt):
                    if mini_stack: mini_stack.pop()
                mini_stack.append("{}") # Placeholder for dict

    def _has_conditional_jump(self) -> bool:
        """Return True if any POP_JUMP_IF_FALSE/TRUE exists anywhere."""
        return any(
            "POP_JUMP_IF_FALSE" in ins.opname or "POP_JUMP_IF_TRUE" in ins.opname
            for ins in self.instructions
        )

    def _loop_cond_before_body(self, body_start_offset: int) -> bool:
        """Return True if there is a POP_JUMP_IF_* BEFORE body_start_offset."""
        return any(
            ("POP_JUMP_IF_FALSE" in ins.opname or "POP_JUMP_IF_TRUE" in ins.opname)
            and ins.offset < body_start_offset
            for ins in self.instructions
        )

    def _prescan_while_loops(self):
        """Pre-scan all JUMP_BACKWARD instructions to identify while-loop structure.

        For each JUMP_BACKWARD(body_start) we know:
          - body_start  = offset the backward jump targets (loop body entry)
          - dup_start   = first instruction after last STORE in body
          - guard_offset= offset of POP_JUMP_IF_FALSE just before JUMP_BACKWARD

        We pre-populate:
          _while_body_offsets  : instruction offsets to suppress (dup condition block)
          _while_header_targets: maps body_start -> loop-guard POP_JUMP offset
                                 (so the POP_JUMP at that offset becomes the while header)
        """
        self.prescan.while_header_targets = {}  # body_start -> guard_pjif_offset
        self.prescan.while_true_ends = set()     # end offsets of while-True (NOP-driven) loops
        self.prescan.inner_back_jumps = self._find_inner_back_jumps()
        self.prescan.loop_ends = {}              # (the answers of `_loop_end_after` depend on the jumps just found)
        self.prescan.dup_guard_exits = set()
        self.prescan.inverted_guards = {}
        self.prescan.relocated_exits = {}
        self.prescan.relocated_suppress = set()

        for jb_idx, jb in enumerate(self.instructions):
            if not (self._is_backward_instruction(jb) or self._is_conditional_back_jump(jb)):
                continue
            # A handler that ends by jumping back to the code after its `try` (the
            # handler table sits at the end of the function) is not a loop.
            # A handler that continues the loop is not the loop's closing back-edge either.
            if (self._is_handler_exit_back_jump(jb_idx)
                    and not self._is_sole_loop_back_edge(jb_idx)):
                continue
            # The jump back to a loop-exit `return` placed inside the loop is not a loop.
            if self._exit_block_of_trampoline(jb_idx) is not None:
                continue
            exit_block = self._exit_block_after(jb_idx) or self._late_exit_block(jb_idx)
            # A `continue`, or the end of an if/else branch threaded to the loop
            # head, is not the loop's own back-edge and defines no guard.
            if jb.offset in self.prescan.inner_back_jumps:
                continue
            body_start = self._get_jump_target(jb)

            # The loop guard: POP_JUMP_IF_FALSE immediately before body_start
            # whose target is beyond JUMP_BACKWARD (the loop-exit path).
            # We want the CLOSEST (highest offset) qualifying guard to correctly
            # associate nested inner loops with their own guard.
            # The while-loop guard: the conditional jump that exits the loop.
            # Python 3.12-: guard is BEFORE body_start (condition checked at top).
            # Python 3.14+: guard may be AFTER body_start (do-while style, condition
            #               checked at bottom, just before JUMP_BACKWARD).
            # Strategy: find the conditional jump that is CLOSEST to body_start
            # (either just before or anywhere before jb.offset) whose target
            # is BEYOND jb.offset (i.e. exits the loop).
            # Also: dis may leave argval unresolved on 3.14, so compute the
            # absolute target two ways and take the larger.
            # Trivial opcodes that can appear between a guard's fall-through
            # and the loop body_start without meaning the guard is not a real
            # while-guard (e.g. NOT_TAKEN hint, NOP, RESUME, etc.).

            # A `while True:` loop is headed by a NOP (3.12+): it has no
            # condition at its head, so no conditional jump after the head can
            # be its guard. Those are `if ...: break` statements.
            head_instr = next(
                (i for i in self.instructions if i.offset == body_start), None
            )
            head_is_nop = head_instr is not None and head_instr.opname == "NOP"
            head_is_for = head_instr is not None and head_instr.opname in _TRY_LOOP_HEADS
            if head_instr is not None and head_instr.opname == "FOR_ITER":
                # A loop headed by FOR_ITER is a `for` loop and has no `while` guard; a
                # conditional jump in its body is an `if`, even one that lands right after
                # the back-edge (`if c: return x` as the last statement).
                continue
            guard_offset = self._find_while_guard(jb, body_start, head_is_nop, head_is_for, exit_block)
            if guard_offset > body_start and self._supports("loop_head_condition"):
                # 3.9 and 3.14 test the condition at the loop head: for `while a and b:`
                # every clause jumps out, and the last one is the guard that opens the body.
                guard_offset = self._last_jump_of_condition(guard_offset, jb.offset)
                if self._supports("inverted_loop_guards"):
                    guard_offset = self._last_inverted_clause(guard_offset, jb.offset)
            if guard_offset >= 0:
                self._register_while_guard(jb_idx, jb, body_start, guard_offset, exit_block)
            else:
                # while-True pattern: no conventional guard found, but the
                # back-edge target is a known jump target (loop start).
                # Record sentinel -1 so _handle_instruction emits 'while True:'
                body_instr = next(
                    (ins for ins in self.instructions if ins.offset == body_start), None
                )
                # Do NOT classify FOR_ITER / GET_ITER / GET_ANEXT as while-True:
                # those are for-loop heads whose back-edge is the loop iterator
                # stepping, not an unconditional while-True loop body.
                if (body_instr and body_instr.is_jump_target
                        and body_instr.opname not in _TRY_LOOP_HEADS):
                    self.prescan.while_header_targets[body_start] = -1
        self._register_canonical_loop_nops()

    def _canonical_loop_nop(self, target: int) -> int:
        """The loop NOP just before a `while True:` body start, or the start itself (3.10-3.13)."""
        prev = None
        for ins in self.instructions:
            if ins.offset >= target:
                break
            prev = ins
        return prev.offset if prev is not None and prev.opname == "NOP" else target

    def _closing_back_edges(self) -> List[Tuple[int, BytecodeInstruction, int]]:
        """(index, jump, target) of each `while True:` closing back-edge."""
        return [(k, ins, self._get_jump_target(ins))
                for k, ins in enumerate(self.instructions)
                if (self._is_backward_instruction(ins) or self._is_conditional_back_jump(ins))
                and ins.offset not in self.prescan.inner_back_jumps
                and not self._is_handler_exit_back_jump(k)
                and self.prescan.while_header_targets.get(self._get_jump_target(ins)) == -1]

    def _register_canonical_loop_nops(self) -> None:
        """
        3.10-3.13: a `while True:` is headed by a loop NOP, but its closing
        back-edge targets the instruction after it. When that instruction
        is the next loop's NOP (nested loops with nothing between) or a
        `pass`, the outer loop is recorded under the inner head and the
        two loops merge. Record the loop NOP itself as the head as well,
        so each loop keeps its own (#449).
        """
        self.prescan.while_true_loop_nops = set()
        if self._supports("loop_head_condition"):
            return
        for _k, _ins, target in self._closing_back_edges():
            canonical = self._canonical_loop_nop(target)
            if canonical != target:
                # A guarded outer loop's head is not a while-True head:
                # registering it redirects the inner loop's end to the
                # outer loop's (#451).
                if self.prescan.while_header_targets.get(canonical, -1) == -1:
                    self.prescan.while_header_targets.setdefault(canonical, -1)
                    self.prescan.while_true_loop_nops.add(canonical)
        self.prescan.loop_ends = {}

    def _find_while_guard(self, jb, body_start: int, head_is_nop: bool, head_is_for: bool, exit_block) -> int:
        """The offset of the conditional jump that guards the loop whose back-edge is *jb*, or -1 when it has none."""
        guard_offset = -1
        guard_dist = float('inf')   # distance from body_start
        for ins in self.instructions:
            if ins is jb:
                continue
            if head_is_nop and ins.offset > body_start:
                continue
            # A guard after the loop head is the head's own condition only
            # if nothing but condition-evaluating code precedes it. A plain
            # store in between (not a walrus) is a body statement, which
            # makes this conditional an `if` inside the body.
            if (not head_is_for and ins.offset > body_start
                    and self._has_body_store_between(body_start, ins.offset)):
                continue
            # (3.11 spells the conditional jumps POP_JUMP_FORWARD_IF_* / POP_JUMP_BACKWARD_IF_*)
            if not ("JUMP_IF_FALSE" in ins.opname
                    or "JUMP_IF_TRUE" in ins.opname
                    or ins.opname.startswith("POP_JUMP") and "_IF_" in ins.opname):
                continue
            # Must be within the loop (not after jb)
            if ins.offset > jb.offset:
                continue
            # Compute absolute target robustly
            t_argval = self._get_jump_target(ins)
            if t_argval >= 0:
                t = t_argval
            else:
                arg = ins.arg if ins.arg is not None else 0
                # Fallback for unresolved target (e.g. 3.14+ relative jumps)
                t = ins.offset + 2 + (arg * 2)

            # Target must exit the loop: land strictly beyond the
            # back-edge. A jump that lands ON the back-edge itself is an
            # `if` whose false branch skips to the loop head (e.g.
            # `while True: ...; if x: break`), not the loop's guard.
            inverted = self._is_inverted_guard(ins, t, body_start)
            # 3.9 and 3.14 test the condition at the head of the loop, so its guard
            # never lies above `body_start`: a conditional jump there belongs to an
            # enclosing `if`, as in `if a: while b: ...` (the `if` jump is the closest).
            if (ins.offset < body_start and not inverted
                    and self._supports("loop_head_condition")):
                continue
            if t <= jb.offset and not inverted and not (
                    exit_block is not None and t == exit_block[0]) and not (
                    ins.offset > body_start and (
                        self._falls_to_outer_back_jump(ins, body_start)
                        or t < body_start)):  # 3.9/3.10: exit jumps straight to an outer head
                continue
            # For guards positioned BEFORE body_start: the fall-through
            # (ins.offset+2) must reach body_start via only trivial
            # instructions (NOP, NOT_TAKEN, RESUME, CACHE).  If there are
            # real (store/load/call) instructions between the fall-through
            # and body_start, this is an outer 'if' guard, not a while-guard.
            if ins.offset < body_start and not inverted:
                fall_through = ins.offset + 2
                only_trivial = True
                for scan in self.instructions:
                    if fall_through <= scan.offset < body_start:
                        if scan.opname not in _WHILE_TRIVIAL_OPS:
                            only_trivial = False
                            break
                        if scan.opname == "NOP" and not self._supports("loop_head_condition"):
                            only_trivial = False    # the marker of a `while True:` that follows the `if`
                            break
                if not only_trivial:
                    continue  # outer if-guard, skip it
            # Pick the guard closest to body_start (from either direction)
            dist = abs(ins.offset - body_start)
            if dist < guard_dist:
                guard_dist = dist
                guard_offset = ins.offset
        return guard_offset

    def _register_while_guard(self, jb_idx: int, jb, body_start: int, guard_offset: int, exit_block) -> None:
        """Record the loop headed at *body_start* as a `while` with the guard at *guard_offset*, and what its copies and exits suppress."""
        self.prescan.while_header_targets[body_start] = guard_offset
        guard = next(i for i in self.instructions if i.offset == guard_offset)
        late_guard = (self._supports("inverted_loop_guards") and guard_offset > body_start
                      and self._exit_pair_jump(self.instructions.index(guard)) is not None)
        if late_guard:
            self.prescan.inverted_guards[guard_offset] = body_start
        if self._is_inverted_guard(guard, self._get_jump_target(guard), body_start):
            # (the jump that follows it only leaves the loop: the enclosing loop goes on)
            self.prescan.loop_exit_jumps.add(self.instructions[self.instructions.index(guard) + 1].offset)
            self.prescan.inverted_guards[guard_offset] = body_start
        # 3.12/3.13 copy the loop condition to the bottom of the body.
        # Suppress exactly that copy's exit jumps, never body-level ifs.
        after_loop = self.instructions[jb_idx + 1].offset
        before_handlers = (self._exit_block_before_handlers(guard_offset)
                           if exit_block is not None or self._supports("inverted_loop_guards")
                           else None)
        if exit_block is None:
            # The guard exit immediately after the closing back-edge is the
            # ordinary code after the loop, not a relocated return (#444).
            if before_handlers is not None and before_handlers[0] != after_loop:
                exit_block, after_loop = before_handlers[:2], before_handlers[2]
        elif before_handlers is not None and before_handlers[0] == exit_block[0]:
            # The back-edge ends a handler clause, not the handlers: the
            # relocated exit is written where the handlers end, past any
            # clause that follows the continuing one (#449).
            after_loop = before_handlers[2]
        if exit_block is not None:
            # The `return` the guard jumps to sits inside the loop's range; it is the
            # code after the loop, so emit it there rather than in the try body.
            self.prescan.relocated_suppress.update(exit_block[1])
            self.prescan.relocated_exits[after_loop] = exit_block[1]
            if next(i for i in self.instructions if i.offset == after_loop).opname.startswith("JUMP_BACKWARD"):
                self.prescan.loop_exit_jumps.add(after_loop)
        dup_jumps = self._dup_guard_jump_offsets(jb)
        dup_jumps.discard(guard_offset)
        self.prescan.while_body_offsets.update(dup_jumps)
        for ins in self.instructions:
            if ins.offset in dup_jumps and self._get_jump_target(ins) > jb.offset:
                self.prescan.dup_guard_exits.add(self._get_jump_target(ins))
        if self._is_conditional_back_jump(jb):
            self._mark_implicit_returns_after_loop(jb, guard_offset, dup_jumps)

    def _return_block_at(self, offset: int) -> Optional[List[int]]:
        """Offsets of the straight-line run of instructions from *offset* through its first `return`, or None."""
        instrs = self.instructions
        start = next((n for n, ins in enumerate(instrs) if ins.offset == offset), None)
        if start is None:
            return None
        block: List[int] = []
        for ins in instrs[start:]:
            if (ins.opname.startswith(("POP_JUMP", "JUMP"))
                    or ins.opname in ("RERAISE", "PUSH_EXC_INFO", "FOR_ITER", "RAISE_VARARGS")):
                return None
            block.append(ins.offset)
            if ins.opname in ("RETURN_VALUE", "RETURN_CONST"):
                return block
        return None

    def _finally_copy_return(self, x, entry) -> bool:
        """Whether RETURN *x* follows entry's protected range through a finally copy.

        The copy between the range end and the return is verified
        against the same finally body inlined in a handler wrapper
        (`PUSH_EXC_INFO`, the copy, `RERAISE`), so a tail after the
        try is not mistaken for it (#451).
        """
        if entry.lasti or not x.opname.startswith("RETURN_") or x.offset <= entry.end + 4:
            return False
        instrs = self.instructions
        seg = [i for i in instrs if entry.end <= i.offset < x.offset
               and i.opname not in ("CACHE", "NOP")]
        if not seg or any("JUMP" in i.opname or i.opname in (
                "PUSH_EXC_INFO", "CHECK_EXC_MATCH", "RERAISE") for i in seg):
            return False
        def sig_of(i):
            # Copies may borrow loads the original does not (3.14).
            name = i.opname.replace("_BORROW", "")
            return (name, i.argrepr if name == "LOAD_CONST" else "")
        sig = [sig_of(i) for i in seg]
        for k, ins in enumerate(instrs):
            if ins.opname != "PUSH_EXC_INFO":
                continue
            cand = [i for i in instrs[k + 1:k + 1 + len(seg) + 8]
                    if i.opname not in ("CACHE", "NOP")][:len(seg)]
            if [sig_of(i) for i in cand] != sig:
                continue
            after = instrs[k + 1 + len(seg):k + 3 + len(seg)]
            if any(i.opname == "RERAISE" for i in after):
                return True
        return False

    def _exit_block_after(self, idx: int) -> Optional[Tuple[int, List[int]]]:
        """
        3.12+: the loop-exit `return` placed inside the loop's own range.

        When the compiler lays a loop that ends the function out around a `try`, the
        `return` after the loop is placed ahead of the handlers, and the closing
        back-edge at *idx* is followed by a jump straight back to it. Returns
        (offset of the block, offsets of its instructions), or None.
        """
        instrs = self.instructions
        if idx + 1 >= len(instrs) or instrs[idx].opname != "JUMP_BACKWARD":
            return None
        nxt = instrs[idx + 1]
        if not nxt.opname.startswith("JUMP_BACKWARD"):
            return None
        target = self._get_jump_target(nxt)
        if not isinstance(target, int) or not self._get_jump_target(instrs[idx]) < target < instrs[idx].offset:
            return None
        block = self._return_block_at(target)
        return None if block is None else (target, block)

    def _late_exit_block(self, idx: int) -> Optional[Tuple[int, List[int]]]:
        """
        3.14: the loop-exit `return` placed inside the range of a `while cond:` loop whose
        only way back to the condition is the jump that ends an exception handler.

        The guard jumps forward to a `return` that precedes the handlers, so it lands before
        the closing jump instead of beyond it. Returns (offset of the block, offsets of its
        instructions), or None.
        """
        instrs = self.instructions
        jb = instrs[idx]
        if not self._is_handler_exit_back_jump(idx):
            return None
        head = self._get_jump_target(jb)
        by_offset = {ins.offset: n for n, ins in enumerate(instrs)}
        for ins in instrs:
            if head <= ins.offset < jb.offset and ins.opname.startswith("POP_JUMP") and "_IF_" in ins.opname:
                t = self._get_jump_target(ins)
                block = self._return_block_at(t) if isinstance(t, int) and head < t < jb.offset else None
                if block is None and isinstance(t, int) and head < t < jb.offset:
                    # The code after the loop, ending in a `return`, laid
                    # out before the handlers (#449).
                    pei = next((x.offset for x in instrs
                                if t < x.offset < jb.offset
                                and x.opname == "PUSH_EXC_INFO"), None)
                    if pei is not None:
                        cand = [x for x in instrs if t <= x.offset < pei]
                        if cand and cand[-1].opname.startswith("RETURN_") and not any(
                                "JUMP" in x.opname or x.opname in (
                                    "RERAISE", "RAISE_VARARGS", "POP_EXCEPT")
                                for x in cand):
                            block = [x.offset for x in cand]
                # (a jump of the condition itself, such as a conditional expression's, leads elsewhere:
                # the exit is the jump whose `return` block comes right before the handlers)
                after = by_offset[block[-1]] + 1 if block else len(instrs)
                if block is not None and after < len(instrs) and instrs[after].opname == "PUSH_EXC_INFO":
                    entries = self._exception_entries() or []
                    # A branch into the protected body itself (a
                    # conditional `break` before the try, whose
                    # fall-through is the try entry) is not the
                    # loop exit: relocating that block suppresses
                    # the try and orphans its clauses (#451).  On
                    # 3.10 there is no exception table, but the
                    # block then holds the try's SETUP_FINALLY.
                    if any(not e.lasti and e.start in block
                           and not any(o.target == e.target and o.start < t
                                       for o in entries)
                           for e in entries) or any(
                           not e.lasti and e.target == instrs[after].offset
                           and any(e.start <= o <= e.end for o in block)
                           for e in entries) or any(
                            instrs[by_offset[o]].opname.startswith("SETUP_")
                            for o in block if o in by_offset):
                        continue
                    body_leaves = any(
                        ins.offset < x.offset < jb.offset
                        and (x.opname.startswith("RETURN_")
                             or ("JUMP" in x.opname
                                 and isinstance(self._get_jump_target(x), int)
                                 and self._get_jump_target(x) > jb.offset))
                        and any(not e.lasti and e.start > ins.offset and (e.start <= x.offset <= e.end + 4
                                or self._finally_copy_return(x, e)) for e in entries)
                        for x in instrs)
                    if not entries or body_leaves:
                        return t, block
        return None

    def _loop_handler_after_earlier_try(self, guard_offset, target, after_block, entries):
        """Index of the loop's own clause handler past an earlier try's handler, or None."""
        instrs = self.instructions
        candidates = []
        for n in range(after_block, len(instrs) - 1):
            # A clause handler, however long its exception-type prefix:
            # a tuple of three types puts the match past any short
            # window, and skipping it misplaces the exit return (#451).
            if instrs[n].opname != "PUSH_EXC_INFO" \
                    or not self._starts_except_handler(n):
                continue
            starts = [e.start for e in entries
                      if e.target == instrs[n].offset and not e.lasti]
            if starts and guard_offset < min(starts) < target:
                candidates.append((min(starts), n))
        handler_idx = (max(n for start, n in candidates
                           if start == min(s for s, _ in candidates))
                       if candidates else None)
        while handler_idx is not None:
            # A try nested in the loop try's body shares its start:
            # its handler comes first, and the loop's own handler
            # follows its clean-up. Advance along that chain, but
            # stop at the loop's own handler: its clauses jump
            # back to the loop head, unlike an inner try's, and
            # past it lie enclosing or clause-embedded handlers.
            reraise = self._handlers_end_index(handler_idx)
            # The clauses end at the clean-up handler the table
            # names for this handler; a try embedded in a clause
            # re-raises sooner than that.
            cleanup = next((e.target for e in entries
                            if e.start == instrs[handler_idx].offset
                            and e.lasti), None)
            if any("JUMP" in ins.opname
                   and isinstance(self._get_jump_target(ins), int)
                   and self._get_jump_target(ins) <= guard_offset
                   for ins in instrs[handler_idx:]
                   if cleanup is None or ins.offset < cleanup):
                break
            nxt = next((n for n in range(reraise, min(reraise + 25, len(instrs) - 1))
                        if instrs[n].opname == "PUSH_EXC_INFO"
                        and self._starts_except_handler(n)
                        # An enclosing try's handler protects code
                        # from before the guard; never chain to it,
                        # even when no clause jumps back (a
                        # fallthrough clause on 3.12/3.13).
                        and not any(e.target == instrs[n].offset
                                    and e.start < guard_offset
                                    for e in entries)), None) \
                if reraise is not None else None
            if nxt is None or nxt == handler_idx:
                break
            handler_idx = nxt
        return handler_idx

    def _exit_block_before_handlers(self, guard_offset: int) -> Optional[Tuple[int, List[int], int]]:
        """
        3.14: the loop-exit `return` that sits between a loop's `try` body and its handlers.

        When the loop body ends in a `try`, the code after the loop is laid out ahead of the
        `except` handlers, and the handlers jump back to the loop head themselves. Returns
        (offset of the block, offsets of its instructions, offset where the handlers end), or None.
        """
        instrs = self.instructions
        by_offset = {ins.offset: n for n, ins in enumerate(instrs)}
        target = self._get_jump_target(instrs[by_offset[guard_offset]])
        block = self._return_block_at(target) if isinstance(target, int) else None
        if block is None:
            return None
        after_block = by_offset[block[-1]] + 1
        entries = self._exception_entries() or []
        # A post-loop try whose body starts inside the candidate block
        # is not the loop exit: relocating the block attaches its
        # clauses to the loop's try (#451). An enclosing try, whose
        # entry starts before the block, remains allowed.
        if (after_block + 1 >= len(instrs) or instrs[after_block].opname != "PUSH_EXC_INFO"
                or instrs[after_block + 1].opname == "WITH_EXCEPT_START"   # (a `with` exit handler, not an `except`)
                or any(not e.lasti and e.start in block
                       and not any(o.target == e.target and o.start < target
                                   for o in entries)
                       for e in entries)):
            return None
        handler_idx = after_block
        if entries and not any(e.target == instrs[after_block].offset
                               and e.start > guard_offset for e in entries):
            # The handler after the exit return belongs to an earlier
            # try laid out cold past the loop, not to the loop's own
            # try: its protected range starts before the guard. Resolve
            # the loop's own handler further on instead (#451).
            # A real clause handler (a finally re-raise handler has no
            # CHECK_EXC_MATCH, and its protected range can start past
            # the guard), protecting code between the guard and the
            # exit return; the outermost such handler is the loop's
            # own, past any try nested in its body.
            # The earliest protected range decides ownership: an
            # enclosing handler also protects ranges inside the loop,
            # but its first range starts before the guard, and a
            # clause-embedded handler's starts later than the loop
            # try's. Among handlers sharing that earliest start (a
            # try nested in the loop try's body), the later handler
            # is the outer one.
            handler_idx = self._loop_handler_after_earlier_try(
                guard_offset, target, after_block, entries)
            if handler_idx is None:
                return None
        elif not self._handlers_all_leave(instrs[handler_idx].offset):
            return None
        reraise = self._handlers_end_index(handler_idx)
        if reraise is None:
            return None
        end = instrs[reraise].offset
        cleanup = None
        if handler_idx != after_block:
            # A try embedded in a clause re-raises before the clauses
            # end; the clean-up handler the table names for this
            # handler is where they actually end.
            cleanup = next((e.target for e in entries
                            if e.start == instrs[handler_idx].offset
                            and e.lasti), None)
            if cleanup is not None and cleanup > end and any(
                    ins.opname == "PUSH_EXC_INFO"
                    for ins in instrs[handler_idx + 1:reraise]):
                end = cleanup
        if handler_idx != after_block and not self._handlers_all_leave(
                instrs[handler_idx].offset):
            # A clause falls through past the re-raise to the copied
            # loop condition (3.12/3.13), whose exit jump trampolines
            # back to the return: the handlers end at that jump, or
            # the rejoin reads as a `break` (#451).
            # Past the clauses themselves: a clause `break` also
            # jumps back to the exit block, from inside them.
            past = max(reraise, by_offset.get(cleanup, 0))
            trampoline = next(
                (ins.offset for n, ins in enumerate(instrs[past:], past)
                 if ins.offset > end
                 and ins.opname.startswith("JUMP_BACKWARD")
                 and self._get_jump_target(ins) == target
                 # The copied condition's exit jump lands on the
                 # trampoline; other jumps back to the return (an
                 # enclosing clause's copy) do not.
                 and any(instrs[k].opname.startswith("POP_JUMP")
                         and self._get_jump_target(instrs[k]) == ins.offset
                         for k in (n - 1, n - 2) if k >= 0)), None)
            # No fallthrough trampoline and the clauses do not all
            # leave: this return is not the loop-exit block laid out
            # before the handlers, so leave it to the ordinary paths
            # rather than relocating it.
            end = trampoline if trampoline is not None else None
        return (target, block, end) if end is not None else None

    def _close_with_block(self, block_type: str, block_end: int) -> None:
        """Finish a closed `with` block: write the code only its exit handler reaches, and drop its recorded header."""
        if block_type not in ("with", "with_body"):
            return
        if self.prescan.after_with.get(block_end):
            self._emit_after_with(self.prescan.after_with[block_end].pop(0))
        if (block_type == "with" and self.emit.except_header_indents
                and self.emit.except_header_indents[-1] == self.indent_level):
            # the header the with statement recorded (see _op_before_with) must not outlive it:
            # it would stand for the enclosing except clause's
            self.emit.except_header_indents.pop()
            if self.emit.with_header_slots and self.emit.with_header_slots[-1] >= len(self.emit.except_header_indents):
                self.emit.with_header_slots.pop()

    def _emit_after_with(self, region: List[int]) -> None:
        """Emit the code only a `with`'s exit handler reaches, right after the statement."""
        offsets = set(region)
        for line in self._render_finally_body([i for i in self.instructions if i.offset in offsets]):
            self._append_reconstructed(line)

    def _emit_relocated_exit(self, offset: int) -> None:
        """Emit the loop-exit `return` that the compiler placed inside the loop's range, now that the loop has ended at *offset*."""
        relocated = self.prescan.relocated_exits.get(offset)
        if relocated is None:
            return
        offsets = set(relocated)
        saved_indent = self.indent_level
        self.indent_level = self.emit.relocated_indent.get(offset, saved_indent)
        for line in self._render_finally_body([i for i in self.instructions if i.offset in offsets]):
            self._append_reconstructed(line)
        self.indent_level = saved_indent

    def _exit_block_of_trampoline(self, idx: int) -> Optional[Tuple[int, List[int]]]:
        """The exit block when the backward jump at *idx* is the trampoline that `_exit_block_after` finds, else None."""
        return self._exit_block_after(idx - 1) if idx > 0 else None

    def _last_jump_of_condition(self, jump_offset: int, loop_end: int) -> int:
        """
        The last conditional jump of the condition that starts with the jump at *jump_offset*.

        A chained condition is a run of expressions and conditional jumps; the jumps that
        leave the loop all lie ahead of the body, and the last of them is the one that
        falls through into it.
        """
        instrs = self.instructions
        by_offset = {ins.offset: n for n, ins in enumerate(instrs)}
        last = jump_offset
        first_target = self._get_jump_target(instrs[by_offset[jump_offset]])
        k = by_offset[jump_offset] + 1
        while k < len(instrs):
            ins = instrs[k]
            if ins.opname.startswith("POP_JUMP") and "_IF_" in ins.opname:
                target = self._get_jump_target(ins)
                # (the exit may be a jump straight back to an enclosing loop's head: every clause then shares it)
                if not (isinstance(target, int) and (target > loop_end or target == first_target)):
                    break
                last = ins.offset
            elif ins.opname not in _COMPOUND_EXPR_OPS and ins.opname not in _COMPOUND_SKIP:
                break
            k += 1
        return last

    def _with_exit_handler_end(self, push_idx: int) -> Optional[int]:
        """
        The offset just past a `with` statement's exit handler, or None if the
        PUSH_EXC_INFO at *push_idx* does not open one.

        The handler is `PUSH_EXC_INFO; WITH_EXCEPT_START; POP_JUMP_IF_TRUE keep;
        RERAISE; [COPY; POP_EXCEPT; RERAISE]; keep: POP_TOP; POP_EXCEPT; POP_TOP; POP_TOP`,
        and ends with the `keep` tail that swallows the exception.
        """
        instrs = self.instructions
        at = push_idx + 1
        if at >= len(instrs) or instrs[at].opname != "WITH_EXCEPT_START":
            return None
        jump = next((ins for ins in instrs[at + 1:at + 4]
                     if ins.opname.startswith("POP_JUMP") and "IF_TRUE" in ins.opname), None)
        if jump is None:
            return None
        keep = self._get_jump_target(jump)
        tail = [n for n, ins in enumerate(instrs) if ins.offset == keep]
        if not tail:
            return None
        first = tail[0]
        shape = ["POP_TOP", "POP_EXCEPT", "POP_TOP", "POP_TOP"]
        if [ins.opname for ins in instrs[first:first + 4]] != shape:
            return None
        last = instrs[first + 3]
        return last.offset + 2

    def _mark_implicit_returns_after_loop(self, jb: BytecodeInstruction, guard_offset: int, dup_jumps: set) -> None:
        """
        3.10/3.11: record the copies of the implicit `return None` that end a `while cond:` loop.

        When the loop is the last thing in the code, every way out of the loop condition
        (the guard, the jumps of the condition copied below the body, and falling through
        the closing jump) ends in its own `LOAD_CONST None; RETURN_VALUE`. They are the
        loop's normal end, not a `break` or a `return`.
        """
        instrs = self.instructions
        by_offset = {ins.offset: n for n, ins in enumerate(instrs)}

        def return_at(offset):
            n = by_offset.get(offset)
            if n is None or n + 1 >= len(instrs):
                return None
            load, ret = instrs[n], instrs[n + 1]
            if load.opname == "LOAD_CONST" and load.argval is None and ret.opname == "RETURN_VALUE":
                return ret.offset
            return None

        # The jumps of the condition ahead of the body: walk back from the guard over
        # the expressions and conditional jumps that make it up.
        condition = {guard_offset}
        k = by_offset[guard_offset] - 1
        while k >= 0:
            op = instrs[k].opname
            if op.startswith("POP_JUMP") and "_IF_" in op:
                condition.add(instrs[k].offset)
            elif op not in _COMPOUND_EXPR_OPS and op not in _COMPOUND_SKIP:
                break
            k -= 1

        fall_through = return_at(jb.offset + 2)
        if fall_through is not None:
            self.prescan.dup_guard_exits.add(fall_through)
            # The run of implicit returns goes on past the loop's own exits: the other ways out of
            # the code the loop ends (the false branch of an `if` that holds the loop) have one each.
            k = by_offset[jb.offset + 2]
            while k + 1 < len(instrs) and return_at(instrs[k].offset) is not None:
                self.prescan.dup_guard_exits.add(instrs[k + 1].offset)
                k += 2
        for offset in condition | dup_jumps:
            target = self._get_jump_target(instrs[by_offset[offset]])
            ret = return_at(target) if isinstance(target, int) and target > jb.offset else None
            if ret is not None:
                self.prescan.dup_guard_exits.add(ret)

    def _has_body_store_between(self, start: int, end: int) -> bool:
        """
        Return True if a plain assignment (a STORE_* that is not the store half of a
        walrus, which duplicates its value first) lies in the offset range [start, end).
        """
        prev = None
        for ins in self.instructions:
            if ins.offset < start:
                continue
            if ins.offset >= end:
                break
            if (ins.opname.startswith("STORE_")
                    and not (prev is not None and prev.opname in ("DUP_TOP", "COPY"))):
                return True
            prev = ins
        return False

    def _is_sole_loop_back_edge(self, idx: int) -> bool:
        """
        Return True if the handler-exit backward jump at *idx* is the only edge back
        to a `while True:` head (3.14: `while True: try: return f() except E: ...`
        has no other path back to the head than the handler's jump).

        The head must be a NOP preceding the try the handler belongs to, and no
        other backward instruction may target it.
        """
        instrs = self.instructions
        jb = instrs[idx]
        target = self._get_jump_target(jb)
        head = next((i for i in instrs if i.offset == target), None)
        if head is None:
            return False
        if any(k != idx and self._is_backward_instruction(i) and self._get_jump_target(i) == target
               and not self._is_handler_exit_back_jump(k)
               for k, i in enumerate(instrs)):
            return False
        if head.opname != "NOP" and self._late_exit_block(idx) is None:
            # A `while cond:` whose body returns or breaks on every path
            # but the handler's `continue`: the head is the condition,
            # its guard jumps past this jump (or to the exit return
            # before the handlers), and the try sits between them (#449).
            guards = [ins for ins in instrs
                      if target <= ins.offset < jb.offset
                      and ins.opname.startswith("POP_JUMP") and "_IF_" in ins.opname]
            if not guards:
                return False
            guard = guards[0]
            return (isinstance(self._get_jump_target(guard), int)
                    and self._get_jump_target(guard) > jb.offset
                    and not any(target <= x.offset < guard.offset
                                and x.opname in ("PUSH_EXC_INFO", "SETUP_FINALLY")
                                for x in instrs)
                    and any(guard.offset < x.offset < jb.offset
                            and x.opname in ("PUSH_EXC_INFO", "SETUP_FINALLY")
                            and (not self._exception_entries()
                                 or any(e.target == x.offset and e.start > guard.offset
                                        for e in self._exception_entries() or []))
                            for x in instrs)
                    # The body leaves on every path but the handler's:
                    # a `return` or a jump out of it sits in the try.
                    and any(guard.offset < x.offset < jb.offset
                            and (x.opname.startswith("RETURN_")
                                 or ("JUMP" in x.opname
                                     and isinstance(self._get_jump_target(x), int)
                                     and self._get_jump_target(x) > jb.offset))
                            and (not self._exception_entries()
                                 or any(not e.lasti and (e.start <= x.offset <= e.end + 4
                                        or self._finally_copy_return(x, e))
                                        for e in self._exception_entries() or []))
                            for x in instrs))
        entries = self._exception_entries() or []
        handler = max((i.offset for i in instrs
                       if i.opname == "PUSH_EXC_INFO" and target <= i.offset < jb.offset), default=-1)
        starts = [e.start for e in entries if e.target == handler]
        return bool(starts) and min(starts) > target

    def _is_handler_exit_back_jump(self, idx: int) -> bool:
        """
        Return True if the backward jump at self.instructions[idx] leaves an
        exception handler (POP_EXCEPT shortly before it, inside a handler zone).
        """
        instrs = self.instructions
        jb = instrs[idx]
        target = self._get_jump_target(jb)
        has_push = any(i.opname == "PUSH_EXC_INFO" for i in instrs)  # absent before 3.11
        if has_push and not any(
                target <= i.offset < jb.offset and i.opname == "PUSH_EXC_INFO" for i in instrs):
            return False
        start = self._before_exit_calls(idx)   # (`except E: continue` in a `with` runs the exit call first)
        for back in range(1, 7):
            if start - back < 0:
                break
            name = instrs[start - back].opname
            if name == "POP_EXCEPT":
                return True
            if name in ("CALL", "BINARY_OP", "COMPARE_OP", "RERAISE", "RETURN_VALUE",
                        "RETURN_CONST", "RAISE_VARARGS"):
                # Code that cannot fall through into this jump: whatever POP_EXCEPT
                # lies further back belongs to a cleanup block, not to this edge.
                break
        return self._pop_except_before_finally_copy(idx)

    def _pop_except_before_finally_copy(self, idx: int) -> bool:
        """
        Whether the jump at *idx* leaves a clause through its `finally`
        copy: `POP_EXCEPT`, the inlined finally body, then the jump
        (`except E: continue` with a `finally`, #449). The copy can
        span several source lines (#451); the scan back stops at any
        instruction that cannot fall through into the jump. A
        `POP_BLOCK` sits between `POP_EXCEPT` and the copy on 3.9.
        """
        instrs = self.instructions
        if idx == 0 or instrs[idx].opname.startswith("POP_JUMP"):
            return False
        for k in range(idx - 1, max(idx - 41, -1), -1):
            name = instrs[k].opname
            if name == "POP_EXCEPT":
                # A `with` exit handler's clean-up also ends in
                # POP_EXCEPT; it is not a clause leaving through a
                # finally copy.
                if any(x.opname == "WITH_EXCEPT_START"
                       for x in instrs[max(k - 8, 0):k]):
                    return False
                return k < idx - 1
            if "JUMP" in name or name in (
                    "RETURN_VALUE", "RETURN_CONST", "RERAISE",
                    "PUSH_EXC_INFO", "CHECK_EXC_MATCH", "SETUP_FINALLY",
                    "SETUP_EXCEPT", "SETUP_WITH", "WITH_EXCEPT_START",
                    "FOR_ITER"):
                return False
        return False

    def _find_inner_back_jumps(self) -> dict:
        """
        Classify backward jumps that are not the closing back-edge of their loop.

        A loop can have several backward jumps: one per `continue`, and one per
        if/else branch that ends the loop body (the compiler threads each of them
        straight to the loop head). Only the last one closes the loop. A backward
        jump J is *inner* when a later backward jump F closes a loop that contains
        J and J targets the same head as F, or (3.12/3.13 `while cond:`, where
        `continue` re-enters at the top condition but F re-enters after it) a
        point before F's target.

        Exception-handler exits are ignored: they are handled separately.

        Returns:
            dict mapping the offset of each inner jump to the offset of the
            back-edge F that closes its loop.
        """
        cands = [
            (i, ins) for i, ins in enumerate(self.instructions)
            if (self._is_backward_instruction(ins) or self._is_conditional_back_jump(ins))
            and not self._is_handler_exit_back_jump(i)
        ]
        inner = {}
        for _, j in cands:
            jt = self._get_jump_target(j)
            best = None
            for _, f in cands:
                if f.offset <= j.offset:
                    continue
                ft = self._get_jump_target(f)
                if ft > j.offset or jt > ft:
                    continue
                if jt < ft and not self._range_is_trivial(jt, ft) \
                        and not self._is_loop_top_condition(jt, ft, f.offset):
                    continue  # J re-enters an enclosing loop's head, not F's loop
                if best is None or f.offset < best.offset:
                    best = f
            if best is not None:
                inner[j.offset] = best.offset
        return inner

    def _is_inverted_guard(self, cond, target: int, body_start: int) -> bool:
        """
        Whether the conditional jump `cond` is a `while` guard written the other way round:
        it jumps *into* the body when the condition holds and falls through into a jump
        back to an enclosing loop's head (3.12/3.13 inner `while` as the last statement of
        an outer loop body, where the exit is a backward jump no conditional can make).
        """
        if target != body_start or cond.offset >= body_start:
            return False
        return (cond.opname.startswith("POP_JUMP") and "IF_TRUE" in cond.opname
                and self._falls_to_outer_back_jump(cond, body_start))

    def _falls_to_outer_back_jump(self, cond, body_start: int) -> bool:
        """
        True if the conditional jump `cond` falls through (past trivial ops) into a
        backward jump to a point before `body_start`: the loop's exit is a jump back
        to an enclosing loop's head (3.14 inner `while` as the last statement of an
        outer loop body).
        """
        instrs = self.instructions
        k = instrs.index(cond) + 1
        while k < len(instrs) and instrs[k].opname in _WHILE_TRIVIAL_OPS:
            k += 1
        if k >= len(instrs) or not self._is_backward_instruction(instrs[k]):
            return False
        return self._get_jump_target(instrs[k]) < body_start

    def _is_early_continue(self, body_start: int, cand_idx: int, handler_idx: int) -> bool:
        """Whether the back-jump at *cand_idx* is an early `continue`, not the closing back-edge.

        It is early when the body goes on past it: the handler's `try` starts
        after it, or a conditional in the body jumps over it to the code that
        follows it (the `if c: continue` shape). A closing back-edge follows
        the whole body, the handler's `try` included.
        """
        instrs = self.instructions
        cand = instrs[cand_idx]
        if self._protected_offset(instrs[handler_idx].offset) > cand.offset:
            return True
        if cand_idx + 1 >= len(instrs):
            return False
        following = instrs[cand_idx + 1].offset
        guard = self.prescan.while_header_targets.get(body_start, -1)
        for ins in instrs:
            if not body_start <= ins.offset < cand.offset:
                continue
            if ins.offset <= guard:
                continue  # a clause of the loop's own head condition, jumping out
            if ("JUMP_IF_FALSE" in ins.opname or "JUMP_IF_TRUE" in ins.opname
                    or ins.opname.startswith("POP_JUMP") and "_IF_" in ins.opname) \
                    and self._get_jump_target(ins) == following:
                return True
        return False

    def _loop_end_after(self, body_start: int) -> int:
        """Offset just past the closing back-edge of the loop headed at `body_start`."""
        cached = self.prescan.loop_ends.get(body_start)
        if cached is not None:
            return cached
        canonicals = self.prescan.while_true_loop_nops
        if body_start not in canonicals and self._canonical_loop_nop(body_start) in canonicals:
            return self._loop_end_after(self._canonical_loop_nop(body_start))
        instrs = self.instructions
        last = None
        handler_last = None
        # A `while True:` opening with a `try` is recorded under both NOP heads:
        # the body's closing back-edge targets the `try` NOP and a handler
        # `continue` the loop NOP before it (#444). They are one loop, so its
        # end is read from the edges to either head.
        heads = {body_start} | {head for head in self.prescan.while_header_targets
                                if head != body_start and self._equivalent_while_heads(
                                    min(head, body_start), max(head, body_start))}
        for k, ins in enumerate(instrs):
            if ((self._is_backward_instruction(ins) or self._is_conditional_back_jump(ins))
                    and ins.offset not in self.prescan.inner_back_jumps
                    # A canonical head pairs only with the closing edge whose
                    # target it precedes, not with a nested loop's edge to
                    # the shared body start (#449).
                    and (self._canonical_loop_nop(self._get_jump_target(ins)) == body_start
                         if body_start in canonicals and not self._is_handler_exit_back_jump(k)
                         else self._get_jump_target(ins) in heads)):
                # A handler that continues the loop jumps back to its head from the
                # cold handler table, past the loop's own closing back-edge (3.14
                # `while` re-enters at the condition, as `continue` does): that jump
                # is not the closing back-edge unless it is the only one (#382).
                if self._is_handler_exit_back_jump(k):
                    # A preceding try's clause rejoining at this head is
                    # not an edge of the loop at all (#451).
                    if not self._handler_jump_rejoins_before_loop(
                            ins.offset, self._get_jump_target(ins)):
                        handler_last = k
                else:
                    last = k
        if last is not None and handler_last is not None and last < handler_last \
                and self._is_early_continue(body_start, last, handler_last):
            # The only non-handler edge is an early `continue` and the body
            # never falls through to a closing back-edge (it ends in the
            # try/except): the handler edge is the loop's end, and ending
            # the loop at the `continue` truncates the body after it.
            last = handler_last
        if last is None:
            last = handler_last
        if last is None:
            end = instrs[-1].offset + 2
        else:
            end = instrs[last + 1].offset if last + 1 < len(instrs) else instrs[last].offset + 2
        self.prescan.loop_ends[body_start] = end
        return end

    def _jump_chain_end(self, offset: int) -> int:
        """Where control ends up from `offset`, following unconditional jumps."""
        by_offset = {ins.offset: ins for ins in self.instructions}
        seen = set()
        while offset in by_offset and offset not in seen:
            seen.add(offset)
            ins = by_offset[offset]
            if ins.opname not in ("JUMP_FORWARD", "JUMP_ABSOLUTE", "JUMP_BACKWARD"):
                break
            offset = self._get_jump_target(ins)
        return offset

    def _while_block_end(self, body_start: int, exit_target: int) -> int:
        """
        Offset where the `while` block headed at `body_start` ends.

        That is the guard's exit target, except when the compiler threaded the exit past
        the rest of an enclosing `if`/`elif`/`else`: in `if a: while c: ... else: x` the
        guard jumps to the end of the whole `if`, beyond the `else:` code. The loop then
        ends at its closing back-edge when the jump that follows it (the end of the `if`
        branch) leads to the same place as the guard.
        """
        end = self._loop_end_after(body_start)
        if end >= exit_target:
            return exit_target
        after = next((ins for ins in self.instructions if ins.offset == end), None)
        if (after is not None
                and after.opname in ("JUMP_FORWARD", "JUMP_ABSOLUTE", "JUMP_BACKWARD")
                and self._jump_chain_end(after.offset) == self._jump_chain_end(exit_target)):
            return end
        return exit_target

    def _is_loop_head(self, offset: int) -> bool:
        """True if `offset` is a loop head: a FOR_ITER/iterator head, or a target reached by a non-handler back-jump."""
        head = next((i for i in self.instructions if i.offset == offset), None)
        if head is None:
            return False
        if head.opname in _TRY_LOOP_HEADS:
            return True
        for k, ins in enumerate(self.instructions):
            if (self._is_backward_instruction(ins) and self._get_jump_target(ins) == offset
                    and not self._is_handler_exit_back_jump(k)):
                return True
        return False

    @classmethod
    def _handler_cleanup_end(cls, handler: int, entries, seen: Optional[set] = None) -> int:
        """Where the handler at ``handler`` ends, cleanup and the handlers it leads on to included.

        A `with` inside the clause puts its own PUSH_EXC_INFO in the way of "the next one", so the
        extent is taken from the table instead: the handler's cleanup entry, and the entries that
        start at the cleanup, run to the end. A handler entered from inside (the except clause of a
        try around this one) extends it the same way.
        """
        seen = {handler} if seen is None else seen
        cleanup = next((e.target for e in entries if e.start == handler and e.lasti), None)
        if cleanup is None:
            return handler
        end = max((e.end for e in entries if e.target == cleanup), default=handler)
        end = max([end] + [e.end for e in entries if e.start == cleanup])
        for e in entries:
            if handler <= e.start < end and e.target not in seen and any(
                    x.start == e.target and x.lasti for x in entries):
                seen.add(e.target)
                end = max(end, cls._handler_cleanup_end(e.target, entries, seen))
        return end

    def _has_exceptional_finally_copy(self, merge_off: int) -> bool:
        """
        True if the code at `merge_off` is a real `finally` body.

        The compiler emits a `finally` body twice: inline on the normal path, and
        again in a handler that re-raises (`PUSH_EXC_INFO; <body>; RERAISE`). Code
        that merely follows a `try`/`except` has no such second copy.
        """
        instrs = self.instructions
        entries = self._exception_entries()

        owned_by = None
        if entries is not None:
            # The `finally` handler protects the `try` body and its `except` handlers,
            # so its table entries overlap them. Identical code elsewhere in the loop
            # (another try's cleanup) does not. A body may be covered by several
            # ranges that share one handler (a `continue` splits it).
            body_ends = [e for e in entries if e.end == merge_off]
            regions = [(e.start, e.end) for e in body_ends]
            pei_offsets = sorted(i.offset for i in instrs if i.opname == "PUSH_EXC_INFO")
            for h in {e.target for e in body_ends}:
                nxt = next((o for o in pei_offsets if o > h), instrs[-1].offset + 2)
                regions.append((h, nxt))
                regions.append((h, self._handler_cleanup_end(h, entries)))
            owned_by = {
                e.target for e in entries
                if any(e.start < r_end and e.end > r_start for r_start, r_end in regions)
            }

        for k, ins in enumerate(instrs):
            if ins.opname != "PUSH_EXC_INFO" or (owned_by is not None and ins.offset not in owned_by):
                continue
            copy = []
            for nxt in instrs[k + 1:]:
                if nxt.opname in ("RERAISE", "CHECK_EXC_MATCH", "WITH_EXCEPT_START"):
                    break
                copy.append(nxt)
            else:
                continue
            if not copy or instrs[k + 1 + len(copy)].opname != "RERAISE":
                continue
            # The inline copy has the same instructions as the handler copy. They are
            # compared in normalized form because the optimizer may have specialized
            # one copy and not the other (3.13+ borrowed and fused loads).
            merge_idx = next((n for n, i in enumerate(instrs) if i.offset >= merge_off), None)
            if merge_idx is not None and _match_finally_copy(instrs, merge_idx, _copy_signature(copy)) is not None:
                return True
        return False

    def _range_is_trivial(self, start: int, end: int) -> bool:
        """True if [start, end) holds only no-op style instructions."""
        return all(i.opname in _WHILE_TRIVIAL_OPS for i in self.instructions if start <= i.offset < end)

    def _is_loop_top_condition(self, start: int, end: int, loop_end: int) -> bool:
        """
        True if the instructions in [start, end) are nothing but a loop's top
        condition: no statements, ending in a conditional jump that leaves the loop
        (target beyond the closing back-edge at `loop_end`).

        3.12/3.13 write the condition of a `while` that ends a `for` body the other way
        round: its jumps enter the body (at `end`) and the fall-through is a jump back to
        the enclosing loop's head.
        """
        seq = [i for i in self.instructions if start <= i.offset < end and i.opname not in _WHILE_TRIVIAL_OPS]
        if not seq:
            return False
        enters_body = False
        if self._is_backward_instruction(seq[-1]) and self._get_jump_target(seq[-1]) < start:
            seq = seq[:-1]
            enters_body = True
            if not seq:
                return False
        last = seq[-1]
        # (3.11 spells the conditional jumps POP_JUMP_FORWARD_IF_* / POP_JUMP_BACKWARD_IF_*)
        if not (last.opname.startswith("POP_JUMP") and "_IF_" in last.opname):
            return False

        def leaves(target):
            if not isinstance(target, int):
                return False
            return target == end if enters_body else target > loop_end

        if not leaves(self._get_jump_target(last)):
            return False
        for k, ins in enumerate(seq):
            name = ins.opname
            if name.startswith("POP_JUMP") and "_IF_" in name:
                tt = self._get_jump_target(ins)
                if not (leaves(tt) or (enters_body and isinstance(tt, int) and tt > loop_end)):
                    return False
            elif name.startswith("STORE_"):
                if not (k > 0 and seq[k - 1].opname in ("COPY", "DUP_TOP")):
                    return False
            elif name in _STATEMENT_BOUNDARY_OPS or name.startswith(("JUMP", "DELETE_")):
                return False
        return True

    def _same_code_at(self, first: int, second: int) -> bool:
        """
        Whether the code at the two offsets is the same up to where it ends (a return, raise or jump):
        the compiler copies a short exit, such as `return None`, for each jump that leaves a loop.
        """
        if first == second:
            return True
        instrs = self.instructions
        a = next((n for n, ins in enumerate(instrs) if ins.offset == first), None)
        b = next((n for n, ins in enumerate(instrs) if ins.offset == second), None)
        if a is None or b is None:
            return False
        for step in range(16):
            if a + step >= len(instrs) or b + step >= len(instrs):
                return False
            x, y = instrs[a + step], instrs[b + step]
            if (x.opname, x.argval) != (y.opname, y.argval):
                return False
            if x.opname.startswith(("RETURN", "RAISE", "JUMP", "RERAISE")):
                return True
        return True

    def _loop_guard_exit(self, jb: BytecodeInstruction) -> Optional[int]:
        """
        Where the condition at the head of the loop that the backward jump *jb* belongs to leaves the loop,
        or None when there is no such condition. The condition sits right before the loop body (3.12/3.13
        re-enter after it) or at the head the jump goes back to (3.9-3.11).
        """
        head = self._get_jump_target(jb)
        exits = [g for g in self.instructions
                 if g.offset < jb.offset and g.opname.startswith("POP_JUMP_IF")
                 and isinstance(self._get_jump_target(g), int) and self._get_jump_target(g) > jb.offset]
        before = [g for g in exits if g.offset < head]
        after = [g for g in exits if g.offset >= head]
        if before and all(x.opname in _WHILE_TRIVIAL_OPS for x in self.instructions
                          if before[-1].offset < x.offset < head):
            return self._get_jump_target(before[-1])
        return self._get_jump_target(after[0]) if after else None

    def _jumps_back_past_nested_loop(self, jb: BytecodeInstruction) -> bool:
        """Whether a later backward jump closes a loop that starts after the target of *jb*, so *jb* itself leaves a nested loop."""
        jb_target = self._get_jump_target(jb)
        for fi, f in enumerate(self.instructions):
            if (f.offset > jb.offset and self._is_backward_instruction(f)
                    and not self._is_handler_exit_back_jump(fi)
                    and self._exit_block_of_trampoline(fi) is None):
                if jb_target < self._get_jump_target(f) <= jb.offset:
                    return True
        return False

    def _copy_exit_target(self, idx: int, k: int, guard_exit: int) -> int:
        """Where the condition copy's jump at *k* leaves, for the loop closed by the jump at *idx*: *guard_exit* when it takes the jump back to the exit block the guard also targets."""
        exit_to = self._get_jump_target(self.instructions[k])
        if self._exit_block_after(idx) is not None and exit_to == self.instructions[idx + 1].offset:
            return guard_exit
        return exit_to

    def _dup_guard_jump_offsets(self, jb: BytecodeInstruction) -> set:
        """
        Offsets of the jumps of a loop condition duplicated at the bottom of the loop
        body, or an empty set when there is none (3.9, and 3.14 and later, test it once).

        3.12/3.13: the copy sits directly before the closing back-edge `jb` and ends in a
        conditional jump that leaves the loop. 3.10/3.11: `jb` is itself the last jump of
        the copy, a conditional jump back to the body, and the copy's earlier jumps either
        leave the loop or go back to the body too. Everything before the copy's first
        instruction is a body statement; body-level `if` jumps stay out of the set.
        """
        if self._supports("condition_tested_once"):
            return set()  # 3.14 tests the condition once, at the loop head
        instrs = self.instructions
        idx = next((i for i, ins in enumerate(instrs) if ins is jb), -1)
        if idx < 0:
            return set()

        closing_test = self._is_conditional_back_jump(jb)

        def is_cond_jump(ins):
            if closing_test:
                return ins.opname.startswith("POP_JUMP") and "_IF_" in ins.opname
            return ins.opname.startswith("POP_JUMP_IF")

        def exits_loop(ins):
            t = self._get_jump_target(ins)
            return isinstance(t, int) and t > jb.offset

        body_start = self._get_jump_target(jb)

        def part_of_copy(ins):
            """A jump of the copied condition: it leaves the loop or (3.10/3.11) repeats the body."""
            if self._exit_pair_jump(instrs.index(ins)) is not None:
                return True  # (a clause that goes on, or leaves by a jump back to an enclosing loop)
            if not closing_test and self._skips_jump_to(instrs.index(ins), body_start):
                return True  # (the clause of an `or` that repeats the body)
            return exits_loop(ins) or (closing_test and self._get_jump_target(ins) == body_start)

        out = set()
        if closing_test:
            out.add(jb.offset)
            k = idx - 1
        else:
            k = idx - 1
            while k >= 0 and instrs[k].opname in _WHILE_TRIVIAL_OPS:
                k -= 1
            if k < 0 or not (is_cond_jump(instrs[k]) and exits_loop(instrs[k])):
                return set()
            guard_exit = self._loop_guard_exit(jb)
            if guard_exit is not None and not self._same_code_at(self._copy_exit_target(idx, k, guard_exit), guard_exit):
                return set()   # an `if c: continue` that repeats the loop's condition, not a copy of it
            # `jb` itself leaving a nested loop (back to an enclosing head) is that
            # loop's exit path, not a duplicated condition.
            if self._jumps_back_past_nested_loop(jb):
                return set()

        clause_exits: List[Tuple[int, set]] = []
        while k >= 0:
            ins = instrs[k]
            name = ins.opname
            if name in _WHILE_TRIVIAL_OPS:
                k -= 1
                continue
            if not closing_test and self._is_clause_exit_jump(k, body_start):
                # the exit half of a clause that leaves by jumping back to an enclosing loop's head;
                # it belongs to the copy only if the jump it pairs with does (not a body-level `continue`)
                pairs = {instrs[j].offset for j in range(max(k - 4, 0), k)
                         if self._exit_pair_jump(j) == k or self._skips_jump_to(j, body_start)}
                clause_exits.append((ins.offset, pairs))
                k -= 1
                continue
            if is_cond_jump(ins):
                if not part_of_copy(ins):
                    break  # a body-level `if`
                out.add(ins.offset)
            elif name.startswith("STORE_"):
                if not (k > 0 and instrs[k - 1].opname in ("COPY", "DUP_TOP")):
                    break  # a plain assignment ends the previous statement
            elif name in _STATEMENT_BOUNDARY_OPS or name.startswith(("JUMP", "DELETE_")):
                break
            k -= 1
        for offset, pairs in clause_exits:
            if pairs & out:
                self.prescan.loop_exit_jumps.add(offset)
        return out

    def _find_jump_backward_end(self) -> int:
        """
        Find the offset immediately after the final backward-jump instruction in the instruction list.

        Returns:
            int: The offset one past the last backward-jump instruction, or -1 if no backward jump is present.
        """
        last_offset = -1
        for ins in self.instructions:
            if self._is_backward_instruction(ins):
                last_offset = ins.offset
        if last_offset >= 0:
            return last_offset + 2
        return -1

    def _prescan_try_structure(self) -> None:
        """
        Pre-scan the function's bytecode and classify exception-handling and with-block structure for later reconstruction.

        Populates the following attributes used by the instruction dispatcher:
            _try_nop_offsets (set[int]):
                Offsets of NOP instructions that mark try-block entries.
            _finally_merge_offsets (set[int]):
                Offsets that act as finally-merge labels where deferred `finally:` bodies should be emitted.
            _suppress_push_exc_offsets (set[int]):
                Offsets of `PUSH_EXC_INFO` instructions that should be suppressed (re-raise wrappers or with-exit handlers).
            _exc_handler_jump_offsets (set[int]):
                Offsets of backward jumps that represent exception-handler exits rather than loop back-edges.
            _with_exit_suppress_offsets (set[int]):
                Offsets of instructions that implement the normal-path `with` exit sequence and should be suppressed.
            _push_exc_to_finally_merge (dict[int, int]):
                Mapping from a real `PUSH_EXC_INFO` offset to its corresponding finally-merge offset.
            _finally_body_suppress (set[int]):
                Offsets of inlined finally-body instructions to suppress from normal dispatch.
            _deferred_finally_lines (dict[int, list[str]]):
                Pre-rendered lines for deferred finally bodies keyed by merge offset.
            _deferred_except_lines (dict[int, list[str]]):
                Pre-rendered lines for deferred except-handler sections keyed by merge offset.
            _handler_section_suppress (set[int]):
                Offsets of instructions that belong to pre-rendered handler sections and should be suppressed.
            _wrapper_body_suppress (set[int]):
                Offsets of re-raise/with-exit wrapper instructions to suppress.
            _nop_to_push_exc (dict[int, int]):
                Maps try-entry NOP offsets to the `PUSH_EXC_INFO` offset that handles their try body.
            _pending_finally_merge (Optional[int]):
                Internal placeholder used while building deferred-finally mappings.

        The routine uses available exception-table data when present and falls back to heuristics on older hosts to identify these regions.
        """
        self.prescan.for_iter_targets = {
            self._get_jump_target(fi) for fi in self.instructions if fi.opname == "FOR_ITER"
        }
        handlers = self._classify_handlers()
        self.prescan.suppress_push_exc_offsets = set(handlers.suppressed_push_exc)
        self._classify_try_nops(set(handlers.try_covered_starts))
        # Which NOPs open a try decides which loop heads are equivalent,
        # so loop ends cached before that was known are stale (#449).
        self.prescan.loop_ends = {}
        self._find_finally_merge_labels()
        self._classify_handler_exit_jumps()
        real_push_exc, outer_handlers = self._map_handlers_to_merge_labels()
        self._suppress_reraise_wrappers()
        self._render_handler_sections(real_push_exc)
        self._render_finally_bodies()
        self._map_try_nops(real_push_exc)
        self._prescan_outer_finally()
        self.prescan.nop_to_push_exc.update(outer_handlers)
        self.prescan.try_nop_offsets.update(outer_handlers)    # (the outer try has no protected range, so only this finds its NOP)
        self._suppress_with_exit_epilogues()

    def _classify_handlers(self) -> HandlerClassification:
        """Read the exception table: the real `except` clauses, the re-raise wrappers and the PUSH_EXC_INFO that are not source clauses."""
        try:
            # The shared, cached read: a table that cannot be read is reported once there.
            return classify_handlers(self.instructions, self._exception_entries() or [])
        except (AttributeError, TypeError):
            return classify_handlers(self.instructions, [])

    def _classify_try_nops(self, _try_covered_starts: set):
        """Tell the NOP that opens a try apart from the other NOPs (a `with` body's `pass`, the epilogue)."""
        instrs = self.instructions
        n = len(instrs)
        # ── 2. Classify NOP instructions as try-entry vs. epilogue ──────
        # The `pass` of a `with` body is a NOP too: the exit call comes right after it, and in an
        # except clause the compiler leaves the NOP out of the with's protected range.
        _with_body_nops = {ins.offset for k, ins in enumerate(instrs[:-1])
                           if ins.opname == "NOP" and self._with_exit_call_at(k + 1) is not None}
        self.prescan.try_nop_offsets = set()
        for ins in instrs:
            if ins.opname != "NOP" or ins.offset == self._first_body_offset():
                continue
            # The instruction right after this NOP (offset + 2) should be the
            # start of a try-covered range.
            next_off = ins.offset + 2
            if _try_covered_starts:
                # An empty `finally` epilogue NOP is followed by the loop's
                # back-edge, which an enclosing range covers; it opens no
                # try (#451).
                nxt = next((x for x in instrs if x.offset == next_off), None)
                after = next((x for x in instrs if x.offset > next_off), None)
                epilogue = nxt is not None and (self._is_backward_instruction(nxt)
                        or (nxt.opname == "POP_BLOCK" and after is not None
                            and self._is_backward_instruction(after)))
                if next_off in _try_covered_starts and ins.offset not in _with_body_nops \
                        and not epilogue:
                    self.prescan.try_nop_offsets.add(ins.offset)
            else:
                # Fallback heuristic: NOP is a try-entry if the next instruction
                # is not LOAD_CONST None (the __exit__ epilogue).
                t_idx = next((i for i, ins2 in enumerate(instrs) if ins2.offset == next_off), None)
                if t_idx is not None:
                    next_ins = instrs[t_idx]
                    if not (next_ins.opname == "LOAD_CONST" and next_ins.argval is None):
                        if any(ins2.opname == "PUSH_EXC_INFO" and ins2.offset > ins.offset
                               for ins2 in instrs):
                            self.prescan.try_nop_offsets.add(ins.offset)

    def _handler_jump_rejoins_before_loop(self, jump_off: int, target: int) -> bool:
        """Whether handler jump *jump_off* to loop head *target* rejoins code after a preceding try.

        A try that ends where the loop begins leaves its clauses by a jump
        to the loop head (the loop NOP on 3.12+): that is the try's merge
        label, not an `except E: continue` of a try inside the loop, whose
        protected range starts after the head (#451).
        """
        entries = self._exception_entries() or []
        # The jump's owning handler, not the nearest PUSH_EXC_INFO: a nested
        # try inside the preceding clause puts its handler between the outer
        # handler and the clause's exit jump, but that nested handler's span
        # has ended by the jump. The innermost handler whose clause span
        # contains the jump owns it, so an enclosing try does not claim an
        # inner clause's `break`/`continue` either (#451).
        containing = []
        for idx, ins in enumerate(self.instructions):
            if ins.opname != "PUSH_EXC_INFO" or ins.offset > jump_off:
                continue
            end = self._handlers_end_index(idx)
            if end is not None:
                bound = self.instructions[end].offset
            else:
                # A first or only bare `except:` has no re-raise or
                # clean-up the scan above can bound it by; its clauses
                # end at the clean-up entry the table names for it.
                # Treating that span as unbounded lets a stale handler
                # before a loop claim the loop's closing jump (#451).
                bound = next((e.target for e in entries
                              if e.start == ins.offset and e.lasti), None)
            if bound is None or jump_off < bound:
                containing.append(ins.offset)
        # Each POP_EXCEPT before the jump exits one containing handler, so
        # a jump leaving nested clauses is owned by the outermost of them.
        jump_idx = next((n for n, ins in enumerate(self.instructions)
                         if ins.offset == jump_off), None)
        pops = 0
        if jump_idx is not None:
            # An `except E as e:` unbind (LOAD_CONST None; STORE_FAST e;
            # DELETE_FAST e) can sit between the POP_EXCEPTs.
            k = jump_idx - 1
            while k >= 0 and jump_idx - k <= 12:
                op = self.instructions[k].opname
                if op == "POP_EXCEPT":
                    pops += 1
                    k -= 1
                elif op in ("DELETE_FAST", "DELETE_NAME") and k >= 2 and \
                        self.instructions[k - 1].opname in ("STORE_FAST", "STORE_NAME") and \
                        self.instructions[k - 2].opname in (
                            "LOAD_CONST", "LOAD_COMMON_CONSTANT"):
                    k -= 3
                else:
                    break
        if not containing or pops > len(containing):
            return False
        owner = containing[-max(pops, 1)]
        ranges = [e for e in entries if e.target == owner and not e.lasti]
        return bool(ranges) and min(e.start for e in ranges) < target \
            and max(e.end for e in ranges) <= target

    def _find_finally_merge_labels(self):
        """Find the labels where the handlers of a try, and its inline `finally` body, are written in source order."""
        instrs = self.instructions
        n = len(instrs)
        # ── 3. Find finally-merge labels ─────────────────────────────────
        # A finally-merge label is an instruction offset O such that:
        #   - At least one JUMP_BACKWARD from inside an except-handler zone targets O
        #   - That JUMP_BACKWARD is immediately preceded by POP_EXCEPT (handler exit)
        #   - O is a is_jump_target instruction
        #   - O is NOT a PUSH_EXC_INFO offset
        #   - O is NOT a FOR_ITER instruction (loop head, not a merge point)
        # The code at O..next_try_nop is the inlined finally body.
        self.prescan.finally_merge_offsets = set()
        self.prescan.exit_only_finally = {}
        push_exc_offs = {ins.offset for ins in instrs if ins.opname == "PUSH_EXC_INFO"}
        # Build offset-to-index map for quick look-up
        off2idx = {ins.offset: i for i, ins in enumerate(instrs)}
        # Loop/iter opcodes that can never be finally-merge labels
        # Opcodes that appear in exception-handler cleanup just before the JB
        from collections import Counter
        jb_targets: Counter = Counter()
        jb_jumps: dict = {}
        for jb in instrs:
            if not self._is_backward_instruction(jb):
                continue
            target = self._get_jump_target(jb)
            # The JB must be inside an exception handler zone
            has_pei = any(
                target <= ins.offset < jb.offset and ins.opname == "PUSH_EXC_INFO"
                for ins in instrs
            )
            if not has_pei:
                continue
            # The JB must be preceded by POP_EXCEPT or handler cleanup within 6 steps
            jb_idx = off2idx.get(jb.offset, -1)
            if self._handler_exit_before(jb_idx) and not self._is_with_cleanup_jump(instrs, jb_idx):
                jb_targets[target] += 1
                jb_jumps.setdefault(target, []).append(jb.offset)

        for target_off, count in jb_targets.items():
            if count >= 1 and target_off not in push_exc_offs:
                t_idx = off2idx.get(target_off)
                t_ins = instrs[t_idx] if t_idx is not None else None
                if (t_ins and t_ins.is_jump_target and t_ins.opname not in _TRY_LOOP_HEADS
                        and (not self._is_while_head(target_off)
                             or any(self._handler_jump_rejoins_before_loop(j, target_off)
                                    for j in jb_jumps.get(target_off, [])))):   # (`except E: continue` in a `while`)
                    self.prescan.finally_merge_offsets.add(target_off)
                    if not self._has_exceptional_finally_copy(target_off):
                        # Handlers return to ordinary code after the `try`: there is
                        # no `finally`, only the handlers to place before that code.
                        self.prescan.except_only_merge_offsets.add(target_off)

        # A try/except/finally outside any loop: the handlers leave by a forward jump to
        # the inline `finally` body, which the handler wrapper repeats (3.11).
        for k, jf in enumerate(instrs):
            # (`except E as e` also unbinds the name between POP_EXCEPT and the jump)
            if jf.opname != "JUMP_FORWARD" or not any(x.opname == "POP_EXCEPT" for x in instrs[max(0, k - 4):k]):
                continue
            target_off = self._get_jump_target(jf)
            t_ins = next((ins for ins in instrs if ins.offset == target_off), None)
            if (t_ins is not None and t_ins.is_jump_target and target_off not in push_exc_offs
                    and target_off not in self.prescan.finally_merge_offsets
                    and self._has_exceptional_finally_copy(target_off)):
                self.prescan.finally_merge_offsets.add(target_off)

    def _is_with_cleanup_jump(self, instrs: list, idx: int) -> bool:
        """Return True when the jump at instrs[idx] is a with-block natural exit (POP_EXCEPT -> POP_TOP -> JUMP), not a user 'continue'."""
        if idx >= 2 and instrs[idx - 1].opname == "POP_TOP" and instrs[idx - 2].opname == "POP_EXCEPT":
            return True
        # 3.11 ends the exit handler with `POP_TOP; POP_EXCEPT; POP_TOP; POP_TOP`
        return (not self._supports("cold_handlers") and idx >= 4
                and [i.opname for i in instrs[idx - 4:idx]] == ["POP_TOP", "POP_EXCEPT", "POP_TOP", "POP_TOP"])

    def _classify_handler_exit_jumps(self):
        """Classify the jumps that leave an except clause: a back-jump that is not a loop's own, a `continue` and a `break`."""
        instrs = self.instructions
        n = len(instrs)
        off2idx = {ins.offset: i for i, ins in enumerate(instrs)}
        # ── 4. Classify JUMP_BACKWARD as exc-handler exits ───────────────
        self.prescan.exc_handler_jump_offsets = set()
        for jb in instrs:
            if not self._is_backward_instruction(jb):
                continue
            target = self._get_jump_target(jb)
            # A JB is an exception handler exit if:
            # (a) It is inside a handler zone (PEI between target and JB)
            # (b) It is preceded by POP_EXCEPT or handler cleanup (same check as above)
            has_pei = any(
                target <= ins.offset < jb.offset and ins.opname in (
                    "PUSH_EXC_INFO", "CHECK_EXC_MATCH", "POP_EXCEPT",
                )
                for ins in instrs
            )
            if not has_pei:
                continue
            jb_idx = off2idx.get(jb.offset, -1)
            if self._handler_exit_before(jb_idx) and not self._is_with_cleanup_jump(instrs, jb_idx):
                self.prescan.exc_handler_jump_offsets.add(jb.offset)
                # A jump is a continue if its target is a loop head (FOR_ITER or while header)
                loop_heads = {ins.offset for ins in instrs if ins.opname == "FOR_ITER"}
                loop_heads.update(self.prescan.while_header_targets.values())

                if (target in loop_heads or self._is_while_head(target)) \
                        and not self._handler_jump_rejoins_before_loop(jb.offset, target):
                    self.prescan.exc_handler_continue_offsets.add(jb.offset)

        # A jump out of a handler to the end of the `while` it is in, or past it (3.12 puts the code after the loop
        # ahead of the handlers, so that jump can go back), is a `break`.
        self.prescan.exc_handler_break_offsets = set()
        for k, jf in enumerate(instrs):
            if not (jf.opname in ("JUMP_FORWARD", "JUMP_ABSOLUTE") or jf.opname.startswith("JUMP_BACKWARD")) or k == 0:
                continue
            # (the inlined exit call of a `with` that the `break` leaves sits between POP_EXCEPT and the jump)
            ahead = self._before_with_exit(k) - 1
            while ahead > 0 and instrs[ahead].opname in ("STORE_FAST", "STORE_NAME", "STORE_DEREF", "STORE_GLOBAL",
                                                          "DELETE_FAST", "DELETE_NAME", "DELETE_DEREF", "DELETE_GLOBAL",
                                                          "LOAD_CONST"):
                ahead -= 1   # (the clean-up of an `as` name sits between POP_EXCEPT and the jump)
            if instrs[ahead].opname != "POP_EXCEPT" and not \
                    self._pop_except_before_finally_copy(k):
                continue
            loop_end = self._innermost_while_end(self._protected_offset(jf.offset))
            if loop_end is not None and self._try_contains_loop(jf.offset, loop_end):
                # The try contains the loop, so its clause is outside it:
                # the jump to the code after the try is a rejoin, not a
                # `break` (#449).
                loop_end = None
            if loop_end is not None and self._get_jump_target(jf) >= loop_end:
                self.prescan.exc_handler_jump_offsets.add(jf.offset)
                self.prescan.exc_handler_break_offsets.add(jf.offset)
            elif instrs[ahead].opname == "POP_EXCEPT" and \
                    self._handler_jump_is_threaded_break(jf):
                # A `break` out of a loop that ends its enclosing loop's body is threaded
                # straight to that loop's head: from inside the inner loop that jump is a
                # `break`, not the `continue` its target alone suggests (#382).
                self.prescan.exc_handler_jump_offsets.add(jf.offset)
                self.prescan.exc_handler_break_offsets.add(jf.offset)
                self.prescan.exc_handler_continue_offsets.discard(jf.offset)

    def _try_contains_loop(self, offset: int, loop_end: int) -> bool:
        """Whether the except clause containing *offset* belongs to a try that contains the loop ending at *loop_end*."""
        head = next((ins.offset for ins in reversed(self.instructions)
                     if ins.offset <= offset and ins.opname == "PUSH_EXC_INFO"), None)
        if head is None:
            return False
        return any(e.target == head and not e.lasti
                   and any(e.start <= bs
                           for bs in self.prescan.while_header_targets
                           if self._loop_end_after(bs) == loop_end)
                   for e in self._exception_entries() or [])

    def _handler_jump_is_threaded_break(self, jf: BytecodeInstruction) -> bool:
        """Whether handler jump *jf* breaks the innermost loop around its `try`, threaded to an enclosing head."""
        target = self._get_jump_target(jf)
        if not isinstance(target, int):
            return False
        at = self._protected_offset(jf.offset)
        inner_while = None
        for body_start in self.prescan.while_header_targets:
            if body_start <= at < self._loop_end_after(body_start) \
                    and (inner_while is None or body_start > inner_while):
                inner_while = body_start
        inner_for = None
        for x in self.instructions:
            if x.opname == "FOR_ITER" and x.offset < at < self._get_jump_target(x) \
                    and (inner_for is None or x.offset > inner_for):
                inner_for = x.offset
        if inner_for is not None and (inner_while is None or inner_for > inner_while):
            return target < inner_for and (target in {x.offset for x in self.instructions
                                                      if x.opname == "FOR_ITER"}
                                           or self._is_while_head(target))
        if inner_while is not None:
            if target < inner_while and self._equivalent_while_heads(target, inner_while):
                return False  # the same `while True:` under two NOP heads; a genuine `continue`
            return target < inner_while and not self._is_while_head(target, only={inner_while}) \
                and (target in {x.offset for x in self.instructions if x.opname == "FOR_ITER"}
                     or self._is_while_head(target))
        return False

    def _equivalent_while_heads(self, target: int, inner_while: int) -> bool:
        """Whether *target* and *inner_while* are two heads of the same `while True:` loop.

        A `while True:` whose body opens with a `try` is recorded under both
        NOPs: the closing back-edge targets the `try` NOP, a handler
        `continue` targets the loop NOP just before it. One loop can also
        be recorded under its NOP and its first body instruction (a
        statement before the `try`: the closing back-edge targets the body
        instruction, a handler `continue` the NOP). The heads are
        equivalent only when the later head is that `try` NOP or a non-NOP
        body instruction, nothing but trivial ops lies between them and no
        third head does (that would be an enclosing loop of its own; a
        nested loop's own NOP would lie between the heads, below).
        Trivial ops alone also separate the
        heads of distinct nested loops (`while True: pass` opening a
        `while True:`), which must not merge (#444); and when the inner of
        those loops itself opens with a `try`, its own loop NOP lies
        between the outer head and its `try` NOP without being a
        registered head, so any NOP strictly between the two heads also
        means they are distinct loops, not the twin heads of one.
        """
        heads = self.prescan.while_header_targets
        if heads.get(target) != -1 or heads.get(inner_while) != -1:
            return False
        canonicals = self.prescan.while_true_loop_nops
        if target in canonicals or inner_while in canonicals:
            # The canonical loop NOP and the body start its closing edge
            # targets are one loop; an inner canonical head is its own
            # loop (#449).
            return (target in canonicals and inner_while not in canonicals
                    and self._canonical_loop_nop(inner_while) == target)
        inner_ins = next((ins for ins in self.instructions if ins.offset == inner_while), None)
        if inner_ins is None:
            return False
        if inner_ins.opname == "NOP" and inner_while not in self.prescan.try_nop_offsets:
            # A `pass` before the `try` is recorded as a head of its own;
            # it is the same loop when the `try` NOP follows it directly
            # (the closing-edge check below still separates nested
            # loops, whose outer closing edge comes after the inner's).
            following = [ins for ins in self.instructions if ins.offset > inner_while]
            if not following or following[0].offset not in self.prescan.try_nop_offsets:
                return False
        if (any(target < head < inner_while for head in heads)
                or any(target < ins.offset < inner_while and ins.opname == "NOP"
                       for ins in self.instructions)
                or not all(ins.opname in _WHILE_TRIVIAL_OPS for ins in self.instructions
                           if target <= ins.offset < inner_while)):
            return False
        # Without even a `pass` between them, the outer loop's closing
        # back-edge targets the inner loop's NOP, directly before its
        # `try` NOP: adjacent heads with no NOP between. They are still
        # two loops when each head has its own closing back-edge, the
        # outer's after the inner's (the code between them is the outer
        # body after the inner loop). The twin heads of one loop have
        # only one closing edge; any other edge to the loop NOP is a
        # handler `continue` or an early `continue` inside the body,
        # before that closing edge.
        closing = {target: [], inner_while: []}
        for k, ins in enumerate(self.instructions):
            if (self._is_backward_instruction(ins)
                    and ins.offset not in self.prescan.inner_back_jumps
                    and self._get_jump_target(ins) in closing
                    and not self._is_handler_exit_back_jump(k)):
                closing[self._get_jump_target(ins)].append(ins.offset)
        return not (closing[target] and closing[inner_while]
                    and max(closing[target]) > min(closing[inner_while]))

    def _is_loop_head_jump(self, ins: BytecodeInstruction, before: int) -> bool:
        """True if *ins* jumps back to the head of a loop that starts before *before* (a `continue`)."""
        target = self._get_jump_target(ins) if "JUMP" in ins.opname else None
        if not isinstance(target, int) or target >= before:
            return False
        loop_heads = {x.offset for x in self.instructions if x.opname == "FOR_ITER"}
        loop_heads.update(self.prescan.while_header_targets.values())
        return target in loop_heads or self._is_while_head(target)

    def _loop_ends(self) -> set:
        """Offsets a `break` can jump to: just past each loop in this code."""
        ends = set()
        for x in self.instructions:
            if x.opname == "FOR_ITER":
                target = self._get_jump_target(x)
                ends.add(target)
                # a `break` jumps past the END_FOR the FOR_ITER goes to, and past the
                # POP_TOP/POP_ITER that follows it on 3.13+
                for y in self.instructions:
                    if y.offset > target:
                        ends.add(y.offset)
                        if y.opname not in ("POP_TOP", "POP_ITER"):
                            break
                # with a loop `else:` clause the FOR_ITER goes to the clause, but a
                # `break` jumps past it: a jump out of the body landing past the
                # FOR_ITER target is a break destination (an inner loop's break
                # lands inside this body, before the target)
                ends.update(self._break_destinations_past(x.offset, target, target))
        for body_start, guard in self.prescan.while_header_targets.items():
            loop_end = self._loop_end_after(body_start)
            ends.add(loop_end)
            guard_ins = next((x for x in self.instructions if x.offset == guard), None)
            guard_target = self._get_jump_target(guard_ins) if guard_ins is not None else None
            # An inverted guard jumps *into* the body when the condition holds
            # (the loop leaves by the jump after it, back to an enclosing head),
            # so its target is the body entry, not the exit: scanning past it
            # would collect every forward jump target in the body as a `break`
            # destination. The real exit is the end of the loop.
            if guard in self.prescan.inverted_guards:
                exit_target = loop_end
            elif isinstance(guard_target, int):
                exit_target = guard_target
                ends.add(guard_target)
            else:
                exit_target = None
            # likewise a `break` jumps past a while `else:` clause, which the
            # guard's exit target points at
            if exit_target is not None:
                ends.update(self._break_destinations_past(body_start, loop_end, exit_target))
        return ends

    def _break_destinations_past(self, lo: int, hi: int, past: int) -> set:
        """Jump targets from [lo, hi) landing past *past*: `break` destinations past a loop `else:`."""
        ends = set()
        for y in self.instructions:
            if lo <= y.offset < hi and "JUMP" in y.opname:
                jump_target = self._get_jump_target(y)
                if isinstance(jump_target, int) and jump_target > past:
                    ends.add(jump_target)
        return ends

    def _else_jump_is_threaded_break(self, ins: BytecodeInstruction, target: int) -> bool:
        """
        True if a jump from a deferred `else` clause to a loop head leaves the innermost
        loop around it: the compiler threads a `break` of an inner loop that ends an outer
        loop's body straight to the outer loop's head, and rendering it as `continue`
        would re-enter the inner loop instead of leaving it.
        """
        inner_while = None
        for body_start in self.prescan.while_header_targets:
            if body_start <= ins.offset < self._loop_end_after(body_start) \
                    and (inner_while is None or body_start > inner_while):
                inner_while = body_start
        inner_for = None
        for x in self.instructions:
            if x.opname == "FOR_ITER" and x.offset < ins.offset < self._get_jump_target(x) \
                    and (inner_for is None or x.offset > inner_for):
                inner_for = x.offset
        if inner_for is not None and (inner_while is None or inner_for > inner_while):
            return target != inner_for
        if inner_while is not None:
            return not self._is_while_head(target, only={inner_while})
        return False

    def _mark_else_exit_jumps(self, region: Tuple[int, int]) -> None:
        """
        Note the `continue`/`break` jumps of an `else` clause set aside for deferred rendering:
        rendered on its own, the clause has no enclosing loop, so its exits are marked the way
        an except clause's are. A nested loop's own jumps (head or end inside the clause) are not.
        """
        start, end = region
        loop_ends = self._loop_ends()
        for ins in self.instructions:
            if not start <= ins.offset < end or "JUMP" not in ins.opname:
                continue
            target = self._get_jump_target(ins)
            if self._is_loop_head_jump(ins, start):
                self.prescan.exc_handler_jump_offsets.add(ins.offset)
                if isinstance(target, int) and self._else_jump_is_threaded_break(ins, target):
                    self.prescan.exc_handler_break_offsets.add(ins.offset)
                else:
                    self.prescan.exc_handler_continue_offsets.add(ins.offset)
            elif isinstance(target, int) and target >= end and target in loop_ends:
                self.prescan.exc_handler_jump_offsets.add(ins.offset)
                self.prescan.exc_handler_break_offsets.add(ins.offset)

    def _set_aside_try_else(self, exc_entries, real_push_exc: set, body_end_by_target: dict, not_here: set) -> None:
        """Find the `else` clause of each try (3.11+), and move the end of its body back to where the clause starts."""
        body_start_by_target: Dict[int, int] = {}
        for e in exc_entries:
            if e.target in real_push_exc:
                body_start_by_target[e.target] = min(body_start_by_target.get(e.target, e.start), e.start)
        for handler, end in list(body_end_by_target.items()):
            if handler in not_here:
                continue
            region = self._try_else_region(end, handler, body_start_by_target.get(handler, 0))
            if region is not None and self._else_is_loop_tail(region, end, handler):
                region = None
            if region is not None:
                self._mark_else_exit_jumps(region)
                self.prescan.try_else[region[0]] = region[1]
                self.prescan.try_else_handlers[region[0]] = handler
                body_end_by_target[handler] = region[1]

    def _loop_bound_merge(self, entry, body_end: int, exc_entries) -> Optional[int]:
        """The label where a try inside a loop rejoins: the loop's exit, or the code after the try in the loop body."""
        # FOR_ITER only: not the conditional jumps inside outer except handlers, which would be false positives.
        # (a loop inside the body is not one around it: a range of the body that is left out of the first one,
        # such as the end of a nested loop, starts inside the loops it ends)
        body_first = min(x.start for x in exc_entries if x.target == entry.target)
        merge = None
        for ins in self.instructions:
            if ins.offset >= body_first:
                break
            if ins.opname != "FOR_ITER":
                continue
            t = self._get_jump_target(ins)
            if isinstance(t, int) and t > body_first and (merge is None or t < merge):
                merge = t
        # Code after the try inside the loop body: the body's normal path jumps over the handler to it,
        # before the loop's end.
        rejoin = self._try_rejoin_offset(body_end, entry.target)
        if merge is not None and rejoin is not None and rejoin < merge:
            return rejoin
        # A try that is the last statement of a `while` body, ending in a
        # `break` (or falling into the closing back-edge): its handlers are
        # written where the loop ends, before the code after it, not at the
        # enclosing `for` exit the handlers' cold layout suggests (#444).
        # Only loop-closing machinery may lie between the body and that end;
        # code after the try in the body is a different shape.
        inner_while = None
        for bs in self.prescan.while_header_targets:
            # A long `for` body registers its FOR_ITER's EXTENDED_ARG prefix
            # as a head; that is the enclosing `for`, not a `while` (#444).
            if not self._is_for_head(bs) and bs < body_first < self._loop_end_after(bs) \
                    and (inner_while is None or bs > inner_while):
                inner_while = bs
        if inner_while is not None:
            guard = self.prescan.while_header_targets[inner_while]
            guard_ins = self._instruction_at(guard) if guard >= 0 else None
            exit_to = self._get_jump_target(guard_ins) if guard_ins is not None else None
            loop_exit = (exit_to if isinstance(exit_to, int) and exit_to > body_end
                         else self._loop_end_after(inner_while))
            dup = [o for o in self.prescan.while_body_offsets if body_end <= o < loop_exit]
            if body_end <= loop_exit and (merge is None or loop_exit < merge) and all(
                    ins.opname.startswith("JUMP") or ins.opname in _WHILE_TRIVIAL_OPS
                    or ins.opname in ("POP_BLOCK", "POP_EXCEPT", "POP_TOP", "COMPARE_OP", "TO_BOOL")
                    or ins.offset in self.prescan.while_body_offsets
                    or (dup and ins.offset <= max(dup)
                        and ins.opname.startswith(("LOAD_", "POP_JUMP")))
                    for ins in self.instructions if body_end <= ins.offset < loop_exit):
                return loop_exit
        if merge is None and rejoin is not None and any(
                not self._is_for_head(bs) and bs < body_first < self._loop_end_after(bs)
                and rejoin < self._loop_end_after(bs)
                for bs in self.prescan.while_header_targets):
            return rejoin   # (a `while` body: there is no FOR_ITER to bound it)
        return merge

    def _merge_label_for_entry(self, entry, body_end: int, exc_entries) -> Optional[int]:
        """The label where the paths of the try that ``entry`` covers rejoin, or None."""
        merge = self._merge_label_basic(entry, body_end, exc_entries)
        handler = entry.target
        body_start = min((e.start for e in exc_entries if e.target == handler and not e.lasti),
                         default=entry.start)
        if merge is None and self._supports("cold_handlers"):
            merge = self._clamped_merge_label(entry, body_end, exc_entries)
        rejoins = self._handler_rejoin_targets(handler, body_start, body_end)
        # A finally-merge label the body jumps to, before the handler, is
        # where the clauses are written, not a loop exit beyond it (#449).
        jump_targets = {self._get_jump_target(ins) for ins in self.instructions
                        if "JUMP" in ins.opname and body_start <= ins.offset < handler}
        finally_merges = [m for m in self.prescan.finally_merge_offsets
                          if body_end < m and (m in jump_targets or m - 2 in jump_targets)
                          and (m < handler or not self._supports("cold_handlers"))]
        if finally_merges and (merge is None or merge > min(finally_merges)):
            return min(finally_merges)
        if self._supports("cold_handlers"):
            cold = [t for t in rejoins if body_end < t < handler
                    and t in self.prescan.finally_merge_offsets]
            if cold and (merge is None or (merge > min(cold)
                                           and merge not in self.prescan.finally_merge_offsets)):
                # The clauses jump to the code after the try, before the
                # handler: that rejoin, not the loop exit beyond it, is
                # where they are written (#449).
                return min(cold)
            if self._handlers_all_leave(handler, body_end) and (
                    merge is None or merge not in self.prescan.finally_merge_offsets):
                candidate = self._normal_continuation_merge(body_start, body_end, handler)
                if candidate is not None and (merge is None or candidate < merge):
                    return candidate
            if merge is None:
                merge = self._exit_return_merge(handler, body_end)
            return merge
        # Inline handlers (3.11): a clause jump to the same label the
        # body's normal path jumps to, past the handler, is the rejoin,
        # even when a loop-exit label was read first (#449).
        normal = {self._get_jump_target(ins) for ins in self.instructions
                  if body_end <= ins.offset < handler
                  and ins.opname in ("JUMP_FORWARD", "JUMP_ABSOLUTE")}
        both = [t for t in rejoins if t in normal and t > handler]
        if not both and not normal:
            # The body leaves without a normal-path jump (it returns or
            # raises), so only the clauses jump to the code after the
            # try: that continuation, before the loop exit read as the
            # merge, is where the clauses are written (#451). The
            # handler cap still keeps the tail out of the clauses. Only
            # an unconditional clause-exit jump counts: the conditional
            # jumps between clauses land inside the handler (#345).
            cap = self._inline_handler_cap(handler, handler)
            start = next((k for k, ins in enumerate(self.instructions)
                          if ins.offset == handler), None)
            end = self._handlers_end_index(start) if start is not None else None
            if start is not None and end is not None:
                both = [self._get_jump_target(ins)
                        for k, ins in enumerate(self.instructions[start:end], start)
                        if ins.opname.startswith("JUMP")
                        and any(x.opname == "POP_EXCEPT"
                                for x in self.instructions[max(start, k - 4):k])
                        and isinstance(self._get_jump_target(ins), int)
                        and self._get_jump_target(ins) >= cap]
        if both and merge is not None and merge > min(both):
            loop_exits = {self._get_jump_target(ins) for ins in self.instructions
                          if ins.opname == "FOR_ITER"}
            loop_exits |= {self._loop_end_after(bs) for bs in self.prescan.while_header_targets}
            if merge in loop_exits:
                return min(both)
        return merge

    def _exit_return_merge(self, handler: int, body_end: int) -> Optional[int]:
        """The loop-exit `return` right before the handlers, where the clauses are written (#449).

        A lone clause that rejoins the loop head is not this shape: a
        clause must break through a copy of that return, or there must
        be several clauses.
        """
        clause_break_copy = any(
            ins.opname == "POP_EXCEPT" and ins.offset > handler
            and self._return_block_at(ins.offset + 2) is not None
            for ins in self.instructions)
        multi_clause = sum(1 for ins in self.instructions
                           if ins.offset > handler
                           and ins.opname == "CHECK_EXC_MATCH") >= 2
        if not (clause_break_copy or multi_clause):
            return None
        guard_targets = {self._get_jump_target(self._instruction_at(guard))
                         for guard in self.prescan.while_header_targets.values()
                         if guard >= 0 and self._instruction_at(guard) is not None}
        for idx, ins in enumerate(self.instructions):
            if body_end <= ins.offset < handler and ins.offset in guard_targets:
                block = self._return_block_at(ins.offset)
                if block is not None and block[-1] + 2 == handler:
                    # The body itself returns/raises into this exit and a
                    # clause breaks through its copy, while another clause
                    # falls through: writing the clauses at the exit renders
                    # the break clause as `pass` and the loop continues
                    # (#451).
                    prev = self.instructions[idx - 1] if idx else None
                    if clause_break_copy and prev is not None and (
                            prev.opname.startswith(("RETURN_", "RAISE"))
                            or prev.opname == "RERAISE") \
                            and not self._handlers_all_leave(handler, body_end):
                        return None
                    return ins.offset
        return None

    def _clamped_merge_label(self, entry, body_end: int, exc_entries) -> Optional[int]:
        """
        The merge label read from a body end clamped to the try's own
        ranges, or None (#449).

        Entries starting in cold handler code (an inner handler's
        clean-up, protected by this handler) inflate the body end past
        the first handler, and no merge is found. The clamped end is
        only used when it makes the try the last statement of its loop,
        with only closing machinery between body and merge.
        """
        first_pei = min((ins.offset for ins in self.instructions
                         if ins.opname == "PUSH_EXC_INFO"), default=None)
        if first_pei is None or body_end <= first_pei:
            return None
        ends = [e.end for e in exc_entries if e.target == entry.target and e.start < first_pei]
        if not ends:
            return None
        clamped = max(ends)
        merge = self._merge_label_basic(entry, clamped, exc_entries)
        if merge is None or clamped > merge:
            return None
        if merge not in {self._loop_end_after(head) for head in self.prescan.while_header_targets}:
            return None
        if all(ins.opname.startswith("JUMP")
               or ins.opname in ("NOP", "RESUME", "NOT_TAKEN", "CACHE",
                                 "POP_BLOCK", "POP_EXCEPT", "POP_TOP")
               for ins in self.instructions if clamped <= ins.offset < merge):
            return merge
        return None

    def _handler_rejoin_targets(self, handler: int, body_start: int, body_end: int) -> List[int]:
        """Labels the except clauses of *handler* jump to after `POP_EXCEPT`.

        A forward jump to a following loop's head is a rejoin there, not a
        `continue`; only backward jumps to a loop head are excluded (#451).
        """
        instrs = self.instructions
        start = next((n for n, ins in enumerate(instrs) if ins.offset == handler), None)
        if start is None:
            return []
        end = self._handlers_end_index(start)
        if end is None:
            end = len(instrs)
        by_offset = {ins.offset: ins for ins in instrs}
        rejoins = []
        for k in range(start, end):
            ins = instrs[k]
            if "JUMP" not in ins.opname:
                continue
            if "POP_EXCEPT" not in [x.opname for x in instrs[max(0, k - 4):k]]:
                continue
            target = self._get_jump_target(ins)
            forward_rejoin = isinstance(target, int) and (
                target not in self.prescan.while_header_targets or target > ins.offset)
            if (isinstance(target, int) and body_start < target != body_end
                    and forward_rejoin
                    and target in by_offset
                    and by_offset[target].opname not in ("FOR_ITER", "EXTENDED_ARG")):
                rejoins.append(target)
        return rejoins

    def _normal_continuation_merge(self, body_start: int, body_end: int,
                                   handler: int) -> Optional[int]:
        """
        Where a try whose clauses all leave rejoins the code after it in
        its loop, or None (#449).

        The body's conditional `break` lands on the merge NOP after the
        body, or the body falls through to the tail; either way the
        label lies inside the enclosing loop, before its end. A label
        past the loop is post-loop code, not a tail.
        """
        by_offset = {ins.offset: ins for ins in self.instructions}
        candidates = []
        if body_end in by_offset and by_offset[body_end].opname == "NOP":
            candidates.append(body_end)
        for ins in self.instructions:
            if body_start <= ins.offset < body_end and (
                    "POP_JUMP" in ins.opname or "JUMP_IF" in ins.opname):
                target = self._get_jump_target(ins)
                if (isinstance(target, int) and body_end <= target < handler
                        and target in by_offset and by_offset[target].opname == "NOP"):
                    candidates.append(target)
        # A candidate inside a still-open conditional is not the normal
        # continuation: a `break` ending an `if` in the body leaves its
        # NOP at the body end, before the `if` rejoins, and writing the
        # clauses there puts them inside the `if` (#451). The rejoin
        # itself, where the conditional jump lands, stays a candidate.
        def _inside_open_conditional(cand):
            return any(
                body_start <= ins.offset < cand
                and ("POP_JUMP" in ins.opname or "JUMP_IF" in ins.opname)
                and isinstance(self._get_jump_target(ins), int)
                and self._get_jump_target(ins) > cand
                for ins in self.instructions)

        candidates = [c for c in candidates if not _inside_open_conditional(c)]
        body = [ins for ins in self.instructions if body_start <= ins.offset < body_end]
        falls = bool(body) and not body[-1].opname.startswith(
            ("RETURN_", "JUMP", "POP_JUMP", "RAISE", "RERAISE"))
        falls = falls and not _inside_open_conditional(body_end)
        if candidates:
            candidate = min(candidates)
        elif (falls and body_end < handler and body_end in by_offset
              and by_offset[body_end].opname not in ("PUSH_EXC_INFO", "NOT_TAKEN", "CACHE",
                                                     "POP_TOP", "POP_BLOCK", "POP_EXCEPT")
              and not by_offset[body_end].opname.startswith(("JUMP", "RETURN_"))):
            candidate = body_end
        else:
            return None
        if self._return_block_at(candidate) is not None:
            return None   # the code after the loop, not a tail in it
        following = [ins for ins in self.instructions if ins.offset > candidate
                     and ins.opname not in _FILLER_OPS]
        if following and (self._return_block_at(following[0].offset) is not None
                          or self._is_backward_instruction(following[0])):
            return None   # a break-if merge NOP before the loop exit, not a tail
        loop_ends = [self._loop_end_after(bs) for bs in self.prescan.while_header_targets
                     if bs < body_start]
        loop_ends += [self._get_jump_target(ins) for ins in self.instructions
                      if ins.opname == "FOR_ITER" and ins.offset < body_start
                      and isinstance(self._get_jump_target(ins), int)]
        if any(body_start < candidate < end for end in loop_ends):
            return candidate
        return None

    def _merge_label_basic(self, entry, body_end: int, exc_entries) -> Optional[int]:
        """The merge label read directly from the body's layout, before the #449 corrections."""
        merges = self.prescan.finally_merge_offsets
        if body_end in merges:
            return body_end   # already a known finally-merge label
        if entry.end in merges:
            return entry.end
        rejoin = self._try_rejoin_offset(body_end, entry.target)
        if rejoin in merges:
            return rejoin   # the body's normal path jumps over the handlers to the inline `finally`
        after_body = self._merge_after_nops(body_end)
        if after_body is not None:
            # Only the no-op that marks the end of the try body lies in between
            # (a body ending in a loop leaves one before the inline finally).
            return after_body
        if (self._supports("cold_handlers") and self._handlers_all_leave(entry.target, body_end)
                and self._body_falls_into(body_end, entry.start)):
            # (3.12+ lays the handlers out after all ordinary code.) Every way out of them is a
            # `continue` or a `return`, so nothing rejoins: they go right after the body.
            return body_end
        return self._loop_bound_merge(entry, body_end, exc_entries)

    def _record_handler_merge(self, merge: int, target: int) -> None:
        """Note that the handler at ``target`` is written at the label ``merge``."""
        handlers = self.prescan.push_exc_to_finally_merge.setdefault(merge, [])
        if target not in handlers:
            handlers.append(target)
            handlers.sort()
        if merge not in self.prescan.finally_merge_offsets:
            self.prescan.except_only_merge_offsets.add(merge)

    def _join_outer_handlers(self, outer_inner: dict) -> None:
        """The handlers of a try whose body is only another try rejoin where the inner try's do."""
        self.prescan.outer_handlers = set(outer_inner)
        for outer_handler, inner_handler in outer_inner.items():
            for handlers in self.prescan.push_exc_to_finally_merge.values():
                if inner_handler in handlers and outer_handler not in handlers:
                    handlers.append(outer_handler)
                    handlers.sort()
                    break

    def _map_handlers_to_merge_labels(self):
        """Map each real handler to the label where its try's paths rejoin; returns the real handlers and the outer-try handler map."""
        instrs = self.instructions
        n = len(instrs)
        # ── 6. Build deferred-finally mappings ───────────────────────────
        # For try/except/finally patterns, the inlined finally code sits
        # physically between the try body and the except handlers in the
        # bytecode.  The except handlers themselves sit AFTER the second try
        # body.  We pre-decompile both the handler section and the finally body,
        # suppress their instructions from normal dispatch, and emit them in the
        # correct source order (handlers → finally) when we encounter the
        # finally-merge label.
        self.prescan.push_exc_to_finally_merge = {}   # merge_offset → sorted handler entry points
        self.prescan.finally_body_suppress = set()     # inlined finally code to suppress
        self.emit.deferred_finally_lines = {}      # merge_offset → rendered finally lines
        self.emit.deferred_except_lines = {}       # merge_offset → rendered handler lines
        self.emit.deferred_outer_except_lines = {}
        self.prescan.handler_section_suppress = set()  # except handler instructions to suppress
        self.prescan.wrapper_body_suppress = set()     # re-raise/with-exit wrapper instructions
        self.emit.pending_finally_merge = None

        _exc_entries = self._exception_entries() or []

        real_push_exc = {
            ins.offset for ins in instrs
            if ins.opname == "PUSH_EXC_INFO"
            and ins.offset not in self.prescan.suppress_push_exc_offsets
        }

        # 3.12+ lays a try that is inside an except clause out in the middle of the clause: its handler follows its
        # body, within the outer handler's code. That handler belongs to the clause, not to the outer try.
        self.prescan.handlers_in_clauses = self._handlers_in_clauses(_exc_entries, real_push_exc)
        real_push_exc -= self.prescan.handlers_in_clauses

        # A `continue`/`break` in a try body is a jump the exception table leaves
        # out, so one try body can be covered by several entries that share a
        # handler. The try body ends where the last of them ends.
        _body_end_by_target: dict = {}
        for e in _exc_entries:
            if e.target in real_push_exc:
                _body_end_by_target[e.target] = max(_body_end_by_target.get(e.target, 0), e.end)

        # 3.11+ writes the `else` clause of a try right after its body, so it lies between the body
        # and the code that follows the try. It is set aside to be written after the handlers, and
        # the try's normal path then ends where the clause does.
        self.prescan.try_else = {}
        self.prescan.try_else_handlers = {}
        exit_only = self._prescan_exit_only_finally(_exc_entries, real_push_exc, _body_end_by_target)
        outer_handlers, outer_inner = self._outer_handler_map(real_push_exc)  # (outer NOP -> handler, handler -> inner handler)
        if self._has_exception_table():
            # (a try that is exit-only or the outer of two has no `else` of its own)
            not_here = set(exit_only) | set(outer_handlers.values()) | set(outer_inner.values())
            self._set_aside_try_else(_exc_entries, real_push_exc, _body_end_by_target, not_here)

        # Map: first real PUSH_EXC_INFO → finally-merge offset. One try
        # statement has one merge label, however many table entries share
        # its handler: recording a label per entry writes the clauses
        # twice when the entries disagree (#449).
        for target in sorted(real_push_exc):
            merges = [self._merge_label_for_entry(e, _body_end_by_target[target], _exc_entries)
                      for e in _exc_entries if e.target == target]
            merges = [merge for merge in merges if merge is not None]
            if merges:
                self._record_handler_merge(min(merges), target)

        self._join_outer_handlers(outer_inner)
        return real_push_exc, outer_handlers

    def _suppress_reraise_wrappers(self):
        """Hide the whole bodies of re-raise wrappers and with-exit handlers."""
        instrs = self.instructions
        n = len(instrs)
        # ── Suppress full bodies of re-raise wrappers and with-exit handler
        for pei_off in sorted(self.prescan.suppress_push_exc_offsets):
            pei_idx = next((i for i, ins in enumerate(instrs) if ins.offset == pei_off), None)
            if pei_idx is None:
                continue
            # Find end: start of next PUSH_EXC_INFO (any kind)
            end_off = instrs[-1].offset + 2
            for ins in instrs:
                if ins.offset > pei_off and ins.opname == "PUSH_EXC_INFO":
                    end_off = ins.offset
                    break
            # 3.11 lays a with-exit handler out inline, right after the normal path, so the
            # code that follows the `with` statement comes before the next handler: the
            # wrapper ends with its own cleanup, not with the next one. (3.12 and later move
            # every handler to the end of the code, where the next handler is the boundary.)
            cleanup_end = self._with_exit_handler_end(pei_idx) if not self._supports("cold_handlers") else None
            if cleanup_end is not None:
                end_off = min(end_off, cleanup_end)
            elif not self._supports("cold_handlers"):
                # The handler ends with its own clean-up (`COPY 3; POP_EXCEPT; RERAISE 1`);
                # what follows, in a loop, is the rest of the loop body.
                end_off = min(end_off, self._wrapper_cleanup_end(pei_off, end_off))
            elif self._finally_wrapper_in_clause(pei_off):
                # 3.12+: the `finally` handler of a try inside an except clause sits among the clause's code; what
                # follows its clean-up is the rest of the clause.
                end_off = min(end_off, self._wrapper_cleanup_end(pei_off, end_off))
            elif pei_idx + 1 < len(instrs) and instrs[pei_idx + 1].opname == "WITH_EXCEPT_START":
                # 3.12+: the exit handler of a `with` inside an except clause sits among the
                # clause's code; what follows its clean-up is the rest of the clause.
                end_off = min(end_off, self._wrapper_cleanup_end(pei_off, end_off))
            for ins in instrs:
                if pei_off <= ins.offset < end_off:
                    self.prescan.wrapper_body_suppress.add(ins.offset)

    def _inline_handler_cap(self, push_off: int, handler_end: int) -> int:
        """Inline handlers end at their clean-up; what follows (an `else:` jump, the tail) is not clause code (#449)."""
        instrs = self.instructions
        start_idx = next((k for k, ins in enumerate(instrs) if ins.offset == push_off), None)
        end_idx = self._handlers_end_index(start_idx) if start_idx is not None else None
        if end_idx is None:
            return handler_end
        cleanup = next((e.target for e in self._exception_entries() or []
                        if e.start == push_off and e.lasti), None)
        if cleanup is not None:
            trio = [ins for ins in instrs if ins.offset >= cleanup][:3]
            if trio:
                return trio[-1].offset + 2
        return instrs[end_idx].offset + 2

    def _render_handler_sections(self, real_push_exc: set):
        """Pre-render each except-clause section and hide its instructions; they are written at the merge label."""
        instrs = self.instructions
        n = len(instrs)
        # ── Find end of each handler section and pre-decompile it
        sorted_real_pei = sorted(real_push_exc)
        for merge_off, targets in self.prescan.push_exc_to_finally_merge.items():
            for push_off in targets:
                # Handler section starts at push_off, ends at status of either the
                # next real PUSH_EXC_INFO or the nearest suppress-wrapper PUSH_EXC_INFO
                handler_end = instrs[-1].offset + 2
                for k, ins in enumerate(instrs):
                    # (the exit handler of a `with` in the clause is part of it: the clause goes on after it)
                    if ins.offset > push_off and ins.opname == "PUSH_EXC_INFO" and not (
                            ins.offset in self.prescan.wrapper_body_suppress and k + 1 < n
                            and instrs[k + 1].opname == "WITH_EXCEPT_START") \
                            and ins.offset not in self.prescan.handlers_in_clauses \
                            and not self._finally_wrapper_in_clause(ins.offset, push_off):
                        handler_end = ins.offset
                        break
                # The code where the try's paths rejoin is not part of its handlers.
                if push_off < merge_off < handler_end:
                    handler_end = merge_off
                if not self._supports("cold_handlers"):
                    handler_end = min(handler_end,
                                      self._inline_handler_cap(push_off, handler_end))

                # Collect handler instructions (not already suppressed as finally body)
                handler_instrs = [
                    ins for ins in instrs
                    if push_off <= ins.offset < handler_end
                    and ins.offset not in self.prescan.finally_body_suppress
                    and ins.offset not in self.prescan.wrapper_body_suppress
                ]
                if merge_off < push_off and merge_off in self.prescan.except_only_merge_offsets:
                    kept = self._without_copied_tail(handler_instrs, merge_off)
                    self.prescan.handler_section_suppress.update(
                        ins.offset for ins in handler_instrs if ins not in kept)
                    handler_instrs = kept
                for ins in handler_instrs:
                    self.prescan.handler_section_suppress.add(ins.offset)
                    self.prescan.finally_body_suppress.discard(ins.offset)  # don't double-suppress

                # Pre-decompile the handler section
                handler_lines = self._render_handler_section(handler_instrs, merge_off)
                if merge_off not in self.emit.deferred_except_lines:
                    self.emit.deferred_except_lines[merge_off] = []
                if push_off in self.prescan.outer_handlers:
                    self.emit.deferred_outer_except_lines.setdefault(merge_off, []).extend(handler_lines)
                else:
                    self.emit.deferred_except_lines[merge_off].extend(handler_lines)

    def _finally_wrapper_in_clause(self, wrapper: int, clause: Optional[int] = None) -> bool:
        """Whether the re-raise wrapper at *wrapper* belongs to a `try`/`finally` written inside an except clause (the one at
        *clause*, or any): its body runs with the caught exception on the stack, in the middle of the clause."""
        if wrapper not in self.prescan.suppress_push_exc_offsets:
            return False
        entries = self._exception_entries() or []
        ranges = [e for e in entries if e.target == wrapper and not e.lasti]
        if not ranges or not all(e.depth >= 1 for e in ranges):
            return False
        first = min(e.start for e in ranges)
        clauses = [clause] if clause is not None else [
            ins.offset for ins in self.instructions
            if ins.opname == "PUSH_EXC_INFO" and ins.offset < first and ins.offset not in self.prescan.suppress_push_exc_offsets]
        for start in clauses:
            # (the clause runs up to its own clean-up handler, which every range inside it leads to)
            cleanup = next((e.target for e in entries if e.start == start and e.lasti), None)
            if start < first and cleanup is not None and wrapper < cleanup:
                return True
        return False

    def _finally_body_end_after(self, merge_off: int) -> Optional[int]:
        """Where an inline `finally` body at ``merge_off`` ends when no wrapper told: the next try-entry NOP, else the implicit return."""
        instrs = self.instructions
        for ins in instrs:
            if ins.offset > merge_off and ins.opname == "NOP" and (
                    ins.offset in self.prescan.try_nop_offsets or ins.offset == self._first_body_offset()):
                return ins.offset
        for ins in instrs:
            if ins.offset > merge_off and (
                    (ins.opname == "LOAD_CONST" and ins.argval is None)
                    or ins.opname in ("RETURN_CONST", "RETURN_VALUE")):
                return ins.offset
        return None

    def _finally_wrapper_after(self, after: int) -> Optional[int]:
        """The re-raise wrapper (`PUSH_EXC_INFO ... RERAISE 0`) that holds the `finally` body of the try whose last handler is ``after``.

        A with-exit handler inside an except clause also sits in the suppressed set and comes first;
        it ends in `RERAISE 2`, so it is not a finally copy. A `try/finally` inside the clause has a
        wrapper of its own; the enclosing try's wrapper is the one that also protects this handler's
        cleanup, which the nested one, covering only its own body, does not.
        """
        entries = self._exception_entries() or []
        cleanup = next((e.target for e in entries if e.start == after and e.lasti), None)
        wrappers = []
        for wrapper_off in sorted(w for w in self.prescan.suppress_push_exc_offsets if w > after):
            entry = next((e for e in entries if e.start == wrapper_off and e.lasti), None)
            if entry is None:
                continue
            body = [ins for ins in self.instructions if wrapper_off < ins.offset < entry.end]
            if body and body[-1].opname == "RERAISE" and body[-1].arg == 0:
                wrappers.append(wrapper_off)
        for wrapper_off in wrappers:
            if cleanup is not None and any(e.target == wrapper_off and e.start == cleanup for e in entries):
                return wrapper_off
        if wrappers:
            return wrappers[0]
        return min((w for w in self.prescan.suppress_push_exc_offsets if w > after), default=None)

    def _merge_shared_with_other_handler(self, merge_off: int, targets: list) -> bool:
        """Whether a handler other than *targets* also jumps to *merge_off* (sequential trys sharing a loop exit)."""
        instrs = self.instructions
        handlers = sorted({handler for group in
                           self.prescan.push_exc_to_finally_merge.values()
                           for handler in group})
        for handler in handlers:
            if handler in targets:
                continue
            # Bound by the next known handler, not the next
            # PUSH_EXC_INFO: a nested try/with inside this handler
            # emits one before the handler's own break jump, and
            # truncating there misses the shared merge (#451).
            end = next((other for other in handlers if other > handler),
                       instrs[-1].offset + 2)
            # A finally-copy wrapper jump to the merge is not the
            # handler clause leaving for it: a conditional break in
            # the first try's finally reaches the merge that way,
            # and counting it suppresses the second finally (#451).
            if any(handler < ins.offset < end and "JUMP" in ins.opname
                   and ins.offset not in self.prescan.wrapper_body_suppress
                   and self._get_jump_target(ins) == merge_off
                   for ins in instrs):
                return True
        return False

    def _render_finally_bodies(self):
        """Pre-render each inline `finally` body and hide its instructions; it is written at the merge label."""
        instrs = self.instructions
        n = len(instrs)
        _exc_entries = self._exception_entries() or []
        # ── Find and suppress finally body instructions
        for merge_off, targets in self.prescan.push_exc_to_finally_merge.items():
            # An exit-only finally merge can also sit in the
            # except-only set (its own breaking handler's jump
            # targets it): its finally body still renders, from
            # the wrapper copy below, without stripping the
            # except-only classification other paths rely on.
            # When another try's handler also jumps to the same
            # offset (sequential trys sharing the loop exit), the
            # merge is shared and rendering this finally there
            # breaks the earlier try's exit, so leave that shape
            # as it was (#449, #451).
            if merge_off in self.prescan.except_only_merge_offsets and (
                    merge_off not in self.prescan.exit_only_finally
                    or self._merge_shared_with_other_handler(merge_off, targets)):
                continue
            # This try's finally handler is the first re-raise wrapper after its except
            # handlers (3.11+ lays them out in that order).
            owner = self._finally_wrapper_after(max(targets))
            if merge_off in self.prescan.exit_only_finally:
                lines = self._render_finally_body(self._handler_copy_instrs(owner)) or ["pass"]
                self.emit.deferred_finally_lines[merge_off] = lines
                continue
            matched = self._match_finally_wrapper(merge_off, owner)
            body_end = None if matched is None else matched[0]
            if matched is not None:
                # Every inline copy in this try body before the normal-path one sits at a
                # continue/break/return.
                try_start = min((e.start for e in _exc_entries if e.target in targets), default=merge_off)
                self._suppress_copies(self._find_finally_copies(matched[1], try_start, merge_off))
            if body_end is None:
                body_end = self._finally_body_end_after(merge_off)
            if body_end is None:
                continue
            for ins in instrs:
                if merge_off <= ins.offset < body_end:
                    self.prescan.finally_body_suppress.add(ins.offset)
            sub_instrs = [ins for ins in instrs if merge_off <= ins.offset < body_end]
            lines = self._render_finally_body(sub_instrs) or ["pass"]
            self.emit.deferred_finally_lines[merge_off] = lines

    def _try_entry_nops(self) -> List[int]:
        """The offsets of the NOPs that open a try, the body-opening one included."""
        nops = list(self.prescan.try_nop_offsets)
        first = self._first_body_offset()
        if any(ins.offset == first and ins.opname == "NOP" for ins in self.instructions):
            nops.append(first)
        return nops

    def _scan_to_return_or_handler(self, start: int) -> Optional[int]:
        """The offset of the first return or PUSH_EXC_INFO at or after ``start``."""
        for ins in self.instructions:
            if ins.offset >= start and ins.opname in ("RETURN_CONST", "RETURN_VALUE", "PUSH_EXC_INFO"):
                return ins.offset
        return None

    def _finally_only_extent(self, e, body_start: int, exc_entries) -> Tuple[int, Optional[int], bool]:
        """Where the inline `finally` body of a try with no `except` starts and ends, and whether it has a normal-path copy."""
        instrs = self.instructions
        # A continue/break/return in the body splits the protected range, so the body ends where
        # the last range aimed at this handler ends.
        try_body_end = max(x.end for x in exc_entries if x.target == e.target and x.start >= body_start)
        finally_start = try_body_end
        # The copy where the protected body ends is the normal-path one; any earlier copy belongs to a
        # continue/break/return and is not source. A body that always raises or returns has no
        # normal-path copy, and try-body statements that merely look like the finally body stay.
        copies = self._find_finally_copies(self._handler_copy_instrs(e.target), body_start,
                                           self._try_body_limit(e.target, exc_entries))
        normal = [c for c in copies if c[2] and instrs[c[0]].offset >= try_body_end]
        after_return = self._copy_precedes_final_return(normal[-1][1]) if normal else None
        if after_return is not None:
            # The try body ends in `return value`: every copy, the last one included, runs on the way
            # out of a return. The return stays in the try body, which ends right after it (before the
            # end of an enclosing loop), and the finally body is the handler's copy.
            self._suppress_copies(copies)
            finally_start = after_return
            normal = []
        else:
            if normal:
                finally_start = instrs[normal[-1][0]].offset
            self._suppress_copies([c for c in copies if not normal or c is not normal[-1]])
        finally_end = self._finally_copy_end(finally_start, owner=e.target) if normal else None
        if finally_end is None and not normal:
            finally_end = finally_start   # no inline copy: the code at the body's end is not the finally body
        if finally_end is None:
            finally_end = self._scan_to_return_or_handler(finally_start)
        return finally_start, finally_end, bool(normal)

    def _map_finally_only_try(self, nop_off: int, e, exc_entries) -> None:
        """A try/finally with no `except`: the finally body follows the try body inline (NOP, body, finally, return, suppressed handler)."""
        instrs = self.instructions
        finally_start, finally_end, _ = self._finally_only_extent(e, nop_off + 2, exc_entries)
        if finally_end is None or finally_end < finally_start:
            return
        for ins in instrs:
            if finally_start <= ins.offset < finally_end:
                self.prescan.finally_body_suppress.add(ins.offset)
        sub_instrs = [ins for ins in instrs if finally_start <= ins.offset < finally_end]
        if not sub_instrs:
            # A try body that always raises or returns has no inline copy of the finally body;
            # the copy in the exception handler is the only one.
            sub_instrs = self._handler_copy_instrs(e.target)
        self.emit.deferred_finally_lines[finally_start] = self._render_finally_body(sub_instrs) or ["pass"]
        # The try body ends where the finally body starts; _op_nop needs it to open and close the
        # `try:` block (there is no handler to ask).
        self.prescan.nop_to_finally_merge[nop_off] = finally_start
        # The inline finally body entry is the merge label, though no JUMP_BACKWARD leads to it; there
        # is no real PUSH_EXC_INFO, so no handler lines to pre-render.
        self.prescan.finally_merge_offsets.add(finally_start)
        self.emit.deferred_except_lines[finally_start] = []

    def _map_try_nops(self, real_push_exc: set):
        """Tie each try-entry NOP to the handler of its body, and handle a try/finally with no except clause."""
        # nop_to_push_exc maps each try-entry NOP to the PUSH_EXC_INFO that handles its body.
        self.prescan.nop_to_push_exc = {}
        self.prescan.nop_to_finally_merge = {}  # nop_offset -> finally start, for try/finally without except
        exc_entries = self._exception_entries() or []
        nops = self._try_entry_nops()
        for nop_off in nops:
            body_start = nop_off + 2  # first instruction of the try body
            for e in exc_entries:
                if e.start <= body_start < e.end and e.target in real_push_exc:
                    self.prescan.nop_to_push_exc[nop_off] = e.target
                    break
        # A NOP with no real handler whose only handler is a suppressed re-raise wrapper opens a
        # try/finally without `except`.
        for nop_off in nops:
            # (a try/finally inside an except clause that was rendered whole is the clause's, not the function's)
            if nop_off in self.prescan.nop_to_push_exc or nop_off in self.prescan.handler_section_suppress:
                continue
            body_start = nop_off + 2
            handler = next((e for e in exc_entries
                            if e.start <= body_start < e.end and e.target in self.prescan.suppress_push_exc_offsets),
                           None)
            if handler is not None:
                self._map_finally_only_try(nop_off, handler, exc_entries)

    def _next_non_nop(self, idx: int) -> int:
        """Index of the first instruction at or after ``idx`` that is not one of the NOPs the compiler leaves between steps."""
        instrs = self.instructions
        while idx < len(instrs) and instrs[idx].opname in _TRY_SKIP_NOP:
            idx += 1
        return idx

    def _is_none_constant(self, idx: int) -> bool:
        return idx < len(self.instructions) and self.instructions[idx].opname == "LOAD_CONST" \
            and self.instructions[idx].argval is None

    def _with_exit_call_offsets(self, first: int) -> Optional[List[int]]:
        """Offsets of `LOAD_CONST None` x3 and the CALL that follow, NOPs aside, from the first constant at ``first``."""
        instrs = self.instructions
        picked = [first]
        idx = first
        for _ in range(2):
            idx = self._next_non_nop(idx + 1)
            if not self._is_none_constant(idx):
                return None
            picked.append(idx)
        call = self._next_non_nop(idx + 1)
        if call < len(instrs) and instrs[call].opname == "CALL":
            picked.append(call)
            return [instrs[i].offset for i in picked]
        return None

    def _suppress_with_exit_epilogues(self):
        """Hide the `None, None, None` call that exits a `with` block on its normal path."""
        # The normal-exit epilogue for a `with` block is:
        #   LOAD_CONST None; LOAD_CONST None; LOAD_CONST None; CALL 2; POP_TOP
        # The LOAD_CONSTs and the CALL are hidden to prevent ``None(None, None)``.
        instrs = self.instructions
        n = len(instrs)
        for i, ins in enumerate(instrs):
            if ins.opname != "BEFORE_WITH":
                continue
            for j in range(i + 1, min(i + _MAX_WITH_EXIT_SEARCH_WINDOW, n)):
                # (after a value: the arguments of a user call such as f(None, None, None))
                if self._is_none_constant(j) and not instrs[j - 1].opname.startswith(_VALUE_OPS):
                    offsets = self._with_exit_call_offsets(j)
                    if offsets:
                        self.prescan.with_exit_suppress_offsets.update(offsets)
                        break   # (a `None` that is not the start of the exit call, such as `x = None`, is passed over)

    def _prescan_outer_finally(self) -> None:
        """
        Give a `finally` to the try that holds a try/except directly, not to the inner one.

        `try: <try/except> finally: ...` compiles like `try/except/finally`, except that the
        outer `try` has a `NOP` of its own right before the inner one, and nothing protected
        by an exception handler lies between the two. The `finally` then belongs to the outer
        `try`; the inner one only has its handlers.
        """
        instrs = self.instructions
        by_off = {ins.offset: ins for ins in instrs}
        for merge, targets in self.prescan.push_exc_to_finally_merge.items():
            if merge in self.prescan.except_only_merge_offsets or merge not in self.prescan.finally_merge_offsets:
                continue
            inner = min((nop for nop, pei in self.prescan.nop_to_push_exc.items() if pei in targets), default=None)
            outer = None if inner is None else by_off.get(inner - 2)
            if (outer is None or outer.opname != "NOP" or outer.offset in self.prescan.nop_to_push_exc
                    or outer.offset in self.prescan.nop_to_finally_merge
                    or not (outer.offset == self._first_body_offset() or outer.offset in self.prescan.try_nop_offsets)):
                continue
            self.prescan.nop_to_finally_merge[outer.offset] = merge
            self.prescan.outer_finally_merges.add(merge)

    def _outer_handler_map(self, real_push_exc: set) -> Tuple[Dict[int, int], Dict[int, int]]:
        """
        The `except` handler of each try whose body is only another try, by that try's NOP, and the inner tries' handlers.

        When a `try` body starts with, and is nothing but, another `try`, the exception table
        covers none of the outer body: the inner body belongs to the inner handler, and the
        outer handlers are reached only from inside the inner handler's section. Such a
        handler starts after the inner one, and every range that leads to it begins at or
        after the end of the inner body. The inner try may have only a `finally`, whose
        handler is a suppressed re-raise wrapper rather than a real `except` handler: the
        outer handlers are then reached from the inline `finally` body and that wrapper.
        """
        by_off = {ins.offset: ins for ins in self.instructions}
        # (a range that is only the inner try's NOP, which 3.10's block stack gives to the outer handler, protects no body)
        every = self._exception_entries() or []
        entries = [e for e in every if e.start not in by_off or by_off[e.start].opname != "NOP"]
        inner_handlers = {}
        for nop in self.prescan.try_nop_offsets:
            if nop in by_off and by_off[nop].opname == "NOP":
                cover = next((e.target for e in entries if e.start <= nop + 2 < e.end
                              and (e.target in real_push_exc
                                   or e.target in self.prescan.suppress_push_exc_offsets)), None)
                if cover is not None:
                    inner_handlers[nop] = cover
        taken = set(inner_handlers.values())
        found: Dict[int, int] = {}
        inner_of_outer: Dict[int, int] = {}
        for inner, inner_handler in sorted(inner_handlers.items()):
            # A try whose body is only a try whose body is only a try has a NOP per level, and the
            # search goes on from each outer level it finds.
            while True:
                # (the outer try has no protected range of its own, so only the NOP before the inner one marks it; the handler
                # test below is what tells a nested try from a no-op that merely precedes one)
                outer = by_off.get(inner - 2)
                if outer is None or outer.opname != "NOP" or outer.offset in inner_handlers:
                    break
                body_end = max(e.end for e in entries if e.target == inner_handler)
                handler = min((b for b in real_push_exc if b > inner_handler and b not in taken
                               and any(e.target == b for e in every)
                               and all(body_end <= e.start < b for e in entries if e.target == b)), default=None)
                if handler is None:
                    break
                # A `pass` as the first statement of the outer body is a NOP before
                # the inner one too, but the exception table covers it with the
                # outer handler: it is protected body code, not the outer marker
                # (which no range covers). The real outer NOP is before it and is
                # mapped by its own protected range.
                if any(e.start <= outer.offset < e.end and e.target == handler for e in every):
                    break
                found[outer.offset] = handler
                # Only a real inner handler rejoins where the outer one does: a
                # finally-only inner try rejoins at its inline finally body, and
                # the outer handler keeps its own merge label and indent.
                if inner_handler in real_push_exc:
                    inner_of_outer[handler] = inner_handler
                taken.add(handler)
                inner, inner_handler = outer.offset, handler
        return found, inner_of_outer

    def _wrapper_cleanup_end(self, wrapper_off: int, default: int) -> int:
        """
        Offset just past the clean-up handler (`COPY 3; POP_EXCEPT; RERAISE 1`) of the
        re-raise wrapper at *wrapper_off*, or *default* when it has none.
        """
        entries = self._exception_entries() or []
        instrs = self.instructions
        entry = next((e for e in entries if e.start == wrapper_off and e.lasti), None)
        if entry is None:
            return default
        k = next((i for i, x in enumerate(instrs) if x.offset == entry.target), None)
        if k is None or [x.opname for x in instrs[k:k + 3]] != ["COPY", "POP_EXCEPT", "RERAISE"]:
            return default
        return instrs[k + 2].offset + 2

    def _line_numbers(self) -> Dict[int, Optional[int]]:
        """The source line of every instruction: a line starts at an instruction and holds the ones after it."""
        lines: Dict[int, Optional[int]] = {}
        current: Optional[int] = None
        for ins in self.instructions:
            if ins.starts_line is not None:
                current = ins.starts_line
            lines[ins.offset] = current
        return lines

    def _is_implicit_return_at(self, index: int) -> bool:
        """Whether the instruction at *index* is part of the `return None` the compiler adds to the end of a body."""
        instrs = self.instructions
        ins = instrs[index]
        if ins.opname == "RETURN_CONST":
            return ins.argval is None
        if ins.opname == "RETURN_VALUE":
            return index > 0 and instrs[index - 1].opname == "LOAD_CONST" and instrs[index - 1].argval is None
        return (ins.opname == "LOAD_CONST" and ins.argval is None and index + 1 < len(instrs)
                and instrs[index + 1].opname == "RETURN_VALUE")

    def _prescan_exit_only_finally(self, entries: list, real_push_exc: set, body_end_by_target: Dict[int, int]) -> set:
        """
        Find the try/except/finally statements that no path leaves normally (3.11+): the body ends in
        `return`, so the `finally` body is only ever inlined where a path leaves the `try`.

        The copy that precedes the return is not source, nor is any other copy, so they are all
        suppressed. The `finally` clause is written where the handlers start, with the body of
        the copy in the handler that re-raises. Returns the handlers of those statements.
        """
        found: set = set()
        self.prescan.exit_only_finally = {}
        if not self._has_exception_table():
            return found
        instrs = self.instructions
        for handler in sorted(real_push_exc):
            owner = self._finally_wrapper_after(handler)
            template = self._handler_copy_instrs(owner) if owner is not None else []
            if not template:
                continue
            start = body_end_by_target.get(handler)
            idx = next((n for n, ins in enumerate(instrs) if start is not None and ins.offset >= start), None)
            label = None
            if idx is not None and instrs[idx].opname == "JUMP_FORWARD":
                # 3.11: the body jumps over the handlers to the `finally` body
                label = self._get_jump_target(instrs[idx])
                idx = next((n for n, ins in enumerate(instrs) if ins.offset >= label), None)
            while idx is not None and idx < len(instrs) and instrs[idx].opname in ("NOP", "CACHE"):
                idx += 1
            if idx is None or idx >= len(instrs):
                continue
            end_idx = _match_finally_copy(instrs, idx, _copy_signature(template))
            if end_idx is None:
                continue
            try_start = min((e.start for e in entries if e.target == handler), default=start)
            copies = self._find_finally_copies(template, try_start, owner)
            idx, end_idx, label = self._jump_reached_finally_copy(
                entries, handler, start, copies, (idx, end_idx, label))
            after_return = self._copy_precedes_final_return(end_idx)
            if after_return == handler:
                # the body ends in `return`: the copy before it is not source either
                self._suppress_copies(copies)
                self.prescan.exit_only_finally[after_return] = owner
                self.prescan.finally_merge_offsets.add(after_return)
                body_end_by_target[handler] = after_return
                found.add(handler)
            elif after_return is not None and after_return < handler:
                # The body returns through the copy, with code after the
                # loop between the return and the handlers: the clauses
                # are written after the return, copies suppressed (#451).
                self._suppress_copies(copies)
                self.prescan.exit_only_finally[after_return] = owner
                self.prescan.finally_merge_offsets.add(after_return)
                body_end_by_target[handler] = after_return
                found.add(handler)
            elif (label if label is not None else instrs[idx].offset) not in self.prescan.finally_merge_offsets \
                    and after_return is None:
                # no handler rejoins the normal path, which goes into the `finally` body
                # and on to the code after the try: the copy here is the source, the others
                # are at the `return` of a handler (or of the body)
                self._suppress_copies([c for c in copies if instrs[c[0]].offset != instrs[idx].offset])
                self.prescan.finally_merge_offsets.add(label if label is not None else instrs[idx].offset)
                found.add(handler)
        return found

    def _jump_reached_finally_copy(self, entries, handler, start, copies, state):
        """Prefer the finally copy a jump from inside the protected range lands on (#449).

        A copy inside a conditional `break` is not the normal path.
        """
        idx, end_idx, label = state
        instrs = self.instructions
        ranges = [e for e in entries if e.target == handler and not e.lasti]
        jump_targets = {self._get_jump_target(ins) for ins in instrs
                        if "JUMP" in ins.opname
                        and (any(e.start <= ins.offset < e.end for e in ranges)
                             # 3.11: the normal path jumps over the
                             # inline handlers to the copy after them
                             or (start or 0) <= ins.offset < handler)}
        for copy_start, copy_end, is_copy in copies:
            if not is_copy or copy_start == idx:
                continue
            offset = instrs[copy_start].offset
            if offset >= (start or 0) and (offset in jump_targets
                                           or offset - 2 in jump_targets):
                return copy_start, copy_end, None
        return idx, end_idx, label

    def _else_start(self, tail: List[BytecodeInstruction], before: List[BytecodeInstruction],
                    handler: int) -> Optional[int]:
        """
        Index in *tail* where a try's `else` clause can start, or None when nothing there is one:
        a jump ends the normal path (over the handlers, back to a loop). Whether a jump from
        before the clause lands inside it is checked in `_try_else_region`, once the clause's
        end is known: an enclosing loop's exit or `if` jump lands in the tail too, but past
        the clause, in the code after the try.
        """
        body_end = tail[0].offset
        lines = self._line_numbers()
        body_line = lines[before[-1].offset]
        if any(ins.offset >= handler and "JUMP" in ins.opname and self._get_jump_target(ins) == body_end
               for ins in self.instructions):
            return None                # the handlers rejoin right after the body: all of the tail is shared
        k = 0
        while k < len(tail) and "JUMP" not in tail[k].opname and (
                tail[k].opname in _FILLER_OPS or lines[tail[k].offset] == body_line):
            k += 1
        if k >= len(tail) or "JUMP" in tail[k].opname:
            return None
        return k

    def _try_else_region(self, body_end: int, handler: int, body_start: int = 0) -> Optional[Tuple[int, int]]:
        """
        The `else` clause of a try statement (3.11+), as the offsets ``(start, end)`` it covers, or None.

        The clause follows the end of the protected range. Its first instructions can still finish
        the last statement of the body (the store of `x = f()` is not protected). The clause is
        what follows, up to where the paths of the try rejoin, and it is told from the code
        after the try statement by its lines: that code is written at the end of each handler too
        (or the handlers jump back to it), so a line a handler has is not part of the clause.

        With no place where the paths rejoin before the handlers, every path ends in its own copy of
        the code after the try, and the clause takes the copy that ends the normal path.
        """
        instrs = self.instructions
        lines = self._line_numbers()
        before = [ins for ins in instrs if ins.offset < body_end]
        tail = [ins for ins in instrs if body_end <= ins.offset < handler]
        if not before or not tail:
            return None
        body_line = lines[before[-1].offset]
        # (an implicit `return None` has the line of the last statement, not one of its own)
        # (only lines that start in the handlers count: an instruction without a line of its own
        # takes the one before it)
        handler_lines = {ins.starts_line for n, ins in enumerate(instrs)
                         if ins.offset >= handler and ins.starts_line is not None
                         and not self._is_implicit_return_at(n)}
        # Where the handlers rejoin the normal path, ahead of them: a jump back to code after the body.
        rejoin = min((t for ins in instrs if ins.offset >= handler and "JUMP" in ins.opname
                      for t in [self._get_jump_target(ins)] if isinstance(t, int) and body_end < t < handler),
                     default=None)
        k = self._else_start(tail, before, handler)
        if k is None:
            return None
        end = self._else_clause_end(tail, k, body_end, handler, rejoin)
        if end == k:
            return None                # nothing but the code after the try
        after = tail[end].offset if end < len(tail) else handler
        start = tail[k].offset
        after = self._cap_else_region(start, after, body_start)
        if after is None or after <= start:
            return None
        region = [ins for ins in instrs if start <= ins.offset < after]
        if (region and handler_lines
                and all(ins.opname in ("POP_TOP", "POP_BLOCK", "NOP", "CACHE", "NOT_TAKEN")
                        or "JUMP" in ins.opname for ins in region)
                and max(lines[ins.offset] for ins in region) < min(handler_lines)):
            # Only the machinery of a `break` ending the body, on a line
            # before the first clause: the body exit, not an `else:`
            # (a real `else: break` is written after the clauses) (#449).
            return None
        return (start, after)

    def _else_clause_end(self, tail: List[BytecodeInstruction], k: int, body_end: int, handler: int,
                         rejoin: Optional[int]) -> int:
        """Index in *tail* just past the else clause that starts at index *k*."""
        lines = self._line_numbers()
        handler_lines = {ins.starts_line for n, ins in enumerate(self.instructions)
                         if ins.offset >= handler and ins.starts_line is not None
                         and not self._is_implicit_return_at(n)}
        end = k
        while end < len(tail):
            ins = tail[end]
            target = self._get_jump_target(ins) if "JUMP" in ins.opname else None
            # a jump over the handlers, or back to the enclosing loop (a `continue`), leaves the clause,
            # unless a branch of the clause jumps over it: then it is a conditional exit inside the
            # clause (`if c: continue`), and the clause goes on past it
            leaves = isinstance(target, int) and (target > handler or target < body_end) and not any(
                "JUMP" in branch.opname and isinstance(self._get_jump_target(branch), int)
                and ins.offset < self._get_jump_target(branch) <= handler
                for branch in tail[k:end])
            if lines[ins.offset] in handler_lines or leaves or (rejoin is not None and ins.offset >= rejoin):
                break
            end += 1
        if end == k:
            return end                  # nothing but the code after the try
        if self._clause_ends_in_continue(tail, k, end, rejoin, handler_lines):
            end += 1
        if rejoin is None:
            # no rejoin: the normal path ends in its own copy of the code after the try, which goes with the clause
            for j in range(end, len(tail)):
                if "JUMP" in tail[j].opname:
                    break
                if tail[j].opname in ("RETURN_VALUE", "RETURN_CONST", "RAISE_VARARGS", "RERAISE"):
                    end = j + 1
                    break
        while end > k and tail[end - 1].opname in _FILLER_OPS:
            end -= 1
        return end

    def _clause_ends_in_continue(self, tail: List[BytecodeInstruction], k: int, end: int,
                                 rejoin: Optional[int], handler_lines: set) -> bool:
        """
        True if the jump at *tail[end]* is the clause's own trailing `continue`, part of the clause,
        unlike the loop's own back-edge after the code that follows the try (same line as that
        code, or the loop's). Code after the try past the jump, or a line of the jump's own
        between the clause and the handlers, tells them apart.
        """
        if end + 1 >= len(tail) or not self._is_loop_head_jump(tail[end], tail[k].offset):
            return False
        if rejoin is not None:
            return tail[end].offset < rejoin
        if tail[end + 1].opname not in ("END_FOR", "RETURN_VALUE", "RETURN_CONST"):
            return True
        line = tail[end].starts_line
        return line is not None and line > self._line_numbers()[tail[end - 1].offset] and line not in handler_lines

    def _cap_else_region(self, start: int, after: int, body_start: int) -> Optional[int]:
        """
        The end of the else clause at *start*, capped where shared code begins, or None.

        Code a jump from before the try goes to (a loop's exit, the end of an enclosing `if`)
        is shared, not part of the clause: the clause ends where that code starts. A jump
        from inside the body into the clause means the tail is still the body's, and a jump
        from before the try to the clause's very start makes it shared entry code: no else.
        """
        for ins in self.instructions:
            if ins.offset >= start or ("JUMP" not in ins.opname and ins.opname != "FOR_ITER"):
                continue
            target = self._get_jump_target(ins)
            if not isinstance(target, int) or not start <= target < after:
                continue
            if ins.offset < body_start:
                if target == start:
                    return None
                after = min(after, target)
            elif target > start:
                return None
        return after

    def _mark_nested_tries(self, sub: Any, handler_instrs: list) -> None:
        """Tell the sub-decompiler of an except clause where the try statements written inside it start (3.12+)."""
        if not self.prescan.handlers_in_clauses:
            return
        inside = {ins.offset for ins in handler_instrs}
        for e in self._exception_entries() or []:
            if e.target in self.prescan.handlers_in_clauses and e.target in inside and not e.lasti:
                nop = e.start - 2
                if nop in inside and sub.prescan.nop_to_push_exc.get(nop, e.target) == e.target:
                    sub.prescan.try_nop_offsets.add(nop)
                    sub.prescan.nop_to_push_exc[nop] = e.target

    def _mark_nested_finally_tries(self, sub: Any, handler_instrs: list) -> None:
        """Tell the sub-decompiler of an except clause about the `try`/`finally` written inside it (no `except`): where
        its body ends and the `finally` body that follows, which the clause's code would otherwise run on into."""
        entries = self._exception_entries() or []
        inside = {ins.offset for ins in handler_instrs}
        for nop in sorted(self.prescan.try_nop_offsets & inside):
            if nop in self.prescan.nop_to_push_exc or nop in sub.prescan.nop_to_finally_merge:
                continue
            entry = next((e for e in entries if e.start <= nop + 2 < e.end
                          and e.target in self.prescan.suppress_push_exc_offsets and not e.lasti), None)
            if entry is None:
                continue
            start, end, _ = self._finally_only_extent(entry, nop + 2, entries)
            if end is None or end < start:
                continue
            body = [ins for ins in self.instructions if start <= ins.offset < end]
            if not body:
                body = self._handler_copy_instrs(entry.target)   # (a body that always raises has only the handler's copy)
                start = next((ins.offset for ins in handler_instrs if ins.offset >= end), end)
            sub.prescan.finally_body_suppress.update(ins.offset for ins in body)
            sub.emit.deferred_finally_lines[start] = self._render_finally_body(body) or ["pass"]
            sub.prescan.nop_to_finally_merge[nop] = start
            sub.prescan.finally_merge_offsets.add(start)
            sub.prescan.try_nop_offsets.add(nop)

    def _handlers_in_clauses(self, entries: list, real_push_exc: Set[int]) -> Set[int]:
        """
        The handlers (3.12+) of a try statement that is written inside an except clause: the clause's code runs
        on into the inner try's body and then its handler, so the handler's protected range starts after the
        outer handler and before the inner one.
        """
        if not self._supports("cold_handlers"):
            return set()
        nested: Set[int] = set()
        for handler in sorted(real_push_exc):
            outer = max((o for o in real_push_exc if o < handler and o not in nested), default=None)
            if outer is None:
                continue
            # (a body inside a clause runs with the caught exception on the stack: depth 1, as against 0 for
            # the ranges of a try that only wraps the code of another try's handler)
            ranges = [e for e in entries if e.target == handler and not e.lasti]
            if ranges and all(outer < e.start < handler and e.depth >= 1 for e in ranges):
                nested.add(handler)
        return nested

    def _without_copied_tail(self, handler_instrs: List[BytecodeInstruction], merge: int) -> List[BytecodeInstruction]:
        """
        3.12+ copies a short tail (`return len(log)`) to the end of an except clause, after its `POP_EXCEPT`,
        as well as writing it once after the try. The clause falls through to the tail in the source, so the
        copy is dropped when it is the same straight-line code, up to the `return`, as the one after the try.
        """
        if not self._supports("cold_handlers"):
            return handler_instrs
        instrs = self.instructions
        start = next((n for n, ins in enumerate(instrs) if ins.offset == merge), None)
        if start is None:
            return handler_instrs

        def run_from(sequence: List[BytecodeInstruction], first: int) -> Optional[List[BytecodeInstruction]]:
            """The instructions from *first* up to the first return, or None if a jump or a raise comes first."""
            run = []
            for ins in sequence[first:]:
                if ins.opname in ("NOP", "CACHE"):
                    continue
                if "JUMP" in ins.opname or ins.opname in ("RERAISE", "RAISE_VARARGS", "PUSH_EXC_INFO", "FOR_ITER"):
                    return None
                run.append(ins)
                if ins.opname in ("RETURN_VALUE", "RETURN_CONST"):
                    return run
            return None

        def signature(run: List[BytecodeInstruction]) -> Tuple[Tuple[str, Any], ...]:
            return tuple((ins.opname, ins.argval) for ins in run)

        normal = run_from(instrs, start)
        if normal is None or len(normal) < 2:
            return handler_instrs
        wanted = signature(normal)
        for at, ins in enumerate(handler_instrs):
            if ins.opname != "POP_EXCEPT":
                continue
            copy = run_from(handler_instrs, at + 1)
            if copy is not None and signature(copy) == wanted:
                gone = {c.offset for c in copy}
                return [x for x in handler_instrs if x.offset not in gone]
        return handler_instrs

    def _else_is_loop_tail(self, region: Tuple[int, int], body_end: int, handler: int) -> bool:
        """
        True if the `else` clause found for a try is really the rest of a loop body: every clause leaves,
        so the clause and the code after the try run the same way, and the clause jumps back to
        the loop or out of it. It is written after the try then, as it is in the source of 3.9.
        """
        if not self._handlers_all_leave(handler, body_end):
            return False
        start, end = region
        return any("JUMP" in ins.opname and start <= ins.offset < end for ins in self.instructions)

    def _defer_try_else(self, instr: BytecodeInstruction) -> None:
        """
        At the start of a try's `else` clause: render the clause, skip it here, and keep it until the
        try's handlers have been written (`_flush_pending_else` writes it).
        """
        end = self.prescan.try_else[instr.offset]
        start_idx = self.pc - 1
        end_idx = next((i for i in range(self.pc, len(self.instructions)) if self.instructions[i].offset >= end),
                       len(self.instructions))
        hidden = self.prescan.finally_body_suppress | self.prescan.handler_section_suppress
        body = [ins for ins in self.instructions[start_idx:end_idx] if ins.offset not in hidden]
        lines = [ln for ln in self._render_handler_section(body, 0) if ln.strip()]
        owner = self.prescan.try_else_handlers.get(instr.offset)
        self.emit.pending_else.append((self.emit.pei_indents.get(owner, self.indent_level - 1) if owner is not None
                                       else self.indent_level - 1, lines or ["return None"]))
        self.pc = end_idx

    def _flush_pending_else(self, upto: int = -1) -> None:
        """
        Write the `else` clauses set aside by `_defer_try_else`, innermost first, once their try
        statement is over: when a line is written at the try's indent that is not another handler,
        or (with *upto* negative) at the end of the code.
        """
        pending = self.emit.pending_else
        while pending and (upto < 0 or upto <= pending[-1][0]):
            indent, lines = pending.pop()
            saved = self.indent_level
            self.indent_level = indent
            self._append_reconstructed("else:")
            self.indent_level = indent + 1
            for line in lines:
                self._append_reconstructed(line)
            self.indent_level = saved

    def _try_rejoin_offset(self, body_end: int, handler: int) -> Optional[int]:
        """
        Where a try body's normal path continues: the target of the forward jump over
        the handler that ends the body (None when the body does not end with one).
        """
        k = next((i for i, x in enumerate(self.instructions) if x.offset >= body_end), None)
        if k is None:
            return None
        k = self._skip_nops(k)
        if k >= len(self.instructions) or self.instructions[k].opname != "JUMP_FORWARD":
            return None
        target = self._get_jump_target(self.instructions[k])
        if not isinstance(target, int):
            return None
        if target > handler:
            return target
        # Cold handlers sit past the code after the try, so the normal
        # path can jump to a merge label before the handler (#449).
        if body_end < target < handler and target in self.prescan.finally_merge_offsets:
            return target
        return None

    def _try_body_limit(self, handler: int, entries: list) -> int:
        """
        Exclusive bound for the finally copies that belong to the try protected by
        *handler*: everything up to the normal-path copy, which starts where the body's
        last protected range ends or where a jump from inside the body lands (past NOPs).
        Later code, such as the next try statement's copies, is beyond it.
        """
        instrs = self.instructions
        ranges = [e for e in entries if e.target == handler]
        ends = {e.end for e in ranges}
        ends |= {self._get_jump_target(x) for x in instrs
                 if "JUMP" in x.opname and any(e.start <= x.offset < e.end for e in ranges)}
        last = max((t for t in ends if isinstance(t, int) and t < handler), default=handler)
        k = next((i for i, x in enumerate(instrs) if x.offset >= last), len(instrs))
        while k < len(instrs) and instrs[k].opname in _FILLER_OPS:
            k += 1
        return min(handler, instrs[k].offset + 1) if k < len(instrs) else handler

    def _prescan_with_exits(self) -> None:
        """
        3.11+: find every inlined ``__exit__`` call of each ``with`` block and where the
        block's body ends.

        Each way out of a ``with`` body (falling off the end, ``return``, ``break``,
        ``continue``) is compiled as ``[SWAP...] LOAD_CONST None x3; CALL; POP_TOP``
        followed by the exit itself; the SWAPs move a return value past the exit
        function. Only the exit itself is source code, so all those calls are hidden
        (``_with_exit_suppress_offsets``). The body ends after the last of them, or,
        when that one carries a return value, at the handler, so the `return` stays in
        the block (``_with_body_end``, keyed by the first offset the handler protects).
        """
        self.prescan.with_body_end = {}
        self.prescan.with_exit_owner = {}
        self.prescan.after_with = {}
        instrs = self.instructions
        entries = self._exception_entries()
        if not entries:
            return
        by_offset = {ins.offset: k for k, ins in enumerate(instrs)}
        handlers = {e.target for e in entries
                    if e.target in by_offset and by_offset[e.target] + 1 < len(instrs)
                    and instrs[by_offset[e.target]].opname == "PUSH_EXC_INFO"
                    and instrs[by_offset[e.target] + 1].opname == "WITH_EXCEPT_START"}
        inline_exit_handlers = {
            h for h in handlers
            if not self._supports("cold_handlers") and self._with_exit_handler_end(by_offset[h]) is not None
        }
        for handler in handlers:
            ranges = [e for e in entries if e.target == handler]
            if not ranges:
                continue
            body_start = min(e.start for e in ranges)
            # The body's normal exit follows its last protected range of ordinary code
            # (an exit before it is an early one: `continue` in `if c: continue`, with
            # more body after). Handler code, which 3.11+ lays out after all ordinary
            # code, can be protected too (an inner try's handlers): it does not count.
            # (3.11 lays a with statement's own exit handler out inline, between the
            # statement and the code after it, so those handlers are not that boundary.)
            # (3.11 lays every handler out inline: an inner try's handlers come before this
            # with's own, and the code after the try is still body.)
            cold = min((x.offset for x in instrs if x.opname == "PUSH_EXC_INFO" and x.offset > body_start
                        and x.offset not in inline_exit_handlers
                        and (self._supports("cold_handlers") or x.offset > handler)), default=handler)
            # Code in a try nested in the body is protected by that try's handler, whose
            # own code the with's handler protects: those ranges belong to the body too.
            body_ranges = [e for e in entries if e.target in _owned_handlers(handler, entries) and e.start < cold]
            limit = max((e.end for e in body_ranges), default=handler)
            # The normal exit starts right there (past NOPs), or where a jump from the
            # body lands (after an `if` that ends the body). Other exits are early ones,
            # or sit in handler code (`except E: continue` leaves the with too).
            starts = {limit} | {self._get_jump_target(x) for x in instrs if "JUMP" in x.opname
                                and any(e.start <= x.offset < e.end for e in body_ranges)}
            normal_at = {self._skip_nops(by_offset[t]) for t in starts if t in by_offset and t < cold}
            # (3.12 lays a handler out right after code that never falls through, such as an inner `with` whose body
            # raises, so the first handler is not always the end of the ordinary code. A forward jump that the
            # with's own protected ranges contain, and that lands on an exit call, is the normal exit all the same)
            late = {self._skip_nops(by_offset[t]) for x in instrs if "JUMP_FORWARD" in x.opname
                    and any(e.start <= x.offset < e.end for e in ranges)
                    for t in [self._get_jump_target(x)] if isinstance(t, int) and t in by_offset
                    and x.offset < t < handler and self._with_exit_call_at(self._skip_nops(by_offset[t])) is not None}
            normal_at |= late
            # An exit call belongs to this with when one of its protected ranges ends
            # right there (only NOPs in between); a later or nested with's exit calls
            # follow that with's own ranges instead.
            # (the end of a try nested in the body too: its own range covers the code the
            # with's does not, so the exit after a try whose handlers all leave the loop
            # follows that range)
            range_ends = {e.end for e in ranges} | {e.end for e in body_ranges}
            # ... or when a jump from inside its body lands there (the normal exit after
            # an `if` at the end of the body is reached by the `if`'s jump).
            range_ends |= {self._get_jump_target(x) for x in instrs
                           if "JUMP" in x.opname and any(e.start <= x.offset < e.end for e in ranges)}
            last = None
            k = by_offset.get(body_start, len(instrs))
            while k < len(instrs) and instrs[k].offset < handler:
                seq_end = self._with_exit_call_at(k)
                if seq_end is None or not self._follows_range_end(k, range_ends):
                    k += 1
                    continue
                self.prescan.with_exit_suppress_offsets.update(x.offset for x in instrs[k:seq_end])
                # In nested with blocks the outer body's range covers the inner exits
                # too: an exit belongs to the innermost block (the latest body start).
                exit_off = instrs[seq_end - 1].offset
                if self.prescan.with_exit_owner.get(exit_off, -1) < body_start:
                    self.prescan.with_exit_owner[exit_off] = body_start
                if k in normal_at and (instrs[k].offset < cold or k in late):
                    last = (k, seq_end)
                k = seq_end
            if last is None:
                # The body never exits normally (it always raises, or every exit is an
                # early one): it ends with its last protected code.
                self.prescan.with_body_end[body_start] = limit
                continue
            carries_value = instrs[last[0]].opname == "SWAP"
            end = handler if carries_value or last[1] >= len(instrs) else instrs[last[1]].offset
            self.prescan.with_body_end[body_start] = end
        self._prescan_after_with(handlers, entries)

    def _prescan_after_with(self, handlers: set, entries: list) -> None:
        """
        3.12+: find the code after a `with` whose body never falls through, which only the
        jump that ends the with's exit handler reaches (the exit swallowed the exception).

        The compiler lays it out after the handlers, so it would be written after the code that
        follows the enclosing loop. It is rendered where the with block closes instead.
        """
        if not self._supports("cold_handlers"):
            return
        instrs = self.instructions
        by_offset = {ins.offset: k for k, ins in enumerate(instrs)}
        jump_targets = [(ins.offset, self._get_jump_target(ins)) for ins in instrs if "JUMP" in ins.opname]
        for handler in sorted(handlers):
            body_start = min((e.start for e in entries if e.target == handler), default=None)
            end = self.prescan.with_body_end.get(body_start) if body_start is not None else None
            jf = self._with_handler_jump(by_offset[handler])
            if end is None or jf is None:
                continue
            target = self._get_jump_target(instrs[jf])
            k = by_offset.get(target)
            if not isinstance(target, int) or k is None or target < handler or k == 0:
                continue
            if instrs[k - 1].opname not in ("RERAISE", "RETURN_VALUE", "RETURN_CONST", "RAISE_VARARGS") \
                    and not instrs[k - 1].opname.startswith("JUMP"):
                continue   # (the code is reached by falling into it)
            if any(src != instrs[jf].offset and tgt == target for src, tgt in jump_targets):
                continue   # (other code jumps to it)
            region = self._after_with_region(k)
            if region is None:
                continue
            self.prescan.relocated_suppress.update(region)
            self.prescan.after_with.setdefault(end, []).append(region)

    def _with_handler_jump(self, push_idx: int) -> Optional[int]:
        """Index of the `JUMP_FORWARD` that ends the exit handler opened by the PUSH_EXC_INFO at *push_idx*, or None."""
        instrs = self.instructions
        if push_idx + 1 >= len(instrs) or instrs[push_idx + 1].opname != "WITH_EXCEPT_START":
            return None
        k = next((n for n in range(push_idx + 2, min(push_idx + 10, len(instrs))) if instrs[n].opname == "POP_EXCEPT"), None)
        if k is None:
            return None
        k += 1
        while k < len(instrs) and instrs[k].opname == "POP_TOP":
            k += 1
        return k if k < len(instrs) and instrs[k].opname == "JUMP_FORWARD" else None

    def _after_with_region(self, start: int) -> Optional[List[int]]:
        """
        Offsets of the straight run of code from index *start* to the jump back that ends the
        loop body (not included) or to a `return`/`raise`, or None when it joins later code.
        """
        instrs = self.instructions
        reach = instrs[start].offset
        region: List[int] = []
        for ins in instrs[start:]:
            name = ins.opname
            if name.startswith("JUMP_BACKWARD") and ins.offset + 2 > reach:
                return region or None
            if name in ("RETURN_VALUE", "RETURN_CONST", "RAISE_VARARGS", "RERAISE") and ins.offset + 2 > reach:
                region.append(ins.offset)
                return region
            if name in ("PUSH_EXC_INFO", "FOR_ITER", "JUMP_FORWARD", "JUMP_BACKWARD_NO_INTERRUPT") \
                    and ins.offset + 2 > reach:
                return None
            if "JUMP" in name:
                target = self._get_jump_target(ins)
                if isinstance(target, int) and target > reach:
                    reach = target
            region.append(ins.offset)
        return None

    def _skip_nops(self, k: int) -> int:
        """The index of the first instruction at or after *k* that is not a NOP/CACHE."""
        while k < len(self.instructions) and self.instructions[k].opname in _FILLER_OPS:
            k += 1
        return k

    def _before_exit_calls(self, idx: int) -> int:
        """The index *idx* moved back over the inlined `with` exit calls that end right before it."""
        moved = True
        while moved:
            moved = False
            for size in (5, 6):  # the exit call, with 3.11's PRECALL or without it
                if idx >= size and idx == self._with_exit_call_at(idx - size):
                    idx -= size
                    moved = True
                    break
        return idx

    def _before_with_exit(self, idx: int) -> int:
        """
        The index *idx* moved back over the inlined exit call of a `with` that ends right before it: the call of
        3.11 and later (`_before_exit_calls`), or 3.9's `POP_BLOCK; LOAD_CONST None; DUP_TOP; DUP_TOP;
        CALL_FUNCTION 3; POP_TOP`.
        """
        instrs = self.instructions
        idx = self._before_exit_calls(idx)
        while idx >= 6 and [x.opname for x in instrs[idx - 5:idx]] == [
                "LOAD_CONST", "DUP_TOP", "DUP_TOP", "CALL_FUNCTION", "POP_TOP"] \
                and instrs[idx - 5].argval is None and instrs[idx - 2].arg == 3:
            idx -= 5
            if instrs[idx - 1].opname == "POP_BLOCK":
                idx -= 1
            idx = self._before_exit_calls(idx)      # (a `break` can leave several `with` blocks)
        return idx

    def _handler_exit_before(self, jb_idx: int) -> bool:
        """
        Whether the jump at *jb_idx* leaves an exception handler: POP_EXCEPT (or other
        handler clean-up) comes within a few instructions before it. Inlined
        ``__exit__`` calls of enclosing `with` blocks between them are skipped: an
        `except E: continue` inside a `with` in a loop exits the with on its way back.
        """
        instrs = self.instructions
        start = self._before_exit_calls(jb_idx)
        for back in range(1, 7):
            check_idx = start - back
            if check_idx < 0:
                return False
            if instrs[check_idx].opname in _TRY_HANDLER_EXIT_OPS:
                return True
            # Stop early if we cross a non-trivial boundary
            if instrs[check_idx].opname in ("CALL", "BINARY_OP", "COMPARE_OP"):
                break
        return self._pop_except_before_finally_copy(jb_idx)

    def _follows_range_end(self, k: int, range_ends: set) -> bool:
        """True if one of *range_ends* (offsets) is at ``instrs[k]`` or just before it, past only NOPs."""
        instrs = self.instructions
        j = k
        while True:
            if instrs[j].offset in range_ends:
                return True
            if j == 0 or instrs[j - 1].opname not in _FILLER_OPS:
                return False
            j -= 1

    def _with_exit_call_at(self, k: int) -> Optional[int]:
        """
        Index just past an inlined ``__exit__(None, None, None)`` call starting at *k*, or None.

        The shape is ``[SWAP...] LOAD_CONST None x3; [PRECALL (3.11)] CALL 2|3; POP_TOP``; the SWAPs move
        a return value past the exit function. A user call such as ``f(None, None, None)``
        has the same tail, but its callee is loaded right before the arguments, while
        an exit call follows the end of a statement (or a jump).
        """
        instrs = self.instructions
        m = k
        while m < len(instrs) and instrs[m].opname == "SWAP":
            m += 1
        # 3.11 puts a PRECALL before the CALL.
        ops = [x.opname for x in instrs[m:m + 6]]
        length = 6 if ops[3:4] == ["PRECALL"] else 5
        seq = instrs[m:m + length]
        shape = tuple(x.opname for x in seq if x.opname != "PRECALL")
        if shape != ("LOAD_CONST", "LOAD_CONST", "LOAD_CONST", "CALL", "POP_TOP"):
            return None
        if any(x.argval is not None for x in seq[:3]) or seq[-2].arg not in (2, 3):
            return None
        if m == k and m > 0 and instrs[m - 1].opname.startswith(_VALUE_OPS):
            # The callee of an ordinary call precedes its arguments; when it was chosen
            # by a branch, `(f if c else g)(None, None, None)`, the arguments are a jump
            # target too, but the code falling into them still pushed a value. An exit
            # call is never fallen into from a value: only from the end of a statement.
            return None
        return m + length

    def _find_finally_copies(self, handler_body: list, lo: int, hi: int) -> list:
        """
        Locate the inline copies of a `finally` body that start in ``[lo, hi)``.

        CPython inlines the finally body on the normal exit and again before every
        `continue`, `break` and `return` in the try body. Each copy has the same
        instructions as the copy in the re-raise handler (*handler_body*), which is
        how they are recognized.

        A statement in the try body can compile to the same instructions (``cleanup()``
        in both the try body and the finally body). Copies carry the finally body's line
        numbers, so a match on another line is such a statement and is left alone; without
        line numbers, a match counts as a copy only when an early exit follows it.

        Returns:
            list: ``(start_index, end_index, is_copy)`` triples into ``self.instructions``, in
            order. ``is_copy`` is False for a match that is a statement of the try body.
        """
        template = _copy_signature(handler_body)
        if not template:
            return []
        instrs = self.instructions
        first = next((i for i, x in enumerate(instrs)
                      if any(x is y for y in handler_body) and _copy_signature([x])), None)
        body_line = None if first is None else self._line_at(first)
        found: list = []
        idx = 0
        while idx < len(instrs):
            if not lo <= instrs[idx].offset < hi:
                idx += 1
                continue
            end = _match_finally_copy(instrs, idx, template)
            if end is None:
                idx += 1
                continue
            # The first instruction can be a no-op of the exit's own line.
            line = self._line_at(next((k for k in range(idx, end) if _copy_signature([instrs[k]])), idx))
            if body_line is not None and line is not None:
                is_copy = line == body_line
            else:
                is_copy = self._precedes_early_exit(end)
            found.append((idx, end, is_copy))
            idx = end
        return found

    def _line_at(self, idx: int) -> Optional[int]:
        """Source line of ``self.instructions[idx]``: the line it, or the nearest instruction before it, starts."""
        instrs = self.instructions
        k = idx
        while k >= 0:
            if instrs[k].starts_line is not None:
                return instrs[k].starts_line
            k -= 1
        return None

    def _precedes_early_exit(self, idx: int) -> bool:
        """
        Whether ``self.instructions[idx]`` begins a `continue`, `break` or `return`: an
        unconditional jump, a return, or dropping a loop iterator (``POP_TOP``, after a
        swap when a value is returned), possibly after leaving a block.
        """
        instrs = self.instructions
        while idx < len(instrs) and instrs[idx].opname in ("NOP", "CACHE", "POP_BLOCK", "POP_EXCEPT"):
            idx += 1
        if idx >= len(instrs):
            return True
        op = instrs[idx].opname
        return op.startswith(("RETURN_", "JUMP")) or op in ("JUMP_ABSOLUTE", "POP_TOP", "ROT_TWO", "SWAP")

    def _copy_precedes_final_return(self, end_idx: int) -> Optional[int]:
        """
        Offset just past the `return` when the finally copy ending at index *end_idx* runs
        on the way out of a `return` of a value that is the try body's last statement,
        else None.

        Such a return keeps its own line: a returned name or expression is loaded before
        the copy, and a constant is loaded or returned right after it without starting a
        new line (3.12: ``NOP`` on the return's line, the copy, ``RETURN_CONST``; 3.14:
        the copy, ``LOAD_SMALL_INT``, ``RETURN_VALUE``). A `return` after the whole
        try statement starts a line of its own after the copy. Inside loops, the iterators
        are dropped (``SWAP 2; POP_TOP``) between the copy and the return. A bare
        `return None` is left alone, since the implicit return at the end of a function
        looks the same.
        """
        instrs = self.instructions
        k = end_idx
        while k < len(instrs) and instrs[k].opname in ("NOP", "CACHE", "SWAP", "POP_TOP"):
            k += 1
        if k >= len(instrs):
            return None
        first = instrs[k]
        ret: Optional[int] = None
        value: Optional[tuple] = None
        if first.opname in ("LOAD_CONST", "LOAD_SMALL_INT") and k + 1 < len(instrs) \
                and instrs[k + 1].opname == "RETURN_VALUE":
            ret, value = k + 1, (first.opname, first.argval)
        elif first.opname == "RETURN_CONST":
            ret, value = k, ("LOAD_CONST", first.argval)
        elif first.opname == "RETURN_VALUE":
            ret, value = k, ((instrs[k - 1].opname, instrs[k - 1].argval) if k > 0 else None)
        if ret is None or value == ("LOAD_CONST", None):
            return None
        if any(instrs[j].starts_line is not None for j in range(end_idx, k + 1)):
            # The return starts a line after the copy: it follows the try statement.
            return None
        return instrs[ret + 1].offset if ret + 1 < len(instrs) else instrs[ret].offset + 2

    def _suppress_copies(self, copies: list) -> None:
        """
        Suppress the finally copies among ``(start_index, end_index, is_copy)`` matches.

        These are the copies at early exits: only the exit itself is source code, since the
        finally body runs because the exit leaves the `try`. Matches that are statements of
        the try body stay.
        """
        for start, end, is_copy in copies:
            if not is_copy:
                continue
            for k in range(start, end):
                self.prescan.finally_body_suppress.add(self.instructions[k].offset)

    def _is_while_head(self, offset: int, only: Optional[set] = None) -> bool:
        """
        True if *offset* is where a `continue` re-enters a `while` loop: the loop's first body
        instruction, or (3.12/3.13) the start of the condition ahead of it. With *only*, just the
        loops whose body starts at one of those offsets count.
        """
        for body_start, guard in self.prescan.while_header_targets.items():
            if only is not None and body_start not in only:
                continue
            if guard < 0:
                if offset == body_start:
                    return True
                continue
            if offset == body_start:
                return True
            guard_ins = next((i for i in self.instructions if i.offset == guard), None)
            exit_to = self._get_jump_target(guard_ins) if guard_ins is not None else None
            if offset < body_start and isinstance(exit_to, int) \
                    and self._is_loop_top_condition(offset, body_start, exit_to - 2):
                return True
        return False

    def _is_innermost_while_head(self, target: int, at: int) -> bool:
        """
        True if a jump at *at* to *target* re-enters the `while` loop it is in. A jump to the head of
        an enclosing loop leaves the inner one (`break`), even when the inner loop is a `while` too.
        """
        inner = None
        for body_start in self.prescan.while_header_targets:
            if body_start <= at < self._loop_end_after(body_start) and (inner is None or body_start > inner):
                inner = body_start
        for ins in self.instructions:
            if (ins.opname == "FOR_ITER" and ins.offset < at < self._get_jump_target(ins)
                    and (inner is None or ins.offset > inner)):
                return False        # the innermost loop is a `for`: its own check applies
        return inner is not None and self._is_while_head(target, only={inner})

    def _protected_offset(self, offset: int) -> int:
        """
        Where the `try` body that the except clause containing *offset* belongs to starts; *offset* itself
        when it is not in a clause. (3.12 and later move the handlers to the end of the code, away from their loop.)
        """
        entries = self._exception_entries() or []
        head = next((ins.offset for ins in reversed(self.instructions)
                     if ins.offset <= offset and ins.opname == "PUSH_EXC_INFO"), None)
        starts = [e.start for e in entries if e.target == head and not e.lasti]
        return min(starts) if starts else offset

    def _innermost_while_end(self, at: int) -> Optional[int]:
        """The offset just past the innermost loop that contains *at*, when that loop is a `while`; otherwise None."""
        inner = None
        for body_start in self.prescan.while_header_targets:
            if body_start <= at < self._loop_end_after(body_start) and (inner is None or body_start > inner):
                inner = body_start
        if inner is None:
            return None
        for ins in self.instructions:
            if ins.opname == "FOR_ITER" and inner < ins.offset < at < self._get_jump_target(ins):
                return None
        end = self._loop_end_after(inner)
        # Nested `while True:` loops sharing a head (3.9) record both
        # loop ends; a handler exit targets the inner one (#451).
        dup = [e for ends in self.prescan.duplicate_while_ends.values()
               for e in ends if inner <= at < e <= end]
        return min(dup) if dup else end

    def _handlers_end_index(self, start: int) -> Optional[int]:
        """
        Index of the instruction that ends the except clauses of the try whose first handler is at index *start* (3.11+).

        With no bare clause last, it is the ``RERAISE 0`` that re-raises an exception no clause matched. A bare
        ``except:`` last matches everything, so that re-raise does not exist (#342), and the clauses end where the
        clean-up handler they share begins (``COPY 3; POP_EXCEPT; RERAISE 1``).
        """
        instrs = self.instructions
        # (the clean-up that belongs to this try is the one its first handler's table entry names, not the one of a
        # try nested in a clause)
        owned = next((e.target for e in self._exception_entries() or [] if e.start == instrs[start].offset and e.lasti), None)
        for n in range(start, len(instrs)):
            ins = instrs[n]
            if ins.opname == "RERAISE" and ins.arg == 0 and (
                    owned is None or (n + 1 < len(instrs) and instrs[n + 1].offset == owned)):
                # A nested try in a clause has its own RERAISE 0 before this
                # try's continuation; only the one before the owned clean-up
                # ends these clauses (#451).
                return n
            if self._starts_cleanup_handler(n) and (owned is None or ins.offset == owned) and any(
                    instrs[start].offset < entry < ins.offset for entry in self.prescan.bare_clause_entries):
                return n
        return None

    def _starts_cleanup_handler(self, k: int) -> bool:
        """True if the instruction at index *k* begins ``COPY 3; POP_EXCEPT; RERAISE 1``, the clean-up the clauses of a try share (3.11+)."""
        instrs = self.instructions
        return (instrs[k].opname == "COPY" and instrs[k].arg == 3 and k + 2 < len(instrs)
                and instrs[k + 1].opname == "POP_EXCEPT" and instrs[k + 2].opname == "RERAISE")

    def _handlers_all_leave(self, handler: int, body_end: Optional[int] = None) -> bool:
        """
        True if the except clauses of the try whose first handler is at *handler* never rejoin the
        code after it: no forward jump leaves them, and the last clause ends in a jump back
        (`continue`) or `return`, before the re-raise for an exception no clause matches.

        *body_end* is where the try body falls through to. A clause that ends in `return None`
        counts as leaving only when it is its own `return`: the compiler also copies the end of
        a function into a clause, and that copy is what the body falls into as well.
        """
        instrs = self.instructions
        start = next((n for n, ins in enumerate(instrs) if ins.offset == handler), None)
        reraise = self._handlers_end_index(start) if start is not None else None
        if reraise is None or reraise == start:
            return False
        if any(ins.opname.startswith("JUMP_FORWARD") or ins.opname == "JUMP_ABSOLUTE" for ins in instrs[start:reraise]):
            return False
        if body_end is not None and self._handler_rejoins(start, reraise, body_end, handler):
            return False
        last = reraise - 1
        if last >= start + 3 and self._is_name_cleanup_reraise(last):
            last -= 4       # (the clean-up that `except E as e` adds, for an exception raised in the clause)
        end = instrs[last]
        if end.opname == "RETURN_CONST":
            if end.argval is not None:
                return True
            # (`return None` is also how a function ends: not a way out of its own, unless the
            # body does not fall into that end, so the clause cannot be a copy of it)
            return body_end is not None and not self._falls_into_function_end(body_end)
        return end.opname in ("RETURN_VALUE", "JUMP_BACKWARD")

    def _handler_rejoins(self, start: int, reraise: int, body_end: int, handler: int) -> bool:
        """
        True if a clause jumps back to the code after the try: it rejoins the normal path
        (a jump to a loop's end is a `break`, not a rejoin).
        """
        loop_ends = self._loop_ends()
        return any("JUMP" in ins.opname and isinstance(self._get_jump_target(ins), int)
                   and body_end <= self._get_jump_target(ins) < handler
                   and self._get_jump_target(ins) not in loop_ends
                   for ins in self.instructions[start:reraise])

    def _is_name_cleanup_reraise(self, k: int) -> bool:
        """True if the instructions ending at index *k* are `e = None; del e; raise` (the clean-up of `except E as e`)."""
        instrs = self.instructions
        return (instrs[k].opname == "RERAISE" and instrs[k].arg == 1
                and instrs[k - 1].opname.startswith("DELETE_") and instrs[k - 2].opname.startswith("STORE_")
                and instrs[k - 3].opname in ("LOAD_CONST", "LOAD_SMALL_INT") and instrs[k - 3].argval is None)

    def _falls_into_function_end(self, offset: int) -> bool:
        """True if the code at *offset* is the implicit `return None` that ends a function."""
        instrs = self.instructions
        at = next((n for n, ins in enumerate(instrs) if ins.offset >= offset), None)
        while at is not None and at < len(instrs) and instrs[at].opname in ("NOP", "CACHE"):
            at += 1
        return (at is not None and at < len(instrs)
                and instrs[at].opname == "RETURN_CONST" and instrs[at].argval is None)

    def _body_falls_into(self, offset: int, start: int) -> bool:
        """
        True if the try body that covers [*start*, *offset*) ends by falling through to *offset*:
        nothing in it jumps past that point (an `if` ending in `break` leaves the range short), and
        *offset* is not a handler.
        """
        instrs = self.instructions
        for ins in instrs:
            if start <= ins.offset < offset and "JUMP" in ins.opname:
                target = self._get_jump_target(ins)
                if isinstance(target, int) and target > offset:
                    return False
        at = next((n for n, ins in enumerate(instrs) if ins.offset == offset), None)
        if at is None or at == 0 or instrs[at].opname in ("PUSH_EXC_INFO", "RETURN_VALUE") \
                or instrs[at].opname.startswith("JUMP"):
            return False   # (a RETURN_VALUE right at the end of the range returns what the body computed)
        prev = instrs[at - 1].opname
        return not prev.startswith(("RETURN_", "JUMP", "RAISE", "RERAISE"))

    def _merge_after_nops(self, offset: int) -> Optional[int]:
        """
        The finally-merge label reached from *offset* by skipping nothing but NOPs, or None.
        """
        for ins in self.instructions:
            if ins.offset < offset:
                continue
            if ins.offset in self.prescan.finally_merge_offsets:
                return ins.offset
            if ins.opname != "NOP":
                return None
        return None

    def _handler_copy_instrs(self, wrapper_off: int) -> list:
        """
        Instructions of the `finally` body copy inside the re-raise handler at *wrapper_off*.

        Returns an empty list when the handler is not a `PUSH_EXC_INFO ... RERAISE 0` wrapper.
        """
        entries = self._exception_entries()
        if entries is None:
            return []
        entry = next((e for e in entries if e.start == wrapper_off and e.lasti), None)
        if entry is None:
            return []
        wrapper = [ins for ins in self.instructions if wrapper_off < ins.offset < entry.end]
        if not wrapper or wrapper[-1].opname != "RERAISE" or wrapper[-1].arg != 0:
            return []
        return wrapper[:-1]

    def _finally_copy_end(self, start_offset: int, owner: Optional[int] = None) -> Optional[int]:
        """Offset just past the inline `finally` copy at *start_offset*, or None (see `_match_finally_wrapper`)."""
        matched = self._match_finally_wrapper(start_offset, owner)
        return None if matched is None else matched[0]

    def _match_finally_wrapper(self, start_offset: int, owner: Optional[int] = None) -> Optional[Tuple[int, list]]:
        """
        Offset just past the inline copy of a `finally` body that begins at *start_offset*.

        CPython compiles a finally body more than once: inline on the normal exit path,
        and again in a handler that runs it and re-raises (`PUSH_EXC_INFO ... RERAISE 0`).
        The exception table bounds the handler copy exactly, and the inline copy is the
        same code, so the two have the same instructions. Matching them tells where the
        inline copy ends, which is where the code after the try statement begins. Scanning
        for the first `return` instead (the fallback) swallows every statement that
        follows the try into the finally body.

        Only the handler of the `try` that ends at *start_offset* is used: *owner* when
        the caller knows it, otherwise the handler whose protected range ends there.
        Comparing against every handler would let an earlier `try` whose finally body
        is empty, or a prefix of this one, cut this body short.

        Returns None when no handler copy matches, for instance when the body itself
        returns or loops, so the caller can fall back to scanning. Otherwise returns the
        end offset together with the instructions of the matching handler copy. The end
        may be *start_offset* itself: that is a body with no instructions, i.e. `pass`.
        """
        instrs = self.instructions
        start_idx = next((i for i, ins in enumerate(instrs) if ins.offset == start_offset), None)
        if start_idx is None:
            return None
        entries = self._exception_entries()
        if entries is None:
            return None
        suppressed = self.prescan.suppress_push_exc_offsets
        if owner is not None:
            candidates = [owner]
        else:
            candidates = sorted({e.target for e in entries
                                 if e.target in suppressed and self._ends_just_before(e.end, start_idx)})
        for wrapper_off in candidates:
            entry = next((e for e in entries if e.start == wrapper_off and e.lasti), None)
            if entry is None:
                continue
            wrapper = [ins for ins in instrs if wrapper_off < ins.offset < entry.end]
            if not wrapper or wrapper[-1].opname != "RERAISE" or wrapper[-1].arg != 0:
                continue  # a with-exit or other handler, not a finally copy
            end_idx = _match_finally_copy(instrs, start_idx, _copy_signature(wrapper[:-1]))
            if end_idx is not None:
                end_offset = instrs[end_idx].offset if end_idx < len(instrs) else instrs[-1].offset + 2
                return end_offset, wrapper[:-1]
        return None

    def _ends_just_before(self, end_offset: int, idx: int) -> bool:
        """True if *end_offset* is ``instrs[idx]``'s offset, or only NOPs lie between them."""
        instrs = self.instructions
        j = idx
        while j >= 0:
            if instrs[j].offset == end_offset:
                return True
            if j == idx or instrs[j].opname in ("NOP", "CACHE"):
                j -= 1
                continue
            return False
        return False

    def _render_finally_body(self, sub_instrs: list) -> list:
        """
        Render the instructions of a ``finally`` body into source lines.

        Runs the full sub-decompiler over the slice, so calls, loops, nested code objects and
        every other construct render exactly as they would in ordinary code.

        Parameters:
            sub_instrs (list): The instructions of the finally body (one copy of it).

        Returns:
            list: Source lines, without indentation; empty for an empty body.
        """
        return [ln for ln in self._render_handler_section(sub_instrs, 0) if ln.strip()]

    def _emit_deferred_finally(self, merge_offset: int, header_indent: int = -1) -> None:
        """
        Emit any pre-rendered except handlers followed by the deferred `finally:` block for a given finally-merge label.

        This writes lines into the decompiler's reconstructed output (via _append_reconstructed) and temporarily adjusts self.indent_level while emitting. It first emits any stored except-handler lines for the merge label, then emits a `finally:` header and its stored body lines if present. If no deferred handlers or finally body exist for the given merge label, nothing is emitted for that section.

        Parameters:
            merge_offset (int): The merge-label offset used as the key into the precomputed
                `_deferred_except_lines` and `_deferred_finally_lines` mappings.
            header_indent (int): The indentation level at which to emit `except:` / `finally:`
                headers. If negative, the method prefers the last value in `self.emit.except_header_indents`
                when available and otherwise uses the current `self.indent_level`.
        """
        # Determine the header indent: prefer the explicitly passed value;
        # fall back to _except_header_indents if set; last resort: current level.
        if header_indent < 0:
            header_indent = self.emit.except_header_indents[-1] if self.emit.except_header_indents \
                else self.indent_level

        # Emit pre-decompiled except handler lines first
        except_lines = self.emit.deferred_except_lines.get(merge_offset)
        # (the finally of a try around the one that rejoins here follows that try's own handlers)
        outer_finally = (merge_offset in self.prescan.outer_finally_merges
                         or bool(self.emit.deferred_outer_except_lines.get(merge_offset)))
        if except_lines:
            save_indent = self.indent_level
            self.indent_level = header_indent
            for line in except_lines:
                self._append_reconstructed(line)
            self.indent_level = save_indent

        # The handlers of the try around that one come next, one level out
        outer_lines = self.emit.deferred_outer_except_lines.get(merge_offset)
        if outer_lines:
            self.indent_level = header_indent - 1
            for line in outer_lines:
                self._append_reconstructed(line)
            self.indent_level = header_indent

        # Then emit the finally: block
        finally_lines = self.emit.deferred_finally_lines.get(merge_offset)
        if finally_lines:
            # (the handlers belong to the inner try; the `finally` is one level out, on the outer try)
            self.indent_level = header_indent - (1 if outer_finally else 0)
            self._append_reconstructed("finally:")
            self.indent_level += 1
            for line in finally_lines:
                self._append_reconstructed(line)
            # (with the outer try's handlers written, the statement is closed: what follows is one level out)
            # (unless the try body is still open: closing it takes that level off)
            body_open = any(end == merge_offset and btype in ("try_body", "exc_cleanup") for end, btype in self.blocks)
            self.indent_level = header_indent - 1 if outer_lines and not body_open else header_indent

    def _render_handler_section(self, handler_instrs: list, merge_offset: int) -> list:
        """
        Render an exception-handler instruction sequence into decompiled source lines.

        Runs a lightweight sub-decompiler (same backend class) with indent_level=0 over handler_instrs so the caller can replay the returned lines at the desired indentation.

        Parameters:
            handler_instrs (list): A list of disassembled instructions that form the handler body.
            merge_offset (int): Merge-label offset associated with this handler (used by callers to correlate deferred emission).

        Returns:
            list: Decompiled source lines (each element is a string); may be empty.
        """
        if not handler_instrs:
            return []

        # Build a mini code object placeholder and run a sub-decompiler instance
        # with the same decompiler class.
        dec_class = _pick_decompiler_class(self)
        # Create a sub-instance that shares our code_obj but gets a fresh state
        sub = dec_class.__new__(dec_class)
        # Minimal __init__ — borrow from DecompilerGeneric
        DecompilerGeneric.__init__(sub, self.code_obj, indent_level=0, beautification_level=self.beautification_level, target_version=self.target_version)
        self._share_diagnostics_with(sub)
        # Install the same prescan results so sentinel detection works
        sub.prescan = self.prescan.for_handler_section()
        sub.emit = self.emit.for_handler_section()
        sub._async_with_offsets = self._async_with_offsets
        sub._async_for_offsets = self._async_for_offsets
        sub.emit.annotations = self._body_annotations()    # (3.14: an annotation in a handler is written where it ran)
        self._mark_nested_tries(sub, handler_instrs)
        self._mark_nested_finally_tries(sub, handler_instrs)
        sub._enclosing_locals = self._enclosing_locals
        # Install only the handler instructions
        sub.instructions = handler_instrs
        sub.pc = 0

        # Run the handler instructions through the dispatcher
        while sub.pc < len(sub.instructions):
            instr = sub.instructions[sub.pc]
            # Close blocks whose end offset we have passed
            while sub.blocks and instr.offset >= sub.blocks[-1][0]:
                boff, btype = sub.blocks[-1]
                if boff == instr.offset and sub._is_backward_instruction(instr) and isinstance(instr.argval, int) and instr.argval < instr.offset:
                    break  # delay popping until after the jump instruction

                sub.blocks.pop()
                last_i = len(sub.reconstructed) - 1
                while last_i >= 0 and not sub.reconstructed[last_i].strip():
                    last_i -= 1
                if last_i >= 0 and sub.reconstructed[last_i].strip().endswith(":"):
                    sub._append_reconstructed("pass")
                sub.indent_level -= 1
            sub.pc += 1
            sub._current_instr = instr
            sub._handle_instruction(instr)
            if instr.offset in sub.prescan.handler_return_close:
                sub.prescan.handler_return_close.discard(instr.offset)
                sub._close_except_clause()

        sub._flush_pending_else()
        return [line for line in sub.reconstructed if line or line == ""]

    # ------------------------------------------------------------------
    # Instruction dispatch
    # ------------------------------------------------------------------

    def _handle_instruction(self, instr: BytecodeInstruction):
        """
        Process one disassembled instruction. This is the only `_handle_instruction`: a
        template that applies the suppression every backend shares and then hands the
        instruction to `_dispatch_instruction`, which backends override.

        Parameters:
            instr (BytecodeInstruction): The instruction to handle; this method may mutate the decompiler's expression stack, block/indentation state, program counter, and reconstructed output buffer.
        """
        if self._suppressed_by_prescan(instr):
            return
        self._dispatch_instruction(instr)

    def _suppressed_by_prescan(self, instr: BytecodeInstruction) -> bool:
        """
        Whether a prescan marked `instr` as part of a larger construct, so it must not be replayed.

        The checks run in this order, and the order matters:

        1. `ternary_suppress`: then-branch instructions of a ternary; the ternary is pushed
           as a whole at its POP_JUMP_IF.
        2. `compound_suppress`: the non-controlling POP_JUMP_IF_* of a compound condition.
           Replay pops that clause's operand so the stack stays balanced.

        Everything later (finally and handler bodies, with-exit calls) is checked by
        `_dispatch_instruction`, because those depend on the merge labels it handles first.
        """
        if instr.offset in self.prescan.chain_values:
            self._push_chained_comparison(instr)
            return True
        if instr.offset in self.prescan.ternary_suppress:
            return True
        if instr.offset in self.prescan.compound_suppress:
            if self.stack:
                self.stack.pop()
            return True
        return False

    # The suppression `_dispatch_instruction` applies, in the order it applies it. Each name is a
    # prescan field; an instruction in one is left out of the normal flow. The order matters: a
    # finally-merge label is the first instruction of a suppressed finally body, so the merge step
    # (which emits the deferred handlers) has to see it before `finally_body_suppress` hides it.
    # tests/test_suppression_order.py pins this list.
    SUPPRESSION_ORDER = (
        "finally_merge_offsets / except_only_merge_offsets",   # emits the deferred handlers and finally
        "relocated_exit",                                     # emits a relocated exit, then continues
        "relocated_suppress",
        "with_exit_suppress_offsets",                         # after the merge step: a try in a with merges at the exit call
        "finally_body_suppress",
        "handler_section_suppress",
        "wrapper_body_suppress",
    )

    def _suppressed_in_dispatch(self, instr: BytecodeInstruction) -> bool:
        """Whether `instr` is left out of the normal flow, applying `SUPPRESSION_ORDER` in order."""
        prescan = self.prescan
        offset = instr.offset
        if self._at_merge_label(instr):
            return True
        self._emit_relocated_exit(offset)
        return (offset in prescan.relocated_suppress
                or offset in prescan.with_exit_suppress_offsets
                or offset in prescan.finally_body_suppress
                or offset in prescan.handler_section_suppress
                or offset in prescan.wrapper_body_suppress)

    def _at_merge_label(self, instr: BytecodeInstruction) -> bool:
        """At a finally-merge label, emit the pre-decompiled except handlers and finally body in source order.

        Returns whether the instruction itself is hidden too: the label is the first instruction of a
        suppressed finally body.
        """
        offset = instr.offset
        if offset not in self.prescan.finally_merge_offsets and offset not in self.prescan.except_only_merge_offsets:
            return False
        self.prescan.finally_merge_offsets.discard(offset)
        self.prescan.except_only_merge_offsets.discard(offset)
        self.emit.pending_finally_merge = None
        # The block manager has just closed the try_body block, so this indent is the header's.
        self._emit_deferred_finally(offset, self.indent_level)
        return offset in self.prescan.finally_body_suppress

    def _dispatch_instruction(self, instr: BytecodeInstruction):  # noqa: C901
        """Replay `instr` once the shared suppression has let it through; backends override this."""
        opname = instr.opname
        if self._suppressed_in_dispatch(instr):
            return

        handler_name = self._DISPATCH.get(opname)
        if handler_name:
            getattr(self, handler_name)(instr)
        else:
            self._op_unknown(instr)
        if self._unpack_groups:
            self._release_unpack_temporaries()

    def _release_unpack_temporaries(self) -> None:
        """Delete the temporaries of a fallback unpacking once its last target has been stored.

        The original program never bound them, so they must not stay visible to `locals()`,
        `vars()` or a class body's namespace.
        """
        live = {str(v) for v in self.stack if isinstance(v, _UnpackAccessor)}
        for group in [g for g in self._unpack_groups if not live.intersection(g)]:
            self._unpack_groups.remove(group)
            self._append_reconstructed(f"del {', '.join(group)}")

    def _check_jump_targets(self) -> None:
        """Report a jump that lands where no instruction starts: the control flow cannot be followed."""
        offsets = {ins.offset for ins in self.instructions}
        # A target may be the EXTENDED_ARG prefix of the instruction (up to three 2-byte
        # prefixes), which the instruction list does not keep.
        landing = offsets | {t - 2 * k for t in offsets for k in (1, 2, 3)}
        for ins in self.instructions:
            if ("JUMP" in ins.opname or ins.opname == "FOR_ITER") and isinstance(ins.argval, int) \
                    and ins.argval not in landing:
                self._report(UNKNOWN_CONTROL_FLOW,
                             f"the jump goes to offset {ins.argval}, which is not an instruction", ins)

    def _report_version_gaps(self) -> None:
        """Report, once per code object, constructs this Python version's backend cannot rebuild."""

    def _op_unknown(self, instr: BytecodeInstruction):
        opname = instr.opname
        if "BINARY" in opname and opname != "BINARY_SUBSCR":
            self._op_binary(instr)
        elif "INPLACE" in opname:
            self._op_inplace(instr)
        elif "CALL" in opname and opname not in ("CALL_INTRINSIC_1", "CALL_INTRINSIC_2"):
            self._op_call(instr)
        elif "COMPARE_OP" in opname:
            self._op_compare(instr)
        elif "CONTAINS_OP" in opname:
            self._op_contains(instr)
        elif "IS_OP" in opname:
            self._op_is(instr)
        elif "TO_BOOL" in opname:
            pass  # value already on stack
        elif opname in _NO_SOURCE_OPS:
            pass  # bookkeeping of the compiler or the interpreter with no source of its own
        elif "LOAD_FAST" in opname or "LOAD_GLOBAL" in opname:
            self._op_load_fallback(instr)
        elif self._is_backward_instruction(instr):
            self._op_jump(instr)
        elif self._is_compound_cjump(opname):
            self._op_conditional_jump(instr)
        else:
            self._report_unhandled(instr)

    def _report_unhandled(self, instr: BytecodeInstruction):
        """Record an instruction no handler reconstructs: a known gap of this backend, or an unknown opcode."""
        if instr.opname in _UNSUPPORTED_CONSTRUCTS:
            self._report(UNSUPPORTED_VERSION_CONSTRUCT, _UNSUPPORTED_CONSTRUCTS[instr.opname], instr)
        else:
            self._report(UNSUPPORTED_OPCODE, f"no handler for {instr.opname}", instr)

    def _op_load(self, instr: BytecodeInstruction):
        opname = instr.opname
        if _is_code(instr.argval):
            self.stack.append(("code", instr.argval))
        elif instr.offset == self.doc.doc_load_offset:
            pass  # already emitted as the docstring
        elif "LOAD_FAST_BORROW_LOAD_FAST_BORROW" in opname:
            # fused opcode — pushes two names
            names = instr.argval
            if isinstance(names, (list, tuple)):
                for n in names:
                    self.stack.append(str(n))
            else:
                self.stack.append(str(names))
        else:
            val = instr.argval
            if val is None and opname == "LOAD_SMALL_INT":
                val = instr.arg
            if opname == "LOAD_GLOBAL_MODULE" and isinstance(val, (list, tuple)) and val:
                val = val[0]
            if opname == "LOAD_COMMON_CONSTANT":
                # 3.14+: a builtin by its place in the interpreter's table (AssertionError for `assert`;
                # the literal entries 3.15 added were normalised to LOAD_CONST, #414).
                name = getattr(val, "__name__", None)
                if name is None and isinstance(instr.arg, int) and 0 <= instr.arg < len(_COMMON_CONSTANT_NAMES):
                    name = _COMMON_CONSTANT_NAMES[instr.arg]
                if name is not None:
                    val = name
                    self.stack.append(name)
                    return
            if "CONST" in opname or "SMALL_INT" in opname:
                text = self._format_val(val)
                # Keep the provenance: a constant frozenset renders like a
                # frozenset(...) call, but only the constant may be folded
                # into a set display by the SET_UPDATE that follows.
                self.stack.append(_ConstantFrozenset(text) if isinstance(val, frozenset) else text)
            else:
                self.stack.append(str(val))
                
        # 3.11+ LOAD_GLOBAL with bit 0 set pushes NULL sentinel.
        # Python 3.9/3.10 do not use this bit for sentinels.
        if self._supports("null_sentinels") and ("LOAD_GLOBAL" in opname):
            arg = int(instr.arg) if instr.arg is not None else 0
            if (arg & 1):
                # Pushes [NULL, func]
                func = self.stack.pop()
                self.stack.append(StackNULL(is_method=False))
                self.stack.append(func)

        # ── stores ─────────────────────────────────────────────────────

    def _store_marker(self, val: Any, name: str) -> bool:
        """
        Handle a store whose value is an internal marker (an import, or a 3.14 annotation
        function) instead of an expression. True when the store has been dealt with.
        """
        if not isinstance(val, tuple) or not val:
            return False
        if val[0] == "_from_import_done" and len(val) == 4:
            # `from m import sym [as name]`: the alias is only known here.
            # Names from one IMPORT_NAME belong to one statement, so later
            # names extend the line the first one emitted instead of
            # starting a statement of their own: splitting (or, in
            # post-processing, merging) lazy from-imports changes the
            # fromlist sys.set_lazy_imports_filter sees and can flip a
            # lazy import eager.
            _, sym, stmt, group = val
            entry = sym if name == sym else f"{sym} as {name}"
            if group[0] is None:
                self._append_reconstructed(stmt if name == sym else f"{stmt} as {name}")
                group[0] = len(self.reconstructed) - 1
            else:
                self.reconstructed[group[0]] += f", {entry}"
            return True
        if val[0] == "_import_as" and len(val) == 4:
            lazy = "lazy " if val[3] else ""
            self._append_reconstructed(f"{lazy}import {val[1]} as {name}")  # `import a.b as name`
            return True
        if val[0] == "_annotate" and len(val) == 2:
            # 3.14: the lazily evaluated annotations of this body (``x: int = 1``).
            self.emit.annotations = list(val[1])
            if name == "__annotate_func__":
                self._flush_class_annotations()
            return True
        return False

    def _op_store(self, instr: BytecodeInstruction):
        opname = instr.opname
        # Suppress the 'as e' STORE that was already emitted in the except header
        if instr.offset == self.emit.exc_as_store_offset:
            self.emit.exc_as_store_offset = -1
            return
        if self._supports("store_name_batches"):
            self._begin_name_batch()
        if self.stack:
            val = self.stack.pop()
            # Suppress: IMPORT_FROM already emitted `from X import Y`
            name = str(instr.argval)
            if self._store_marker(val, name):
                return
            # Suppress except-cleanup: `e = None` before `del e`
            if instr.offset in self.prescan.exc_cleanup_offsets:
                return
            if name in (
                "__module__", "__qualname__", "__firstlineno__",
                "__classdictcell__", "__classcell__",
                "__static_attributes__", "__classdict__", "__conditional_annotations__",
            ):
                return
            if isinstance(val, tuple) and len(val) >= 2 and val[0] == "import":
                _, imp_name, fromlist, level, lazy_flag, _group = val
                lazy = "lazy " if lazy_flag else ""
                dots = '.' * int(level) if level and int(level) > 0 else ''
                if str(fromlist) in ("None", "()"):
                    # `import a.b` binds `a`; any other name is an alias (`import os as o`).
                    top = str(imp_name).split(".", maxsplit=1)[0]
                    alias = "" if name == top else f" as {name}"
                    self._append_reconstructed(f"{lazy}import {dots}{imp_name}{alias}")
                else:
                    inames = str(fromlist).strip("()").replace("'", "").replace(" ", "")
                    self._append_reconstructed(f"{lazy}from {dots}{imp_name} import {inames}")
            elif isinstance(val, tuple) and len(val) >= 2 and val[0] in ("func", "class"):
                self._append_reconstructed(str(val[1]), indent_multiline=True)
                if self.indent_level == 0:
                    self.reconstructed.append("")
            elif name == "__doc__" and instr.offset in self.doc.class_doc_store_offsets:
                self._emit_docstring(self.doc.class_doc_store_offsets[instr.offset])
            elif val == name:
                pass  # suppress redundant x = x
            else:
                self._emit_assignment(name, val)

    def _op_store_attr(self, instr: BytecodeInstruction):
        opname = instr.opname
        if len(self.stack) >= 2:
            obj = self.stack.pop()
            val = self.stack.pop()
            self._emit_assignment(f"{obj}.{instr.argval}", val)

        # STORE_SUBSCR (x[key] = val)

    @staticmethod
    def _is_name_literal(text: Any) -> bool:
        """True for the source of a string literal that is an identifier ('x')."""
        try:
            value = ast.literal_eval(str(text))
        except (ValueError, SyntaxError):
            return False
        return isinstance(value, str) and value.isidentifier() and not keyword.iskeyword(value)

    def _op_store_subscr(self, instr: BytecodeInstruction):
        opname = instr.opname
        if len(self.stack) >= 3:
            key = self.stack.pop()
            container = self.stack.pop()
            val = self.stack.pop()
            text = self._annotation_text(container, key, val)
            if text is not None:
                self._emit_annotation(ast.literal_eval(str(key)), text)
                return
            self._emit_assignment(f"{self._receiver(container)}[{key}]", val)

    def _annotation_text(self, container: Any, key: Any, val: Any) -> Optional[str]:
        """The annotation ``name: text`` a store into ``__annotations__`` stands for, else None.

        Module and class bodies of 3.9 to 3.13 record ``name: annotation`` as
        ``__annotations__['name'] = annotation``. A function has no such body (there it is an
        ordinary dict), and 3.14 records annotations lazily, except under
        ``from __future__ import annotations``, where every annotation is stored as a string
        constant; any other value there is an explicit write that must keep running.
        """
        flags = self.code_obj.co_flags
        future = bool(flags & 0x1000000)  # CO_FUTURE_ANNOTATIONS
        if (str(container) != "__annotations__" or not self._is_name_literal(key) or flags & 0x1
                or (self._supports("lazy_annotations") and not future)):
            return None
        text = str(val)
        if not future:
            return text
        try:
            stored = ast.literal_eval(text)
            if isinstance(stored, str):
                ast.parse(stored, mode="eval")  # an annotation is an expression
                return stored
        except (ValueError, SyntaxError):
            pass
        return None

        # ── imports ────────────────────────────────────────────────────

    def _op_import_name(self, instr: BytecodeInstruction):
        opname = instr.opname
        # PEP 810: IMPORT_NAME's arg packs the name index above two flag bits.
        # Bit 0 is the `lazy` keyword; bit 1 marks an import that is always eager
        # (inside a function/class/try, or a star import) and needs no syntax.
        lazy = bool(self._supports("lazy_import_flag")
                    and instr.arg is not None and instr.arg & 3 == 1)
        if len(self.stack) >= 2:
            fromlist = self.stack.pop()
            level = self.stack.pop()
            # the last element is the from-import statement group: a mutable
            # [row] shared by its IMPORT_FROM markers (see _store_marker)
            self.stack.append(("import", instr.argval, fromlist, level, lazy, [None]))

    def _op_import_from(self, instr: BytecodeInstruction):
        """
        Emit a `from <module> import <name>` statement when pairing an IMPORT_FROM with a prior IMPORT_NAME tuple on the stack.

        If the top-of-stack is the import sentinel tuple produced by IMPORT_NAME (("import", module, fromlist, level)), this emits a corresponding `from ... import <name>` line (respecting relative import `level`) and pushes a sentinel `("_from_import_done", name)` so a subsequent STORE_* does not re-emit the symbol. Otherwise, pushes the import name value from `instr.argval` onto the expression stack for later use.

        Parameters:
            instr (BytecodeInstruction): The IMPORT_FROM instruction being processed; `instr.argval` is the imported symbol name.
        """
        opname = instr.opname
        # TOS is the ("import", module, fromlist, level, lazy, group) tuple from IMPORT_NAME.
        # Emit `from module import name` immediately and leave the module tuple
        # on the stack (POP_TOP will clean it up after all IMPORT_FROM/STORE
        # pairs are done).
        if self.stack and isinstance(self.stack[-1], tuple) and self.stack[-1][0] == "import":
            imp_tuple = self.stack[-1]
            mod_name = str(imp_tuple[1])
            level = imp_tuple[3]
            lazy = "lazy " if imp_tuple[4] else ""
            dots = '.' * int(level) if level and int(level) > 0 else ''
            sym = str(instr.argval)
            if str(imp_tuple[2]) == "None":
                # `import a.b as c`: IMPORT_FROM walks down the dotted name. The module is
                # what ends up bound, so mark it once and keep the marker through the walk.
                self.stack.append(("_import_as", mod_name, 0, imp_tuple[4]))
                return
            # The STORE that follows names the symbol (`as` when it differs): it emits the line.
            self.stack.append(("_from_import_done", sym,
                               f"{lazy}from {dots}{mod_name} import {sym}", imp_tuple[5]))
        elif self.stack and isinstance(self.stack[-1], tuple) and self.stack[-1][0] == "_import_as":
            self.stack.append(self.stack[-1])
        else:
            self.stack.append(instr.argval)

    def _op_unpack_sequence(self, instr: BytecodeInstruction):
        # UNPACK_SEQUENCE N / UNPACK_EX followed by its targets (STORE_* or nested
        # unpackings) is a tuple-unpacking assignment: (a, b), *c = expr.
        shape = _unpack_shape(instr)
        n = shape[0] if shape is not None else 0
        if n < 1:
            return
        unpack_idx = self.pc - 1
        if (unpack_idx < 0 or unpack_idx >= len(self.instructions)
                or self.instructions[unpack_idx] is not instr):
            unpack_idx = next(
                (i for i, ins in enumerate(self.instructions) if ins is instr), -1
            )
        if unpack_idx < 0:
            return
        pending: List[str] = []
        parsed = self._parse_store_target(self.instructions, unpack_idx, pending)
        targets = None
        next_pc = self.pc
        if parsed is not None and not pending:
            targets, next_pc = [parsed[0]], parsed[2]

        if targets is not None and self.stack:
            value = self.stack.pop()
            self._emit_assignment(targets[0], value)
            self.pc = next_pc
        elif self.stack:
            # Fallback for complex un-matched structures:
            # discrete indexed extraction from the stack value
            val = self.stack.pop()
            val_str = str(val)
            if isinstance(val, _ChainedValue):
                # the other targets read the value too: bind it once, before it is taken apart
                val.alias = self._fresh_accum_name("_chain")
                row = val.row
                if row is not None and self.reconstructed[row].endswith(f" = {val_str}"):
                    # an earlier store already wrote the value: name it in that same statement
                    line = self.reconstructed[row]
                    body = line.lstrip()
                    self.reconstructed[row] = f"{line[:len(line) - len(body)]}{val.alias} = {body}"
                else:
                    self._append_reconstructed(f"{val.alias} = {val_str}")
                val_str = val.alias
            # Push discrete accessors onto the stack for subsequent STORE_*
            # to consume.  Since STOREs are processed sequentially, we push
            # item[n-1], then item[n-2], ..., item[0] so that the stack
            # serves them up in 0..n-1 order.
            if instr.opname == "UNPACK_EX" and isinstance(instr.arg, int):
                # Unpack once, natively, into fresh temporaries and let the stores
                # that follow read those.  Python itself then consumes an iterator
                # a single time, builds the starred list, and raises the same
                # ValueError on too few values, without the generated code looking
                # up list, getattr or ValueError in a scope that may rebind them.
                # Every temporary is unique, so a nested unpacking cannot overwrite
                # the sequence its enclosing unpacking still has to read.
                before, after = instr.arg & 0xFF, instr.arg >> 8
                head = [self._fresh_accum_name("_unpack") for _ in range(before)]
                star = self._fresh_accum_name("_unpack")
                tail = [self._fresh_accum_name("_unpack") for _ in range(after)]
                lhs = ", ".join([*head, f"*{star}", *tail])
                if not head and not tail:
                    lhs += ","  # a lone starred target needs its trailing comma
                self._append_reconstructed(f"{lhs} = {val_str}")
                accessors = [*head, star, *tail]
            else:
                # The same for a plain unpacking whose targets cannot be written inline (an
                # attribute or a subscript among them): unpack once into temporaries, so an
                # iterator works, the value is evaluated once and a wrong count raises the
                # ValueError of the original instead of an IndexError or nothing at all.
                accessors = [self._fresh_accum_name("_unpack") for _ in range(n)]
                self._append_reconstructed(f"{', '.join(accessors)}{',' if n == 1 else ''} = {val_str}")
            self.stack.extend(reversed([_UnpackAccessor(a) for a in accessors]))
            self._unpack_groups.append(list(accessors))

        # ── subscript / attr ───────────────────────────────────────────

    def _op_binary_subscr(self, instr: BytecodeInstruction):
        """
        Constructs a subscription expression from the top two stack entries and pushes the resulting string back onto the expression stack.

        Pops the subscript expression and the container expression (if available), formats them as "container[subscript]", and appends that string to self.stack. If there are fewer than two items on the stack, no change is made.

        Parameters:
            instr (BytecodeInstruction): The bytecode instruction being handled; provided for context but not otherwise inspected by this handler.
        """
        opname = instr.opname
        if len(self.stack) >= 2:
            sub = self.stack.pop()
            container = self.stack.pop()
            self.stack.append(with_unknown_origin(f"{self._receiver(container)}[{sub}]", container, sub))

        # ── exceptions ─────────────────────────────────────────────────

    def _close_clause_after_raise(self, instr: BytecodeInstruction) -> None:
        """
        End the except clause a `raise` ends, when it is the last one (3.10, 3.11; #344).

        A clause that ends in `raise` has no POP_EXCEPT and no jump to the code after the statement, so nothing closed
        it and that code was written inside it. The last clause is followed by the re-raise of an exception no clause
        matched (`RERAISE 0`) or, with a bare clause last, by the clean-up handler.
        """
        if not self.emit.except_header_indents or self.indent_level != self.emit.except_header_indents[-1] + 1:
            return
        ahead = self.pc
        while ahead < len(self.instructions) and self.instructions[ahead].opname in _FILLER_OPS:
            ahead += 1
        ahead += self._is_as_name_cleanup(ahead, self.emit.exc_bound_names)    # (`e = None; del e` of an `as` name)
        following = self.instructions[ahead] if ahead < len(self.instructions) else None
        if following is not None and (following.opname == "RERAISE" or (following.opname == "COPY" and following.arg == 3)):
            self.prescan.handler_return_close.add(instr.offset)

    def _op_raise_varargs(self, instr: BytecodeInstruction):
        opname = instr.opname
        num = int(instr.arg) if instr.arg is not None else 0
        def _pop_exc_val():
            if not self.stack: return "Exception"
            v = self.stack.pop()
            # Sentinels skipped only on 3.11+
            if self._supports("null_sentinels"):
                while self._is_null_sentinel(v) and self.stack:
                    v = self.stack.pop()
            return v

        if num == 2:
            cause = _pop_exc_val()
            exc = _pop_exc_val()
            self._append_reconstructed(f"raise {exc} from {cause}")
        elif num == 1:
            val = _pop_exc_val()
            self._append_reconstructed(f"raise {val}")
        else:
            self._append_reconstructed("raise")
        self._close_clause_after_raise(instr)

        # try/except/finally structural blocks.
        # Modern CPython (3.11+) exception handling structure:
        #   first:     NOP                         ← try body start marker
        #   ...        <try body instructions>
        #              RETURN_CONST None            ← normal exit (suppress)
        #   >> N:      PUSH_EXC_INFO               ← except-handler entry
        #              LOAD_NAME <ExcType>
        #              CHECK_EXC_MATCH
        #              POP_JUMP_IF_FALSE → reraise
        #              STORE_NAME e                 ← 'as e' binding
        #              <handler body>
        #              POP_EXCEPT
        #              LOAD_CONST None; STORE_NAME e; DELETE_NAME e  ← cleanup
        #              JUMP_BACKWARD / RETURN_CONST None
        #   >> reraise: RERAISE ...
        #   >> M:      PUSH_EXC_INFO               ← finally-handler entry
        #              <finally body>
        #              RERAISE 0

    def _prescan_bare_clauses(self) -> None:
        """
        Find the bare ``except:`` clauses that follow a typed one (#342).

        A clause that tests the exception type jumps to the next clause when the type does not match. A bare
        clause has no test, so nothing names it: the code at that jump target is three ``POP_TOP`` (3.9) or
        one (3.11+) that drop the exception, followed by the clause body. The first clause of a ``try`` is
        recognised from its ``PUSH_EXC_INFO`` or ``DUP_TOP``; this finds the others and records the
        ``POP_TOP`` that opens each.
        """
        self.prescan.bare_clause_entries.clear()
        instrs = self.instructions
        by_offset = {ins.offset: k for k, ins in enumerate(instrs)}
        for k, ins in enumerate(instrs):
            if ins.opname == "JUMP_IF_NOT_EXC_MATCH":
                pops = 3          # 3.9: the type, the value and the traceback
            elif ins.opname.startswith("POP_JUMP") and ins.opname.endswith("_IF_FALSE"):
                before = k - 1
                while before >= 0 and instrs[before].opname in _FILLER_OPS:
                    before -= 1
                if before < 0 or instrs[before].opname != "CHECK_EXC_MATCH":
                    continue
                pops = 1          # 3.11+: the exception
            else:
                continue
            target = by_offset.get(self._get_jump_target(ins))
            if target is not None and all(
                    x.opname == "POP_TOP" for x in instrs[target:target + pops]) and len(instrs[target:target + pops]) == pops:
                self.prescan.bare_clause_entries.add(instrs[target].offset)

    def _reopen_except_header(self, offset: int) -> None:
        """
        Put the indent back at the ``except`` headers of the try whose handler code is at *offset*.

        A later clause of the same try (``except A: ... except B:``) shares the first clause's exception
        clean-up handler. When the previous clause already closed (it ended in ``return``, say), reopen at
        that try's header indent. A multi-clause chain also needs the reset when the first clause
        incremented the indent and the next test fires without a new ``PUSH_EXC_INFO``.
        """
        header = self.prescan.header_indent_by_cleanup.get(self._handler_cleanup_target(offset))
        if header is not None and (not self.emit.except_header_indents or self.emit.except_header_indents[-1] != header):
            self.emit.except_header_indents.append(header)
        if self.emit.except_header_indents:
            self.indent_level = self.emit.except_header_indents[-1]

    def _open_bare_clause_311(self, instr: BytecodeInstruction) -> None:
        """The ``POP_TOP`` that opens a bare ``except:`` clause after a typed one (3.11+)."""
        if self.stack and str(self.stack[-1]) in ("_exc_info", "_exc_match", "_exc"):
            self.stack.pop()
        self._reopen_except_header(instr.offset)
        self._append_reconstructed("except:")
        self.indent_level += 1

    def _op_push_exc_info(self, instr: BytecodeInstruction):
        opname = instr.opname
        # Silently suppress re-raise wrappers and with-exit handlers
        if instr.offset in self.prescan.suppress_push_exc_offsets:
            return

        # Close try body block if tracked
        if self.blocks and self.blocks[-1][1] == "try_body":
            self.blocks.pop()
            self.indent_level -= 1

        # Record the indent at which except headers should be emitted
        indent = self.emit.pei_indents.get(instr.offset, self.indent_level)
        self.emit.except_header_indents.append(indent)
        cleanup = self._handler_cleanup_target(instr.offset)
        if cleanup is not None:
            self.prescan.header_indent_by_cleanup[cleanup] = indent
        # Peek: is there a LOAD + CHECK_EXC_MATCH coming?
        look = self.pc
        while look < len(self.instructions) and self.instructions[look].opname in (
            "RESUME", "NOP", "CACHE", "NOT_TAKEN"
        ):
            look += 1
        if look < len(self.instructions) and self.instructions[look].opname in (
            "LOAD_NAME", "LOAD_GLOBAL", "LOAD_FAST", "LOAD_DEREF", "PUSH_NULL"
        ):
            self.stack.append("_exc_info")
            return  # defer header to CHECK_EXC_MATCH
        # A type expression that does not start with a load (`except (0, E)[1]:`)
        # is still a typed clause: defer when the expression ends at its match.
        end = look
        while end < len(self.instructions) and self.instructions[end].opname in _EXC_TYPE_EXPR_OPS:
            end += 1
        if look < end < len(self.instructions) and self.instructions[end].opname in (
                "CHECK_EXC_MATCH", "JUMP_IF_NOT_EXC_MATCH"):
            self.stack.append("_exc_info")
            return  # defer header to the match
        # Bare except (no type check)
        self.indent_level = indent
        self._append_reconstructed("except:")
        self.indent_level += 1

    def _op_check_exc_match(self, instr: BytecodeInstruction):
        opname = instr.opname
        exc_type = self._pop()
        if self.stack and str(self.stack[-1]) == "_exc_info":
            self.stack.pop()
        # Reset indent to the except-header level (handles multi-except chains
        # where the first handler incremented indent but the second check fires
        # without a new PUSH_EXC_INFO reset).
        # A later clause of the same try (`except A: ... except B:`) shares the first
        # clause's exception clean-up handler. When the previous clause already closed
        # (it ended in `return`, say), reopen at that try's header indent.
        self._reopen_except_header(instr.offset)
        # Peek ahead from the current position to find the optional
        # STORE_NAME / STORE_FAST that binds the 'as varname' in except.
        # The bytecode varies by version:
        #   3.12: POP_JUMP_IF_FALSE -> STORE_NAME e
        #   3.14: POP_JUMP_IF_FALSE -> POP_TOP -> STORE_NAME e
        #         (may include additional CACHE or other slots)
        # Strategy: skip forward through "harmless" single-cycle opcodes
        # (POP_JUMP_IF_*, POP_TOP, CACHE, NOP, COPY, RESUME) until we
        # either find a STORE or hit something that clearly belongs to
        # the handler body (a LOAD, BINARY, COMPARE, RETURN, RERAISE...).
        # The window is capped at 10 instructions to prevent runaway.
        # Scan forward from the current PC to find the optional
        # STORE_NAME / STORE_FAST that binds 'as varname' in except.
        # The binding zone varies by Python version:
        #   3.12 no-as:  POP_JUMP_IF_FALSE -> POP_TOP    -> LOAD_CONST  -> body
        #   3.12 as-e:   POP_JUMP_IF_FALSE -> STORE_NAME e -> body
        #   3.14 no-as:  POP_JUMP_IF_FALSE -> POP_TOP    -> LOAD_CONST  -> body
        #   3.14 as-e:   POP_JUMP_IF_FALSE -> POP_TOP    -> STORE_NAME e -> body
        # The correct discriminator is NOT "POP_TOP = no binding".
        # On 3.14, POP_TOP appears in BOTH cases (it pops the exc_type from
        # the CHECK_EXC_MATCH result). The real signal is whether STORE_NAME
        # appears before any LOAD_* or other body-start instruction.
        # Rules:
        #  1. Skip POP_JUMP_IF_* opcodes (the type-match conditional gate)
        #  2. Skip POP_TOP, CACHE, NOP, RESUME, COPY (neutral in all versions)
        #  3. If STORE_NAME / STORE_FAST found -> that IS the 'as e' binding
        #  4. Stop (no binding) at: any LOAD_*, RERAISE, RETURN_*, JUMP_*,
        #     or a jump-target boundary (entered a new block)
        #  5. Cap at 8 steps

        as_name = None
        look = self.pc
        # Step 1: skip conditional jumps
        while (look < len(self.instructions)
               and self.instructions[look].opname.startswith("POP_JUMP") and "_IF_" in self.instructions[look].opname):
            look += 1
        # Steps 2-5: scan binding zone
        for _ in range(8):
            if look >= len(self.instructions):
                break
            ins_l = self.instructions[look]
            op = ins_l.opname
            # Step 3: found the 'as e' binding
            # (STORE_DEREF when a closure captures the name, STORE_GLOBAL under `global`)
            if op in ("STORE_NAME", "STORE_FAST", "STORE_DEREF", "STORE_GLOBAL"):
                as_name = str(ins_l.argval)
                self.emit.exc_as_store_offset = ins_l.offset
                self._record_exc_cleanup_offsets(look, as_name)
                self.emit.exc_bound_names.add(as_name)
                break
            # Step 4: definitively in handler body — no binding
            if op in _IS_COMP_GEN_STOP or self._is_backward_jump(op):
                break
            # Step 4: new block boundary — no binding
            if ins_l.is_jump_target:
                break
            # Step 2: neutral opcode — skip past it
            if op in _IS_COMP_GEN_SKIP:
                look += 1
                continue
            # Unknown opcode — stop safely
            break
        if as_name is None:
            self.emit.exc_as_store_offset = -1
        if as_name:
            self._append_reconstructed(f"except {exc_type} as {as_name}:")
        else:
            self._append_reconstructed(f"except {exc_type}:")
        self.indent_level += 1
        # sentinel: suppresses the POP_JUMP_IF_FALSE that follows from
        # opening a spurious nested 'if' block
        self.stack.append("_exc_match")

    def _exit_ends_an_if(self, index: int, instr: BytecodeInstruction) -> bool:
        """True if a conditional jump before *instr* lands on the instruction at *index*: the `break` or `continue` ends an `if` of the
        except clause, which goes on with the code at *index*."""
        if index >= len(self.instructions):
            return False
        landing = self.instructions[index].offset
        for x in self.instructions:
            if "POP_JUMP" not in x.opname or x.offset >= instr.offset or self._get_jump_target(x) != landing:
                continue
            if x.offset in self.prescan.while_header_targets.values():
                continue  # the loop guard leaving the loop, not an `if` of the clause
            before = [y for y in self.instructions if y.offset < x.offset and y.opname not in _WHILE_TRIVIAL_OPS]
            if before and before[-1].opname == "CHECK_EXC_MATCH":
                continue  # the clause test jumping to the re-raise, not clause code
            return True
        return False

    def _op_cleanup(self, instr: BytecodeInstruction):
        opname = instr.opname
        # POP_EXCEPT for try/except cleanup.
        # In newer Python (3.11+), the POP_EXCEPT is often immediately followed
        # by a JUMP_BACKWARD (continue) or JUMP_FORWARD (end of try/except).
        # To avoid emitting a premature 'pass' or popping indentation before
        # the 'continue' is rendered, we check if the next instruction is a
        # jump that will be handled by our special logic.
        if opname == "POP_EXCEPT" and self._is_exception_cleanup():
            return  # `COPY 3; POP_EXCEPT; RERAISE 1`: the unwinding path, not the end of a clause
        if opname == "POP_EXCEPT" and self._is_cleanup_under_with():
            return      # (3.12+: the unwinding path of a clause inside a `with` must not close the `with`'s header)
        if opname == "POP_EXCEPT" and self._is_cleanup_inside_clause():
            return      # (3.12+: the unwinding path of a try inside a clause must not close the clause around it)
        if opname == "POP_EXCEPT" and self.emit.except_header_indents:
            next_is_handler_jump = False
            ahead = self.pc
            # `e = None; del e` for an `as` name sits between POP_EXCEPT and the jump
            ahead += self._is_as_name_cleanup(ahead, self.emit.exc_bound_names)
            # (the exit call of an enclosing `with`, hidden, sits between a `continue` and its clause)
            while (ahead < len(self.instructions)
                   and self.instructions[ahead].offset in self.prescan.with_exit_suppress_offsets):
                ahead += 1
            if (ahead + 1 < len(self.instructions) and self.instructions[ahead].opname == "POP_TOP"
                    and self.instructions[ahead + 1].opname in ("JUMP_FORWARD", "JUMP_ABSOLUTE", "JUMP_BACKWARD")):
                # `break`: the loop's iterator is dropped before the jump to the code after the loop
                self._append_reconstructed("break")
                self.pc = ahead + 2
                if not self._exit_ends_an_if(ahead + 2, instr):
                    self._close_except_clause()
                return
            if ahead < len(self.instructions):
                nxt = self.instructions[ahead]
                if nxt.offset in self.prescan.exc_handler_jump_offsets:
                    next_is_handler_jump = True

            if not next_is_handler_jump and not self._defer_close_to_handler_return():
                self._close_except_clause()
        pass  # cleanup suppression (_exc_cleanup_name) stays active until DELETE_NAME fires

    def _is_cleanup_inside_clause(self) -> bool:
        """True when the POP_EXCEPT being handled is the unwinding path (`COPY 3; POP_EXCEPT; RERAISE 1`, 3.12+) of a try that
        lies inside an except clause with a later clause after it: the clause must stay open for the code that follows
        the inner statement, and the later clause is written after that.

        (In the last clause the code after the outer statement is shared, so closing there is right --
        unless clause code follows the inner statement, which the covering entry's range then
        extends over: closing would dedent that code out of the clause, and out of the
        function when a loop block then closes too (#451).)
        """
        k = self.pc - 1
        instrs = self.instructions
        if not (self._supports("cold_handlers") and 0 < k < len(instrs) - 1
                and instrs[k - 1].opname == "COPY" and instrs[k + 1].opname == "RERAISE"):
            return False
        own = instrs[k - 1].offset
        entries = self._exception_entries() or []
        covering = [e for e in entries if e.lasti and e.start <= own < e.end and e.target != own]
        if not covering:
            return False
        outer_cleanup = min(covering, key=lambda e: e.end - e.start).target
        if any(e.end > own + 6 for e in covering):
            return True
        # (a later clause is a typed one, which tests the exception, or a bare `except:`)
        later = [ins.offset for ins in instrs if ins.opname == "CHECK_EXC_MATCH" and ins.offset > own]
        later += [off for off in self.prescan.bare_clause_entries if off > own]
        return any(self._handler_cleanup_target(off) == outer_cleanup for off in later)

    def _is_cleanup_under_with(self) -> bool:
        """
        True when the POP_EXCEPT being handled is the unwinding path of a clause (`COPY 3; POP_EXCEPT; RERAISE 1`, 3.12+)
        and the innermost recorded header is the one a `with` made: the clause's own header is gone, so closing
        one more would end the `with`.
        """
        slots = self.emit.with_header_slots
        while slots and slots[-1] >= len(self.emit.except_header_indents):
            slots.pop()
        k = self.pc - 1
        instrs = self.instructions
        return (self._supports("cold_handlers") and bool(slots) and slots[-1] == len(self.emit.except_header_indents) - 1
                and 0 < k < len(instrs) - 1 and instrs[k - 1].opname == "COPY" and instrs[k + 1].opname == "RERAISE")

    def _is_exception_cleanup(self) -> bool:
        """True when the POP_EXCEPT being handled is that of a `COPY 3; POP_EXCEPT; RERAISE 1` clean-up handler (3.11)."""
        k = self.pc - 1  # index of *instr*
        instrs = self.instructions
        return (not self._supports("cold_handlers") and 0 < k < len(instrs) - 1 and instrs[k - 1].opname == "COPY" and instrs[k + 1].opname == "RERAISE")

    def _close_except_clause(self) -> None:
        """End the innermost except clause: give an empty one a `pass`, and dedent."""
        if not self.emit.except_header_indents:
            return
        last_idx = len(self.reconstructed) - 1
        while last_idx >= 0 and not self.reconstructed[last_idx].strip():
            last_idx -= 1
        if last_idx >= 0 and self.reconstructed[last_idx].strip().endswith(":"):
            self._append_reconstructed("pass")
        self.indent_level = self.emit.except_header_indents.pop()

    def _handler_cleanup_target(self, offset: int) -> Optional[int]:
        """
        The clean-up handler (``COPY 3; POP_EXCEPT; RERAISE 1``) that protects the
        handler code at *offset* (3.11+); every clause of one try statement shares it.
        """
        entries = self._exception_entries() or []
        hit = [e for e in entries if e.start <= offset < e.end and e.lasti]
        return min(hit, key=lambda e: e.end - e.start).target if hit else None

    def _is_as_name_cleanup(self, k: int, bound: set) -> int:
        """
        How many instructions of ``LOAD_CONST None; STORE name; DELETE name`` (the clean-up of an
        ``as`` name) start at *k*: that many (always 3), or 0 when they do not.
        """
        trio = self.instructions[k:k + _AS_CLEANUP_LENGTH]
        if len(trio) < _AS_CLEANUP_LENGTH or trio[0].opname != "LOAD_CONST" or trio[0].argval is not None:
            return 0
        store, delete = trio[1], trio[2]
        if (store.opname.startswith("STORE_") and delete.opname.startswith("DELETE_")
                and str(store.argval) in bound and delete.argval == store.argval):
            return _AS_CLEANUP_LENGTH
        return 0

    def _handler_exit_return(self, start: int) -> Optional[Tuple[int, int]]:
        """
        Find the `return` that ends an except clause, from the instruction after its
        POP_EXCEPT (#165).

        A `return` inside an except clause leaves the handler first: POP_EXCEPT, the
        clean-up of an ``as`` name (``LOAD_CONST None; STORE name; DELETE name``), and
        then the return. A value computed before the exit was moved below the exception
        (``ROT_FOUR``/``SWAP 2``) and is returned directly; otherwise the returned
        expression is computed here, as straight-line code. Code that any jump reaches,
        such as the statements after the try statement, is not part of the clause.

        Returns:
            ``(resume_index, return_index)``: where decompiling continues (past the
            clean-up) and the index of the RETURN instruction; or None.
        """
        instrs = self.instructions
        bound = self.emit.exc_bound_names
        k = start
        while k < len(instrs):
            op = instrs[k].opname
            if op in ("NOP", "CACHE", "POP_BLOCK") or instrs[k].offset in self.prescan.with_exit_suppress_offsets:
                k += 1   # (the exit call of an enclosing `with` is hidden)
            elif self._is_as_name_cleanup(k, bound):
                k += _AS_CLEANUP_LENGTH
            else:
                break
        # A `break` that the compiler replaced by a copy of the `return` after the loop drops the
        # loop's iterator first (POP_TOP), before the returned value is computed.
        shown = k - 1
        while shown > 0 and instrs[shown].offset in self.prescan.with_exit_suppress_offsets:
            shown -= 1
        if (0 < k < len(instrs) and instrs[k].opname == "POP_TOP"
                and instrs[shown].opname in ("POP_EXCEPT", *_AS_CLEANUP_OPS)):
            k += 1
        resume = k
        targets = {self._get_jump_target(x) for x in instrs if "JUMP" in x.opname or x.opname == "FOR_ITER"}
        placed = self.prescan.finally_body_suppress
        while k < len(instrs):
            ins = instrs[k]
            if ins.offset in placed or ins.offset in self.prescan.with_exit_suppress_offsets:
                k += 1  # the inline finally body on the way out, rendered by its finally:
                continue   # (or the exit call of an enclosing `with`, hidden)
            if ins.offset in targets or ins.is_jump_target:
                return None
            if ins.opname in ("RETURN_VALUE", "RETURN_CONST"):
                return resume, k
            if (ins.opname == "ROT_TWO" or (ins.opname == "SWAP" and ins.arg == 2)) \
                    and k + 1 < len(instrs) and instrs[k + 1].opname == "POP_TOP":
                k += 2  # returning from inside a loop drops its iterator
                continue
            if ("JUMP" in ins.opname or ins.opname.startswith(("STORE_", "DELETE_", "POP_", "RAISE", "RERAISE",
                                                                "SETUP_", "FOR_ITER", "YIELD", "SEND"))
                    or ins.opname in ("PUSH_EXC_INFO", "WITH_EXCEPT_START", "END_FOR")):
                return None
            k += 1
        return None

    def _defer_close_to_handler_return(self) -> bool:
        """
        At an except clause's POP_EXCEPT: when the clause ends in `return`, keep it open
        until that return has been emitted, so the return stays inside the clause
        instead of landing after the try statement (#165).

        Returns True only when it defers, and then it has moved ``self.pc`` past the
        handler's clean-up to the resume point; on False ``self.pc`` is unchanged.
        """
        found = self._handler_exit_return(self.pc)
        if found is None:
            return False
        resume, ret = found
        instrs = self.instructions
        body = [x for x in instrs[resume:ret] if x.opname not in ("NOP", "CACHE")]
        returns_none = (instrs[ret].opname == "RETURN_CONST" and instrs[ret].argval is None and not body) or (
            instrs[ret].opname == "RETURN_VALUE" and len(body) == 1
            and body[0].opname == "LOAD_CONST" and body[0].argval is None)
        if returns_none:
            # A bare `return` and the implicit return at the end of the function look
            # the same here (3.12+ copies the latter into the handler). Only the
            # explicit one starts a line of its own at the POP_EXCEPT.
            first = max(self.pc - 1, 0)
            while first > 0 and instrs[first - 1].opname in ("POP_BLOCK", "ROT_FOUR", "SWAP", "NOP"):
                first -= 1  # the exit's own instructions before POP_EXCEPT (3.9: POP_BLOCK)
            if not any(instrs[j].starts_line is not None for j in range(first, ret + 1)):
                return False
            self.prescan.explicit_returns.add(instrs[ret].offset)
        self.pc = resume
        if self.emit.except_header_indents and self.indent_level > self.emit.except_header_indents[-1] + 1:
            # The return sits in a block inside the clause (`if c: return x`); the
            # clause goes on after that block and closes at its own POP_EXCEPT.
            return True
        self.prescan.handler_return_close.add(instrs[ret].offset)
        return True

    def _op_setup_finally(self, instr: BytecodeInstruction):
        opname = instr.opname
        # Legacy 3.9/3.10 try/except via SETUP_* opcodes
        self._append_reconstructed("try:")
        self.indent_level += 1
        jump_target = self._get_jump_target(instr)
        if isinstance(jump_target, int):
            min_t = None
            for j_ins in self.instructions:
                if j_ins.offset >= instr.offset:
                    break
                # Only use FOR_ITER as definite loop boundaries;
                # conditional jumps inside outer except bodies are not loop limits.
                if j_ins.opname not in ("FOR_ITER",):
                    continue
                t = self._get_jump_target(j_ins)
                if t is not None and isinstance(t, int) and t > instr.offset:
                    if min_t is None or t < min_t:
                        min_t = t
            if min_t is not None and min_t < jump_target:
                jump_target = min_t
        self.blocks.append((jump_target, "try_body"))

    def _setup_with_target(self) -> Optional[str]:
        """The `as` target of a `with` (3.9/3.10) read from the stores that follow it, which are then consumed; None if it has none."""
        look = self.pc
        while look < len(self.instructions) and self.instructions[look].opname in _GENERIC_SKIP_OPS:
            look += 1
        if look >= len(self.instructions) or self.instructions[look].opname == "POP_TOP":
            return None
        if self.instructions[look].opname in ("STORE_FAST", "STORE_NAME", "STORE_GLOBAL"):
            self.pc = look + 1   # consume the STORE so it isn't processed again
            return str(self.instructions[look].argval)
        # an unpacking, an attribute or a subscript: `as (x, y)`, `as o.a`, `as d[k]` (#337)
        pending: List[str] = []
        parsed = self._parse_store_target(self.instructions, look, pending, members=True)
        if parsed is None or pending:
            return None
        self.pc = parsed[2]
        return f"({parsed[0]})" if "," in parsed[0] else parsed[0]

    def _op_setup_with(self, instr: BytecodeInstruction):
        opname = instr.opname
        ctx = self._pop()
        # Peek ahead for the STORE that binds the 'as' variable (3.9/3.10).
        # In 3.9 the instruction immediately after SETUP_WITH is always
        # STORE_FAST / STORE_NAME binding the __enter__() return value.
        as_var = self._setup_with_target()
        if as_var:
            self._append_reconstructed(f"with {ctx} as {as_var}:")
        else:
            self._append_reconstructed(f"with {ctx}:")
        self.indent_level += 1
        jump_target = self._get_jump_target(instr)
        self.blocks.append((jump_target, "with"))
        # In Python 3.9 the normal with-exit sequence immediately preceding the
        # exception handler looks like:
        #   LOAD_CONST None; DUP_TOP; DUP_TOP; CALL_FUNCTION 3; POP_TOP; JUMP_FORWARD
        # Suppress these so they don't produce spurious 'except:' / func() lines.
        t_idx = next(
            (i for i, x in enumerate(self.instructions) if x.offset == jump_target), -1
        )
        if t_idx > 0:
            j = t_idx - 1
            # Walk backwards to collect the with-exit epilogue block.
            # In Python 3.9, the epilogue always starts at POP_BLOCK:
            #   POP_BLOCK; LOAD_CONST None; DUP_TOP; DUP_TOP;
            #   CALL_FUNCTION 3; POP_TOP; JUMP_FORWARD
            # We must NOT walk past POP_BLOCK because any POP_TOP
            # before it belongs to the user's with-body (e.g. k.write(a)).
            suppress_start = None
            while j >= 0:
                op = self.instructions[j].opname
                if op in ("LOAD_CONST", "DUP_TOP", "CALL_FUNCTION",
                          "POP_TOP", "JUMP_FORWARD", "JUMP_ABSOLUTE"):
                    suppress_start = self.instructions[j].offset
                    j -= 1
                elif op == "POP_BLOCK":
                    # POP_BLOCK is the epilogue boundary; include it then stop.
                    suppress_start = self.instructions[j].offset
                    break
                else:
                    break
            if suppress_start is not None:
                _fb = self.prescan.finally_body_suppress
                # (the `then` branch's jump over its `else` is source structure: keep it)
                stop = t_idx - 1 if self._jumps_over_else_39(t_idx - 1, t_idx) else t_idx
                for k in range(j, stop):  # j is POP_BLOCK index now
                    op = self.instructions[k].opname
                    if op not in ("LOAD_CONST", "DUP_TOP", "CALL_FUNCTION",
                                  "POP_TOP", "JUMP_FORWARD", "JUMP_ABSOLUTE", "POP_BLOCK"):
                        break
                    _fb.add(self.instructions[k].offset)
                self.prescan.finally_body_suppress = _fb
            self._suppress_with_exits_39(instr.offset, t_idx)

    def _jumps_over_else_39(self, jump_idx: int, handler_idx: int) -> bool:
        """
        3.9/3.10: whether the jump closing a `with` body skips code that sits between
        the block's exit handler and its target: the `else` of an `if` whose `then`
        branch ends in the `with`. A plain `with` jumps to the code right after its
        handler.
        """
        instrs = self.instructions
        jump = instrs[jump_idx]
        target = self._get_jump_target(jump) if "JUMP" in jump.opname else None
        if not isinstance(target, int) or target <= jump.offset:
            return False
        end = next((n for n in range(handler_idx, len(instrs)) if instrs[n].opname == "POP_EXCEPT"), None)
        if end is None:
            return False
        end += 1
        if end < len(instrs) and instrs[end].opname == "POP_TOP":
            end += 1
        if end < len(instrs) and instrs[end].opname in ("JUMP_ABSOLUTE", "JUMP_FORWARD"):
            end += 1
        return end < len(instrs) and target > instrs[end].offset

    def _suppress_with_exits_39(self, setup_offset: int, handler_idx: int) -> None:
        """
        3.9/3.10: hide the `__exit__` calls the compiler inlines into a `with` body, and
        the exception handler that follows it.

        Every way out of the body (`return`, `break`, `continue`, falling off the end)
        is ``POP_BLOCK; [ROT_TWO;] LOAD_CONST None; DUP_TOP; DUP_TOP; CALL_FUNCTION 3;
        POP_TOP`` followed by the exit itself. Only the exit is source code. The handler
        (``WITH_EXCEPT_START ... POP_EXCEPT; POP_TOP`` and a jump back into the code
        after the block) runs only on exceptions and has no source of its own.
        """
        instrs = self.instructions
        setup_idx = next((k for k, x in enumerate(instrs) if x.offset == setup_offset), handler_idx)
        hidden = self.prescan.finally_body_suppress
        exit_call = ("LOAD_CONST", "DUP_TOP", "DUP_TOP", "CALL_FUNCTION", "POP_TOP")
        for k in range(setup_idx + 1, handler_idx):
            if instrs[k].opname != "POP_BLOCK":
                continue
            m = k + 1
            if m < len(instrs) and instrs[m].opname == "ROT_TWO":
                m += 1
            seq = instrs[m:m + len(exit_call)]
            if (tuple(x.opname for x in seq) == exit_call and seq[0].argval is None
                    and seq[3].arg == 3):
                end = m + len(exit_call)
                # A `return` in an except clause leaves the clause first (POP_EXCEPT), and the exit
                # function it leaves on the stack is dropped before the returned value is computed.
                # (a `break` also leaves one, but jumps right after it)
                if (instrs[k - 1].opname == "POP_EXCEPT" and end + 1 < len(instrs) and instrs[end].opname == "POP_TOP"
                        and "JUMP" not in instrs[end + 1].opname):
                    end += 1
                hidden.update(x.offset for x in instrs[k:end])
        if not 0 <= handler_idx < len(instrs) or instrs[handler_idx].opname != "WITH_EXCEPT_START":
            return
        end = next((n for n in range(handler_idx, len(instrs)) if instrs[n].opname == "POP_EXCEPT"), None)
        if end is None:
            return
        end += 1  # the POP_TOP that drops the exit function
        if end < len(instrs) and instrs[end].opname == "POP_TOP":
            end += 1
        if (end < len(instrs) and instrs[end].opname in ("JUMP_ABSOLUTE", "JUMP_FORWARD")
                and not instrs[end].is_jump_target):
            end += 1  # the handler's own jump back to the code after the block
        hidden.update(x.offset for x in instrs[handler_idx:end])

    def _placeholder_target(self) -> str:
        """`` as _item`` for a `with` whose target is stored by the instructions that follow (they take the item from it)."""
        name = self._loop_placeholder()
        self.stack.append(name)
        return f" as {name}"

    def _stores_into_attribute_or_subscript(self, index: int) -> bool:
        """
        True if the instructions from *index* load an object (and a key, or the two ends of a slice) and store the
        value on the stack into it: the target of ``with cm as obj.attr:`` or ``with cm as obj[key]:``. A statement
        that only starts there loads its value first, so the loads before the store are one (attribute), two
        (subscript) or three (slice) in number.
        """
        instrs = self.instructions
        loads = 0
        for ins in instrs[index:index + 12]:
            if ins.opname in _GENERIC_SKIP_OPS:
                continue
            if ins.opname in ("LOAD_FAST", "LOAD_NAME", "LOAD_GLOBAL", "LOAD_DEREF", "LOAD_CONST", "LOAD_SMALL_INT",
                              "LOAD_FAST_BORROW", "LOAD_CONST_BORROW"):
                loads += 1
            elif ins.opname in ("LOAD_FAST_LOAD_FAST", "LOAD_FAST_BORROW_LOAD_FAST_BORROW"):
                loads += 2
            elif ins.opname == "BUILD_SLICE" and isinstance(ins.arg, int) and loads >= ins.arg:
                loads -= ins.arg - 1    # the key of a subscript that is a slice: `o[a:b]` before 3.12
            elif ins.opname != "LOAD_ATTR" or (self._supports("load_attr_method_flag") and (ins.arg or 0) & 1):
                # (before 3.12 the argument of LOAD_ATTR is only the name, not a method flag)
                return ((ins.opname == "STORE_ATTR" and loads == 1) or (ins.opname == "STORE_SUBSCR" and loads == 2)
                        or (ins.opname == "STORE_SLICE" and loads == 3))
        return False

    def _op_before_with(self, instr: BytecodeInstruction):
        opname = instr.opname
        # BEFORE_WITH — Python 3.11+ context-manager entry opcode.
        # At this point TOS is the context manager object (result of CALL).
        # BEFORE_WITH calls __enter__(), pushes the __exit__ callable, and
        # leaves the __enter__ return value on top of the stack.
        # The STORE_FAST / STORE_NAME that immediately follows binds the
        # 'as' variable.
        ctx = self._pop()
        # Peek ahead for the STORE that binds the 'as' variable name.
        as_var = None
        look = self.pc
        while look < len(self.instructions) and self.instructions[look].opname in _GENERIC_SKIP_OPS:
            look += 1
        if look < len(self.instructions) and self.instructions[look].opname in (
            "STORE_FAST", "STORE_NAME", "STORE_GLOBAL", "STORE_DEREF", "UNPACK_SEQUENCE", "UNPACK_EX",
            "STORE_ATTR", "STORE_SUBSCR"
        ) or self._stores_into_attribute_or_subscript(look):
            # (a name, a captured name, an unpacking, an attribute or a subscript: `as x`, `as (x, y)`, `as o.a`)
            pending: List[str] = []
            parsed = self._parse_store_target(self.instructions, look, pending, members=True)
            if parsed is not None and not pending:
                as_var = f"({parsed[0]})" if "," in parsed[0] else parsed[0]
                # Advance pc past the target so it is not processed again
                self.pc = parsed[2]
            else:
                # a target that cannot be read as one: the stores that follow take the item from a name
                as_var = self._loop_placeholder()
                self.stack.append(as_var)
        keyword = "async with" if instr.offset in self._async_with_offsets else "with"
        if as_var:
            self._append_reconstructed(f"{keyword} {ctx} as {as_var}:")
        else:
            self._append_reconstructed(f"{keyword} {ctx}:")
        self.indent_level += 1
        # Find the PUSH_EXC_INFO that guards this with-block's exit handler
        # and record it as the block boundary so we can de-indent properly.
        # The with-handler PUSH_EXC_INFO is the one with the highest offset
        # (the __exit__ call handler, at the very end of the function).
        with_exc_offsets = [
            ins.offset for ins in self.instructions
            if ins.opname == "PUSH_EXC_INFO"
            and ins.offset > instr.offset
            # The with-exit PUSH_EXC_INFO is NOT in _finally_push_offsets
            # (it handles the __exit__ call, not user finally: code).
        ]
        body_end = self.prescan.with_body_end.get(self.instructions[self.pc].offset) if self.pc < len(self.instructions) else None
        if body_end is None and self.pc > 0:
            body_end = self.prescan.with_body_end.get(self.instructions[self.pc - 1].offset)
        if body_end is not None:
            self.blocks.append((body_end, "with"))
        elif with_exc_offsets:
            # Use the last (highest-offset) PUSH_EXC_INFO — that is the one
            # that handles the __exit__ on exceptional exit from the with body.
            self.blocks.append((max(with_exc_offsets), "with"))
        # Also record the indent level so finally: de-indents correctly
        self.emit.except_header_indents.append(self.indent_level - 1)
        self.emit.with_header_slots.append(len(self.emit.except_header_indents) - 1)

    def _op_with_except_start(self, instr: BytecodeInstruction):
        opname = instr.opname

        # ── functions ──────────────────────────────────────────────────

    def _op_make_function(self, instr: BytecodeInstruction):
        opname = instr.opname
        # Stack layout at MAKE_FUNCTION (TOS = top):
        #   TOS:   code object  (always present)
        #   TOS-1: name string  (Python <= 3.10 only; 3.11+ removed it)
        #   then below, depending on flags bitmask (arg):
        #     0x01  positional defaults tuple
        #     0x02  kwonly defaults dict
        #     0x04  annotations dict
        #     0x08  closure freevars tuple
        flags = int(instr.arg) if instr.arg is not None else 0

        # 1. Pop code object (always TOS)
        code_obj_val = None
        if self.stack and isinstance(self.stack[-1], tuple) and self.stack[-1][0] == "code":
            code_obj_val = self.stack.pop()
        elif len(self.stack) >= 2:
            # Older Python: name string is TOS, code object below
            self.stack.pop()  # discard name string
            if self.stack and isinstance(self.stack[-1], tuple) and self.stack[-1][0] == "code":
                code_obj_val = self.stack.pop()

        # 2. Pop optional flag items that were pushed below the code object
        #    (in CPython they are pushed in order: defaults, kw_defaults,
        #     annotations, closure — so TOS after code removal is closure
        #     if 0x08 set, then annotations if 0x04, etc.)
        closure = str(self.stack.pop()) if (flags & 0x08) and self.stack else None
        annots = str(self.stack.pop()) if (flags & 0x04) and self.stack else None
        kw_defs = str(self.stack.pop()) if (flags & 0x02) and self.stack else None
        defaults = self.stack.pop() if (flags & 0x01) and self.stack else None

        if code_obj_val is not None and isinstance(code_obj_val, tuple) and code_obj_val[0] == "code":
            inner_code = code_obj_val[1]
            if inner_code.co_name == "__annotate__":
                found = self._parse_annotate_code(inner_code)
                if found is not None:
                    self.stack.append(("_annotate", found))
                    return
            positional = list(inner_code.co_varnames[: inner_code.co_argcount])

            # CO_VARARGS (0x04): function accepts *args — stored in
            # co_varnames[co_argcount] (after all positional params).
            _CO_VARARGS = 0x04
            _CO_VARKEYWORDS = 0x08
            has_varargs = bool(inner_code.co_flags & _CO_VARARGS)
            has_varkw = bool(inner_code.co_flags & _CO_VARKEYWORDS)
            # Index of *args and **kwargs names in co_varnames:
            varargs_idx = inner_code.co_argcount + inner_code.co_kwonlyargcount
            varkw_idx = inner_code.co_argcount + inner_code.co_kwonlyargcount + int(has_varargs)
            varargs_name = (
                "*" + inner_code.co_varnames[varargs_idx]
                if has_varargs and varargs_idx < len(inner_code.co_varnames)
                else None
            )
            varkw_name = (
                "**" + inner_code.co_varnames[varkw_idx]
                if has_varkw and varkw_idx < len(inner_code.co_varnames)
                else None
            )

            # Extract keyword-only parameters
            kwonly_params = []
            if inner_code.co_kwonlyargcount > 0:
                kwonly_start = inner_code.co_argcount
                kwonly_end = inner_code.co_argcount + inner_code.co_kwonlyargcount
                kwonly_names = list(inner_code.co_varnames[kwonly_start:kwonly_end])

                kwonly_params = kwonly_names

            # Combine positional, keyword-only, *args, and **kwargs
            params = positional.copy()

            # Position-only arguments marker (/)
            # inner_code.co_posonlyargcount exists in Python 3.8+
            posonly_count = getattr(inner_code, "co_posonlyargcount", 0)
            if posonly_count > 0:
                params.insert(posonly_count, "/")

            if varargs_name:
                params.append(varargs_name)
            if kwonly_params:
                # If there's no *args but we have kw-only, insert bare '*' separator
                if not varargs_name:
                    params.append("*")
                params.extend(kwonly_params)
            if varkw_name:
                params.append(varkw_name)

            dec_class = _pick_decompiler_class(self)
            dec = dec_class(inner_code, indent_level=1, beautification_level=self.beautification_level, target_version=self.target_version)
            self._share_diagnostics_with(dec)
            dec._enclosing_locals = self._child_enclosing_locals()
            body = dec.decompile()
            keyword = "async def" if inner_code.co_flags & (_CO_COROUTINE | _CO_ASYNC_GENERATOR) else "def"
            sig = f"{keyword} {inner_code.co_name}({', '.join(params)}):"
            func_text = f"{sig}\n{body}"
            for found, keyword_only in ((defaults, False), (kw_defs, True)):
                if found is not None and (not keyword_only or found):
                    with_defaults = self._add_parameter_defaults(("func", func_text), found, keyword_only)
                    if with_defaults is None:
                        self._report(AMBIGUOUS_EXPRESSION, f"default values {str(found)!r} could not be attached to {sig!r}", instr)
                    else:
                        func_text = str(with_defaults[1])
            read = self._read_signature(("func", func_text))
            if read is not None:
                sig, body = read[1][:-len(" pass")], read[2][1:]
            else:
                sig, _, body = func_text.partition("\n")

            if inner_code.co_name == '<lambda>':
                rendered = _render_func_tuple(f"{sig}\n{body}", [])
                if not rendered.startswith("("):
                    rendered = f"({rendered})"
                self.stack.append(rendered)
            else:
                self.stack.append(("func", f"{sig}\n{body}"))
        else:
            self.stack.append("make_function(?)")

        # ── SET_FUNCTION_ATTRIBUTE (Python 3.14+) ─────────────────────

    @staticmethod
    def _split_display(text: str, kind: type) -> Optional[Any]:
        """The ``ast`` node of the tuple or dict display *text*, or None when it is not one."""
        try:
            node = ast.parse(text.strip(), mode="eval").body
        except SyntaxError:
            return None
        return node if isinstance(node, kind) else None

    @staticmethod
    def _parse_def_head(head: str) -> Optional[Tuple[str, Any]]:
        """``(head + " pass", ast.arguments)`` when *head* is the whole ``def`` line, else None."""
        named = re.match(r"(?:async\s+)?def\s+([^\s(]+)\s*\(", head)
        if named is None:
            return None
        # `<lambda>` and the compiler's own parameters (`.0`, `.format`) are not identifiers:
        # the copy that is parsed swaps those characters for ones of the same width, so the
        # columns found in it are the columns of the text that is changed.
        name = named.group(1)
        placeholder = name if name.isidentifier() else "_" * len(name)
        parsed = (head[:named.start(1)] + placeholder + re.sub(r"(?<=[(,\s*/])\.(?=\w)", "_", head[named.end(1):])
                  + " pass")
        try:
            node = ast.parse(parsed).body[0]
        except SyntaxError:
            return None
        arguments = getattr(node, "args", None)
        return None if arguments is None else (head + " pass", arguments)

    @classmethod
    def _read_signature(cls, func_val: Any) -> Optional[Tuple[bool, str, str, Any]]:
        """
        ``(is_def, signature text, text after it, ast.arguments)`` of *func_val*, a
        ``("func", source)`` tuple or the text of a lambda, or None when it cannot be read.
        A default value can run over several lines, so the signature is the shortest run of
        lines that is a complete ``def`` line.
        """
        is_def = isinstance(func_val, tuple) and len(func_val) > 1 and func_val[0] == "func"
        text = str(func_val[1] if is_def else func_val)
        if is_def:
            lines = text.split("\n")
            for count in range(1, min(len(lines), 200) + 1):
                head = "\n".join(lines[:count])
                found = cls._parse_def_head(head)
                if found is not None:
                    return True, found[0], text[len(head):], found[1]
            return None
        if not text.lstrip("(").startswith("lambda"):
            return None
        try:
            node = ast.parse(text, mode="eval").body
        except SyntaxError:
            return None
        arguments = getattr(node, "args", None)
        return None if arguments is None else (False, text, "", arguments)

    def _default_values(self, arguments: Any, defaults: Any, keyword_only: bool) -> Optional[List[Tuple[Any, str]]]:
        """The ``(parameter node, value text)`` pairs that the display *defaults* gives, or None."""
        display_text = str(defaults).strip()
        if keyword_only:
            display = self._split_display(display_text, ast.Dict)
            if display is None:
                return None
            values: Dict[str, str] = {}
            for key, value in zip(display.keys, display.values):
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    values[key.value] = ast.get_source_segment(display_text, value) or ast.unparse(value)
            return [(arg, values[arg.arg]) for arg, current in zip(arguments.kwonlyargs, arguments.kw_defaults)
                    if current is None and arg.arg in values]
        display = self._split_display(display_text, ast.Tuple)
        if display is None:
            return None
        segments = [ast.get_source_segment(display_text, item) or ast.unparse(item) for item in display.elts]
        positional = arguments.posonlyargs + arguments.args
        if len(segments) > len(positional) or arguments.defaults:
            return None
        return list(zip(positional[len(positional) - len(segments):], segments))

    def _add_parameter_defaults(self, func_val: Any, defaults: Any, keyword_only: bool) -> Any:
        """
        *func_val* (a ``("func", source)`` tuple, or the text of a lambda) with default values
        added to its parameters: the tuple display *defaults* goes to the last positional
        parameters, the dict display *defaults* to the keyword-only ones it names. The values are
        written after their parameters in the text already built, so the rest of it is untouched.
        Returns None when *func_val* is not a function whose signature can be read, or *defaults*
        is not the display it should be.
        """
        signature = self._read_signature(func_val)
        if signature is None:
            return None
        is_def, shown, after, arguments = signature
        params = self._default_values(arguments, defaults, keyword_only)
        if params is None:
            return None
        data = shown.encode("utf-8")
        starts = [0]
        for row in data.split(b"\n"):
            starts.append(starts[-1] + len(row) + 1)   # the columns are per line, in bytes
        places = [(starts[arg.end_lineno - 1] + arg.end_col_offset, value) for arg, value in params]
        for place, value in sorted(places, key=lambda pair: pair[0], reverse=True):
            data = data[:place] + f"={value}".encode("utf-8") + data[place:]
        patched = data.decode("utf-8")
        if is_def:
            return ("func", patched[:len(patched) - len(" pass")] + after)
        return patched

    def _op_set_function_attribute(self, instr: BytecodeInstruction):
        # 3.13+ attaches defaults, annotations and the closure to the function after MAKE_FUNCTION.
        # Stack layout: TOS=function, TOS-1=attribute value
        # arg bitmask: 0x01=defaults, 0x02=keyword-only defaults, 0x04=annotations, 0x08=closure, 0x10=annotate (3.14)
        attr_flags = int(instr.arg) if instr.arg is not None else 0
        func_val = self._pop(None)
        attr_val = self._pop(None)
        if func_val is not None and attr_val is not None and attr_flags & 0x03:
            with_defaults = self._add_parameter_defaults(func_val, attr_val, keyword_only=bool(attr_flags & 0x02))
            if with_defaults is None:
                self._report(AMBIGUOUS_EXPRESSION, f"default values {str(attr_val)!r} could not be attached to the function", instr)
            else:
                func_val = with_defaults
        if func_val is not None:
            self.stack.append(func_val)

        # ── return ─────────────────────────────────────────────────────

    def _op_return_value(self, instr: BytecodeInstruction):
        opname = instr.opname
        if self.stack:
            val = self.stack.pop()
            val_str = str(val)
            if val_str == "None" and instr.offset in self.prescan.dup_guard_exits:
                return  # the repeated implicit return at the end of a `while cond:` loop (3.10/3.11)
            if val_str == "None" and self._module_level_return_none():
                self._leave_branch_at_return()
                return
            # Use the new predicate for smarter suppression
            is_compiler_gen = val_str == "None" and self.is_compiler_generated_return(self.pc - 1)

            if is_compiler_gen:
                pass
            elif "__class__" in val_str or "__classdict__" in val_str:
                pass
            else:
                self._append_reconstructed(f"return {val.bare if isinstance(val, _AwaitExpr) else val}")
                # A return exits the function entirely. If we are within a try/except,
                # any remaining instructions are either dead code or jump targets for
                # other control flow. Because RETURN_VALUE bypasses the normal POP_BLOCK
                # sequence, we need to artificially clear out try/except blocks to
                # restore indentation for any following peer functions/blocks.
                # Actually, the Decompiler runs linearly. Returning doesn't shift
                # the decompiler's physical PC backward, but any code immediately AFTER
                # a return is typically an except/finally block or unreachable. 
                # We should drop all pending try_body / exc_cleanup blocks that belong
                # to the current return path. Wait, _close_blocks uses the block target.
                # There is no need, the blocks will be closed by _close_blocks at their
                # targets, or they will be skipped if unreachable.
                # Actually, let's just leave it, maybe the bug is in _render_finally_body or try_ret block handling.
    def _leave_branch_at_return(self) -> None:
        """
        A copied `return None` that ends a branch of an `if` in a module or class body is the branch's jump to the
        end of the body: `else:` starts after it. Without that the `else` clause ran unconditionally.
        """
        here = self.instructions[self.pc - 1].offset
        last = self.instructions[-1]
        if here >= last.offset or last.opname not in ("RETURN_CONST", "RETURN_VALUE") \
                or any(btype in ("for", "while") and end > here for end, btype in self.blocks):
            return
        self._op_jump(BytecodeInstruction(self._opcode_number("JUMP_FORWARD"), "JUMP_FORWARD", 0, last.offset,
                                          here, None, False))

    def _op_return_const(self, instr: BytecodeInstruction):
        opname = instr.opname
        # RETURN_CONST None has two meanings:
        #   - Inside a 'while True:' (NOP-driven, unconditional) block: it's `break`
        #   - Everywhere else: compiler-generated exit sentinel — suppress if effectively last
        if instr.argval is None:
            # The exit path of a suppressed bottom-of-loop condition copy: the loop
            # simply ends here, there is nothing to emit.
            if instr.offset in self.prescan.dup_guard_exits:
                return
            if self._module_level_return_none():
                self._leave_branch_at_return()
                return
            in_while_true = any(
                b[1] == "while" and b[0] in self.prescan.while_true_ends
                for b in self.blocks
            )
            if in_while_true:
                self._append_reconstructed("break")
            elif not self.is_compiler_generated_return(self.pc - 1):
                self._append_reconstructed("return None")
            return

        val = instr.argval
        val_str = str(val)
        self._append_reconstructed("return " + _const_repr(val))

        # ── POP_TOP ────────────────────────────────────────────────────

    def _op_pop_top(self, instr: BytecodeInstruction):
        opname = instr.opname
        if instr.offset in self.prescan.bare_clause_entries:
            self._open_bare_clause_311(instr)
            return
        if self.stack:
            stmt = self.stack.pop()
            # Silently discard: code objects, function/class stubs,
            # import module tuples (consumed by IMPORT_FROM already),
            # and internal sentinels.
            if isinstance(stmt, tuple) and stmt[0] in (
                "code", "func", "import", "_from_import_done", "_import_as"
            ):
                return
            if str(stmt) in ("None", "_exc_info", "_exc_match", "_exc"):
                return
            self._append_reconstructed(stmt.bare if isinstance(stmt, _YieldExpr) else str(stmt))

        # ── binary arithmetic ──────────────────────────────────────────

    def _op_binary(self, instr: BytecodeInstruction):
        opname = instr.opname
        if len(self.stack) >= 2:
            right = self.stack.pop()
            left = self.stack.pop()

            # Python 3.11+ BINARY_OP handles all binary ops via arg
            if opname == "BINARY_OP":
                nb_ops = [
                    "+", "&", "//", "<<", "@", "*", "%", "|", "**", ">>", "-", "/", "^",
                    "+=", "&=", "//=", "<<=", "@=", "*=", "%=", "|=", "**=", ">>=", "-=", "/=", "^=", "[]"
                ]
                op = nb_ops[instr.arg] if instr.arg is not None and instr.arg < len(nb_ops) else None
                if op == "[]":
                    self.stack.append(f"{left}[{right}]")
                    return
            else:
                op_map = {
                    "BINARY_ADD": "+", "BINARY_SUBTRACT": "-",
                    "BINARY_MULTIPLY": "*", "BINARY_TRUE_DIVIDE": "/",
                    "BINARY_FLOOR_DIVIDE": "//", "BINARY_MODULO": "%",
                    "BINARY_POWER": "**", "BINARY_LSHIFT": "<<",
                    "BINARY_RSHIFT": ">>", "BINARY_AND": "&",
                    "BINARY_OR": "|", "BINARY_XOR": "^",
                    "BINARY_MATRIX_MULTIPLY": "@",
                }
                op = op_map.get(opname)

            unknown_reason = None
            if op is None:
                unknown_reason = f"unknown binary operator ({instr.arg})"
                self._report(AMBIGUOUS_EXPRESSION, unknown_reason, instr)
                op = self._unknown(unknown_reason)
            l_str = str(left)
            r_str = str(right)
            if " " in l_str and not (l_str.startswith("(") and l_str.endswith(")")):
                l_str = f"({l_str})"
            if " " in r_str and not (r_str.startswith("(") and r_str.endswith(")")):
                r_str = f"({r_str})"
            text = f"{l_str} {op} {r_str}"
            # An expression with an unknown operator, or an unknown operand, is unknown itself,
            # so it stays typed: it keeps the reason and where it came from for whoever reads
            # the stack next, however many operators are applied to it.
            if unknown_reason is not None:
                self.stack.append(self._unknown(unknown_reason, text=text))
            else:
                self.stack.append(with_unknown_origin(text, left, right))

    def _op_store_slice(self, _instr: BytecodeInstruction):
        # Python 3.12+ STORE_SLICE pops: stop, start, container, value
        if len(self.stack) >= 4:
            stop = self.stack.pop()
            start = self.stack.pop()
            container = self.stack.pop()
            val = self.stack.pop()
            start = "" if str(start) == "None" else start
            stop = "" if str(stop) == "None" else stop
            self._emit_assignment(f"{self._receiver(container)}[{start}:{stop}]", val)

    def _op_binary_slice(self, instr: BytecodeInstruction):
        # Python 3.11+ BINARY_SLICE pops: stop, start, container
        if len(self.stack) >= 3:
            stop = self.stack.pop()
            start = self.stack.pop()
            container = self.stack.pop()
            operands = (container, start, stop)

            if str(start) == "None":
                start = ""
            if str(stop) == "None":
                stop = ""

            self.stack.append(with_unknown_origin(f"{self._receiver(container)}[{start}:{stop}]", *operands))

        # INPLACE_* → augmented assignment

    def _op_inplace(self, instr: BytecodeInstruction):
        opname = instr.opname
        if len(self.stack) >= 2:
            right = self.stack.pop()
            left = self.stack.pop()
            inplace_map = {
                "INPLACE_ADD": "+=", "INPLACE_SUBTRACT": "-=",
                "INPLACE_MULTIPLY": "*=", "INPLACE_TRUE_DIVIDE": "/=",
                "INPLACE_FLOOR_DIVIDE": "//=", "INPLACE_MODULO": "%=",
                "INPLACE_POWER": "**=", "INPLACE_LSHIFT": "<<=",
                "INPLACE_RSHIFT": ">>=", "INPLACE_AND": "&=",
                "INPLACE_OR": "|=", "INPLACE_XOR": "^=",
                "INPLACE_MATRIX_MULTIPLY": "@=",
            }
            op = inplace_map.get(opname, "?=")
            if self._emit_inplace_to_target(str(left), op, str(right)) or self._emit_inplace_to_name(str(left), op, str(right)):
                return
            # Emit as statement directly; the result will be stored by STORE_*
            self.stack.append(f"({left} {op} {right})")

    def _emit_inplace_to_name(self, left: str, op: str, right: str) -> bool:
        """
        `x += v` on a name (3.10's INPLACE_* in the 3.11 form): when the next instruction stores the result back
        to the same name, emit the augmented assignment and consume the store. Left to the store, the result came
        out as `x = (x += v)` and relied on a clean-up of that line, which a value spanning lines defeats.
        """
        instrs = self.instructions
        k = self.pc
        while k < len(instrs) and instrs[k].opname in ("NOP", "CACHE"):
            k += 1
        if k >= len(instrs) or instrs[k].opname not in self._NAME_STORES or not self._match_augassign_store(left, instrs[k]):
            return False
        self._append_reconstructed(f"{left} {op} {right}")
        self.pc = k + 1
        return True

    def _emit_inplace_to_target(self, left: str, op: str, right: str) -> bool:
        """
        `x[i] += v` and `o.a += v` before 3.11: the result is rotated below the duplicated
        container (and key) and stored back, so the store is `ROT_THREE; STORE_SUBSCR`
        (`ROT_TWO; STORE_ATTR`). Emit the augmented assignment and consume those.
        """
        instrs = self.instructions
        k = self.pc
        while k < len(instrs) and (self._rotation_size(instrs[k]) or instrs[k].opname in ("NOP", "CACHE")):
            k += 1
        if k == self.pc or k >= len(instrs) or instrs[k].opname not in ("STORE_SUBSCR", "STORE_ATTR"):
            return False
        if not self._match_augassign_store(left, instrs[k]):
            return False
        held = 2 if instrs[k].opname == "STORE_SUBSCR" else 1  # the container (and key) kept for the store
        if len(self.stack) < held:
            return False
        del self.stack[-held:]
        self._append_reconstructed(f"{left} {op} {right}")
        self.pc = k + 1
        return True

    def _normalize_val(self, val: Any) -> str:
        """Convert decompiler-internal tuples ('func', ...) into their source string."""
        if isinstance(val, tuple) and len(val) >= 2 and val[0] in ("func", "class"):
            return str(val[1])
        return str(val)

    def _op_kw_names(self, instr: BytecodeInstruction):
        """Consume a keyword-names tuple (Python 3.11+ KW_NAMES opcode)."""
        names = instr.argval
        if not isinstance(names, tuple):
            # 3.11's dis does not resolve the constant index of KW_NAMES (it gives an
            # opaque placeholder), so read the tuple from the constants directly.
            consts = getattr(self.code_obj, "co_consts", ())
            index = instr.arg
            if isinstance(index, int) and 0 <= index < len(consts) and isinstance(consts[index], tuple):
                names = consts[index]
            else:
                self._report(AMBIGUOUS_EXPRESSION, "keyword names of a call could not be read", instr)
                names = ()
        self.emit.kw_names = names

    def _op_push_null(self, instr: BytecodeInstruction):
        self.stack.append(StackNULL(is_method=False))

        # ── calls ──────────────────────────────────────────────────────

    def _op_call(self, instr: BytecodeInstruction):
        """
        Reconstruct a function or method call from the bytecode instruction and push the resulting expression or special placeholder onto the decompiler stack.

        Handles positional and keyword argument collection for CALL/CALL_KW/CALL_FUNCTION_* variants, reconstructs call argument lists, and consumes the callable and arguments from self.stack. Recognizes and transforms several high-level patterns instead of emitting a plain call:
        - Decorator application: when a freshly-made function object is immediately called by a CALL following MAKE_FUNCTION, it packages a decorated function tuple ("func", "<decorated def...>") and pushes it back on the stack.
        - Immediate anonymous-function invocation: converts called anonymous function tuples into an inline expression via _render_func_tuple and pushes the rendered result.
        - Class construction via __build_class__: detects the class-builder pattern and pushes a ("class", "<class ...>") tuple with reconstructed class header and body.
        - super(): when called with no arguments emits "super()".
        - Normal calls: pushes a string "callable(arg1, arg2, kw=val, ...)" when no special pattern applies.

        Side effects:
        - Pops argument and callable values from self.stack and pushes the reconstructed call or special tuple/string back onto self.stack.
        - May modify intermediate argument formatting (e.g., strip NULL sentinels).

        Parameters:
            instr (BytecodeInstruction): The CALL-family bytecode instruction being processed; its opname and arg determine the number and kind of arguments to consume.
        """
        opname = instr.opname
        num_args = int(instr.arg) if instr.arg is not None else 0
        final_args, raw_args, ex_operands = self._call_arguments(instr, opname, num_args)

        # Standard functional name is the first pop (or Pattern 2 sentinel).
        func_val = self._pop()
        func_val = self._resolve_callee(opname, func_val, raw_args, final_args)

        orig_func_val = func_val
        func = self._normalize_val(func_val)

        # ── Decorator pattern detection ───────────────────────────────
        #   func_val = decorator, raw_args = [('func', body)]

        # Pattern A (3.11+ / Generic fallback)
        if isinstance(orig_func_val, tuple) and orig_func_val[0] in ("func", "class"):
            body_text = str(orig_func_val[1])
            first_line = body_text.strip().split("\n")[0] if body_text.strip() else ""
            if orig_func_val[0] == "class" or not _is_anonymous_func_body(first_line):
                if self.stack:
                    decorator_expr = self._normalize_val(self.stack.pop())
                    deco_line = f"@{decorator_expr}"
                    self.stack.append((orig_func_val[0], f"{deco_line}\n{body_text}"))
                    return
            if orig_func_val[0] == "func":
                rendered = _render_func_tuple(body_text, final_args)
                if self._is_async_comprehension(self._parse_expression(rendered)):
                    rendered = _CoroutineComprehension(rendered)    # (called here: the compiler awaits it next)
                self.stack.append(rendered)
                return

        # Pattern B (3.9 specialisation incorporated here)
        if (len(raw_args) == 1
                and isinstance(raw_args[0], tuple)
                and raw_args[0][0] in ("func", "class")):
            body_val = raw_args[0]
            body_text = str(body_val[1])
            first_line = body_text.strip().split("\n")[0] if body_text.strip() else ""
            if body_val[0] == "class" or not _is_anonymous_func_body(first_line):
                # Detected as decorator application: @decorator def name... or @decorator class Name...
                deco_line = f"@{func}"
                self.stack.append((body_val[0], f"{deco_line}\n{body_text}"))
                return

        # ── Class builder detection ──────────────────────────────────
        # Pattern A (3.11+): [__build_class__, ('func', body), 'Name', bases...]
        # Pattern B (3.9):   [__build_class__, ('func', body), 'Name', bases...]
        # (Both look similar once positional args are popped)
        if func == "__build_class__" and len(raw_args) >= 2:
            body_val = raw_args[0]
            if isinstance(body_val, tuple) and body_val[0] == "func":
                body_text = str(body_val[1])
            else:
                body_text = str(body_val)

            cls_name = str(self._normalize_val(raw_args[1])).strip("'\"")
            # Everything after the body and the name is the class's arguments, bases and
            # keywords alike (`metaclass=Meta`): `final_args` has the keyword names.
            bases = list(final_args[2:])
            bases_str = f"({', '.join(bases)})" if bases else ""
            lines = body_text.split("\n")
            real_body = "\n".join(lines[1:])
            if real_body.strip():
                self.stack.append(("class", f"class {cls_name}{bases_str}:\n{real_body}"))
            else:
                # Only the preamble (__module__, __qualname__, ...): an empty body (#167).
                self.stack.append(("class", f"class {cls_name}{bases_str}:\n    pass"))
            return

        if func == "super" and not final_args:
            self.stack.append("super()")
        else:
            self.stack.append(with_unknown_origin(f"{self._parenthesize_callee(func)}({', '.join(final_args)})",
                                                  func_val, *raw_args, *ex_operands))

    def _call_arguments(self, instr: BytecodeInstruction, opname: str, num_args: int):
        """Pop a call's arguments: returns ``(final_args, raw_args, ex_operands)``, the rendered and raw arguments and the operands of a CALL_FUNCTION_EX."""
        final_args: List[str] = []
        raw_args: List[Any] = []
        ex_operands: List[Any] = []          # the tuple and the dict of a CALL_FUNCTION_EX, which `raw_args` leaves out

        # CALL_KW (3.13/3.14) or CALL_FUNCTION_KW (3.9/3.10) pops names tuple first
        if opname in ("CALL_KW", "CALL_FUNCTION_KW"):
            if self.stack:
                self.emit.kw_names = self.stack.pop()

        # CALL_FUNCTION_EX: *args [and **kwargs]
        if opname == "CALL_FUNCTION_EX":
            flags = num_args
            kwargs_dict = None
            if self._supports("call_ex_keyword_slot"):
                # 3.14 dropped the flag: the keyword slot is always there, a NULL when unused.
                item = self._pop()
                kwargs_dict = None if self._is_null_sentinel(item) else item
            elif flags & 1:
                item = self._pop()
                while self._is_null_sentinel(item) and self.stack:
                    item = self.stack.pop()
                kwargs_dict = item
            
            item = self._pop()
            while self._is_null_sentinel(item) and self.stack:
                item = self.stack.pop()
            args_tuple = item
            final_args, raw_args = self._call_ex_arguments(args_tuple, kwargs_dict)
            ex_operands = [args_tuple, kwargs_dict]
        else:
            final_args = []
            final_args_raw = []
            if self.stack:
                # Handle KW_NAMES: if preceding KW_NAMES exist, CALL pops (num_args) positional
                # and then the keyword names tuple was already popped by _op_kw_names
                # and stored in self.emit.kw_names.
                kw_names = self.emit.kw_names
                if isinstance(kw_names, str) and kw_names.startswith("("):
                    try:
                        import ast
                        kw_names = ast.literal_eval(kw_names)
                    except (ValueError, SyntaxError):
                        self._report(AMBIGUOUS_EXPRESSION, f"keyword names {kw_names!r} are not a tuple literal", instr)
                
                if kw_names and len(self.stack) >= num_args:
                    n_kw = len(kw_names)
                    n_pos = num_args - n_kw
                    # Pop keyword values first (they are on top of positional args)
                    kw_vals = []
                    collected_kw = 0
                    while collected_kw < n_kw and self.stack:
                        item = self.stack.pop()
                        if self._is_null_sentinel(item): continue
                        kw_vals.insert(0, item)
                        collected_kw += 1

                    # Pop positional args
                    pos_args = []
                    collected_pos = 0
                    while collected_pos < n_pos and self.stack:
                        item = self.stack.pop()
                        if self._is_null_sentinel(item): continue
                        pos_args.insert(0, item)
                        collected_pos += 1
                    
                    final_args = [self._normalize_val(v) for v in pos_args]
                    final_args_raw = pos_args
                    for name, val in zip(kw_names, kw_vals):
                        v_str = self._normalize_val(val)
                        final_args.append(f"{name}={v_str}")
                        final_args_raw.append(val)
                    self.emit.kw_names = () # clear
                    # Special cases need the raw args
                    raw_args = final_args_raw
                else:
                    raw_args = []
                    collected = 0
                    while collected < num_args and self.stack:
                        item = self.stack.pop()
                        if self._is_null_sentinel(item):
                            # Skip leaked sentinels from previous loads
                            continue
                        raw_args.insert(0, item)
                        collected += 1
                    final_args = [self._normalize_val(v) for v in raw_args]
                    raw_args = raw_args

        return final_args, raw_args, ex_operands

    def _resolve_callee(self, opname: str, func_val, raw_args: List[Any], final_args: List[str]):
        """The callable of a call, once its arguments are popped: drops a NULL sentinel, binds a method's object, and moves an unbound first argument into the list."""
        is_method_call = False
        def _get_sentinel(v):
            if v is None: return None
            if getattr(v, '__class__', None).__name__ == 'StackNULL': return v
            if str(v) == "__SENTINEL_NULL__": return StackNULL(is_method=False)
            return None

        sentinel = _get_sentinel(func_val)
        if sentinel:
            # Pattern 2: Popped sentinel as callable. Real callable is on stack.
            func_val = self._pop()
            if sentinel.is_method and self.stack:
                obj = self.stack.pop()
                func_val = with_unknown_origin(f"{self._wrap_negative_literal(obj)}.{func_val}", obj)
                is_method_call = True
        elif self.stack:
            # Pattern 1: Popped name as callable. Sentinel might be on stack.
            sentinel = _get_sentinel(self.stack[-1])
            if sentinel:
                self.stack.pop() # pop sentinel
                if sentinel.is_method and self.stack:
                    obj = self.stack.pop()
                    func_val = with_unknown_origin(f"{self._wrap_negative_literal(obj)}.{func_val}", obj)
                    is_method_call = True
            elif opname in ("CALL", "CALL_KW"):
                # Missing NULL sentinel in bound calls (genexprs/lambdas).
                if isinstance(func_val, (str, tuple)) and not self._is_null_sentinel(func_val):
                    first_arg = func_val
                    func_val = self.stack.pop()
                    raw_args.insert(0, first_arg)
                    final_args.insert(0, self._normalize_val(first_arg))

        return func_val

    @staticmethod
    def _parenthesize_callee(func: Any) -> str:
        """A callee that is a conditional expression or a lambda needs parentheses: ``(f if c else g)(1)``."""
        text = str(func)
        if " if " in text or text.startswith("lambda"):
            try:
                if isinstance(ast.parse(text, mode="eval").body, (ast.IfExp, ast.Lambda)):
                    return f"({text})"
            except SyntaxError:
                pass
        return text

    def _call_ex_arguments(self, args_tuple: Any, kwargs_dict: Any) -> Tuple[List[str], List[Any]]:
        """
        Arguments of a CALL_FUNCTION_EX call as source: the items of the positional tuple
        display (``x, *a``), or ``*value`` for any other expression, followed by the entries
        of the keyword dict display (``k=v``, ``**d``), or ``**value`` for any other.
        Returns ``(arguments, raw items)``; the raw items keep a function or class body as the
        tuple the decompiler pushed, which its text form has flattened.
        """
        shown, raw = [], []
        text = str(self._normalize_val(args_tuple))
        node = self._parse_display(text)
        if isinstance(node, ast.Tuple):
            for item in node.elts:
                segment = ast.get_source_segment(text, item) or ast.unparse(item)
                shown.append(segment)
                try:
                    value = ast.literal_eval(segment)
                except (ValueError, SyntaxError):
                    value = None
                raw.append(value if isinstance(value, tuple) and value[:1] == ("func",) else segment)
        elif text != "()":
            shown.append(f"*{text}")
            raw.append(args_tuple)
        if kwargs_dict is not None:
            text = str(self._normalize_val(kwargs_dict))
            node = self._parse_display(text)
            entries = []
            names = set()
            if isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values):
                    segment = ast.get_source_segment(text, value) or ast.unparse(value)
                    if key is None:
                        entries.append(f"**{segment}")
                    elif (isinstance(key, ast.Constant) and isinstance(key.value, str)
                          and key.value.isidentifier() and not keyword.iskeyword(key.value)
                          and key.value not in names):
                        names.add(key.value)
                        entries.append(f"{key.value}={segment}")
                    else:
                        # Not a keyword argument (or one that repeats): keep the whole display.
                        entries = None
                        break
            else:
                entries = None
            shown.extend(entries if entries is not None else [f"**{text}"])
        return shown, raw

    @staticmethod
    def _parse_display(text: str):
        """The expression node of *text*, or None when it does not parse."""
        try:
            return ast.parse(text, mode="eval").body
        except SyntaxError:
            return None

    def _op_load_build_class(self, instr: BytecodeInstruction):
        opname = instr.opname
        self.stack.append("__build_class__")

        # ── comparisons ────────────────────────────────────────────────

    def _op_compare(self, instr: BytecodeInstruction):
        opname = instr.opname
        if len(self.stack) >= 2:
            right = self.stack.pop()
            left = self.stack.pop()
            op = str(instr.argval) if instr.argval else "=="
            if "(" in op and ")" in op:
                m = re.search(r'\(([^)]+)\)', op)
                if m:
                    op = m.group(1)
            if str(left) == "__name__" and str(right) == "'__main__'" and op == "==":
                self.stack.append('__name__ == "__main__"')
            else:
                self.stack.append(with_unknown_origin(f"{self._comparand(left)} {op} {self._comparand(right)}", left, right))

    def _op_contains(self, instr: BytecodeInstruction):
        opname = instr.opname
        if len(self.stack) >= 2:
            container = self.stack.pop()
            item = self.stack.pop()
            op = "not in" if bool(instr.arg) else "in"
            self.stack.append(with_unknown_origin(f"{self._comparand(item)} {op} {self._comparand(container)}",
                                                  item, container))

    def _op_is(self, instr: BytecodeInstruction):
        opname = instr.opname
        if len(self.stack) >= 2:
            right = self.stack.pop()
            left = self.stack.pop()
            op = "is not" if bool(instr.arg) else "is"
            self.stack.append(with_unknown_origin(f"{self._comparand(left)} {op} {self._comparand(right)}", left, right))

    def _loop_return_tail(self) -> Optional[int]:
        """
        Index of the RETURN_VALUE when the code ahead is the tail of `return x` from loops.

        Returning a value from inside `for` loops swaps it above each live iterator and
        drops the iterator: ``SWAP 2; POP_TOP`` (``ROT_TWO; POP_TOP`` before 3.11), once per
        enclosing loop, then ``RETURN_VALUE``. The caller has just handled the first swap.
        """
        instrs = self.instructions
        k = self.pc
        while True:
            while k < len(instrs) and instrs[k].opname in _GENERIC_SKIP_OPS:
                k += 1
            if k >= len(instrs) or instrs[k].opname != "POP_TOP":
                return None
            k += 1
            # (3.9 closes the `try` that holds the loop between the last iterator and the return)
            while k < len(instrs) and (instrs[k].opname in _GENERIC_SKIP_OPS or instrs[k].opname == "POP_BLOCK"):
                k += 1
            if k < len(instrs) and instrs[k].opname == "RETURN_VALUE":
                return k
            is_swap = k < len(instrs) and (
                instrs[k].opname == "ROT_TWO" or (instrs[k].opname == "SWAP" and instrs[k].arg == 2))
            if not is_swap:
                return None
            k += 1

    def _op_stack_manip(self, instr: BytecodeInstruction):
        opname = instr.opname
        nxt = next((x for x in self.instructions[self.pc:] if x.opname not in ("NOP", "CACHE", "POP_BLOCK")), None)
        if nxt is not None and nxt.opname == "POP_EXCEPT" and (
                opname == "ROT_FOUR" or (opname == "SWAP" and instr.arg == 2)):
            # `return value` inside an except clause moves the value below the handled
            # exception, which is not on the modelled stack: the value stays on top.
            return
        is_swap_two = opname == "ROT_TWO" or (opname == "SWAP" and instr.arg == 2)
        if is_swap_two:
            return_at = self._loop_return_tail()
            if return_at is not None:
                # The iterators are not tracked on the stack; leave the value for RETURN_VALUE.
                self.pc = return_at
                return
        prev = self.instructions[self.pc - 2] if self.pc >= 2 else None
        if prev is None or not self._rotation_size(prev):
            self._begin_tuple_assign(self._tuple_assign_size(instr), False, self.pc)
        if opname == "ROT_TWO" and len(self.stack) >= 2:
            a, b = self.stack.pop(), self.stack.pop()
            self.stack.extend([a, b])
        elif opname == "ROT_THREE" and len(self.stack) >= 3:
            a = self.stack.pop()
            b = self.stack.pop()
            c = self.stack.pop()
            self.stack.extend([a, c, b])
        elif opname == "ROT_FOUR" and len(self.stack) >= 4:
            a = self.stack.pop()
            b = self.stack.pop()
            c = self.stack.pop()
            d = self.stack.pop()
            self.stack.extend([a, d, c, b])
        elif opname == "SWAP":
            n = int(instr.arg) if instr.arg is not None else 0
            if n > 1 and len(self.stack) >= n:
                # SWAP n: swap TOS with the n-th element (TOS is 1st)
                # CPython 3.11 implementation: swap stack[-(1)] with stack[-(n)]
                self.stack[-1], self.stack[-n] = self.stack[-n], self.stack[-1]
        elif opname == "COPY":
            n = int(instr.arg) if instr.arg is not None else 0
            if n == 1 and self.stack:
                self._duplicate_top()
            elif n >= 1 and len(self.stack) >= n:
                # COPY n: push a copy of the n-th element to TOS
                self.stack.append(self.stack[-n])

    _CHAIN_STORE_OPS = ("UNPACK_SEQUENCE", "UNPACK_EX")
    _CHAIN_OPERAND_OPS = ("BINARY_OP", "BINARY_SUBSCR", "BUILD_SLICE", "CACHE", "NOP", "PUSH_NULL", "PRECALL", "KW_NAMES",
                          "CALL", "CALL_FUNCTION", "CALL_METHOD", "CALL_KW", "BUILD_TUPLE", "BUILD_LIST")

    def _stored_next(self) -> bool:
        """True when the instructions after this one, past the operands of a target, are a store."""
        for ins in self.instructions[self.pc:]:
            if ins.opname in self._STORE_OPS or ins.opname in self._CHAIN_STORE_OPS:
                return True
            if not (ins.opname.startswith("LOAD_") or ins.opname in self._CHAIN_OPERAND_OPS):
                return False
        return False

    def _duplicate_top(self) -> None:
        """
        Push a second reference to the value on top. A value stored twice is a chained assignment:
        it is marked, so the stores that take it write one ``a = b = value`` statement (the value
        is computed once; writing it per target would run it once per target).
        """
        value = self.stack[-1]
        plain = type(value) is str or isinstance(value, (_YieldExpr, _HashedSetDisplay, _MergedDisplay, _BoolExpr, _FString, _FStringField))  # pylint: disable=unidiomatic-typecheck
        if plain or is_unknown(value):
            first = self._next_real_index()
            store = self.instructions[first] if first is not None else None
            if (plain and store is not None and store.opname in self._NAME_STORES
                    and str(store.argval) not in self._COMPILER_NAMES and not self._chain_follows(first + 1)):
                # `(name := value)`: the copy stays on the stack as the expression's value
                self.stack[-1] = f"({store.argval} := {value})"
                self.pc = first + 1
                return
            if self._stored_next():
                value = (_ChainedUnknown(value) if is_unknown(value)
                         else _ChainedValue(value.bare if isinstance(value, _YieldExpr) else value))
                self.stack[-1] = value
        self.stack.append(value)

    _NAME_STORES = ("STORE_FAST", "STORE_NAME", "STORE_GLOBAL", "STORE_DEREF")
    # Names the compiler stores a duplicated value into (a class body's cell): not assignments in the source.
    _COMPILER_NAMES = ("__classcell__", "__classdictcell__", "__class__", "__classdict__", "__static_attributes__")

    def _next_real_index(self) -> Optional[int]:
        """Index of the next instruction that does something (past CACHE and NOP), or None."""
        index = self.pc
        while index < len(self.instructions) and self.instructions[index].opname in ("CACHE", "NOP"):
            index += 1
        return index if index < len(self.instructions) else None

    def _chain_follows(self, index: int) -> bool:
        """
        True when the duplicated value is stored again right away, from *index* on: the next
        store takes it with only the operands of its own target (`a[i + 1]`) pushed in between.
        Otherwise the copy is used by the expression it sits in, and the store was a walrus.
        """
        depth = 0   # values above the duplicate
        for ins in self.instructions[index:]:
            op = ins.opname
            if op in ("CACHE", "NOP", "PUSH_NULL"):
                continue
            if op in self._NAME_STORES or op.startswith("UNPACK_") or op == "STORE_FAST_STORE_FAST":
                return depth == 0
            if op == "DUP_TOP" or (op == "COPY" and ins.arg == 1):
                return depth == 0   # a third target: the value is duplicated once more
            if op in ("STORE_ATTR", "STORE_SUBSCR", "STORE_SLICE"):
                return depth == {"STORE_ATTR": 1, "STORE_SUBSCR": 2, "STORE_SLICE": 3}[op]
            if op.startswith("LOAD_"):
                depth += 1
            elif op in ("BINARY_OP", "BINARY_SUBSCR") and depth >= 2:
                depth -= 1
            elif op == "BUILD_SLICE" and isinstance(ins.arg, int) and depth >= ins.arg:
                depth -= ins.arg - 1
            else:
                return False
        return False

    def _emit_assignment(self, target: str, value: Any) -> None:
        """Write ``target = value``, or add *target* to the statement an earlier store of the same
        chained *value* wrote."""
        if isinstance(value, _ChainedValue):
            row = value.row
            tail = f" = {value}"
            if row is not None and row == len(self.reconstructed) - 1 and self.reconstructed[row].endswith(tail):
                text = self.reconstructed[row]
                self.reconstructed[row] = f"{text[:len(text) - len(value)]}{target} = {value}"
                return
            self._append_reconstructed(f"{target} = {value.alias or value}")
            if value.alias is None:
                value.row = len(self.reconstructed) - 1
            return
        self._append_reconstructed(f"{target} = {value.bare if isinstance(value, _YieldExpr) else value}")

    def _op_dup_top(self, instr: BytecodeInstruction):
        opname = instr.opname
        if opname == "DUP_TOP" and self.stack:
            self._duplicate_top()
        elif opname == "DUP_TOP_TWO" and len(self.stack) >= 2:
            self.stack.extend([self.stack[-2], self.stack[-1]])

        # ── f-strings ──────────────────────────────────────────────────

    _FSTRING_CONVERSIONS = {1: "!s", 2: "!r", 3: "!a"}

    def _fstring_spec(self, spec: Any) -> str:
        """The text of a format spec, between the colon and the closing brace of its field."""
        if isinstance(spec, _FStringField):
            return spec.piece                      # the spec is one nested field: {x:{width}}
        if isinstance(spec, _FString):
            return spec.body                       # text and nested fields: {x:{width}.{precision}}
        text = str(spec)
        try:
            value = ast.literal_eval(text)
        except (ValueError, SyntaxError):
            value = None
        if isinstance(value, str):
            return self._format_fstring_part(text)
        return f"{{{text}}}"                       # not a constant: a field of its own

    @staticmethod
    def _fstring_quote(piece: str) -> str:
        """The quote that lets *piece* stand alone as an f-string before 3.12 (no quote reuse inside a field).

        A piece holding a newline (a triple-quoted constant in the field) needs a triple
        quote of its own there, whatever quotes the piece itself avoids.
        """
        if "\n" not in piece:
            for quote in ('"', "'"):
                if quote not in piece:
                    return quote
        for quote in ('"""', "'''"):
            if quote not in piece and not piece.endswith(quote[0]):
                return quote
        return '"'

    @staticmethod
    def _backslash_free_constant(val: Any, encoded: bool = False) -> str:
        """A string or bytes constant written without a backslash, for a pre-3.12 f-string field.

        A triple-quoted literal keeps the text verbatim when that compiles back to exactly
        *val* (no backslash, carriage return or NUL in it, the chosen quote absent, no
        trailing quote); anything else is built from its hex form. The construction looks
        up no name in the recovered program's scope, so a parameter called ``bytes``,
        ``map`` or ``chr`` cannot change the constant's value. *encoded* forces the hex
        form, for a field that already holds both triple quotes.
        """
        if isinstance(val, bytes):
            # A verbatim triple-quoted literal where one compiles back to
            # exactly *val* also keeps the constant's identity across
            # evaluations, which a fromhex() call would not.
            if not encoded and b"\\" not in val \
                    and all(32 <= byte < 127 or byte in (9, 10) for byte in val):
                text = val.decode("ascii")
                for quote in ('"""', "'''"):
                    if quote not in text and not text.endswith(quote[0]):
                        return f"b{quote}{text}{quote}"
            return f"b''.fromhex('{val.hex()}')"
        # A lone surrogate cannot be written verbatim either: the recovered
        # source could not be encoded as UTF-8 at all.
        if not encoded and "\\" not in val and "\r" not in val and "\x00" not in val \
                and not any(0xD800 <= ord(c) <= 0xDFFF for c in val):
            for quote in ('"""', "'''"):
                if quote not in val and not val.endswith(quote[0]):
                    return quote + val + quote
        try:
            return f"b''.fromhex('{val.encode('utf-8').hex()}').decode()"
        except UnicodeEncodeError:      # lone surrogates round-trip via surrogatepass
            hex_form = val.encode("utf-8", "surrogatepass").hex()
            return f"b''.fromhex('{hex_form}').decode('utf-8', 'surrogatepass')"

    def _joined_fstring_body(self, node: ast.JoinedStr, segment) -> Optional[str]:
        """The literal text and fields of a nested f-string, for triple-quoting it."""
        pieces = []
        for part in node.values:
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                if any(c in part.value for c in "\\\r\x00") \
                        or any(0xD800 <= ord(c) <= 0xDFFF for c in part.value):
                    return None
                pieces.append(part.value.replace("{", "{{").replace("}", "}}"))
            elif isinstance(part, ast.FormattedValue):
                field = self._joined_fstring_field(part, segment)
                if field is None:
                    return None
                pieces.append("{" + field + "}")
            else:
                return None
        return "".join(pieces)

    def _joined_fstring_field(self, part: ast.FormattedValue, segment) -> Optional[str]:
        """One field of a rebuilt nested f-string, or None to leave it alone."""
        field = segment(part.value)
        if "\\" in field:
            return None
        # Before 3.10 the spans inside a JoinedStr can point at the wrong
        # text; rebuilding from one would silently change the field. Bail
        # (leaving the original) unless the segment parses back to the
        # same expression.
        try:
            if ast.dump(ast.parse(f"({field})", mode="eval").body) != ast.dump(part.value):
                return None
        except SyntaxError:
            return None
        # The span omits grouping parentheses, which a lambda, walrus or
        # yield needs inside a field; a leading brace needs the spacing
        # _make_fstring_field uses, or {{v}} reads as literal braces
        # instead of a set interpolation.
        if isinstance(part.value, (ast.Lambda, ast.NamedExpr, ast.Yield, ast.YieldFrom)):
            field = f"({field})"
        elif field.startswith("{"):
            field = f" {field} "
        if part.conversion != -1:
            field += "!" + chr(part.conversion)
        if part.format_spec is not None:
            spec = self._joined_fstring_body(part.format_spec, segment)
            if spec is None:
                return None
            field += ":" + spec
        return field


    def _fstring_field_edits(self, text: str, tree: ast.Expression, both_triples: bool):
        """(raw, edits) rewriting escaped constants and nested f-strings in a field."""
        lines = text.split("\n")
        starts = [0]
        for line in lines:
            starts.append(starts[-1] + len(line.encode("utf-8", "surrogatepass")) + 1)
        raw = text.encode("utf-8", "surrogatepass")

        def span(node: Any) -> Tuple[int, int]:
            return (starts[node.lineno - 1] + node.col_offset,
                    starts[node.end_lineno - 1] + node.end_col_offset)

        def segment(node: Any) -> str:
            start, end = span(node)
            return raw[start:end].decode("utf-8", "surrogatepass")

        edits: List[Tuple[int, int, str]] = []

        def visit(node: ast.AST) -> None:
            # No covered-span guard: an edited node returns without descending,
            # and location-less nodes (comprehension, arguments) would report
            # span (0, 0) and be skipped whenever an edit starts at column 0,
            # leaving escaped constants in their children unrewritten.
            start, end = span(node) if hasattr(node, "lineno") else (0, 0)
            if isinstance(node, ast.JoinedStr):
                if "\\" in segment(node) or (both_triples and "\n" in segment(node)):
                    body = self._joined_fstring_body(node, segment)
                    quote = None
                    if body is not None:
                        for candidate in ('"""', "'''"):
                            if candidate not in body and not body.endswith(candidate[0]):
                                quote = candidate
                                break
                    if quote is not None:
                        edits.append((start, end, f"f{quote}{body}{quote}"))
                    # Rebuilt or not, its text chunks are not standalone literals.
                    return
            if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
                seg = segment(node)
                if "\\" in seg or (both_triples and "\n" in seg):
                    edits.append((start, end,
                                  self._backslash_free_constant(node.value, encoded=both_triples and "\\" not in seg)))
                    return
            for child in ast.iter_child_nodes(node):
                visit(child)

        visit(tree.body)
        return raw, edits

    def _fstring_field_text(self, text: str) -> str:
        """*text* with any escaped string constant rewritten backslash-free before 3.12.

        An f-string replacement field could not contain a backslash before PEP 701, so the
        ``repr()`` _format_val falls back to for a multiline constant holding a form feed,
        a backslash or the like (#406) would not recompile there. A newline-bearing
        constant in a field holding both triple quotes is rewritten too: no outer quote
        can wrap it. Only the constants are rewritten; the rest of the expression is kept
        as written. A nested f-string is rebuilt triple-quoted as a whole — before 3.12
        its literal-text constants span the entire nested f-string, so replacing one as a
        standalone literal would drop the interpolation.
        """
        both_triples = '"""' in text and "'''" in text
        if self._supports("fstring_field_backslash") or ("\\" not in text and not (both_triples and "\n" in text)):
            return text
        try:
            tree = ast.parse(text, mode="eval")
        except SyntaxError:
            return text
        raw, edits = self._fstring_field_edits(text, tree, both_triples)
        pieces = []
        pos = 0
        for start, end, replacement in sorted(edits):
            if start < pos:             # overlapping edit: keep the first, drop the rest
                continue
            pieces.append(raw[pos:start])
            pieces.append(replacement.encode("utf-8", "surrogatepass"))
            pos = end
        pieces.append(raw[pos:])
        return b"".join(pieces).decode("utf-8", "surrogatepass")

    def _make_fstring_field(self, value: Any, conversion: str = "", spec: Any = None) -> _FStringField:
        """
        The field ``{value!r:spec}``, as the f-string a lone field is. The expression is set off
        by a space when it starts with a brace (``{ {1, 2} }``), which would be read as an escape.
        """
        text = self._fstring_field_text(str(value))
        if text.startswith("{"):
            text = f" {text} "
        piece = "{" + text + conversion + (f":{self._fstring_spec(spec)}" if spec is not None else "") + "}"
        quote = self._fstring_quote(piece)
        return _FStringField(f"f{quote}{piece}{quote}", piece)

    def _op_convert_value(self, instr: BytecodeInstruction):
        """3.13+: ``CONVERT_VALUE`` applies ``!s`` / ``!r`` / ``!a``; the ``FORMAT_*`` that follows writes the field."""
        arg = int(instr.arg) if instr.arg is not None else 0
        value = self._pop()
        self.stack.append(_ConvertedValue(str(value), self._FSTRING_CONVERSIONS.get(arg, "")))

    def _op_fstring(self, instr: BytecodeInstruction):
        opname = instr.opname
        conversion = ""
        spec = None
        if opname == "FORMAT_VALUE":
            # 3.9 to 3.12. arg: 0x03 = conversion (1 str, 2 repr, 3 ascii), 0x04 = a format spec on the stack
            arg = int(instr.arg) if instr.arg is not None else 0
            conversion = self._FSTRING_CONVERSIONS.get(arg & 0x03, "")
            if arg & 0x04:
                spec = self._pop()
        elif opname == "FORMAT_WITH_SPEC":
            spec = self._pop()                     # 3.13+: the spec is on top of the value
        value = self._pop()
        if isinstance(value, _ConvertedValue):
            conversion = value.conversion
        self.stack.append(self._make_fstring_field(value, conversion, spec))

    def _op_build_interpolation(self, instr: BytecodeInstruction):
        """3.14: ``BUILD_INTERPOLATION`` takes the value, its source text and (arg & 1) a format spec; arg >> 2 is the conversion."""
        arg = int(instr.arg) if instr.arg is not None else 0
        spec = self._pop() if arg & 1 else None
        written = self._pop()
        value = self._pop()
        if isinstance(value, _ConvertedValue):
            value = str(value)
        text = str(value)
        try:
            literal = ast.literal_eval(str(written))
            if isinstance(literal, str) and ast.dump(ast.parse(literal, mode="eval")) == ast.dump(ast.parse(text, mode="eval")):
                text = literal      # (the expression as it was written)
        except (ValueError, SyntaxError):
            pass
        if text.startswith("{"):
            text = f" {text} "
        piece = "{" + text + self._FSTRING_CONVERSIONS.get(arg >> 2, "") + (f":{self._fstring_spec(spec)}" if spec is not None else "") + "}"
        quote = self._fstring_quote(piece)
        self.stack.append(_TInterpolation(f"t{quote}{piece}{quote}", piece))

    def _op_build_template(self, instr: BytecodeInstruction):
        """3.14: ``BUILD_TEMPLATE`` takes the tuple of strings and the tuple of interpolations."""
        fields = self._pop()
        strings = self._pop()
        try:
            texts = ast.literal_eval(str(strings))
        except (ValueError, SyntaxError):
            texts = None
        pieces = fields.pieces if isinstance(fields, _TInterpolations) else ([] if str(fields) == "()" else None)
        if not isinstance(texts, tuple) or pieces is None or len(texts) != len(pieces) + 1:
            self._report(AMBIGUOUS_EXPRESSION, "a template string whose parts could not be read", instr)
            self.stack.append(self._unknown("a template string whose parts could not be read", "t''"))
            return
        parts = [self._format_fstring_part(repr(texts[0]))]
        for piece, text in zip(pieces, texts[1:]):
            parts.append(piece)
            parts.append(self._format_fstring_part(repr(text)))
        body = "".join(parts)
        quote = self._fstring_quote(body)
        self.stack.append(f"t{quote}{body}{quote}")

    def _op_build_string(self, instr: BytecodeInstruction):
        count = int(instr.arg) if instr.arg is not None else 0
        parts = []
        quote_in_field = False
        for _ in range(count):
            if self.stack:
                p_val = self.stack.pop()
                # Skip sentinels that might have leaked to the stack
                if (p_val is None or str(p_val) == "__SENTINEL_NULL__" or 
                    getattr(p_val, '__class__', None).__name__ == 'StackNULL'):
                    continue
                if isinstance(p_val, _FStringField):
                    p = p_val.piece
                    quote_in_field = quote_in_field or '"' in p
                else:
                    p = self._format_fstring_part(str(p_val))
                parts.insert(0, p)
        res = "".join(parts)
        # Before 3.12 a field cannot reuse the quote its f-string is written with, so a field
        # that holds a double quote needs another outer quote; a field holding a newline
        # needs a triple-quoted outer string.
        quote = self._fstring_quote(res) if quote_in_field or "\n" in res else '"'
        self.stack.append(_FString(f"f{quote}{res}{quote}", res))
        # ── jumps / control flow ───────────────────────────────────────

    def _is_value_jump_to_return(self, instr: BytecodeInstruction, target) -> bool:
        """
        True for a forward jump that carries a value to a `RETURN_VALUE`: the arm of a conditional expression
        whose other arm returns its own copy of that instruction (`return ((x) if g else y) if f else z` on 3.9).
        """
        if instr.opname not in ("JUMP_FORWARD", "JUMP_ABSOLUTE") or not isinstance(target, int) \
                or target <= instr.offset or len(self.stack) != 1:
            return False
        if isinstance(self.stack[-1], tuple):
            return False                        # a marker (loop iterator, `with` state), not a value
        landing = next((i for i in self.instructions if i.offset == target), None)
        return landing is not None and landing.opname == "RETURN_VALUE"

    def _early_continue_ends_if(self, instr: BytecodeInstruction, body_start: int) -> bool:
        """Whether the back-jump at *instr* is an early `continue` ending an `if`, with more loop body after it.

        The body ends in a try/except, so no closing back-edge follows: the
        jump is a statement, not the loop's own edge, even when the `if`
        body has statements (#444).
        """
        if self.pc >= len(self.instructions) or not self.blocks:
            return False
        next_ins = self.instructions[self.pc]
        if self.blocks[-1][1] != "if" or self.blocks[-1][0] != next_ins.offset:
            return False
        if next_ins.opname in ("RERAISE", "PUSH_EXC_INFO"):
            return False
        return (next_ins.offset < self._loop_end_after(body_start)
                and self._is_innermost_while_head(body_start, instr.offset))

    def _jump_to_while_head(self, instr: BytecodeInstruction, body_start: int) -> None:
        """A jump back to a registered `while` head: emit a `continue` when it is one, else nothing.

        An `if` still open and empty at the loop's last jump back is a body
        statement ending in `continue` (`if c: return x` as the last
        statement compiles to `if not c: continue`), as is an early
        `continue` ending an `if` with more body after it (#444).
        """
        last = next((ln.strip() for ln in reversed(self.reconstructed) if ln.strip()), "")
        empty_if = (self.blocks and self.blocks[-1][1] == "if" and self.blocks[-1][0] > instr.offset
                    and last.startswith("if ") and last.endswith(":"))
        if empty_if or self._early_continue_ends_if(instr, body_start):
            self._append_reconstructed("continue")

    def _handler_break_jump(self, instr: BytecodeInstruction) -> None:
        """A `break` in an except clause of a `while`; clause-final, it closes the clause (#449)."""
        self._append_reconstructed("break")
        later_clause = any(
            x.opname == "CHECK_EXC_MATCH" or x.offset in self.prescan.bare_clause_entries
            for x in self.instructions[self.pc:self.pc + 6])
        if not later_clause and not self._exit_ends_an_if(self.pc, instr):
            self._close_except_clause()

    def _op_jump(self, instr: BytecodeInstruction):
        """
        Handle jump opcodes and reconstruct high-level control flow constructs (break, continue, else, while),
        updating the decompiler's block stack, indentation, and reconstructed output.
        
        Forward jumps:
        - If the jump lands at or beyond the end of an enclosing `while`/`for` block, emit `break`.
        - If the forward jump is not an exception-handler jump and matches the end of a previously opened `if`
          header, close any inner `if`/`else` branches, emit a `pass` when required for empty headers,
          decrease indentation for the matched `if`, and emit an `else:` block with adjusted indentation.
          Does nothing for exception-handler jump offsets.
        
        Backward jumps (loop back-edges):
        - If the jump is an exception-handler back-jump, do not treat it as a loop back-edge (may emit
          `continue` when it represents an explicit continue inside a handler).
        - If a prescan already recorded a `while` header for this loop, leave it unchanged.
        - Otherwise, suppress duplicated condition bytecode produced by certain CPython layouts,
          drain any extra expressions pushed by the duplicated condition from the expression stack,
          and retroactively rewrite the most recently emitted `if` header into a `while` header.
        
        Parameters:
            instr (BytecodeInstruction): The disassembled jump instruction to handle.
        
        """
        if instr.offset in self.prescan.loop_exit_jumps:
            return
        opname = instr.opname
        jump_target = self._get_jump_target(instr)

        if instr.offset in self.prescan.exc_handler_break_offsets:
            self._handler_break_jump(instr)
            return

        if self._is_value_jump_to_return(instr, jump_target):
            self._op_return_value(instr)    # the value the jump carries is returned where it lands
            return

        # Detect `break`: forward jump that lands at the exact end of a while/for loop.
        if instr.opname in ("JUMP_FORWARD", "JUMP_ABSOLUTE") and isinstance(jump_target, int) and jump_target > instr.offset:
            self._forward_jump(instr, jump_target)
            return
        # detect while loop.
        # 3.11+ CPython compiles `while cond: body` as:
        #   A:  <condition>; POP_JUMP_IF_FALSE(end)  ← condition check #1
        #   B:  <body>
        #   C:  <condition>; POP_JUMP_IF_FALSE(end-2) ← condition check #2 (dup)
        #   D:  JUMP_BACKWARD(B)
        #   end-2: RETURN_CONST None  (loop-exhausted path — suppress)
        #   end:   RETURN_CONST None  (skipped path — suppress)
        # When we see JUMP_BACKWARD(B) we:
        #   1. Find the start of the duplicated condition block (first
        #      instruction at or after B whose offset is ≥ the last body
        #      instruction + 2). Anything from there through JUMP_BACKWARD
        #      is duplicate — register those offsets for suppression.
        #   2. Retroactively rewrite the 'if' header → 'while'.
        #   3. Drain spurious stack items pushed by the dup condition.
        if self._is_backward_instruction(instr):
            body_start = jump_target

            # 3.9/3.10: `break` out of a `for` loop that ends an enclosing loop's body drops the iterator and
            # jumps straight back to that loop's head
            prev = self.instructions[self.pc - 2] if self.pc >= 2 else None
            if self._is_break_to_enclosing_head(instr, prev, jump_target):
                self._append_reconstructed("break")
                return

            # JUMP_BACKWARD instructions that exit except/finally
            # handlers (they jump to a finally-merge label) must NOT be
            # treated as loop back-edges.  Skip them silently.
            # Exception: if they are a 3.9-style explicit 'continue' inside
            # a handler body, emit 'continue' before returning.
            if instr.offset in self.prescan.exc_handler_jump_offsets:
                if instr.offset in self.prescan.exc_handler_continue_offsets:
                    self._append_reconstructed("continue")
                    # A clause-final `continue` closes the clause, unless a
                    # later clause follows or the clause goes on after an
                    # `if` this exit ends: leaving it open leaks its indent
                    # into the code after the loop (#444, 3.10/3.11).
                    later_clause = any(
                        x.opname == "CHECK_EXC_MATCH" or x.offset in self.prescan.bare_clause_entries
                        for x in self.instructions[self.pc:self.pc + 6])
                    if not later_clause and not self._exit_ends_an_if(self.pc, instr):
                        self._close_except_clause()
                return

            # A `continue`, or the end of an if/else branch threaded to the loop head.
            if instr.offset in self.prescan.inner_back_jumps:
                self._emit_inner_back_jump(instr, self.prescan.inner_back_jumps[instr.offset])
                return

            if self._is_continue_in_loop_else(instr, body_start):
                self._append_reconstructed("continue")
                return

            # If the prescan successfully identified the loop guard
            # (guard_offset in _while_header_targets), it already arranged for
            # the POP_JUMP_IF_FALSE handler to open a "while" block instead of
            # an "if" block.  Nothing more to do — just return.
            if body_start in self.prescan.while_header_targets:
                self._jump_to_while_head(instr, body_start)
                return  # prescan handled it

            self._rewrite_if_as_while(instr, body_start)
            return  # never treat JUMP_BACKWARD as else-opener

        # ── no-ops ─────────────────────────────────────────────────────

    def _op_no_op(self, instr: BytecodeInstruction):
        pass

    def _while_true_block_end(self, nop_body_start: int) -> int:
        """Offset where a `while True:` block headed at *nop_body_start* ends."""
        loop_end = self._loop_end_after(nop_body_start)
        if nop_body_start in self.prescan.while_true_loop_nops and any(
                canonical < nop_body_start and self._loop_end_after(canonical) > loop_end
                for canonical in self.prescan.while_true_loop_nops):
            # An enclosing canonical loop shares this head as its body
            # start: extending to the cold handler would swallow its
            # tail (#449).
            return loop_end
        merges = self.prescan.push_exc_to_finally_merge
        # No tail: the merge is the loop end itself, the body breaks
        # straight to it and the handler continues to the head.
        break_jumps = [ins.offset for ins in self.instructions
                       if "JUMP" in ins.opname
                       and nop_body_start < ins.offset < loop_end
                       == self._get_jump_target(ins)]
        no_tail = loop_end in merges and break_jumps and all(
            ins.opname in ("NOP", "CACHE", "NOT_TAKEN") or "JUMP" in ins.opname
            for ins in self.instructions
            if break_jumps[0] < ins.offset < loop_end) and not any(
            ins.opname == "FOR_ITER" and ins.offset < nop_body_start
            and isinstance(self._get_jump_target(ins), int)
            and self._get_jump_target(ins) > loop_end
            for ins in self.instructions)
        if no_tail or any(nop_body_start < merge < loop_end for merge in merges):
            # The handler is deferred at a merge inside the loop, before
            # the tail: the block closes at its closing back-edge and
            # post-loop code stays outside (#449).
            return loop_end
        if self._supports("cold_handlers") and not self._supports("inverted_loop_guards"):
            # Cold handlers sit past the code after the loop: when the
            # furthest jump back to this head is a handler `continue`,
            # the while block must stay open until it, or the try body
            # (whose block ends at the handler) swallows the tail and
            # post-loop code (#444). An enclosing `for` is the #444
            # shape itself, where the shorter end is load-bearing.
            back = [ins for ins in self.instructions
                    if self._is_backward_instruction(ins)
                    and self._get_jump_target(ins) == nop_body_start]
            enclosing_for = any(
                ins.opname == "FOR_ITER" and ins.offset < nop_body_start
                and isinstance(self._get_jump_target(ins), int)
                and self._get_jump_target(ins) > loop_end
                for ins in self.instructions)
            # A conditional `break` with more try-body code after it
            # (the retry-loop shape) renders through the shorter end;
            # extending it loses that break. The tail shape's break
            # is the try body's last jump, landing on the merge NOP.
            # Only an actual jump counts: `_get_jump_target` returns an
            # integer operand for non-jumps too, so a comparison or a
            # large constant inside the try would otherwise read as an
            # exit target and block the extension (#444). A `pass` after
            # the break-if puts a NOP next, as the tail shape's merge
            # does; there the fall-through is still inside the protected
            # try body, while the tail shape's fall-through is the code
            # after the try, outside that try's protected range. The
            # range must be the loop's own try (an enclosing try also
            # covers the tail shape's merge NOP), and the raising
            # statement must not sit in a further nested try (that shape
            # renders through the extension, not the shorter end).
            entries = self._exception_entries() or []
            # Handlers whose clause continues this loop: the protected
            # range must belong to one of those tries, not an enclosing
            # try whose range also covers the merge NOP.
            continue_handlers = set()
            for ins in back:
                if ins.offset in self.prescan.exc_handler_continue_offsets:
                    handler = max((x.offset for x in self.instructions
                                   if x.opname == "PUSH_EXC_INFO" and x.offset < ins.offset),
                                  default=None)
                    if handler is not None:
                        continue_handlers.add(handler)
            mid_break = any(
                nop_body_start < ins.offset < loop_end
                and "JUMP" in ins.opname
                and not self._is_backward_instruction(ins)
                and isinstance(self._get_jump_target(ins), int)
                and self._get_jump_target(ins) >= loop_end
                and k + 1 < len(self.instructions)
                and not self.instructions[k + 1].opname.startswith("JUMP")
                and (self.instructions[k + 1].opname not in ("NOP", "POP_TOP")
                     or (any(e.start <= self.instructions[k + 1].offset < e.end
                             and not e.lasti and e.target in continue_handlers
                             for e in entries)
                         and not any(self.instructions[k + 1].offset < e.start < loop_end
                                     and e.end <= loop_end and not e.lasti
                                     and e.target not in continue_handlers
                                     for e in entries)))
                for k, ins in enumerate(self.instructions))
            if back and not enclosing_for and not mid_break and \
                    max(back, key=lambda ins: ins.offset).offset in \
                    self.prescan.exc_handler_continue_offsets:
                loop_end = max(loop_end, max(ins.offset for ins in back) + 2)
        return loop_end

    def _is_alias_while_head(self, instr: BytecodeInstruction) -> bool:
        """An alias head of a loop already opened at its canonical NOP, or a `pass` head equivalent to the loop NOP before it (#449)."""
        return (self.prescan.while_header_targets.get(instr.offset) == -1
                and instr.offset not in self.prescan.try_nop_offsets
                and instr.offset not in self.prescan.while_true_loop_nops
                and (self._canonical_loop_nop(instr.offset) in self.prescan.while_true_loop_nops
                     or any(earlier < instr.offset
                            and self._equivalent_while_heads(earlier, instr.offset)
                            for earlier in self.prescan.while_header_targets)))

    def _op_nop(self, instr: BytecodeInstruction):
        if self._is_alias_while_head(instr):
            return
        opname = instr.opname
        # NOP in CPython 3.11+ serves several roles:
        #   1. try-block entry marker — any NOP whose offset is in
        #      _try_nop_offsets (which includes the body-opening NOP for the outermost
        #      try, plus any inner NOPs detected by _prescan_try_structure).
        #   2. while-True loop header — when the NOP is the body_start of a
        #      while-True loop identified by _prescan_while_loops (sentinel -1).
        # Regular while-loops (while cond: body) do NOT trigger here; they
        # are detected retroactively by the JUMP_BACKWARD handler.
        # The body-opening NOP is the outermost try's only when the prescan tied it to a
        # handler or a finally merge: a leading `pass` is a NOP at the same offset, and
        # nothing maps it, while the try after it has a NOP of its own.  (The outer try
        # of a nested pair is mapped by _prescan_outer_finally / _outer_handler_map.)
        heads_while_true = instr.offset not in self.prescan.try_nop_offsets and any(
            go == -1 and bs in (instr.offset, instr.offset + 2)
            for bs, go in self.prescan.while_header_targets.items()
        )
        is_try_nop = (
            (instr.offset == self._first_body_offset() and not heads_while_true
             and (instr.offset in self.prescan.nop_to_push_exc
                  or instr.offset in self.prescan.nop_to_finally_merge)) or
            instr.offset in self.prescan.try_nop_offsets
        )
        if is_try_nop:
            if self._has_exception_handler():
                # Find the PUSH_EXC_INFO that handles THIS try body, using
                # the exception-table-derived map from prescan.  Fall back to
                # scanning for the nearest PUSH_EXC_INFO if the map is empty.
                nop_map = self.prescan.nop_to_push_exc
                next_pei = nop_map.get(instr.offset, -1)
                # try/finally with no except: the handler is only a re-raise wrapper,
                # so the prescan recorded where the finally body starts instead.
                finally_only = self.prescan.nop_to_finally_merge.get(instr.offset)
                if next_pei < 0 and finally_only is None:
                    for ins in self.instructions:
                        if ins.opname == "PUSH_EXC_INFO" and ins.offset > instr.offset:
                            if ins.offset not in self.prescan.suppress_push_exc_offsets:
                                next_pei = ins.offset
                                break
                # Only emit try: if not already inside a try block
                already_in_try = any(b[1] in ("try_body",) for b in self.blocks)
                if not already_in_try or instr.is_jump_target or instr.offset != self._first_body_offset():
                    self._append_reconstructed("try:")
                    if next_pei > 0:
                        self.emit.pei_indents[next_pei] = self.indent_level
                    self.indent_level += 1
                    if next_pei > 0:
                        # Use the finally-merge label as block end when present
                        pef_map = self.prescan.push_exc_to_finally_merge
                        merge = None
                        for m_off, targets in pef_map.items():
                            if next_pei in targets:
                                merge = m_off
                                break
                        if merge is not None and merge > instr.offset:
                            block_end = merge
                        else:
                            block_end = next_pei
                            for j_ins in self.instructions:
                                if j_ins.offset >= instr.offset:
                                    break
                                # Only FOR_ITER is a definite loop boundary;
                                # conditional jumps inside except handlers are not.
                                if j_ins.opname not in ("FOR_ITER",):
                                    continue
                                t = self._get_jump_target(j_ins)
                                if isinstance(t, int) and t > instr.offset and t < block_end:
                                    block_end = t
                        self.blocks.append((block_end, "try_body"))
                    elif finally_only is not None:
                        self.blocks.append((finally_only, "try_body"))
                return

        # while True: — NOP is the body_start of a while-True loop.
        # This covers:
        #   (a) any offset where _prescan_while_loops set the sentinel guard -1,
        #       e.g. an inner "while True:" loop at a NOP inside a function body.
        #   (b) Python 3.12: the NOP at body_start-2 (is_jt=False) precedes the
        #       actual back-edge target (body_start, is_jt=True).  The prescan
        #       stores body_start (the JUMP_BACKWARD target), so we also match when
        #       instr.offset + 2 is in _while_true_body_starts.
        #   (c) the body-opening NOP: the entire function body is an unconditional loop
        #       (old fallback path, kept for older Python version compatibility).
        _while_header_targets = self.prescan.while_header_targets
        _while_true_body_starts = {
            bs for bs, go in _while_header_targets.items() if go == -1
        }
        # Determine if this NOP is the while-True header.
        # Case A: this NOP's offset IS the prescan body_start (common for older/current patterns).
        # Case B: this NOP's offset+2 IS the prescan body_start (Python 3.12 where the NOP
        #         precedes the actual JUMP_BACKWARD target by 2 bytes, but has is_jt=False).
        nop_is_while_true = instr.offset in _while_true_body_starts
        nop_body_start = instr.offset  # actual back-edge target for loop_end search
        # Case B only when the body_start is a body instruction, or the NOP of a
        # try that opens the loop body: on 3.14+ the body_start is the loop's
        # own NOP, so a `pass` right before the loop would otherwise match
        # case B and wrap it in a second `while True:`.
        after = next((ins for ins in self.instructions
                      if ins.offset == instr.offset + 2), None)
        after_is_try_nop = after is not None and (
            after.offset in self.prescan.try_nop_offsets
            or after.offset in self.prescan.nop_to_push_exc
            or after.offset in self.prescan.nop_to_finally_merge)
        if (not nop_is_while_true and (instr.offset + 2) in _while_true_body_starts
                and after is not None and (after.opname != "NOP" or after_is_try_nop)):
            nop_is_while_true = True
            nop_body_start = instr.offset + 2

        if nop_is_while_true:
            self._append_reconstructed("while True:")
            self.indent_level += 1
            # The loop ends just past its closing back-edge. A handler
            # `continue` in the cold handler table jumps back too, but it is
            # not the closing edge unless it is the only one (#444).
            loop_end = self._while_true_block_end(nop_body_start)
            self.blocks.append((loop_end, "while"))
            _wte = self.prescan.while_true_ends
            _wte.add(loop_end)
            self.prescan.while_true_ends = _wte
            return

        # Old body-opening fallback: function body IS a while-True loop but was not
        # caught by _prescan_while_loops (e.g., no is_jump_target on the NOP).
        # The back-edge must land on this NOP (3.15) or on the body instruction
        # right after it: a leading `pass` before a `for`/`while` loop also has a
        # backward jump in the body, but its target is that loop's own head (a
        # FOR_ITER, a guard, or the loop's NOP), not this one.
        if instr.offset == self._first_body_offset():
            back_targets = {self._get_jump_target(ins) for ins in self.instructions
                            if self._is_backward_instruction(ins)}
            after = next((ins for ins in self.instructions
                          if ins.offset == instr.offset + 2), None)
            heads_loop = instr.offset in back_targets or (
                instr.offset + 2 in back_targets
                and instr.offset + 2 not in _while_header_targets
                and after is not None and after.opname != "NOP")
            if heads_loop and not self._loop_cond_before_body(instr.offset + 2):
                self._append_reconstructed("while True:")
                self.indent_level += 1
                end_offset = self._find_jump_backward_end()
                if end_offset > 0:
                    self.blocks.append((end_offset, "while"))
                    self.prescan.while_true_ends.add(end_offset)

    def _is_continue_in_loop_else(self, instr: BytecodeInstruction, head: int) -> bool:
        """
        Whether a jump back to a `for` or `while` loop's head ends an `else` clause while the loop body goes on after the
        clause (`for ...: ... else: continue` followed by code). It is the only jump back to the head, so nothing
        marks it as a `continue`: the clause would be written as `pass`, or without its last statement.
        """
        # (the jump may land on an EXTENDED_ARG prefix of a long FOR_ITER, which the 3.9 disassembler leaves out)
        instrs = self.instructions
        index = next((k for k, i in enumerate(instrs) if i.offset >= head), None)
        while index is not None and index + 1 < len(instrs) and instrs[index].opname == "EXTENDED_ARG":
            index += 1
        head_instr = None if index is None or instrs[index].offset - head > 6 else instrs[index]
        if head_instr is None or not self.blocks or self.blocks[-1][1] != "else":
            return False
        if head_instr.opname == "FOR_ITER":
            exit_target = self._get_jump_target(head_instr)
        else:                       # a `while` loop: where its first test jumps when the condition fails
            guard = next((i for i in self.instructions if head <= i.offset < instr.offset
                          and i.opname.startswith("POP_JUMP") and self._get_jump_target(i) > instr.offset), None)
            exit_target = self._get_jump_target(guard) if guard is not None else None
        k = self.pc
        while k < len(self.instructions) and self.instructions[k].opname in _WHILE_TRIVIAL_OPS:
            k += 1
        if not isinstance(exit_target, int) or k >= len(self.instructions):
            return False
        following = self.instructions[k].offset
        return self.blocks[-1][0] <= following < exit_target

    def _emit_inner_back_jump(self, instr: BytecodeInstruction, loop_end: int) -> None:
        """
        Emit the source for a backward jump that does not close its loop.

        * It ends an `if` body that already has statements: the code after it up to
          the loop's back-edge is the `else` branch, so open `else:`.
        * It is the whole body of an `if`: that is a `continue`.
        * It sits anywhere else with loop-body code after it: `continue`.
        * Nothing but the back-edge follows: the jump is redundant, emit nothing.

        Parameters:
            instr: the inner backward jump.
            loop_end: offset of the back-edge that closes the loop.
        """
        # A jump out of a `while` body to the head of the loop around it is a `break`: the
        # compiler threads the loop's exit on to that head when nothing follows the loop.
        target = self._get_jump_target(instr)
        if isinstance(target, int) and self._is_break_out_of_while(instr, target):
            self._append_reconstructed("break")
            return
        nxt_off = self.instructions[self.pc].offset if self.pc < len(self.instructions) else -1
        k = self.pc
        while k < len(self.instructions) and self.instructions[k].opname in _WHILE_TRIVIAL_OPS:
            k += 1
        next_real = self.instructions[k].offset if k < len(self.instructions) else -1
        has_more = 0 <= next_real < loop_end

        last_idx = len(self.reconstructed) - 1
        while last_idx >= 0 and not self.reconstructed[last_idx].strip():
            last_idx -= 1
        body_empty = last_idx >= 0 and self.reconstructed[last_idx].strip().endswith(":")

        ends_if = bool(self.blocks) and self.blocks[-1][1] == "if" and self.blocks[-1][0] == nxt_off
        # An `if`/`else` that is the last statement of this `if` branch ends here too: its
        # `else:` blocks close with the branch, and the jump ends the enclosing `if` body.
        nested_elses = 0
        while (not ends_if and nested_elses < len(self.blocks) - 1
               and self.blocks[-1 - nested_elses][1] == "else"
               and self.blocks[-1 - nested_elses][0] == nxt_off):
            nested_elses += 1
            outer = self.blocks[-1 - nested_elses]
            ends_if = outer[1] == "if" and outer[0] == nxt_off
        if ends_if and body_empty and not nested_elses:
            self._append_reconstructed("continue")
        elif ends_if and has_more:
            if body_empty:
                # (an `else:` that is still empty is the one this jump is the body of: a `continue`)
                self._append_reconstructed("continue")
            for _ in range(nested_elses):
                self.blocks.pop()
                self.indent_level -= 1
            self.blocks.pop()
            self.indent_level -= 1
            self._append_reconstructed("else:")
            self.indent_level += 1
            else_end = self._else_end_with_break_tail(instr, loop_end)
            if nested_elses:
                # The branch ended in an inner `if`/`else`: the `then` branches of the chain jump to the
                # code after it, which is where this `else:` ends.
                chain_end = min((t for t in (self._get_jump_target(x) for x in self.instructions
                                             if x.offset < instr.offset and "JUMP" in x.opname
                                             and not self._is_backward_instruction(x))
                                 if isinstance(t, int) and nxt_off < t < else_end), default=None)
                if chain_end is not None:
                    else_end = chain_end
            # (an `else:` cannot run past the `if` or `else` branch it sits in)
            else_end = self._clip_else_end(instr.offset, else_end)
            self.blocks.append((else_end, "else"))
        elif not ends_if and has_more:
            self._append_reconstructed("continue")

    def _is_for_head(self, offset: int) -> bool:
        """Whether *offset* is where a `for` loop's FOR_ITER (with its EXTENDED_ARG prefixes) starts."""
        instrs = self.instructions
        index = next((k for k, i in enumerate(instrs) if i.offset == offset), None)
        while index is not None and index + 1 < len(instrs) and instrs[index].opname == "EXTENDED_ARG":
            index += 1
        return index is not None and instrs[index].opname == "FOR_ITER"

    def _is_threaded_break(self, offset: int, target: int, body_start: int) -> bool:
        """
        Whether the backward jump at *offset* to *target*, made from the body of the `while` loop whose
        body starts at *body_start*, goes to the head of a loop around it (a `for`, or an enclosing
        `while`) and so is a `break`; inside the loop a jump back is a `continue`.
        """
        if target >= body_start:
            return False
        if self._is_for_head(target):
            return True
        heads = self.prescan.while_header_targets
        # (3.11 may list one loop under two offsets, with the same guard)
        around = {bs for bs, guard in heads.items()
                  if bs < body_start and guard != heads.get(body_start) and offset < self._loop_end_after(bs)}
        return bool(around) and self._is_while_head(target, only=around)

    def _is_break_out_of_while(self, instr: BytecodeInstruction, target: int) -> bool:
        """
        Whether the backward jump *instr* to *target* is a `break` out of the `while` loop it sits in
        (see `_is_threaded_break`), as opposed to one that ends the branch the loop ends.
        """
        for body_start, guard in self.prescan.while_header_targets.items():
            if not body_start < instr.offset:
                continue
            guard_ins = self._instruction_at(guard) if guard >= 0 else None
            exit_to = self._get_jump_target(guard_ins) if guard_ins is not None else None
            # (an inverted guard jumps into the body: the loop's exit is the code after its back-edge)
            if isinstance(exit_to, int) and body_start < exit_to <= instr.offset:
                continue
            if not self._is_threaded_break(instr.offset, target, body_start):
                continue
            # (past the loop's closing back-edge only a jump that the body's own `if` reaches is a break)
            loop_end = self._loop_end_after(body_start)
            if instr.offset < loop_end:
                return True
            if instr.offset == loop_end and any(
                    body_start <= x.offset < loop_end and x.offset != guard
                    and x.offset not in self.prescan.while_body_offsets
                    and "JUMP" in x.opname and self._get_jump_target(x) == instr.offset
                    for x in self.instructions):
                return True
        return False

    def _else_end_with_break_tail(self, instr: BytecodeInstruction, loop_end: int) -> int:
        """
        Where the `else:` opened at the inner back-jump *instr* ends.

        Normally at the loop's closing back-edge *loop_end*. A `break` (or the `return` that the
        compiler copies in its place when the loop is the last thing in the function) sits after
        that back-edge, still inside the loop: it belongs to the same branch, so the `else:`
        runs on to the loop's exit.
        """
        instrs = self.instructions
        index = next((k for k, i in enumerate(instrs) if i.offset == self._get_jump_target(instr)), None)
        while index is not None and index + 1 < len(instrs) and instrs[index].opname == "EXTENDED_ARG":
            index += 1  # (the jump lands on the prefix of a long FOR_ITER)
        head = None if index is None else instrs[index]
        if head is None or head.opname != "FOR_ITER":
            return loop_end
        exit_offset = self._get_jump_target(head)
        return exit_offset if isinstance(exit_offset, int) and exit_offset > loop_end + 2 else loop_end

    def _lowered_tail_if(self, instr: BytecodeInstruction, jump_target: int):
        """
        Recognize a tail `if` that 3.11+ lowered to `POP_JUMP_IF_TRUE body; JUMP_BACKWARD head; body`.

        A conditional jump cannot go backward there, so `if cond: body` at the end
        of a loop body is compiled as "jump over the back-jump when cond is true".

        Returns:
            (index of the back-jump, offset of the loop's closing back-edge), or None.
        """
        if instr.opname not in ("POP_JUMP_IF_TRUE", "POP_JUMP_IF_NOT_NONE"):
            return None
        k = self.pc
        while k < len(self.instructions) and self.instructions[k].opname in _WHILE_TRIVIAL_OPS:
            k += 1
        if k >= len(self.instructions):
            return None
        back = self.instructions[k]
        loop_end = self.prescan.inner_back_jumps.get(back.offset)
        if loop_end is None or jump_target != back.offset + 2 or back.offset + 2 >= loop_end:
            return None
        return k, loop_end

    def _closing_back_edge_for(self, instr: BytecodeInstruction, target: int):
        """
        For a conditional jump that goes backward to a loop head (3.9/3.10 thread a
        tail `if` straight to the head), return the offset of the unconditional
        back-edge that closes that loop later in the code, or None.
        """
        best = None
        for i, ins in enumerate(self.instructions):
            if ins.offset <= instr.offset or not self._is_backward_instruction(ins):
                continue
            if ins.opname.startswith("POP_JUMP") or self._get_jump_target(ins) != target:
                continue
            if self._is_handler_exit_back_jump(i):
                continue
            if (not ins.is_jump_target and i > 0 and self.instructions[i - 1].opname
                    in ("JUMP_FORWARD", "JUMP_ABSOLUTE", "RERAISE")
                    and any(other.offset > ins.offset
                            and self._is_backward_instruction(other)
                            and not other.opname.startswith("POP_JUMP")
                            and self._get_jump_target(other) == target
                            for other in self.instructions)
                    and any(instr.offset < x.offset < ins.offset
                            and x.opname in ("SETUP_FINALLY", "PUSH_EXC_INFO")
                            for x in self.instructions)):
                # The unreachable `else: continue` the guard was threaded
                # past: the `if` body runs to the loop's real closing
                # edge, tail included (#449). A lone such back-edge is
                # the loop's own closing edge after a `break`.
                continue
            if best is None or ins.offset < best:
                best = ins.offset
        return best

    @staticmethod
    def _negate_condition(cond: str) -> str:
        """
        Return source text for the logical negation of a condition expression.

        Only a leading `not` is stripped; comparisons are never rewritten to their
        "opposite" operator, because that is not semantics-preserving in general.
        """
        try:
            node = ast.parse(cond.strip(), mode="eval").body
        except SyntaxError:
            return f"not ({cond})"
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return cond.strip()[len("not"):].strip()
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            swapped = {ast.Is: ast.IsNot, ast.IsNot: ast.Is, ast.In: ast.NotIn, ast.NotIn: ast.In}.get(type(node.ops[0]))
            if swapped is not None:  # exact complements by language definition
                node.ops[0] = swapped()
                return ast.unparse(node)
        if isinstance(node, (ast.Name, ast.Attribute, ast.Call, ast.Subscript, ast.Constant)):
            return f"not {cond.strip()}"
        return f"not ({cond.strip()})"

    def _loop_exit_break_index(self, instr: BytecodeInstruction, jump_target: int):
        """
        Recognize a conditional jump that leaves the innermost `while` loop, i.e.
        a conditional `break` (3.14 compiles `if cond: break` and
        `if cond: ... else: break` at the end of a loop body this way).

        The jump qualifies when its target is at or beyond the end of the
        innermost `while` loop and that loop ends in a backward jump.

        Returns:
            None if this jump is not a loop exit. Otherwise the index of the
            loop's back-edge instruction when the jump is immediately followed by
            it (so the caller can consume it), or -1 when more code follows.
        """
        loop_end = None
        for end, btype in reversed(self.blocks):
            if btype in ("while", "for"):
                if btype == "while":
                    loop_end = end
                break
        if loop_end is None or not isinstance(jump_target, int) or jump_target < loop_end:
            return None
        last = next((i for i in reversed(self.instructions) if i.offset < loop_end), None)
        if last is None or not self._is_backward_instruction(last):
            return None
        idx = self.pc
        while idx < len(self.instructions) and self.instructions[idx].opname in _WHILE_TRIVIAL_OPS:
            idx += 1
        if idx < len(self.instructions) and self.instructions[idx] is last:
            return idx
        return -1

    def _forward_jump(self, instr: BytecodeInstruction, jump_target: int) -> None:
        """A forward jump: a `break` when it lands past the end of the innermost loop, else the `else:` that follows an `if`."""
        # A `break` to the loop-exit block the compiler laid out
        # before the handlers lands inside the while block's range
        # (which ends where the handlers do), so the end check
        # below misses it and the `if` inverts to pass/else (#451).
        if (instr.offset not in self.prescan.exc_handler_jump_offsets
                and any(b_type in ("while", "for") for _b_off, b_type in self.blocks)
                and jump_target in {block[0] for block in
                                    self.prescan.relocated_exits.values() if block}):
            self._append_reconstructed("break")
            return
        matched_while = False
        matched_b_type = None
        for b_off, b_type in reversed(self.blocks):
            if b_type in ("while", "for") and jump_target >= b_off:
                self._append_reconstructed("break")
                matched_while = True
                matched_b_type = b_type
                break
            if b_type in ("while", "for"):
                break  # only check innermost loop

        if matched_while:
            # Python 3.9: a break from a for-loop emits:
            #   POP_TOP (pops the iterator) + JUMP_ABSOLUTE(past_end) + JUMP_ABSOLUTE(for_head)
            # The last JUMP_ABSOLUTE is dead/unreachable but will be processed next.
            # Suppress it so the backward-jump handler doesn't retroactively rewrite
            # the preceding `if` block header to `while`.
            if matched_b_type == "for" and self.pc < len(self.instructions):
                nxt = self.instructions[self.pc]
                if (not nxt.is_jump_target
                        and "JUMP" in nxt.opname
                        and isinstance(self._get_jump_target(nxt), int)
                        and self._get_jump_target(nxt) <= nxt.offset):
                    _fb = self.prescan.finally_body_suppress
                    _fb.add(nxt.offset)
                    self.prescan.finally_body_suppress = _fb
            return
        if instr.offset not in self.prescan.exc_handler_jump_offsets:
            self._forward_jump_else(instr, jump_target)
        return

    def _close_blocks_above_if(self, matched_bi: int, jump_target: int, next_offset: int) -> None:
        """Force-close blocks nested inside the matched `if`, stopping at outer structural blocks."""
        if matched_bi is not None:
            # Force close any blocks nested INSIDE (above) the matched if block.
            # Only pop interior 'if' blocks — stop at any outer structural block
            # (else, while, for, try_body, etc.) which we must NOT collapse.
            while len(self.blocks) - 1 > matched_bi:
                cb_end, cb_type = self.blocks[-1]
                if cb_type == "try_body" and cb_end == jump_target:
                    # The try ending the `if` branch rejoins where the
                    # branch jumps to: its handlers are written here,
                    # before the `else:`, not at that label after it
                    # (#449).
                    self.blocks.pop()
                    self.indent_level -= 1
                    self.prescan.finally_merge_offsets.discard(cb_end)
                    self.prescan.except_only_merge_offsets.discard(cb_end)
                    self._emit_deferred_finally(cb_end, self.indent_level)
                    continue
                # Stop if we hit a block that is not an inner if/else branch
                # (a `with` whose exit handler is hidden ends at this jump too)
                if cb_type not in ("if", "else") and not (
                        cb_type == "with" and self.blocks[-1][0] < next_offset
                        and not self._supports("exception_table")):
                    break
                self.blocks.pop()
                if cb_type not in _NO_PASS_TYPES:
                    last_idx = len(self.reconstructed) - 1
                    while last_idx >= 0 and not self.reconstructed[last_idx].strip():
                        last_idx -= 1
                    if last_idx >= 0 and self.reconstructed[last_idx].strip().endswith(":"):
                        self._append_reconstructed("pass")
                if cb_type not in _NO_INDENT_TYPES:
                    self.indent_level -= 1


    def _forward_jump_else(self, instr: BytecodeInstruction, jump_target: int) -> None:
        """Reconstruct the `else:` a non-break forward jump opens, when a matching `if` is open."""
        next_offset = -1
        nxt = self.pc
        # (a `with` block's exception handler, hidden, may sit between the jump and the else)
        while (nxt < len(self.instructions)
               and self.instructions[nxt].offset in (
                   self.prescan.finally_body_suppress
                   | self.prescan.handler_section_suppress)):
            nxt += 1
        if nxt < len(self.instructions):
            next_offset = self.instructions[nxt].offset

        matched_bi = None
        for bi in range(len(self.blocks)-1, -1, -1):
            if self.blocks[bi][1] == "if" and self.blocks[bi][0] == next_offset:
                matched_bi = bi
                break
        if matched_bi is None:
            return
        self._close_blocks_above_if(matched_bi, jump_target, next_offset)
        if matched_bi != len(self.blocks) - 1:
            return
        last_idx = len(self.reconstructed) - 1
        while last_idx >= 0 and not self.reconstructed[last_idx].strip():
            last_idx -= 1
        if last_idx >= 0 and self.reconstructed[last_idx].strip().endswith(":"):
            self._append_reconstructed("pass")
        self.indent_level -= 1
        self._append_reconstructed("else:")
        self.indent_level += 1
        self.blocks.pop(matched_bi)  # pop the matched 'if' block
        # (when this `if`/`else` is the last statement of an enclosing branch, the
        # jump is threaded past the code that follows that branch: the `else:` still
        # ends where the branch does)
        else_end = self._clip_else_end(instr.offset, jump_target)
        self.blocks.append((else_end, "else"))

    def _rewrite_if_as_while(self, instr: BytecodeInstruction, body_start: int) -> None:
        """A jump back with no recorded loop guard (3.14 do-while layouts): drain the duplicated condition and turn the open `if` into `while`."""
        dup_start = instr.offset
        for ins in self.instructions:
            if body_start <= ins.offset < instr.offset:
                if ins.opname in (
                    "STORE_NAME", "STORE_FAST", "STORE_GLOBAL",
                    "STORE_ATTR", "STORE_SUBSCR",
                ):
                    dup_start = ins.offset + 2

        dup_depth = 0
        for ins in self.instructions:
            if dup_start <= ins.offset < instr.offset:
                if ins.opname in (
                    "LOAD_CONST", "LOAD_NAME", "LOAD_FAST",
                    "LOAD_GLOBAL", "LOAD_DEREF", "LOAD_SMALL_INT",
                ):
                    dup_depth += 1
                elif ins.opname in ("COMPARE_OP", "BINARY_OP"):
                    dup_depth -= 1
        for _ in range(max(0, dup_depth)):
            if self.stack:
                self.stack.pop()

        # Find the most recently emitted "if" header and rewrite it.
        head_instr = next((i for i in self.instructions if i.offset == body_start), None)
        for bi in range(len(self.blocks) - 1, -1, -1):
            boff, btype = self.blocks[bi]
            if btype == "if" and boff > instr.offset and head_instr is not None and head_instr.opname == "FOR_ITER":
                # An `if` that is still open at a jump back to a `for` head is a body
                # statement ending in `continue` (`if c: return x` as the last
                # statement compiles to `if not c: continue`), not a `while` guard.
                self._append_reconstructed("continue")
                return
            if btype == "if" and boff >= instr.offset:
                for idx in range(len(self.reconstructed) - 1, -1, -1):
                    if self.reconstructed[idx].lstrip().startswith("if "):
                        self.reconstructed[idx] = self.reconstructed[idx].replace(
                            "if ", "while ", 1
                        )
                        self.blocks[bi] = boff, "while"
                        self.prescan.while_true_ends.discard(boff)
                        break
                break


    def _op_conditional_jump(self, instr: BytecodeInstruction):
        """
        Handle a conditional jump instruction, emitting reconstructed `if`, `while`, or ternary code and updating decompiler state.

        This method detects compiler patterns and mutates the decompiler's stack, reconstructed output, indentation, block stack, and program counter as appropriate:
        - If the jump was pre-identified as a ternary, evaluates both branches and either emits an augmented-assignment form or pushes a ternary expression onto the stack; advances the PC past the else-branch instructions that were speculatively evaluated.
        - Suppresses duplicate condition values produced for `while` guards and exception-match checks.
        - Rewrites `POP_JUMP_IF_NONE` / `POP_JUMP_IF_NOT_NONE` style tests into `is None` / `is not None` predicates when necessary.
        - Emits combined `and`/`or` compound conditions when a compound condition was precomputed by prescan.
        - Emits `while` headers for backward-jump guards detected by prescan.
        - Emits `if` headers for forward conditional jumps, adjusts indentation, and records block end offsets for later closing; recognizes certain immediate jump targets (returns, breaks, raises) to influence block handling.

        Parameters:
            instr (BytecodeInstruction): The conditional jump instruction to handle; its `opname`, `offset`, and argument fields are used to determine emitted source and control-flow updates.
        """
        opname = instr.opname
        # ── Ternary expression detection ──────────────────────────────
        # If _prescan_ternaries identified this jump as a ternary, evaluate
        # both branches speculatively and push the ternary expression onto
        # the stack instead of opening a control-flow block.

        if instr.offset in self.prescan.ternary_jumps:
            self._conditional_ternary(instr, opname)
            return

        # Suppress dup-condition instructions pre-identified by pre-scan.
        if instr.offset in self.prescan.while_body_offsets:
            if self.stack:
                self.stack.pop()
            return
        if self.stack:
            cond = self.stack.pop()
            # Suppress the POP_JUMP after CHECK_EXC_MATCH.
            if str(cond) in ("_exc_match", "_exc_info"):
                return
            compound_cond_map = self.prescan.compound_cond_map
            compound_cond = compound_cond_map.get(instr.offset)
            compound_precomputed = False
            if compound_cond is not None:
                cond = compound_cond
                compound_precomputed = True
            else:
                if "IF_NONE" in opname and "NOT" not in opname:
                    # Fires on None; body runs on NOT None
                    cond = f"{cond} is not None"
                elif "IF_NOT_NONE" in opname:
                    # Fires on NOT None; body runs on None
                    cond = f"{cond} is None"

            is_true = "IF_TRUE" in opname
            jump_target = self._get_jump_target(instr)

            # If pre-scan identified this as a while-loop guard, emit 'while'.
            body_start = jump_target  # where the loop body begins... actually
            # jump_target is the loop END (where we jump if condition fails).
            # The body_start is jump_target's complement: right after this instr.
            next_body_offset = instr.offset + 4  # skip past COMPARE_OP cache slot
            # Use the pre-scanned mapping: guard_offset -> body_start
            if self._conditional_while_guard(instr, cond, is_true, jump_target, compound_precomputed):
                return

            # and/or chain: same target as current if-block
            if self.blocks and self.blocks[-1][1] == "if" and self.blocks[-1][0] == jump_target:
                p_line = self.reconstructed[-1].strip() if self.reconstructed else ""
                if p_line.startswith("if "):
                    prev_line = self.reconstructed.pop()
                    prev_cond = p_line[3:].rstrip(":")
                    self.indent_level -= 1
                    if compound_precomputed:
                        self._append_reconstructed(f"if {prev_cond} and {cond}:")
                    elif is_true:
                        self._append_reconstructed(f"if {prev_cond} or not {cond}:")
                    else:
                        self._append_reconstructed(f"if {prev_cond} and {cond}:")
                    self.indent_level += 1
                    return

            # Conditional `break`: this jump leaves the enclosing `while` loop.
            if not compound_precomputed:
                back_edge_idx = self._loop_exit_break_index(instr, jump_target)
                if back_edge_idx is not None:
                    body_cond = f"not {cond}" if is_true else cond
                    self._append_reconstructed(f"if {self._negate_condition(body_cond)}:")
                    self.indent_level += 1
                    self._append_reconstructed("break")
                    self.indent_level -= 1
                    if back_edge_idx >= 0:
                        self.pc = back_edge_idx + 1
                    return

            # Tail `if` lowered to "jump over a back-jump": `if cond: <rest of body>`.
            if not compound_precomputed:
                lowered = self._lowered_tail_if(instr, jump_target)
                if lowered is not None:
                    back_idx, loop_end = lowered
                    body_cond = f"not {cond}" if is_true else cond
                    self._append_reconstructed(f"if {self._negate_condition(body_cond)}:")
                    self.indent_level += 1
                    self.blocks.append((loop_end, "if"))
                    self.pc = back_idx + 1
                    return

            # A conditional jump back to the loop head (3.9/3.10): the `if` body is
            # the rest of the loop body, up to the loop's closing back-edge.
            if_block_end = jump_target
            if isinstance(jump_target, int) and jump_target < instr.offset:
                closing = self._closing_back_edge_for(instr, jump_target)
                if closing is not None:
                    if_block_end = closing

            if compound_precomputed:
                self._append_reconstructed(f"if {cond}:")
            elif is_true:
                self._append_reconstructed(f"if not {cond}:")
            else:
                self._append_reconstructed(f"if {cond}:")
            self.indent_level += 1

            meaning_idx = -1
            for i, ins in enumerate(self.instructions):
                if ins.offset == jump_target:
                    meaning_idx = i
                    break

            if meaning_idx > 0:
                prev = self.instructions[meaning_idx - 1]
                if prev.opname in ("RETURN_VALUE", "RETURN_CONST", "RAISE_VARARGS") and self.stack:
                    # The compiler duplicated the rest of the statement into both arms
                    # (`print(a if f else b)` at the end of a function on 3.12+). Values
                    # pushed before the test (the callee, earlier arguments) are used up
                    # by the first arm, and the second arm needs them again.
                    self.emit.else_stack_snapshots[jump_target] = list(self.stack)
                if prev.opname in (
                    "RETURN_VALUE", "RETURN_CONST", "RAISE_VARARGS",
                    "BREAK_LOOP", "JUMP_FORWARD",
                ):
                    self.blocks.append((if_block_end, "if"))
                    return

            self.blocks.append((if_block_end, "if"))

    def _conditional_ternary(self, instr: BytecodeInstruction, opname: str) -> None:
        """A conditional jump the prescan found to be a ternary: evaluate both arms and push (or assign) the expression."""
        store_name, then_instrs, else_instrs, is_true, aug_op = \
            self.prescan.ternary_jumps[instr.offset]
        cond_expr = str(self._pop())
        # For POP_JUMP_IF_NONE / POP_JUMP_IF_NOT_NONE the raw condition
        # on the stack is the *value* being tested (not a bool expression).
        # Rewrite it to the appropriate 'is None' / 'is not None' form
        # so the emitted ternary reads correctly.
        if "IF_NOT_NONE" in opname and "is " not in cond_expr:
            cond_expr = f"{cond_expr} is None"
        elif "IF_NONE" in opname and "NOT" not in opname and "is " not in cond_expr:
            cond_expr = f"{cond_expr} is not None"
        then_expr = self._eval_ternary_branch(then_instrs)
        else_expr = self._eval_ternary_branch(else_instrs)

        ternary = f"{then_expr} if {'not ' if is_true else ''}{cond_expr} else {else_expr}"

        if aug_op:
            # Augmented ternary: the target variable was loaded onto the stack
            # before the jump. Pop it now so we can emit the assignment statement.
            target_var = self.stack.pop() if self.stack else store_name
            self._append_reconstructed(f"{target_var} {aug_op} {ternary}")
        else:
            # Regular ternary expr: push to stack for a following STORE to pick up.
            self.stack.append(ternary)
        # Skip past the else-branch instructions up to (but not including)
        # the else-STORE: they have already been evaluated speculatively.
        # The else-STORE fires normally and emits the assignment.
        jump_target = self._get_jump_target(instr)
        while self.pc < len(self.instructions):
            if self.instructions[self.pc].offset >= jump_target:
                break
            self.pc += 1

    def _conditional_while_guard(self, instr: BytecodeInstruction, cond, is_true: bool, jump_target, compound_precomputed: bool) -> bool:
        """Open a `while` when the prescan named this jump a loop guard; returns whether it did."""
        for bs, go in self.prescan.while_header_targets.items():
            if go == instr.offset:
                # This POP_JUMP is the while-loop guard
                if self._falls_to_outer_back_jump(instr, bs) and jump_target > instr.offset:
                    # Inverted guard: the jump enters the body and the
                    # fall-through leaves the loop via a back-jump to an
                    # enclosing loop's head.
                    loop_end = self._loop_end_after(bs)
                    text = cond if (is_true or compound_precomputed) else f"not {cond}"
                    self._append_reconstructed(f"while {text}:")
                    self.indent_level += 1
                    self.blocks.append((loop_end, "while"))
                    return True
                if jump_target < bs and jump_target < instr.offset:
                    # Exit is a conditional jump back to an enclosing loop head.
                    text = f"not {cond}" if is_true and not compound_precomputed else cond
                    self._append_reconstructed(f"while {text}:")
                    self.indent_level += 1
                    self.blocks.append((self._loop_end_after(bs), "while"))
                    return True
                if compound_precomputed:
                    self._append_reconstructed(f"while {cond}:")
                elif is_true:
                    self._append_reconstructed(f"while not {cond}:")
                else:
                    self._append_reconstructed(f"while {cond}:")
                self.indent_level += 1
                # (a guard that leaves to a `return` placed inside the loop's range: the loop ends at its back-edge)
                in_range = jump_target in self.prescan.relocated_suppress
                end = self._while_block_end(bs, jump_target)
                if in_range:
                    end = next(at for at, block in self.prescan.relocated_exits.items() if block[0] == jump_target)
                    self.emit.relocated_indent[end] = self.indent_level - 1
                self.blocks.append((end, "while"))
                return True
        return False

    def _unthread_return(self, by_offset: Dict[int, int], after: int, target: int) -> int:
        """
        Where a value-context `and`/`or` whose jump lands on a `RETURN_VALUE` really joins. CPython threads a jump
        to `RETURN_VALUE` onto a later identical return, skipping the right operand's own return: the operator
        joins at the first return its right operand falls into, or at the jump that carries its value to a later
        return (the arm of a nested conditional expression).
        """
        instrs = self.instructions
        k = by_offset.get(target)
        if k is None or instrs[k].opname != "RETURN_VALUE":
            return target
        between = [x for x in instrs if after < x.offset < target]
        first = next((x.offset for x in between if x.opname == "RETURN_VALUE"), None)
        if first is None:
            first = next((x.offset for x in between if x.opname in ("JUMP_FORWARD", "JUMP_ABSOLUTE")
                          and self._jumps_to_later_return(x, by_offset, target)), None)
        return target if first is None else first

    def _jumps_to_later_return(self, instr: BytecodeInstruction, by_offset: Dict[int, int], target: int) -> bool:
        """Whether a jump lands on a `RETURN_VALUE` beyond `target` (an offset the table does not know is skipped)."""
        dest = self._get_jump_target(instr)
        if not isinstance(dest, int) or dest <= target:
            return False
        index = by_offset.get(dest)
        return index is not None and self.instructions[index].opname == "RETURN_VALUE"

    def _prescan_value_boolops(self) -> None:
        """
        Find `and`/`or` used as a value (`x = a or b`, `return p and q`, call arguments).

        Their jumps keep the tested operand as the result instead of branching, so
        they look different from an `if` condition:
          * 3.9/3.10: `JUMP_IF_FALSE_OR_POP` / `JUMP_IF_TRUE_OR_POP` to the join.
          * 3.12+: `COPY 1; [TO_BOOL]; POP_JUMP_IF_FALSE/TRUE join; [NOT_TAKEN]; POP_TOP`.
        Mixed chains (`a and b or c`) on 3.9 to 3.11 also use plain `POP_JUMP_*IF_*` to the
        start of the next alternative; those are recorded as groups that the next
        `*_OR_POP` closes. A chained comparison (`a < b < c`) uses the same opcodes but
        jumps to a `SWAP/ROT_TWO; POP_TOP` cleanup and is left alone.
        """
        self.prescan.boolop_or_pop = {}
        self.prescan.boolop_copy = {}
        self.prescan.boolop_groups = {}
        self.emit.boolop_pending = []
        instrs = self.instructions
        by_offset = {ins.offset: k for k, ins in enumerate(instrs)}
        skip = ("TO_BOOL", "NOT_TAKEN", "CACHE")

        def is_chain_cleanup(target):
            k = by_offset.get(target)
            if k is None:
                return False
            if instrs[k].opname == "ROT_TWO":
                return True
            return instrs[k].opname == "SWAP" and k + 1 < len(instrs) and instrs[k + 1].opname == "POP_TOP"

        for k, ins in enumerate(instrs):
            if ins.opname in ("JUMP_IF_FALSE_OR_POP", "JUMP_IF_TRUE_OR_POP"):
                target = self._get_jump_target(ins)
                if isinstance(target, int):
                    target = self._unthread_return(by_offset, ins.offset, target)
                if isinstance(target, int) and target > ins.offset and not is_chain_cleanup(target):
                    op = "and" if ins.opname == "JUMP_IF_FALSE_OR_POP" else "or"
                    self.prescan.boolop_or_pop[ins.offset] = (op, target)
            elif ins.opname == "COPY" and ins.arg == 1:
                j = k + 1
                while j < len(instrs) and instrs[j].opname in skip:
                    j += 1
                if j >= len(instrs) or instrs[j].opname not in ("POP_JUMP_IF_FALSE", "POP_JUMP_IF_TRUE", "POP_JUMP_IF_NOT_NONE"):
                    continue
                m = j + 1
                while m < len(instrs) and instrs[m].opname in skip:
                    m += 1
                if m >= len(instrs) or instrs[m].opname != "POP_TOP":
                    continue
                target = self._get_jump_target(instrs[j])
                if isinstance(target, int):
                    target = self._unthread_return(by_offset, instrs[m].offset, target)
                if not isinstance(target, int) or target <= ins.offset or is_chain_cleanup(target):
                    continue
                op = {"POP_JUMP_IF_FALSE": "and", "POP_JUMP_IF_TRUE": "or", "POP_JUMP_IF_NOT_NONE": "??"}[instrs[j].opname]
                if op == "??" and not self._supports("none_coalescing"):
                    continue
                resume = instrs[m + 1].offset if m + 1 < len(instrs) else instrs[m].offset + 2
                self.prescan.boolop_copy[ins.offset] = (op, target, resume)

        # 3.9/3.10/3.11 mixed chains: a plain POP_JUMP whose target lies inside the expression
        # that a later *_OR_POP closes. 3.11 spells the forward jumps POP_JUMP_FORWARD_IF_*.
        for ins in instrs:
            if ins.opname not in ("POP_JUMP_IF_FALSE", "POP_JUMP_IF_TRUE",
                                  "POP_JUMP_FORWARD_IF_FALSE", "POP_JUMP_FORWARD_IF_TRUE"):
                continue
            target = self._get_jump_target(ins)
            if not isinstance(target, int) or target <= ins.offset:
                continue
            for q_off, (_, join) in self.prescan.boolop_or_pop.items():
                if ins.offset < q_off < target < join:
                    # Code that cannot fall through to the target (a return in between)
                    # makes the jump an `if` statement, not the first operator of an
                    # expression. Checked only here, for a jump that could join a chain.
                    if any(ins.offset < x.offset < target
                           and x.opname in ("RETURN_VALUE", "RETURN_CONST", "RAISE_VARARGS")
                           for x in instrs):
                        break
                    # An unconditional jump over the target ends the branch the condition selects:
                    # this is the test of a conditional expression whose arm is the chain.
                    if any(ins.offset < x.offset < target and x.opname in ("JUMP_FORWARD", "JUMP_ABSOLUTE")
                           and self._get_jump_target(x) >= target for x in instrs):
                        break
                    self.prescan.boolop_groups[ins.offset] = ("and" if ins.opname.endswith("IF_FALSE") else "or", target)
                    break

    def _boolop_step(self, instr: BytecodeInstruction) -> bool:
        """
        Advance value-context `and`/`or` reconstruction for `instr`.

        Closes operators whose join point has been reached, then consumes the
        operator's jump instructions. Returns True if `instr` was fully handled here.
        """
        if instr.offset in self.prescan.ternary_suppress or instr.offset in self.prescan.ternary_jumps:
            return False  # a conditional expression (or part of a branch), evaluated as a whole
        pending = self.emit.boolop_pending
        if pending:
            # Reaching a join: the right operand is on top of the stack. A COPY/jump/POP_TOP
            # sequence is consumed as one unit, so a join that lands on its POP_TOP (3.14
            # shares that POP_TOP between two operators) closes before the unit is read.
            copy_spec = self.prescan.boolop_copy.get(instr.offset)
            limit = copy_spec[2] if copy_spec is not None else instr.offset + 1
            pending[:] = [e for e in pending if not (e[0].startswith("g") and instr.offset <= e[2] < limit)]
            while pending and instr.offset <= pending[-1][2] < limit and not pending[-1][0].startswith("g"):
                kind, left, _ = pending.pop()
                if not self.stack:
                    break
                self.stack.append(_BoolExpr.join(kind, left, self.stack.pop()))

        spec = self.prescan.boolop_or_pop.get(instr.offset)
        if spec is not None and self.stack:
            self._boolop_open(spec[0], spec[1], instr.offset)
            return True

        spec = self.prescan.boolop_copy.get(instr.offset)
        if spec is not None and self.stack:
            self._boolop_open(spec[0], spec[1], instr.offset)
            while self.pc < len(self.instructions) and self.instructions[self.pc].offset < spec[2]:
                self.pc += 1
            return True

        spec = self.prescan.boolop_groups.get(instr.offset)
        if spec is not None and self.stack:
            pending.append(["g" + spec[0], self.stack.pop(), spec[1]])
            return True
        return False

    def _boolop_open(self, op: str, join: int, offset: int) -> None:
        """Record `<TOS> op ...`, first folding any open mixed-chain groups into the left operand."""
        pending = self.emit.boolop_pending
        left = self.stack.pop()
        while pending and pending[-1][0].startswith("g") and pending[-1][2] > offset:
            kind, group_left, _ = pending.pop()
            left = _BoolExpr.join(kind[1:], group_left, left)
        pending.append([op, left, join])

    def _op_unary(self, instr: BytecodeInstruction):
        """
        UNARY_NEGATIVE / UNARY_POSITIVE / UNARY_INVERT / UNARY_NOT: apply the operator to TOS.

        The result is parenthesised so that a later `**`, attribute access or
        comparison cannot rebind it (`(-x) ** 2` is not `-x ** 2`).
        """
        if instr.opname == "CALL_INTRINSIC_1":
            if "LIST_TO_TUPLE" in str(instr.argrepr):
                self._op_list_to_tuple(instr)
                return
            # Only unary plus changes the expression; the other intrinsics are
            # bookkeeping that never reaches the source.
            if "UNARY_POSITIVE" not in str(instr.argrepr):
                return
            symbol = "+"
        else:
            symbol = {
                "UNARY_NEGATIVE": "-", "UNARY_POSITIVE": "+",
                "UNARY_INVERT": "~", "UNARY_NOT": "not ",
            }[instr.opname]
        if not self.stack:
            return
        operand = self.stack.pop()
        self.stack.append(with_unknown_origin(f"({symbol}{_unary_operand(operand)})", operand))

    def _op_jump_if_not_exc_match(self, instr: BytecodeInstruction):
        # 3.9 / 3.10: JUMP_IF_NOT_EXC_MATCH(target)
        # Pops the exception type to match against and the exception instance.
        if len(self.stack) >= 2:
            exc_type = self.stack.pop()
            exc_instance = self.stack.pop()

            # Heuristic for `except Exception as e`:
            # Modern Python (3.11+) often has a DUP_TOP, STORE_* sequence
            # following the match. We scan ahead for a STORE instruction
            # targets the same offset as the jump.
            exc_var = ""
            peek_pc = self.pc
            # Skip trivial ops
            while peek_pc < len(self.instructions) and self.instructions[peek_pc].opname in ("COPY", "PUSH_NULL", "RESUME", "CACHE"):
                peek_pc += 1

            if peek_pc < len(self.instructions):
                next_instr = self.instructions[peek_pc]
                if "STORE" in next_instr.opname:
                    exc_var = f" as {next_instr.argval}"
                    # Skip the store instruction if we consume it here
                    # self.pc = peek_pc + 1

            # Reconstruct "except {exc_type}:" header
            if self.blocks and self.blocks[-1][1] in ("try_body", "exc_cleanup") and self.blocks[-1][0] == instr.offset:
                self.blocks.pop()
                self.indent_level -= 1
            if self.emit.except_header_indents:
                self.indent_level = self.emit.except_header_indents[-1]
            self._append_reconstructed(f"except {exc_type}{exc_var}:")
            self.indent_level += 1
            self.stack.append("_exc_match")

    def _op_jump_if_true_or_pop(self, instr: BytecodeInstruction):
        """
        JUMP_IF_TRUE_OR_POP: Peek TOS; if true jump to target (leaving value on stack),
        otherwise pop it and fall through.
        """
        if not self.stack:
            return
        # Peek the condition without popping it initially
        cond = self.stack[-1]
        jump_target = self._get_jump_target(instr)

        # Check for ternary expression pattern (reuse existing logic)
        if instr.offset in self.prescan.ternary_jumps:
            # Delegate to _op_conditional_jump for ternary handling
            # Temporarily restore the dispatch to call the shared logic
            self._op_conditional_jump(instr)
            return

        # Semantics: if condition is true, KEEP it on stack and jump;
        # if false, POP it and continue (loading the next term).
        # We simulate the taken-branch state by default for the stack,
        # but if this is part of a complex boolean chain, the pre-scan
        # handles the reconstruction.

    def _op_jump_if_false_or_pop(self, instr: BytecodeInstruction):
        """
        JUMP_IF_FALSE_OR_POP: Peek TOS; if false jump to target (leaving value on stack),
        otherwise pop it and fall through.
        """
        if not self.stack:
            return
        # Peek the condition without popping it initially
        cond = self.stack[-1]
        jump_target = self._get_jump_target(instr)

        # Check for ternary expression pattern (reuse existing logic)
        if instr.offset in self.prescan.ternary_jumps:
            # Delegate to _op_conditional_jump for ternary handling
            self._op_conditional_jump(instr)
            return

        # Semantics: if condition is false, KEEP it on stack and jump;
        # if true, POP it and continue.

    # ── for loop ───────────────────────────────────────────────────

    def _op_for_iter(self, instr: BytecodeInstruction):
        opname = instr.opname
        if self.stack:
            iterator = self.stack.pop()
            # None until a target is read; if none can be, the loop gets a placeholder
            # that the following stores unpack (see _loop_placeholder).
            var_name: Optional[str] = None
            peek_pc = self.pc
            # Peek ahead for STORE_* or UNPACK_SEQUENCE to get var name(s).
            # Skip no-op / hint instructions that may appear between FOR_ITER
            # and the STORE in some Python versions (e.g. NOT_TAKEN on 3.14).

            if self.pc < len(self.instructions):
                while (peek_pc < len(self.instructions)
                       and self.instructions[peek_pc].opname in _GENERIC_SKIP_OPS):
                    peek_pc += 1
                if peek_pc < len(self.instructions):
                    next_instr = self.instructions[peek_pc]
                    if next_instr.opname in ("STORE_NAME", "STORE_FAST", "STORE_DEREF", "STORE_GLOBAL",
                                             "STORE_FAST_STORE_FAST", "STORE_FAST_LOAD_FAST"):
                        if next_instr.opname == "STORE_FAST_STORE_FAST":
                            var_name = ", ".join([str(v) for v in next_instr.argval])
                            self.pc = peek_pc + 1
                        else:
                            var_name = str(next_instr.argval)
                    else:
                        pending: List[str] = []
                        parsed = self._parse_store_target(self.instructions, peek_pc, pending, members=True)
                        if parsed is not None and not pending:
                            var_name = parsed[0]
                            self.pc = parsed[2]  # skip the targets we parsed
            if var_name is None:
                var_name = self._loop_placeholder()
            keyword = "async for" if instr.offset in self._async_for_offsets else "for"
            self._append_reconstructed(f"{keyword} {var_name} in {iterator}:")
            self.indent_level += 1
            jump_target = self._get_jump_target(instr)
            self.blocks.append((jump_target, "for"))
            if self.pc <= peek_pc:
                # The target's STORE is still ahead and consumes the item. When the
                # targets were already read (tuple unpacking), nothing does, and a left-
                # over item would surface as a stray statement at 3.13+'s END_FOR; POP_TOP.
                self.stack.append(var_name)

        # ── collection builders ────────────────────────────────────────

    def _op_build_collection(self, instr: BytecodeInstruction):
        opname = instr.opname
        items = []
        popped: list = []
        num = int(instr.arg) if instr.arg is not None else 0
        for _ in range(num):
            if self.stack:
                top = self.stack.pop()
                popped.insert(0, top)
                items.insert(0, str(top))

        if opname == "BUILD_TUPLE":
            if num and len(parts_t := [p for p in popped if isinstance(p, _TInterpolation)]) == num:
                self.stack.append(_TInterpolations(f"({', '.join(items)},)", [p.piece for p in parts_t]))
                return
            # A one-item tuple needs its comma, or it is the item itself.
            self.stack.append(f"({items[0]},)" if len(items) == 1 else f"({', '.join(items)})")
        elif opname == "BUILD_LIST":
            self.stack.append("[" + ", ".join(items) + "]")
        elif opname == "BUILD_SET":
            if not items:
                self.stack.append("set()")
            else:
                self.stack.append("{" + ", ".join(items) + "}")

        # BUILD_MAP

    def _op_build_map(self, instr: BytecodeInstruction):
        opname = instr.opname
        num = int(instr.arg) if instr.arg is not None else 0
        pairs = []
        for _ in range(num):
            val = str(self._pop())
            key = str(self._pop())
            pairs.insert(0, f"{key}: {val}")
        self.stack.append("{" + ", ".join(pairs) + "}")

    def _op_build_slice(self, instr: BytecodeInstruction):
        argc = instr.arg if instr.arg is not None else 2
        step = str(self.stack.pop()) if argc == 3 else ""
        stop = str(self.stack.pop())
        start = str(self.stack.pop())
        if start == "None":
            start = ""
        if stop == "None":
            stop = ""
        if step == "None":
            step = ""

        slice_str = f"{start}:{stop}"
        if argc == 3:
            slice_str += f":{step}"
        self.stack.append(slice_str)

    def _op_build_const_key_map(self, instr: BytecodeInstruction):
        keys_val = self._pop()
        count = int(instr.arg) if instr.arg is not None else 0

        if is_unknown(keys_val):
            # The key tuple is missing (a stack underflow was reported when it was popped) or
            # was already unknown. Parsing its "?" as a key would invent `{'?': None}`; leave
            # the display unknown and drop the values it would have been built from.
            for _ in range(count):
                if self.stack:
                    self.stack.pop()
            self.stack.append(self._unknown("the keys of a dict display are not known", text="{?}"))
            return

        # keys_val is e.g. "('a', 'b')" or "(0, 1)". A key that is not a literal
        # (float('nan'), complex(...), frozenset({...})) makes the tuple
        # unparseable by literal_eval; then split the rendered tuple with ast
        # and keep each element's rendered text as the key.
        import ast
        key_strs = None
        try:
            key_strs = [_const_repr(k) for k in ast.literal_eval(keys_val)]
        except (ValueError, SyntaxError):
            try:
                node = ast.parse(keys_val, mode="eval").body
            except SyntaxError:
                node = None
            if isinstance(node, ast.Tuple):
                # Keep the rendered text itself: ast.unparse would respell an
                # infinity literal 1e400 as 1e309.
                key_strs = [ast.get_source_segment(keys_val, elt) or ast.unparse(elt)
                            for elt in node.elts]
        if key_strs is None:
            self._report(AMBIGUOUS_EXPRESSION, f"dict keys {keys_val!r} are not a tuple literal", instr)
            key_strs = [repr(k.strip("'\"")) for k in str(keys_val).strip("() ").split(",") if k.strip()]
            
        values = []
        for _ in range(count):
            if self.stack:
                values.insert(0, self.stack.pop())
                
        items = []
        for i, k_repr in enumerate(key_strs):
            v = values[i] if i < len(values) else "None"
            items.append(f"{k_repr}: {v}")
        self.stack.append(f"{{{', '.join(items)}}}")

    @staticmethod
    def _display_items(text: str, node_type: type) -> Optional[str]:
        """
        The comma-separated items of the list, tuple, set or dict display *text* (what sits
        between its brackets), or None if *text* is not exactly such a display.
        """
        try:
            node = ast.parse(text, mode="eval").body
        except SyntaxError:
            return None
        if not isinstance(node, node_type):
            return None
        # Slice segments out of the encoded text by the children's own offsets:
        # ast.get_source_segment re-splits the whole text on every call, which
        # makes extracting a large constant display quadratic. Column offsets
        # are UTF-8 byte offsets within their line, so keep the lines encoded.
        # Split on Python's newline rules (CRLF, lone CR or LF): a triple-quoted
        # string can carry a literal CR, which the AST counts as a line break.
        lines = re.split(rb"\r\n|\r|\n", text.encode("utf-8"))

        def segment(child: ast.expr) -> Optional[str]:
            if child.end_lineno is None or child.end_col_offset is None:
                return None
            if child.lineno != child.end_lineno or child.lineno > len(lines):
                return ast.get_source_segment(text, child)
            return lines[child.lineno - 1][child.col_offset:child.end_col_offset].decode("utf-8")

        def item(child: ast.expr, probe: str, pick) -> str:
            # The source segment of a parenthesized child leaves the parentheses out; keep them
            # when the bare text would not parse back as the same child in its place.
            seg = segment(child)
            if seg is None:
                return ast.unparse(child)
            try:
                same = ast.dump(pick(ast.parse(probe.format(seg), mode="eval").body)) == ast.dump(child)
            except SyntaxError:
                same = False
            return seg if same else f"({seg})"

        if node_type is ast.Dict:
            parts = [
                (f"**{item(v, '{{**{}}}', lambda d: d.values[0])}" if k is None
                 else f"{item(k, '{{{}: 0}}', lambda d: d.keys[0])}: "
                      f"{item(v, '{{0: {}}}', lambda d: d.values[0])}")
                for k, v in zip(node.keys, node.values)]
        else:
            parts = [item(e, "[{}]", lambda lst: lst.elts[0]) for e in node.elts]
        return ", ".join(parts)

    @staticmethod
    def _unpacked(star: str, text: str) -> str:
        """
        *star* (`*` or `**`) applied to the expression *text*, with *text* parenthesized when
        the star would bind to only part of it (`*x if c else y`, `**a or b`).
        """
        probe = f"[{star}{text}]" if star == "*" else f"{{{star}{text}}}"
        try:
            node = ast.parse(probe, mode="eval").body
            child = node.elts[0].value if star == "*" else node.values[0]
            same = ast.dump(child) == ast.dump(ast.parse(text, mode="eval").body)
        except (SyntaxError, IndexError, AttributeError):
            same = False
        return f"{star}{text}" if same else f"{star}({text})"

    def _op_list_to_tuple(self, _instr: BytecodeInstruction):
        """
        A tuple display with a starred item, ``(*xs, y)``, is built as a list and then
        converted. Turn the list display on top of the stack back into a tuple display.
        """
        if not self.stack:
            return
        text = str(self.stack.pop())
        try:
            node = ast.parse(text, mode="eval").body
        except SyntaxError:
            node = None
        if isinstance(node, ast.List):
            inner = text[1:-1]
            self.stack.append(f"({inner},)" if len(node.elts) == 1 else f"({inner})")
        else:
            self.stack.append(f"tuple({text})")

    def _op_list_extend(self, instr: BytecodeInstruction):
        opname = instr.opname
        if len(self.stack) >= 2:
            it = str(self.stack.pop())
            lst = str(self.stack.pop())
            # The compiler builds [a, 1, 2] as BUILD_LIST of the leading items, then
            # LIST_EXTEND with the constant tuple (1, 2): fold it back into one display.
            have = self._display_items(lst, ast.List)
            extra = self._display_items(it, ast.Tuple)
            if extra is None:
                extra = self._unpacked("*", it)
            if have is not None:
                self.stack.append("[" + ", ".join(part for part in (have, extra) if part) + "]")
            else:
                self.stack.append(f"[{self._unpacked('*', lst)}, {extra}]")

    def _collection_mutator(self, instr: BytecodeInstruction, kind: str):
        if kind == "map":
            val = str(self._pop())
            key = str(self._pop())
        else:
            val = str(self._pop())
            key = None

        i = int(instr.arg) if instr.arg is not None else 1
        # A comprehension appends to a collection below its iterator (depth 2 or more); depth 1
        # is the display being built right here, e.g. the list behind ``(*xs, y)``, even in a loop.
        in_loop = i != 1 and any(b[1] in ("for", "while") for b in self.blocks)

        if len(self.stack) >= i:
            raw_target = self.stack[-i]
            target = str(raw_target)
            already_accum = isinstance(raw_target, _CollectionAccumSentinel)

            if not in_loop:
                if kind == "list":
                    if target == "[]":
                        self.stack[-i] = f"[{val}]"
                        return
                    elif target.startswith("[") and target.endswith("]"):
                        inner = target[1:-1]
                        self.stack[-i] = f"[{inner + (', ' if inner else '') + val}]"
                        return
                elif kind == "set":
                    if target in ("set()", "{}"):
                        self.stack[-i] = f"{{{val}}}"
                        return
                    elif target.startswith("{") and target.endswith("}"):
                        if isinstance(raw_target, _HashedSetDisplay) and not self._is_literal_text(val):
                            # The leading items were hashed before this item is
                            # evaluated ({a, *(), b()}); appending it to the
                            # display text would evaluate it first. Keep the
                            # construction boundary: {*{a}, b()}.
                            self.stack[-i] = f"{{*{target}, {val}}}"
                            return
                        inner = target[1:-1]
                        self.stack[-i] = f"{{{inner + (', ' if inner else '') + val}}}"
                        return
                elif kind == "map":
                    if target == "{}":
                        self.stack[-i] = f"{{{key}: {val}}}"
                        return
                    elif target.startswith("{") and target.endswith("}"):
                        inner = target[1:-1]
                        self.stack[-i] = f"{{{inner + (', ' if inner else '') + key}: {val}}}"
                        return

            is_comp = self.code_obj.co_name in ("<listcomp>", "<setcomp>", "<dictcomp>", "<genexpr>")
            if not is_comp:
                if not already_accum:
                    # target is the *user*'s iterable variable, not our accumulator.
                    # Check whether it was the decompiler-generated loop placeholder:
                    # if so, initialise with an empty literal; otherwise seed from the iterable.
                    is_placeholder = self._is_loop_placeholder(target)
                    if kind == "list":
                        init_val = "[]" if is_placeholder else target
                    elif kind == "set":
                        init_val = "set()" if is_placeholder else target
                    else:
                        init_val = "{}" if is_placeholder else target
                    fresh_name = self._fresh_accum_name()
                    sentinel = _CollectionAccumSentinel(fresh_name)
                    self._append_reconstructed(f"{sentinel} = {init_val}")
                    self.stack[-i] = sentinel
                    target = str(sentinel)

                if kind == "list":
                    self._append_reconstructed(f"{target}.append({val})")
                elif kind == "set":
                    self._append_reconstructed(f"{target}.add({val})")
                else:
                    self._append_reconstructed(f"{target}[{key}] = {val}")
                return

        if kind == "map":
            self._append_reconstructed(f"yield {key}: {val}")
        else:
            self._append_reconstructed(f"yield {val}")

    def _op_list_append(self, instr: BytecodeInstruction):
        self._collection_mutator(instr, "list")

    def _op_set_add(self, instr: BytecodeInstruction):
        depth = int(instr.arg) if instr.arg is not None else 1
        if len(self.stack) > depth and str(self.stack[-depth - 1]) == "__conditional_annotations__":
            # 3.14: this statement ran an annotation (``y: str``), whose number is the value.
            number = str(self.stack.pop())
            self.stack[-depth] = "None"          # the POP_TOP that follows discards it
            known = next(((name, text) for index, name, text in self.emit.annotations
                          if number == str(index)), None)
            if known is not None:
                self._emit_annotation(*known)
            else:
                # A class body stores ``__annotate__`` last: remember where this one ran.
                self.emit.annotation_marks.append((number, len(self.reconstructed) - 1, self.indent_level))
            return
        self._collection_mutator(instr, "set")

    def _emit_annotation(self, name: str, text: str) -> None:
        """
        Write ``name: text``, joined to the assignment just before it (``name = v``), which is
        how ``name: text = v`` runs: the value is stored, then the annotation is evaluated.
        """
        prefix = "    " * self.indent_level
        previous = self.reconstructed[-1] if self.reconstructed else ""
        head = f"{prefix}{name} = "
        if previous.startswith(head) and not previous[len(prefix):].startswith(" "):
            self.reconstructed[-1] = f"{prefix}{name}: {text} = {previous[len(head):]}"
        else:
            self._append_reconstructed(f"{name}: {text}")

    def _flush_class_annotations(self) -> None:
        """
        3.14 class bodies store ``__annotate__`` after the last statement, with no record of
        where each annotation stood. Join each unconditional annotation to the assignment of
        its name at the body's own level, and put the others (``y: str``) before the next
        annotated line, which keeps the order of ``__annotations__``.
        """
        lines = self.reconstructed
        for number, at, level in reversed(self.emit.annotation_marks):
            found = next(((name, text) for index, name, text in self.emit.annotations
                          if number == str(index)), None)
            if found is None:
                continue
            name, text = found
            where = "    " * level
            if 0 <= at < len(lines) and lines[at].startswith(f"{where}{name} = ") \
                    and not lines[at][len(where):].startswith(" "):
                lines[at] = f"{where}{name}: {text} = {lines[at][len(where) + len(name) + 3:]}"
            else:
                lines.insert(at + 1, f"{where}{name}: {text}")
                if at + 2 < len(lines) and lines[at + 2] == f"{where}pass":
                    del lines[at + 2]            # (the body of an `if` that only held the annotation)
        self.emit.annotation_marks.clear()
        prefix = "    " * self.indent_level
        ordered = list(self.emit.annotations)
        pending = [(name, text) for index, name, text in self.emit.annotations if index is None]
        self.emit.annotations = [a for a in self.emit.annotations if a[0] is not None]
        slots = []                       # per annotation: index of its assignment line, or None
        for name, _ in pending:
            head = f"{prefix}{name} = "
            at = next((k for k in range(len(lines) - 1, -1, -1)
                       if lines[k].startswith(head) and not lines[k][len(prefix):].startswith(" ")), None)
            slots.append(at)
        for (name, text), at in zip(pending, slots):
            if at is not None:
                lines[at] = f"{prefix}{name}: {text} = {lines[at][len(prefix) + len(name) + 3:]}"
        # Bare annotations go in front of the next annotated assignment, else at the end.
        inserts = []
        bare_at = [i for i, (index, _, _) in enumerate(ordered) if index is None]     # each one's place in `ordered`
        for k, ((name, text), at) in enumerate(zip(pending, slots)):
            if at is None:
                following = self._next_annotation_line(ordered, bare_at[k] + 1, pending, slots, prefix)
                inserts.append((len(lines) if following is None else following, k, f"{prefix}{name}: {text}"))
        for position, _, line in sorted(inserts, key=lambda t: (-t[0], -t[1])):
            lines.insert(position, line)

    def _body_annotations(self) -> list:
        """The annotations of a 3.14 module or class body, read from its `__annotate__` code (empty otherwise)."""
        if not self._supports("lazy_annotations"):
            return []
        # The compiler emits its `__annotate__` after the body's statements, so a user-defined function of that
        # name comes earlier in `co_consts`.
        for const in reversed(getattr(self.code_obj, "co_consts", ())):
            if getattr(const, "co_name", None) == "__annotate__":
                return list(self._parse_annotate_code(const) or [])
        return []

    def _next_annotation_line(self, ordered: list, start: int, pending: list, slots: list,
                              prefix: str) -> Optional[int]:
        """
        The line a bare annotation goes in front of: the first line of the next annotation in ``__annotate__``
        order, which is its assignment, or the statement that holds it (an `if` around ``y: str``).
        """
        lines = self.reconstructed
        entries = [(name, text) for _, name, text in ordered]
        slot_of = dict(zip(pending, slots))
        for later in entries[start:]:
            at = slot_of.get(later)
            if at is None:
                at = next((k for k, line in enumerate(lines) if line.strip() == f"{later[0]}: {later[1]}"), None)
                while at is not None and at > 0 and (lines[at].startswith(prefix + " ")
                                                     or lines[at].lstrip().startswith(("else", "elif", "except", "finally"))):
                    at -= 1                  # up to the `if`/`try` that holds it
            if at is not None:
                return at
        return None

    def _parse_annotate_code(self, code) -> Optional[List[Tuple[Optional[int], str, str]]]:
        """
        Read the 3.14 ``__annotate__`` function of a module or class body as a list of
        ``(number or None, name, annotation text)``. The number is set for annotations that
        are tracked in ``__conditional_annotations__``. None when the code has another shape.
        """
        sub = _pick_decompiler_class(self)(code, self.indent_level, self.beautification_level,
                                           target_version=self.target_version)
        sub._disassemble()
        ins = [i for i in sub.instructions if i.opname not in ("CACHE", "NOP", "NOT_TAKEN", "RESUME",
                                                                "COPY_FREE_VARS", "TO_BOOL")]
        start = next((k for k, i in enumerate(ins) if i.opname == "BUILD_MAP"), None)
        if start is None:
            return None
        found: List[Tuple[Optional[int], str, str]] = []
        begin = start + 1
        for k in range(begin, len(ins)):
            if ins[k].opname != "STORE_SUBSCR":
                continue
            piece = ins[begin:k]
            begin = k + 1
            if (len(piece) < 3 or piece[-2].opname != "COPY" or piece[-1].opname != "LOAD_CONST"
                    or not isinstance(piece[-1].argval, str)):
                return None
            name, piece = piece[-1].argval, piece[:-2]
            number = None
            if (len(piece) >= 4 and piece[1].argval == "__conditional_annotations__"
                    and piece[2].opname == "CONTAINS_OP" and piece[3].opname.startswith("POP_JUMP")):
                number, piece = piece[0].argval, piece[4:]
            piece = [i for i in piece if not (i.opname.startswith("LOAD_") and i.argval == "__classdict__")]
            texts = self._eval_comp_slice(piece, 1) if piece else None
            if texts is None or not isinstance(number, (int, type(None))):
                return None
            found.append((number, name, texts[0]))
        return found or None

    @classmethod
    def _is_literal_item(cls, child: ast.expr) -> bool:
        """Whether *child* is a literal with no evaluation or hashing order to keep."""
        if isinstance(child, ast.Constant):
            return True
        if (isinstance(child, ast.UnaryOp) and isinstance(child.op, (ast.USub, ast.UAdd))
                and isinstance(child.operand, ast.Constant)
                and isinstance(child.operand.value, (int, float, complex))):
            # Only a numeric constant: -'x' raises, and folding it into the
            # display would raise before the earlier items are hashed.
            return True
        if isinstance(child, ast.Tuple):
            # Only a tuple: a nested list or set display is unhashable, and
            # building a set display hashes (or raises on) its items, so
            # folding one in would do that before the earlier items are
            # hashed ({a, *({[]},)} must not become {a, {[]}}).
            return all(cls._is_literal_item(elt) for elt in child.elts)
        return False

    @classmethod
    def _is_literal_text(cls, text: str) -> bool:
        try:
            node = ast.parse(text, mode="eval").body
        except SyntaxError:
            return False
        return cls._is_literal_item(node)

    @classmethod
    def _constant_display_items(cls, text: str) -> Optional[str]:
        """
        The items of the tuple, list or set display *text* when every item is a
        literal, else None. Folding a display with computed items into a set
        display would hash each item before the later items are evaluated,
        where the original finishes the display first (``{*[a, *b()]}`` must
        not become ``{a, *b()}``); literal items have no such order to keep.
        """
        try:
            node = ast.parse(text, mode="eval").body
        except SyntaxError:
            return None
        if not isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            return None
        if not all(cls._is_literal_item(elt) for elt in node.elts):
            return None
        return cls._display_items(text, type(node))

    @classmethod
    def _base_items_were_hashed(cls, base: str) -> bool:
        """
        Whether the set display *base* holds a computed item the original
        hashed in its initial ``BUILD_SET``. Literal items hash without side
        effects, and a starred item keeps its own boundary in the text, so
        neither needs the display marked.
        """
        try:
            node = ast.parse(base, mode="eval").body
        except SyntaxError:
            return False
        return isinstance(node, ast.Set) and any(
            not isinstance(elt, ast.Starred) and not cls._is_literal_item(elt)
            for elt in node.elts)

    def _op_set_update(self, instr: BytecodeInstruction):
        # A set display with a starred item, ``{0, *xs, 99}``, is built as BUILD_SET of the
        # leading items, then SET_UPDATE with the iterable (SET_ADD adds any trailing items).
        # Fold the iterable back into the display, as _op_list_extend does for lists; dropping
        # the base here lost the set construction itself (#387).
        if len(self.stack) >= 2:
            raw_val = self.stack.pop()
            val = str(raw_val)
            base = str(self.stack.pop())
            have = "" if base == "set()" else self._display_items(base, ast.Set)
            extra = None
            if isinstance(raw_val, _ConstantFrozenset):
                # A constant frozenset (BUILD_SET 0, LOAD_CONST frozenset, SET_UPDATE 1):
                # its items fold into the display. The type is the provenance; an
                # actual frozenset(...) call renders the same and stays starred.
                # Slicing the items out keeps a large constant display linear.
                extra = "" if val == "frozenset()" else val[len("frozenset({"):-len("})")]
            if extra is None:
                # A literal tuple, list or set display folds item by item
                # (``{*(1, 2)}`` is ``{1, 2}``); anything else stays a starred item.
                extra = self._constant_display_items(val)
            folded = extra is not None
            if extra is None:
                extra = self._unpacked("*", val)
            if have is not None:
                inner = ", ".join(part for part in (have, extra) if part)
                # {*()} spells the empty set without looking up the name set.
                text = "{" + inner + "}" if inner else "{*()}"
                if folded and self._base_items_were_hashed(base):
                    # The base items were hashed by the initial BUILD_SET, but
                    # folding the starred operand away erases that boundary:
                    # a trailing SET_ADD must not merge into this text, or its
                    # item would be evaluated before the base items are hashed
                    # ({a, *(), b()} must not become {a, b()}).
                    text = _HashedSetDisplay(text)
                self.stack.append(text)
            else:
                inner = ", ".join(part for part in (self._unpacked("*", base), extra) if part)
                self.stack.append("{" + inner + "}")

    def _op_map_add(self, instr: BytecodeInstruction):
        self._collection_mutator(instr, "map")

    def _op_dict_merge(self, instr: BytecodeInstruction):
        opname = instr.opname
        if len(self.stack) >= 2:
            merged = isinstance(self.stack[-1], _MergedDisplay)
            src = str(self.stack.pop())
            base = str(self.stack.pop())
            parts = []
            for is_src, text in ((False, base), (True, src)):
                items = None if (merged and is_src) else self._display_items(text, ast.Dict)
                parts.append(items if items is not None else self._unpacked("**", text))
            text = "{" + ", ".join(part for part in parts if part) + "}"
            self.stack.append(_MergedDisplay(text) if instr.opname == "DICT_UPDATE" else text)

        # ── secondary LOAD paths (dead-code guard — already handled above
        #    for the primary names; this catches any variant not in the top
        #    LOAD_* list, e.g. new fused opcodes in future versions) ──────

    def _op_load_fallback(self, instr: BytecodeInstruction):
        opname = instr.opname
        if isinstance(instr.argval, (tuple, list)):
            for n in instr.argval:
                self.stack.append(str(n))
        else:
            self.stack.append(str(instr.argval))

    def _op_load_attr(self, instr: BytecodeInstruction):
        if not self.stack: return
        obj = self.stack.pop()
        
        # 3.12+ LOAD_ATTR arg is a bitmask. Bit 0 (0x01) means push NULL/self sentinel.
        # This is used for method calls: stack becomes [obj, NULL, func]
        arg = int(instr.arg) if instr.arg is not None else 0
        if (arg & 1) and self._supports("load_attr_method_flag"):
            self.stack.append(obj)
            self.stack.append(StackNULL(is_method=True))
            self.stack.append(str(instr.argval))
        else:
            if instr.opname == "LOAD_METHOD" and self._supports("load_method_null_slot"):
                # 3.11's LOAD_METHOD leaves [NULL, method] under the call's arguments. Without
                # the NULL slot a call nested in another call's arguments would take the
                # outer callable for its own (see #226). `is_method=False` is deliberate: the
                # receiver is already part of the pushed text (`obj.name`), so `_op_call` must
                # drop the NULL without taking another object off the stack. (3.12's LOAD_ATTR
                # leaves the receiver on the stack instead, hence its `is_method=True`.)
                self.stack.append(StackNULL(is_method=False))
            self.stack.append(with_unknown_origin(f"{self._receiver(obj)}.{instr.argval}", obj))

    def _op_load_super_attr(self, instr: BytecodeInstruction):
        # LOAD_SUPER_ATTR pops 3: [global_super, class, self/class]
        for _ in range(3):
            if self.stack:
                self.stack.pop()
        
        name = str(instr.argval)
        if " + " in name:
            name = name.split(" + ")[0]
        
        if instr.arg is not None and (instr.arg & 1):
             # Method call: push sentinel then the method name
             self.stack.append(StackNULL(is_method=False))
             self.stack.append(f"super().{name}")
        else:
             self.stack.append(f"super().{name}")

    def _op_load_from_dict_or_globals(self, instr: BytecodeInstruction):
        opname = instr.opname
        self.stack.append(str(instr.argval))

    def _op_yield_value(self, _instr: BytecodeInstruction):
        # The value sent in comes back as the expression's result: `x = yield v`, or dropped by a POP_TOP.
        val = self._pop()
        if self.code_obj.co_flags & _CO_COROUTINE and not self.code_obj.co_flags & _CO_ASYNC_GENERATOR:
            # (an `await` that is not folded: the entry or exit of an `async with`, not rebuilt yet: #85)
            self._append_reconstructed(f"yield {val}")
            return
        # (`yield` and `yield None` compile alike; a comprehension body always has a value to rebuild)
        bare = str(val) == "None" and not self.code_obj.co_name.startswith("<")
        self.stack.append(_YieldExpr("yield" if bare else f"yield {val}"))

    def _op_await(self, _instr: BytecodeInstruction):
        operand = self._pop()
        awaited = str(operand)
        if isinstance(operand, _CoroutineComprehension):
            # (before 3.12 an async list, set or dict comprehension is a coroutine that the compiler awaits right
            # after calling it: the source has no `await` for that one. An `await` the source writes in front of
            # the comprehension is a second one, and stays.)
            self.stack.append(awaited)
            return
        node = self._parse_expression(awaited)
        primary = isinstance(node, (ast.Name, ast.Attribute, ast.Call, ast.Subscript, ast.Constant, ast.Await,
                                    ast.List, ast.Set, ast.Dict, ast.ListComp, ast.SetComp, ast.DictComp))
        # (`await a + b` awaits `a` only, so an operand that is not a primary is grouped)
        self.stack.append(_AwaitExpr(f"await {awaited}" if primary else f"await ({awaited})"))

    @staticmethod
    def _parse_expression(text: str) -> Optional[ast.AST]:
        """The ``ast`` node of the expression *text*, or None when it is not one."""
        try:
            return ast.parse(text, mode="eval").body
        except SyntaxError:
            return None

    @staticmethod
    def _is_async_comprehension(node: Optional[ast.AST]) -> bool:
        """True if *node* is a list, set or dict comprehension that is async or awaits (a coroutine when it runs)."""
        if not isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp)):
            return False
        return any((isinstance(part, ast.comprehension) and part.is_async) or isinstance(part, ast.Await)
                   for part in ast.walk(node))

    def _op_yield_from(self, _instr: BytecodeInstruction):
        iterable = self._pop()
        self.stack.append(_YieldExpr(f"yield from {iterable}"))

    def _op_delete_attr(self, instr: BytecodeInstruction):
        obj = self._pop()
        self._append_reconstructed(f"del {self._receiver(obj)}.{instr.argval}")

    def _op_delete_subscr(self, _instr: BytecodeInstruction):
        key = self._pop()
        container = self._pop()
        self._append_reconstructed(f"del {self._receiver(container)}[{key}]")

    def _op_delete(self, instr: BytecodeInstruction):
        opname = instr.opname
        if instr.offset in self.prescan.exc_cleanup_offsets:
            return
        self._append_reconstructed(f"del {instr.argval}")

        # ── assert ─────────────────────────────────────────────────────

    def _op_load_assertion_error(self, instr: BytecodeInstruction):
        opname = instr.opname
        self.stack.append("AssertionError")


# ---------------------------------------------------------------------------
# Helper: pick the correct decompiler subclass for recursive calls
# ---------------------------------------------------------------------------

def _pick_decompiler_class(instance):
    # Imported lazily: the version backends import this module (they subclass DecompilerGeneric).
    from .py311 import Decompiler311Plus
    from .py314 import Decompiler314
    from .py39 import Decompiler39
    if isinstance(instance, Decompiler39):
        return Decompiler39
    if isinstance(instance, Decompiler314):
        return Decompiler314
    if isinstance(instance, Decompiler311Plus):
        return Decompiler311Plus
    return DecompilerGeneric
