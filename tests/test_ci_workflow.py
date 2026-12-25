"""Регрессия: manage-settings гоняет тесты на push/PR (и не теряет verify).

Дыра P0-пакета CI-оптимизаций: в `manage-settings` не было workflow, который
запускает тесты на `push`/`pull_request` — PR в репо не получал прогон от
самого репо (все workflow были только `workflow_dispatch`/`schedule`).

Живая грабля из CV-журнала (2026-12-06, run 47672066699): иммунитет-тест
`tests/test_immunity.py` требует checkout `fah-verify` рядом, иначе он
МОЛЧА skip'ается и ничего не проверяет. Поэтому `ci.yml` обязан класть
verify до шага с тестами — тот же паттерн, что в `manage.yml`
(см. `tests/test_manage_yml.py`).

Здесь же — строгий YAML для всех workflow репо: дубликат ключа GitHub
отвергает файл целиком (живой баг 2026-12-06, `core@b0a349b`).
"""
from __future__ import annotations

import base64
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import channel_gen as cg  # noqa: E402

WF_DIR = ROOT / ".github" / "workflows"
CI_YML = WF_DIR / "ci.yml"
VERIFY_REPO = "${{ format('{0}/fah-verify', github.repository_owner) }}"
GITLEAKS_VERSION = "8.30.1"
# Публичный sha256 релизного archive'а (gitleaks_8.30.1_checksums.txt), не секрет.
GITLEAKS_SHA256 = "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb"
# Формы реальных токенов, которых не должно быть в ci.yml в открытом виде.
_TOKEN_LIKE = (
    r"ghp_[A-Za-z0-9]{20,}",
    r"xox[baprs]-[0-9]",
    r"AKIA[0-9A-Z]{16}",
    r"sk-[A-Za-z0-9]{20,}",
)
# Synthetic AWS-shaped value used only in temporary test repositories. Keeping
# the two parts separate means this test file itself has no token-like literal
# for the very gitleaks guard it exercises.
_FAKE_SECRET = "AKIA" + "ABCDEFGHIJKLMNOP"
# Username, который ci.yml выставляет в credential helper'е для fetch'а базы.
_FETCH_USER = "x-access-token"


def _basic_auth_matches(header: str | None, token: str) -> bool:
    if not header or not header.startswith("Basic "):
        return False
    try:
        decoded = base64.b64decode(header[len("Basic ") :]).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return False
    return decoded == f"{_FETCH_USER}:{token}"


def _make_auth_handler(
    serve_root: Path, token: str, events: list[tuple[str, bool]]
):
    """Static git server под Basic auth: dumb HTTP отдаёт bare-репо из файлов.

    Каждый запрос пишется в ``events`` как (path, прошёл ли auth): тест видит,
    что клиент сначала получил 401 и только потом прислал credential helper.
    """

    class _Handler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, directory=str(serve_root), **kwargs)

        def _guard(self) -> bool:
            ok = _basic_auth_matches(self.headers.get("Authorization"), token)
            events.append((self.path, ok))
            if ok:
                return True
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="git"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False

        def do_GET(self) -> None:  # noqa: N802 - stdlib naming
            if self._guard():
                super().do_GET()

        def do_HEAD(self) -> None:  # noqa: N802 - stdlib naming
            if self._guard():
                super().do_HEAD()

        def log_message(self, *args) -> None:
            pass

    return _Handler


class _StrictLoader(yaml.SafeLoader):
    pass


def _construct_mapping(loader: yaml.SafeLoader, node: yaml.Node, deep: bool = False):
    seen: set[str] = set()
    for key_node, _ in node.value:
        key = getattr(key_node, "value", key_node)
        if key in seen:
            raise yaml.YAMLError(f"duplicate mapping key {key!r}")
        seen.add(key)
    return yaml.SafeLoader.construct_mapping(loader, node, deep)


_StrictLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping
)


def _steps(doc: dict) -> list[dict]:
    steps: list[dict] = []
    for job in (doc.get("jobs") or {}).values():
        if not isinstance(job, dict):
            continue
        for step in job.get("steps") or []:
            if isinstance(step, dict):
                steps.append(step)
    return steps


def _job_steps(job: dict) -> list[dict]:
    return [step for step in (job.get("steps") or []) if isinstance(step, dict)]


def _step_run(step: dict) -> str:
    run = step.get("run")
    return run if isinstance(run, str) else ""


def _find_step(steps: list[dict], needle: str) -> tuple[int | None, dict | None]:
    for i, step in enumerate(steps):
        if needle in _step_run(step):
            return i, step
    return None, None


