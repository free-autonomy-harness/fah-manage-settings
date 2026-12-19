"""P-H2.7c: тесты доверенного merger'а meta-edit PR.

Главный инвариант: merge meta-edit PR (правка базового харнеса) выполняется
ТОЛЬКО когда выполнены все гейты:

- PR помечен label `harness:meta-edit`;
- PR меняет ровно один файл из allow-list мета-редактора (literal exact
  path, textual-правка обычного файла: added/modified, с patch);
- независимый ревьюер поставил check run `meta-review` на head SHA = success,
  причём check run создан строго App ревьюера (REVIEW_APP_ID);
- kill switch `HARNESS_META_EDIT_PAUSE` не выключен (fail-closed при любой
  ошибке чтения, кроме уже известной паузы);
- после rebase — свежий trusted verdict на новом head SHA (старый не
  переносится).

Любой отказ → merge не выполняется, причина в stderr/JSON-логе.
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

import yaml

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import harness_edit_merge as hem  # noqa: E402

REPO = "free-autonomy-harness/fah-work"
WORKFLOW = (
    Path(__file__).resolve().parents[1]
    / ".github"
    / "workflows"
    / "harness-edit-merge.yml"
)
HEAD_SHA = "a" * 40
NEW_HEAD_SHA = "c" * 40
# Идентичности App: ревьюер (verify) и merger (manage) — разные App.
REVIEW_APP_ID = 424242
MERGE_APP_ID = 130773
FOREIGN_APP_ID = 999


def check_run(**overrides: object) -> dict:
    """Валидный trusted check run ревьюера на HEAD_SHA."""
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


class FakeGH:
    """Подмена GitHub-клиента: PR, файлы, check runs, переменные, merge."""

    def __init__(
        self,
        *,
        state: str = "open",
        merged: bool = False,
        labels: list[str] | None = None,
        files: list[str] | None = None,
        file_entries: list[dict] | None = None,
        files_pages: list[list[dict]] | None = None,
        patches: dict[str, str] | None = None,
        check_runs: list[dict] | None = None,
        check_runs_after_rebase: list[dict] | None = None,
        check_run_pages: list[list[dict]] | None = None,
        variables: dict[str, str] | None = None,
        variables_after_rebase: dict[str, str] | None = None,
        merge_responses: list[dict] | None = None,
        mergeable_state: str = "clean",
        head_sha: str = HEAD_SHA,
        update_branch_ok: bool = True,
        files_after_rebase: list[str] | None = None,
        patches_after_rebase: dict[str, str] | None = None,
        base_repo: str = REPO,
        head_repo: str = REPO,
        base_ref: str = "main",
        pr_changed_files: int | None = None,
    ) -> None:
        self.state = state
        self.merged = merged
        self.labels = labels if labels is not None else ["harness:meta-edit"]
        self.files = files if files is not None else ["scripts/prompt.md"]
        self.file_entries = file_entries
        self.files_pages = files_pages
        self.patches = patches if patches is not None else {}
        self.check_runs = (
            check_runs
            if check_runs is not None
            else [check_run()]
        )
        self.check_runs_after_rebase = check_runs_after_rebase
        self.check_run_pages = check_run_pages
        self.variables = variables if variables is not None else {}
        self.variables_after_rebase = variables_after_rebase
        self.merge_responses = merge_responses
        self.mergeable_state = mergeable_state
        self.head_sha = head_sha
        self.update_branch_ok = update_branch_ok
        self.files_after_rebase = files_after_rebase
        self.patches_after_rebase = patches_after_rebase or {}
        self.base_repo = base_repo
        self.head_repo = head_repo
        self.base_ref = base_ref
        self.pr_changed_files = pr_changed_files
        self.merge_calls: list[tuple[str, dict]] = []
        self.update_branch_calls: list[dict] = []
        self.comments: list[str] = []

    # ----------------------------------------------------------------- fake
    def _current_files(self) -> list[str]:
        if self.update_branch_calls and self.files_after_rebase is not None:
            return self.files_after_rebase
        return self.files

    def _current_patches(self) -> dict[str, str]:
        if self.update_branch_calls and self.patches_after_rebase:
            return self.patches_after_rebase
        return self.patches

    def _page(self, path: str) -> int:
        query = parse_qs(urlparse(path).query)
        return int(query.get("page", ["1"])[0])

    def _changed_files_count(self) -> int:
        if self.files_pages is not None:
            return sum(len(page) for page in self.files_pages)
        if self.pr_changed_files is not None:
            return self.pr_changed_files
        return len(self._current_files())

    # ------------------------------------------------------------------ GET
    def get(self, path: str) -> object:
        if "/files" in path:
            if self.files_pages is not None:
                page = self._page(path)
                entries = (
                    self.files_pages[page - 1] if page <= len(self.files_pages) else []
                )
                return [dict(entry) for entry in entries]
            if self.file_entries is not None:
                return [dict(entry) for entry in self.file_entries]
            files = self._current_files()
            patches = self._current_patches()
            return [
                {
                    "filename": name,
                    "status": "modified",
                    "patch": patches.get(name, "@@\n+rule\n"),
                }
                for name in files
            ]
        if "/check-runs" in path:
            if self.check_run_pages is not None:
                page = self._page(path)
                runs = (
                    self.check_run_pages[page - 1]
                    if page <= len(self.check_run_pages)
                    else []
                )
                return {"check_runs": runs}
            if self.update_branch_calls and self.check_runs_after_rebase is not None:
                return {"check_runs": self.check_runs_after_rebase}
            return {"check_runs": self.check_runs}
        if "/actions/variables/" in path:
            name = path.rsplit("/", 1)[-1]
            if name in self.variables:
                return {"name": name, "value": self.variables[name]}
            raise hem.GitHubError(404, "Not Found", path)
        if "/pulls/" in path:
            changed = self._changed_files_count()
            return {
                "number": 12,
                "state": self.state,
                "merged": self.merged,
                "labels": [{"name": name} for name in self.labels],
                "head": {
                    "sha": self.head_sha,
                    "ref": "harness/meta-edit/x",
                    "repo": {"full_name": self.head_repo},
                },
                "base": {
                    "sha": "b" * 40,
                    "ref": self.base_ref,
                    "repo": {"full_name": self.base_repo},
                },
                "mergeable_state": self.mergeable_state,
                "changed_files": changed,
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
            if self.variables_after_rebase is not None:
                self.variables = dict(self.variables_after_rebase)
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


class ErrorVariablesGH(FakeGH):
    """FakeGH, у которого чтение repo variable отвечает 403 (M-01)."""

    def get(self, path: str) -> object:
        if "/actions/variables/" in path:
            raise hem.GitHubError(403, "Forbidden", path)
        return super().get(path)


class GuardTest(unittest.TestCase):
    def test_allowed_file_passes(self) -> None:
        self.assertEqual(
            hem.check_files(["scripts/prompt.md"]), "scripts/prompt.md"
        )

    # B-02: только literal exact paths, нормализация запрещена.
    def test_work_prefixed_literal_path_is_rejected(self) -> None:
        with self.assertRaises(hem.HarnessEditMergeError):
            hem.check_files(["work/memory/playbook.md"])

    def test_backslash_path_is_rejected(self) -> None:
        with self.assertRaises(hem.HarnessEditMergeError):
            hem.check_files(["scripts\\prompt.md"])

    def test_whitespace_padded_path_is_rejected(self) -> None:
        with self.assertRaises(hem.HarnessEditMergeError):
            hem.check_files(["scripts/prompt.md "])

    def test_dot_slash_prefix_is_rejected(self) -> None:
        with self.assertRaises(hem.HarnessEditMergeError):
            hem.check_files(["./scripts/prompt.md"])

    def test_double_slash_path_is_rejected(self) -> None:
        with self.assertRaises(hem.HarnessEditMergeError):
            hem.check_files(["scripts//prompt.md"])

    def test_two_real_files_aliasing_to_one_name_are_rejected(self) -> None:
        # Два РЕАЛЬНЫХ файла, которые старая нормализация сводила к одному
        # allow-list пути — теперь обязаны быть reject (B-02).
        with self.assertRaises(hem.HarnessEditMergeError) as ctx:
            hem.check_files(["scripts/prompt.md", "work/scripts/prompt.md"])
        self.assertIn("ровно один файл", str(ctx.exception))

    def test_uppercase_path_is_rejected(self) -> None:
        with self.assertRaises(hem.HarnessEditMergeError):
            hem.check_files(["Scripts/prompt.md"])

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


class FileEntryGuardTest(unittest.TestCase):
    """B-03: статус/патч diff entry проверяются, не только имя файла."""

    def test_added_status_accepted(self) -> None:
        name = hem.check_file_entries(
            [
                {
                    "filename": "scripts/prompt.md",
                    "status": "added",
                    "patch": "@@\n+rule\n",
                }
            ]
        )
        self.assertEqual(name, "scripts/prompt.md")

    def test_modified_status_accepted(self) -> None:
        name = hem.check_file_entries(
            [
                {
                    "filename": "scripts/prompt.md",
                    "status": "modified",
                    "patch": "@@\n+rule\n",
                }
            ]
        )
        self.assertEqual(name, "scripts/prompt.md")

    def test_removed_status_rejected(self) -> None:
        with self.assertRaises(hem.HarnessEditMergeError) as ctx:
            hem.check_file_entries(
                [
                    {
                        "filename": "scripts/prompt.md",
                        "status": "removed",
                        "patch": "@@\n-rule\n",
                    }
                ]
            )
        self.assertIn("removed", str(ctx.exception))

    def test_renamed_status_rejected(self) -> None:
        with self.assertRaises(hem.HarnessEditMergeError):
            hem.check_file_entries(
                [
                    {
                        "filename": "scripts/prompt.md",
                        "status": "renamed",
                        "previous_filename": "scripts/old.md",
                        "patch": "@@\n+rule\n",
                    }
                ]
            )

    def test_changed_status_rejected(self) -> None:
        with self.assertRaises(hem.HarnessEditMergeError):
            hem.check_file_entries(
                [
                    {
                        "filename": "scripts/prompt.md",
                        "status": "changed",
                        "previous_filename": "scripts/old.md",
                        "patch": "@@\n+rule\n",
                    }
                ]
            )

    def test_copied_status_rejected(self) -> None:
        with self.assertRaises(hem.HarnessEditMergeError):
            hem.check_file_entries(
                [
                    {
                        "filename": "scripts/prompt.md",
                        "status": "copied",
                        "previous_filename": "scripts/other.md",
                        "patch": "@@\n+rule\n",
                    }
                ]
            )

    def test_previous_filename_rejected_even_for_modified(self) -> None:
        with self.assertRaises(hem.HarnessEditMergeError) as ctx:
            hem.check_file_entries(
                [
                    {
                        "filename": "scripts/prompt.md",
                        "status": "modified",
                        "previous_filename": "scripts/old.md",
                        "patch": "@@\n+rule\n",
                    }
                ]
            )
        self.assertIn("previous_filename", str(ctx.exception))

    def test_missing_patch_rejected(self) -> None:
        # Symlink/submodule/большой binary GitHub отдаёт без patch.
        with self.assertRaises(hem.HarnessEditMergeError) as ctx:
            hem.check_file_entries(
                [{"filename": "scripts/prompt.md", "status": "modified"}]
            )
        self.assertIn("patch", str(ctx.exception))

    def test_empty_patch_rejected(self) -> None:
        with self.assertRaises(hem.HarnessEditMergeError):
            hem.check_file_entries(
                [
                    {
                        "filename": "scripts/prompt.md",
                        "status": "modified",
                        "patch": "",
                    }
                ]
            )

    def test_mode_only_patch_rejected(self) -> None:
        with self.assertRaises(hem.HarnessEditMergeError) as ctx:
            hem.check_file_entries(
                [
                    {
                        "filename": "scripts/prompt.md",
                        "status": "modified",
                        "patch": "@@\n-old mode 100644\n-new mode 100755\n",
                    }
                ]
            )
        self.assertIn("mode", str(ctx.exception))

    def test_rename_markers_in_patch_rejected(self) -> None:
        with self.assertRaises(hem.HarnessEditMergeError):
            hem.check_file_entries(
                [
                    {
                        "filename": "scripts/prompt.md",
                        "status": "modified",
                        "patch": "rename from scripts/old.md\nrename to scripts/prompt.md\n",
                    }
                ]
            )

    def test_binary_patch_rejected(self) -> None:
        with self.assertRaises(hem.HarnessEditMergeError):
            hem.check_file_entries(
                [
                    {
                        "filename": "scripts/prompt.md",
                        "status": "modified",
                        "patch": "GIT binary patch\nliteral 10\n",
                    }
                ]
            )

    def test_multi_entry_rejected(self) -> None:
        entries = [
            {
                "filename": "scripts/prompt.md",
                "status": "modified",
                "patch": "@@\n+rule\n",
            },
            {
                "filename": "memory/playbook.md",
                "status": "modified",
                "patch": "@@\n+rule\n",
            },
        ]
        with self.assertRaises(hem.HarnessEditMergeError):
            hem.check_file_entries(entries)


class ScopeTest(unittest.TestCase):
    """M-04: PR должен принадлежать target repo, base — main, без форков."""

    @staticmethod
    def _pr(**overrides: object) -> dict:
        pr = {
            "state": "open",
            "merged": False,
            "labels": [{"name": "harness:meta-edit"}],
            "head": {
                "sha": HEAD_SHA,
                "ref": "harness/meta-edit/x",
                "repo": {"full_name": REPO},
            },
            "base": {"sha": "b" * 40, "ref": "main", "repo": {"full_name": REPO}},
        }
        pr.update(overrides)
        return pr

    def test_scope_ok(self) -> None:
        hem.check_pr_scope(self._pr(), REPO)

    def test_other_base_repo_rejected(self) -> None:
        pr = self._pr(base={"sha": "b" * 40, "ref": "main", "repo": {"full_name": "evil/other"}})
        with self.assertRaises(hem.HarnessEditMergeError):
            hem.check_pr_scope(pr, REPO)

    def test_fork_head_repo_rejected(self) -> None:
        pr = self._pr(
            head={
                "sha": HEAD_SHA,
                "ref": "harness/meta-edit/x",
                "repo": {"full_name": "some-fork/fah-work"},
            }
        )
        with self.assertRaises(hem.HarnessEditMergeError):
            hem.check_pr_scope(pr, REPO)

    def test_base_ref_not_main_rejected(self) -> None:
        pr = self._pr(base={"sha": "b" * 40, "ref": "dev", "repo": {"full_name": REPO}})
        with self.assertRaises(hem.HarnessEditMergeError):
            hem.check_pr_scope(pr, REPO)


class ReviewVerdictTest(unittest.TestCase):
    def test_success_check_run_passes(self) -> None:
        gh = FakeGH()
        ok, reason, _run = hem.review_verdict(
            gh, REPO, HEAD_SHA, expected_app_id=REVIEW_APP_ID
        )
        self.assertTrue(ok)
        self.assertIn("success", reason)

    def test_failure_check_run_blocks(self) -> None:
        gh = FakeGH(check_runs=[check_run(conclusion="failure")])
        ok, reason, _run = hem.review_verdict(
            gh, REPO, HEAD_SHA, expected_app_id=REVIEW_APP_ID
        )
        self.assertFalse(ok)
        self.assertIn("неуспешен", reason)

    def test_missing_check_run_blocks(self) -> None:
        gh = FakeGH(check_runs=[])
        ok, reason, _run = hem.review_verdict(
            gh, REPO, HEAD_SHA, expected_app_id=REVIEW_APP_ID
        )
        self.assertFalse(ok)
        self.assertIn("не найден", reason)

    def test_in_progress_check_run_blocks(self) -> None:
        gh = FakeGH(check_runs=[check_run(status="in_progress", conclusion=None)])
        ok, _reason, _run = hem.review_verdict(
            gh, REPO, HEAD_SHA, expected_app_id=REVIEW_APP_ID
        )
        self.assertFalse(ok)

    def test_check_run_for_other_sha_blocks(self) -> None:
        gh = FakeGH(check_runs=[check_run(head_sha="f" * 40)])
        ok, reason, _run = hem.review_verdict(
            gh, REPO, HEAD_SHA, expected_app_id=REVIEW_APP_ID
        )
        self.assertFalse(ok)

    # B-01: вердикт аутентифицируется по App id ревьюера.
    def test_foreign_app_success_blocks(self) -> None:
        gh = FakeGH(check_runs=[check_run(app={"id": FOREIGN_APP_ID})])
        ok, reason, _run = hem.review_verdict(
            gh, REPO, HEAD_SHA, expected_app_id=REVIEW_APP_ID
        )
        self.assertFalse(ok)
        self.assertIn("не найден", reason)

    def test_missing_app_field_blocks(self) -> None:
        gh = FakeGH(check_runs=[check_run(app=None)])
        ok, _reason, _run = hem.review_verdict(
            gh, REPO, HEAD_SHA, expected_app_id=REVIEW_APP_ID
        )
        self.assertFalse(ok)

    def test_unconfigured_app_id_raises(self) -> None:
        gh = FakeGH()
        with self.assertRaises(hem.HarnessEditMergeError):
            hem.review_verdict(gh, REPO, HEAD_SHA, expected_app_id=0)

    def test_empty_head_sha_raises(self) -> None:
        gh = FakeGH()
        with self.assertRaises(hem.HarnessEditMergeError):
            hem.review_verdict(gh, REPO, "", expected_app_id=REVIEW_APP_ID)

    # m-01: пустой head_sha у run — не «свой» SHA, verdict не принимается.
    def test_run_without_head_sha_blocks(self) -> None:
        gh = FakeGH(check_runs=[check_run(head_sha="")])
        ok, reason, _run = hem.review_verdict(
            gh, REPO, HEAD_SHA, expected_app_id=REVIEW_APP_ID
        )
        self.assertFalse(ok)
        self.assertIn("не найден", reason)

    def test_two_trusted_runs_latest_failure_blocks(self) -> None:
        gh = FakeGH(
            check_runs=[
                check_run(id=1, conclusion="success"),
                check_run(id=2, conclusion="failure"),
            ]
        )
        ok, reason, _run = hem.review_verdict(
            gh, REPO, HEAD_SHA, expected_app_id=REVIEW_APP_ID
        )
        self.assertFalse(ok)
        self.assertIn("неуспешен", reason)

    def test_two_trusted_runs_latest_success_passes(self) -> None:
        gh = FakeGH(
            check_runs=[
                check_run(id=1, conclusion="failure"),
                check_run(id=2, conclusion="success"),
            ]
        )
        ok, reason, _run = hem.review_verdict(
            gh, REPO, HEAD_SHA, expected_app_id=REVIEW_APP_ID
        )
        self.assertTrue(ok)
        self.assertIn("success", reason)

    # B-01: check runs читаются всеми страницами.
    def test_success_on_second_page(self) -> None:
        filler = [
            {
                "id": 10 + i,
                "name": "ci",
                "head_sha": HEAD_SHA,
                "status": "completed",
                "conclusion": "success",
                "app": {"id": FOREIGN_APP_ID},
            }
            for i in range(100)
        ]
        gh = FakeGH(
            check_run_pages=[
                filler,
                [check_run(id=7)],
            ]
        )
        ok, reason, _run = hem.review_verdict(
            gh, REPO, HEAD_SHA, expected_app_id=REVIEW_APP_ID
        )
        self.assertTrue(ok, reason)
        self.assertIn("success", reason)


class FingerprintTest(unittest.TestCase):
    """diff_fingerprint — техническая детерминанта, не авторизация (B-05)."""

    @staticmethod
    def _files(patch: str) -> list[dict]:
        return [
            {
                "filename": "scripts/prompt.md",
                "status": "modified",
                "patch": patch,
            }
        ]

    def test_delimiter_collision_is_distinct(self) -> None:
        # Одна строка "a|b" и две строки "a", "b" должны давать разные
        # отпечатки (старый формат с `|`-джойном коллизировал).
        one_line = hem.diff_fingerprint(self._files("@@\n+a|b\n"))
        two_lines = hem.diff_fingerprint(self._files("@@\n+a\n+b\n"))
        self.assertNotEqual(one_line, two_lines)

    def test_header_lines_excluded_but_plus_content_kept(self) -> None:
        # Заголовок +++ b/... отбрасывается, но добавленная строка с
        # контентом "+x" (в diff: "+++x") не теряется.
        self.assertEqual(
            hem._patch_signed_lines("--- a/f\n+++ b/f\n@@\n+rule\n", "+"),
            ["+rule"],
        )
        self.assertEqual(
            hem._patch_signed_lines("--- a/f\n+++ b/f\n@@\n-rule\n", "-"),
            ["-rule"],
        )
        self.assertEqual(hem._patch_signed_lines("@@\n+++x\n", "+"), ["+++x"])
        self.assertNotEqual(
            hem.diff_fingerprint(self._files("@@\n+++x\n")),
            hem.diff_fingerprint(self._files("@@\n")),
        )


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

    # M-01: строго true/false; всё остальное — пауза.
    def test_invalid_repo_value_pauses(self) -> None:
        gh = FakeGH(variables={hem.PAUSE_VARIABLE: "yes"})
        paused, _source = hem.pause_state(gh, REPO)
        self.assertTrue(paused)

    def test_invalid_explicit_value_pauses(self) -> None:
        gh = FakeGH()
        paused, _source = hem.pause_state(gh, REPO, explicit_value="1")
        self.assertTrue(paused)

    # M-01: ошибка чтения — fail-closed, даже если trusted = "false".
    def test_repo_read_error_with_explicit_false_raises(self) -> None:
        gh = ErrorVariablesGH()
        with self.assertRaises(hem.HarnessEditMergeError) as ctx:
            hem.pause_state(gh, REPO, explicit_value="false")
        self.assertIn("неизвестно", str(ctx.exception))

    def test_repo_read_error_without_explicit_raises(self) -> None:
        gh = ErrorVariablesGH()
        with self.assertRaises(hem.HarnessEditMergeError):
            hem.pause_state(gh, REPO)

    def test_repo_read_error_with_explicit_true_pauses(self) -> None:
        # Уже известная пауза из trusted repo не отменяется ошибкой чтения.
        gh = ErrorVariablesGH()
        paused, source = hem.pause_state(gh, REPO, explicit_value="true")
        self.assertTrue(paused)
        self.assertIn("не прочитана", source)


class MergeFlowTest(unittest.TestCase):
    def _merge(self, gh: FakeGH, **kwargs) -> dict:
        kwargs.setdefault("review_app_id", REVIEW_APP_ID)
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
        gh = FakeGH(check_runs=[check_run(conclusion="failure")])
        with self.assertRaises(hem.HarnessEditMergeError):
            self._merge(gh)
        self.assertEqual(gh.merge_calls, [])

    def test_no_merge_when_review_missing(self) -> None:
        gh = FakeGH(check_runs=[])
        with self.assertRaises(hem.HarnessEditMergeError):
            self._merge(gh)
        self.assertEqual(gh.merge_calls, [])

    # B-01 на уровне merge: чужой App не является вердиктом ревьюера.
    def test_no_merge_when_review_from_foreign_app(self) -> None:
        gh = FakeGH(check_runs=[check_run(app={"id": FOREIGN_APP_ID})])
        with self.assertRaises(hem.HarnessEditMergeError):
            self._merge(gh)
        self.assertEqual(gh.merge_calls, [])

    def test_no_merge_without_review_app_id(self) -> None:
        # B-01 fail-closed: без настроенного App id ревьюера merge запрещён.
        gh = FakeGH()
        with self.assertRaises(hem.HarnessEditMergeError):
            hem.merge_meta_edit_pr(gh, REPO, 12)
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

    # B-03 на уровне merge: удаление файла не «ровно одна правка».
    def test_no_merge_when_file_status_removed(self) -> None:
        gh = FakeGH(
            file_entries=[
                {
                    "filename": "scripts/prompt.md",
                    "status": "removed",
                    "patch": "@@\n-rule\n",
                }
            ]
        )
        with self.assertRaises(hem.HarnessEditMergeError) as ctx:
            self._merge(gh)
        self.assertIn("removed", str(ctx.exception))
        self.assertEqual(gh.merge_calls, [])

    # M-04 на уровне merge: форк-PR запрещён.
    def test_no_merge_for_fork_pr(self) -> None:
        gh = FakeGH(head_repo="some-fork/fah-work")
        with self.assertRaises(hem.HarnessEditMergeError) as ctx:
            self._merge(gh)
        self.assertIn("другого репозитория", str(ctx.exception))
        self.assertEqual(gh.merge_calls, [])

    def test_no_merge_for_other_base_ref(self) -> None:
        gh = FakeGH(base_ref="dev")
        with self.assertRaises(hem.HarnessEditMergeError) as ctx:
            self._merge(gh)
        self.assertIn("main", str(ctx.exception))
        self.assertEqual(gh.merge_calls, [])

    # m-04: файлы PR читаются всеми страницами; второй файл на странице 2
    # обязан быть замечен (и reject'нут).
    def test_pr_files_second_page_rejected(self) -> None:
        page1 = [
            {
                "filename": "scripts/prompt.md",
                "status": "modified",
                "patch": "@@\n+rule\n",
            }
        ] * 100
        page2 = [
            {
                "filename": "memory/playbook.md",
                "status": "modified",
                "patch": "@@\n+rule\n",
            }
        ]
        gh = FakeGH(files_pages=[page1, page2])
        with self.assertRaises(hem.HarnessEditMergeError) as ctx:
            self._merge(gh)
        self.assertIn("ровно один файл", str(ctx.exception))
        self.assertEqual(gh.merge_calls, [])

    def test_pr_changed_files_count_mismatch_rejected(self) -> None:
        gh = FakeGH(pr_changed_files=5)
        with self.assertRaises(hem.HarnessEditMergeError) as ctx:
            self._merge(gh)
        self.assertIn("неполный список", str(ctx.exception))
        self.assertEqual(gh.merge_calls, [])

    # B-05: после rebase нужен свежий trusted verdict на новом head SHA.
    def test_rebase_retry_on_conflict(self) -> None:
        gh = FakeGH(
            merge_responses=[
                {"merged": False, "message": "Merge conflict"},
                {"merged": True, "sha": "deadbeef"},
            ],
            # После rebase ревьюер поставил новый check run на новый head.
            check_runs_after_rebase=[check_run(id=2, head_sha=NEW_HEAD_SHA)],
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

    def test_rebase_requires_fresh_verdict_on_new_head(self) -> None:
        # B-05: старый verdict не переносится на новый head — merge отклонён.
        gh = FakeGH(
            merge_responses=[
                {"merged": False, "message": "Merge conflict"},
                {"merged": True, "sha": "deadbeef"},
            ],
            check_runs_after_rebase=[],
        )
        with mock.patch.object(hem, "REBASE_POLL", 0.0), mock.patch.object(
            hem, "REBASE_TIMEOUT", 5.0
        ), mock.patch.object(hem, "REBASE_GRACE", 0.0):
            result = self._merge(gh)
        self.assertFalse(result["merged"])
        self.assertIn("нужен новый review", str(result.get("reason")))
        self.assertEqual(len(gh.merge_calls), 1)
        self.assertTrue(gh.comments)

    def test_rebase_fresh_verdict_from_foreign_app_blocks(self) -> None:
        # B-05 + B-01: «свежий» check run на новом head от чужого App —
        # не вердикт ревьюера.
        gh = FakeGH(
            merge_responses=[
                {"merged": False, "message": "Merge conflict"},
                {"merged": True, "sha": "deadbeef"},
            ],
            check_runs_after_rebase=[
                check_run(id=2, head_sha=NEW_HEAD_SHA, app={"id": FOREIGN_APP_ID})
            ],
        )
        with mock.patch.object(hem, "REBASE_POLL", 0.0), mock.patch.object(
            hem, "REBASE_TIMEOUT", 5.0
        ), mock.patch.object(hem, "REBASE_GRACE", 0.0):
            result = self._merge(gh)
        self.assertFalse(result["merged"])
        self.assertIn("нужен новый review", str(result.get("reason")))
        self.assertEqual(len(gh.merge_calls), 1)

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

    # M-01/M-05: kill switch перечитывается после rebase — включившийся
    # во время rebase switch блокирует второй merge.
    def test_kill_switch_flipped_during_rebase_blocks_second_merge(self) -> None:
        gh = FakeGH(
            merge_responses=[
                {"merged": False, "message": "Merge conflict"},
                {"merged": True, "sha": "deadbeef"},
            ],
            check_runs_after_rebase=[check_run(id=2, head_sha=NEW_HEAD_SHA)],
            variables_after_rebase={hem.PAUSE_VARIABLE: "true"},
        )
        with mock.patch.object(hem, "REBASE_POLL", 0.0), mock.patch.object(
            hem, "REBASE_TIMEOUT", 5.0
        ), mock.patch.object(hem, "REBASE_GRACE", 0.0):
            result = self._merge(gh)
        self.assertFalse(result["merged"])
        self.assertTrue(result["paused"])
        self.assertIn("после rebase", str(result.get("reason")))
        self.assertEqual(len(gh.merge_calls), 1)

    def test_closed_pr_is_rejected(self) -> None:
        gh = FakeGH(state="closed")
        with self.assertRaises(hem.HarnessEditMergeError):
            self._merge(gh)
        self.assertEqual(gh.merge_calls, [])


class MainTest(unittest.TestCase):
    def _run(
        self,
        gh: FakeGH,
        argv: list[str],
        *,
        review_app_id: str | None = str(REVIEW_APP_ID),
        manage_app_id: str | None = str(MERGE_APP_ID),
    ) -> tuple[int, dict | None]:
        with tempfile.TemporaryDirectory() as tmp:
            out = str(Path(tmp) / "result.json")
            argv = argv + ["--out", out]
            if review_app_id is not None:
                argv += ["--review-app-id", review_app_id]
            if manage_app_id is not None:
                argv += ["--manage-app-id", manage_app_id]
            with mock.patch.dict(os.environ, {"GH_TOKEN": "t"}), mock.patch.object(
                hem, "GitHub", lambda token=None: gh
            ), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc = hem.main(argv)
            data = None
            if Path(out).exists():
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

    # n-01: пауза — намеренная остановка с отдельным exit code (merge всё
    # равно запрещён), а не неотличимый «успех».
    def test_main_pause_exits_with_dedicated_code(self) -> None:
        gh = FakeGH(variables={hem.PAUSE_VARIABLE: "true"})
        rc, data = self._run(gh, ["--repo", REPO, "--pr", "12"])
        self.assertEqual(rc, 3)
        self.assertFalse(data["merged"])
        self.assertTrue(data["paused"])
        self.assertEqual(gh.merge_calls, [])

    def test_main_requires_token(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True), redirect_stderr(io.StringIO()):
            rc = hem.main(
                [
                    "--repo", REPO, "--pr", "12",
                    "--review-app-id", str(REVIEW_APP_ID),
                ]
            )
        self.assertEqual(rc, 1)

    # M-02: target repo — deny by default.
    def test_main_rejects_foreign_repo(self) -> None:
        gh = FakeGH()
        with mock.patch.dict(os.environ, {"GH_TOKEN": "t"}), redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                hem.main(
                    [
                        "--repo", "free-autonomy-harness/other-repo",
                        "--pr", "12",
                        "--review-app-id", str(REVIEW_APP_ID),
                    ]
                )
        self.assertEqual(ctx.exception.code, 2)
        self.assertEqual(gh.merge_calls, [])

    # B-01: без App id ревьюера merge запрещён ещё до обращения к GitHub.
    def test_main_requires_review_app_id(self) -> None:
        gh = FakeGH()
        with mock.patch.dict(os.environ, {"GH_TOKEN": "t"}), redirect_stderr(io.StringIO()):
            rc = hem.main(["--repo", REPO, "--pr", "12"])
        self.assertEqual(rc, 1)
        self.assertEqual(gh.merge_calls, [])

    # B-01/M-03: reviewer и merger — разные App.
    def test_main_rejects_reviewer_app_equal_to_merger_app(self) -> None:
        gh = FakeGH()
        with mock.patch.dict(os.environ, {"GH_TOKEN": "t"}), redirect_stderr(io.StringIO()):
            rc = hem.main(
                [
                    "--repo", REPO, "--pr", "12",
                    "--review-app-id", str(MERGE_APP_ID),
                    "--manage-app-id", str(MERGE_APP_ID),
                ]
            )
        self.assertEqual(rc, 1)
        self.assertEqual(gh.merge_calls, [])


class HarnessEditMergeWorkflowTest(unittest.TestCase):
    """Reviewer-путь workflow: только REVIEWER_APP_ID, без подмены на APP_ID."""

    def _doc(self) -> dict:
        return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8")) or {}

    def _steps(self) -> list[dict]:
        return self._doc()["jobs"]["merge"]["steps"]

    def _step(self, name: str) -> dict:
        return next(step for step in self._steps() if step.get("name") == name)

    def _run_preflight(self, env: dict[str, str]) -> subprocess.CompletedProcess:
        preflight = self._step("Preflight reviewer App id")
        base = {"PATH": os.environ.get("PATH", "")}
        base.update(env)
        return subprocess.run(
            ["bash", "-c", preflight["run"]],
            env=base,
            text=True,
            capture_output=True,
        )

    def test_reviewer_preflight_uses_reviewer_app_id_without_fallback(self) -> None:
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertNotIn("secrets.APP_ID", text)
        preflight = self._step("Preflight reviewer App id")
        self.assertEqual(
            preflight["env"]["REVIEW_APP_ID"], "${{ secrets.REVIEWER_APP_ID }}"
        )
        merge_step = self._step("Merge meta-edit PR")
        self.assertEqual(
            merge_step["env"]["META_REVIEW_APP_ID"], "${{ secrets.REVIEWER_APP_ID }}"
        )

    def test_reviewer_preflight_fails_closed_when_reviewer_app_id_empty(self) -> None:
        # APP_ID-подмена запрещена: даже если merger App задан, пустой
        # REVIEWER_APP_ID останавливает шаг с явной ошибкой.
        proc = self._run_preflight({"MERGE_APP_ID": str(MERGE_APP_ID)})
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("REVIEWER_APP_ID", proc.stdout)
        self.assertIn("APP_ID запрещён", proc.stdout)

    def test_reviewer_preflight_accepts_distinct_reviewer_app(self) -> None:
        proc = self._run_preflight(
            {
                "MERGE_APP_ID": str(MERGE_APP_ID),
                "REVIEW_APP_ID": str(REVIEW_APP_ID),
            }
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_reviewer_preflight_rejects_reviewer_equal_to_merger(self) -> None:
        proc = self._run_preflight(
            {
                "MERGE_APP_ID": str(MERGE_APP_ID),
                "REVIEW_APP_ID": str(MERGE_APP_ID),
            }
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("совпадает с MANAGE_APP_ID", proc.stdout)

    def test_admin_token_path_is_untouched(self) -> None:
        token = self._step("Admin App token")
        self.assertEqual(token["with"]["app-id"], "${{ secrets.MANAGE_APP_ID }}")
        self.assertEqual(
            token["with"]["private-key"], "${{ secrets.MANAGE_APP_PRIVATE_KEY }}"
        )


if __name__ == "__main__":
    unittest.main()
