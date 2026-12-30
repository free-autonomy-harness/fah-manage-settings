"""Тесты immune decision panel в доверенном merger'е (check_path_policy).

Покрываются:
- immune_review.enabled=true (default): hard reject по immune-пути снят;
  immune-touching PR требует approve Harness²-панели на exact head;
- approve-привязка: check run ``meta-review`` reviewer App, exact head SHA,
  completed success, fah-verify details_url + одна metadata-строка
  ``Immune verdict: approve`` ДО ``diff_truncated:``;
- отсутствие/недоступность/чужой SHA/несколько строк/changed head -> deferral
  (retryable-ошибка, не terminal reject и не silent pass), merge не зовётся;
- immune_verdict=reject в summary -> deferral (retryable), не merge;
- immune_review.enabled=false -> прежний hard ban (merge не зовётся,
  dispatch не отправляется);
- non-immune PR не затронут (строка Immune verdict игнорируется/не требуется).
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

import manual_dev_merge as mdm  # noqa: E402

HEAD_SHA = "a" * 40
OTHER_SHA = "b" * 40
REVIEWER_APP_ID = 424242
MANAGE_APP_ID = 130773
VERIFY_DETAILS = "https://github.com/free-autonomy-harness/fah-verify/actions/runs/777"

POLICY = mdm.ChannelPolicy(
    channel_id="test-immune-channel",
    enabled=True,
    repository="free-autonomy-harness/fah-verify",
    base_ref="main",
    head_ref="harness/immune-test",
    pr=77,
    native_checks=("unit",),
    issue=None,
    issue_repo=None,
    allowed_paths=None,
)


def native_run(name: str = "unit", **overrides: object) -> dict:
    base = {
        "id": 10,
        "name": name,
        "head_sha": HEAD_SHA,
        "status": "completed",
        "conclusion": "success",
        "app": {"id": 15368},
        "details_url": "https://github.com/free-autonomy-harness/fah-verify/actions/runs/10",
    }
    base.update(overrides)
    return base


def review_run(
    *,
    immune: str | None = "approve",
    head_sha: str = HEAD_SHA,
    conclusion: str = "success",
    run_id: int = 100,
    **overrides: object,
) -> dict:
    summary = "Verdict: `approve`\n\n"
    if immune is not None:
        summary += f"Immune verdict: {immune}\n\n"
    summary += "diff_truncated: false\n\nmodel_attempts:\n- (none)\n\n- ок"
    base = {
        "id": run_id,
        "name": "meta-review",
        "head_sha": head_sha,
        "status": "completed",
        "conclusion": conclusion,
        "app": {"id": REVIEWER_APP_ID},
        "details_url": VERIFY_DETAILS,
        "output": {"title": "meta-review: approve", "summary": summary},
    }
    base.update(overrides)
    return base


class FakeGH:
    def __init__(
        self,
        *,
        files: list[str],
        review_runs: list[dict] | None = None,
        dispatched_review: dict | None = None,
        head_sha: str = HEAD_SHA,
    ) -> None:
        self.policy = POLICY
        self.files = files
        self.head_sha = head_sha
        self.review_runs = list(review_runs or [])
        self.dispatched_review = dispatched_review
        self._next_id = 100 + len(self.review_runs)
        self.dispatches: list[tuple[str, dict]] = []
        self.merge_calls: list[tuple[str, dict]] = []
        self.pause_value = "false"
        self.base_sha = "c" * 40

    def _pr(self) -> dict:
        return {
            "state": "open",
            "merged": False,
            "draft": False,
            "title": "immune panel PR",
            "body": "Explicit immune change.",
            "number": self.policy.pr,
            "changed_files": len(self.files),
            "head": {
                "sha": self.head_sha,
                "ref": self.policy.head_ref,
                "repo": {"full_name": self.policy.repository},
            },
            "base": {
                "sha": self.base_sha,
                "ref": self.policy.base_ref,
                "repo": {"full_name": self.policy.repository},
            },
            "mergeable": True,
            "mergeable_state": "clean",
        }

    def get(self, path: str) -> object:
        if "check-runs" in path:
            from urllib.parse import parse_qs, urlparse

            query = parse_qs(urlparse(path).query)
            name = (query.get("check_name") or [""])[0]
            page = int((query.get("page") or ["1"])[0])
            if page != 1:
                return {"check_runs": []}
            if name == "meta-review":
                return {"check_runs": [dict(run) for run in self.review_runs]}
            return {"check_runs": [native_run("unit")]}
        if "/actions/variables/" in path:
            return {"name": "HARNESS_PAUSED", "value": self.pause_value}
        if path.split("?", 1)[0].endswith("/files"):
            from urllib.parse import parse_qs, urlparse

            page = int((parse_qs(urlparse(path).query).get("page") or ["1"])[0])
            if page != 1:
                return []
            return [
                {"filename": name, "status": "modified", "patch": "@@\n+x\n"}
                for name in self.files
            ]
        if path.split("?", 1)[0].endswith("/commits"):
            return [{"sha": self.head_sha}]
        if "/issues/" in path and path.endswith("/comments"):
            return []
        if "/pulls/" in path:
            return self._pr()
        raise AssertionError(f"unexpected GET {path}")

    def post(self, path: str, data: dict | None = None) -> object:
        payload = data or {}
        if path.endswith("/dispatches"):
            self.dispatches.append((path, payload))
            if self.dispatched_review is not None:
                self.review_runs.append(dict(self.dispatched_review))
            return None
        raise AssertionError(f"unexpected POST {path}")

    def put(self, path: str, data: dict | None = None) -> object:
        if path.endswith("/merge"):
            self.merge_calls.append((path, dict(data or {})))
            return {"merged": True, "sha": "d" * 40}
        raise AssertionError(f"unexpected PUT {path}")

    def patch(self, path: str, data: dict | None = None) -> object:
        return {}

    def delete(self, path: str) -> object:
        return {}


def merge(gh: FakeGH) -> dict:
    return mdm.merge_manual_dev_pr(
        gh,
        POLICY,
        HEAD_SHA,
        reviewer_app_id=REVIEWER_APP_ID,
        manage_app_id=MANAGE_APP_ID,
        pause_value="false",
        review_wait_seconds=0.0,
        poll_interval=0.001,
        lane=POLICY.repository,
    )


class ImmuneConfigMirrorTest(unittest.TestCase):
    def test_real_config_has_immune_review_enabled(self) -> None:
        doc = yaml.safe_load((ROOT / "fah.config.yml").read_text(encoding="utf-8"))
        self.assertEqual(doc["immune_review"], {"enabled": True})
        self.assertTrue(mdm._immune_review_enabled())

    def test_enabled_false_and_garbage(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fah.config.yml"
            path.write_text("immune_review:\n  enabled: false\n", encoding="utf-8")
            with mock.patch.object(mdm, "IMMUNE_REVIEW_CONFIG_FILE", path):
                self.assertFalse(mdm._immune_review_enabled())
            path.write_text("immune_review:\n  enabled: 'yes'\n", encoding="utf-8")
            with mock.patch.object(mdm, "IMMUNE_REVIEW_CONFIG_FILE", path):
                with self.assertRaises(mdm.ManualDevMergeError):
                    mdm._immune_review_enabled()
            path.write_text("immune_review:\n  enabled: true\n  extra: 1\n", encoding="utf-8")
            with mock.patch.object(mdm, "IMMUNE_REVIEW_CONFIG_FILE", path):
                with self.assertRaises(mdm.ManualDevMergeError):
                    mdm._immune_review_enabled()
            path.write_text("{}\n", encoding="utf-8")
            with mock.patch.object(mdm, "IMMUNE_REVIEW_CONFIG_FILE", path):
                self.assertTrue(mdm._immune_review_enabled())


class ImmunePanelMergerTest(unittest.TestCase):
    IMMUNE_FILES = [
        "verify/scripts/meta_review.py",
        "manage-settings/scripts/manual_dev_merge.py",
    ]

    def test_panel_approve_on_exact_head_merges(self) -> None:
        gh = FakeGH(
            files=self.IMMUNE_FILES,
            dispatched_review=review_run(immune="approve"),
        )
        result = merge(gh)
        self.assertTrue(result["merged"])
        self.assertTrue(result["immune_touch"])
        self.assertEqual(result["immune_verdict"], "approve")
        self.assertEqual(len(gh.merge_calls), 1)

    def test_missing_verdict_defers_retryable(self) -> None:
        # meta-review success без строки Immune verdict: панель не подтвердила
        # approve -> deferral (retryable), не terminal reject, не merge.
        gh = FakeGH(
            files=self.IMMUNE_FILES,
            dispatched_review=review_run(immune=None),
        )
        with self.assertRaises(mdm.ManualDevMergeError) as ctx:
            merge(gh)
        self.assertEqual(gh.merge_calls, [])
        self.assertIn("merge отложен (retryable)", str(ctx.exception))
        self.assertIn("immune_verdict=unavailable", str(ctx.exception))

    def test_immune_reject_verdict_defers_retryable(self) -> None:
        gh = FakeGH(
            files=self.IMMUNE_FILES,
            dispatched_review=review_run(immune="reject"),
        )
        with self.assertRaises(mdm.ManualDevMergeError) as ctx:
            merge(gh)
        self.assertEqual(gh.merge_calls, [])
        self.assertIn("merge отложен (retryable)", str(ctx.exception))
        self.assertIn("immune_verdict=reject", str(ctx.exception))
        # Не content_reject: review-fix spec не эмитится, это deferral.
        self.assertFalse(getattr(ctx.exception, "content_reject", False))

    def test_verdict_on_other_sha_is_not_evidence(self) -> None:
        gh = FakeGH(
            files=self.IMMUNE_FILES,
            dispatched_review=review_run(immune="approve", head_sha=OTHER_SHA),
        )
        with self.assertRaises(mdm.ManualDevMergeError):
            merge(gh)
        self.assertEqual(gh.merge_calls, [])

    def test_immune_verdict_after_marker_is_untrusted(self) -> None:
        run = review_run(immune=None)
        run["output"]["summary"] = (
            "Verdict: `approve`\n\ndiff_truncated: false\n\n"
            "Immune verdict: approve\n"
        )
        gh = FakeGH(files=self.IMMUNE_FILES, dispatched_review=run)
        with self.assertRaises(mdm.ManualDevMergeError) as ctx:
            merge(gh)
        self.assertIn("merge отложен (retryable)", str(ctx.exception))
        self.assertEqual(gh.merge_calls, [])

    def test_multiple_immune_verdict_lines_are_rejected(self) -> None:
        run = review_run(immune="approve")
        run["output"]["summary"] = (
            "Verdict: `approve`\n\nImmune verdict: approve\n\n"
            "Immune verdict: reject\n\ndiff_truncated: false\n"
        )
        gh = FakeGH(files=self.IMMUNE_FILES, dispatched_review=run)
        with self.assertRaises(mdm.ManualDevMergeError):
            merge(gh)
        self.assertEqual(gh.merge_calls, [])

    def test_enabled_false_restores_hard_ban_before_dispatch(self) -> None:
        gh = FakeGH(
            files=self.IMMUNE_FILES,
            dispatched_review=review_run(),
        )
        with mock.patch.object(mdm, "_immune_review_enabled", return_value=False):
            with self.assertRaises(mdm.ManualDevMergeError) as ctx:
                merge(gh)
        self.assertIn("immune-пути", str(ctx.exception))
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.merge_calls, [])

    def test_non_immune_pr_unchanged_without_immune_line(self) -> None:
        # Non-immune PR: строка Immune verdict не требуется, поведение прежнее.
        gh = FakeGH(
            files=["src/main.py"],
            dispatched_review=review_run(immune=None),
        )
        result = merge(gh)
        self.assertTrue(result["merged"])
        self.assertNotIn("immune_touch", result)

    def test_immune_paths_returns_list_from_check_path_policy(self) -> None:
        self.assertEqual(
            mdm.check_path_policy(self.IMMUNE_FILES, POLICY),
            [
                "manage-settings/scripts/manual_dev_merge.py",
                "verify/scripts/meta_review.py",
            ],
        )
        self.assertEqual(mdm.check_path_policy(["src/main.py"], POLICY), [])


class ImmunePanelBindingUnitTest(unittest.TestCase):
    def _check(self, run: dict, head_sha: str = HEAD_SHA) -> None:
        mdm._require_immune_panel_approval(
            run,
            head_sha=head_sha,
            reviewer_app_id=REVIEWER_APP_ID,
            result={},
            context="unit",
        )

    def test_approve_requires_exact_binding(self) -> None:
        good = review_run(immune="approve")
        self._check(good)
        for bad in (
            review_run(immune="approve", head_sha=OTHER_SHA),
            review_run(immune="approve", app={"id": 999}),
            review_run(immune="approve", status="in_progress"),
            review_run(immune="approve", conclusion="failure"),
            review_run(
                immune="approve",
                details_url="https://github.com/free-autonomy-harness/fah-shell/actions/runs/1",
            ),
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(mdm.ManualDevMergeError) as ctx:
                    self._check(bad)
                self.assertIn("merge отложен (retryable)", str(ctx.exception))

    def test_missing_run_defers(self) -> None:
        with self.assertRaises(mdm.ManualDevMergeError) as ctx:
            self._check(None)  # type: ignore[arg-type]
        self.assertIn("merge отложен (retryable)", str(ctx.exception))

    def test_fallback_class_is_retryable(self) -> None:
        err = mdm.ManualDevMergeError(
            "immune-панель Harness²: immune_verdict=unavailable -- "
            "merge отложен (retryable)"
        )
        self.assertEqual(
            mdm._fallback_error_class(str(err), http_status=None), "retryable"
        )


if __name__ == "__main__":
    unittest.main()
