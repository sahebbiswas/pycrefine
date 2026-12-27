"""tests/known_failures.json stays well formed and points at tests that exist."""
import ast
import re
import unittest
from pathlib import Path

from .conftest import load_known_failures

ROOT = Path(__file__).resolve().parent.parent


def _test_exists(node_id):
    """True when ``path::Class::method`` names a method of a class in that file."""
    path, class_name, method = node_id.split("::")
    source = (ROOT / path).read_text(encoding="utf-8")
    for node in ast.parse(source).body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            return any(isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == method
                       for item in node.body)
    return False


NODE_ID = r"^tests/test_\w+\.py::\w+::test_\w+$"


def _find_method(tree, class_name, method_name):
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                        and item.name == method_name:
                    return item
    return None


def _scoped_assignments(tree, method):
    """List/tuple lengths visible to *method*: module level, then its own locals.

    Assignments in other methods are not visible to the named test, so they
    must not overwrite a module-level sequence it enumerates.
    """
    lengths = {}

    def record(node):
        if isinstance(node, ast.Assign) and isinstance(node.value, (ast.List, ast.Tuple)):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    lengths[target.id] = len(node.value.elts)

    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            record(node)
    if method is not None:
        stack = list(method.body)
        while stack:
            node = stack.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                continue
            record(node)
            stack.extend(ast.iter_child_nodes(node))
    return lengths


def _numeric_case_values(param, tree, method=None):
    """The integer values *param* is generated with by *method* in *tree*.

    Recognises an enclosing ``for i, ... in enumerate(SEQUENCE)`` feeding
    ``subTest(param=i)`` (SEQUENCE a list/tuple literal, or a name assigned one
    at module level or in the method itself), ``for i in range(N)``, and literal
    ``subTest(param=N)`` values in the method. Values generated only by other
    methods do not count. Anything else generates no known values, so a
    mistyped numeric entry fails validation instead of passing on the mere
    presence of ``param=`` in the source.
    """
    lengths = _scoped_assignments(tree, method)

    def sequence_length(node):
        if isinstance(node, (ast.List, ast.Tuple)):
            return len(node.elts)
        if isinstance(node, ast.Name):
            return lengths.get(node.id)
        return None

    def constant_int(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, int) \
                and not isinstance(node.value, bool):
            return node.value
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            value = constant_int(node.operand)
            return -value if value is not None else None
        return None

    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}

    def generated_by(loop):
        call = loop.iter
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name) or not call.args:
            return ()
        if call.func.id == "enumerate":
            length = sequence_length(call.args[0])
            if len(call.args) > 1:
                start = constant_int(call.args[1])
            else:
                keyword = next((k for k in call.keywords if k.arg == "start"), None)
                start = constant_int(keyword.value) if keyword is not None else 0
            if length is not None and start is not None:
                return range(start, start + length)
        elif call.func.id == "range" and len(call.args) == 1:
            stop = constant_int(call.args[0])
            if stop is not None:
                return range(stop)
        return ()

    values = set()
    for node in ast.walk(method if method is not None else tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute) \
                or node.func.attr != "subTest":
            continue
        for keyword in node.keywords:
            if keyword.arg != param:
                continue
            value = constant_int(keyword.value)
            if value is not None:
                values.add(value)
                continue
            if not isinstance(keyword.value, ast.Name):
                continue
            # The parameter is often fed by a differently named loop variable:
            # ``for i, source in enumerate(CLEAN): with self.subTest(case=i):``.
            # Only a loop enclosing this subTest call generates its values.
            ancestor = parents.get(node)
            while ancestor is not None:
                if isinstance(ancestor, (ast.For, ast.comprehension)):
                    target = ancestor.target
                    first = target.elts[0] if isinstance(target, ast.Tuple) and target.elts else target
                    if isinstance(first, ast.Name) and first.id == keyword.value.id:
                        values.update(generated_by(ancestor))
                        break
                ancestor = parents.get(ancestor)
    return values


def _case_in_source(name, source, node_id=None):
    """True when a known-failure case key names a subTest value of the named test.

    Numeric keys are validated against the values that test itself generates;
    without *node_id* the whole file is the scope (used only by the unit tests
    below, which pass synthetic sources).
    """
    tree = ast.parse(source)
    method = None
    if node_id is not None:
        _, class_name, method_name = node_id.split("::")
        method = _find_method(tree, class_name, method_name)
        if method is None:
            return False
    strings = {node.value for node in ast.walk(tree)
               if isinstance(node, ast.Constant) and isinstance(node.value, str)}
    if name.startswith("msg:"):
        return name[4:] in strings
    if "=" in name:
        param, _, text = name.partition("=")
        try:
            value = ast.literal_eval(text)
        except (SyntaxError, ValueError):
            return False
        if isinstance(value, str):
            return value in strings
        if isinstance(value, int) and not isinstance(value, bool):
            return value in _numeric_case_values(param, tree, method)
        return f"{param}=" in source
    return name in strings


def _groups():
    for tag, groups in load_known_failures().items():
        for group in groups:
            yield tag, group


def _listed_tests(group):
    """Every test a group names, whole or by case."""
    return list(group.get("tests", [])) + list(group.get("cases", {}))


