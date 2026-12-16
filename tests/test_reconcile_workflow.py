"""Статика PR3: reconcile-шаг в manage.yml (HARNESS_YML.md §7.1/§7.8/§10 PR3).

Dispatch-only стадия держится workflow-guard'ом ОБОИХ шагов (токен и
reconcile): только workflow_dispatch на refs/heads/main. Schedule-триггер,
workflow-level permissions, concurrency и timeout при этом неизменны —
reconcile на schedule до enablement (снятия обеих if:-строк) не запускается,
а после enablement cron получит пустой input и shell-default MODE=verify.
"""
from __future__ import annotations

import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
MANAGE_YML = ROOT / ".github" / "workflows" / "manage.yml"
GUARD = "${{ github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main' }}"


def _doc() -> dict:
    doc = yaml.safe_load(MANAGE_YML.read_text(encoding="utf-8")) or {}
    assert isinstance(doc, dict), "manage.yml не парсится как YAML-маппинг"
    return doc


def _triggers(doc: dict) -> dict:
    # PyYAML (YAML 1.1) парсит ключ `on` как True.
    triggers = doc.get(True, doc.get("on"))
    assert isinstance(triggers, dict), "manage.yml: нет блока on:"
    return triggers


def _steps(doc: dict) -> list[dict]:
    steps: list[dict] = []
    for job in (doc.get("jobs") or {}).values():
        if isinstance(job, dict):
            steps.extend(s for s in job.get("steps") or [] if isinstance(s, dict))
    return steps


def _token_step(steps: list[dict]) -> dict:
    for step in steps:
        if step.get("id") == "reconcile-token":
            return step
    raise AssertionError("manage.yml: нет шага с id: reconcile-token")


def _reconcile_step(steps: list[dict]) -> dict:
    for step in steps:
        run = step.get("run")
        if isinstance(run, str) and "scripts/reconcile.py" in run:
            return step
    raise AssertionError("manage.yml: нет шага, запускающего scripts/reconcile.py")


