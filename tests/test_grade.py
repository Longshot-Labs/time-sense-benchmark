"""Exercise the Pro adapter offline with a tiny stand-in for the upstream script."""

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from timesense import grade


class ProGradeTests(unittest.TestCase):
    def test_patch_and_verifier_outcomes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", root / "repo"], check=True)
            (root / "config.json").write_text("""{"fail_to_pass": "['fix']", "pass_to_pass": ["old"]}""")
            script = root / "test.sh"
            script.write_text("""echo 0 > ../reward.txt
echo '{"tests":[{"name":"old","status":"PASSED"}]}' > ../output.json
if ! test -f feature; then echo 'RESULT: FAILED'; exit 1; fi
echo '{"tests":[{"name":"old","status":"PASSED"},{"name":"fix","status":"PASSED"}]}' > ../output.json
echo 1 > ../reward.txt
echo 'RESULT: PASSED'
""")
            with patch.multiple(grade, REPO=root / "repo", TESTS=root, LOGS=root):
                self.assertEqual(grade.grade(b"invalid")["failed_at"], "patch")
                empty = grade.grade(b"")
                self.assertEqual(empty["failed_at"], "behavior")
                self.assertEqual(empty["stages"]["behavior"]["checks"],
                                 [dict(name="fix", passed=False), dict(name="old", passed=True)])
                fixed = grade.grade(b"--- /dev/null\n+++ b/feature\n@@ -0,0 +1 @@\n+ok\n")
                self.assertTrue(fixed["passed"])
                self.assertEqual(fixed["files"], ["feature"])
                script.write_text("echo 0 > ../reward.txt; echo 'RESULT: FAILED'; exit 1\n")
                with self.assertRaisesRegex(RuntimeError, "disagree"):
                    grade.grade(b"")
                script.write_text("echo 0 > ../reward.txt; exit 1\n")
                with self.assertRaisesRegex(RuntimeError, "Incomplete"):
                    grade.grade(b"")
