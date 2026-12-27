# Limitations

What pycrefine does not reconstruct correctly yet, by Python version and by construct.
Each entry links to its issue, where progress is tracked and reproductions are welcome.
Everything here was checked against the current `main`.

## Python versions

| Bytecode written by | Status |
|---|---|
| 3.9 | Supported and tested in CI. Decompiles under any Python 3.9 or later. `async with` is not rebuilt: it reports `unsupported_opcode` ([#85](https://github.com/sahebbiswas/pycrefine/issues/85)). |
| 3.11, 3.12, 3.13, 3.14 | Supported and tested in CI. Decompiles under any Python 3.9 or later. |
| 3.10 | Partial, and tested in CI: the failures that are known are expected failures in `tests/known_failures.json`. 3.10's block-based handlers (`try`/`except`/`finally`/`with`) are read into the 3.11 form, which has its own gaps: the code after a `try` or a `with` that every path copies can land in the last handler or body ([#301](https://github.com/sahebbiswas/pycrefine/issues/301)). |
| 3.15 | Reconstructable, not yet tested in CI. Code rebuilds under a 3.15 host with the 3.14 backend, plain comprehensions and loops included; delegated virtual iterators (`await`/`yield from`, and with them `async for`, `async with` and async comprehensions), lazy imports and unpacking in comprehensions are known gaps, and it does not yet read under another host ([#413](https://github.com/sahebbiswas/pycrefine/issues/413)–[#419](https://github.com/sahebbiswas/pycrefine/issues/419)). |
| 3.8 and older | Not supported. |

## Constructs that come out wrong

These change what the code does, or produce code that does not compile:

| Construct | Versions | What you get | Issue |
|---|---|---|---|
| `match` / `case` | 3.10+ | a single `if` with the wrong condition | [#85](https://github.com/sahebbiswas/pycrefine/issues/85) |
| `async for` (and a comprehension with `async for`) | 3.9, 3.15 | wrong code; on 3.9 with an `unsupported_version_construct` diagnostic, on 3.15 invalid syntax from the delegated-iterator stack change | [#85](https://github.com/sahebbiswas/pycrefine/issues/85), [#416](https://github.com/sahebbiswas/pycrefine/issues/416) |
| A conditional expression that is the whole condition of a `while` (`while (a if b else c):`), or one operand of `and`/`or` in it | all | the condition is rebuilt as nested `if` statements around the loop, so `b` is tested once instead of on every pass | [#292](https://github.com/sahebbiswas/pycrefine/issues/292) |
| `except*` (exception groups) | 3.11+ | the handler is dropped (a diagnostic is recorded) | [#388](https://github.com/sahebbiswas/pycrefine/issues/388) |
| Function annotations (`def f(x: int) -> str`) | all | the annotations are dropped; class/module variable annotations are kept | [#85](https://github.com/sahebbiswas/pycrefine/issues/85) |
| Type parameters (`def f[T](x: T)`) | 3.12+ | the definition is not rebuilt (`f = <func>()`, with a diagnostic) | [#85](https://github.com/sahebbiswas/pycrefine/issues/85) |
| Lazy imports (`lazy import x`, `lazy from x import y`) | 3.15 | an ordinary eager import, with an `unsupported_version_construct` diagnostic (strict mode refuses) | [#417](https://github.com/sahebbiswas/pycrefine/issues/417) |

Whenever the decompiler knows it is guessing, it records a diagnostic instead of staying
silent: see [Diagnostics](usage.md#diagnostics). Constructs below that it cannot detect still
come out wrong without one.

## Constructs that come out different but equivalent

The code runs the same way, but it does not read like the original:

| Construct | What you get | Issue |
|---|---|---|
| A short `if/elif/else` or conditional expression at the end of a function (3.12+) | separate `if` blocks, each ending in `return` | the compiler duplicates the tail |
| `if` at the end of a loop body | `if not cond: continue` followed by the body | the compiler's layout |
| Dict and list displays with `**` / `*` | `{**{**{}, **b}, **{'x': 1}}`, `[*list(a), *rest]` | how the bytecode builds them |

## Never recovered

Some things are not in the bytecode at all, so no decompiler can bring them back:
comments, blank lines and formatting, the original parentheses, type annotations on local
variables, and code the compiler optimized away (for example `if False:` blocks or
unreachable code after `return`). Files compiled with `python -O` have no `assert`
statements, and with `-OO` no docstrings either.

## Other limits

- **Not every file.** pycrefine reads standard CPython `.pyc` files. It does not unpack
  PyInstaller or zip archives, decrypt protected bytecode, or read PyPy, Jython or
  Cython output. Files without a header can be fixed; see
  [Use cases](use-cases.md#decompile-a-pyc-without-a-header-pyinstaller-marshal-dumps).
- **Silent gaps.** Places where the decompiler knows it is guessing carry a diagnostic
  (see [Diagnostics](usage.md#diagnostics)): a sequence pattern such as `case [a, b]`
  is detected and reported as `unsupported_version_construct` (and fails in strict
  mode), even though the output is still wrong. Only constructs the decompiler cannot
  detect at all still come out wrong without one.
  [Troubleshooting](troubleshooting.md#the-output-is-wrong-or-does-not-compile) lists the
  signs to look for.

## How the project measures this

The test suite checks each construct it covers by running the original and the
decompiled code and comparing what they do, on Python 3.9 to 3.14. The correctness gate
(`quality/check_correctness.py`, described in [correctness.md](correctness.md)) decompiles
a corpus on every pull request and fails if any file gets worse. Both gates run in CI on
every tested version (3.9 to 3.14); 3.15 joins them with
[#419](https://github.com/sahebbiswas/pycrefine/issues/419).
