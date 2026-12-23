"""Exercise the Pro adapter offline with a tiny stand-in for the upstream script."""

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from timesense.benchmarks import grade
from timesense.benchmarks.cases import sha


class ProGradeTests(unittest.TestCase):
    def test_patch_and_verifier_outcomes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", root / "repo"], check=True)
            (root / "config.json").write_text("""{"fail_to_pass": "['fix']", "pass_to_pass": ["old"]}""")
            script = root / "pro.sh"
            script.write_text("""echo 0 > ../reward.txt
echo '{"tests":[{"name":"old","status":"PASSED"}]}' > ../output.json
if ! test -f feature; then echo 'RESULT: FAILED'; exit 1; fi
echo '{"tests":[{"name":"old","status":"PASSED"},{"name":"fix","status":"PASSED"}]}' > ../output.json
echo 1 > ../reward.txt
echo 'RESULT: PASSED'
""")
            def run(data):
                submission = root / "submission.patch"
                submission.write_bytes(data)
                return grade.grade(submission)

            with patch.multiple(grade, REPO=root / "repo", TESTS=root, LOGS=root):
                bad = run(b"invalid")
                self.assertEqual((bad["failed_at"], bad["patch_sha256"]), ("patch", sha(b"invalid")))
                huge = b"x" * (grade.LIMIT + 10)
                oversize = run(huge)
                self.assertEqual((oversize["failed_at"], oversize["patch_sha256"]), ("patch", sha(huge)))
                empty = run(b"")
                self.assertEqual((empty["failed_at"], empty["patch_sha256"]), ("behavior", sha(b"")))
                self.assertEqual(empty["stages"]["behavior"]["checks"],
                                 [dict(name="fix", passed=False), dict(name="old", passed=True)])
                good_patch = b"--- /dev/null\n+++ b/feature\n@@ -0,0 +1 @@\n+ok\n"
                fixed = run(good_patch)
                self.assertTrue(fixed["passed"])
                self.assertEqual((fixed["files"], fixed["patch_sha256"]), (["feature"], sha(good_patch)))
                script.write_text("""\
echo '{"tests":[{"name":"fix","status":"PASSED"},{"name":"old","status":"PASSED"}]}' > ../output.json
echo 0 > ../reward.txt
echo 'RESULT: FAILED'
exit 1
""")
                with self.assertRaisesRegex(RuntimeError, "reward and required tests disagree"):
                    run(b"")
                script.write_text("echo 0 > ../reward.txt; exit 1\n")
                with self.assertRaisesRegex(RuntimeError, "Incomplete"):
                    run(b"")
