"""Тесты review-fix launched-guard (гонка 26.12, вторая мера).

Контракт: пока review-fix прогон на exact head активен (ledger-комментарий
fah-core в PR: маркер ``<!-- harness-review-fix v1 -->``), train откладывает
merge/dispatch (не-терминальный skip), merger повторяет проверку перед PUT
(retryable-отказ без review_fix_spec), lifecycle не пересобирает/не смержит
ветку, а свежесобранный lifecycle-коммит не получает review-fix dispatch.
Все пороги/имена -- конфиг fah.config.yml (review_fix), не константы в коде.
Ошибка чтения/битый JSON = fail-closed (active=True, merge отложен).
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

import auto_channel as ac  # noqa: E402
import manual_dev_merge as mdm  # noqa: E402
import merge_train as mt  # noqa: E402
from gh import GitHubError  # noqa: E402

HEAD_SHA = "a" * 40
OTHER_SHA = "b" * 40
REVIEWER_APP_ID = 424242
MANAGE_APP_ID = 130773
NATIVE_APP_ID = 15368
MARKER = "<!-- harness-review-fix v1 -->"


def ledger_comment(runs: list[dict], *, author: str = "free-autonomy-harness-bot[bot]") -> dict:
    body = (
        "Review-fix ledger (core/dispatch): один запуск на head SHA, "
        "не больше 2 запусков на PR.\n\n"
        f"{MARKER}\n```json\n"
        f"{json.dumps({'runs': runs}, ensure_ascii=False, sort_keys=True, indent=2)}\n"
        "```\n"
    )
    return {"id": 501, "user": {"login": author}, "body": body}


def now_iso(*, minutes_ago: float = 0.0) -> str:
    stamp = time.time() - minutes_ago * 60.0
    return (
        time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(stamp))
        + f"-{int((stamp % 60) * 1000):04d}Z"
    )


def iso_at(*, minutes_ago: float = 0.0) -> str:
    import datetime

    stamp = datetime.datetime.fromtimestamp(
        time.time() - minutes_ago * 60.0, tz=datetime.timezone.utc
    )
    return stamp.isoformat(timespec="seconds").replace("+00:00", "Z")


def run_at(*, state: str = "launched", minutes_ago: float = 0.0, sha: str = HEAD_SHA) -> dict:
    return {"head_sha": sha, "state": state, "at": iso_at(minutes_ago=minutes_ago)}


# ------------------------------------------------------------------- fakes
class FakeReadGH:
    """GET-only двойник с prefix-маршрутами (как gh.GitHub.get)."""

    def __init__(self) -> None:
        self._routes: list[tuple[str, object]] = []
        self.calls: list[str] = []
        # Review-fix ledger-комментарии исходных PR: без явного маршрута --
        # пусто (прогонов review-fix нет, гейт не блокирует).
        self.issue_comments: list[dict] = []

    def route(self, prefix: str, payload: object) -> "FakeReadGH":
        self._routes = [(p, v) for p, v in self._routes if p != prefix]
        self._routes.append((prefix, payload))
        return self

    def get(self, path: str):
        self.calls.append(path)
        for prefix, payload in self._routes:
            if path.startswith(prefix):
                return payload(path) if callable(payload) else payload
        if path.endswith("/comments"):
            # Нет явного маршрута -- нет ledger-комментариев: гейт не
            # блокирует (ошибку чтения тесты задают через route()).
            return list(self.issue_comments)
        raise GitHubError(404, f"no fake route for {path}", path)


class FakeGH:
    """Минимальный двойник для TOCTOU-гейта merge_manual_dev_pr.

    Полный гейт merge_manual_dev_pr требует много маршрутов, поэтому здесь
    проверяется только сам ledger-гейт (до него гейт падает с другим
    сообщением; тесты сверяют именно его) и done-путь не блокируется.
    """

    def __init__(
        self,
        comments: object = None,
        *,
        issue_comments: list[dict] | None = None,
        commit_message: str = "",
        commit_date: str = "2026-01-01T00:00:00Z",
    ) -> None:
        self.comments = comments if comments is not None else issue_comments
        self.commit_message = commit_message
        self.commit_date = commit_date
        self.puts: list[str] = []

    def get(self, path: str):
        if "/issues/" in path and path.endswith("/comments"):
            if isinstance(self.comments, BaseException):
                raise self.comments
            return list(self.comments or [])
        if "/commits/" in path:
            if not self.commit_message:
                raise GitHubError(404, "Not Found", path)
            return {
                "commit": {
                    "committer": {"date": self.commit_date},
                    "message": self.commit_message,
                }
            }
        if "/pulls/" in path:
            return {"head": {"sha": HEAD_SHA, "ref": "feat/x"}}
        raise GitHubError(404, f"unexpected GET {path}", path)

    def put(self, path: str, data=None):
        self.puts.append(path)
        return {"merged": True, "sha": "d" * 40}


# --------------------------------------------------------------- ledger reader
class LedgerStateTest(unittest.TestCase):
    REPO = "free-autonomy-harness/fah-shell"

    def policy(self) -> mdm.ChannelPolicy:
        return mdm.ChannelPolicy(
            channel_id="fah-shell-5",
            enabled=True,
            repository=self.REPO,
            base_ref="main",
            head_ref="feat/x",
            pr=5,
            native_checks=("unit",),
            issue=None,
            issue_repo=None,
            allowed_paths=("src/a.py",),
        )

    def test_active_launch_blocks(self) -> None:
        gh = FakeReadGH().route(
            f"/repos/{self.REPO}/issues/5/comments",
            [ledger_comment([run_at(state="launched", minutes_ago=5)])],
        )
        state = mt.review_fix_ledger_state(gh, self.policy(), HEAD_SHA)
        self.assertTrue(state["active"])
        self.assertIn("активен", state["reason"])

    def test_dispatching_state_blocks(self) -> None:
        gh = FakeReadGH().route(
            f"/repos/{self.REPO}/issues/5/comments",
            [ledger_comment([run_at(state="dispatching", minutes_ago=1)])],
        )
        state = mt.review_fix_ledger_state(gh, self.policy(), HEAD_SHA)
        self.assertTrue(state["active"])

    def test_done_state_allows(self) -> None:
        gh = FakeReadGH().route(
            f"/repos/{self.REPO}/issues/5/comments",
            [ledger_comment([run_at(state="done", minutes_ago=1)])],
        )
        state = mt.review_fix_ledger_state(gh, self.policy(), HEAD_SHA)
        self.assertFalse(state["active"])
        self.assertTrue(state["done"])

    def test_failure_state_allows(self) -> None:
        gh = FakeReadGH().route(
            f"/repos/{self.REPO}/issues/5/comments",
            [ledger_comment([run_at(state="failure", minutes_ago=1)])],
        )
        state = mt.review_fix_ledger_state(gh, self.policy(), HEAD_SHA)
        self.assertFalse(state["active"])

    def test_expired_ttl_allows(self) -> None:
        gh = FakeReadGH().route(
            f"/repos/{self.REPO}/issues/5/comments",
            [ledger_comment([run_at(state="launched", minutes_ago=120)])],
        )
        state = mt.review_fix_ledger_state(gh, self.policy(), HEAD_SHA)
        self.assertFalse(state["active"])

    def test_ttl_is_configurable(self) -> None:
        # age 20m: при конфиге TTL=10m прогон уже «завершён» (TTL fallback),
        # при дефолте 45m -- ещё активен. Конфиг реально управляет гейтом.
        gh = FakeReadGH().route(
            f"/repos/{self.REPO}/issues/5/comments",
            [ledger_comment([run_at(state="launched", minutes_ago=20)])],
        )
        state = mt.review_fix_ledger_state(
            gh,
            self.policy(),
            HEAD_SHA,
            settings={"marker": MARKER, "active_states": ("launched",),
                      "done_states": ("done",), "active_ttl_minutes": 10.0},
        )
        self.assertFalse(state["active"])
        state_default = mt.review_fix_ledger_state(gh, self.policy(), HEAD_SHA)
        self.assertTrue(state_default["active"])

    def test_other_sha_does_not_block(self) -> None:
        gh = FakeReadGH().route(
            f"/repos/{self.REPO}/issues/5/comments",
            [ledger_comment([run_at(state="launched", minutes_ago=1, sha=OTHER_SHA)])],
        )
        state = mt.review_fix_ledger_state(gh, self.policy(), HEAD_SHA)
        self.assertFalse(state["active"])

    def test_read_error_is_fail_closed(self) -> None:
        gh = FakeReadGH().route(
            f"/repos/{self.REPO}/issues/5/comments", GitHubError(500, "boom", "x")
        )
        state = mt.review_fix_ledger_state(gh, self.policy(), HEAD_SHA)
        self.assertTrue(state["active"])

    def test_broken_json_is_fail_closed(self) -> None:
        body = f"note\n\n{MARKER}\n```json\nnot-json-at-all\n```"
        gh = FakeReadGH().route(
            f"/repos/{self.REPO}/issues/5/comments",
            [{"id": 1, "user": {"login": "bot"}, "body": body}],
        )
        state = mt.review_fix_ledger_state(gh, self.policy(), HEAD_SHA)
        self.assertTrue(state["active"])

    def test_wrong_shape_is_fail_closed(self) -> None:
        body = f"note\n\n{MARKER}\n```json\n{json.dumps([1, 2, 3])}\n```"
        gh = FakeReadGH().route(
            f"/repos/{self.REPO}/issues/5/comments",
            [{"id": 1, "user": {"login": "bot"}, "body": body}],
        )
        state = mt.review_fix_ledger_state(gh, self.policy(), HEAD_SHA)
        self.assertTrue(state["active"])

    def test_no_ledger_comment_is_inactive(self) -> None:
        gh = FakeReadGH().route(
            f"/repos/{self.REPO}/issues/5/comments",
            [{"id": 1, "user": {"login": "bot"}, "body": "без маркера"}],
        )
        state = mt.review_fix_ledger_state(gh, self.policy(), HEAD_SHA)
        self.assertFalse(state["active"])

    def test_settings_from_config_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fah.config.yml"
            path.write_text(
                "review_fix:\n"
                "  HARNESS_REVIEW_FIX_MARKER: '<!-- x v1 -->'\n"
                "  HARNESS_REVIEW_FIX_ACTIVE_STATES: [launched]\n"
                "  HARNESS_REVIEW_FIX_DONE_STATES: [done]\n"
                "  HARNESS_REVIEW_FIX_ACTIVE_TTL_MINUTES: 7\n"
                "  HARNESS_REVIEW_FIX_REBUILD_FRESH_MINUTES: 3\n",
                encoding="utf-8",
            )
            settings = mt.review_fix_settings(config_path=path)
        self.assertEqual(settings["marker"], "<!-- x v1 -->")
        self.assertEqual(settings["active_states"], ("launched",))
        self.assertEqual(settings["done_states"], ("done",))
        self.assertEqual(settings["active_ttl_minutes"], 7.0)
        self.assertEqual(settings["rebuild_fresh_minutes"], 3.0)

    def test_env_overrides_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fah.config.yml"
            path.write_text(
                "review_fix:\n"
                "  HARNESS_REVIEW_FIX_ACTIVE_TTL_MINUTES: 7\n",
                encoding="utf-8",
            )
            settings = mt.review_fix_settings(
                {"HARNESS_REVIEW_FIX_ACTIVE_TTL_MINUTES": "99"},
                config_path=path,
            )
        self.assertEqual(settings["active_ttl_minutes"], 99.0)


# ------------------------------------------------------------- merge-train gate
# ------------------------------------------------------------- merge-train gate
class MergeTrainGateTest(unittest.TestCase):
    """Гейты ledger-reader'а внутри evaluate_channel (merge/reject пути)."""

    def setUp(self) -> None:
        self.reader = FakeReadGH()
        self.policy = mdm.ChannelPolicy(
            channel_id="fah-shell-5",
            enabled=True,
            repository="free-autonomy-harness/fah-shell",
            base_ref="main",
            head_ref="feat/x",
            pr=5,
            native_checks=("unit",),
            issue=None,
            issue_repo=None,
            allowed_paths=("src/a.py",),
        )
        self.reader.route(
            "/repos/free-autonomy-harness/fah-shell/pulls/5/files",
            [
                {
                    "filename": "src/a.py",
                    "status": "modified",
                    "patch": "@@ -1 +1 @@\n-old\n+new\n",
                }
            ],
        )
        self.reader.route(
            "/repos/free-autonomy-harness/fah-shell/pulls/5",
            {
                "number": 5,
                "state": "open",
                "draft": False,
                "merged": False,
                "merged_at": None,
                "mergeable": True,
                "mergeable_state": "clean",
                "base": {
                    "ref": "main",
                    "sha": "c" * 40,
                    "repo": {"full_name": "free-autonomy-harness/fah-shell"},
                },
                "head": {
                    "ref": "feat/x",
                    "sha": HEAD_SHA,
                    "repo": {"full_name": "free-autonomy-harness/fah-shell"},
                },
                "title": "Test PR",
                "body": "Test body",
                "changed_files": 1,
            },
        )
        self.reader.route(
            f"/repos/free-autonomy-harness/fah-shell/commits/{HEAD_SHA}/check-runs",
            {
                "check_runs": [
                    {
                        "id": 11,
                        "name": "unit",
                        "head_sha": HEAD_SHA,
                        "status": "completed",
                        "conclusion": "success",
                        "app": {"id": NATIVE_APP_ID},
                    }
                ]
            },
        )
        self.reader.route(
            "/repos/free-autonomy-harness/fah-shell/actions/variables/HARNESS_PAUSED",
            {"value": "false"},
        )
        self.reader.route(
            "/repos/free-autonomy-harness/fah-shell/commits/meta-review/check-runs",
            {"check_runs": []},
        )
        self.reader.route(
            f"/repos/free-autonomy-harness/fah-shell/commits/{HEAD_SHA}/check-runs",
            {
                "check_runs": [
                    {
                        "id": 11,
                        "name": "unit",
                        "head_sha": HEAD_SHA,
                        "status": "completed",
                        "conclusion": "success",
                        "app": {"id": NATIVE_APP_ID},
                    }
                ]
            },
        )

    def setup_review(self, runs: list[dict]) -> None:
        self.reader.route(
            f"/repos/free-autonomy-harness/fah-shell/commits/{HEAD_SHA}/check-runs",
            {
                "check_runs": [
                    {
                        "id": 11,
                        "name": "unit",
                        "head_sha": HEAD_SHA,
                        "status": "completed",
                        "conclusion": "success",
                        "app": {"id": NATIVE_APP_ID},
                    },
                    *runs,
                ]
            },
        )

    def evaluate(
        self,
        runs: list[dict] | None = None,
        review_runs: list[dict] | None = None,
    ) -> mt.Decision:
        self.setup_review(review_runs or [])
        history = mt.RunHistory(
            self.reader,
            "free-autonomy-harness/fah-shell",
            runs or [],
            limit=len(runs or []),
        )
        return mt.evaluate_channel(
            self.reader,
            self.policy,
            reviewer_app_id=REVIEWER_APP_ID,
            manage_app_id=MANAGE_APP_ID,
            pause_value="false",
            history=history,
            retry=mt.RetryPolicy(),
        )

    def route_comments(self, runs: list[dict]) -> None:
        self.reader.route(
            "/repos/free-autonomy-harness/fah-shell/issues/5/comments",
            [ledger_comment(runs)],
        )

    def meta_review_run(self, run_id: int = 100) -> dict:
        return {
            "id": run_id,
            "name": "meta-review",
            "head_sha": HEAD_SHA,
            "status": "completed",
            "conclusion": "failure",
            "app": {"id": REVIEWER_APP_ID},
            "output": {
                "title": "meta-review: rejected",
                "summary": "Verdict: `reject`",
            },
            "details_url": (
                "https://github.com/free-autonomy-harness/fah-verify/actions/runs/1"
            ),
        }

    def test_launch_blocks_merge_dispatch(self) -> None:
        # Merge-путь: активный launched -- не-терминальный skip, train
        # повторит на следующем тике.
        self.route_comments([run_at(state="launched", minutes_ago=5)])
        decision = self.evaluate()
        self.assertEqual(decision.action, "skip")
        self.assertFalse(decision.terminal)
        self.assertIn("review-fix", decision.reason)

    def test_dispatching_blocks_merge_dispatch(self) -> None:
        self.route_comments([run_at(state="dispatching", minutes_ago=1)])
        decision = self.evaluate()
        self.assertEqual(decision.action, "skip")
        self.assertFalse(decision.terminal)

    def test_done_allows_merge_dispatch(self) -> None:
        self.route_comments([run_at(state="done", minutes_ago=1)])
        decision = self.evaluate()
        self.assertEqual(decision.action, "dispatch_merger")
        self.assertFalse(decision.review_fix)

    def test_expired_ttl_allows_merge_dispatch(self) -> None:
        self.route_comments([run_at(state="launched", minutes_ago=120)])
        decision = self.evaluate()
        self.assertEqual(decision.action, "dispatch_merger")

    def test_read_error_blocks_merge_dispatch(self) -> None:
        self.reader.route(
            "/repos/free-autonomy-harness/fah-shell/issues/5/comments",
            GitHubError(500, "boom", "x"),
        )
        decision = self.evaluate()
        self.assertEqual(decision.action, "skip")
        self.assertIn("merge отложен", decision.reason)

    def test_reject_branch_does_not_redispatch_on_active_run(self) -> None:
        # Reject-ветка: активный прогон на SHA -- повторный review-fix
        # dispatch не отправляется, отложенный skip.
        self.setup_review([self.meta_review_run()])
        self.route_comments([run_at(state="launched", minutes_ago=2)])
        decision = self.evaluate()
        self.assertEqual(decision.action, "skip")
        self.assertFalse(decision.dispatch)
        self.assertIn("активен", decision.reason)

    def test_reject_branch_dispatches_when_run_done(self) -> None:
        self.setup_review([self.meta_review_run()])
        # Свежий reject-вердикт без merger-прогона на SHA; ledger показывает
        # завершённый (done) прогон -- review-fix dispatch разрешён.
        self.route_comments([run_at(state="done", minutes_ago=2)])
        decision = self.evaluate(review_runs=[self.meta_review_run()])
        self.assertEqual(decision.action, "dispatch_merger")
        self.assertTrue(decision.review_fix)


