import io
import marshal
import os
import struct
import sys
import tempfile
import types
import unittest

from pycrefine import (BytecodeInstruction, Decompiler39, Decompiler311Plus,
                       DecompilerGeneric, MarshalParser, get_decompiler)

from .test_helpers import _compile, _run39_full_impl, decompile


class TestDecompilerDispatch(unittest.TestCase):
    """Tests for get_decompiler version routing logic (FIX-03)."""

    def _make_pyc_with_magic(self, version_id: int, fixture_tag: str) -> str:
        """Copy a foreign-version fixture, rewriting its magic to *version_id*.

        The payload is a genuine code object of a nearby version, so the loader
        parses it and reaches backend selection; a host-compiled payload under a
        foreign magic is refused before routing on some hosts. The magic suffix
        is ``\\r\\n`` (0x0A0D little-endian), as in every CPython magic number.
        """
        fixtures = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "fixtures", "foreign_pyc")
        with open(os.path.join(fixtures, f"simple.cpython-{fixture_tag}.pyc"), "rb") as src:
            data = bytearray(src.read())
        data[0:4] = struct.pack("<I", (0x0A0D << 16) | version_id)
        with tempfile.NamedTemporaryFile(suffix=".pyc", delete=False) as f:
            f.write(data)
            return f.name

    def test_host_version_returns_decompiler(self):
        """Compiling with the current interpreter must return a working decompiler."""
        pyc = _compile("x = 1\n")
        try:
            dec = get_decompiler(pyc)
            self.assertIsNotNone(dec)
            out = dec.decompile()
            self.assertIn("x = 1", out)
        finally:
            if os.path.exists(pyc):
                os.unlink(pyc)

    def test_decompiler39_class_exists(self):
        self.assertIsNotNone(Decompiler39)

    def test_decompiler311plus_class_exists(self):
        self.assertIsNotNone(Decompiler311Plus)

    def test_decompilergeneric_class_exists(self):
        self.assertIsNotNone(DecompilerGeneric)

    def test_decompiler_returns_str(self):
        pyc = _compile("y = 2\n")
        try:
            out = get_decompiler(pyc).decompile()
            self.assertIsInstance(out, str)
        finally:
            if os.path.exists(pyc):
                os.unlink(pyc)

    def _check_version_dispatch(self, version_id: int, fixture_tag: str,
                                expected_class: str) -> None:
        """Verify that a magic-number band routes to the expected decompiler class."""
        from pycrefine import Decompiler314
        class_map = {
            "Decompiler39":      Decompiler39,
            "Decompiler311Plus": Decompiler311Plus,
            "Decompiler314":     Decompiler314,
            "DecompilerGeneric": DecompilerGeneric,
        }
        pyc = self._make_pyc_with_magic(version_id, fixture_tag)
        try:
            dec = get_decompiler(pyc)
            self.assertIsInstance(
                dec, class_map[expected_class],
                f"version_id={version_id}: expected {expected_class}, "
                f"got {type(dec).__name__}",
            )
        finally:
            if os.path.exists(pyc):
                os.unlink(pyc)

    def test_version_dispatch_39(self):
        """Python 3.9 magic range -> Decompiler39."""
        self._check_version_dispatch(3425, "39", "Decompiler39")

    def test_version_dispatch_311(self):
        """Python 3.10/3.11 magic range -> Decompiler311Plus."""
        self._check_version_dispatch(3450, "311", "Decompiler311Plus")

    def test_version_dispatch_312(self):
        """Python 3.12 magic range -> Decompiler311Plus."""
        self._check_version_dispatch(3531, "312", "Decompiler311Plus")

    def test_version_dispatch_313(self):
        """Python 3.13 uses the 3.14 backend for its superinstructions."""
        self._check_version_dispatch(3571, "313", "Decompiler314")

    def test_version_dispatch_314(self):
        """Python 3.14 magic range -> Decompiler314."""
        self._check_version_dispatch(3627, "314", "Decompiler314")

    def test_version_dispatch_315(self):
        """Python 3.15 magic range -> Decompiler314, on any host (#419).

        The committed 3.15 fixture is the payload: the opcode tables let a
        host of another version read it, so routing no longer needs a 3.15
        interpreter (tests/test_cross_host.py compares the output itself).
        """
        self._check_version_dispatch(3666, "315", "Decompiler314")

    def test_magic_to_version(self):
        from pycrefine import _get_python_version_from_magic as v
        # Final-release magic numbers of each supported version
        self.assertEqual(v(3425), "3.9")
        self.assertEqual(v(3439), "3.10")
        self.assertEqual(v(3495), "3.11")
        self.assertEqual(v(3531), "3.12")
        self.assertEqual(v(3571), "3.13")
        self.assertEqual(v(3627), "3.14")
        self.assertEqual(v(3666), "3.15")
        self.assertEqual(v(3710), "3.16")
        self.assertEqual(v(3750), "3.17+")


