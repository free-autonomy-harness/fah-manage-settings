"""Тесты CLI repo_bootstrap: разбор аргументов и сборка плана — без сети.

Библиотека core (repo_new) не нужна: run_test/run_create принимают модуль
параметром, поэтому в тестах подставляется фейк с тем же контрактом.
Реальный repo_new подключается в LoadModuleTest — только если core лежит
рядом (../core/scripts), иначе тест пропускается.
"""
from __future__ import annotations

import base64
import io
import json
import os
import re
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import repo_bootstrap as rb  # noqa: E402

CORE_SCRIPTS = ROOT.parent / "core" / "scripts"
CORE_PRESENT = (CORE_SCRIPTS / "repo_new.py").is_file()
WORKFLOW = ROOT / ".github" / "workflows" / "repo-new.yml"


# ------------------------------------------------------------------ fakes
class FakeRepoNew(types.SimpleNamespace):
    """Модуль-двойка core: помнит, какой issue_repo/template передан в план."""

    @property
    def issue_repo_seen(self) -> str:
        return str(self.holder.get("issue_repo") or "")

    @property
    def template_seen(self) -> str:
        return str(self.holder.get("template") or "")

    @staticmethod
    def _reconcile_first_issue(gh, issue):
        """Контракт core: первая bootstrap-task создаётся идемпотентно."""
        if not issue:
            return "skipped", {}
        payload = gh.create_issue(
            str(issue.get("repo") or ""),
            str(issue.get("title") or ""),
            str(issue.get("body") or ""),
            labels=issue.get("labels") or [],
        )
        return "created", {"number": int(payload.get("number") or 0)}


def fake_repo_new() -> FakeRepoNew:
    """Подменённый scripts/repo_new.py: тот же контракт, сети нет."""
    labels = [
        {"name": "harness:task", "color": "1D76DB", "description": "задача"},
        {"name": "harness:backlog", "color": "D4C5F9", "description": "очередь"},
        {"name": "harness:active", "color": "FBCA04", "description": "в работе"},
    ]
    variables = [{"name": "HARNESS_TARGET", "value": "{alias}"}]
    holder: dict = {}

    def validate_repo_name(name: str) -> str:
        cleaned = str(name or "").strip()
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,38}", cleaned):
            raise ValueError(f"invalid repo name {name!r}")
        return cleaned

    def plan_repo_bootstrap(
        name: str,
        *,
        org: str,
        alias: str,
        template: str = "vite",
        issue_repo: str = "",
    ) -> dict:
        holder["template"] = template
        if template == "leaf":
            # Служебный лист: public + auto_init + Pages «Deploy from a
            # branch»; без issue, лейблов и variables.
            return {
                "name": name,
                "full_name": f"{org}/{name}",
                "org": org,
                "alias": alias or name,
                "template": "leaf",
                "issue_repo": "",
                "steps": [
                    {
                        "id": "create_repo",
                        "summary": "Создать репозиторий (public, auto_init)",
                        "repo": f"{org}/{name}",
                        "description": "leaf description",
                        "private": False,
                        "auto_init": True,
                    },
                    {
                        "id": "pages_branch",
                        "summary": "Pages: Deploy from a branch",
                        "repo": f"{org}/{name}",
                        "source": {"branch": "main", "path": "/"},
                    },
                ],
                "labels": [],
                "variables": [],
                "first_issue": {},
                "initial_commit": {},
            }
        description = f"desc {alias} {template}"
        # Как в core: очередь задач — core, target-репо только код/PR/SPEC.
        issue_repo = issue_repo or f"{org}/fah-core"
        holder["issue_repo"] = issue_repo
        first_issue = {
            "repo": issue_repo,
            "title": f"[{alias}] Bootstrap {org}/{name}: репозиторий к работе",
            "body": "B",
            "labels": ["harness:task", f"target:{alias}"],
        }
        initial_commit = {
            "path": "README.md",
            "content": (
                f"# {name}\n\nTarget-репозиторий harness; задачи и надзор — "
                f"в `fah-core` (target:{alias}).\n"
            ),
            "message": f"bootstrap: initial commit for target {name}",
        }
        return {
            "name": name,
            "full_name": f"{org}/{name}",
            "org": org,
            "alias": alias,
            "template": template,
            "issue_repo": issue_repo,
            "steps": [
                {
                    "id": "create_repo",
                    "summary": "Создать репозиторий",
                    "repo": f"{org}/{name}",
                    "description": description,
                    "private": False,
                },
                {"id": "settings", "summary": "s", "settings": {"has_wiki": False}},
                {
                    "id": "initial_commit",
                    "summary": "Initial commit (README.md) — default-ветка",
                    **initial_commit,
                },
                {"id": "labels", "summary": "l", "labels": [dict(x) for x in labels]},
                {
                    "id": "variables",
                    "summary": "v",
                    "variables": [
                        {**x, "value": x["value"].format(alias=alias)}
                        for x in variables
                    ],
                },
                {"id": "first_issue", "summary": "i", **first_issue},
            ],
            "labels": [dict(x) for x in labels],
            "variables": [
                {**x, "value": x["value"].format(alias=alias)} for x in variables
            ],
            "first_issue": dict(first_issue),
            "initial_commit": dict(initial_commit),
        }

    def pages_homepage(org, name):
        # Зеркало core.pages_homepage (canonical fixture ниже в файле):
        # URL по ИМЕНИ репо; пустой owner → "" (URL не выдумываем).
        repo_name = validate_repo_name(name)
        owner = str(org or "").strip()
        if not owner:
            return ""
        return f"https://{owner}.github.io/{repo_name}/"

    def create_initial_commit(gh, full_name: str, step: dict) -> str:
        # Тот же контракт, что у core: Contents API PUT на default-ветке.
        repo = gh.get_repo(full_name) or {}
        branch = str(repo.get("default_branch") or "main")
        gh.request(
            "PUT",
            f"/repos/{full_name}/contents/{step['path']}",
            {
                "message": step["message"],
                "content": base64.b64encode(
                    step["content"].encode("utf-8")
                ).decode("ascii"),
                "branch": branch,
            },
        )
        return "created"

    return FakeRepoNew(
        validate_repo_name=validate_repo_name,
        plan_repo_bootstrap=plan_repo_bootstrap,
        create_initial_commit=create_initial_commit,
        pages_homepage=pages_homepage,
        LABELS=[dict(x) for x in labels],
        GitHub=FakeGH,
        holder=holder,
        TEMPLATE_LEAF="leaf",
    )


