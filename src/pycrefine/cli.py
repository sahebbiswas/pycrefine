"""Command-line interface."""
import argparse
import importlib
import os
import sys
import traceback
from typing import Any, List, Optional, Sequence, Tuple
from .diagnostics import DecompilationError, comment_block
from .loader import get_decompiler

# Exit status when --strict stops at the first place the decompiler would have had to guess.
EXIT_STRICT_FAILURE = 3
# Exit status for a failure inside pycrefine itself, as opposed to a file it cannot read.
EXIT_INTERNAL_ERROR = 4
ISSUES_URL = "https://github.com/sahebbiswas/pycrefine/issues"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _version() -> str:
    """The package version. Looked up on demand: the package imports this module, so a top-level import would be circular."""
    return str(importlib.import_module(__package__ or "pycrefine").__version__)


def _silence_stream(stream: Any) -> None:
    """Point *stream* at the null device, so the flush at interpreter exit cannot fail again."""
    try:
        target = stream.fileno()
    except (OSError, ValueError, AttributeError):  # not a real file, so there is nothing to flush
        return
    try:
        null = os.open(os.devnull, os.O_WRONLY)
    except OSError:  # no null device to use (descriptors exhausted, say): the exit status still tells the story
        return
    if null == target:   # the descriptor was closed, and the null device now occupies it: leave it open
        return
    try:
        os.dup2(null, target)
    except OSError:
        pass
    finally:
        os.close(null)


def _try_write_stdout(text: str) -> Optional[OSError]:
    """Write *text* to stdout exactly and flush; return the write error, if any, instead of exiting."""
    if sys.stdout is None:   # closed at startup: there is no stdout to write to
        return OSError("standard output is not available")
    try:
        sys.stdout.write(text)
        sys.stdout.flush()
    except OSError as e:
        return e
    except ValueError as e:   # a closed stream object, or text stdout cannot encode
        return OSError(str(e))
    return None


def _write_stdout(text: str, what: str = "the decompiled source") -> None:
    """Print *text*; a failure to write (a closed pipe, say) exits with status 1 and its own message."""
    error = _try_write_stdout(text + "\n")
    if error is not None:  # the input was read fine, so this is not a read error
        _write_stderr(f"Error: could not write {what} to standard output: {error.strerror or error}")
        _silence_stream(sys.stdout)
        sys.exit(1)


def _write_stderr(text: str) -> None:
    """
    Print *text* to stderr, best effort.

    A closed or unavailable stderr must not abort the run or replace its
    exit status: a closed stream object raises ValueError, and a broken
    pipe leaves buffered text pending, whose flush at interpreter
    shutdown would exit with status 120, so the descriptor is silenced.
    An absent stderr (closed at startup) is dropped outright:
    ``print(file=None)`` would write to stdout instead.
    """
    if sys.stderr is None:
        return
    try:
        print(text, file=sys.stderr, flush=True)
    except OSError:
        _silence_stream(sys.stderr)
    except ValueError:
        pass


class _VersionAction(argparse.Action):
    """``--version``, written through ``_write_stdout`` so a closed pipe gives the same one-line error."""

    def __init__(self, option_strings: Sequence[str], dest: str = argparse.SUPPRESS,
                 default: str = argparse.SUPPRESS, help: Optional[str] = None) -> None:  # pylint: disable=redefined-builtin
        super().__init__(option_strings=option_strings, dest=dest, default=default, nargs=0, help=help)

    def __call__(self, parser: argparse.ArgumentParser, namespace: argparse.Namespace, values: Any,
                 option_string: Optional[str] = None) -> None:
        _write_stdout(f"pycrefine {_version()}", "the version")
        parser.exit()


class _ArgumentParser(argparse.ArgumentParser):
    """Argument messages through the same stream handling as the rest of the CLI."""

    def _print_message(self, message: Optional[str], file: Optional[Any] = None) -> None:
        if not message:
            return
        if file is sys.stderr:
            _write_stderr(message.rstrip("\n"))   # losing it must not replace exit 2
        elif file is None or file is sys.stdout:
            error = _try_write_stdout(message)
            if error is not None:
                _write_stderr(f"Error: could not write the help text to standard output: "
                              f"{error.strerror or error}")
                _silence_stream(sys.stdout)
                sys.exit(1)
        else:
            file.write(message)

# The CLI progress stages (#443), in pipeline order. Stages 2-4 are reported by
# the decompiler at its real boundaries (see DecompilerGeneric.decompile);
# loading and finalizing belong to the CLI itself.
_PROGRESS_STAGES = (
    "Loading bytecode",
    "Decoding instructions",
    "Reconstructing source",
    "Post-processing",
    "Finalizing output",
)


