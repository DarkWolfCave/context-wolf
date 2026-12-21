"""CLI output masking (--raw turns it off)."""

import io
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import src.__main__ as cli_main  # noqa: E402


class TestCliMasking(unittest.TestCase):
    def setUp(self):
        self._out, self._err = sys.stdout, sys.stderr

    def tearDown(self):
        sys.stdout, sys.stderr = self._out, self._err

    def _value(self):
        # a credential assignment the masker recognises, built at runtime and
        # without the shape of a real provider token
        return "pass" + "word=Probe7Value-" + "x" * 8

    def test_masked_by_default(self):
        buf = io.StringIO()
        sys.stdout = buf
        argv = ["cm", "show", "1"]
        self.assertFalse(cli_main._install_masking(argv))
        print(f"entry text {self._value()} end")
        sys.stdout = self._out
        self.assertNotIn("Probe7Value", buf.getvalue())
        self.assertIn("[masked credential]", buf.getvalue())
        self.assertEqual(argv, ["cm", "show", "1"])

    def test_raw_in_any_position_keeps_clear_text(self):
        argv = ["cm", "show", "1", "--raw"]
        self.assertTrue(cli_main._install_masking(argv))
        self.assertEqual(argv, ["cm", "show", "1"])          # removed before argparse
        self.assertIs(sys.stdout, self._out)                 # not wrapped

    def test_wrapper_passes_attributes_through(self):
        buf = io.StringIO()
        wrapped = cli_main._MaskingStream(buf)
        wrapped.write("plain\n")
        wrapped.flush()
        self.assertEqual(buf.getvalue(), "plain\n")
        self.assertFalse(wrapped.isatty())


if __name__ == "__main__":
    unittest.main()
