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

После rebase при изменённом fingerprint'е diff мерджер сам dispatch'ит
`meta-review` в fah-verify и ждёт свежий вердикт (fail-closed при
403/404/reject/timeout); при неизменном fingerprint dispatch не делается.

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
import hashlib

import yaml

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import kernel_merge as km  # noqa: E402
from gh import GitHubError  # noqa: E402

REPO = "free-autonomy-harness/harness-core"
ROOT = Path(__file__).resolve().parents[1]
KERNEL_WORKFLOW = ROOT / ".github" / "workflows" / "kernel-merge.yml"
HEAD_SHA = "a" * 40
NEW_HEAD_SHA = "c" * 40
REVIEW_APP_ID = 424242
MERGE_APP_ID = 130773
FOREIGN_APP_ID = 999
NATIVE_APP_ID = 15368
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
        "app": {"id": NATIVE_APP_ID},
    }
    base.update(overrides)
    return base


def status_item(
    context: str,
    state: str,
    created: str = CREATE,
    *,
    creator_login: str = "github-actions[bot]",
    creator_id: int = 41898282,
) -> dict:
    return {
        "id": int(
            hashlib.sha256(
                f"{context}|{state}|{created}".encode("utf-8")
            ).hexdigest()[:8],
            16,
        ),
        "context": context,
        "state": state,
        "created_at": created,
        "description": f"{context} {state}",
        "target_url": "https://example.invalid",
        "creator": {
            "login": creator_login,
            "id": creator_id,
            "type": "Bot",
        },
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
        status_pages: list[list[dict]] | None = None,
        native_runs: list[dict] | None = None,
        meta_runs: list[dict] | None = None,
        native_runs_after_rebase: list[dict] | None = None,
        meta_runs_after_rebase: list[dict] | None = None,
        statuses_after_rebase: list[dict] | None = None,
        files_after_rebase: list[dict] | None = None,
        variables: dict[str, str] | None = None,
        variables_after_rebase: dict[str, str] | None = None,
        variables_after_pr_read: dict[str, str] | None = None,
        merge_responses: list[dict] | None = None,
        dispatch_error: GitHubError | None = None,
        mergeable_state: str = "clean",
        mergeable: bool | None = True,
        head_sha: str = HEAD_SHA,
        head_ref: str = "harness/issue-7-12345",
        update_branch_ok: bool = True,
        base_repo: str = REPO,
        head_repo: str = REPO,
        base_ref: str = "main",
        pr_changed_files: int | None = None,
        issue_number: int = 51,
        issue_state: str = "open",
        issue_labels: list[str] | None = None,
        labels_error: bool = False,
        pr_body: str = "Closes #51",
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
        self.status_pages = list(status_pages) if status_pages else None
        self.native_runs = [native_run()] if native_runs is None else native_runs
        self.meta_runs = [check_run()] if meta_runs is None else meta_runs
        self.native_runs_after_rebase = native_runs_after_rebase
        self.meta_runs_after_rebase = meta_runs_after_rebase
        self.statuses_after_rebase = statuses_after_rebase
        self.files_after_rebase = files_after_rebase
        self.variables = variables if variables is not None else {}
        self.variables_after_rebase = variables_after_rebase
        self.variables_after_pr_read = variables_after_pr_read
        self.merge_responses = merge_responses
        self.dispatch_error = dispatch_error
        self.dispatches: list[dict] = []
        self.mergeable_state = mergeable_state
        self.mergeable = mergeable
        self.head_sha = head_sha
        self.head_ref = head_ref
        self.update_branch_ok = update_branch_ok
        self.base_repo = base_repo
        self.head_repo = head_repo
        self.base_ref = base_ref
        self.pr_changed_files = pr_changed_files
        self.issue_number = issue_number
        self.issue_state = issue_state
        self.issue_labels = list(
            issue_labels
            if issue_labels is not None
            else [
                "harness:needs-approval",
                "harness:active",
                "harness:task",
                "harness:continue",
                "harness:dry-run",
                "harness:failed",
            ]
        )
        self.labels_error = labels_error
        self.pr_body = pr_body
        self.pr_reads = 0
        self.merge_calls: list[tuple[str, dict]] = []
        self.update_branch_calls: list[dict] = []
        self.comments: list[str] = []
        self.status_queries: list[str] = []
        self.issue_comments: list[str] = []
        self.added_labels: list[list[str]] = []
        self.removed_labels: list[str] = []
        self.issue_patches: list[dict] = []
        self.closed_issues: list[int] = []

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
        if "/statuses" in path:
            sha = path.split("/commits/")[1].split("/")[0]
            self.status_queries.append(sha)
            page = self._page(path)
            if self.status_pages is not None:
                if page - 1 < len(self.status_pages):
                    return [dict(item) for item in self.status_pages[page - 1]]
                return []
            return [dict(item) for item in self._current_statuses()] if page == 1 else []
        if path.rstrip("/").endswith("/status"):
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
        if "/issues/" in path:
            return {
                "number": self.issue_number,
                "state": self.issue_state,
                "labels": [{"name": name} for name in self.issue_labels],
            }
        if "/pulls/" in path:
            self.pr_reads += 1
            if self.variables_after_pr_read is not None and self.pr_reads > 1:
                self.variables = dict(self.variables_after_pr_read)
            return {
                "number": 7,
                "state": self.state,
                "merged": self.merged,
                "merged_at": "2026-12-10T00:00:00Z" if self.merged else None,
                "mergeable": self.mergeable,
                "mergeable_state": self.mergeable_state,
                "title": "kernel: test PR",
                "body": self.pr_body,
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
        if path.endswith("/dispatches"):
            if self.dispatch_error is not None:
                raise self.dispatch_error
            self.dispatches.append({"path": path, "data": data or {}})
            return None  # GitHub отвечает 204 No Content
        if "/comments" in path:
            body = str((data or {}).get("body") or "")
            if f"/issues/{self.issue_number}/comments" in path:
                self.issue_comments.append(body)
            else:
                self.comments.append(body)
            return {"id": 1}
        if path.endswith("/labels"):
            labels = [str(name) for name in (data or {}).get("labels") or []]
            if self.labels_error:
                raise GitHubError(500, "label service failed", path)
            self.added_labels.append(labels)
            self.issue_labels.extend(
                label for label in labels if label not in self.issue_labels
            )
            return [{"name": name} for name in labels]
        raise AssertionError(f"unexpected POST {path}")

    # DELETE / PATCH ------------------------------------------------------
    def delete(self, path: str):
        self.removed_labels.append(path.rsplit("/", 1)[-1])
        name = path.rsplit("/", 1)[-1]
        if name.startswith("harness%3A"):
            self.issue_labels = [
                label for label in self.issue_labels
                if label != name.replace("%3A", ":")
            ]
        return []

    def patch(self, path: str, data: dict | None = None):
        payload = data or {}
        self.issue_patches.append(payload)
        if "labels" in payload:
            self.issue_labels = [str(name) for name in payload.get("labels") or []]
        if payload.get("state") == "closed":
            self.closed_issues.append(self.issue_number)
            self.issue_state = "closed"
        return {"number": self.issue_number, "state": self.issue_state}


def merge(gh: FakeGH, **kwargs):
    kwargs.setdefault("review_app_id", REVIEW_APP_ID)
    kwargs.setdefault("wait_seconds", 0.0)
    kwargs.setdefault("poll_interval", 0.01)
    kwargs.setdefault("review_wait_seconds", 5.0)
    kwargs.setdefault("review_poll_seconds", 0.01)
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

    def test_target_register_merges_without_publish_statuses(self) -> None:
        gh = FakeGH(
            head_ref="harness/target-register/fah-docs",
            files=["targets/fah-docs.yml"],
            statuses=[],
        )
        result = merge(gh)
        self.assertTrue(result["merged"])
        self.assertEqual(result["mode"], "target-register-merge")
        self.assertEqual(result["target_alias"], "fah-docs")
        self.assertEqual(
            result["gates"]["status:harness/verify"],
            "not-required:strict-target-register",
        )

    def test_target_register_rejects_any_other_file(self) -> None:
        for files in (
            ["targets/other.yml"],
            ["targets/fah-docs.yml", "scripts/dispatch.py"],
            ["scripts/dispatch.py"],
        ):
            with self.subTest(files=files):
                gh = FakeGH(
                    head_ref="harness/target-register/fah-docs",
                    files=files,
                    statuses=[],
                )
                with self.assertRaises(km.KernelMergeError):
                    merge(gh)
                self.assertEqual(gh.merge_calls, [])


class BranchGuardTest(unittest.TestCase):
    def test_non_task_branch_rejected(self) -> None:
        for ref in ("main", "fix-x", "harness/issue-x", "harness/issue-", "harness/other-1"):
            with self.subTest(ref=ref):
                gh = FakeGH(head_ref=ref)
                with self.assertRaises(km.KernelMergeError):
                    merge(gh)
                self.assertEqual(gh.merge_calls, [])

    def test_branch_ref_must_be_valid_git_ref(self) -> None:
        for ref in ("harness/issue-7-..", "harness/issue-7-@{1}", "harness/issue-7-.lock"):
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
    def test_target_register_still_requires_review_and_native_test(self) -> None:
        for kwargs in (
            {"meta_runs": []},
            {"native_runs": []},
            {"native_runs": [native_run(conclusion="failure")]},
        ):
            with self.subTest(kwargs=kwargs):
                gh = FakeGH(
                    head_ref="harness/target-register/fah-docs",
                    files=["targets/fah-docs.yml"],
                    statuses=[],
                    **kwargs,
                )
                result = merge(gh)
                self.assertFalse(result["merged"])
                self.assertEqual(gh.merge_calls, [])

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
        result = merge(
            gh, wait_seconds=0.0, poll_interval=0.01, review_wait_seconds=0.0
        )
        self.assertFalse(result["merged"])
        self.assertTrue(gh.comments)
        # После rebase head всегда новый → dispatch обязателен даже без run.
        self.assertEqual(len(gh.dispatches), 1)

    def test_rebase_with_changed_content_dispatches_review_and_merges(self) -> None:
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
        self.assertTrue(result["merged"])
        self.assertEqual(len(gh.dispatches), 1)
        dispatch = gh.dispatches[0]
        self.assertTrue(dispatch["path"].endswith("/dispatches"))
        self.assertEqual(
            dispatch["data"],
            {
                "event_type": "meta-review",
                "client_payload": {
                    "repo": REPO,
                    "pr": 7,
                    "head_sha": NEW_HEAD_SHA,
                },
            },
        )
        self.assertEqual(gh.merge_calls[1][1].get("sha"), NEW_HEAD_SHA)
        self.assertTrue(result["meta_review_dispatched"])

    def test_rebase_with_changed_content_review_rejected_blocks(self) -> None:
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
            meta_runs_after_rebase=[
                check_run(id=2, head_sha=NEW_HEAD_SHA, conclusion="failure")
            ],
        )
        result = merge(gh)
        self.assertFalse(result["merged"])
        self.assertEqual(len(gh.dispatches), 1)
        self.assertEqual(len(gh.merge_calls), 1)  # повторного merge не было
        self.assertTrue(gh.comments)
        self.assertIn("meta-review", result["reason"])

    def test_rebase_with_changed_content_review_timeout_blocks(self) -> None:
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
            meta_runs_after_rebase=[
                check_run(id=2, head_sha=NEW_HEAD_SHA,
                          status="in_progress", conclusion=None)
            ],
        )
        result = merge(gh, review_wait_seconds=0.0, review_poll_seconds=0.01)
        self.assertFalse(result["merged"])
        self.assertEqual(len(gh.dispatches), 1)
        self.assertEqual(len(gh.merge_calls), 1)
        self.assertIn("таймаут", result["reason"])
        self.assertTrue(gh.comments)

    def test_rebase_with_changed_content_foreign_review_app_blocks(self) -> None:
        changed = [
            {"filename": "publish/run.py", "status": "modified", "patch": "@@\n+tampered\n"},
        ]
        gh = FakeGH(
            merge_responses=[
                {"merged": False, "message": "Merge conflict"},
                {"merged": True, "sha": "deadbeef"},
            ],
            files_after_rebase=changed,
            meta_runs_after_rebase=[
                check_run(id=2, head_sha=NEW_HEAD_SHA, app={"id": FOREIGN_APP_ID})
            ],
        )
        result = merge(gh, review_wait_seconds=0.0, review_poll_seconds=0.01)
        self.assertFalse(result["merged"])
        self.assertEqual(len(gh.merge_calls), 1)

    def test_rebase_with_changed_content_dispatch_403_fail_closed(self) -> None:
        changed = [
            {"filename": "publish/run.py", "status": "modified", "patch": "@@\n+tampered\n"},
        ]
        for status in (403, 404):
            with self.subTest(status=status):
                gh = FakeGH(
                    merge_responses=[
                        {"merged": False, "message": "Merge conflict"},
                        {"merged": True, "sha": "deadbeef"},
                    ],
                    files_after_rebase=changed,
                    dispatch_error=GitHubError(status, "forbidden", "https://api.github.com/x"),
                )
                result = merge(gh)
                self.assertFalse(result["merged"])
                self.assertFalse(result["meta_review_dispatched"])
                self.assertEqual(len(gh.merge_calls), 1)  # повторного merge не было
                self.assertIn("dispatch", result["reason"].lower())
                self.assertTrue(gh.comments)

    def test_rebase_changed_content_uses_custom_verify_repo(self) -> None:
        changed = [
            {"filename": "publish/run.py", "status": "modified", "patch": "@@\n+tampered\n"},
        ]
        gh = FakeGH(
            merge_responses=[
                {"merged": False, "message": "Merge conflict"},
                {"merged": True, "sha": "deadbeef"},
            ],
            files_after_rebase=changed,
            meta_runs_after_rebase=[check_run(id=2, head_sha=NEW_HEAD_SHA)],
        )
        result = merge(gh, verify_repo="example-org/verify-mirror")
        self.assertTrue(result["merged"])
        self.assertEqual(
            gh.dispatches[0]["path"], "/repos/example-org/verify-mirror/dispatches"
        )

    def test_rebase_changed_content_dispatch_network_error_fail_closed(self) -> None:
        changed = [
            {"filename": "publish/run.py", "status": "modified", "patch": "@@\n+tampered\n"},
        ]
        gh = FakeGH(
            merge_responses=[
                {"merged": False, "message": "Merge conflict"},
                {"merged": True, "sha": "deadbeef"},
            ],
            files_after_rebase=changed,
            dispatch_error=RuntimeError("network error"),
        )
        result = merge(gh)
        self.assertFalse(result["merged"])
        self.assertFalse(result["meta_review_dispatched"])
        self.assertEqual(len(gh.merge_calls), 1)
        self.assertTrue(gh.comments)

    def test_rebase_changed_content_invalid_verify_repo_fails_closed(self) -> None:
        changed = [
            {"filename": "publish/run.py", "status": "modified", "patch": "@@\n+tampered\n"},
        ]
        gh = FakeGH(
            merge_responses=[
                {"merged": False, "message": "Merge conflict"},
                {"merged": True, "sha": "deadbeef"},
            ],
            files_after_rebase=changed,
        )
        result = merge(gh, verify_repo="not-a-repo")
        self.assertFalse(result["merged"])
        self.assertFalse(result["meta_review_dispatched"])
        self.assertEqual(gh.dispatches, [])
        self.assertTrue(gh.comments)

    def test_rebase_unchanged_fingerprint_still_dispatches_review(self) -> None:
        gh = FakeGH(
            merge_responses=[
                {"merged": False, "message": "Merge conflict"},
                {"merged": True, "sha": "deadbeef"},
            ],
            # files_after_rebase=None → fingerprint не изменился
            meta_runs_after_rebase=[check_run(id=2, head_sha=NEW_HEAD_SHA)],
        )
        result = merge(gh, wait_seconds=5.0, poll_interval=0.01)
        self.assertTrue(result["merged"])
        # Вердикт привязан к head SHA, а он после rebase новый: dispatch
        # выполняется всегда, fingerprint лишь диагностируется.
        self.assertEqual(len(gh.dispatches), 1)
        self.assertFalse(result["fingerprint_changed"])
        self.assertEqual(gh.dispatches[0]["data"]["client_payload"]["head_sha"], NEW_HEAD_SHA)

    def test_rebase_failure_blocks(self) -> None:
        gh = FakeGH(
            merge_responses=[{"merged": False, "message": "Merge conflict"}],
            update_branch_ok=False,
        )
        result = merge(gh)
        self.assertFalse(result["merged"])
        self.assertIn("rebase", result["reason"])


