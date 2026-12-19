"""Выбор потока ревью для trusted merger dispatch (канон T43/UVA-12).

Покрываются: выбор по ФАКТИЧЕСКИ занятым id из lease-check-runs (без
count-аппроксимаций), lowest free, исчерпание потоков не маскируется,
fail-soft при ошибке API, payload stream metadata при dispatch и
повторном dispatch при unavailable, неизменность строго последовательных
trusted merger dispatch'es (concurrency group).
"""
from __future__ import annotations

import sys
import unittest
import datetime as dt
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

import manual_dev_merge as mdm  # noqa: E402
from review_stream_dispatch import (  # noqa: E402
    LEASE_CHECK_NAME,
    LEASE_TTL_SECONDS,
    REVIEW_STREAM_COUNT,
    list_busy_review_streams,
    select_review_stream,
    stream_payload_fields,
)

MERGE_WORKFLOW = ROOT / ".github" / "workflows" / "manual-dev-merge.yml"


def _lease_row(lease_id: int, stream: int, *, age_seconds: float = 0.0) -> dict:
    created = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=age_seconds)
    return {
        "id": lease_id,
        "name": LEASE_CHECK_NAME,
        "status": "in_progress",
        "created_at": created.isoformat().replace("+00:00", "Z"),
        # Live API check-runs: заголовок вложен в output.title.
        "output": {"title": f"stream={stream}"},
        "external_id": "run",
    }


class _LeaseGH:
    """Fake: lease-check-runs на anchor-коммите; остальное — delegation."""

    def __init__(self, leases: list[dict] | Exception | None = None) -> None:
        self.leases = leases if leases is not None else []
        self.gets: list[str] = []

    def get(self, path: str):
        if "/commits/" in path and LEASE_CHECK_NAME in path:
            self.gets.append(path)
            if isinstance(self.leases, Exception):
                raise self.leases
            status = "in_progress" if "status=in_progress" in path else "queued"
            return {"check_runs": [r for r in self.leases if r["status"] == status]}
        raise AssertionError(f"unexpected GET {path}")


class ListBusyStreamsTest(unittest.TestCase):
    def test_busy_ids_from_actual_leases(self) -> None:
        gh = _LeaseGH([_lease_row(100, 1), _lease_row(101, 3)])
        self.assertEqual(list_busy_review_streams(gh, "o/fah-verify"), [1, 3])
        self.assertIn("/commits/", gh.gets[0])

    def test_stream_is_read_from_output_title_only(self) -> None:
        # Live-форма API: заголовок в output.title. Top-level title
        # (старая неверная форма) поток не занимает.
        flat = _lease_row(100, 1)
        flat["title"] = flat.pop("output")["title"]
        self.assertEqual(list_busy_review_streams(_LeaseGH([flat]), "o/fah-verify"), [])
        broken = _lease_row(101, 2)
        broken["output"] = "stream=2"
        self.assertEqual(
            list_busy_review_streams(_LeaseGH([broken]), "o/fah-verify"), []
        )

    def test_lease_listing_requests_filter_all(self) -> None:
        # Дефолт check-runs API — filter=latest: одновременные lease'ы с
        # одинаковым именем были бы спрятаны. Параметр обязан уходить.
        gh = _LeaseGH([])
        list_busy_review_streams(gh, "o/fah-verify")
        self.assertEqual(len(gh.gets), 2)
        for path in gh.gets:
            self.assertIn("filter=all", path)
            self.assertIn("per_page=100", path)

    def test_completed_and_stale_do_not_hold_capacity(self) -> None:
        completed = _lease_row(102, 2, age_seconds=10_000)
        completed["status"] = "completed"
        # in_progress lease старше TTL: status ещё активен, но lease истекла
        # и поток не занимает.
        expired = _lease_row(104, 4, age_seconds=LEASE_TTL_SECONDS + 60)
        gh = _LeaseGH([completed, expired, _lease_row(103, 1)])
        self.assertEqual(list_busy_review_streams(gh, "o/fah-verify"), [1])

    def test_api_error_fails_soft(self) -> None:
        gh = _LeaseGH(RuntimeError("boom"))
        self.assertIsNone(list_busy_review_streams(gh, "o/fah-verify"))

    def test_stream_count_matches_owner_scheme(self) -> None:
        # Схема владельца: четыре потока (1: minimax→glm, 2: inkling→mistral,
        # 3: kimi, 4: subq→savant). Источник правды — fah-verify
        # review_streams.
        self.assertEqual(REVIEW_STREAM_COUNT, 4)


class SelectReviewStreamTest(unittest.TestCase):
    def test_lowest_free_by_actual_busy_ids(self) -> None:
        gh = _LeaseGH([_lease_row(100, 1)])
        self.assertEqual(
            select_review_stream(gh, "o/fah-verify"), (2, [1], "1,3,4")
        )

    def test_exhaustion_is_not_masked(self) -> None:
        # Канон UVA-12: все потоки заняты — dispatcher не маскирует:
        # dispatch без stream-полей, ревьюер даст явную capacity-ошибку.
        gh = _LeaseGH(
            [
                _lease_row(100, 1),
                _lease_row(101, 2),
                _lease_row(102, 3),
                _lease_row(103, 4),
            ]
        )
        self.assertEqual(
            select_review_stream(gh, "o/fah-verify"), (None, [1, 2, 3, 4], None)
        )

    def test_api_error_fails_soft(self) -> None:
        gh = _LeaseGH(RuntimeError("boom"))
        self.assertEqual(select_review_stream(gh, "o/fah-verify"), (None, None, None))