class FakeRepoError(RuntimeError):
    """Ошибка GitHub API-двойки: статус/тело как у core.RepoError."""

    def __init__(self, message: str, *, status: int = 0, body: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.body = body


class FakeGH:
    """GitHub-клиент-двойка: только запись вызовов, сети нет."""

    def __init__(self, token: str | None = None) -> None:
        self.token = token
        self.calls: list[tuple] = []
        self.auto_inits: list[bool] = []
        self.homepages: list[str] = []
        # Идемпотентный exists-режим: имя → ошибка create_repo, payload
        # существующего репо и его ветки.
        self.create_errors: dict[str, Exception] = {}
        self.existing: dict[str, dict] = {}
        self.branches: dict[str, list] = {}
        # Двойка issue для give-up гарда (mode=create, --issue).
        self.issue_labels: list[str] = []
        self.issue_error: Exception | None = None
        self.issue_payload: dict | None = None
        # ensure_homepage: имитация ошибки API (например 500 на PATCH).
        self.homepage_error: Exception | None = None

    def create_repo(
        self, name, *, description="", private=False, org="", auto_init=False,
        homepage="",
    ):
        error = self.create_errors.get(name)
        if error is not None:
            self.calls.append(("create_repo", name, description, private, org))
            raise error
        self.calls.append(("create_repo", name, description, private, org))
        self.auto_inits.append(auto_init)
        self.homepages.append(homepage)
        return {"full_name": f"{org}/{name}"}

    def enable_pages_from_branch(self, full_name, branch="main", path="/"):
        self.calls.append(("pages", full_name, branch, path))
        return "created"

    def get_repo(self, full_name):
        self.calls.append(("get_repo", full_name))
        if full_name in self.existing:
            return dict(self.existing[full_name])
        return {"default_branch": "main"}

    def get(self, path):
        self.calls.append(("get", path))
        issue_match = re.match(r"^/repos/([^/]+/[^/]+)/issues/(\d+)$", path)
        if issue_match:
            if self.issue_error is not None:
                raise self.issue_error
            if self.issue_payload is not None:
                return dict(self.issue_payload)
            return {
                "number": int(issue_match.group(2)),
                "state": "open",
                "labels": [{"name": name} for name in self.issue_labels],
            }
        match = re.match(r"^/repos/([^/]+/[^/]+)/branches", path)
        if match:
            return list(self.branches.get(match.group(1), []))
        return {}

    def ensure_label(self, full_name, name, color, description=""):
        self.calls.append(("label", full_name, name, color))
        return "created"

    def put_repo_variable(self, full_name, name, value):
        self.calls.append(("variable", full_name, name, value))
        return "created"

    def list_open_issues(self, full_name, labels=None):
        self.calls.append(("list_open_issues", full_name, list(labels or [])))
        return []

    def close_issue(self, full_name, number, comment=""):
        self.calls.append(("close_issue", full_name, number, comment))
        return True

    def create_issue(self, full_name, title, body, labels=None):
        self.calls.append(("issue", full_name, title, list(labels or [])))
        return {"number": 7}

    def ensure_homepage(self, full_name, homepage):
        # Зеркало core.GitHub.ensure_homepage: чтение → сравнение с точностью
        # до завершающего `/` → PATCH только при расхождении; ошибки наружу.
        self.calls.append(("ensure_homepage", full_name, homepage))
        if self.homepage_error is not None:
            raise self.homepage_error
        expected = str(homepage or "").strip()
        if not expected:
            raise FakeRepoError(
                "ensure_homepage: пустой homepage", status=0, body=""
            )
        current = str((self.get_repo(full_name) or {}).get("homepage") or "").strip()
        if current.rstrip("/") == expected.rstrip("/"):
            return "exists"
        self.patch(f"/repos/{full_name}", {"homepage": expected})
        return "updated"

    def patch(self, path, data):
        self.calls.append(("settings", path, tuple(sorted(data))))

    def request(self, method, path, data=None):
        # DELETE — удаление репо (mode=test/delete); прочее — Contents API
        # и другие прямые запросы: пишем как ("put", method, path, data).
        if method == "DELETE":
            self.calls.append(("delete", method, path))
        else:
            self.calls.append(("put", method, path, data))
        return None


def run_mode(mode: str, gh, rn, *extra: str) -> dict:
    args = rb.parse_args(["--mode", mode, "--org", "acme", *extra])
    state: dict = {}
    if mode == "test":
        return rb.run_test(args, gh, rn, state)
    if mode == "delete":
        return rb.run_delete(args, gh, rn, state)
    return rb.run_create(args, gh, rn, state)


# ------------------------------------------------------------------ tests
class ParseArgsTest(unittest.TestCase):
    def test_defaults(self) -> None:
        args = rb.parse_args(["--mode", "test"])
        self.assertEqual(args.core_scripts, "core-checkout/scripts")
        self.assertEqual(args.out, "bootstrap-result.json")
        self.assertEqual(args.private, "false")
        self.assertEqual(args.template, "")  # #228: без implicit default
        self.assertEqual((args.name, args.alias, args.description, args.org), ("",) * 4)

    def test_create_mode_full_roundtrip(self) -> None:
        args = rb.parse_args([
            "--mode", "create",
            "--name", "task-42-vite",
            "--alias", "task-42",
            "--description", "Дескрипшн задачи",
            "--template", "vite",
            "--private", "true",
            "--org", "acme",
        ])
        self.assertEqual(args.mode, "create")
        self.assertEqual((args.name, args.alias, args.org),
                         ("task-42-vite", "task-42", "acme"))
        self.assertEqual(args.private, "true")

    def test_mode_is_required(self) -> None:
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                rb.parse_args([])
    def test_unknown_mode_rejected(self) -> None:
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                rb.parse_args(["--mode", "smoke"])

    def test_library_import_is_lazy(self) -> None:
        # repo_new подключается только в load_repo_module, чтобы CLI (и этот
        # набор тестов) работал там, где checkoutа core нет.
        self.assertNotIn("repo_new", vars(rb))


class ParsePrivateTest(unittest.TestCase):
    def test_truthy_values(self) -> None:
        for value in ("true", "TRUE", "1", "yes", "on"):
            self.assertIs(rb.parse_private(value), True, value)

    def test_falsy_values(self) -> None:
        for value in ("false", "", "0", "no", "off"):
            self.assertIs(rb.parse_private(value), False, value)

    def test_garbage_rejected(self) -> None:
        with self.assertRaises(rb.BootstrapError):
            rb.parse_private("maybe")


class LoadModuleTest(unittest.TestCase):
    def test_missing_core_gives_clear_error(self) -> None:
        with self.assertRaisesRegex(rb.BootstrapError, "repo_new.py"):
            rb.load_repo_module("/nonexistent/nope")

    @unittest.skipUnless(CORE_PRESENT, f"нет {CORE_SCRIPTS}")
    def test_loads_real_core_library(self) -> None:
        rn = rb.load_repo_module(CORE_SCRIPTS)
        self.assertTrue(hasattr(rn, "plan_repo_bootstrap"))
        self.assertTrue(hasattr(rn, "GitHub"))
        self.assertEqual(rn.validate_repo_name("ok-name"), "ok-name")
        with self.assertRaises(rn.RepoError):
            rn.validate_repo_name("Bad Name")


class RunTestModeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.gh = FakeGH()
        self.result = run_mode("test", self.gh, fake_repo_new())

    def test_checklist_shape(self) -> None:
        self.assertEqual(
            self.result,
            {
                "created": True,
                "labels": ["harness:task", "harness:backlog", "harness:active"],
                "variable": True,
                "issue": 7,
                "deleted": True,
                "repo": self.result["repo"],
            },
        )

    def test_repo_name_is_private_harness_test_with_utc_stamp(self) -> None:
        full_name = self.result["repo"]
        self.assertRegex(
            full_name, r"^acme/harness-test-\d{8}-\d{6}$"
        )
        create_call = self.gh.calls[0]
        self.assertEqual(create_call[0], "create_repo")
        self.assertIs(create_call[3], True)  # private

    def test_variable_is_harness_target_of_created_repo(self) -> None:
        variable = next(c for c in self.gh.calls if c[0] == "variable")
        self.assertEqual(variable[2], "HARNESS_TARGET")
        self.assertEqual(variable[3], self.result["repo"])

    def test_issue_created_before_delete(self) -> None:
        kinds = [c[0] for c in self.gh.calls]
        self.assertEqual(kinds[0], "create_repo")
        self.assertEqual(kinds[-1], "delete")
        self.assertLess(kinds.index("issue"), kinds.index("delete"))

    def test_delete_uses_delete_method_on_repo_url(self) -> None:
        delete = self.gh.calls[-1]
        self.assertEqual(delete[0], "delete")
        self.assertEqual(delete[1], "DELETE")
        self.assertEqual(delete[2], f"/repos/{self.result['repo']}")

    def test_issue_title_is_smoke_test(self) -> None:
        issue = next(c for c in self.gh.calls if c[0] == "issue")
        self.assertEqual(issue[2], "Harness: тест создания репо")

    def test_smoke_issue_stays_in_temporary_repo(self) -> None:
        # Режим test не меняем: временный issue создаётся в самом временном
        # репо (он удаляется тем же запуском), а не в core.
        issue = next(c for c in self.gh.calls if c[0] == "issue")
        self.assertEqual(issue[1], self.result["repo"])
        self.assertNotEqual(issue[1], "acme/fah-core")


class RunCreateModeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.gh = FakeGH()
        self.rn = fake_repo_new()

    def test_result_shape_with_plan_steps(self) -> None:
        result = run_mode(
            "create", self.gh, self.rn,
            "--name", "app-vite", "--alias", "vite-app",
            "--template", "vite"
        )
        self.assertEqual(result["repo"], "acme/app-vite")
        self.assertEqual(result["repo_status"], "created")
        self.assertEqual(result["issue"], 7)
        self.assertEqual(
            result["plan_steps"],
            [
                "create_repo",
                "settings",
                "initial_commit",
                "labels",
                "variables",
                "first_issue",
            ],
        )
        self.assertEqual(result["initial_commit"], "created")

    def test_fresh_create_marks_repo_created(self) -> None:
        # Обычное создание не задето exists-режимом: status created, никаких
        # homepage-PATCH (homepage ушёл в create_repo) и есть initial_commit.
        result = run_mode("create", self.gh, self.rn,
                          "--name", "app-vite", "--alias", "vite-app",
                          "--template", "vite"
        )
        self.assertEqual(result["repo_status"], "created")
        self.assertNotIn("homepage", result)
        self.assertEqual(result["initial_commit"], "created")
        homepage_patches = [
            c for c in self.gh.calls
            if c[0] == "settings" and c[1] == "/repos/acme/app-vite"
            and c[2] == ("homepage",)
        ]
        self.assertFalse(homepage_patches)

    def test_labels_and_variables_applied_from_plan(self) -> None:
        run_mode("create", self.gh, self.rn,
                 "--name", "app-vite", "--alias", "vite-app",
                 "--template", "vite"
        )
        labels = [c for c in self.gh.calls if c[0] == "label"]
        variables = [c for c in self.gh.calls if c[0] == "variable"]
        self.assertEqual([c[2] for c in labels],
                         [x["name"] for x in self.rn.LABELS])
        self.assertEqual([(c[2], c[3]) for c in variables],
                         [("HARNESS_TARGET", "vite-app")])

    def test_settings_and_issue_applied(self) -> None:
        run_mode("create", self.gh, self.rn,
                 "--name", "app-vite", "--alias", "vite-app",
                 "--template", "vite"
        )
        settings = [c for c in self.gh.calls if c[0] == "settings"]
        self.assertEqual(settings, [("settings", "/repos/acme/app-vite",
                                     ("has_wiki",))])
        issue = next(c for c in self.gh.calls if c[0] == "issue")
        # issue создан с лейблами из плана
        self.assertEqual(issue[3], ["harness:task", "target:vite-app"])

    def test_issue_created_in_core_not_in_target_repo(self) -> None:
        # Живой баг A5: задача в target-репо осиротела — dispatch читает только
        # core. Значит issue должен уйти в <org>/fah-core, а не в app-vite.
        run_mode("create", self.gh, self.rn,
                 "--name", "app-vite", "--alias", "vite-app",
                 "--template", "vite"
        )
        issues = [c for c in self.gh.calls if c[0] == "issue"]
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0][1], "acme/fah-core")
        self.assertNotEqual(issues[0][1], "acme/app-vite")
        self.assertIn("target:vite-app", issues[0][3])
        self.assertIn("harness:task", issues[0][3])

    def test_target_repo_gets_code_labels_variables_but_no_issue(self) -> None:
        # Регрессия на живой баг: target-репо наполняется (лейблы, variables),
        # но bootstrap issue в нём не создаётся — он живёт в core.
        run_mode("create", self.gh, self.rn,
                 "--name", "app-vite", "--alias", "vite-app",
                 "--template", "vite"
        )
        self.assertEqual(
            self.gh.calls[0],
            ("create_repo", "app-vite", "desc vite-app vite", False, "acme"),
        )
        labels = [c for c in self.gh.calls if c[0] == "label"]
        self.assertTrue(labels)
        self.assertTrue(all(c[1] == "acme/app-vite" for c in labels))
        variables = [c for c in self.gh.calls if c[0] == "variable"]
        self.assertTrue(variables)
        self.assertTrue(all(c[1] == "acme/app-vite" for c in variables))
        self.assertFalse(
            [c for c in self.gh.calls
             if c[0] == "issue" and c[1] == "acme/app-vite"]
        )

    def test_repo_is_not_deleted(self) -> None:
        run_mode("create", self.gh, self.rn,
                 "--name", "app-vite", "--alias", "vite-app",
                 "--template", "vite"
        )
        self.assertFalse([c for c in self.gh.calls if c[0] == "delete"])

    def test_plan_is_printed_to_stderr(self) -> None:
        captured = io.StringIO()
        with redirect_stderr(captured):
            run_mode("create", self.gh, self.rn,
                     "--name", "app-vite", "--alias", "vite-app",
                     "--template", "vite"
        )
        log = captured.getvalue()
        self.assertIn("bootstrap plan", log)
        self.assertIn("create_repo", log)
        self.assertIn("acme/app-vite", log)

    def test_user_description_wins(self) -> None:
        run_mode("create", self.gh, self.rn,
                 "--name", "app-vite", "--alias", "t", "--description", "моя задача",
                 "--template", "vite"
        )
        self.assertEqual(self.gh.calls[0][2], "моя задача")

    def test_empty_description_falls_back_to_plan(self) -> None:
        run_mode("create", self.gh, self.rn,
                 "--name", "app-vite", "--alias", "vite-app",
                 "--template", "vite"
        )
        self.assertEqual(self.gh.calls[0][2], "desc vite-app vite")

    def test_private_flag_parsed(self) -> None:
        run_mode("create", self.gh, self.rn,
                 "--name", "app-vite", "--alias", "t", "--private", "true",
                 "--template", "vite"
        )
        self.assertIs(self.gh.calls[0][3], True)

    def test_missing_name_rejected(self) -> None:
        with self.assertRaisesRegex(rb.BootstrapError, "--name"):
            run_mode("create", self.gh, self.rn, "--alias", "t", "--template", "vite")

    def test_missing_template_rejected_before_mutations(self) -> None:
        # #228: implicit default vite убран — create без --template падает
        # ДО плана и любых GitHub-мутаций.
        with self.assertRaisesRegex(rb.BootstrapError, "--template"):
            run_mode("create", self.gh, self.rn,
                     "--name", "app-vite", "--alias", "t")
        self.assertEqual(self.gh.calls, [])

    def test_unknown_template_rejected_before_mutations(self) -> None:
        # #228: unknown шаблон (не vite/leaf) — fail-closed, ноль мутаций.
        with self.assertRaisesRegex(rb.BootstrapError, "получено 'app'"):
            run_mode("create", self.gh, self.rn,
                     "--name", "app-vite", "--alias", "t", "--template", "app")
        self.assertEqual(self.gh.calls, [])

    def test_explicit_vite_unchanged(self) -> None:
        # Явный vite — прежний target-план (issue в core, лейблы/variables).
        result = run_mode("create", self.gh, self.rn,
                          "--name", "app-vite", "--alias", "t",
                          "--template", "vite")
        self.assertEqual(result["repo_status"], "created")
        self.assertTrue([c for c in self.gh.calls if c[0] == "label"])

    def test_explicit_leaf_unchanged(self) -> None:
        # Явный leaf — прежний лист-план: public + Pages, без issue.
        result = run_mode("create", self.gh, self.rn,
                          "--name", "fah-chronicle",
                          "--template", "leaf")
        self.assertEqual(result["repo_status"], "created")
        self.assertTrue([c for c in self.gh.calls if c[0] == "pages"])
        self.assertFalse([c for c in self.gh.calls if c[0] == "issue"])

    def test_missing_alias_rejected(self) -> None:
        with self.assertRaisesRegex(rb.BootstrapError, "--alias"):
            run_mode("create", self.gh, self.rn, "--name", "app-vite", "--template", "vite")

    def test_invalid_name_rejected_by_library(self) -> None:
        with self.assertRaises(ValueError):
            run_mode("create", self.gh, self.rn,
                     "--name", "Bad Name", "--alias", "t",
                     "--template", "vite"
        )

    def test_issue_repo_is_core_of_same_org(self) -> None:
        run_mode("create", self.gh, self.rn,
                 "--name", "app-vite", "--alias", "vite-app",
                 "--template", "vite"
        )
        self.assertEqual(self.rn.issue_repo_seen, "acme/fah-core")

    def test_outdated_core_without_issue_repo_is_rejected(self) -> None:
        # Старый checkout core не умеет issue_repo: без проверки он вернул бы
        # баг «задача создана в target-репо» молча.
        old = fake_repo_new()

        def legacy_plan(name: str, *, org: str, alias: str, template: str = "vite"):
            return fake_repo_new().plan_repo_bootstrap(
                name, org=org, alias=alias, template=template
            )

        old.plan_repo_bootstrap = legacy_plan
        with self.assertRaisesRegex(rb.BootstrapError, "issue_repo"):
            run_mode("create", self.gh, old,
                     "--name", "app-vite", "--alias", "vite-app",
                     "--template", "vite"
        )
        self.assertFalse([c for c in self.gh.calls if c[0] == "create_repo"])

    def test_outdated_core_without_initial_commit_is_rejected(self) -> None:
        # Живой баг A5: старый checkout core без create_initial_commit
        # оставлял репо пустым — protection и Pages получали 404 «Branch
        # not found». Падаем с понятной ошибкой до создания репо.
        old = fake_repo_new()
        del old.create_initial_commit
        with self.assertRaisesRegex(rb.BootstrapError, "initial_commit"):
            run_mode("create", self.gh, old,
                     "--name", "app-vite", "--alias", "vite-app",
                     "--template", "vite"
        )
        self.assertFalse([c for c in self.gh.calls if c[0] == "create_repo"])

    def test_plan_without_initial_commit_step_is_rejected(self) -> None:
        # Ядро умеет функцию, но план старый (без шага) — тоже fail-closed.
        old = fake_repo_new()
        original = old.plan_repo_bootstrap

        def plan_without_step(name: str, **kwargs):
            plan = dict(original(name, **kwargs))
            plan["steps"] = [
                s for s in plan["steps"] if s["id"] != "initial_commit"
            ]
            return plan

        old.plan_repo_bootstrap = plan_without_step
        with self.assertRaisesRegex(rb.BootstrapError, "initial_commit"):
            run_mode("create", self.gh, old,
                     "--name", "app-vite", "--alias", "vite-app",
                     "--template", "vite"
        )
        self.assertFalse([c for c in self.gh.calls if c[0] == "create_repo"])


