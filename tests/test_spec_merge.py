"""Тесты доверенного merge SPEC PR (manage-settings/scripts/spec_merge.py).

Главный инвариант: admin-путь (обход branch protection) работает ТОЛЬКО для
data-файла (SPEC.md). PR с кодом/конфигом merge-ться не должен.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import spec_merge  # noqa: E402


class FakeGH:
    """Подмена GitHub-клиента: PR, файлы, ответ merge."""

    def __init__(
        self,
        *,
        state: str = "open",
        merged: bool = False,
        files: list[str] | None = None,
        merge_response: dict | None = None,
    ) -> None:
        self.state = state
        self.merged = merged
        self.files = files if files is not None else ["SPEC.md"]
        self.merge_response = merge_response if merge_response is not None else {"merged": True, "sha": "deadbeef"}
        self.merge_calls: list[tuple[str, int, dict]] = []

    def get(self, path: str) -> object:
        if "/files" in path:
            return [{"filename": name} for name in self.files]
        if "/pulls/" in path:
            return {"number": 12, "state": self.state, "merged": self.merged}
        raise AssertionError(f"unexpected GET {path}")

    def put(self, path: str, data: dict | None = None) -> object:
        self.merge_calls.append((path, len(self.merge_calls), data or {}))
        return self.merge_response


class GuardTest(unittest.TestCase):
    def test_allowed_file_passes(self) -> None:
        spec_merge.check_files(["SPEC.md"], ("SPEC.md",))

    def test_code_file_is_rejected(self) -> None:
        with self.assertRaises(spec_merge.SpecMergeError) as ctx:
            spec_merge.check_files(["SPEC.md", "src/app.ts"], ("SPEC.md",))
        self.assertIn("src/app.ts", str(ctx.exception))

    def test_workflow_file_is_rejected(self) -> None:
        with self.assertRaises(spec_merge.SpecMergeError):
            spec_merge.check_files([".github/workflows/evil.yml"], ("SPEC.md",))

    def test_empty_pr_is_rejected(self) -> None:
        with self.assertRaises(spec_merge.SpecMergeError):
            spec_merge.check_files([], ("SPEC.md",))


class ChangedFilesTest(unittest.TestCase):
    def test_files_from_api(self) -> None:
        gh = FakeGH(files=["SPEC.md", "README.md"])
        self.assertEqual(
            spec_merge.changed_files(gh, "o/r", 12), ["SPEC.md", "README.md"]
        )


class MainTest(unittest.TestCase):
    def _run(self, gh: FakeGH, argv: list[str]) -> tuple[int, dict]:
        import io
        import json
        import os
        import tempfile
        from contextlib import redirect_stdout
        from unittest import mock

        out_file = ""
        with tempfile.TemporaryDirectory() as tmp:
            out_file = str(Path(tmp) / "result.json")
            argv = argv + ["--out", out_file]
            with mock.patch.dict(os.environ, {"GH_TOKEN": "t"}), mock.patch.object(
                spec_merge, "GitHub", lambda token=None: gh
            ), redirect_stdout(io.StringIO()):
                rc = spec_merge.main(argv)
            data = json.loads(Path(out_file).read_text(encoding="utf-8"))
        return rc, data

    def test_merges_spec_only_pr(self) -> None:
        gh = FakeGH()
        rc, data = self._run(gh, ["--repo", "o/r", "--pr", "12"])
        self.assertEqual(rc, 0)
        self.assertTrue(data["merged"])
        self.assertEqual(data["files"], ["SPEC.md"])
        self.assertEqual(len(gh.merge_calls), 1)

    def test_refuses_pr_with_code(self) -> None:
        gh = FakeGH(files=["SPEC.md", "src/app.ts"])
        rc, data = self._run(gh, ["--repo", "o/r", "--pr", "12"])
        self.assertEqual(rc, 1)
        self.assertFalse(data["merged"])
        self.assertIn("src/app.ts", data["reason"])
        self.assertEqual(gh.merge_calls, [])

    def test_already_merged_pr_is_success(self) -> None:
        gh = FakeGH(state="closed", merged=True)
        rc, data = self._run(gh, ["--repo", "o/r", "--pr", "12"])
        self.assertEqual(rc, 0)
        self.assertTrue(data["merged"])
        self.assertTrue(data["already_merged"])
        self.assertEqual(gh.merge_calls, [])

    def test_merge_refused_by_github_is_reported(self) -> None:
        gh = FakeGH(merge_response={"merged": False, "message": "Base branch was modified"})
        rc, data = self._run(gh, ["--repo", "o/r", "--pr", "12"])
        self.assertEqual(rc, 1)
        self.assertFalse(data["merged"])
        self.assertIn("Base branch was modified", data["reason"])


if __name__ == "__main__":
    unittest.main()