class ManageSettingsCiWorkflowTest(unittest.TestCase):
    def test_ci_workflow_exists(self) -> None:
        self.assertTrue(CI_YML.is_file(), f"нет {CI_YML}: PR в manage-settings не получают тестов")

    def test_triggers_push_and_pull_request(self) -> None:
        doc = yaml.safe_load(CI_YML.read_text(encoding="utf-8")) or {}
        # PyYAML 1.1 парсит ключ `on` как True.
        triggers = doc.get("on", doc.get(True))
        self.assertIsInstance(triggers, dict, "ci.yml: нет блока on:")
        self.assertIn("push", triggers, "ci.yml: нет триггера push")
        self.assertIn("pull_request", triggers, "ci.yml: нет триггера pull_request")

    def test_installs_dependencies_and_runs_tests(self) -> None:
        doc = yaml.safe_load(CI_YML.read_text(encoding="utf-8")) or {}
        steps = _steps(doc)
        uses = [str(step.get("uses") or "") for step in steps]
        runs = [str(step.get("run") or "") for step in steps]
        self.assertTrue(any(u.startswith("actions/checkout@") for u in uses), "ci.yml: нет checkout")
        self.assertTrue(
            any(u.startswith("actions/setup-python@") for u in uses),
            "ci.yml: нет setup-python — версия интерпретатора не зафиксирована",
        )
        self.assertTrue(
            any("pip install -r requirements.txt" in r for r in runs),
            "ci.yml: нет установки requirements.txt — тесты держатся на пакетах "
            "предустановленного образа runner'а",
        )
        self.assertTrue(
            any("unittest discover -s tests" in r for r in runs),
            "ci.yml: нет прогона unittest discover -s tests",
        )

    def test_verify_checkout_before_tests(self) -> None:
        """Иммунитет-тест не должен молча skip'аться в CI."""
        doc = yaml.safe_load(CI_YML.read_text(encoding="utf-8")) or {}
        steps = _steps(doc)
        unittest_idx = None
        checkout_idx = None
        checkout_step = None
        for i, step in enumerate(steps):
            run = step.get("run")
            if isinstance(run, str) and "unittest discover" in run:
                if unittest_idx is None:
                    unittest_idx = i
            uses = step.get("uses")
            if isinstance(uses, str) and uses.startswith("actions/checkout@"):
                with_ = step.get("with") or {}
                if isinstance(with_, dict) and str(with_.get("repository") or "").lower() == VERIFY_REPO:
                    checkout_idx = i
                    checkout_step = step
        self.assertIsNotNone(unittest_idx, "ci.yml: шаг с unittest не найден — тест устарел?")
        self.assertIsNotNone(
            checkout_idx,
            f"ci.yml: нет checkout {VERIFY_REPO} — иммунитет-тест в CI молча skip'ается",
        )
        self.assertLess(
            checkout_idx,
            unittest_idx,
            "ci.yml: checkout fah-verify стоит ПОСЛЕ шага с тестами",
        )
        path = (checkout_step.get("with") or {}).get("path")
        self.assertEqual(
            str(path or ""),
            "verify",
            "ci.yml: checkout fah-verify без `path: verify` — "
            "tests/test_immunity.py ищет ROOT/verify и снова уйдёт в skip",
        )

    def test_all_workflows_parse_without_duplicate_keys(self) -> None:
        problems: list[str] = []
        for wf in sorted(WF_DIR.glob("*.yml")):
            try:
                yaml.load(wf.read_text(encoding="utf-8"), Loader=_StrictLoader)
            except yaml.YAMLError as exc:
                problems.append(f"{wf.name}: {exc}")
        self.assertEqual(
            problems,
            [],
            "дубликаты ключей GitHub отвергает целиком: " + "; ".join(problems),
        )


