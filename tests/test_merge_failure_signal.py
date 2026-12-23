"""Тесты merge-failure signal: merger эмитит сигнал для infra/retryable/owner.

Контракт владельца (2026-12-20, U2 плана unconfirmed-issue): при сбое
merge-контура вне content reject merger кладёт в результат прогона
(artifact ``manual-dev-merge-result.json``) структурированный
``merge-failure-signal``.  Issue не создаётся и не мутируется: ни
``/issues`` запросов, ни POST в issues.  Content reject уже несёт
``review-fix-spec`` и сигнала не получает.  Классификация -- Snap
``decide()``, при недоступности детерминированный fallback по маркерам.
"""
from __future__ import annotations

import io
import json
import os
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

import manual_dev_merge as mdm  # noqa: E402
from gh import GitHubError  # noqa: E402

HEAD_SHA = "a" * 40
REVIEWER_APP_ID = 424242
MANAGE_APP_ID = 130773
NATIVE_APP_ID = 15368
VERIFY_DETAILS = (
    "https://github.com/free-autonomy-harness/fah-verify/actions/runs/777"
)
# Собирается в runtime: ci.yml gitleaks сканирует только added lines, и
# token-shaped литералы в новом файле дали бы false positive.
SECRET = "-".join(("merge", "signal", "secret", "123456"))


def fake_token() -> str:
    """Token-shaped fixture собирается в runtime: literal не станет added line.

    ci.yml gitleaks сканирует только added lines, поэтому строки вида
    ``ghs_...`` в новом файле не должны быть литералами (см. test_ci_workflow).
    """
    return "ghs_" + "fake_token_1234567890"

POLICY = mdm.ChannelPolicy(
    channel_id="test-channel",
    enabled=True,
    repository="free-autonomy-harness/fah-shell",
    base_ref="main",
    head_ref="manual/test-channel",
    pr=7,
    native_checks=("unit",),
    issue=None,
    issue_repo=None,
    allowed_paths=None,
)

SIGNAL_KEYS = {
    "kind",
    "version",
    "repo",
    "pr",
    "head_sha",
    "run_id",
    "details_url",
    "error_class",
    "reason_masked",
    "checked",
}


def native_run(**overrides: object) -> dict:
    base = {
        "id": 10,
        "name": "unit",
        "head_sha": HEAD_SHA,
        "status": "completed",
        "conclusion": "success",
        "app": {"id": NATIVE_APP_ID},
        "details_url": "https://github.com/free-autonomy-harness/fah-shell/actions/runs/10",
    }
    base.update(overrides)
    return base


def review_run(**overrides: object) -> dict:
    base = {
        "id": 300,
        "name": "meta-review",
        "head_sha": HEAD_SHA,
        "status": "completed",
        "conclusion": "failure",
        "app": {"id": REVIEWER_APP_ID},
        "details_url": VERIFY_DETAILS,
        "output": {
            "title": "meta-review: reject",
            "summary": "Verdict: `reject`\n\n- changes are unsafe",
        },
    }
    base.update(overrides)
    return base


def pr_payload() -> dict:
    return {
        "number": POLICY.pr,
        "state": "open",
        "merged": False,
        "merged_at": None,
        "draft": False,
        "title": "manual channel PR",
        "body": "Manual development change.",
        "head": {
            "sha": HEAD_SHA,
            "ref": POLICY.head_ref,
            "repo": {"full_name": POLICY.repository},
        },
        "base": {
            "sha": "c" * 40,
            "ref": "main",
            "repo": {"full_name": POLICY.repository},
        },
        "mergeable": True,
        "mergeable_state": "blocked",
        "changed_files": 1,
    }


