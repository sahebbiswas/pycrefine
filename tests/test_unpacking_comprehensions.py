"""3.15 unpacking in comprehensions (PEP 798, #418).

``[*x for x in nested]``, ``{*x for x in nested}`` and ``{**x for x in
nested}`` accumulate with ``LIST_EXTEND``/``SET_UPDATE``/``DICT_UPDATE``
where a plain element uses ``LIST_APPEND``/``SET_ADD``/``MAP_ADD``, at the
same depth below the comprehension's iterators. Before #418 the inlined
comprehension was not recognised at all and came out as a ``for`` loop
followed by ``return [*x]`` -- silently wrong. Mixed elements
(``[0, *x for x in nested]``) are not grammar, so the unpacking element
is always the only element.
"""
import asyncio
import copy
import os
import sys
import unittest

from pycrefine import get_decompiler
from .test_helpers import _compile, decompile

HOST_315 = sys.version_info[:2] >= (3, 15)


def _decompile_strict(source):
    pyc = _compile(source)
    try:
        return get_decompiler(pyc, strict=True).decompile()
    finally:
        os.unlink(pyc)


def _namespace(code):
    namespace = {}
    exec(compile(code, "<t>", "exec"), namespace)  # pylint: disable=exec-used
    return namespace


@unittest.skipUnless(HOST_315, "unpacking in comprehensions is 3.15 syntax")
class TestUnpackingComprehensionShapes(unittest.TestCase):
    def test_list_unpacking_round_trips(self):
        self.assertEqual(
            _decompile_strict("def f(nested):\n    return [*x for x in nested]\n"),
            "def f(nested):\n    return [*x for x in nested]\n")

    def test_set_unpacking_round_trips(self):
        self.assertEqual(
            _decompile_strict("def f(nested):\n    return {*x for x in nested}\n"),
            "def f(nested):\n    return {*x for x in nested}\n")

    def test_dict_unpacking_round_trips(self):
        self.assertEqual(
            _decompile_strict("def f(nested):\n    return {**x for x in nested}\n"),
            "def f(nested):\n    return {**x for x in nested}\n")

    def test_unpacking_with_filter_round_trips(self):
        self.assertEqual(
            _decompile_strict("def f(nested):\n    return [*x for x in nested if x]\n"),
            "def f(nested):\n    return [*x for x in nested if x]\n")
        self.assertEqual(
            _decompile_strict(
                "def f(nested):\n    return {**x for x in nested if x}\n"),
            "def f(nested):\n    return {**x for x in nested if x}\n")

    def test_unpacking_with_nested_clauses_round_trips(self):
        self.assertEqual(
            _decompile_strict(
                "def f(nested):\n    return [*(x + y) for x in nested for y in x]\n"),
            "def f(nested):\n    return [*(x + y) for x in nested for y in x]\n")

    def test_unpacking_conditional_element_round_trips(self):
        self.assertEqual(
            _decompile_strict(
                "def f(nested, c):\n    return [*(x if c else []) for x in nested]\n"),
            "def f(nested, c):\n    return [*(x if c else []) for x in nested]\n")

    def test_unpacking_async_comprehension_round_trips(self):
        self.assertEqual(
            _decompile_strict("async def f(a):\n    return [*x async for x in a]\n"),
            "async def f(a):\n    return [*x async for x in a]\n")
        self.assertEqual(
            _decompile_strict("async def f(a):\n    return {**x async for x in a}\n"),
            "async def f(a):\n    return {**x async for x in a}\n")

    def test_unpacking_mixed_plain_and_async_clauses_round_trips(self):
        self.assertEqual(
            _decompile_strict(
                "async def f(a, nested):\n"
                "    return [*x for x in nested async for y in a]\n"),
            "async def f(a, nested):\n"
            "    return [*x for x in nested async for y in a]\n")

    def test_nested_unpacking_comprehensions_round_trip(self):
        self.assertEqual(
            _decompile_strict(
                "def f(nested):\n    return [[*y for y in x] for x in nested]\n"),
            "def f(nested):\n    return [[*y for y in x] for x in nested]\n")
        self.assertEqual(
            _decompile_strict(
                "def f(nested):\n    return [*[y for y in x] for x in nested]\n"),
            "def f(nested):\n    return [*[y for y in x] for x in nested]\n")

    def test_unpacking_comprehension_behaves_the_same(self):
        # Behaviour, not only source shape, with independent inputs per side.
        source = ("def f(nested):\n"
                  "    return [*x for x in nested if x], {*x for x in nested}\n"
                  "def g(nested):\n"
                  "    return {**x for x in nested}\n")
        original = _namespace(source)
        rebuilt = _namespace(_decompile_strict(source))
        nested = [[1, 2], [], [3]]
        dicts = [{"a": 1}, {"b": 2, "a": 3}]
        self.assertEqual(original["f"](copy.deepcopy(nested)),
                         rebuilt["f"](copy.deepcopy(nested)))
        self.assertEqual(original["g"](copy.deepcopy(dicts)),
                         rebuilt["g"](copy.deepcopy(dicts)))

    def test_unpacking_async_comprehension_behaves_the_same(self):
        source = ("async def f(a):\n"
                  "    return [*x async for x in a]\n")
        rebuilt = _namespace(_decompile_strict(source))

        async def agen():
            for item in ([1, 2], [3]):
                yield item

        self.assertEqual(asyncio.run(rebuilt["f"](agen())), [1, 2, 3])


class TestPlainStarredDisplaysUnchanged(unittest.TestCase):
    def test_starred_displays_round_trip(self):
        self.assertEqual(decompile("def f(xs):\n    return [*xs, 0]\n"),
                         "def f(xs):\n    return [*xs, 0]\n")
        self.assertEqual(decompile("def f(xs):\n    return {*xs, 0}\n"),
                         "def f(xs):\n    return {*xs, 0}\n")
        self.assertEqual(decompile("def f(d):\n    return {**d, 'a': 1}\n"),
                         "def f(d):\n    return {**d, 'a': 1}\n")

    def test_plain_comprehension_element_round_trips(self):
        self.assertEqual(decompile("def f(nested):\n    return [x for x in nested]\n"),
                         "def f(nested):\n    return [x for x in nested]\n")
        self.assertEqual(
            decompile("def f(nested):\n    return {k: v for x in nested"
                      " for k, v in x.items()}\n"),
            "def f(nested):\n    return {k: v for x in nested"
            " for k, v in x.items()}\n")
