import unittest
from pathlib import Path


class ReadmeTests(unittest.TestCase):
    def test_project_structure_is_alphabetical(self):
        readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
        section = readme.split("## Project structure", 1)[1]
        tree = section.split("```text", 1)[1].split("```", 1)[0]
        previous = []
        for row in tree.strip("\n").splitlines():
            prefix, entry = row.split("── ", 1)
            depth = len(prefix) // 4
            name = entry.partition("#")[0].strip()
            if depth < len(previous):
                sibling = previous[depth]
                self.assertLessEqual(sibling.casefold(), name.casefold(),
                                     f"Move {name} before {sibling} in README.md")
            previous[depth:] = [name]
