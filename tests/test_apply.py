#!/usr/bin/env python3
"""Тесты scripts/apply.py: fail-closed защита и устойчивость к 403.

Живой прогон cron'а manage / settings падал на осиротевшем смоук-репо:
GET branch protection отвечал 403 «Upgrade to GitHub Pro ...» (приватное
репо в бесплатной org) и ронял весь прогон. Для discovery-репо (вне явного
списка `repositories`) такой 403 по-прежнему пропускается. Для репо из
`repositories` защита -- контракт манифеста: 403/401 на GET и ошибка PUT
теперь fail-closed (non-zero exit, сообщение `<repo>: HTTP <code>`).
"""
from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import yaml  # noqa: E402

import apply  # noqa: E402
from gh import GitHubError  # noqa: E402


class FakeAPI:
    """Минимальный двойник GitHub: get/put по ветке репо."""

    def __init__(
        self,
        current: object = None,
        put_error: object = None,
        token: str = "test-token",
    ) -> None:
        self.current = current
        self.put_error = put_error
        self.token = token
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

    def list_issues(self, repo: str, *, state: str, labels: str) -> list[dict]:
        return []


class InstallationAPI(FakeAPI):
    """FakeAPI + ответ /installation/repositories для discovery."""

    def __init__(self, repos: tuple[str, ...] = ("acme/private-extra",), **kwargs) -> None:
        super().__init__(**kwargs)
        self.repos = list(repos)

    def get(self, path: str):
        if path.startswith("/installation/repositories"):
            self.gets.append(path)
            return {
                "repositories": [
                    {"full_name": repo, "default_branch": "main"} for repo in self.repos
                ]
            }
        return super().get(path)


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


class ProtectionFailClosedTest(unittest.TestCase):
    def test_403_on_get_explicit_repo_fails_closed(self) -> None:
        # Было fail-open: «protection skipped» + exit 0. Теперь репо из
        # repositories обязан ронять прогон, иначе манифест врёт о защите.
        api = FakeAPI(current=GitHubError(403, "Upgrade to GitHub Pro", "/x"))
        with self.assertRaises(apply.ProtectionError) as ctx:
            apply.apply_protection(api, manifest("acme/private-repo"))
        self.assertIn("acme/private-repo: HTTP 403", str(ctx.exception))
        self.assertEqual(api.puts, [])

    def test_401_on_get_explicit_repo_fails_closed(self) -> None:
        api = FakeAPI(current=GitHubError(401, "Bad credentials", "/x"))
        with self.assertRaises(apply.ProtectionError) as ctx:
            apply.apply_protection(api, manifest("acme/repo"))
        self.assertIn("acme/repo: HTTP 401", str(ctx.exception))

    def test_403_on_get_discovered_repo_is_skipped(self) -> None:
        # Вне явного списка: приватный репо бесплатной org без branch
        # protection не должен ронять весь cron.
        api = InstallationAPI(current=GitHubError(403, "Upgrade to GitHub Pro", "/x"))
        m = manifest()
        m["discover_repositories"] = True
        changed = apply.apply_protection(api, m)
        self.assertEqual(changed, 0)
        self.assertEqual(api.puts, [])

    def test_put_error_explicit_repo_fails_closed(self) -> None:
        m = manifest("acme/repo")
        desired = apply.protection_body(m["repositories"][0])
        api = FakeAPI(current=None, put_error=GitHubError(422, "Branch not found", "/x"))
        with self.assertRaises(apply.ProtectionError) as ctx:
            apply.apply_protection(api, m)
        self.assertIn("acme/repo: HTTP 422", str(ctx.exception))
        # Защита не удаляется и не ослабляется: PUT был ровно с desired body.
        self.assertEqual(len(api.puts), 1)
        self.assertEqual(api.puts[0][1], desired)

    def test_put_error_discovered_repo_is_skipped(self) -> None:
        # Пустой discovery-репо без ветки: PUT падает, но cron продолжается.
        api = InstallationAPI(
            repos=("acme/empty-repo",),
            current=None,
            put_error=GitHubError(422, "Branch not found", "/x"),
        )
        m = manifest()
        m["discover_repositories"] = True
        self.assertEqual(apply.apply_protection(api, m), 0)

    def test_multiple_explicit_failures_are_all_reported(self) -> None:
        api = FakeAPI(current=GitHubError(403, "nope", "/x"))
        with self.assertRaises(apply.ProtectionError) as ctx:
            apply.apply_protection(api, manifest("acme/one", "acme/two"))
        self.assertEqual(ctx.exception.failures, ["acme/one: HTTP 403", "acme/two: HTTP 403"])


class ProtectionResilienceTest(unittest.TestCase):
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

    def test_success_path_is_idempotent(self) -> None:
        m = manifest("acme/repo")
        desired = apply.protection_body(m["repositories"][0])

        first = FakeAPI(current=None)
        self.assertEqual(apply.apply_protection(first, m), 1)
        self.assertEqual(len(first.puts), 1)

        # Второй прогон видит уже применённую защиту и не делает PUT.
        second = FakeAPI(current=desired)
        self.assertEqual(apply.apply_protection(second, m), 0)
        self.assertEqual(second.puts, [])


