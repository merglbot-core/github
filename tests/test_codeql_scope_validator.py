"""Include the read-only scope contract in the repository's unittest CI."""

from pathlib import Path
import subprocess
import unittest


class CodeQLScopeValidatorTest(unittest.TestCase):
    def test_node_scope_contract(self):
        test_file = Path(__file__).with_name("codeql-installation-scope.test.mjs")
        result = subprocess.run(
            ["node", "--test", str(test_file)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
