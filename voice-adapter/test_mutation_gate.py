"""The mutation gate fails a test file that would not notice a broken mapping."""
import io
import tempfile
import textwrap
import unittest
from pathlib import Path

import mutation_gate

TARGET = textwrap.dedent('''
    VIEWS = {"one": "home", "two": "ask"}


    def route(word):
        if word in VIEWS:
            return "view:" + VIEWS[word]
        return None
''')
STRONG = textwrap.dedent('''
    import unittest
    from router import route


    class T(unittest.TestCase):
        def test_routes(self):
            self.assertEqual(route("one"), "view:home")
            self.assertEqual(route("two"), "view:ask")
            self.assertIsNone(route("three"))
''')
WEAK = "\n".join(line for line in STRONG.splitlines() if 'route("two")' not in line)
assert WEAK != STRONG


class Gate(unittest.TestCase):
    def run_gate(self, tests, target=TARGET):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "router.py").write_text(target)
            (Path(tmp) / "test_router.py").write_text(tests)
            out = io.StringIO()
            code = mutation_gate.gate(Path(tmp) / "router.py", Path(tmp) / "test_router.py", jobs=2, out=out)
            return code, out.getvalue()

    def test_tests_that_check_every_mapping_pass(self):
        code, out = self.run_gate(STRONG)
        self.assertEqual(code, 0, out)
        self.assertIn("0 survived", out)

    def test_a_mapping_no_test_checks_fails_the_gate(self):
        code, out = self.run_gate(WEAK)
        self.assertEqual(code, 1)
        self.assertIn("SURVIVED router.py:2: drop 'two'", out)

    def test_tests_that_fail_unmutated_are_refused(self):
        code, out = self.run_gate(STRONG.replace('"view:home"', '"view:nope"'))
        self.assertEqual(code, 2)

    def test_nomut_lines_are_skipped(self):
        code, out = self.run_gate(WEAK, TARGET.replace('"ask"}', '"ask"}  # nomut: test fixture'))
        self.assertEqual(code, 0, out)


if __name__ == "__main__":
    unittest.main()