class TestMarshalParser(unittest.TestCase):
    """Unit tests for the custom marshal reader (cross-version .pyc support)."""

    def _make_parser(self, data: bytes) -> MarshalParser:
        return MarshalParser(data)

    def test_load_none(self):
        p = self._make_parser(b"N")
        self.assertIsNone(p.load())

    def test_load_true(self):
        p = self._make_parser(b"T")
        self.assertIs(p.load(), True)

    def test_load_false(self):
        p = self._make_parser(b"F")
        self.assertIs(p.load(), False)

    def test_load_int(self):
        p = self._make_parser(b"i" + struct.pack("<i", 42))
        self.assertEqual(p.load(), 42)

    def test_load_negative_int(self):
        p = self._make_parser(b"i" + struct.pack("<i", -7))
        self.assertEqual(p.load(), -7)

    def test_load_binary_float(self):
        p = self._make_parser(b"g" + struct.pack("<d", 3.14))
        result = p.load()
        self.assertAlmostEqual(result, 3.14, places=10)

    def test_load_short_string(self):
        s = b"hello"
        p = self._make_parser(b"s" + struct.pack("<i", len(s)) + s)
        self.assertEqual(p.load(), s)

    def test_load_unicode_string(self):
        s = "hello"
        encoded = s.encode("utf-8")
        p = self._make_parser(b"u" + struct.pack("<i", len(encoded)) + encoded)
        self.assertEqual(p.load(), s)

    def test_load_small_tuple(self):
        # TYPE_SMALL_TUPLE ')', size=2, then N, N
        p = self._make_parser(b")\x02NN")
        self.assertEqual(p.load(), (None, None))

    def test_load_empty_tuple(self):
        p = self._make_parser(b")\x00")
        self.assertEqual(p.load(), ())

    def test_matches_native_marshal(self):
        """Every constant kind marshal can write must read back unchanged."""
        values = [None, True, False, Ellipsis, 7, -2**70, 2.5, 1.5 - 2j,
                  b"by", "uni\u00e9", "ascii", (1, (2,)), [1, "a"],
                  {"k": 1}, {None: 1, "after": 2}, {1, 2}, frozenset({3}),
                  StopIteration]
        for value in values:
            with self.subTest(value=value):
                self.assertEqual(MarshalParser(marshal.dumps(value)).load(), value)


    def test_load_frozendict(self):
        # TYPE_FROZENDICT '}' (3.15+, marshal v6): dict-shaped, TYPE_NULL ends it.
        # A host without the builtin gets the stand-in, which reprs and hashes
        # like the real frozendict so a constant renders as the call.
        value = self._make_parser(b"}" + b"\xda\x01a" + b"i" + struct.pack("<i", 1) + b"0").load()
        self.assertEqual(value, {"a": 1})
        self.assertEqual(repr(value), "frozendict({'a': 1})")
        self.assertEqual(hash(value), hash(type(value)({"a": 1})))
        self.assertEqual(repr(self._make_parser(b"}0").load()), "frozendict({})")
        # Rendered through the constant rules, so an infinity inside one is a
        # literal, not the bare name ``inf``.
        from pycrefine.instructions import _const_repr
        crafted = self._make_parser(b"}" + b"\xda\x01a" + b"g" + struct.pack("<d", float("inf")) + b"0").load()
        self.assertEqual(_const_repr(crafted), "frozendict({'a': 1e400})")

    def test_load_slice(self):
        # TYPE_SLICE (3.14+): start, stop, step
        p = self._make_parser(b":" + b"i" + struct.pack("<i", 1) + b"NN")
        self.assertEqual(p.load(), slice(1, None, None))

    def test_load_list(self):
        p = self._make_parser(b"[" + struct.pack("<i", 2) + b"TF")
        self.assertEqual(p.load(), [True, False])

    def test_eof_raises(self):
        p = self._make_parser(b"i\x00")  # incomplete int
        with self.assertRaises(EOFError):
            p.load()

    def test_unsupported_type_raises(self):
        p = self._make_parser(b"?")  # not a valid marshal type
        with self.assertRaisesRegex(ValueError, "Unsupported marshal type"):
            p.load()

    def test_ref_flag(self):
        """An object with the ref flag set (0x80) must be stored and retrievable."""
        # 0x80 | ord('N') = 0xCE - flagged None, then a TYPE_REF back to it
        data = bytes([0x80 | ord("N"), ord("r")]) + struct.pack("<i", 0)
        p = self._make_parser(data)
        first = p.load()
        second = p.load()
        self.assertIsNone(first)
        self.assertIsNone(second)


class TestCrossVersionLoading(unittest.TestCase):
    """Bytecode written by another Python version (issue #89)."""

    FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "foreign_pyc")

    def _fixture(self, name):
        return os.path.join(self.FIXTURES, name)

    def test_39_fixture_decompiles_on_any_host(self):
        out = get_decompiler(self._fixture("simple.cpython-39.pyc")).decompile()
        self.assertIn("def show_info(x):", out)
        compile(out, "<decompiled>", "exec")

    def test_39_code_layout(self):
        with open(self._fixture("simple.cpython-39.pyc"), "rb") as f:
            data = f.read()[16:]
        code = MarshalParser(data, (3, 9)).load()
        func = next(c for c in code.co_consts if hasattr(c, "co_code"))
        self.assertEqual(func.co_name, "show_info")
        self.assertEqual(func.co_argcount, 1)
        self.assertEqual(func.co_varnames, ("x", "i"))

    @unittest.skipIf(sys.version_info < (3, 11), "needs a 3.11+ host to write 3.11+ marshal data")
    def test_311_code_layout_matches_host(self):
        src = "def outer(a):\n    b = 1\n    def inner():\n        return a + b\n    return inner\n"
        native = compile(src, "<t>", "exec")
        parsed = MarshalParser(marshal.dumps(native), sys.version_info[:2]).load()
        n_outer = next(c for c in native.co_consts if isinstance(c, types.CodeType))
        p_outer = next(c for c in parsed.co_consts if hasattr(c, "co_code"))
        for attr in ("co_name", "co_qualname", "co_argcount", "co_varnames",
                     "co_cellvars", "co_freevars", "co_names", "co_code",
                     "co_exceptiontable", "co_firstlineno", "co_flags"):
            with self.subTest(attr=attr):
                self.assertEqual(getattr(p_outer, attr), getattr(n_outer, attr))
        n_inner = next(c for c in n_outer.co_consts if isinstance(c, types.CodeType))
        p_inner = next(c for c in p_outer.co_consts if hasattr(c, "co_code"))
        self.assertEqual(p_inner.co_freevars, n_inner.co_freevars)

    def test_foreign_310_plus_bytecode_is_decompiled(self):
        name = ("simple.cpython-313.pyc" if sys.version_info[:2] != (3, 13)
                else "simple.cpython-314.pyc")
        self.assertIn("def ", get_decompiler(self._fixture(name)).decompile())


