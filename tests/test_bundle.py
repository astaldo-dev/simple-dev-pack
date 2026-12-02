import subprocess
import sys
import unittest

from helpers import ROOT


class Bundle(unittest.TestCase):
    def test_the_backend_is_written_from_the_sources(self):
        check = subprocess.run([sys.executable, "-I", str(ROOT / "dev" / "bundle.py"), "--check"], capture_output=True, text=True)
        self.assertEqual(check.returncode, 0, check.stderr)
