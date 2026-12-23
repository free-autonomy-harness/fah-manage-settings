"""P-H2.7a: авторитетная регрессия иммунитета reviewer/merger.

``fah-verify`` и ``manage-settings`` — репозитории, куда агент не должен
попасть ни через target-манифест, ни через task-ветку. Защита main у
manage-settings при этом задаётся декларативно в ``settings.yml``
(owner 2026-12-22), а не ручной правкой API. Этот файл находится в
immune-репозитории и потому является авторитетной проверкой.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import apply  # noqa: E402
from gh import GitHubError  # noqa: E402


SETTINGS = ROOT / "settings.yml"
MANAGE_SETTINGS_REPO = "free-autonomy-harness/fah-manage-settings"
HARNESS_VERIFY_REPO = "free-autonomy-harness/fah-verify"
IMMUNE_REPOS = {MANAGE_SETTINGS_REPO, HARNESS_VERIFY_REPO}
IMMUNE_ALIASES = {"verify", "fah-verify", "manage-settings", "fah-manage-settings"}


class FakeBranchAPI:
    """Минимальный GitHub-клиент для ``apply.task_branches`` без сети."""

    def __init__(self, issues: list[dict[str, object]]) -> None:
        self.issues = issues
        self.refs: list[tuple[str, str]] = []
        self.created: list[tuple[str, str, str]] = []

    def list_issues(self, repo: str, *, state: str, labels: str) -> list[dict[str, object]]:
        self.refs.append(("list_issues", f"{repo}?{state}?{labels}"))
        return self.issues

    def ref(self, repo: str, branch: str) -> dict[str, object]:
        self.refs.append((repo, branch))
        if branch == "main":
            return {"object": {"sha": "a" * 40}}
        raise GitHubError(404, "branch not found", f"/repos/{repo}/git/ref/heads/{branch}")

    def get(self, path: str) -> dict[str, object]:
        self.refs.append(("GET", path))
        return {"default_branch": "main"}

    def create_branch(self, repo: str, branch: str, sha: str) -> None:
        self.created.append((repo, branch, sha))


class SettingsImmunityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.settings = apply.load_manifest(SETTINGS)

    def test_manage_settings_protection_is_declarative(self) -> None:
        # Owner 2026-12-22: защита main fah-manage-settings задаётся этим
        # манифестом, а не ручной правкой через API (ручная правка = drift,
        # который затрёт следующий прогон manage / settings).
        explicit = {
            str(entry.get("repo") or "").lower(): entry
            for entry in (self.settings.get("repositories") or [])
        }
        entry = explicit.get(MANAGE_SETTINGS_REPO)
        self.assertIsNotNone(entry, "fah-manage-settings должен быть явной записью")
        protection = (entry or {}).get("protection") or {}
        self.assertEqual(
            protection.get("required_checks"), ["test", "channel-policy"]
        )
        self.assertTrue(protection.get("require_pull_request"))
        self.assertFalse(protection.get("enforce_admins", True))
        self.assertFalse(protection.get("allow_force_pushes", True))
        self.assertFalse(protection.get("allow_deletions", True))
        # Иммунитет сохраняется: явная запись защиты не даёт target-алиаса
        # (test_targets_mapping_has_no_verify_or_manage_settings) и не создаёт
        # task-ветки (test_task_branches_not_created_for_immune_repos).

    def test_targets_mapping_has_no_verify_or_manage_settings(self) -> None:
        targets = self.settings.get("targets") or {}
        self.assertIsInstance(targets, dict)
        for alias, repo in targets.items():
            with self.subTest(alias=alias):
                self.assertNotIn(str(alias).lower(), IMMUNE_ALIASES)
                self.assertNotIn(str(repo).lower(), IMMUNE_REPOS)

    def test_task_branches_not_created_for_immune_repos(self) -> None:
        issues: list[dict[str, object]] = [
            {
                "number": 41,
                "title": "[verify] immune issue",
                "author_association": "OWNER",
                "labels": [{"name": "target:verify"}],
            },
            {
                "number": 42,
                "title": "[manage-settings] immune issue",
                "author_association": "OWNER",
                "labels": [{"name": "target:manage-settings"}],
            },
            {
                "number": 43,
                "title": "[core] control issue",
                "author_association": "OWNER",
                "labels": [{"name": "target:core"}],
            },
        ]
        api = FakeBranchAPI(issues)

        created, skipped = apply.task_branches(api, self.settings)

        # Контрольный target из карты всё ещё должен работать: тест не может
        # стать зелёным просто потому, что task-ветки перестали создаваться.
        self.assertEqual(
            api.created,
            [("free-autonomy-harness/fah-core", "harness/issue-43", "a" * 40)],
        )
        self.assertEqual(skipped, 2)
        self.assertNotIn(
            HARNESS_VERIFY_REPO,
            {repo for repo, _branch, _sha in api.created},
        )
        self.assertNotIn(
            MANAGE_SETTINGS_REPO,
            {repo for repo, _branch, _sha in api.created},
        )

    def test_authoritative_immunity_test_directories_exist(self) -> None:
        # Инвариант проверяется в полном workspace (все checkout'и рядом):
        # в manage-settings CI checkout'ит только это репо + verify (см. manage.yml),
        # поэтому при отсутствии sibling-каталога — skip, а не фальшивый fail.
        # Локальный workspace: verify лежит рядом с manage-settings (../verify).
        # В CI (manage.yml) verify клонируется внутрь workspace (./verify).
        verify_root = next(
            (c for c in (ROOT.parent / "verify", ROOT / "verify") if c.is_dir()),
            None,
        )
        if verify_root is None:
            self.skipTest("verify checkout не найден (ни ../verify, ни ./verify)")
        verify_tests = verify_root / "tests"
        test_dirs = {
            "manage-settings": ROOT / "tests",
            "fah-verify": verify_tests,
        }
        for name, directory in test_dirs.items():
            with self.subTest(repository=name):
                self.assertTrue(directory.is_dir(), f"missing tests directory: {directory}")
                self.assertTrue(
                    any(directory.glob("test_*.py")),
                    f"no test_*.py files in {directory}",
                )
        # В verify обязан лежать именно иммунитет-тест с нужными инвариантами,
        # а не любой набор test_*.py.
        immunity = verify_tests / "test_immunity.py"
        self.assertTrue(immunity.is_file(), "verify/tests/test_immunity.py отсутствует")
        content = immunity.read_text(encoding="utf-8")
        for needle in ("pull_request_target", "create-github-app-token", "checks.yml"):
            self.assertIn(needle, content, f"verify/tests/test_immunity.py не покрывает {needle}")


if __name__ == "__main__":
    unittest.main()
