"""Выбор потока ревью для trusted merger dispatch (канон T43/UVA-12).

Покрываются: единый ``STREAM_ANCHOR`` и производные константы (pin),
выбор по ФАКТИЧЕСКИ занятым id из lease-check-runs (без
count-аппроксимаций), lowest free, исчерпание потоков не маскируется,
fail-soft при ошибке API, fail-closed на мусорном payload, отсев
неактивных lease и мусорных stream id, все страницы листинга, поля payload
и неизменность строго последовательных trusted merger dispatch'es
(concurrency group).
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
    LEASE_ANCHOR_SHA,
    LEASE_CHECK_NAME,
    LEASE_TTL_SECONDS,
    REVIEW_STREAM_COUNT,
    STREAM_ANCHOR,
    STREAM_IDS,
    ReviewStreamPayloadError,
    StreamAnchorError,
    list_busy_review_streams,
    select_review_stream,
    stream_payload_fields,
    validate_stream_anchor,
)

MERGE_WORKFLOW = ROOT / ".github" / "workflows" / "manual-dev-merge.yml"

_MISSING = object()


def _lease_row(lease_id: int, stream: int, *, age_seconds: float = 0.0) -> dict:
    created = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=age_seconds)
    return {
        "id": lease_id,
        "name": "meta-review-stream-lease",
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


class _RawGH:
    """Fake без серверного фильтра: отдаёт заданный payload на каждый GET.

    Нужен для проверки клиентской валидации: live API может вернуть не то,
    что просили (другой статус, битые поля), и это не должно теряться.
    """

    def __init__(self, payload) -> None:
        self.payload = payload
        self.gets: list[str] = []

    def get(self, path: str):
        self.gets.append(path)
        if isinstance(self.payload, list):
            return {"check_runs": self.payload, "total_count": len(self.payload)}
        return self.payload


class StreamAnchorTest(unittest.TestCase):
    """Единственный источник констант: STREAM_ANCHOR + производные."""

    def test_anchor_is_pinned_exactly(self) -> None:
        # Единственный ожидаемый литерал схемы: pin против дрейфа копий.
        # Значения сверены live (fah-verify main: fah.config.yml
        # review.streams + корневой коммит; fah-core main: STREAM_ANCHOR).
        self.assertEqual(
            STREAM_ANCHOR,
            {
                "anchor_sha": "886c68151da5851f26d4b49812c4dcaddc570253",
                "lease_check_name": "meta-review-stream-lease",
                "lease_ttl_seconds": 2700,
                "lease_per_page": 100,
                "streams": [
                    {"stream": 1, "models": ["nvidia/nemotron-3-ultra-550b-a55b"]},
                    {"stream": 2, "models": ["nvidia/nemotron-3-ultra-550b-a55b"]},
                    {"stream": 3, "models": ["nvidia/nemotron-3-ultra-550b-a55b"]},
                    {"stream": 4, "models": ["nvidia/nemotron-3-ultra-550b-a55b"]},
                    {"stream": 5, "models": ["freellmapi/auto"]},
                    {"stream": 6, "models": ["nvidia/nemotron-3-ultra-550b-a55b"]},
                    {"stream": 7, "models": ["nvidia/nemotron-3-ultra-550b-a55b"]},
                    {"stream": 8, "models": ["nvidia/nemotron-3-ultra-550b-a55b"]},
                    {"stream": 9, "models": ["nvidia/nemotron-3-ultra-550b-a55b"]},
                    {"stream": 10, "models": ["nvidia/nemotron-3-ultra-550b-a55b"]},
                ],
            },
        )

    def test_derived_constants_come_from_anchor(self) -> None:
        self.assertEqual(LEASE_ANCHOR_SHA, STREAM_ANCHOR["anchor_sha"])
        self.assertEqual(LEASE_CHECK_NAME, STREAM_ANCHOR["lease_check_name"])
        self.assertEqual(LEASE_TTL_SECONDS, STREAM_ANCHOR["lease_ttl_seconds"])
        self.assertEqual(REVIEW_STREAM_COUNT, len(STREAM_ANCHOR["streams"]))
        self.assertEqual(
            STREAM_IDS,
            tuple(entry["stream"] for entry in STREAM_ANCHOR["streams"]),
        )

    def test_garbage_anchor_fails_closed(self) -> None:
        valid_stream = {"stream": 1, "models": ["minimaxai/minimax-m3.1-flash"]}
        cases = [
            None,
            "not-a-dict",
            {},
            {**STREAM_ANCHOR, "unknown": 1},
            {**STREAM_ANCHOR, "anchor_sha": "xyz"},
            {**STREAM_ANCHOR, "anchor_sha": 123},
            {**STREAM_ANCHOR, "lease_check_name": ""},
            {**STREAM_ANCHOR, "lease_check_name": None},
            {**STREAM_ANCHOR, "lease_ttl_seconds": 0},
            {**STREAM_ANCHOR, "lease_ttl_seconds": True},
            {**STREAM_ANCHOR, "lease_per_page": "100"},
            {**STREAM_ANCHOR, "streams": []},
            {**STREAM_ANCHOR, "streams": "streams"},
            {**STREAM_ANCHOR, "streams": [{"stream": 0, "models": ["a/b"]}]},
            {**STREAM_ANCHOR, "streams": [{"stream": True, "models": ["a/b"]}]},
            {**STREAM_ANCHOR, "streams": [{"stream": 1, "models": []}]},
            {**STREAM_ANCHOR, "streams": [{"stream": 1, "models": [""]}]},
            {**STREAM_ANCHOR, "streams": [{"stream": 1, "models": [1]}]},
            {
                **STREAM_ANCHOR,
                "streams": [{**valid_stream, "extra": 1}],
            },
            {
                **STREAM_ANCHOR,
                "streams": [
                    valid_stream,
                    {"stream": 1, "models": ["z-ai/glm-5.3-flash"]},
                ],
            },
        ]
        for case in cases:
            with self.subTest(case=case):
                with self.assertRaises(StreamAnchorError):
                    validate_stream_anchor(case)
        validate_stream_anchor(STREAM_ANCHOR)  # валидный anchor не падает


class ListBusyStreamsTest(unittest.TestCase):
    def test_busy_ids_from_actual_leases(self) -> None:
        gh = _LeaseGH([_lease_row(100, 1), _lease_row(101, 3)])
        self.assertEqual(list_busy_review_streams(gh, "o/fah-verify"), [1, 3])
        self.assertIn("/commits/", gh.gets[0])
        self.assertIn("check_name=meta-review-stream-lease", gh.gets[0])

    def test_stream_is_read_from_nested_output_title_only(self) -> None:
        # Live-форма API: заголовок в output.title. Top-level title
        # (старая неверная форма) и не-объект output — явный отказ.
        flat = _lease_row(100, 1)
        flat["title"] = flat.pop("output")["title"]
        with self.assertRaises(ReviewStreamPayloadError):
            list_busy_review_streams(_RawGH([flat]), "o/fah-verify")
        broken = _lease_row(101, 2)
        broken["output"] = "stream=2"
        with self.assertRaises(ReviewStreamPayloadError):
            list_busy_review_streams(_RawGH([broken]), "o/fah-verify")

    def test_key_env_suffix_in_title_is_valid_live_form(self) -> None:
        # verify-копия пишет в title ещё и имя ключа: stream=<N> key_env=<NAME>
        # (значение ключа туда не попадает). Это валидная live-форма, а не
        # мусор: поток обязан считаться занятым.
        row = _lease_row(100, 2)
        row["output"] = {"title": "stream=2 key_env=REVIEW_API_KEY"}
        self.assertEqual(
            list_busy_review_streams(_RawGH([row]), "o/fah-verify"), [2]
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
            self.assertIn("page=1", path)

    def test_lease_listing_walks_pages_until_short_page(self) -> None:
        # Полная страница (100) не предел: листинг идёт дальше и собирает
        # lease'ы со следующей страницы.
        class PagedGH(_LeaseGH):
            def get(self, path: str) -> dict:  # type: ignore[override]
                self.gets.append(path)
                if "status=in_progress" not in path:
                    return {"check_runs": [], "total_count": 0}
                if "&page=1" in path:
                    return {
                        "check_runs": [_lease_row(i, 1) for i in range(1, 101)],
                        "total_count": 101,
                    }
                return {"check_runs": [_lease_row(200, 2)], "total_count": 101}

        gh = PagedGH()
        self.assertEqual(list_busy_review_streams(gh, "o/fah-verify"), [1, 2])
        self.assertEqual(sum("page=2" in path for path in gh.gets), 1)

    def test_completed_lease_does_not_hold_capacity(self) -> None:
        # Ответ API с неактивным статусом не делает поток занятым, даже
        # если остальные поля мусорные: статус отсеивается первым.
        done = _lease_row(100, 2)
        done["status"] = "completed"
        done["output"] = {"title": "garbage"}
        self.assertEqual(
            list_busy_review_streams(_RawGH([done]), "o/fah-verify"), []
        )

    def test_stale_lease_does_not_hold_capacity(self) -> None:
        stale = _lease_row(102, 2, age_seconds=10_000)
        gh = _LeaseGH([stale, _lease_row(103, 1)])
        self.assertEqual(list_busy_review_streams(gh, "o/fah-verify"), [1])

    def test_stream_zero_and_negative_do_not_hold_capacity(self) -> None:
        # Мусорный stream=0/отрицательный не учитывается (не поток).
        runs = [_lease_row(100, 0), _lease_row(101, -1)]
        self.assertEqual(list_busy_review_streams(_RawGH(runs), "o/fah-verify"), [])

    def test_unknown_stream_is_explicit_anchor_drift_error(self) -> None:
        with self.assertRaises(ReviewStreamPayloadError):
            list_busy_review_streams(_RawGH([_lease_row(100, 11)]), "o/fah-verify")

    def test_started_at_is_used_for_live_payload(self) -> None:
        # Live check-runs API не отдаёт created_at у check run: TTL считается
        # по started_at, иначе активная lease всегда выглядела бы мёртвой.
        live = _lease_row(100, 1)
        live["started_at"] = live.pop("created_at")
        self.assertEqual(
            list_busy_review_streams(_RawGH([live]), "o/fah-verify"), [1]
        )
        old = _lease_row(101, 2, age_seconds=10_000)
        old["started_at"] = old.pop("created_at")
        self.assertEqual(
            list_busy_review_streams(_RawGH([old]), "o/fah-verify"), []
        )

    def test_invalid_created_at_is_not_masked_by_started_at(self) -> None:
        row = _lease_row(100, 1)
        row["created_at"] = "garbage"
        row["started_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
        with self.assertRaises(ReviewStreamPayloadError):
            list_busy_review_streams(_RawGH([row]), "o/fah-verify")

    def test_missing_timestamp_fails_closed(self) -> None:
        row = _lease_row(100, 1)
        row.pop("created_at")
        with self.assertRaises(ReviewStreamPayloadError):
            list_busy_review_streams(_RawGH([row]), "o/fah-verify")

    def test_api_error_fails_soft(self) -> None:
        gh = _LeaseGH(RuntimeError("boom"))
        self.assertIsNone(list_busy_review_streams(gh, "o/fah-verify"))

    def test_unexpected_payload_returns_none(self) -> None:
        # Не-объект от клиента = ошибка API (пустой/чужой ответ): fail-soft.
        self.assertIsNone(
            list_busy_review_streams(_RawGH("not-a-dict"), "o/fah-verify")
        )

    def test_non_list_check_runs_fails_closed(self) -> None:
        # ``{"check_runs": 42}`` не должен давать TypeError.
        for runs in (42, None, {}, "runs"):
            with self.subTest(runs=runs):
                with self.assertRaises(ReviewStreamPayloadError):
                    list_busy_review_streams(
                        _RawGH({"check_runs": runs}), "o/fah-verify"
                    )
        with self.assertRaises(ReviewStreamPayloadError):
            list_busy_review_streams(_RawGH({}), "o/fah-verify")

    def test_garbage_lease_fields_fail_closed(self) -> None:
        def mutate(**changes) -> dict:
            row = _lease_row(100, 1)
            for key, value in changes.items():
                if value is _MISSING:
                    row.pop(key, None)
                else:
                    row[key] = value
            return row

        cases = {
            "run not object": 42,
            "id missing": mutate(id=_MISSING),
            "id bool": mutate(id=True),
            "id zero": mutate(id=0),
            "id string": mutate(id="100"),
            "created_at int": mutate(created_at=12345),
            "created_at garbage": mutate(created_at="not-a-date"),
            "output missing": mutate(output=_MISSING),
            "output title missing": mutate(output={}),
            "output title int": mutate(output={"title": 1}),
            "title no stream": mutate(output={"title": "meta-review"}),
            "title non-numeric": mutate(output={"title": "stream=abc"}),
            "title trailing garbage": mutate(output={"title": "stream=1 extra"}),
            "title two streams": mutate(output={"title": "stream=1 stream=2"}),
            "title bad key_env": mutate(output={"title": "stream=1 key_env=lower"}),
            "title empty": mutate(output={"title": ""}),
            "wrong name": mutate(name="other-check"),
        }
        for label, row in cases.items():
            with self.subTest(case=label):
                with self.assertRaises(ReviewStreamPayloadError):
                    list_busy_review_streams(_RawGH([row]), "o/fah-verify")


class SelectReviewStreamTest(unittest.TestCase):
    def test_no_active_leases_picks_stream1(self) -> None:
        gh = _LeaseGH([])
        self.assertEqual(
            select_review_stream(gh, "o/fah-verify"),
            (1, [], "2,3,4,5,6,7,8,9,10"),
        )

    def test_lowest_free_by_actual_busy_ids(self) -> None:
        # Заняты 1 и 3 → свободный lowest = 2 (не по счётчику прогонов).
        gh = _LeaseGH([_lease_row(100, 1), _lease_row(101, 3)])
        self.assertEqual(
            select_review_stream(gh, "o/fah-verify"),
            (2, [1, 3], "1,3,4,5,6,7,8,9,10"),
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
                _lease_row(104, 5),
                _lease_row(105, 6),
                _lease_row(106, 7),
                _lease_row(107, 8),
                _lease_row(108, 9),
                _lease_row(109, 10),
            ]
        )
        self.assertEqual(
            select_review_stream(gh, "o/fah-verify"),
            (None, [1, 2, 3, 4, 5, 6, 7, 8, 9, 10], None),
        )

    def test_api_error_fails_soft(self) -> None:
        gh = _LeaseGH(RuntimeError("boom"))
        self.assertEqual(select_review_stream(gh, "o/fah-verify"), (None, None, None))

    def test_garbage_payload_propagates_fail_closed(self) -> None:
        gh = _RawGH({"check_runs": 42})
        with self.assertRaises(ReviewStreamPayloadError):
            select_review_stream(gh, "o/fah-verify")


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