class IssueFinalizationTest(unittest.TestCase):
    def test_success_marks_issue_done_removes_stale_labels_and_closes(self) -> None:
        gh = FakeGH()
        result = merge(gh, issue_number=51)
        self.assertTrue(result["merged"])
        self.assertEqual(result["issue"], 51)
        self.assertEqual(result["issue_finalization"]["issue_repo"], REPO)
        self.assertEqual(gh.added_labels, [["harness:done"]])
        self.assertEqual(gh.issue_labels, ["harness:done"])
        self.assertEqual(
            gh.removed_labels,
            [
                "harness%3Aneeds-approval",
                "harness%3Aactive",
                "harness%3Atask",
                "harness%3Acontinue",
                "harness%3Adry-run",
                "harness%3Afailed",
            ],
        )
        self.assertEqual(gh.closed_issues, [51])
        self.assertTrue(gh.issue_comments)
        self.assertIn(
            "https://github.com/free-autonomy-harness/harness-core/pull/7",
            gh.issue_comments[0],
        )

    def test_merge_without_issue_keeps_old_behavior(self) -> None:
        gh = FakeGH()
        result = merge(gh)
        self.assertTrue(result["merged"])
        self.assertNotIn("issue", result)
        self.assertEqual(gh.added_labels, [])
        self.assertEqual(gh.removed_labels, [])
        self.assertEqual(gh.closed_issues, [])
        self.assertEqual(gh.issue_comments, [])

    def test_labels_error_does_not_cancel_merge(self) -> None:
        gh = FakeGH(labels_error=True)
        with redirect_stderr(io.StringIO()) as stderr:
            result = merge(gh, issue_number=51)
        self.assertTrue(result["merged"])
        self.assertTrue(result["warnings"])
        self.assertIn("cannot add label", stderr.getvalue())
        self.assertEqual(gh.closed_issues, [51])

    def test_failed_merge_does_not_finalize_issue(self) -> None:
        gh = FakeGH(
            merge_responses=[
                {"merged": False, "message": "Required status check failed"},
            ]
        )
        result = merge(gh, issue_number=51)
        self.assertFalse(result["merged"])
        self.assertEqual(gh.added_labels, [])
        self.assertEqual(gh.removed_labels, [])
        self.assertEqual(gh.closed_issues, [])
        self.assertEqual(gh.issue_comments, [])

    def test_unexpected_finalization_error_does_not_cancel_merge(self) -> None:
        gh = FakeGH()
        with mock.patch.object(
            km, "finalize_issue", side_effect=RuntimeError("unexpected failure")
        ), redirect_stderr(io.StringIO()) as stderr:
            result = merge(gh, issue_number=51)
        self.assertTrue(result["merged"])
        self.assertTrue(result["warnings"])
        self.assertIn("cannot finalize issue", stderr.getvalue())

    def test_remove_label_uses_patch_fallback_on_500(self) -> None:
        class Delete500GH(FakeGH):
            def delete(self, path: str):
                raise GitHubError(500, "label service failed", path)

        gh = Delete500GH()
        with redirect_stderr(io.StringIO()):
            result = merge(gh, issue_number=51)
        self.assertTrue(result["merged"])
        self.assertFalse(result["warnings"])
        self.assertTrue(gh.issue_patches)
        self.assertNotIn(
            "harness:needs-approval",
            gh.issue_patches[0].get("labels", []),
        )
        self.assertIn("harness:done", gh.issue_patches[0].get("labels", []))
        self.assertEqual(gh.closed_issues, [51])

    def test_already_closed_issue_is_not_closed_again(self) -> None:
        gh = FakeGH(issue_state="closed")
        result = merge(gh, issue_number=51)
        self.assertTrue(result["merged"])
        self.assertEqual(gh.closed_issues, [])


