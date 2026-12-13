"""The policy uses the same Java source that ships in the Android app."""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ANDROID = Path(__file__).resolve().parents[1]


class NetworkPolicy(unittest.TestCase):
    @unittest.skipUnless(shutil.which("javac") and shutil.which("java"), "requires JDK 17 or newer")
    def test_application_policy(self):
        with tempfile.TemporaryDirectory() as classes:
            subprocess.run(["javac", "--release", "8", "-d", classes,
                str(ANDROID / "companion/src/io/seagull/nx1/display/LinkDecision.java"),
                str(ANDROID / "tests/fixtures/network/LinkDecisionTest.java")], check=True)
            result = subprocess.run(["java", "-cp", classes, "io.seagull.nx1.display.LinkDecisionTest"],
                                    check=True, capture_output=True, text=True)
            self.assertIn("assertions passed: 50", result.stdout)