class StreamPayloadFieldsTest(unittest.TestCase):
    def test_fields_absent_without_stream(self) -> None:
        self.assertEqual(stream_payload_fields(None, None, None), {})

    def test_fields_when_selected(self) -> None:
        self.assertEqual(
            stream_payload_fields(2, [1], "1,3,4"),
            {"stream": 2, "fallback_streams": "1,3,4", "assumed_busy": "1"},
        )


class RecordReviewStreamTest(unittest.TestCase):
    """result-поля потока не несут stale metadata между dispatch'ами."""

    def test_selected_stream_records_metadata(self) -> None:
        result: dict = {}
        mdm._record_review_stream(result, 2, [1], "1,3,4")
        self.assertEqual(
            result,
            {
                "review_stream": 2,
                "review_stream_assumed_busy": [1],
                "review_stream_fallbacks": "1,3,4",
            },
        )

    def test_retry_without_stream_clears_stale_fields(self) -> None:
        result: dict = {
            "review_stream": 2,
            "review_stream_assumed_busy": [1],
            "review_stream_fallbacks": "1,3,4",
        }
        mdm._record_review_stream(result, None, None, None)
        self.assertEqual(result, {"review_stream": None})


class ManualDevMergeStreamDispatchTest(unittest.TestCase):
    """Интеграция в trusted merger: stream metadata в dispatch payload."""

    def test_dispatch_payload_without_stream_stays_compatible(self) -> None:
        """dispatch_meta_review без stream совместим со старым payload."""
        policy = mock.Mock()
        policy.repository = "o/fah-core"
        policy.pr = 239
        policy.channel_id = "core-239"
        policy.issue = 194
        policy.issue_repo = "o/fah-core"
        posted: list[dict] = []

        class PostGH:
            def post(self, path: str, data: dict) -> None:
                posted.append(data)

        mdm.dispatch_meta_review(PostGH(), policy, "a" * 40)
        self.assertEqual(
            posted[0]["client_payload"],
            {
                "repo": "o/fah-core",
                "pr": 239,
                "head_sha": "a" * 40,
                "mode": "manual-channel",
                "channel_id": "core-239",
                "issue_repo": "o/fah-core",
                "issue_number": 194,
            },
        )

    def test_dispatch_payload_carries_stream_metadata(self) -> None:
        """Payload несёт выбранный поток + ordered fallback metadata."""
        policy = mock.Mock()
        policy.repository = "o/fah-core"
        policy.pr = 239
        policy.channel_id = "core-239"
        policy.issue = None
        policy.issue_repo = None
        posted: list[dict] = []

        class PostGH:
            def post(self, path: str, data: dict) -> None:
                posted.append(data)

        mdm.dispatch_meta_review(
            PostGH(),
            policy,
            "a" * 40,
            stream=2,
            assumed_busy=[1],
            fallback_streams="1,3",
        )
        client = posted[0]["client_payload"]
        self.assertEqual(client["stream"], 2)
        self.assertEqual(client["assumed_busy"], "1")
        self.assertEqual(client["fallback_streams"], "1,3")
        self.assertNotIn("issue_repo", client)


class TrustedMergerSequenceTest(unittest.TestCase):
    """Строго последовательные trusted merger dispatches сохранены."""

    def test_manual_dev_merge_concurrency_group_unchanged(self) -> None:
        doc = yaml.safe_load(MERGE_WORKFLOW.read_text(encoding="utf-8")) or {}
        concurrency = doc.get("concurrency") or {}
        # Один merge за раз в полосе repository, без cancellation:
        # параллельные manual-dev-merge dispatches по-прежнему невозможны.
        # Lane-полосность пришла из main; потоки ревью её не меняют.
        self.assertEqual(
            concurrency.get("group"), "manage-manual-dev-merge-${{ inputs.lane }}"
        )
        self.assertFalse(concurrency.get("cancel-in-progress", True))

    def test_workflow_dispatch_inputs_unchanged(self) -> None:
        doc = yaml.safe_load(MERGE_WORKFLOW.read_text(encoding="utf-8")) or {}
        inputs = (doc.get("on", doc.get(True)) or {}).get("workflow_dispatch", {}).get(
            "inputs", {}
        )
        # Merger принимает только channel_id + expected_head_sha (+ lane и
        # policy_ref из main): выбор потока — внутреннее дело контура,
        # оператор поток не задаёт.
        self.assertEqual(
            sorted(inputs), ["channel_id", "expected_head_sha", "lane", "policy_ref"]
        )
        self.assertFalse([name for name in inputs if "stream" in name])


if __name__ == "__main__":
    unittest.main()
