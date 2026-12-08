"""Tests for the console set-up (QuickEdit off). Run: python -m unittest test_console (from monitor/)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import aes_monitor as am  # noqa: E402


class QuickEditOffTest(unittest.TestCase):
    def test_clears_quick_edit_and_sets_extended_flags(self):
        # Windows' usual default: processed + line + echo input, insert, QuickEdit, extended flags.
        default = 0x0001 | 0x0002 | 0x0004 | 0x0020 | 0x0040 | 0x0080
        self.assertEqual(am.quick_edit_off(default), 0x0001 | 0x0002 | 0x0004 | 0x0020 | 0x0080)

    def test_keeps_other_bits_and_adds_extended_flags(self):
        self.assertEqual(am.quick_edit_off(0x0007), 0x0087)

    def test_never_fails_off_windows_or_without_a_console(self):
        am._disable_quick_edit()  # no console handle under the test runner: does nothing, raises nothing


if __name__ == '__main__':
    unittest.main()
