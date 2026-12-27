"""3.15 lazy imports (PEP 810, #417).

``IMPORT_NAME``'s arg packs the name index above two flag bits: 1 is the
``lazy`` keyword, 2 marks an import that is always eager (inside a
function/class/try, or a star import), 0 is an ordinary module-level import.
Before #417 the lazy forms decompiled as ordinary eager imports with an
``unsupported_version_construct`` diagnostic, silently changing when the
module loads.
"""
import os
import sys
import tempfile
import unittest

from pycrefine import get_decompiler
from pycrefine.postprocess import merge_imports
from .test_helpers import _compile, decompile

HOST_315 = sys.version_info[:2] >= (3, 15)


def _decompile_strict(source):
    pyc = _compile(source)
    try:
        return get_decompiler(pyc, strict=True).decompile()
    finally:
        os.unlink(pyc)


@unittest.skipUnless(HOST_315, "lazy imports are 3.15 syntax")
class TestLazyImportShapes(unittest.TestCase):
    def test_lazy_import_round_trips(self):
        self.assertEqual(_decompile_strict("lazy import json\n"), "lazy import json\n")

    def test_lazy_import_as_round_trips(self):
        self.assertEqual(_decompile_strict("lazy import json as j\n"),
                         "lazy import json as j\n")

    def test_lazy_dotted_import_round_trips(self):
        self.assertEqual(_decompile_strict("lazy import os.path\n"),
                         "lazy import os.path\n")
        self.assertEqual(_decompile_strict("lazy import os.path as p\n"),
                         "lazy import os.path as p\n")

    def test_lazy_from_import_round_trips(self):
        self.assertEqual(_decompile_strict("lazy from os import path\n"),
                         "lazy from os import path\n")
        self.assertEqual(_decompile_strict("lazy from os import path as p, sep\n"),
                         "lazy from os import path as p, sep\n")

    def test_lazy_relative_from_import_round_trips(self):
        self.assertEqual(_decompile_strict("lazy from . import x\n"),
                         "lazy from . import x\n")
        self.assertEqual(_decompile_strict("lazy from .os import path\n"),
                         "lazy from .os import path\n")

    def test_separate_lazy_from_imports_stay_separate(self):
        # The lazy-imports filter sees each statement's whole fromlist, so
        # merging two statements can turn a lazy import eager (and the
        # reverse for a split statement): boundaries are behaviour.
        self.assertEqual(_decompile_strict("lazy from os import path\nlazy from os import sep\n"),
                         "lazy from os import path\nlazy from os import sep\n")

    def test_multi_name_lazy_from_import_stays_one_statement(self):
        # A non-ASCII module name must not split the statement either.
        self.assertEqual(_decompile_strict("lazy from café import x, y\n"),
                         "lazy from café import x, y\n")
        self.assertEqual(_decompile_strict("lazy from café import x as a, y\n"),
                         "lazy from café import x as a, y\n")

    def test_lazy_and_eager_imports_stay_apart(self):
        self.assertEqual(_decompile_strict("lazy import os\nimport sys\n"),
                         "lazy import os\nimport sys\n")
        self.assertEqual(_decompile_strict("lazy from os import path\nfrom os import sep\n"),
                         "lazy from os import path\nfrom os import sep\n")

    def test_decompiled_lazy_import_loads_on_first_use(self):
        # Behaviour, not just source shape: the module must not execute until
        # the imported name is first used through the module globals.
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "lazymod417.py"), "w", encoding="utf-8") as fh:
                fh.write("value = 42\n")
            sys.path.insert(0, tmp)
            try:
                namespace = {}
                exec(_decompile_strict("lazy import lazymod417\n"), namespace)
                self.assertNotIn("lazymod417", sys.modules)
                exec("result = lazymod417.value", namespace)
                self.assertEqual(namespace["result"], 42)
                self.assertIn("lazymod417", sys.modules)
            finally:
                sys.path.remove(tmp)
                sys.modules.pop("lazymod417", None)


class TestOrdinaryImportsUnchanged(unittest.TestCase):
    def test_plain_imports_round_trip(self):
        self.assertEqual(decompile("import json\n"), "import json\n")
        self.assertEqual(decompile("from os import path as p, sep\n"),
                         "from os import path as p, sep\n")

    def test_multi_name_from_import_from_unicode_module_stays_together(self):
        self.assertEqual(decompile("from café import x, y\n"), "from café import x, y\n")

    def test_relative_from_import_round_trips(self):
        self.assertEqual(decompile("from .os import path\n"), "from .os import path\n")
        self.assertEqual(decompile("from . import x\n"), "from . import x\n")

    def test_always_eager_imports_gain_no_lazy_keyword(self):
        # On 3.15 these carry flag bit 2; on older versions there is no flag.
        out = decompile("def f():\n    import os\n    return os\n")
        self.assertIn("import os", out)
        self.assertNotIn("lazy", out)


class TestMergeImportsKeepsLazyApart(unittest.TestCase):
    def test_lazy_imports_are_left_untouched(self):
        # Merging or deduping lazy statements changes the fromlist the
        # lazy-imports filter sees, so merge_imports must not touch them.
        for text in ("lazy from os import path\nlazy from os import sep",
                     "lazy import os\nlazy import os",
                     "lazy from os import path, sep\nlazy from os import path"):
            with self.subTest(text=text):
                self.assertEqual(merge_imports(text), text)

    def test_lazy_and_eager_never_merge(self):
        text = "lazy from os import path\nfrom os import sep"
        self.assertEqual(merge_imports(text), text)
        text = "lazy import os\nimport sys"
        self.assertEqual(merge_imports(text), text)