class LeafTemplateTest(unittest.TestCase):
    """template=leaf: служебный лист — public + auto_init + Pages, без issue."""

    def setUp(self) -> None:
        self.gh = FakeGH()
        self.rn = fake_repo_new()

    def run_leaf(self, *extra: str) -> dict:
        return run_mode(
            "create",
            self.gh,
            self.rn,
            "--name",
            "fah-chronicle",
            "--template",
            "leaf",
            *extra,
        )

    def test_template_is_passed_to_core_plan(self) -> None:
        self.run_leaf("--alias", "chronicle")
        self.assertEqual(self.rn.template_seen, "leaf")

    def test_plan_steps_are_create_repo_and_pages(self) -> None:
        result = self.run_leaf("--alias", "chronicle")
        self.assertEqual(result["plan_steps"], ["create_repo", "pages_branch"])

    def test_repo_created_public_with_auto_init(self) -> None:
        self.run_leaf("--alias", "chronicle")
        create = self.gh.calls[0]
        self.assertEqual(create[0], "create_repo")
        self.assertIs(create[3], False)  # private=False — лист публичный
        self.assertEqual(self.gh.auto_inits, [True])

    def test_private_flag_is_ignored_for_leaf(self) -> None:
        # Лист публичный по плану: --private не должен делать его приватным.
        self.run_leaf("--alias", "chronicle", "--private", "true")
        self.assertIs(self.gh.calls[0][3], False)

    def test_pages_branch_applied_with_main_root(self) -> None:
        self.run_leaf("--alias", "chronicle")
        pages = [c for c in self.gh.calls if c[0] == "pages"]
        self.assertEqual(pages, [("pages", "acme/fah-chronicle", "main", "/")])

    def test_no_labels_variables_or_issue(self) -> None:
        # У листа нет очереди задач: ни лейблов, ни variables, ни issue.
        result = self.run_leaf("--alias", "chronicle")
        self.assertFalse(
            [c for c in self.gh.calls if c[0] in ("label", "variable", "issue")]
        )
        self.assertEqual(result["issue"], 0)
        self.assertEqual(result["issue_repo"], "")

    def test_no_initial_commit_put_for_leaf(self) -> None:
        # default-ветку создаёт сам GitHub (auto_init) — README через
        # Contents API не кладём.
        result = self.run_leaf("--alias", "chronicle")
        self.assertFalse([c for c in self.gh.calls if c[0] == "put"])
        self.assertIsNone(result["initial_commit"])

    def test_alias_is_optional_for_leaf(self) -> None:
        result = self.run_leaf()
        self.assertEqual(result["repo"], "acme/fah-chronicle")

    def test_missing_alias_still_rejected_for_vite(self) -> None:
        with self.assertRaisesRegex(rb.BootstrapError, "--alias"):
            run_mode("create", self.gh, self.rn, "--name", "app-vite", "--template", "vite")

    def test_old_core_without_leaf_template_is_rejected(self) -> None:
        # Старый checkout core не знает шаблона leaf: без проверки создался
        # бы target-репо (с issue и лейблами) вместо листа.
        old = fake_repo_new()
        del old.TEMPLATE_LEAF
        with self.assertRaisesRegex(rb.BootstrapError, "leaf"):
            self.run_leaf_with(old, "--alias", "chronicle")
        self.assertFalse([c for c in self.gh.calls if c[0] == "create_repo"])

    def test_old_core_without_pages_method_is_rejected(self) -> None:
        class LegacyGH(FakeGH):
            enable_pages_from_branch = None

        gh = LegacyGH()
        with self.assertRaisesRegex(rb.BootstrapError, "enable_pages_from_branch"):
            run_mode(
                "create",
                gh,
                self.rn,
                "--name",
                "fah-chronicle",
                "--template",
                "leaf",
                "--alias",
                "chronicle",
            )
        self.assertFalse([c for c in gh.calls if c[0] == "create_repo"])

    def run_leaf_with(self, rn, *extra: str) -> dict:
        return run_mode(
            "create",
            self.gh,
            rn,
            "--name",
            "fah-chronicle",
            "--template",
            "leaf",
            *extra,
        )