class LifecycleSourceParseTest(unittest.TestCase):
    def test_title_parses_owner_repo_pr(self) -> None:
        keeper = {
            "title": (
                "[auto-channel] fah-shell-5: policy для "
                "free-autonomy-harness/fah-shell#5"
            ),
            "body": "body",
            "headRefOid": HEAD_SHA,
        }
        target = ac._lifecycle_source_target(keeper)
        self.assertEqual(target["_source_repository"], "free-autonomy-harness/fah-shell")
        self.assertEqual(target["_source_pr"], 5)
        self.assertEqual(target["_source_sha"], HEAD_SHA)

    def test_without_coordinates_is_empty(self) -> None:
        self.assertEqual(ac._lifecycle_source_target({"title": "random", "body": "x"}), {})


# ------------------------------------------------------------- merger TOCTOU gate
class MergerToctouGateTest(unittest.TestCase):
    """TOCTOU-гейт merge_manual_dev_pr: активный прогон = retryable отказ.

    Гейт стоит после policy-recheck и ДО PUT: PATCH-ем предварительных
    проверок не делаем -- проверяем сам гейт-вызов (mt_review_fix_ledger_state)
    и его контракт (retryable, без review_fix_spec/content_reject), а также
    место в merge-функции (grep-инвариант) отдельным тестом.
    """

    def setUp(self) -> None:
        self.policy = mdm.ChannelPolicy(
            channel_id="fah-shell-5",
            enabled=True,
            repository="free-autonomy-harness/fah-shell",
            base_ref="main",
            head_ref="feat/x",
            pr=5,
            native_checks=("unit",),
            issue=None,
            issue_repo=None,
            allowed_paths=("src/a.py",),
        )

    def test_reader_returns_active_for_launched(self) -> None:
        gh = FakeGH(
            issue_comments=[ledger_comment([run_at(state="launched", minutes_ago=2)])]
        )
        state = mdm.mt_review_fix_ledger_state(gh, self.policy, HEAD_SHA)
        self.assertTrue(state["active"])
        self.assertIn("активен", state["reason"])

    def test_reader_returns_inactive_for_done(self) -> None:
        gh = FakeGH(
            issue_comments=[ledger_comment([run_at(state="done", minutes_ago=2)])]
        )
        state = mdm.mt_review_fix_ledger_state(gh, self.policy, HEAD_SHA)
        self.assertFalse(state["active"])
        self.assertTrue(state["done"])

    def test_reader_fail_closed_on_error(self) -> None:
        gh = FakeGH(comments=GitHubError(500, "boom", "x"))
        state = mdm.mt_review_fix_ledger_state(gh, self.policy, HEAD_SHA)
        self.assertTrue(state["active"])

    def test_toctou_gate_sits_before_put_merge(self) -> None:
        # Инвариант порядка: ledger-recheck обязан быть в коде ДО PUT merge
        # (защита от гонки 26.12 -- merge под живым review-fix прогоном).
        source = Path(mdm.__file__).read_text(encoding="utf-8")
        gate_at = source.find("mt_review_fix_ledger_state(gh, policy, head_sha)")
        put_at = source.find('"/repos/{policy.repository}/pulls/{policy.pr}/merge"')
        self.assertGreater(gate_at, 0)
        self.assertGreater(put_at, gate_at)


