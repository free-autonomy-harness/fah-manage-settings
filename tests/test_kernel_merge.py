"""Тесты доверенного merge kernel PR (manage-settings/scripts/kernel_merge.py).

Главный инвариант: kernel PR (ветка harness/issue-*, multi-file, в
harness-core) мержится ТОЛЬКО когда все гейты зелёные:

- check run `meta-review` на head SHA = success, создан App ревьюера
  (REVIEW_APP_ID), и это НЕ App мерджера;
- branch `harness/issue-*`, repo тот же, base = main, PR mergeable;
- commit statuses `harness/verify` + `external/verify` = success и
  нативный check `test` = success;
- kill switches HARNESS_META_EDIT_PAUSE / HARNESS_PAUSED не включены;
- PR не трогает immune-пути manage-settings/ и verify/.

Любой отказ → merge не выполняется, причина в stderr/JSON-логе, PR получает
комментарий. Все гейты fail-closed.
"""
from __future__ import annotations

import io
import json
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import kernel_merge as km  # noqa: E402
from gh import GitHubError  # noqa: E402

REPO = "free-autonomy-harness/harness-core"
HEAD_SHA = "a" * 40
NEW_HEAD_SHA = "c" * 40
REVIEW_APP_ID = 424242
MERGE_APP_ID = 130773
FOREIGN_APP_ID = 999
CREATE = "2026-12-10T00:00:00Z"


def check_run(**overrides: object) -> dict:
    base = {
        "id": 1,
        "name": "meta-review",
        "head_sha": HEAD_SHA,
        "status": "completed",
        "conclusion": "success",
        "app": {"id": REVIEW_APP_ID},
    }
    base.update(overrides)
    return base


def native_run(**overrides: object) -> dict:
    base = {
        "id": 100,
        "name": "test",
        "head_sha": HEAD_SHA,
        "status": "completed",
        "conclusion": "success",
        "app": {"id": FOREIGN_APP_ID},  # нативный CI может идти не от reviewer App
    }
    base.update(overrides)
    return base


def status_item(context: str, state: str, created: str = CREATE) -> dict:
    return {
        "context": context,
        "state": state,
        "created_at": created,
        "description": f"{context} {state}",
        "target_url": "https://example.invalid",
    }


GOOD_STATUSES = [
    status_item("harness/verify", "success"),
    status_item("external/verify", "success"),
]