class DiscoveryExclusionsTest(unittest.TestCase):
    def test_exclude_prefixes_skip_smoke_repos(self) -> None:
        api = InstallationAPI(repos=("acme/harness-test-20261204", "acme/task-42"))
        m = manifest("acme/core")
        m["discover_repositories"] = True
        m["exclude_prefixes"] = ["harness-test-"]
        entries = apply.discovered_entries(api, m)
        self.assertEqual([e["repo"] for e in entries], ["acme/task-42"])

    def test_exclude_repositories_are_not_touched(self) -> None:
        api = InstallationAPI(repos=("acme/excluded", "acme/other"), current=None)
        m = manifest()
        m["discover_repositories"] = True
        m["exclude_repositories"] = ["acme/excluded"]

        apply.apply_protection(api, m)

        self.assertTrue(api.gets)
        self.assertFalse([path for path in api.gets if "acme/excluded" in path])


class MainExitCodeTest(unittest.TestCase):
    def _run(self, api: FakeAPI, data: dict) -> tuple[int, str, str]:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.yml"
            path.write_text(yaml.safe_dump(data), encoding="utf-8")
            stdout = io.StringIO()
            stderr = io.StringIO()
            with (
                mock.patch.object(apply, "GitHub", return_value=api),
                contextlib.redirect_stdout(stdout),
                contextlib.redirect_stderr(stderr),
            ):
                rc = apply.main(["--manifest", str(path)])
        return rc, stdout.getvalue(), stderr.getvalue()

    def test_main_fails_nonzero_on_explicit_repo_403_without_token(self) -> None:
        api = FakeAPI(
            current=GitHubError(403, "Upgrade to GitHub Pro", "/x"),
            token="super-secret-token",
        )
        rc, stdout, stderr = self._run(api, manifest("acme/private-repo"))
        self.assertEqual(rc, 1)
        self.assertIn("acme/private-repo: HTTP 403", stderr)
        self.assertNotIn("super-secret-token", stdout + stderr)

    def test_main_fails_nonzero_on_put_error(self) -> None:
        api = FakeAPI(current=None, put_error=GitHubError(500, "boom", "/x"))
        rc, _stdout, stderr = self._run(api, manifest("acme/repo"))
        self.assertEqual(rc, 1)
        self.assertIn("acme/repo: HTTP 500", stderr)

    def test_main_succeeds_when_protection_applied(self) -> None:
        api = FakeAPI(current=None)
        rc, _stdout, stderr = self._run(api, manifest("acme/repo"))
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, "")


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

    def test_repository_entries_explicitly_target_main(self) -> None:
        # apply.py по умолчанию берёт main, но явный branch в манифесте
        # ловит опечатку: иначе защита молча уедет не на ту ветку.
        for entry in self.settings["repositories"]:
            self.assertEqual(
                entry.get("branch"),
                "main",
                f"settings.yml: {entry.get('repo')}: branch должен быть явно main",
            )

    def test_exclude_repositories_is_empty(self) -> None:
        # Пусто намеренно: исключение репо из-под защиты -- осознанное
        # решение, добавление в exclude должно ломать этот пин.
        self.assertEqual(self.settings.get("exclude_repositories") or [], [])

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


class BoundedManifestReadTest(unittest.TestCase):
    """settings.yml читается с лимитом harness_config.MAX_FILE_BYTES."""

    TEXT = (
        "version: 1\nowner: acme\ntask_repo: acme/core\ntask_label: task\n"
        "repositories: []\ntargets: {}\n"
    )

    def test_oversized_manifest_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.yml"
            path.write_text(
                self.TEXT + "#" * apply.MAX_CONFIG_FILE_BYTES + "\n",
                encoding="utf-8",
            )
            with self.assertRaises(OSError) as ctx:
                apply.load_manifest(path)
        self.assertIn("too large", str(ctx.exception))

    def test_at_limit_manifest_is_identical(self) -> None:
        head = self.TEXT + "# "
        pad = apply.MAX_CONFIG_FILE_BYTES - len(head.encode()) - 1
        text = head + "x" * pad + "\n"
        self.assertEqual(len(text.encode()), apply.MAX_CONFIG_FILE_BYTES)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.yml"
            path.write_text(text, encoding="utf-8")
            self.assertEqual(apply.load_manifest(path), yaml.safe_load(self.TEXT))

    def test_symlink_config_followed(self) -> None:
        # settings.yml — оператор-локальный доверенный конфиг из checkout'а,
        # symlink-follow допустим (как у остальных config-read сайтов).
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real.yml"
            real.write_text(self.TEXT, encoding="utf-8")
            link = Path(tmp) / "settings.yml"
            link.symlink_to(real)
            self.assertEqual(apply.load_manifest(link), yaml.safe_load(self.TEXT))


if __name__ == "__main__":
    unittest.main()
