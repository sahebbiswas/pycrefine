"""The command line: program name, --version, stage progress (#443), and errors for files that cannot be read (#130, #153)."""
import contextlib
import errno
import io
import os
import py_compile
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import pycrefine
from pycrefine import cli
from pycrefine.cli import main
from pycrefine.diagnostics import DecompilationError, Diagnostic


def _run(*argv):
    out, err = io.StringIO(), io.StringIO()
    code = 0
    with patch("sys.argv", ["anything.py", *argv]), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            main()
        except SystemExit as exit_:
            code = exit_.code or 0
    return code, out.getvalue(), err.getvalue()


class TestCommandLine(unittest.TestCase):

    def test_version_option_prints_the_version(self):
        code, out, _ = _run("--version")
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), f"pycrefine {pycrefine.__version__}")

    def test_program_name_does_not_depend_on_how_it_was_started(self):
        code, out, _ = _run("--help")
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("usage: pycrefine "), out[:60])
        self.assertIn("--version", out)

    def test_missing_file_is_a_one_line_error(self):
        code, out, err = _run("/nonexistent/nope.pyc")
        self.assertEqual(code, 1)
        self.assertEqual(out, "# [1/5] Loading bytecode... [failed]\n")
        reason = os.strerror(errno.ENOENT)  # the wording depends on the operating system and its language
        self.assertEqual(err.strip(), f"Error: cannot read /nonexistent/nope.pyc: {reason}")

    def test_directory_is_a_one_line_error(self):
        with tempfile.TemporaryDirectory() as folder:
            code, _, err = _run(folder)
        self.assertEqual(code, 1)
        self.assertTrue(err.startswith("Error: cannot read "), err)
        self.assertEqual(len(err.strip().splitlines()), 1, err)
        self.assertNotIn("Traceback", err)

    def test_source_file_is_reported_as_not_a_pyc(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "module.py")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("import os\n\n\ndef main():\n    print('this is source code')\n")
            code, _, err = _run(path)
        self.assertEqual(code, 1)
        self.assertIn("is not a .pyc file", err)
        self.assertNotIn("Python 3.16", err)
        self.assertNotIn("magic number: 0x", err)

    def test_short_file_is_still_reported_as_too_short(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "tiny.pyc")
            with open(path, "wb") as handle:
                handle.write(b"x = 1\n")
            code, _, err = _run(path)
        self.assertEqual(code, 1)
        self.assertIn("too short", err)

    @unittest.skipUnless((3, 9) <= sys.version_info[:2] <= (3, 15), "the host's .pyc files are not supported")
    def test_failure_to_write_to_stdout_is_not_reported_as_a_read_error(self):
        class ClosedPipe(io.StringIO):
            def write(self, text):
                raise BrokenPipeError(32, "Broken pipe")

        err = io.StringIO()
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "mod.pyc")
            py_compile.compile(self._source(folder), cfile=path, doraise=True)
            with patch("sys.argv", ["pycrefine", path]), contextlib.redirect_stdout(ClosedPipe()), \
                    contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as raised:
                main()
        self.assertEqual(raised.exception.code, 1)
        self.assertIn("could not write the progress report to standard output", err.getvalue())
        self.assertNotIn("cannot read", err.getvalue())

    def test_failure_to_write_survives_a_missing_null_device(self):
        class ClosedPipe(io.StringIO):
            def write(self, text):
                raise BrokenPipeError(32, "Broken pipe")

            def fileno(self):
                return 1

        err = io.StringIO()
        with patch("sys.argv", ["pycrefine", "--version"]), contextlib.redirect_stdout(ClosedPipe()), \
                contextlib.redirect_stderr(err), patch("os.open", side_effect=OSError("no null device")), \
                self.assertRaises(SystemExit) as raised:
            main()
        self.assertEqual(raised.exception.code, 1)
        self.assertIn("could not write the version to standard output", err.getvalue())

    def test_failure_to_write_the_version_is_a_one_line_error(self):
        class ClosedPipe(io.StringIO):
            def write(self, text):
                raise BrokenPipeError(32, "Broken pipe")

        err = io.StringIO()
        with patch("sys.argv", ["pycrefine", "--version"]), contextlib.redirect_stdout(ClosedPipe()), \
                contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as raised:
            main()
        self.assertEqual(raised.exception.code, 1)
        self.assertIn("could not write the version to standard output", err.getvalue())

    @staticmethod
    def _source(folder):
        path = os.path.join(folder, "mod.py")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("x = 1\n")
        return path