class InitialCommitApplyTest(unittest.TestCase):
    """initial_commit применяется только в mode=create — до labels/issue."""

    def setUp(self) -> None:
        self.gh = FakeGH()
        self.rn = fake_repo_new()

    def test_create_puts_contents_once_with_base64_message_branch(self) -> None:
        # Регрессия живого бага A5: репо из mode=create был пуст (без ветки
        # main) — protection и Pages получали 404 «Branch not found». Теперь
        # bootstrap кладёт README.md на default-ветку через Contents API.
        run_mode("create", self.gh, self.rn,
                 "--name", "app-vite", "--alias", "vite-app",
                 "--template", "vite"
        )
        puts = [c for c in self.gh.calls if c[0] == "put"]
        self.assertEqual(len(puts), 1)
        _, method, path, payload = puts[0]
        self.assertEqual(method, "PUT")
        self.assertEqual(path, "/repos/acme/app-vite/contents/README.md")
        self.assertEqual(
            payload["message"], "bootstrap: initial commit for target app-vite"
        )
        self.assertEqual(payload["branch"], "main")
        self.assertEqual(
            base64.b64decode(payload["content"]).decode("utf-8"),
            "# app-vite\n\nTarget-репозиторий harness; задачи и надзор — "
            "в `fah-core` (target:vite-app).\n",
        )

    def test_initial_commit_applied_before_labels_variables_issue(self) -> None:
        # К моменту выхода из workflow ветка уже должна существовать.
        run_mode("create", self.gh, self.rn,
                 "--name", "app-vite", "--alias", "vite-app",
                 "--template", "vite"
        )
        kinds = [c[0] for c in self.gh.calls]
        self.assertLess(kinds.index("put"), kinds.index("label"))
        self.assertLess(kinds.index("put"), kinds.index("variable"))
        self.assertLess(kinds.index("put"), kinds.index("issue"))

    def test_create_result_and_state_carry_initial_commit(self) -> None:
        args = rb.parse_args([
            "--mode", "create", "--org", "acme",
            "--name", "app-vite", "--alias", "vite-app",
            "--template", "vite",
        ])
        state: dict = {}
        result = rb.run_create(args, self.gh, self.rn, state)
        self.assertEqual(result["initial_commit"], "created")
        self.assertEqual(state["initial_commit"], "created")

    def test_test_mode_never_puts_contents(self) -> None:
        # mode=test НЕ создаёт README (репо всё равно удаляется).
        run_mode("test", self.gh, fake_repo_new())
        self.assertFalse([c for c in self.gh.calls if c[0] == "put"])
        self.assertFalse(
            [c for c in self.gh.calls if "contents" in str(c)]
        )


@unittest.skipUnless(CORE_PRESENT, f"нет {CORE_SCRIPTS}")
class RealCoreInitialCommitTest(unittest.TestCase):
    """Настоящая библиотека core: контракт плана и идемпотентность."""

    def setUp(self) -> None:
        self.rn = rb.load_repo_module(CORE_SCRIPTS)
        self.plan = self.rn.plan_repo_bootstrap(
            "app-vite", org="acme", alias="vite-app", template="vite"
        )

    def test_real_plan_contains_initial_commit_with_exact_data(self) -> None:
        ids = [s["id"] for s in self.plan["steps"]]
        self.assertEqual(
            ids,
            [
                "create_repo",
                "settings",
                "initial_commit",
                "labels",
                "variables",
                "first_issue",
            ],
        )
        step = next(s for s in self.plan["steps"] if s["id"] == "initial_commit")
        self.assertEqual(step["path"], "README.md")
        self.assertEqual(
            step["content"],
            "# app-vite\n\nTarget-репозиторий harness; задачи и надзор — "
            "в `fah-core` (target:vite-app).\n",
        )
        self.assertEqual(
            step["message"], "bootstrap: initial commit for target app-vite"
        )

    def test_real_first_issue_done_when_is_locally_checkable(self) -> None:
        # Логическая дыра A5: deploy-workflow у нового репо появляется только
        # после первого зелёного PR (доверенный `core / scaffold`), поэтому
        # Done when первого issue — только локальные проверки (npm/build/
        # playwright/lockfile), без «workflow зелёный»/«страница 200».
        body = self.plan["first_issue"]["body"]
        self.assertNotIn("workflow `deploy`", body)
        self.assertNotIn("HTTP 200", body)
        for command in ("npm ci", "npm run typecheck", "npm test", "npm run build"):
            self.assertIn(command, body)
        self.assertIn("@playwright/test", body)
        self.assertIn("lockfile", body)
        self.assertIn(".github/workflows", body)
        self.assertIn("core / scaffold", body)

    def test_real_apply_422_already_exists_is_idempotent_skip(self) -> None:
        gh = FakeGH()

        def already_exists(method, path, data=None):
            raise self.rn.RepoError.api(422, '{"message": "already_exists"}', "u")

        gh.request = already_exists
        applied = rb.apply_plan(gh, self.plan, include_initial_commit=True, rn=self.rn)
        self.assertEqual(applied["initial_commit"], "exists")
        self.assertEqual(applied["issue"], 7)  # bootstrap не упал, идём дальше

    def test_real_apply_create_mode_puts_contents_before_labels(self) -> None:
        gh = FakeGH()
        applied = rb.apply_plan(gh, self.plan, include_initial_commit=True, rn=self.rn)
        self.assertEqual(applied["initial_commit"], "created")
        kinds = [c[0] for c in gh.calls]
        self.assertLess(kinds.index("put"), kinds.index("label"))
        put = next(c for c in gh.calls if c[0] == "put")
        self.assertEqual(put[2], "/repos/acme/app-vite/contents/README.md")

    def test_real_apply_without_initial_commit_flag_skips_put(self) -> None:
        # Дефолт (mode=test и старые вызовы): README не создаётся.
        gh = FakeGH()
        applied = rb.apply_plan(gh, self.plan, rn=self.rn)
        self.assertIsNone(applied["initial_commit"])
        self.assertFalse([c for c in gh.calls if c[0] == "put"])


