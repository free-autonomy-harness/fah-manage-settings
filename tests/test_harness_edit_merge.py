"""P-H2.7c: тесты доверенного merger'а meta-edit PR.

Главный инвариант: merge meta-edit PR (правка базового харнеса) выполняется
ТОЛЬКО когда выполнены все гейты:

- PR помечен label `harness:meta-edit`;
- PR меняет ровно один файл из allow-list мета-редактора;
- независимый ревьюер поставил check run `meta-review` на head SHA = success;
- kill switch `HARNESS_META_EDIT_PAUSE` не выключен.

Любой отказ → merge не выполняется, причина в stderr/JSON-логе.
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import harness_edit_merge as hem  # noqa: E402

REPO = "free-autonomy-harness/harness-work"
HEAD_SHA = "a" * 40
NEW_HEAD_SHA = "c" * 40


class FakeGH:
    """Подмена GitHub-клиента: PR, файлы, check runs, переменные, merge."""

    def __init__(
        self,
        *,
        state: str = "open",
        merged: bool = False,
        labels: list[str] | None = None,
        files: list[str] | None = None,
        patches: dict[str, str] | None = None,
        check_runs: list[dict] | None = None,
        variables: dict[str, str] | None = None,
        merge_responses: list[dict] | None = None,
        mergeable_state: str = "clean",
        head_sha: str = HEAD_SHA,
        update_branch_ok: bool = True,
        files_after_rebase: list[str] | None = None,
        patches_after_rebase: dict[str, str] | None = None,
    ) -> None:
        self.state = state
        self.merged = merged
        self.labels = labels if labels is not None else ["harness:meta-edit"]
        self.files = files if files is not None else ["scripts/prompt.md"]
        self.patches = patches if patches is not None else {}
        self.check_runs = (
            check_runs
            if check_runs is not None
            else [
                {
                    "id": 1,
                    "name": "meta-review",
                    "head_sha": HEAD_SHA,
                    "status": "completed",
                    "conclusion": "success",
                }
            ]
        )
        self.variables = variables if variables is not None else {}
        self.merge_responses = merge_responses
        self.mergeable_state = mergeable_state
        self.head_sha = head_sha
        self.update_branch_ok = update_branch_ok
        self.files_after_rebase = files_after_rebase
        self.patches_after_rebase = patches_after_rebase or {}
        self.merge_calls: list[tuple[str, dict]] = []
        self.update_branch_calls: list[dict] = []
        self.comments: list[str] = []

    # ------------------------------------------------------------------ GET
    def get(self, path: str) -> object:
        if "/files" in path:
            files = self.files
            patches = self.patches
            if self.update_branch_calls:
                if self.files_after_rebase is not None:
                    files = self.files_after_rebase
                if self.patches_after_rebase:
                    patches = self.patches_after_rebase
            return [
                {
                    "filename": name,
                    "patch": patches.get(name, "@@\n+rule\n"),
                }
                for name in files
            ]
        if "/check-runs" in path:
            return {"check_runs": self.check_runs}
        if "/actions/variables/" in path:
            name = path.rsplit("/", 1)[-1]
            if name in self.variables:
                return {"name": name, "value": self.variables[name]}
            raise hem.GitHubError(404, "Not Found", path)
        if "/pulls/" in path:
            return {
                "number": 12,
                "state": self.state,
                "merged": self.merged,
                "labels": [{"name": name} for name in self.labels],
                "head": {"sha": self.head_sha, "ref": "harness/meta-edit/x"},
                "base": {"sha": "b" * 40, "ref": "main"},
                "mergeable_state": self.mergeable_state,
            }
        raise AssertionError(f"unexpected GET {path}")

    # ------------------------------------------------------------------ PUT
    def put(self, path: str, data: dict | None = None) -> object:
        payload = data or {}
        if path.endswith("/merge"):
            self.merge_calls.append((path, payload))
            if self.merge_responses:
                return self.merge_responses.pop(0)
            return {"merged": True, "sha": "deadbeef"}
        if path.endswith("/update-branch"):
            self.update_branch_calls.append(payload)
            if not self.update_branch_ok:
                # Право Pull requests не выдано — update-branch отвечает 403.
                raise hem.GitHubError(403, "Must have admin rights", path)
            self.mergeable_state = "clean"
            self.head_sha = NEW_HEAD_SHA
            return {"message": "Updating pull request branch."}
        raise AssertionError(f"unexpected PUT {path}")

    # ----------------------------------------------------------------- POST
    def post(self, path: str, data: dict | None = None) -> object:
        if "/comments" in path:
            self.comments.append(str((data or {}).get("body") or ""))
            return {"id": 1}
        raise AssertionError(f"unexpected POST {path}")


class GuardTest(unittest.TestCase):
    def test_allowed_file_passes(self) -> None:
        self.assertEqual(
            hem.check_files(["scripts/prompt.md"]), "scripts/prompt.md"
        )

    def test_work_prefixed_path_is_normalized(self) -> None:
        self.assertEqual(
            hem.check_files(["work/memory/playbook.md"]), "memory/playbook.md"
        )

    def test_multi_file_is_rejected(self) -> None:
        with self.assertRaises(hem.HarnessEditMergeError) as ctx:
            hem.check_files(["scripts/prompt.md", "memory/playbook.md"])
        self.assertIn("ровно один файл", str(ctx.exception))

    def test_non_allowlist_file_is_rejected(self) -> None:
        with self.assertRaises(hem.HarnessEditMergeError) as ctx:
            hem.check_files(["scripts/model_chain.json"])
        self.assertIn("model_chain.json", str(ctx.exception))

    def test_workflow_file_is_rejected(self) -> None:
        with self.assertRaises(hem.HarnessEditMergeError):
            hem.check_files([".github/workflows/agent.yml"])

    def test_empty_pr_is_rejected(self) -> None:
        with self.assertRaises(hem.HarnessEditMergeError):
            hem.check_files([])

    def test_traversal_path_is_rejected(self) -> None:
        with self.assertRaises(hem.HarnessEditMergeError):
            hem.check_files(["../../etc/passwd"])

    def test_label_guard(self) -> None:
        hem.check_label({"labels": [{"name": "harness:meta-edit"}]})
        with self.assertRaises(hem.HarnessEditMergeError):
            hem.check_label({"labels": [{"name": "bug"}]})


class ReviewVerdictTest(unittest.TestCase):
    def test_success_check_run_passes(self) -> None:
        gh = FakeGH()
        ok, reason, _run = hem.review_verdict(gh, REPO, HEAD_SHA)
        self.assertTrue(ok)
        self.assertIn("success", reason)

    def test_failure_check_run_blocks(self) -> None:
        gh = FakeGH(
            check_runs=[
                {
                    "id": 1,
                    "name": "meta-review",
                    "head_sha": HEAD_SHA,
                    "status": "completed",
                    "conclusion": "failure",
                }
            ]
        )
        ok, reason, _run = hem.review_verdict(gh, REPO, HEAD_SHA)
        self.assertFalse(ok)
        self.assertIn("неуспешен", reason)

    def test_missing_check_run_blocks(self) -> None:
        gh = FakeGH(check_runs=[])
        ok, reason, _run = hem.review_verdict(gh, REPO, HEAD_SHA)
        self.assertFalse(ok)
        self.assertIn("не найден", reason)

    def test_in_progress_check_run_blocks(self) -> None:
        gh = FakeGH(
            check_runs=[
                {
                    "id": 1,
                    "name": "meta-review",
                    "head_sha": HEAD_SHA,
                    "status": "in_progress",
                    "conclusion": None,
                }
            ]
        )
        ok, _reason, _run = hem.review_verdict(gh, REPO, HEAD_SHA)
        self.assertFalse(ok)

    def test_check_run_for_other_sha_blocks(self) -> None:
        gh = FakeGH(
            check_runs=[
                {
                    "id": 1,
                    "name": "meta-review",
                    "head_sha": "f" * 40,
                    "status": "completed",
                    "conclusion": "success",
                }
            ]
        )
        ok, reason, _run = hem.review_verdict(gh, REPO, HEAD_SHA)
        self.assertFalse(ok)
        self.assertIn("другому SHA", reason)


class PauseSwitchTest(unittest.TestCase):
    def test_variable_true_pauses(self) -> None:
        gh = FakeGH(variables={hem.PAUSE_VARIABLE: "true"})
        paused, _source = hem.pause_state(gh, REPO)
        self.assertTrue(paused)

    def test_variable_false_does_not_pause(self) -> None:
        gh = FakeGH(variables={hem.PAUSE_VARIABLE: "false"})
        paused, _source = hem.pause_state(gh, REPO)
        self.assertFalse(paused)

    def test_absent_variable_does_not_pause(self) -> None:
        gh = FakeGH()
        paused, _source = hem.pause_state(gh, REPO)
        self.assertFalse(paused)

    def test_explicit_value_pauses(self) -> None:
        gh = FakeGH()
        paused, _source = hem.pause_state(gh, REPO, explicit_value="true")
        self.assertTrue(paused)


class MergeFlowTest(unittest.TestCase):
    def _merge(self, gh: FakeGH, **kwargs) -> dict:
        return hem.merge_meta_edit_pr(gh, REPO, 12, **kwargs)

    def test_merges_when_all_gates_pass(self) -> None:
        gh = FakeGH()
        result = self._merge(gh)
        self.assertTrue(result["merged"])
        self.assertEqual(result["file"], "scripts/prompt.md")
        self.assertEqual(len(gh.merge_calls), 1)
        self.assertEqual(gh.merge_calls[0][1].get("sha"), HEAD_SHA)

    def test_rejects_without_label(self) -> None:
        gh = FakeGH(labels=["bug"])
        with self.assertRaises(hem.HarnessEditMergeError) as ctx:
            self._merge(gh)
        self.assertIn("harness:meta-edit", str(ctx.exception))
        self.assertEqual(gh.merge_calls, [])

    def test_rejects_multi_file(self) -> None:
        gh = FakeGH(files=["scripts/prompt.md", "memory/playbook.md"])
        with self.assertRaises(hem.HarnessEditMergeError) as ctx:
            self._merge(gh)
        self.assertIn("ровно один файл", str(ctx.exception))
        self.assertEqual(gh.merge_calls, [])

    def test_rejects_non_allowlist_file(self) -> None:
        gh = FakeGH(files=["scripts/model_chain.json"])
        with self.assertRaises(hem.HarnessEditMergeError) as ctx:
            self._merge(gh)
        self.assertIn("model_chain.json", str(ctx.exception))
        self.assertEqual(gh.merge_calls, [])

    def test_no_merge_when_review_not_success(self) -> None:
        gh = FakeGH(
            check_runs=[
                {
                    "id": 1,
                    "name": "meta-review",
                    "head_sha": HEAD_SHA,
                    "status": "completed",
                    "conclusion": "failure",
                }
            ]
        )
        with self.assertRaises(hem.HarnessEditMergeError):
            self._merge(gh)
        self.assertEqual(gh.merge_calls, [])

    def test_no_merge_when_review_missing(self) -> None:
        gh = FakeGH(check_runs=[])
        with self.assertRaises(hem.HarnessEditMergeError):
            self._merge(gh)
        self.assertEqual(gh.merge_calls, [])

    def test_pause_variable_blocks_merge(self) -> None:
        gh = FakeGH(variables={hem.PAUSE_VARIABLE: "true"})
        result = self._merge(gh)
        self.assertFalse(result["merged"])
        self.assertTrue(result["paused"])
        self.assertEqual(gh.merge_calls, [])
        # Владелец должен увидеть причину в PR.
        self.assertTrue(gh.comments)
        self.assertIn("HARNESS_META_EDIT_PAUSE", gh.comments[0])

    def test_rebase_retry_on_conflict(self) -> None:
        gh = FakeGH(
            merge_responses=[
                {"merged": False, "message": "Merge conflict"},
                {"merged": True, "sha": "deadbeef"},
            ]
        )
        with mock.patch.object(hem, "REBASE_POLL", 0.0), mock.patch.object(
            hem, "REBASE_TIMEOUT", 5.0
        ), mock.patch.object(hem, "REBASE_GRACE", 0.0):
            result = self._merge(gh)
        self.assertTrue(result["merged"])
        self.assertTrue(result["rebase_attempted"])
        self.assertEqual(len(gh.update_branch_calls), 1)
        self.assertEqual(len(gh.merge_calls), 2)
        # Второй merge — на новом head SHA после rebase.
        self.assertEqual(gh.merge_calls[1][1].get("sha"), NEW_HEAD_SHA)

    def test_rebase_not_possible_blocks_merge(self) -> None:
        gh = FakeGH(
            merge_responses=[{"merged": False, "message": "Merge conflict"}],
            update_branch_ok=False,
        )
        with mock.patch.object(hem, "REBASE_POLL", 0.0), mock.patch.object(
            hem, "REBASE_TIMEOUT", 0.1
        ), mock.patch.object(hem, "REBASE_GRACE", 0.0):
            result = self._merge(gh)
        self.assertFalse(result["merged"])
        self.assertTrue(result["rebase_attempted"])
        self.assertEqual(len(gh.merge_calls), 1)
        self.assertTrue(gh.comments)

    def test_changed_patch_after_rebase_blocks_merge(self) -> None:
        gh = FakeGH(
            merge_responses=[
                {"merged": False, "message": "Merge conflict"},
                {"merged": True, "sha": "deadbeef"},
            ],
            # После rebase GitHub отдаёт другой patch — вердикт ревьюера больше
            # не применим, merge запрещён.
            patches_after_rebase={"scripts/prompt.md": "@@\n+other rule\n"},
        )
        with mock.patch.object(hem, "REBASE_POLL", 0.0), mock.patch.object(
            hem, "REBASE_TIMEOUT", 5.0
        ), mock.patch.object(hem, "REBASE_GRACE", 0.0):
            result = self._merge(gh)
        self.assertFalse(result["merged"])
        self.assertIn("новое ревью", str(result.get("reason")))
        self.assertEqual(len(gh.merge_calls), 1)

    def test_closed_pr_is_rejected(self) -> None:
        gh = FakeGH(state="closed")
        with self.assertRaises(hem.HarnessEditMergeError):
            self._merge(gh)
        self.assertEqual(gh.merge_calls, [])


class MainTest(unittest.TestCase):
    def _run(self, gh: FakeGH, argv: list[str]) -> tuple[int, dict]:
        with tempfile.TemporaryDirectory() as tmp:
            out = str(Path(tmp) / "result.json")
            argv = argv + ["--out", out]
            with mock.patch.dict(os.environ, {"GH_TOKEN": "t"}), mock.patch.object(
                hem, "GitHub", lambda token=None: gh
            ), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc = hem.main(argv)
            data = json.loads(Path(out).read_text(encoding="utf-8"))
        return rc, data

    def test_main_merges(self) -> None:
        gh = FakeGH()
        rc, data = self._run(gh, ["--repo", REPO, "--pr", "12"])
        self.assertEqual(rc, 0)
        self.assertTrue(data["merged"])
        self.assertEqual(len(gh.merge_calls), 1)

    def test_main_reports_guard_failure(self) -> None:
        gh = FakeGH(labels=[])
        rc, data = self._run(gh, ["--repo", REPO, "--pr", "12"])
        self.assertEqual(rc, 1)
        self.assertFalse(data["merged"])
        self.assertIn("harness:meta-edit", data["reason"])
        self.assertEqual(gh.merge_calls, [])
        self.assertTrue(gh.comments)

    def test_main_pause_exits_without_merge(self) -> None:
        gh = FakeGH(variables={hem.PAUSE_VARIABLE: "true"})
        rc, data = self._run(gh, ["--repo", REPO, "--pr", "12"])
        self.assertEqual(rc, 0)
        self.assertFalse(data["merged"])
        self.assertTrue(data["paused"])
        self.assertEqual(gh.merge_calls, [])

    def test_main_requires_token(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True), redirect_stderr(io.StringIO()):
            rc = hem.main(["--repo", REPO, "--pr", "12"])
        self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
