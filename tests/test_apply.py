#!/usr/bin/env python3
"""Тесты scripts/apply.py: устойчивость к недоступным фичам GitHub.

Живой прогон cron'а manage / settings падал на осиротевшем смоук-репо:
GET branch protection отвечал 403 «Upgrade to GitHub Pro ...» (приватное
репо в бесплатной org) и ронял весь прогон. Теперь такой репо
пропускается, а не ломает остальные.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import apply  # noqa: E402
from gh import GitHubError  # noqa: E402


class FakeAPI:
    """Минимальный двойник GitHub: get/put по ветке репо."""

    def __init__(self, current: object = None, put_error: object = None) -> None:
        self.current = current
        self.put_error = put_error
        self.gets: list[str] = []
        self.puts: list[tuple[str, dict]] = []

    def get(self, path: str):
        self.gets.append(path)
        if isinstance(self.current, Exception):
            raise self.current
        return self.current

    def put(self, path: str, data: dict):
        self.puts.append((path, data))
        if isinstance(self.put_error, Exception):
            raise self.put_error
        return {}


def manifest(*repos: str) -> dict:
    return {
        "version": 1,
        "owner": "acme",
        "task_repo": "acme/core",
        "task_label": "harness:task",
        "repositories": [
            {"repo": repo, "branch": "main", "protection": {"required_checks": []}}
            for repo in repos
        ],
        "targets": {},
        "discover_repositories": False,
        "exclude_repositories": [],
        "exclude_prefixes": [],
    }


class ProtectionResilienceTest(unittest.TestCase):
    def test_403_on_get_skips_repo_and_does_not_raise(self) -> None:
        api = FakeAPI(current=GitHubError(403, "Upgrade to GitHub Pro", "/x"))
        changed = apply.apply_protection(api, manifest("acme/private-repo"))
        self.assertEqual(changed, 0)
        self.assertEqual(api.puts, [])

    def test_404_on_get_means_no_protection_yet(self) -> None:
        api = FakeAPI(current=GitHubError(404, "Branch not protected", "/x"))
        changed = apply.apply_protection(api, manifest("acme/repo"))
        self.assertEqual(changed, 1)
        self.assertEqual(len(api.puts), 1)

    def test_other_status_still_raises(self) -> None:
        api = FakeAPI(current=GitHubError(500, "server error", "/x"))
        with self.assertRaises(GitHubError):
            apply.apply_protection(api, manifest("acme/repo"))

    def test_manual_drift_is_overwritten_by_desired_state(self) -> None:
        # Ручная правка защиты через API (например, добавление required check)
        # -- это drift: следующий прогон manage / settings приводит ветку
        # обратно к settings.yml.
        m = manifest("acme/repo")
        m["repositories"][0]["protection"] = {
            "required_checks": ["test"],
            "require_pull_request": True,
        }
        desired = apply.protection_body(m["repositories"][0])
        drifted = dict(desired)
        drifted["required_status_checks"] = {"strict": False, "contexts": []}
        api = FakeAPI(current=drifted)

        changed = apply.apply_protection(api, m)

        self.assertEqual(changed, 1)
        self.assertEqual(len(api.puts), 1)
        self.assertEqual(api.puts[0][1], desired)


class SettingsManifestProtectionTest(unittest.TestCase):
    """Пины декларативной защиты main в реальном settings.yml."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.settings = apply.load_manifest(ROOT / "settings.yml")

    def _entry(self, repo: str) -> dict:
        matches = [
            entry
            for entry in self.settings["repositories"]
            if str(entry.get("repo")) == repo
        ]
        self.assertEqual(
            len(matches),
            1,
            f"settings.yml: ожидается ровно одна запись repositories для {repo}",
        )
        return matches[0]

    def test_no_duplicate_repository_entries(self) -> None:
        # _entry ищет запись по repo: дубль сделал бы выбор молча
        # неоднозначным, поэтому манифест не должен содержать повторов.
        names = [str(entry.get("repo") or "") for entry in self.settings["repositories"]]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        self.assertEqual(
            duplicates, [], f"settings.yml: дубли записей repositories: {duplicates}"
        )

    def test_manage_settings_protection(self) -> None:
        body = apply.protection_body(self._entry("free-autonomy-harness/fah-manage-settings"))
        self.assertEqual(
            body["required_status_checks"]["contexts"], ["test", "channel-policy"]
        )
        self.assertIsNotNone(body["required_pull_request_reviews"])
        self.assertFalse(body["enforce_admins"])
        self.assertFalse(body["allow_force_pushes"])
        self.assertFalse(body["allow_deletions"])

    def test_shell_protection(self) -> None:
        body = apply.protection_body(self._entry("free-autonomy-harness/fah-shell"))
        self.assertEqual(body["required_status_checks"]["contexts"], ["unit", "parity"])
        self.assertIsNotNone(body["required_pull_request_reviews"])
        self.assertFalse(body["enforce_admins"])
        self.assertFalse(body["allow_force_pushes"])
        self.assertFalse(body["allow_deletions"])


class DiscoveryExclusionsTest(unittest.TestCase):
    def test_exclude_prefixes_skip_smoke_repos(self) -> None:
        class RepoAPI(FakeAPI):
            def get(self, path: str):
                if path.startswith("/installation/repositories"):
                    return {
                        "repositories": [
                            {"full_name": "acme/harness-test-20261204", "default_branch": "main"},
                            {"full_name": "acme/task-42", "default_branch": "main"},
                        ]
                    }
                return None

        api = RepoAPI()
        m = manifest("acme/core")
        m["discover_repositories"] = True
        m["exclude_prefixes"] = ["harness-test-"]
        entries = apply.discovered_entries(api, m)
        self.assertEqual([e["repo"] for e in entries], ["acme/task-42"])


if __name__ == "__main__":
    unittest.main()