@unittest.skipUnless(CORE_PRESENT, f"нет {CORE_SCRIPTS}")
class RealCoreRepoExistsTest(unittest.TestCase):
    """Настоящий core.RepoError: 422 exists распознаётся и не роняет run."""

    def setUp(self) -> None:
        self.rn = rb.load_repo_module(CORE_SCRIPTS)

    def test_real_repo_error_422_exists_is_detected(self) -> None:
        exc = self.rn.RepoError.api(
            422,
            '{"message": "Repository creation failed.", "errors": '
            '[{"field": "name", "message": "name already exists on this account"}]}',
            "u",
        )
        self.assertTrue(rb.repo_exists_error(exc))

    def test_real_repo_error_other_422_is_not_exists(self) -> None:
        exc = self.rn.RepoError.api(422, '{"message": "invalid name"}', "u")
        self.assertFalse(rb.repo_exists_error(exc))

    def test_real_core_422_exists_run_create_continues(self) -> None:
        gh = FakeGH()
        gh.create_errors["app-vite"] = self.rn.RepoError.api(
            422,
            '{"message": "Repository creation failed.", "errors": '
            '[{"field": "name", "message": "name already exists on this account"}]}',
            "u",
        )
        gh.existing["acme/app-vite"] = {
            "name": "app-vite",
            "full_name": "acme/app-vite",
            "owner": {"login": "acme"},
            "homepage": "https://acme.github.io/app-vite/",
            "default_branch": "main",
        }
        gh.branches["acme/app-vite"] = [{"name": "main"}]
        args = rb.parse_args([
            "--mode", "create", "--org", "acme",
            "--name", "app-vite", "--alias", "vite-app",
            "--template", "vite",
        ])
        state: dict = {}
        result = rb.run_create(args, gh, self.rn, state)
        self.assertEqual(result["repo_status"], "exists")
        self.assertEqual(result["initial_commit"], "skipped: repo already exists")
        self.assertEqual(result["issue"], 7)
        self.assertEqual(state["repo_status"], "exists")


@unittest.skipUnless(CORE_PRESENT, f"нет {CORE_SCRIPTS}")
class RealCoreLeafTest(unittest.TestCase):
    """Настоящая библиотека core: план leaf применяется без сети."""

    def setUp(self) -> None:
        self.rn = rb.load_repo_module(CORE_SCRIPTS)
        self.plan = self.rn.plan_repo_bootstrap(
            "fah-chronicle", org="acme", alias="chronicle", template="leaf"
        )

    def test_real_leaf_plan_has_two_steps(self) -> None:
        self.assertEqual(
            [s["id"] for s in self.plan["steps"]], ["create_repo", "pages_branch"]
        )

    def test_real_leaf_apply_enables_pages_and_skips_issue(self) -> None:
        gh = FakeGH()
        applied = rb.apply_plan(gh, self.plan)
        self.assertEqual(applied["pages"], "created")
        self.assertEqual(applied["issue"], 0)
        self.assertEqual(applied["issue_repo"], "")
        self.assertFalse([c for c in gh.calls if c[0] == "issue"])
        pages = next(c for c in gh.calls if c[0] == "pages")
        self.assertEqual(pages[1:], ("acme/fah-chronicle", "main", "/"))

    def test_real_core_leaf_run_create_end_to_end(self) -> None:
        # Настоящий план core + CLI manage-settings: репо public с auto_init,
        # Pages из ветки, ни issue, ни лейблов, ни variables.
        gh = FakeGH()
        args = rb.parse_args([
            "--mode", "create",
            "--org", "acme",
            "--name", "fah-chronicle",
            "--template", "leaf",
        ])
        state: dict = {}
        result = rb.run_create(args, gh, self.rn, state)
        self.assertEqual(result["repo"], "acme/fah-chronicle")
        self.assertEqual(result["plan_steps"], ["create_repo", "pages_branch"])
        self.assertEqual(result["pages"], "created")
        self.assertEqual(result["issue"], 0)
        self.assertEqual(result["issue_repo"], "")
        self.assertIs(gh.calls[0][3], False)  # public
        self.assertEqual(gh.auto_inits, [True])
        self.assertFalse(
            [c for c in gh.calls if c[0] in ("label", "variable", "issue", "put")]
        )


class RepoExistsIdempotencyTest(unittest.TestCase):
    """Повторный repo-new: 422 «name already exists» → success, не падение."""

    def setUp(self) -> None:
        self.gh = FakeGH()
        self.rn = fake_repo_new()
        self.full_name = "acme/fah-integrations"
        self.gh.create_errors["fah-integrations"] = FakeRepoError(
            "GitHub API 422: name already exists on this account",
            status=422,
            body=(
                '{"message": "Repository creation failed.", "errors": '
                '[{"resource": "Repository", "field": "name", '
                '"message": "name already exists on this account"}]}'
            ),
        )
        self.gh.existing[self.full_name] = {
            "name": "fah-integrations",
            "full_name": self.full_name,
            "owner": {"login": "acme"},
            "homepage": f"https://acme.github.io/fah-integrations/",
            "default_branch": "main",
        }
        self.gh.branches[self.full_name] = [{"name": "main"}]

    def create(self, *extra: str) -> dict:
        return run_mode(
            "create",
            self.gh,
            self.rn,
            "--name",
            "fah-integrations",
            "--alias",
            "integrations",
            "--template",
            "vite",
            *extra,
        )

    def test_exists_is_success_not_failure(self) -> None:
        result = self.create()
        self.assertEqual(result["repo"], self.full_name)
        self.assertEqual(result["repo_status"], "exists")

    def test_exists_logs_explicit_message(self) -> None:
        err = io.StringIO()
        with redirect_stderr(err):
            self.create()
        self.assertIn(
            "repo already exists, continuing with idempotent settings",
            err.getvalue(),
        )

    def test_exists_continues_idempotent_settings(self) -> None:
        # После 422 идём дальше: settings PATCH, лейблы, variables, issue.
        result = self.create()
        kinds = [c[0] for c in self.gh.calls]
        self.assertIn("settings", kinds)
        self.assertIn("label", kinds)
        self.assertIn("variable", kinds)
        self.assertIn("issue", kinds)
        self.assertEqual(result["issue"], 7)
        self.assertEqual(result["issue_repo"], "acme/fah-core")

    def test_existing_repo_with_branches_never_rewrites_code(self) -> None:
        # README уже есть: Contents API PUT не делаем вовсе (без sha он
        # упал бы 422, с sha затёр бы чужой файл).
        result = self.create()
        self.assertFalse([c for c in self.gh.calls if c[0] == "put"])
        self.assertTrue(result["initial_commit"].startswith("skipped"))
        self.assertIn("repo already exists", result["initial_commit"])

    def test_existing_empty_repo_still_gets_initial_commit(self) -> None:
        # Репо есть, но веток нет (прошлый запуск упал до README): README
        # надо создать, иначе агент не сможет checkoutнуть base SHA.
        self.gh.branches[self.full_name] = []
        result = self.create()
        puts = [c for c in self.gh.calls if c[0] == "put"]
        self.assertEqual(len(puts), 1)
        self.assertEqual(puts[0][2], f"/repos/{self.full_name}/contents/README.md")
        self.assertEqual(result["initial_commit"], "created")

    def test_existing_repo_unknown_branches_is_safe_skip(self) -> None:
        # Ветки проверить не удалось — не рискуем затирать код.
        def boom(path):
            raise FakeRepoError("GitHub API 500", status=500)

        self.gh.get = boom
        result = self.create()
        self.assertFalse([c for c in self.gh.calls if c[0] == "put"])
        self.assertIn("branches unknown", result["initial_commit"])

    def test_homepage_updated_for_existing_repo(self) -> None:
        self.gh.existing[self.full_name]["homepage"] = ""
        result = self.create()
        self.assertEqual(result["homepage"], "updated")
        patch = next(c for c in self.gh.calls if c[0] == "settings")
        self.assertEqual(patch[1], f"/repos/{self.full_name}")
        self.assertEqual(patch[2], ("homepage",))

    def test_homepage_already_set_is_not_rewritten(self) -> None:
        result = self.create()
        self.assertEqual(result["homepage"], "exists")
        self.assertFalse(
            [
                c
                for c in self.gh.calls
                if c[0] == "settings"
                and c[1] == f"/repos/{self.full_name}"
                and c[2] == ("homepage",)
            ]
        )

    def test_other_owner_is_fail_closed(self) -> None:
        self.gh.existing[self.full_name]["owner"] = {"login": "someone-else"}
        with self.assertRaisesRegex(rb.BootstrapError, "fail-closed"):
            self.create()
        self.assertFalse(
            [c for c in self.gh.calls if c[0] in ("label", "variable", "issue")]
        )

    def test_other_repo_name_is_fail_closed(self) -> None:
        self.gh.existing[self.full_name]["name"] = "other-repo"
        with self.assertRaisesRegex(rb.BootstrapError, "fail-closed"):
            self.create()
        self.assertFalse([c for c in self.gh.calls if c[0] == "label"])

    def test_unreadable_repo_is_fail_closed(self) -> None:
        def missing(full_name):
            raise FakeRepoError("GitHub API 404", status=404, body="Not Found")

        self.gh.get_repo = missing
        with self.assertRaisesRegex(rb.BootstrapError, "не читается"):
            self.create()
        self.assertFalse([c for c in self.gh.calls if c[0] == "label"])

    def test_422_that_is_not_name_exists_still_fails(self) -> None:
        self.gh.create_errors["fah-integrations"] = FakeRepoError(
            "GitHub API 422: invalid name", status=422, body='{"message": "invalid"}'
        )
        with self.assertRaises(FakeRepoError):
            self.create()
        self.assertFalse([c for c in self.gh.calls if c[0] == "label"])

    def test_leaf_exists_continues_pages_without_issue(self) -> None:
        result = self.create("--template", "leaf")
        self.assertEqual(result["repo_status"], "exists")
        pages = [c for c in self.gh.calls if c[0] == "pages"]
        self.assertEqual(pages, [("pages", self.full_name, "main", "/")])
        self.assertFalse([c for c in self.gh.calls if c[0] == "issue"])


