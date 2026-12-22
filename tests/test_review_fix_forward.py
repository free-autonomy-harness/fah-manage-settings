"""Тесты forward_failure_events: merger -> fah-core repository_dispatch.

Контур T127: reject review'а кладёт ``review_fix_spec`` в результат merger'а,
прочие сбои -- ``merge_failure_signal``; без отправки в fah-core сигнал живёт
только в артефакте прогона и review-fix в fah-work не стартует никогда.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

import manual_dev_merge as mdm  # noqa: E402

HEAD_SHA = "a" * 40


class RecordingGH:
    """Fake gh: записывает POST-пути и payload, может бросать."""

    def __init__(self, fail: bool = False) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._fail = fail

    def post(self, path: str, payload: dict) -> None:
        if self._fail:
            raise RuntimeError("github down")
        self.calls.append((path, payload))


def _spec() -> dict:
    return {
        "version": 1,
        "kind": "review-fix-spec",
        "emitted": True,
        "repo": "free-autonomy-harness/fah-shell",
        "pr": 52,
        "head_sha": HEAD_SHA,
        "head_ref": "fuzz13-adversarial",
        "review_run_id": 123,
        "details_url": "https://github.com/free-autonomy-harness/fah-verify/actions/runs/123",
        "title": "masked title",
        "summary": "masked summary",
        "points": ["point one"],
        "signal_ordinal": 1,
        "cap": 2,
        "capped": False,
        "instruction": "same sha never retried",
        "action": "spec-only",
    }


def _signal() -> dict:
    return {
        "kind": "merge-failure-signal",
        "version": 1,
        "repo": "free-autonomy-harness/fah-connection",
        "pr": 17,
        "head_sha": HEAD_SHA,
        "run_id": 50834267617,
        "details_url": "https://github.com/free-autonomy-harness/fah-manage-settings/actions/runs/50834267617",
        "error_class": "infra",
        "reason_masked": "PR не открыт (state=closed)",
        "checked": ["head", "pause", "files", "native", "review"],
    }


class ReviewFixForwardTest(unittest.TestCase):
    def test_review_fix_spec_is_forwarded_in_merger_form(self) -> None:
        gh = RecordingGH()
        forwarded = mdm.forward_failure_events(gh, {"review_fix_spec": _spec()})
        self.assertEqual(forwarded, ["review-fix"])
        self.assertEqual(len(gh.calls), 1)
        path, payload = gh.calls[0]
        self.assertEqual(path, "/repos/free-autonomy-harness/fah-core/dispatches")
        self.assertEqual(payload["event_type"], "review-fix")
        client = payload["client_payload"]
        # details_url переименован в review_details_url, ключи 1:1.
        self.assertNotIn("details_url", client)
        self.assertEqual(
            client["review_details_url"],
            "https://github.com/free-autonomy-harness/fah-verify/actions/runs/123",
        )
        self.assertEqual(client["pr"], 52)
        self.assertEqual(client["head_sha"], HEAD_SHA)
        self.assertTrue(client["emitted"])
        self.assertEqual(client["action"], "spec-only")
        self.assertEqual(client["signal_ordinal"], 1)

    def test_merge_failure_signal_is_forwarded_as_is(self) -> None:
        gh = RecordingGH()
        forwarded = mdm.forward_failure_events(
            gh, {"merge_failure_signal": _signal()}
        )
        self.assertEqual(forwarded, ["merge-failure"])
        path, payload = gh.calls[0]
        self.assertEqual(path, "/repos/free-autonomy-harness/fah-core/dispatches")
        self.assertEqual(payload["event_type"], "merge-failure")
        self.assertEqual(payload["client_payload"], _signal())

    def test_review_fix_takes_priority_over_merge_failure(self) -> None:
        gh = RecordingGH()
        forwarded = mdm.forward_failure_events(
            gh, {"review_fix_spec": _spec(), "merge_failure_signal": _signal()}
        )
        self.assertEqual(forwarded, ["review-fix"])
        self.assertEqual(len(gh.calls), 1)
        self.assertEqual(gh.calls[0][1]["event_type"], "review-fix")

    def test_no_signals_no_dispatch(self) -> None:
        gh = RecordingGH()
        self.assertEqual(mdm.forward_failure_events(gh, {"merged": False}), [])
        self.assertEqual(gh.calls, [])

    def test_unemitted_spec_not_forwarded(self) -> None:
        spec = _spec()
        spec["emitted"] = False
        gh = RecordingGH()
        self.assertEqual(mdm.forward_failure_events(gh, {"review_fix_spec": spec}), [])
        self.assertEqual(gh.calls, [])

    def test_dispatch_failure_is_best_effort(self) -> None:
        gh = RecordingGH(fail=True)
        # forward_failure_events не бросает: сбой отправки не меняет исход
        # merger'а (fail уже зафиксирован в result/exit code).
        forwarded = mdm.forward_failure_events(
            gh, {"merge_failure_signal": _signal()}
        )
        self.assertEqual(forwarded, [])
        # Сам result тоже не мутируется форвардом.
        result = {"merge_failure_signal": _signal(), "merged": False}
        mdm.forward_failure_events(RecordingGH(fail=True), result)
        self.assertIn("merge_failure_signal", result)
        self.assertFalse(result["merged"])

    def test_gh_none_is_noop(self) -> None:
        self.assertEqual(
            mdm.forward_failure_events(None, {"review_fix_spec": _spec()}), []
        )

    # --- контракт с fah-core: лимиты и secret-формы (core dispatch.py) ---
    def test_title_and_points_fit_core_limits(self) -> None:
        # Литеральные лимиты контракта fah-core (dispatch.py): 500/2000/1000/8000.
        # Не mdm-константы: дрейф значений core должен ловиться здесь.
        spec = _spec()
        spec["title"] = "t" * 600
        spec["summary"] = "s" * 2500
        spec["points"] = ["p" * 1200]
        spec["instruction"] = "i" * 9000
        gh = RecordingGH()
        mdm.forward_failure_events(gh, {"review_fix_spec": spec})
        client = gh.calls[0][1]["client_payload"]
        self.assertEqual(len(client["title"]), 500)
        self.assertEqual(len(client["summary"]), 2000)
        self.assertEqual(len(client["points"][0]), 1000)
        self.assertEqual(len(client["instruction"]), 8000)

    def test_secret_name_forms_are_masked_for_core(self) -> None:
        spec = _spec()
        spec["title"] = "SUBQ_API_KEY не задан"
        spec["summary"] = "Authorization: Bearer abc.def"
        # Низкоэнтропийные значения: ядро видит форму key=..., а gitleaks
        # (generic-api-key по энтропии) на таком литерале не срабатывает.
        spec["points"] = ["GH_TOKEN истёк", "token=xxxxxxxx"]
        gh = RecordingGH()
        mdm.forward_failure_events(gh, {"review_fix_spec": spec})
        client = gh.calls[0][1]["client_payload"]
        # Позитивные проверки результата: форма вырезана, остальной текст цел.
        self.assertEqual(client["title"], "REDACTED не задан")
        self.assertEqual(client["summary"], "Authorization: REDACTED")
        self.assertEqual(client["points"][0], "REDACTED истёк")
        self.assertEqual(client["points"][1], "REDACTED")
        for field in ("title", "summary"):
            self.assertIsNone(
                mdm.CORE_REVIEW_FIX_SECRET_NAME_RE.search(client[field]), field
            )
            self.assertIsNone(
                mdm.CORE_REVIEW_FIX_BEARER_RE.search(client[field]), field
            )
        for point in client["points"]:
            self.assertIsNone(mdm.CORE_REVIEW_FIX_SECRET_NAME_RE.search(point))
            self.assertIsNone(mdm.CORE_REVIEW_FIX_BEARER_RE.search(point))

    def test_zero_review_run_id_becomes_null(self) -> None:
        spec = _spec()
        spec["review_run_id"] = 0
        gh = RecordingGH()
        mdm.forward_failure_events(gh, {"review_fix_spec": spec})
        self.assertIsNone(gh.calls[0][1]["client_payload"]["review_run_id"])

    def test_capped_spec_is_not_forwarded(self) -> None:
        # Реальная capped-форма maybe_emit_review_fix_spec: короткий record
        # без title/summary/points/instruction.
        spec = {
            "version": 1,
            "kind": "review-fix-spec",
            "emitted": False,
            "repo": "free-autonomy-harness/fah-shell",
            "pr": 52,
            "head_sha": HEAD_SHA,
            "head_ref": "fuzz13-adversarial",
            "signal_ordinal": 3,
            "cap": 2,
            "capped": True,
            "action": "cap-reached",
        }
        gh = RecordingGH()
        self.assertEqual(mdm.forward_failure_events(gh, {"review_fix_spec": spec}), [])
        self.assertEqual(gh.calls, [])

    def test_merge_failure_without_coords_is_not_sent(self) -> None:
        cases = (
            {"repo": "", "pr": 0, "head_sha": ""},
            {"repo": "a/b.git"},
            {"repo": "a../b"},
            {"repo": "owner-/repo"},
            {"pr": True},
            {"head_sha": HEAD_SHA.upper()},
        )
        for patch in cases:
            with self.subTest(patch=patch):
                signal = _signal()
                signal.update(patch)
                gh = RecordingGH()
                self.assertEqual(
                    mdm.forward_failure_events(gh, {"merge_failure_signal": signal}),
                    [],
                )
                self.assertEqual(gh.calls, [])

    def test_failed_review_fix_dispatch_does_not_fall_back(self) -> None:
        class FailOnceGH(RecordingGH):
            def post(self, path: str, payload: dict) -> None:
                if not self.calls:
                    raise RuntimeError("github down")
                super().post(path, payload)

        gh = FailOnceGH()
        forwarded = mdm.forward_failure_events(
            gh, {"review_fix_spec": _spec(), "merge_failure_signal": _signal()}
        )
        self.assertEqual(forwarded, [])
        self.assertEqual(gh.calls, [])  # merge-failure как fallback не ушёл


if __name__ == "__main__":
    unittest.main()
