"""Тесты scripts/reconcile.py на in-memory GitHub API (без сети).

Покрывают §7 (reconcile) и §8 (drift): plan ничего не пишет; apply create/
update; повторный apply = 0 записей; org probe 403/404; пагинация per_page=30;
selected ids через /variables/{name}/repositories; лимит переменных (409);
absent delete + CAS; runtime-denylist; shadow; visibility; порядок org-first/
delete-last; verify mismatch; запрет apply на PR-ref; blocking/report; маркер
и дедупликация drift-комментария.
"""
from __future__ import annotations

import contextlib
import io
import json
import socket
import sys
import tempfile
import textwrap
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import harness_config as hc  # noqa: E402
import reconcile  # noqa: E402
from gh import GitHubError  # noqa: E402

OWNER = "acme"
APPLY_ENV = {
    "GITHUB_REF": "refs/heads/main",
    "GITHUB_EVENT_NAME": "workflow_dispatch",
}
WRITE_METHODS = reconcile.WRITE_METHODS


# ---------------------------------------------------------------------------
# FakeGitHub: in-memory Actions variables API с cap 30 на страницу
# ---------------------------------------------------------------------------


def _public(var: dict) -> dict:
    return {key: value for key, value in var.items() if key != "selected_ids"}


class FakeGitHub:
    """Минимальный двойник GitHub REST для variables/issues-комментариев."""

    def __init__(self, *, owner: str = OWNER) -> None:
        self.owner = owner
        self.org_exists = True
        self.org_forbidden = False
        self.org_variables_forbidden = False
        self.org_variables_missing = False
        self.org_variables: dict[str, dict] = {}
        self.repos: dict[str, dict] = {}
        self.comments: dict[int, dict] = {}
        self.calls: list[tuple[str, str, object]] = []
        self.clock = 0
        self.before_get: dict[str, object] = {}
        self.variable_limit = 1000
        self.patch_noop = False
        self.delete_noop = False
        self.selected_repositories_error: int | None = None

    # -- настройка -------------------------------------------------------

    def add_repo(
        self,
        name: str,
        *,
        repo_id: int | None = None,
        exists: bool = True,
        vars_forbidden: bool = False,
    ) -> dict:
        self.repos[name] = {
            "exists": exists,
            "id": repo_id if repo_id is not None else 100 + len(self.repos) * 10,
            "variables": {},
            "vars_forbidden": vars_forbidden,
        }
        return self.repos[name]

    def set_repo_variable(self, repo: str, name: str, value: str) -> dict:
        var = self._make_var(name, value)
        self.repos[repo]["variables"][name] = var
        return var

    def set_org_variable(
        self,
        name: str,
        value: str,
        *,
        visibility: str = "all",
        selected_ids=(),
    ) -> dict:
        var = self._make_var(
            name, value, visibility=visibility, selected_ids=selected_ids
        )
        self.org_variables[name] = var
        return var

    def add_comment(self, issue: int, body: str, *, comment_id: int | None = None) -> int:
        cid = comment_id if comment_id is not None else max(self.comments, default=0) + 1
        self.comments[cid] = {"id": cid, "body": body, "issue": issue}
        return cid

    def touch_repo_variable(self, repo: str, name: str, *, value: str | None = None) -> None:
        var = self.repos[repo]["variables"][name]
        if value is not None:
            var["value"] = value
        self._touch(var)

    def write_calls(self, since: int = 0) -> list[tuple[str, str, object]]:
        return [c for c in self.calls[since:] if c[0] in WRITE_METHODS]

    # -- helpers ---------------------------------------------------------

    def _make_var(
        self,
        name: str,
        value: str,
        *,
        visibility: str | None = None,
        selected_ids=None,
    ) -> dict:
        self.clock += 1
        var = {"name": name, "value": value, "updated_at": f"t{self.clock}"}
        if visibility is not None:
            var["visibility"] = visibility
        var["selected_ids"] = set(selected_ids or ())
        return var

    def _touch(self, var: dict) -> None:
        self.clock += 1
        var["updated_at"] = f"t{self.clock}"

    @staticmethod
    def _page(items: list, query: dict, key: str, cap: int) -> dict:
        per_page = min(int(query.get("per_page", [str(cap)])[0]), cap)
        page = int(query.get("page", ["1"])[0])
        start = (page - 1) * per_page
        return {"total_count": len(items), key: items[start : start + per_page]}

    # -- HTTP-двойник -----------------------------------------------------

    def get(self, path: str):
        return self._call("GET", path, None)

    def post(self, path: str, data=None):
        return self._call("POST", path, data)

    def put(self, path: str, data=None):
        return self._call("PUT", path, data)

    def patch(self, path: str, data=None):
        return self._call("PATCH", path, data)

    def delete(self, path: str):
        return self._call("DELETE", path, None)

    def _call(self, method: str, path: str, data):
        self.calls.append((method, path, data))
        if method == "GET":
            hook = self.before_get.pop(path, None)
            if hook is not None:
                hook(self)
        split = urllib.parse.urlsplit(path)
        parts = [part for part in split.path.split("/") if part]
        query = urllib.parse.parse_qs(split.query)
        if parts[:1] == ["orgs"]:
            return self._orgs(method, parts, query, data)
        if parts[:1] == ["repos"]:
            return self._repos(method, parts, query, data)
        raise GitHubError(404, "not found", path)

    def _orgs(self, method: str, parts: list[str], query: dict, data):
        if len(parts) == 2:
            if not self.org_exists:
                raise GitHubError(404, "not an organization", "/".join(parts))
            if self.org_forbidden:
                raise GitHubError(403, "forbidden", "/".join(parts))
            return {"login": parts[1]}
        if parts[2:4] != ["actions", "variables"]:
            raise GitHubError(404, "not found", "/".join(parts))
        if not self.org_exists:
            raise GitHubError(404, "not an organization", "/".join(parts))
        if self.org_variables_forbidden:
            raise GitHubError(403, "forbidden", "/".join(parts))
        if self.org_variables_missing:
            raise GitHubError(404, "not found", "/".join(parts))
        if len(parts) == 4:
            if method == "GET":
                return self._page(
                    [_public(v) for v in self.org_variables.values()],
                    query,
                    "variables",
                    30,
                )
            if method == "POST":
                if len(self.org_variables) >= self.variable_limit:
                    raise GitHubError(409, "variable limit reached", "/".join(parts))
                if data["name"] in self.org_variables:
                    raise GitHubError(422, "already exists", "/".join(parts))
                var = self._make_var(
                    data["name"],
                    data["value"],
                    visibility=data.get("visibility"),
                    selected_ids=data.get("selected_repository_ids"),
                )
                self.org_variables[data["name"]] = var
                return _public(var)
            raise GitHubError(405, "method not allowed", "/".join(parts))
        name = parts[4]
        if name not in self.org_variables:
            raise GitHubError(404, "variable not found", "/".join(parts))
        var = self.org_variables[name]
        if len(parts) == 5:
            if method == "GET":
                return _public(var)
            if method == "PATCH":
                if self.patch_noop:
                    return {}
                if "value" in data:
                    var["value"] = data["value"]
                if "visibility" in data:
                    var["visibility"] = data["visibility"]
                if "selected_repository_ids" in data:
                    var["selected_ids"] = set(data["selected_repository_ids"])
                elif data.get("visibility") in ("all", "private"):
                    var["selected_ids"] = set()
                self._touch(var)
                return {}
            if method == "DELETE":
                if self.delete_noop:
                    return None
                del self.org_variables[name]
                return None
            raise GitHubError(405, "method not allowed", "/".join(parts))
        if len(parts) == 6 and parts[5] == "repositories":
            if method != "GET":
                raise GitHubError(405, "method not allowed", "/".join(parts))
            if self.selected_repositories_error is not None:
                raise GitHubError(
                    self.selected_repositories_error,
                    "selected repositories unavailable",
                    "/".join(parts),
                )
            selected = [{"id": repo_id} for repo_id in sorted(var["selected_ids"])]
            return self._page(selected, query, "repositories", 30)
        raise GitHubError(404, "not found", "/".join(parts))

    def _repos(self, method: str, parts: list[str], query: dict, data):
        if len(parts) < 3:
            raise GitHubError(404, "not found", "/".join(parts))
        name = parts[2]
        if parts[3:4] == ["issues"]:
            return self._issues(method, parts, query, data)
        if len(parts) == 3:
            repo = self.repos.get(name)
            if repo is None:
                raise GitHubError(404, "repo not found", "/".join(parts))
            return {"id": repo["id"], "name": name}
        if parts[3:5] != ["actions", "variables"]:
            raise GitHubError(404, "not found", "/".join(parts))
        repo = self.repos.get(name)
        if repo is None or not repo["exists"]:
            raise GitHubError(404, "repo not found", "/".join(parts))
        if repo["vars_forbidden"]:
            raise GitHubError(403, "forbidden", "/".join(parts))
        variables = repo["variables"]
        if len(parts) == 5:
            if method == "GET":
                return self._page(
                    [_public(v) for v in variables.values()],
                    query,
                    "variables",
                    30,
                )
            if method == "POST":
                if len(variables) >= self.variable_limit:
                    raise GitHubError(409, "variable limit reached", "/".join(parts))
                if data["name"] in variables:
                    raise GitHubError(422, "already exists", "/".join(parts))
                variables[data["name"]] = self._make_var(data["name"], data["value"])
                return variables[data["name"]]
            raise GitHubError(405, "method not allowed", "/".join(parts))
        var_name = parts[5]
        if var_name not in variables:
            raise GitHubError(404, "variable not found", "/".join(parts))
        var = variables[var_name]
        if method == "GET":
            return _public(var)
        if method == "PATCH":
            if self.patch_noop:
                return {}
            if "value" in data:
                var["value"] = data["value"]
            self._touch(var)
            return {}
        if method == "DELETE":
            if self.delete_noop:
                return None
            del variables[var_name]
            return None
        raise GitHubError(405, "method not allowed", "/".join(parts))

    def _issues(self, method: str, parts: list[str], query: dict, data):
        # /repos/{o}/{r}/issues/{n}/comments или .../issues/comments/{id}
        if len(parts) == 6 and parts[4] == "comments":
            comment_id = int(parts[5])
            if comment_id not in self.comments:
                raise GitHubError(404, "comment not found", "/".join(parts))
            if method == "PATCH":
                self.comments[comment_id]["body"] = data["body"]
                return {}
            if method == "DELETE":
                del self.comments[comment_id]
                return None
            if method == "GET":
                return self.comments[comment_id]
        if len(parts) == 6 and parts[5] == "comments":
            issue = int(parts[4])
            if method == "GET":
                items = [c for c in self.comments.values() if c["issue"] == issue]
                per_page = min(int(query.get("per_page", ["100"])[0]), 100)
                page = int(query.get("page", ["1"])[0])
                start = (page - 1) * per_page
                return items[start : start + per_page]
            if method == "POST":
                cid = self.add_comment(issue, data["body"])
                return self.comments[cid]
        raise GitHubError(404, "not found", "/".join(parts))


