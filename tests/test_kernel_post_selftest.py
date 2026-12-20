"""Post-merge selftest для kernel-merge: политика revert/fail-closed.

Инварианты:

- selftest success → merge остаётся, ничего не откатывается и не паузится;
- selftest failure → ``HARNESS_PAUSED=true`` + revert merge-коммита;
- revert невозможен → fail-closed (pause + явная ошибка, без тихого ok);
- timeout → fail-closed БЕЗ revert (сбой не доказан);
- dispatch/поиск запуска недоступен → fail-closed;
- выключенный selftest (``--no-post-merge-selftest``) не меняет прежнее
  поведение kernel-merge.
"""
from __future__ import annotations

import io
import os
import re
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import kernel_merge as km  # noqa: E402
from gh import GitHubError  # noqa: E402

REPO = "free-autonomy-harness/fah-core"
MERGE_SHA = "e" * 40
REVERT_SHA = "b" * 40
REVERT_MERGE_SHA = "c" * 40
REVIEW_APP_ID = 424242
SECRET_TOKEN = "ghs_super_secret_token"


class PostFakeGH:
    """Мини-клиент GitHub для post-merge путей."""

    def __init__(self) -> None:
        self.workflow_runs: list[dict] = []
        self.runs: dict[int, dict] = {}
        self.dispatches: list[dict] = []
        self.dispatch_errors: list[Exception | None] = []
        self.posts: list[tuple[str, dict]] = []
        self.comments: list[tuple[str, str]] = []
        self.variable_patches: list[tuple[str, dict]] = []
        self.variable_posts: list[dict] = []
        self.pr_posts: list[dict] = []
        self.pr_patches: list[tuple[str, dict]] = []
        self.deleted_branches: list[tuple[str, str]] = []
        self.merge_calls: list[tuple[str, dict]] = []
        self.patch_error: Exception | None = None
        self.merge_response: dict = {"merged": True, "sha": REVERT_MERGE_SHA}
        self._next_run_id = 100

    def add_run(
        self,
        *,
        run_id: int | None = None,
        head_branch: str = "main",
        status: str = "completed",
        conclusion: str | None = "success",
    ) -> dict:
        run_id = run_id or self._next_run_id
        self._next_run_id = max(self._next_run_id, run_id) + 1
        summary = {
            "id": run_id,
            "head_branch": head_branch,
            "html_url": f"https://example.invalid/runs/{run_id}",
        }
        self.workflow_runs.insert(0, summary)
        self.runs[run_id] = {
            **summary,
            "status": status,
            "conclusion": conclusion,
        }
        return self.runs[run_id]

    def get(self, path: str):
        if "/actions/workflows/" in path and "/runs" in path:
            return {"workflow_runs": [dict(run) for run in self.workflow_runs]}
        match = re.search(r"/actions/runs/(\d+)$", path)
        if match:
            return dict(self.runs[int(match.group(1))])
        raise AssertionError(f"unexpected GET {path}")

    def post(self, path: str, data: dict | None = None):
        payload = data or {}
        self.posts.append((path, payload))
        if path.endswith("/dispatches"):
            if self.dispatch_errors:
                error = self.dispatch_errors.pop(0)
                if error is not None:
                    raise error
            self.dispatches.append(payload)
            return None
        if path.endswith("/pulls"):
            self.pr_posts.append(payload)
            return {"number": 42}
        if "/issues/" in path and path.endswith("/comments"):
            self.comments.append((path, str(payload.get("body") or "")))
            return {"id": 1}
        if path.endswith("/actions/variables"):
            self.variable_posts.append(payload)
            return {"name": payload.get("name")}
        raise AssertionError(f"unexpected POST {path}")

    def patch(self, path: str, data: dict | None = None):
        if re.search(r"/pulls/\d+$", path):
            self.pr_patches.append((path, data or {}))
            return {"state": (data or {}).get("state")}
        if "/actions/variables/" in path:
            if self.patch_error is not None:
                raise self.patch_error
            self.variable_patches.append((path, data or {}))
            return data
        raise AssertionError(f"unexpected PATCH {path}")

    def delete_branch(self, repo: str, branch: str) -> None:
        self.deleted_branches.append((repo, branch))

    def put(self, path: str, data: dict | None = None):
        if path.endswith("/merge"):
            self.merge_calls.append((path, data or {}))
            return dict(self.merge_response)
        raise AssertionError(f"unexpected PUT {path}")