class ApplyPlanTest(unittest.TestCase):
    """apply_plan: репо задачи — из шага first_issue (`step["repo"]`)."""

    def setUp(self) -> None:
        self.gh = FakeGH()
        self.rn = fake_repo_new()
        self.plan = self.rn.plan_repo_bootstrap(
            "app-vite", org="acme", alias="vite-app", template="vite"
        )

    def test_issue_repo_taken_from_step(self) -> None:
        applied = rb.apply_plan(self.gh, self.plan, rn=self.rn)
        self.assertEqual(applied["issue_repo"], "acme/fah-core")
        issue = next(c for c in self.gh.calls if c[0] == "issue")
        self.assertEqual(issue[1], "acme/fah-core")

    def test_legacy_plan_without_repo_falls_back_to_target(self) -> None:
        # Старые планы (без `repo` в шаге) не ломаются: issue идёт в target.
        legacy = {
            "full_name": "acme/app-vite",
            "labels": [],
            "variables": [],
            "first_issue": {"title": "T", "body": "B", "labels": ["harness:task"]},
            "steps": [
                {"id": "first_issue", "summary": "i",
                 "title": "T", "body": "B", "labels": ["harness:task"]}
            ],
        }
        applied = rb.apply_plan(self.gh, legacy, rn=self.rn)
        self.assertEqual(applied["issue_repo"], "acme/app-vite")
        issue = next(c for c in self.gh.calls if c[0] == "issue")
        self.assertEqual(issue[1], "acme/app-vite")


class RunDeleteModeTest(unittest.TestCase):
    """Чистка сирот: удаление репо по имени (нужно administration: write)."""

    def setUp(self) -> None:
        self.gh = FakeGH()
        self.rn = fake_repo_new()

    def test_delete_calls_delete_on_repo_url(self) -> None:
        result = run_mode("delete", self.gh, self.rn, "--name", "harness-test-old")
        deletes = [c for c in self.gh.calls if c[0] == "delete"]
        self.assertEqual(deletes, [("delete", "DELETE", "/repos/acme/harness-test-old")])
        self.assertEqual(result, {"repo": "acme/harness-test-old", "deleted": True})

    def test_name_with_org_prefix_is_normalized(self) -> None:
        result = run_mode("delete", self.gh, self.rn, "--name", "other-org/repo-x")
        self.assertEqual(result["repo"], "acme/repo-x")
        self.assertIn(
            ("delete", "DELETE", "/repos/acme/repo-x"),
            [c for c in self.gh.calls if c[0] == "delete"],
        )

    def test_missing_name_rejected(self) -> None:
        with self.assertRaises(rb.BootstrapError):
            run_mode("delete", self.gh, self.rn)