# -------------------------------------------------------------- merger forward gate
class MergerForwardGateTest(unittest.TestCase):
    """forward_failure_events: lifecycle-собранный/совсем свежий head не
    получает review-fix dispatch (ветка вот-вот уедет)."""

    def policy(self) -> mdm.ChannelPolicy:
        return mdm.ChannelPolicy(
            channel_id="fah-shell-5",
            enabled=True,
            repository="free-autonomy-harness/fah-shell",
            base_ref="main",
            head_ref="feat/x",
            pr=5,
            native_checks=("unit",),
            issue=None,
            issue_repo=None,
            allowed_paths=("src/a.py",),
        )

    def result(self, *, base_sha: str = "c" * 40) -> dict:
        spec = {
            "emitted": True,
            "repo": "free-autonomy-harness/fah-shell",
            "pr": 5,
            "head_sha": HEAD_SHA,
            "head_ref": "feat/x",
            "base_sha": base_sha,
            "review_run_id": 100,
            "review_details_url": "https://example.test/runs/100",
            "title": "meta-review: reject",
            "summary": "Verdict: `reject`",
            "points": ["fix it"],
            "signal_ordinal": 1,
            "cap": 2,
            "capped": False,
            "instruction": mdm.REVIEW_FIX_INSTRUCTION,
            "action": "spec-only",
        }
        return {"review_fix_spec": spec}

    class ForwardGH:
        def __init__(self, *, commit_message: str = "", commit_date: str = "2026-01-01T00:00:00Z") -> None:
            self.commit_message = commit_message
            self.commit_date = commit_date
            self.dispatches: list[tuple[str, dict]] = []

        def get(self, path: str):
            if "/pulls/" in path:
                return {
                    "head": {"sha": HEAD_SHA, "ref": "feat/x"},
                }
            if "/commits/" in path:
                return {
                    "commit": {
                        "committer": {"date": self.commit_date},
                        "message": self.commit_message,
                    }
                }
            raise GitHubError(404, f"unexpected GET {path}", path)

        def post(self, path: str, data=None):
            self.dispatches.append((path, data))
            return None

    def test_lifecycle_marker_head_skips_forward(self) -> None:
        gh = self.ForwardGH(commit_message="policy: rebuild auto-channel #77 on main (lifecycle)")
        forwarded = mdm.forward_failure_events(gh, self.result())
        self.assertEqual(forwarded, [])
        self.assertEqual(gh.dispatches, [])

    def test_fresh_head_skips_forward(self) -> None:
        # committer date моложе окна REBUILD_FRESH_MINUTES (10): dispatch
        # пропущен.
        import datetime

        fresh = (
            datetime.datetime.now(datetime.timezone.utc)
            - datetime.timedelta(minutes=2)
        ).isoformat(timespec="seconds")
        gh = self.ForwardGH(commit_message="fix: address review", commit_date=fresh)
        forwarded = mdm.forward_failure_events(gh, self.result())
        self.assertEqual(forwarded, [])
        self.assertEqual(gh.dispatches, [])

    def test_old_plain_head_forwards(self) -> None:
        # Старый обычный head: гейт не блокирует, dispatch выполняется.
        gh = self.ForwardGH(commit_message="fix: address review", commit_date="2026-01-01T00:00:00Z")
        forwarded = mdm.forward_failure_events(gh, self.result())
        self.assertEqual(forwarded, ["review-fix"])
        self.assertEqual(len(gh.dispatches), 1)

    def test_fresh_window_is_configurable(self) -> None:
        # Окно 0 = гейт выключен: свежий head форвардится.
        gh = self.ForwardGH(commit_message="fix: address review", commit_date="2026-12-27T00:00:00Z")
        result = self.result()
        with mock.patch.object(
            mdm, "_review_fix_fresh_window", return_value=0.0
        ):
            forwarded = mdm.forward_failure_events(gh, result)
        self.assertEqual(forwarded, ["review-fix"])


