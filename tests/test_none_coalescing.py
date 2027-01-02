"""Python 3.16 ?? (PEP 824) reconstruction, cross-host via an embedded 3.16.0a3 .pyc."""
import base64
import tempfile
import unittest
from pathlib import Path

from pycrefine import get_decompiler

# x = a ?? b / y = a ?? b ?? c / z = a ?? b or c, compiled by CPython 3.16.0a3
PYC_316 = "fg4NCgAAAAA8NjRrKwAAAGMAAAAAAAAAAAAAAAACAAAAAAAAAHNYAAAAgAAAAFgAOQFhAwAAGgAdAFgBbwJYADkBYQkAABoAHQBYATkBYQMAABoAHQBYA28EWAA5AWENAAAaAB0AWAE5ASUAAAAAAAAAYgMAABoAHQBYA28FTAchACkBTikGWgFhWgFiWgF4WgFjWgF5WgF6KQDzAAAAAFoML3RtcC9xcS9zLnB52gg8bW9kdWxlPnIBAAAAAQAAAHMqAAAA8QMBAQHYBAWERogRgAHYBAWES4gRhEuIYYAB2AQFhEuIEY8WiBaIYYIBcgAAAAA="


class TestNoneCoalescing(unittest.TestCase):
    def test_basic_chain_and_mixed_with_or(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.cpython-316.pyc"
            path.write_bytes(base64.b64decode(PYC_316))
            source = get_decompiler(str(path)).decompile()
        self.assertIn("x = a ?? b", source)
        self.assertIn("y = a ?? b ?? c", source)
        self.assertIn("z = (a ?? (b or c))", source)
