"""Release metadata must not show different frontend/backend versions."""
import ast
import json
import unittest
from pathlib import Path


class ReleaseVersionTests(unittest.TestCase):
    def test_backend_and_frontend_release_versions_match(self):
        root = Path(__file__).parents[2]
        package_version = json.loads(
            (root / "frontend" / "package.json").read_text(encoding="utf-8")
        )["version"]
        tree = ast.parse((root / "backend" / "main.py").read_text(encoding="utf-8"))
        backend_version = next(
            node.value.value
            for node in tree.body
            if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "APP_VERSION" for target in node.targets)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        )
        self.assertEqual(backend_version, package_version)


if __name__ == "__main__":
    unittest.main()