class FakeGit:
    """git-runner: успех по умолчанию; сбои включаются флагами."""

    def __init__(
        self,
        *,
        first_revert_rc: int = 0,
        revert_rc: int = 0,
        push_rc: int = 0,
        direct_push_rc: int = 0,
        clone_rc: int = 0,
        head_sha: str = REVERT_SHA,
    ) -> None:
        self.first_revert_rc = first_revert_rc
        self.revert_rc = revert_rc
        self.push_rc = push_rc
        self.direct_push_rc = direct_push_rc
        self.clone_rc = clone_rc
        self.head_sha = head_sha
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, cmd, *, cwd, env):
        command = list(cmd)
        self.calls.append((command, dict(env)))
        if command[:2] == ["git", "clone"]:
            rc = self.clone_rc
        elif command[:2] == ["git", "checkout"]:
            rc = 0
        elif command[:3] == ["git", "revert", "--abort"]:
            rc = 0
        elif command[:2] == ["git", "revert"]:
            if "-m" in command:
                rc = self.revert_rc
            else:
                rc = self.first_revert_rc
        elif command[:3] == ["git", "rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(
                command, 0, stdout=f"{self.head_sha}\n", stderr=""
            )
        elif command[:2] == ["git", "push"]:
            rc = (
                self.direct_push_rc
                if command[-1].endswith("refs/heads/main")
                else self.push_rc
            )
        else:  # pragma: no cover - неизвестная git-команда
            raise AssertionError(f"unexpected git {command}")
        return subprocess.CompletedProcess(
            command, rc, stdout="", stderr="git error" if rc else ""
        )


def policy_patches(
    *,
    dispatch=(0, "fast"),
    run: dict | None = None,
    conclusion=("success", {}),
    dispatch_error: Exception | None = None,
    run_error: Exception | None = None,
    conclusion_error: Exception | None = None,
    pause_error: Exception | None = None,
    revert_error: Exception | None = None,
    revert_result: dict | None = None,
):
    """Набор mock.patch для run_post_merge_selftest."""
    run = run or {"id": 5, "html_url": "https://example.invalid/runs/5"}
    revert_result = revert_result or {
        "reverted": True,
        "revert_pr": 42,
        "revert_sha": REVERT_MERGE_SHA,
    }
    dispatch_mock = mock.Mock(
        side_effect=dispatch_error, return_value=dispatch
    )
    run_mock = mock.Mock(side_effect=run_error, return_value=run)
    conclusion_mock = mock.Mock(
        side_effect=conclusion_error, return_value=conclusion
    )
    pause_mock = mock.Mock(side_effect=pause_error)
    revert_mock = mock.Mock(side_effect=revert_error, return_value=revert_result)
    return {
        "dispatch": mock.patch.object(km, "dispatch_selftest", dispatch_mock),
        "run": mock.patch.object(km, "wait_for_selftest_run", run_mock),
        "conclusion": mock.patch.object(km, "wait_for_selftest_conclusion", conclusion_mock),
        "pause": mock.patch.object(km, "set_repo_variable", pause_mock),
        "revert": mock.patch.object(km, "revert_merge_commit", revert_mock),
        "_mocks": {
            "dispatch": dispatch_mock,
            "run": run_mock,
            "conclusion": conclusion_mock,
            "pause": pause_mock,
            "revert": revert_mock,
        },
    }


