"""Тесты forward_failure_events: merger -> fah-core repository_dispatch.

Контур T127: reject review'а кладёт ``review_fix_spec`` в результат merger'а,
прочие сбои -- ``merge_failure_signal``; без отправки в fah-core сигнал живёт
только в артефакте прогона и review-fix в fah-work не стартует никогда.
"""

from __future__ import annotations

import contextlib
import io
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
        "base_sha": "c" * 40,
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
    def test_review_fix_spec_is_forwarded_in_canonical_form(self) -> None:
        gh = RecordingGH()
        forwarded = mdm.forward_failure_events(gh, {"review_fix_spec": _spec()})
        self.assertEqual(forwarded, ["review-fix"])
        self.assertEqual(len(gh.calls), 1)
        path, payload = gh.calls[0]
        self.assertEqual(path, "/repos/free-autonomy-harness/fah-core/dispatches")
        self.assertEqual(payload["event_type"], "review-fix")
        client = payload["client_payload"]
        # canonical-форма core: spec вложен, details_url -> spec.details_url.
        self.assertEqual(client["repo"], "free-autonomy-harness/fah-shell")
        self.assertEqual(client["pr"], 52)
        self.assertEqual(client["head_sha"], HEAD_SHA)
        self.assertEqual(client["head_ref"], "fuzz13-adversarial")
        self.assertEqual(client["base_sha"], "c" * 40)
        self.assertEqual(
            client["spec"]["details_url"],
            "https://github.com/free-autonomy-harness/fah-verify/actions/runs/123",
        )
        self.assertNotIn("details_url", client)
        self.assertNotIn("review_details_url", client)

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
        client = gh.calls[0][1]["client_payload"]["spec"]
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
        client = gh.calls[0][1]["client_payload"]["spec"]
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
        self.assertIsNone(gh.calls[0][1]["client_payload"]["spec"]["review_run_id"])

    def test_capped_spec_is_not_forwarded(self) -> None:
        # Реальная capped-форма maybe_emit_review_fix_spec
        # (scripts/manual_dev_merge.py:2000-2006): ровно четыре ключа.
        spec = {
            "emitted": False,
            "capped": True,
            "cap": 2,
            "signal_ordinal": 3,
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


class ReviewFixPayloadContractTest(unittest.TestCase):
    """client_payload review-fix: лимит GitHub и точный контракт fah-core."""

    def _client(self, spec: dict | None = None) -> dict:
        gh = RecordingGH()
        forwarded = mdm.forward_failure_events(
            gh, {"review_fix_spec": _spec() if spec is None else spec}
        )
        self.assertEqual(forwarded, ["review-fix"])
        self.assertEqual(len(gh.calls), 1)  # fake-gh: реальной сети нет
        return gh.calls[0][1]["client_payload"]

    def test_payload_fits_github_limit_with_exact_core_keys(self) -> None:
        # GitHub: не больше 10 top-level свойств client_payload.
        client = self._client()
        self.assertLessEqual(
            len(client), mdm.GITHUB_DISPATCH_MAX_PAYLOAD_PROPERTIES
        )
        # Ровно canonical-набор ядра, без полей merger-shape.
        self.assertEqual(set(client), mdm.CORE_REVIEW_FIX_PAYLOAD_KEYS)
        self.assertEqual(set(client["spec"]), mdm.CORE_REVIEW_FIX_SPEC_KEYS)
        for key in (
            "version",
            "kind",
            "emitted",
            "action",
            "cap",
            "signal_ordinal",
            "review_details_url",
        ):
            self.assertNotIn(key, client)

    def test_each_field_is_nonempty_and_valid_for_core(self) -> None:
        client = self._client()
        self.assertIsNotNone(
            mdm.CORE_REVIEW_FIX_REPO_RE.fullmatch(client["repo"])
        )
        self.assertIsInstance(client["pr"], int)
        self.assertGreater(client["pr"], 0)
        for field in ("head_sha", "base_sha"):
            self.assertRegex(client[field], r"^[0-9a-f]{40}$")
        self.assertNotEqual(client["base_sha"], client["head_sha"])
        self.assertTrue(mdm._review_fix_head_ref_valid(client["head_ref"]))
        spec = client["spec"]
        self.assertTrue(spec["title"].strip())
        self.assertTrue(spec["instruction"].strip())
        self.assertIsInstance(spec["capped"], bool)
        self.assertTrue(all(point.strip() for point in spec["points"]))
        self.assertIsInstance(spec["review_run_id"], int)
        self.assertTrue(spec["details_url"].startswith("https://"))

    def test_title_falls_back_to_summary_like_core(self) -> None:
        spec = _spec()
        spec["title"] = ""
        spec["summary"] = "first line\n- bullet"
        client = self._client(spec)
        self.assertEqual(client["spec"]["title"], "first line")
        self.assertEqual(client["spec"]["summary"], "first line\n- bullet")

    def test_invalid_details_url_becomes_null(self) -> None:
        spec = _spec()
        spec["details_url"] = "not a url"
        client = self._client(spec)
        self.assertIsNone(client["spec"]["details_url"])

    def test_422_error_is_logged_without_payload_or_secrets(self) -> None:
        class Reject422GH(RecordingGH):
            def post(self, path: str, payload: dict) -> None:
                raise RuntimeError(
                    "GitHub API 422: No more than 10 properties are allowed; "
                    "token ghp_" + "B" * 30
                )

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            forwarded = mdm.forward_failure_events(
                Reject422GH(), {"review_fix_spec": _spec()}
            )
        self.assertEqual(forwarded, [])
        log = err.getvalue()
        self.assertIn("422", log)
        self.assertIn("No more than 10 properties", log)
        # Ни payload, ни секретов в логе.
        self.assertNotIn("ghp_", log)
        self.assertNotIn("masked title", log)
        self.assertNotIn("masked summary", log)
        self.assertNotIn(HEAD_SHA, log)


if __name__ == "__main__":
    unittest.main()
