"""Регрессия: пользовательские inputs НЕ интерполируются в run-скрипты.

GitHub подставляет ${{ inputs.x }} / ${{ github.event.inputs.x }} до запуска
bash — значение с `$()`/backticks/кавычками выполнится. Правильный паттерн:
перенести в `env:` и использовать "$VAR". Найдено при ручном сканере
2026-12-06: lessons/publish/spec-merge/test-user/cost-report/check-models.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

WF_DIR = Path(__file__).resolve().parents[1] / ".github" / "workflows"
BAD = re.compile(r"\$\{\{\s*(inputs\.|github\.event\.inputs\.)")


class WorkflowInjectionTest(unittest.TestCase):
    def test_no_input_interpolation_in_run_blocks(self) -> None:
        problems = []
        for wf in sorted(WF_DIR.glob("*.yml")):
            doc = yaml.safe_load(wf.read_text(encoding="utf-8")) or {}
            for job_name, job in (doc.get("jobs") or {}).items():
                if not isinstance(job, dict):
                    continue
                for step in job.get("steps") or []:
                    if not isinstance(step, dict):
                        continue
                    run = step.get("run")
                    if isinstance(run, str):
                        for m in BAD.finditer(run):
                            problems.append(f"{wf.name}: {job_name}: {m.group(0)}")
        self.assertEqual(problems, [],
                         "inputs должны идти через env, не через интерполяцию в run: "
                         + "; ".join(problems))


if __name__ == "__main__":
    unittest.main()
