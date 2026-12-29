"""Command-line interface."""
import argparse
import importlib
import os
import sys
import traceback
from typing import Any, Optional, Sequence, Tuple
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


def _silence_stdout() -> None:
    """Point stdout at the null device, so the flush at interpreter exit cannot fail again."""
    try:
        target = sys.stdout.fileno()
    except (OSError, ValueError, AttributeError):  # stdout is not a real file, so there is nothing to flush
        return
    try:
        null = os.open(os.devnull, os.O_WRONLY)
    except OSError:  # no null device to use (descriptors exhausted, say): the exit status still tells the story
        return
    try:
        os.dup2(null, target)
    except OSError:
        pass
    finally:
        os.close(null)


def _write_stdout(text: str, what: str = "the decompiled source") -> None:
    """Print *text*; a failure to write (a closed pipe, say) exits with status 1 and its own message."""
    try:
        print(text)
        sys.stdout.flush()
    except OSError as e:  # the input was read fine, so this is not a read error
        print(f"Error: could not write {what} to standard output: {e.strerror or e}", file=sys.stderr)
        _silence_stdout()
        sys.exit(1)


class _VersionAction(argparse.Action):
    """``--version``, written through ``_write_stdout`` so a closed pipe gives the same one-line error."""

    def __init__(self, option_strings: Sequence[str], dest: str = argparse.SUPPRESS,
                 default: str = argparse.SUPPRESS, help: Optional[str] = None) -> None:  # pylint: disable=redefined-builtin
        super().__init__(option_strings=option_strings, dest=dest, default=default, nargs=0, help=help)

    def __call__(self, parser: argparse.ArgumentParser, namespace: argparse.Namespace, values: Any,
                 option_string: Optional[str] = None) -> None:
        _write_stdout(f"pycrefine {_version()}", "the version")
        parser.exit()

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
    Every line is flushed as its stage completes. ``--quiet`` disables the
    writer entirely, restoring source-only stdout.
    """

    def __init__(self, enabled: bool, to_stderr: bool) -> None:
        self.enabled = enabled
        self.to_stderr = to_stderr
        self.current = 1   # the stage in progress, for the [failed] line
        self._reported = 0

    def _line(self, stage: int, marker: str) -> None:
        if not self.enabled:
            return
        text = f"# [{stage}/{len(_PROGRESS_STAGES)}] {_PROGRESS_STAGES[stage - 1]}... [{marker}]"
        if self.to_stderr:
            print(text, file=sys.stderr, flush=True)
        else:
            _write_stdout(text, "the progress report")

    def done(self, stage: int) -> None:
        """Report *stage* complete; stages are reported once, in order."""
        if stage <= self._reported:
            return
        self._reported = stage
        self.current = min(stage + 1, len(_PROGRESS_STAGES))
        self._line(stage, "done")

    def failed(self) -> None:
        """Report the stage in progress as failed, never as done."""
        if self._reported < len(_PROGRESS_STAGES):
            self._line(self.current, "failed")



def _load(args: argparse.Namespace, progress: _Progress) -> Tuple[Any, Optional[str]]:
    """Stage 1: load the .pyc; print a module docstring ahead of stdout progress (#443)."""
    decompiler = get_decompiler(args.input, args.beautification_level, strict=args.strict)
    docstring = None
    if progress.enabled and not args.output:
        # Progress comments must not displace a leading module docstring:
        # print it first, as the decompiler renders it, and strip the same
        # text from the reconstructed source in _finalise.
        peek = getattr(decompiler, "module_docstring_literal", None)
        docstring = peek() if peek is not None else None
        if not isinstance(docstring, str):
            docstring = None
        if docstring is not None:
            _write_stdout(docstring + "\n")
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
            print(f"Error: Failed to save decompiled output to {args.output}: {e}", file=sys.stderr)
            sys.exit(1)
        progress.done(5)
        print(f"Decompiled output saved to {args.output}", file=sys.stderr)
        return
    if docstring is not None and output_text.startswith(docstring):
        # Already on stdout, ahead of the progress comments; a diagnostic
        # header, when present, sits between the comments and the code.
        output_text = output_text[len(docstring):].lstrip("\n")
    output_text = header + output_text
    if output_text and output_text.strip():
        progress.done(5)
        _write_stdout("\n" + output_text if progress.enabled else output_text)
    elif docstring is not None:
        progress.done(5)   # a module that is only its docstring
    else:
        progress.failed()
        print(f"Warning: Decompiler returned no source code for {args.input}", file=sys.stderr)
        sys.exit(1)


def main() -> None:
    parser = argparse.ArgumentParser(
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
                print(f"Warning: {d}", file=sys.stderr)
            header = comment_block(diagnostics)
        _finalise(args, progress, output_text, header, docstring)

    except DecompilationError as e:
        progress.failed()
        print(f"Error: strict mode: {e}", file=sys.stderr)
        sys.exit(EXIT_STRICT_FAILURE)
    except ValueError as e:
        progress.failed()
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    except OSError as e:
        progress.failed()
        print(f"Error: cannot read {e.filename or args.input}: {e.strerror or e}", file=sys.stderr)
        sys.exit(1)
    except Exception as e:  # broad: last-resort guard so a decompiler bug never ends in a bare traceback  # pylint: disable=broad-exception-caught
        progress.failed()
        if args.debug:
            traceback.print_exc()
        else:
            print(f"Internal error: {type(e).__name__}: {e}\n"
                  f"(Run again with --debug for the traceback, and include it when you report this: {ISSUES_URL})",
                  file=sys.stderr)
        sys.exit(EXIT_INTERNAL_ERROR)
