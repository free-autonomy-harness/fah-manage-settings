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

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WF_DIR = ROOT / ".github" / "workflows"
CI_YML = WF_DIR / "ci.yml"
VERIFY_REPO = "free-autonomy-harness/fah-verify"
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
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["BASE_SHA"] = base
        env["RUNNER_TEMP"] = str(runner_temp)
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

    def test_unavailable_base_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="manage-gitleaks-") as tmp:
            root = Path(tmp)
            repo = self._make_repo(root)
            runner_temp = root / "runner"
            runner_temp.mkdir()
            bindir = self._install_fake_gitleaks(root)
            self._commit(repo, "safe = true\n", "base fixture")

            proc = self._run_scan(repo, runner_temp, "0" * 40, bindir)
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("is not available", proc.stdout + proc.stderr)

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