class TestMarshalParserCodeType(unittest.TestCase):
    """
    Verify that MarshalParser._load_code uses the correct CodeType constructor
    signature for the running Python version.
    """

    def _roundtrip(self, src: str) -> types.CodeType:
        """Compile src, parse the .pyc via native marshal, return the code object."""
        pyc = _compile(src)
        try:
            with open(pyc, "rb") as f:
                data = f.read()
            # Try to find the code object start after known headers
            for offset in (16, 12, 8, 4):
                try:
                    obj = marshal.load(io.BytesIO(data[offset:]))
                    if isinstance(obj, types.CodeType):
                        return obj
                except Exception:
                    continue
            raise ValueError("Could not extract CodeType from .pyc")
        finally:
            os.unlink(pyc)

    def test_roundtrip_simple(self):
        code = self._roundtrip("x = 1\n")
        self.assertIsInstance(code, types.CodeType)

    def test_roundtrip_preserves_name(self):
        code = self._roundtrip("def my_func():\n    pass\n")
        self.assertEqual(code.co_name, "<module>")

    def test_roundtrip_has_consts(self):
        code = self._roundtrip("x = 42\n")
        self.assertIn(42, code.co_consts)

    def test_roundtrip_function_code(self):
        code = self._roundtrip("def add(a, b):\n    return a + b\n")
        func_codes = [c for c in code.co_consts if isinstance(c, types.CodeType)]
        self.assertGreaterEqual(len(func_codes), 1)
        self.assertEqual(func_codes[0].co_argcount, 2)

    def test_roundtrip_is_dis_able(self):
        """Code objects must be accepted by dis.dis()."""
        import dis
        import io
        code = self._roundtrip("x = 1\ny = x + 2\n")
        buf = io.StringIO()
        dis.dis(code, file=buf)
        self.assertGreater(len(buf.getvalue()), 0)


