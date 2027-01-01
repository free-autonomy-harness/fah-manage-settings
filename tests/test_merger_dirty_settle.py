"""Тесты bounded defenses против транзиентного mergeable_state=dirty.

Живой кейс: policy-PR после force-push rebuild ветки (train lifecycle)
несколько секунд отдавал mergeable_state=dirty, merger мгновенно падал в
«PR не mergeable», downstream заводил unconfirmed issue и цикл повторялся.

1. Merger: dirty в _get_pr_settled -- ограниченный повтор (как unknown) с
   backoff из env; dirty→clean продолжает merge, упорный dirty -- прежний
   терминальный ManualDevMergeError с числом повторов.
2. Train: policy-PR bootstrap не диспатчит merger, если свежий detail PR
   отдаёт dirty/unknown/missing; явный skip с причиной, следующий тик
   повторит сам.
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(TESTS))
sys.path.insert(0, str(SCRIPTS))

import manual_dev_merge as mdm  # noqa: E402
import test_manual_dev_merge as mdm_tests  # noqa: E402


# ------------------------------------------------------------------- merger
class MergerDirtySettleTest(unittest.TestCase):
    def test_dirty_then_clean_proceeds_with_bounded_retries(self) -> None:
        gh = mdm_tests.FakeGH(mergeable_state_sequence=["dirty", "clean"])
        with mock.patch.object(mdm.time, "sleep") as sleep:
            result = mdm_tests.merge(gh)
        self.assertTrue(result["merged"])
        # initial dirty + один повтор clean + TOCTOU-чтение перед merge
        self.assertEqual(len(gh.pull_requests), 3)
        self.assertEqual(sleep.call_count, 1)
        retries = result["mergeable_retries"]
        self.assertEqual(len(retries), 1)
        self.assertEqual(retries[0]["state"], "dirty")
        self.assertEqual(retries[0]["backoff_seconds"], mdm.DEFAULT_RETRY_BACKOFF_SECONDS)
        self.assertEqual(len(gh.merge_calls), 1)
        self.assertEqual(gh.merge_calls[0][1]["sha"], mdm_tests.HEAD_SHA)

    def test_dirty_twice_then_clean_uses_bounded_retries(self) -> None:
        self.assertEqual(mdm.MERGEABLE_DIRTY_RETRIES, 2)
        gh = mdm_tests.FakeGH(
            mergeable_state_sequence=["dirty", "dirty", "clean"]
        )
        with mock.patch.object(mdm.time, "sleep") as sleep:
            result = mdm_tests.merge(gh)
        self.assertTrue(result["merged"])
        self.assertEqual(sleep.call_count, mdm.MERGEABLE_DIRTY_RETRIES)
        self.assertEqual(
            [item["state"] for item in result["mergeable_retries"]],
            ["dirty"] * mdm.MERGEABLE_DIRTY_RETRIES,
        )

    def test_persistent_dirty_fails_after_exactly_bounded_retries(self) -> None:
        gh = mdm_tests.FakeGH(mergeable_state="dirty")
        with mock.patch.object(mdm.time, "sleep") as sleep:
            with self.assertRaises(mdm.ManualDevMergeError) as ctx:
                mdm_tests.merge(gh)
        reason = str(ctx.exception)
        self.assertIn("PR не mergeable", reason)
        self.assertIn("mergeable_state=dirty", reason)
        self.assertIn(f"{mdm.MERGEABLE_DIRTY_RETRIES} повторов", reason)
        # initial + ровно MERGEABLE_DIRTY_RETRIES повторов, без dispatch/merge
        self.assertEqual(len(gh.pull_requests), 1 + mdm.MERGEABLE_DIRTY_RETRIES)
        self.assertEqual(sleep.call_count, mdm.MERGEABLE_DIRTY_RETRIES)
        self.assertEqual(gh.dispatches, [])
        self.assertEqual(gh.merge_calls, [])

    def test_dirty_retry_uses_env_backoff(self) -> None:
        gh = mdm_tests.FakeGH(mergeable_state_sequence=["dirty", "clean"])
        with mock.patch.dict(
            os.environ, {mdm.RETRY_BACKOFF_ENV: "0.25"}, clear=False
        ):
            with mock.patch.object(mdm.time, "sleep") as sleep:
                result = mdm_tests.merge(gh)
        self.assertTrue(result["merged"])
        sleep.assert_called_once_with(0.25)
        self.assertEqual(result["mergeable_retries"][0]["backoff_seconds"], 0.25)

    def test_unknown_limit_unchanged_next_to_dirty(self) -> None:
        # unknown по-прежнему ограничен MERGEABLE_UNKNOWN_RETRIES=1: dirty
        # лимит его не расширяет.
        gh = mdm_tests.FakeGH(mergeable_state_sequence=["unknown", "unknown"])
        with mock.patch.object(mdm.time, "sleep") as sleep:
            with self.assertRaises(mdm.ManualDevMergeError) as ctx:
                mdm_tests.merge(gh)
        self.assertIn("mergeable_state=unknown", str(ctx.exception))
        self.assertIn("mergeability", str(ctx.exception))
        self.assertEqual(sleep.call_count, mdm.MERGEABLE_UNKNOWN_RETRIES)
        self.assertEqual(gh.dispatches, [])

    def test_missing_state_limit_unchanged_next_to_dirty(self) -> None:
        gh = mdm_tests.FakeGH(mergeable_state="", mergeable=None)
        with mock.patch.object(mdm.time, "sleep") as sleep:
            with self.assertRaises(mdm.ManualDevMergeError):
                mdm_tests.merge(gh)
        self.assertEqual(sleep.call_count, mdm.MERGEABLE_UNKNOWN_RETRIES)


if __name__ == "__main__":
    unittest.main()
