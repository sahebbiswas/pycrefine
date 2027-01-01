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
# compiled by CPython 3.16.0a3
PYC_316 = "fg4NCgAAAAAtAzdrYAAAAGMAAAAAAAAAAAAAAAABAAAAAAAAAHMOAAAAgAAAAE0AFQBvAEwHIQApAWMCAAAAAAAAAAAAAAADAAAAAwAAAHNYAAAAgAAAAB8AUQAfADIAAAAAAAAAaQAAAAAAAAAAAB8AUQFLAwAAAAAAAAAAAAAAAAAAAAAAADIAAAAAAAAAaQAAAAAAAAAAAB8AUQFpAAAAAAAAAAAATAchACkBTikCWgRhdHRyWglnZXRfY2hpbGQpAloHZmFjdG9yeVoDb2JqcwIAAAAmJtoOL3RtcC9kZWwzMTYucHnaB2NsZWFudXByAQAAAAEAAABzIAAAAIEA2AgWiQeLCYwO2AgciAOPDYkNiw/UCBzYCBCIA44I8wAAAAApAXIBAAAAKQByAgAAAHIAAAAA2gg8bW9kdWxlPnIDAAAAAQAAAHMKAAAA8QMBAQH0AgMBEXICAAAA"


class TestDelete316(unittest.TestCase):
    def test_call_computed_attribute_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.cpython-316.pyc"
            path.write_bytes(base64.b64decode(PYC_316))
            source = get_decompiler(str(path)).decompile()
        self.assertIn("del factory().attr", source)
        self.assertIn("del obj.get_child().attr", source)
        self.assertIn("del obj.attr", source)