class FakeGH:
    """Local API double: pulls/commits/check-runs/variables + запись мутаций."""

    def __init__(
        self,
        *,
        token: str | None = None,
        pause: str = "false",
        pause_error: Exception | None = None,
        dispatch_error: Exception | None = None,
        review_runs: list[dict] | None = None,
        review_runs_after_dispatch: list[dict] | None = None,
        native_runs: list[dict] | None = None,
        commits: list[str] | None = None,
    ) -> None:
        self.token = token or fake_token()
        self.pause = pause
        self.pause_error = pause_error
        self.dispatch_error = dispatch_error
        self.review_runs = [dict(run) for run in review_runs or []]
        self.review_runs_after_dispatch = review_runs_after_dispatch
        self.native_runs = [dict(run) for run in native_runs or [native_run()]]
        self.commits = list(commits if commits is not None else [HEAD_SHA])
        self.dispatched = False
        self.get_paths: list[str] = []
        self.posts: list[tuple[str, dict]] = []
        self.puts: list[tuple[str, dict]] = []

    def _check_runs(self, sha: str, name: str) -> list[dict]:
        if sha != HEAD_SHA:
            return []
        if name == "meta-review":
            runs = self.review_runs
            if self.dispatched and self.review_runs_after_dispatch is not None:
                runs = self.review_runs_after_dispatch
        else:
            runs = self.native_runs
        return [dict(run) for run in runs if str(run.get("name") or "") == name]

    def get(self, path: str) -> object:
        self.get_paths.append(path)
        parsed = urlparse(path)
        if "/actions/variables/" in parsed.path:
            if self.pause_error is not None:
                raise self.pause_error
            return {"name": "HARNESS_PAUSED", "value": self.pause}
        match = re.search(r"/commits/([0-9a-f]{40})/check-runs", parsed.path)
        if match:
            name = (parse_qs(parsed.query).get("check_name") or [""])[0]
            return {"check_runs": self._check_runs(match.group(1), name)}
        if re.search(r"/pulls/\d+/commits$", parsed.path):
            return [{"sha": sha} for sha in self.commits]
        if re.search(r"/pulls/\d+/files$", parsed.path):
            return [
                {
                    "filename": "src/main.py",
                    "status": "modified",
                    "patch": "@@\n+changed\n",
                }
            ]
        if re.search(r"/pulls/\d+$", parsed.path):
            return pr_payload()
        raise AssertionError(f"unexpected GET {path}")

    def post(self, path: str, data: dict | None = None) -> object:
        self.posts.append((path, dict(data or {})))
        if self.dispatch_error is not None:
            raise self.dispatch_error
        self.dispatched = True
        return {}

    def put(self, path: str, data: dict | None = None) -> object:
        self.puts.append((path, dict(data or {})))
        return {"merged": True, "sha": "d" * 40}


def assert_no_issue_mutation(test: unittest.TestCase, gh: FakeGH) -> None:
    """Сигнал не создаёт и не мутирует issues: ни GET, ни POST."""
    test.assertFalse(any("/issues" in path for path in gh.get_paths))
    test.assertFalse(any("/issues" in path for path, _ in gh.posts))
    test.assertFalse(any("/issues" in path for path, _ in gh.puts))