class MergerForwardEnvWindowTest(unittest.TestCase):
    def test_env_overrides_default(self) -> None:
        with mock.patch.dict(
            os.environ, {mdm.REVIEW_FIX_REBUILD_FRESH_ENV: "17"}
        ):
            self.assertEqual(mdm._review_fix_fresh_window(), 17.0)

    def test_garbage_falls_back_to_default(self) -> None:
        with mock.patch.dict(os.environ, {mdm.REVIEW_FIX_REBUILD_FRESH_ENV: "abc"}):
            self.assertEqual(
                mdm._review_fix_fresh_window(),
                mdm.DEFAULT_REVIEW_FIX_REBUILD_FRESH_MINUTES,
            )

    def test_negative_falls_back_to_default(self) -> None:
        with mock.patch.dict(os.environ, {mdm.REVIEW_FIX_REBUILD_FRESH_ENV: "-5"}):
            self.assertEqual(
                mdm._review_fix_fresh_window(),
                mdm.DEFAULT_REVIEW_FIX_REBUILD_FRESH_MINUTES,
            )


class LifecycleGateTest(unittest.TestCase):
    """Гейт lifecycle: активный review-fix прогон -- skip без rebuild/close."""

    SOURCE_REPO = "free-autonomy-harness/fah-shell"
    SOURCE_PR = 9
    PR = 77
    SOURCE_SHA = "a" * 40
    SELF_SHA = "d" * 40

    def _keeper(self) -> dict:
        return {
            "number": self.PR,
            "title": (
                f"[auto-channel] fah-shell-{self.SOURCE_PR}: policy для "
                f"{self.SOURCE_REPO}#{self.SOURCE_PR}"
            ),
            "headRefName": f"auto/channel/fah-shell-{self.SOURCE_PR}-{self.SOURCE_SHA[:12]}",
            "headRepositoryOwner": {"login": "free-autonomy-harness"},
            "isCrossRepository": False,
            "author": {"login": ac.GIT_IDENTITY_NAME},
            "mergeable": "CONFLICTING",
            "mergeStateStatus": "DIRTY",
            "baseRefName": "main",
            "headRefOid": self.SELF_SHA,
            "body": (
                f"[auto-channel] fah-shell-{self.SOURCE_PR}: policy для "
                f"{self.SOURCE_REPO}#{self.SOURCE_PR}"
            ),
        }

    def test_active_run_reports_skip(self) -> None:
        read_client = FakeReadGH()
        read_client.route(
            f"/repos/{self.SOURCE_REPO}/issues/{self.SOURCE_PR}/comments",
            [ledger_comment([run_at(state="launched", minutes_ago=1)])],
        )
        keeper = self._keeper()
        # headRefOid = source head, чтобы ledger-запись совпала с guard-SHA.
        keeper["headRefOid"] = HEAD_SHA
        active, reason = ac._review_fix_active_for_keeper(
            read_client, ac._lifecycle_source_target(keeper)
        )
        self.assertTrue(active)
        self.assertIn("активен", reason)

    def test_no_ledger_does_not_block(self) -> None:
        read_client = FakeReadGH()
        active, reason = ac._review_fix_active_for_keeper(
            read_client, ac._lifecycle_source_target(self._keeper())
        )
        self.assertFalse(active)
        self.assertEqual(reason, "")


if __name__ == "__main__":
    unittest.main()