STAGES = ("Loading bytecode", "Decoding instructions", "Reconstructing source",
          "Post-processing", "Finalizing output")


def _progress_lines(text):
    return [line for line in text.splitlines() if " [done]" in line or " [failed]" in line]


@unittest.skipUnless((3, 9) <= sys.version_info[:2] <= (3, 15), "the host's .pyc files are not supported")
class TestStageProgress(unittest.TestCase):
    """#443: redirection-safe stage progress, --quiet, and failure marking."""

    def _pyc(self, folder, source):
        path = os.path.join(folder, "mod.py")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(source)
        pyc = os.path.join(folder, "mod.pyc")
        py_compile.compile(path, cfile=pyc, doraise=True)
        return pyc

    @staticmethod
    def _cli_command():
        # Release tests (PYCREFINE_REQUIRE_INSTALLED=1) must exercise the
        # installed package, not the checkout's launcher, which prepends
        # the checkout's src directory.
        if os.environ.get("PYCREFINE_REQUIRE_INSTALLED"):
            return [sys.executable, "-m", "pycrefine"]
        launcher = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "pycrefine.py")
        return [sys.executable, launcher]

    def test_default_stdout_stages_in_order_after_docstring(self):
        with tempfile.TemporaryDirectory() as folder:
            pyc = self._pyc(folder, '"""Recovered module documentation."""\n\n\ndef example():\n    return 42\n')
            code, out, err = _run(pyc)
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        lines = out.splitlines()
        self.assertEqual(lines[0], '"""Recovered module documentation."""')
        self.assertEqual(_progress_lines(out),
                         [f"# [{n}/5] {name}... [done]" for n, name in enumerate(STAGES, 1)])
        self.assertLess(out.index("def example():"), out.index("[5/5]"))
        # Redirected stdout is valid Python and keeps the module __doc__.
        namespace = {}
        exec(compile(out, "recovered.py", "exec"), namespace)  # pylint: disable=exec-used
        self.assertEqual(namespace["__doc__"], "Recovered module documentation.")
        self.assertEqual(namespace["example"](), 42)

    def test_default_stdout_without_docstring_is_valid_python(self):
        with tempfile.TemporaryDirectory() as folder:
            code, out, _ = _run(self._pyc(folder, "x = 1\n"))
        self.assertEqual(code, 0)
        self.assertEqual(len(_progress_lines(out)), 5)
        self.assertTrue(all(line.startswith("# ") for line in _progress_lines(out)))
        namespace = {}
        exec(compile(out, "recovered.py", "exec"), namespace)  # pylint: disable=exec-used
        self.assertEqual(namespace["x"], 1)

    def test_output_file_holds_source_only_and_progress_goes_to_stderr(self):
        with tempfile.TemporaryDirectory() as folder:
            pyc = self._pyc(folder, '"""Doc."""\n\nx = 1\n')
            target = os.path.join(folder, "recovered.py")
            code, out, err = _run(pyc, "-o", target)
            with open(target, encoding="utf-8") as handle:
                saved = handle.read()
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "")
        self.assertNotIn("[done]", saved)
        self.assertTrue(saved.startswith('"""Doc."""'), saved)
        self.assertEqual(_progress_lines(err),
                         [f"# [{n}/5] {name}... [done]" for n, name in enumerate(STAGES, 1)])

    def test_quiet_restores_source_only_stdout(self):
        with tempfile.TemporaryDirectory() as folder:
            code, out, err = _run("--quiet", self._pyc(folder, '"""Doc."""\n\nx = 1\n'))
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        self.assertNotIn("[done]", out)
        self.assertTrue(out.startswith('"""Doc."""'), out)

    def test_quiet_does_not_suppress_errors(self):
        code, out, err = _run("--quiet", "/nonexistent/nope.pyc")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("Error: cannot read", err)

    def test_failure_is_marked_failed_never_done(self):
        code, out, err = _run("/nonexistent/nope.pyc")
        self.assertEqual(code, 1)
        self.assertEqual(_progress_lines(out), ["# [1/5] Loading bytecode... [failed]"])
        self.assertIn("Error: cannot read", err)

    def test_progress_is_streamed_and_flushed_as_stages_complete(self):
        seen = []

        class Recording(io.StringIO):
            def flush(self):
                seen.append(self.getvalue())
                super().flush()

        class FakeDecompiler:
            diagnostics = ()

            def module_docstring_literal(self):
                return None

            def decompile(self, progress=None):
                # Stage 1 was already written and flushed before decompiling.
                seen.append(("during", out.getvalue()))
                for stage in (2, 3, 4):
                    progress(stage)
                return "x = 1\n"

        out, err = Recording(), io.StringIO()
        with patch.object(cli, "get_decompiler", return_value=FakeDecompiler()), \
                patch("sys.argv", ["pycrefine", "mod.pyc"]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            main()
        during = [value for kind, *value in [(item, None) if isinstance(item, str) else item for item in seen]
                  if kind == "during"]
        self.assertIn("# [1/5] Loading bytecode... [done]", during[0][0])
        flushed = [item for item in seen if isinstance(item, str)]
        self.assertTrue(any("# [2/5]" in text and "# [3/5]" not in text for text in flushed), flushed)

    def test_diagnostic_header_follows_progress_and_docstring_stays_first(self):
        diagnostic = Diagnostic("unknown_control_flow", "a guess", sys.version_info[:2])

        class FakeDecompiler:
            diagnostics = (diagnostic,)

            def module_docstring_literal(self):
                return '"""Doc."""'

            def decompile(self, progress=None):
                for stage in (2, 3, 4):
                    progress(stage)
                return '"""Doc."""\n\nx = 1\n'

        with patch.object(cli, "get_decompiler", return_value=FakeDecompiler()):
            code, out, err = _run("mod.pyc")
        self.assertEqual(code, 0, err)
        self.assertIn("Warning:", err)
        self.assertTrue(out.startswith('"""Doc."""'), out)
        self.assertLess(out.index("# pycrefine:"), out.index("x = 1"))
        self.assertLess(out.index("x = 1"), out.index("[5/5]"))
        namespace = {}
        exec(compile(out, "recovered.py", "exec"), namespace)  # pylint: disable=exec-used
        self.assertEqual(namespace["__doc__"], "Doc.")

    def test_strict_failure_marks_the_stage_in_progress(self):
        diagnostic = Diagnostic("unknown_control_flow", "a guess", sys.version_info[:2])

        class FakeDecompiler:
            diagnostics = ()

            def module_docstring_literal(self):
                return None

            def decompile(self, progress=None):
                progress(2)
                raise DecompilationError(diagnostic)

        with patch.object(cli, "get_decompiler", return_value=FakeDecompiler()):
            code, out, err = _run("--strict", "mod.pyc")
        self.assertEqual(code, 3)
        self.assertEqual(_progress_lines(out), ["# [1/5] Loading bytecode... [done]",
                                                "# [2/5] Decoding instructions... [done]",
                                                "# [3/5] Reconstructing source... [failed]"])
        self.assertIn("Error: strict mode:", err)

    def _run_fake(self, argv, fake, out=None, err=None):
        out = io.StringIO() if out is None else out
        err = io.StringIO() if err is None else err
        code = 0
        with patch.object(cli, "get_decompiler", return_value=fake), \
                patch("sys.argv", ["pycrefine", *argv]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                main()
            except SystemExit as exit_:
                code = exit_.code or 0
        return code, out.getvalue(), err.getvalue()

    def test_docstring_is_held_until_decompilation_succeeds(self):
        # Progress must not precede the docstring, and the docstring must
        # not reach stdout before decompilation succeeds, so the lines are
        # held during decompile() and released after it.
        seen = []
        out = io.StringIO()

        class FakeDecompiler:
            diagnostics = ()

            def module_docstring_literal(self):
                return '"""Doc."""'

            def decompile(self, progress=None):
                seen.append(out.getvalue())
                for stage in (2, 3, 4):
                    progress(stage)
                return '"""Doc."""\n\nx = 1\n'

        code, text, err = self._run_fake(["mod.pyc"], FakeDecompiler(), out)
        self.assertEqual(code, 0, err)
        self.assertEqual(seen, [""])
        self.assertTrue(text.startswith('"""Doc."""'), text)
        self.assertLess(text.index("x = 1"), text.index("[5/5]"))

    def test_strict_failure_with_docstring_writes_no_source(self):
        diagnostic = Diagnostic("unknown_control_flow", "a guess", sys.version_info[:2])

        class FakeDecompiler:
            diagnostics = ()

            def module_docstring_literal(self):
                return '"""Doc."""'

            def decompile(self, progress=None):
                progress(2)
                raise DecompilationError(diagnostic)

        code, out, err = self._run_fake(["--strict", "mod.pyc"], FakeDecompiler())
        self.assertEqual(code, 3)
        self.assertNotIn("Doc.", out)
        self.assertEqual(_progress_lines(out), ["# [1/5] Loading bytecode... [done]",
                                                "# [2/5] Decoding instructions... [done]",
                                                "# [3/5] Reconstructing source... [failed]"])
        self.assertIn("Error: strict mode:", err)

    def test_internal_failure_with_docstring_writes_no_source(self):
        class FakeDecompiler:
            diagnostics = ()

            def module_docstring_literal(self):
                return '"""Doc."""'

            def decompile(self, progress=None):
                raise RuntimeError("boom")

        code, out, err = self._run_fake(["mod.pyc"], FakeDecompiler())
        self.assertEqual(code, 4)
        self.assertNotIn("Doc.", out)
        self.assertEqual(_progress_lines(out), ["# [1/5] Loading bytecode... [done]",
                                                "# [2/5] Decoding instructions... [failed]"])
        self.assertIn("Internal error:", err)

    def test_failed_source_write_is_marked_failed_on_stderr(self):
        class FailOnSource(io.StringIO):
            def write(self, text):
                if "x = 1" in text:
                    raise BrokenPipeError(32, "Broken pipe")
                return super().write(text)

        for docstring in (None, '"""Doc."""'):
            class FakeDecompiler:
                diagnostics = ()

                def module_docstring_literal(self):
                    return docstring

                def decompile(self, progress=None):
                    for stage in (2, 3, 4):
                        progress(stage)
                    return ('"""Doc."""\n\n' if docstring else "") + "x = 1\n"

            with self.subTest(docstring=docstring):
                code, out, err = self._run_fake(["mod.pyc"], FakeDecompiler(), FailOnSource())
                self.assertEqual(code, 1)
                self.assertNotIn("[5/5]", out)
                self.assertNotIn("Doc.", out)
                self.assertIn("# [5/5] Finalizing output... [failed]", err)
                self.assertIn("could not write the decompiled source to standard output", err)

    def test_failed_marker_write_failure_keeps_the_strict_exit(self):
        # Stdout accepts the [done] lines but not the [failed] line: the
        # marker falls back to stderr and the strict error and exit 3 stand.
        diagnostic = Diagnostic("unknown_control_flow", "a guess", sys.version_info[:2])

        class FailOnFailed(io.StringIO):
            def write(self, text):
                if "[failed]" in text:
                    raise BrokenPipeError(32, "Broken pipe")
                return super().write(text)

        class FakeDecompiler:
            diagnostics = ()

            def module_docstring_literal(self):
                return None

            def decompile(self, progress=None):
                progress(2)
                raise DecompilationError(diagnostic)

        code, out, err = self._run_fake(["--strict", "mod.pyc"], FakeDecompiler(), FailOnFailed())
        self.assertEqual(code, 3)
        self.assertEqual(_progress_lines(out), ["# [1/5] Loading bytecode... [done]",
                                                "# [2/5] Decoding instructions... [done]"])
        self.assertIn("# [3/5] Reconstructing source... [failed]", err)
        self.assertIn("Error: strict mode:", err)

    def test_closed_stderr_does_not_abort_output_file(self):
        # With -o the progress lines go to stderr; a closed stderr must
        # not abort the run before the valid output is saved.
        class ClosedStderr(io.StringIO):
            def write(self, text):
                raise OSError(errno.EBADF, "Bad file descriptor")

        with tempfile.TemporaryDirectory() as folder:
            pyc = self._pyc(folder, "x = 1\n")
            target = os.path.join(folder, "recovered.py")
            out = io.StringIO()
            with patch("sys.argv", ["pycrefine", pyc, "-o", target]), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(ClosedStderr()):
                main()   # exits 0: no SystemExit, no OSError
            with open(target, encoding="utf-8") as handle:
                saved = handle.read()
        self.assertEqual(out.getvalue(), "")
        self.assertIn("x = 1", saved)
        self.assertNotIn("[done]", saved)

    def test_stderr_failing_only_at_stage_five_keeps_the_saved_output(self):
        # Sibling shape: stderr accepts stages 1-4, then fails on the
        # stage-5 line and the saved message after the file is written.
        class FailLate(io.StringIO):
            def write(self, text):
                if "[5/5]" in text or "saved to" in text:
                    raise OSError(errno.EBADF, "Bad file descriptor")
                return super().write(text)

        class FakeDecompiler:
            diagnostics = ()

            def module_docstring_literal(self):
                return None

            def decompile(self, progress=None):
                for stage in (2, 3, 4):
                    progress(stage)
                return "x = 1\n"

        with tempfile.TemporaryDirectory() as folder:
            target = os.path.join(folder, "recovered.py")
            code, out, err = self._run_fake(["mod.pyc", "-o", target], FakeDecompiler(), err=FailLate())
            with open(target, encoding="utf-8") as handle:
                saved = handle.read()
        self.assertEqual(code, 0)
        self.assertEqual(out, "")
        self.assertIn("x = 1", saved)
        self.assertEqual(len(_progress_lines(err)), 4)

    def test_closed_stderr_does_not_abort_diagnostic_warnings(self):
        # The diagnostic warnings are informational stderr too: losing
        # them to a closed stderr must not lose the saved output.
        diagnostic = Diagnostic("unknown_control_flow", "a guess", sys.version_info[:2])

        class ClosedStderr(io.StringIO):
            def write(self, text):
                raise OSError(errno.EBADF, "Bad file descriptor")

        class FakeDecompiler:
            diagnostics = (diagnostic,)

            def module_docstring_literal(self):
                return None

            def decompile(self, progress=None):
                for stage in (2, 3, 4):
                    progress(stage)
                return "x = 1\n"

        with tempfile.TemporaryDirectory() as folder:
            target = os.path.join(folder, "recovered.py")
            code, _, _ = self._run_fake(["mod.pyc", "-o", target], FakeDecompiler(), err=ClosedStderr())
            with open(target, encoding="utf-8") as handle:
                saved = handle.read()
        self.assertEqual(code, 0)
        self.assertIn("x = 1", saved)
        self.assertIn("# pycrefine:", saved)

    def test_closed_stderr_stream_does_not_abort_output_file(self):
        # A closed stderr stream object raises ValueError, not OSError:
        # informational stderr must not abort -o before the file is saved.
        class ClosedStream(io.StringIO):
            def write(self, text):
                raise ValueError("I/O operation on closed file.")

        with tempfile.TemporaryDirectory() as folder:
            pyc = self._pyc(folder, "x = 1\n")
            target = os.path.join(folder, "recovered.py")
            out = io.StringIO()
            with patch("sys.argv", ["pycrefine", pyc, "-o", target]), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(ClosedStream()):
                main()   # exits 0: no SystemExit, no ValueError
            with open(target, encoding="utf-8") as handle:
                saved = handle.read()
        self.assertEqual(out.getvalue(), "")
        self.assertIn("x = 1", saved)

    @unittest.skipUnless(os.name == "posix", "closed-reader pipes are a POSIX shape")
    def test_broken_stderr_pipe_keeps_the_exit_status(self):
        # Catching the failed stderr flush is not enough: buffered text
        # left pending is retried at interpreter shutdown, which exits
        # with status 120 even though the run itself succeeded (or
        # failed with its own status). The descriptor must be silenced.
        with tempfile.TemporaryDirectory() as folder:
            pyc = self._pyc(folder, "x = 1\n")
            target = os.path.join(folder, "recovered.py")
            shapes = [(["-o", target], pyc, 0), (["--quiet", "-o", target], pyc, 0),
                      (["-o", target], os.path.join(folder, "nope.pyc"), 1)]
            for extra, source, expected in shapes:
                with self.subTest(extra=extra, source=os.path.basename(source)):
                    if os.path.exists(target):
                        os.remove(target)
                    read_end, write_end = os.pipe()
                    os.close(read_end)
                    try:
                        done = subprocess.run([*self._cli_command(), source, *extra],
                                              stdout=subprocess.PIPE, stderr=write_end,
                                              text=True, check=False, cwd=folder)
                    finally:
                        os.close(write_end)
                    self.assertEqual(done.returncode, expected, done.stdout)
                    if expected == 0:
                        with open(target, encoding="utf-8") as handle:
                            self.assertIn("x = 1", handle.read())

    def test_closed_stdout_stream_is_a_write_error_not_a_crash(self):
        # Sibling shape on stdout: a closed stream raises ValueError,
        # which must take the same one-line write-error exit as OSError.
        class ClosedStream(io.StringIO):
            def write(self, text):
                raise ValueError("I/O operation on closed file.")

        with tempfile.TemporaryDirectory() as folder:
            pyc = self._pyc(folder, "x = 1\n")
            for argv in ([pyc], ["--quiet", pyc], ["--version"], ["--help"]):
                with self.subTest(argv=argv):
                    err = io.StringIO()
                    with patch("sys.argv", ["pycrefine", *argv]), \
                            contextlib.redirect_stdout(ClosedStream()), \
                            contextlib.redirect_stderr(err), \
                            self.assertRaises(SystemExit) as raised:
                        main()
                    self.assertEqual(raised.exception.code, 1)
                    self.assertIn("could not write", err.getvalue())

    def test_broken_stderr_keeps_strict_and_internal_exit_statuses(self):
        # The error report itself goes to stderr: losing it to a closed
        # stream must not replace exit 3 (strict) or 4 (internal, even
        # with --debug's traceback) with a crash.
        class ClosedStream(io.StringIO):
            def write(self, text):
                raise ValueError("I/O operation on closed file.")

        diagnostic = Diagnostic("unknown_control_flow", "a guess", sys.version_info[:2])

        class StrictFake:
            diagnostics = ()

            def module_docstring_literal(self):
                return None

            def decompile(self, progress=None):
                raise DecompilationError(diagnostic)

        class BrokenFake:
            diagnostics = ()

            def module_docstring_literal(self):
                return None

            def decompile(self, progress=None):
                raise RuntimeError("boom")

        for argv, fake, expected in ((["--strict", "mod.pyc"], StrictFake(), 3),
                                     (["--debug", "mod.pyc"], BrokenFake(), 4),
                                     (["--nope"], None, 2)):
            with self.subTest(argv=argv):
                out = io.StringIO()
                patches = [patch("sys.argv", ["pycrefine", *argv]),
                           contextlib.redirect_stdout(out),
                           contextlib.redirect_stderr(ClosedStream())]
                if fake is not None:
                    patches.append(patch.object(cli, "get_decompiler", return_value=fake))
                with contextlib.ExitStack() as stack:
                    for item in patches:
                        stack.enter_context(item)
                    with self.assertRaises(SystemExit) as raised:
                        main()
                self.assertEqual(raised.exception.code, expected)

    def test_absent_stderr_never_writes_to_stdout(self):
        # stderr closed at startup is None, and print(file=None) writes
        # to stdout: progress and the save message must be dropped, not
        # land on stdout under -o, and --debug's traceback must not
        # replace exit 4 (or reach stdout) either.
        class BrokenFake:
            diagnostics = ()

            def module_docstring_literal(self):
                return None

            def decompile(self, progress=None):
                raise RuntimeError("boom")

        with tempfile.TemporaryDirectory() as folder:
            pyc = self._pyc(folder, "x = 1\n")
            target = os.path.join(folder, "recovered.py")
            out = io.StringIO()
            with patch("sys.argv", ["pycrefine", pyc, "-o", target]), \
                    contextlib.redirect_stdout(out), patch("sys.stderr", None):
                main()   # exits 0: no SystemExit
            with open(target, encoding="utf-8") as handle:
                self.assertIn("x = 1", handle.read())
            self.assertEqual(out.getvalue(), "")

            out = io.StringIO()
            with patch("sys.argv", ["pycrefine", "--debug", "mod.pyc"]), \
                    patch.object(cli, "get_decompiler", return_value=BrokenFake()), \
                    contextlib.redirect_stdout(out), patch("sys.stderr", None), \
                    self.assertRaises(SystemExit) as raised:
                main()
            self.assertEqual(raised.exception.code, 4)
            self.assertNotIn("Traceback", out.getvalue())

    def test_absent_stdout_is_a_write_error_not_a_crash(self):
        # Sibling shape: stdout closed at startup is None, which must
        # take the one-line write-error exit, not an AttributeError.
        with tempfile.TemporaryDirectory() as folder:
            pyc = self._pyc(folder, "x = 1\n")
            err = io.StringIO()
            with patch("sys.argv", ["pycrefine", pyc]), \
                    patch("sys.stdout", None), contextlib.redirect_stderr(err), \
                    self.assertRaises(SystemExit) as raised:
                main()
            self.assertEqual(raised.exception.code, 1)
            self.assertIn("could not write", err.getvalue())

    @unittest.skipUnless(os.name == "posix", "closing descriptors is a POSIX shape")
    def test_closed_stderr_descriptor_keeps_the_exit_status(self):
        # Descriptor 2 closed after startup: silencing stderr opens
        # /dev/null onto descriptor 2 itself, and closing it again
        # leaves the shutdown flush to fail with status 120. Closed
        # at startup, stderr is absent and stdout must stay clean.
        script = ("import os, sys; os.close(2); "
                  "sys.argv = ['pycrefine', sys.argv[1], '-o', sys.argv[2]]; "
                  "from pycrefine.cli import main; main()")
        with tempfile.TemporaryDirectory() as folder:
            pyc = self._pyc(folder, "x = 1\n")
            target = os.path.join(folder, "recovered.py")
            env = dict(os.environ)
            if not os.environ.get("PYCREFINE_REQUIRE_INSTALLED"):
                src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
                env["PYTHONPATH"] = src
            done = subprocess.run([sys.executable, "-c", script, pyc, target],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True, check=False, cwd=folder, env=env)
            self.assertEqual(done.returncode, 0, done.stdout)
            self.assertEqual(done.stdout, "")

            os.remove(target)
            done = subprocess.run([*self._cli_command(), pyc, "-o", target],
                                  stdout=subprocess.PIPE, text=True, check=False,
                                  cwd=folder, preexec_fn=lambda: os.close(2))
            self.assertEqual(done.returncode, 0, done.stdout)
            self.assertEqual(done.stdout, "")
            with open(target, encoding="utf-8") as handle:
                self.assertIn("x = 1", handle.read())


if __name__ == "__main__":
    unittest.main()