class _Progress:
    """
    Streaming stage progress for the CLI (#443).

    Lines go to stdout as ``#`` comments when the source goes to stdout, so
    redirecting stdout to a ``.py`` file stays valid Python, and to stderr
    when ``-o`` sends the source to a file, so the file holds source only.
    Every line is flushed as its stage completes, except that a module with
    a docstring holds its lines until decompilation succeeds (see _load).
    ``--quiet`` disables the writer entirely, restoring source-only stdout.
    """

    def __init__(self, enabled: bool, to_stderr: bool) -> None:
        self.enabled = enabled
        self.to_stderr = to_stderr
        self.current = 1   # the stage in progress, for the [failed] line
        self._reported = 0
        self._held: Optional[List[str]] = None   # lines held behind a module docstring

    @staticmethod
    def _text(stage: int, marker: str) -> str:
        return f"# [{stage}/{len(_PROGRESS_STAGES)}] {_PROGRESS_STAGES[stage - 1]}... [{marker}]"

    @staticmethod
    def _to_stderr(lines: List[str]) -> None:
        for line in lines:
            _write_stderr(line)

    def hold(self) -> None:
        """Hold stdout lines instead of streaming them, until _finalise or failed() releases them."""
        self._held = []

    def held_lines(self) -> List[str]:
        """Take the held lines, ending the hold."""
        lines = self._held or []
        self._held = None
        return lines

    def _line(self, stage: int, marker: str) -> None:
        if not self.enabled:
            return
        text = self._text(stage, marker)
        if self._held is not None:
            self._held.append(text)
        elif self.to_stderr:
            _write_stderr(text)
        else:
            error = _try_write_stdout(text + "\n")
            if error is not None:
                # The progress report cannot reach stdout; mark the stage
                # failed on stderr, then keep the established error and exit.
                self._to_stderr([self._text(stage, "failed")])
                _write_stderr(f"Error: could not write the progress report to standard output: "
                              f"{error.strerror or error}")
                _silence_stream(sys.stdout)
                sys.exit(1)

    def done(self, stage: int) -> None:
        """Report *stage* complete; stages are reported once, in order."""
        if stage <= self._reported:
            return
        self._reported = stage
        self.current = min(stage + 1, len(_PROGRESS_STAGES))
        self._line(stage, "done")

    def failed(self) -> None:
        """
        Report the stage in progress as failed, never as done.

        Held lines go out first, without the docstring they were held
        behind, so a failure writes no source. If stdout cannot take the
        lines, they go to stderr instead: reporting the failure must not
        replace the caller's own error or exit status.
        """
        if not self.enabled or self._reported >= len(_PROGRESS_STAGES):
            return
        lines = self.held_lines() + [self._text(self.current, "failed")]
        if self.to_stderr:
            self._to_stderr(lines)
        elif _try_write_stdout("\n".join(lines) + "\n") is not None:
            self._to_stderr(lines)
            _silence_stream(sys.stdout)

    def failed_to_stderr(self, held: Optional[List[str]] = None) -> None:
        """Report the stage in progress as failed on stderr, stdout being unusable."""
        if self.enabled and self._reported < len(_PROGRESS_STAGES):
            self._to_stderr((held or []) + [self._text(self.current, "failed")])



def _load(args: argparse.Namespace, progress: _Progress) -> Tuple[Any, Optional[str]]:
    """Stage 1: load the .pyc; note a module docstring stdout progress must not displace (#443)."""
    decompiler = get_decompiler(args.input, args.beautification_level, strict=args.strict)
    docstring = None
    if progress.enabled and not args.output:
        # Progress comments must not precede a leading module docstring,
        # but printing the docstring now would put source on stdout before
        # decompilation succeeds, breaking the strict-mode promise that a
        # failure writes no source. Hold the progress lines instead:
        # _finalise prints the docstring, as the decompiler renders it,
        # ahead of them once the source is ready, and strips the same text
        # from the reconstructed source. The trade is streaming for these
        # modules; a failure releases the held lines with no docstring.
        peek = getattr(decompiler, "module_docstring_literal", None)
        docstring = peek() if peek is not None else None
        if not isinstance(docstring, str):
            docstring = None
        if docstring is not None:
            progress.hold()
    progress.done(1)
    return decompiler, docstring


