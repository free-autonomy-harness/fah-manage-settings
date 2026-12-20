"""Тесты review-fix сигнала: meta-review reject -> masked task-спекa.

Контракт владельца (2026-12-20, уточнённая модель): PR не связан с issue и
issue не создаётся.  На reject merger формирует спеку для следующего прогона
на ветке PR: masked, exact head, запрет повторять тот же SHA, cap два сигнала
на PR.  Прямой issue-less запуск агента пока не поддерживается (fah-work
agent.yml требует issue), поэтому merger только сохраняет спеку в результате
прогона и ничего не мутирует: ни issue-комментариев, ни лейблов, ни dispatch.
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

HEAD_SHA = "a" * 40
OTHER_SHA = "b" * 40
THIRD_SHA = "d" * 40
REVIEWER_APP_ID = 424242
MANAGE_APP_ID = 130773
NATIVE_APP_ID = 15368
VERIFY_DETAILS = "https://github.com/free-autonomy-harness/fah-verify/actions/runs/777"
SECRET = "super-secret-value-123456"

POLICY = mdm.ChannelPolicy(
    channel_id="test-channel",
    enabled=True,
    repository="free-autonomy-harness/fah-shell",
    base_ref="main",
    head_ref="feature/no-issue",
    pr=7,
    native_checks=("unit",),
    issue=None,
    issue_repo=None,
    allowed_paths=None,
)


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
            "summary": (
                "Verdict: `reject`\n\n"
                "- fix the unsafe path check\n"
                "- add regression test"
            ),
        },
    }
    base.update(overrides)
    return base


def pr_payload(
    *,
    body: str = "Manual development change.",
    head_ref: str | None = None,
    number: int = POLICY.pr,
    state: str = "open",
    mergeable_state: str = "blocked",
) -> dict:
    return {
        "number": number,
        "state": state,
        "merged": False,
        "merged_at": None,
        "draft": False,
        "title": "manual channel PR",
        "body": body,
        "head": {
            "sha": HEAD_SHA,
            "ref": head_ref if head_ref is not None else POLICY.head_ref,
            "repo": {"full_name": POLICY.repository},
        },
        "base": {
            "sha": "c" * 40,
            "ref": "main",
            "repo": {"full_name": POLICY.repository},
        },
        "mergeable": True,
        "mergeable_state": mergeable_state,
        "changed_files": 1,
    }


class FakeGH:
    """Read-only API double: pulls/commits/check-runs/variables + запись мутаций."""

    def __init__(
        self,
        *,
        token: str = "ghs_fake_token_1234567890",
        pr: dict | None = None,
        commit_shas: list[str] | None = None,
        check_runs: dict[str, list[dict]] | None = None,
        files: list[dict] | None = None,
        pause: str = "false",
    ) -> None:
        self.token = token
        self.pr = dict(pr) if pr is not None else pr_payload()
        self.commit_shas = list(
            commit_shas if commit_shas is not None else [HEAD_SHA]
        )
        self.check_runs = {
            sha: [dict(run) for run in runs]
            for sha, runs in (check_runs or {}).items()
        }
        self.files = files or [
            {
                "filename": "src/main.py",
                "status": "modified",
                "patch": "@@\n+changed\n",
            }
        ]
        self.pause = pause
        self.get_paths: list[str] = []
        self.posts: list[tuple[str, dict]] = []

    def get(self, path: str) -> object:
        self.get_paths.append(path)
        parsed = urlparse(path)
        match = re.search(r"/commits/([0-9a-f]{40})/check-runs", parsed.path)
        if match:
            sha = match.group(1)
            name = (parse_qs(parsed.query).get("check_name") or [""])[0]
            return {
                "check_runs": [
                    dict(run)
                    for run in self.check_runs.get(sha, [])
                    if str(run.get("name") or "") == name
                ]
            }
        if re.search(r"/pulls/\d+/commits$", parsed.path):
            return [{"sha": sha} for sha in self.commit_shas]
        if re.search(r"/pulls/\d+/files$", parsed.path):
            return [dict(item) for item in self.files]
        if re.search(r"/pulls/\d+$", parsed.path):
            return dict(self.pr)
        if "/actions/variables/" in parsed.path:
            return {"name": "HARNESS_PAUSED", "value": self.pause}
        raise AssertionError(f"unexpected GET {path}")

    def post(self, path: str, data: dict | None = None) -> object:
        self.posts.append((path, dict(data or {})))
        return {}


class ReviewFixSpecTest(unittest.TestCase):
    def emit(
        self, gh: FakeGH, run: dict, result: dict | None = None
    ) -> tuple[dict | None, dict]:
        result = {} if result is None else result
        spec = mdm.maybe_emit_review_fix_spec(
            gh,
            POLICY,
            HEAD_SHA,
            run,
            result,
            reviewer_app_id=REVIEWER_APP_ID,
        )
        return spec, result

    def test_reject_builds_masked_bounded_spec(self) -> None:
        with mock.patch.dict(
            os.environ, {"REVIEW_FIX_TEST_SECRET": SECRET}
        ):
            gh = FakeGH(token="ghs_another_token_value_123456")
            run = review_run(
                output={
                    "title": "meta-review: reject",
                    "summary": (
                        "Verdict: `reject`\n\n"
                        f"- leak {SECRET}\n"
                        "- leak ghs_another_token_value_123456\n"
                        + "\n".join(f"- long point {i} " + "x" * 100 for i in range(50))
                    ),
                }
            )
            spec, result = self.emit(gh, run)

        self.assertIsNotNone(spec)
        assert spec is not None
        self.assertTrue(spec["emitted"])
        self.assertEqual(spec["head_sha"], HEAD_SHA)
        self.assertEqual(spec["repo"], POLICY.repository)
        self.assertEqual(spec["pr"], POLICY.pr)
        self.assertIn("Тот же SHA не повторять", spec["instruction"])
        self.assertEqual(spec["signal_ordinal"], 1)
        self.assertFalse(spec["capped"])
        self.assertEqual(spec["action"], "spec-only")
        # Канон task-spec: downstream ждёт details_url, а не review_details_url.
        self.assertEqual(spec["details_url"], VERIFY_DETAILS)
        self.assertNotIn("review_details_url", spec)

        blob = json.dumps(spec, ensure_ascii=False)
        self.assertNotIn(SECRET, blob)
        self.assertNotIn("ghs_another_token_value_123456", blob)
        self.assertIn("***", blob)
        self.assertLessEqual(len(spec["summary"]), mdm.REVIEW_FIX_SUMMARY_LIMIT)
        self.assertLessEqual(len(spec["points"]), mdm.REVIEW_FIX_MAX_POINTS)
        self.assertEqual(result["review_fix_spec"], spec)

    def test_cap_two_signals_per_pr(self) -> None:
        prior = [
            review_run(id=101, head_sha=OTHER_SHA),
            review_run(id=102, head_sha=THIRD_SHA),
        ]
        gh = FakeGH(
            commit_shas=[OTHER_SHA, THIRD_SHA],
            check_runs={OTHER_SHA: [prior[0]], THIRD_SHA: [prior[1]]},
        )
        result: dict = {}
        spec, _ = self.emit(gh, review_run(id=300), result)

        # Третий reject: сигнал НЕ формируется.  В результате только
        # отметка cap, без summary/points/details.
        self.assertIsNone(spec)
        record = result["review_fix_spec"]
        self.assertFalse(record["emitted"])
        self.assertTrue(record["capped"])
        self.assertEqual(record["signal_ordinal"], mdm.REVIEW_FIX_MAX_SIGNALS + 1)
        for key in ("summary", "points", "details_url", "title"):
            self.assertNotIn(key, record)

        # И к ошибке спека не прикладывается.
        error = mdm._reject_error("reject", record)
        self.assertIsNone(error.review_fix_spec)
        self.assertIn("review-fix cap", str(error))
        self.assertNotIn("review-fix spec сохранена", str(error))

        # Чужой App и unavailable не считаются сигналами.
        gh2 = FakeGH(
            commit_shas=[OTHER_SHA, THIRD_SHA],
            check_runs={
                OTHER_SHA: [
                    review_run(id=201, head_sha=OTHER_SHA, app={"id": 999}),
                    review_run(
                        id=202,
                        head_sha=OTHER_SHA,
                        output={
                            "title": "meta-review: reviewer unavailable",
                            "summary": "Verdict: `unavailable`",
                        },
                    ),
                ],
                THIRD_SHA: [],
            },
        )
        spec2, _ = self.emit(gh2, review_run(id=301))
        assert spec2 is not None
        self.assertFalse(spec2["capped"])
        self.assertEqual(spec2["signal_ordinal"], 1)

    def test_no_issue_is_needed_or_touched(self) -> None:
        gh = FakeGH()
        spec, _ = self.emit(gh, review_run())

        self.assertIsNotNone(spec)
        assert spec is not None
        # Issue не резолвится и не мутируется: ни одного /issues запроса,
        # ни комментария, ни лейбла, ни другого POST.
        self.assertFalse(any("/issues" in path for path in gh.get_paths))
        self.assertEqual(gh.posts, [])
        self.assertNotIn("issue", spec)
        # Читаются только PR-коммиты и check runs.
        self.assertTrue(all("/pulls/" in p or "/check-runs" in p for p in gh.get_paths))

    def test_approve_is_noop(self) -> None:
        gh = FakeGH()
        spec, result = self.emit(
            gh,
            review_run(
                conclusion="success",
                output={"title": "meta-review: approve", "summary": "Verdict: `approve`"},
            ),
        )
        self.assertIsNone(spec)
        self.assertNotIn("review_fix_spec", result)
        self.assertEqual(gh.get_paths, [])

    def test_failure_without_remarks_is_noop(self) -> None:
        gh = FakeGH()
        spec, result = self.emit(gh, review_run(output={"title": "", "summary": ""}))
        self.assertIsNone(spec)
        self.assertNotIn("review_fix_spec", result)
        self.assertEqual(gh.get_paths, [])

    def test_unavailable_is_noop(self) -> None:
        gh = FakeGH()
        spec, result = self.emit(
            gh,
            review_run(
                output={
                    "title": "meta-review: reviewer unavailable",
                    "summary": "Verdict: `unavailable`",
                }
            ),
        )
        self.assertIsNone(spec)
        self.assertNotIn("review_fix_spec", result)
        self.assertEqual(gh.get_paths, [])

    def test_signal_errors_do_not_mask_reject(self) -> None:
        class BrokenGH(FakeGH):
            def get(self, path: str) -> object:
                raise RuntimeError("network down")

        result: dict = {}
        spec, _ = self.emit(BrokenGH(), review_run(), result)
        self.assertIsNone(spec)
        self.assertFalse(result["review_fix_spec"]["emitted"])
        self.assertIn("network down", result["review_fix_spec"]["error"])


class MergePathTest(unittest.TestCase):
    def test_cached_reject_attaches_spec_and_mutates_nothing(self) -> None:
        gh = FakeGH(
            check_runs={HEAD_SHA: [native_run(), review_run()]},
        )
        with self.assertRaises(mdm.ManualDevMergeError) as ctx:
            mdm.merge_manual_dev_pr(
                gh,
                POLICY,
                HEAD_SHA,
                reviewer_app_id=REVIEWER_APP_ID,
                manage_app_id=MANAGE_APP_ID,
                pause_value="false",
                lane=POLICY.repository,
            )
        error = ctx.exception
        self.assertIn("cached meta-review reject", str(error))
        self.assertIn("review-fix spec", str(error))
        self.assertIn("Тот же SHA не повторять", str(error))
        self.assertIsNotNone(error.review_fix_spec)
        assert error.review_fix_spec is not None
        self.assertEqual(error.review_fix_spec["head_sha"], HEAD_SHA)
        self.assertEqual(gh.posts, [])
        self.assertFalse(any("/issues" in path for path in gh.get_paths))

    def test_cached_reject_at_cap_attaches_nothing(self) -> None:
        prior = [
            review_run(id=101, head_sha=OTHER_SHA),
            review_run(id=102, head_sha=THIRD_SHA),
        ]
        gh = FakeGH(
            commit_shas=[OTHER_SHA, THIRD_SHA, HEAD_SHA],
            check_runs={
                HEAD_SHA: [native_run(), review_run()],
                OTHER_SHA: [prior[0]],
                THIRD_SHA: [prior[1]],
            },
        )
        with self.assertRaises(mdm.ManualDevMergeError) as ctx:
            mdm.merge_manual_dev_pr(
                gh,
                POLICY,
                HEAD_SHA,
                reviewer_app_id=REVIEWER_APP_ID,
                manage_app_id=MANAGE_APP_ID,
                pause_value="false",
                lane=POLICY.repository,
            )
        error = ctx.exception
        # Cap исчерпан: спека не переносится ни в ошибку, ни дальше в artifact.
        self.assertIsNone(error.review_fix_spec)
        self.assertIn("review-fix cap", str(error))
        self.assertNotIn("review-fix spec сохранена", str(error))
        self.assertEqual(gh.posts, [])

    def test_main_keeps_spec_in_result_artifact(self) -> None:
        error = mdm.ManualDevMergeError("reject; review-fix spec")
        error.review_fix_spec = {"emitted": True, "head_sha": HEAD_SHA}
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "manual-dev-merge-result.json"
            stdout, stderr = io.StringIO(), io.StringIO()
            with mock.patch.dict(
                os.environ, {"GH_TOKEN": "ghs_test_token_123456"}
            ), mock.patch.object(
                mdm, "GitHub", return_value=FakeGH()
            ), mock.patch.object(
                mdm, "load_policy", return_value={POLICY.channel_id: POLICY}
            ), mock.patch.object(
                mdm, "resolve_channel_policy", return_value=(POLICY, None)
            ), mock.patch.object(
                mdm, "merge_manual_dev_pr", side_effect=error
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
                        "false",
                        "--out",
                        str(out),
                    ]
                )
            self.assertEqual(code, 1)
            payload = json.loads(out.read_text(encoding="utf-8"))
            self.assertFalse(payload["merged"])
            self.assertEqual(payload["review_fix_spec"], error.review_fix_spec)


if __name__ == "__main__":
    unittest.main()
