"""Регрессия: manage.yml обязан checkout'ить fah-verify ДО шага Tests.

Инцидент 2026-12-06: workflow manage.yml (управляющий settings-ом) был красным
с 02:30 до run 47672066699, потому что verify нигде не выкачивался, и
иммунитет-тест (tests/test_immunity.py::test_authoritative_immunity_test_directories_exist)
молча skip'ался в CI вместо того, чтобы проверять fah-verify.

Этот тест падает, если шаг исчезает, стоит ПОСЛЕ `python -m unittest`
или выкачивает verify не в ./verify (иммунитет-тест ищет именно ROOT/verify).
"""
from __future__ import annotations

import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
MANAGE_YML = ROOT / ".github" / "workflows" / "manage.yml"
VERIFY_REPO = "free-autonomy-harness/fah-verify"


def _steps():
    doc = yaml.safe_load(MANAGE_YML.read_text(encoding="utf-8")) or {}
    for job_name, job in (doc.get("jobs") or {}).items():
        if not isinstance(job, dict):
            continue
        for step in job.get("steps") or []:
            if isinstance(step, dict):
                yield job_name, step


class ManageYmlVerifyCheckoutTest(unittest.TestCase):
    def test_manage_yml_exists_and_parses(self) -> None:
        self.assertTrue(MANAGE_YML.is_file(), f"{MANAGE_YML} отсутствует")
        doc = yaml.safe_load(MANAGE_YML.read_text(encoding="utf-8"))
        self.assertIsInstance(doc, dict, "manage.yml не парсится как YAML-маппинг")

    def test_verify_checkout_present_before_unittest(self) -> None:
        steps = list(_steps())
        unittest_idx = None
        checkout_idx = None
        checkout_step = None
        for i, (_job, step) in enumerate(steps):
            run = step.get("run")
            if isinstance(run, str) and "python -m unittest" in run:
                if unittest_idx is None:
                    unittest_idx = i
            uses = step.get("uses")
            if isinstance(uses, str) and uses.startswith("actions/checkout@"):
                with_ = step.get("with") or {}
                if isinstance(with_, dict) and str(with_.get("repository") or "").lower() == VERIFY_REPO:
                    checkout_idx = i
                    checkout_step = step

        self.assertIsNotNone(
            unittest_idx,
            "manage.yml: шаг `python -m unittest ...` не найден — тест устарел?",
        )
        self.assertIsNotNone(
            checkout_idx,
            f"manage.yml: нет шага `actions/checkout` с repository: {VERIFY_REPO} — "
            "иммунитет-тест в CI молча skip'ается",
        )
        self.assertLess(
            checkout_idx,
            unittest_idx,
            "manage.yml: checkout fah-verify стоит ПОСЛЕ шага `python -m unittest` — "
            "verify не будет доступен при прогоне тестов",
        )
        path = (checkout_step.get("with") or {}).get("path")
        self.assertEqual(
            str(path or ""),
            "verify",
            "manage.yml: checkout fah-verify без `path: verify` — "
            "tests/test_immunity.py ищет ROOT/verify и снова уйдёт в skip",
        )

    def test_all_checkouts_do_not_persist_credentials(self) -> None:
        checkouts = [
            step
            for _job, step in _steps()
            if str(step.get("uses") or "").startswith("actions/checkout@")
        ]
        self.assertTrue(checkouts)
        for step in checkouts:
            with_ = step.get("with") or {}
            self.assertIs(
                with_.get("persist-credentials"),
                False,
                f"manage.yml: checkout {with_.get('repository') or 'self'} "
                "должен быть с persist-credentials: false",
            )


if __name__ == "__main__":
    unittest.main()