def _finalise(args: argparse.Namespace, progress: _Progress, output_text: str,
              header: str, docstring: Optional[str]) -> None:
    """Stage 5: write the source to its destination, progress aside (#443)."""
    if args.output:
        try:
            with open(args.output, "w", encoding="utf-8") as f:
                f.write(header + output_text)
        except OSError as e:
            progress.failed()
            _write_stderr(f"Error: Failed to save decompiled output to {args.output}: {e}")
            sys.exit(1)
        progress.done(5)
        _write_stderr(f"Decompiled output saved to {args.output}")
        return
    if docstring is not None and output_text.startswith(docstring):
        # Printed ahead of the held progress comments below; a diagnostic
        # header, when present, sits between the comments and the code.
        output_text = output_text[len(docstring):].lstrip("\n")
    output_text = header + output_text
    if not output_text.strip() and docstring is None:
        progress.failed()
        _write_stderr(f"Warning: Decompiler returned no source code for {args.input}")
        sys.exit(1)
    if not progress.enabled:
        _write_stdout(output_text)
        return
    held = progress.held_lines()
    if docstring is not None:
        text = docstring + "\n\n" + "\n".join(held) + "\n"
        if output_text.strip():
            text += "\n" + output_text
    else:
        text = "\n" + output_text
    if not text.endswith("\n"):
        text += "\n"
    # Stage 5 is done only once stdout has accepted the source, so its
    # line follows the source; a write failure is marked [failed] on
    # stderr, stdout being unusable, with the usual error and exit status.
    error = _try_write_stdout(text)
    if error is not None:
        progress.failed_to_stderr(held)
        _write_stderr(f"Error: could not write the decompiled source to standard output: "
                      f"{error.strerror or error}")
        _silence_stream(sys.stdout)
        sys.exit(1)
    progress.done(5)


def main() -> None:
    parser = _ArgumentParser(
        prog="pycrefine",
        description="A Python .pyc decompiler that reconstructs readable source code from compiled bytecode."
    )
    parser.add_argument("--version", action=_VersionAction, help="Print the version and exit.")
    parser.add_argument("input", help="The .pyc file to decompile")
    parser.add_argument(
        "-o", "--output",
        help="Optional filename to save the decompiled output to. If not supplied, prints to screen."
    )
    parser.add_argument(
        "--beautification-level",
        choices=['none', 'core', 'aggressive'], default='core',
        help="Level of code beautification to apply. 'none' does no beautification. 'core' collapses else-if to elif. 'aggressive' also writes dict displays of two or more entries one entry per line, except dict displays inside f-strings and dict displays that already span several lines."
    )

    parser.add_argument(
        "--strict", action="store_true",
        help="Stop with exit status 3 at the first place the decompiler cannot reconstruct reliably, instead of guessing."
    )

    parser.add_argument(
        "--quiet", action="store_true",
        help="Suppress the stage progress lines. Without --quiet, progress is written as '#' comment lines to standard output (so redirected output stays valid Python), or to standard error when -o writes the source to a file; --quiet restores source-only standard output."
    )

    parser.add_argument(
        "--debug", action="store_true",
        help="Print the full Python traceback when pycrefine fails internally (exit status 4)."
    )

    args = parser.parse_args()
    progress = _Progress(enabled=not args.quiet, to_stderr=bool(args.output))

    try:
        decompiler, docstring = _load(args, progress)
        output_text = decompiler.decompile(progress=progress.done if progress.enabled else None)
        progress.current = 5
        diagnostics = list(getattr(decompiler, "diagnostics", ()))
        header = ""
        if diagnostics and output_text and output_text.strip():
            for d in diagnostics:
                _write_stderr(f"Warning: {d}")
            header = comment_block(diagnostics)
        _finalise(args, progress, output_text, header, docstring)

    except DecompilationError as e:
        progress.failed()
        _write_stderr(f"Error: strict mode: {e}")
        sys.exit(EXIT_STRICT_FAILURE)
    except ValueError as e:
        progress.failed()
        _write_stderr(f"Error: {e}")
        sys.exit(1)
    except OSError as e:
        progress.failed()
        _write_stderr(f"Error: cannot read {e.filename or args.input}: {e.strerror or e}")
        sys.exit(1)
    except Exception as e:  # broad: last-resort guard so a decompiler bug never ends in a bare traceback  # pylint: disable=broad-exception-caught
        progress.failed()
        if args.debug and sys.stderr is not None:   # absent stderr: the traceback has nowhere to go
            try:
                traceback.print_exc(file=sys.stderr)
                sys.stderr.flush()
            except (OSError, ValueError):   # losing the traceback must not replace exit 4
                _silence_stream(sys.stderr)
        else:
            _write_stderr(f"Internal error: {type(e).__name__}: {e}\n"
                          f"(Run again with --debug for the traceback, and include it when you "
                          f"report this: {ISSUES_URL})")
        sys.exit(EXIT_INTERNAL_ERROR)