class MainTest(unittest.TestCase):
    def run_main(self, argv, token="t0k", fake=None):
        """main с подменённой библиотекой: без сети и без checkoutа core."""
        fake = fake or fake_repo_new()
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"GH_TOKEN": token}), mock.patch.object(
            rb, "load_repo_module", return_value=fake
        ), redirect_stdout(out), redirect_stderr(err):
            code = rb.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_test_mode_prints_and_writes_checklist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_path = str(Path(tmp) / "bootstrap-result.json")
            code, stdout, _ = self.run_main(
                ["--mode", "test", "--org", "acme", "--out", out_path]
            )
            self.assertEqual(code, 0)
            written = json.loads(Path(out_path).read_text(encoding="utf-8"))
        self.assertEqual(written["deleted"], True)
        self.assertEqual(written["created"], True)
        self.assertIn('"deleted": true', stdout)

    def test_create_mode_writes_result(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_path = str(Path(tmp) / "bootstrap-result.json")
            code, _, _ = self.run_main([
                "--mode", "create",
                "--org", "acme",
                "--name", "app-vite",
                "--alias", "vite-app",
                "--template", "vite",
                "--out", out_path,
            ])
            self.assertEqual(code, 0)
            written = json.loads(Path(out_path).read_text(encoding="utf-8"))
        self.assertEqual(written["repo"], "acme/app-vite")
        self.assertEqual(written["repo_status"], "created")
        self.assertEqual(written["plan_steps"][-1], "first_issue")

    def test_exists_mode_keeps_repo_status_in_result(self) -> None:
        gh = FakeGH()
        full_name = "acme/app-vite"
        gh.create_errors["app-vite"] = FakeRepoError(
            "name already exists",
            status=422,
            body='{"message": "name already exists on this account"}',
        )
        gh.existing[full_name] = {
            "name": "app-vite",
            "full_name": full_name,
            "owner": {"login": "acme"},
            "homepage": "https://acme.github.io/app-vite/",
            "default_branch": "main",
        }
        gh.branches[full_name] = [{"name": "main"}]
        fake = fake_repo_new()
        fake.GitHub = lambda token: gh

        with tempfile.TemporaryDirectory() as tmp:
            out_path = str(Path(tmp) / "bootstrap-result.json")
            code, _, _ = self.run_main([
                "--mode", "create",
                "--org", "acme",
                "--name", "app-vite",
                "--alias", "vite-app",
                "--template", "vite",
                "--out", out_path,
            ], fake=fake)
            self.assertEqual(code, 0)
            written = json.loads(Path(out_path).read_text(encoding="utf-8"))
        self.assertEqual(written["repo"], full_name)
        self.assertEqual(written["repo_status"], "exists")

    def test_no_token_is_error_with_nonzero_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_path = str(Path(tmp) / "bootstrap-result.json")
            code, _, err = self.run_main(
                ["--mode", "test", "--org", "acme", "--out", out_path], token=""
            )
            self.assertEqual(code, 1)
            self.assertIn("GH_TOKEN", err)
            written = json.loads(Path(out_path).read_text(encoding="utf-8"))
        self.assertIn("error", written)

    def test_error_state_goes_to_result_file(self) -> None:
        # Репо в смоук-режиме создаётся до падения: partial-состояние сохранится.
        fake = fake_repo_new()

        with mock.patch.object(rb, "delete_repo", side_effect=RuntimeError("boom")):
            with tempfile.TemporaryDirectory() as tmp:
                out_path = str(Path(tmp) / "bootstrap-result.json")
                with mock.patch.dict(os.environ, {"GH_TOKEN": "t0k"}), mock.patch.object(
                    rb, "load_repo_module", return_value=fake
                ), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    code = rb.main(
                        ["--mode", "test", "--org", "acme", "--out", out_path]
                    )
                self.assertEqual(code, 1)
                written = json.loads(Path(out_path).read_text(encoding="utf-8"))
        self.assertEqual(written["error"], "boom")
        self.assertEqual(written["repo"], written["state"]["repo"])
        self.assertEqual(written["state"]["created"], True)

    def test_error_payload_has_top_level_repo_and_repo_status(self) -> None:
        # Ошибка после create_repo: producer отдаёт repo/status и на верхнем
        # уровне, но прежний вложенный state сохраняется.
        with tempfile.TemporaryDirectory() as tmp:
            out_path = str(Path(tmp) / "bootstrap-result.json")
            with mock.patch.object(rb, "apply_plan", side_effect=RuntimeError("boom")):
                code, _, _ = self.run_main([
                    "--mode", "create",
                    "--template", "vite",
                    "--org", "acme",
                    "--name", "app-vite",
                    "--alias", "vite-app",
                    "--out", out_path,
                ])
            self.assertEqual(code, 1)
            written = json.loads(Path(out_path).read_text(encoding="utf-8"))
        self.assertEqual(written["error"], "boom")
        self.assertEqual(written["repo"], "acme/app-vite")
        self.assertEqual(written["repo_status"], "created")
        self.assertEqual(written["state"]["repo"], "acme/app-vite")
        self.assertEqual(written["state"]["repo_status"], "created")

    def test_result_write_failure_is_fatal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Родительского каталога нет: Path.write_text гарантированно падает.
            out_path = str(Path(tmp) / "missing" / "bootstrap-result.json")
            code, stdout, err = self.run_main(
                ["--mode", "test", "--org", "acme", "--out", out_path]
            )
        self.assertEqual(code, 1)
        self.assertIn("не удалось записать", err)
        self.assertEqual(stdout, "")


class GiveUpGuardTest(unittest.TestCase):
    """Terminal `harness:give-up` в mode=create: fail-closed, без создания."""

    def setUp(self) -> None:
        self.gh = FakeGH()
        self.rn = fake_repo_new()

    def _create(self, *extra: str) -> dict:
        return run_mode(
            "create", self.gh, self.rn,
            "--name", "app-vite", "--alias", "vite-app",
            "--template", "vite", *extra,
        )

    def _created_repos(self) -> list:
        return [c for c in self.gh.calls if c[0] == "create_repo"]

    def test_give_up_issue_blocks_creation(self) -> None:
        self.gh.issue_labels = ["harness:task", "harness:give-up"]
        with self.assertRaises(rb.BootstrapError) as ctx:
            self._create("--issue", "12")
        self.assertIn("harness:give-up", str(ctx.exception))
        self.assertIn("acme/fah-core#12", str(ctx.exception))
        self.assertEqual(self._created_repos(), [])
        self.assertEqual([c for c in self.gh.calls if c[0] == "issue"], [])

    def test_clean_issue_allows_creation_and_records_check(self) -> None:
        self.gh.issue_labels = ["harness:task", "harness:active"]
        result = self._create("--issue", "12")
        self.assertEqual(result["repo_status"], "created")
        self.assertEqual(result["give_up_checked_issue"], "acme/fah-core#12")
        self.assertNotEqual(self._created_repos(), [])

    def test_explicit_issue_repo_used(self) -> None:
        self.gh.issue_labels = ["harness:give-up"]
        with self.assertRaises(rb.BootstrapError):
            self._create("--issue", "5", "--issue-repo", "acme/queue")
        gets = [c[1] for c in self.gh.calls if c[0] == "get"]
        self.assertIn("/repos/acme/queue/issues/5", gets)

    def test_issue_read_error_fails_closed(self) -> None:
        self.gh.issue_error = FakeRepoError("boom", status=500)
        with self.assertRaises(rb.BootstrapError) as ctx:
            self._create("--issue", "12")
        self.assertIn("fail-closed", str(ctx.exception))
        self.assertEqual(self._created_repos(), [])

    def test_issue_payload_without_labels_fails_closed(self) -> None:
        self.gh.issue_payload = {"number": 12, "state": "open"}
        with self.assertRaises(rb.BootstrapError):
            self._create("--issue", "12")
        self.assertEqual(self._created_repos(), [])

    def test_no_issue_keeps_old_behavior(self) -> None:
        result = self._create()
        self.assertEqual(result["repo_status"], "created")
        self.assertNotIn("give_up_checked_issue", result)

    def test_issue_repo_without_issue_rejected(self) -> None:
        with self.assertRaises(rb.BootstrapError):
            self._create("--issue-repo", "acme/queue")
        self.assertEqual(self._created_repos(), [])

    def test_negative_issue_rejected(self) -> None:
        with self.assertRaises(rb.BootstrapError):
            self._create("--issue", "-1")
        self.assertEqual(self._created_repos(), [])

    def test_parse_args_defaults(self) -> None:
        args = rb.parse_args(["--mode", "create"])
        self.assertEqual(args.issue, 0)
        self.assertEqual(args.issue_repo, "")

    def test_check_helper_without_issue_is_noop(self) -> None:
        self.assertEqual(rb.check_issue_not_given_up(self.gh, "acme/fah-core", 0), [])
        self.assertEqual(self.gh.calls, [])


@unittest.skipUnless(WORKFLOW.is_file(), "нет .github/workflows/repo-new.yml")
class WorkflowYamlTest(unittest.TestCase):
    """Workflow repo-new.yml: структура — чтобы опечатка ловилась тестом."""

    @classmethod
    def setUpClass(cls) -> None:
        import yaml

        cls.doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))

    @property
    def dispatch(self) -> dict:
        # PyYAML читает ключ `on:` как булев True (YAML 1.1).
        trigger = self.doc.get("on") or self.doc.get(True) or {}
        return trigger["workflow_dispatch"]

    @property
    def job(self) -> dict:
        return self.doc["jobs"]["bootstrap"]

    def test_dispatch_inputs(self) -> None:
        inputs = self.dispatch["inputs"]
        self.assertEqual(inputs["mode"]["type"], "choice")
        self.assertEqual(inputs["mode"]["options"], ["test", "create", "delete"])
        self.assertEqual(inputs["mode"]["default"], "test")
        self.assertEqual(inputs["private"]["type"], "boolean")
        # Target-репо публикуется Pages и проверяется внешним verify: private
        # по умолчанию создало приватные dev-oauth/fah-shell/fah-docs.
        self.assertIs(inputs["private"]["default"], False)
        for key in ("name", "alias", "description"):
            self.assertEqual(inputs[key]["type"], "string")

    def test_dispatch_input_template(self) -> None:
        # #228: тип репо без default; для mode=create обязателен явный
        # (validation в repo_bootstrap.py, fail до create/delete мутаций).
        inputs = self.dispatch["inputs"]
        self.assertEqual(inputs["template"]["type"], "choice")
        self.assertEqual(inputs["template"]["options"], ["vite", "leaf"])
        self.assertNotIn("default", inputs["template"])

    def test_concurrency_and_timeout(self) -> None:
        self.assertEqual(self.doc["concurrency"]["group"], "manage-repo-new")
        self.assertIs(self.doc["concurrency"]["cancel-in-progress"], False)
        self.assertEqual(self.job["timeout-minutes"], 15)

    def test_core_checkout_without_persisted_credentials(self) -> None:
        core = [s for s in self.job["steps"]
                if s.get("with", {}).get("path") == "core-checkout"]
        self.assertEqual(len(core), 1)
        with_ = core[0]["with"]
        self.assertEqual(
            with_["repository"],
            "${{ format('{0}/fah-core', github.repository_owner) }}",
        )
        self.assertIs(with_["persist-credentials"], False)
        self.assertEqual(core[0]["uses"], "actions/checkout@v4")

    def test_app_token_step_has_no_repositories_scope(self) -> None:
        app = [s for s in self.job["steps"]
               if s.get("uses", "").startswith("actions/create-github-app-token")]
        self.assertEqual(len(app), 1)
        with_ = app[0]["with"]
        self.assertNotIn("repositories", with_)
        self.assertEqual(with_["app-id"], "${{ secrets.MANAGE_APP_ID }}")
        self.assertEqual(with_["private-key"], "${{ secrets.MANAGE_APP_PRIVATE_KEY }}")
        self.assertEqual(with_["owner"], "${{ github.repository_owner }}")

    def test_run_step_uses_core_scripts_and_env_vars(self) -> None:
        runs = [s for s in self.job["steps"]
                if "run" in s and "repo_bootstrap.py" in s["run"]]
        self.assertEqual(len(runs), 1)
        self.assertIn("--core-scripts core-checkout/scripts", runs[0]["run"])
        self.assertIn("GH_TOKEN", runs[0]["env"])

    def test_run_step_passes_template_from_env(self) -> None:
        # Инпут template идёт в env (без интерполяции в run) и пробрасывается
        # в CLI: --template "$BOOTSTRAP_TEMPLATE".
        runs = [s for s in self.job["steps"]
                if "run" in s and "repo_bootstrap.py" in s["run"]]
        self.assertEqual(len(runs), 1)
        run = runs[0]
        self.assertEqual(run["env"]["BOOTSTRAP_TEMPLATE"], "${{ inputs.template }}")
        self.assertIn('--template "$BOOTSTRAP_TEMPLATE"', run["run"])

    def test_run_step_passes_issue_from_env(self) -> None:
        inputs = self.dispatch["inputs"]
        self.assertEqual(inputs["issue"]["type"], "string")
        self.assertEqual(inputs["issue_repo"]["type"], "string")
        runs = [s for s in self.job["steps"]
                if "run" in s and "repo_bootstrap.py" in s["run"]]
        self.assertEqual(len(runs), 1)
        run = runs[0]
        self.assertEqual(run["env"]["BOOTSTRAP_ISSUE"], "${{ inputs.issue }}")
        self.assertEqual(
            run["env"]["BOOTSTRAP_ISSUE_REPO"], "${{ inputs.issue_repo }}"
        )
        self.assertIn('--issue "${BOOTSTRAP_ISSUE:-0}"', run["run"])
        self.assertIn('--issue-repo "$BOOTSTRAP_ISSUE_REPO"', run["run"])

    def test_result_uploaded_always(self) -> None:
        uploads = [s for s in self.job["steps"]
                   if s.get("uses", "").startswith("actions/upload-artifact")]
        self.assertEqual(len(uploads), 1)
        self.assertEqual(uploads[0]["if"], "${{ always() }}")
        self.assertEqual(uploads[0]["with"]["path"], "bootstrap-result.json")
        self.assertEqual(uploads[0]["with"]["if-no-files-found"], "error")



