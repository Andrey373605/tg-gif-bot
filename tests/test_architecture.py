"""Prevent accidental imports from outer layers, including inside functions."""
import ast
import sys
import unittest
from importlib.util import resolve_name
from pathlib import Path


class ArchitectureTests(unittest.TestCase):
    def test_dependency_direction(self):
        package = Path(__file__).resolve().parents[1] / "goydik"
        for layer, allowed in {
            "domain": {"domain"},
            "application": {"domain", "application"},
            "handlers": {"domain", "application", "handlers"},
            "adapters": {"domain", "application", "adapters"},
        }.items():
            for path in (package / layer).rglob("*.py"):
                tree = ast.parse(path.read_text(encoding="utf-8"))
                for node in ast.walk(tree):
                    if isinstance(node, ast.ImportFrom):
                        parent = ".".join(path.parent.relative_to(package.parent).parts)
                        imports = [resolve_name("." * node.level + (node.module or ""), parent)]
                    elif isinstance(node, ast.Import):
                        imports = [alias.name for alias in node.names]
                    else:
                        continue
                    for name in imports:
                        top, _, rest = name.partition(".")
                        with self.subTest(path=path.name, line=node.lineno, module=name):
                            if top == "goydik":
                                self.assertIn(rest.split(".")[0], allowed)
                            elif layer in {"domain", "application"}:
                                self.assertIn(top, sys.stdlib_module_names - {"sqlite3", "subprocess", "os"})
                            elif layer == "handlers":
                                self.assertIn(top, (sys.stdlib_module_names - {"sqlite3", "os"}) | {"telegram"})
