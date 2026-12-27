"""Claude Code reads a skill whose header isn't valid YAML, Codex refuses it: its agents then never see the skill."""
from pathlib import Path
import re
import unittest

SKILLS = Path(__file__).resolve().parents[2]


class SkillHeaders(unittest.TestCase):
    def test_values_are_one_line_strings_every_parser_accepts(self):
        files = sorted(SKILLS.glob("*/SKILL.md"))
        self.assertGreater(len(files), 10)
        for path in files:
            with self.subTest(skill=path.parent.name):
                header = re.match(r"---\n(.*?)\n---\n", path.read_text(), re.S)
                self.assertIsNotNone(header)
                for line in header[1].splitlines():
                    value = re.match(r"(?:name|description): *(.*)", line)
                    if not value or value[1][:1] in ("|", ">", ""):
                        continue
                    value = value[1]
                    if value[0] == '"':
                        self.assertRegex(value, r'^"(?:[^"\\\\]|\\\\.)*"$')
                    elif value[0] == "'":
                        self.assertRegex(value, r"^'(?:[^']|'')*'$")
                    else:
                        self.assertNotRegex(value, r": | #|:$")


if __name__ == "__main__":
    unittest.main()