class StatusPaginationTest(unittest.TestCase):
    def test_all_status_pages_are_read_before_verdict(self) -> None:
        # Первая страница ровно 100 элементов → merger обязан прочитать
        # вторую, где лежит более новый failure для external/verify.
        page1 = [
            status_item(f"unrelated/{index}", "success") for index in range(98)
        ] + [
            status_item("harness/verify", "success"),
            status_item("external/verify", "success"),
        ]
        page2 = [
            status_item(
                "external/verify", "failure", "2026-12-11T00:00:00Z"
            )
        ]
        gh = FakeGH(status_pages=[page1, page2])
        result = merge(gh)
        self.assertFalse(result["merged"])
        self.assertIn("external/verify", result["reason"])
        self.assertEqual(gh.merge_calls, [])

    def test_single_short_page_is_enough(self) -> None:
        gh = FakeGH()
        self.assertTrue(merge(gh)["merged"])


class NativeProvenanceTest(unittest.TestCase):
    def test_foreign_native_app_is_not_allowlisted(self) -> None:
        gh = FakeGH(native_runs=[native_run(app={"id": FOREIGN_APP_ID})])
        result = merge(gh)
        self.assertFalse(result["merged"])
        self.assertIn("allowlist", result["reason"])
        self.assertEqual(gh.merge_calls, [])

    def test_missing_native_app_identity_blocks(self) -> None:
        gh = FakeGH(native_runs=[native_run(app=None)])
        result = merge(gh)
        self.assertFalse(result["merged"])
        self.assertEqual(gh.merge_calls, [])

    def test_configured_native_app_id_is_used(self) -> None:
        gh = FakeGH(native_runs=[native_run(app={"id": 777})])
        self.assertTrue(merge(gh, native_app_id=777)["merged"])