class TestDecompiler39Python39Fixes(unittest.TestCase):
    def _run39_full(self, instructions):
        return _run39_full_impl(instructions)

    def _run39(self, instructions):
        """
        Run Decompiler39 on a synthetic instruction list.
        Patches is_jump_target from argval targets (Fix 2)
        """
        code = compile("pass", "<test>", "exec")
        dec = Decompiler39(code)
        dec.instructions = list(instructions)

        _JUMP_OPS = {
            "FOR_ITER", "JUMP_FORWARD", "JUMP_ABSOLUTE",
            "POP_JUMP_IF_FALSE", "POP_JUMP_IF_TRUE",
            "JUMP_IF_FALSE_OR_POP", "JUMP_IF_TRUE_OR_POP",
            "SETUP_FINALLY", "SETUP_WITH", "JUMP_IF_NOT_EXC_MATCH",
        }
        targets = set()
        for ins in dec.instructions:
            if ins.opname in _JUMP_OPS and isinstance(ins.argval, int):
                targets.add(ins.argval)
        dec.instructions = [
            BytecodeInstruction(
                ins.opcode, ins.opname, ins.arg, ins.argval,
                ins.offset, ins.starts_line,
                ins.offset in targets,
            )
            for ins in dec.instructions
        ]

        # Run prescan then main decode loop
        dec.pc = 0
        dec.blocks = []
        dec.prescan.while_header_targets = {}
        dec.prescan.while_body_offsets = set()
        dec.prescan.while_true_ends = set()
        dec._prescan_while_loops()

        dec.pc = 0
        dec.has_doc = False
        while dec.pc < len(dec.instructions):
            instr = dec.instructions[dec.pc]
            while dec.blocks and instr.offset >= dec.blocks[-1][0]:
                dec.blocks.pop()
                dec.indent_level -= 1
            dec.pc += 1
            dec._handle_instruction(instr)
        return "\n".join(dec.reconstructed)

    def test_is_backward_instruction_backward_jump_absolute(self):
        code = compile("pass", "<test>", "exec")
        dec = Decompiler39(code)
        backward = BytecodeInstruction(113, "JUMP_ABSOLUTE", 4, 4, 10, None, False)
        self.assertTrue(dec._is_backward_instruction(backward))

    def test_is_backward_instruction_forward_jump_absolute_is_false(self):
        code = compile("pass", "<test>", "exec")
        dec = Decompiler39(code)
        forward = BytecodeInstruction(113, "JUMP_ABSOLUTE", 20, 20, 10, None, False)
        self.assertFalse(dec._is_backward_instruction(forward))

    def test_while_loop_uses_jump_absolute_back_edge(self):
        Instr = BytecodeInstruction
        out = self._run39([
            Instr(0, "LOAD_NAME", 0, "n", 0, None, False),
            Instr(0, "LOAD_CONST", 1, 5, 2, None, False),
            Instr(0, "COMPARE_OP", 0, "<", 4, None, False),
            Instr(0, "POP_JUMP_IF_FALSE", 14, 14, 6, None, False),
            Instr(0, "LOAD_CONST", 2, 1, 8, None, False),
            Instr(0, "STORE_NAME", 0, "n", 10, None, False),
            Instr(0, "JUMP_ABSOLUTE", 0, 0, 12, None, False),
            Instr(0, "RETURN_VALUE", None, None, 14, None, True),
        ])
        self.assertIn("while", out)
        self.assertNotIn("if n", out)

    def test_inplace_add_emits_augassign(self):
        Instr = BytecodeInstruction
        out = self._run39([
            Instr(0, "LOAD_NAME", 0, "x", 0, None, False),
            Instr(0, "LOAD_CONST", 1, 3, 2, None, False),
            Instr(0, "INPLACE_ADD", None, None, 4, None, False),
            Instr(0, "STORE_NAME", 0, "x", 6, None, False),
            Instr(0, "RETURN_VALUE", None, None, 8, None, False),
        ])
        self.assertIn("x += 3", out)

    def test_try_except_typed_no_as(self):
        Instr = BytecodeInstruction
        out = self._run39([
            Instr(0, "SETUP_FINALLY", None, 16, 0, None, False),
            Instr(0, "LOAD_CONST", 0, 42, 2, None, False),
            Instr(0, "STORE_NAME", 0, "x", 4, None, False),
            Instr(0, "POP_BLOCK", None, None, 6, None, False),
            Instr(0, "JUMP_FORWARD", None, 32, 8, None, False),
            Instr(0, "DUP_TOP", None, None, 14, None, True),
            Instr(0, "LOAD_NAME", 1, "ValueError", 16, None, False),
            Instr(0, "COMPARE_OP", 10, "exception match", 18, None, False),
            Instr(0, "POP_JUMP_IF_FALSE", 28, 28, 20, None, False),
            Instr(0, "POP_TOP", None, None, 22, None, False),
            Instr(0, "POP_TOP", None, None, 24, None, False),
            Instr(0, "LOAD_CONST", 2, 0, 26, None, False),
            Instr(0, "STORE_NAME", 0, "x", 28, None, False),
            Instr(0, "POP_EXCEPT", None, None, 30, None, False),
            Instr(0, "RETURN_VALUE", None, None, 32, None, False),
        ])
        self.assertIn("try:", out)
        self.assertIn("except ValueError:", out)

    def test_is_backward_jump_jump_backward(self):
        self.assertTrue(Decompiler39._is_backward_jump("JUMP_BACKWARD"))

    def test_is_backward_jump_jump_forward_is_false(self):
        self.assertFalse(Decompiler39._is_backward_jump("JUMP_FORWARD"))

    def test_while_loop_prescan_detects_guard_via_jump_absolute(self):
        Instr = BytecodeInstruction
        code = compile("pass", "<test>", "exec")
        dec = Decompiler39(code)
        dec.instructions = [
            Instr(0, "LOAD_NAME", 0, "n", 0, None, False),
            Instr(0, "LOAD_CONST", 1, 5, 2, None, False),
            Instr(0, "COMPARE_OP", 0, "<", 4, None, False),
            Instr(0, "POP_JUMP_IF_FALSE", 14, 14, 6, None, False),
            Instr(0, "LOAD_CONST", 2, 1, 8, None, False),
            Instr(0, "STORE_NAME", 0, "n", 10, None, False),
            Instr(0, "JUMP_ABSOLUTE", 0, 0, 12, None, False),
            Instr(0, "RETURN_VALUE", None, None, 14, None, True),
        ]
        dec.prescan.while_body_offsets = set()
        dec.prescan.while_header_targets = {}
        dec.prescan.while_true_ends = set()
        dec._prescan_while_loops()
        self.assertGreaterEqual(len(dec.prescan.while_header_targets), 1)

    def test_forward_jump_absolute_treated_as_jump_forward(self):
        Instr = BytecodeInstruction
        out = self._run39([
            Instr(0, "LOAD_CONST", 0, 1, 0, None, False),
            Instr(0, "STORE_NAME", 0, "x", 2, None, False),
            Instr(0, "LOAD_NAME", 0, "x", 4, None, False),
            Instr(0, "LOAD_CONST", 1, 0, 6, None, False),
            Instr(0, "COMPARE_OP", 4, ">", 8, None, False),
            Instr(0, "POP_JUMP_IF_FALSE", 16, 16, 10, None, False),
            Instr(0, "LOAD_CONST", 2, 1, 12, None, False),
            Instr(0, "STORE_NAME", 1, "y", 14, None, False),
            Instr(0, "JUMP_ABSOLUTE", 18, 18, 16, None, False),
            Instr(0, "RETURN_VALUE", None, None, 18, None, True),
        ])
        self.assertNotIn("while", out)

    def test_is_jump_target_set_correctly(self):
        Instr = BytecodeInstruction
        code = compile("pass", "<test>", "exec")
        dec39 = Decompiler39(code)
        raw = [
            Instr(100, "LOAD_CONST", 0, 1, 0, None, False),
            Instr(114, "POP_JUMP_IF_FALSE", 8, 8, 2, None, False),
            Instr(100, "LOAD_CONST", 1, 2, 4, None, False),
            Instr(90, "STORE_NAME", 0, "y", 6, None, False),
            Instr(83, "RETURN_VALUE", None, None, 8, None, False),
        ]
        dec39.instructions = raw
        dec39.code_obj = type("C", (), {
            "co_code": bytes(b for ins in raw for b in [ins.opcode, ins.arg if ins.arg is not None else 0]),
            "co_consts": (1, 2, None), "co_names": ("y",), "co_varnames": (), "co_cellvars": (), "co_freevars": (),
        })()
        dec39._disassemble()
        instr_at_8 = next((i for i in dec39.instructions if i.offset == 8), None)
        self.assertTrue(instr_at_8.is_jump_target)

    def test_try_except_as_binding(self):
        Instr = BytecodeInstruction
        out = self._run39([
            Instr(0, "SETUP_FINALLY", None, 16, 0, None, False),
            Instr(0, "LOAD_CONST", 0, 42, 2, None, False),
            Instr(0, "STORE_NAME", 0, "x", 4, None, False),
            Instr(0, "POP_BLOCK", None, None, 6, None, False),
            Instr(0, "JUMP_FORWARD", None, 36, 8, None, False),
            Instr(0, "DUP_TOP", None, None, 14, None, True),
            Instr(0, "LOAD_NAME", 1, "ValueError", 16, None, False),
            Instr(0, "COMPARE_OP", 10, "exception match", 18, None, False),
            Instr(0, "POP_JUMP_IF_FALSE", 30, 30, 20, None, False),
            Instr(0, "POP_TOP", None, None, 22, None, False),
            Instr(0, "STORE_NAME", 2, "e", 24, None, False),
            Instr(0, "LOAD_CONST", 3, 0, 26, None, False),
            Instr(0, "STORE_NAME", 0, "x", 28, None, False),
            Instr(0, "POP_EXCEPT", None, None, 30, None, False),
            Instr(0, "RETURN_VALUE", None, None, 32, None, False),
        ])
        self.assertIn("except ValueError as e:", out)

    def test_try_except_body_indented_correctly(self):
        Instr = BytecodeInstruction
        out = self._run39([
            Instr(0, "SETUP_FINALLY", None, 12, 0, None, False),
            Instr(0, "LOAD_CONST", 0, 99, 2, None, False),
            Instr(0, "STORE_NAME", 0, "x", 4, None, False),
            Instr(0, "POP_BLOCK", None, None, 6, None, False),
            Instr(0, "JUMP_FORWARD", None, 28, 8, None, False),
            Instr(0, "DUP_TOP", None, None, 12, None, True),
            Instr(0, "LOAD_NAME", 1, "OSError", 14, None, False),
            Instr(0, "COMPARE_OP", 10, "exception match", 16, None, False),
            Instr(0, "POP_JUMP_IF_FALSE", 26, 26, 18, None, False),
            Instr(0, "POP_TOP", None, None, 20, None, False),
            Instr(0, "POP_TOP", None, None, 22, None, False),
            Instr(0, "LOAD_CONST", 2, 0, 24, None, False),
            Instr(0, "STORE_NAME", 0, "x", 26, None, False),
            Instr(0, "POP_EXCEPT", None, None, 28, None, False),
            Instr(0, "RETURN_VALUE", None, None, 30, None, False),
        ])
        for line in out.splitlines():
            if "x = 0" in line:
                self.assertTrue(line.startswith("    "))

    def test_dup_top_not_exception_match_falls_through(self):
        Instr = BytecodeInstruction
        code = compile("pass", "<test>", "exec")
        dec = Decompiler39(code)
        dec.instructions = [Instr(0, "LOAD_CONST", 0, 42, 0, None, False),
                            Instr(0, "DUP_TOP", None, None, 2, None, False)]
        dec.stack = [42]
        dec._handle_instruction(dec.instructions[1])
        self.assertEqual(len(dec.stack), 2)

    def test_inplace_sub_emits_augassign(self):
        Instr = BytecodeInstruction
        out = self._run39([Instr(0, "LOAD_NAME", 0, "x", 0, None, False), Instr(0, "LOAD_CONST", 0, 1, 2, None, False), Instr(
            0, "INPLACE_SUBTRACT", None, None, 4, None, False), Instr(0, "STORE_NAME", 0, "x", 6, None, False), Instr(0, "RETURN_VALUE", None, None, 8, None, False)])
        self.assertIn("x -= 1", out)

    def test_inplace_mul_emits_augassign(self):
        Instr = BytecodeInstruction
        out = self._run39([Instr(0, "LOAD_NAME", 0, "x", 0, None, False), Instr(0, "LOAD_CONST", 0, 2, 2, None, False), Instr(
            0, "INPLACE_MULTIPLY", None, None, 4, None, False), Instr(0, "STORE_NAME", 0, "x", 6, None, False), Instr(0, "RETURN_VALUE", None, None, 8, None, False)])
        self.assertIn("x *= 2", out)

    def test_inplace_xor_emits_augassign(self):
        Instr = BytecodeInstruction
        out = self._run39([Instr(0, "LOAD_NAME", 0, "x", 0, None, False), Instr(0, "LOAD_CONST", 0, 5, 2, None, False), Instr(
            0, "INPLACE_XOR", None, None, 4, None, False), Instr(0, "STORE_NAME", 0, "x", 6, None, False), Instr(0, "RETURN_VALUE", None, None, 8, None, False)])
        self.assertIn("x ^= 5", out)

    def test_inplace_without_matching_store_falls_back(self):
        Instr = BytecodeInstruction
        dec = Decompiler39(compile("pass", "<test>", "exec"))
        dec.stack = ["x", 1]
        dec.instructions = [Instr(0, "L", 0, "x", 0, None, False), Instr(0, "C", 0, 1, 2, None, False), Instr(
            0, "INPLACE_ADD", None, None, 4, None, False), Instr(0, "STORE_NAME", 1, "y", 6, None, False)]
        dec._handle_instruction(dec.instructions[2])
        self.assertEqual(len(dec.stack), 1)
        self.assertIsInstance(dec.stack[-1], str)

    def test_complete_while_with_augassign(self):
        Instr = BytecodeInstruction
        out = self._run39([Instr(0, "LOAD_CONST", 0, 0, 0, None, False), Instr(0, "STORE_NAME", 0, "n", 2, None, False), Instr(0, "LOAD_NAME", 0, "n", 4, None, False), Instr(0, "LOAD_CONST", 1, 3, 6, None, False), Instr(0, "COMPARE_OP", 0, "<", 8, None, False), Instr(0, "POP_JUMP_IF_FALSE", 22, 22, 10, None, False), Instr(
            0, "LOAD_NAME", 0, "n", 12, None, False), Instr(0, "LOAD_CONST", 2, 1, 14, None, False), Instr(0, "INPLACE_ADD", None, None, 16, None, False), Instr(0, "STORE_NAME", 0, "n", 18, None, False), Instr(0, "JUMP_ABSOLUTE", 4, 4, 20, None, False), Instr(0, "RETURN_VALUE", None, None, 22, None, True)])
        self.assertIn("while", out)
        self.assertIn("n += 1", out)

    def test_complete_try_except_with_store(self):
        Instr = BytecodeInstruction
        out = self._run39([Instr(0, "SETUP_FINALLY", None, 14, 0, None, False), Instr(0, "LOAD_CONST", 0, 42, 2, None, False), Instr(0, "STORE_NAME", 0, "x", 4, None, False), Instr(0, "POP_BLOCK", None, None, 6, None, False), Instr(0, "JUMP_FORWARD", None, 30, 8, None, False), Instr(0, "DUP_TOP", None, None, 14, None, True), Instr(0, "LOAD_NAME", 1, "ValueError", 16, None, False), Instr(
            0, "COMPARE_OP", 10, "exception match", 18, None, False), Instr(0, "POP_JUMP_IF_FALSE", 28, 28, 20, None, False), Instr(0, "POP_TOP", None, None, 22, None, False), Instr(0, "POP_TOP", None, None, 24, None, False), Instr(0, "LOAD_CONST", 2, 0, 26, None, False), Instr(0, "STORE_NAME", 0, "x", 28, None, False), Instr(0, "POP_EXCEPT", None, None, 30, None, False), Instr(0, "RETURN_VALUE", None, None, 32, None, False)])
        self.assertIn("try:", out)
        self.assertIn("except ValueError:", out)