class PostMergePolicyTest(unittest.TestCase):
    def _run(self, gh: PostFakeGH, patches: dict, **kwargs) -> dict:
        merge_sha = kwargs.pop("merge_sha", MERGE_SHA)
        kwargs.setdefault("pr_number", 7)
        kwargs.setdefault("issue_number", 51)
        kwargs.setdefault("wait_seconds", 30.0)
        kwargs.setdefault("poll_seconds", 0.01)
        with patches["dispatch"], patches["run"], patches["conclusion"], \
             patches["pause"], patches["revert"]:
            return km.run_post_merge_selftest(gh, REPO, merge_sha, **kwargs)

    def test_success_keeps_merge(self) -> None:
        gh = PostFakeGH()
        patches = policy_patches()
        result = self._run(gh, patches)
        self.assertTrue(result["ok"])
        self.assertFalse(result["reverted"])
        self.assertFalse(result["fail_closed"])
        self.assertFalse(result["paused"])
        patches["_mocks"]["pause"].assert_not_called()
        patches["_mocks"]["revert"].assert_not_called()
        self.assertEqual(gh.comments, [])

    def test_failure_reverts_and_pauses(self) -> None:
        gh = PostFakeGH()
        patches = policy_patches(conclusion=("failure", {}))
        result = self._run(gh, patches)
        self.assertFalse(result["ok"])
        self.assertTrue(result["reverted"])
        self.assertFalse(result["fail_closed"])
        self.assertTrue(result["paused"])
        patches["_mocks"]["pause"].assert_called_once_with(
            gh, REPO, km.HARD_PAUSE_VARIABLE, "true"
        )
        patches["_mocks"]["revert"].assert_called_once()
        # Уведомление и в PR, и в связанную issue.
        self.assertEqual(len(gh.comments), 2)
        self.assertIn("Revert", gh.comments[0][1] + gh.comments[1][1])
        self.assertIn("HARNESS_PAUSED", gh.comments[0][1] + gh.comments[1][1])

    def test_revert_impossible_fail_closed(self) -> None:
        gh = PostFakeGH()
        patches = policy_patches(
            conclusion=("failure", {}),
            revert_error=km.KernelMergeError("revert: git push не удался"),
        )
        result = self._run(gh, patches)
        self.assertFalse(result["ok"])
        self.assertFalse(result["reverted"])
        self.assertTrue(result["fail_closed"])
        self.assertIn("git push", result["revert_error"])
        self.assertTrue(result["paused"])
        joined = "\n".join(body for _path, body in gh.comments)
        self.assertIn("FAIL-CLOSED", joined)
        self.assertIn("ОШИБКА revert", joined)

    def test_timeout_fail_closed_without_revert(self) -> None:
        gh = PostFakeGH()
        patches = policy_patches(conclusion=("timeout", {}))
        result = self._run(gh, patches)
        self.assertFalse(result["ok"])
        self.assertFalse(result["reverted"])
        self.assertTrue(result["fail_closed"])
        patches["_mocks"]["revert"].assert_not_called()
        self.assertTrue(result["paused"])

    def test_inconclusive_conclusion_fail_closed_without_revert(self) -> None:
        # cancelled/skipped/stale/neutral/... не доказывают поломку main:
        # pause + fail-closed, но НЕ revert.
        for conclusion in (
            "cancelled",
            "skipped",
            "stale",
            "neutral",
            "action_required",
            "startup_failure",
            "unknown",
        ):
            with self.subTest(conclusion=conclusion):
                gh = PostFakeGH()
                patches = policy_patches(conclusion=(conclusion, {}))
                result = self._run(gh, patches)
                self.assertFalse(result["ok"])
                self.assertFalse(result["reverted"])
                self.assertTrue(result["fail_closed"])
                self.assertIn(conclusion, result["reason"])
                patches["_mocks"]["revert"].assert_not_called()
                self.assertTrue(result["paused"])
                patches["_mocks"]["pause"].assert_called_once_with(
                    gh, REPO, km.HARD_PAUSE_VARIABLE, "true"
                )

    def test_dispatch_error_fail_closed(self) -> None:
        gh = PostFakeGH()
        patches = policy_patches(
            dispatch_error=km.KernelMergeError("dispatch 403")
        )
        result = self._run(gh, patches)
        self.assertTrue(result["fail_closed"])
        self.assertIn("dispatch 403", result["reason"])
        self.assertTrue(result["paused"])

    def test_run_lookup_error_fail_closed(self) -> None:
        gh = PostFakeGH()
        patches = policy_patches(
            run_error=km.KernelMergeError("run not found")
        )
        result = self._run(gh, patches)
        self.assertTrue(result["fail_closed"])
        self.assertIn("run not found", result["reason"])

    def test_conclusion_read_error_fail_closed(self) -> None:
        gh = PostFakeGH()
        patches = policy_patches(conclusion_error=RuntimeError("api down"))
        result = self._run(gh, patches)
        self.assertTrue(result["fail_closed"])
        self.assertIn("api down", result["reason"])

    def test_pause_failure_recorded_but_revert_still_runs(self) -> None:
        gh = PostFakeGH()
        patches = policy_patches(
            conclusion=("failure", {}),
            pause_error=km.KernelMergeError("variables 403"),
        )
        result = self._run(gh, patches)
        self.assertTrue(result["reverted"])
        self.assertFalse(result["paused"])
        self.assertIn("variables 403", result["pause_error"])

    def test_no_merge_sha_fail_closed(self) -> None:
        gh = PostFakeGH()
        patches = policy_patches()
        result = self._run(gh, patches, merge_sha="")
        self.assertTrue(result["fail_closed"])
        patches["_mocks"]["dispatch"].assert_not_called()