class FakeGH:
    """Подмена GitHub-клиента: PR, файлы, статусы, check runs, merge."""

    def __init__(
        self,
        *,
        state: str = "open",
        merged: bool = False,
        files: list[str] | None = None,
        statuses: list[dict] | None = None,
        status_sequence: list[list[dict]] | None = None,
        native_runs: list[dict] | None = None,
        meta_runs: list[dict] | None = None,
        native_runs_after_rebase: list[dict] | None = None,
        meta_runs_after_rebase: list[dict] | None = None,
        statuses_after_rebase: list[dict] | None = None,
        files_after_rebase: list[dict] | None = None,
        variables: dict[str, str] | None = None,
        variables_after_rebase: dict[str, str] | None = None,
        merge_responses: list[dict] | None = None,
        mergeable_state: str = "clean",
        mergeable: bool | None = True,
        head_sha: str = HEAD_SHA,
        head_ref: str = "harness/issue-7-12345",
        update_branch_ok: bool = True,
        base_repo: str = REPO,
        head_repo: str = REPO,
        base_ref: str = "main",
        pr_changed_files: int | None = None,
    ) -> None:
        self.state = state
        self.merged = merged
        self.files = files if files is not None else [
            "publish/run.py",
            "tests/test_publish.py",
            "guard/check.py",
        ]
        self.statuses = GOOD_STATUSES if statuses is None else statuses
        self.status_sequence = list(status_sequence) if status_sequence else None
        self.native_runs = [native_run()] if native_runs is None else native_runs
        self.meta_runs = [check_run()] if meta_runs is None else meta_runs
        self.native_runs_after_rebase = native_runs_after_rebase
        self.meta_runs_after_rebase = meta_runs_after_rebase
        self.statuses_after_rebase = statuses_after_rebase
        self.files_after_rebase = files_after_rebase
        self.variables = variables if variables is not None else {}
        self.variables_after_rebase = variables_after_rebase
        self.merge_responses = merge_responses
        self.mergeable_state = mergeable_state
        self.mergeable = mergeable
        self.head_sha = head_sha
        self.head_ref = head_ref
        self.update_branch_ok = update_branch_ok
        self.base_repo = base_repo
        self.head_repo = head_repo
        self.base_ref = base_ref
        self.pr_changed_files = pr_changed_files
        self.merge_calls: list[tuple[str, dict]] = []
        self.update_branch_calls: list[dict] = []
        self.comments: list[str] = []
        self.status_queries: list[str] = []

    # helpers ------------------------------------------------------------
    def _rebased(self) -> bool:
        return bool(self.update_branch_calls)

    def _current_files(self) -> list[str]:
        if self._rebased() and self.files_after_rebase is not None:
            return [f["filename"] for f in self.files_after_rebase]
        return self.files

    def _current_file_entries(self) -> list[dict]:
        if self._rebased() and self.files_after_rebase is not None:
            return [dict(e) for e in self.files_after_rebase]
        return [
            {"filename": name, "status": "modified", "patch": f"@@\n+{name}\n"}
            for name in self.files
        ]

    def _page(self, path: str) -> int:
        return int(parse_qs(urlparse(path).query).get("page", ["1"])[0])

    def _current_statuses(self) -> list[dict]:
        if self.status_sequence:
            return self.status_sequence.pop(0) if len(self.status_sequence) > 1 else self.status_sequence[0]
        if self._rebased() and self.statuses_after_rebase is not None:
            return self.statuses_after_rebase
        return self.statuses

    def _current_native_runs(self) -> list[dict]:
        if self._rebased() and self.native_runs_after_rebase is not None:
            return self.native_runs_after_rebase
        return self.native_runs

    def _current_meta_runs(self) -> list[dict]:
        if self._rebased() and self.meta_runs_after_rebase is not None:
            return self.meta_runs_after_rebase
        return self.meta_runs

    # GET -----------------------------------------------------------------
    def get(self, path: str):
        if "/files" in path:
            if self.pr_changed_files is not None and self._page(path) > 1:
                return []
            return self._current_file_entries()
        if "/status" in path or path.rstrip("/").endswith("/status"):
            sha = path.split("/commits/")[1].split("/")[0]
            self.status_queries.append(sha)
            return {"state": "success", "statuses": self._current_statuses()}
        if "check-runs" in path:
            query = parse_qs(urlparse(path).query)
            name = (query.get("check_name") or [""])[0]
            runs = self._current_meta_runs() if name == "meta-review" else self._current_native_runs()
            return {"check_runs": [dict(r) for r in runs]}
        if "/actions/variables/" in path:
            name = path.rsplit("/", 1)[-1]
            if name in self.variables:
                return {"name": name, "value": self.variables[name]}
            raise GitHubError(404, "Not Found", path)
        if "/pulls/" in path:
            return {
                "number": 7,
                "state": self.state,
                "merged": self.merged,
                "merged_at": "2026-12-10T00:00:00Z" if self.merged else None,
                "mergeable": self.mergeable,
                "mergeable_state": self.mergeable_state,
                "changed_files": (
                    self.pr_changed_files
                    if self.pr_changed_files is not None
                    else len(self._current_files())
                ),
                "labels": [],
                "head": {
                    "sha": self.head_sha,
                    "ref": self.head_ref,
                    "repo": {"full_name": self.head_repo},
                },
                "base": {
                    "sha": "b" * 40,
                    "ref": self.base_ref,
                    "repo": {"full_name": self.base_repo},
                },
            }
        raise AssertionError(f"unexpected GET {path}")

    # PUT -----------------------------------------------------------------
    def put(self, path: str, data: dict | None = None):
        payload = data or {}
        if path.endswith("/merge"):
            self.merge_calls.append((path, payload))
            if self.merge_responses:
                return self.merge_responses.pop(0)
            return {"merged": True, "sha": "deadbeef"}
        if path.endswith("/update-branch"):
            self.update_branch_calls.append(payload)
            if not self.update_branch_ok:
                raise GitHubError(403, "Must have admin rights", path)
            if self.variables_after_rebase is not None:
                self.variables = dict(self.variables_after_rebase)
            self.mergeable_state = "clean"
            self.mergeable = True
            self.head_sha = NEW_HEAD_SHA
            return {"message": "Updating pull request branch."}
        raise AssertionError(f"unexpected PUT {path}")

    # POST ----------------------------------------------------------------
    def post(self, path: str, data: dict | None = None):
        if "/comments" in path:
            self.comments.append(str((data or {}).get("body") or ""))
            return {"id": 1}
        raise AssertionError(f"unexpected POST {path}")