class StatusCreatorTest(unittest.TestCase):
    def test_unknown_status_creator_blocks(self) -> None:
        gh = FakeGH(
            statuses=[
                status_item(
                    "harness/verify",
                    "success",
                    creator_login="random-user",
                    creator_id=1,
                ),
                status_item("external/verify", "success"),
            ]
        )
        result = merge(gh)
        self.assertFalse(result["merged"])
        self.assertIn("creator", result["reason"])
        self.assertEqual(gh.merge_calls, [])

    def test_missing_status_creator_blocks(self) -> None:
        item = status_item("harness/verify", "success")
        item.pop("creator")
        gh = FakeGH(statuses=[item, status_item("external/verify", "success")])
        result = merge(gh)
        self.assertFalse(result["merged"])
        self.assertIn("creator", result["reason"])

    def test_explicit_creator_allowlist_is_honored(self) -> None:
        gh = FakeGH(
            statuses=[
                status_item(
                    "harness/verify",
                    "success",
                    creator_login="trusted-ci[bot]",
                    creator_id=555,
                ),
                status_item(
                    "external/verify",
                    "success",
                    creator_login="trusted-ci[bot]",
                    creator_id=555,
                ),
            ]
        )
        result = merge(gh, status_creator_allowlist=("trusted-ci[bot]",))
        self.assertTrue(result["merged"])


