"""Container-level checks: Dockerfile / Compose wiring without Docker."""

from __future__ import annotations

import ast
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class ComposeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.compose = os.path.join(ROOT, "docker-compose.yml")
        self.dockerfile = os.path.join(ROOT, "Dockerfile")
        with open(self.compose) as handle:
            self.text = handle.read()
        with open(self.dockerfile) as handle:
            self.df = handle.read()

    def test_compose_defines_tape_service_and_volume(self) -> None:
        self.assertIn("services:", self.text)
        self.assertIn("tape:", self.text)
        self.assertIn("build:", self.text)
        self.assertIn("volumes:", self.text)
        self.assertIn("/data", self.text)
        self.assertIn("healthcheck:", self.text)

    def test_dockerfile_copies_tape_and_sets_volume(self) -> None:
        self.assertIn("COPY tape", self.df)
        self.assertIn("TAPE_VOLUME=/data/volume.db", self.df)
        self.assertIn("EXPOSE 8000", self.df)
        self.assertIn("HEALTHCHECK", self.df)

    def test_compose_is_minimal_yaml(self) -> None:
        # Dependency-free structural sanity check (no PyYAML in the image).
        indent = None
        for line in self.text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if not line.startswith(" "):
                self.assertTrue(stripped.endswith(":"), line)
            elif ":" in stripped and not stripped.startswith("-"):
                key = stripped.split(":", 1)[0]
                self.assertNotIn("\t", line)
                self.assertTrue(key.strip())
        self.assertNotIn("\t", self.text)
        self.assertNotIn("${", self.text.split("environment", 1)[0].split("ports")[0]
                         if "ports" in self.text else "")
        self.assertTrue(self.text.rstrip().endswith(("tape-data:", "tape-data")))


class EntrypointTests(unittest.TestCase):
    def test_entrypoint_compiles_and_calls_main(self) -> None:
        path = os.path.join(ROOT, "docker", "entrypoint.py")
        with open(path) as handle:
            tree = ast.parse(handle.read(), path)
        names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
        self.assertIn("main", names)
        self.assertIn("sys", names)


class PackagingTests(unittest.TestCase):
    def test_server_runs_as_module(self) -> None:
        code = (
            f"import sys; sys.path.insert(0, {ROOT!r});"
            "from tape.server import main; import inspect;"
            "print(callable(main))"
        )
        import subprocess

        out = subprocess.check_output([sys.executable, "-c", code], text=True)
        self.assertEqual(out.strip(), "True")

    def test_no_third_party_imports(self) -> None:
        allowed_roots = {
            "argparse", "base64", "binascii", "contextlib", "dataclasses",
            "datetime", "fcntl", "http", "json", "os", "re", "signal",
            "sqlite3", "sys", "threading", "time", "typing", "urllib", "uuid",
            "__future__", "tape",
        }
        for folder in ("tape",):
            for name in os.listdir(os.path.join(ROOT, folder)):
                if not name.endswith(".py"):
                    continue
                path = os.path.join(ROOT, folder, name)
                with open(path) as handle:
                    tree = ast.parse(handle.read(), path)
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        roots = {alias.name.split(".")[0] for alias in node.names}
                    elif isinstance(node, ast.ImportFrom) and node.level == 0:
                        roots = {(node.module or "").split(".")[0]}
                    else:
                        continue
                    for root in roots:
                        self.assertIn(root, allowed_roots, f"{name}: {root}")


if __name__ == "__main__":
    unittest.main()