class TestDecompiler39ExcCleanupIndent(unittest.TestCase):
    def _run39_full(self, instructions):
        return _run39_full_impl(instructions)

    def test_exc_cleanup_setup_finally_no_indent_change(self):
        from pycrefine import BytecodeInstruction as Instr

        # Full layout as per monolithic instructions
        out = self._run39_full([
            Instr(0, "SETUP_FINALLY",         None, 14,  0, None, False),
            Instr(0, "POP_BLOCK",             None, None, 2, None, False),
            Instr(0, "JUMP_FORWARD",          None, 50,  4, None, False),
            Instr(0, "DUP_TOP",               None, None, 14, None, True),
            Instr(0, "LOAD_GLOBAL",           0, "socket", 16, None, False),
            Instr(0, "LOAD_ATTR",             1, "error",  18, None, False),
            Instr(0, "JUMP_IF_NOT_EXC_MATCH", None, 48,    20, None, False),
            Instr(0, "POP_TOP",               None, None,  22, None, False),
            Instr(0, "STORE_FAST",            0, "e",      24, None, False),
            Instr(0, "POP_TOP",               None, None,  26, None, False),
            Instr(0, "SETUP_FINALLY",         None, 44,    28, None, False),
            Instr(0, "LOAD_GLOBAL",           2, "errormsg", 30, None, False),
            Instr(0, "RAISE_VARARGS",         1, 1,        32, None, False),
            Instr(0, "POP_BLOCK",             None, None,  34, None, False),
            Instr(0, "POP_EXCEPT",            None, None,  36, None, False),
            Instr(0, "LOAD_CONST",            0, None,     38, None, False),
            Instr(0, "STORE_FAST",            0, "e",      40, None, False),
            Instr(0, "DELETE_FAST",           0, "e",      42, None, False),
            Instr(0, "LOAD_CONST",            0, None,     44, None, True),
            Instr(0, "RERAISE",               None, None,  46, None, False),
            Instr(0, "RERAISE",               None, None,  48, None, True),
            Instr(0, "RETURN_VALUE",          None, None,  50, None, True),
        ])
        lines = out.splitlines()
        except_lines = [ln for ln in lines if "except" in ln and "socket.error" in ln]
        self.assertTrue(except_lines)
        exc_indent = len(except_lines[0]) - len(except_lines[0].lstrip())
        raise_lines = [ln for ln in lines if "raise" in ln]
        self.assertTrue(raise_lines)
        raise_indent = len(raise_lines[0]) - len(raise_lines[0].lstrip())
        self.assertEqual(raise_indent, exc_indent + 4)

    def test_dotted_exc_type_load_attr_chain(self):
        from pycrefine import BytecodeInstruction as Instr
        code = compile("pass", "<test>", "exec")
        dec = Decompiler39(code)
        dec.instructions = [
            Instr(0, "DUP_TOP",               None, None,  0, None, True),
            Instr(0, "LOAD_GLOBAL",           0, "socket",  2, None, False),
            Instr(0, "LOAD_ATTR",             1, "error",   4, None, False),
            Instr(0, "JUMP_IF_NOT_EXC_MATCH", None, 20,     6, None, False),
            Instr(0, "POP_TOP",               None, None,   8, None, False),
            Instr(0, "STORE_FAST",            0, "e",       10, None, False),
            Instr(0, "POP_TOP",               None, None,   12, None, False),
            Instr(0, "LOAD_CONST",            0, None,      14, None, False),
            Instr(0, "RERAISE",               None, None,   16, None, False),
            Instr(0, "RERAISE",               None, None,   20, None, True),
        ]
        dec.stack = ["_exc_match"]
        dec.emit.except_header_indents = [0]
        dec.pc = 1
        dup = dec.instructions[0]
        dec._handle_instruction(dup)
        out = "\n".join(dec.reconstructed)
        self.assertIn("socket.error", out)

    def test_jump_absolute_to_while_end_emits_break(self):
        from pycrefine import BytecodeInstruction as Instr
        out = self._run39_full([
            Instr(0, "LOAD_FAST",          0, "a",   0, None, True),
            Instr(0, "POP_JUMP_IF_FALSE",  None, 20,  2, None, False),
            Instr(0, "SETUP_FINALLY",      None, 14,  4, None, False),
            Instr(0, "POP_BLOCK",          None, None, 6, None, False),
            Instr(0, "JUMP_ABSOLUTE",      None, 20,   8, None, False),
            Instr(0, "POP_BLOCK",          None, None, 10, None, False),
            Instr(0, "JUMP_ABSOLUTE",      None, 0,   12, None, False),
            Instr(0, "DUP_TOP",            None, None, 14, None, True),
            Instr(0, "POP_TOP",            None, None, 16, None, False),
            Instr(0, "POP_TOP",            None, None, 18, None, False),
            Instr(0, "LOAD_CONST",         0, None,   20, None, True),
            Instr(0, "RETURN_VALUE",        None, None, 22, None, False),
        ])
        self.assertIn("break", out)

    def test_break_in_try_correct_indent_synthetic(self):
        from pycrefine import BytecodeInstruction as Instr
        out = self._run39_full([
            Instr(0, "SETUP_FINALLY",      None, 14,  0, None, False),
            Instr(0, "JUMP_ABSOLUTE",      None, 20,  2, None, False),
            Instr(0, "POP_BLOCK",          None, None, 4, None, False),
            Instr(0, "JUMP_ABSOLUTE",      None, 0,    6, None, False),
            Instr(0, "DUP_TOP",            None, None, 14, None, True),
            Instr(0, "POP_TOP",            None, None, 16, None, False),
            Instr(0, "POP_TOP",            None, None, 18, None, False),
            Instr(0, "LOAD_CONST",         0, None,   20, None, True),
            Instr(0, "RETURN_VALUE",        None, None, 22, None, False),
        ])
        for line in out.splitlines():
            if "break" in line:
                self.assertTrue(line.startswith("        "),
                                f"Break inside try should be indented twice (8 spaces), got: {line!r}")