class PauseAfterMergeableTest(unittest.TestCase):
    def test_kill_switch_is_reread_after_mergeable_wait(self):
        gh = FakeGH(variables_after_pr_read={"HARNESS_PAUSED": "true"})
        result = merge(gh)
        self.assertFalse(result["merged"])
        self.assertTrue(result["paused"])
        self.assertEqual(gh.merge_calls, [])


class IssueValidationTest(unittest.TestCase):
    def _assert_no_mutations(self, gh: FakeGH, result: dict) -> None:
        self.assertTrue(result["merged"])
        finalization = result["issue_finalization"]
        self.assertFalse(finalization["validated"])
        self.assertTrue(finalization["warnings"])
        self.assertEqual(gh.added_labels, [])
        self.assertEqual(gh.removed_labels, [])
        self.assertEqual(gh.issue_comments, [])
        self.assertEqual(gh.closed_issues, [])

    def test_closed_issue_is_not_mutated(self) -> None:
        gh = FakeGH(issue_state="closed")
        with redirect_stderr(io.StringIO()):
            result = merge(gh, issue_number=51)
        self._assert_no_mutations(gh, result)

    def test_issue_without_task_label_is_not_mutated(self) -> None:
        gh = FakeGH(issue_labels=["harness:active"])
        with redirect_stderr(io.StringIO()):
            result = merge(gh, issue_number=51)
        self._assert_no_mutations(gh, result)

    def test_pr_not_linked_to_issue_is_not_mutated(self) -> None:
        gh = FakeGH(pr_body="No closing reference here")
        with redirect_stderr(io.StringIO()):
            result = merge(gh, issue_number=51)
        self._assert_no_mutations(gh, result)

    def test_closing_url_reference_counts_as_link(self) -> None:
        gh = FakeGH(
            pr_body=(
                "Closes https://github.com/free-autonomy-harness/harness-core"
                "/issues/51"
            )
        )
        result = merge(gh, issue_number=51)
        self.assertTrue(result["merged"])
        self.assertTrue(result["issue_finalization"]["validated"])
        self.assertEqual(gh.closed_issues, [51])