# ---------------------------------------------------------------------------
# Конфиг-хелперы
# ---------------------------------------------------------------------------

BASE_REPOS = (
    "repos:\n"
    "  core: {name: fah-core, kind: harness}\n"
    "  work: {name: fah-work, kind: harness}\n"
    "  verify: {name: fah-verify, kind: harness}\n"
    "  manage: {name: fah-manage-settings, kind: harness}\n"
)

FOO_VAR = """
FOO:
  value: bar
  scope: repo
  repos: [core]
"""

ORG_VAR = """
ORG_X:
  value: org-value
  scope: org
  repos: [core]
  visibility: all
"""

ORG_SHADOW_VAR = """
ORG_SH:
  value: org-sh
  scope: org
  repos: [core]
  visibility: all
"""

SELECTED_VAR = """
VIS:
  value: x
  scope: org
  repos: [core]
  visibility: selected
  selected_repos: [core, work]
"""


def _variables_block(text: str) -> str:
    body = textwrap.dedent(text).strip("\n")
    return textwrap.indent(body, "  ") + "\n"


def config_text(variables: str = "", *, extra: str = "") -> str:
    text = 'version: "1"\nowner: acme\n' + BASE_REPOS + extra
    if variables.strip():
        text += "variables:\n" + _variables_block(variables)
    return text


def make_config(text: str) -> hc.HarnessConfig:
    loaded = hc.load_strict(text.encode("utf-8"))
    return hc.validate_config(
        loaded.data, runtime_owner=OWNER, marks=loaded.marks
    )


def run_reconcile(
    text: str,
    fake: FakeGitHub,
    command: str = "verify",
    *,
    lock: reconcile.LockConfig | None = None,
) -> tuple[reconcile.Reconciler, reconcile.ReconcileResult]:
    reconciler = reconcile.Reconciler(
        make_config(text), fake, owner=OWNER, lock=lock
    )
    return reconciler, reconciler.run(command)


def lock_yaml(
    entries: dict[str, tuple[str, dict[str, str]]],
    *,
    harness_schema: str = "1",
) -> str:
    """Текст harness.lock.yml для теста (как его пишет render_lock)."""
    lines = [
        'lock_version: "1"',
        f'harness_schema: "{harness_schema}"',
    ]
    if not entries:
        lines.append("variables: {}")
    else:
        lines.append("variables:")
        for name, (scope, copies) in entries.items():
            lines.extend(
                [
                    f"  {name}:",
                    f"    scope: {scope}",
                    "    copies:",
                ]
            )
            for locus, digest in copies.items():
                lines.append(f'      "{locus}": "{digest}"')
    return "\n".join(lines) + "\n"


def make_lock(
    entries: dict[str, tuple[str, dict[str, str]]],
    *,
    harness_schema: str = "1",
) -> reconcile.LockConfig:
    """Собрать LockConfig как из harness.lock.yml (через strict loader)."""
    text = lock_yaml(entries, harness_schema=harness_schema)
    loaded = hc.load_strict(text.encode("utf-8"), filename="harness.lock.yml")
    return reconcile.parse_lock(loaded.data)


def run_cli(
    text: str,
    fake: FakeGitHub,
    args: list[str],
    *,
    env: dict | None = None,
    lock_text: str | None = None,
) -> int:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "harness.yml"
        path.write_text(text, encoding="utf-8")
        if lock_text is not None:
            (Path(tmp) / "harness.lock.yml").write_text(
                lock_text, encoding="utf-8"
            )
        return reconcile.main(
            ["--config", str(path), *args],
            env=env or {},
            api=fake,
        )


def _klass(result: reconcile.ReconcileResult, name: str) -> list[str]:
    return [item.klass for item in result.items if item.name == name]


# ---------------------------------------------------------------------------
# Plan / apply / идемпотентность
# ---------------------------------------------------------------------------