class ClassifyTest(unittest.TestCase):
    def test_fallback_each_class(self) -> None:
        cases = (
            # owner: действия владельца/оператора
            ("pause включён: manage-repo='true'; target repo='false'", None, "owner"),
            ("unknown channel_id 'gone' — merge запрещён (fail-closed)", None, "owner"),
            ("channel 'x' disabled — merge запрещён до включения bridge", None, "owner"),
            # infra: сломалась инфраструктура/мердж-система
            (
                "pause state HARNESS_PAUSED в o/r неизвестен (GitHub 403) — merge запрещён",
                403,
                "infra",
            ),
            (
                "dispatch manual-channel meta-review в fah-verify не удался "
                "(GitHub 422) — merge запрещён",
                422,
                "infra",
            ),
            ("новый meta-review неуспешен (cancelled); verdict=cancelled", None, "infra"),
            ("GitHub вернул неожиданный payload merge", None, "infra"),
            # retryable: тот же прогон можно повторить
            (
                "таймаут ожидания fresh meta-review: новый meta-review "
                "ещё не завершён (in_progress)",
                None,
                "retryable",
            ),
            ("meta-review unavailable после единственного повтора", None, "retryable"),
        )
        # Snap выключен: классификация ниже -- именно детерминированный
        # fallback, а не сетевой вызов decision_model.
        with mock.patch.dict(os.environ, {"HARNESS_SNAP_DECISIONS": "0"}):
            for reason, status, expected in cases:
                with self.subTest(reason=reason):
                    self.assertEqual(
                        mdm.classify_merge_failure(reason, http_status=status), expected
                    )

    def test_status_fallback_without_markers(self) -> None:
        with mock.patch.dict(os.environ, {"HARNESS_SNAP_DECISIONS": "0"}):
            self.assertEqual(
                mdm.classify_merge_failure("boom", http_status=503), "retryable"
            )
            self.assertEqual(
                mdm.classify_merge_failure("boom", http_status=429), "retryable"
            )
            self.assertEqual(mdm.classify_merge_failure("boom", http_status=401), "owner")
            # pause 403 -- infra, не owner: нечитаемая инфраструктурная переменная.
            self.assertEqual(mdm.classify_merge_failure("boom", http_status=403), "infra")

    def test_snap_choice_wins_and_sees_only_masked_state(self) -> None:
        calls: dict = {}

        def decide(state: dict, questions: list[dict]) -> dict:
            calls["state"] = state
            calls["questions"] = questions
            return {"error_class": {"choice": "owner", "confidence": 0.9}}

        error_class = mdm.classify_merge_failure(
            "dispatch не удался (GitHub 500)",
            http_status=500,
            stage="meta_review_dispatch",
            decide_fn=decide,
        )
        self.assertEqual(error_class, "owner")
        self.assertEqual(
            set(calls["state"]), {"reason_masked", "http_status", "stage"}
        )
        self.assertEqual(calls["state"]["stage"], "meta_review_dispatch")
        question = calls["questions"][0]
        self.assertEqual(question["type"], "choice")
        self.assertEqual(question["criteria"], list(mdm.MERGE_FAILURE_CLASSES))

    def test_snap_low_confidence_falls_back(self) -> None:
        decide = lambda state, questions: {  # noqa: E731
            "error_class": {"choice": "owner", "confidence": 0.1}
        }
        self.assertEqual(
            mdm.classify_merge_failure("таймаут ожидания", decide_fn=decide),
            "retryable",
        )

    def test_snap_unknown_choice_falls_back(self) -> None:
        decide = lambda state, questions: {  # noqa: E731
            "error_class": {"choice": "content", "confidence": 0.9}
        }
        self.assertEqual(
            mdm.classify_merge_failure("dispatch не удался", decide_fn=decide),
            "infra",
        )

    def test_snap_error_falls_back(self) -> None:
        def decide(state: dict, questions: list[dict]) -> dict:
            raise RuntimeError("snap down")

        self.assertEqual(
            mdm.classify_merge_failure("dispatch не удался", decide_fn=decide),
            "infra",
        )

    def test_default_decide_used_when_snap_available(self) -> None:
        # Связка с реальным клиентом: без этого теста удаление вызова
        # _default_decide() оставило бы весь Snap-путь мёртвым незамеченным.
        decide = lambda state, questions: {  # noqa: E731
            "error_class": {"choice": "owner", "confidence": 0.9}
        }
        with mock.patch.dict(
            os.environ, {"HARNESS_SNAP_DECISIONS": "1"}
        ), mock.patch.object(mdm, "_default_decide", return_value=decide):
            self.assertEqual(
                mdm.classify_merge_failure("boom", http_status=500), "owner"
            )

    def test_kill_switch_skips_snap(self) -> None:
        calls: list[dict] = []

        def decide(state: dict, questions: list[dict]) -> dict:
            calls.append(state)
            raise AssertionError("Snap must not be called")

        with mock.patch.dict(os.environ, {"HARNESS_SNAP_DECISIONS": "0"}):
            self.assertEqual(
                mdm.classify_merge_failure("таймаут", decide_fn=decide),
                "retryable",
            )
        # Ошибка decide проглочена fallback'ом, поэтому мало проверить класс:
        # kill-switch обязан не дать вызвать Snap вообще.
        self.assertEqual(calls, [])