class KernelMergeWorkflowTest(unittest.TestCase):
    def test_dispatch_issue_is_passed_to_merger(self) -> None:
        doc = yaml.safe_load(KERNEL_WORKFLOW.read_text(encoding="utf-8")) or {}
        text = KERNEL_WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("github.event.client_payload.issue", text)
        self.assertIn("--issue", text)
        merge_step = next(
            step
            for step in doc["jobs"]["merge"]["steps"]
            if step.get("name") == "Merge kernel PR"
        )
        self.assertEqual(
            merge_step["env"]["MERGE_ISSUE"],
            "${{ steps.pr.outputs.issue }}",
        )
        self.assertIn('args+=(--issue "$MERGE_ISSUE")', merge_step["run"])

    def test_workflow_grants_verify_dispatch_scope_and_review_wait(self) -> None:
        text = KERNEL_WORKFLOW.read_text(encoding="utf-8")
        # Admin App-токен должен видеть fah-verify, иначе dispatch meta-review
        # после rebase получит 403/404 и merge будет fail-closed отклонён.
        self.assertIn("repositories: harness-core,fah-verify", text)
        self.assertIn("--review-wait-seconds", text)
        self.assertIn("--verify-repo", text)

    def test_job_timeout_covers_worst_path(self) -> None:
        doc = yaml.safe_load(KERNEL_WORKFLOW.read_text(encoding="utf-8")) or {}
        timeout_seconds = int(doc["jobs"]["merge"]["timeout-minutes"]) * 60
        # Худший путь: gates + review после rebase + повторные gates.
        worst = 2 * km.DEFAULT_GATES_WAIT_SECONDS + km.DEFAULT_REVIEW_WAIT_SECONDS
        self.assertGreater(timeout_seconds, worst)

    def test_default_verify_repo_is_fah_verify(self) -> None:
        self.assertEqual(km.DEFAULT_VERIFY_REPO, "free-autonomy-harness/fah-verify")
        self.assertEqual(km.DEFAULT_REVIEW_WAIT_SECONDS, 1200.0)


class MiscTest(unittest.TestCase):
    def test_verify_repo_rejects_traversal_segments(self) -> None:
        for repo in (
            "owner/..",
            "owner/.",
            "owner/repo/../x",
            "owner/.hidden",
            "owner/repo..name",
        ):
            with self.subTest(repo=repo):
                with self.assertRaises(km.KernelMergeError):
                    km.dispatch_meta_review(FakeGH(), repo, REPO, 7, HEAD_SHA)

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

    def test_main_accepts_optional_issue(self) -> None:
        argv = [
            "--pr", "7",
            "--issue", "51",
            "--review-app-id", str(REVIEW_APP_ID),
        ]
        gh = FakeGH()
        with mock.patch.dict("os.environ", {"GH_TOKEN": "t"}, clear=False), \
             mock.patch.object(km, "GitHub", return_value=gh), \
             redirect_stdout(io.StringIO()):
            self.assertEqual(km.main(argv), 0)
        self.assertEqual(gh.closed_issues, [51])


if __name__ == "__main__":
    unittest.main()
