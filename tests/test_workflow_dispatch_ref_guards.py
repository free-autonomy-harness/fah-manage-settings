"""Регрессия: workflow_dispatch не запускает secret-jobs с не-main ветки.

Аудит 2026-12-19: `workflow_dispatch` можно запустить с любой ветки, и job,
который берёт Admin App token, исполнился бы с кодом этой ветки. Job-level
guard разрешает dispatch только с refs/heads/main; `schedule` и
`repository_dispatch` всегда приходят на default branch и не блокируются.

`manual-dev-merge.yml` тоже под общим guard'ом: dispatch всегда идёт с
ref=main, а ветка policy-PR передаётся только input'ом `policy_ref` и
читается через contents API как данные (сам workflow из неё не исполняется).
"""
from __future__ import annotations

import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WF_DIR = ROOT / ".github" / "workflows"

GUARD = "${{ github.event_name != 'workflow_dispatch' || github.ref == 'refs/heads/main' }}"


def _if_expression(expr: object) -> str:
    """Нормализует if:-выражение: GitHub допускает форму без обёртки ${{ }}.

    `if:` job'а вычисляется как expression в обеих формах, поэтому сравниваем
    нормализованный вид, а не стиль записи guard'а.
    """
    body = str(expr or "").strip()
    if body.startswith("${{") and body.endswith("}}"):
        body = body[3:-2].strip()
    return body


# workflow -> job, держащий App token, который обязан быть под guard'ом.
GUARDED_JOBS = {
    "app-permissions.yml": "check",
    "harness-edit-merge.yml": "merge",
    "kernel-merge.yml": "merge",
    "manage.yml": "apply",
    "manual-dev-merge.yml": "merge",
    "repo-new.yml": "bootstrap",
    "spec-merge.yml": "merge",
}

# Триггеры workflow'ов на момент аудита.
TRIGGERS = {
    "app-permissions.yml": {"workflow_dispatch", "schedule"},
    "harness-edit-merge.yml": {"workflow_dispatch"},
    "kernel-merge.yml": {"repository_dispatch", "workflow_dispatch"},
    "manage.yml": {"workflow_dispatch", "schedule"},
    "manual-dev-merge.yml": {"workflow_dispatch"},
    "repo-new.yml": {"workflow_dispatch"},
    "spec-merge.yml": {"workflow_dispatch"},
}

# BY-DESIGN-исключений больше нет: manual-dev-merge получает policy-ветку
# только input'ом policy_ref, поэтому его secret-job под тем же guard'ом.
BY_DESIGN: set[str] = set()

# (event, ref, ожидается ли запуск job'а). Schedule и repository_dispatch
# всегда идут с default branch, поэтому ref у них только main.
EVENT_TABLE = [
    ("workflow_dispatch", "refs/heads/main", True),
    ("workflow_dispatch", "refs/heads/fix/dispatch-ref-guards", False),
    ("workflow_dispatch", "refs/heads/harness/issue-7", False),
    ("schedule", "refs/heads/main", True),
    ("repository_dispatch", "refs/heads/main", True),
]


def _doc(name: str) -> dict:
    doc = yaml.safe_load((WF_DIR / name).read_text(encoding="utf-8")) or {}
    assert isinstance(doc, dict), f"{name}: не YAML-маппинг"
    return doc


def _triggers(doc: dict) -> dict:
    # PyYAML (YAML 1.1) парсит ключ `on` как True.
    triggers = doc.get(True, doc.get("on"))
    assert isinstance(triggers, dict), "нет блока on:"
    return triggers


def _job(name: str, job_name: str) -> dict:
    job = ((_doc(name).get("jobs") or {}).get(job_name))
    assert isinstance(job, dict), f"{name}: нет job {job_name!r}"
    return job


def _guard_result(expr: str, event: str, ref: str) -> bool:
    """Вычисляет guard-выражение для пары (event, ref) без GitHub."""
    body = _if_expression(expr)
    if not body:
        raise AssertionError(f"пустое if-выражение: {expr!r}")
    body = body.replace("github.event_name", repr(event))
    body = body.replace("github.ref", repr(ref))
    body = body.replace("&&", " and ").replace("||", " or ")
    return bool(eval(body, {"__builtins__": {}}, {}))  # noqa: S307 - только литералы теста


def _app_token_steps(job: dict) -> list[dict]:
    return [
        step
        for step in job.get("steps") or []
        if isinstance(step, dict)
        and str(step.get("uses") or "").startswith("actions/create-github-app-token@")
    ]


class DispatchRefGuardTest(unittest.TestCase):
    def test_exact_guard_expression_per_workflow_job(self) -> None:
        for name, job_name in GUARDED_JOBS.items():
            with self.subTest(workflow=name, job=job_name):
                self.assertEqual(_if_expression(_job(name, job_name).get("if")), _if_expression(GUARD))

    def test_trigger_table(self) -> None:
        for name, expected in TRIGGERS.items():
            with self.subTest(workflow=name):
                self.assertEqual(set(_triggers(_doc(name))), expected)

    def test_event_table(self) -> None:
        for name, job_name in GUARDED_JOBS.items():
            guard = str(_job(name, job_name).get("if") or "")
            for event, ref, expected in EVENT_TABLE:
                with self.subTest(workflow=name, event=event, ref=ref):
                    self.assertIs(_guard_result(guard, event, ref), expected)

    def test_app_token_steps_live_inside_guarded_jobs(self) -> None:
        for wf in sorted([*WF_DIR.glob("*.yml"), *WF_DIR.glob("*.yaml")]):
            if wf.name in BY_DESIGN:
                continue
            for job_name, job in (_doc(wf.name).get("jobs") or {}).items():
                if not isinstance(job, dict) or not _app_token_steps(job):
                    continue
                with self.subTest(workflow=wf.name, job=job_name):
                    self.assertEqual(
                        _if_expression(job.get("if")),
                        _if_expression(GUARD),
                        f"{wf.name}:{job_name}: App-token шаг вне ref-guard'а",
                    )

    def test_manual_dev_merge_ref_guard_matches_common_guard(self) -> None:
        job = _job("manual-dev-merge.yml", "merge")
        self.assertEqual(_if_expression(job.get("if")), _if_expression(GUARD))
        self.assertTrue(_app_token_steps(job), "тест устарел: у job'а больше нет App token")


if __name__ == "__main__":
    unittest.main()
