"""Stale-guard перед review-fix dispatch (merger-сторона).

Контракт: review-fix спека несёт exact head; если ветка PR уехала вперёд
между reject и отправкой, dispatch не выполняется (workflow всё равно
отклонил бы устаревший head красным прогоном). Ошибка чтения live head не
отменяет dispatch: exact head сверяет сам workflow.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import manual_dev_merge as mdm  # noqa: E402
from gh import GitHubError  # noqa: E402

HEAD = "a" * 40
BASE = "b" * 40
MOVED = "c" * 40
REPO = "free-autonomy-harness/fah-core"


def review_fix_spec(**overrides: object) -> dict:
    spec = {
        "emitted": True,
        "repo": REPO,
        "pr": 42,
        "head_sha": HEAD,
        "head_ref": "fix/example",
        "base_sha": BASE,
        "title": "t",
        "summary": "s",
        "points": ["p"],
        "instruction": "i",
        "review_run_id": 7,
        "details_url": "https://example.invalid/run/7",
    }
    spec.update(overrides)
    return spec


class FakeGh:
    def __init__(self, head: str | None = None, get_error: Exception | None = None):
        self.head = head
        self.get_error = get_error
        self.gets: list[str] = []
        self.posts: list[tuple[str, dict]] = []

    def get(self, path: str):
        self.gets.append(path)
        if self.get_error is not None:
            raise self.get_error
        return {"head": {"sha": self.head}} if self.head else {}

    def post(self, path: str, payload: dict):
        self.posts.append((path, payload))


class ReviewFixStaleGuardTest(unittest.TestCase):
    def test_stale_head_skips_dispatch(self):
        gh = FakeGh(head=MOVED)
        forwarded = mdm.forward_failure_events(
            gh, {"review_fix_spec": review_fix_spec()}
        )
        self.assertEqual(forwarded, [])
        self.assertEqual(gh.posts, [])
        self.assertEqual(gh.gets, [f"/repos/{REPO}/pulls/42"])

    def test_matching_head_dispatches(self):
        gh = FakeGh(head=HEAD)
        forwarded = mdm.forward_failure_events(
            gh, {"review_fix_spec": review_fix_spec()}
        )
        self.assertEqual(forwarded, [mdm.REVIEW_FIX_DISPATCH_EVENT])
        self.assertEqual(len(gh.posts), 1)
        self.assertEqual(gh.posts[0][0], f"/repos/{mdm.CORE_REPO}/dispatches")

    def test_unreadable_head_still_dispatches(self):
        gh = FakeGh(get_error=GitHubError(502, "bad gateway"))
        forwarded = mdm.forward_failure_events(
            gh, {"review_fix_spec": review_fix_spec()}
        )
        self.assertEqual(forwarded, [mdm.REVIEW_FIX_DISPATCH_EVENT])
        self.assertEqual(len(gh.posts), 1)

    def test_non_dict_pr_payload_still_dispatches(self):
        gh = FakeGh(head=HEAD)
        gh.get = lambda path: "unexpected"
        forwarded = mdm.forward_failure_events(
            gh, {"review_fix_spec": review_fix_spec()}
        )
        self.assertEqual(forwarded, [mdm.REVIEW_FIX_DISPATCH_EVENT])

    def test_missing_base_sha_skips_without_live_check(self):
        spec = review_fix_spec()
        spec.pop("base_sha")
        gh = FakeGh(head=HEAD)
        forwarded = mdm.forward_failure_events(gh, {"review_fix_spec": spec})
        self.assertEqual(forwarded, [])
        self.assertEqual(gh.gets, [])
        self.assertEqual(gh.posts, [])


if __name__ == "__main__":
    unittest.main()