class ManageSettingsChannelPolicyCiTest(unittest.TestCase):
    """ci.yml: job ``channel-policy`` -- offline strict check на policy-путях.

    Без него манифест каналов и guard-тест могут разъехаться в PR, который
    трогает оба файла, и native ``[test]`` узнает об этом только после merge.
    Job не получает токенов: ``check --offline`` не ходит в API.
    """

    COMMAND = "python3 scripts/channel_gen.py check --offline --strict"
    POLICY_PATHS = ("manual-dev-channels.yml", "tests/test_manual_dev_merge.py")

    @classmethod
    def setUpClass(cls) -> None:
        cls.doc = yaml.safe_load(CI_YML.read_text(encoding="utf-8")) or {}
        cls.jobs = cls.doc.get("jobs") or {}

    def _job(self) -> tuple[str, dict]:
        for job_id, job in self.jobs.items():
            if not isinstance(job, dict):
                continue
            for step in _job_steps(job):
                if self.COMMAND in _step_run(step):
                    return job_id, job
        self.fail(f"ci.yml: нет job'а с шагом `{self.COMMAND}`")

    def _check_step(self, job: dict) -> dict:
        steps = _job_steps(job)
        return next(step for step in steps if self.COMMAND in _step_run(step))

    def test_job_exists_separate_and_runs_exact_command(self) -> None:
        job_id, job = self._job()
        self.assertNotEqual(
            job_id, "test", "policy-check должен быть отдельным job'ом"
        )
        matching = [
            _step_run(step)
            for step in _job_steps(job)
            if self.COMMAND in _step_run(step)
        ]
        self.assertEqual(len(matching), 1, "команда должна быть ровно в одном шаге")
        self.assertEqual(matching[0].strip(), self.COMMAND)
        self.assertNotIn("--all", matching[0])

    def test_path_filter_is_token_free_and_covers_both_policy_files(self) -> None:
        _, job = self._job()
        steps = _job_steps(job)
        check_idx = next(
            i for i, step in enumerate(steps) if self.COMMAND in _step_run(step)
        )
        filter_idx, filter_step = _find_step(steps[:check_idx], "git diff --quiet")
        self.assertIsNotNone(
            filter_step, "ci.yml: path-фильтр должен идти ДО policy-check"
        )
        filter_run = _step_run(filter_step)
        for path in self.POLICY_PATHS:
            self.assertIn(path, filter_run, f"path-фильтр не покрывает {path}")
        self.assertIn('"$BASE_SHA"...HEAD', filter_run)
        self.assertIn("changed=true", filter_run)
        self.assertIn("changed=false", filter_run)
        # Никаких paths-filter action: только локальный git diff.
        self.assertNotIn("dorny/paths-filter", yaml.safe_dump(job))
        filter_id = str(filter_step.get("id") or "")
        self.assertTrue(filter_id, "у шага фильтра должен быть id")
        self.assertIn(
            f"steps.{filter_id}.outputs.changed",
            str(self._check_step(job).get("if") or ""),
            "check не гейтится результатом path-фильтра",
        )

    def test_job_runs_only_on_pull_requests(self) -> None:
        _, job = self._job()
        self.assertIn("pull_request", str(job.get("if") or ""))
        check_step = self._check_step(job)
        self.assertIn("steps.", str(check_step.get("if") or ""))

    def test_job_is_fail_closed_without_secrets_or_tokens(self) -> None:
        _, job = self._job()
        self.assertNotIn("continue-on-error", job)
        for step in _job_steps(job):
            self.assertNotIn(
                "continue-on-error", step, "policy-check не должен скипаться"
            )
        dumped = yaml.safe_dump(job)
        self.assertNotIn("secrets.", dumped, "в job не должно быть секретов")
        self.assertNotIn("github.token", dumped)
        for token_name in ("GH_TOKEN", "GITHUB_TOKEN"):
            self.assertNotIn(token_name, dumped)
        self.assertIn(job.get("permissions"), (None, {"contents": "read"}))
        self.assertNotIn("pull_request_target", dumped)

    def test_checkout_before_filter_before_check(self) -> None:
        _, job = self._job()
        steps = _job_steps(job)
        checkout_idx = next(
            (
                i
                for i, step in enumerate(steps)
                if str(step.get("uses") or "").startswith("actions/checkout@")
            ),
            None,
        )
        self.assertIsNotNone(checkout_idx, "ci.yml: нет checkout в channel-policy")
        filter_idx, _ = _find_step(steps, "git diff --quiet")
        check_idx = next(
            i for i, step in enumerate(steps) if self.COMMAND in _step_run(step)
        )
        self.assertLess(checkout_idx, filter_idx)
        self.assertLess(filter_idx, check_idx)

    def test_check_is_green_on_clean_tree_and_catches_guard_drift(self) -> None:
        """Поведение, а не только форма YAML: чистый tree exit 0, drift exit 1."""
        _, job = self._job()
        command = shlex.split(_step_run(self._check_step(job)))
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in ("GH_TOKEN", "GITHUB_TOKEN")
        }
        clean = subprocess.run(
            command, cwd=ROOT, env=env, text=True, capture_output=True
        )
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
        with tempfile.TemporaryDirectory(prefix="manage-policy-drift-") as tmp:
            manifest = Path(tmp) / "manual-dev-channels.yml"
            shutil.copy(ROOT / "manual-dev-channels.yml", manifest)
            guard_source = (ROOT / "tests" / "test_manual_dev_merge.py").read_text(
                encoding="utf-8"
            )
            guard = Path(tmp) / "test_guard.py"
            guard.write_text(
                cg.guard_add_id(
                    guard_source, cg.ID_GUARD_TEST, "seeded-drift-channel"
                ),
                encoding="utf-8",
            )
            drifted = subprocess.run(
                [*command, "--manifest", str(manifest), "--test", str(guard)],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
            )
        self.assertEqual(drifted.returncode, 1, drifted.stdout + drifted.stderr)
        self.assertIn("E-GUARD-ID", drifted.stdout)


