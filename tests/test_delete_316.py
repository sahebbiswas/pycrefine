"""Python 3.16 del-via-store reconstruction, cross-host via an embedded 3.16.0a3 .pyc."""
import base64
import tempfile
import unittest
from pathlib import Path

from pycrefine import get_decompiler

# def cleanup(factory, obj):
#     del factory().attr
#     del obj.get_child().attr
#     del obj.attr
#     del make_factory().attr
#     del obj.m({"a": 1}, k=2).attr
#     del obj.m(*[1], **{"k": 2}).attr
# compiled by CPython 3.16.0a3
PYC_316 = "fg4NCgAAAACSODdrwwAAAGMAAAAAAAAAAAAAAAABAAAAAAAAAHMOAAAAgAAAAE0AFQBvAEwHIQApAWMCAAAAAAAAAAAAAAAHAAAAAwAAAHPgAAAAgAAAAB8AUQAfADIAAAAAAAAAaQAAAAAAAAAAAB8AUQFLAwAAAAAAAAAAAAAAAAAAAAAAADIAAAAAAAAAaQAAAAAAAAAAAB8AUQFpAAAAAAAAAAAAHwBXBQAAAAAAAAAAMgAAAAAAAABpAAAAAAAAAAAAHwBRAUsHAAAAAAAAAAAAAAAAAAAAAAAATQBZAS0BWQJNATUCAAAAAAAAaQAAAAAAAAAAAB8AUQFLBgAAAAAAAAAAAAAAAAAAAAAAAB8AWQEsAS0ATQJZAi0BPAEEAAAAaQAAAAAAAAAAAEwHIQApA1oBYSkB2gFrcgAAAAApBFoEYXR0cloJZ2V0X2NoaWxkWgxtYWtlX2ZhY3RvcnlaAW0pAloHZmFjdG9yeVoDb2JqcwIAAAAmJtoOL3RtcC9kZWwzMTYucHnaB2NsZWFudXByAgAAAAEAAABzXwAAAIEA2AgWiQeLCYwO2AgciAOPDYkNiw/UCBzYCBCIA4wI2AgbjAyLDtQIG9gIIYgDjwWJBYhzkEGIaJghiAXTCBzUCCHYCCSIA48FigWQAYhz0AgfkHOYQZBo0ggf1ggk8wAAAAApAXICAAAAKQByAwAAAHIBAAAA2gg8bW9kdWxlPnIEAAAAAQAAAHMKAAAA8QMBAQH0AgYBJXIDAAAA"


class TestDelete316(unittest.TestCase):
    def test_call_computed_attribute_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.cpython-316.pyc"
            path.write_bytes(base64.b64decode(PYC_316))
            source = get_decompiler(str(path)).decompile()
        self.assertIn("del factory().attr", source)
        self.assertIn("del obj.get_child().attr", source)
        self.assertIn("del obj.attr", source)
        self.assertIn("del make_factory().attr", source)
        self.assertIn("del obj.m({'a': 1}, k=2).attr", source)
        self.assertIn("del obj.m(*[1], k=2).attr", source)