def merge(gh: FakeGH, **kwargs):
    kwargs.setdefault("review_app_id", REVIEW_APP_ID)
    kwargs.setdefault("wait_seconds", 0.0)
    kwargs.setdefault("poll_interval", 0.01)
    return km.merge_kernel_pr(gh, REPO, 7, **kwargs)


class HappyPathTest(unittest.TestCase):
    def test_merges_when_all_gates_green(self) -> None:
        gh = FakeGH()
        result = merge(gh)
        self.assertTrue(result["merged"])
        self.assertEqual(len(gh.merge_calls), 1)
        self.assertEqual(gh.merge_calls[0][1].get("sha"), HEAD_SHA)
        self.assertTrue(gh.comments)  # комментарий об успешном merge

    def test_multi_file_pr_allowed(self) -> None:
        gh = FakeGH(files=[f"publish/mod_{i}.py" for i in range(12)])
        result = merge(gh)
        self.assertTrue(result["merged"])

    def test_branch_with_suffix_allowed(self) -> None:
        for ref in ("harness/issue-7", "harness/issue-7-continue", "harness/issue-7-12345"):
            with self.subTest(ref=ref):
                gh = FakeGH(head_ref=ref)
                self.assertTrue(merge(gh)["merged"])


class BranchGuardTest(unittest.TestCase):
    def test_non_task_branch_rejected(self) -> None:
        for ref in ("main", "fix-x", "harness/issue-x", "harness/issue-", "harness/other-1"):
            with self.subTest(ref=ref):
                gh = FakeGH(head_ref=ref)
                with self.assertRaises(km.KernelMergeError):
                    merge(gh)
                self.assertEqual(gh.merge_calls, [])

    def test_fork_head_repo_rejected(self) -> None:
        gh = FakeGH(head_repo="some-fork/harness-core")
        with self.assertRaises(km.KernelMergeError):
            merge(gh)

    def test_other_base_ref_rejected(self) -> None:
        gh = FakeGH(base_ref="dev")
        with self.assertRaises(km.KernelMergeError):
            merge(gh)

    def test_other_base_repo_rejected(self) -> None:
        gh = FakeGH(base_repo="evil/core")
        with self.assertRaises(km.KernelMergeError):
            merge(gh)

    def test_stale_head_sha_hint_rejected(self) -> None:
        gh = FakeGH()
        with self.assertRaises(km.KernelMergeError):
            merge(gh, head_sha_hint="f" * 40)
        self.assertEqual(gh.merge_calls, [])


class ImmunePathTest(unittest.TestCase):
    def test_verify_path_rejected(self) -> None:
        gh = FakeGH(files=["publish/run.py", "verify/scripts/meta_review.py"])
        with self.assertRaises(km.KernelMergeError):
            merge(gh)
        self.assertEqual(gh.merge_calls, [])

    def test_manage_settings_path_rejected(self) -> None:
        gh = FakeGH(files=["manage-settings/scripts/gh.py"])
        with self.assertRaises(km.KernelMergeError):
            merge(gh)
        self.assertEqual(gh.merge_calls, [])

    def test_immune_exact_name_rejected(self) -> None:
        gh = FakeGH(files=["verify"])
        with self.assertRaises(km.KernelMergeError):
            merge(gh)

    def test_lookalike_prefix_allowed(self) -> None:
        gh = FakeGH(files=["verify2/ok.py", "manage-settings2/ok.py"])
        self.assertTrue(merge(gh)["merged"])

    def test_nested_lookalike_allowed(self) -> None:
        # Вложенный каталог с похожим именем — не immune-путь (там нет
        # manage-settings/ и verify/ в корне репозитория).
        gh = FakeGH(files=["scripts/verify/helpers.py", "docs/manage-settings.md"])
        self.assertTrue(merge(gh)["merged"])

    def test_check_immune_paths_unit(self) -> None:
        km.check_immune_paths(["publish/run.py", "docs/x.md"])
        for bad in ("verify/x.py", "VERIFY/x.py", "verify", "manage-settings/x", "Manage-Settings/x"):
            with self.subTest(bad=bad):
                with self.assertRaises(km.KernelMergeError):
                    km.check_immune_paths([bad])