class PlanApplyTest(unittest.TestCase):
    def test_plan_makes_no_writes(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        _rec, result = run_reconcile(config_text(FOO_VAR), fake, "plan")
        self.assertEqual(fake.write_calls(), [])
        self.assertNotIn("FOO", fake.repos["fah-core"]["variables"])
        self.assertEqual(_klass(result, "FOO"), ["DRIFT"])
        self.assertEqual(result.exit_code(), 0)  # plan — read-only

    def test_apply_creates_variable(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        _rec, result = run_reconcile(config_text(FOO_VAR), fake, "apply")
        self.assertEqual(fake.repos["fah-core"]["variables"]["FOO"]["value"], "bar")
        self.assertEqual([c[0] for c in fake.write_calls()], ["POST"])
        self.assertFalse(result.blocking)
        self.assertFalse(result.exit_code())

    def test_apply_updates_variable(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        fake.set_repo_variable("fah-core", "FOO", "old")
        _rec, result = run_reconcile(config_text(FOO_VAR), fake, "apply")
        self.assertEqual(fake.repos["fah-core"]["variables"]["FOO"]["value"], "bar")
        self.assertEqual([c[0] for c in fake.write_calls()], ["PATCH"])
        self.assertFalse(result.blocking)

    def test_second_apply_is_zero_writes(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        run_reconcile(config_text(FOO_VAR), fake, "apply")
        before = len(fake.calls)
        _rec, result = run_reconcile(config_text(FOO_VAR), fake, "apply")
        self.assertEqual(fake.write_calls(since=before), [])
        self.assertFalse(result.blocking)
        self.assertEqual(_klass(result, "FOO"), ["SKIP"])

    def test_verify_mismatch_exits_1_without_writes(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        fake.set_repo_variable("fah-core", "FOO", "old")
        _rec, result = run_reconcile(config_text(FOO_VAR), fake, "verify")
        self.assertEqual(fake.write_calls(), [])
        self.assertTrue(result.blocking)
        self.assertEqual(result.exit_code(), 1)

    def test_verify_match_exits_0(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        fake.set_repo_variable("fah-core", "FOO", "bar")
        _rec, result = run_reconcile(config_text(FOO_VAR), fake, "verify")
        self.assertFalse(result.blocking)
        self.assertEqual(result.exit_code(), 0)

    def test_verify_after_apply_is_clean(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core", repo_id=101)
        fake.add_repo("fah-work", repo_id=102)
        text = config_text(
            """
            FOO:
              value: bar
              scope: repo
              repos: [core]
            VIS:
              value: x
              scope: org
              repos: [core]
              visibility: selected
              selected_repos: [core, work]
            """
        )
        run_reconcile(text, fake, "apply")
        _rec, result = run_reconcile(text, fake, "verify")
        self.assertFalse(result.blocking, result.items)

    def test_json_out_file(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        fake.set_repo_variable("fah-core", "FOO", "old")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "report.json"
            run_cli(
                config_text(FOO_VAR),
                fake,
                ["--verify", "--json-out", str(out)],
                env={},
            )
            payload = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(payload["mode"], "verify")
        self.assertTrue(payload["blocking"])
        self.assertNotIn("old", json.dumps(payload))


# ---------------------------------------------------------------------------
# Org probe: 403 vs 404, variables endpoint 404, no org entries
# ---------------------------------------------------------------------------


class OrgProbeTest(unittest.TestCase):
    def test_org_403_blocks_without_repo_fallback(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        fake.org_forbidden = True
        text = config_text(ORG_VAR + FOO_VAR)
        _rec, result = run_reconcile(text, fake, "apply")
        self.assertEqual(_klass(result, "ORG_X"), ["BLOCKED"])
        self.assertFalse(
            any(
                call[1].startswith(f"/orgs/{OWNER}/actions/variables")
                for call in fake.calls
            ),
            "org variables not readable: no variables probe after 403",
        )
        # Никакого silent fallback: ORG_X не появился в repo.
        self.assertNotIn("ORG_X", fake.repos["fah-core"]["variables"])
        # Repo-scope записи при этом работают.
        self.assertEqual(fake.repos["fah-core"]["variables"]["FOO"]["value"], "bar")

    def test_user_account_404_skips_org_and_keeps_repo(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        fake.org_exists = False
        text = config_text(ORG_VAR + FOO_VAR)
        _rec, result = run_reconcile(text, fake, "apply")
        self.assertEqual(_klass(result, "ORG_X"), ["SKIP"])
        self.assertFalse(
            any(call[1].startswith(f"/orgs/{OWNER}/actions") for call in fake.calls)
        )
        self.assertEqual(fake.repos["fah-core"]["variables"]["FOO"]["value"], "bar")

    def test_org_variables_404_is_blocked_not_skip(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        fake.org_variables_missing = True
        _rec, result = run_reconcile(config_text(ORG_VAR), fake, "apply")
        self.assertEqual(_klass(result, "ORG_X"), ["BLOCKED"])
        self.assertNotIn("ORG_X", fake.org_variables)

    def test_no_org_entries_never_calls_org_endpoints(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        run_reconcile(config_text(FOO_VAR), fake, "verify")
        self.assertFalse(
            any(call[1].startswith("/orgs") for call in fake.calls),
            "org endpoints must not be touched without org entries",
        )


# ---------------------------------------------------------------------------
# Пагинация / selected ids / лимит переменных
# ---------------------------------------------------------------------------


class PaginationTest(unittest.TestCase):
    def test_per_page_is_capped_at_30(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        for index in range(45):
            fake.set_repo_variable("fah-core", f"UNRELATED_{index}", f"v{index}")
        _rec, result = run_reconcile(config_text(FOO_VAR), fake, "verify")
        variable_calls = [
            call[1]
            for call in fake.calls
            if call[1].startswith(f"/repos/{OWNER}/fah-core/actions/variables?")
        ]
        self.assertTrue(any("per_page=30&page=1" in path for path in variable_calls))
        self.assertTrue(any("per_page=30&page=2" in path for path in variable_calls))
        self.assertFalse(any("per_page=100" in path for path in variable_calls))
        unmanaged = [item for item in result.items if item.klass == "UNMANAGED"]
        self.assertEqual(len(unmanaged), 45)

    def test_selected_ids_read_from_repositories_endpoint(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core", repo_id=101)
        fake.add_repo("fah-work", repo_id=102)
        fake.set_org_variable("VIS", "x", visibility="selected", selected_ids={999})
        text = config_text(
            """
            VIS:
              value: x
              scope: org
              repos: [core]
              visibility: selected
              selected_repos: [core, work]
            """
        )
        _rec, result = run_reconcile(text, fake, "apply")
        reads = [
            call[1]
            for call in fake.calls
            if call[0] == "GET"
            and call[1].startswith(f"/orgs/{OWNER}/actions/variables/VIS/repositories")
        ]
        self.assertTrue(reads, "selected ids must be read via /repositories")
        patches = [call for call in fake.write_calls() if call[0] == "PATCH"]
        self.assertEqual(len(patches), 1)
        self.assertEqual(patches[0][2]["selected_repository_ids"], [101, 102])
        self.assertEqual(fake.org_variables["VIS"]["selected_ids"], {101, 102})
        self.assertFalse(result.blocking)

    def test_variable_limit_409_blocks_without_selected_put(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core", repo_id=101)
        for index in range(1000):
            fake.set_org_variable(f"EXISTING_{index}", "v")
        text = config_text(
            """
            ORG_NEW:
              value: new-value
              scope: org
              repos: [core]
              visibility: selected
              selected_repos: [core]
            """
        )
        _rec, result = run_reconcile(text, fake, "apply")
        self.assertEqual(_klass(result, "ORG_NEW"), ["BLOCKED"])
        self.assertNotIn("ORG_NEW", fake.org_variables)
        self.assertEqual([c for c in fake.write_calls() if c[0] == "PUT"], [])
        self.assertEqual(
            [c for c in fake.write_calls() if c[0] in ("PATCH", "DELETE")], []
        )

    def _selected_fake(self, error: int | None) -> FakeGitHub:
        fake = FakeGitHub()
        fake.add_repo("fah-core", repo_id=101)
        fake.add_repo("fah-work", repo_id=102)
        fake.set_org_variable("VIS", "x", visibility="selected", selected_ids={101})
        fake.selected_repositories_error = error
        return fake

    def test_selected_repositories_403_blocks_and_report_builds(self) -> None:
        fake = self._selected_fake(403)
        _rec, result = run_reconcile(config_text(SELECTED_VAR), fake, "apply")
        self.assertEqual(_klass(result, "VIS"), ["BLOCKED"])
        # Отчёт строится, а не падает с traceback.
        payload = reconcile.report_payload(result)
        self.assertTrue(payload["blocking"])
        self.assertEqual(fake.write_calls(), [])

    def test_selected_repositories_404_blocks_not_empty_set(self) -> None:
        fake = self._selected_fake(404)
        _rec, result = run_reconcile(config_text(SELECTED_VAR), fake, "apply")
        self.assertEqual(_klass(result, "VIS"), ["BLOCKED"])
        self.assertEqual(fake.write_calls(), [])

    def test_repositories_404_for_non_selected_is_not_read(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core", repo_id=101)
        fake.set_org_variable("ORG_X", "org-value", visibility="all")
        fake.selected_repositories_error = 404
        _rec, result = run_reconcile(config_text(ORG_VAR), fake, "verify")
        self.assertEqual(
            [c for c in fake.calls if "/variables/ORG_X/repositories" in c[1]], []
        )
        self.assertEqual(_klass(result, "ORG_X"), ["SKIP"])

    def test_selected_repositories_paginate_over_30(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core", repo_id=101)
        fake.add_repo("fah-work", repo_id=102)
        fake.set_org_variable(
            "VIS", "x", visibility="selected", selected_ids=set(range(200, 245))
        )
        _rec, result = run_reconcile(config_text(SELECTED_VAR), fake, "verify")
        paths = [
            call[1]
            for call in fake.calls
            if "/variables/VIS/repositories?" in call[1]
        ]
        self.assertTrue(any("per_page=30&page=1" in path for path in paths), paths)
        self.assertTrue(any("per_page=30&page=2" in path for path in paths), paths)
        self.assertEqual(_klass(result, "VIS"), ["DRIFT"])


# ---------------------------------------------------------------------------
# absent / CAS / runtime / shadow / visibility / порядок
# ---------------------------------------------------------------------------


class LifecycleTest(unittest.TestCase):
    ABSENT = """
    LEGACY:
      state: absent
      scope: repo
      repos: [core]
    """

    def test_absent_deletes_after_cas_read(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        fake.set_repo_variable("fah-core", "LEGACY", "old")
        _rec, result = run_reconcile(config_text(self.ABSENT), fake, "apply")
        self.assertNotIn("LEGACY", fake.repos["fah-core"]["variables"])
        self.assertEqual([c[0] for c in fake.write_calls()], ["DELETE"])
        paths = [call for call in fake.calls]
        delete_index = next(
            i for i, call in enumerate(fake.calls) if call[0] == "DELETE"
        )
        var_path = f"/repos/{OWNER}/fah-core/actions/variables/LEGACY"
        cas_reads = [
            i
            for i, call in enumerate(paths)
            if i < delete_index and call[0] == "GET" and call[1] == var_path
        ]
        self.assertTrue(cas_reads, "CAS re-read before DELETE")
        post_delete_reads = [
            i
            for i, call in enumerate(paths)
            if i > delete_index and call[0] == "GET" and call[1] == var_path
        ]
        self.assertTrue(post_delete_reads, "post-delete read-back")
        self.assertFalse(result.blocking)

    def test_absent_cas_mismatch_blocks_without_delete(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        fake.set_repo_variable("fah-core", "LEGACY", "old")
        fake.before_get[
            f"/repos/{OWNER}/fah-core/actions/variables/LEGACY"
        ] = lambda api: api.touch_repo_variable(
            "fah-core", "LEGACY", value="changed-concurrently"
        )
        _rec, result = run_reconcile(config_text(self.ABSENT), fake, "apply")
        self.assertIn("LEGACY", fake.repos["fah-core"]["variables"])
        self.assertEqual([c for c in fake.write_calls() if c[0] == "DELETE"], [])
        self.assertEqual(_klass(result, "LEGACY"), ["BLOCKED"])

    def test_runtime_presence_is_noise_and_never_deleted(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        fake.set_repo_variable("fah-core", "HARNESS_PAUSED", "false")
        fake.set_repo_variable("fah-core", "HARNESS_TARGET_FAH_DOCS", "fah-docs")
        fake.set_repo_variable("fah-core", "HERMES_DISABLED_ROUTES", "x")
        text = config_text(
            FOO_VAR,
            extra="impure:\n  runtime_variables: [HERMES_DISABLED_ROUTES]\n",
        )
        _rec, result = run_reconcile(text, fake, "apply")
        noise = sorted(item.name for item in result.items if item.klass == "NOISE")
        self.assertEqual(
            noise,
            [
                "HARNESS_PAUSED",
                "HARNESS_TARGET_FAH_DOCS",
                "HERMES_DISABLED_ROUTES",
            ],
        )
        runtime_writes = [
            call
            for call in fake.write_calls()
            if "HARNESS_" in str(call[2])
        ]
        self.assertEqual(runtime_writes, [])
        self.assertIn("HARNESS_PAUSED", fake.repos["fah-core"]["variables"])
        self.assertIn(
            "HARNESS_TARGET_FAH_DOCS", fake.repos["fah-core"]["variables"]
        )

    def test_runtime_entry_defense_in_depth(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        fake.set_repo_variable("fah-core", "HARNESS_PAUSED", "false")
        config = make_config(config_text(FOO_VAR))
        config.variables["HARNESS_PAUSED"] = hc.VariableEntry(
            name="HARNESS_PAUSED",
            scope="repo",
            repos=("core",),
            value="x",
            resolved_value="x",
        )
        result = reconcile.Reconciler(config, fake, owner=OWNER).run("apply")
        self.assertIn("BLOCKED", _klass(result, "HARNESS_PAUSED"))
        self.assertEqual(
            [call for call in fake.write_calls() if "HARNESS_" in str(call[2])],
            [],
        )
        self.assertIn("HARNESS_PAUSED", fake.repos["fah-core"]["variables"])

    def test_shadow_repo_copy_preserved_when_org_unavailable(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        fake.set_repo_variable("fah-core", "ORG_SH", "repo-old")
        fake.org_forbidden = True
        _rec, result = run_reconcile(
            config_text(ORG_SHADOW_VAR), fake, "apply"
        )
        self.assertIn("ORG_SH", fake.repos["fah-core"]["variables"])
        actions = [item.action for item in result.items if item.name == "ORG_SH"]
        self.assertIn("shadow", actions)
        self.assertEqual([c for c in fake.write_calls() if c[0] == "DELETE"], [])

    def test_org_first_then_delete_source(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        fake.set_repo_variable("fah-core", "ORG_SH", "repo-old")
        _rec, result = run_reconcile(
            config_text(ORG_SHADOW_VAR), fake, "apply"
        )
        self.assertIn("ORG_SH", fake.org_variables)
        self.assertNotIn("ORG_SH", fake.repos["fah-core"]["variables"])
        create_index = next(
            i for i, call in enumerate(fake.calls) if call[0] == "POST"
        )
        delete_index = next(
            i for i, call in enumerate(fake.calls) if call[0] == "DELETE"
        )
        self.assertLess(create_index, delete_index, "upsert first, delete last")
        self.assertFalse(result.blocking)

    def test_visibility_change_patches_without_selected_ids(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        fake.set_org_variable("VIS", "x", visibility="all")
        text = config_text(
            """
            VIS:
              value: x
              scope: org
              repos: [core]
              visibility: private
            """
        )
        _rec, result = run_reconcile(text, fake, "apply")
        patches = [c for c in fake.write_calls() if c[0] == "PATCH"]
        self.assertEqual(len(patches), 1)
        self.assertEqual(patches[0][2]["visibility"], "private")
        self.assertNotIn("selected_repository_ids", patches[0][2])
        self.assertEqual(fake.org_variables["VIS"]["visibility"], "private")
        self.assertFalse(result.blocking)

    def test_org_to_repo_transition_deletes_org_after_repo_read_back(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        fake.set_org_variable("FOO", "org-old", visibility="all")
        fake.set_org_variable("BAR", "bar-value", visibility="all")
        # org probed because the file also declares an org entry (BAR);
        # FOO's org copy is then the source of the org -> repo transition.
        text = config_text(
            """
            FOO:
              value: bar
              scope: repo
              repos: [core]
            BAR:
              value: bar-value
              scope: org
              repos: [core]
              visibility: all
            """
        )
        _rec, result = run_reconcile(text, fake, "apply")
        self.assertEqual(
            fake.repos["fah-core"]["variables"]["FOO"]["value"], "bar"
        )
        self.assertNotIn("FOO", fake.org_variables)
        repo_write = next(
            i
            for i, call in enumerate(fake.calls)
            if call[0] == "POST" and call[1].startswith(f"/repos/{OWNER}")
        )
        org_delete = next(
            i
            for i, call in enumerate(fake.calls)
            if call[0] == "DELETE" and call[1].startswith(f"/orgs/{OWNER}")
        )
        self.assertLess(repo_write, org_delete, "repo upsert before org delete")
        self.assertFalse(result.blocking)

    def test_invisible_repo_blocks_without_writes(self) -> None:
        fake = FakeGitHub()  # fah-core отсутствует в installation
        _rec, result = run_reconcile(config_text(FOO_VAR), fake, "apply")
        self.assertEqual(_klass(result, "FOO"), ["BLOCKED"])
        self.assertEqual(fake.write_calls(), [])

    def test_read_back_mismatch_blocks_without_source_delete(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        fake.set_org_variable("ORG_SH", "old", visibility="all")
        fake.set_repo_variable("fah-core", "ORG_SH", "repo-old")
        fake.patch_noop = True  # PATCH принимается, но значение не меняется
        _rec, result = run_reconcile(
            config_text(ORG_SHADOW_VAR), fake, "apply"
        )
        self.assertIn("BLOCKED", _klass(result, "ORG_SH"))
        self.assertIn("ORG_SH", fake.repos["fah-core"]["variables"])
        self.assertEqual(
            [c for c in fake.write_calls() if c[0] == "DELETE"], []
        )

    def test_update_cas_mismatch_blocks_without_patch(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        fake.set_repo_variable("fah-core", "FOO", "old")
        fake.before_get[
            f"/repos/{OWNER}/fah-core/actions/variables/FOO"
        ] = lambda api: api.touch_repo_variable(
            "fah-core", "FOO", value="concurrent"
        )
        _rec, result = run_reconcile(config_text(FOO_VAR), fake, "apply")
        self.assertEqual(_klass(result, "FOO"), ["BLOCKED"])
        self.assertEqual([c for c in fake.write_calls() if c[0] == "PATCH"], [])
        self.assertEqual(
            fake.repos["fah-core"]["variables"]["FOO"]["value"], "concurrent"
        )

    def test_copy_in_other_registry_repo_is_not_deleted(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        fake.add_repo("fah-work")
        fake.set_repo_variable("fah-work", "FOO", "leftover")
        # fah-work сканируется, потому что в файле есть запись и на него.
        text = config_text(
            """
            FOO:
              value: bar
              scope: repo
              repos: [core]
            BAR:
              value: bar-value
              scope: repo
              repos: [work]
            """
        )
        _rec, result = run_reconcile(text, fake, "apply")
        self.assertIn("FOO", fake.repos["fah-work"]["variables"])
        self.assertTrue(
            any(
                item.klass == "UNMANAGED"
                and item.repo == "fah-work"
                and item.name == "FOO"
                for item in result.items
            )
        )
        self.assertFalse(
            any(
                c[0] == "DELETE" and "/fah-work/" in c[1]
                for c in fake.write_calls()
            )
        )
        unmanaged = [
            item
            for item in result.items
            if item.klass == "UNMANAGED" and item.name == "FOO"
        ]
        self.assertTrue(unmanaged)
        # repo -> repo переход §7.6 не выполняется без индекса (§11 Q2):
        # ограничение явно видно в отчёте.
        self.assertTrue(any("§11 Q2" in item.reason for item in unmanaged))

    def test_absent_runtime_name_is_refused(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        fake.set_repo_variable("fah-core", "HARNESS_PAUSED", "false")
        config = make_config(config_text(FOO_VAR))
        config.variables["HARNESS_PAUSED"] = hc.VariableEntry(
            name="HARNESS_PAUSED",
            scope="repo",
            repos=("core",),
            state="absent",
        )
        result = reconcile.Reconciler(config, fake, owner=OWNER).run("apply")
        self.assertIn("BLOCKED", _klass(result, "HARNESS_PAUSED"))
        self.assertIn("HARNESS_PAUSED", fake.repos["fah-core"]["variables"])
        self.assertEqual([c for c in fake.write_calls() if c[0] == "DELETE"], [])

    def test_secrets_endpoint_never_called(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        fake.set_org_variable("ORG_X", "org-value", visibility="all")
        run_reconcile(config_text(ORG_VAR + FOO_VAR), fake, "apply")
        self.assertTrue(fake.calls)
        self.assertEqual(
            [call for call in fake.calls if "/secrets" in call[1]], []
        )

    def test_unreadable_target_blocks_all_repo_writes(self) -> None:
        # R20 строго: набор целевых репо не подтверждён -> ни одной записи.
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        fake.add_repo("fah-work", vars_forbidden=True)
        text = config_text(
            """
            FOO:
              value: bar
              scope: repo
              repos: [core, work]
            """
        )
        _rec, result = run_reconcile(text, fake, "apply")
        self.assertEqual(fake.write_calls(), [])
        self.assertNotIn("FOO", fake.repos["fah-core"]["variables"])
        self.assertEqual(_klass(result, "FOO"), ["BLOCKED", "BLOCKED"])

    def test_unreadable_target_keeps_already_desired_copy(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        fake.add_repo("fah-work", vars_forbidden=True)
        fake.set_repo_variable("fah-core", "FOO", "bar")
        text = config_text(
            """
            FOO:
              value: bar
              scope: repo
              repos: [core, work]
            """
        )
        _rec, result = run_reconcile(text, fake, "apply")
        self.assertEqual(fake.write_calls(), [])
        self.assertEqual(_klass(result, "FOO"), ["SKIP", "BLOCKED"])

    def test_update_value_hash_is_observed_not_desired(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        fake.set_repo_variable("fah-core", "FOO", "old")
        _rec, result = run_reconcile(config_text(FOO_VAR), fake, "verify")
        item = next(i for i in result.items if i.name == "FOO")
        self.assertEqual((item.klass, item.action), ("DRIFT", "update"))
        self.assertEqual(item.value_hash, reconcile.hash_value("old"))
        self.assertNotEqual(item.value_hash, reconcile.hash_value("bar"))
        first_marker = reconcile.report_marker(reconcile.report_payload(result))
        # Реальное значение изменилось -> меняется hash и маркер отчёта.
        fake.touch_repo_variable("fah-core", "FOO", value="older")
        _rec2, result2 = run_reconcile(config_text(FOO_VAR), fake, "verify")
        second_marker = reconcile.report_marker(reconcile.report_payload(result2))
        self.assertNotEqual(first_marker, second_marker)


# ---------------------------------------------------------------------------
# Managed index: harness.lock.yml (repo -> repo переход, §7.6/§11 Q2)
# ---------------------------------------------------------------------------


class LockIndexTest(unittest.TestCase):
    MOVE = """
    FOO:
      value: bar
      scope: repo
      repos: [work]
    """

    def _fake(self) -> FakeGitHub:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        fake.add_repo("fah-work")
        fake.set_repo_variable("fah-core", "FOO", "bar")
        return fake

    def _lock(
        self,
        *,
        repos: tuple[str, ...] = ("fah-core",),
        value: str = "bar",
        harness_schema: str = "1",
    ) -> reconcile.LockConfig:
        digest = reconcile.hash_value(value)
        return make_lock(
            {"FOO": ("repo", {repo: digest for repo in repos})},
            harness_schema=harness_schema,
        )

    def test_lock_repo_to_repo_moves_and_deletes_source(self) -> None:
        fake = self._fake()
        _rec, result = run_reconcile(
            config_text(self.MOVE), fake, "apply", lock=self._lock()
        )
        self.assertEqual(
            fake.repos["fah-work"]["variables"]["FOO"]["value"], "bar"
        )
        self.assertNotIn("FOO", fake.repos["fah-core"]["variables"])
        create = next(i for i, c in enumerate(fake.calls) if c[0] == "POST")
        delete = next(i for i, c in enumerate(fake.calls) if c[0] == "DELETE")
        self.assertLess(create, delete, "upsert dest first, delete source last")
        cas_read = max(
            i
            for i, c in enumerate(fake.calls)
            if c[0] == "GET"
            and c[1] == f"/repos/{OWNER}/fah-core/actions/variables/FOO"
            and i < delete
        )
        self.assertLess(cas_read, delete, "CAS re-read before DELETE")
        self.assertFalse(result.blocking)

    def test_second_apply_with_lock_is_zero_writes(self) -> None:
        fake = self._fake()
        lock = self._lock()
        run_reconcile(config_text(self.MOVE), fake, "apply", lock=lock)
        before = len(fake.calls)
        _rec, result = run_reconcile(
            config_text(self.MOVE), fake, "apply", lock=lock
        )
        self.assertEqual(fake.write_calls(since=before), [])
        self.assertFalse(result.blocking)

    def test_lock_value_mismatch_blocks_without_delete(self) -> None:
        fake = self._fake()
        fake.touch_repo_variable("fah-core", "FOO", value="changed")
        _rec, result = run_reconcile(
            config_text(self.MOVE), fake, "apply", lock=self._lock()
        )
        self.assertIn("BLOCKED", _klass(result, "FOO"))
        self.assertEqual(
            [c for c in fake.write_calls() if c[0] == "DELETE"], []
        )
        self.assertEqual(
            fake.repos["fah-core"]["variables"]["FOO"]["value"], "changed"
        )

    def test_lock_schema_mismatch_is_config_before_api(self) -> None:
        # D3: mismatch harness_schema = CONFIG exit 1 во всех режимах,
        # до любых API-вызовов (в plan это не exit 0, не BLOCKED).
        fake = self._fake()
        lock_text = lock_yaml(
            {"FOO": ("repo", {"fah-core": reconcile.hash_value("bar")})},
            harness_schema="2",
        )
        for mode in ([], ["--plan"], ["--verify"], ["--apply"]):
            with self.subTest(mode=mode):
                code = run_cli(
                    config_text(self.MOVE),
                    fake,
                    mode,
                    env=APPLY_ENV,
                    lock_text=lock_text,
                )
                self.assertEqual(code, 1)
        self.assertEqual(fake.calls, [])
        self.assertIn("FOO", fake.repos["fah-core"]["variables"])

    def test_read_back_failure_blocks_lock_source_delete(self) -> None:
        fake = self._fake()
        path = f"/repos/{OWNER}/fah-work/actions/variables/FOO"

        def corrupt_after_create(api: FakeGitHub) -> None:
            if not any(call[0] == "POST" for call in api.calls):
                api.before_get[path] = corrupt_after_create
                return
            api.repos["fah-work"]["variables"]["FOO"]["value"] = "corrupted"

        fake.before_get[path] = corrupt_after_create
        _rec, result = run_reconcile(
            config_text(self.MOVE), fake, "apply", lock=self._lock()
        )
        self.assertIn("BLOCKED", _klass(result, "FOO"))
        self.assertEqual(
            [c for c in fake.write_calls() if c[0] == "DELETE"], []
        )
        self.assertIn("FOO", fake.repos["fah-core"]["variables"])

    def test_lock_source_cas_mismatch_blocks_delete(self) -> None:
        fake = self._fake()
        source = f"/repos/{OWNER}/fah-core/actions/variables/FOO"
        fake.before_get[source] = lambda api: api.touch_repo_variable(
            "fah-core", "FOO", value="concurrent"
        )
        _rec, result = run_reconcile(
            config_text(self.MOVE), fake, "apply", lock=self._lock()
        )
        self.assertIn("BLOCKED", _klass(result, "FOO"))
        self.assertEqual(
            [c for c in fake.write_calls() if c[0] == "DELETE"], []
        )
        self.assertEqual(
            fake.repos["fah-core"]["variables"]["FOO"]["value"], "concurrent"
        )

    def test_destination_blocked_keeps_lock_source(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        fake.add_repo("fah-work", vars_forbidden=True)
        fake.add_repo("fah-verify")
        fake.set_repo_variable("fah-verify", "FOO", "bar")
        text = config_text(
            """
            FOO:
              value: bar
              scope: repo
              repos: [core, work]
            """
        )
        _rec, result = run_reconcile(
            text, fake, "apply", lock=self._lock(repos=("fah-verify",))
        )
        self.assertIn("BLOCKED", _klass(result, "FOO"))
        self.assertIn("FOO", fake.repos["fah-verify"]["variables"])
        self.assertEqual(
            [c for c in fake.write_calls() if c[0] == "DELETE"], []
        )

    def test_lock_repo_not_in_registry_blocks(self) -> None:
        fake = self._fake()
        _rec, result = run_reconcile(
            config_text(self.MOVE),
            fake,
            "apply",
            lock=self._lock(repos=("fah-unknown",)),
        )
        blocked = [
            item
            for item in result.items
            if item.klass == "BLOCKED" and item.repo == "fah-unknown"
        ]
        self.assertTrue(blocked)
        self.assertEqual(
            [c for c in fake.write_calls() if c[0] == "DELETE"], []
        )

    def test_invalid_lock_is_config_error(self) -> None:
        with self.assertRaises(hc.ConfigError):
            make_lock({"FOO": ("repo", {"fah-core": "NOT-A-HASH"})})
        with self.assertRaises(hc.ConfigError):
            make_lock({"HARNESS_PAUSED": ("repo", {"fah-core": "a" * 16})})

    def test_load_lock_from_disk(self) -> None:
        text = lock_yaml(
            {"FOO": ("repo", {"fah-core": reconcile.hash_value("bar")})}
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "harness.lock.yml"
            path.write_text(text, encoding="utf-8")
            lock = reconcile.load_lock(path)
            self.assertIsNone(reconcile.load_lock(Path(tmp) / "missing.yml"))
        assert lock is not None
        self.assertEqual(
            lock.variables["FOO"].copies,
            {"fah-core": reconcile.hash_value("bar")},
        )
        self.assertEqual(lock.harness_schema, "1")

    def test_cli_uses_lock_next_to_config(self) -> None:
        fake = self._fake()
        code = run_cli(
            config_text(self.MOVE),
            fake,
            ["--apply"],
            env=APPLY_ENV,
            lock_text=lock_yaml(
                {"FOO": ("repo", {"fah-core": reconcile.hash_value("bar")})}
            ),
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            fake.repos["fah-work"]["variables"]["FOO"]["value"], "bar"
        )
        self.assertNotIn("FOO", fake.repos["fah-core"]["variables"])

    def test_cli_invalid_lock_exits_1_without_api_calls(self) -> None:
        fake = self._fake()
        code = run_cli(
            config_text(FOO_VAR),
            fake,
            ["--verify"],
            env={},
            lock_text='lock_version: "1"\nharness_schema: "1"\nvariables: {}\n',
        )
        self.assertEqual(code, 0)
        self.assertTrue(fake.calls)
        broken = FakeGitHub()
        broken.add_repo("fah-core")
        code = run_cli(
            config_text(self.MOVE),
            broken,
            ["--verify"],
            env={},
            lock_text='lock_version: "9"\nharness_schema: "1"\nvariables: {}\n',
        )
        self.assertEqual(code, 1)
        self.assertEqual(broken.calls, [], "CONFIG: lock читается до API")

    def test_corrupt_lock_is_config_error_without_crash(self) -> None:
        # D6: битый lock fail-closed, но reconcile не падает traceback'ом.
        fake = self._fake()
        for corrupt in (
            "variables: [not-a-mapping\n",
            'lock_version: "1"\nharness_schema: "1"\nvariables: {FOO: 1}\n',
            'lock_version: "1"\nharness_schema: "1"\nvariables:\n  FOO:\n'
            "    scope: repo\n    copies:\n      fah-core: NOT-A-HASH\n",
        ):
            with self.subTest(corrupt=corrupt):
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    code = run_cli(
                        config_text(self.MOVE),
                        fake,
                        ["--verify"],
                        env={},
                        lock_text=corrupt,
                    )
                self.assertEqual(code, 1)
                self.assertIn("CONFIG", stderr.getvalue())
        self.assertEqual(fake.calls, [])
        self.assertIn("FOO", fake.repos["fah-core"]["variables"])

    def test_cli_missing_explicit_lock_is_config_error(self) -> None:
        fake = self._fake()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "harness.yml"
            path.write_text(config_text(FOO_VAR), encoding="utf-8")
            code = reconcile.main(
                [
                    "--config",
                    str(path),
                    "--lock",
                    str(Path(tmp) / "missing.lock.yml"),
                    "--verify",
                ],
                env={},
                api=fake,
            )
        self.assertEqual(code, 1)
        self.assertEqual(fake.calls, [])

    def test_write_lock_renders_roundtrippable_index(self) -> None:
        config = make_config(config_text(FOO_VAR))
        text = reconcile.render_lock(config)
        self.assertNotIn("bar", text, "lock is value-free")
        self.assertIn(
            '"fah-core": "' + reconcile.hash_value("bar") + '"', text
        )
        loaded = hc.load_strict(
            text.encode("utf-8"), filename="harness.lock.yml"
        )
        lock = reconcile.parse_lock(loaded.data)
        self.assertEqual(lock.harness_schema, "1")
        self.assertEqual(lock.variables["FOO"].scope, "repo")
        self.assertEqual(
            lock.variables["FOO"].copies,
            {"fah-core": reconcile.hash_value("bar")},
        )
        self.assertEqual(reconcile.render_lock(config, lock), text)
        fake = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "harness.yml"
            path.write_text(config_text(FOO_VAR), encoding="utf-8")
            out = Path(tmp) / "harness.lock.yml"
            code = reconcile.main(
                ["--config", str(path), "--write-lock", str(out)],
                env={},
                api=fake,
            )
            self.assertEqual(code, 0)
            self.assertEqual(fake.calls, [], "--write-lock не ходит в GitHub")
            self.assertEqual(out.read_text(encoding="utf-8"), text)

    # -- D1/D2/D4/D5/D7: merge/prune, absent, per-copy, read-back ----------

    ABSENT = """
    FOO:
      state: absent
      scope: repo
      repos: [work]
    """

    def _parse_text(self, text: str) -> reconcile.LockConfig:
        return reconcile.parse_lock(
            hc.load_strict(
                text.encode("utf-8"), filename="harness.lock.yml"
            ).data
        )

    def test_write_lock_merges_pending_source(self) -> None:
        # D1: --write-lock не выбрасывает старый источник repo -> repo.
        config = make_config(config_text(self.MOVE))
        existing = make_lock(
            {"FOO": ("repo", {"fah-core": reconcile.hash_value("bar")})}
        )
        lock = self._parse_text(reconcile.render_lock(config, existing))
        self.assertEqual(
            lock.variables["FOO"].copies,
            {
                "fah-core": reconcile.hash_value("bar"),
                "fah-work": reconcile.hash_value("bar"),
            },
        )

    def test_write_lock_prune_drops_pending_source(self) -> None:
        # D1: удаление источника — только явным --prune.
        config = make_config(config_text(self.MOVE))
        existing = make_lock(
            {"FOO": ("repo", {"fah-core": reconcile.hash_value("bar")})}
        )
        lock = self._parse_text(
            reconcile.render_lock(config, existing, prune=True)
        )
        self.assertEqual(
            lock.variables["FOO"].copies,
            {"fah-work": reconcile.hash_value("bar")},
        )

    def test_write_lock_keeps_undeclared_entry_until_prune(self) -> None:
        config = make_config(config_text(self.MOVE))
        existing = make_lock({"OLD": ("repo", {"fah-core": "a" * 16})})
        kept = self._parse_text(reconcile.render_lock(config, existing))
        self.assertIn("OLD", kept.variables)
        pruned = self._parse_text(
            reconcile.render_lock(config, existing, prune=True)
        )
        self.assertNotIn("OLD", pruned.variables)

    def test_write_lock_prune_keeps_absent_copies(self) -> None:
        # prune не трогает копии absent-записи: они авторизуют CAS-delete
        # источника. Без lock absent-запись в lock не добавляется.
        config = make_config(config_text(self.ABSENT))
        self.assertNotIn(
            "FOO", self._parse_text(reconcile.render_lock(config)).variables
        )
        existing = make_lock(
            {
                "FOO": ("repo", {"fah-core": reconcile.hash_value("bar")}),
                "OLD": ("repo", {"fah-work": "a" * 16}),
            }
        )
        pruned = self._parse_text(
            reconcile.render_lock(config, existing, prune=True)
        )
        self.assertEqual(
            pruned.variables["FOO"].copies,
            {"fah-core": reconcile.hash_value("bar")},
        )
        self.assertNotIn("OLD", pruned.variables)

    def test_write_lock_cli_merges_existing_file(self) -> None:
        fake = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "harness.yml"
            path.write_text(config_text(self.MOVE), encoding="utf-8")
            out = Path(tmp) / "harness.lock.yml"
            out.write_text(
                lock_yaml(
                    {"FOO": ("repo", {"fah-core": reconcile.hash_value("bar")})}
                ),
                encoding="utf-8",
            )
            code = reconcile.main(
                ["--config", str(path), "--write-lock", str(out)],
                env={},
                api=fake,
            )
            self.assertEqual(code, 0)
            lock = reconcile.load_lock(out)
        assert lock is not None
        self.assertEqual(
            set(lock.variables["FOO"].copies), {"fah-core", "fah-work"}
        )
        self.assertEqual(fake.calls, [])

    def test_write_lock_rejects_other_basename(self) -> None:
        # D7: запись только в файл с basename harness.lock.yml.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "harness.yml"
            path.write_text(config_text(FOO_VAR), encoding="utf-8")
            out = Path(tmp) / "other.yml"
            with contextlib.redirect_stderr(io.StringIO()):
                code = reconcile.main(
                    ["--config", str(path), "--write-lock", str(out)],
                    env={},
                    api=FakeGitHub(),
                )
            self.assertEqual(code, 1)
            self.assertFalse(out.exists())

    def test_write_lock_is_mutually_exclusive_with_modes(self) -> None:
        # D7: --write-lock не комбинируется с --apply/--verify/--report-to.
        for extra in (
            ["--plan"],
            ["--apply"],
            ["--verify"],
            ["--report-to", "acme/repo#1"],
        ):
            with self.subTest(extra=extra):
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit):
                        reconcile.main(["--write-lock", "harness.lock.yml", *extra])

    def test_write_lock_is_atomic_on_replace_failure(self) -> None:
        # D7: temp + os.replace; при сбое старый файл цел, temp убран.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "harness.yml"
            path.write_text(config_text(FOO_VAR), encoding="utf-8")
            out = Path(tmp) / "harness.lock.yml"
            old = lock_yaml({})
            out.write_text(old, encoding="utf-8")
            with mock.patch.object(
                reconcile.os, "replace", side_effect=OSError("boom")
            ):
                with contextlib.redirect_stderr(io.StringIO()):
                    code = reconcile.main(
                        ["--config", str(path), "--write-lock", str(out)],
                        env={},
                        api=FakeGitHub(),
                    )
            self.assertEqual(code, 1)
            self.assertEqual(out.read_text(encoding="utf-8"), old)
            leftovers = [
                item.name
                for item in Path(tmp).iterdir()
                if item.name.startswith(".harness.lock.yml.")
            ]
            self.assertEqual(leftovers, [])

    def test_per_copy_hashes_roundtrip(self) -> None:
        # D4: hash на каждую копию; pending source не перезаписывается
        # значением declared-копии при merge.
        text = lock_yaml(
            {"FOO": ("repo", {"fah-core": "a" * 16, "fah-work": "b" * 16})}
        )
        lock = self._parse_text(text)
        self.assertEqual(
            lock.variables["FOO"].copies,
            {"fah-core": "a" * 16, "fah-work": "b" * 16},
        )
        config = make_config(config_text(self.MOVE))
        merged = self._parse_text(reconcile.render_lock(config, lock))
        self.assertEqual(merged.variables["FOO"].copies["fah-core"], "a" * 16)
        self.assertEqual(
            merged.variables["FOO"].copies["fah-work"],
            reconcile.hash_value("bar"),
        )

    def test_org_copy_locus_parses(self) -> None:
        lock = make_lock({"ORG_X": ("org", {reconcile.LOCK_ORG_COPY: "a" * 16})})
        self.assertEqual(lock.variables["ORG_X"].copies, {"$org": "a" * 16})

    def test_old_lock_format_is_config_error(self) -> None:
        # Формат #65 (harness_version/repos/value_hash) не трактуется.
        text = (
            'lock_version: "1"\nharness_version: "1"\nvariables:\n'
            "  FOO:\n    scope: repo\n    repos: [fah-core]\n"
            '    value_hash: "' + "a" * 16 + '"\n'
        )
        loaded = hc.load_strict(text.encode("utf-8"), filename="harness.lock.yml")
        with self.assertRaises(hc.ConfigError):
            reconcile.parse_lock(loaded.data)

    def test_write_lock_schema_mismatch_is_config_unless_prune(self) -> None:
        # D3: mismatch схемы = CONFIG и для --write-lock; --prune = явная
        # полная перегенерация.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "harness.yml"
            path.write_text(config_text(FOO_VAR), encoding="utf-8")
            out = Path(tmp) / "harness.lock.yml"
            old = lock_yaml({}, harness_schema="2")
            out.write_text(old, encoding="utf-8")
            with contextlib.redirect_stderr(io.StringIO()):
                code = reconcile.main(
                    ["--config", str(path), "--write-lock", str(out)],
                    env={},
                    api=FakeGitHub(),
                )
            self.assertEqual(code, 1)
            self.assertEqual(out.read_text(encoding="utf-8"), old)
            with contextlib.redirect_stderr(io.StringIO()):
                code = reconcile.main(
                    [
                        "--config",
                        str(path),
                        "--write-lock",
                        str(out),
                        "--prune",
                    ],
                    env={},
                    api=FakeGitHub(),
                )
            self.assertEqual(code, 0)
            lock = reconcile.load_lock(out)
        assert lock is not None
        self.assertEqual(
            lock.variables["FOO"].copies,
            {"fah-core": reconcile.hash_value("bar")},
        )

    def test_prune_requires_write_lock(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                reconcile.main(["--prune"])

    def test_absent_lock_copy_outside_declared_repos_is_deleted(self) -> None:
        # D2: absent CAS-удаляет lock-копии вне declared repos.
        fake = self._fake()
        fake.set_repo_variable("fah-work", "FOO", "bar")
        _rec, result = run_reconcile(
            config_text(self.ABSENT), fake, "apply", lock=self._lock()
        )
        self.assertNotIn("FOO", fake.repos["fah-core"]["variables"])
        self.assertNotIn("FOO", fake.repos["fah-work"]["variables"])
        deletes = [c for c in fake.write_calls() if c[0] == "DELETE"]
        self.assertEqual(len(deletes), 2, "одна копия = один DELETE")
        self.assertFalse(result.blocking)

    def test_absent_lock_hash_mismatch_blocks_without_delete(self) -> None:
        fake = self._fake()
        fake.set_repo_variable("fah-work", "FOO", "bar")
        fake.touch_repo_variable("fah-core", "FOO", value="changed")
        _rec, result = run_reconcile(
            config_text(self.ABSENT), fake, "apply", lock=self._lock()
        )
        self.assertIn("BLOCKED", _klass(result, "FOO"))
        self.assertEqual(
            fake.repos["fah-core"]["variables"]["FOO"]["value"], "changed"
        )
        core_deletes = [
            c
            for c in fake.write_calls()
            if c[0] == "DELETE" and "fah-core" in c[1]
        ]
        self.assertEqual(core_deletes, [])
        self.assertNotIn("FOO", fake.repos["fah-work"]["variables"])

    def test_name_removed_from_config_is_info_without_delete(self) -> None:
        # D2/D6: stale-имя в lock = явный INFO, не молчаливый игнор.
        fake = self._fake()
        _rec, result = run_reconcile(
            config_text(""), fake, "apply", lock=self._lock()
        )
        self.assertEqual(_klass(result, "FOO"), ["INFO"])
        self.assertEqual([c for c in fake.write_calls() if c[0] == "DELETE"], [])
        self.assertIn("FOO", fake.repos["fah-core"]["variables"])

    def test_lock_scope_mismatch_is_info_without_delete(self) -> None:
        # D6: scope mismatch = INFO, lock не авторизует удаление.
        fake = self._fake()
        lock = make_lock(
            {
                "FOO": (
                    "org",
                    {reconcile.LOCK_ORG_COPY: reconcile.hash_value("bar")},
                )
            }
        )
        _rec, result = run_reconcile(
            config_text(self.MOVE), fake, "apply", lock=lock
        )
        self.assertIn("INFO", _klass(result, "FOO"))
        self.assertNotIn("BLOCKED", _klass(result, "FOO"))
        self.assertEqual([c for c in fake.write_calls() if c[0] == "DELETE"], [])
        self.assertIn("FOO", fake.repos["fah-core"]["variables"])

    def test_post_delete_read_back_200_blocks_with_exactly_one_delete(self) -> None:
        # D5: DELETE прошёл, но GET всё ещё 200 -> BLOCKED, без второго DELETE.
        fake = self._fake()
        fake.delete_noop = True
        _rec, result = run_reconcile(
            config_text(self.MOVE), fake, "apply", lock=self._lock()
        )
        self.assertIn("BLOCKED", _klass(result, "FOO"))
        deletes = [c for c in fake.write_calls() if c[0] == "DELETE"]
        self.assertEqual(len(deletes), 1)
        self.assertIn("FOO", fake.repos["fah-core"]["variables"])

    def test_post_delete_read_back_error_blocks(self) -> None:
        # D5: ошибка post-delete GET -> BLOCKED (не «deleted»).
        fake = self._fake()
        source = f"/repos/{OWNER}/fah-core/actions/variables/FOO"

        def fail_after_delete(api: FakeGitHub) -> None:
            if any(call[0] == "DELETE" for call in api.calls):
                raise GitHubError(500, "boom", source)
            api.before_get[source] = fail_after_delete

        fake.before_get[source] = fail_after_delete
        _rec, result = run_reconcile(
            config_text(self.MOVE), fake, "apply", lock=self._lock()
        )
        self.assertIn("BLOCKED", _klass(result, "FOO"))
        deletes = [c for c in fake.write_calls() if c[0] == "DELETE"]
        self.assertEqual(len(deletes), 1)


# ---------------------------------------------------------------------------
# CLI guard, drift mode, JSON
# ---------------------------------------------------------------------------


class CliTest(unittest.TestCase):
    def test_apply_forbidden_on_pr_ref(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        code = run_cli(
            config_text(FOO_VAR),
            fake,
            ["--apply"],
            env={
                "GITHUB_REF": "refs/pull/7/merge",
                "GITHUB_EVENT_NAME": "workflow_dispatch",
            },
        )
        self.assertEqual(code, 0)
        self.assertEqual(fake.calls, [], "validate-only: no API calls on PR ref")

    def test_apply_forbidden_on_push_event(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        code = run_cli(
            config_text(FOO_VAR),
            fake,
            ["--apply"],
            env={
                "GITHUB_REF": "refs/heads/main",
                "GITHUB_EVENT_NAME": "push",
            },
        )
        self.assertEqual(code, 0)
        self.assertEqual(fake.calls, [])

    def test_apply_allowed_on_main_dispatch(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        code = run_cli(config_text(FOO_VAR), fake, ["--apply"], env=APPLY_ENV)
        self.assertEqual(code, 0)
        self.assertTrue(fake.write_calls())

    def test_drift_is_always_blocking(self) -> None:
        text = config_text(FOO_VAR)
        drifting = FakeGitHub()
        drifting.add_repo("fah-core")
        drifting.set_repo_variable("fah-core", "FOO", "old")
        self.assertEqual(
            run_cli(text, drifting, ["--verify"], env={}),
            1,
            "verify with drift is always blocking",
        )
        plan = FakeGitHub()
        plan.add_repo("fah-core")
        plan.set_repo_variable("fah-core", "FOO", "old")
        self.assertEqual(
            run_cli(text, plan, ["--plan"], env={}),
            0,
            "plan is a read-only preview: exit 0",
        )

    def test_mode_flag_is_rejected(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                run_cli(
                    config_text(FOO_VAR),
                    fake,
                    ["--verify", "--mode", "report"],
                    env={},
                )
        self.assertEqual(caught.exception.code, 2)
        self.assertEqual(fake.calls, [], "argparse rejects before API calls")

    def test_json_out_is_machine_readable_and_value_free(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        fake.set_repo_variable("fah-core", "FOO", "old-secret-ish-value")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(
            io.StringIO()
        ):
            code = run_cli(
                config_text(FOO_VAR), fake, ["--verify", "--json-out", "-"], env={}
            )
        self.assertEqual(code, 1)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["mode"], "verify")
        self.assertTrue(payload["blocking"])
        self.assertIn("DRIFT", payload["classes"])
        self.assertNotIn("old-secret-ish-value", out.getvalue())
        self.assertNotIn("bar", out.getvalue())

    def test_config_error_exits_1_without_api_calls(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        text = config_text(
            """
            BAD:
              value: x
              scope: repo
              repos: [core]
              visibility: all
            """
        )
        code = run_cli(text, fake, ["--verify"], env={})
        self.assertEqual(code, 1)
        self.assertEqual(fake.calls, [], "CONFIG не делает API-вызовов")

    def test_issue_unavailable_still_exits_blocking(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        fake.set_repo_variable("fah-core", "FOO", "old")
        comments = (
            "/repos/acme/fah-manage-settings/issues/15/comments"
            "?per_page=100&page=1"
        )
        fake.before_get[comments] = lambda api: (_ for _ in ()).throw(
            GitHubError(403, "forbidden", "comments")
        )
        with contextlib.redirect_stderr(io.StringIO()):
            code = run_cli(
                config_text(FOO_VAR),
                fake,
                ["--verify", "--report-to", "acme/fah-manage-settings#15"],
                env={},
            )
        self.assertEqual(code, 1, "W7: недоступный issue не отменяет blocking")


# ---------------------------------------------------------------------------
# Исполнение: лимиты и ретраи read-back
# ---------------------------------------------------------------------------


class ExecutionSafetyTest(unittest.TestCase):
    def test_execution_pagination_limit_blocks_without_traceback(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core", repo_id=101)
        fake.add_repo("fah-work", repo_id=102)
        fake.set_org_variable(
            "VIS", "x", visibility="selected", selected_ids=set(range(200, 215))
        )
        reconciler = reconcile.Reconciler(
            make_config(config_text(SELECTED_VAR)), fake, owner=OWNER
        )
        reconciler.build()  # план читает 15 ids при cap 10 000
        with mock.patch.object(reconcile, "MAX_OBJECTS", 5):
            reconciler.execute()  # CAS-перечитывание упирается в cap
        items = [item for item in reconciler.items if item.name == "VIS"]
        self.assertEqual(items[-1].klass, "BLOCKED")
        self.assertIn("exceeded", items[-1].reason)
        self.assertEqual(fake.write_calls(), [])

    def test_execution_selected_403_blocks_without_traceback(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core", repo_id=101)
        fake.add_repo("fah-work", repo_id=102)
        fake.set_org_variable(
            "VIS", "x", visibility="selected", selected_ids={999}
        )
        reconciler = reconcile.Reconciler(
            make_config(config_text(SELECTED_VAR)), fake, owner=OWNER
        )
        reconciler.build()
        fake.selected_repositories_error = 403
        reconciler.execute()
        items = [item for item in reconciler.items if item.name == "VIS"]
        self.assertEqual(items[-1].klass, "BLOCKED")
        self.assertEqual(fake.write_calls(), [])

    def test_execution_limit_after_partial_writes_exits_blocking(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core", repo_id=101)
        fake.add_repo("fah-work", repo_id=102)
        fake.set_org_variable("ORG_A", "a-old", visibility="all")
        fake.set_org_variable(
            "VIS", "x", visibility="selected", selected_ids=set(range(200, 215))
        )
        text = config_text(
            """
            ORG_A:
              value: a-new
              scope: org
              repos: [core]
              visibility: all
            VIS:
              value: x
              scope: org
              repos: [core]
              visibility: selected
              selected_repos: [core, work]
            """
        )
        reconciler = reconcile.Reconciler(make_config(text), fake, owner=OWNER)
        reconciler.build()
        with mock.patch.object(reconcile, "MAX_OBJECTS", 5):
            reconciler.execute()  # ORG_A записан, VIS упирается в cap
        self.assertEqual(fake.org_variables["ORG_A"]["value"], "a-new")
        items = {item.name: item for item in reconciler.items}
        self.assertEqual(items["ORG_A"].klass, "SKIP")
        self.assertEqual(items["VIS"].klass, "BLOCKED")
        result = reconcile.ReconcileResult("apply", list(reconciler.items))
        self.assertTrue(result.blocking)
        self.assertEqual(result.exit_code(), 1)

    def test_read_back_retries_once_on_5xx(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        path = f"/repos/{OWNER}/fah-core/actions/variables/FOO"

        def fail_read_back(api: FakeGitHub) -> None:
            if any(call[0] == "POST" for call in api.calls):
                raise GitHubError(500, "transient", path)
            api.before_get[path] = fail_read_back

        fake.before_get[path] = fail_read_back
        _rec, result = run_reconcile(config_text(FOO_VAR), fake, "apply")
        self.assertEqual(
            len([c for c in fake.calls if c[0] == "POST"]), 1, "ровно один POST"
        )
        gets = [c for c in fake.calls if c[0] == "GET" and c[1] == path]
        self.assertEqual(len(gets), 3, "pre-read + 5xx + успешный retry")
        self.assertFalse(result.blocking)
        self.assertEqual(_klass(result, "FOO"), ["SKIP"])


# ---------------------------------------------------------------------------
# Drift-отчёт: маркер, hash, один комментарий, дедуп
# ---------------------------------------------------------------------------


class DriftReportTest(unittest.TestCase):
    DEST = ("acme", "fah-manage-settings", 15)

    def _payload(self, value: str = "bar") -> dict:
        item = reconcile.Item(
            name="FOO",
            scope="repo",
            klass="DRIFT",
            action="create",
            repo="fah-core",
            reason="missing",
            value_hash=reconcile.hash_value(value),
        )
        return reconcile.report_payload(
            reconcile.ReconcileResult("verify", [item])
        )

    def test_marker_prefix_stable_and_value_sensitive(self) -> None:
        first = reconcile.report_marker(self._payload("bar"))
        second = reconcile.report_marker(self._payload("bar"))
        changed = reconcile.report_marker(self._payload("baz"))
        self.assertTrue(first.startswith("<!-- harness-yml-drift:"))
        self.assertEqual(first, second)
        self.assertNotEqual(first, changed)

    def test_report_never_contains_values(self) -> None:
        payload = self._payload("SuperSecretValue")
        body = reconcile.render_comment(
            payload, marker=reconcile.report_marker(payload)
        )
        self.assertNotIn("SuperSecretValue", body)
        self.assertNotIn("SuperSecretValue", reconcile.canonical_report(payload))

    def test_single_comment_created_then_updated(self) -> None:
        fake = FakeGitHub()
        payload = self._payload()
        self.assertTrue(reconcile.publish_report(fake, self.DEST, payload))
        self.assertEqual(len([c for c in fake.calls if c[0] == "POST"]), 1)
        before = len(fake.calls)
        self.assertTrue(reconcile.publish_report(fake, self.DEST, payload))
        self.assertEqual(
            [c for c in fake.calls[before:] if c[0] != "GET"],
            [],
            "same hash: no update, no new comment",
        )
        # Изменение hash -> PATCH того же комментария, без нового POST.
        changed = self._payload("different")
        reconcile.publish_report(fake, self.DEST, changed)
        self.assertEqual(len([c for c in fake.calls if c[0] == "POST"]), 1)
        self.assertTrue([c for c in fake.calls if c[0] == "PATCH"])

    def test_duplicate_comments_are_deduplicated(self) -> None:
        fake = FakeGitHub()
        old = self._payload("old")
        old_body = reconcile.render_comment(
            old, marker=reconcile.report_marker(old)
        )
        fake.add_comment(15, old_body, comment_id=1)
        fake.add_comment(15, old_body, comment_id=2)
        reconcile.publish_report(fake, self.DEST, self._payload("new"))
        self.assertEqual([c for c in fake.calls if c[0] == "POST"], [])
        self.assertEqual(len([c for c in fake.calls if c[0] == "PATCH"]), 1)
        self.assertEqual(len([c for c in fake.calls if c[0] == "DELETE"]), 1)
        remaining = [
            comment
            for comment in fake.comments.values()
            if (comment["body"] or "").lstrip().startswith(reconcile.MARKER_PREFIX)
        ]
        self.assertEqual(len(remaining), 1)

    def test_issue_unavailable_does_not_raise(self) -> None:
        fake = FakeGitHub()
        fake.before_get[
            f"/repos/{self.DEST[0]}/{self.DEST[1]}/issues/{self.DEST[2]}/comments"
            "?per_page=100&page=1"
        ] = lambda api: (_ for _ in ()).throw(GitHubError(403, "forbidden", "comments"))
        self.assertFalse(
            reconcile.publish_report(fake, self.DEST, self._payload())
        )


# ---------------------------------------------------------------------------
# Интеграция canonical harness.yml: dynamic key inventory
# ---------------------------------------------------------------------------

CANONICAL_HARNESS = ROOT / "harness.yml"
CANONICAL_REPOS = ("fah-core", "fah-work", "fah-verify", "fah-manage-settings")


class CanonicalHarnessInventoryTest(unittest.TestCase):
    """HARNESS_KEY_SLOTS управляется, impure.secrets не удаляются молча.

    fah-core#329 ещё не смержена: dispatch читает vars.HARNESS_KEY_SLOTS,
    поэтому canonical harness.yml держит переменную. Fixture без неё
    фиксирует прежнее поведение reconcile: UNMANAGED noop, без DELETE.
    Reconcile никогда не читает secrets API, поэтому удаление записи из
    impure.secrets не может ничего удалить.
    """

    def setUp(self) -> None:
        self.fake = FakeGitHub(owner=OWNER)
        for repo in CANONICAL_REPOS:
            self.fake.add_repo(repo)
        self.text = CANONICAL_HARNESS.read_text(encoding="utf-8")

    def without(self, section: str, name: str) -> str:
        data = yaml.safe_load(self.text)
        if section == "variables":
            del data["variables"][name]
        else:
            data[section].pop(name, None)
        return yaml.safe_dump(data, sort_keys=False)

    def secrets_calls(self) -> list[tuple[str, str, object]]:
        return [call for call in self.fake.calls if "/secrets" in call[1]]

    def test_key_slots_is_managed_and_published(self) -> None:
        _rec, plan = run_reconcile(self.text, self.fake, "plan")
        self.assertEqual(_klass(plan, "HARNESS_KEY_SLOTS"), ["DRIFT"])
        _rec, result = run_reconcile(self.text, self.fake, "apply")
        self.assertEqual(
            self.fake.repos["fah-work"]["variables"]["HARNESS_KEY_SLOTS"]["value"],
            "1",
        )
        self.assertEqual(_klass(result, "HARNESS_KEY_SLOTS"), ["SKIP"])
        self.assertEqual(self.secrets_calls(), [])

    def test_removed_key_slots_is_unmanaged_noop_not_deleted(self) -> None:
        self.fake.set_repo_variable("fah-work", "HARNESS_KEY_SLOTS", "4")
        text = self.without("variables", "HARNESS_KEY_SLOTS")
        _rec, result = run_reconcile(text, self.fake, "apply")
        self.assertEqual(_klass(result, "HARNESS_KEY_SLOTS"), ["UNMANAGED"])
        self.assertEqual(
            self.fake.repos["fah-work"]["variables"]["HARNESS_KEY_SLOTS"]["value"],
            "4",
        )
        self.assertEqual(
            [
                call
                for call in self.fake.write_calls()
                if "HARNESS_KEY_SLOTS" in str(call)
            ],
            [],
        )

    def test_impure_secrets_removal_never_touches_secrets(self) -> None:
        self.fake.set_repo_variable("fah-work", "NVIDIA_API_KEY_1", "kept")
        text = self.without("impure", "secrets")
        _rec, result = run_reconcile(text, self.fake, "apply")
        self.assertEqual(_klass(result, "NVIDIA_API_KEY_1"), ["UNMANAGED"])
        self.assertEqual(
            self.fake.repos["fah-work"]["variables"]["NVIDIA_API_KEY_1"]["value"],
            "kept",
        )
        self.assertEqual(self.secrets_calls(), [])
        self.assertEqual(
            [
                call
                for call in self.fake.write_calls()
                if "NVIDIA_API_KEY_1" in str(call)
            ],
            [],
        )


# ---------------------------------------------------------------------------
# No-network guard
# ---------------------------------------------------------------------------


class NoNetworkTest(unittest.TestCase):
    def test_reconcile_with_fake_api_opens_no_socket(self) -> None:
        fake = FakeGitHub()
        fake.add_repo("fah-core")
        with mock.patch.object(
            socket, "socket", side_effect=AssertionError("network is forbidden")
        ):
            _rec, result = run_reconcile(config_text(FOO_VAR), fake, "apply")
        self.assertFalse(result.blocking)


class BoundedLockReadTest(unittest.TestCase):
    """harness.lock.yml — checkout/PR-derived: bounded + no-follow."""

    def _lock_text(self) -> str:
        return lock_yaml({"FOO": ("repo", {"fah-core": reconcile.hash_value("bar")})})

    def test_oversized_lock_is_config_error(self) -> None:
        text = self._lock_text()
        oversized = text + "#" * reconcile.MAX_LOCK_FILE_BYTES + "\n"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "harness.lock.yml"
            path.write_text(oversized, encoding="utf-8")
            with self.assertRaises(hc.ConfigError) as ctx:
                reconcile.load_lock(path)
        self.assertIn("file too large", str(ctx.exception))

    def test_at_limit_lock_is_identical(self) -> None:
        text = self._lock_text()
        head = text + "# "
        pad = reconcile.MAX_LOCK_FILE_BYTES - len(head.encode()) - 1
        at_limit = head + "x" * pad + "\n"
        self.assertEqual(len(at_limit.encode()), reconcile.MAX_LOCK_FILE_BYTES)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "base.lock.yml"
            base.write_text(text, encoding="utf-8")
            path = Path(tmp) / "harness.lock.yml"
            path.write_text(at_limit, encoding="utf-8")
            self.assertEqual(
                reconcile.load_lock(path).variables, reconcile.load_lock(base).variables
            )

    def test_symlink_lock_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real.lock.yml"
            real.write_text(self._lock_text(), encoding="utf-8")
            link = Path(tmp) / "harness.lock.yml"
            link.symlink_to(real)
            with self.assertRaises(OSError) as ctx:
                reconcile.load_lock(link)
        self.assertIn("symlink rejected", str(ctx.exception))

    def test_cli_oversized_lock_is_config_without_api_calls(self) -> None:
        fake = FakeGitHub()
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = run_cli(
                config_text(FOO_VAR),
                fake,
                ["--verify"],
                env={},
                lock_text=lock_yaml({}) + "#" * reconcile.MAX_LOCK_FILE_BYTES + "\n",
            )
        self.assertEqual(code, 1)
        self.assertIn("CONFIG", stderr.getvalue())
        self.assertEqual(fake.calls, [])

    def test_cli_symlink_lock_is_config_without_api_calls(self) -> None:
        fake = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "harness.yml"
            cfg.write_text(config_text(FOO_VAR), encoding="utf-8")
            real = Path(tmp) / "real.lock.yml"
            real.write_text(lock_yaml({}), encoding="utf-8")
            (Path(tmp) / "harness.lock.yml").symlink_to(real)
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = reconcile.main(
                    ["--config", str(cfg), "--verify"], env={}, api=fake
                )
        self.assertEqual(code, 1)
        self.assertIn("CONFIG", stderr.getvalue())
        self.assertEqual(fake.calls, [])


if __name__ == "__main__":
    unittest.main()
