"""Тесты Snap-приоритизации merge-train (scripts/snap_priority.py).

Контракт: rank_ready только ПЕРЕСТАВЛЯЕТ готовые каналы. Любая
недоступность Snap, выключенный kill-switch, низкая confidence, близкий
margin или мусорный ответ возвращают None -- тогда merge_train сохраняет
свой детерминированный порядок. State, уходящий в Snap, содержит только
policy-метаданные (без SHA/title/body/токенов).
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

import snap_priority as sp  # noqa: E402

LEVELS = ("low", "normal", "urgent")


# -------------------------------------------------------------------- fakes
def probs(low: float, normal: float, urgent: float) -> dict[str, float]:
    return {"low": low, "normal": normal, "urgent": urgent}


def answer(probabilities: dict[str, float], confidence: float = 0.9) -> dict:
    return {
        "type": "score",
        "score": 0.0,
        "legend": {},
        "probabilities": dict(probabilities),
        "confidence": confidence,
    }


def make_decide(specs, confidence=0.9, calls=None):
    """Fake decide: answers идут в порядке sorted(specs), как ids внутри rank_ready."""

    def decide(state, questions):
        if calls is not None:
            calls.append((state, questions))
        out = {}
        for index, channel_id in enumerate(sorted(specs)):
            conf = confidence(channel_id) if callable(confidence) else confidence
            out[f"priority_{index}"] = answer(specs[channel_id], conf)
        return out

    return decide


def never_called(state, questions):  # pragma: no cover - вызов = провал теста
    raise AssertionError("decide_fn не должен вызываться")


def channel_meta(channel_id: str, number: int) -> dict:
    return {
        "channel_id": channel_id,
        "repository": f"free-autonomy-harness/repo-{number}",
        "pr": number,
        "base_ref": "main",
        "head_ref": f"harness/issue-{number}",
        "issue": number,
        "lane_remaining": 1,
        "files": [f"docs/{channel_id}.md"],
    }


class RankReadyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.state = {
            channel_id: channel_meta(channel_id, number)
            for number, channel_id in enumerate(("chan-a", "chan-b", "chan-c"), start=1)
        }

    def test_orders_by_expected_score_and_builds_questions(self) -> None:
        # E(a)=0*0.05+1*0.15+2*0.8=1.75; E(c)=0.1+0.8+1.0=1.4; E(b)=0.4
        specs = {
            "chan-a": probs(0.05, 0.15, 0.8),
            "chan-b": probs(0.7, 0.2, 0.1),
            "chan-c": probs(0.1, 0.4, 0.5),
        }
        calls: list = []
        result = sp.rank_ready(
            self.state, list(specs), decide_fn=make_decide(specs, calls=calls)
        )
        self.assertEqual(result, ["chan-a", "chan-c", "chan-b"])
        self.assertEqual(len(calls), 1)
        _, questions = calls[0]
        self.assertEqual([q["name"] for q in questions], ["priority_0", "priority_1", "priority_2"])
        for question in questions:
            self.assertEqual(question["type"], "score")
            self.assertEqual(question["criteria"], list(LEVELS))
        self.assertIn("channel_id=chan-a", questions[0]["instructions"])
        self.assertIn("repo=free-autonomy-harness/repo-1", questions[0]["instructions"])
        self.assertIn("PR #1", questions[0]["instructions"])

    def test_result_is_only_a_permutation(self) -> None:
        specs = {
            "chan-a": probs(0.0, 0.0, 1.0),
            "chan-b": probs(0.0, 1.0, 0.0),
            "chan-c": probs(1.0, 0.0, 0.0),
        }
        result = sp.rank_ready(self.state, list(specs), decide_fn=make_decide(specs))
        self.assertIsNotNone(result)
        self.assertEqual(sorted(result), sorted(specs))
        self.assertEqual(len(result), len(set(result)))

    def test_state_carries_only_policy_metadata(self) -> None:
        state = {
            "chan-a": {
                **channel_meta("chan-a", 1),
                "head_sha": "a" * 40,
                "title": "secret title",
                "body": "secret body",
                "token": "ghp_secret",
            },
            "chan-b": channel_meta("chan-b", 2),
        }
        specs = {
            "chan-a": probs(1.0, 0.0, 0.0),
            "chan-b": probs(0.0, 0.0, 1.0),
        }
        calls: list = []
        sp.rank_ready(state, list(specs), decide_fn=make_decide(specs, calls=calls))
        sent_state, _ = calls[0]
        self.assertEqual(
            set(sent_state["chan-a"]),
            {"channel_id", "repository", "pr", "base_ref", "head_ref", "issue", "lane_remaining", "files"},
        )
        dumped = json.dumps(sent_state)
        for forbidden in ("a" * 40, "secret title", "secret body", "ghp_secret", "head_sha"):
            self.assertNotIn(forbidden, dumped)

    def test_state_entry_not_a_mapping_returns_none(self) -> None:
        self.assertIsNone(
            sp.rank_ready({"chan-a": "oops"}, ["chan-a", "chan-b"], decide_fn=never_called)
        )

    def test_state_not_a_mapping_returns_none(self) -> None:
        self.assertIsNone(sp.rank_ready([], ["chan-a", "chan-b"], decide_fn=never_called))

    def test_margin_too_small_falls_back(self) -> None:
        # E(a)=1.5, E(b)=1.4 -> margin 0.1 < 0.2
        specs = {
            "chan-a": probs(0.25, 0.0, 0.75),
            "chan-b": probs(0.3, 0.0, 0.7),
        }
        self.assertIsNone(sp.rank_ready(self.state, list(specs), decide_fn=make_decide(specs)))

    def test_expected_out_collects_scores_on_rank(self) -> None:
        specs = {
            "chan-a": probs(0.05, 0.15, 0.8),
            "chan-b": probs(0.7, 0.2, 0.1),
            "chan-c": probs(0.1, 0.4, 0.5),
        }
        expected: dict[str, float] = {}
        result = sp.rank_ready(
            self.state,
            list(specs),
            decide_fn=make_decide(specs),
            expected_out=expected,
        )
        self.assertEqual(result, ["chan-a", "chan-c", "chan-b"])
        self.assertEqual(set(expected), {"chan-a", "chan-b", "chan-c"})
        self.assertAlmostEqual(expected["chan-a"], 1.75)
        self.assertAlmostEqual(expected["chan-c"], 1.4)
        self.assertAlmostEqual(expected["chan-b"], 0.4)

    def test_expected_out_keeps_scores_when_margin_falls_back(self) -> None:
        # Audit E заполняется и при fallback по margin: видно, что Snap
        # ответил, но разрыв слишком мал для смены порядка.
        specs = {
            "chan-a": probs(0.25, 0.0, 0.75),
            "chan-b": probs(0.3, 0.0, 0.7),
        }
        expected: dict[str, float] = {}
        self.assertIsNone(
            sp.rank_ready(
                self.state,
                list(specs),
                decide_fn=make_decide(specs),
                expected_out=expected,
            )
        )
        self.assertAlmostEqual(expected["chan-a"], 1.5)
        self.assertAlmostEqual(expected["chan-b"], 1.4)

    def test_expected_out_stays_empty_on_garbage(self) -> None:
        expected: dict[str, float] = {}
        self.assertIsNone(
            sp.rank_ready(
                self.state,
                ["chan-a", "chan-b"],
                decide_fn=lambda state, questions: {"priority_0": "nope"},
                expected_out=expected,
            )
        )
        self.assertEqual(expected, {})

    def test_margin_at_threshold_is_accepted(self) -> None:
        # E(a)=1.7, E(b)=1.5 -> margin ровно 0.2
        specs = {
            "chan-a": probs(0.15, 0.0, 0.85),
            "chan-b": probs(0.25, 0.0, 0.75),
        }
        self.assertEqual(
            sp.rank_ready(self.state, list(specs), decide_fn=make_decide(specs)),
            ["chan-a", "chan-b"],
        )

    def test_low_confidence_falls_back(self) -> None:
        specs = {
            "chan-a": probs(0.0, 0.0, 1.0),
            "chan-b": probs(1.0, 0.0, 0.0),
        }
        self.assertIsNone(
            sp.rank_ready(
                self.state,
                list(specs),
                decide_fn=make_decide(
                    specs, confidence=lambda cid: 0.39 if cid == "chan-a" else 0.9
                ),
            )
        )

    def test_confidence_at_threshold_is_accepted(self) -> None:
        specs = {
            "chan-a": probs(0.0, 0.0, 1.0),
            "chan-b": probs(1.0, 0.0, 0.0),
        }
        self.assertIsNotNone(
            sp.rank_ready(self.state, list(specs), decide_fn=make_decide(specs, confidence=0.4))
        )

    def test_exception_returns_none(self) -> None:
        def decide(state, questions):
            raise RuntimeError("Snap down")

        self.assertIsNone(sp.rank_ready(self.state, ["chan-a", "chan-b"], decide_fn=decide))

    def test_too_few_candidates_returns_none(self) -> None:
        for ids in ([], ["chan-a"]):
            with self.subTest(ids=ids):
                self.assertIsNone(sp.rank_ready(self.state, ids, decide_fn=never_called))

    def test_too_many_candidates_returns_none(self) -> None:
        ids = [f"chan-{index:02d}" for index in range(sp.MAX_SNAP_CANDIDATES + 1)]
        state = {channel_id: channel_meta(channel_id, 1) for channel_id in ids}
        self.assertIsNone(sp.rank_ready(state, ids, decide_fn=never_called))

    def test_max_candidates_boundary_is_ranked(self) -> None:
        ids = [f"chan-{index:02d}" for index in range(sp.MAX_SNAP_CANDIDATES)]
        state = {channel_id: channel_meta(channel_id, 1) for channel_id in ids}
        # Топ-2 различимы (margin 0.5), остальные -- общий низкий уровень.
        specs = {
            channel_id: (
                probs(0.0, 0.0, 1.0)
                if index == 0
                else probs(0.0, 0.5, 0.5)
                if index == 1
                else probs(1.0, 0.0, 0.0)
            )
            for index, channel_id in enumerate(ids)
        }
        result = sp.rank_ready(state, ids, decide_fn=make_decide(specs))
        self.assertIsNotNone(result)
        self.assertEqual(sorted(result), ids)
        self.assertEqual(result[0], ids[0])
        self.assertEqual(result[1], ids[1])

    def test_duplicate_candidates_return_none(self) -> None:
        self.assertIsNone(
            sp.rank_ready(self.state, ["chan-a", "chan-a"], decide_fn=never_called)
        )

    def test_kill_switch_returns_none(self) -> None:
        specs = {
            "chan-a": probs(0.0, 0.0, 1.0),
            "chan-b": probs(1.0, 0.0, 0.0),
        }
        with mock.patch.dict(os.environ, {sp.KILL_SWITCH_ENV: "0"}):
            self.assertIsNone(
                sp.rank_ready(self.state, list(specs), decide_fn=never_called)
            )

    def test_numeric_level_keys_are_accepted(self) -> None:
        specs = {
            "chan-a": {"0": 0.1, "1": 0.2, "2": 0.7},
            "chan-b": {"0": 0.7, "1": 0.2, "2": 0.1},
        }
        self.assertEqual(
            sp.rank_ready(self.state, list(specs), decide_fn=make_decide(specs)),
            ["chan-a", "chan-b"],
        )

    def test_garbage_answers_return_none(self) -> None:
        good = answer(probs(0.0, 0.0, 1.0))
        other = answer(probs(1.0, 0.0, 0.0))
        cases = {
            "none": None,
            "text": "nope",
            "list": [good, other],
            "missing answer": {"priority_0": good},
            "extra answer": {"priority_0": good, "priority_1": other, "priority_2": good},
            "answer not object": {"priority_0": good, "priority_1": "x"},
            "no probabilities": {"priority_0": {"confidence": 0.9}, "priority_1": other},
            "probabilities not object": {
                "priority_0": {**good, "probabilities": [0.0, 0.0, 1.0]},
                "priority_1": other,
            },
            "bad sum": {"priority_0": answer(probs(0.1, 0.1, 0.1)), "priority_1": other},
            "out of range": {"priority_0": answer(probs(-0.1, 0.4, 0.7)), "priority_1": other},
            "unknown level": {
                "priority_0": answer({"low": 0.5, "normal": 0.2, "urgent": 0.1, "critical": 0.2}),
                "priority_1": other,
            },
            "duplicate level": {
                "priority_0": answer({"low": 0.5, "0": 0.2, "urgent": 0.3}),
                "priority_1": other,
            },
            "non numeric probability": {
                "priority_0": answer({"low": "x", "normal": 0.2, "urgent": 0.8}),
                "priority_1": other,
            },
            "missing confidence": {
                "priority_0": {k: v for k, v in good.items() if k != "confidence"},
                "priority_1": other,
            },
            "non numeric confidence": {
                "priority_0": {**good, "confidence": "high"},
                "priority_1": other,
            },
        }
        for label, reply in cases.items():
            with self.subTest(case=label):
                self.assertIsNone(
                    sp.rank_ready(
                        self.state,
                        ["chan-a", "chan-b"],
                        decide_fn=lambda state, questions, reply=reply: reply,
                    )
                )


class LazyClientTest(unittest.TestCase):
    STUB = '''
import json

DEFAULT_PROVIDER = "nvidia"

def decide(state, questions, timeout=None):
    with open({calls!r}, "w", encoding="utf-8") as handle:
        json.dump({{"state": state, "questions": questions,
                   "timeout": timeout}}, handle)
    answers = {{}}
    for index in range(len(questions)):
        urgent = index == 1
        answers["priority_%d" % index] = {{
            "type": "score",
            "score": 2.0 if urgent else 0.0,
            "probabilities": ({{"low": 0.0, "normal": 0.0, "urgent": 1.0}}
                              if urgent else {{"low": 1.0, "normal": 0.0, "urgent": 0.0}}),
            "confidence": 0.9,
        }}
    return answers
'''

    def setUp(self) -> None:
        self.state = {
            channel_id: channel_meta(channel_id, number)
            for number, channel_id in enumerate(("chan-a", "chan-b", "chan-c"), start=1)
        }
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.calls = self.directory / "calls.json"

    def _write_stub(self) -> None:
        (self.directory / "decision_model.py").write_text(
            self.STUB.format(calls=str(self.calls)), encoding="utf-8"
        )

    def test_loads_decision_model_from_core_scripts_env(self) -> None:
        self._write_stub()
        env = {
            sp.CORE_SCRIPTS_ENV: str(self.directory),
            sp.TIMEOUT_ENV: "7",
        }
        with mock.patch.dict(os.environ, env):
            result = sp.rank_ready(self.state, ["chan-a", "chan-b", "chan-c"])
        # priority_1 = chan-b (sorted ids): urgent; остальные low.
        self.assertEqual(result, ["chan-b", "chan-a", "chan-c"])
        recorded = json.loads(self.calls.read_text(encoding="utf-8"))
        self.assertEqual(recorded["timeout"], 7.0)
        self.assertEqual(len(recorded["questions"]), 3)
        self.assertEqual(
            recorded["state"]["chan-a"]["channel_id"], "chan-a"
        )

    def test_garbage_timeout_uses_documented_default(self) -> None:
        self._write_stub()
        env = {
            sp.CORE_SCRIPTS_ENV: str(self.directory),
            sp.TIMEOUT_ENV: "not-a-number",
        }
        with mock.patch.dict(os.environ, env):
            sp.rank_ready(self.state, ["chan-a", "chan-b"])
        recorded = json.loads(self.calls.read_text(encoding="utf-8"))
        self.assertEqual(recorded["timeout"], sp.DEFAULT_SNAP_PRIORITY_TIMEOUT)

    def test_no_decision_model_is_noop(self) -> None:
        empty = self.directory / "empty"
        empty.mkdir()
        with mock.patch.object(sp, "_core_script_dirs", return_value=[empty]):
            self.assertIsNone(sp.rank_ready(self.state, ["chan-a", "chan-b"]))

    def test_broken_decision_model_is_noop(self) -> None:
        (self.directory / "decision_model.py").write_text(
            "raise RuntimeError('broken checkout')\n", encoding="utf-8"
        )
        with mock.patch.object(sp, "_core_script_dirs", return_value=[self.directory]):
            self.assertIsNone(sp.rank_ready(self.state, ["chan-a", "chan-b"]))

    def test_legacy_subq_client_degrades_with_warning(self) -> None:
        (self.directory / "decision_model.py").write_text(
            "DEFAULT_PROVIDER = 'subq'\n", encoding="utf-8"
        )
        sp._LEGACY_WARNED = False
        stderr = io.StringIO()
        with mock.patch.object(
            sp, "_core_script_dirs", return_value=[self.directory]
        ), mock.patch("sys.stderr", stderr):
            self.assertIsNone(sp.rank_ready(self.state, ["chan-a", "chan-b"]))
        self.assertIn("not the Nemotron client", stderr.getvalue())
        self.assertIn("Snap priority disabled", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