class GateTest(unittest.TestCase):
    def test_harness_verify_failure_blocks(self) -> None:
        gh = FakeGH(statuses=[status_item("harness/verify", "failure"),
                              status_item("external/verify", "success")])
        result = merge(gh)
        self.assertFalse(result["merged"])
        self.assertIn("harness/verify", result["reason"])
        self.assertEqual(gh.merge_calls, [])
        self.assertTrue(gh.comments)

    def test_external_verify_missing_blocks(self) -> None:
        gh = FakeGH(statuses=[status_item("harness/verify", "success")])
        result = merge(gh)
        self.assertFalse(result["merged"])
        self.assertIn("external/verify", result["reason"])
        self.assertEqual(gh.merge_calls, [])

    def test_external_verify_pending_times_out(self) -> None:
        gh = FakeGH(statuses=[status_item("harness/verify", "success"),
                              status_item("external/verify", "pending")])
        result = merge(gh)
        self.assertFalse(result["merged"])
        self.assertIn("external/verify", result["reason"])

    def test_native_check_missing_blocks(self) -> None:
        gh = FakeGH(native_runs=[])
        result = merge(gh)
        self.assertFalse(result["merged"])
        self.assertIn("test", result["reason"])

    def test_native_check_failure_blocks(self) -> None:
        gh = FakeGH(native_runs=[native_run(conclusion="failure")])
        result = merge(gh)
        self.assertFalse(result["merged"])
        self.assertIn("test", result["reason"])

    def test_native_check_in_progress_blocks(self) -> None:
        gh = FakeGH(native_runs=[native_run(status="in_progress", conclusion=None)])
        result = merge(gh)
        self.assertFalse(result["merged"])

    def test_meta_review_missing_blocks(self) -> None:
        gh = FakeGH(meta_runs=[])
        result = merge(gh)
        self.assertFalse(result["merged"])
        self.assertIn("meta-review", result["reason"])

    def test_meta_review_failure_blocks(self) -> None:
        gh = FakeGH(meta_runs=[check_run(conclusion="failure")])
        result = merge(gh)
        self.assertFalse(result["merged"])
        self.assertIn("meta-review", result["reason"])
        self.assertEqual(gh.merge_calls, [])

    def test_meta_review_from_foreign_app_blocks(self) -> None:
        gh = FakeGH(meta_runs=[check_run(app={"id": FOREIGN_APP_ID})])
        result = merge(gh)
        self.assertFalse(result["merged"])
        self.assertEqual(gh.merge_calls, [])

    def test_statuses_can_transition_pending_to_success(self) -> None:
        gh = FakeGH(
            status_sequence=[
                [status_item("harness/verify", "success"),
                 status_item("external/verify", "pending")],
                [status_item("harness/verify", "success"),
                 status_item("external/verify", "success")],
            ]
        )
        result = merge(gh, wait_seconds=30.0, poll_interval=0.01)
        self.assertTrue(result["merged"])

    def test_newer_failure_overrides_older_success(self) -> None:
        old = status_item("external/verify", "success", "2026-12-09T00:00:00Z")
        new = status_item("external/verify", "failure", "2026-12-10T00:00:00Z")
        gh = FakeGH(statuses=[old, new, status_item("harness/verify", "success")])
        result = merge(gh)
        self.assertFalse(result["merged"])
        self.assertIn("external/verify", result["reason"])


class PauseTest(unittest.TestCase):
    def test_meta_edit_pause_variable_blocks(self) -> None:
        gh = FakeGH(variables={"HARNESS_META_EDIT_PAUSE": "true"})
        result = merge(gh)
        self.assertFalse(result["merged"])
        self.assertTrue(result["paused"])
        self.assertEqual(gh.merge_calls, [])
        self.assertTrue(gh.comments)

    def test_hard_pause_variable_blocks(self) -> None:
        gh = FakeGH(variables={"HARNESS_PAUSED": "true"})
        result = merge(gh)
        self.assertFalse(result["merged"])
        self.assertTrue(result["paused"])
        self.assertEqual(gh.merge_calls, [])

    def test_explicit_pause_value_blocks(self) -> None:
        gh = FakeGH()
        result = merge(gh, pause_value="true")
        self.assertTrue(result["paused"])

    def test_invalid_pause_value_fails_closed(self) -> None:
        gh = FakeGH()
        result = merge(gh, pause_value="yes")
        self.assertTrue(result["paused"])

    def test_explicit_false_without_repo_access_raises(self) -> None:
        class BrokenVarsGH(FakeGH):
            def get(self, path):  # noqa: ANN001
                if "/actions/variables/" in path:
                    raise GitHubError(403, "Forbidden", path)
                return super().get(path)

        gh = BrokenVarsGH()
        with self.assertRaises(km.KernelMergeError):
            merge(gh, pause_value="false")