class SignalTest(unittest.TestCase):
    def test_schema_masked_and_run_context(self) -> None:
        env = {
            "MERGE_SIGNAL_SECRET": SECRET,
            "GITHUB_RUN_ID": "555",
            "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_REPOSITORY": "free-autonomy-harness/fah-manage-settings",
            # Snap в этом тесте не нужен и не должен ходить в сеть.
            "HARNESS_SNAP_DECISIONS": "0",
        }
        result = {
            "reason": f"таймаут ожидания fresh meta-review: {SECRET}",
            "repo": POLICY.repository,
            "pr": POLICY.pr,
            "head_sha": HEAD_SHA,
            "policy_ref": "main",
            "pause_source": "manage-repo='false'",
            "files": ["src/main.py"],
            "native_checks": {"unit": {"id": 10}},
            "meta_review_dispatched": True,
            "review": "timeout",
        }
        with mock.patch.dict(os.environ, env):
            signal = mdm.build_merge_failure_signal(
                mdm.ManualDevMergeError(result["reason"]),
                result,
                secrets=mdm._secret_values(None),
            )
        assert signal is not None
        self.assertEqual(set(signal), SIGNAL_KEYS)
        self.assertEqual(signal["kind"], "merge-failure-signal")
        self.assertEqual(signal["version"], 1)
        self.assertEqual(signal["repo"], POLICY.repository)
        self.assertEqual(signal["pr"], POLICY.pr)
        self.assertEqual(signal["head_sha"], HEAD_SHA)
        self.assertEqual(signal["run_id"], 555)
        self.assertEqual(
            signal["details_url"],
            "https://github.com/free-autonomy-harness/fah-manage-settings/actions/runs/555",
        )
        self.assertEqual(signal["error_class"], "retryable")
        self.assertEqual(
            signal["checked"],
            [
                "policy_ref",
                "channel",
                "head_sha",
                "pause",
                "files",
                "native_checks",
                "meta_review_dispatch",
                "meta_review",
            ],
        )
        blob = json.dumps(signal, ensure_ascii=False)
        self.assertNotIn(SECRET, blob)
        self.assertIn("***", signal["reason_masked"])

    def test_unknown_context_is_empty_not_crash(self) -> None:
        # Пустой run-контекст: в CI GITHUB_RUN_ID задан, поэтому поля явно
        # обнуляются -- тест не зависит от окружения runner'а.
        with mock.patch.dict(
            os.environ,
            {
                "GITHUB_RUN_ID": "",
                "GITHUB_SERVER_URL": "",
                "GITHUB_REPOSITORY": "",
                "HARNESS_SNAP_DECISIONS": "0",
            },
        ):
            signal = mdm.build_merge_failure_signal(
                mdm.ManualDevMergeError("boom"), {}
            )
        assert signal is not None
        self.assertEqual(signal["repo"], "")
        self.assertEqual(signal["pr"], 0)
        self.assertEqual(signal["head_sha"], "")
        self.assertEqual(signal["run_id"], 0)
        self.assertEqual(signal["details_url"], "")
        self.assertEqual(signal["checked"], [])
        self.assertEqual(signal["error_class"], "infra")

    def test_pre_pr_failure_coords_from_workflow_context(self) -> None:
        # Сбой ДО резолва PR (policy_ref divergence): repo/pr/head ещё не в
        # result, но lane/channel_id/expected_head_sha -- достоверный контекст
        # merger'а, поэтому сигнал получает валидные координаты и уходит.
        result = {
            "reason": "policy_ref 'feat/policy-wave' расходится с main",
            "policy_ref": "feat/policy-wave",
            "channel_id": "fah-shell-7",
            "lane": POLICY.repository,
            "expected_head_sha": HEAD_SHA,
        }
        with mock.patch.dict(
            os.environ, {"GITHUB_RUN_ID": "", "HARNESS_SNAP_DECISIONS": "0"}
        ):
            signal = mdm.attach_merge_failure_signal(
                result, mdm.ManualDevMergeError(result["reason"])
            )
        assert signal is not None
        self.assertEqual(signal["repo"], POLICY.repository)
        self.assertEqual(signal["pr"], 7)
        self.assertEqual(signal["head_sha"], HEAD_SHA)
        self.assertTrue(mdm._merge_failure_coords_valid(signal))

        gh = FakeGH()
        self.assertEqual(mdm.forward_failure_events(gh, result), ["merge-failure"])
        path, payload = gh.posts[0]
        self.assertEqual(path, f"/repos/{mdm.CORE_REPO}/dispatches")
        self.assertEqual(payload["event_type"], "merge-failure")
        self.assertEqual(payload["client_payload"]["repo"], POLICY.repository)
        self.assertEqual(payload["client_payload"]["pr"], 7)

    def test_ambiguous_channel_id_keeps_coords_empty(self) -> None:
        # "core-docs-277": граница slug/pr неоднозначна -- номер PR не
        # угадывается, и сигнал без координат по-прежнему не отправляется.
        result = {
            "reason": "boom",
            "channel_id": "core-docs-277",
            "lane": "free-autonomy-harness/fah-core",
            "expected_head_sha": HEAD_SHA,
        }
        with mock.patch.dict(os.environ, {"HARNESS_SNAP_DECISIONS": "0"}):
            signal = mdm.build_merge_failure_signal(
                mdm.ManualDevMergeError("boom"), result
            )
        assert signal is not None
        self.assertEqual(signal["repo"], "free-autonomy-harness/fah-core")
        self.assertEqual(signal["pr"], 0)
        self.assertEqual(signal["head_sha"], HEAD_SHA)
        self.assertFalse(mdm._merge_failure_coords_valid(signal))
        gh = FakeGH()
        result["merge_failure_signal"] = signal
        self.assertEqual(mdm.forward_failure_events(gh, result), [])
        self.assertEqual(gh.posts, [])

    def test_content_reject_has_no_signal(self) -> None:
        content = mdm.ManualDevMergeError("meta-review reject")
        content.content_reject = True
        self.assertIsNone(mdm.build_merge_failure_signal(content, {}))

        with_spec = mdm.ManualDevMergeError("reject; review-fix spec")
        with_spec.review_fix_spec = {"emitted": True, "head_sha": HEAD_SHA}
        self.assertIsNone(mdm.build_merge_failure_signal(with_spec, {}))

        capped = mdm.ManualDevMergeError("reject; review-fix cap")
        self.assertIsNone(
            mdm.build_merge_failure_signal(
                capped, {"review_fix_spec": {"emitted": False, "capped": True}}
            )
        )

    def test_reason_is_truncated(self) -> None:
        result = {"reason": "x" * (mdm.MERGE_FAILURE_REASON_LIMIT + 500)}
        with mock.patch.dict(os.environ, {"HARNESS_SNAP_DECISIONS": "0"}):
            signal = mdm.build_merge_failure_signal(
                mdm.ManualDevMergeError("long"), result
            )
        assert signal is not None
        self.assertLessEqual(len(signal["reason_masked"]), mdm.MERGE_FAILURE_REASON_LIMIT)


