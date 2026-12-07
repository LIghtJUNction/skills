import contextlib
import copy
import importlib.util
import io
import json
import subprocess
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "catalog", Path(__file__).resolve().parents[1] / "scripts/catalog.py")
catalog = importlib.util.module_from_spec(spec)
spec.loader.exec_module(catalog)


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.data = json.loads(catalog.DATA.read_text())

    def test_commands_target_skill_directory(self):
        repo = {"repo": "LIghtJUNction/example", "branch": "main"}
        self.assertEqual(catalog.install_command(repo, "SKILL.md"),
                         "npx skills add LIghtJUNction/example")
        self.assertEqual(catalog.install_command(repo, "docs/skills/demo/SKILL.md"),
                         "npx skills add https://github.com/LIghtJUNction/example/tree/main/docs/skills/demo")

    def test_unavailable_highlights_have_no_install_link(self):
        highlights = json.loads((catalog.ROOT / "data/highlights.json").read_text())
        item = next(i for g in highlights for i in g["items"])
        name = f"{catalog.OWNER}/{item['repo']}"
        for missing_repo in (True, False):
            with self.subTest(missing_repo=missing_repo):
                data = copy.deepcopy(self.data)
                if missing_repo:
                    data["repositories"] = [
                        r for r in data["repositories"] if r["repo"] != name]
                else:
                    repo = next(r for r in data["repositories"] if r["repo"] == name)
                    repo["paths"].remove(item["path"])
                readme = catalog.outputs(data)[catalog.ROOT / "README.md"]
                heading = f"#### {catalog.cell(item['name'])}（当前不可用）"
                self.assertIn(heading, readme)
                section = readme.split(heading, 1)[1].split("####", 1)[0]
                self.assertIn("本次公开仓库扫描未找到此技能入口", section)
                self.assertNotIn("npx skills add", section)

    def test_invalid_catalog_rejected(self):
        for field, value in [("truncated", True), ("paths", ["../SKILL.md"])]:
            with self.subTest(field=field):
                bad = copy.deepcopy(self.data)
                bad["repositories"][0][field] = value
                with self.assertRaises(AssertionError):
                    catalog.validate(bad)

    def test_failed_refresh_preserves_previous_files(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "catalog.json"
            target.write_text(json.dumps(self.data))
            before = target.read_bytes()
            with patch.object(catalog, "DATA", target), \
                 patch.object(catalog, "discover", side_effect=RuntimeError("API failure")), \
                 patch("sys.argv", ["catalog.py", "refresh"]):
                with self.assertRaises(RuntimeError):
                    catalog.main()
            self.assertEqual(target.read_bytes(), before)

    def test_unchanged_refresh_does_not_change_timestamp(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "catalog.json"
            target.write_text(json.dumps(self.data, ensure_ascii=False, indent=2) + "\n")
            before = target.read_bytes()
            fresh = copy.deepcopy(self.data)
            fresh["checked_at"] = "2099-01-01T00:00:00+00:00"
            with patch.object(catalog, "DATA", target), \
                 patch.object(catalog, "discover", return_value=fresh), \
                 patch.object(catalog, "outputs", return_value={}), \
                 patch("sys.argv", ["catalog.py", "refresh"]), \
                 contextlib.redirect_stdout(io.StringIO()):
                catalog.main()
            self.assertEqual(target.read_bytes(), before)


class CatalogApiTests(unittest.TestCase):
    def result(self, body, returncode=0):
        return subprocess.CompletedProcess(
            args=["gh", "api"], returncode=returncode,
            stdout=json.dumps(body), stderr="request failed" if returncode else "")

    def test_empty_repository_is_allowed_only_for_tree_scan(self):
        result = self.result(
            {"message": "Git Repository is empty.", "status": "409"}, 1)
        with patch.object(catalog.subprocess, "run", return_value=result):
            self.assertEqual(
                catalog.api("repos/LIghtJUNction/empty/git/trees/main",
                            allow_empty=True),
                {"sha": None, "tree": [], "truncated": False})
            with self.assertRaises(RuntimeError):
                catalog.api("users/LIghtJUNction/repos")

    def test_unrelated_api_failures_are_not_hidden(self):
        errors = [
            {"message": "Conflict", "status": "409"},
            {"message": "Git Repository is empty.", "status": "403"},
            {"message": "Not Found", "status": "404"},
            ["unexpected response"],
        ]
        for error in errors:
            with self.subTest(error=error):
                with patch.object(catalog.subprocess, "run",
                                  return_value=self.result(error, 1)):
                    with self.assertRaises(RuntimeError):
                        catalog.api("tree", allow_empty=True)
        malformed = subprocess.CompletedProcess(
            args=["gh", "api"], returncode=1, stdout="not JSON", stderr="offline")
        with patch.object(catalog.subprocess, "run", return_value=malformed):
            with self.assertRaises(RuntimeError):
                catalog.api("tree", allow_empty=True)

    def test_discovery_keeps_empty_and_populated_repositories(self):
        repos = [dict(name=name, full_name=f"LIghtJUNction/{name}",
                      default_branch="main", fork=False, private=False,
                      description=None, archived=False)
                 for name in ("empty", "populated")]
        def respond(command, **kwargs):
            endpoint = command[-1]
            if endpoint.startswith("users/"):
                return self.result(repos)
            if "/empty/" in endpoint:
                return self.result(
                    {"message": "Git Repository is empty.", "status": "409"}, 1)
            return self.result({"sha": "a" * 40, "truncated": False, "tree": [
                {"type": "blob", "path": "example/SKILL.md"},
                {"type": "tree", "path": "ignored/SKILL.md"},
            ]})
        with patch.object(catalog.subprocess, "run", side_effect=respond):
            data = catalog.discover()
        catalog.validate(data)
        empty, populated = data["repositories"]
        self.assertEqual(empty["repo"], "LIghtJUNction/empty")
        self.assertIsNone(empty["sha"])
        self.assertEqual(empty["paths"], [])
        self.assertEqual(populated["sha"], "a" * 40)
        self.assertEqual(populated["paths"], ["example/SKILL.md"])

    def test_truncated_tree_still_rejects_refresh(self):
        repo = dict(name="populated", full_name="LIghtJUNction/populated",
                    default_branch="main", fork=False, private=False,
                    description=None, archived=False)
        with patch.object(catalog, "api", side_effect=[
                [repo], {"sha": "a" * 40, "tree": [], "truncated": True}]):
            with self.assertRaisesRegex(RuntimeError, "Incomplete tree"):
                catalog.discover()


if __name__ == "__main__":
    unittest.main()