# Канонический контракт pages_homepage (core scripts/repo_new.py): URL по
# ИМЕНИ репо, пустой owner → "". Любое расхождение фейка или core с этим
# списком — drift, тест падает (fail-closed).
CANONICAL_PAGES_FIXTURE = [
    ("acme", "app-vite", "https://acme.github.io/app-vite/"),
    ("acme", "fah-integrations", "https://acme.github.io/fah-integrations/"),
    ("acme", "my.repo-1_x", "https://acme.github.io/my.repo-1_x/"),
    ("  acme  ", "app-vite", "https://acme.github.io/app-vite/"),
    ("", "app-vite", ""),
]


class PagesHomepageContractTest(unittest.TestCase):
    """A-33: homepage = Pages URL по имени репо; единственный источник —
    хелперы core (pages_homepage / ensure_homepage), второй формулы нет."""

    def setUp(self) -> None:
        self.gh = FakeGH()
        self.rn = fake_repo_new()

    def _create(self, *extra: str, name: str = "app-vite", alias: str = "vite-app"):
        return run_mode(
            "create", self.gh, self.rn,
            "--name", name, "--alias", alias, "--template", "vite", *extra,
        )

    # ---- canonical fixture / parity -------------------------------------
    def test_fake_matches_canonical_fixture(self) -> None:
        for org, name, expected in CANONICAL_PAGES_FIXTURE:
            with self.subTest(org=org, name=name):
                self.assertEqual(self.rn.pages_homepage(org, name), expected)

    def test_fake_rejects_invalid_name_like_core(self) -> None:
        with self.assertRaises(Exception):
            self.rn.pages_homepage("acme", "INVALID NAME")

    @unittest.skipUnless(CORE_PRESENT, f"нет {CORE_SCRIPTS}")
    def test_real_core_matches_canonical_fixture(self) -> None:
        real = rb.load_repo_module(CORE_SCRIPTS)
        for org, name, expected in CANONICAL_PAGES_FIXTURE:
            with self.subTest(org=org, name=name):
                self.assertEqual(real.pages_homepage(org, name), expected)

    @unittest.skipUnless(CORE_PRESENT, f"нет {CORE_SCRIPTS}")
    def test_fake_and_real_core_agree_on_fixture(self) -> None:
        real = rb.load_repo_module(CORE_SCRIPTS)
        for org, name, _ in CANONICAL_PAGES_FIXTURE:
            with self.subTest(org=org, name=name):
                self.assertEqual(
                    self.rn.pages_homepage(org, name),
                    real.pages_homepage(org, name),
                )

    # ---- create path: URL приходит из core-хелпера, не из своей формулы --
    def test_target_create_gets_homepage_from_core_helper(self) -> None:
        sentinel = "https://sentinel.invalid/sentinel-url/"
        self.rn.pages_homepage = lambda org, name: sentinel
        self._create()
        self.assertEqual(self.gh.homepages[-1], sentinel)

    def test_leaf_create_gets_homepage_from_core_helper(self) -> None:
        result = run_mode(
            "create", self.gh, self.rn,
            "--name", "fah-chronicle", "--template", "leaf",
        )
        self.assertEqual(self.gh.homepages[-1], "https://acme.github.io/fah-chronicle/")
        self.assertEqual(result["repo_status"], "created")

    def test_alias_does_not_leak_into_homepage(self) -> None:
        self._create(name="app-vite", alias="vite-app")
        url = self.gh.homepages[-1]
        self.assertEqual(url, "https://acme.github.io/app-vite/")
        self.assertNotIn("vite-app", url)

    def test_unknown_owner_homepage_is_empty_not_fabricated(self) -> None:
        self.rn.pages_homepage = lambda org, name: ""
        result = self._create()
        self.assertEqual(self.gh.homepages[-1], "")
        self.assertNotIn("homepage", result)

    def test_unknown_owner_empty_helper_output_not_in_create_payload_url(self) -> None:
        # Пустая строка от хелпера не превращается bootstrap'ом в URL.
        self.rn.pages_homepage = lambda org, name: ""
        self._create()
        self.assertFalse(any(h.startswith("https://") for h in self.gh.homepages))

    def test_old_core_without_pages_homepage_is_rejected(self) -> None:
        del self.rn.pages_homepage
        with self.assertRaisesRegex(rb.BootstrapError, "pages_homepage"):
            self._create()
        self.assertFalse([c for c in self.gh.calls if c[0] == "create_repo"])

    # ---- exists path: ensure_homepage core-хелпером ----------------------
    def _make_existing(self, homepage: str) -> str:
        full_name = "acme/app-vite"
        self.gh.create_errors["app-vite"] = FakeRepoError(
            "name already exists",
            status=422,
            body=(
                '{"message": "Repository creation failed.", "errors": '
                '[{"field": "name", "message": "name already exists on this '
                'account"}]}'
            ),
        )
        self.gh.existing[full_name] = {
            "name": "app-vite",
            "full_name": full_name,
            "owner": {"login": "acme"},
            "homepage": homepage,
            "default_branch": "main",
        }
        self.gh.branches[full_name] = [{"name": "main"}]
        return full_name

    def test_exists_mode_backfills_homepage_via_core_helper(self) -> None:
        full_name = self._make_existing("")
        result = self._create()
        self.assertEqual(result["homepage"], "updated")
        ensure_calls = [c for c in self.gh.calls if c[0] == "ensure_homepage"]
        self.assertEqual(
            ensure_calls, [("ensure_homepage", full_name,
                            "https://acme.github.io/app-vite/")]
        )

    def test_exists_mode_trailing_slash_tolerance(self) -> None:
        self._make_existing("https://acme.github.io/app-vite")  # без `/`
        result = self._create()
        self.assertEqual(result["homepage"], "exists")
        patches = [c for c in self.gh.calls if c[0] == "settings"]
        self.assertFalse(
            [c for c in patches if c[1] == "/repos/acme/app-vite"
             and c[2] == ("homepage",)]
        )

    def test_exists_mode_uses_core_helper_not_local_compare(self) -> None:
        full_name = self._make_existing("")
        calls = []

        def sentinel_ensure(full, homepage):
            calls.append((full, homepage))
            return "updated"

        self.gh.ensure_homepage = sentinel_ensure
        result = self._create()
        self.assertEqual(calls, [(full_name, "https://acme.github.io/app-vite/")])
        self.assertEqual(result["homepage"], "updated")

    def test_exists_mode_api_error_is_not_masked(self) -> None:
        self._make_existing("")
        self.gh.homepage_error = FakeRepoError(
            "GitHub API 500: boom", status=500, body="boom"
        )
        with self.assertRaises(FakeRepoError):
            self._create()

    def test_exists_mode_api_error_reaches_exit_code_1(self) -> None:
        full_name = self._make_existing("")
        self.gh.homepage_error = FakeRepoError(
            "GitHub API 500: boom", status=500, body="boom"
        )
        fake = fake_repo_new()
        fake.GitHub = lambda token: self.gh
        with tempfile.TemporaryDirectory() as tmp:
            out_path = str(Path(tmp) / "bootstrap-result.json")
            with mock.patch.dict(os.environ, {"GH_TOKEN": "t0k"}), mock.patch.object(
                rb, "load_repo_module", return_value=fake
            ), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                code = rb.main([
                    "--mode", "create",
                    "--org", "acme",
                    "--name", "app-vite",
                    "--alias", "vite-app",
                    "--template", "vite",
                    "--out", out_path,
                ])
            self.assertEqual(code, 1)
            written = json.loads(Path(out_path).read_text(encoding="utf-8"))
        self.assertIn("boom", written["error"])
        self.assertEqual(written.get("repo"), full_name)

    def test_exists_mode_without_core_ensure_homepage_fails_closed(self) -> None:
        self._make_existing("")
        self.gh.ensure_homepage = None
        with self.assertRaisesRegex(rb.BootstrapError, "ensure_homepage"):
            self._create()

    def test_exists_mode_unknown_owner_skips_homepage(self) -> None:
        self._make_existing("")
        self.rn.pages_homepage = lambda org, name: ""
        result = self._create()
        self.assertNotIn("homepage", result)
        self.assertFalse([c for c in self.gh.calls if c[0] == "ensure_homepage"])


if __name__ == "__main__":
    unittest.main()
