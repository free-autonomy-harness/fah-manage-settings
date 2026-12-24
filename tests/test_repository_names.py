"""Регрессия: живые настройки fah-manage-settings используют fah-* имена.

`harness-core`, `harness-work` и `harness-console` были переименованы.
Workflow scope, defaults, settings и enabled manual-channels должны указывать
на новые репозитории; HARNESS_* variable names при этом не меняются.
"""
from __future__ import annotations

import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"

import sys

sys.path.insert(0, str(ROOT / "scripts"))

import harness_edit_merge as hem  # noqa: E402
import kernel_merge as km  # noqa: E402


class ManageRepositoryNameTest(unittest.TestCase):
    def test_merger_defaults_and_allowlists_use_current_names(self) -> None:
        self.assertEqual(km.DEFAULT_REPO, "free-autonomy-harness/fah-core")
        self.assertEqual(km.ALLOWED_REPOS, frozenset({"free-autonomy-harness/fah-core"}))
        self.assertEqual(hem.DEFAULT_REPO, "free-autonomy-harness/fah-work")
        self.assertEqual(hem.ALLOWED_REPOS, frozenset({"free-autonomy-harness/fah-work"}))

    def test_settings_use_current_core_and_work_names(self) -> None:
        settings = yaml.safe_load((ROOT / "settings.yml").read_text(encoding="utf-8"))
        self.assertEqual(settings["task_repo"], "free-autonomy-harness/fah-core")
        repositories = {
            str(entry["repo"])
            for entry in settings.get("repositories", [])
        }
        self.assertIn("free-autonomy-harness/fah-core", repositories)
        self.assertIn("free-autonomy-harness/fah-work", repositories)
        self.assertEqual(settings["targets"]["core"], "free-autonomy-harness/fah-core")
        self.assertNotIn("free-autonomy-harness/harness-core", repositories)
        self.assertNotIn("free-autonomy-harness/harness-work", repositories)

    def test_workflow_scopes_use_current_names(self) -> None:
        kernel = (WORKFLOWS / "kernel-merge.yml").read_text(encoding="utf-8")
        self.assertIn("repositories: fah-core,fah-verify", kernel)
        self.assertNotIn("harness-core", kernel)

        edit = (WORKFLOWS / "harness-edit-merge.yml").read_text(encoding="utf-8")
        self.assertIn("repositories: fah-work", edit)
        self.assertIn(
            "MERGE_REPO: ${{ format('{0}/fah-work', github.repository_owner) }}",
            edit,
        )
        self.assertNotIn("harness-work", edit)

        manual = (WORKFLOWS / "manual-dev-merge.yml").read_text(encoding="utf-8")
        self.assertIn(
            "repositories: fah-core,fah-work,fah-console,fah-connection,fah-shell,"
            "fah-docs,fah-verify,dev-oauth,fah-manage-settings,fah-proxy",
            manual,
        )
        self.assertNotIn("harness-core", manual)
        self.assertNotIn("harness-work", manual)

    def test_supporting_workflows_checkout_current_core(self) -> None:
        repo_new = (WORKFLOWS / "repo-new.yml").read_text(encoding="utf-8")
        self.assertIn(
            "repository: ${{ format('{0}/fah-core', github.repository_owner) }}",
            repo_new,
        )
        self.assertNotIn("free-autonomy-harness/harness-core", repo_new)

        permissions = (WORKFLOWS / "app-permissions.yml").read_text(encoding="utf-8")
        self.assertIn(
            '--post-to "${GITHUB_REPOSITORY_OWNER}/fah-core#15"', permissions
        )
        self.assertNotIn("free-autonomy-harness/harness-core#15", permissions)


if __name__ == "__main__":
    unittest.main()