class SelftestApiTest(unittest.TestCase):
    def test_dispatch_uses_baseline_and_fast_inputs(self) -> None:
        gh = PostFakeGH()
        gh.add_run(run_id=5)
        gh.add_run(run_id=9)
        baseline, mode = km.dispatch_selftest(gh, REPO, ref=MERGE_SHA)
        self.assertEqual((baseline, mode), (9, "fast"))
        self.assertEqual(
            gh.dispatches,
            [{"ref": "main", "inputs": {"mode": "fast", "ref": MERGE_SHA}}],
        )

    def test_dispatch_422_falls_back_to_full(self) -> None:
        gh = PostFakeGH()
        gh.dispatch_errors = [GitHubError(422, "unexpected inputs", "")]
        baseline, mode = km.dispatch_selftest(gh, REPO, ref=MERGE_SHA)
        self.assertEqual((baseline, mode), (0, "full-fallback"))
        self.assertEqual(gh.dispatches, [{"ref": "main"}])

    def test_dispatch_other_error_raises(self) -> None:
        gh = PostFakeGH()
        gh.dispatch_errors = [GitHubError(403, "forbidden", "")]
        with self.assertRaises(km.KernelMergeError):
            km.dispatch_selftest(gh, REPO, ref=MERGE_SHA)

    def test_wait_run_picks_oldest_new_run_on_main(self) -> None:
        gh = PostFakeGH()
        gh.add_run(run_id=5)
        gh.add_run(run_id=9)
        gh.add_run(run_id=7)
        gh.add_run(run_id=11, head_branch="feature")
        run = km.wait_for_selftest_run(
            gh, REPO, after_id=5, timeout=1.0, poll=0.01
        )
        self.assertEqual(run["id"], 7)

    def test_wait_run_timeout_raises(self) -> None:
        gh = PostFakeGH()
        gh.add_run(run_id=5)
        with self.assertRaises(km.KernelMergeError):
            km.wait_for_selftest_run(
                gh, REPO, after_id=5, timeout=0.0, poll=0.01
            )

    def test_wait_conclusion_success(self) -> None:
        gh = PostFakeGH()
        gh.add_run(run_id=5, status="completed", conclusion="success")
        conclusion, _run = km.wait_for_selftest_conclusion(
            gh, REPO, 5, timeout=1.0, poll=0.01
        )
        self.assertEqual(conclusion, "success")

    def test_wait_conclusion_timeout(self) -> None:
        gh = PostFakeGH()
        gh.add_run(run_id=5, status="in_progress", conclusion=None)
        conclusion, _run = km.wait_for_selftest_conclusion(
            gh, REPO, 5, timeout=0.0, poll=0.01
        )
        self.assertEqual(conclusion, "timeout")

    def test_set_variable_creates_on_404(self) -> None:
        gh = PostFakeGH()
        gh.patch_error = GitHubError(404, "not found", "")
        km.set_repo_variable(gh, REPO, km.HARD_PAUSE_VARIABLE, "true")
        self.assertEqual(
            gh.variable_posts,
            [{"name": km.HARD_PAUSE_VARIABLE, "value": "true"}],
        )

    def test_set_variable_error_raises(self) -> None:
        gh = PostFakeGH()
        gh.patch_error = GitHubError(403, "forbidden", "")
        with self.assertRaises(km.KernelMergeError):
            km.set_repo_variable(gh, REPO, km.HARD_PAUSE_VARIABLE, "true")