class RebaseTest(unittest.TestCase):
    def test_conflict_triggers_rebase_and_fresh_gates(self) -> None:
        gh = FakeGH(
            merge_responses=[
                {"merged": False, "message": "Merge conflict"},
                {"merged": True, "sha": "deadbeef"},
            ],
            meta_runs_after_rebase=[check_run(id=2, head_sha=NEW_HEAD_SHA)],
        )
        with mock.patch.object(km, "rebase_pr", wraps=km.rebase_pr):
            result = merge(gh, wait_seconds=5.0, poll_interval=0.01)
        self.assertTrue(result["merged"])
        self.assertTrue(result["rebase_attempted"])
        self.assertEqual(len(gh.update_branch_calls), 1)
        self.assertEqual(gh.merge_calls[1][1].get("sha"), NEW_HEAD_SHA)

    def test_rebase_without_fresh_review_blocks(self) -> None:
        gh = FakeGH(
            merge_responses=[
                {"merged": False, "message": "Merge conflict"},
                {"merged": True, "sha": "deadbeef"},
            ],
            meta_runs_after_rebase=[],  # свежего ревью на новом head нет
        )
        result = merge(gh, wait_seconds=0.0, poll_interval=0.01)
        self.assertFalse(result["merged"])
        self.assertTrue(gh.comments)

    def test_rebase_with_changed_content_blocks(self) -> None:
        changed = [
            {"filename": "publish/run.py", "status": "modified", "patch": "@@\n+tampered\n"},
            {"filename": "tests/test_publish.py", "status": "modified", "patch": "@@\n+tampered2\n"},
            {"filename": "guard/check.py", "status": "modified", "patch": "@@\n+tampered3\n"},
        ]
        gh = FakeGH(
            merge_responses=[
                {"merged": False, "message": "Merge conflict"},
                {"merged": True, "sha": "deadbeef"},
            ],
            files_after_rebase=changed,
            meta_runs_after_rebase=[check_run(id=2, head_sha=NEW_HEAD_SHA)],
        )
        result = merge(gh, wait_seconds=5.0, poll_interval=0.01)
        self.assertFalse(result["merged"])
        self.assertIn("содержимое", result["reason"])

    def test_rebase_failure_blocks(self) -> None:
        gh = FakeGH(
            merge_responses=[{"merged": False, "message": "Merge conflict"}],
            update_branch_ok=False,
        )
        result = merge(gh)
        self.assertFalse(result["merged"])
        self.assertIn("rebase", result["reason"])


class MiscTest(unittest.TestCase):
    def test_already_merged_short_circuits(self) -> None:
        gh = FakeGH(state="closed", merged=True)
        result = merge(gh)
        self.assertTrue(result["merged"])
        self.assertTrue(result.get("already_merged"))
        self.assertEqual(gh.merge_calls, [])

    def test_closed_pr_rejected(self) -> None:
        gh = FakeGH(state="closed")
        with self.assertRaises(km.KernelMergeError):
            merge(gh)

    def test_main_rejects_foreign_repo(self) -> None:
        with self.assertRaises(SystemExit):
            km.main(["--repo", "evil/repo", "--pr", "1"])

    def test_main_requires_review_app_id(self) -> None:
        with mock.patch.dict("os.environ", {"GH_TOKEN": "t"}, clear=False):
            self.assertEqual(km.main(["--pr", "1"]), 1)

    def test_main_rejects_same_app_ids(self) -> None:
        argv = [
            "--pr", "1",
            "--review-app-id", str(REVIEW_APP_ID),
            "--manage-app-id", str(REVIEW_APP_ID),
        ]
        with mock.patch.dict("os.environ", {"GH_TOKEN": "t"}, clear=False):
            self.assertEqual(km.main(argv), 1)


if __name__ == "__main__":
    unittest.main()