class MainArtifactTest(unittest.TestCase):
    """End-to-end через main(): сигнал попадает в artifact, issues не трогаются."""

    def run_main(
        self,
        gh: FakeGH,
        *,
        pause_value: str = "false",
        review_wait_seconds: str = "0",
        env: dict[str, str] | None = None,
    ) -> tuple[int, dict, str, str]:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "manual-dev-merge-result.json"
            stdout, stderr = io.StringIO(), io.StringIO()
            environ = {
                "GH_TOKEN": "ghs_" + "test_token_123456",
                # Детерминизм: без живого Snap-ключа в тестах.
                "HARNESS_SNAP_DECISIONS": "0",
            }
            environ.update(env or {})
            with mock.patch.dict(os.environ, environ), mock.patch.object(
                mdm, "GitHub", return_value=gh
            ), mock.patch.object(
                mdm, "load_policy", return_value={POLICY.channel_id: POLICY}
            ), mock.patch.object(
                mdm, "resolve_channel_policy", return_value=(POLICY, None)
            ), redirect_stdout(stdout), redirect_stderr(stderr):
                code = mdm.main(
                    [
                        "--channel-id",
                        POLICY.channel_id,
                        "--expected-head-sha",
                        HEAD_SHA,
                        "--manifest",
                        "ignored.yml",
                        "--lane",
                        POLICY.repository,
                        "--reviewer-app-id",
                        str(REVIEWER_APP_ID),
                        "--manage-app-id",
                        str(MANAGE_APP_ID),
                        "--pause-value",
                        pause_value,
                        "--review-wait-seconds",
                        review_wait_seconds,
                        "--poll-interval",
                        "0.01",
                        "--out",
                        str(out),
                    ]
                )
            payload = json.loads(out.read_text(encoding="utf-8"))
        return code, payload, stdout.getvalue(), stderr.getvalue()

    def test_pause_403_emits_infra_signal(self) -> None:
        gh = FakeGH(pause_error=GitHubError(403, "Resource not accessible"))
        code, payload, _, _ = self.run_main(gh)

        self.assertEqual(code, 1)
        signal = payload["merge_failure_signal"]
        self.assertEqual(set(signal), SIGNAL_KEYS)
        self.assertEqual(signal["kind"], "merge-failure-signal")
        self.assertEqual(signal["version"], 1)
        self.assertEqual(signal["repo"], POLICY.repository)
        self.assertEqual(signal["pr"], POLICY.pr)
        self.assertEqual(signal["head_sha"], HEAD_SHA)
        self.assertEqual(signal["error_class"], "infra")
        self.assertIn("403", signal["reason_masked"])
        # pause не был успешно прочитан -- этап не отмечен как пройденный.
        self.assertEqual(signal["checked"], ["policy_ref", "channel", "head_sha"])
        assert_no_issue_mutation(self, gh)

    def test_dispatch_error_emits_retryable_signal(self) -> None:
        gh = FakeGH(dispatch_error=GitHubError(503, "Server Error"))
        code, payload, _, _ = self.run_main(gh)

        self.assertEqual(code, 1)
        signal = payload["merge_failure_signal"]
        self.assertEqual(signal["error_class"], "retryable")
        self.assertIn("dispatch", signal["reason_masked"])
        self.assertIn("native_checks", signal["checked"])
        self.assertNotIn("meta_review_dispatch", signal["checked"])
        # Dispatch был, но исключительно в fah-verify -- не в issues.
        self.assertTrue(gh.posts)
        assert_no_issue_mutation(self, gh)

    def test_timeout_without_verdict_is_retryable(self) -> None:
        gh = FakeGH()
        code, payload, _, _ = self.run_main(gh)

        self.assertEqual(code, 1)
        signal = payload["merge_failure_signal"]
        self.assertEqual(signal["error_class"], "retryable")
        self.assertIn("таймаут", signal["reason_masked"])
        self.assertIn("meta_review", signal["checked"])
        assert_no_issue_mutation(self, gh)

    def test_workflow_error_is_infra(self) -> None:
        gh = FakeGH(
            review_runs_after_dispatch=[
                review_run(conclusion="cancelled", output={})
            ]
        )
        code, payload, _, _ = self.run_main(gh)

        self.assertEqual(code, 1)
        signal = payload["merge_failure_signal"]
        self.assertEqual(signal["error_class"], "infra")
        self.assertIn("cancelled", signal["reason_masked"])
        assert_no_issue_mutation(self, gh)

    def test_failure_with_empty_output_is_infra_signal(self) -> None:
        # Completed failure без output -- сбой workflow, а НЕ замечание к
        # содержанию: review-fix spec не строится, merge-failure signal -- да.
        gh = FakeGH(
            review_runs_after_dispatch=[
                review_run(conclusion="failure", output={})
            ]
        )
        code, payload, _, _ = self.run_main(gh)

        self.assertEqual(code, 1)
        self.assertNotIn("review_fix_spec", payload)
        signal = payload["merge_failure_signal"]
        self.assertEqual(signal["error_class"], "infra")
        self.assertIn("meta_review", signal["checked"])
        assert_no_issue_mutation(self, gh)

    def test_pause_enabled_is_owner_class(self) -> None:
        gh = FakeGH(pause="true")
        code, payload, _, _ = self.run_main(gh, pause_value="true")

        self.assertEqual(code, 1)
        signal = payload["merge_failure_signal"]
        self.assertEqual(signal["error_class"], "owner")
        self.assertIn("pause", signal["reason_masked"])
        self.assertIn("pause", signal["checked"])
        assert_no_issue_mutation(self, gh)

    def test_content_reject_emits_no_signal(self) -> None:
        gh = FakeGH(review_runs=[review_run()])
        code, payload, _, _ = self.run_main(gh)

        self.assertEqual(code, 1)
        self.assertNotIn("merge_failure_signal", payload)
        self.assertTrue(payload["review_fix_spec"]["emitted"])
        self.assertEqual(payload["review_fix_spec"]["head_sha"], HEAD_SHA)
        assert_no_issue_mutation(self, gh)

    def test_no_secret_leak_in_signal_artifact(self) -> None:
        # Секрет в тексте сбоя, который доходит до reason результата.
        gh = FakeGH(pause_error=RuntimeError(f"network down for {SECRET}"))
        env = {"MERGE_SIGNAL_SECRET": SECRET}
        _, payload, _, _ = self.run_main(gh, env=env)

        signal_blob = json.dumps(payload["merge_failure_signal"], ensure_ascii=False)
        self.assertNotIn(SECRET, signal_blob)
        self.assertIn("***", payload["merge_failure_signal"]["reason_masked"])


if __name__ == "__main__":
    unittest.main()