class RevertTest(unittest.TestCase):
    def _revert(self, gh: PostFakeGH, git: FakeGit, **kwargs) -> dict:
        kwargs.setdefault("token", SECRET_TOKEN)
        kwargs.setdefault("reason", "selftest failed")
        return km.revert_merge_commit(gh, REPO, MERGE_SHA, git_runner=git, **kwargs)

    def test_revert_pr_merged(self) -> None:
        gh = PostFakeGH()
        git = FakeGit()
        with mock.patch.object(
            km, "merge_pr", return_value={"merged": True, "sha": REVERT_MERGE_SHA}
        ):
            result = self._revert(gh, git)
        self.assertTrue(result["reverted"])
        self.assertEqual(result["revert_pr"], 42)
        self.assertEqual(len(gh.pr_posts), 1)
        self.assertEqual(gh.pr_posts[0]["base"], "main")

    def test_git_revert_conflict_fail_closed(self) -> None:
        gh = PostFakeGH()
        git = FakeGit(first_revert_rc=1, revert_rc=1)
        with self.assertRaises(km.KernelMergeError):
            self._revert(gh, git)
        commands = [call[0] for call in git.calls]
        self.assertEqual(
            [c for c in commands if c == ["git", "revert", "--abort"]],
            [["git", "revert", "--abort"], ["git", "revert", "--abort"]],
        )

    def test_merge_commit_uses_mainline_fallback(self) -> None:
        gh = PostFakeGH()
        git = FakeGit(first_revert_rc=1)
        with mock.patch.object(
            km, "merge_pr", return_value={"merged": True, "sha": REVERT_MERGE_SHA}
        ):
            result = self._revert(gh, git)
        self.assertTrue(result["reverted"])
        commands = [call[0] for call in git.calls]
        self.assertTrue(
            any(command[:3] == ["git", "revert", "-m"] for command in commands)
        )

    def test_pr_merge_failed_direct_push_ok(self) -> None:
        gh = PostFakeGH()
        git = FakeGit()
        with mock.patch.object(
            km, "merge_pr", return_value={"merged": False, "message": "blocked"}
        ):
            result = self._revert(gh, git)
        self.assertTrue(result["reverted"])
        self.assertTrue(result["merge"].get("direct_push"))

    def test_pr_merge_failed_direct_push_closes_pr_and_deletes_branch(self) -> None:
        gh = PostFakeGH()
        git = FakeGit()
        with mock.patch.object(
            km, "merge_pr", return_value={"merged": False, "message": "blocked"}
        ):
            result = self._revert(gh, git)
        self.assertTrue(result["reverted"])
        # PR не мержился: он закрыт, ветка удалена, двойного revert не будет.
        self.assertEqual(
            gh.pr_patches,
            [(f"/repos/{REPO}/pulls/42", {"state": "closed"})],
        )
        self.assertEqual(len(gh.deleted_branches), 1)
        deleted_repo, deleted_branch = gh.deleted_branches[0]
        self.assertEqual(deleted_repo, REPO)
        self.assertTrue(
            deleted_branch.startswith(
                f"{km.REVERT_BRANCH_PREFIX}{MERGE_SHA[:12]}-"
            )
        )
        self.assertEqual(result["cleanup_warnings"], [])

    def test_direct_push_comment_does_not_claim_pr_merged(self) -> None:
        body = km._post_merge_comment(
            {
                "reverted": True,
                "revert": {
                    "revert_pr": 42,
                    "revert_sha": REVERT_MERGE_SHA,
                    "merge": {"merged": True, "direct_push": True},
                },
            },
            merge_sha=MERGE_SHA,
        )
        self.assertIn("прямой push", body)
        self.assertNotIn("PR #42 смержен", body)

    def test_merged_revert_comment_says_pr_merged(self) -> None:
        body = km._post_merge_comment(
            {
                "reverted": True,
                "revert": {
                    "revert_pr": 42,
                    "revert_sha": REVERT_MERGE_SHA,
                    "merge": {"merged": True},
                },
            },
            merge_sha=MERGE_SHA,
        )
        self.assertIn("PR #42 смержен", body)

    def test_pr_merge_and_direct_push_failed_fail_closed(self) -> None:
        gh = PostFakeGH()
        git = FakeGit(direct_push_rc=1)
        with mock.patch.object(
            km, "merge_pr", return_value={"merged": False, "message": "blocked"}
        ):
            with self.assertRaises(km.KernelMergeError):
                self._revert(gh, git)

    def test_clone_failure_fail_closed(self) -> None:
        gh = PostFakeGH()
        git = FakeGit(clone_rc=1)
        with self.assertRaises(km.KernelMergeError):
            self._revert(gh, git)

    def test_bad_merge_sha_rejected(self) -> None:
        gh = PostFakeGH()
        with self.assertRaises(km.KernelMergeError):
            km.revert_merge_commit(
                gh, REPO, "deadbeef", token=SECRET_TOKEN, reason="x",
                git_runner=FakeGit(),
            )

    def test_missing_token_rejected(self) -> None:
        gh = PostFakeGH()
        with self.assertRaises(km.KernelMergeError):
            km.revert_merge_commit(
                gh, REPO, MERGE_SHA, token="", reason="x",
                git_runner=FakeGit(),
            )

    def test_token_never_in_git_argv(self) -> None:
        gh = PostFakeGH()
        git = FakeGit()
        with mock.patch.object(
            km, "merge_pr", return_value={"merged": True, "sha": REVERT_MERGE_SHA}
        ):
            self._revert(gh, git)
        argv = [arg for command, _env in git.calls for arg in command]
        self.assertNotIn(SECRET_TOKEN, " ".join(argv))
        self.assertTrue(
            any(env.get("GIT_TOKEN") == SECRET_TOKEN for _cmd, env in git.calls)
        )


