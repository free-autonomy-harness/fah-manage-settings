"""Регрессия: spec-merge.yml не даёт расширить admin-merge из input.

Merge SPEC PR обходит branch protection, поэтому workflow обязан:
- иметь actor gate (оператор или доверенный бот харнеса);
- не принимать allow-list файлов из input (инвариант задаёт код);
- передавать repo/pr в скрипт через env, а не интерполяцией в run.
"""
from __future__ import annotations

import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SPEC_MERGE_YML = ROOT / ".github" / "workflows" / "spec-merge.yml"


def _doc() -> dict:
    doc = yaml.safe_load(SPEC_MERGE_YML.read_text(encoding="utf-8")) or {}
    assert isinstance(doc, dict)
    return doc


def _on(doc: dict) -> dict:
    # PyYAML трактует YAML 1.1 `on:` как boolean True.
    return doc.get("on") or doc.get(True) or {}


def _steps() -> list[dict]:
    steps: list[dict] = []
    for job in (_doc().get("jobs") or {}).values():
        if isinstance(job, dict):
            steps.extend(step for step in job.get("steps") or [] if isinstance(step, dict))
    return steps


class SpecMergeWorkflowTest(unittest.TestCase):
    def test_workflow_parses(self) -> None:
        self.assertTrue(SPEC_MERGE_YML.is_file())
        self.assertIsInstance(_doc(), dict)

    def test_no_allowed_files_input(self) -> None:
        inputs = (_on(_doc()).get("workflow_dispatch") or {}).get("inputs") or {}
        self.assertNotIn(
            "allowed_files",
            inputs,
            "allow-list файлов не должен приходить из workflow input",
        )
        self.assertEqual(set(inputs), {"repo", "pr"})

    def test_script_is_not_given_allowed_files(self) -> None:
        for step in _steps():
            run = step.get("run")
            if isinstance(run, str):
                self.assertNotIn("--allowed-files", run)

    def test_actor_gate_present_and_fail_closed(self) -> None:
        gates = [
            step
            for step in _steps()
            if isinstance(step.get("env"), dict)
            and "${{ vars.HARNESS_OPERATOR }}" in str(step["env"].get("OPERATOR") or "")
        ]
        self.assertEqual(len(gates), 1, "spec-merge.yml: нет actor gate по HARNESS_OPERATOR")
        gate = gates[0]
        self.assertEqual(gate["env"].get("ACTOR"), "${{ github.actor }}")
        run = str(gate.get("run") or "")
        # Автоматический dispatch от test-user идёт ботом харнеса.
        self.assertIn("free-autonomy-harness-bot[bot]", run)
        self.assertIn("exit 1", run)

    def test_actor_gate_runs_before_admin_token(self) -> None:
        steps = _steps()

        def index(predicate) -> int:
            for i, step in enumerate(steps):
                if predicate(step):
                    return i
            return -1

        gate = index(
            lambda step: isinstance(step.get("env"), dict)
            and "HARNESS_OPERATOR" in str(step["env"].get("OPERATOR") or "")
        )
        token = index(
            lambda step: str(step.get("id") or "") == "app"
        )
        self.assertGreaterEqual(gate, 0)
        self.assertGreaterEqual(token, 0)
        self.assertLess(gate, token, "actor gate должен стоять до выдачи Admin App token")


if __name__ == "__main__":
    unittest.main()