class ReconcileWorkflowTest(unittest.TestCase):
    def test_reconcile_dispatch_only(self) -> None:
        doc = _doc()
        steps = _steps(doc)
        token = _token_step(steps)
        reconcile = _reconcile_step(steps)
        run = str(reconcile.get("run") or "")

        # Guard есть у ОБОИХ шагов и одинаковый; токен строго перед reconcile.
        self.assertEqual(str(token.get("if") or "").strip(), GUARD)
        self.assertEqual(str(reconcile.get("if") or "").strip(), GUARD)
        self.assertLess(steps.index(token), steps.index(reconcile))

        self.assertIs(token.get("continue-on-error"), True)
        self.assertIn('[ -z "${GH_TOKEN:-}" ]', run)
        self.assertIn("exit 1", run)
        self.assertIn("${GITHUB_EVENT_NAME:-}", run)
        self.assertIn('!= "workflow_dispatch"', run)
        self.assertNotIn("--mode", run)
        self.assertNotIn("${{ inputs", run)
        self.assertNotIn("github.event.inputs", run)

        inputs = (_triggers(doc).get("workflow_dispatch") or {}).get("inputs") or {}
        self.assertIn("command", inputs)
        self.assertNotIn("mode", inputs)
        self.assertEqual(str(inputs["command"].get("default")), "verify")

        env = reconcile.get("env") or {}
        self.assertEqual(str(env.get("GH_TOKEN")), "${{ steps.reconcile-token.outputs.token }}")
        self.assertEqual(str(env.get("MODE")), "${{ inputs.command }}")

    def test_reconcile_token_separate_continue_on_error(self) -> None:
        steps = _steps(_doc())
        token = _token_step(steps)
        reconcile = _reconcile_step(steps)

        self.assertIsNot(token, reconcile)
        self.assertTrue(
            str(token.get("uses") or "").startswith("actions/create-github-app-token@"),
            f"reconcile-token: неожиданный uses {token.get('uses')!r}",
        )
        self.assertIs(token.get("continue-on-error"), True)
        # Reconcile-шаг без continue-on-error: его exit финален (см. отдельный тест).
        self.assertIsNot(reconcile.get("continue-on-error"), True)

        with_ = token.get("with") or {}
        # App id/ключ не расширяем и не подменяем: тот же MANAGE_APP_*.
        self.assertEqual(str(with_.get("app-id")), "${{ secrets.MANAGE_APP_ID }}")
        self.assertEqual(
            str(with_.get("private-key")), "${{ secrets.MANAGE_APP_PRIVATE_KEY }}"
        )
        # Ровно выданные установке права из задания PR3, без org variables и лишнего.
        permissions = {k: str(v) for k, v in with_.items() if k.startswith("permission-")}
        self.assertEqual(
            permissions,
            {
                "permission-contents": "read",
                "permission-variables": "write",
                "permission-issues": "write",
            },
        )

    def test_reconcile_exit_is_final_and_gh_token_guard(self) -> None:
        reconcile = _reconcile_step(_steps(_doc()))
        run = str(reconcile.get("run") or "")
        lines = [line.strip() for line in run.splitlines() if line.strip()]

        self.assertTrue(lines, "run reconcile-шага пуст")
        last = lines[-1]
        self.assertTrue(
            last.startswith("exec python"),
            f"финальная строка run должна быть exec python reconcile.py, получено: {last!r}",
        )
        self.assertIn("scripts/reconcile.py", last)
        # Guard пустого токена стоит до exec и завершается exit 1 (fail-closed,
        # без fallback на steps.app/github.token).
        guard_at = run.index('[ -z "${GH_TOKEN:-}" ]')
        self.assertLess(guard_at, run.index("exec python"))
        self.assertIn("exit 1", run[guard_at : run.index("exec python")])
        env = reconcile.get("env") or {}
        self.assertEqual(
            str(env.get("GH_TOKEN")), "${{ steps.reconcile-token.outputs.token }}"
        )

    def test_reconcile_apply_only_by_input(self) -> None:
        doc = _doc()
        reconcile = _reconcile_step(_steps(doc))
        run = str(reconcile.get("run") or "")

        # Input называется command (не mode), default verify, apply в options.
        inputs = (_triggers(doc).get("workflow_dispatch") or {}).get("inputs") or {}
        self.assertEqual(set(inputs), {"command"})
        command = inputs["command"]
        self.assertEqual(str(command.get("default")), "verify")
        self.assertIn("apply", [str(o) for o in command.get("options") or []])
        self.assertIn("verify", [str(o) for o in command.get("options") or []])

        # Значение только через env.MODE; никакой интерполяции inputs в run
        # и никакого --mode (CLI-default blocking остаётся блокирующим).
        env = reconcile.get("env") or {}
        self.assertEqual(str(env.get("MODE")), "${{ inputs.command }}")
        self.assertNotIn("${{ inputs", run)
        self.assertNotIn("github.event.inputs", run)
        self.assertNotIn("--mode", run)

        # Schedule после enablement получит пустой input — shell-default verify
        # load-bearing; неизвестная команда — fail-closed.
        self.assertIn('MODE="${MODE:-verify}"', run)
        self.assertIn('verify) RECONCILE_FLAG="--verify"', run)
        self.assertIn('plan) RECONCILE_FLAG="--plan"', run)

        # Apply — только workflow_dispatch (apply-guard по GITHUB_EVENT_NAME),
        # независимо от значения MODE; на schedule apply запрещён до exec.
        apply_at = run.index("apply)")
        guard_at = run.index("${GITHUB_EVENT_NAME:-}", apply_at)
        self.assertLess(guard_at, run.index("exec python"))
        self.assertIn('!= "workflow_dispatch"', run[apply_at:])
        self.assertIn('RECONCILE_FLAG="--apply"', run)

        # Drift-отчёт: AUDIT_ISSUE в env (vars-override, default fah-core#15)
        # и --report-to в exec-строке.
        self.assertIn("HARNESS_AUDIT_ISSUE", str(env.get("AUDIT_ISSUE") or ""))
        self.assertIn("free-autonomy-harness/fah-core#15", str(env.get("AUDIT_ISSUE") or ""))
        self.assertIn("--report-to", run)
        self.assertIn("$AUDIT_ISSUE", run)

    def test_reconcile_permissions_concurrency_schedule_unchanged(self) -> None:
        doc = _doc()
        # Workflow-level permissions — только для встроенного GITHUB_TOKEN;
        # variables/issues даёт лишь отдельный App-token-шаг.
        self.assertEqual(doc.get("permissions"), {"contents": "read"})
        self.assertEqual(
            doc.get("concurrency"),
            {"group": "manage-settings", "cancel-in-progress": False},
        )
        triggers = _triggers(doc)
        self.assertEqual(set(triggers), {"workflow_dispatch", "schedule"})
        self.assertEqual(triggers.get("schedule"), [{"cron": "*/30 * * * *"}])
        # timeout job'а в PR3 не меняем.
        jobs = doc.get("jobs") or {}
        self.assertEqual(len(jobs), 1)
        self.assertEqual(next(iter(jobs.values())).get("timeout-minutes"), 10)

    def test_reconcile_owner_passed(self) -> None:
        steps = _steps(_doc())
        token = _token_step(steps)
        reconcile = _reconcile_step(steps)
        run = str(reconcile.get("run") or "")

        self.assertEqual(
            str((token.get("with") or {}).get("owner")), "${{ github.repository_owner }}"
        )
        self.assertIn("--owner", run)
        self.assertIn("${{ github.repository_owner }}", run)


if __name__ == "__main__":
    unittest.main()
