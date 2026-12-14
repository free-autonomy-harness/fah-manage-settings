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

import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WF_DIR = ROOT / ".github" / "workflows"
CI_YML = WF_DIR / "ci.yml"
VERIFY_REPO = "free-autonomy-harness/fah-verify"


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

    def test_all_checkouts_do_not_persist_credentials(self) -> None:
        doc = yaml.safe_load(CI_YML.read_text(encoding="utf-8")) or {}
        checkouts = [
            step
            for step in _steps(doc)
            if str(step.get("uses") or "").startswith("actions/checkout@")
        ]
        self.assertTrue(checkouts)
        for step in checkouts:
            with_ = step.get("with") or {}
            self.assertIs(
                with_.get("persist-credentials"),
                False,
                f"ci.yml: checkout {with_.get('repository') or 'self'} "
                "должен быть с persist-credentials: false",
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


if __name__ == "__main__":
    unittest.main()