class TestStoreDerefDispatch(unittest.TestCase):
    def test_store_deref_closure_assignment_roundtrip(self):
        src = (
            "def outer(flag):\n"
            "    x = 'on' if flag else 'off'\n"
            "    def inner():\n"
            "        return x\n"
            "    return inner()\n"
        )
        out = decompile(src)
        self.assertIn("x", out)
        self.assertIn("on", out)
        self.assertIn("off", out)

    def test_store_deref_no_silent_drop(self):
        from pycrefine import BytecodeInstruction as Instr
        code = compile("pass", "<test>", "exec")
        dec = Decompiler39(code)
        dec.stack = ["'hello'"]
        dec.indent_level = 0
        store_deref = Instr(opcode=125, opname="STORE_DEREF", arg=0, argval="myvar",
                            offset=0, starts_line=None, is_jump_target=False)
        dec._handle_instruction(store_deref)
        out = "\n".join(dec.reconstructed)
        self.assertIn("myvar", out)

    def test_store_deref_in_dispatch_map(self):
        handler = Decompiler39._DISPATCH.get("STORE_DEREF")
        self.assertIsInstance(handler, str)
        self.assertTrue(handler.startswith("_op_"), handler)
        self.assertTrue(callable(getattr(Decompiler39, handler, None)), handler)