class TestKnownFailures(unittest.TestCase):

    def test_entries_are_well_formed(self):
        """Each group names a Python minor version, an issue, a reason and its tests or cases."""
        known = load_known_failures()
        self.assertTrue(known)
        for tag, group in _groups():
            self.assertRegex(tag, r"^3\.\d+$")
            with self.subTest(version=tag, issue=group.get("issue")):
                self.assertIsInstance(group["issue"], int)
                self.assertTrue(group["reason"].strip())
                self.assertTrue(_listed_tests(group))
                self.assertFalse(set(group) - {"issue", "reason", "tests", "cases"})
                for node_id in _listed_tests(group):
                    self.assertRegex(node_id, NODE_ID)
                for node_id, names in group.get("cases", {}).items():
                    self.assertTrue(names, node_id)
                    self.assertEqual(len(names), len(set(names)), node_id)
                    self.assertTrue(all(isinstance(n, str) and n for n in names), node_id)

    def test_every_entry_names_an_existing_test(self):
        """A renamed or deleted test must not leave a stale entry behind."""
        for tag, group in _groups():
            for node_id in _listed_tests(group):
                with self.subTest(version=tag, test=node_id):
                    self.assertTrue(_test_exists(node_id), f"{node_id} does not exist")

    def test_every_case_names_a_case_of_its_test(self):
        """A renamed case must not leave a stale entry behind; the case is named in the file.

        A case is named by its ``case=name`` value, by ``msg:<message>``, or by
        ``<param>=<repr>`` (see conftest); the underlying value must appear in the
        test file, quoted when it is a string.
        """
        for tag, group in _groups():
            for node_id, names in group.get("cases", {}).items():
                source = (ROOT / node_id.split("::")[0]).read_text(encoding="utf-8")
                for name in names:
                    with self.subTest(version=tag, test=node_id, case=name):
                        self.assertTrue(_case_in_source(name, source, node_id),
                                        f"{name} is not a case in {node_id.split('::')[0]}")

    def test_numeric_case_must_be_a_generated_value(self):
        """``case=999`` must not pass just because the source contains ``case=``."""
        source = (ROOT / "tests/test_diagnostic_constructs.py").read_text(encoding="utf-8")
        self.assertTrue(_case_in_source("case=4", source))
        self.assertFalse(_case_in_source("case=999", source))
        self.assertFalse(_case_in_source("case=-1", source))

    def test_numeric_case_validation_is_scoped_to_the_named_test(self):
        """Another method's locals and literals must not validate a stale entry."""
        shadowed = (
            "CLEAN = [1, 2, 3]\n"
            "class T:\n"
            "    def test_a(self):\n"
            "        for i, x in enumerate(CLEAN):\n"
            "            with self.subTest(case=i):\n"
            "                pass\n"
            "    def test_b(self):\n"
            "        CLEAN = [0, 0, 0, 0, 0, 0, 0, 0]\n"
        )
        node_id = "tests/test_x.py::T::test_a"
        self.assertTrue(_case_in_source("case=2", shadowed, node_id))
        self.assertFalse(_case_in_source("case=7", shadowed, node_id))
        literal_elsewhere = (
            "class T:\n"
            "    def test_a(self):\n"
            "        for i in range(2):\n"
            "            with self.subTest(case=i):\n"
            "                pass\n"
            "    def test_b(self):\n"
            "        with self.subTest(case=4):\n"
            "            pass\n"
        )
        self.assertTrue(_case_in_source("case=1", literal_elsewhere, node_id))
        self.assertFalse(_case_in_source("case=4", literal_elsewhere, node_id))

    def test_enumerate_start_keyword_is_read(self):
        """``enumerate(xs, start=4)`` generates from 4, like the positional form."""
        for form in ('enumerate(["x"], 4)', 'enumerate(["x"], start=4)'):
            source = (
                "class T:\n"
                "    def test_a(self):\n"
                f"        for i, x in {form}:\n"
                "            with self.subTest(case=i):\n"
                "                pass\n"
            )
            node_id = "tests/test_x.py::T::test_a"
            with self.subTest(form=form):
                self.assertTrue(_case_in_source("case=4", source, node_id))
                self.assertFalse(_case_in_source("case=0", source, node_id))

    def test_each_test_and_case_is_listed_once_per_version(self):
        """A test or case belongs to one issue per version, so fixing the issue removes the entry."""
        for tag, groups in load_known_failures().items():
            tests = [node_id for group in groups for node_id in group.get("tests", [])]
            self.assertEqual(len(tests), len(set(tests)), tag)
            cases = [(node_id, name) for group in groups
                     for node_id, names in group.get("cases", {}).items() for name in names]
            self.assertEqual(len(cases), len(set(cases)), tag)
            # a test marked as failing as a whole has no cases that run
            self.assertFalse({node_id for node_id, _ in cases} & set(tests), tag)

    def test_expected_failing_cases_are_found_by_short_id(self):
        """The subTest hook looks cases up by (module, class, method)."""
        from unittest import mock

        from . import conftest

        known = {"3.10": [{"issue": 1, "reason": "r", "cases": {
            "tests/test_control_flow.py::TestLoopContinueAndTailIf::test_behavior_is_preserved": ["R_for_try_if"]}}]}
        with mock.patch.object(conftest, "load_known_failures", return_value=known):
            cases = conftest.expected_failing_cases("3.10")
            self.assertIn("R_for_try_if",
                          cases[("test_control_flow", "TestLoopContinueAndTailIf", "test_behavior_is_preserved")])
            self.assertEqual(conftest.expected_failing_cases("3.99"), {})


if __name__ == "__main__":
    unittest.main()