class ManageSettingsGitleaksCiTest(unittest.TestCase):
    """gitleaks guard в ci.yml: pinned+sha256 install и скан added lines.

    Секрет в manage-PR иначе ловится только глазами ревьюера: других
    сканеров секретов в CI этого репо нет. Guard обязан падать (fail-closed),
    а не скипаться, при отсутствии бинаря/битом archive/hash.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.doc = yaml.safe_load(CI_YML.read_text(encoding="utf-8")) or {}
        cls.steps = _steps(cls.doc)

    def test_gitleaks_install_pinned_and_sha256_verified(self) -> None:
        _, step = _find_step(self.steps, "gitleaks_${version}_linux_x64.tar.gz")
        self.assertIsNotNone(step, "ci.yml: нет шага установки gitleaks")
        run = _step_run(step)
        self.assertIn(f'version="{GITLEAKS_VERSION}"', run, "ci.yml: версия gitleaks не запинена")
        self.assertIn(f'sha256="{GITLEAKS_SHA256}"', run, "ci.yml: нет pinned sha256 archive'а")
        self.assertIn("releases/download/v${version}/", run)
        self.assertNotIn("latest", run, "ci.yml: gitleaks должен быть pinned, не latest")
        # Скачивание в файл, а не pipe в tar: hash проверяется ДО распаковки.
        self.assertRegex(run, r"curl[^\n]*-o\s")
        self.assertNotRegex(run, r"curl[^\n]*\|\s*tar")
        sha_pos = run.find("sha256sum --check --strict")
        tar_pos = run.find("tar -xzf")
        self.assertGreaterEqual(sha_pos, 0, "ci.yml: нет sha256sum --check --strict")
        self.assertGreaterEqual(tar_pos, 0, "ci.yml: нет распаковки tar -xzf")
        self.assertLess(sha_pos, tar_pos, "ci.yml: sha256 проверяется ПОСЛЕ распаковки")

    def test_gitleaks_scan_only_added_lines(self) -> None:
        _, step = _find_step(self.steps, "gitleaks detect")
        self.assertIsNotNone(step, "ci.yml: нет шага gitleaks detect")
        run = _step_run(step)
        self.assertIn("--no-git", run)
        self.assertIn("--redact", run)
        self.assertIn("git diff -U0", run)
        self.assertIn('"${base}...HEAD"', run, "ci.yml: diff не от merge-base")
        env = step.get("env") or {}
        base_expr = str(env.get("BASE_SHA") or "")
        self.assertIn("github.event.pull_request.base.sha", base_expr)
        self.assertIn("github.event.before", base_expr)
        self.assertIn("HEAD^", run, "ci.yml: нет fallback при пустом/нулевом before")

    def test_gitleaks_base_resolution_and_fetch_before_scan(self) -> None:
        _, step = _find_step(self.steps, "gitleaks detect")
        self.assertIsNotNone(step, "ci.yml: нет шага gitleaks detect")
        run = _step_run(step)
        env = step.get("env") or {}
        self.assertIn(
            "github.event_name",
            str(env.get("EVENT_NAME") or ""),
            "ci.yml: шаг должен знать event, чтобы выбрать базу",
        )
        self.assertIn("HEAD^1", run, "ci.yml: merge-ref PR должен брать первого родителя")
        self.assertIn("--unshallow", run, "ci.yml: shallow-история должна добираться")
        self.assertIn("refs/heads/*:refs/remotes/origin/*", run)
        self.assertLess(
            run.find("refs/heads/*:refs/remotes/origin/*"),
            run.find("gitleaks detect"),
            "ci.yml: fetch базы должен быть ДО скана",
        )
        self.assertIn(
            "is not available locally or from origin",
            run,
            "ci.yml: после fetch база обязана падать явно, а не скипаться",
        )

    def test_fetch_resets_credential_helpers_before_custom_one(self) -> None:
        _, step = _find_step(self.steps, "gitleaks detect")
        self.assertIsNotNone(step, "ci.yml: нет шага gitleaks detect")
        run = _step_run(step)
        reset = run.find("-c credential.helper= ")
        custom = run.find("-c credential.helper='!f()")
        self.assertGreaterEqual(reset, 0, "ci.yml: нет сброса списка credential helper'ов")
        self.assertGreaterEqual(custom, 0, "ci.yml: нет inline credential helper'а для fetch")
        self.assertLess(
            reset,
            custom,
            "ci.yml: пустой helper должен идти ДО своего, иначе наследуются системные",
        )

    def test_gitleaks_steps_order_install_scan_tests(self) -> None:
        install_idx, _ = _find_step(self.steps, "gitleaks_${version}_linux_x64.tar.gz")
        scan_idx, _ = _find_step(self.steps, "gitleaks detect")
        test_idx, _ = _find_step(self.steps, "unittest discover")
        self.assertIsNotNone(install_idx, "ci.yml: нет установки gitleaks")
        self.assertIsNotNone(scan_idx, "ci.yml: нет скана gitleaks")
        self.assertIsNotNone(test_idx, "ci.yml: нет шага unittest")
        self.assertLess(install_idx, scan_idx, "ci.yml: скан gitleaks ДО установки")
        self.assertLess(scan_idx, test_idx, "ci.yml: скан gitleaks не ДО тестов")

    def test_gitleaks_fail_closed(self) -> None:
        _, install = _find_step(self.steps, "gitleaks_${version}_linux_x64.tar.gz")
        _, scan = _find_step(self.steps, "gitleaks detect")
        for step in (install, scan):
            self.assertIsNotNone(step)
            self.assertNotIn(
                "continue-on-error", step, "gitleaks-шаг не должен скипаться при ошибке"
            )
        install_run = _step_run(install)
        self.assertIn("set -euo pipefail", install_run)
        self.assertIn("curl -fsSL", install_run)  # -f: HTTP-ошибка валит шаг
        scan_run = _step_run(scan)
        self.assertIn("set -euo pipefail", scan_run)
        self.assertIn("command -v gitleaks", scan_run, "ci.yml: нет fail-closed проверки бинаря")
        self.assertIn("exit 1", scan_run)

    def test_checkout_fetches_full_history_for_diff_base(self) -> None:
        for step in self.steps:
            uses = step.get("uses")
            if not (isinstance(uses, str) and uses.startswith("actions/checkout@")):
                continue
            with_ = step.get("with") or {}
            if str(with_.get("repository") or ""):
                continue  # checkout fah-verify рядом с репо, история не нужна
            self.assertEqual(
                str(with_.get("fetch-depth", "")),
                "0",
                "ci.yml: shallow checkout не содержит base SHA для added-lines diff",
            )
            return
        self.fail("ci.yml: нет checkout репозитория")

    def test_no_plaintext_secrets_in_ci_workflow(self) -> None:
        text = CI_YML.read_text(encoding="utf-8")
        self.assertNotIn("secrets.", text, "ci.yml: gitleaks-guard не должен требовать секретов")
        for pattern in _TOKEN_LIKE:
            self.assertIsNone(
                re.search(pattern, text),
                f"ci.yml: похоже на токен в открытом виде ({pattern})",
            )
        self.assertRegex(GITLEAKS_SHA256, r"^[0-9a-f]{64}$")


class ManageSettingsGitleaksBehaviorTest(unittest.TestCase):
    """The CI step itself scans added lines and fails closed.

    These tests execute the exact shell block from ``ci.yml`` against a tiny
    temporary git repository. A fake gitleaks keeps the test hermetic while
    still proving the important boundary: unchanged/deleted secret-like text
    is not scanned, an added secret-like line is scanned, and the finding
    fails the step without echoing the value.
    """

    @classmethod
    def setUpClass(cls) -> None:
        doc = yaml.safe_load(CI_YML.read_text(encoding="utf-8")) or {}
        _, scan_step = _find_step(_steps(doc), "gitleaks detect")
        if scan_step is None:
            raise AssertionError("ci.yml: нет шага gitleaks detect")
        cls.scan_run = _step_run(scan_step)

    def _git(self, repo: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=repo,
            text=True,
            capture_output=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.strip()

    def _make_repo(self, root: Path) -> Path:
        repo = root / "repo"
        repo.mkdir()
        self._git(repo, "init", "-q")
        self._git(repo, "config", "user.name", "CI test")
        self._git(repo, "config", "user.email", "ci-test@example.invalid")
        self._git(repo, "config", "commit.gpgsign", "false")
        return repo

    def _commit(self, repo: Path, content: str, message: str) -> str:
        (repo / "fixture.txt").write_text(content, encoding="utf-8")
        self._git(repo, "add", "fixture.txt")
        self._git(repo, "commit", "-q", "-m", message)
        return self._git(repo, "rev-parse", "HEAD")

    def _install_fake_gitleaks(self, root: Path) -> Path:
        bindir = root / "fake-bin"
        bindir.mkdir()
        script = bindir / "gitleaks"
        script.write_text(
            "#!/bin/sh\n"
            'source_path=""\n'
            'while [ "$#" -gt 0 ]; do\n'
            '  if [ "$1" = "--source" ]; then source_path="$2"; shift 2; continue; fi\n'
            "  shift\n"
            "done\n"
            f"if grep -qF '{_FAKE_SECRET}' \"$source_path\"; then\n"
            '  echo "leaks found: 1 REDACTED" >&2\n'
            "  exit 1\n"
            "fi\n"
            "exit 0\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        return bindir

    def _run_scan(
        self,
        repo: Path,
        runner_temp: Path,
        base: str,
        bindir: Path | None = None,
        path_override: str | None = None,
        event_name: str = "push",
        gh_token: str = "test-token-not-real",
        env_extra: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["BASE_SHA"] = base
        env["EVENT_NAME"] = event_name
        env["GH_TOKEN"] = gh_token
        env["RUNNER_TEMP"] = str(runner_temp)
        env.update(env_extra or {})
        if path_override is not None:
            env["PATH"] = path_override
        elif bindir is not None:
            env["PATH"] = f"{bindir}{os.pathsep}{env.get('PATH', '')}"
        return subprocess.run(
            ["/bin/bash", "-c", self.scan_run],
            cwd=repo,
            env=env,
            text=True,
            capture_output=True,
        )

    def test_context_and_removed_secret_like_lines_do_not_block(self) -> None:
        with tempfile.TemporaryDirectory(prefix="manage-gitleaks-") as tmp:
            root = Path(tmp)
            repo = self._make_repo(root)
            runner_temp = root / "runner"
            runner_temp.mkdir()
            bindir = self._install_fake_gitleaks(root)

            base = self._commit(
                repo,
                f'context = "{_FAKE_SECRET}"\nremoved = "{_FAKE_SECRET}"\n',
                "base fixture",
            )
            self._commit(
                repo,
                f'context = "{_FAKE_SECRET}"\nsafe = true\n',
                "remove secret-like line and add safe line",
            )

            proc = self._run_scan(repo, runner_temp, base, bindir)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            added_lines = (runner_temp / "added-lines.txt").read_text(encoding="utf-8")
            self.assertNotIn(_FAKE_SECRET, added_lines)
            self.assertNotIn("+++ ", added_lines)
            self.assertIn("safe = true", added_lines)

    def test_added_secret_like_line_fails_without_echoing_secret(self) -> None:
        with tempfile.TemporaryDirectory(prefix="manage-gitleaks-") as tmp:
            root = Path(tmp)
            repo = self._make_repo(root)
            runner_temp = root / "runner"
            runner_temp.mkdir()
            bindir = self._install_fake_gitleaks(root)

            base = self._commit(repo, "safe = true\n", "base fixture")
            self._commit(
                repo,
                f'safe = true\nadded = "{_FAKE_SECRET}"\n',
                "add secret-like line",
            )

            proc = self._run_scan(repo, runner_temp, base, bindir)
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            output = proc.stdout + proc.stderr
            self.assertIn("REDACTED", output)
            self.assertNotIn(_FAKE_SECRET, output)

    def test_missing_gitleaks_binary_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="manage-gitleaks-") as tmp:
            root = Path(tmp)
            repo = self._make_repo(root)
            runner_temp = root / "runner"
            runner_temp.mkdir()
            empty_bin = root / "empty-bin"
            empty_bin.mkdir()

            proc = self._run_scan(
                repo,
                runner_temp,
                "HEAD",
                path_override=str(empty_bin),
            )
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("gitleaks binary missing", proc.stdout + proc.stderr)

    def test_unavailable_base_after_fetch_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="manage-gitleaks-") as tmp:
            root = Path(tmp)
            repo = self._make_repo(root)
            runner_temp = root / "runner"
            runner_temp.mkdir()
            bindir = self._install_fake_gitleaks(root)
            self._commit(repo, "safe = true\n", "base fixture")

            proc = self._run_scan(repo, runner_temp, "deadbeef" * 5, bindir)
            output = proc.stdout + proc.stderr
            self.assertEqual(proc.returncode, 1, output)
            self.assertIn("fetching/deepening from origin", output)
            self.assertIn("is not available locally or from origin", output)

    def test_zero_base_on_single_commit_repo_falls_back_to_root(self) -> None:
        # `git rev-parse HEAD^` без --verify печатает "HEAD^" и не падает,
        # поэтому раньше fallback на корневой коммит не срабатывал.
        with tempfile.TemporaryDirectory(prefix="manage-gitleaks-") as tmp:
            root = Path(tmp)
            repo = self._make_repo(root)
            runner_temp = root / "runner"
            runner_temp.mkdir()
            bindir = self._install_fake_gitleaks(root)
            self._commit(repo, "safe = true\n", "base fixture")

            proc = self._run_scan(repo, runner_temp, "0" * 40, bindir)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            added = (runner_temp / "added-lines.txt").read_text(encoding="utf-8")
            self.assertEqual(added, "")

    def test_missing_base_is_fetched_from_origin_before_scan(self) -> None:
        with tempfile.TemporaryDirectory(prefix="manage-gitleaks-") as tmp:
            root = Path(tmp)
            origin = root / "origin"
            origin.mkdir()
            self._git(origin, "init", "-q")
            self._git(origin, "config", "user.name", "CI test")
            self._git(origin, "config", "user.email", "ci-test@example.invalid")
            (origin / "fixture.txt").write_text("safe = true\n", encoding="utf-8")
            self._git(origin, "add", "fixture.txt")
            self._git(origin, "commit", "-q", "-m", "base")
            base = self._git(origin, "rev-parse", "HEAD")
            (origin / "fixture.txt").write_text(
                "safe = true\nfetched = true\n", encoding="utf-8"
            )
            self._git(origin, "commit", "-qam", "head")

            repo = root / "repo"
            subprocess.run(
                ["git", "clone", "-q", "--depth", "1", f"file://{origin}", str(repo)],
                text=True,
                capture_output=True,
                check=True,
            )
            missing = subprocess.run(
                ["git", "cat-file", "-e", base], cwd=repo, capture_output=True
            )
            self.assertNotEqual(missing.returncode, 0, "base не должен быть в shallow-клоне")

            runner_temp = root / "runner"
            runner_temp.mkdir()
            bindir = self._install_fake_gitleaks(root)
            proc = self._run_scan(repo, runner_temp, base, bindir)
            output = proc.stdout + proc.stderr
            self.assertEqual(proc.returncode, 0, output)
            self.assertIn("fetching/deepening from origin", output)
            added = (runner_temp / "added-lines.txt").read_text(encoding="utf-8")
            self.assertIn("fetched = true", added)

    def _make_origin_with_side_branch(self, root: Path) -> tuple[Path, str, str]:
        """origin с ветками main/side; возвращает (origin, main_head, side_commit)."""
        origin = root / "origin"
        origin.mkdir()
        self._git(origin, "init", "-q", "-b", "main")
        self._git(origin, "config", "user.name", "CI test")
        self._git(origin, "config", "user.email", "ci-test@example.invalid")
        self._git(origin, "config", "commit.gpgsign", "false")
        (origin / "fixture.txt").write_text("safe = true\n", encoding="utf-8")
        self._git(origin, "add", "fixture.txt")
        self._git(origin, "commit", "-q", "-m", "base")
        self._git(origin, "checkout", "-q", "-b", "side")
        (origin / "fixture.txt").write_text("safe = true\nside = true\n", encoding="utf-8")
        self._git(origin, "commit", "-qam", "side change")
        side = self._git(origin, "rev-parse", "HEAD")
        self._git(origin, "checkout", "-q", "main")
        (origin / "fixture.txt").write_text("safe = true\nhead = true\n", encoding="utf-8")
        self._git(origin, "commit", "-qam", "main change")
        return origin, self._git(origin, "rev-parse", "HEAD"), side

    def _clone_main_only(self, origin: Path, repo: Path) -> None:
        # Полный клон одной ветки: есть история main, нет shallow-файла,
        # а коммит side-ветки отсутствует локально.
        subprocess.run(
            [
                "git",
                "clone",
                "-q",
                "--single-branch",
                "--branch",
                "main",
                f"file://{origin}",
                str(repo),
            ],
            text=True,
            capture_output=True,
            check=True,
        )

    def test_missing_base_is_fetched_in_non_shallow_repo(self) -> None:
        # Не-shallow путь: fetch не должен получать --unshallow (на полном репо
        # git падает с "does not make sense", и база осталась бы недоступной).
        with tempfile.TemporaryDirectory(prefix="manage-gitleaks-") as tmp:
            root = Path(tmp)
            origin, _, side = self._make_origin_with_side_branch(root)
            repo = root / "repo"
            self._clone_main_only(origin, repo)
            self.assertFalse(
                (repo / ".git" / "shallow").exists(),
                "клон не shallow -- нужен именно не-unshallow путь",
            )
            missing = subprocess.run(
                ["git", "cat-file", "-e", side], cwd=repo, capture_output=True
            )
            self.assertNotEqual(missing.returncode, 0, "side-коммит не должен быть локально")

            runner_temp = root / "runner"
            runner_temp.mkdir()
            bindir = self._install_fake_gitleaks(root)
            proc = self._run_scan(repo, runner_temp, side, bindir)
            output = proc.stdout + proc.stderr
            self.assertEqual(proc.returncode, 0, output)
            self.assertIn("fetching/deepening from origin", output)
            added = (runner_temp / "added-lines.txt").read_text(encoding="utf-8")
            self.assertIn("head = true", added)

    def test_fetch_uses_credential_helper_for_authenticated_origin(self) -> None:
        # Bare-origin отдаётся по dumb HTTP под Basic auth: без рабочего
        # credential helper'а fetch не пройдёт и база останется недоступной.
        with tempfile.TemporaryDirectory(prefix="manage-gitleaks-") as tmp:
            root = Path(tmp)
            origin, _, side = self._make_origin_with_side_branch(root)
            served = root / "served"
            served.mkdir()
            bare = served / "origin.git"
            subprocess.run(
                ["git", "clone", "-q", "--bare", str(origin), str(bare)],
                text=True,
                capture_output=True,
                check=True,
            )
            self._git(bare, "update-server-info")
            repo = root / "repo"
            self._clone_main_only(origin, repo)

            token = "test-token-not-real"
            # Враждебный глобальный helper: без `credential.helper=` сброса он
            # остаётся в списке и получает токен на approve (утечка в store).
            # Маркер фиксирует сам факт его вызова.
            marker = root / "global-helper-called"
            hostile = root / "hostile-helper.sh"
            hostile.write_text(
                "#!/bin/sh\n"
                f"touch {marker}\n"
                "echo username=x-access-token\n"
                "echo password=wrong\n",
                encoding="utf-8",
            )
            hostile.chmod(0o755)
            global_cfg = root / "global.cfg"
            global_cfg.write_text(
                f"[credential]\n\thelper = !{hostile}\n", encoding="utf-8"
            )
            events: list[tuple[str, bool]] = []
            server = ThreadingHTTPServer(
                ("127.0.0.1", 0), _make_auth_handler(served, token, events)
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.server_address[1]
                self._git(
                    repo, "remote", "set-url", "origin", f"http://127.0.0.1:{port}/origin.git"
                )
                runner_temp = root / "runner"
                runner_temp.mkdir()
                bindir = self._install_fake_gitleaks(root)
                proc = self._run_scan(
                    repo,
                    runner_temp,
                    side,
                    bindir,
                    gh_token=token,
                    env_extra={
                        "GIT_CONFIG_GLOBAL": str(global_cfg),
                        "GIT_CONFIG_NOSYSTEM": "1",
                    },
                )
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)
            output = proc.stdout + proc.stderr
            self.assertEqual(proc.returncode, 0, output)
            self.assertIn("fetching/deepening from origin", output)
            self.assertTrue(
                any(not ok for _, ok in events), "ожидался 401 до запроса credentials"
            )
            self.assertTrue(
                any(ok for _, ok in events), "credential helper не дошёл до origin'а"
            )
            self.assertFalse(
                marker.exists(),
                "глобальный credential helper не должен наследоваться: "
                "пустой credential.helper= обязан идти перед своим",
            )

    def test_pull_request_merge_ref_ignores_stale_event_base(self) -> None:
        # event base.sha может отставать от merge-ref: чужие строки из main
        # не должны попадать в added-lines скан этого PR.
        with tempfile.TemporaryDirectory(prefix="manage-gitleaks-") as tmp:
            root = Path(tmp)
            repo = self._make_repo(root)
            runner_temp = root / "runner"
            runner_temp.mkdir()
            bindir = self._install_fake_gitleaks(root)

            stale_base = self._commit(repo, "safe = true\n", "fork point")
            main_branch = self._git(repo, "rev-parse", "--abbrev-ref", "HEAD")
            (repo / "other.txt").write_text(
                f'other = "{_FAKE_SECRET}"\n', encoding="utf-8"
            )
            self._git(repo, "add", "other.txt")
            self._git(repo, "commit", "-q", "-m", "main moved after fork")

            self._git(repo, "checkout", "-q", "-b", "pr", stale_base)
            self._commit(repo, "safe = true\npr = true\n", "pr change")
            self._git(repo, "checkout", "-q", main_branch)
            self._git(repo, "merge", "--no-ff", "-q", "-m", "merge pr", "pr")

            proc = self._run_scan(
                repo, runner_temp, stale_base, bindir, event_name="pull_request"
            )
            output = proc.stdout + proc.stderr
            self.assertEqual(proc.returncode, 0, output)
            added = (runner_temp / "added-lines.txt").read_text(encoding="utf-8")
            self.assertNotIn(_FAKE_SECRET, added)
            self.assertIn("pr = true", added)

    def test_false_positive_handling_is_documented(self) -> None:
        text = CI_YML.read_text(encoding="utf-8")
        lowered = text.lower()
        self.assertIn("false-positive", lowered)
        self.assertIn("gitleaks:allow", text)
        self.assertIn("revoke", lowered)
        self.assertIn("runtime", lowered)

    def test_no_plaintext_secret_in_committed_test_fixture(self) -> None:
        text = Path(__file__).read_text(encoding="utf-8")
        for pattern in _TOKEN_LIKE:
            self.assertIsNone(
                re.search(pattern, text),
                f"test fixture: похоже на токен в открытом виде ({pattern})",
            )


if __name__ == "__main__":
    unittest.main()