class TestChainedComparisons(unittest.TestCase):
    def test_positive_chaining(self):
        from pycrefine import collapse_chained_comparisons

        # Basic case
        self.assertEqual(
            collapse_chained_comparisons("1 <= in_a", "in_a <= 10", "core"),
            "1 <= in_a <= 10"
        )
        # Parentheses match
        self.assertEqual(
            collapse_chained_comparisons("x <= (a + b)", "(a + b) <= 10", "core"),
            "x <= (a + b) <= 10"
        )
        # Multiply chained matching rightmost operator
        self.assertEqual(
            collapse_chained_comparisons("a < b < c", "c < d", "core"),
            "a < b < c < d"
        )
        # Matching variable explicitly (not just substring match)
        self.assertEqual(
            collapse_chained_comparisons("1 <= val", "val == 2", "aggressive"),
            "1 <= val == 2"
        )

    def test_negative_chaining(self):
        from pycrefine import collapse_chained_comparisons

        # Variable name substring overlap (should NOT match)
        self.assertIsNone(
            collapse_chained_comparisons("1 <= in_a", "a <= 10", "core")
        )
        # Function call argument overlap (should NOT match)
        self.assertIsNone(
            collapse_chained_comparisons("foo(x <= y)", "y <= 10", "core")
        )
        # None when beautification disabled or low
        self.assertIsNone(
            collapse_chained_comparisons("1 <= in_a", "in_a <= 10", "none")
        )


