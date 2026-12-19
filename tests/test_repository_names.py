"""Регрессия: живые настройки fah-manage-settings используют fah-* имена.

`harness-core`, `harness-work` и `harness-console` были переименованы.
Workflow scope, defaults, settings и enabled manual-channels должны указывать
на новые репозитории; HARNESS_* variable names при этом не меняются.

Отдельный гард: App-токены в workflow выдаются owner-scoped, без input
`repositories`. Хардкод-список репо ломал merger при ренейме
(инцидент 2026-12-19 12:22-12:30Z: oauth-worker-tool -> dev-oauth).
"""
from __future__ import annotations

import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
TOKEN_ACTION = "actions/create-github-app-token@v2"
OWNER_EXPRESSION = "${{ github.repository_owner }}"

import sys

sys.path.insert(0, str(ROOT / "scripts"))

import harness_edit_merge as hem  # noqa: E402
import kernel_merge as km  # noqa: E402


def _workflow_docs() -> dict[str, dict]:
    return {
        path.name: yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for path in sorted(WORKFLOWS.glob("*.yml"))
    }


def _token_steps(doc: dict):
    for job in (doc.get("jobs") or {}).values():
        for step in job.get("steps") or []:
            if str(step.get("uses") or "").startswith(TOKEN_ACTION):
                yield step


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
        self.assertNotIn("harness-core", kernel)

        edit = (WORKFLOWS / "harness-edit-merge.yml").read_text(encoding="utf-8")
        self.assertIn("MERGE_REPO: free-autonomy-harness/fah-work", edit)
        self.assertNotIn("harness-work", edit)

        manual = (WORKFLOWS / "manual-dev-merge.yml").read_text(encoding="utf-8")
        self.assertNotIn("harness-core", manual)
        self.assertNotIn("harness-work", manual)

    def test_supporting_workflows_checkout_current_core(self) -> None:
        repo_new = (WORKFLOWS / "repo-new.yml").read_text(encoding="utf-8")
        self.assertIn("repository: free-autonomy-harness/fah-core", repo_new)
        self.assertNotIn("free-autonomy-harness/harness-core", repo_new)

        permissions = (WORKFLOWS / "app-permissions.yml").read_text(encoding="utf-8")
        self.assertIn("--post-to free-autonomy-harness/fah-core#15", permissions)
        self.assertNotIn("free-autonomy-harness/harness-core#15", permissions)


class AppTokenScopeTest(unittest.TestCase):
    """Гард от возврата хардкода репо в App-токены.

    Установка App покрывает все репо организации, поэтому owner-only токен
    достаточен и ренейм-устойчив. Если input `repositories` вернут, ренейм
    любого репо снова сломает merger-ленту.
    """

    def test_token_steps_have_no_repository_pin(self) -> None:
        token_steps = [
            (workflow, step)
            for workflow, doc in _workflow_docs().items()
            for step in _token_steps(doc)
        ]
        self.assertTrue(token_steps, "create-github-app-token steps not found")
        for workflow, step in token_steps:
            with self.subTest(workflow=workflow, step=step.get("name")):
                self.assertNotIn(
                    "repositories",
                    step.get("with") or {},
                    "hardcoded repositories list is rename-fragile; "
                    "App token must stay owner-only",
                )

    def test_token_steps_use_repository_owner_expression(self) -> None:
        token_steps = [
            (workflow, step)
            for workflow, doc in _workflow_docs().items()
            for step in _token_steps(doc)
        ]
        self.assertTrue(token_steps, "create-github-app-token steps not found")
        for workflow, step in token_steps:
            with self.subTest(workflow=workflow, step=step.get("name")):
                owner = (step.get("with") or {}).get("owner")
                self.assertEqual(
                    owner,
                    OWNER_EXPRESSION,
                    "App token owner must be the runtime repository owner "
                    "expression (never a literal org or repo list)",
                )

    def test_harness_registry_repos_stay_owner_relative(self) -> None:
        # harness.yml держит только голые имена: owner подставляется в
        # runtime, поэтому owner-scoped токен покрывает весь реестр
        # независимо от ренеймов.
        config = yaml.safe_load((ROOT / "harness.yml").read_text(encoding="utf-8"))
        self.assertNotIn("owner", config)
        for alias, entry in (config.get("repos") or {}).items():
            with self.subTest(alias=alias):
                name = str(entry.get("name"))
                self.assertTrue(name, f"repos.{alias}.name is empty")
                self.assertNotIn("/", name, f"repos.{alias}.name must not pin owner")


if __name__ == "__main__":
    unittest.main()