class MainWiringTest(unittest.TestCase):
    def _main(
        self,
        extra: list[str] | None = None,
        *,
        merge_result: dict | None = None,
        post: dict | None = None,
    ):
        merge_result = merge_result or {"merged": True, "sha": MERGE_SHA}
        post = post if post is not None else {"ok": True}
        argv = [
            "--pr", "7",
            "--review-app-id", str(REVIEW_APP_ID),
            *(extra or []),
        ]
        with mock.patch.dict(os.environ, {"GH_TOKEN": "t"}, clear=False), \
             mock.patch.object(km, "GitHub", return_value=mock.Mock()), \
             mock.patch.object(km, "merge_kernel_pr", return_value=merge_result), \
             mock.patch.object(
                 km, "run_post_merge_selftest", return_value=post
             ) as selftest, \
             redirect_stdout(io.StringIO()):
            code = km.main(argv)
        return code, selftest

    def test_disabled_selftest_keeps_old_behavior(self) -> None:
        code, selftest = self._main(["--no-post-merge-selftest"])
        self.assertEqual(code, 0)
        selftest.assert_not_called()

    def test_selftest_runs_after_merge_and_success_returns_0(self) -> None:
        code, selftest = self._main()
        self.assertEqual(code, 0)
        selftest.assert_called_once()

    def test_selftest_failure_returns_exit_4(self) -> None:
        code, _selftest = self._main(
            post={"ok": False, "fail_closed": True, "reason": "boom"}
        )
        self.assertEqual(code, km.EXIT_POST_MERGE_FAILED)

    def test_reverted_selftest_still_returns_exit_4(self) -> None:
        code, _selftest = self._main(
            post={"ok": False, "reverted": True, "reason": "broken"}
        )
        self.assertEqual(code, km.EXIT_POST_MERGE_FAILED)

    def test_no_selftest_when_merge_not_done(self) -> None:
        code, selftest = self._main(
            merge_result={"merged": False, "paused": False}
        )
        self.assertEqual(code, 1)
        selftest.assert_not_called()

    def test_no_selftest_for_already_merged(self) -> None:
        code, selftest = self._main(
            merge_result={"merged": True, "already_merged": True}
        )
        self.assertEqual(code, 0)
        selftest.assert_not_called()


if __name__ == "__main__":
    unittest.main()