class TestSwapCopyStackManip(unittest.TestCase):
    """Direct unit tests for SWAP and COPY stack-manipulation opcodes (#16).

    These verify the exact post-instruction stack state using a synthetic
    Decompiler311Plus instance, independent of any higher-level reconstruction.
    """

    def _make_dec(self):
        code = compile("pass", "<test>", "exec")
        return Decompiler311Plus(code)

    # ── SWAP ────────────────────────────────────────────────────────────────

    def test_swap_2_swaps_tos_and_second(self):
        """SWAP 2 swaps TOS with TOS1 (the 2nd element from top)."""
        dec = self._make_dec()
        dec.stack = ["a", "b", "c"]   # TOS = "c", TOS1 = "b"
        instr = BytecodeInstruction(0, "SWAP", 2, 2, 0, None, False)
        dec._op_stack_manip(instr)
        # After SWAP 2: TOS should be old TOS1 and vice versa
        self.assertEqual(dec.stack, ["a", "c", "b"],
                         "SWAP 2 must exchange TOS with stack[-2]")

    def test_swap_3_swaps_tos_and_third(self):
        """SWAP 3 swaps TOS with the 3rd element from the top."""
        dec = self._make_dec()
        dec.stack = ["a", "b", "c", "d"]  # TOS = "d", 3rd = "b"
        instr = BytecodeInstruction(0, "SWAP", 3, 3, 0, None, False)
        dec._op_stack_manip(instr)
        self.assertEqual(dec.stack, ["a", "d", "c", "b"],
                         "SWAP 3 must exchange TOS with stack[-3]")

    def test_swap_1_is_noop(self):
        """SWAP 1 (swapping TOS with itself) is a no-op."""
        dec = self._make_dec()
        dec.stack = ["x", "y"]
        instr = BytecodeInstruction(0, "SWAP", 1, 1, 0, None, False)
        dec._op_stack_manip(instr)
        # SWAP 1: n == 1, condition `n > 1` is False, so no change
        self.assertEqual(dec.stack, ["x", "y"], "SWAP 1 should be a no-op")

    def test_swap_with_insufficient_stack_is_safe(self):
        """SWAP n with fewer than n elements must not raise."""
        dec = self._make_dec()
        dec.stack = ["only_one"]
        instr = BytecodeInstruction(0, "SWAP", 3, 3, 0, None, False)
        dec._op_stack_manip(instr)

    # ── COPY ────────────────────────────────────────────────────────────────

    def test_copy_1_duplicates_tos(self):
        """COPY 1 pushes a duplicate of TOS (same as DUP_TOP)."""
        dec = self._make_dec()
        dec.stack = ["p", "q"]
        instr = BytecodeInstruction(0, "COPY", 1, 1, 0, None, False)
        dec._op_stack_manip(instr)
        self.assertEqual(dec.stack, ["p", "q", "q"],
                         "COPY 1 must push a copy of TOS")

    def test_copy_2_duplicates_second(self):
        """COPY 2 pushes a copy of the 2nd element from the top."""
        dec = self._make_dec()
        dec.stack = ["a", "b", "c"]  # stack[-2] = "b"
        instr = BytecodeInstruction(0, "COPY", 2, 2, 0, None, False)
        dec._op_stack_manip(instr)
        self.assertEqual(dec.stack, ["a", "b", "c", "b"],
                         "COPY 2 must push a copy of stack[-2]")

    def test_copy_does_not_mutate_original(self):
        """COPY must not alter the position of the copied element."""
        dec = self._make_dec()
        dec.stack = ["x", "y", "z"]
        instr = BytecodeInstruction(0, "COPY", 2, 2, 0, None, False)
        dec._op_stack_manip(instr)
        # Element at position -2 ("y") must still be there
        self.assertEqual(dec.stack[-3], "y",
                         "COPY must not remove the source element")

    def test_copy_with_insufficient_stack_is_safe(self):
        """COPY n with fewer than n elements must not raise."""
        dec = self._make_dec()
        dec.stack = ["only_one"]
        instr = BytecodeInstruction(0, "COPY", 3, 3, 0, None, False)
        dec._op_stack_manip(instr)
        # Stack must be unchanged (guard condition fails silently)
        self.assertEqual(dec.stack, ["only_one"])


if __name__ == "__main__":
    unittest.main()
